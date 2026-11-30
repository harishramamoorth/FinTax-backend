import json
import re
import unicodedata
from difflib import SequenceMatcher
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import cast, Integer
from sqlalchemy.orm import Session

from app.models import (
    ClientAccount,
    ClientAccountOverride,
    Counterparty,
    DriveFile,
    ExtractedDocument,
    Skr03Account,
)
from .pipeline_schemas import BankStatementExtraction, InvoiceExtraction

CENT = Decimal("0.01")
CATALOG_DIR = Path(__file__).resolve().parents[3] / "data" / "skr03"
PERSONAL_CUSTOMER_MIN = 10000
PERSONAL_CUSTOMER_MAX = 69999
PERSONAL_SUPPLIER_MIN = 70000
PERSONAL_SUPPLIER_MAX = 99999
EÜR_ONLY_ACCOUNTS = {str(number) for number in range(1445, 1450)} | {"1580"}
DOCUMENT_REFERENCE_RE = re.compile(
    r"\b(?:rechnung|invoice|quittung|receipt|beleg)\s*"
    r"(?:nr\.?|nummer|no\.?|number|#)\s*[:.]?\s*([A-Z0-9][A-Z0-9/-]{2,})",
    re.IGNORECASE,
)


def round_money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def validate_invoice_arithmetic(invoice: InvoiceExtraction) -> list[str]:
    issues: list[str] = []
    for index, item in enumerate(invoice.line_items, start=1):
        if round_money(item.net + item.vat) != round_money(item.gross):
            issues.append(f"Line {index}: net plus VAT does not equal gross.")

    if invoice.line_items:
        line_net = round_money(sum((item.net for item in invoice.line_items), Decimal("0")))
        line_vat = round_money(sum((item.vat for item in invoice.line_items), Decimal("0")))
        line_gross = round_money(sum((item.gross for item in invoice.line_items), Decimal("0")))
        if line_net != round_money(invoice.total_net):
            issues.append("Line net totals do not match the invoice net total.")
        if line_vat != round_money(invoice.total_vat):
            issues.append("Line VAT totals do not match the invoice VAT total.")
        if line_gross != round_money(invoice.total_gross):
            issues.append("Line gross totals do not match the invoice gross total.")

    if round_money(invoice.total_net + invoice.total_vat) != round_money(invoice.total_gross):
        issues.append("Invoice net plus VAT does not equal gross.")
    if invoice.vat_by_rate:
        rate_total = round_money(sum(invoice.vat_by_rate.values(), Decimal("0")))
        if rate_total != round_money(invoice.total_vat):
            issues.append("VAT-by-rate totals do not match total VAT.")
    return issues


def validate_bank_statement_arithmetic(
    statement: BankStatementExtraction,
) -> list[str]:
    transaction_total = sum(
        (transaction.amount for transaction in statement.transactions), Decimal("0")
    )
    expected_closing = round_money(statement.opening_balance + transaction_total)
    if expected_closing != round_money(statement.closing_balance):
        return [
            "Opening balance plus transaction amounts does not equal closing balance."
        ]
    return []


def load_skr03_catalog(
    db: Session, data_dir: Path = CATALOG_DIR, version: str = "compass-1"
) -> int:
    accounts = json.loads((data_dir / "accounts.json").read_text(encoding="utf-8"))
    for account in accounts:
        row = db.get(Skr03Account, account["account_nr"])
        if row is None:
            row = Skr03Account(account_nr=account["account_nr"])
            db.add(row)
        row.name_de = account["name_de"]
        row.name_en = account.get("name_en")
        row.flag = account.get("flag")
        row.flags = account.get("flags", [])
        row.program_link = account.get("program_link")
        row.range_end = account.get("range_end")
        row.account_class = account["class"]
        row.account_group = account.get("group")
        row.is_core = bool(account.get("is_core"))
        row.catalog_version = version
    db.commit()
    return len(accounts)


def lookup_account(
    db: Session, account_nr: str, client_id: UUID | None = None
) -> dict[str, Any] | None:
    account = db.get(Skr03Account, account_nr)
    if account is None:
        return None
    custom_name = None
    disabled = False
    if client_id:
        override = (
            db.query(ClientAccountOverride)
            .filter(
                ClientAccountOverride.client_id == client_id,
                ClientAccountOverride.account_nr == account_nr,
            )
            .first()
        )
        if override:
            custom_name = override.custom_name
            disabled = override.disabled
    return {
        "account_nr": account.account_nr,
        "name": custom_name or account.name_de,
        "name_de": account.name_de,
        "name_en": account.name_en,
        "flags": account.flags or [],
        "program_link": account.program_link,
        "account_class": account.account_class,
        "disabled": disabled,
    }


