"""
FastAPI router for FinTax Money Tracking (Client 3-Step Upload + Admin Master-Detail Reconciliation).
"""

from __future__ import annotations
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from sqlalchemy import and_, func
import textwrap

import io
import json
import logging
import os
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Security, UploadFile
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth import decode_token, get_current_client, security
from app.database import get_db
from app.models import (
    ClientAccount,
    ClientAreaRecord,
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
from app.routers.pipeline import require_staff

router = APIRouter(prefix="/api/money", tags=["money-tracking"])
logger = logging.getLogger("fintax.money_tracking")
STATEMENT_ALERT_TYPES = {"balance_mismatch", "balance_continuity", "iban_mismatch"}

def _safe_client_id(value: str) -> str:
    """Staff may pass any client_id; it is used in file paths, so block traversal."""
    cid = (value or "").strip()
    if not cid:
        raise HTTPException(400, "client_id is required.")
    if "\x00" in cid or "/" in cid or "\\" in cid or ".." in cid:
        raise HTTPException(400, "Invalid client_id.")
    return cid


def _actor_name(staff: dict[str, Any], fallback: str = "Admin") -> str:
    """Audit entries must name the logged-in staff member, not whatever the browser sent."""
    for key in ("name", "full_name", "email", "username", "sub"):
        value = staff.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:120]
    return fallback


def _cents(value: str, field: str) -> int:
    try:
        return abs(to_cents(value))
    except (ValueError, TypeError, ArithmeticError):
        raise HTTPException(422, f"Invalid amount for {field}.")


def _read_upload(file: UploadFile) -> bytes:
    """Read at most MAX_UPLOAD_BYTES (+1 to detect overflow) instead of the whole body."""
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        raise HTTPException(400, "Uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"File is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    return data


def _serialize_statement_with_drive_status(
    db: Session,
    statement: MoneyStatement,
    tx_count: int | None = None,
) -> dict[str, Any]:
    serialized = serialize_statement(statement, tx_count)
    drive_file = None
    try:
        drive_file = db.get(DriveFile, uuid.UUID(statement.drive_file_id))
    except (ValueError, TypeError, AttributeError):
        drive_file = db.query(DriveFile).filter(
            DriveFile.drive_file_id == statement.drive_file_id
        ).first()
    serialized["drive_sync_status"] = (
        "synced"
        if drive_file
        and not drive_file.is_deleted
        and drive_file.drive_file_id
        and not drive_file.drive_file_id.startswith(("local_", "seed_"))
        else "failed"
    )
    return serialized


def _safe_filename(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value)[:80] or "client"


def register_money_document_body(payload, scoped_client: str, db: Session):
    """Body of register_money_document after `scoped_client = _resolve_client_scope(...)`."""
    if payload.drive_file_id:
        existing = (
            db.query(MoneyDocument)
            .filter(MoneyDocument.client_id == scoped_client, MoneyDocument.drive_file_id == payload.drive_file_id)
            .first()
        )
        if existing:
            return {
                "id": existing.id, "client_id": existing.client_id, "filename": existing.filename,
                "amount": from_cents(existing.amount_cents), "date": existing.date, "vendor": existing.vendor,
            }
    doc = MoneyDocument(
        client_id=scoped_client,
        drive_file_id=payload.drive_file_id,
        filename=payload.filename,
        document_type=payload.document_type,
        vendor=payload.vendor,
        date=payload.date,
        amount_cents=_cents(payload.amount, "amount"),
        currency=payload.currency.upper(),
        month=payload.month or (payload.date[:7] if len(payload.date) >= 7 else ""),
        file_url=payload.file_url,
    )
    db.add(doc)
    db.commit()
    run_reconciliation_checks(db, scoped_client, month=doc.month or None)
    return {
        "id": doc.id, "client_id": doc.client_id, "filename": doc.filename,
        "amount": from_cents(doc.amount_cents), "date": doc.date, "vendor": doc.vendor,
    }


def _outstanding_lines(txs: list[Any], limit: int, total: int) -> str:
    lines = [
        f"{t.date} · {t.description[:60]} ({from_cents(int(t.amount_out_cents) - int(t.explained_amount_cents))} missing)"
        for t in txs[:limit]
    ]
    more = f" (+{total - len(lines)} more)" if total > len(lines) else ""
    return "; ".join(lines) + more


def _num(value: Any) -> Any:
    """'1234.50' (string from from_cents) -> 1234.5 so Excel can sum it."""
    try:
        return float(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return value


def _add_sheet_rows(ws, header: list[str], rows: list[list[Any]], money_cols: frozenset[int] = frozenset()) -> None:
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append([_num(v) if i in money_cols else v for i, v in enumerate(row)])
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"  # never let bank text run as an Excel formula
            elif (cell.column - 1) in money_cols and isinstance(cell.value, (int, float)):
                cell.number_format = "#,##0.00"
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions
    for idx, col in enumerate(ws.columns, start=1):
        longest = max((len(str(c.value)) for c in col if c.value is not None), default=8)
        ws.column_dimensions[get_column_letter(idx)].width = min(max(10, longest + 2), 60)


def _build_pdf(lines: list[str]) -> bytes:
    """Minimal multi-page PDF: wraps long lines, paginates, keeps ä ö ü ß € (WinAnsi)."""
    page_w, page_h, margin, size, leading = 612, 792, 40, 9, 12
    wrapped: list[str] = []
    for ln in lines:
        wrapped.extend(textwrap.wrap(ln, 92, break_long_words=True, replace_whitespace=False) or [""])
    per_page = (page_h - 2 * margin) // leading
    pages = [wrapped[i:i + per_page] for i in range(0, len(wrapped), per_page)] or [[]]

    def esc(text: str) -> bytes:
        text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return text.encode("cp1252", errors="replace")

    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"]
    kids: list[str] = []
    for n, page_lines in enumerate(pages, start=1):
        page_id = 4 + 2 * (n - 1)
        content_id = page_id + 1
        kids.append(f"{page_id} 0 R")
        body = [f"BT /F1 {size} Tf {leading} TL {margin} {page_h - margin} Td".encode()]
        for ln in page_lines:
            body.append(b"(" + esc(ln) + b") Tj T*")
        body.append(b"ET")
        body.append(f"BT /F1 8 Tf {margin} 20 Td (Page {n} / {len(pages)}) Tj ET".encode())
        stream = b"\n".join(body)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w} {page_h}] /Contents {content_id} 0 R "
            f"/Resources << /Font << /F1 3 0 R >> >> >>".encode()
        )
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()

    pdf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(pdf)
    pdf += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        pdf += f"{off:010d} 00000 n \n".encode()
    pdf += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(pdf)




