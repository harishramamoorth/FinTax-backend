"""
FastAPI router for FinTax Money Tracking (Client 3-Step Upload + Admin Master-Detail Reconciliation).
"""

from __future__ import annotations
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from sqlalchemy import and_, func
import textwrap

import hashlib
import io
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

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
    clean_counterparty_label,
    create_statement_from_upload,
    extract_transactions_from_file,
    find_duplicate_statement,
    from_cents,
    looks_like_bank_statement,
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


def _accounts_with_recorded_cash_activity(
    accounts: list[Any],
    statements: list[Any],
    bookkeeping_records: list[Any],
) -> list[Any]:
    cash_account_ids = {
        statement.account_id
        for statement in statements
        if statement.type == "cash" and statement.account_id
    }
    cash_account_keys: set[tuple[str, str]] = set()
    for statement in statements:
        if statement.type == "cash" and not statement.account_id:
            method = (statement.cash_method or "").strip().casefold()
            custodian = (statement.custodian or "").strip().casefold()
            if method or custodian:
                cash_account_keys.add((method, custodian))

    for record in bookkeeping_records:
        if record.status == "draft":
            continue
        data = record.data or {}
        if data.get("document_group") == "cash_entry":
            account_id = str(data.get("money_account_id") or "").strip()
            if account_id:
                cash_account_ids.add(account_id)

    return [
        account
        for account in accounts
        if account.type != "cash"
        or account.id in cash_account_ids
        or (
            (account.cash_method or "").strip().casefold()
            or (account.custodian or "").strip().casefold()
        ) and (
            (account.cash_method or "").strip().casefold(),
            (account.custodian or "").strip().casefold(),
        ) in cash_account_keys
    ]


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
    if looks_like_bank_statement("", payload.filename or "") or "statement" in (payload.document_type or "").lower():
        raise HTTPException(422, "Bank or cash statements must be uploaded as statements, not registered as receipts.")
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


def _sanitize_export_text(value: Any) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f\ufffd]+", " ", str(value or ""))
    # Remove OCR placeholders and decorative separators not supported by the PDF's WinAnsi font.
    cleaned = re.sub(r"\?{2,}", " ", cleaned)
    cleaned = re.sub(r"[-_=*~|]{3,}", " ", cleaned)
    cleaned = re.sub(r"[\u2500-\u259f]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _dedup_reference_text(payee: Any, description: Any) -> str:
    """Clean reference text without repeating the payee name or duplicate clauses."""
    p = _sanitize_export_text(payee)
    d = _sanitize_export_text(description)
    if not d:
        return ""
    if p and d.lower() == p.lower():
        return ""
    if p and d.lower().startswith(p.lower()):
        trimmed = d[len(p):].lstrip(" -·:,|/")
        if trimmed:
            d = trimmed
    # Collapse repeated adjacent chunks separated by pipes/slashes/double spaces
    parts = [part.strip() for part in re.split(r"\s+\|\s+|\s+—\s+", d) if part.strip()]
    seen: list[str] = []
    for part in parts:
        if not any(part.lower() == s.lower() for s in seen):
            seen.append(part)
    return " · ".join(seen) if seen else d


def _add_sheet_rows(
    ws,
    header: list[str],
    rows: list[list[Any]],
    money_cols: frozenset[int] = frozenset(),
    sum_cols: frozenset[int] = frozenset(),
    status_cols: frozenset[int] = frozenset(),
) -> None:
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    total_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    green_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    red_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    amber_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    thin_side = Side(border_style="thin", color="CBD5E1")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    ws.append(header)
    ws.row_dimensions[1].height = 24
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center", horizontal="left")
        cell.border = cell_border

    for r_idx, row in enumerate(rows, start=2):
        converted = []
        for i, v in enumerate(row):
            if i in money_cols:
                converted.append(_num(v))
            elif isinstance(v, str):
                converted.append(_sanitize_export_text(v))
            else:
                converted.append(v)
        ws.append(converted)
        is_zebra = (r_idx % 2) == 1
        for cell in ws[ws.max_row]:
            col_idx = cell.column - 1
            cell.border = cell_border
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"  # never let bank text run as an Excel formula
            elif col_idx in money_cols and isinstance(cell.value, (int, float)):
                cell.number_format = '#,##0.00 "€"'
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell.alignment = Alignment(vertical="center")

            if col_idx in status_cols:
                sval = str(cell.value or "").strip().lower()
                if sval in ("verified", "matched", "all matched", "complete"):
                    cell.fill = green_fill
                    cell.font = Font(bold=True, color="166534")
                elif sval in ("unmatched", "mismatch", "action needed", "check mismatch"):
                    cell.fill = red_fill
                    cell.font = Font(bold=True, color="991B1B")
                elif sval in ("partial", "pending", "waiting for upload"):
                    cell.fill = amber_fill
                    cell.font = Font(bold=True, color="92400E")
            elif is_zebra:
                cell.fill = zebra_fill

    if sum_cols and rows:
        last_data_row = len(rows) + 1
        total_row = []
        for i in range(len(header)):
            if i == 0:
                total_row.append("TOTAL")
            elif i in sum_cols:
                col_ltr = get_column_letter(i + 1)
                total_row.append(f"=SUM({col_ltr}2:{col_ltr}{last_data_row})")
            else:
                total_row.append("")
        ws.append(total_row)
        ws.row_dimensions[ws.max_row].height = 22
        for cell in ws[ws.max_row]:
            cell.fill = total_fill
            cell.font = Font(bold=True, color="0F172A")
            cell.border = cell_border
            if (cell.column - 1) in sum_cols:
                cell.number_format = '#,##0.00 "€"'
                cell.alignment = Alignment(horizontal="right", vertical="center")

    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(header))}{len(rows) + 1}"
    for idx, col in enumerate(ws.columns, start=1):
        longest = max((len(str(c.value)) for c in col if c.value is not None and not str(c.value).startswith("=")), default=10)
        ws.column_dimensions[get_column_letter(idx)].width = min(max(12, longest + 3), 95)


