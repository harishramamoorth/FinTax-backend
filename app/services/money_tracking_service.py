"""
Money-tracking & reconciliation service for FinTax.
All monetary calculations use integer minor units (cents/fils, never floats).
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from sqlalchemy.orm import Session

from app.models import (
    MoneyAccount,
    MoneyAlert,
    MoneyAuditLog,
    MoneyDocument,
    MoneyMatch,
    MoneyStatement,
    MoneyTransaction,
)

logger = logging.getLogger("fintax.money_tracking")

IBAN_COUNTRY_LENGTHS: dict[str, int] = {
    "AD": 24, "AE": 23, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16,
    "BG": 22, "BH": 22, "BR": 29, "BY": 28, "CH": 21, "CR": 22, "CY": 28,
    "CZ": 24, "DE": 22, "DK": 18, "DO": 28, "EE": 20, "EG": 29, "ES": 24,
    "FI": 18, "FO": 18, "FR": 27, "GB": 22, "GE": 22, "GI": 23, "GL": 18,
    "GR": 27, "GT": 28, "HR": 21, "HU": 28, "IE": 22, "IL": 23, "IQ": 23,
    "IS": 26, "IT": 27, "JO": 30, "KW": 30, "KZ": 20, "LB": 28, "LC": 32,
    "LI": 21, "LT": 20, "LU": 20, "LV": 21, "MC": 27, "MD": 24, "ME": 22,
    "MK": 19, "MR": 27, "MT": 31, "MU": 30, "NL": 18, "NO": 15, "PK": 24,
    "PL": 28, "PS": 29, "PT": 25, "QA": 29, "RO": 24, "RS": 22, "SA": 24,
    "SE": 24, "SI": 19, "SK": 24, "SM": 27, "ST": 25, "SV": 28, "TL": 23,
    "TN": 24, "TR": 26, "UA": 29, "VA": 22, "VG": 24, "XK": 20,
}

_CASH_WITHDRAWAL_KEYWORDS = (
    "bargeldauszahlung",
    "barabhebung",
    "cash withdrawal",
    "atm withdrawal",
    "atm cash",
    "cash wdl",
    "geldautomat",
    "sb-auszahlung",
)

_NOISE_LINE_PATTERNS = (
    re.compile(r"^S\s*Sparkasse", re.I),
    re.compile(r"^Sparkasse\s+Schwarzwald-Baar\b", re.I),
    re.compile(r"^Kontoauszug\s+\d+/\d{4}\b", re.I),
    re.compile(r"^Firmenkonto\s+PLUS\b", re.I),
    re.compile(r"^Datum\s+Erläuterung\s+Betrag\s+EUR\b", re.I),
    re.compile(r"^Seite\s+\d+\s+von\s+\d+$", re.I),
    re.compile(r"^---\s*PAGE\s+\d+(?:\s+OF\s+\d+)?\s*---$", re.I),
    re.compile(r"\b(?:SWIFT-Adresse|Umsatzsteuer-ID|Sparkassen-Finanzgruppe|Anstalt\s+des\s+öffentlichen\s+Rechts)\b", re.I),
)


def to_cents(value: str | int | Decimal | None) -> int:
    """Parse a decimal string/int/Decimal into integer minor units (never floats)."""
    if value is None:
        return 0
    if isinstance(value, int) and not isinstance(value, bool):
        return value * 100
    s = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if not s:
        return 0
    # Strip trailing currency symbols/codes
    s = re.sub(r"[A-Za-z€$£]+$", "", s).strip()
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts[-1]) <= 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    try:
        dec = Decimal(s)
        return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return 0


def from_cents(cents: int) -> str:
    """Format integer minor units as a clean 2-decimal string."""
    dec = Decimal(int(cents)) / Decimal(100)
    return f"{dec:.2f}"


def compute_file_hash(file_bytes: bytes) -> str:
    return hashlib.sha256(file_bytes).hexdigest()


def normalize_iban(raw: str | None) -> str:
    return re.sub(r"\s+", "", (raw or "")).upper()


def validate_iban_mod97(raw: str | None, expected_country: str | None = None) -> tuple[bool, str]:
    """
    Country-aware IBAN validation using ISO 13616 length table + mod-97 check.
    """
    iban = normalize_iban(raw)
    if not iban:
        return False, "IBAN is required."
    if not re.match(r"^[A-Z]{2}\d{2}[A-Z0-9]+$", iban):
        return False, "IBAN must start with a 2-letter country code and 2 check digits."

    country = iban[:2]
    if expected_country and len(expected_country.strip()) == 2:
        exp = expected_country.strip().upper()
        if country != exp:
            return False, f"Selected country is {exp}, but IBAN starts with {country}."

    expected_len = IBAN_COUNTRY_LENGTHS.get(country)
    if expected_len is not None and len(iban) != expected_len:
        return False, f"{country} IBAN must be {expected_len} characters, you entered {len(iban)}."
    if len(iban) < 15 or len(iban) > 34:
        return False, f"IBAN length must be between 15 and 34 characters (you entered {len(iban)})."

    rearranged = iban[4:] + iban[:4]
    numeric_str = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    try:
        if int(numeric_str) % 97 != 1:
            return False, "Invalid IBAN checksum (mod-97 check failed)."
    except ValueError:
        return False, "IBAN contains invalid characters."
    return True, ""


def extract_iban_from_text(text: str) -> str:
    """Extract first valid-looking IBAN from OCR, CSV, MT940, or XML text."""
    if not text:
        return ""
    for m in re.finditer(r"\b([A-Z]{2}\d{2}(?:[ \t]*[A-Z0-9]){11,30})\b", text.upper()):
        candidate = normalize_iban(m.group(1))
        country = candidate[:2]
        exp_len = IBAN_COUNTRY_LENGTHS.get(country)
        if exp_len and len(candidate) > exp_len:
            candidate = candidate[:exp_len]
        ok, _ = validate_iban_mod97(candidate)
        if ok:
            return candidate
    return ""


def _normalize_date(raw: str, fallback_month: str = "") -> str:
    s = (raw or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    m = re.match(r"^(\d{2})[./-](\d{2})[./-](\d{4})$", s)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    m2 = re.match(r"^(\d{2})[./-](\d{2})[./-](\d{2})$", s)
    if m2:
        return f"20{m2.group(3)}-{m2.group(2)}-{m2.group(1)}"
    if re.match(r"^\d{6}$", s):  # YYMMDD (MT940)
        return f"20{s[0:2]}-{s[2:4]}-{s[4:6]}"
    if re.match(r"^\d{4}-\d{2}$", fallback_month):
        return f"{fallback_month}-01"
    return datetime.utcnow().strftime("%Y-%m-%d")


def _is_cash_withdrawal_desc(desc: str) -> bool:
    low = (desc or "").lower()
    return any(kw in low for kw in _CASH_WITHDRAWAL_KEYWORDS)


def _extract_counterparty(desc: str) -> str:
    cleaned = re.sub(r"\s+", " ", (desc or "")).strip()
    if not cleaned:
        return ""
    cleaned = re.split(r"\b(?:DATUM|20\d{2}-\d{2}-\d{2}T|Debitk\.|REF\s+ZAHLBELEG)\b", cleaned, maxsplit=1)[0]
    cleaned = cleaned.split("//")[0].strip(" -/|,")
    return cleaned[:120]


def _extract_transactions_from_csv(file_bytes: bytes, fallback_month: str = "") -> tuple[list[dict[str, Any]], str]:
    decoded = ""
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            decoded = file_bytes.decode(enc)
            break
        except Exception:
            continue
    if not decoded.strip():
        return [], ""

    file_iban = extract_iban_from_text(decoded)
    sample = decoded[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else "\t" if sample.count("\t") > sample.count(",") else ","
    reader = list(csv.reader(io.StringIO(decoded), delimiter=delimiter))
    rows = [[c.strip() for c in r] for r in reader if any(c.strip() for c in r)]
    if len(rows) < 2:
        return [], file_iban

    header = [h.lower() for h in rows[0]]
    date_idx = next((i for i, h in enumerate(header) if any(k in h for k in ("date", "datum", "buchung", "valuta"))), 0)
    desc_idx = next((i for i, h in enumerate(header) if any(k in h for k in ("desc", "erläut", "erlaut", "verwend", "narrat", "detail", "memo", "text", "counterparty", "vendor", "empfänger"))), 1 if len(header) > 1 else 0)
    in_idx = next((i for i, h in enumerate(header) if any(k in h for k in ("amount_in", "money in", "credit", "haben", "cash_in", "inflow", "deposit")) or h == "in"), None)
    out_idx = next((i for i, h in enumerate(header) if any(k in h for k in ("amount_out", "money out", "debit", "soll", "cash_out", "outflow", "withdraw")) or h == "out"), None)
    amt_idx = next((i for i, h in enumerate(header) if any(k in h for k in ("amount", "betrag", "umsatz", "value", "sum"))), None)
    sh_idx = next((i for i, h in enumerate(header) if any(k in h for k in ("soll/haben", "s/h", "d/c"))), None)

    txs: list[dict[str, Any]] = []
    for row in rows[1:]:
        if len(row) <= date_idx:
            continue
        dt = _normalize_date(row[date_idx], fallback_month)
        desc = row[desc_idx] if desc_idx < len(row) else ""
        in_cents = 0
        out_cents = 0
        if in_idx is not None or out_idx is not None:
            if in_idx is not None and in_idx < len(row) and row[in_idx]:
                in_cents = abs(to_cents(row[in_idx]))
            if out_idx is not None and out_idx < len(row) and row[out_idx]:
                out_cents = abs(to_cents(row[out_idx]))
        elif amt_idx is not None and amt_idx < len(row) and row[amt_idx]:
            signed = to_cents(row[amt_idx])
            sh_flag = (row[sh_idx] if sh_idx is not None and sh_idx < len(row) else "").strip().upper()
            if sh_flag in ("S", "D", "SOLL", "DEBIT"):
                out_cents = abs(signed)
            elif sh_flag in ("H", "C", "HABEN", "CREDIT"):
                in_cents = abs(signed)
            elif signed >= 0:
                in_cents = signed
            else:
                out_cents = abs(signed)
        else:
            for cell in row[1:]:
                if re.search(r"\d+[.,]\d{2}", cell):
                    signed = to_cents(cell)
                    if signed >= 0:
                        in_cents = signed
                    else:
                        out_cents = abs(signed)
                    break

        if in_cents == 0 and out_cents == 0:
            continue

        txs.append({
            "date": dt,
            "description": desc[:480] or "Statement transaction",
            "counterparty": _extract_counterparty(desc),
            "amount_in_cents": in_cents,
            "amount_out_cents": out_cents,
            "is_cash_withdrawal": _is_cash_withdrawal_desc(desc),
        })
    return txs, file_iban


def _extract_transactions_from_xlsx(file_bytes: bytes, fallback_month: str = "") -> tuple[list[dict[str, Any]], str]:
    try:
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
        ws = wb.active
        csv_buf = io.StringIO()
        writer = csv.writer(csv_buf)
        for row in ws.iter_rows(values_only=True):
            vals = ["" if v is None else str(v).strip() for v in row]
            if any(vals):
                writer.writerow(vals)
        wb.close()
        return _extract_transactions_from_csv(csv_buf.getvalue().encode("utf-8"), fallback_month)
    except Exception as err:
        logger.warning("XLSX statement parse error: %s", err)
        return [], ""


def _extract_transactions_from_mt940(file_bytes: bytes, fallback_month: str = "") -> tuple[list[dict[str, Any]], str]:
    decoded = file_bytes.decode("utf-8", errors="ignore")
    file_iban = extract_iban_from_text(decoded)
    txs: list[dict[str, Any]] = []
    # Match :61:YYMMDD[MMDD](C|D|RC|RD)<amount>
    lines = decoded.splitlines()
    current: dict[str, Any] | None = None
    for line in lines:
        s = line.strip()
        if s.startswith(":61:"):
            if current:
                txs.append(current)
                current = None
            m = re.match(r"^:61:(\d{6})(?:\d{4})?(R?[CD])([0-9,]+)", s)
            if m:
                dt = _normalize_date(m.group(1), fallback_month)
                dc = m.group(2)
                amt_cents = abs(to_cents(m.group(3)))
                is_debit = dc.endswith("D")
                current = {
                    "date": dt,
                    "description": "",
                    "counterparty": "",
                    "amount_in_cents": 0 if is_debit else amt_cents,
                    "amount_out_cents": amt_cents if is_debit else 0,
                    "is_cash_withdrawal": False,
                }
        elif s.startswith(":86:") and current:
            desc = s[4:].strip()
            current["description"] = desc[:480]
            current["counterparty"] = _extract_counterparty(desc)
            current["is_cash_withdrawal"] = _is_cash_withdrawal_desc(desc)
        elif current and not s.startswith(":") and not s.startswith("-"):
            current["description"] = (current["description"] + " " + s).strip()[:480]
            current["counterparty"] = _extract_counterparty(current["description"])
            current["is_cash_withdrawal"] = _is_cash_withdrawal_desc(current["description"])
    if current:
        txs.append(current)
    return txs, file_iban


def _extract_transactions_from_camt053(file_bytes: bytes, fallback_month: str = "") -> tuple[list[dict[str, Any]], str]:
    try:
        decoded = file_bytes.decode("utf-8", errors="ignore")
        file_iban = extract_iban_from_text(decoded)
        root = ET.fromstring(decoded)
        txs: list[dict[str, Any]] = []
        for ntry in root.iter():
            if not ntry.tag.endswith("Ntry"):
                continue
            amt_cents = 0
            is_debit = False
            dt = _normalize_date("", fallback_month)
            desc_parts: list[str] = []
            for el in ntry.iter():
                tag = el.tag.rsplit("}", 1)[-1]
                txt = (el.text or "").strip()
                if tag == "Amt" and txt:
                    amt_cents = abs(to_cents(txt))
                elif tag == "CdtDbtInd" and txt:
                    is_debit = txt.upper() == "DBIT"
                elif tag in ("Dt", "DtTm") and txt and len(txt) >= 10:
                    dt = _normalize_date(txt[:10], fallback_month)
                elif tag in ("Nm", "Ustrd", "AddtlNtryInf") and txt:
                    desc_parts.append(txt)
            if amt_cents > 0:
                desc = " · ".join(dict.fromkeys(desc_parts))[:480] or "CAMT.053 Entry"
                txs.append({
                    "date": dt,
                    "description": desc,
                    "counterparty": _extract_counterparty(desc),
                    "amount_in_cents": 0 if is_debit else amt_cents,
                    "amount_out_cents": amt_cents if is_debit else 0,
                    "is_cash_withdrawal": _is_cash_withdrawal_desc(desc),
                })
        return txs, file_iban
    except Exception as err:
        logger.warning("CAMT.053 XML parse error: %s", err)
        return [], ""


def _extract_transactions_from_text(text: str, fallback_month: str = "") -> tuple[list[dict[str, Any]], str]:
    file_iban = extract_iban_from_text(text)
    if not text.strip():
        return [], file_iban

    lines = [l.strip() for l in text.splitlines() if l.strip()]
    txs: list[dict[str, Any]] = []
    date_header_re = re.compile(r"^(\d{2}[./-]\d{2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2})\s+(.+)$")
    standalone_amt_re = re.compile(r"^([+-]?\d{1,3}(?:[.,]\d{3})*[.,]\d{2})$")
    trailing_amt_re = re.compile(r"^(.+?)\s+([+-]?\d{1,3}(?:[.,]\d{3})*[.,]\d{2})$")
    end_re = re.compile(r"^(?:Kontostand\s+am|Rechnungsabschluss:|Hinweise\s+zum\s+Kontoauszug)", re.I)

    current: dict[str, Any] | None = None

    def flush():
        nonlocal current
        if not current or current.get("amount_cents") is None:
            current = None
            return
        signed = current["amount_cents"]
        desc = " ".join(current["desc_parts"]).strip() or current["head_desc"]
        txs.append({
            "date": current["date"],
            "description": desc[:480],
            "counterparty": _extract_counterparty(desc),
            "amount_in_cents": signed if signed >= 0 else 0,
            "amount_out_cents": abs(signed) if signed < 0 else 0,
            "is_cash_withdrawal": _is_cash_withdrawal_desc(desc),
        })
        current = None

    for line in lines:
        if any(p.search(line) for p in _NOISE_LINE_PATTERNS):
            flush()
            continue
        if end_re.match(line):
            flush()
            if re.match(r"^(?:Rechnungsabschluss:|Hinweise\s+zum\s+Kontoauszug)", line, re.I):
                break
            continue

        hm = date_header_re.match(line)
        if hm:
            flush()
            dt = _normalize_date(hm.group(1), fallback_month)
            rest = hm.group(2).strip()
            amt_cents: int | None = None
            tm = trailing_amt_re.match(rest)
            if tm and not re.search(r"\d{2}\.\d{2}\.\d{4}", tm.group(2)):
                rest = tm.group(1).strip()
                amt_cents = to_cents(tm.group(2))
            current = {
                "date": dt,
                "head_desc": rest,
                "desc_parts": [rest] if rest else [],
                "amount_cents": amt_cents,
            }
            continue

        if not current:
            continue

        sa = standalone_amt_re.match(line)
        if sa and current["amount_cents"] is None:
            current["amount_cents"] = to_cents(sa.group(1))
            flush()
            continue

        tm = trailing_amt_re.match(line)
        if tm and current["amount_cents"] is None:
            current["desc_parts"].append(tm.group(1).strip())
            current["amount_cents"] = to_cents(tm.group(2))
            flush()
            continue

        current["desc_parts"].append(line)

    flush()
    return txs, file_iban


def extract_transactions_from_file(
    file_bytes: bytes,
    filename: str,
    fallback_month: str = "",
) -> tuple[list[dict[str, Any]], str, str]:
    """
    Extract (transactions, file_iban, source) from CSV, XLSX, MT940, CAMT.053 XML, PDF, or image.
    """
    lower = (filename or "").lower()
    if lower.endswith(".csv"):
        txs, fiban = _extract_transactions_from_csv(file_bytes, fallback_month)
        return txs, fiban, "csv"
    if lower.endswith((".xlsx", ".xlsm")):
        txs, fiban = _extract_transactions_from_xlsx(file_bytes, fallback_month)
        return txs, fiban, "csv"
    if lower.endswith((".mt940", ".sta")):
        txs, fiban = _extract_transactions_from_mt940(file_bytes, fallback_month)
        return txs, fiban, "csv"
    if lower.endswith(".xml"):
        txs, fiban = _extract_transactions_from_camt053(file_bytes, fallback_month)
        return txs, fiban, "csv"

    from app.services.paddle_ocr_service import extract_with_paddle_ocr

    ocr_rec = extract_with_paddle_ocr(
        file_bytes=file_bytes,
        filename=filename,
        category="Accounting",
        enforce_field_warnings=False,
    )
    raw_text = str(ocr_rec.get("raw_text") or "")
    txs, file_iban = _extract_transactions_from_text(raw_text, fallback_month)
    if not file_iban:
        ent_iban = normalize_iban((ocr_rec.get("entities") or {}).get("iban"))
        ok, _ = validate_iban_mod97(ent_iban)
        if ok:
            file_iban = ent_iban
    return txs, file_iban, "ocr"


def find_duplicate_statement(
    db: Session,
    client_id: str,
    file_hash: str,
) -> MoneyStatement | None:
    """Find an already-uploaded statement only when its file content is identical."""
    if not file_hash:
        return None
    return (
        db.query(MoneyStatement)
        .filter(MoneyStatement.client_id == client_id, MoneyStatement.file_hash == file_hash)
        .first()
    )


def _parse_date_obj(date_str: str) -> datetime | None:
    try:
        return datetime.strptime(date_str[:10], "%Y-%m-%d")
    except Exception:
        return None


def _vendor_match_score(a: str, b: str) -> float:
    toks_a = {t for t in re.findall(r"[a-z0-9]{3,}", (a or "").lower()) if t not in {"gmbh", "llc", "ltd", "inc", "e.k", "pos", "card"}}
    toks_b = {t for t in re.findall(r"[a-z0-9]{3,}", (b or "").lower()) if t not in {"gmbh", "llc", "ltd", "inc", "e.k", "pos", "card"}}
    if not toks_a or not toks_b:
        return 0.0
    return len(toks_a & toks_b) / max(len(toks_a), len(toks_b))


def _compute_match_score(tx: MoneyTransaction, doc: MoneyDocument, doc_avail: int, remaining_tx: int) -> int:
    """Score 0-100 for auto-match (>=90) vs suggested (60-89) vs unmatched (<60)."""
    score = 0
    if doc_avail == remaining_tx:
        score += 50
    elif remaining_tx > 0 and abs(doc_avail - remaining_tx) / remaining_tx <= 0.02:
        score += 35
    elif doc_avail < remaining_tx:
        score += 40

    tx_dt = _parse_date_obj(tx.date)
    doc_dt = _parse_date_obj(doc.date)
    if tx_dt and doc_dt:
        diff = abs((tx_dt - doc_dt).days)
        if diff == 0:
            score += 25
        elif diff == 1:
            score += 20
        elif diff <= 3:
            score += 15
        else:
            return 0
    else:
        score += 15

    v_sim = max(
        _vendor_match_score(tx.description, doc.vendor),
        _vendor_match_score(tx.counterparty, doc.vendor),
        _vendor_match_score(tx.description, doc.filename),
    )
    if v_sim >= 0.5:
        score += 25
    elif v_sim >= 0.2:
        score += 15
    elif doc_avail == remaining_tx:
        # Exact amount within +-3 days without vendor overlap -> 65-75 suggested, or 90 if same day exact
        if tx_dt and doc_dt and abs((tx_dt - doc_dt).days) == 0:
            score += 15  # 50+25+15 = 90
        else:
            score += 10
    return min(100, score)


def compute_client_health(
    statements: list[MoneyStatement],
    transactions: list[MoneyTransaction],
    alerts: list[MoneyAlert],
    saved_accounts_count: int = 0,
    month_statements_count: int | None = None,
) -> str:
    """
    5-state health status (never returns Healthy when 0 statements):
      - no_data: 0 statements uploaded
      - waiting: saved accounts exist, 0 statements for selected month
      - critical: balance mismatch, IBAN mismatch, or large unexplained (>20% or >500.00)
      - needs_attention: unexplained > 0 or open yellow alerts
      - healthy: >=1 statement, all balanced, and >=95% documented
    """
    if not statements and saved_accounts_count == 0:
        return "no_data"
    if (month_statements_count is not None and month_statements_count == 0) or not statements:
        return "waiting"

    has_balance_or_iban_issue = any(s.balance_status == "mismatch" or s.iban_mismatch for s in statements)
    open_alerts = [a for a in alerts if not a.resolved]
    has_red_alert = any(
        a.severity == "red" and a.type in ("balance_mismatch", "balance_continuity", "iban_mismatch")
        for a in open_alerts
    )

    total_out = sum(int(t.amount_out_cents) for t in transactions)
    explained = sum(min(int(t.amount_out_cents), int(t.explained_amount_cents)) for t in transactions if t.amount_out_cents > 0)
    unexplained = max(0, total_out - explained)
    documented_pct = (explained / total_out * 100.0) if total_out > 0 else 100.0

    if has_balance_or_iban_issue or has_red_alert:
        return "critical"
    if total_out > 0 and (unexplained > 50000 and documented_pct < 50.0):
        return "critical"
    if unexplained > 0 or documented_pct < 95.0 or len(open_alerts) > 0:
        return "needs_attention"
    return "healthy"


def run_reconciliation_checks(db: Session, client_id: str, month: str | None = None) -> None:
    """
    Run automated matching (confirmed >=90, suggested 60-89), spend tracking,
    cash<->bank link, continuity checks, and alerts for a client.
    """
    stmt_q = db.query(MoneyStatement).filter(MoneyStatement.client_id == client_id)
    if month:
        stmt_q = stmt_q.filter(MoneyStatement.month == month)
    statements = stmt_q.all()

    tx_q = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == client_id)
    if month:
        stmt_ids = [s.id for s in statements]
        if stmt_ids:
            tx_q = tx_q.filter(MoneyTransaction.statement_id.in_(stmt_ids))
        else:
            tx_q = tx_q.filter(MoneyTransaction.id == "__none__")
    transactions = tx_q.order_by(MoneyTransaction.date.asc()).all()
    excluded_statement_ids = {
        stmt.id for stmt in statements if stmt.type == "bank" and stmt.iban_mismatch
    }
    reportable_transactions = [
        tx for tx in transactions if tx.statement_id not in excluded_statement_ids
    ]
    reportable_transaction_ids = {tx.id for tx in reportable_transactions}

    doc_q = db.query(MoneyDocument).filter(MoneyDocument.client_id == client_id)
    if month:
        doc_q = doc_q.filter(MoneyDocument.month == month)
    documents = doc_q.all()

    tx_ids = [t.id for t in transactions]
    if tx_ids:
        db.query(MoneyMatch).filter(
            MoneyMatch.transaction_id.in_(tx_ids),
            MoneyMatch.match_type == "auto",
            MoneyMatch.status.in_(["confirmed", "suggested"]),
        ).delete(synchronize_session=False)
        db.flush()

    existing_matches = db.query(MoneyMatch).filter(
        MoneyMatch.client_id == client_id,
        MoneyMatch.status == "confirmed",
    ).all()
    rejected_pairs = {
        (m.transaction_id, m.document_id)
        for m in db.query(MoneyMatch).filter(
            MoneyMatch.client_id == client_id,
            MoneyMatch.status == "rejected",
        ).all()
    }
    doc_used: dict[str, int] = {}
    tx_manual_explained: dict[str, int] = {}
    excluded_manual_explained: dict[str, int] = {}
    excluded_transaction_ids = {
        tx.id for tx in transactions if tx.statement_id in excluded_statement_ids
    }
    for m in existing_matches:
        if m.transaction_id in excluded_transaction_ids:
            if m.match_type == "manual":
                excluded_manual_explained[m.transaction_id] = (
                    excluded_manual_explained.get(m.transaction_id, 0) + int(m.matched_amount_cents)
                )
            continue
        if m.transaction_id not in reportable_transaction_ids:
            continue
        doc_used[m.document_id] = doc_used.get(m.document_id, 0) + int(m.matched_amount_cents)
        tx_manual_explained[m.transaction_id] = tx_manual_explained.get(m.transaction_id, 0) + int(m.matched_amount_cents)

    for tx in transactions:
        if tx.statement_id not in excluded_statement_ids:
            continue
        tx_amount = int(tx.amount_out_cents)
        if tx.note and tx.status == "matched" and tx.explained_amount_cents >= tx_amount > 0:
            continue
        explained = min(tx_amount, excluded_manual_explained.get(tx.id, 0))
        tx.explained_amount_cents = explained
        if tx_amount > 0:
            tx.status = "matched" if explained >= tx_amount else "partial" if explained > 0 else "unmatched"
        else:
            tx.status = "matched" if tx.amount_in_cents > 0 else "pending"

    for tx in reportable_transactions:
        tx_amount = int(tx.amount_out_cents)
        if tx_amount <= 0:
            tx.status = "matched"
            tx.explained_amount_cents = int(tx.amount_in_cents)
            continue

        if tx.note and tx.status == "matched" and tx.explained_amount_cents >= tx_amount:
            continue

        explained = tx_manual_explained.get(tx.id, 0)
        remaining_tx = max(0, tx_amount - explained)

        scored: list[tuple[int, MoneyDocument, int]] = []
        for doc in documents:
            if (tx.id, doc.id) in rejected_pairs:
                continue
            doc_avail = max(0, int(doc.amount_cents) - doc_used.get(doc.id, 0))
            if doc_avail <= 0:
                continue
            sc = _compute_match_score(tx, doc, doc_avail, remaining_tx)
            if sc >= 60:
                scored.append((sc, doc, doc_avail))

        scored.sort(key=lambda item: item[0], reverse=True)
        for sc, doc, doc_avail in scored:
            if remaining_tx <= 0:
                break
            alloc = min(remaining_tx, doc_avail)
            if alloc <= 0:
                continue
            if sc >= 90:
                db.add(MoneyMatch(
                    transaction_id=tx.id,
                    document_id=doc.id,
                    client_id=client_id,
                    matched_amount_cents=alloc,
                    match_type="auto",
                    status="confirmed",
                    score=sc,
                    matched_by="auto",
                ))
                doc_used[doc.id] = doc_used.get(doc.id, 0) + alloc
                explained += alloc
                remaining_tx -= alloc
            else:
                db.add(MoneyMatch(
                    transaction_id=tx.id,
                    document_id=doc.id,
                    client_id=client_id,
                    matched_amount_cents=alloc,
                    match_type="auto",
                    status="suggested",
                    score=sc,
                    matched_by="auto",
                ))

        tx.explained_amount_cents = explained
        if explained >= tx_amount:
            tx.status = "matched"
        elif explained > 0:
            tx.status = "partial"
        else:
            tx.status = "unmatched"

    # Duplicate transaction detection
    seen_tx_keys: dict[tuple[str, str, int, int], MoneyTransaction] = {}
    for tx in transactions:
        tx.duplicate_flag = False
    for tx in reportable_transactions:
        key = (tx.date, (tx.description or "").lower()[:80], int(tx.amount_in_cents), int(tx.amount_out_cents))
        if key in seen_tx_keys:
            tx.duplicate_flag = True
            seen_tx_keys[key].duplicate_flag = True
        else:
            seen_tx_keys[key] = tx

    db.flush()

    alert_q = db.query(MoneyAlert).filter(
        MoneyAlert.client_id == client_id,
        MoneyAlert.resolved.is_(False),
    )
    if month:
        alert_q = alert_q.filter(MoneyAlert.month == month)
    alert_q.delete(synchronize_session=False)
    db.flush()

    # Balance & IBAN alerts
    for stmt in statements:
        if stmt.balance_status == "mismatch" and stmt.balance_diff_cents != 0:
            db.add(MoneyAlert(
                client_id=client_id,
                month=stmt.month,
                statement_id=stmt.id,
                type="balance_mismatch",
                severity="red",
                message=f"Balance mismatch: {from_cents(abs(stmt.balance_diff_cents))} {stmt.currency} (Closing balance doesn't match)",
            ))
        if stmt.iban_mismatch:
            db.add(MoneyAlert(
                client_id=client_id,
                month=stmt.month,
                statement_id=stmt.id,
                type="iban_mismatch",
                severity="red",
                message=f"IBAN mismatch: typed {stmt.iban}, file shows {stmt.file_iban}",
            ))

    # Statement-to-statement opening/closing continuity check (bank & cash, across months or within same month)
    all_client_stmts = db.query(MoneyStatement).filter(
        MoneyStatement.client_id == client_id,
    ).order_by(
        MoneyStatement.month.asc(),
        MoneyStatement.period_from.asc(),
        MoneyStatement.created_at.asc(),
    ).all()
    by_account: dict[str, list[MoneyStatement]] = {}
    for s in all_client_stmts:
        if s.type == "bank" and s.iban_mismatch:
            continue
        acct_key = s.account_id or (f"bank:{s.iban}" if s.iban else f"cash:{s.cash_method}:{s.custodian}")
        by_account.setdefault(acct_key, []).append(s)
    for acct_key, slist in by_account.items():
        for i in range(len(slist) - 1):
            prev_s, next_s = slist[i], slist[i + 1]
            # App cash-entry rollups have no reported opening balance.
            if prev_s.cash_method == "Client app cash book" or next_s.cash_method == "Client app cash book":
                continue
            diff_cents = int(next_s.opening_balance_cents) - int(prev_s.closing_balance_cents)
            if diff_cents != 0 and (not month or next_s.month == month or prev_s.month == month):
                label = next_s.iban or next_s.bank_name or next_s.cash_method or acct_key
                db.add(MoneyAlert(
                    client_id=client_id,
                    month=next_s.month,
                    statement_id=next_s.id,
                    type="balance_continuity",
                    severity="red",
                    message=(
                        f"Statement continuity mismatch ({label}): "
                        f"{next_s.month} opening ({from_cents(next_s.opening_balance_cents)} {next_s.currency}) "
                        f"!= previous closing ({from_cents(prev_s.closing_balance_cents)} {prev_s.currency}) "
                        f"— Gap: {from_cents(abs(diff_cents))} {next_s.currency}"
                    ),
                ))

    # Missing receipts
    unmatched_txs = [
        t for t in reportable_transactions
        if t.amount_out_cents > 0 and t.status in ("unmatched", "partial")
    ]
    if unmatched_txs:
        total_unexplained = sum(max(0, int(t.amount_out_cents) - int(t.explained_amount_cents)) for t in unmatched_txs)
        currency = statements[0].currency if statements else "EUR"
        db.add(MoneyAlert(
            client_id=client_id,
            month=month or (statements[0].month if statements else ""),
            type="missing_receipts",
            severity="yellow" if all(t.status == "partial" for t in unmatched_txs) else "red",
            message=f"{len(unmatched_txs)} transaction(s) missing receipts ({from_cents(total_unexplained)} {currency} unexplained)",
        ))

    # Cash <-> Bank link
    cash_in_txs = [
        t for t in reportable_transactions
        if t.amount_in_cents > 0 and any(s.id == t.statement_id and s.type == "cash" for s in statements)
    ]
    for tx in reportable_transactions:
        if tx.is_cash_withdrawal and tx.amount_out_cents > 0:
            tx_dt = _parse_date_obj(tx.date)
            matched_cash = any(
                int(cin.amount_in_cents) == int(tx.amount_out_cents)
                and (not tx_dt or not _parse_date_obj(cin.date) or abs((tx_dt - _parse_date_obj(cin.date)).days) <= 3)
                for cin in cash_in_txs
            )
            if not matched_cash:
                stmt_currency = next((s.currency for s in statements if s.id == tx.statement_id), "EUR")
                stmt_month = next((s.month for s in statements if s.id == tx.statement_id), month or "")
                db.add(MoneyAlert(
                    client_id=client_id,
                    month=stmt_month,
                    statement_id=tx.statement_id,
                    transaction_id=tx.id,
                    type="withdrawal_not_in_cash",
                    severity="yellow",
                    message=f"Withdrawal not recorded in cash: {from_cents(tx.amount_out_cents)} {stmt_currency} on {tx.date}",
                ))

    # Round-amount outliers (>= 500.00 ending in 00)
    round_outliers = [
        t for t in reportable_transactions
        if t.amount_out_cents >= 50000 and t.amount_out_cents % 10000 == 0 and t.status != "matched"
    ]
    if round_outliers:
        db.add(MoneyAlert(
            client_id=client_id,
            month=month or (statements[0].month if statements else ""),
            type="round_amount_outlier",
            severity="info",
            message=f"{len(round_outliers)} round-amount outgoing transaction(s) (>= 500.00) without receipt",
        ))

    # Duplicate transactions
    dup_count = sum(1 for t in reportable_transactions if t.duplicate_flag)
    if dup_count > 0:
        db.add(MoneyAlert(
            client_id=client_id,
            month=month or (statements[0].month if statements else ""),
            type="duplicate_transactions",
            severity="yellow",
            message=f"{dup_count} potential duplicate transaction(s) detected",
        ))

    # Orphan documents, near-miss, & foreign-currency mismatch
    stmt_currencies = {
        s.currency for s in statements
        if s.currency and s.id not in excluded_statement_ids
    }
    for doc in documents:
        if stmt_currencies and doc.currency and doc.currency not in stmt_currencies:
            db.add(MoneyAlert(
                client_id=client_id,
                month=month or doc.month,
                type="currency_mismatch",
                severity="yellow",
                message=f"Foreign-currency document: {doc.filename} is in {doc.currency}, statement is in {', '.join(sorted(stmt_currencies))}",
            ))
        if doc.amount_cents > 0 and doc_used.get(doc.id, 0) == 0:
            near_miss = next(
                (
                    tx for tx in reportable_transactions
                    if tx.amount_out_cents > 0 and (tx.amount_out_cents == doc.amount_cents * 10 or doc.amount_cents == tx.amount_out_cents * 10)
                ),
                None,
            )
            msg = (
                f"Near-miss amount for {doc.filename} ({from_cents(doc.amount_cents)} vs {from_cents(near_miss.amount_out_cents)} on {near_miss.date})"
                if near_miss
                else f"Document with no matching transaction: {doc.filename} ({from_cents(doc.amount_cents)})"
            )
            db.add(MoneyAlert(
                client_id=client_id,
                month=month or doc.month,
                type="near_miss" if near_miss else "orphan_document",
                severity="yellow",
                message=msg,
            ))

    # Missing statements for saved accounts
    if month:
        saved_bank_ibans = {
            a.iban for a in db.query(MoneyAccount).filter(
                MoneyAccount.client_id == client_id,
                MoneyAccount.type == "bank",
                MoneyAccount.active.is_(True),
                MoneyAccount.iban != "",
            ).all()
        }
        month_ibans = {
            s.iban for s in statements
            if s.type == "bank" and s.iban and not s.iban_mismatch
        }
        for missing_iban in sorted(saved_bank_ibans - month_ibans):
            db.add(MoneyAlert(
                client_id=client_id,
                month=month,
                type="missing_statement",
                severity="yellow",
                message=f"No {month} statement for IBAN {missing_iban}",
            ))

    db.commit()


def create_statement_from_upload(
    db: Session,
    *,
    client_id: str,
    stmt_type: str,
    month: str,
    currency: str,
    opening_balance: str,
    closing_balance: str,
    file_bytes: bytes,
    filename: str,
    file_url: str = "",
    drive_file_id: str = "",
    country: str = "DE",
    bank_name: str = "",
    bic: str = "",
    iban: str = "",
    account_no: str = "",
    cash_method: str = "",
    custodian: str = "",
    linked_bank_account_id: str = "",
    period_from: str = "",
    period_to: str = "",
    uploaded_by: str = "",
    client_note: str = "",
    manual_transactions: list[dict[str, Any]] | None = None,
    replace_existing: bool = False,
) -> dict[str, Any]:
    """
    Validate bank/cash fields, check duplicates, save MoneyAccount + MoneyStatement +
    MoneyTransactions (extracted or manually edited), and run reconciliation.
    """
    stype = (stmt_type or "bank").strip().lower()
    if stype not in ("bank", "cash"):
        raise ValueError("Statement type must be 'bank' or 'cash'.")

    norm_iban = normalize_iban(iban)
    if stype == "bank":
        if not bank_name.strip():
            raise ValueError("Bank name is required.")
        ok_iban, iban_err = validate_iban_mod97(norm_iban, expected_country=country or None)
        if not ok_iban:
            raise ValueError(iban_err)
    else:
        if not cash_method.strip():
            raise ValueError("Cash method / source is required.")
        if not custodian.strip():
            raise ValueError("Cash box name or custodian is required.")

    file_hash = compute_file_hash(file_bytes) if file_bytes else ""
    dup = find_duplicate_statement(db, client_id, file_hash)
    if dup is not None:
        if not replace_existing:
            raise ValueError(f"DUPLICATE_STATEMENT:{dup.id}:This statement for {norm_iban or custodian} / {month} is already uploaded.")
        db.delete(dup)
        db.flush()

    opening_cents = to_cents(opening_balance)
    closing_cents = to_cents(closing_balance)

    file_iban = ""
    source = "manual"
    if manual_transactions is not None:
        extracted_txs = [
            {
                "date": _normalize_date(str(t.get("date") or ""), month),
                "description": str(t.get("description") or "Manual entry")[:480],
                "counterparty": _extract_counterparty(str(t.get("description") or "")),
                "amount_in_cents": abs(to_cents(t.get("amount_in") or "0")),
                "amount_out_cents": abs(to_cents(t.get("amount_out") or "0")),
                "is_cash_withdrawal": _is_cash_withdrawal_desc(str(t.get("description") or "")),
            }
            for t in manual_transactions
            if abs(to_cents(t.get("amount_in") or "0")) > 0 or abs(to_cents(t.get("amount_out") or "0")) > 0
        ]
        if file_bytes:
            _, file_iban, _ = extract_transactions_from_file(file_bytes, filename, fallback_month=month)
    else:
        extracted_txs, file_iban, source = extract_transactions_from_file(file_bytes, filename, fallback_month=month)

    total_in_cents = sum(int(t["amount_in_cents"]) for t in extracted_txs)
    total_out_cents = sum(int(t["amount_out_cents"]) for t in extracted_txs)

    expected_closing = opening_cents + total_in_cents - total_out_cents
    balance_diff_cents = closing_cents - expected_closing
    if extracted_txs:
        balance_status = "verified" if balance_diff_cents == 0 else "mismatch"
    else:
        balance_status = "pending" if opening_cents != closing_cents else "verified"

    iban_mismatch = bool(stype == "bank" and file_iban and norm_iban and file_iban != norm_iban)
    stmt_status = (
        "Needs attention"
        if (balance_status == "mismatch" or iban_mismatch or bool(client_note.strip()))
        else ("Verified" if balance_status == "verified" else "Received")
    )

    # Upsert MoneyAccount
    acct_q = db.query(MoneyAccount).filter(MoneyAccount.client_id == client_id, MoneyAccount.type == stype)
    if stype == "bank":
        acct = acct_q.filter(MoneyAccount.iban == norm_iban).first()
    else:
        acct = acct_q.filter(MoneyAccount.custodian == custodian.strip()).first()

    if acct is None:
        acct = MoneyAccount(
            client_id=client_id,
            type=stype,
            country=(country or (norm_iban[:2] if len(norm_iban) >= 2 else "DE")).upper(),
            bank_name=bank_name.strip() if stype == "bank" else "",
            bic=bic.strip().upper(),
            iban=norm_iban if stype == "bank" else "",
            account_no=account_no.strip(),
            currency=(currency or "EUR").upper(),
            cash_method=cash_method.strip() if stype == "cash" else "",
            custodian=custodian.strip() if stype == "cash" else "",
            active=True,
        )
        db.add(acct)
        db.flush()

    stmt = MoneyStatement(
        client_id=client_id,
        account_id=acct.id,
        type=stype,
        country=(country or acct.country).upper(),
        bank_name=bank_name.strip() if stype == "bank" else "",
        bic=bic.strip().upper(),
        iban=norm_iban if stype == "bank" else "",
        account_no=account_no.strip(),
        cash_method=cash_method.strip() if stype == "cash" else "",
        custodian=custodian.strip() if stype == "cash" else "",
        linked_bank_account_id=linked_bank_account_id.strip(),
        currency=(currency or "EUR").upper(),
        month=month,
        period_from=period_from or (f"{month}-01" if re.match(r"^\d{4}-\d{2}$", month) else ""),
        period_to=period_to or (f"{month}-28" if re.match(r"^\d{4}-\d{2}$", month) else ""),
        opening_balance_cents=opening_cents,
        closing_balance_cents=closing_cents,
        total_in_cents=total_in_cents,
        total_out_cents=total_out_cents,
        balance_status=balance_status,
        balance_diff_cents=balance_diff_cents,
        iban_mismatch=iban_mismatch,
        file_iban=file_iban,
        file_url=file_url,
        file_hash=file_hash,
        source=source,
        uploaded_by=uploaded_by or client_id,
        client_note=client_note.strip(),
        filename=filename,
        drive_file_id=drive_file_id,
        status=stmt_status,
    )
    db.add(stmt)
    db.flush()

    for t in extracted_txs:
        db.add(MoneyTransaction(
            statement_id=stmt.id,
            client_id=client_id,
            date=t["date"],
            description=t["description"],
            counterparty=t["counterparty"],
            amount_in_cents=t["amount_in_cents"],
            amount_out_cents=t["amount_out_cents"],
            currency=(currency or "EUR").upper(),
            status="matched" if t["amount_in_cents"] > 0 and t["amount_out_cents"] == 0 else "unmatched",
            explained_amount_cents=t["amount_in_cents"] if t["amount_in_cents"] > 0 and t["amount_out_cents"] == 0 else 0,
            is_cash_withdrawal=bool(t.get("is_cash_withdrawal")),
        ))

    db.add(MoneyAuditLog(
        client_id=client_id,
        actor_role="client",
        actor_name=uploaded_by or client_id,
        action="upload_statement",
        target_type="statement",
        target_id=stmt.id,
        note=client_note.strip() or f"Uploaded {stype} statement {filename} ({month})",
        after={
            "opening": from_cents(opening_cents),
            "closing": from_cents(closing_cents),
            "total_in": from_cents(total_in_cents),
            "total_out": from_cents(total_out_cents),
            "balance_status": balance_status,
            "balance_diff": from_cents(balance_diff_cents),
        },
    ))
    db.commit()

    run_reconciliation_checks(db, client_id, month=month)
    db.refresh(stmt)

    has_unmatched = db.query(MoneyTransaction).filter(
        MoneyTransaction.statement_id == stmt.id,
        MoneyTransaction.status.in_(["unmatched", "partial"]),
    ).first() is not None
    if stmt.balance_status == "mismatch" or stmt.iban_mismatch or has_unmatched or bool(stmt.client_note):
        stmt.status = "Needs attention"
        db.commit()

    return serialize_statement(stmt, len(extracted_txs))


def serialize_statement(stmt: MoneyStatement, tx_count: int | None = None) -> dict[str, Any]:
    return {
        "id": stmt.id,
        "client_id": stmt.client_id,
        "account_id": stmt.account_id,
        "type": stmt.type,
        "country": stmt.country,
        "bank_name": stmt.bank_name,
        "bic": stmt.bic,
        "iban": stmt.iban,
        "account_no": stmt.account_no,
        "cash_method": stmt.cash_method,
        "custodian": stmt.custodian,
        "linked_bank_account_id": stmt.linked_bank_account_id,
        "currency": stmt.currency,
        "month": stmt.month,
        "period_from": stmt.period_from,
        "period_to": stmt.period_to,
        "opening_balance": from_cents(stmt.opening_balance_cents),
        "closing_balance": from_cents(stmt.closing_balance_cents),
        "total_in": from_cents(stmt.total_in_cents),
        "total_out": from_cents(stmt.total_out_cents),
        "balance_status": stmt.balance_status,
        "balance_diff": from_cents(stmt.balance_diff_cents),
        "iban_mismatch": stmt.iban_mismatch,
        "file_iban": stmt.file_iban,
        "file_url": stmt.file_url,
        "file_hash": stmt.file_hash,
        "source": stmt.source,
        "client_note": stmt.client_note,
        "filename": stmt.filename,
        "drive_file_id": stmt.drive_file_id,
        "status": stmt.status,
        "transactions_count": tx_count,
        "created_at": stmt.created_at.isoformat() if stmt.created_at else "",
    }
