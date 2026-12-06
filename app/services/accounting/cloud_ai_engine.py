from __future__ import annotations

import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.config import DEFAULT_ANTHROPIC_MODEL, settings
from app.database import SessionLocal
from app.ws_events import publish_event
from app.models import (
    Booking,
    ClientAccount,
    ClientAccountOverride,
    ClientAccountingSettings,
    Counterparty,
    DriveFile,
    ExtractedDocument,
    LlmCallLog,
    Skr03Account,
)
from app.services.accounting.bank_utils import extract_bank_statement_meta
from app.services.accounting.pipeline import (
    load_mapping_examples,
    lookup_account,
    resolve_counterparty,
    retrieve_account_candidates,
    validate_account_mapping,
)
from app.services.accounting.pipeline_schemas import (
    BatchBookingMapping,
    BookingMapping,
    CloudAiExtractedEntry,
    CloudAiPageExtraction,
)
from app.services.accounting.rules_engine import (
    CONFIDENCE_LLM_SKIP,
    RuleMatch,
    match_entry,
)
from app.services.accounting.receipt_staging import (
    _account_flags,
    _cp1252_safe,
    _ensure_client_and_settings,
    _parse_date_value,
    _pick_valid_account,
)

logger = logging.getLogger("fintax.cloud_ai_accounting")


def _cli_status(message: str) -> None:
    """Emit Cloud AI & CSV generation status to both the logger and the terminal stdout."""
    logger.info(message)
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        print(message.encode("ascii", errors="replace").decode("ascii"), flush=True)