def _build_structured_reconciliation_pdf(
    client_id: str,
    month: str | None,
    detail: dict[str, Any],
    iban: str | None = None,
    stmt_type: str | None = None,
    tz_name: str = "Europe/Berlin",
) -> bytes:
    """Build a multi-page structured PDF reconciliation report with Page 1 summary/actions, bordered tables, and page footers."""
    page_w, page_h, margin = 595, 842, 36
    content_w = page_w - 2 * margin
    pages_ops: list[list[str]] = [[]]
    y = page_h - margin

    def _esc(text: Any) -> str:
        s = _sanitize_export_text(text)
        s = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return s.encode("cp1252", errors="replace").decode("latin1")

    def _new_page() -> None:
        nonlocal y
        pages_ops.append([])
        y = page_h - margin

    def _ensure_space(need_h: float) -> None:
        if y - need_h < margin + 28:
            _new_page()

    def _rect(x: float, top_y: float, w: float, h: float, fill_rgb: tuple[float, float, float] | None = None, stroke_rgb: tuple[float, float, float] | None = None) -> None:
        op = ""
        if fill_rgb:
            op += f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg "
        if stroke_rgb:
            op += f"{stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG 0.5 w "
        cmd = "B" if (fill_rgb and stroke_rgb) else ("f" if fill_rgb else "S")
        pages_ops[-1].append(f"{op}{x:.1f} {top_y - h:.1f} {w:.1f} {h:.1f} re {cmd}")

    def _txt(x: float, baseline_y: float, text: Any, size: float = 8.5, bold: bool = False, rgb: tuple[float, float, float] = (0.06, 0.09, 0.16)) -> None:
        font = "/F2" if bold else "/F1"
        pages_ops[-1].append(
            f"BT {font} {size:.1f} Tf {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg {x:.1f} {baseline_y:.1f} Td ({_esc(text)}) Tj ET"
        )

    def _section_title(title: str) -> None:
        nonlocal y
        _ensure_space(28)
        y -= 10
        _txt(margin, y, title, size=10.5, bold=True, rgb=(0.12, 0.16, 0.23))
        y -= 6
        pages_ops[-1].append(f"0.80 0.84 0.88 RG 0.7 w {margin} {y:.1f} m {page_w - margin} {y:.1f} l S")
        y -= 10

    def _wrap_text(text: Any, max_chars: int) -> list[str]:
        s = _sanitize_export_text(text)
        if not s:
            return [""]
        words = s.split(" ")
        lines: list[str] = []
        cur = ""
        for w in words:
            if len(w) > max_chars:
                if cur:
                    lines.append(cur)
                    cur = ""
                for i in range(0, len(w), max_chars):
                    lines.append(w[i:i + max_chars])
            elif not cur:
                cur = w
            elif len(cur) + 1 + len(w) <= max_chars:
                cur = f"{cur} {w}"
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines or [""]

    def _draw_table(headers: list[str], col_widths: list[float], rows: list[list[str]], row_h: float = 15) -> None:
        nonlocal y
        def _draw_hdr() -> None:
            nonlocal y
            _ensure_space(row_h + 18)
            _rect(margin, y, content_w, row_h + 2, fill_rgb=(0.118, 0.161, 0.231))
            cx = margin + 4
            for h_txt, cw in zip(headers, col_widths):
                _txt(cx, y - row_h + 4, h_txt, size=7.6, bold=True, rgb=(1, 1, 1))
                cx += cw
            y -= (row_h + 2)

        _draw_hdr()
        for idx, r in enumerate(rows):
            wrapped_cols = [
                _wrap_text(val, max(6, int((cw - 6) / 4.2)))
                for val, cw in zip(r, col_widths)
            ]
            line_count = max(1, max(len(c) for c in wrapped_cols))
            actual_h = max(row_h, line_count * 10.2 + 5)
            if y - actual_h < margin + 28:
                _new_page()
                _draw_hdr()
            fill = (0.973, 0.980, 0.988) if idx % 2 == 1 else (1, 1, 1)
            _rect(margin, y, content_w, actual_h, fill_rgb=fill, stroke_rgb=(0.88, 0.90, 0.93))
            cx = margin + 4
            for col_lines, cw in zip(wrapped_cols, col_widths):
                for li, line_txt in enumerate(col_lines):
                    _txt(cx, y - 10.2 - (li * 10.2), line_txt, size=7.3, bold=False, rgb=(0.12, 0.16, 0.23))
                cx += cw
            y -= actual_h

    # Export timestamp with timezone & data version
    try:
        tz_obj = ZoneInfo(tz_name or "Europe/Berlin")
    except Exception:
        tz_obj = timezone.utc
    now_local = datetime.now(timezone.utc).astimezone(tz_obj)
    tz_label = now_local.tzname() or tz_name or "UTC"
    export_dt = f"{now_local.strftime('%Y-%m-%d %H:%M')} {tz_label}"
    today_iso = now_local.strftime("%Y-%m-%d")

    s = detail["summary"]
    cur = detail.get("currency") or "EUR"
    stmts = detail.get("statements") or []
    accounts = detail.get("accounts") or []
    all_tx = detail.get("transactions") or []
    all_docs = detail.get("documents") or []
    notices = detail.get("notices") or []
    open_alerts = [a for a in (detail.get("alerts") or []) if not a.get("resolved")]
    is_provisional = bool(detail.get("is_provisional"))
    proc_count = int(detail.get("processing_files_count") or 0)
    data_ver = detail.get("data_version") or "live"
    client_display = detail.get("client_name") or client_id

    # Derive account holder, bank name, full IBAN, statement month vs quarterly closing period
    holders = sorted({str(st.get("custodian") or a.get("custodian") or "").strip() for st in stmts for a in (accounts or [{}]) if (st.get("custodian") or a.get("custodian"))})
    holder_str = ", ".join(holders) if holders else client_display
    bank_names = sorted({str(st.get("bank_name") or st.get("cash_method") or a.get("bank_name") or "").strip() for st in stmts for a in (accounts or [{}]) if (st.get("bank_name") or st.get("cash_method") or a.get("bank_name"))})
    bank_str = ", ".join(bank_names) if bank_names else "All Accounts"
    ibans = sorted({str(st.get("iban") or a.get("iban") or "").strip() for st in stmts for a in (accounts or [{}]) if (st.get("iban") or a.get("iban"))})
    iban_str = (iban if iban and iban != "all" else (", ".join(ibans) if ibans else "—"))
    stmt_months = sorted({str(st.get("month") or "").strip() for st in stmts if st.get("month")})
    stmt_month_str = month if (month and month != "all") else (", ".join(stmt_months) if stmt_months else "All Months")
    quarter_periods = sorted({
        f"{st.get('period_from')}..{st.get('period_to')}"
        for st in stmts
        if st.get("period_from") and st.get("period_to") and (
            st.get("period_from", "")[:7] != st.get("period_to", "")[:7]
            or "quartal" in str(st.get("filename") or "").lower()
            or "abschluss" in str(st.get("filename") or "").lower()
        )
    })
    quarter_str = ", ".join(quarter_periods) if quarter_periods else "Separate (None)"
    filter_desc = f"Month: {stmt_month_str} | IBAN: {iban if (iban and iban != 'all') else 'All'} | Scope: {stmt_type if (stmt_type and stmt_type != 'all') else 'Bank & Cash'}"

    # a) Page 1 Header Banner
    banner_title = "FinTax Reconciliation Report [PROVISIONAL]" if is_provisional else "FinTax Reconciliation Report"
    _rect(margin, y, content_w, 72, fill_rgb=(0.118, 0.161, 0.231))
    _txt(margin + 12, y - 19, banner_title, size=13.5, bold=True, rgb=(1, 1, 1))
    _txt(
        margin + 12,
        y - 35,
        f"Client: {client_display} ({client_id})  |  Holder: {holder_str}  |  Health: {detail.get('health', '')}",
        size=8.0,
        rgb=(0.90, 0.93, 0.98),
    )
    _txt(
        margin + 12,
        y - 49,
        f"Bank: {bank_str}  |  Full IBAN: {iban_str}  |  Statement Month: {stmt_month_str}  |  Quarterly Closing: {quarter_str}",
        size=7.7,
        rgb=(0.82, 0.87, 0.95),
    )
    _txt(
        margin + 12,
        y - 63,
        f"{filter_desc}  |  Exported: {export_dt}  |  Version: v-{data_ver}",
        size=7.4,
        rgb=(0.76, 0.82, 0.91),
    )
    y -= 80

    if is_provisional:
        _rect(margin, y, content_w, 22, fill_rgb=(0.996, 0.953, 0.780), stroke_rgb=(0.851, 0.467, 0.024))
        _txt(
            margin + 8,
            y - 14,
            f"PROVISIONAL REPORT: {proc_count} file(s) still processing. Totals may change once OCR and matching finish.",
            size=7.8,
            bold=True,
            rgb=(0.573, 0.251, 0.055),
        )
        y -= 28

    # b) Page 1 Financial Summary (Opening, Closing, In, Out, Matched, Explained, Missing, Coverage)
    _section_title("1. Financial Summary")
    reportable_stmts = [st for st in stmts if not (st.get("type") == "bank" and st.get("iban_mismatch"))]
    open_sum = sum(Decimal(str(st.get("opening_balance") or "0")) for st in reportable_stmts)
    close_sum = sum(Decimal(str(st.get("closing_balance") or "0")) for st in reportable_stmts)
    try:
        net_val = Decimal(str(s["total_in"])) - Decimal(str(s["total_out"]))
    except Exception:
        net_val = Decimal("0.00")
    _draw_table(
        ["Opening -> Closing", "Money In / Out (Net)", "Matched to Receipt", "Explained Only", "Missing Proof", "Coverage"],
        [105, 118, 86, 76, 76, 62],
        [[
            f"{open_sum:,.2f} -> {close_sum:,.2f} {cur}",
            f"+{s['total_in']} / -{s['total_out']} (Net {net_val:,.2f}) {cur}",
            f"{s.get('receipt_matched', s['documented'])} {cur}",
            f"{s.get('explained_only', '0.00')} {cur}",
            f"{s['unexplained']} {cur}",
            f"{s['progress_pct']}%",
        ]],
        row_h=18,
    )

    # Page 1 Actions Needed summary box
    open_tx = [t for t in all_tx if t["status"] in ("unmatched", "partial")]
    wrong_client_cnt = sum(1 for a in open_alerts if "wrong_client" in str(a.get("type") or "") or "wrong client" in str(a.get("message") or "").lower())
    incomplete_cnt = sum(1 for d in all_docs if str(d.get("receipt_status") or "").lower() == "incomplete")
    unreadable_cnt = sum(1 for d in all_docs if str(d.get("document_type") or "").lower() == "unreadable" or str(d.get("receipt_status") or "").lower() == "needs review")
    overdue_cnt = sum(1 for n in notices if n.get("due_date") and str(n.get("due_date")) < today_iso)
    _section_title("2. Actions Needed (Page 1 Overview)")
    _draw_table(
        ["Missing Receipts", "Open Alerts", "Incomplete / Unreadable", "Wrong Client Flags", "Notices & Overdue"],
        [105, 95, 118, 100, 105],
        [[
            f"{len(open_tx)} tx ({s['unexplained']} {cur})",
            f"{len(open_alerts)} alert(s)",
            f"{incomplete_cnt} incomplete · {unreadable_cnt} review",
            f"{wrong_client_cnt} flag(s)",
            f"{len(notices)} notice(s) · {overdue_cnt} overdue",
        ]],
        row_h=16,
    )

    # c) Statement Verification Table (full IBAN & account holder)
    _section_title(f"3. Account & Statement Verification ({len(stmts)})")
    stmt_rows = [
        [
            st.get("bank_name") or st.get("cash_method") or st.get("type", ""),
            f"{st.get('iban') or ''} {('Holder: ' + st.get('custodian')) if st.get('custodian') else ''}".strip(),
            f"{st.get('month', '')} {('(' + st.get('period_from', '') + '..' + st.get('period_to', '') + ')') if st.get('period_from') else ''}".strip(),
            st.get("opening_balance", "0.00"),
            st.get("total_in", "0.00"),
            st.get("total_out", "0.00"),
            st.get("closing_balance", "0.00"),
            st.get("balance_diff", "0.00"),
            "Verified" if st.get("balance_status") == "verified" else "Mismatch",
        ]
        for st in stmts
    ] or [["No statements uploaded", "", "", "", "", "", "", "", ""]]
    _draw_table(
        ["Bank / Account", "Full IBAN & Holder", "Statement Period", "Opening", "In", "Out", "Closing", "Diff", "Status"],
        [75, 108, 66, 46, 46, 46, 46, 40, 50],
        stmt_rows,
    )

    # d) All Transactions with Booking Date, Value Date, Payee, Deduplicated Reference, Amount, Result & Receipt Page
    _section_title(f"4. All Transactions ({len(all_tx)})")
    all_tx_rows = []
    for t in all_tx:
        payee = _sanitize_export_text(
            clean_counterparty_label(t.get("description") or "", t.get("counterparty") or "")
        )
        ref_clean = _dedup_reference_text(payee, t.get("description") or "")
        amt_str = f"+{t.get('amount_in', '0.00')}" if float(t.get("amount_in") or 0) > 0 else f"-{t.get('amount_out', '0.00')}"
        linked = t.get("linked_documents") or []
        receipt_pg = ", ".join(
            _sanitize_export_text(ld.get("filename") or ld.get("document_id") or "")
            for ld in linked
            if ld.get("filename") or ld.get("document_id")
        ) or "—"
        b_date = t.get("booking_date") or t.get("date") or ""
        v_date = t.get("value_date") or t.get("date") or ""
        all_tx_rows.append([
            b_date,
            v_date,
            payee or "—",
            ref_clean or "—",
            f"{amt_str} {t.get('currency', cur)}",
            t.get("result_label") or t.get("status", ""),
            receipt_pg,
        ])
    if not all_tx_rows:
        all_tx_rows = [["—", "—", "No transactions recorded.", "—", "0.00", "", "—"]]
    _draw_table(
        ["Booking", "Value", "Payee", "Reference", "Amount", "Result", "Receipt / Page"],
        [52, 52, 86, 128, 56, 79, 70],
        all_tx_rows,
    )

    # e) Short Missing Receipt List (Date, Payee, Short Reference, Amount, What to Upload)
    _section_title(f"5. Missing Receipt List ({len(open_tx)})")
    tx_rows = []
    for t in open_tx:
        payee = _sanitize_export_text(
            clean_counterparty_label(t.get("description") or "", t.get("counterparty") or "")
        ) or "—"
        short_ref = _dedup_reference_text(payee, t.get("description") or "")[:65]
        what = (
            "Upload remaining partial receipt"
            if t.get("status") == "partial"
            else "Upload invoice / receipt"
        )
        tx_rows.append([
            t.get("date", ""),
            payee,
            short_ref or "—",
            f"{t.get('difference') or t.get('amount_out', '0.00')} {t.get('currency', cur)}",
            what,
        ])
    if not tx_rows:
        tx_rows = [["—", "All expenses matched or explained.", "—", "0.00", "None"]]
    _draw_table(
        ["Date", "Payee", "Short Reference", "Amount Missing", "What to Upload"],
        [54, 112, 165, 72, 120],
        tx_rows,
    )

    # f) Receipts & Invoices (multi-page invoice counted once, Incomplete flagged)
    _section_title(f"6. Receipts & Invoices ({len(all_docs)})")
    doc_rows = [
        [
            d.get("filename", ""),
            d.get("document_type", ""),
            d.get("vendor", "") or "—",
            d.get("date", "") or "—",
            ("—" if str(d.get("receipt_status") or "").lower() == "incomplete" and float(d.get("amount") or 0) == 0 else f"{d.get('amount', '0.00')} {d.get('currency', cur)}"),
            d.get("receipt_status") or ("Matched" if d.get("is_linked") else "Waiting for statement"),
        ]
        for d in all_docs
    ] or [["No receipts uploaded", "", "", "", "", ""]]
    _draw_table(
        ["File & Page(s)", "Type", "Vendor / Seller", "Date", "Amount", "Status"],
        [120, 62, 128, 56, 62, 95],
        doc_rows,
    )

    # g) Separate Reminders & Official Notices (positive amount owed & due date)
    _section_title(f"7. Official Notices, Reminders & Court Documents ({len(notices)})")
    notice_rows = []
    for n in notices:
        try:
            pos_amt = f"{abs(Decimal(str(n.get('amount') or '0'))):,.2f} {n.get('currency', cur)}"
        except Exception:
            pos_amt = f"{n.get('amount', '0.00')} {n.get('currency', cur)}"
        due = str(n.get("due_date") or "").strip()
        due_label = f"{due} (OVERDUE)" if (due and due < today_iso) else (due or "—")
        notice_rows.append([
            n.get("filename", ""),
            n.get("document_type", ""),
            n.get("vendor", "") or "—",
            due_label,
            pos_amt,
        ])
    if not notice_rows:
        notice_rows = [["No notices or reminders", "", "", "", ""]]
    _draw_table(
        ["File", "Classification", "Issuer", "Due Date", "Amount Owed"],
        [145, 80, 140, 88, 70],
        notice_rows,
    )

    # h) Alerts & Review Items (wrong client, incomplete, unreadable, overdue, missing statement)
    _section_title(f"8. Alerts & Review Items ({len(open_alerts)})")
    if not open_alerts:
        _ensure_space(18)
        _txt(margin + 4, y - 10, "No open alerts. All statements and transactions are reconciled.", size=8.5, rgb=(0.09, 0.45, 0.25))
        y -= 18
    else:
        alert_rows = [
            [
                str(al.get("severity") or "info").upper(),
                str(al.get("type") or "").replace("_", " "),
                str(al.get("month") or "—"),
                _sanitize_export_text(al.get("message") or ""),
            ]
            for al in open_alerts[:120]
        ]
        _draw_table(
            ["Severity", "Category", "Month", "Details"],
            [52, 95, 56, 320],
            alert_rows,
        )

    total_pages = len(pages_ops)
    objects: list[bytes] = [
        b"",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
    ]
    kids: list[str] = []
    for idx, ops in enumerate(pages_ops, start=1):
        footer = (
            f"BT /F1 7.3 Tf 0.45 0.50 0.58 rg {margin} 20 Td "
            f"(FinTax Reconciliation Report - {_esc(client_display)} | v-{_esc(data_ver)} | {_esc(export_dt)} | Page {idx} of {total_pages}) Tj ET"
        )
        stream_bytes = ("\n".join(ops + [footer])).encode("latin1", errors="replace")
        page_id = 5 + 2 * (idx - 1)
        content_id = page_id + 1
        kids.append(f"{page_id} 0 R")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w} {page_h}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
        objects.append(f"<< /Length {len(stream_bytes)} >>\nstream\n".encode() + stream_bytes + b"\nendstream")

    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {total_pages} >>".encode()

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for n, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{n} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF".encode())
    return bytes(out)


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
    if looks_like_bank_statement("", payload.filename or "") or "statement" in (payload.document_type or "").lower():
        raise HTTPException(422, "Bank or cash statements must be uploaded as statements, not registered as receipts.")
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
    statements_by_id = {statement.id: statement for statement in statements}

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

    client_documents = (
        db.query(MoneyDocument)
        .filter(MoneyDocument.client_id == scoped_client)
        .order_by(MoneyDocument.created_at.desc())
        .all()
    )
    confirmed_document_ids = {
        document_id
        for (document_id,) in db.query(MoneyMatch.document_id)
        .filter(MoneyMatch.client_id == scoped_client, MoneyMatch.status == "confirmed")
        .all()
    }
    active_statement_months = {
        statement_month
        for (statement_month,) in db.query(MoneyStatement.month)
        .filter(
            MoneyStatement.client_id == scoped_client,
            MoneyStatement.iban_mismatch.is_(False),
        )
        .all()
        if statement_month
    }

    def _client_receipt_status(document: MoneyDocument) -> str:
        if (
            (document.document_type or "").lower() == "unreadable"
            or int(document.amount_cents or 0) == 0
            or not (document.vendor or "").strip()
        ):
            return "Needs review"
        if document.id in confirmed_document_ids:
            return "Matched"
        if not active_statement_months or (
            document.month and document.month not in active_statement_months
        ):
            return "Waiting for statement"
        return "Not found on this statement"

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
                "statement_id": t.statement_id,
                "account_id": statements_by_id[t.statement_id].account_id if t.statement_id in statements_by_id else "",
                "iban": statements_by_id[t.statement_id].iban if t.statement_id in statements_by_id else "",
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
        "documents": [
            {
                "id": document.id,
                "drive_file_id": document.drive_file_id,
                "filename": document.filename,
                "document_type": document.document_type,
                "vendor": document.vendor,
                "date": document.date,
                "amount": from_cents(document.amount_cents),
                "currency": document.currency,
                "month": document.month,
                "file_url": document.file_url,
                "is_linked": document.id in confirmed_document_ids,
                "receipt_status": _client_receipt_status(document),
            }
            for document in client_documents
            if not month or document.month == month
        ],
    }


