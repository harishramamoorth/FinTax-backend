"""
SKR 03 Validation and Sanitization Module for DATEV EXTF Exports.
"""

from typing import Any
from pydantic import BaseModel, Field, field_validator

CONTROL_ACCOUNTS = {"1400", "1600", "1571", "1576", "1771", "1776"}
AUTOMATIC_ACCOUNTS = {"8300", "8400", "3300", "3400", "3123"}
EXEMPT_ACCOUNTS = {"1360", "1361", "1800", "1890", "4360", "4970", "4120", "4130", "4190"}
TAXABLE_EXPENSE_ACCOUNTS = {"3000", "4210", "4240", "4250", "4530", "4570", "4600", "4650", "4710", "4806", "4855", "4920", "4930", "4955", "4980"}

STANDARD_SACHKONTEN = {
    "1000": "Kasse",
    "1200": "Bank",
    "1360": "Geldtransit",
    "1361": "Geldtransit Online/PAYONE",
    "1800": "Privatentnahmen allgemein",
    "1890": "Privateinlagen",
    "3000": "Roh-, Hilfs- und Betriebsstoffe",
    "3123": "Sonstige Leistungen EU 19 % § 13b",
    "3300": "Wareneingang 7 % Vorsteuer",
    "3400": "Wareneingang 19 % Vorsteuer",
    "3800": "Bezugsnebenkosten",
    "4120": "Gehaelter",
    "4130": "Gesetzliche Sozialaufwendungen",
    "4190": "Aushilfsloehne",
    "4210": "Miete (unbewegliche Wirtschaftsgüter)",
    "4240": "Gas, Strom, Wasser",
    "4250": "Reinigung",
    "4320": "Gewerbesteuer",
    "4360": "Versicherungen",
    "4530": "Laufende Kfz-Betriebskosten",
    "4570": "Mietleasing Kfz",
    "4600": "Werbekosten",
    "4650": "Bewirtungskosten abzugsfaehig",
    "4654": "Bewirtungskosten nicht abzugsfaehig",
    "4710": "Verpackungsmaterial",
    "4806": "Wartung Hard- und Software",
    "4855": "Sofortabschreibung GWG",
    "4910": "Porto",
    "4920": "Telefon",
    "4930": "Buerobedarf",
    "4955": "Buchfuehrungskosten",
    "4970": "Nebenkosten des Geldverkehrs",
    "4980": "Sonstiger Betriebsbedarf",
    "8125": "Steuerfreie innergem. Lieferungen",
    "8300": "Erloese 7 % USt",
    "8336": "Erloese EU-Dienstleistungen § 13b",
    "8400": "Erloese 19 % USt",
}

class BookingItem(BaseModel):
    umsatz: float = Field(..., gt=0, description="Gross amount with 2 decimal places")
    soll_haben: str = Field(..., pattern="^[SH]$")
    konto: str = Field(..., pattern="^[0-9]{4}$")
    gegenkonto: str = Field(..., pattern="^[0-9]{4,5}$")
    bu_schluessel: str = Field("", description="DATEV BU-Schlüssel (empty, 8, or 9)")
    belegdatum: str = Field(..., pattern="^[0-9]{4}$", description="DDMM format")
    belegfeld_1: str = Field("", max_length=36)
    belegfeld_2: str = Field("", max_length=12)
    buchungstext: str = Field("", max_length=60)
    source_page: int | None = Field(None, ge=1)

    @field_validator("umsatz")
    @classmethod
    def round_umsatz(cls, v: float) -> float:
        return round(abs(v), 2)

class SachkontoItem(BaseModel):
    konto: str = Field(..., pattern="^[0-9]{4}$")
    beschriftung: str = Field(..., min_length=1, max_length=40)

class PersonenkontoItem(BaseModel):
    konto: str = Field(..., pattern="^[1-9][0-9]{4}$")
    name: str = Field(..., min_length=1, max_length=50)
    adressattyp: str = Field("Unternehmen", pattern="^(Unternehmen|Person)$")
    ort: str = Field("", max_length=30)
    iban: str = Field("", max_length=34)

class AccountingMetadata(BaseModel):
    client_name: str = Field("Mandant")
    legal_form: str = Field("einzelunternehmen", pattern="^(einzelunternehmen|ug_gmbh)$")
    period_start: str = Field(..., pattern="^[0-9]{8}$")
    period_end: str = Field(..., pattern="^[0-9]{8}$")
    currency: str = Field("EUR", pattern="^[A-Z]{3}$")

