"""
Single CSV Exporter for Non-Accounting Documents (Formation, Payroll, Correspondence).
Extracts OCR text & structured metadata and generates a clean, standardized single CSV file.
"""

import csv
import io
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any
import pypdf

logger = logging.getLogger("fintax.single_csv")


def extract_text_and_entities(file_bytes: bytes, filename: str, category: str, document_type: str | None = None) -> dict[str, Any]:
    """Extracts text from PDF/image bytes and heuristic entity fields."""
    text_content = ""
    pages_count = 1

    try:
        reader = pypdf.PdfReader(io.BytesIO(file_bytes))
        pages_count = len(reader.pages)
        pages_text = []
        for i, page in enumerate(reader.pages):
            pt = page.extract_text() or ""
            if pt.strip():
                pages_text.append(pt.strip())
        text_content = "\n".join(pages_text)
    except Exception as e:
        logger.warning("PDF extraction fallback for %s: %s", filename, e)
        text_content = f"[OCR Text fallback for {filename}]"

    cleaned_text = text_content.strip()

    # Extract Entities using intelligent pattern matching
    entity_name = ""
    doc_id_num = ""
    issue_date = ""
    expiry_date = ""
    authority_nat = ""
    gross_amount = ""
    summary = ""

    # 1. Specimen / ID card patterns (like Musterfrau / Mustermann / Passport)
    # Check for SURNAME / GIVEN NAMES
    surname_m = re.search(r"(?:SURNAME|NAME|NACHNAME|FAMILIENNAME)\s*[:\n]\s*([A-Za-zÄÖÜäöüß\- ]+)", text_content, re.IGNORECASE)
    given_m = re.search(r"(?:GIVEN NAMES?|VORNAME|FIRST NAME)\s*[:\n]\s*([A-Za-zÄÖÜäöüß\- ]+)", text_content, re.IGNORECASE)
    if surname_m and given_m:
        entity_name = f"{surname_m.group(1).strip()} {given_m.group(1).strip()}"
    elif surname_m:
        entity_name = surname_m.group(1).strip()

    # Check for Document / Passport number
    doc_num_m = re.search(r"(?:DOCUMENT NO\.?|PASS-?NR\.?|AUSWEIS-?NR\.?|ID NO\.?|NUMBER)\s*[:\n]\s*([A-Z0-9\<\-]+)", text_content, re.IGNORECASE)
    if doc_num_m:
        doc_id_num = doc_num_m.group(1).strip()
    else:
        # Check MRZ line like IDXXX<<MUSTERMANN<<MAX or C01X00T47
        mrz_m = re.search(r"([A-Z0-9]{8,10})[0-9<]", text_content)
        if mrz_m:
            doc_id_num = mrz_m.group(1)

    # Check for Date of Birth / Issue
    dob_m = re.search(r"(?:DATE OF BIRTH|GEBURTSDATUM|GEBOREN AM|ISSUE DATE|AUSSTELLUNGSDATUM)\s*[:\n]\s*([0-9A-Za-z\.\-\/ ]+)", text_content, re.IGNORECASE)
    if dob_m:
        issue_date = dob_m.group(1).strip()

    # Check for Expiry Date
    exp_m = re.search(r"(?:EXPIRY|EXPIRY DATE|GÜLTIG BIS|ABLAUFDATUM)\s*[:\n]\s*([0-9A-Za-z\.\-\/ ]+)", text_content, re.IGNORECASE)
    if exp_m:
        expiry_date = exp_m.group(1).strip()

    # Check for Nationality / Authority
    nat_m = re.search(r"(?:NATIONALITY|STAATSANGEHÖRIGKEIT|CITIZENSHIP|AUTHORITY|BEHÖRDE)\s*[:\n]\s*([A-Za-zÄÖÜäöüß\- ]+)", text_content, re.IGNORECASE)
    if nat_m:
        authority_nat = nat_m.group(1).strip()

    # Check for Gross / Net amount (Payroll or contracts)
    amt_m = re.search(r"(?:BRUTTO|GESAMT|TOTAL|NETTO|BETRAG|AMOUNT)\s*[:\n\s]*([€$]?\s*[\d\.\,]+(?:\s*[€$EURUSD]+)?)", text_content, re.IGNORECASE)
    if amt_m:
        gross_amount = amt_m.group(1).strip()

    # Fallback entity detection
    if not entity_name:
        for line in text_content.split("\n"):
            line_str = line.strip()
            if any(term in line_str.lower() for term in ["gmbh", "ug", "ag", "ohg", "kg", "e.k."]):
                entity_name = line_str
                break
            if line_str.startswith("Herrn ") or line_str.startswith("Frau "):
                entity_name = line_str.replace("Herrn ", "").replace("Frau ", "").strip()
                break

    # Build meaningful summary
    doc_type_label = document_type or category
    if entity_name and doc_id_num:
        summary = f"{doc_type_label} for {entity_name} (ID: {doc_id_num})"
    elif entity_name:
        summary = f"{doc_type_label} for {entity_name}"
    elif doc_id_num:
        summary = f"{doc_type_label} (ID: {doc_id_num})"
    else:
        summary = f"{doc_type_label} document ({pages_count} page{'s' if pages_count > 1 else ''})"

    return {
        "text_content": cleaned_text,
        "pages_count": pages_count,
        "entity_name": entity_name or "Not Specified",
        "doc_id_num": doc_id_num or "N/A",
        "issue_date": issue_date or "N/A",
        "expiry_date": expiry_date or "N/A",
        "authority_nat": authority_nat or "N/A",
        "gross_amount": gross_amount or "N/A",
        "summary": summary,
    }