@router.get("/admin/clients", dependencies=[Depends(require_staff)])
def list_admin_money_clients(
    month: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Client-wise health summary (5 states) for Admin Money Tracking master table."""
    month_filter = month if month and month != "all" else None

    client_accounts = db.query(ClientAccount).all()
    inactive_folders = {client.client_folder for client in client_accounts if not client.is_active}
    folders: dict[str, str] = {
        client.client_folder: client.company_name
        for client in client_accounts
        if client.is_active
    }
    for (cid,) in db.query(MoneyStatement.client_id).distinct().all():
        if cid not in inactive_folders:
            folders.setdefault(cid, cid)
    for (client_folder,) in (
        db.query(ClientAreaRecord.client_folder)
        .filter(ClientAreaRecord.area == "fibu")
        .distinct()
        .all()
    ):
        if client_folder not in inactive_folders:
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
    activity_records_by_client: dict[str, list[Any]] = defaultdict(list)
    for record in activity_records:
        activity_records_by_client[record.client_folder].append(record)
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
        all_stmts = statements.get(folder, [])
        accts = _accounts_with_recorded_cash_activity(
            accounts.get(folder, []),
            all_stmts,
            activity_records_by_client.get(folder, []),
        )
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
    client_account = db.query(ClientAccount).filter(ClientAccount.client_folder == client_id).first()
    if client_account and not client_account.is_active:
        raise HTTPException(status_code=404, detail="Client account is inactive.")

    all_client_stmts = (
        db.query(MoneyStatement)
        .filter(MoneyStatement.client_id == client_id)
        .order_by(MoneyStatement.month.asc())
        .all()
    )
    bookkeeping_records = (
        db.query(ClientAreaRecord)
        .filter(
            ClientAreaRecord.client_folder == client_id,
            ClientAreaRecord.area == "fibu",
            ClientAreaRecord.record_type == "bookkeeping_submission",
        )
        .all()
    )
    all_accounts = db.query(MoneyAccount).filter(MoneyAccount.client_id == client_id, MoneyAccount.active.is_(True)).all()
    accounts = _accounts_with_recorded_cash_activity(all_accounts, all_client_stmts, bookkeeping_records)
    if stmt_type in {"bank", "cash"}:
        accounts = [a for a in accounts if a.type == stmt_type]
    if iban and iban != "all":
        norm_filter_iban = normalize_iban(iban)
        accounts = [a for a in accounts if normalize_iban(a.iban) == norm_filter_iban]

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
    all_docs = db.query(MoneyDocument).filter(MoneyDocument.client_id == client_id).all()

    def _is_cash_doc_type(doc_obj: MoneyDocument) -> bool:
        dt = (doc_obj.document_type or "").lower()
        fn = (doc_obj.filename or "").lower()
        return any(tok in dt for tok in ("cash", "z_report", "z-report", "kassen")) or "cash" in fn

    all_stmt_type_by_id = {s.id: s.type for s in all_client_stmts}
    all_tx_stmt_type: dict[str, str] = {}
    for t_row in db.query(MoneyTransaction.id, MoneyTransaction.statement_id).filter(MoneyTransaction.client_id == client_id).all():
        all_tx_stmt_type[t_row[0]] = all_stmt_type_by_id.get(t_row[1], "")

    doc_matched_types: dict[str, set[str]] = {}
    doc_matched_tx_ids: dict[str, set[str]] = {}
    for m in all_matches:
        if m.status == "rejected":
            continue
        st_t = all_tx_stmt_type.get(m.transaction_id, "")
        if st_t:
            doc_matched_types.setdefault(m.document_id, set()).add(st_t)
        doc_matched_tx_ids.setdefault(m.document_id, set()).add(m.transaction_id)

    filtered_tx_ids_set = {t.id for t in transactions}
    docs = []
    for d in all_docs:
        if stmt_type == "cash":
            if not (_is_cash_doc_type(d) or "cash" in doc_matched_types.get(d.id, set())):
                continue
        elif stmt_type == "bank":
            if _is_cash_doc_type(d) and "bank" not in doc_matched_types.get(d.id, set()):
                continue
        if month and month != "all":
            matched_in_month = bool(doc_matched_tx_ids.get(d.id, set()) & filtered_tx_ids_set)
            if (d.month or "") != month and not matched_in_month:
                continue
        if iban and iban != "all":
            norm_filter_iban = normalize_iban(iban)
            matched_in_iban = bool(doc_matched_tx_ids.get(d.id, set()) & filtered_tx_ids_set)
            doc_ibans = {normalize_iban(x) for x in (d.extracted_ibans or []) if x}
            if not matched_in_iban and norm_filter_iban not in doc_ibans:
                continue
        docs.append(d)

    doc_map = {d.id: d for d in all_docs}
    visible_doc_ids = {d.id for d in docs}
    linked_doc_ids = {m.document_id for m in all_matches if m.status == "confirmed" and m.document_id in visible_doc_ids}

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
    active_stmt_months_for_heal = {s.month for s in all_client_stmts if s.month}
    if any(
        not a.resolved
        and a.type == "orphan_document"
        and (a.month or "") not in active_stmt_months_for_heal
        for a in alerts
    ):
        run_reconciliation_checks(db, client_id)
        db.commit()
        alert_q = db.query(MoneyAlert).filter(MoneyAlert.client_id == client_id)
        if month and month != "all":
            alert_q = alert_q.filter(MoneyAlert.month == month)
        alerts = alert_q.order_by(MoneyAlert.resolved.asc(), MoneyAlert.created_at.desc()).all()
    sev_order = {"red": 0, "yellow": 1, "info": 2}
    if stmt_type == "cash":
        cash_stmt_ids = {s.id for s in all_client_stmts if s.type == "cash"}
        bank_only_alert_types = {"iban_mismatch", "missing_statement"}
        alerts = [
            a for a in alerts
            if a.type not in bank_only_alert_types
            and (not a.statement_id or a.statement_id in cash_stmt_ids)
            and (a.type != "orphan_document" or any((d.month or "") == (a.month or "") for d in docs))
        ]
    elif stmt_type == "bank":
        bank_stmt_ids = {s.id for s in all_client_stmts if s.type == "bank"}
        cash_only_alert_types = {"negative_cash_balance", "cash_gap", "future_cash_date"}
        alerts = [
            a for a in alerts
            if a.type not in cash_only_alert_types
            and (not a.statement_id or a.statement_id in bank_stmt_ids)
        ]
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
    confirmed_match_cents_by_tx: dict[str, int] = {}
    for m in all_matches:
        if m.status == "confirmed":
            confirmed_match_cents_by_tx[m.transaction_id] = confirmed_match_cents_by_tx.get(m.transaction_id, 0) + int(m.matched_amount_cents)
    receipt_matched_cents = sum(
        min(int(t.amount_out_cents), confirmed_match_cents_by_tx.get(t.id, 0))
        for t in reportable_transactions
        if t.amount_out_cents > 0
    )
    documented_cents = sum(
        min(int(t.amount_out_cents), int(t.explained_amount_cents))
        for t in reportable_transactions
        if t.amount_out_cents > 0
    )
    explained_only_cents = max(0, documented_cents - receipt_matched_cents)
    unexplained_cents = max(0, total_out_cents - documented_cents)
    reportable_stmt_ids = {s.id for s in statements if s.id not in excluded_stmt_ids}
    # Coverage counts receipt matches only (not admin-only explanations)
    progress_pct = round((receipt_matched_cents / total_out_cents) * 100, 1) if total_out_cents > 0 else (100.0 if reportable_stmt_ids else 0.0)
    currency = statements[0].currency if statements else (accounts[0].currency if accounts else "EUR")
    health = compute_client_health(statements, transactions, alerts, saved_accounts_count=len(accounts))

    all_stmt_by_id = {s.id: s for s in all_client_stmts}
    tx_by_id = {t.id: t for t in transactions}
    doc_to_stmt_type: dict[str, str] = {}
    for m in all_matches:
        if m.status == "confirmed":
            tx_obj = tx_by_id.get(m.transaction_id)
            if tx_obj and tx_obj.statement_id in all_stmt_by_id:
                doc_to_stmt_type[m.document_id] = all_stmt_by_id[tx_obj.statement_id].type

    other_account_ibans = {normalize_iban(a.iban) for a in accounts if a.iban}
    active_stmt_ibans = {normalize_iban(s.iban) for s in statements if s.iban}

    active_stmt_months = {s.month for s in statements if s.month and not (s.type == "bank" and s.iban_mismatch)}

    def _compute_receipt_status(d: MoneyDocument) -> str:
        dtype = (d.document_type or "").lower()
        if dtype == "unreadable" or int(d.amount_cents or 0) == 0 or not (d.vendor or "").strip():
            return "Needs review"
        if d.id in linked_doc_ids:
            return "Cash book" if doc_to_stmt_type.get(d.id) == "cash" else "Matched"
        found_ibans = re.findall(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,26}\b", f"{d.vendor or ''} {d.filename or ''}".upper())
        for fib in found_ibans:
            nf = normalize_iban(fib)
            if nf in other_account_ibans and nf not in active_stmt_ibans:
                return "Other account"
        if not active_stmt_months or (d.month and d.month not in active_stmt_months):
            return "Waiting for statement"
        return "Not found on this statement"

    def _compute_tx_result_label(t: MoneyTransaction) -> str:
        linked = matches_by_tx.get(t.id) or []
        if t.amount_in_cents > 0 and t.amount_out_cents == 0:
            st_obj = stmt_map.get(t.statement_id)
            if st_obj and st_obj.type == "cash" and not linked:
                return "No receipt linked"
            return "Incoming payment"
        if t.status == "matched":
            if linked:
                return f"Matched ({linked[0]['filename']})"
            return f"Explained ({t.note})" if t.note else "Explained"
        if t.status == "partial":
            rem = max(0, int(t.amount_out_cents) - int(t.explained_amount_cents))
            return f"Part paid ({from_cents(t.explained_amount_cents)} / {from_cents(t.amount_out_cents)}, remaining {from_cents(rem)})"
        sugg = suggested_by_tx.get(t.id) or []
        if sugg:
            return f"Suggested ({sugg[0]['filename']} · score {sugg[0]['score']})"
        return "Missing receipt"

    notice_types = {"notice", "reminder", "court_document"}
    notices_docs = [d for d in docs if (d.document_type or "").lower() in notice_types]

    # Monthly flow & top counterparties for Overview tab (strictly respects active filters)
    monthly_flow_map: dict[str, dict[str, int]] = {}
    for s in statements:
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

    bank_stmts = [s for s in statements if s.type == "bank" and not s.iban_mismatch]
    cash_stmts = [s for s in statements if s.type == "cash"]
    bank_txs = [t for t in reportable_transactions if stmt_map.get(t.statement_id) and stmt_map[t.statement_id].type == "bank"]
    cash_txs = [t for t in reportable_transactions if stmt_map.get(t.statement_id) and stmt_map[t.statement_id].type == "cash"]
    tx_map = {t.id: t for t in transactions}
    doc_matched_stmt: dict[str, MoneyStatement] = {}
    for m in all_matches:
        if m.status == "confirmed" and m.document_id not in doc_matched_stmt:
            tx_obj = tx_map.get(m.transaction_id)
            if tx_obj and tx_obj.statement_id in stmt_map:
                doc_matched_stmt[m.document_id] = stmt_map[tx_obj.statement_id]

    client_acct = db.query(ClientAccount).filter(ClientAccount.client_folder == client_id).first()
    client_name = (
        (client_acct.company_name or client_acct.client_name)
        if client_acct and (client_acct.company_name or client_acct.client_name)
        else client_id
    )
    processing_files_count = sum(
        1
        for rec in db.query(ClientAreaRecord)
        .filter(ClientAreaRecord.client_folder == client_id, ClientAreaRecord.area == "fibu")
        .all()
        if str(rec.status or "").strip().lower() in {"checking", "processing", "queued", "reading", "matching"}
    )
    is_provisional = processing_files_count > 0
    version_seed = "|".join([
        f"s:{len(statements)}:{sum(s.opening_balance_cents for s in statements)}:{sum(s.closing_balance_cents for s in statements)}",
        f"t:{len(transactions)}:{sum(t.amount_in_cents + t.amount_out_cents + t.explained_amount_cents for t in transactions)}:{''.join(t.status for t in transactions[:40])}",
        f"d:{len(docs)}:{sum(d.amount_cents for d in docs)}",
        f"a:{len(alerts)}:{sum(1 for a in alerts if not a.resolved)}",
    ])
    data_version = hashlib.sha256(version_seed.encode("utf-8")).hexdigest()[:10]

    # Condition 1: Calculate each cash box separately (opening + in - out), then sum closing balances across boxes
    cash_boxes: dict[str, list[MoneyStatement]] = {}
    for cs in sorted(cash_stmts, key=lambda s: (s.month or "", s.period_from or "", str(s.created_at or ""))):
        key = cs.account_id or cs.custodian or cs.cash_method or "cash"
        cash_boxes.setdefault(key, []).append(cs)
    cash_closing_total_cents = 0
    for box_stmts in cash_boxes.values():
        first_open = int(box_stmts[0].opening_balance_cents or 0)
        box_stmt_ids = {s.id for s in box_stmts}
        box_in = sum(int(t.amount_in_cents) for t in cash_txs if t.statement_id in box_stmt_ids)
        box_out = sum(int(t.amount_out_cents) for t in cash_txs if t.statement_id in box_stmt_ids)
        if any(t.statement_id in box_stmt_ids for t in cash_txs):
            cash_closing_total_cents += (first_open + box_in - box_out)
        else:
            cash_closing_total_cents += int(box_stmts[-1].closing_balance_cents or 0)

    # Condition 3 & 4: Sync 'missing_receipts' alert count & amount with exact filtered transactions (keeping bank items included)
    filtered_unmatched = [
        t for t in reportable_transactions
        if t.amount_out_cents > 0 and t.status in ("unmatched", "partial")
    ]
    filtered_unexplained_cents = sum(
        max(0, int(t.amount_out_cents) - int(t.explained_amount_cents))
        for t in filtered_unmatched
    )
    visible_stmt_ids = {s.id for s in statements}
    cash_only_stmt_ids = {s.id for s in cash_stmts}
    filtered_alerts: list[MoneyAlert] = []
    stored_mr_alert: MoneyAlert | None = None
    for al in alerts:
        if al.type == "missing_receipts" and not al.resolved:
            if stored_mr_alert is None:
                stored_mr_alert = al
            continue
        if al.type in {"duplicate_tx", "duplicate_transactions"}:
            has_dup_in_scope = any(
                t.duplicate_flag and (not al.month or (t.date or "").startswith(al.month))
                for t in reportable_transactions
            )
            if not has_dup_in_scope:
                continue
        if al.type == "round_amount_outlier":
            has_round_in_scope = any(
                t.amount_out_cents >= 50000
                and t.amount_out_cents % 10000 == 0
                and t.status != "matched"
                and (not al.month or (t.date or "").startswith(al.month))
                for t in reportable_transactions
            )
            if not has_round_in_scope:
                continue
        if al.type == "currency_mismatch":
            scoped_currencies = {s.currency for s in statements if s.currency and s.id not in excluded_stmt_ids}
            if not scoped_currencies or not any(d.currency and d.currency not in scoped_currencies for d in docs):
                continue
        if stmt_type == "cash":
            if al.statement_id and al.statement_id not in cash_only_stmt_ids:
                continue
            if not al.statement_id and al.type in {
                "balance_mismatch",
                "balance_continuity",
                "iban_mismatch",
                "new_account_check",
                "cross_client_iban",
                "withdrawal_not_in_cash",
            }:
                continue
            if not statements and not reportable_transactions and not docs:
                continue
        elif stmt_type == "bank":
            if al.statement_id and al.statement_id not in visible_stmt_ids:
                continue
            if not al.statement_id and al.type in {"negative_cash_balance", "future_cash_date"}:
                continue
        elif (month and month != "all") or (iban and iban != "all"):
            if al.statement_id and al.statement_id not in visible_stmt_ids:
                continue
        filtered_alerts.append(al)
    if filtered_unmatched:
        mr_msg = f"{len(filtered_unmatched)} transaction(s) missing receipts ({from_cents(filtered_unexplained_cents)} {currency} unexplained)"
        mr_sev = "yellow" if all(t.status == "partial" for t in filtered_unmatched) else "red"
        if stored_mr_alert is not None:
            stored_mr_alert.message = mr_msg
            stored_mr_alert.severity = mr_sev
            mr_alert = stored_mr_alert
        else:
            mr_alert = MoneyAlert(
                id=f"alert-mr-{(month or 'all')}-{(stmt_type or 'all')}",
                client_id=client_id,
                month=(month if month and month != "all" else (statements[0].month if statements else "")),
                type="missing_receipts",
                severity=mr_sev,
                message=mr_msg,
                resolved=False,
            )
        filtered_alerts.insert(0, mr_alert)
    alerts = filtered_alerts

    return {
        "client_id": client_id,
        "client_name": client_name,
        "currency": currency,
        "health": health,
        "is_provisional": is_provisional,
        "processing_files_count": processing_files_count,
        "data_version": data_version,
        "last_updated": datetime.utcnow().isoformat() + "Z",
        "summary": {
            "total_in": from_cents(total_in_cents),
            "total_out": from_cents(total_out_cents),
            "receipt_matched": from_cents(receipt_matched_cents),
            "explained_only": from_cents(explained_only_cents),
            "documented": from_cents(documented_cents),
            "unexplained": from_cents(unexplained_cents),
            "progress_pct": progress_pct,
        },
        "bank": {
            "accounts_count": sum(1 for a in accounts if a.type == "bank"),
            "statements_count": len(bank_stmts),
            "opening_balance": from_cents(sum(int(s.opening_balance_cents) for s in bank_stmts)),
            "closing_balance": from_cents(sum(int(s.closing_balance_cents) for s in bank_stmts)),
            "total_in": from_cents(sum(int(t.amount_in_cents) for t in bank_txs)),
            "total_out": from_cents(sum(int(t.amount_out_cents) for t in bank_txs)),
            "has_mismatch": any(s.balance_status == "mismatch" for s in bank_stmts),
        },
        "cash": {
            "accounts_count": sum(1 for a in accounts if a.type == "cash"),
            "statements_count": len(cash_stmts),
            "entries_count": len(cash_txs),
            "closing_balance": from_cents(cash_closing_total_cents),
            "total_in": from_cents(sum(int(t.amount_in_cents) for t in cash_txs)),
            "total_out": from_cents(sum(int(t.amount_out_cents) for t in cash_txs)),
        },
        "receipts": {
            "total_count": len(docs),
            "linked_count": sum(1 for d in docs if d.id in linked_doc_ids),
            "unlinked_count": sum(1 for d in docs if d.id not in linked_doc_ids),
            "needs_review_count": sum(1 for d in docs if _compute_receipt_status(d) == "Needs review"),
            "notices_count": len(notices_docs),
            "total_amount": from_cents(sum(int(d.amount_cents) for d in docs)),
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
                "needs_admin_check": bool(getattr(a, "needs_admin_check", False)),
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
                "result_label": _compute_tx_result_label(t),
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
                "receipt_status": _compute_receipt_status(d),
                "matched_account_id": doc_matched_stmt[d.id].account_id if d.id in doc_matched_stmt else "",
                "matched_bank_name": doc_matched_stmt[d.id].bank_name if d.id in doc_matched_stmt else "",
                "matched_iban": doc_matched_stmt[d.id].iban if d.id in doc_matched_stmt else "",
            }
            for d in docs
        ],
        "notices": [
            {
                "id": d.id,
                "filename": d.filename,
                "document_type": d.document_type,
                "vendor": d.vendor,
                "due_date": d.date,
                "amount": from_cents(d.amount_cents),
                "currency": d.currency,
                "file_url": d.file_url,
            }
            for d in notices_docs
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
    from app.ws_events import publish_event
    publish_event("money_tracking_updated", client_folder=tx.client_id)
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
    from app.ws_events import publish_event
    publish_event("money_tracking_updated", client_folder=tx.client_id)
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
    if statement and statement.type == "cash":
        # Condition 9: A receipt already matched to bank cannot be reused on cash
        existing_bank_match = (
            db.query(MoneyMatch)
            .filter(MoneyMatch.document_id == doc.id, MoneyMatch.status == "confirmed")
            .all()
        )
        for bm in existing_bank_match:
            btx = db.get(MoneyTransaction, bm.transaction_id)
            bst = db.get(MoneyStatement, btx.statement_id) if btx else None
            if bst and bst.type == "bank":
                raise HTTPException(409, "This receipt is already matched to a bank transaction and cannot be reused for cash.")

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
    from app.ws_events import publish_event
    publish_event("money_tracking_updated", client_folder=tx.client_id)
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
    from app.ws_events import publish_event
    publish_event("money_tracking_updated", client_folder=m.client_id)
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
    from app.services.money_tracking_service import clean_counterparty_label, create_or_merge_action_request
    from app.ws_events import publish_event

    alert = db.get(MoneyAlert, alert_id)
    if not alert:
        raise HTTPException(404, "Alert not found.")

    count = 0
    requested_items: list[dict[str, Any]] = []
    if alert.type in STATEMENT_ALERT_TYPES:
        msg = payload.note.strip() or f"Please upload a corrected statement. {alert.message}"
        stmt = db.get(MoneyStatement, alert.statement_id) if alert.statement_id else None
        acct_label = (
            f"{stmt.bank_name or 'Bank'} ···· {(stmt.iban or '')[-4:]}"
            if stmt and stmt.type == "bank" and stmt.iban
            else (stmt.bank_name or stmt.cash_method or "Statement") if stmt else "Statement"
        )
        requested_items.append({
            "statement_id": alert.statement_id or "",
            "date": (stmt.period_to or stmt.month) if stmt else alert.month,
            "clean_counterparty": acct_label,
            "amount": stmt and from_cents(stmt.closing_balance_cents) or "0.00",
            "currency": stmt.currency if stmt else "EUR",
            "account_label": acct_label,
            "month": (stmt.month if stmt else alert.month) or "",
            "reason": alert.type,
        })
        count = 1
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
        rows = q.order_by(MoneyTransaction.date.desc()).limit(50).all()
        stmt_map = {
            s.id: s
            for s in db.query(MoneyStatement).filter(MoneyStatement.client_id == alert.client_id).all()
        }
        for r in rows:
            st = stmt_map.get(r.statement_id)
            acct_label = (
                f"{st.bank_name or 'Bank'} ···· {(st.iban or '')[-4:]}"
                if st and st.type == "bank" and st.iban
                else (st.bank_name or st.cash_method or "Account") if st else "Account"
            )
            requested_items.append({
                "transaction_id": r.id,
                "date": r.date,
                "clean_counterparty": clean_counterparty_label(r.description, r.counterparty),
                "amount": from_cents(r.amount_out_cents),
                "currency": r.currency,
                "account_label": acct_label,
                "month": st.month if st else (r.date[:7] if len(r.date) >= 7 else ""),
                "reason": "partial_receipt" if r.status == "partial" else "missing_receipt",
            })
        msg = payload.note.strip() or (
            "Please upload receipts for: " + _outstanding_lines(rows, 10, count) if rows else alert.message
        )

    actor = _actor_name(staff, payload.actor_name)
    if requested_items:
        create_or_merge_action_request(
            db,
            client_id=alert.client_id,
            items=requested_items,
            admin_note=payload.note.strip(),
            requested_by=actor,
            summary_message=msg,
        )

    db.add(MoneyAuditLog(
        client_id=alert.client_id,
        actor_role="admin",
        actor_name=actor,
        action="request_missing_document",
        target_type="alert",
        target_id=alert.id,
        note=msg[:490],
    ))
    db.commit()
    publish_event("money_tracking_updated", client_folder=alert.client_id)
    publish_event("client_area_updated", client_folder=alert.client_id)
    return {
        "ok": True,
        "message_sent": msg,
        "transactions_count": count,
        "requested_items": requested_items,
    }



class BulkRequestIn(BaseModel):
    client_id: str
    transaction_ids: list[str]
    actor_name: str = "Admin"
    note: str = ""



class RequestStatementIn(BaseModel):
    month: str
    account_id: str | None = None
    bank_name: str = ""
    iban: str = ""
    note: str = ""
    actor_name: str = "Admin"


@router.post("/admin/client/{client_id}/request-statement")
def request_missing_statement_from_client(
    client_id: str,
    payload: RequestStatementIn,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Send a structured missing-statement request to the client app."""
    from app.services.money_tracking_service import create_or_merge_action_request
    from app.ws_events import publish_event

    cid = _safe_client_id(client_id)
    last4 = (payload.iban or "").strip()[-4:]
    acct_label = f"{payload.bank_name or 'Bank'} ···· {last4}" if last4 else (payload.bank_name or "Bank")
    note = payload.note.strip() or f"Please upload the missing bank statement for {payload.month}."
    req_item = {
        "statement_id": f"missing_stmt:{cid}:{payload.month}:{payload.account_id or ''}",
        "date": payload.month,
        "clean_counterparty": f"Missing bank statement ({payload.month})",
        "amount": "0.00",
        "currency": "EUR",
        "account_label": acct_label,
        "month": payload.month,
        "reason": "missing_statement",
    }
    res = create_or_merge_action_request(
        db,
        client_id=cid,
        items=[req_item],
        admin_note=note,
        requested_by=payload.actor_name or "Admin",
    )
    publish_event("money_tracking_updated", client_folder=cid)
    publish_event("client_area_updated", area="fibu", client_folder=cid)
    return {"ok": True, **res}


@router.post("/admin/transactions/bulk-request")
def bulk_request_missing_documents(
    payload: BulkRequestIn,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    from app.services.money_tracking_service import clean_counterparty_label, create_or_merge_action_request
    from app.ws_events import publish_event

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

    requested_items = []
    for tx in outstanding:
        st = statements.get(tx.statement_id)
        acct_label = (
            f"{st.bank_name or 'Bank'} ···· {(st.iban or '')[-4:]}"
            if st and st.type == "bank" and st.iban
            else (st.bank_name or st.cash_method or "Account") if st else "Account"
        )
        requested_items.append({
            "transaction_id": tx.id,
            "date": tx.date,
            "clean_counterparty": clean_counterparty_label(tx.description, tx.counterparty),
            "amount": from_cents(tx.amount_out_cents),
            "currency": tx.currency,
            "account_label": acct_label,
            "month": st.month if st else (tx.date[:7] if len(tx.date) >= 7 else ""),
            "reason": "partial_receipt" if tx.status == "partial" else "missing_receipt",
        })

    msg = payload.note.strip() or (
        "Missing documents requested for: " + _outstanding_lines(outstanding, 10, len(outstanding))
    )
    actor = _actor_name(staff, payload.actor_name)
    create_or_merge_action_request(
        db,
        client_id=payload.client_id,
        items=requested_items,
        admin_note=payload.note.strip(),
        requested_by=actor,
        summary_message=msg,
    )
    db.add(MoneyAuditLog(
        client_id=payload.client_id,
        actor_role="admin",
        actor_name=actor,
        action="bulk_request_documents",
        target_type="transaction_batch",
        target_id=f"{len(outstanding)}_items",
        note=msg[:490],
    ))
    db.commit()
    publish_event("money_tracking_updated", client_folder=payload.client_id)
    publish_event("client_area_updated", client_folder=payload.client_id)
    return {
        "ok": True,
        "message_sent": msg,
        "count": len(outstanding),
        "skipped": len(txs) - len(outstanding),
        "requested_items": requested_items,
    }



def _delete_drive_files_from_db(
    db: Session,
    cid: str,
    drive_ids: set[str],
    filenames: set[str],
) -> None:
    """Delete DriveFile (and linked ExtractedDocument/Booking) from DB without deleting from Google Drive."""
    from app.models import Booking, DriveFile, ExtractedDocument

    matched_dfs: dict[str, DriveFile] = {}
    for did in drive_ids:
        if not did:
            continue
        df = None
        try:
            df = db.query(DriveFile).filter(DriveFile.id == uuid.UUID(did), DriveFile.client_folder == cid).first()
        except (ValueError, TypeError, AttributeError):
            df = None
        if not df:
            df = db.query(DriveFile).filter(DriveFile.drive_file_id == did, DriveFile.client_folder == cid).first()
        if df:
            matched_dfs[str(df.id)] = df

    clean_fnames = {f.strip().lower() for f in filenames if f and f.strip()}
    if clean_fnames:
        for df in db.query(DriveFile).filter(DriveFile.client_folder == cid).all():
            if (df.filename or "").strip().lower() in clean_fnames:
                matched_dfs[str(df.id)] = df

    for df in matched_dfs.values():
        ext_docs = db.query(ExtractedDocument).filter(ExtractedDocument.source_drive_file_id == df.id).all()
        if ext_docs:
            ext_ids = [ed.id for ed in ext_docs]
            db.query(Booking).filter(Booking.document_id.in_(ext_ids)).delete(synchronize_session=False)
            db.query(ExtractedDocument).filter(ExtractedDocument.id.in_(ext_ids)).delete(synchronize_session=False)
        db.delete(df)


@router.delete("/admin/accounts/{account_id}")
def delete_money_account_cascade(
    account_id: str,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Delete a bank/cash account and cascade-remove statements, transactions, alerts, client records, DB files, and OCR (Google Drive preserved)."""
    from app.models import ClientAreaRecord
    from app.services.paddle_ocr_service import delete_matching_ocr_records
    from app.ws_events import publish_event

    acct = db.get(MoneyAccount, account_id)
    if not acct:
        raise HTTPException(404, "Account not found.")
    cid = acct.client_id
    acct_iban = (acct.iban or "").upper()

    stmts = [
        s
        for s in db.query(MoneyStatement).filter(MoneyStatement.client_id == cid).all()
        if s.account_id == acct.id or (acct_iban and normalize_iban(s.iban or "") == acct_iban)
    ]
    stmt_ids = [s.id for s in stmts]
    drive_ids = {s.drive_file_id for s in stmts if s.drive_file_id}
    filenames = {s.filename for s in stmts if s.filename}

    if stmt_ids:
        tx_ids = [t.id for t in db.query(MoneyTransaction).filter(MoneyTransaction.statement_id.in_(stmt_ids)).all()]
        if tx_ids:
            db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(tx_ids)).delete(synchronize_session=False)
            db.query(MoneyAlert).filter(MoneyAlert.transaction_id.in_(tx_ids)).delete(synchronize_session=False)
            db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(tx_ids)).delete(synchronize_session=False)
        db.query(MoneyAlert).filter(MoneyAlert.statement_id.in_(stmt_ids)).delete(synchronize_session=False)
        db.query(MoneyStatement).filter(MoneyStatement.id.in_(stmt_ids)).delete(synchronize_session=False)

    all_fibu_recs = db.query(ClientAreaRecord).filter(ClientAreaRecord.client_folder == cid, ClientAreaRecord.area == "fibu").all()
    deleted_bank_rec_ids: set[str] = {acct.id}
    for rec in all_fibu_recs:
        rdata = rec.data if isinstance(rec.data, dict) else {}
        if rec.record_type == "bank_account" and (
            str(rdata.get("money_account_id") or "") == acct.id
            or (acct_iban and normalize_iban(str(rdata.get("iban") or "")) == acct_iban)
            or str(rec.id) == acct.id
        ):
            deleted_bank_rec_ids.add(str(rec.id))
            db.delete(rec)

    for rec in all_fibu_recs:
        rdata = rec.data if isinstance(rec.data, dict) else {}
        if rec.record_type == "bookkeeping_submission" and (
            str(rdata.get("file_id") or "") in drive_ids
            or str(rdata.get("money_account_id") or "") == acct.id
            or str(rdata.get("bank_account_id") or "") == acct.id
            or str(rdata.get("account_id") or "") in deleted_bank_rec_ids
            or (acct_iban and normalize_iban(str(rdata.get("account_iban") or "")) == acct_iban)
        ):
            if rdata.get("file_id"):
                drive_ids.add(str(rdata.get("file_id")))
            if rdata.get("file_name"):
                filenames.add(str(rdata.get("file_name")))
            db.delete(rec)

    _delete_drive_files_from_db(db, cid, drive_ids, filenames)
    if drive_ids:
        linked_docs = (
            db.query(MoneyDocument)
            .filter(MoneyDocument.client_id == cid, MoneyDocument.drive_file_id.in_(list(drive_ids)))
            .all()
        )
        if linked_docs:
            ld_ids = [d.id for d in linked_docs]
            db.query(MoneyMatch).filter(MoneyMatch.document_id.in_(ld_ids)).delete(synchronize_session=False)
            db.query(MoneyDocument).filter(MoneyDocument.id.in_(ld_ids)).delete(synchronize_session=False)
    for fname in filenames:
        delete_matching_ocr_records(client_folder=cid, filename=fname)

    db.delete(acct)
    db.commit()
    run_reconciliation_checks(db, cid)
    publish_event("money_tracking_updated", client_folder=cid)
    publish_event("client_area_updated", client_folder=cid)
    publish_event("files_updated", client_folder=cid)
    return {"ok": True, "deleted_account_id": account_id, "deleted_statements": len(stmt_ids)}


@router.delete("/admin/statements/{statement_id}")
def delete_money_statement_cascade(
    statement_id: str,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Delete a MoneyStatement from DB and cascade-remove transactions, matches, alerts, ClientAreaRecord, DriveFile, and OCR (Google Drive preserved)."""
    from app.models import ClientAreaRecord
    from app.services.paddle_ocr_service import delete_matching_ocr_records
    from app.ws_events import publish_event

    stmt = db.get(MoneyStatement, statement_id)
    if not stmt:
        raise HTTPException(404, "Statement not found.")
    cid = stmt.client_id
    did = stmt.drive_file_id
    fname = stmt.filename

    tx_rows = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == stmt.id).all()
    tx_ids = [t.id for t in tx_rows]
    entry_rec_ids = {
        t.note.replace("Client cash entry ", "", 1).strip()
        for t in tx_rows
        if (t.note or "").startswith("Client cash entry ")
    }
    if tx_ids:
        db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(tx_ids)).delete(synchronize_session=False)
        db.query(MoneyAlert).filter(MoneyAlert.transaction_id.in_(tx_ids)).delete(synchronize_session=False)
        db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(tx_ids)).delete(synchronize_session=False)
    db.query(MoneyAlert).filter(MoneyAlert.statement_id == stmt.id).delete(synchronize_session=False)
    db.delete(stmt)

    _delete_drive_files_from_db(db, cid, {did} if did else set(), {fname} if fname else set())
    if fname:
        delete_matching_ocr_records(client_folder=cid, filename=fname)
    for rec in db.query(ClientAreaRecord).filter(ClientAreaRecord.client_folder == cid, ClientAreaRecord.area == "fibu").all():
        rdata = rec.data if isinstance(rec.data, dict) else {}
        if (
            str(rec.id) in entry_rec_ids
            or (did and str(rdata.get("file_id") or "") == did)
            or (fname and str(rdata.get("file_name") or "") == fname)
        ):
            db.delete(rec)

    db.commit()
    run_reconciliation_checks(db, cid)
    publish_event("money_tracking_updated", client_folder=cid)
    publish_event("client_area_updated", client_folder=cid)
    publish_event("files_updated", client_folder=cid)
    return {"ok": True, "deleted_statement_id": statement_id}


