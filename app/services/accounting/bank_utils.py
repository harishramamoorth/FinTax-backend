"""
bank_utils.py – Deterministic helpers for German bank statements.

Responsibilities
----------------
* extract_bank_statement_meta(ocr_payload)  → period_year, period_month, period_start, period_end
  Reads the statement period directly from OCR text; never falls back to the upload date.
* parse_statement_period(text)              → (year, month) or raises ValueError
"""
from __future__ import annotations

import calendar
import re
from datetime import date
from typing import Any


# ---------------------------------------------------------------------------
# Period detection
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(
    r"(\d{2})\.(\d{2})\.(\d{4})"        # dd.mm.yyyy
    r"|(\d{4})-(\d{2})-(\d{2})"          # yyyy-mm-dd
    r"|(\d{2})\.(\d{2})\.(\d{2})\b"      # dd.mm.yy
)

_PERIOD_LABEL_RE = re.compile(
    r"(?:kontoauszug|auszug|zeitraum|period|datum\s+von|von)\D{0,30}?"
    r"(\d{2})[./](\d{2})[./](\d{2,4})"
    r"(?:\D{0,20}(\d{2})[./](\d{2})[./](\d{2,4}))?",
    re.IGNORECASE,
)

_HEADER_MONTH_RE = re.compile(
    r"(?:januar|februar|märz|april|mai|juni|juli|august|september|oktober|november|dezember)\s+(\d{4})",
    re.IGNORECASE,
)

_MONTH_DE = {
    "januar": 1, "februar": 2, "märz": 3, "april": 4,
    "mai": 5, "juni": 6, "juli": 7, "august": 8,
    "september": 9, "oktober": 10, "november": 11, "dezember": 12,
}


def _parse_two_digit_year(yy: str) -> int:
    y = int(yy)
    return 2000 + y if y <= 50 else 1900 + y


def parse_statement_period(text: str) -> tuple[int, int]:
    """
    Extract (year, month) from raw OCR text of a German bank statement.
    Tries in order:
      1. "Zeitraum / Datum von … bis …" label
      2. German month name + year in page header
      3. Earliest date found on the page
    Raises ValueError if no date can be detected.
    """
    # 1. Period label (most reliable)
    for m in _PERIOD_LABEL_RE.finditer(text):
        day, month, year = m.group(1), m.group(2), m.group(3)
        y = int(year) if len(year) == 4 else _parse_two_digit_year(year)
        mo = int(month)
        if 1 <= mo <= 12 and 2000 <= y <= 2100:
            return y, mo

    # 2. German month header ("November 2026")
    for m in _HEADER_MONTH_RE.finditer(text):
        mo_name = m.group(0).split()[0].lower()
        mo = _MONTH_DE.get(mo_name)
        y = int(m.group(1))
        if mo and 2000 <= y <= 2100:
            return y, mo

    # 3. Collect all dates, pick the earliest
    dates: list[date] = []
    for m in _DATE_RE.finditer(text):
        try:
            if m.group(1):  # dd.mm.yyyy
                d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            elif m.group(4):  # yyyy-mm-dd
                d = date(int(m.group(4)), int(m.group(5)), int(m.group(6)))
            else:  # dd.mm.yy
                y = _parse_two_digit_year(m.group(9))
                d = date(y, int(m.group(8)), int(m.group(7)))
            if 2000 <= d.year <= 2100:
                dates.append(d)
        except ValueError:
            continue
    if dates:
        earliest = min(dates)
        return earliest.year, earliest.month

    raise ValueError("Could not detect statement period from OCR text")


def extract_bank_statement_meta(ocr_payload: dict[str, Any]) -> dict[str, Any]:
    """
    Extract period metadata from an OCR payload dict.

    Returns a dict with:
      period_year   : int
      period_month  : int   (1-12)
      period_start  : str   "YYYYMMDD"
      period_end    : str   "YYYYMMDD"

    Never uses the upload date – always reads from statement text.
    Raises ValueError with a human-readable message when detection fails.
    """
    raw_text = ""
    pages = ocr_payload.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, dict):
                raw_text += str(page.get("text") or "") + "\n"
            elif isinstance(page, str):
                raw_text += page + "\n"
    if not raw_text.strip():
        raw_text = str(ocr_payload.get("raw_text") or "")

    if not raw_text.strip():
        raise ValueError(
            "OCR payload contains no readable text – cannot determine statement period."
        )

    year, month = parse_statement_period(raw_text)
    last_day = calendar.monthrange(year, month)[1]
    return {
        "period_year": year,
        "period_month": month,
        "period_start": f"{year}{month:02d}01",
        "period_end": f"{year}{month:02d}{last_day:02d}",
    }
