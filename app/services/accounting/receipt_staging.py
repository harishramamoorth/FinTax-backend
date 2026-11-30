from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from sqlalchemy.orm import Session

from app.models import ClientAccount, ClientAccountingSettings, Skr03Account
from app.services.accounting.pipeline import load_skr03_catalog

CENT = Decimal("0.01")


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
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return datetime(fallback_year, max(1, min(12, fallback_month or 1)), 1)


def _account_flags(db: Session, account_nr: str) -> set[str]:
    acct = db.get(Skr03Account, account_nr)
    if acct is None or not acct.flags:
        return set()
    return set(acct.flags)


def _pick_valid_account(db: Session, preferred: str, fallback: str = "4980") -> str:
    for candidate in (preferred, fallback, "4930", "4980", "4920"):
        acct = db.get(Skr03Account, candidate)
        if acct is not None and not ({"R", "S", "V"} & set(acct.flags or [])):
            return candidate
    return fallback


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
    if client is None and client_folder in {"07_002_haris", "07_005_fintax"}:
        from app.routers.clients import seed_default_client
        seed_default_client(db)
        client = (
            db.query(ClientAccount)
            .filter(ClientAccount.client_folder == client_folder)
            .first()
        )
    if client is None or not client.id:
        return None, None

    settings_row = db.get(ClientAccountingSettings, client.id)
    if settings_row is None:
        comp_lower = (client.company_name or "").lower()
        legal_form = "ug_gmbh" if any(k in comp_lower for k in ("ug", "gmbh", "ag", "kg")) else "einzelunternehmen"
        settings_row = ClientAccountingSettings(
            client_id=client.id,
            legal_form=legal_form,
            accounting_basis="balance_sheet",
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