@router.delete("/admin/transactions/{tx_id}")
def delete_money_transaction_cascade(
    tx_id: str,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Delete a single MoneyTransaction (admin-only), recalculate parent statement, and remove linked ClientAreaRecord if it was a client cash entry."""
    from app.models import ClientAreaRecord
    from app.ws_events import publish_event

    tx = db.get(MoneyTransaction, tx_id)
    if not tx:
        raise HTTPException(404, "Transaction not found.")
    cid = tx.client_id
    sid = tx.statement_id
    tx_note = tx.note or ""

    db.query(MoneyMatch).filter(MoneyMatch.transaction_id == tx.id).delete(synchronize_session=False)
    db.query(MoneyAlert).filter(MoneyAlert.transaction_id == tx.id).delete(synchronize_session=False)
    db.delete(tx)

    if tx_note.startswith("Client cash entry "):
        entry_rec_id = tx_note.replace("Client cash entry ", "", 1).strip()
        for rec in db.query(ClientAreaRecord).filter(
            ClientAreaRecord.client_folder == cid,
            ClientAreaRecord.area == "fibu",
        ).all():
            if str(rec.id) == entry_rec_id:
                db.delete(rec)

    db.flush()
    if sid:
        parent_stmt = db.get(MoneyStatement, sid)
        if parent_stmt is not None:
            remaining = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == sid).all()
            if not remaining and parent_stmt.source == "manual":
                db.query(MoneyAlert).filter(MoneyAlert.statement_id == sid).delete(synchronize_session=False)
                db.delete(parent_stmt)
            else:
                parent_stmt.total_in_cents = sum(item.amount_in_cents for item in remaining)
                parent_stmt.total_out_cents = sum(item.amount_out_cents for item in remaining)
                if parent_stmt.source == "manual":
                    parent_stmt.closing_balance_cents = (
                        parent_stmt.opening_balance_cents
                        + parent_stmt.total_in_cents
                        - parent_stmt.total_out_cents
                    )

    db.commit()
    run_reconciliation_checks(db, cid)
    publish_event("money_tracking_updated", client_folder=cid)
    publish_event("client_area_updated", client_folder=cid)
    return {"ok": True, "deleted_transaction_id": tx_id}


@router.delete("/admin/documents/{doc_id}")
def delete_money_document_cascade(
    doc_id: str,
    entire_file: bool = Query(True),
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Delete a MoneyDocument (or entire multi-page uploaded file) from DB and cascade-remove links, ClientAreaRecord, DriveFile, and OCR (Google Drive preserved)."""
    from app.models import ClientAreaRecord
    from app.services.paddle_ocr_service import delete_matching_ocr_records
    from app.ws_events import publish_event

    doc = db.get(MoneyDocument, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found.")
    cid = doc.client_id
    did = doc.drive_file_id
    fname = doc.filename
    base_fname = re.sub(r"\s*\(p\.\d+(?:-\d+)?\)$", "", fname or "")

    docs_to_delete = [doc]
    if entire_file:
        sibling_q = db.query(MoneyDocument).filter(MoneyDocument.client_id == cid)
        if did:
            siblings = sibling_q.filter(MoneyDocument.drive_file_id == did).all()
        elif base_fname:
            siblings = [
                d for d in sibling_q.all()
                if re.sub(r"\s*\(p\.\d+(?:-\d+)?\)$", "", d.filename or "") == base_fname
            ]
        else:
            siblings = []
        if siblings:
            docs_to_delete = siblings

    for d_item in docs_to_delete:
        db.query(MoneyMatch).filter(MoneyMatch.document_id == d_item.id).delete(synchronize_session=False)
        db.delete(d_item)

    _delete_drive_files_from_db(db, cid, {did} if did else set(), {base_fname} if base_fname else set())
    if base_fname:
        delete_matching_ocr_records(client_folder=cid, filename=base_fname)
    for rec in db.query(ClientAreaRecord).filter(ClientAreaRecord.client_folder == cid, ClientAreaRecord.area == "fibu").all():
        rdata = rec.data if isinstance(rec.data, dict) else {}
        rec_fname = re.sub(r"\s*\(p\.\d+(?:-\d+)?\)$", "", str(rdata.get("file_name") or ""))
        if (did and str(rdata.get("file_id") or "") == did) or (base_fname and rec_fname == base_fname):
            db.delete(rec)

    db.commit()
    run_reconciliation_checks(db, cid)
    publish_event("money_tracking_updated", client_folder=cid)
    publish_event("client_area_updated", client_folder=cid)
    publish_event("files_updated", client_folder=cid)
    return {"ok": True, "deleted_document_id": doc_id, "deleted_count": len(docs_to_delete)}


class GenerateCsvIn(BaseModel):
    month: str
    scope: str = "bank"  # bank | cash
    account_id: str | None = None
    actor_name: str = "Admin"


@router.post("/admin/client/{client_id}/generate-csv")
def generate_agenda_csv(
    client_id: str,
    payload: GenerateCsvIn,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Generate an Agenda/DATEV CSV for a month once all items are matched/explained (0 open)."""
    from app.models import DriveFile
    from app.ws_events import publish_event

    cid = _safe_client_id(client_id)
    scope = payload.scope.strip().lower()
    if scope not in ("bank", "cash"):
        raise HTTPException(400, "scope must be 'bank' or 'cash'.")

    stmt_q = db.query(MoneyStatement).filter(
        MoneyStatement.client_id == cid,
        MoneyStatement.type == scope,
        MoneyStatement.month == payload.month,
    )
    if payload.account_id:
        stmt_q = stmt_q.filter(MoneyStatement.account_id == payload.account_id)
    stmts = stmt_q.all()
    if not stmts:
        raise HTTPException(404, f"No {scope} statements found for {payload.month}.")

    stmt_ids = [s.id for s in stmts]
    txs = (
        db.query(MoneyTransaction)
        .filter(MoneyTransaction.statement_id.in_(stmt_ids))
        .order_by(MoneyTransaction.date.asc())
        .all()
    )
    open_txs = [t for t in txs if t.amount_out_cents > 0 and t.status in ("unmatched", "partial")]
    if open_txs:
        raise HTTPException(409, f"Cannot generate CSV while {len(open_txs)} open item(s) remain.")

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["Datum", "Buchungstext", "Soll/Haben", "Betrag", "Konto", "Gegenkonto", "Status"])
    contra = "1200" if scope == "bank" else "1000"
    for t in txs:
        is_out = int(t.amount_out_cents) > 0
        amt_c = int(t.amount_out_cents) if is_out else int(t.amount_in_cents)
        writer.writerow([
            t.date,
            _sanitize_export_text(t.description),
            "S" if is_out else "H",
            from_cents(amt_c).replace(".", ","),
            "4900" if is_out else "8400",
            contra,
            t.status,
        ])
    csv_text = buf.getvalue()
    csv_filename = f"Agenda_{scope}_{_safe_filename(payload.month)}.csv"

    db.add(MoneyAuditLog(
        client_id=cid,
        actor_role="admin",
        actor_name=_actor_name(staff, payload.actor_name),
        action="generate_agenda_csv",
        target_type="month",
        target_id=f"{scope}:{payload.month}",
        note=f"Generated {csv_filename} ({len(txs)} rows)",
    ))
    year_num = int(payload.month[:4]) if re.match(r"^\d{4}-\d{2}$", payload.month) else datetime.utcnow().year
    month_num = int(payload.month[5:7]) if re.match(r"^\d{4}-\d{2}$", payload.month) else None
    db.add(DriveFile(
        client_folder=cid,
        category="Accounting",
        year=year_num,
        month=month_num,
        is_csv=True,
        filename=csv_filename,
        mime_type="text/csv",
        size_bytes=len(csv_text.encode("utf-8")),
        drive_file_id=f"local_csv_{cid}_{scope}_{payload.month}",
        drive_folder_id=f"local_{cid}_csv",
    ))
    db.commit()
    publish_event("money_tracking_updated", client_folder=cid)
    publish_event("files_updated", client_folder=cid, extra={"action": "csv"})
    return {"ok": True, "filename": csv_filename, "rows": len(txs), "csv": csv_text}


@router.post("/admin/client/{client_id}/cleanup")
def cleanup_client_money_data(
    client_id: str,
    reset_all: bool = Query(False),
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Clean orphaned/carryover Money Tracking rows or reset all client Money Tracking data."""
    cid = _safe_client_id(client_id)
    if reset_all:
        matches_deleted = db.query(MoneyMatch).filter(MoneyMatch.client_id == cid).delete(synchronize_session=False)
        alerts_deleted = db.query(MoneyAlert).filter(MoneyAlert.client_id == cid).delete(synchronize_session=False)
        txs_deleted = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).delete(synchronize_session=False)
        docs_deleted = db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).delete(synchronize_session=False)
        stmts_deleted = db.query(MoneyStatement).filter(MoneyStatement.client_id == cid).delete(synchronize_session=False)
        logs_deleted = db.query(MoneyAuditLog).filter(MoneyAuditLog.client_id == cid).delete(synchronize_session=False)
        db.commit()
        from app.ws_events import publish_event
        publish_event("money_tracking_updated", client_folder=cid)
        return {
            "ok": True,
            "reset_all": True,
            "deleted": {
                "statements": stmts_deleted,
                "transactions": txs_deleted,
                "documents": docs_deleted,
                "matches": matches_deleted,
                "alerts": alerts_deleted,
                "audit_logs": logs_deleted,
            },
        }

    active_bank_ibans = {
        normalize_iban(a.iban)
        for a in db.query(MoneyAccount)
        .filter(MoneyAccount.client_id == cid, MoneyAccount.type == "bank", MoneyAccount.active.is_(True))
        .all()
        if a.iban
    }
    if active_bank_ibans:
        orphan_iban_stmts = [
            s
            for s in db.query(MoneyStatement).filter(MoneyStatement.client_id == cid, MoneyStatement.type == "bank").all()
            if s.iban and normalize_iban(s.iban) not in active_bank_ibans
        ]
        if orphan_iban_stmts:
            o_stmt_ids = [s.id for s in orphan_iban_stmts]
            o_tx_ids = [t.id for t in db.query(MoneyTransaction).filter(MoneyTransaction.statement_id.in_(o_stmt_ids)).all()]
            if o_tx_ids:
                db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(o_tx_ids)).delete(synchronize_session=False)
                db.query(MoneyAlert).filter(MoneyAlert.transaction_id.in_(o_tx_ids)).delete(synchronize_session=False)
                db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(o_tx_ids)).delete(synchronize_session=False)
            db.query(MoneyAlert).filter(MoneyAlert.statement_id.in_(o_stmt_ids)).delete(synchronize_session=False)
            db.query(MoneyStatement).filter(MoneyStatement.id.in_(o_stmt_ids)).delete(synchronize_session=False)

    # Normalize any YYYY-MM-DD statement months to YYYY-MM and deduplicate duplicate statements
    all_stmts_clean = (
        db.query(MoneyStatement)
        .filter(MoneyStatement.client_id == cid)
        .order_by(MoneyStatement.created_at.desc())
        .all()
    )
    for st in all_stmts_clean:
        if st.month and len(st.month) > 7 and re.match(r"^\d{4}-\d{2}", st.month):
            st.month = st.month[:7]

    seen_stmt_sigs: set[tuple[str, str, str, int, int]] = set()
    seen_cash_file_sigs: set[tuple[str, str, str]] = set()
    dup_stmt_ids: list[str] = []
    for st in all_stmts_clean:
        sig = (
            st.type or "",
            normalize_iban(st.iban or ""),
            st.month or "",
            int(st.opening_balance_cents or 0),
            int(st.closing_balance_cents or 0),
        )
        cash_sig = (
            st.type or "",
            st.month or "",
            (st.filename or "").strip().lower(),
        )
        if sig in seen_stmt_sigs or (st.type == "cash" and st.filename and cash_sig in seen_cash_file_sigs):
            dup_stmt_ids.append(st.id)
        else:
            seen_stmt_sigs.add(sig)
            if st.type == "cash" and st.filename:
                seen_cash_file_sigs.add(cash_sig)
    if dup_stmt_ids:
        d_tx_ids = [t.id for t in db.query(MoneyTransaction).filter(MoneyTransaction.statement_id.in_(dup_stmt_ids)).all()]
        if d_tx_ids:
            db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(d_tx_ids)).delete(synchronize_session=False)
            db.query(MoneyAlert).filter(MoneyAlert.transaction_id.in_(d_tx_ids)).delete(synchronize_session=False)
            db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(d_tx_ids)).delete(synchronize_session=False)
        db.query(MoneyAlert).filter(MoneyAlert.statement_id.in_(dup_stmt_ids)).delete(synchronize_session=False)
        db.query(MoneyStatement).filter(MoneyStatement.id.in_(dup_stmt_ids)).delete(synchronize_session=False)

    # Deduplicate duplicate MoneyAccount rows (e.g. duplicate Cash Book or duplicate IBAN)
    active_accts = (
        db.query(MoneyAccount)
        .filter(MoneyAccount.client_id == cid, MoneyAccount.active.is_(True))
        .all()
    )
    primary_acct_by_sig: dict[tuple[str, str, str], MoneyAccount] = {}
    for acct in active_accts:
        if acct.type == "bank" and acct.iban:
            acct_sig = ("bank", normalize_iban(acct.iban), "")
        else:
            acct_sig = (
                acct.type or "cash",
                (acct.custodian or "").strip().lower(),
                (acct.cash_method or "").strip().lower(),
            )
        primary = primary_acct_by_sig.get(acct_sig)
        if primary is None:
            primary_acct_by_sig[acct_sig] = acct
        else:
            for st in db.query(MoneyStatement).filter(MoneyStatement.account_id == acct.id).all():
                st.account_id = primary.id
            acct.active = False

    # Deduplicate duplicate MoneyDocument rows (keep linked or newest)
    all_docs_clean = db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).all()
    confirmed_doc_ids = {
        m.document_id
        for m in db.query(MoneyMatch).filter(MoneyMatch.client_id == cid, MoneyMatch.status == "confirmed").all()
    }
    all_docs_clean.sort(key=lambda d: (0 if d.id in confirmed_doc_ids else 1, str(d.created_at or "")))
    seen_doc_sigs: set[tuple[str, str, int]] = set()
    for doc_row in all_docs_clean:
        doc_sig = (
            (doc_row.filename or "").strip().lower(),
            doc_row.month or "",
            int(doc_row.amount_cents or 0),
        )
        if doc_sig in seen_doc_sigs:
            db.query(MoneyMatch).filter(MoneyMatch.document_id == doc_row.id).delete(synchronize_session=False)
            db.delete(doc_row)
        else:
            seen_doc_sigs.add(doc_sig)

    valid_stmt_ids = [
        row[0]
        for row in db.query(MoneyStatement.id).filter(MoneyStatement.client_id == cid).all()
    ]
    orphan_q = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid)
    if valid_stmt_ids:
        orphan_q = orphan_q.filter(~MoneyTransaction.statement_id.in_(valid_stmt_ids))
    orphan_txs = orphan_q.all()
    orphans_deleted = 0
    if orphan_txs:
        orphan_ids = [t.id for t in orphan_txs]
        db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(orphan_ids)).delete(synchronize_session=False)
        db.query(MoneyAlert).filter(MoneyAlert.transaction_id.in_(orphan_ids)).delete(synchronize_session=False)
        orphans_deleted = db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(orphan_ids)).delete(synchronize_session=False)

    unresolved_cleared = db.query(MoneyAlert).filter(
        MoneyAlert.client_id == cid,
        MoneyAlert.resolved.is_(False),
    ).delete(synchronize_session=False)
    db.commit()

    # Re-process existing MoneyDocument rows that have OCR records using the latest extractor
    reprocessed_docs = 0
    existing_docs = (
        db.query(MoneyDocument)
        .filter(MoneyDocument.client_id == cid, MoneyDocument.drive_file_id != "")
        .all()
    )
    if existing_docs:
        from app.services.money_tracking_service import ingest_bookkeeping_upload_to_money_tracking
        from app.services.paddle_ocr_service import (
            _extract_pdf_pages_and_text,
            get_all_ocr_records,
            get_or_create_record_file,
            save_ocr_record,
        )

        ocr_recs = get_all_ocr_records(client_folder=cid)
        seen_drive_ids: set[str] = set()
        for zd in existing_docs:
            if zd.drive_file_id in seen_drive_ids:
                continue
            seen_drive_ids.add(zd.drive_file_id)
            base_fname = re.sub(r"\s*\(p\.\d+\)$", "", zd.filename or "")
            rec = next((r for r in ocr_recs if r.get("filename") == base_fname), None)
            if not rec:
                continue
            if not str(rec.get("raw_text") or "").strip() and base_fname.lower().endswith(".pdf"):
                try:
                    fbytes, _ = get_or_create_record_file(rec)
                    if fbytes:
                        ftext, flines = _extract_pdf_pages_and_text(fbytes)
                        if ftext:
                            rec["raw_text"] = ftext[:30000]
                            rec["lines"] = flines[:500]
                            rec["lines_count"] = len(flines)
                            save_ocr_record(rec)
                except Exception:
                    pass
            if str(rec.get("raw_text") or "").strip() or rec.get("pages") or rec.get("lines"):
                res_ing = ingest_bookkeeping_upload_to_money_tracking(
                    db,
                    client_id=cid,
                    file_bytes=b"",
                    filename=base_fname,
                    ocr_record=rec,
                    document_type=zd.document_type or "Receipt",
                    month=zd.month or "",
                    file_url=zd.file_url or "",
                    drive_file_id=zd.drive_file_id,
                )
                reprocessed_docs += len(res_ing.get("document_ids") or [])

    run_reconciliation_checks(db, cid)
    from app.ws_events import publish_event
    publish_event("money_tracking_updated", client_folder=cid)
    return {
        "ok": True,
        "reset_all": False,
        "orphans_deleted": orphans_deleted,
        "unresolved_alerts_cleared": unresolved_cleared,
        "reprocessed_documents": reprocessed_docs,
    }