class ExtractionResult(BaseModel):
    metadata: AccountingMetadata
    bookings: list[BookingItem] = Field(default_factory=list)
    sachkonten: list[SachkontoItem] = Field(default_factory=list)
    personenkonten: list[PersonenkontoItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

def validate_and_sanitize_bookings(
    data: dict[str, Any],
    legal_form: str = "einzelunternehmen",
    target_period: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """
    Sanitize and enforce strict SKR 03 & DATEV rules on LLM output.
    Returns (cleaned_dict, list_of_warnings).
    """
    warnings: list[str] = list(data.get("warnings", []))
    raw_bookings = data.get("bookings", [])
    sanitized_bookings: list[dict[str, Any]] = []
    used_accounts: set[str] = set()

    for idx, b in enumerate(raw_bookings, start=1):
        try:
            umsatz = round(abs(float(b.get("umsatz", 0.0))), 2)
            if umsatz <= 0:
                warnings.append(f"Row {idx}: Skipped zero/negative amount {b.get('umsatz')}.")
                continue

            sh = str(b.get("soll_haben", "H")).upper().strip()
            if sh not in ("S", "H"):
                sh = "H"

            konto = str(b.get("konto", "1200")).strip()
            gegenkonto = str(b.get("gegenkonto", "3400")).strip()

            # Rule 1: Block Control accounts
            if konto in CONTROL_ACCOUNTS or gegenkonto in CONTROL_ACCOUNTS:
                warnings.append(f"Row {idx}: Direct posting to control account {konto}/{gegenkonto} blocked. Replaced with 3400.")
                if konto in CONTROL_ACCOUNTS: konto = "1200"
                if gegenkonto in CONTROL_ACCOUNTS: gegenkonto = "3400"

            # Rule 2: UG / GmbH cannot have private withdrawals / deposits (1800..1899)
            if legal_form == "ug_gmbh":
                if (1800 <= int(konto or 0) <= 1899) or (1800 <= int(gegenkonto or 0) <= 1899):
                    warnings.append(f"Row {idx}: Private account ({konto}/{gegenkonto}) used in UG/GmbH! Replaced with 1360 (Geldtransit).")
                    if 1800 <= int(konto or 0) <= 1899: konto = "1360"
                    if 1800 <= int(gegenkonto or 0) <= 1899: gegenkonto = "1360"

            # Rule 3: BU-Schlüssel validation
            bu = str(b.get("bu_schluessel", "")).strip()
            if gegenkonto in AUTOMATIC_ACCOUNTS or konto in AUTOMATIC_ACCOUNTS:
                bu = ""  # Never set BU on AM/AV accounts
            elif gegenkonto in EXEMPT_ACCOUNTS or konto in EXEMPT_ACCOUNTS:
                bu = ""  # VAT-exempt / financial accounts
            elif gegenkonto in TAXABLE_EXPENSE_ACCOUNTS:
                if bu not in ("8", "9", ""):
                    bu = "9"  # Default to standard 19% if invalid
            else:
                if bu not in ("8", "9"):
                    bu = ""

            # Rule 4: Belegdatum DDMM
            raw_date = str(b.get("belegdatum", "")).replace(".", "").replace("-", "").strip()
            if len(raw_date) >= 4:
                belegdatum = raw_date[:4]
            else:
                belegdatum = "0101"

            # Period check
            if target_period and len(target_period) == 6:
                target_month = target_period[4:6]
                doc_month = belegdatum[2:4]
                if doc_month != target_month:
                    warnings.append(f"Row {idx}: Booking date {belegdatum} is in month {doc_month}, outside target month {target_month}.")

            sanitized = {
                "umsatz": umsatz,
                "soll_haben": sh,
                "konto": konto,
                "gegenkonto": gegenkonto,
                "bu_schluessel": bu,
                "belegdatum": belegdatum,
                "belegfeld_1": str(b.get("belegfeld_1", ""))[:36].strip(),
                "belegfeld_2": str(b.get("belegfeld_2", ""))[:12].strip(),
                "buchungstext": str(b.get("buchungstext", ""))[:60].strip(),
                "source_page": b.get("source_page"),
            }
            sanitized_bookings.append(sanitized)
            used_accounts.add(konto)
            if len(gegenkonto) == 4:
                used_accounts.add(gegenkonto)

        except Exception as err:
            warnings.append(f"Row {idx}: Failed validation ({err}). Skipped.")

    # Update or populate Sachkonten
    sachkonten_dict: dict[str, str] = {}
    for sk in data.get("sachkonten", []):
        k = str(sk.get("konto", "")).strip()
        b = str(sk.get("beschriftung", "")).strip()
        if k and b:
            sachkonten_dict[k] = b

    for acc in used_accounts:
        if acc not in sachkonten_dict:
            sachkonten_dict[acc] = STANDARD_SACHKONTEN.get(acc, f"Sachkonto {acc}")

    final_sachkonten = [
        {"konto": k, "beschriftung": v}
        for k, v in sorted(sachkonten_dict.items(), key=lambda x: x[0])
        if len(k) == 4
    ]

    cleaned = {
        "metadata": data.get("metadata", {}),
        "bookings": sanitized_bookings,
        "sachkonten": final_sachkonten,
        "personenkonten": data.get("personenkonten", []),
        "warnings": warnings,
    }
    return cleaned, warnings