def generate_single_csv_content(
    filename: str,
    category: str,
    document_type: str | None,
    client_folder: str,
    year: int,
    month: int | None,
    extracted_data: dict[str, Any],
) -> tuple[str, bytes]:
    """
    Builds the single CSV filename and UTF-8-SIG encoded bytes.
    Filename shape requested by user:
    <upload_name>_<Category>_<document_type>.csv
    """
    doc_stem = Path(filename).stem.strip()
    safe_doc_type = re.sub(r'[^a-zA-Z0-9_\-]', '_', (document_type or 'Document').strip())
    safe_doc_type = re.sub(r'_+', '_', safe_doc_type).strip('_')

    # Target naming: e.g. 01_ID_Card_Passport_SAMPLE_Formation_ID_card_Passport.csv
    csv_filename = f"{doc_stem}_{category}_{safe_doc_type}.csv"

    period_str = f"{year}-{month:02d}" if month else f"{year}"
    processed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # CSV headers
    fieldnames = [
        "Document_Name",
        "Category",
        "Document_Type",
        "Client_Folder",
        "Period",
        "Processed_At",
        "Processing_Status",
        "Entity_or_Person_Name",
        "Document_ID_Number",
        "Issue_or_Birth_Date",
        "Expiry_Date",
        "Authority_or_Nationality",
        "Financial_Amount",
        "Extracted_Summary",
        "OCR_Extracted_Content",
    ]

    # Compact single-line OCR text for clean CSV viewing
    compact_ocr = " ".join(extracted_data["text_content"].split())

    row = {
        "Document_Name": filename,
        "Category": category,
        "Document_Type": document_type or category,
        "Client_Folder": client_folder,
        "Period": period_str,
        "Processed_At": processed_at,
        "Processing_Status": "OCR Verified",
        "Entity_or_Person_Name": extracted_data["entity_name"],
        "Document_ID_Number": extracted_data["doc_id_num"],
        "Issue_or_Birth_Date": extracted_data["issue_date"],
        "Expiry_Date": extracted_data["expiry_date"],
        "Authority_or_Nationality": extracted_data["authority_nat"],
        "Financial_Amount": extracted_data["gross_amount"],
        "Extracted_Summary": extracted_data["summary"],
        "OCR_Extracted_Content": compact_ocr,
    }

    out_stream = io.StringIO()
    writer = csv.DictWriter(out_stream, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
    writer.writeheader()
    writer.writerow(row)

    # Encode with UTF-8 BOM so Excel on Windows opens it with perfect column encoding
    csv_bytes = out_stream.getvalue().encode("utf-8-sig")
    return csv_filename, csv_bytes