@router.get("/admin/client/{client_id}/export.xlsx", dependencies=[Depends(require_staff)])
def export_client_money_xlsx(
    client_id: str,
    month: str | None = Query(None),
    iban: str | None = Query(None),
    stmt_type: str | None = Query(None, alias="type"),
    db: Session = Depends(get_db),
):
    import openpyxl

    detail = get_admin_client_money_detail(  # noqa: F821  (existing function in the router)
        client_id=client_id, month=month, iban=iban, stmt_type=stmt_type, status=None, db=db
    )
    wb = openpyxl.Workbook()

    ws = wb.active
    ws.title = "Summary"
    s = detail["summary"]
    export_dt = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    _add_sheet_rows(
        ws,
        ["Item", "Value"],
        [
            ["Client", client_id],
            ["Period", month or "All Months"],
            ["Exported At", export_dt],
            ["Health", detail["health"]],
            ["Currency", detail["currency"]],
            ["Statements", len(detail["statements"])],
            ["Transactions", len(detail["transactions"])],
            ["Receipts & Invoices", len(detail.get("documents") or [])],
            ["Notices & Reminders", len(detail.get("notices") or [])],
            ["Total In", _num(s["total_in"])],
            ["Total Out", _num(s["total_out"])],
            ["Matched to Receipt", _num(s.get("receipt_matched", s["documented"]))],
            ["Explained Only", _num(s.get("explained_only", "0.00"))],
            ["Total Covered", _num(s["documented"])],
            ["Missing Proof", _num(s["unexplained"])],
            ["Receipt Coverage %", s["progress_pct"]],
        ],
        status_cols=frozenset({1}),
    )

    _add_sheet_rows(
        wb.create_sheet("Statements"),
        ["Type", "Bank / Cash Method", "IBAN", "Account Holder", "Month", "Period From", "Period To",
         "Currency", "Opening", "Closing", "Total In", "Total Out", "Balance Status", "Diff", "Source", "Status"],
        [
            [st["type"], st["bank_name"] or st["cash_method"], st["iban"], st["custodian"], st["month"],
             st.get("period_from", ""), st.get("period_to", ""), st["currency"],
             _num(st["opening_balance"]), _num(st["closing_balance"]), _num(st["total_in"]), _num(st["total_out"]),
             st["balance_status"], _num(st["balance_diff"]), st["source"], st["status"]]
            for st in detail["statements"]
        ],
        money_cols=frozenset({8, 9, 10, 11, 13}),
        sum_cols=frozenset({8, 9, 10, 11, 13}),
        status_cols=frozenset({12, 15}),
    )

    _add_sheet_rows(
        wb.create_sheet("Transactions"),
        ["Date", "Counterparty", "Description", "Amount In", "Amount Out", "Matched", "Difference",
         "Status", "Result", "Explanation / Note", "Currency"],
        [
            [t["date"], clean_counterparty_label(t["description"], t["counterparty"]), t["description"], _num(t["amount_in"]), _num(t["amount_out"]),
             _num(t["matched_amount"]), _num(t["difference"]), t["status"], t.get("result_label", t["status"]),
             t["note"], t["currency"]]
            for t in detail["transactions"]
        ],
        money_cols=frozenset({3, 4, 5, 6}),
        sum_cols=frozenset({3, 4, 5, 6}),
        status_cols=frozenset({7}),
    )

    _add_sheet_rows(
        wb.create_sheet("Receipts"),
        ["File & Page", "Type", "Vendor / Seller", "Date", "Amount", "Currency", "Status"],
        [
            [d["filename"], d["document_type"], d["vendor"], d["date"], _num(d["amount"]),
             d["currency"], d.get("receipt_status") or ("Matched" if d.get("is_linked") else "Not found on this statement")]
            for d in (detail.get("documents") or [])
        ],
        money_cols=frozenset({4}),
        sum_cols=frozenset({4}),
        status_cols=frozenset({6}),
    )

    open_tx = [t for t in detail["transactions"] if t["status"] in ("unmatched", "partial")]
    _add_sheet_rows(
        wb.create_sheet("Missing List"),
        ["Date", "Counterparty", "Description", "Amount Out", "Unexplained Diff", "Result", "Currency"],
        [
            [t["date"], clean_counterparty_label(t["description"], t["counterparty"]), t["description"], _num(t["amount_out"]),
             _num(t["difference"]), t.get("result_label", t["status"]), t["currency"]]
            for t in open_tx
        ],
        money_cols=frozenset({3, 4}),
        sum_cols=frozenset({3, 4}),
    )

    _add_sheet_rows(
        wb.create_sheet("Notices"),
        ["Filename", "Type", "Issuer", "Due Date", "Amount", "Currency"],
        [
            [n["filename"], n["document_type"], n["vendor"], n["due_date"], _num(n["amount"]), n["currency"]]
            for n in (detail.get("notices") or [])
        ],
        money_cols=frozenset({4}),
        sum_cols=frozenset({4}),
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
    iban: str | None = Query(None),
    stmt_type: str | None = Query(None, alias="type"),
    tz: str = Query("Europe/Berlin"),
    db: Session = Depends(get_db),
):
    """Structured accountant-grade reconciliation report PDF matching current screen filters and calculation."""
    detail = get_admin_client_money_detail(  # noqa: F821  (existing function in the router)
        client_id=client_id, month=month, iban=iban, stmt_type=stmt_type, status=None, db=db
    )
    pdf_bytes = _build_structured_reconciliation_pdf(
        client_id, month, detail, iban=iban, stmt_type=stmt_type, tz_name=tz
    )
    filename = f"{_safe_filename(client_id)}_Reconciliation_{_safe_filename(month or 'all')}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Money-Data-Version": str(detail.get("data_version") or ""),
            "X-Money-Provisional": "1" if detail.get("is_provisional") else "0",
            "Access-Control-Expose-Headers": "X-Money-Data-Version, X-Money-Provisional",
        },
    )


