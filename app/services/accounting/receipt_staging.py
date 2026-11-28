from __future__ import annotations

import hashlib
import io
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import pypdf
from sqlalchemy.orm import Session

from app.models import (
    Booking,
    ClientAccount,
    ClientAccountingSettings,
    Counterparty,
    DriveFile,
    ExtractedDocument,
    Skr03Account,
)
from app.services.accounting.llm_extractor import deterministic_german_bank_parser
from app.services.accounting.pipeline import load_skr03_catalog, resolve_counterparty
from app.services.paddle_ocr_service import extract_entities_from_text

CENT = Decimal("0.01")

_SECTION_SPLIT_RE = re.compile(
    r"(?im)^(?=\s*(?:---\s*)?(?:Receipt|Quittung|Beleg|Kassenbon|Rechnung)\s*(?:#|Nr\.?|No\.?)?\s*\d+)"
)


def _cp1252_safe(value: str, max_len: int | None = None) -> str:
    cleaned = (
        str(value or "")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\xa0", " ")
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    encoded = cleaned.encode("cp1252", errors="replace").decode("cp1252")
    return encoded[:max_len] if max_len else encoded


def _parse_decimal(raw: Any, default: str = "0.00") -> Decimal:
    if isinstance(raw, Decimal):
        return raw.quantize(CENT, rounding=ROUND_HALF_UP)
    try:
        text = str(raw or default).strip().replace("EUR", "").replace("€", "").strip()
        if "," in text and "." in text:
            text = text.replace(".", "").replace(",", ".")
        elif "," in text:
            text = text.replace(",", ".")
        return abs(Decimal(text)).quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _parse_date_value(raw: Any, fallback_year: int, fallback_month: int) -> datetime:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day)
    text = str(raw or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed
        except ValueError:
            continue
    return datetime(fallback_year, max(1, min(12, fallback_month or 1)), 1)


def _infer_expense_account(db: Session, text: str, vendor: str, filename: str) -> str:
    combined = f"{text} {vendor} {filename}".lower()
    candidates = [
        (("telekom", "vodafone", "o2", "telefon", "internet", "mobilfunk"), "4920"),
        (("cloudhost", "aws", "azure", "software", "lizenz", "hosting", "edv", "saas", "adobe", "microsoft"), "4806"),
        (("shell", "aral", "esso", "total", "tankstelle", "benzin", "diesel", "kfz"), "4530"),
        (("restaurant", "cafe", "bistro", "bewirtung", "catering", "hotel"), "4650"),
        (("miete", "pacht", "rent", "immobilien"), "4210"),
        (("strom", "gas", "wasser", "energie", "siemens energy", "stadtwerke"), "4240"),
        (("porto", "dhl", "post", "versand", "briefmarke"), "4910"),
        (("büro", "buro", "office", "staples", "papier", "toner", "amazon"), "4930"),
        (("steuerberater", "fintax", "buchhaltung", "audit", "kanzlei"), "4955"),
    ]
    chosen = "4980"
    for keywords, account_nr in candidates:
        if any(kw in combined for kw in keywords):
            chosen = account_nr
            break

    if db.get(Skr03Account, chosen) is not None:
        return chosen
    for fallback in ("4930", "4980", "3400", "4920"):
        if db.get(Skr03Account, fallback) is not None:
            return fallback
    first_acct = db.query(Skr03Account.account_nr).first()
    return first_acct[0] if first_acct else "4980"


def _ensure_client_and_settings(
    db: Session,
    client_folder: str,
    year: int,
    current_client: ClientAccount | None = None,
) -> tuple[ClientAccount | None, ClientAccountingSettings | None]:
    if db.query(Skr03Account.account_nr).first() is None:
        load_skr03_catalog(db)

    client = current_client
    if client is None or not client.id:
        client = (
            db.query(ClientAccount)
            .filter(ClientAccount.client_folder == client_folder)
            .first()
        )
    if client is None or not client.id:
        return None, None

    settings_row = db.get(ClientAccountingSettings, client.id)
    if settings_row is None:
        settings_row = ClientAccountingSettings(
            client_id=client.id,
            legal_form="einzelunternehmen",
            accounting_basis="euer",
            consultant_number="10001",
            datev_client_number="20001",
            fiscal_year_start=f"{year}-01-01",
            bank_account_nr="1200",
            tax_code_by_vat_rate={"19": "9", "7": "8", "0": ""},
            export_enabled=True,
        )
        db.add(settings_row)
        db.flush()
    return client, settings_row


def _split_page_into_receipts(
    page_text: str,
    page_number: int,
    filename: str,
) -> list[dict[str, Any]]:
    text = (page_text or "").strip()
    if not text:
        return []

    bank_parsed = deterministic_german_bank_parser(text, filename)
    bank_txs = bank_parsed.get("transactions") or []
    if bank_txs:
        items: list[dict[str, Any]] = []
        for idx, tx in enumerate(bank_txs, start=1):
            gross = _parse_decimal(tx.get("amount"), "0.00")
            if gross <= Decimal("0.00"):
                continue
            items.append(
                {
                    "page": page_number,
                    "sub_index": idx,
                    "counterparty": tx.get("counterparty_name") or "Bank Transaction",
                    "document_date": tx.get("booking_date") or "",
                    "reference": tx.get("reference") or f"{Path(filename).stem[:18]}-B{page_number}_{idx}",
                    "gross_amount": gross,
                    "vat_rate": "19",
                    "iban": tx.get("counterparty_iban") or "",
                    "raw_text": tx.get("purpose") or text[:200],
                    "is_bank_tx": True,
                }
            )
        if items:
            return items

    chunks = [chunk.strip() for chunk in _SECTION_SPLIT_RE.split(text) if chunk.strip()]
    if len(chunks) <= 1:
        chunks = [text]

    extracted_items: list[dict[str, Any]] = []
    for idx, chunk in enumerate(chunks, start=1):
        entities = extract_entities_from_text(chunk, filename, "Accounting")
        gross = _parse_decimal(entities.get("gross_amount"), "0.00")
        vat_rate = str(entities.get("vat_rate") or "19").strip()
        if vat_rate not in {"0", "7", "19"}:
            vat_rate = "19"
        extracted_items.append(
            {
                "page": page_number,
                "sub_index": idx,
                "counterparty": entities.get("counterparty") or "",
                "document_date": entities.get("document_date") or "",
                "reference": entities.get("reference") or "",
                "gross_amount": gross,
                "vat_rate": vat_rate,
                "iban": entities.get("iban") or "",
                "raw_text": chunk,
                "is_bank_tx": "bank" in filename.lower() or "kontoauszug" in chunk.lower(),
            }
        )
    return extracted_items


def _extract_receipt_items(
    file_bytes: bytes,
    filename: str,
    ocr_record: dict[str, Any],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if filename.lower().endswith(".pdf") and b"%%EOF" in file_bytes[-4096:]:
        try:
            reader = pypdf.PdfReader(io.BytesIO(file_bytes))
            for page_idx, page in enumerate(reader.pages, start=1):
                page_text = page.extract_text() or ""
                items.extend(_split_page_into_receipts(page_text, page_idx, filename))
        except Exception:
            items = []

    positive_items = [item for item in items if item["gross_amount"] > Decimal("0.00")]
    if positive_items:
        return positive_items

    entities = ocr_record.get("entities") or {}
    fallback_gross = _parse_decimal(entities.get("gross_amount"), "0.00")
    if items:
        # Keep non-empty text pages only if fallback failed; otherwise use OCR entities
        if fallback_gross <= Decimal("0.00"):
            return items
    if fallback_gross > Decimal("0.00") or entities.get("counterparty") or entities.get("reference"):
        vat_rate = str(entities.get("vat_rate") or "19").strip()
        if vat_rate not in {"0", "7", "19"}:
            vat_rate = "19"
        return [
            {
                "page": 1,
                "sub_index": 1,
                "counterparty": entities.get("counterparty") or "",
                "document_date": entities.get("document_date") or "",
                "reference": entities.get("reference") or "",
                "gross_amount": fallback_gross,
                "vat_rate": vat_rate,
                "iban": entities.get("iban") or "",
                "raw_text": ocr_record.get("raw_text") or filename,
                "is_bank_tx": "bank" in filename.lower(),
            }
        ]
    return []


def stage_accounting_document_bookings(
    db: Session,
    drive_file: DriveFile,
    document: ExtractedDocument,
    file_bytes: bytes,
    ocr_record: dict[str, Any],
    current_client: ClientAccount | None = None,
) -> list[Booking]:
    """
    Stage extracted Accounting receipts/transactions into Booking rows with status='ready_for_export'.
    Generates 0 CSV files on upload; batch export later creates the 3 DATEV EXTF CSVs.
    """
    client, client_settings = _ensure_client_and_settings(
        db,
        drive_file.client_folder,
        drive_file.year,
        current_client=current_client,
    )
    if client is None:
        return []

    document.client_id = client.id
    receipt_items = _extract_receipt_items(file_bytes, drive_file.filename, ocr_record)
    if not receipt_items:
        return []

    target_month = drive_file.month or 1
    tax_map = (client_settings.tax_code_by_vat_rate if client_settings else None) or {
        "19": "9",
        "7": "8",
        "0": "",
    }
    stem = re.sub(r"[^A-Za-z0-9_-]", "", Path(drive_file.filename).stem)[:16] or "BELEG"
    staged_bookings: list[Booking] = []

    for idx, item in enumerate(receipt_items, start=1):
        gross = _parse_decimal(item["gross_amount"], "0.00")
        if gross <= Decimal("0.00"):
            continue

        vat_rate_str = str(item.get("vat_rate") or "19")
        rate_decimal = Decimal(vat_rate_str) / Decimal("100")
        net = (gross / (Decimal("1") + rate_decimal)).quantize(CENT, rounding=ROUND_HALF_UP)
        vat = (gross - net).quantize(CENT, rounding=ROUND_HALF_UP)
        tax_code = str(tax_map.get(vat_rate_str, "9" if vat_rate_str == "19" else ("8" if vat_rate_str == "7" else "")))

        vendor_name = _cp1252_safe(
            item.get("counterparty") or Path(drive_file.filename).stem.replace("_", " "),
            max_len=120,
        ) or "Diverse Lieferanten"
        booking_dt = _parse_date_value(item.get("document_date"), drive_file.year, target_month)
        ref_id = _cp1252_safe(
            item.get("reference") or f"{stem}-P{item['page']}_{item['sub_index']}",
            max_len=36,
        )

        counterparty: Counterparty | None = None
        if vendor_name:
            counterparty = resolve_counterparty(
                db,
                client_id=client.id,
                client_folder=client.client_folder,
                kind="supplier",
                name=vendor_name,
                iban=_cp1252_safe(item.get("iban") or "", max_len=34) or None,
            )

        debit_account = _infer_expense_account(
            db,
            str(item.get("raw_text") or ""),
            vendor_name,
            drive_file.filename,
        )
        if item.get("is_bank_tx") or counterparty is None:
            credit_account = (client_settings.bank_account_nr if client_settings and client_settings.bank_account_nr else "1200")
        else:
            credit_account = counterparty.account_nr

        idempotency_key = hashlib.sha256(
            f"stage:{drive_file.id}:{idx}:{item['page']}:{item['sub_index']}:{ref_id}".encode("utf-8")
        ).hexdigest()[:64]

        existing = (
            db.query(Booking)
            .filter(Booking.idempotency_key == idempotency_key)
            .first()
        )
        if existing is not None:
            staged_bookings.append(existing)
            continue

        booking_text = _cp1252_safe(f"{vendor_name} {ref_id}".strip(), max_len=60)
        booking = Booking(
            document_id=document.id,
            client_id=client.id,
            client_folder=client.client_folder,
            counterparty_id=counterparty.id if counterparty else None,
            year=drive_file.year,
            month=target_month,
            booking_date=booking_dt,
            document_date=booking_dt,
            document_ref=ref_id,
            debit_account=debit_account,
            credit_account=credit_account,
            tax_code=tax_code,
            net=net,
            vat=vat,
            gross=gross,
            currency=client.currency or "EUR",
            text=booking_text,
            mapping_reason=f"Staged from OCR page {item['page']} ({drive_file.filename})",
            confidence=Decimal("0.9200"),
            status="ready_for_export",
            review_reasons=[],
            model="paddleocr-deterministic-staging",
            prompt_version="v1",
            idempotency_key=idempotency_key,
            exported_at=None,
        )
        db.add(booking)
        staged_bookings.append(booking)

    if staged_bookings:
        document.status = "ready_for_export"
        document.error_message = None
    db.flush()
    return staged_bookings
