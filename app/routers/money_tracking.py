"""
FastAPI router for FinTax Money Tracking (Client 3-Step Upload + Admin Master-Detail Reconciliation).
"""

from __future__ import annotations

import io
import json
import os
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth import get_current_client
from app.database import get_db
from app.models import (
    ClientAccount,
    DriveFile,
    MoneyAccount,
    MoneyAlert,
    MoneyAuditLog,
    MoneyDocument,
    MoneyMatch,
    MoneyStatement,
    MoneyTransaction,
)
from app.services.money_tracking_service import (
    compute_client_health,
    compute_file_hash,
    create_statement_from_upload,
    extract_transactions_from_file,
    find_duplicate_statement,
    from_cents,
    normalize_iban,
    run_reconciliation_checks,
    serialize_statement,
    to_cents,
    validate_iban_mod97,
)

router = APIRouter(prefix="/api/money", tags=["money-tracking"])


def _resolve_client_scope(
    requested_client_id: str,
    current_client: ClientAccount | None,
    x_user_role: str | None,
) -> str:
    """Enforce row-level access: clients see only their own data; admin sees any requested client."""
    role = (x_user_role or "").strip().lower()
    if current_client is not None and role not in ("admin", "staff"):
        return current_client.client_folder
    if not requested_client_id:
        raise HTTPException(400, "client_id is required.")
    return requested_client_id


@router.get("/saved-accounts")
def get_saved_accounts(
    client_id: str = Query(...),
    current_client: ClientAccount | None = Depends(get_current_client),
    x_user_role: str | None = Header(None, alias="x-user-role"),
    db: Session = Depends(get_db),
):
    scoped_client = _resolve_client_scope(client_id, current_client, x_user_role)
    accts = (
        db.query(MoneyAccount)
        .filter(MoneyAccount.client_id == scoped_client, MoneyAccount.active.is_(True))
        .order_by(MoneyAccount.created_at.desc())
        .all()
    )
    if accts:
        return {
            "client_id": scoped_client,
            "accounts": [
                {
                    "id": a.id,
                    "type": a.type,
                    "country": a.country,
                    "bank_name": a.bank_name,
                    "bic": a.bic,
                    "iban": a.iban,
                    "account_no": a.account_no,
                    "currency": a.currency,
                    "cash_method": a.cash_method,
                    "custodian": a.custodian,
                }
                for a in accts
            ],
        }

    # Fallback to distinct statements if MoneyAccount table was empty
    rows = (
        db.query(MoneyStatement)
        .filter(
            MoneyStatement.client_id == scoped_client,
            MoneyStatement.type == "bank",
            MoneyStatement.iban != "",
        )
        .order_by(MoneyStatement.created_at.desc())
        .all()
    )
    seen: set[str] = set()
    accounts: list[dict[str, str]] = []
    for r in rows:
        if r.iban in seen:
            continue
        seen.add(r.iban)
        accounts.append({
            "id": r.account_id or r.id,
            "type": "bank",
            "country": r.country or r.iban[:2],
            "bank_name": r.bank_name,
            "bic": r.bic,
            "iban": r.iban,
            "account_no": r.account_no,
            "currency": r.currency,
            "cash_method": "",
            "custodian": "",
        })
    return {"client_id": scoped_client, "accounts": accounts}


@router.post("/statements/extract-preview")
def preview_statement_extraction(
    file: UploadFile = File(...),
    client_id: str = Form(...),
    type: str = Form("bank"),
    month: str = Form(""),
    iban: str = Form(""),
    period_from: str = Form(""),
    period_to: str = Form(""),
    current_client: ClientAccount | None = Depends(get_current_client),
    x_user_role: str | None = Header(None, alias="x-user-role"),
    db: Session = Depends(get_db),
):
    """Step 2 -> Step 3: Check duplicates by hash & IBAN+period, and extract preview rows."""
    scoped_client = _resolve_client_scope(client_id, current_client, x_user_role)
    filename = os.path.basename(file.filename or "statement.pdf")
    file_bytes = file.file.read()
    if not file_bytes:
        raise HTTPException(400, "Uploaded file is empty.")

    file_hash = compute_file_hash(file_bytes)
    dup = find_duplicate_statement(db, scoped_client, file_hash, iban, month, period_from, period_to)
    txs, file_iban, source = extract_transactions_from_file(file_bytes, filename, fallback_month=month)

    return {
        "filename": filename,
        "file_hash": file_hash,
        "source": source,
        "file_iban": file_iban,
        "duplicate": (
            {
                "id": dup.id,
                "filename": dup.filename,
                "month": dup.month,
                "iban": dup.iban,
                "created_at": dup.created_at.isoformat() if dup.created_at else "",
            }
            if dup
            else None
        ),
        "transactions": [
            {
                "date": t["date"],
                "description": t["description"],
                "amount_in": from_cents(t["amount_in_cents"]),
                "amount_out": from_cents(t["amount_out_cents"]),
            }
            for t in txs
        ],
    }