@router.post("/admin/accounts/{account_id}/approve", dependencies=[Depends(require_staff)])
def approve_new_money_account(
    account_id: str,
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Approve an auto-created 'New, please check' bank account."""
    acct = db.get(MoneyAccount, account_id)
    if not acct:
        raise HTTPException(status_code=404, detail="Account not found")
    acct.needs_admin_check = False
    open_alerts = (
        db.query(MoneyAlert)
        .filter(
            MoneyAlert.client_id == acct.client_id,
            MoneyAlert.type == "new_account_check",
            MoneyAlert.resolved.is_(False),
        )
        .all()
    )
    for al in open_alerts:
        if not acct.iban or acct.iban[-4:] in (al.message or ""):
            al.resolved = True
            al.resolved_by = staff.get("username") or "admin"
    db.commit()
    try:
        from app.ws_events import publish_event
        publish_event("money_tracking_updated", client_folder=acct.client_id)
    except Exception:
        pass
    return {"ok": True, "account_id": acct.id, "client_id": acct.client_id}


def _build_cash_repair_plan(db: Session, cid: str) -> dict[str, Any]:
    """Inspect existing Cash statements & transactions and return old vs new repair preview without mutating DB."""
    from app.services.money_tracking_service import _clean_cash_description

    cash_stmts = (
        db.query(MoneyStatement)
        .filter(MoneyStatement.client_id == cid, MoneyStatement.type == "cash")
        .order_by(MoneyStatement.created_at.desc())
        .all()
    )
    stmt_changes: list[dict[str, Any]] = []
    tx_changes: list[dict[str, Any]] = []
    seen_cash_sigs: set[tuple[str, str]] = set()

    for st in cash_stmts:
        old_month = st.month or ""
        new_month = old_month[:7] if len(old_month) > 7 and re.match(r"^\d{4}-\d{2}", old_month) else old_month
        sig = (new_month, (st.filename or "").strip().lower())
        is_dup = bool(st.filename and sig in seen_cash_sigs)
        if st.filename:
            seen_cash_sigs.add(sig)

        st_txs = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == st.id).all()
        t_in = sum(int(t.amount_in_cents) for t in st_txs)
        t_out = sum(int(t.amount_out_cents) for t in st_txs)
        new_diff = int(st.closing_balance_cents or 0) - (int(st.opening_balance_cents or 0) + t_in - t_out)
        new_bal_status = "not_verified" if (st.balance_status == "not_verified") else ("verified" if new_diff == 0 else "mismatch")

        if is_dup or new_month != old_month or new_bal_status != st.balance_status or t_in != st.total_in_cents or t_out != st.total_out_cents:
            stmt_changes.append({
                "statement_id": st.id,
                "filename": st.filename,
                "action": "delete_duplicate" if is_dup else "update",
                "old": {
                    "month": old_month,
                    "opening": from_cents(st.opening_balance_cents),
                    "closing": from_cents(st.closing_balance_cents),
                    "total_in": from_cents(st.total_in_cents),
                    "total_out": from_cents(st.total_out_cents),
                    "balance_status": st.balance_status,
                },
                "new": None if is_dup else {
                    "month": new_month,
                    "opening": from_cents(st.opening_balance_cents),
                    "closing": from_cents(st.closing_balance_cents),
                    "total_in": from_cents(t_in),
                    "total_out": from_cents(t_out),
                    "balance_status": new_bal_status,
                },
            })

        for t in st_txs:
            cleaned_desc = _clean_cash_description(t.description or "")[:480]
            if cleaned_desc != (t.description or ""):
                tx_changes.append({
                    "transaction_id": t.id,
                    "statement_id": st.id,
                    "old_description": t.description,
                    "new_description": cleaned_desc,
                })

    return {
        "client_id": cid,
        "cash_statements_scanned": len(cash_stmts),
        "statement_changes": stmt_changes,
        "transaction_changes": tx_changes,
        "has_changes": bool(stmt_changes or tx_changes),
    }


@router.get("/admin/client/{client_id}/cash-repair-preview", dependencies=[Depends(require_staff)])
def preview_cash_repair(
    client_id: str,
    db: Session = Depends(get_db),
):
    """Admin-only dry-run preview showing old vs new values before repairing Cash records."""
    return _build_cash_repair_plan(db, _safe_client_id(client_id))


@router.post("/admin/client/{client_id}/cash-repair-apply", dependencies=[Depends(require_staff)])
def apply_cash_repair(
    client_id: str,
    confirm: bool = Query(False),
    staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    """Admin-only Cash repair: backs up existing Cash records first and applies only when confirm=true."""
    cid = _safe_client_id(client_id)
    plan = _build_cash_repair_plan(db, cid)
    if not confirm:
        return {"ok": False, "applied": False, "message": "Confirmation required (pass ?confirm=true after reviewing preview).", "preview": plan}

    # Back up current cash statements & transactions to MoneyAuditLog before modifying
    cash_stmts = db.query(MoneyStatement).filter(MoneyStatement.client_id == cid, MoneyStatement.type == "cash").all()
    cash_stmt_ids = {s.id for s in cash_stmts}
    cash_txs = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id.in_(list(cash_stmt_ids))).all() if cash_stmt_ids else []
    backup_payload = {
        "statements": [
            {
                "id": s.id,
                "month": s.month,
                "filename": s.filename,
                "opening_cents": s.opening_balance_cents,
                "closing_cents": s.closing_balance_cents,
                "balance_status": s.balance_status,
            }
            for s in cash_stmts
        ],
        "transactions": [
            {
                "id": t.id,
                "statement_id": t.statement_id,
                "date": t.date,
                "description": t.description,
                "in_cents": t.amount_in_cents,
                "out_cents": t.amount_out_cents,
            }
            for t in cash_txs
        ],
    }
    db.add(MoneyAuditLog(
        client_id=cid,
        actor_role="admin",
        actor_name=staff.get("username") or "Admin",
        action="cash_repair_backup",
        target_type="client",
        target_id=cid,
        note="Pre-repair backup of Cash statements and transactions",
        before=backup_payload,
        after=plan,
    ))

    for ch in plan["statement_changes"]:
        st = db.get(MoneyStatement, ch["statement_id"])
        if not st:
            continue
        if ch["action"] == "delete_duplicate":
            d_tx_ids = [t.id for t in db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == st.id).all()]
            if d_tx_ids:
                db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(d_tx_ids)).delete(synchronize_session=False)
                db.query(MoneyAlert).filter(MoneyAlert.transaction_id.in_(d_tx_ids)).delete(synchronize_session=False)
                db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(d_tx_ids)).delete(synchronize_session=False)
            db.query(MoneyAlert).filter(MoneyAlert.statement_id == st.id).delete(synchronize_session=False)
            db.delete(st)
        elif ch["new"]:
            st.month = ch["new"]["month"]
            st.total_in_cents = to_cents(ch["new"]["total_in"])
            st.total_out_cents = to_cents(ch["new"]["total_out"])
            st.balance_status = ch["new"]["balance_status"]

    for tch in plan["transaction_changes"]:
        tx = db.get(MoneyTransaction, tch["transaction_id"])
        if tx:
            tx.description = tch["new_description"]

    db.flush()
    run_reconciliation_checks(db, cid)
    db.commit()
    try:
        from app.ws_events import publish_event
        publish_event("money_tracking_updated", client_folder=cid)
    except Exception:
        pass
    return {"ok": True, "applied": True, "backup_logged": True, "applied_summary": plan}