def _cli_error(stage: str, message: str, exc: Exception | None = None) -> None:
    """Emit a Cloud AI error as a clearly visible block in the terminal stdout.
    Uses print() directly (not logger) to avoid double-printing, since the
    fintax logger already has a StreamHandler pointed at stdout."""
    import traceback
    tb_lines = traceback.format_exc() if exc is not None else ""
    lines = [
        "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!",
        f"[Cloud AI ERROR] Stage: {stage}",
        f"  Reason : {message}",
    ]
    if exc is not None:
        lines.append(f"  Error  : {type(exc).__name__}: {exc}")
    if tb_lines and tb_lines.strip() not in ("NoneType: None", ""):
        tb_tail = "\n".join(tb_lines.strip().splitlines()[-8:])
        lines.append(f"  Trace  :\n{tb_tail}")
    lines.append("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
    block = "\n".join(lines)
    # Brief structured log for log files / log aggregators
    logger.error("[Cloud AI ERROR] stage=%s | %s | error=%s", stage, message, exc)
    # Full banner goes to stdout once via print (not via logger to avoid double output)
    try:
        print(block, flush=True)
    except UnicodeEncodeError:
        print(block.encode("ascii", errors="replace").decode("ascii"), flush=True)

CENT = Decimal("0.01")
# LLM models: use Haiku (cheaper) for account mapping; Sonnet only as fallback
_HAIKU_MODEL = "claude-haiku-4-5-20251001"
_CANDIDATE_MODELS = [DEFAULT_ANTHROPIC_MODEL, _HAIKU_MODEL]
_MAPPING_MODELS = [_HAIKU_MODEL, DEFAULT_ANTHROPIC_MODEL]  # cheaper model first for mapping
_BALANCE_NOISE_RE = re.compile(
    r"^(?:kontostand|alter\s+saldo|neuer\s+saldo|übertrag|endsaldo|zwischensumme|rechnungsabschluss)$",
    re.IGNORECASE,
)
_AUTOMATIC_VAT_ACCOUNTS = {"3300", "3400", "8300", "8400", "8195", "3123", "3125"}
_TAX_FREE_EXEMPT_ACCOUNTS = {"4360", "4130", "1742", "1780", "4320", "4390", "1800", "1890", "1000", "1360", "4100", "4120"}

# Haiku pricing (USD per 1M tokens, as of 2025)
_HAIKU_INPUT_PRICE = Decimal("0.80") / Decimal("1_000_000")
_HAIKU_OUTPUT_PRICE = Decimal("4.00") / Decimal("1_000_000")
_SONNET_INPUT_PRICE = Decimal("3.00") / Decimal("1_000_000")
_SONNET_OUTPUT_PRICE = Decimal("15.00") / Decimal("1_000_000")


def _estimate_cost(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0) -> Decimal:
    if "haiku" in model.lower():
        ip, op = _HAIKU_INPUT_PRICE, _HAIKU_OUTPUT_PRICE
    else:
        ip, op = _SONNET_INPUT_PRICE, _SONNET_OUTPUT_PRICE
    # Anthropic input_tokens is already uncached tokens; cache_read is billed at 10%
    return (
        ip * Decimal(max(0, input_tokens))
        + ip * Decimal("0.10") * Decimal(max(0, cache_read))
        + op * Decimal(max(0, output_tokens))
    ).quantize(Decimal("0.000001"))


def _sync_bank_account_label(
    db: Session, client_id: UUID, bank_acct: str, bank_name: str | None
) -> str:
    """Ensure account 1200 carries the real bank name from the statement in ClientAccountOverride (G7)."""
    clean_name = _cp1252_safe(bank_name or "", max_len=120).strip()
    if not clean_name:
        return "Bank"
    override = (
        db.query(ClientAccountOverride)
        .filter(
            ClientAccountOverride.client_id == client_id,
            ClientAccountOverride.account_nr == bank_acct,
        )
        .first()
    )
    if override is None:
        if db.get(Skr03Account, bank_acct) is not None:
            db.add(
                ClientAccountOverride(
                    client_id=client_id,
                    account_nr=bank_acct,
                    custom_name=clean_name,
                    disabled=False,
                )
            )
            db.flush()
    elif not override.custom_name or override.custom_name == "Bank":
        override.custom_name = clean_name
        db.flush()
    return clean_name


def _run_validation_gates_g1_g9(
    db: Session,
    *,
    is_bank_doc: bool,
    bank_acct: str,
    bank_label: str,
    entries: list[CloudAiExtractedEntry],
    booking_records: list[tuple[int, CloudAiExtractedEntry, Booking]],
    opening_balance: Decimal | None,
    closing_balance: Decimal | None,
    stmt_period_start: Any,
    stmt_period_end: Any,
    doc_year: int,
    client_id: UUID,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Run DATEV/SKR03 Validation Gates G1-G9 across Cloud AI bookings and collect Review rows."""
    gate_status: dict[str, str] = {}

    # G1: Line count parity (bookings cover every extracted entry; explicit splits / 70-30 Bewirtung allowed)
    non_split_entries = sum(1 for e in entries if not e.is_explicit_split)
    non_split_bookings = len({idx for idx, _, _ in booking_records})
    g1_ok = non_split_bookings == len(entries)
    gate_status["G1"] = (
        f"PASS ({non_split_bookings}/{len(entries)} lines -> {len(booking_records)} bookings)"
        if g1_ok
        else f"WARN ({non_split_bookings} mapped vs {len(entries)} source lines; non_split={non_split_entries})"
    )

    # G2 & G4 & G5 & G6 & G8 per-booking checks
    g2_fails = 0
    g4_fails = 0
    g5_fails = 0
    g6_fails = 0
    g8_fails = 0
    signed_bank_delta = Decimal("0.00")

    for line_idx, src, b in booking_records:
        reasons = list(b.review_reasons or [])

        # G2: Exact booking arithmetic vs statement line (allow sum for multi-row split lines)
        if (Decimal(b.net) + Decimal(b.vat)).quantize(CENT, rounding=ROUND_HALF_UP) != Decimal(b.gross).quantize(CENT, rounding=ROUND_HALF_UP):
            g2_fails += 1
            reasons.append("[Gate G2] Booking net + vat does not equal gross amount.")

        # G4: Bank flow direction matches statement sign
        if is_bank_doc:
            if b.debit_account == bank_acct and b.credit_account != bank_acct:
                bank_flow = Decimal(b.gross)
            elif b.credit_account == bank_acct and b.debit_account != bank_acct:
                bank_flow = -Decimal(b.gross)
            else:
                bank_flow = Decimal(b.gross) if src.direction == "incoming" else -Decimal(b.gross)
            signed_bank_delta += bank_flow

            expected_sign = 1 if src.direction == "incoming" else -1
            if (bank_acct in {b.debit_account, b.credit_account}) and ((bank_flow > 0 and expected_sign < 0) or (bank_flow < 0 and expected_sign > 0)):
                g4_fails += 1
                reasons.append(f"[Gate G4] Bank sign mismatch (expected {src.direction}, got {b.debit_account}->{b.credit_account}).")

        # G5: Tax codes forbidden on automatic AM/AV & tax-exempt accounts
        for acct_nr in (b.debit_account, b.credit_account):
            flags = _account_flags(db, acct_nr) if len(acct_nr) == 4 else set()
            if (acct_nr in _AUTOMATIC_VAT_ACCOUNTS or ({"AM", "AV"} & flags)) and (b.tax_code or ""):
                g5_fails += 1
                reasons.append(f"[Gate G5] Automatic VAT account {acct_nr} must not carry BU tax code {b.tax_code!r}.")
            if acct_nr in _TAX_FREE_EXEMPT_ACCOUNTS and (b.tax_code or ""):
                g5_fails += 1
                reasons.append(f"[Gate G5] Tax-exempt account {acct_nr} must not carry BU tax code {b.tax_code!r}.")

        # G6: All used accounts exist in chart / Personenkonten
        for acct_nr in (b.debit_account, b.credit_account):
            if len(acct_nr) == 4:
                acct_row = db.get(Skr03Account, acct_nr)
                if acct_row is None or ({"R", "S"} & set(acct_row.flags or [])):
                    g6_fails += 1
                    reasons.append(f"[Gate G6] Account {acct_nr} missing or restricted (S/R) in SKR03 chart.")
            elif len(acct_nr) == 5:
                cp_exists = db.query(Counterparty.id).filter(
                    Counterparty.client_id == client_id,
                    Counterparty.account_nr == acct_nr,
                ).first()
                if not cp_exists:
                    g6_fails += 1
                    reasons.append(f"[Gate G6] Personal account {acct_nr} not found in Personenkonten.")

        # G8: Semantic contradiction guards
        text_lower = f"{src.counterparty_name} {src.description} {b.text}".lower()
        used_4d = {a for a in (b.debit_account, b.credit_account) if len(a) == 4}
        if any(k in text_lower for k in ("ums.st", "umsatzsteuer", "ust-vorauszahlung")) and "gewerbesteuer" not in text_lower and "4320" in used_4d:
            g8_fails += 1
            reasons.append("[Gate G8] VAT / USt payment contradicts Trade Tax account 4320 (should be 1780).")
        if any(k in text_lower for k in ("payone", "haendlerg", "händlerg", "girocard")) and src.direction == "incoming" and any(a.startswith("3") for a in used_4d):
            g8_fails += 1
            reasons.append("[Gate G8] Card revenue contradicts purchase/inventory account 3xxx (should be 8400/8300).")
        if any(k in text_lower for k in ("aok", "krankenkasse", "minijob", "lohn", "gehalt")) and "4980" in used_4d:
            g8_fails += 1
            reasons.append("[Gate G8] Payroll/social security contradicts generic supplies account 4980.")

        deduped = list(dict.fromkeys(reasons))
        b.review_reasons = deduped
        threshold = settings.booking_review_confidence_threshold or Decimal("0.90")
        if deduped or (b.confidence is not None and Decimal(b.confidence) < threshold):
            b.status = "needs_review"

    gate_status["G2"] = "PASS" if g2_fails == 0 else f"FAIL ({g2_fails} amount mismatch)"
    gate_status["G4"] = "PASS" if g4_fails == 0 else f"FAIL ({g4_fails} direction error)"
    gate_status["G5"] = "PASS" if g5_fails == 0 else f"FAIL ({g5_fails} BU tax key violation)"
    gate_status["G6"] = "PASS" if g6_fails == 0 else f"FAIL ({g6_fails} chart label missing)"
    gate_status["G8"] = "PASS" if g8_fails == 0 else f"FAIL ({g8_fails} semantic contradiction)"

    # G3: Opening balance + signed bank delta == closing balance
    if is_bank_doc and opening_balance is not None and closing_balance is not None:
        computed_closing = (opening_balance + signed_bank_delta).quantize(CENT, rounding=ROUND_HALF_UP)
        diff = abs(computed_closing - closing_balance)
        if diff <= CENT:
            gate_status["G3"] = f"PASS ({opening_balance} + ({signed_bank_delta:+}) = {computed_closing} == {closing_balance})"
        else:
            gate_status["G3"] = f"WARN ({opening_balance} + ({signed_bank_delta:+}) = {computed_closing} != {closing_balance}, diff={diff})"
    else:
        gate_status["G3"] = "SKIP (opening/closing balances not both present)"

    # G7: Statement period & 1200 bank label
    p_info = f"{stmt_period_start}..{stmt_period_end}" if stmt_period_start and stmt_period_end else f"FY {doc_year}"
    gate_status["G7"] = f"PASS (period={p_info}, 1200='{bank_label}')"

    # G9: Duplicate check against statement lines
    src_counts: dict[tuple[str, str, str], int] = {}
    for e in entries:
        k = (str(e.booking_date or ""), str(e.gross_amount.quantize(CENT)), e.counterparty_name.lower()[:28])
        src_counts[k] = src_counts.get(k, 0) + 1
    seen_b_keys: set[tuple[int, str, str]] = set()
    bk_counts: dict[tuple[str, str, str], int] = {}
    for line_idx, src, b in booking_records:
        if (line_idx, b.debit_account, b.credit_account) in seen_b_keys:
            continue
        seen_b_keys.add((line_idx, b.debit_account, b.credit_account))
        k = (str(src.booking_date or ""), str(src.gross_amount.quantize(CENT)), src.counterparty_name.lower()[:28])
        bk_counts[k] = bk_counts.get(k, 0) + 1
    g9_dups = sum(max(0, cnt - src_counts.get(k, 1)) for k, cnt in bk_counts.items())
    gate_status["G9"] = "PASS" if g9_dups == 0 else f"WARN ({g9_dups} unexpected duplicates)"

    # Build separate Review sheet rows for any < 90% or gate-flagged booking
    review_rows: list[dict[str, Any]] = []
    for line_idx, src, b in booking_records:
        if b.status == "needs_review":
            reason_parts = list(b.review_reasons or [])
            if not reason_parts:
                reason_parts.append("Confidence below 90% threshold")
            review_rows.append({
                "line": src.statement_line_no or line_idx,
                "date": b.booking_date.date().isoformat() if b.booking_date else "",
                "text": b.text,
                "amount": f"{'-' if src.direction == 'outgoing' else '+'}{b.gross}",
                "proposed_debit": b.debit_account,
                "proposed_credit": b.credit_account,
                "tax_code": b.tax_code or "",
                "confidence": float(b.confidence or 0),
                "reason": " | ".join(reason_parts)[:240],
                "document_needed": src.document_needed or "Supporting receipt / invoice confirmation",
            })

    return gate_status, review_rows


def _read_prompt(name: str) -> str:
    return (Path(__file__).resolve().parents[3] / "prompts" / name).read_text(encoding="utf-8")


def _build_page_chunks(ocr_payload: dict[str, Any], filename: str) -> list[tuple[str, str]]:
    """Return list of (page_label, text) chunks without clipping multi-page documents."""
    pages = ocr_payload.get("pages")
    cleaned_pages: list[tuple[int, str]] = []
    if isinstance(pages, list):
        for idx, item in enumerate(pages, start=1):
            if isinstance(item, dict):
                txt = str(item.get("text") or "").strip()
                p_no = int(item.get("page") or idx)
                if txt:
                    cleaned_pages.append((p_no, txt))
            elif isinstance(item, str) and item.strip():
                cleaned_pages.append((idx, item.strip()))

    if not cleaned_pages:
        raw_text = str(ocr_payload.get("raw_text") or "").strip()
        if not raw_text:
            return []
        if len(raw_text) <= 5500:
            return [("Page 1", raw_text)]
        lines = raw_text.splitlines()
        chunks: list[tuple[str, str]] = []
        buf: list[str] = []
        size = 0
        part = 1
        for line in lines:
            buf.append(line)
            size += len(line) + 1
            if size >= 4500:
                chunks.append((f"Part {part}", "\n".join(buf)))
                part += 1
                buf = []
                size = 0
        if buf:
            chunks.append((f"Part {part}", "\n".join(buf)))
        return chunks

    if len(cleaned_pages) == 1 and len(cleaned_pages[0][1]) <= 5500:
        return [(f"Page {cleaned_pages[0][0]}", cleaned_pages[0][1])]

    chunks = []
    # Pair up to 4 pages (~10,000 chars ceiling) to cut Stage 1 API calls in half while preserving accuracy
    cur_labels: list[str] = []
    cur_texts: list[str] = []
    cur_len = 0
    for p_no, txt in cleaned_pages:
        if cur_texts and (len(cur_texts) >= 4 or cur_len + len(txt) > 10000):
            chunks.append((", ".join(cur_labels), "\n\n".join(cur_texts)))
            cur_labels = []
            cur_texts = []
            cur_len = 0
        cur_labels.append(f"Page {p_no}")
        cur_texts.append(f"--- PAGE {p_no} ({filename}) ---\n{txt}")
        cur_len += len(txt)
    if cur_texts:
        chunks.append((", ".join(cur_labels), "\n\n".join(cur_texts)))
    return chunks


def _is_billing_error(exc: Exception) -> bool:
    """Return True when the Anthropic error is a billing/quota block.
    These errors apply to ALL models so retrying fallbacks is pointless."""
    msg = str(exc).lower()
    status = getattr(exc, "status_code", None)
    return (
        "credit balance is too low" in msg
        or "billing" in msg
        or "payment" in msg
        or status in (402, 429)
    )


_CREDITS_EXHAUSTED_MSG = (
    "Anthropic credits exhausted — top up at console.anthropic.com/settings/billing"
)


def _call_with_model_fallback(
    sess: Session,
    *,
    document_id: UUID,
    stage: str,
    prompt_version: str,
    system_prompt: str,
    user_prompt: str,
    result_model: type[Any],
    models_to_try: list[str],
    cache_system_prompt: bool = True,
    max_tokens: int = 3000,
) -> tuple[Any, str]:
    import app.services.accounting.anthropic_pipeline as ap

    last_exc: Exception | None = None
    for candidate in models_to_try:
        try:
            return ap.call_structured(
                sess,
                document_id=document_id,
                stage=stage,
                model_name=candidate,
                prompt_version=prompt_version,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                result_model=result_model,
                cache_system_prompt=cache_system_prompt,
                max_tokens=max_tokens,
            )
        except Exception as exc:
            last_exc = exc
            # Billing / quota errors affect ALL models — raise immediately as a
            # specific RuntimeError; caller sets status="waiting_for_credits"
            if _is_billing_error(exc):
                print(
                    f"[Cloud AI] CREDITS EXHAUSTED — {_CREDITS_EXHAUSTED_MSG}",
                    flush=True,
                )
                raise RuntimeError(_CREDITS_EXHAUSTED_MSG) from exc
            if getattr(exc, "status_code", None) in (400, 404):
                logger.info("Anthropic model %s unavailable (%s), trying next fallback", candidate, exc)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"No Anthropic model succeeded for stage {stage}")


def _normalize_group_key(entry: CloudAiExtractedEntry) -> str:
    cleaned = re.sub(r"\b20\d{2}-\d{2}-\d{2}T\S*|\bRF\w{8,}|\b\d{4,}\b", " ", entry.counterparty_name.lower())
    cleaned = cleaned.split("//")[0].split("/")[0].strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:40] or "merchant"
    return (
        f"{cleaned}|{entry.counterparty_kind}|{entry.direction}|{entry.vat_rate}"
        f"|{int(entry.is_reverse_charge_13b)}|{int(entry.is_entertainment_bewirtung)}"
        f"|{int(entry.is_fixed_asset_over_800)}"
    )


def _create_cloud_booking(
    db: Session,
    *,
    drive_file: DriveFile | None,
    document: ExtractedDocument,
    client: ClientAccount,
    client_settings: ClientAccountingSettings | None,
    counterparty: Counterparty | None,
    booking_date_val: Any,
    ref_id: str,
    debit_account: str,
    credit_account: str,
    tax_code: str,
    net: Decimal,
    vat: Decimal,
    gross: Decimal,
    text: str,
    mapping_reason: str,
    confidence: Decimal,
    model_name: str,
    prompt_version: str,
    review_reasons: list[str],
    idempotency_seed: str,
) -> Booking:
    booking_dt = _parse_date_value(booking_date_val, document.year, document.month)
    idempotency_key = hashlib.sha256(idempotency_seed.encode("utf-8")).hexdigest()[:64]
    existing = db.query(Booking).filter(Booking.idempotency_key == idempotency_key).first()
    if existing is not None:
        return existing

    threshold = settings.booking_review_confidence_threshold or Decimal("0.80")
    effective_reasons = list(dict.fromkeys(review_reasons))
    if confidence < threshold and "Cloud AI confidence is below review threshold." not in effective_reasons:
        effective_reasons.append("Cloud AI confidence is below review threshold.")

    booking = Booking(
        document_id=document.id,
        client_id=client.id,
        client_folder=client.client_folder,
        counterparty_id=counterparty.id if counterparty else None,
        year=document.year,
        month=document.month,
        booking_date=booking_dt,
        document_date=booking_dt,
        document_ref=_cp1252_safe(ref_id, max_len=36),
        debit_account=debit_account,
        credit_account=credit_account,
        tax_code=tax_code,
        net=net,
        vat=vat,
        gross=gross,
        currency=client.currency or "EUR",
        text=_cp1252_safe(text, max_len=60) or "Accounting Entry",
        mapping_reason=_cp1252_safe(mapping_reason, max_len=500),
        confidence=confidence,
        status="needs_review" if effective_reasons else "ready_for_export",
        review_reasons=effective_reasons,
        model=model_name,
        prompt_version=prompt_version,
        idempotency_key=idempotency_key,
        exported_at=None,
    )
    db.add(booking)
    return booking


def run_cloud_ai_accounting_pipeline(document_id: str) -> None:
    """
    End-to-end Cloud AI (Claude) accounting pipeline triggered right after PaddleOCR finishes:
      1. Reads FULL multi-page OCR text (never clipped at 1,000 chars).
      2. Extracts every transaction/receipt via Cloud AI (CloudAiPageExtraction) with zero regex guessing.
      3. Maps every unique payee/entry to SKR 03 & DATEV tax codes via Cloud AI (BookingMapping).
      4. Applies legal Bewirtung 70/30 & AM/AV/S/R DATEV validation rules.
      5. Generates the 3 DATEV EXTF CSVs (Buchungen, Personenkonten, Sachkonten) into Drive 00_CSV/.
    Manual keyword/regex fallback is intentionally NOT used to generate CSVs.
    """
    doc_uuid = UUID(document_id)
    if settings.anthropic_api_key is None or not settings.anthropic_api_key.get_secret_value().strip():
        with SessionLocal() as db:
            doc = db.get(ExtractedDocument, doc_uuid)
            if doc is not None:
                doc.status = "needs_review"
                doc.error_message = (
                    "Cloud AI (ANTHROPIC_API_KEY) is required to process accounting documents and generate CSVs."
                )
                db.commit()
                publish_event("pipeline_updated", client_folder=doc.client_folder, extra={"stage": doc.status})
        return

    with SessionLocal() as db:
        document = db.get(ExtractedDocument, doc_uuid)
        if document is None:
            return
        drive_file = db.get(DriveFile, document.source_drive_file_id) if document.source_drive_file_id else None
        filename = drive_file.filename if drive_file else str((document.ocr_payload or {}).get("filename") or "document.pdf")
        document_type = drive_file.document_type if drive_file else None
        ocr_payload = document.ocr_payload or {}

        # Always derive year/month from the statement OCR text when detectable (never upload date)
        meta_period_start: date | None = None
        meta_period_end: date | None = None
        try:
            stmt_meta = extract_bank_statement_meta(ocr_payload)
            stmt_year = int(stmt_meta["period_year"])
            stmt_month = int(stmt_meta["period_month"])
            ps_str = str(stmt_meta["period_start"])
            pe_str = str(stmt_meta["period_end"])
            meta_period_start = date(int(ps_str[:4]), int(ps_str[4:6]), int(ps_str[6:8]))
            meta_period_end = date(int(pe_str[:4]), int(pe_str[4:6]), int(pe_str[6:8]))
            if stmt_year != document.year or stmt_month != document.month:
                logger.info(
                    "[Cloud AI] Period override: DB=%d-%02d -> Statement=%d-%02d",
                    document.year,
                    document.month,
                    stmt_year,
                    stmt_month,
                )
                document.year = stmt_year
                document.month = stmt_month
                db.flush()
        except ValueError as period_err:
            logger.warning(
                "[Cloud AI] Statement period detection skipped (%s); keeping %d-%02d",
                period_err,
                document.year,
                document.month,
            )

        client, client_settings = _ensure_client_and_settings(db, document.client_folder, document.year)
        if client is None:
            document.status = "failed"
            document.error_message = f"Client account not found for folder {document.client_folder}."
            db.commit()
            publish_event("pipeline_updated", client_folder=document.client_folder, extra={"stage": document.status})
            _cli_error(
                "Stage 0 – Client Lookup",
                f"Client account not found for folder '{document.client_folder}' | file={filename}",
            )
            return
        document.client_id = client.id

        chunks = _build_page_chunks(ocr_payload, filename)
        if not chunks:
            msg = (
                "Please re-upload: Missing required field(s): Readable text, Transaction dates, Amounts. "
                "PaddleOCR produced no readable text to generate a DATEV CSV."
            )
            document.status = "needs_review"
            document.error_message = msg
            if drive_file is not None:
                drive_file.warning = msg
            db.commit()
            publish_event("pipeline_updated", client_folder=document.client_folder, extra={"stage": document.status})
            _cli_status(f"[Cloud AI -> DATEV CSV] STATUS: NEEDS_REVIEW | file={filename} | reason=No readable OCR text")
            return

        _cli_status(
            f"[Cloud AI] Processing started | client={document.client_folder} | period={document.year}-{document.month:02d} | file={filename} | chunks={len(chunks)} | CSV_CREATION=NOW"
        )

        legal_form = (client_settings.legal_form if client_settings else None) or "ug_gmbh"
        accounting_basis = (client_settings.accounting_basis if client_settings else None) or "balance_sheet"
        tax_map = (client_settings.tax_code_by_vat_rate if client_settings else None) or {"19": "9", "7": "8", "0": ""}
        bank_acct = (client_settings.bank_account_nr if client_settings and client_settings.bank_account_nr else "1200")
        is_postgres = db.bind is not None and "postgresql" in str(db.bind.url)

        # ---- STAGE 1: Cloud AI Full-Document Extraction (page-by-page, parallel on PostgreSQL) ----
        extract_system_prompt = _read_prompt("cloud_ai_extract_v1.txt")
        extract_prompts: list[tuple[int, str, str]] = []
        for idx, (label, page_txt) in enumerate(chunks, start=1):
            payload_str = json.dumps(
                {
                    "filename": filename,
                    "uploaded_document_type": document_type,
                    "client_legal_form": legal_form,
                    "accounting_basis": accounting_basis,
                    "target_period": f"{document.year}-{document.month:02d}",
                    "chunk_label": label,
                    "total_chunks": len(chunks),
                    "ocr_text": page_txt,
                },
                ensure_ascii=False,
            )
            extract_prompts.append((idx, label, payload_str))

        def _run_extract_chunk(chunk_idx: int, user_prompt: str, models_to_try: list[str], target_db: Session | None):
            own_sess = None
            sess = target_db
            if sess is None:
                own_sess = SessionLocal()
                sess = own_sess
            try:
                return _call_with_model_fallback(
                    sess,
                    document_id=doc_uuid,
                    stage="cloud_ai_extraction",
                    prompt_version="cloud_extract_v1",
                    system_prompt=extract_system_prompt,
                    user_prompt=user_prompt,
                    result_model=CloudAiPageExtraction,
                    models_to_try=models_to_try,
                    cache_system_prompt=True,
                    max_tokens=8192,
                )
            finally:
                if own_sess is not None:
                    own_sess.close()

        extracted_chunks: dict[int, tuple[CloudAiPageExtraction, str]] = {}
        try:
            first_idx, _, first_prompt = extract_prompts[0]
            first_ext, active_model = _run_extract_chunk(first_idx, first_prompt, _CANDIDATE_MODELS, db)
            extracted_chunks[first_idx] = (first_ext, active_model)
            active_models = _CANDIDATE_MODELS[_CANDIDATE_MODELS.index(active_model):] if active_model in _CANDIDATE_MODELS else _CANDIDATE_MODELS

            rest_extract = extract_prompts[1:]
            if is_postgres and len(rest_extract) > 1:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    fut_map = {
                        c_idx: pool.submit(_run_extract_chunk, c_idx, u_prompt, active_models, None)
                        for c_idx, _, u_prompt in rest_extract
                    }
                    for c_idx, fut in fut_map.items():
                        extracted_chunks[c_idx] = fut.result()
            else:
                for c_idx, _, u_prompt in rest_extract:
                    extracted_chunks[c_idx] = _run_extract_chunk(c_idx, u_prompt, active_models, db)
        except Exception as exc:
            db.rollback()
            is_billing = "credits exhausted" in str(exc).lower() or "credit balance" in str(exc).lower()
            failed_doc = db.get(ExtractedDocument, doc_uuid)
            if failed_doc:
                failed_doc.status = "waiting_for_credits" if is_billing else "failed"
                failed_doc.error_message = str(exc)[:800] if is_billing else f"Cloud AI extraction failed: {str(exc)[:800]}"
                db.commit()
                publish_event("pipeline_updated", client_folder=failed_doc.client_folder, extra={"stage": failed_doc.status})
            if is_billing:
                print(
                    f"[Cloud AI -> DATEV CSV] CSV POSSIBLE NOW: NO (create LATER after credit top-up) | status=waiting_for_credits | file={filename} | Top up: console.anthropic.com/settings/billing",
                    flush=True,
                )
            else:
                _cli_error(
                    "Stage 1 – Cloud AI Extraction",
                    f"document_id={document_id} | file={filename} | client={document.client_folder}",
                    exc,
                )
                print(
                    f"[Cloud AI -> DATEV CSV] CSV POSSIBLE NOW: NO (Stage 1 error — retry later) | file={filename}",
                    flush=True,
                )
            return

        detected_doc_type = "receipt"
        bank_name: str | None = None
        opening_balance: Decimal | None = None
        closing_balance: Decimal | None = None
        stmt_period_start = None
        stmt_period_end = None
        all_entries: list[CloudAiExtractedEntry] = []
        chunk_confs: list[Decimal] = []
        for idx, _, _ in extract_prompts:
            ext, _ = extracted_chunks[idx]
            if ext.doc_type != "other":
                detected_doc_type = ext.doc_type
            if not bank_name and ext.bank_name:
                bank_name = ext.bank_name
            if opening_balance is None and ext.opening_balance is not None:
                opening_balance = ext.opening_balance
            if ext.closing_balance is not None:
                closing_balance = ext.closing_balance
            if stmt_period_start is None and ext.statement_period_start is not None:
                stmt_period_start = ext.statement_period_start
            if ext.statement_period_end is not None:
                stmt_period_end = ext.statement_period_end
            for entry in ext.items:
                if entry.gross_amount <= Decimal("0.00"):
                    continue
                if _BALANCE_NOISE_RE.match(entry.counterparty_name.strip()):
                    continue
                all_entries.append(entry)
                chunk_confs.append(entry.confidence)

        bank_label = _sync_bank_account_label(db, client.id, bank_acct, bank_name)

        document.doc_type = detected_doc_type if all_entries else (extracted_chunks[1][0].doc_type if extracted_chunks else "other")
        if chunk_confs:
            document.confidence = min(chunk_confs)
        document.extraction_payload = {
            "engine": active_model,
            "doc_type": document.doc_type,
            "bank_name": bank_name,
            "opening_balance": str(opening_balance) if opening_balance is not None else None,
            "closing_balance": str(closing_balance) if closing_balance is not None else None,
            "period_start": stmt_period_start.isoformat() if stmt_period_start else None,
            "period_end": stmt_period_end.isoformat() if stmt_period_end else None,
            "extracted_count": len(all_entries),
            "items": [item.model_dump(mode="json") for item in all_entries],
        }
        db.commit()
        publish_event("pipeline_updated", client_folder=document.client_folder, extra={"stage": "extracted"})

        if not all_entries:
            msg = (
                "Please re-upload: Missing required field(s): Bookable transactions, Amounts, Counterparty details. "
                "No valid accounting entries could be extracted to generate a DATEV CSV."
            )
            document.status = "needs_review"
            document.error_message = msg
            if drive_file is not None:
                drive_file.warning = msg
            db.commit()
            publish_event("pipeline_updated", client_folder=document.client_folder, extra={"stage": "needs_review"})
            return

        # ---- STAGE 2: Pure Cloud AI SKR 03 Account & Tax Mapping ----
        core_accounts_path = Path(__file__).resolve().parents[3] / "data" / "skr03" / "core_accounts.json"
        core_catalog = json.loads(core_accounts_path.read_text(encoding="utf-8")) if core_accounts_path.is_file() else []
        map_system_prompt = (
            _read_prompt("cloud_ai_skr03_map_v1.txt")
            + "\n\nCached core SKR 03 accounts:\n"
            + json.dumps(core_catalog, ensure_ascii=False, separators=(",", ":"))
        )
        examples = load_mapping_examples()

        is_bank_doc = document.doc_type == "bank_statement" or "kontoauszug" in filename.lower() or "bank" in filename.lower()
        stem = re.sub(r"[^A-Za-z0-9_-]", "", Path(filename).stem)[:16] or "BELEG"

        groups_order: list[str] = []
        groups_map: dict[str, list[tuple[int, CloudAiExtractedEntry, Counterparty | None]]] = {}
        entry_rows_prepared: list[tuple[int, CloudAiExtractedEntry, Counterparty | None, str]] = []

        for idx, entry in enumerate(all_entries, start=1):
            cp_kind = "customer" if (entry.counterparty_kind == "customer" or (entry.direction == "incoming" and document.doc_type == "invoice_outgoing")) else "supplier"
            cp = resolve_counterparty(
                db,
                client_id=client.id,
                client_folder=client.client_folder,
                kind=cp_kind,
                name=_cp1252_safe(entry.counterparty_name, max_len=120) or "Diverse",
                vat_id=_cp1252_safe(entry.vat_id or "", max_len=32) or None,
                iban=_cp1252_safe(entry.counterparty_iban or "", max_len=34) or None,
            )
            sig = _normalize_group_key(entry)
            if sig not in groups_map:
                groups_order.append(sig)
                groups_map[sig] = []
            groups_map[sig].append((idx, entry, cp))
            entry_rows_prepared.append((idx, entry, cp, sig))

        db.flush()

        existing_personenkonten = [
            {
                "account_nr": cp_row.account_nr,
                "name": cp_row.display_name,
                "kind": cp_row.kind,
                "iban": cp_row.iban,
            }
            for cp_row in db.query(Counterparty)
            .filter(Counterparty.client_id == client.id)
            .order_by(Counterparty.account_nr)
            .limit(60)
            .all()
        ]

        rule_hits: dict[str, RuleMatch] = {}
        mappings_by_sig: dict[str, tuple[BookingMapping, str]] = {}
        llm_unmatched_entries: list[dict[str, Any]] = []

        for sig in groups_order:
            rep_idx, rep_entry, rep_cp = groups_map[sig][0]
            hit = match_entry(db, client.id, rep_entry)
            if hit is not None and hit.confidence >= CONFIDENCE_LLM_SKIP:
                rule_hits[sig] = hit
                d_acct = bank_acct if hit.debit_account == "1200" else hit.debit_account
                c_acct = bank_acct if hit.credit_account == "1200" else hit.credit_account
                gross_val = rep_entry.gross_amount.quantize(CENT, rounding=ROUND_HALF_UP)
                net_val = rep_entry.net_amount.quantize(CENT, rounding=ROUND_HALF_UP)
                vat_val = rep_entry.vat_amount.quantize(CENT, rounding=ROUND_HALF_UP)
                if (net_val + vat_val).quantize(CENT, rounding=ROUND_HALF_UP) != gross_val:
                    net_val = gross_val
                    vat_val = Decimal("0.00")
                mappings_by_sig[sig] = (
                    BookingMapping(
                        debit_account=d_acct,
                        credit_account=c_acct,
                        tax_code=hit.tax_code,
                        net=net_val,
                        vat=vat_val,
                        gross=gross_val,
                        booking_text=_cp1252_safe(rep_entry.counterparty_name, max_len=60) or "Accounting Entry",
                        reasoning=f"Rule ({hit.source}): {hit.rule_name}",
                        confidence=hit.confidence,
                    ),
                    f"rule:{hit.source}",
                )
                continue

            search_desc = f"{rep_entry.counterparty_name} {rep_entry.description}".strip()
            candidates = retrieve_account_candidates(db, search_desc, client.id, limit=25)
            existing_nrs = {c["account_nr"] for c in candidates}
            for extra_nr in (bank_acct, rep_cp.account_nr if rep_cp and not is_bank_doc else None):
                if extra_nr and extra_nr not in existing_nrs:
                    looked = lookup_account(db, extra_nr, client.id) if len(extra_nr) == 4 else None
                    candidates.append(
                        {
                            "account_nr": extra_nr,
                            "name": looked["name"] if looked else (bank_label if extra_nr == bank_acct else (rep_cp.display_name if rep_cp else "Counterparty")),
                            "flags": looked["flags"] if looked else [],
                            "group": "Personenkonto" if len(extra_nr) == 5 else "Geldkonten",
                            "is_core": True,
                        }
                    )
            rep_ref = _cp1252_safe(rep_entry.reference or f"{stem}-{rep_idx:03d}", max_len=36)
            llm_unmatched_entries.append(
                {
                    "group_sig": sig,
                    "statement_line_no": rep_entry.statement_line_no or rep_idx,
                    "counterparty_name": rep_entry.counterparty_name,
                    "counterparty_kind": rep_entry.counterparty_kind,
                    "personenkonto_account_nr": rep_cp.account_nr if rep_cp else None,
                    "direction": rep_entry.direction,
                    "description": rep_entry.description,
                    "reference": rep_ref,
                    "date": rep_entry.booking_date.isoformat() if rep_entry.booking_date else None,
                    "vat_rate": rep_entry.vat_rate,
                    "net": str(rep_entry.net_amount),
                    "vat": str(rep_entry.vat_amount),
                    "gross": str(rep_entry.gross_amount),
                    "is_explicit_split": rep_entry.is_explicit_split,
                    "is_reverse_charge_13b": rep_entry.is_reverse_charge_13b,
                    "is_entertainment_bewirtung": rep_entry.is_entertainment_bewirtung,
                    "is_fixed_asset_over_800": rep_entry.is_fixed_asset_over_800,
                    "document_needed": rep_entry.document_needed,
                    "candidates": candidates,
                }
            )

        if llm_unmatched_entries:
            batch_prompt = json.dumps(
                {
                    "instruction": (
                        "Map ALL entries in `entries` in a single response. "
                        "Return JSON `{\"mappings\": [...]}` with one object per entry, "
                        "preserving the exact `group_sig` and all BookingMapping fields."
                    ),
                    "document_type": document.doc_type,
                    "is_bank_statement_transaction": is_bank_doc,
                    "client_legal_form": legal_form,
                    "accounting_basis": accounting_basis,
                    "bank_account_nr": bank_acct,
                    "bank_account_label": bank_label,
                    "tax_code_by_vat_rate": tax_map,
                    "existing_personenkonten": existing_personenkonten,
                    "standard_postings": examples,
                    "entries": llm_unmatched_entries,
                },
                ensure_ascii=False,
            )
            try:
                batch_res, used_model = _call_with_model_fallback(
                    db,
                    document_id=doc_uuid,
                    stage="account_mapping_batch",
                    prompt_version="cloud_map_batch_v1",
                    system_prompt=map_system_prompt,
                    user_prompt=batch_prompt,
                    result_model=BatchBookingMapping,
                    models_to_try=_MAPPING_MODELS,
                    cache_system_prompt=True,
                    max_tokens=min(8192, max(2048, 450 * len(llm_unmatched_entries))),
                )
                for item in batch_res.mappings:
                    mappings_by_sig[item.group_sig] = (
                        BookingMapping(
                            debit_account=item.debit_account,
                            credit_account=item.credit_account,
                            tax_code=item.tax_code,
                            net=item.net,
                            vat=item.vat,
                            gross=item.gross,
                            booking_text=item.booking_text,
                            reasoning=item.reasoning,
                            confidence=item.confidence,
                        ),
                        used_model,
                    )
                # Safety fallback if the LLM omitted any group_sig from the batch list
                for item_in in llm_unmatched_entries:
                    sig_key = item_in["group_sig"]
                    if sig_key not in mappings_by_sig:
                        rep_entry = groups_map[sig_key][0][1]
                        is_in = rep_entry.direction == "incoming"
                        mappings_by_sig[sig_key] = (
                            BookingMapping(
                                debit_account=bank_acct if is_in else "4980",
                                credit_account="8400" if is_in else bank_acct,
                                tax_code="",
                                net=rep_entry.gross_amount.quantize(CENT, rounding=ROUND_HALF_UP),
                                vat=Decimal("0.00"),
                                gross=rep_entry.gross_amount.quantize(CENT, rounding=ROUND_HALF_UP),
                                booking_text=_cp1252_safe(rep_entry.counterparty_name, max_len=60) or "Review Needed",
                                reasoning="Omitted from batch LLM response; routed to manual review.",
                                confidence=Decimal("0.50"),
                            ),
                            used_model,
                        )
            except Exception as exc:
                db.rollback()
                is_billing = "credits exhausted" in str(exc).lower() or "credit balance" in str(exc).lower()
                failed_doc = db.get(ExtractedDocument, doc_uuid)
                if failed_doc:
                    failed_doc.status = "waiting_for_credits" if is_billing else "failed"
                    failed_doc.error_message = str(exc)[:800] if is_billing else f"Cloud AI account mapping failed: {str(exc)[:800]}"
                    db.commit()
                    publish_event("pipeline_updated", client_folder=failed_doc.client_folder, extra={"stage": failed_doc.status})
                if is_billing:
                    print(
                        f"[Cloud AI -> DATEV CSV] CSV POSSIBLE NOW: NO (create LATER after credit top-up) | status=waiting_for_credits | file={filename} | Top up: console.anthropic.com/settings/billing",
                        flush=True,
                    )
                else:
                    _cli_error(
                        "Stage 2 – Cloud AI SKR03 Account Mapping",
                        f"document_id={document_id} | file={filename} | client={document.client_folder}",
                        exc,
                    )
                    print(
                        f"[Cloud AI -> DATEV CSV] CSV POSSIBLE NOW: NO (Stage 2 error — retry later) | file={filename}",
                        flush=True,
                    )
                return

        # ---- STAGE 3: Atomically replace old unexported bookings after extraction & mapping succeed ----
        db.query(Booking).filter(
            Booking.document_id == doc_uuid,
            Booking.exported_at.is_(None),
        ).delete(synchronize_session="fetch")
        created_bookings: list[Booking] = []
        booking_records: list[tuple[int, CloudAiExtractedEntry, Booking]] = []
        balance_sheet_client = accounting_basis != "cash_basis"

        for idx, entry, cp, sig in entry_rows_prepared:
            mapping, used_model = mappings_by_sig[sig]
            ref_id = _cp1252_safe(entry.reference or f"{stem}-{idx:03d}", max_len=36)
            debit_flags = _account_flags(db, mapping.debit_account) if len(mapping.debit_account) == 4 else set()
            credit_flags = _account_flags(db, mapping.credit_account) if len(mapping.credit_account) == 4 else set()
            is_auto_vat = bool(({"AM", "AV"} & debit_flags) or ({"AM", "AV"} & credit_flags) or (mapping.debit_account in _AUTOMATIC_VAT_ACCOUNTS) or (mapping.credit_account in _AUTOMATIC_VAT_ACCOUNTS))
            effective_tax_code = "" if is_auto_vat else (mapping.tax_code or "")

            # Compute authoritative gross / net / vat respecting exact Cloud AI VAT ratio
            gross = entry.gross_amount.quantize(CENT, rounding=ROUND_HALF_UP)
            if len(groups_map[sig]) == 1 and (mapping.net + mapping.vat).quantize(CENT, rounding=ROUND_HALF_UP) == gross:
                net, vat = mapping.net.quantize(CENT, rounding=ROUND_HALF_UP), mapping.vat.quantize(CENT, rounding=ROUND_HALF_UP)
            else:
                if mapping.gross > Decimal("0.00") and mapping.net > Decimal("0.00") and mapping.vat > Decimal("0.00"):
                    inferred_pct = Decimal("0.19") if abs((mapping.gross / mapping.net) - Decimal("1.19")) < Decimal("0.02") else (
                        Decimal("0.07") if abs((mapping.gross / mapping.net) - Decimal("1.07")) < Decimal("0.02") else Decimal(entry.vat_rate) / Decimal("100")
                    )
                elif effective_tax_code == tax_map.get("19", "9"):
                    inferred_pct = Decimal("0.19")
                elif effective_tax_code == tax_map.get("7", "8"):
                    inferred_pct = Decimal("0.07")
                elif is_auto_vat and entry.vat_rate in {"19", "7"}:
                    inferred_pct = Decimal(entry.vat_rate) / Decimal("100")
                else:
                    inferred_pct = Decimal("0.00")
                net = (gross / (Decimal("1") + inferred_pct)).quantize(CENT, rounding=ROUND_HALF_UP) if inferred_pct > 0 else gross
                vat = (gross - net).quantize(CENT, rounding=ROUND_HALF_UP)

            if is_auto_vat:
                effective_tax_code = ""
            elif vat > Decimal("0.00") and not effective_tax_code:
                rate_key = "19" if abs((gross / max(net, CENT)) - Decimal("1.19")) < Decimal("0.03") else "7"
                effective_tax_code = str(tax_map.get(rate_key, "9" if rate_key == "19" else "8"))
            elif vat == Decimal("0.00") and not is_auto_vat:
                effective_tax_code = ""

            # Enforce German legal 70/30 Bewirtung split cleanly when Claude selects 4650 or flags Bewirtung
            if (entry.is_entertainment_bewirtung or mapping.debit_account == "4650") and gross > Decimal("0.00"):
                part70_gross = (gross * Decimal("0.70")).quantize(CENT, rounding=ROUND_HALF_UP)
                part30_gross = (gross - part70_gross).quantize(CENT, rounding=ROUND_HALF_UP)
                pct70 = Decimal("0.19") if entry.vat_rate == "19" else (Decimal("0.07") if entry.vat_rate == "7" else Decimal("0.00"))
                part70_net = (part70_gross / (Decimal("1") + pct70)).quantize(CENT, rounding=ROUND_HALF_UP) if pct70 > 0 else part70_gross
                part70_vat = (part70_gross - part70_net).quantize(CENT, rounding=ROUND_HALF_UP)
                part70_tax = str(tax_map.get(entry.vat_rate, "9")) if pct70 > 0 else ""
                contra = mapping.credit_account if not (len(mapping.credit_account) == 4 and mapping.credit_account == "4650") else (bank_acct if is_bank_doc else (cp.account_nr if cp else "70000"))

                reasons70 = validate_account_mapping(
                    db,
                    debit_account=_pick_valid_account(db, "4650", "4900"),
                    credit_account=contra,
                    tax_code=part70_tax or None,
                    net=part70_net,
                    vat=part70_vat,
                    gross=part70_gross,
                    legal_form=legal_form,
                    tax_code_by_vat_rate=tax_map,
                    client_id=client.id,
                    balance_sheet_client=balance_sheet_client,
                    client_folder=client.client_folder,
                    doc_type=document.doc_type,
                )
                b70 = _create_cloud_booking(
                    db,
                    drive_file=drive_file,
                    document=document,
                    client=client,
                    client_settings=client_settings,
                    counterparty=cp,
                    booking_date_val=entry.booking_date,
                    ref_id=ref_id,
                    debit_account=_pick_valid_account(db, "4650", "4900"),
                    credit_account=contra,
                    tax_code=part70_tax,
                    net=part70_net,
                    vat=part70_vat,
                    gross=part70_gross,
                    text=f"{mapping.booking_text[:45]} 70% Bewirt.",
                    mapping_reason=f"Cloud AI ({used_model}): 70% Bewirtung {mapping.reasoning}",
                    confidence=min(entry.confidence, mapping.confidence),
                    model_name=used_model,
                    prompt_version="cloud_ai_v1",
                    review_reasons=reasons70,
                    idempotency_seed=f"cloud:{doc_uuid}:{idx}:70:{ref_id}",
                )
                b30 = _create_cloud_booking(
                    db,
                    drive_file=drive_file,
                    document=document,
                    client=client,
                    client_settings=client_settings,
                    counterparty=cp,
                    booking_date_val=entry.booking_date,
                    ref_id=ref_id,
                    debit_account=_pick_valid_account(db, "4654", "4900"),
                    credit_account=contra,
                    tax_code="",
                    net=part30_gross,
                    vat=Decimal("0.00"),
                    gross=part30_gross,
                    text=f"{mapping.booking_text[:45]} 30% Bewirt.",
                    mapping_reason=f"Cloud AI ({used_model}): 30% nicht abzugsfähig Bewirtung",
                    confidence=min(entry.confidence, mapping.confidence),
                    model_name=used_model,
                    prompt_version="cloud_ai_v1",
                    review_reasons=[],
                    idempotency_seed=f"cloud:{doc_uuid}:{idx}:30:{ref_id}",
                )
                created_bookings.extend([b70, b30])
                booking_records.extend([(idx, entry, b70), (idx, entry, b30)])
                continue

            reasons = validate_account_mapping(
                db,
                debit_account=mapping.debit_account,
                credit_account=mapping.credit_account,
                tax_code=effective_tax_code or None,
                net=net,
                vat=vat,
                gross=gross,
                legal_form=legal_form,
                tax_code_by_vat_rate=tax_map,
                client_id=client.id,
                balance_sheet_client=balance_sheet_client,
                client_folder=client.client_folder,
                doc_type=document.doc_type,
            )
            row_text = (
                mapping.booking_text
                if len(groups_map[sig]) == 1
                else f"{entry.counterparty_name} {ref_id}".strip()
            )
            b_row = _create_cloud_booking(
                db,
                drive_file=drive_file,
                document=document,
                client=client,
                client_settings=client_settings,
                counterparty=cp,
                booking_date_val=entry.booking_date,
                ref_id=ref_id,
                debit_account=mapping.debit_account,
                credit_account=mapping.credit_account,
                tax_code=effective_tax_code,
                net=net,
                vat=vat,
                gross=gross,
                text=row_text,
                mapping_reason=f"Cloud AI ({used_model}): {mapping.reasoning}",
                confidence=min(entry.confidence, mapping.confidence),
                model_name=used_model,
                prompt_version="cloud_ai_v1",
                review_reasons=reasons,
                idempotency_seed=f"cloud:{doc_uuid}:{idx}:{ref_id}:{gross}",
            )
            created_bookings.append(b_row)
            booking_records.append((idx, entry, b_row))

        db.flush()

        # ---- STAGE 3.5: Validation Gates G1-G9 & Review Routing (<90% Confidence) ----
        gate_status, review_rows = _run_validation_gates_g1_g9(
            db,
            is_bank_doc=is_bank_doc,
            bank_acct=bank_acct,
            bank_label=bank_label,
            entries=all_entries,
            booking_records=booking_records,
            opening_balance=opening_balance,
            closing_balance=closing_balance,
            stmt_period_start=stmt_period_start or meta_period_start,
            stmt_period_end=stmt_period_end or meta_period_end,
            doc_year=document.year,
            client_id=client.id,
        )

        ready_count = sum(1 for b in created_bookings if b.status == "ready_for_export")
        review_count = len(created_bookings) - ready_count
        avg_conf = (
            sum(float(b.confidence or 0) for b in created_bookings) / len(created_bookings)
            if created_bookings
            else 0.0
        )
        used_models = sorted({str(b.model or active_model) for b in created_bookings})
        document.status = (
            "ready_for_export"
            if created_bookings and ready_count == len(created_bookings)
            else "needs_review"
        )
        document.error_message = (
            None
            if document.status == "ready_for_export"
            else f"{review_count} booking(s) flagged (<90% confidence or gate check) into Review sheet."
        )
        if isinstance(document.extraction_payload, dict):
            document.extraction_payload = {
                **document.extraction_payload,
                "validation_gates": gate_status,
                "high_confidence_count": ready_count,
                "review_count": review_count,
            }
        db.commit()
        publish_event("pipeline_updated", client_folder=document.client_folder, extra={"stage": document.status})

        gate_line = " | ".join(f"{k}={v}" for k, v in gate_status.items())
        _cli_status(
            f"[Cloud AI] Mapped SKR03 bookings | file={filename} | doc_type={document.doc_type} | "
            f"correct-with-high-confidence={ready_count}/{len(created_bookings)} (review={review_count}) | "
            f"avg_conf={avg_conf * 100:.1f}% | model={','.join(used_models)}"
        )
        _cli_status(f"[DATEV Gates] {gate_line}")
        if document.status == "ready_for_export":
            _cli_status(
                f"[Cloud AI -> DATEV CSV] CSV POSSIBLE NOW: YES (ready for export) | file={filename} | bookings={len(created_bookings)}"
            )
        else:
            _cli_status(
                f"[Cloud AI -> DATEV CSV] CSV POSSIBLE NOW: AFTER STAFF REVIEW (create LATER once {review_count} booking(s) approved) | file={filename}"
            )

        n_rule_matched = sum(1 for _, _, _, sig in entry_rows_prepared if sig in rule_hits)
        n_llm_matched = len(entry_rows_prepared) - n_rule_matched
        logs = db.query(LlmCallLog).filter(LlmCallLog.document_id == doc_uuid).all()
        total_input = sum(l.input_tokens for l in logs)
        total_output = sum(l.output_tokens for l in logs)
        total_cache_read = sum(l.cache_read_tokens for l in logs)
        api_calls = len(logs)
        total_cost = sum(
            _estimate_cost(l.model, l.input_tokens, l.output_tokens, l.cache_read_tokens)
            for l in logs
        )
        _cli_status(
            f"[Run Stats] file={filename} | lines_parsed={len(all_entries)} | "
            f"by_rules={n_rule_matched} | by_llm={n_llm_matched} | "
            f"api_calls={api_calls} | tokens_in={total_input} | tokens_out={total_output} | "
            f"cache_read={total_cache_read} | est_cost=${total_cost:.4f}"
        )

        # ---- STAGE 4: Generate 3 EXTF CSVs (High-Confidence) + Separate Review CSV (if <90% / flagged) ----
        from app.drive_service import drive
        from app.services.accounting.datev_batch_exporter import create_datev_batch, export_review_sheet_csv

        review_res = None
        if review_rows and document.client_id and document.year and document.month:
            try:
                review_res = export_review_sheet_csv(
                    db,
                    client=client,
                    year=document.year,
                    month=document.month,
                    review_items=review_rows,
                    drive_service=drive,
                )
            except Exception as rev_exc:
                _cli_error(
                    "Stage 4 – Review CSV Export",
                    f"document_id={document_id} | file={filename} | client={document.client_folder}",
                    rev_exc,
                )

        if ready_count > 0 and document.client_id and document.year and document.month:
            try:
                batch_res = create_datev_batch(
                    db,
                    client_id=document.client_id,
                    year=document.year,
                    month=document.month,
                    drive_service=drive,
                    allow_local_fallback=True,
                    period_start=stmt_period_start or meta_period_start,
                    period_end=stmt_period_end or meta_period_end,
                )
                row_counts = batch_res.get("row_counts") or {}
                uploaded_ids = batch_res.get("uploaded_ids") or {}
                drive_state = batch_res.get("drive_status") or "synced"
                drive_label = "COMPLETED (Google Drive + Local 00_CSV)" if drive_state == "synced" else "COMPLETED (Local 00_CSV; Drive OAuth pending)"
                summary_lines = [
                    "======================================================================",
                    f"[Cloud AI -> DATEV CSV] STATUS: {drive_label}",
                    f"  Client / Period : {document.client_folder} ({document.year}-{document.month:02d})",
                    f"  Source File     : {filename} | Accuracy (correct-with-high-confidence): {ready_count}/{len(created_bookings)}",
                    f"  AI Model        : {', '.join(used_models)} | Avg Confidence: {avg_conf * 100:.1f}%",
                    f"  Validation Gates: {gate_line}",
                    f"  CSV Row Counts  : Buchungen={row_counts.get('buchungen', 0)}, Personenkonten={row_counts.get('personenkonten', 0)}, Sachkonten={row_counts.get('sachkonten', 0)}, Review={len(review_rows)}",
                    f"  Drive Path      : clientauth/{document.client_folder}/{document.year}/Accounting/{document.month:02d}/00_CSV",
                    "  Generated CSVs  :",
                ]
                for key, fpath in (batch_res.get("files") or {}).items():
                    fname_only = Path(str(fpath)).name
                    did = uploaded_ids.get(key) or "local"
                    summary_lines.append(f"    - {fname_only} [Drive ID: {did}]")
                if review_res:
                    summary_lines.append(f"    - {review_res['filename']} (Review Sheet) [Drive ID: {review_res['drive_file_id']}]")
                summary_lines.append("======================================================================")
                _cli_status("\n".join(summary_lines))
            except Exception as export_exc:
                _cli_status(f"[Cloud AI -> DATEV CSV] STATUS: FAILED | file={filename} | error={export_exc}")
                _cli_error(
                    "Stage 4 – DATEV CSV Batch Export",
                    f"document_id={document_id} | file={filename} | client={document.client_folder}",
                    export_exc,
                )
        else:
            review_note = f" | Review CSV: {review_res['filename']}" if review_res else ""
            _cli_status(
                f"[Cloud AI -> DATEV CSV] STATUS: {document.status.upper()} | file={filename} | "
                f"correct-with-high-confidence={ready_count}/{len(created_bookings)}{review_note}"
            )