@router.post("/statements/upload")
def upload_statement(
    file: UploadFile = File(...),
    client_id: str = Form(...),
    type: str = Form(...),  # bank | cash
    month: str = Form(...),
    currency: str = Form("EUR"),
    opening_balance: str = Form(...),
    closing_balance: str = Form(...),
    country: str = Form("DE"),
    bank_name: str = Form(""),
    bic: str = Form(""),
    iban: str = Form(""),
    account_no: str = Form(""),
    cash_method: str = Form(""),
    custodian: str = Form(""),
    linked_bank_account_id: str = Form(""),
    period_from: str = Form(""),
    period_to: str = Form(""),
    uploaded_by: str = Form(""),
    client_note: str = Form(""),
    manual_transactions_json: str = Form(""),
    replace_existing: str = Form("false"),
    current_client: ClientAccount | None = Depends(get_current_client),
    x_user_role: str | None = Header(None, alias="x-user-role"),
    db: Session = Depends(get_db),
):
    scoped_client = _resolve_client_scope(client_id, current_client, x_user_role)
    stype = (type or "bank").strip().lower()
    if stype not in ("bank", "cash"):
        raise HTTPException(422, "Statement type must be 'bank' or 'cash'.")
    if stype == "bank":
        if not bank_name.strip():
            raise HTTPException(422, "Bank name is required.")
        ok_iban, iban_err = validate_iban_mod97(iban, expected_country=country or None)
        if not ok_iban:
            raise HTTPException(422, iban_err)
    else:
        if not cash_method.strip():
            raise HTTPException(422, "Cash method / source is required.")
        if not custodian.strip():
            raise HTTPException(422, "Cash box name or custodian is required.")

    filename = os.path.basename(file.filename or "statement.pdf")
    file_bytes = file.file.read()
    if not file_bytes:
        raise HTTPException(400, "Uploaded file is empty.")

    manual_txs: list[dict[str, Any]] | None = None
    if manual_transactions_json.strip():
        try:
            parsed = json.loads(manual_transactions_json)
            if isinstance(parsed, list):
                manual_txs = parsed
        except Exception:
            raise HTTPException(422, "Invalid manual_transactions_json format.")

    replace_flag = replace_existing.strip().lower() in ("true", "1", "yes")

    # Check duplicate before writing DriveFile
    file_hash = compute_file_hash(file_bytes)
    dup = find_duplicate_statement(db, scoped_client, file_hash, iban, month, period_from, period_to)
    if dup is not None and not replace_flag:
        raise HTTPException(409, f"This statement for {normalize_iban(iban) or custodian} / {month} is already uploaded.")

    file_uuid = uuid.uuid4()
    file_uuid_str = str(file_uuid)
    local_drive_id = f"local_{file_uuid_str}"
    drive_folder_id = f"local_{scoped_client}_Accounting"
    storage_dir = os.path.join("storage", "money_statements", scoped_client)
    os.makedirs(storage_dir, exist_ok=True)
    local_path = os.path.join(storage_dir, f"{file_uuid_str}_{filename}")
    with open(local_path, "wb") as f_out:
        f_out.write(file_bytes)

    parsed_year = int(month[:4]) if re.match(r"^\d{4}-\d{2}$", month) else datetime.utcnow().year
    parsed_month = int(month[5:7]) if re.match(r"^\d{4}-\d{2}$", month) else datetime.utcnow().month

    drive_row = DriveFile(
        id=file_uuid,
        client_folder=scoped_client,
        category="Accounting",
        document_type="Bank statements" if stype == "bank" else "Cash Statement",
        year=parsed_year,
        month=parsed_month,
        is_csv=filename.lower().endswith(".csv"),
        filename=filename,
        mime_type=file.content_type or "application/octet-stream",
        size_bytes=len(file_bytes),
        drive_file_id=local_drive_id,
        drive_folder_id=drive_folder_id,
    )
    db.add(drive_row)
    db.commit()

    file_url = f"/api/files/{file_uuid_str}/content"
    try:
        result = create_statement_from_upload(
            db=db,
            client_id=scoped_client,
            stmt_type=stype,
            month=month,
            currency=currency,
            opening_balance=opening_balance,
            closing_balance=closing_balance,
            file_bytes=file_bytes,
            filename=filename,
            file_url=file_url,
            drive_file_id=file_uuid_str,
            country=country,
            bank_name=bank_name,
            bic=bic,
            iban=iban,
            account_no=account_no,
            cash_method=cash_method,
            custodian=custodian,
            linked_bank_account_id=linked_bank_account_id,
            period_from=period_from,
            period_to=period_to,
            uploaded_by=uploaded_by,
            client_note=client_note,
            manual_transactions=manual_txs,
            replace_existing=replace_flag,
        )
    except ValueError as val_err:
        msg = str(val_err)
        if msg.startswith("DUPLICATE_STATEMENT:"):
            raise HTTPException(409, msg.split(":", 2)[-1])
        raise HTTPException(422, msg)

    return {"statement": result}