def _resolve_client_scope(
    requested_client_id: str,
    current_client: ClientAccount | None,
    staff: dict[str, Any] | None,
) -> str:
    """Clients are restricted to their own folder; authenticated staff may select a client."""
    if current_client is not None:
        return current_client.client_folder
    if staff is None:
        raise HTTPException(401, "Authentication is required.")
    if not requested_client_id:
        raise HTTPException(400, "client_id is required.")
    return requested_client_id


def _optional_staff(
    credentials: HTTPAuthorizationCredentials | None = Security(security),
    db: Session = Depends(get_db),
) -> dict[str, Any] | None:
    if not credentials or not credentials.credentials:
        return None
    claims = decode_token(credentials.credentials)
    if not claims or claims.get("role") == "client":
        return None
    return require_staff(credentials, db)


@router.get("/saved-accounts")
def get_saved_accounts(
    client_id: str = Query(...),
    current_client: ClientAccount | None = Depends(get_current_client),
    staff: dict[str, Any] | None = Depends(_optional_staff),
    db: Session = Depends(get_db),
):
    scoped_client = _resolve_client_scope(client_id, current_client, staff)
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
    staff: dict[str, Any] | None = Depends(_optional_staff),
    db: Session = Depends(get_db),
):
    """Step 2 -> Step 3: Check exact-file duplicates and extract preview rows."""
    scoped_client = _resolve_client_scope(client_id, current_client, staff)
    filename = os.path.basename(file.filename or "statement.pdf")
    file_bytes = file.file.read()
    if not file_bytes:
        raise HTTPException(400, "Uploaded file is empty.")

    file_hash = compute_file_hash(file_bytes)
    dup = find_duplicate_statement(db, scoped_client, file_hash)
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
    staff: dict[str, Any] | None = Depends(_optional_staff),
    db: Session = Depends(get_db),
):
    scoped_client = _resolve_client_scope(client_id, current_client, staff)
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
    dup = find_duplicate_statement(db, scoped_client, file_hash)
    if dup is not None and not replace_flag:
        raise HTTPException(409, f"This statement for {normalize_iban(iban) or custodian} / {month} is already uploaded.")

    file_uuid = uuid.uuid4()
    file_uuid_str = str(file_uuid)
    drive_folder_id = ""
    parsed_year = int(month[:4]) if re.match(r"^\d{4}-\d{2}$", month) else datetime.utcnow().year
    parsed_month = int(month[5:7]) if re.match(r"^\d{4}-\d{2}$", month) else datetime.utcnow().month

    try:
        from ..drive_service import drive
        folder_parts = ["clientauth", scoped_client, str(parsed_year), "Accounting", f"{parsed_month:02d}"]
        if filename.lower().endswith(".csv"):
            folder_parts.append("00_CSV")
        drive_folder_id = drive.ensure_path(folder_parts)
        drive_id = drive.upload(
            folder_id=drive_folder_id,
            filename=filename,
            fileobj=io.BytesIO(file_bytes),
            mime=file.content_type or "application/pdf",
            size=len(file_bytes),
        )
        if not drive_id:
            raise RuntimeError("Google Drive returned no file ID.")
        logger.info(
            "Google Drive upload complete for statement %s (client=%s, folder=%s, file_id=%s)",
            filename,
            scoped_client,
            drive_folder_id,
            drive_id,
        )
    except Exception as exc:
        logger.exception(
            "Google Drive upload failed for statement %s (client=%s)",
            filename,
            scoped_client,
        )
        raise HTTPException(
            status_code=503,
            detail="Google Drive upload failed. The statement was not saved; please retry.",
        ) from exc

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
        drive_file_id=drive_id,
        drive_folder_id=drive_folder_id,
        uploaded_by=uploaded_by or "client",
    )
    db.add(drive_row)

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
        db.rollback()
        persisted_statement = db.query(MoneyStatement).filter(
            MoneyStatement.drive_file_id == file_uuid_str
        ).first()
        if persisted_statement is None:
            try:
                from ..drive_service import drive
                drive.trash(drive_id)
            except Exception:
                logger.exception(
                    "Could not remove Drive file after statement database save failed (client=%s, file_id=%s)",
                    scoped_client,
                    drive_id,
                )
        msg = str(val_err)
        if msg.startswith("DUPLICATE_STATEMENT:"):
            raise HTTPException(409, msg.split(":", 2)[-1])
        raise HTTPException(422, msg)
    except Exception as exc:
        db.rollback()
        persisted_statement = db.query(MoneyStatement).filter(
            MoneyStatement.drive_file_id == file_uuid_str
        ).first()
        if persisted_statement is None:
            try:
                from ..drive_service import drive
                drive.trash(drive_id)
            except Exception:
                logger.exception(
                    "Could not remove Drive file after statement database save failed (client=%s, file_id=%s)",
                    scoped_client,
                    drive_id,
                )
        logger.exception(
            "Statement database save failed after Drive upload (client=%s, file_id=%s)",
            scoped_client,
            drive_id,
        )
        raise HTTPException(
            status_code=500,
            detail="The file reached Google Drive, but its statement record could not be saved.",
        ) from exc

    statement = db.query(MoneyStatement).filter(MoneyStatement.id == result["id"]).first()
    if statement is not None and db.query(ClientAccount).filter(
        ClientAccount.client_folder == scoped_client
    ).first():
        account_record_id = ""
        if stype == "bank":
            account_records = (
                db.query(ClientAreaRecord)
                .filter(
                    ClientAreaRecord.client_folder == scoped_client,
                    ClientAreaRecord.area == "fibu",
                    ClientAreaRecord.record_type == "bank_account",
                )
                .all()
            )
            account_record = next(
                (
                    row for row in account_records
                    if (row.data or {}).get("money_account_id") == statement.account_id
                ),
                None,
            )
            if account_record:
                account_record_id = str(account_record.id)
        db.add(
            ClientAreaRecord(
                client_folder=scoped_client,
                area="fibu",
                record_type="bookkeeping_submission",
                status="submitted",
                data={
                    "period": month,
                    "account_id": account_record_id,
                    "document_group": "bank_statement" if stype == "bank" else "cash_statement",
                    "file_id": file_uuid_str,
                    "file_hash": statement.file_hash,
                    "file_name": filename,
                    "drive_path": f"FiBu/{'Bank' if stype == 'bank' else 'Kasse'}/{month}/",
                },
            )
        )
        db.commit()

    from app.ws_events import publish_event
    publish_event("files_updated", client_folder=scoped_client, extra={"action": "upload"})
    publish_event("money_tracking_updated", client_folder=scoped_client)

    return {"statement": {**result, "drive_sync_status": "synced"}}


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
    staff: dict[str, Any] | None = Depends(_optional_staff),
    db: Session = Depends(get_db),
):
    scoped_client = _resolve_client_scope(payload.client_id, current_client, staff)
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
    staff: dict[str, Any] | None = Depends(_optional_staff),
    db: Session = Depends(get_db),
):
    scoped_client = _resolve_client_scope(client_id, current_client, staff)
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
    reportable_statement_ids = [
        s.id for s in statements if s.type != "bank" or not s.iban_mismatch
    ]
    if reportable_statement_ids:
        tx_q = tx_q.filter(MoneyTransaction.statement_id.in_(reportable_statement_ids))
    else:
        tx_q = tx_q.filter(MoneyTransaction.id == "__none__")
    alerts = alert_q.order_by(MoneyAlert.created_at.desc()).all()
    needed_txs = tx_q.order_by(MoneyTransaction.date.desc()).all()

    accounts = db.query(MoneyAccount).filter(MoneyAccount.client_id == scoped_client, MoneyAccount.active.is_(True)).all()
    received_account_ids = {
        s.account_id for s in statements
        if s.account_id and (s.type != "bank" or not s.iban_mismatch)
    }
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
        "statements": [_serialize_statement_with_drive_status(db, s) for s in statements],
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


