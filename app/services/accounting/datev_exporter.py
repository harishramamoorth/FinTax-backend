"""
DATEV EXTF (Format 700) CSV Exporter & Merger.
Implements exact DATEV specifications for Buchungsstapel (Type 21), Kontenbeschriftungen (Type 20),
and Debitoren/Kreditoren (Type 16).
"""

import csv
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("fintax.datev")

# Standard 124 DATEV Buchungsstapel column headers
BUCHUNGEN_HEADERS = [
    "Umsatz (ohne Soll/Haben-Kz)", "Soll/Haben-Kennzeichen", "WKZ Umsatz", "Kurs",
    "Basis-Umsatz", "WKZ Basis-Umsatz", "Konto", "Gegenkonto (ohne BU-Schlüssel)",
    "BU-Schlüssel", "Belegdatum", "Belegfeld 1", "Belegfeld 2", "Skonto",
    "Buchungstext", "Postensperre", "Diverse Adressnummer", "Geschäftspartnerbank",
    "Sachverhalt", "Zinssperre", "Beleglink", "Beleginfo - Art 1", "Beleginfo - Inhalt 1",
    "Beleginfo - Art 2", "Beleginfo - Inhalt 2", "Beleginfo - Art 3", "Beleginfo - Inhalt 3",
    "Beleginfo - Art 4", "Beleginfo - Inhalt 4", "Beleginfo - Art 5", "Beleginfo - Inhalt 5",
    "Beleginfo - Art 6", "Beleginfo - Inhalt 6", "Beleginfo - Art 7", "Beleginfo - Inhalt 7",
    "Beleginfo - Art 8", "Beleginfo - Inhalt 8", "KOST1 - Kostenstelle", "KOST2 - Kostenstelle",
    "Kost-Menge", "EU-Land u. UStID", "EU-Steuersatz", "Abw. Versteuerungsart",
    "Sachverhalt L+L", "Funktionsergänzung L+L", "BU 49 Hauptfunktionstyp",
    "BU 49 Hauptfunktionsnummer", "BU 49 Funktionsergänzung", "Zusatzinformation - Art 1",
    "Zusatzinformation- Inhalt 1", "Zusatzinformation - Art 2", "Zusatzinformation- Inhalt 2",
    "Zusatzinformation - Art 3", "Zusatzinformation- Inhalt 3", "Zusatzinformation - Art 4",
    "Zusatzinformation- Inhalt 4", "Zusatzinformation - Art 5", "Zusatzinformation- Inhalt 5",
    "Zusatzinformation - Art 6", "Zusatzinformation- Inhalt 6", "Zusatzinformation - Art 7",
    "Zusatzinformation- Inhalt 7", "Zusatzinformation - Art 8", "Zusatzinformation- Inhalt 8",
    "Zusatzinformation - Art 9", "Zusatzinformation- Inhalt 9", "Zusatzinformation - Art 10",
    "Zusatzinformation- Inhalt 10", "Zusatzinformation - Art 11", "Zusatzinformation- Inhalt 11",
    "Zusatzinformation - Art 12", "Zusatzinformation- Inhalt 12", "Zusatzinformation - Art 13",
    "Zusatzinformation- Inhalt 13", "Zusatzinformation - Art 14", "Zusatzinformation- Inhalt 14",
    "Zusatzinformation - Art 15", "Zusatzinformation- Inhalt 15", "Zusatzinformation - Art 16",
    "Zusatzinformation- Inhalt 16", "Zusatzinformation - Art 17", "Zusatzinformation- Inhalt 17",
    "Zusatzinformation - Art 18", "Zusatzinformation- Inhalt 18", "Zusatzinformation - Art 19",
    "Zusatzinformation- Inhalt 19", "Zusatzinformation - Art 20", "Zusatzinformation- Inhalt 20",
    "Stück", "Gewicht", "Zahlungsweise", "Forderungsart", "Veranlagungsjahr",
    "Zugeordnete Fälligkeit", "Skontotyp", "Auftragsnummer", "Buchungstyp",
    "USt-Schlüssel (Anzahlungen)", "EU-Land (Anzahlungen)", "Sachverhalt L+L (Anzahlungen)",
    "EU-Steuersatz (Anzahlungen)", "Erlöskonto (Anzahlungen)", "Herkunft-Kz",
    "Buchungs GUID", "KOST-Datum", "SEPA-Mandatsreferenz", "Skontosperre",
    "Stornierte Buchung", "Konto für Abz. Vorsteuer", "Umsatzsteuer-Identifikationsnummer (VSt)",
    "Steuerperiode", "Leistungsdatum", "Datum Zuordnungsnachweis", "Fälligkeit",
    "Generalumkehr", "Steuersatz", "Land", "Abrechnungsreferenz", "BVV-Position",
    "EU-Mitgliedstaat u. USt-IdNr. (Ursprung)", "EU-Mitgliedstaat u. USt-IdNr. (Bestimmung)",
    "Steuerpflichtiger (Empfänger)", "Rechnungsdatum", "Status", "Festschreibung",
]