class RegisterDocumentIn(BaseModel):
    client_id: str
    filename: str
    document_type: str = "Receipt"
    vendor: str = ""
    date: str = ""
    amount: str
    currency: str = "EUR"
    month: str = ""
    drive_file_id: str = ""
    file_url: str = ""


@router.post("/documents/register")
def register_money_document(
    payload: RegisterDocumentIn,
    current_client: ClientAccount | None = Depends(get_current_client),
    x_user_role: str | None = Header(None, alias="x-user-role"),
    db: Session = Depends(get_db),
):
    scoped_client = _resolve_client_scope(payload.client_id, current_client, x_user_role)
    doc = MoneyDocument(
        client_id=scoped_client,
        drive_file_id=payload.drive_file_id,
        filename=payload.filename,
        document_type=payload.document_type,
        vendor=payload.vendor,
        date=payload.date,
        amount_cents=abs(to_cents(payload.amount)),
        currency=payload.currency.upper(),
        month=payload.month or (payload.date[:7] if len(payload.date) >= 7 else ""),
        file_url=payload.file_url,
    )
    db.add(doc)
    db.commit()

    run_reconciliation_checks(db, scoped_client, month=doc.month or None)
    return {
        "id": doc.id,
        "client_id": doc.client_id,
        "filename": doc.filename,
        "amount": from_cents(doc.amount_cents),
        "date": doc.date,
        "vendor": doc.vendor,
    }


@router.get("/client/summary")
def get_client_money_summary(
    client_id: str = Query(...),
    month: str | None = Query(None),
    current_client: ClientAccount | None = Depends(get_current_client),
    x_user_role: str | None = Header(None, alias="x-user-role"),
    db: Session = Depends(get_db),
):
    scoped_client = _resolve_client_scope(client_id, current_client, x_user_role)
    stmt_q = db.query(MoneyStatement).filter(MoneyStatement.client_id == scoped_client)
    alert_q = db.query(MoneyAlert).filter(MoneyAlert.client_id == scoped_client, MoneyAlert.resolved.is_(False))
    tx_q = db.query(MoneyTransaction).filter(
        MoneyTransaction.client_id == scoped_client,
        MoneyTransaction.amount_out_cents > 0,
        MoneyTransaction.status.in_(["unmatched", "partial"]),
    )
    if month:
        stmt_q = stmt_q.filter(MoneyStatement.month == month)
        alert_q = alert_q.filter(MoneyAlert.month == month)
        stmt_ids = [s.id for s in stmt_q.all()]
        if stmt_ids:
            tx_q = tx_q.filter(MoneyTransaction.statement_id.in_(stmt_ids))
        else:
            tx_q = tx_q.filter(MoneyTransaction.id == "__none__")

    statements = stmt_q.order_by(MoneyStatement.created_at.desc()).all()
    alerts = alert_q.order_by(MoneyAlert.created_at.desc()).all()
    needed_txs = tx_q.order_by(MoneyTransaction.date.desc()).all()

    accounts = db.query(MoneyAccount).filter(MoneyAccount.client_id == scoped_client, MoneyAccount.active.is_(True)).all()
    received_account_ids = {s.account_id for s in statements if s.account_id}
    missing_accounts = [
        {
            "account_id": a.id,
            "label": f"{a.bank_name} · {a.iban}" if a.type == "bank" else f"{a.cash_method} · {a.custodian}",
            "type": a.type,
        }
        for a in accounts
        if a.id not in received_account_ids
    ]

    return {
        "client_id": scoped_client,
        "statements": [serialize_statement(s) for s in statements],
        "expected_accounts_count": len(accounts),
        "received_accounts_count": len(received_account_ids),
        "missing_accounts": missing_accounts,
        "alerts": [
            {
                "id": a.id,
                "month": a.month,
                "type": a.type,
                "severity": a.severity,
                "message": a.message,
                "created_at": a.created_at.isoformat() if a.created_at else "",
            }
            for a in alerts
        ],
        "documents_needed": [
            {
                "transaction_id": t.id,
                "date": t.date,
                "description": t.description,
                "amount": from_cents(t.amount_out_cents),
                "currency": t.currency or "EUR",
                "explained_amount": from_cents(t.explained_amount_cents),
                "unexplained_amount": from_cents(max(0, t.amount_out_cents - t.explained_amount_cents)),
                "status": t.status,
            }
            for t in needed_txs
        ],
    }