def retrieve_account_candidates(
    db: Session,
    description: str,
    client_id: UUID | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    query_tokens = set(normalize_counterparty_name(description).split())
    accounts = db.query(Skr03Account).all()
    overrides: dict[str, ClientAccountOverride] = {}
    if client_id:
        overrides = {
            override.account_nr: override
            for override in db.query(ClientAccountOverride)
            .filter(ClientAccountOverride.client_id == client_id)
            .all()
        }

    ranked: list[tuple[float, dict[str, Any]]] = []
    for account in accounts:
        override = overrides.get(account.account_nr)
        if override and override.disabled:
            continue
        if {"R", "S", "V"} & set(account.flags or []):
            continue
        if account.account_class in {"5", "6"}:
            continue
        name = override.custom_name if override and override.custom_name else account.name_de
        searchable = normalize_counterparty_name(
            " ".join(filter(None, (name, account.name_en or "")))
        )
        tokens = set(searchable.split())
        overlap = len(query_tokens & tokens) / max(1, len(query_tokens | tokens))
        similarity = SequenceMatcher(None, " ".join(sorted(query_tokens)), searchable).ratio()
        score = overlap * 2 + similarity + (0.25 if account.is_core else 0)
        ranked.append(
            (
                score,
                {
                    "account_nr": account.account_nr,
                    "name": name,
                    "name_en": account.name_en,
                    "flags": account.flags or [],
                    "group": account.account_group,
                    "is_core": account.is_core,
                },
            )
        )
    ranked.sort(key=lambda item: (-item[0], item[1]["account_nr"]))
    shortlist = [row for _, row in ranked[:limit]]

    # Keep the retrieval set useful even for short descriptions with no lexical match.
    core = [row for _, row in ranked if row["is_core"]]
    included = {row["account_nr"] for row in shortlist}
    for row in core:
        if len(shortlist) >= limit or row["account_nr"] in included:
            continue
        shortlist.append(row)
        included.add(row["account_nr"])
    return shortlist


def load_mapping_examples() -> list[dict[str, Any]]:
    return json.loads(
        (CATALOG_DIR / "standard_postings.json").read_text(encoding="utf-8")
    )


def normalize_counterparty_name(name: str) -> str:
    folded = name.casefold().replace("ß", "ss").strip()
    decomposed = unicodedata.normalize("NFKD", folded)
    ascii_name = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    ascii_name = re.sub(r"[^a-z0-9]+", " ", ascii_name).strip()
    suffixes = (
        "gesellschaft mit beschrankter haftung",
        "haftungsbeschrankt",
        "gmbh",
        "ug",
        "ag",
        "gbr",
        "kg",
        "ohg",
        "ek",
        "e k",
    )
    for suffix in suffixes:
        ascii_name = re.sub(rf"(?:^|\s){re.escape(suffix)}$", "", ascii_name).strip()
    return ascii_name


def _allocate_personal_account(
    db: Session, client_id: UUID | None, client_folder: str, kind: str
) -> str:
    if kind == "customer":
        lower, upper = PERSONAL_CUSTOMER_MIN, PERSONAL_CUSTOMER_MAX
    elif kind == "supplier":
        lower, upper = PERSONAL_SUPPLIER_MIN, PERSONAL_SUPPLIER_MAX
    else:
        raise ValueError(f"Unsupported counterparty kind: {kind}")

    highest = (
        db.query(cast(Counterparty.account_nr, Integer))
        .filter(
            Counterparty.client_id == client_id,
            Counterparty.client_folder == client_folder,
            Counterparty.kind == kind,
        )
        .order_by(cast(Counterparty.account_nr, Integer).desc())
        .first()
    )
    next_number = max(lower, (highest[0] + 1) if highest else lower)
    if next_number > upper:
        raise ValueError(f"No {kind} personal account numbers remain for this client")
    return str(next_number)


def resolve_counterparty(
    db: Session,
    *,
    client_id: UUID | None,
    client_folder: str,
    kind: str,
    name: str,
    vat_id: str | None = None,
    iban: str | None = None,
    address: dict[str, Any] | None = None,
) -> Counterparty:
    normalized_name = normalize_counterparty_name(name)
    if not normalized_name:
        raise ValueError("Counterparty name must contain searchable characters")
    if kind not in {"customer", "supplier"}:
        raise ValueError(f"Unsupported counterparty kind: {kind}")
    base = db.query(Counterparty).filter(
        Counterparty.client_id == client_id,
        Counterparty.client_folder == client_folder,
        Counterparty.kind == kind,
    )
    if vat_id:
        vat_key = re.sub(r"\s+", "", vat_id).upper()
        found = base.filter(Counterparty.vat_id == vat_key).first()
        if found:
            return found
    if iban:
        iban_key = re.sub(r"\s+", "", iban).upper()
        found = base.filter(Counterparty.iban == iban_key).first()
        if found:
            return found
    found = base.filter(Counterparty.name_normalized == normalized_name).first()
    if found:
        return found

    row = Counterparty(
        client_id=client_id,
        client_folder=client_folder,
        kind=kind,
        name_normalized=normalized_name,
        display_name=name.strip(),
        vat_id=re.sub(r"\s+", "", vat_id).upper() if vat_id else None,
        iban=re.sub(r"\s+", "", iban).upper() if iban else None,
        address=address,
        account_nr=_allocate_personal_account(db, client_id, client_folder, kind),
    )
    db.add(row)
    db.flush()
    return row


def validate_account_mapping(
    db: Session,
    *,
    debit_account: str,
    credit_account: str,
    tax_code: str | None,
    net: Decimal,
    vat: Decimal,
    gross: Decimal,
    legal_form: str,
    tax_code_by_vat_rate: dict[str, str] | None = None,
    opening_balance: bool = False,
    client_id: UUID | None = None,
    balance_sheet_client: bool = True,
    client_folder: str | None = None,
    doc_type: str | None = None,
) -> list[str]:
    issues: list[str] = []
    if debit_account == credit_account:
        issues.append("Debit and credit accounts must differ.")

    has_automatic_vat = False
    for account_nr in (debit_account, credit_account):
        if not account_nr.isdigit():
            issues.append(f"Account {account_nr!r} must contain digits only.")
            continue
        if len(account_nr) == 5:
            account_number = int(account_nr)
            valid_personal = (
                PERSONAL_CUSTOMER_MIN <= account_number <= PERSONAL_CUSTOMER_MAX
                or PERSONAL_SUPPLIER_MIN <= account_number <= PERSONAL_SUPPLIER_MAX
            )
            if not valid_personal:
                issues.append(f"Personal account {account_nr} is outside allowed ranges.")
            elif client_folder and not (
                db.query(Counterparty)
                .filter(
                    Counterparty.client_id == client_id,
                    Counterparty.client_folder == client_folder,
                    Counterparty.account_nr == account_nr,
                )
                .first()
            ):
                issues.append(f"Personal account {account_nr} is not allocated to this client.")
            continue
        if len(account_nr) != 4:
            issues.append(f"Account {account_nr} must be a four-digit SKR03 account.")
            continue

        account = lookup_account(db, account_nr, client_id)
        if account is None:
            issues.append(f"Account {account_nr} does not exist in the SKR03 catalog.")
            continue
        if account["disabled"]:
            issues.append(f"Account {account_nr} is disabled for this client.")
        flags = account["flags"]
        if "R" in flags:
            issues.append(f"Account {account_nr} is reserved and cannot be posted.")
        if "S" in flags:
            issues.append(f"Account {account_nr} is a control account and cannot be posted directly.")
        if "V" in flags and not opening_balance:
            issues.append(f"Account {account_nr} is only valid for opening balances.")
        if balance_sheet_client and account_nr in EÜR_ONLY_ACCOUNTS:
            issues.append(f"Account {account_nr} is EÜR-only and invalid for this balance-sheet client.")
        if account_nr[0] in {"5", "6"}:
            issues.append(f"Account class {account_nr[0]} is unused in this SKR03 chart.")
        if legal_form == "ug_gmbh" and 1800 <= int(account_nr) <= 1899:
            issues.append(f"Owner/private account {account_nr} is invalid for a UG/GmbH.")

        if {"AM", "AV"} & set(flags):
            has_automatic_vat = True
            if tax_code:
                issues.append(f"Automatic VAT account {account_nr} must not use a tax code.")

    if round_money(net + vat) != round_money(gross):
        issues.append("Net plus VAT does not equal gross.")

    def _is_balance_or_person(acct: str) -> bool:
        return (len(acct) == 5 and acct.isdigit()) or (len(acct) == 4 and acct.startswith("1"))

    if tax_code and _is_balance_or_person(debit_account) and _is_balance_or_person(credit_account):
        issues.append("Balance-sheet payment entries (bank vs Debitor/Kreditor) must not carry a VAT tax code.")
    if doc_type == "invoice_incoming" and not (
        credit_account.isdigit()
        and PERSONAL_SUPPLIER_MIN
        <= int(credit_account)
        <= PERSONAL_SUPPLIER_MAX
    ):
        issues.append("Incoming invoices must credit a supplier personal account.")
    if doc_type == "invoice_outgoing" and not (
        debit_account.isdigit()
        and PERSONAL_CUSTOMER_MIN
        <= int(debit_account)
        <= PERSONAL_CUSTOMER_MAX
    ):
        issues.append("Outgoing invoices must debit a customer personal account.")
    if not has_automatic_vat and tax_code_by_vat_rate is not None and vat != 0:
        rate = str(round((vat / net * Decimal("100")) if net else Decimal("0"), 2))
        rate = format(Decimal(rate).normalize(), "f")
        expected = tax_code_by_vat_rate.get(rate)
        if expected is not None and tax_code != expected:
            issues.append(f"Tax code does not match the configured {rate}% VAT mapping.")
    return list(dict.fromkeys(issues))


def ingest_ocr_record(
    db: Session,
    drive_file: DriveFile,
    ocr_record: dict[str, Any],
    client: ClientAccount | None = None,
) -> ExtractedDocument:
    if drive_file.category != "Accounting" or drive_file.is_csv:
        raise ValueError("Only non-CSV Accounting documents enter the booking pipeline")
    if drive_file.month is None:
        raise ValueError("Accounting document is missing its upload month")
    if client is None:
        client = (
            db.query(ClientAccount)
            .filter(ClientAccount.client_folder == drive_file.client_folder)
            .first()
        )
    row = (
        db.query(ExtractedDocument)
        .filter(ExtractedDocument.source_drive_file_id == drive_file.id)
        .first()
    )
    if row is None:
        row = ExtractedDocument(
            source_drive_file_id=drive_file.id,
            client_id=client.id if client else None,
            client_folder=drive_file.client_folder,
            ocr_record_id=str(ocr_record.get("id")) if ocr_record.get("id") else None,
            year=drive_file.year,
            month=drive_file.month,
            status="unprocessed",
            ocr_payload=ocr_record,
        )
        db.add(row)
    else:
        row.ocr_record_id = str(ocr_record.get("id")) if ocr_record.get("id") else None
        row.ocr_payload = ocr_record
    if row.status == "unprocessed":
        references = {
            match.group(1).upper()
            for match in DOCUMENT_REFERENCE_RE.finditer(
                str(ocr_record.get("raw_text") or "")
            )
        }
        if len(references) > 1:
            row.status = "needs_review"
            row.error_message = (
                "Multiple invoice or receipt references were detected in this upload. "
                "Separate the documents before processing."
            )
    db.flush()
    return row


def sync_ocr_json_records(db: Session) -> int:
    from app.services.paddle_ocr_service import get_all_ocr_records

    records = get_all_ocr_records(category="Accounting")
    records_by_file = {
        (record.get("client_folder", "").casefold(), record.get("filename")): record
        for record in records
    }
    files = (
        db.query(DriveFile)
        .filter(
            DriveFile.category == "Accounting",
            DriveFile.is_csv.is_(False),
            DriveFile.is_deleted.is_(False),
            DriveFile.month.is_not(None),
        )
        .all()
    )
    clients = {
        account.client_folder: account
        for account in db.query(ClientAccount).all()
    }
    imported = 0
    for drive_file in files:
        record = records_by_file.get(
            (drive_file.client_folder.casefold(), drive_file.filename)
        )
        if record:
            ingest_ocr_record(db, drive_file, record, clients.get(drive_file.client_folder))
            imported += 1
    db.commit()
    return imported