@router.get("/admin/clients", dependencies=[Depends(require_staff)])
def list_admin_money_clients(
    month: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Client-wise health summary (5 states) for Admin Money Tracking master table."""
    month_filter = month if month and month != "all" else None

    folders: dict[str, str] = {c.client_folder: c.company_name for c in db.query(ClientAccount).all()}
    for (cid,) in db.query(MoneyStatement.client_id).distinct().all():
        folders.setdefault(cid, cid)
    for (client_folder,) in (
        db.query(ClientAreaRecord.client_folder)
        .filter(ClientAreaRecord.area == "fibu")
        .distinct()
        .all()
    ):
        folders.setdefault(client_folder, client_folder)

    accounts: dict[str, list[Any]] = defaultdict(list)
    for a in db.query(MoneyAccount).filter(MoneyAccount.active.is_(True)).all():
        accounts[a.client_id].append(a)

    statements: dict[str, list[Any]] = defaultdict(list)  # all months, newest first
    for s in db.query(MoneyStatement).order_by(MoneyStatement.created_at.desc()).all():
        statements[s.client_id].append(s)

    bookkeeping_activity: dict[str, dict[str, Any]] = {}
    seen_submission_keys: dict[str, set[str]] = defaultdict(set)
    activity_records = (
        db.query(ClientAreaRecord)
        .filter(
            ClientAreaRecord.area == "fibu",
            ClientAreaRecord.record_type.in_(("bank_account", "bookkeeping_submission")),
        )
        .all()
    )
    for record in activity_records:
        activity = bookkeeping_activity.setdefault(
            record.client_folder,
            {"submissions_count": 0, "latest_update_at": ""},
        )
        updated_at = record.updated_at.isoformat() if record.updated_at else ""
        if updated_at > activity["latest_update_at"]:
            activity["latest_update_at"] = updated_at
        if record.record_type != "bookkeeping_submission":
            continue

        data = record.data or {}
        group = str(data.get("document_group") or record.record_type)
        period = str(data.get("period") or "")
        aliases: set[str] = set()
        if group in {"bank_month_submitted", "cash_month_submitted"}:
            aliases.add(f"{group}|{period}")
        else:
            file_id = str(data.get("file_id") or "").strip()
            file_name = str(data.get("file_name") or "").strip().casefold()
            if file_id:
                aliases.add(f"{group}|id:{file_id}")
            if file_name:
                aliases.add(f"{group}|name:{file_name}|{period}")
        if not aliases:
            aliases.add(f"record:{record.id}")
        known_aliases = seen_submission_keys[record.client_folder]
        if aliases.isdisjoint(known_aliases):
            activity["submissions_count"] += 1
        known_aliases.update(aliases)

    tx_q = db.query(MoneyTransaction)
    alert_q = db.query(MoneyAlert).filter(MoneyAlert.resolved.is_(False))
    if month_filter:
        tx_q = tx_q.join(
            MoneyStatement,
            and_(
                MoneyTransaction.statement_id == MoneyStatement.id,
                MoneyStatement.client_id == MoneyTransaction.client_id,
            ),
        ).filter(MoneyStatement.month == month_filter)
        alert_q = alert_q.filter(MoneyAlert.month == month_filter)
    transactions: dict[str, list[Any]] = defaultdict(list)
    for t in tx_q.all():
        transactions[t.client_id].append(t)
    alerts: dict[str, list[Any]] = defaultdict(list)
    for al in alert_q.all():
        alerts[al.client_id].append(al)

    result: list[dict[str, Any]] = []
    for folder, company_name in sorted(folders.items()):
        accts = accounts.get(folder, [])
        all_stmts = statements.get(folder, [])
        stmts = [s for s in all_stmts if not month_filter or s.month == month_filter]
        txs = transactions.get(folder, [])
        excluded_stmts = [s for s in stmts if s.type == "bank" and s.iban_mismatch]
        excluded_stmt_ids = {s.id for s in excluded_stmts}
        excluded_txs = [t for t in txs if t.statement_id in excluded_stmt_ids]
        reportable_stmt_ids = {s.id for s in stmts if s.id not in excluded_stmt_ids}
        reportable_txs = [t for t in txs if t.statement_id in reportable_stmt_ids]
        open_alerts = alerts.get(folder, [])

        health = compute_client_health(
            statements=stmts,
            transactions=txs,
            alerts=open_alerts,
            saved_accounts_count=len(accts),
            month_statements_count=len(stmts) if month_filter else None,
        )

        total_in = sum(int(t.amount_in_cents) for t in reportable_txs)
        total_out = sum(int(t.amount_out_cents) for t in reportable_txs)
        explained = sum(min(int(t.amount_out_cents), int(t.explained_amount_cents)) for t in reportable_txs if t.amount_out_cents > 0)
        unexplained = max(0, total_out - explained)
        documented_pct = round((explained / total_out) * 100, 1) if total_out > 0 else (100.0 if reportable_stmt_ids else 0.0)
        last_upload = all_stmts[0].created_at.isoformat() if all_stmts and all_stmts[0].created_at else ""
        activity = bookkeeping_activity.get(folder, {})
        latest_updates = [value for value in (last_upload, activity.get("latest_update_at", "")) if value]

        result.append({
            "client_id": folder,
            "company_name": company_name,
            "health": health,
            "accounts_count": len(accts),
            "bank_accounts_count": sum(1 for account in accts if account.type == "bank"),
            "cash_accounts_count": sum(1 for account in accts if account.type == "cash"),
            "expected_statements": len(accts),
            "statements_count": len(stmts),
            "bank_statements_count": sum(1 for statement in stmts if statement.type == "bank"),
            "cash_statements_count": sum(1 for statement in stmts if statement.type == "cash"),
            "transactions_count": len(reportable_txs),
            "bookkeeping_submissions_count": activity.get("submissions_count", 0),
            "excluded_iban_mismatch_statements_count": len(excluded_stmts),
            "excluded_iban_mismatch_transactions_count": len(excluded_txs),
            "excluded_iban_mismatch_total_in": from_cents(sum(int(t.amount_in_cents) for t in excluded_txs)),
            "excluded_iban_mismatch_total_out": from_cents(sum(int(t.amount_out_cents) for t in excluded_txs)),
            "open_alerts": len(open_alerts),
            "total_in": from_cents(total_in),
            "total_out": from_cents(total_out),
            "documented": from_cents(explained),
            "documented_pct": documented_pct,
            "unexplained": from_cents(unexplained),
            "unexplained_cents": unexplained,
            "currency": stmts[0].currency if stmts else (accts[0].currency if accts else "EUR"),
            "last_upload_at": last_upload,
            "latest_bookkeeping_update_at": max(latest_updates) if latest_updates else "",
        })

    priority = {"critical": 0, "needs_attention": 1, "waiting": 2, "no_data": 3, "healthy": 4}
    result.sort(key=lambda r: (priority.get(r["health"], 5), -r["open_alerts"], -r["unexplained_cents"]))
    return {"clients": result}



@router.get("/admin/client/{client_id}", dependencies=[Depends(require_staff)])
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

    excluded_stmts = [s for s in statements if s.type == "bank" and s.iban_mismatch]
    excluded_stmt_ids = {s.id for s in excluded_stmts}
    excluded_transactions = [t for t in transactions if t.statement_id in excluded_stmt_ids]
    reportable_transactions = [t for t in transactions if t.statement_id not in excluded_stmt_ids]
    total_in_cents = sum(int(t.amount_in_cents) for t in reportable_transactions)
    total_out_cents = sum(int(t.amount_out_cents) for t in reportable_transactions)
    documented_cents = sum(
        min(int(t.amount_out_cents), int(t.explained_amount_cents))
        for t in reportable_transactions
        if t.amount_out_cents > 0
    )
    unexplained_cents = max(0, total_out_cents - documented_cents)
    reportable_stmt_ids = {s.id for s in statements if s.id not in excluded_stmt_ids}
    progress_pct = round((documented_cents / total_out_cents) * 100, 1) if total_out_cents > 0 else (100.0 if reportable_stmt_ids else 0.0)
    currency = statements[0].currency if statements else (accounts[0].currency if accounts else "EUR")
    health = compute_client_health(statements, transactions, alerts, saved_accounts_count=len(accounts))

    # Monthly flow & top counterparties for Overview tab
    monthly_flow_map: dict[str, dict[str, int]] = {}
    for s in all_client_stmts:
        if s.type == "bank" and s.iban_mismatch:
            continue
        bucket = monthly_flow_map.setdefault(s.month, {"in": 0, "out": 0})
        bucket["in"] += int(s.total_in_cents)
        bucket["out"] += int(s.total_out_cents)
    monthly_flow = [
        {"month": m, "total_in": from_cents(v["in"]), "total_out": from_cents(v["out"])}
        for m, v in sorted(monthly_flow_map.items())
    ]

    cp_totals: dict[str, int] = {}
    for t in reportable_transactions:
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
        "excluded_iban_mismatch": {
            "statements_count": len(excluded_stmts),
            "transactions_count": len(excluded_transactions),
            "total_in": from_cents(sum(int(t.amount_in_cents) for t in excluded_transactions)),
            "total_out": from_cents(sum(int(t.amount_out_cents) for t in excluded_transactions)),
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
        "statements": [_serialize_statement_with_drive_status(db, s) for s in statements],
        "all_months": sorted({s.month for s in all_client_stmts if s.month}),
        "monthly_flow": monthly_flow,
        "top_counterparties": top_counterparties,
        "transactions": [
            {
                "id": t.id,
                "statement_id": t.statement_id,
                "statement_file_url": stmt_map[t.statement_id].file_url if t.statement_id in stmt_map else "",
                "statement_filename": stmt_map[t.statement_id].filename if t.statement_id in stmt_map else "",
                "iban_mismatch": bool(stmt_map[t.statement_id].iban_mismatch) if t.statement_id in stmt_map else False,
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
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    if not payload.note.strip():
        raise HTTPException(400, "A note is required to mark a transaction as explained.")
    tx = db.get(MoneyTransaction, tx_id)
    if not tx:
        raise HTTPException(404, "Transaction not found.")
    if tx.amount_out_cents <= 0:
        raise HTTPException(422, "Only outgoing expense transactions can be marked as explained.")
    statement = db.get(MoneyStatement, tx.statement_id)
    if statement and statement.type == "bank" and statement.iban_mismatch:
        raise HTTPException(422, "This transaction is from an IBAN-mismatched statement and is excluded from account reconciliation.")

    before = {"status": tx.status, "explained_amount": from_cents(tx.explained_amount_cents), "note": tx.note}
    tx.explained_amount_cents = max(int(tx.amount_out_cents), int(tx.amount_in_cents))
    tx.status = "matched"
    tx.note = payload.note.strip()

    db.add(MoneyAuditLog(
        client_id=tx.client_id,
        actor_role="admin",
        actor_name=_actor_name(staff, payload.actor_name),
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
    staff: dict[str, Any] = Depends(require_staff),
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

    new_in = _cents(payload.amount_in, "money in") if payload.amount_in is not None else int(tx.amount_in_cents)
    new_out = _cents(payload.amount_out, "money out") if payload.amount_out is not None else int(tx.amount_out_cents)
    amounts_changed = new_in != int(tx.amount_in_cents) or new_out != int(tx.amount_out_cents)
    if amounts_changed and new_in > 0 and new_out > 0:
        raise HTTPException(422, "A row cannot have both money in and money out.")

    if payload.date is not None:
        tx.date = payload.date.strip()[:20]
    if payload.description is not None:
        tx.description = payload.description.strip()[:480]
    tx.amount_in_cents = new_in
    tx.amount_out_cents = new_out

    after = {
        "date": tx.date,
        "description": tx.description,
        "amount_in": from_cents(tx.amount_in_cents),
        "amount_out": from_cents(tx.amount_out_cents),
    }
    if after == before:  # nothing changed: no audit noise, no reconciliation run
        return {"ok": True, "changed": False}

    db.add(MoneyAuditLog(
        client_id=tx.client_id,
        actor_role="admin",
        actor_name=_actor_name(staff, payload.actor_name),
        action="edit_transaction",
        target_type="transaction",
        target_id=tx.id,
        note="Edited extracted transaction row",
        before=before,
        after=after,
    ))
    stmt = db.get(MoneyStatement, tx.statement_id)
    if stmt is not None:
        stmt_txs = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == stmt.id).all()
        stmt.total_in_cents = sum(int(t.amount_in_cents) for t in stmt_txs)
        stmt.total_out_cents = sum(int(t.amount_out_cents) for t in stmt_txs)
        if stmt_txs:
            expected_closing = int(stmt.opening_balance_cents) + stmt.total_in_cents - stmt.total_out_cents
            stmt.balance_diff_cents = int(stmt.closing_balance_cents) - expected_closing
            stmt.balance_status = "verified" if stmt.balance_diff_cents == 0 else "mismatch"
            stmt.status = (
                "Needs attention"
                if (stmt.balance_status == "mismatch" or stmt.iban_mismatch or bool((stmt.client_note or "").strip()))
                else "Verified"
            )
    db.commit()

    run_reconciliation_checks(db, tx.client_id, month=stmt.month if stmt else None)
    return {"ok": True, "changed": True}



class ManualMatchIn(BaseModel):
    document_id: str
    matched_amount: str | None = None
    actor_name: str = "Admin"



@router.post("/admin/transactions/{tx_id}/match")
def manual_match_transaction(
    tx_id: str,
    payload: ManualMatchIn,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    tx = db.get(MoneyTransaction, tx_id)
    doc = db.get(MoneyDocument, payload.document_id)
    if not tx or not doc:
        raise HTTPException(404, "Transaction or document not found.")
    if tx.client_id != doc.client_id:
        raise HTTPException(403, "Cannot match documents across different clients.")
    if tx.amount_out_cents <= 0:
        raise HTTPException(422, "Only outgoing expense transactions can be matched with receipts.")
    statement = db.get(MoneyStatement, tx.statement_id)
    if statement and statement.type == "bank" and statement.iban_mismatch:
        raise HTTPException(422, "This transaction is from an IBAN-mismatched statement and is excluded from account matching.")

    amt_cents = _cents(payload.matched_amount, "matched amount") if payload.matched_amount else min(int(tx.amount_out_cents), int(doc.amount_cents))
    if amt_cents <= 0:
        amt_cents = int(tx.amount_out_cents) or int(doc.amount_cents)

    existing = (
        db.query(MoneyMatch)
        .filter(MoneyMatch.transaction_id == tx.id, MoneyMatch.document_id == doc.id)
        .first()
    )
    if existing is not None and existing.status == "confirmed":
        raise HTTPException(409, "This document is already linked to this transaction.")

    already_used = (
        db.query(func.coalesce(func.sum(MoneyMatch.matched_amount_cents), 0))
        .filter(MoneyMatch.document_id == doc.id, MoneyMatch.status == "confirmed")
        .scalar()
    )
    remaining = int(doc.amount_cents) - int(already_used or 0)
    if amt_cents > remaining:
        raise HTTPException(422, f"This document only has {from_cents(max(0, remaining))} left to allocate.")

    if existing is not None:  # promote a suggested/rejected row instead of adding a duplicate
        existing.matched_amount_cents = amt_cents
        existing.match_type = "manual"
        existing.status = "confirmed"
        existing.score = 100
        existing.matched_by = "admin"
    else:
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
        actor_name=_actor_name(staff, payload.actor_name),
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
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    m = db.get(MoneyMatch, match_id)
    if not m:
        raise HTTPException(404, "Match not found.")
    dec = payload.decision.strip().lower()
    if dec not in ("confirm", "reject"):
        raise HTTPException(400, "Decision must be 'confirm' or 'reject'.")
    if m.status != "suggested":
        raise HTTPException(409, f"This match is already {m.status}.")
    tx = db.get(MoneyTransaction, m.transaction_id)
    statement = db.get(MoneyStatement, tx.statement_id) if tx else None
    if dec == "confirm" and (
        not tx
        or tx.amount_out_cents <= 0
        or (statement and statement.type == "bank" and statement.iban_mismatch)
    ):
        raise HTTPException(422, "This suggested match cannot be applied to an excluded or non-expense transaction.")
    before = {"status": m.status}
    m.status = "confirmed" if dec == "confirm" else "rejected"
    m.matched_by = "admin"
    db.add(MoneyAuditLog(
        client_id=m.client_id,
        actor_role="admin",
        actor_name=_actor_name(staff, payload.actor_name),
        action=f"suggested_match_{dec}",
        target_type="match",
        target_id=m.id,
        note=f"{dec.title()}ed suggested match (score {m.score}%)",
        before=before,
        after={"status": m.status},
    ))
    db.commit()
    run_reconciliation_checks(db, m.client_id, month=statement.month if statement else None)
    return {"ok": True, "status": m.status}



class RequestDocIn(BaseModel):
    actor_name: str = "Admin"
    note: str = ""



@router.post("/admin/alerts/{alert_id}/request-document")
def request_missing_document(
    alert_id: str,
    payload: RequestDocIn,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    alert = db.get(MoneyAlert, alert_id)
    if not alert:
        raise HTTPException(404, "Alert not found.")

    count = 0
    if alert.type in STATEMENT_ALERT_TYPES:
        # the button says "Request corrected statement", so do not ask for receipts
        msg = payload.note.strip() or f"Please upload a corrected statement. {alert.message}"
    else:
        q = db.query(MoneyTransaction).join(
            MoneyStatement,
            and_(
                MoneyTransaction.statement_id == MoneyStatement.id,
                MoneyTransaction.client_id == MoneyStatement.client_id,
            ),
        ).filter(
            MoneyTransaction.client_id == alert.client_id,
            MoneyTransaction.amount_out_cents > 0,
            MoneyTransaction.status.in_(["unmatched", "partial"]),
            MoneyStatement.iban_mismatch.is_(False),
        )
        if alert.transaction_id:
            q = q.filter(MoneyTransaction.id == alert.transaction_id)
        elif alert.statement_id:
            q = q.filter(MoneyTransaction.statement_id == alert.statement_id)
        elif alert.month:
            q = q.filter(MoneyStatement.month == alert.month)
        count = q.count()
        rows = q.order_by(MoneyTransaction.date.desc()).limit(10).all()
        msg = payload.note.strip() or (
            "Please upload receipts for: " + _outstanding_lines(rows, 10, count) if rows else alert.message
        )

    db.add(MoneyAuditLog(
        client_id=alert.client_id,
        actor_role="admin",
        actor_name=_actor_name(staff, payload.actor_name),
        action="request_missing_document",
        target_type="alert",
        target_id=alert.id,
        note=msg[:490],
    ))
    db.commit()
    return {"ok": True, "message_sent": msg, "transactions_count": count}



class BulkRequestIn(BaseModel):
    client_id: str
    transaction_ids: list[str]
    actor_name: str = "Admin"
    note: str = ""



@router.post("/admin/transactions/bulk-request")
def bulk_request_missing_documents(
    payload: BulkRequestIn,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    ids = list(dict.fromkeys(payload.transaction_ids))[:500]  # de-duplicate, cap
    txs = db.query(MoneyTransaction).filter(
        MoneyTransaction.client_id == payload.client_id,
        MoneyTransaction.id.in_(ids),
    ).all()
    if not txs:
        raise HTTPException(404, "No matching transactions selected.")
    stmt_ids = {t.statement_id for t in txs}
    statements = {
        stmt.id: stmt
        for stmt in db.query(MoneyStatement).filter(MoneyStatement.id.in_(stmt_ids)).all()
    }
    outstanding = []
    for tx in txs:
        stmt = statements.get(tx.statement_id)
        if (
            int(tx.amount_out_cents) > 0
            and int(tx.amount_out_cents) - int(tx.explained_amount_cents) > 0
            and not (stmt and stmt.type == "bank" and stmt.iban_mismatch)
        ):
            outstanding.append(tx)
    if not outstanding:
        raise HTTPException(409, "All selected transactions already have receipts or explanations.")
    outstanding.sort(key=lambda t: t.date, reverse=True)

    msg = payload.note.strip() or (
        "Missing documents requested for: " + _outstanding_lines(outstanding, 10, len(outstanding))
    )
    db.add(MoneyAuditLog(
        client_id=payload.client_id,
        actor_role="admin",
        actor_name=_actor_name(staff, payload.actor_name),
        action="bulk_request_documents",
        target_type="transaction_batch",
        target_id=f"{len(outstanding)}_items",
        note=msg[:490],
    ))
    db.commit()
    return {"ok": True, "message_sent": msg, "count": len(outstanding), "skipped": len(txs) - len(outstanding)}



@router.get("/admin/client/{client_id}/export.xlsx", dependencies=[Depends(require_staff)])
def export_client_money_xlsx(
    client_id: str,
    month: str | None = Query(None),
    db: Session = Depends(get_db),
):
    import openpyxl

    detail = get_admin_client_money_detail(  # noqa: F821  (existing function in the router)
        client_id=client_id, month=month, iban=None, stmt_type=None, status=None, db=db
    )
    wb = openpyxl.Workbook()

    ws = wb.active
    ws.title = "Summary"
    s = detail["summary"]
    _add_sheet_rows(
        ws,
        ["Item", "Value"],
        [
            ["Client", client_id], ["Currency", detail["currency"]],
            ["Total In", _num(s["total_in"])], ["Total Out", _num(s["total_out"])],
            ["Documented", _num(s["documented"])], ["Unexplained", _num(s["unexplained"])],
            ["Progress %", s["progress_pct"]],
        ],
    )

    _add_sheet_rows(
        wb.create_sheet("Statements"),
        ["Type", "Bank / Cash Method", "IBAN / Custodian", "Month", "Currency", "Opening", "Closing",
         "Total In", "Total Out", "Balance Status", "Diff", "Source", "Status"],
        [
            [st["type"], st["bank_name"] or st["cash_method"], st["iban"] or st["custodian"], st["month"],
             st["currency"], st["opening_balance"], st["closing_balance"], st["total_in"], st["total_out"],
             st["balance_status"], st["balance_diff"], st["source"], st["status"]]
            for st in detail["statements"]
        ],
        money_cols=frozenset({5, 6, 7, 8, 10}),
    )

    _add_sheet_rows(
        wb.create_sheet("Transactions"),
        ["Date", "Description", "Amount In", "Amount Out", "Matched", "Difference", "Status", "Note",
         "Counterparty", "Currency"],
        [
            [t["date"], t["description"], t["amount_in"], t["amount_out"], t["matched_amount"],
             t["difference"], t["status"], t["note"], t["counterparty"], t["currency"]]
            for t in detail["transactions"]
        ],
        money_cols=frozenset({2, 3, 4, 5}),
    )

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    filename = f"{_safe_filename(client_id)}_MoneyTracking_{_safe_filename(month or 'all')}.xlsx"
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )



@router.get("/admin/client/{client_id}/export.pdf", dependencies=[Depends(require_staff)])
def export_client_money_pdf(
    client_id: str,
    month: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Reconciliation report: every open alert and every unmatched/partial row, paginated."""
    detail = get_admin_client_money_detail(  # noqa: F821  (existing function in the router)
        client_id=client_id, month=month, iban=None, stmt_type=None, status=None, db=db
    )
    s = detail["summary"]
    open_tx = [t for t in detail["transactions"] if t["status"] in ("unmatched", "partial")]
    max_tx = 400
    lines = [
        f"FinTax Reconciliation Report - {client_id} ({month or 'All Months'})",
        f"Health: {detail['health']} | Currency: {detail['currency']}",
        f"Total In: {s['total_in']} | Total Out: {s['total_out']}",
        f"Documented: {s['documented']} ({s['progress_pct']}%) | Unexplained: {s['unexplained']}",
        f"Statements: {len(detail['statements'])} | Transactions: {len(detail['transactions'])} | Alerts: {len(detail['alerts'])}",
        "",
        "--- ALERTS ---",
        *[f"[{a['severity'].upper()}] {a['message']}" for a in detail["alerts"] if not a["resolved"]],
        "",
        f"--- UNMATCHED / PARTIAL TRANSACTIONS ({len(open_tx)}) ---",
        *[f"{t['date']} | {t['description']} | Out: {t['amount_out']} | Diff: {t['difference']}" for t in open_tx[:max_tx]],
    ]
    if len(open_tx) > max_tx:
        lines.append(f"... and {len(open_tx) - max_tx} more rows. See the Excel export for the full list.")

    filename = f"{_safe_filename(client_id)}_Reconciliation_{_safe_filename(month or 'all')}.pdf"
    return StreamingResponse(
        io.BytesIO(_build_pdf(lines)),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