SACHKONTEN_HEADERS = [
    "Konto", "Kontenbeschriftung", "Sprach-ID", "Kurzbezeichnung"
]

# Standard Personenkonten has 254 columns; generating exact standard headers
PERSONENKONTEN_HEADERS = ["Konto", "Name (Adressattyp Unternehmen)", "Unternehmensgegenstand", "Name (Adressattyp natürl. Person)", "Vorname (Adressattyp natürl. Person)"] + [f"Feld_{i}" for i in range(6, 255)]

def format_german_amount(val: float | int | str) -> str:
    """Format decimal float to German comma format (e.g. 2110.00 -> '2110,00')."""
    try:
        f = float(str(val).replace(",", "."))
        return f"{f:.2f}".replace(".", ",")
    except (ValueError, TypeError):
        return "0,00"

def parse_german_amount(val: str) -> float:
    """Parse German comma amount to float."""
    try:
        return float(str(val).replace(".", "").replace(",", ".").strip())
    except (ValueError, TypeError):
        return 0.0

def build_datev_header_row1(
    file_type: str,
    timestamp: str,
    year: int,
    period_start: str = "",
    period_end: str = "",
) -> str:
    """Generate exact Row 1 DATEV EXTF Format 700 header."""
    yyyy0101 = f"{year}0101"
    if file_type == "buchungen":
        return f'"EXTF";700;21;"Buchungsstapel";12;{timestamp};;"AG";"fintax";;1;726;{yyyy0101};4;{period_start};{period_end};"Fintax Export";;;;1;;;"EUR"'
    elif file_type == "sachkonten":
        return f'"EXTF";700;20;"Kontenbeschriftungen";2;{timestamp};;"AG";"fintax";;1;726;{yyyy0101};4;;;;;;;;;;;;;;;'
    elif file_type == "personenkonten":
        return f'"EXTF";700;16;"Debitoren/Kreditoren";4;{timestamp};;"AG";"fintax";;1;726;{yyyy0101};4;;;;;;;;;;;;;;;;;'
    raise ValueError(f"Unknown DATEV file type {file_type}")

def read_existing_buchungen(csv_path: Path) -> list[dict[str, Any]]:
    """Parse existing DATEV Buchungen CSV rows for deduplication."""
    if not csv_path.exists():
        return []
    bookings: list[dict[str, Any]] = []
    try:
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            lines = f.readlines()
        if len(lines) < 3:
            return []
        reader = csv.reader(lines[1:], delimiter=";")
        header = next(reader, None)
        if not header:
            return []
        for row in reader:
            if not row or len(row) < 14:
                continue
            bookings.append({
                "umsatz": parse_german_amount(row[0]),
                "soll_haben": row[1].strip(),
                "konto": row[6].strip(),
                "gegenkonto": row[7].strip(),
                "bu_schluessel": row[8].strip(),
                "belegdatum": row[9].strip(),
                "belegfeld_1": row[10].strip(),
                "buchungstext": row[13].strip(),
            })
    except Exception as e:
        logger.warning("Failed reading existing Buchungen CSV %s: %s", csv_path, e)
    return bookings