@router.get("/admin/clients")
def list_admin_money_clients(
    month: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Client-wise health summary (5 states) for Admin Money Tracking master table."""
    clients = db.query(ClientAccount).all()
    known_folders = {c.client_folder: c.company_name for c in clients}
    for s in db.query(MoneyStatement.client_id).distinct().all():
        if s[0] not in known_folders:
            known_folders[s[0]] = s[0]

    result: list[dict[str, Any]] = []
    for folder, company_name in sorted(known_folders.items()):
        accts = db.query(MoneyAccount).filter(MoneyAccount.client_id == folder, MoneyAccount.active.is_(True)).all()
        all_stmts = db.query(MoneyStatement).filter(MoneyStatement.client_id == folder).order_by(MoneyStatement.created_at.desc()).all()
        stmts = [s for s in all_stmts if not month or month == "all" or s.month == month]
        stmt_ids = [s.id for s in stmts]

        tx_q = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == folder)
        if month and month != "all":
            tx_q = tx_q.filter(MoneyTransaction.statement_id.in_(stmt_ids)) if stmt_ids else tx_q.filter(MoneyTransaction.id == "__none__")
        txs = tx_q.all()

        alert_q = db.query(MoneyAlert).filter(MoneyAlert.client_id == folder, MoneyAlert.resolved.is_(False))
        if month and month != "all":
            alert_q = alert_q.filter(MoneyAlert.month == month)
        open_alerts = alert_q.all()

        health = compute_client_health(
            statements=stmts,
            transactions=txs,
            alerts=open_alerts,
            saved_accounts_count=len(accts),
            month_statements_count=len(stmts) if (month and month != "all") else None,
        )

        total_in = sum(int(t.amount_in_cents) for t in txs)
        total_out = sum(int(t.amount_out_cents) for t in txs)
        explained = sum(min(int(t.amount_out_cents), int(t.explained_amount_cents)) for t in txs if t.amount_out_cents > 0)
        unexplained = max(0, total_out - explained)
        documented_pct = round((explained / total_out) * 100, 1) if total_out > 0 else (100.0 if stmts else 0.0)
        last_upload = all_stmts[0].created_at.isoformat() if all_stmts and all_stmts[0].created_at else ""

        result.append({
            "client_id": folder,
            "company_name": company_name,
            "health": health,
            "accounts_count": len(accts),
            "expected_statements": len(accts),
            "statements_count": len(stmts),
            "transactions_count": len(txs),
            "open_alerts": len(open_alerts),
            "total_in": from_cents(total_in),
            "total_out": from_cents(total_out),
            "documented": from_cents(explained),
            "documented_pct": documented_pct,
            "unexplained": from_cents(unexplained),
            "unexplained_cents": unexplained,
            "currency": stmts[0].currency if stmts else (accts[0].currency if accts else "EUR"),
            "last_upload_at": last_upload,
        })

    # Sort critical and high-alert clients to top
    priority = {"critical": 0, "needs_attention": 1, "waiting": 2, "no_data": 3, "healthy": 4}
    result.sort(key=lambda r: (priority.get(r["health"], 5), -r["open_alerts"], -r["unexplained_cents"]))
    return {"clients": result}


@router.get("/admin/client/{client_id}")
def get_admin_client_money_detail(
    client_id: str,
    month: str | None = Query(None),
    iban: str | None = Query(None),
    stmt_type: str | None = Query(None, alias="type"),
    status: str | None = Query(None),
    db: Session = Depends(get_db),
):
    accounts = db.query(MoneyAccount).filter(MoneyAccount.client_id == client_id, MoneyAccount.active.is_(True)).all()
    all_client_stmts = db.query(MoneyStatement).filter(MoneyStatement.client_id == client_id).order_by(MoneyStatement.month.asc()).all()

    stmt_q = db.query(MoneyStatement).filter(MoneyStatement.client_id == client_id)
    if month and month != "all":
        stmt_q = stmt_q.filter(MoneyStatement.month == month)
    if iban and iban != "all":
        stmt_q = stmt_q.filter(MoneyStatement.iban == iban)
    if stmt_type and stmt_type != "all":
        stmt_q = stmt_q.filter(MoneyStatement.type == stmt_type)
    statements = stmt_q.order_by(MoneyStatement.created_at.desc()).all()
    stmt_map = {s.id: s for s in statements}
    stmt_ids = list(stmt_map.keys())

    tx_q = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == client_id)
    if stmt_ids:
        tx_q = tx_q.filter(MoneyTransaction.statement_id.in_(stmt_ids))
    elif (month and month != "all") or (iban and iban != "all") or (stmt_type and stmt_type != "all"):
        tx_q = tx_q.filter(MoneyTransaction.id == "__none__")
    if status and status != "all":
        tx_q = tx_q.filter(MoneyTransaction.status == status)
    transactions = tx_q.order_by(MoneyTransaction.date.desc()).all()

    all_matches = db.query(MoneyMatch).filter(MoneyMatch.client_id == client_id).all()
    docs = db.query(MoneyDocument).filter(MoneyDocument.client_id == client_id).all()
    doc_map = {d.id: d for d in docs}
    linked_doc_ids = {m.document_id for m in all_matches if m.status == "confirmed"}

    matches_by_tx: dict[str, list[dict[str, Any]]] = {}
    suggested_by_tx: dict[str, list[dict[str, Any]]] = {}
    for m in all_matches:
        if m.status == "rejected":
            continue
        d = doc_map.get(m.document_id)
        item = {
            "match_id": m.id,
            "document_id": m.document_id,
            "filename": d.filename if d else "",
            "vendor": d.vendor if d else "",
            "date": d.date if d else "",
            "file_url": d.file_url if d else "",
            "matched_amount": from_cents(m.matched_amount_cents),
            "match_type": m.match_type,
            "status": m.status,
            "score": m.score,
        }
        if m.status == "suggested":
            suggested_by_tx.setdefault(m.transaction_id, []).append(item)
        else:
            matches_by_tx.setdefault(m.transaction_id, []).append(item)

    alert_q = db.query(MoneyAlert).filter(MoneyAlert.client_id == client_id)
    if month and month != "all":
        alert_q = alert_q.filter(MoneyAlert.month == month)
    alerts = alert_q.order_by(MoneyAlert.resolved.asc(), MoneyAlert.created_at.desc()).all()
    sev_order = {"red": 0, "yellow": 1, "info": 2}
    alerts.sort(key=lambda a: (a.resolved, sev_order.get(a.severity, 3)))

    audit_logs = (
        db.query(MoneyAuditLog)
        .filter(MoneyAuditLog.client_id == client_id)
        .order_by(MoneyAuditLog.created_at.desc())
        .limit(80)
        .all()
    )

    total_in_cents = sum(int(t.amount_in_cents) for t in transactions)
    total_out_cents = sum(int(t.amount_out_cents) for t in transactions)
    documented_cents = sum(
        min(int(t.amount_out_cents), int(t.explained_amount_cents))
        for t in transactions
        if t.amount_out_cents > 0
    )
    unexplained_cents = max(0, total_out_cents - documented_cents)
    progress_pct = round((documented_cents / total_out_cents) * 100, 1) if total_out_cents > 0 else (100.0 if statements else 0.0)
    currency = statements[0].currency if statements else (accounts[0].currency if accounts else "EUR")
    health = compute_client_health(statements, transactions, alerts, saved_accounts_count=len(accounts))

    # Monthly flow & top counterparties for Overview tab
    monthly_flow_map: dict[str, dict[str, int]] = {}
    for s in all_client_stmts:
        bucket = monthly_flow_map.setdefault(s.month, {"in": 0, "out": 0})
        bucket["in"] += int(s.total_in_cents)
        bucket["out"] += int(s.total_out_cents)
    monthly_flow = [
        {"month": m, "total_in": from_cents(v["in"]), "total_out": from_cents(v["out"])}
        for m, v in sorted(monthly_flow_map.items())
    ]

    cp_totals: dict[str, int] = {}
    for t in transactions:
        if t.amount_out_cents > 0:
            name = t.counterparty or t.description[:40] or "Unknown"
            cp_totals[name] = cp_totals.get(name, 0) + int(t.amount_out_cents)
    top_counterparties = [
        {"name": k, "total_out": from_cents(v)}
        for k, v in sorted(cp_totals.items(), key=lambda x: -x[1])[:8]
    ]

    return {
        "client_id": client_id,
        "currency": currency,
        "health": health,
        "summary": {
            "total_in": from_cents(total_in_cents),
            "total_out": from_cents(total_out_cents),
            "documented": from_cents(documented_cents),
            "unexplained": from_cents(unexplained_cents),
            "progress_pct": progress_pct,
        },
        "accounts": [
            {
                "id": a.id,
                "type": a.type,
                "country": a.country,
                "bank_name": a.bank_name,
                "iban": a.iban,
                "currency": a.currency,
                "cash_method": a.cash_method,
                "custodian": a.custodian,
            }
            for a in accounts
        ],
        "statements": [serialize_statement(s) for s in statements],
        "all_months": sorted({s.month for s in all_client_stmts if s.month}),
        "monthly_flow": monthly_flow,
        "top_counterparties": top_counterparties,
        "transactions": [
            {
                "id": t.id,
                "statement_id": t.statement_id,
                "statement_file_url": stmt_map[t.statement_id].file_url if t.statement_id in stmt_map else "",
                "statement_filename": stmt_map[t.statement_id].filename if t.statement_id in stmt_map else "",
                "date": t.date,
                "description": t.description,
                "counterparty": t.counterparty,
                "amount_in": from_cents(t.amount_in_cents),
                "amount_out": from_cents(t.amount_out_cents),
                "currency": t.currency or currency,
                "matched_amount": from_cents(t.explained_amount_cents),
                "difference": from_cents(max(0, t.amount_out_cents - t.explained_amount_cents)) if t.amount_out_cents > 0 else "0.00",
                "status": t.status,
                "is_cash_withdrawal": t.is_cash_withdrawal,
                "duplicate_flag": t.duplicate_flag,
                "note": t.note,
                "linked_documents": matches_by_tx.get(t.id, []),
                "suggested_matches": suggested_by_tx.get(t.id, []),
            }
            for t in transactions
        ],
        "alerts": [
            {
                "id": a.id,
                "month": a.month,
                "statement_id": a.statement_id,
                "transaction_id": a.transaction_id,
                "type": a.type,
                "severity": a.severity,
                "message": a.message,
                "resolved": a.resolved,
                "resolved_by": a.resolved_by,
                "note": a.note,
                "created_at": a.created_at.isoformat() if a.created_at else "",
            }
            for a in alerts
        ],
        "documents": [
            {
                "id": d.id,
                "filename": d.filename,
                "document_type": d.document_type,
                "vendor": d.vendor,
                "date": d.date,
                "amount": from_cents(d.amount_cents),
                "currency": d.currency,
                "month": d.month,
                "file_url": d.file_url,
                "is_linked": d.id in linked_doc_ids,
            }
            for d in docs
        ],
        "audit_logs": [
            {
                "id": al.id,
                "actor_role": al.actor_role,
                "actor_name": al.actor_name,
                "action": al.action,
                "target_type": al.target_type,
                "target_id": al.target_id,
                "note": al.note,
                "before": al.before,
                "after": al.after,
                "created_at": al.created_at.isoformat() if al.created_at else "",
            }
            for al in audit_logs
        ],
    }


class ExplainTxIn(BaseModel):
    note: str
    actor_name: str = "Admin"


@router.post("/admin/transactions/{tx_id}/explain")
def mark_transaction_explained(
    tx_id: str,
    payload: ExplainTxIn,
    db: Session = Depends(get_db),
):
    if not payload.note.strip():
        raise HTTPException(400, "A note is required to mark a transaction as explained.")
    tx = db.get(MoneyTransaction, tx_id)
    if not tx:
        raise HTTPException(404, "Transaction not found.")

    before = {"status": tx.status, "explained_amount": from_cents(tx.explained_amount_cents), "note": tx.note}
    tx.explained_amount_cents = max(int(tx.amount_out_cents), int(tx.amount_in_cents))
    tx.status = "matched"
    tx.note = payload.note.strip()

    db.add(MoneyAuditLog(
        client_id=tx.client_id,
        actor_role="admin",
        actor_name=payload.actor_name,
        action="mark_explained",
        target_type="transaction",
        target_id=tx.id,
        note=payload.note.strip(),
        before=before,
        after={"status": tx.status, "explained_amount": from_cents(tx.explained_amount_cents), "note": tx.note},
    ))
    db.commit()

    stmt = db.get(MoneyStatement, tx.statement_id)
    run_reconciliation_checks(db, tx.client_id, month=stmt.month if stmt else None)
    return {"ok": True, "transaction_id": tx.id, "status": tx.status}


class EditTxIn(BaseModel):
    date: str | None = None
    description: str | None = None
    amount_in: str | None = None
    amount_out: str | None = None
    actor_name: str = "Admin"


@router.patch("/admin/transactions/{tx_id}")
def edit_transaction_row(
    tx_id: str,
    payload: EditTxIn,
    db: Session = Depends(get_db),
):
    tx = db.get(MoneyTransaction, tx_id)
    if not tx:
        raise HTTPException(404, "Transaction not found.")
    before = {
        "date": tx.date,
        "description": tx.description,
        "amount_in": from_cents(tx.amount_in_cents),
        "amount_out": from_cents(tx.amount_out_cents),
    }
    if payload.date is not None:
        tx.date = payload.date.strip()[:20]
    if payload.description is not None:
        tx.description = payload.description.strip()[:480]
    if payload.amount_in is not None:
        tx.amount_in_cents = abs(to_cents(payload.amount_in))
    if payload.amount_out is not None:
        tx.amount_out_cents = abs(to_cents(payload.amount_out))

    after = {
        "date": tx.date,
        "description": tx.description,
        "amount_in": from_cents(tx.amount_in_cents),
        "amount_out": from_cents(tx.amount_out_cents),
    }
    db.add(MoneyAuditLog(
        client_id=tx.client_id,
        actor_role="admin",
        actor_name=payload.actor_name,
        action="edit_transaction",
        target_type="transaction",
        target_id=tx.id,
        note="Edited extracted transaction row",
        before=before,
        after=after,
    ))
    db.commit()

    stmt = db.get(MoneyStatement, tx.statement_id)
    run_reconciliation_checks(db, tx.client_id, month=stmt.month if stmt else None)
    return {"ok": True}


class ManualMatchIn(BaseModel):
    document_id: str
    matched_amount: str | None = None
    actor_name: str = "Admin"


@router.post("/admin/transactions/{tx_id}/match")
def manual_match_transaction(
    tx_id: str,
    payload: ManualMatchIn,
    db: Session = Depends(get_db),
):
    tx = db.get(MoneyTransaction, tx_id)
    doc = db.get(MoneyDocument, payload.document_id)
    if not tx or not doc:
        raise HTTPException(404, "Transaction or document not found.")
    if tx.client_id != doc.client_id:
        raise HTTPException(403, "Cannot match documents across different clients.")

    amt_cents = to_cents(payload.matched_amount) if payload.matched_amount else min(int(tx.amount_out_cents), int(doc.amount_cents))
    if amt_cents <= 0:
        amt_cents = int(tx.amount_out_cents) or int(doc.amount_cents)

    db.add(MoneyMatch(
        transaction_id=tx.id,
        document_id=doc.id,
        client_id=tx.client_id,
        matched_amount_cents=amt_cents,
        match_type="manual",
        status="confirmed",
        score=100,
        matched_by="admin",
    ))
    db.add(MoneyAuditLog(
        client_id=tx.client_id,
        actor_role="admin",
        actor_name=payload.actor_name,
        action="manual_match",
        target_type="transaction",
        target_id=tx.id,
        note=f"Manually matched to {doc.filename} ({from_cents(amt_cents)})",
    ))
    db.commit()

    stmt = db.get(MoneyStatement, tx.statement_id)
    run_reconciliation_checks(db, tx.client_id, month=stmt.month if stmt else None)
    return {"ok": True}


class MatchDecisionIn(BaseModel):
    decision: str  # confirm | reject
    actor_name: str = "Admin"


@router.post("/admin/matches/{match_id}/decide")
def decide_suggested_match(
    match_id: str,
    payload: MatchDecisionIn,
    db: Session = Depends(get_db),
):
    m = db.get(MoneyMatch, match_id)
    if not m:
        raise HTTPException(404, "Match not found.")
    dec = payload.decision.strip().lower()
    if dec not in ("confirm", "reject"):
        raise HTTPException(400, "Decision must be 'confirm' or 'reject'.")
    before = {"status": m.status}
    m.status = "confirmed" if dec == "confirm" else "rejected"
    m.matched_by = "admin"
    db.add(MoneyAuditLog(
        client_id=m.client_id,
        actor_role="admin",
        actor_name=payload.actor_name,
        action=f"suggested_match_{dec}",
        target_type="match",
        target_id=m.id,
        note=f"{dec.title()}ed suggested match (score {m.score}%)",
        before=before,
        after={"status": m.status},
    ))
    db.commit()
    tx = db.get(MoneyTransaction, m.transaction_id)
    stmt = db.get(MoneyStatement, tx.statement_id) if tx else None
    run_reconciliation_checks(db, m.client_id, month=stmt.month if stmt else None)
    return {"ok": True, "status": m.status}


class RequestDocIn(BaseModel):
    actor_name: str = "Admin"
    note: str = ""


@router.post("/admin/alerts/{alert_id}/request-document")
def request_missing_document(
    alert_id: str,
    payload: RequestDocIn,
    db: Session = Depends(get_db),
):
    alert = db.get(MoneyAlert, alert_id)
    if not alert:
        raise HTTPException(404, "Alert not found.")

    unmatched = db.query(MoneyTransaction).filter(
        MoneyTransaction.client_id == alert.client_id,
        MoneyTransaction.amount_out_cents > 0,
        MoneyTransaction.status.in_(["unmatched", "partial"]),
    ).all()
    tx_lines = [f"{t.date} · {t.description[:60]} ({from_cents(t.amount_out_cents - t.explained_amount_cents)} missing)" for t in unmatched[:10]]
    msg = payload.note.strip() or ("Please upload receipts for: " + "; ".join(tx_lines) if tx_lines else alert.message)

    db.add(MoneyAuditLog(
        client_id=alert.client_id,
        actor_role="admin",
        actor_name=payload.actor_name,
        action="request_missing_document",
        target_type="alert",
        target_id=alert.id,
        note=msg[:490],
    ))
    db.commit()
    return {"ok": True, "message_sent": msg, "transactions_count": len(unmatched)}


class BulkRequestIn(BaseModel):
    client_id: str
    transaction_ids: list[str]
    actor_name: str = "Admin"
    note: str = ""


@router.post("/admin/transactions/bulk-request")
def bulk_request_missing_documents(
    payload: BulkRequestIn,
    db: Session = Depends(get_db),
):
    txs = db.query(MoneyTransaction).filter(
        MoneyTransaction.client_id == payload.client_id,
        MoneyTransaction.id.in_(payload.transaction_ids),
    ).all()
    if not txs:
        raise HTTPException(404, "No matching transactions selected.")
    lines = [f"{t.date} · {t.description[:50]} ({from_cents(max(0, t.amount_out_cents - t.explained_amount_cents))})" for t in txs]
    msg = payload.note.strip() or ("Missing documents requested for: " + "; ".join(lines))
    db.add(MoneyAuditLog(
        client_id=payload.client_id,
        actor_role="admin",
        actor_name=payload.actor_name,
        action="bulk_request_documents",
        target_type="transaction_batch",
        target_id=f"{len(txs)}_items",
        note=msg[:490],
    ))
    db.commit()
    return {"ok": True, "message_sent": msg, "count": len(txs)}


@router.get("/admin/client/{client_id}/export.xlsx")
def export_client_money_xlsx(
    client_id: str,
    month: str | None = Query(None),
    db: Session = Depends(get_db),
):
    import openpyxl

    detail = get_admin_client_money_detail(
        client_id=client_id, month=month, iban=None, stmt_type=None, status=None, db=db
    )
    wb = openpyxl.Workbook()

    ws_sum = wb.active
    ws_sum.title = "Summary"
    ws_sum.append(["Client", client_id, "Currency", detail["currency"]])
    ws_sum.append(["Total In", detail["summary"]["total_in"]])
    ws_sum.append(["Total Out", detail["summary"]["total_out"]])
    ws_sum.append(["Documented", detail["summary"]["documented"]])
    ws_sum.append(["Unexplained", detail["summary"]["unexplained"]])
    ws_sum.append(["Progress %", detail["summary"]["progress_pct"]])

    ws_stmt = wb.create_sheet("Statements")
    ws_stmt.append(["Type", "Bank / Cash Method", "IBAN / Custodian", "Month", "Currency", "Opening", "Closing", "Total In", "Total Out", "Balance Status", "Diff", "Source", "Status"])
    for s in detail["statements"]:
        ws_stmt.append([
            s["type"],
            s["bank_name"] or s["cash_method"],
            s["iban"] or s["custodian"],
            s["month"],
            s["currency"],
            s["opening_balance"],
            s["closing_balance"],
            s["total_in"],
            s["total_out"],
            s["balance_status"],
            s["balance_diff"],
            s["source"],
            s["status"],
        ])

    ws_tx = wb.create_sheet("Transactions")
    ws_tx.append(["Date", "Description", "Amount In", "Amount Out", "Matched", "Difference", "Status", "Note"])
    for t in detail["transactions"]:
        ws_tx.append([
            t["date"],
            t["description"],
            t["amount_in"],
            t["amount_out"],
            t["matched_amount"],
            t["difference"],
            t["status"],
            t["note"],
        ])

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    filename = f"{client_id}_MoneyTracking_{month or 'all'}.xlsx"
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/admin/client/{client_id}/export.pdf")
def export_client_money_pdf(
    client_id: str,
    month: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Generate a lightweight valid PDF reconciliation report per client and month."""
    detail = get_admin_client_money_detail(
        client_id=client_id, month=month, iban=None, stmt_type=None, status=None, db=db
    )
    lines = [
        f"FinTax Reconciliation Report - {client_id} ({month or 'All Months'})",
        f"Health: {detail['health']} | Currency: {detail['currency']}",
        f"Total In: {detail['summary']['total_in']} | Total Out: {detail['summary']['total_out']}",
        f"Documented: {detail['summary']['documented']} ({detail['summary']['progress_pct']}%) | Unexplained: {detail['summary']['unexplained']}",
        f"Statements: {len(detail['statements'])} | Transactions: {len(detail['transactions'])} | Alerts: {len(detail['alerts'])}",
        "--- ALERTS ---",
        *[f"[{a['severity'].upper()}] {a['message']}" for a in detail["alerts"][:15]],
        "--- UNMATCHED / PARTIAL TRANSACTIONS ---",
        *[
            f"{t['date']} | {t['description'][:45]} | Out: {t['amount_out']} | Diff: {t['difference']}"
            for t in detail["transactions"]
            if t["status"] in ("unmatched", "partial")
        ][:20],
    ]
    safe = lambda s: re.sub(r"[^\x20-\x7E]", "?", s).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    y = 770
    stream_cmds = ["BT /F1 10 Tf"]
    for ln in lines:
        stream_cmds.append(f"1 0 0 1 40 {y} Tm ({safe(ln)}) Tj")
        y -= 15
        if y < 50:
            break
    stream_cmds.append("ET")
    stream_bytes = "\n".join(stream_cmds).encode("latin-1", errors="replace")

    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream_bytes)} >> stream\n".encode() + stream_bytes + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for o in objs:
        offsets.append(len(pdf))
        pdf.extend(o)
    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        pdf.extend(f"{off:010d} 00000 n \n".encode())
    pdf.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())

    filename = f"{client_id}_Reconciliation_{month or 'all'}.pdf"
    return StreamingResponse(
        io.BytesIO(bytes(pdf)),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