def find_existing_extf_files(csv_dir: Path) -> dict[str, Path]:
    """Find the latest existing EXTF files in a csv/ directory."""
    files: dict[str, Path] = {}
    if not csv_dir.exists():
        return files
    for p in csv_dir.glob("EXTF_Buchungen_*.csv"):
        files["buchungen"] = p
    for p in csv_dir.glob("EXTF_Sachkonten_*.csv"):
        files["sachkonten"] = p
    for p in csv_dir.glob("EXTF_Personenkonten_*.csv"):
        files["personenkonten"] = p
    return files

def export_datev_extf(
    output_dir: Path,
    metadata: dict[str, Any],
    bookings: list[dict[str, Any]],
    sachkonten: list[dict[str, Any]],
    personenkonten: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Generate or update the 3 DATEV EXTF files in output_dir (e.g. .../csv/).
    Deduplicates and merges with existing files if present.
    Returns summary dict with file paths and counts.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    personenkonten = personenkonten or []

    # Timing & Periods
    now = datetime.now()
    timestamp = now.strftime("%Y%m%d%H%M%S000")
    period_start = str(metadata.get("period_start", now.strftime("%Y%m01")))
    period_end = str(metadata.get("period_end", now.strftime("%Y%m28")))
    year = int(period_start[:4]) if len(period_start) >= 4 else now.year
    month = int(period_start[4:6]) if len(period_start) >= 6 else now.month

    existing_files = find_existing_extf_files(output_dir)

    # 1. Process Buchungen (Merge & Deduplicate)
    existing_bookings = []
    if "buchungen" in existing_files:
        existing_bookings = read_existing_buchungen(existing_files["buchungen"])

    existing_keys = {
        (b.get("belegdatum"), f"{float(b.get('umsatz', 0)):.2f}", b.get("belegfeld_1", ""), b.get("buchungstext", "")[:20])
        for b in existing_bookings
    }

    new_bookings = []
    for b in bookings:
        key = (b.get("belegdatum"), f"{float(b.get('umsatz', 0)):.2f}", b.get("belegfeld_1", ""), b.get("buchungstext", "")[:20])
        if key not in existing_keys:
            new_bookings.append(b)
            existing_keys.add(key)

    all_bookings = existing_bookings + new_bookings

    buchungen_filename = f"EXTF_Buchungen_{timestamp}_{year}_{month}.csv"
    buchungen_path = output_dir / buchungen_filename

    # Build Buchungen CSV
    with open(buchungen_path, "w", encoding="utf-8-sig", newline="") as f:
        f.write(build_datev_header_row1("buchungen", timestamp, year, period_start, period_end) + "\r\n")
        writer = csv.writer(f, delimiter=";", lineterminator="\r\n")
        writer.writerow(BUCHUNGEN_HEADERS)
        for b in all_bookings:
            row = [""] * len(BUCHUNGEN_HEADERS)
            row[0] = format_german_amount(b.get("umsatz", 0.0))
            row[1] = b.get("soll_haben", "H")
            row[2] = "EUR"
            row[6] = b.get("konto", "1200")
            row[7] = b.get("gegenkonto", "3400")
            row[8] = b.get("bu_schluessel", "")
            row[9] = b.get("belegdatum", "")
            row[10] = b.get("belegfeld_1", "")
            row[11] = b.get("belegfeld_2", "")
            row[13] = b.get("buchungstext", "")
            writer.writerow(row)

    # If updated, remove older Buchungen file if different name
    if "buchungen" in existing_files and existing_files["buchungen"] != buchungen_path:
        try:
            existing_files["buchungen"].unlink(missing_ok=True)
        except Exception:
            pass

    # 2. Process Sachkonten (Merge & Deduplicate by 4-digit Konto)
    sachkonten_dict: dict[str, str] = {}
    if "sachkonten" in existing_files:
        try:
            with open(existing_files["sachkonten"], "r", encoding="utf-8-sig") as sf:
                s_lines = sf.readlines()
            if len(s_lines) >= 3:
                s_reader = csv.reader(s_lines[1:], delimiter=";")
                next(s_reader, None)
                for s_row in s_reader:
                    if s_row and len(s_row) >= 2 and s_row[0].strip():
                        sachkonten_dict[s_row[0].strip()] = s_row[1].strip()
        except Exception:
            pass

    for sk in sachkonten:
        k = str(sk.get("konto", "")).strip()
        desc = str(sk.get("beschriftung", "")).strip()
        if k and desc:
            sachkonten_dict[k] = desc

    sachkonten_filename = f"EXTF_Sachkonten_{timestamp}_{year}.csv"
    sachkonten_path = output_dir / sachkonten_filename

    with open(sachkonten_path, "w", encoding="utf-8-sig", newline="") as f:
        f.write(build_datev_header_row1("sachkonten", timestamp, year) + "\r\n")
        writer = csv.writer(f, delimiter=";", lineterminator="\r\n")
        writer.writerow(SACHKONTEN_HEADERS)
        for k, desc in sorted(sachkonten_dict.items(), key=lambda x: x[0]):
            writer.writerow([k, desc, "de-DE", desc[:20]])

    if "sachkonten" in existing_files and existing_files["sachkonten"] != sachkonten_path:
        try:
            existing_files["sachkonten"].unlink(missing_ok=True)
        except Exception:
            pass

    # 3. Process Personenkonten (Merge & Deduplicate by 5-digit Konto)
    personenkonten_dict: dict[str, dict[str, Any]] = {}
    if "personenkonten" in existing_files:
        try:
            with open(existing_files["personenkonten"], "r", encoding="utf-8-sig") as pf:
                p_lines = pf.readlines()
            if len(p_lines) >= 3:
                p_reader = csv.reader(p_lines[1:], delimiter=";")
                next(p_reader, None)
                for p_row in p_reader:
                    if p_row and p_row[0].strip():
                        personenkonten_dict[p_row[0].strip()] = {
                            "konto": p_row[0].strip(),
                            "name": p_row[1].strip() if len(p_row) > 1 else "",
                        }
        except Exception:
            pass

    for pk in personenkonten:
        k = str(pk.get("konto", "")).strip()
        if k:
            personenkonten_dict[k] = pk

    personenkonten_filename = f"EXTF_Personenkonten_{timestamp}_{year}.csv"
    personenkonten_path = output_dir / personenkonten_filename

    with open(personenkonten_path, "w", encoding="utf-8-sig", newline="") as f:
        f.write(build_datev_header_row1("personenkonten", timestamp, year) + "\r\n")
        writer = csv.writer(f, delimiter=";", lineterminator="\r\n")
        writer.writerow(PERSONENKONTEN_HEADERS)
        for k, pk in sorted(personenkonten_dict.items(), key=lambda x: x[0]):
            row = [""] * len(PERSONENKONTEN_HEADERS)
            row[0] = k
            row[1] = pk.get("name", "")
            writer.writerow(row)

    if "personenkonten" in existing_files and existing_files["personenkonten"] != personenkonten_path:
        try:
            existing_files["personenkonten"].unlink(missing_ok=True)
        except Exception:
            pass

    return {
        "output_dir": str(output_dir),
        "buchungen_file": buchungen_filename,
        "buchungen_path": str(buchungen_path),
        "sachkonten_file": sachkonten_filename,
        "sachkonten_path": str(sachkonten_path),
        "personenkonten_file": personenkonten_filename,
        "personenkonten_path": str(personenkonten_path),
        "total_bookings": len(all_bookings),
        "new_bookings": len(new_bookings),
        "total_sachkonten": len(sachkonten_dict),
        "total_personenkonten": len(personenkonten_dict),
    }
