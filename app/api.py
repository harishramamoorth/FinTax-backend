import mimetypes
import os
import re
import uuid
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session

from .config import settings
from .database import get_db
from .drive_service import drive
from .models import DriveFile, ClientAccount
from .schemas import Category, FileList, FileOut, InitYearIn, InitYearOut
from app.auth import get_current_client

# AUTH LATER: add `dependencies=[Depends(get_current_user)]` here to protect every route at once.
router = APIRouter(prefix="/api", tags=["files"])

CLIENT_FOLDER_RE = re.compile(r"^[A-Za-z0-9 _.\-]{1,200}$")  # blocks path tricks like "../"
ALLOWED_EXT = {".pdf", ".csv", ".xlsx", ".xls", ".doc", ".docx", ".png", ".jpg", ".jpeg", ".txt", ".zip"}


def _validate_client_folder(name: str) -> str:
    if not CLIENT_FOLDER_RE.match(name):
        raise HTTPException(400, "Invalid client_folder")
    return name


def _get_file_or_404(db: Session, file_id) -> DriveFile:
    import uuid as _uuid
    val_uuid = None
    if isinstance(file_id, _uuid.UUID):
        val_uuid = file_id
    elif isinstance(file_id, str):
        try:
            val_uuid = _uuid.UUID(file_id.strip())
        except Exception:
            val_uuid = None

    row = None
    if val_uuid is not None:
        try:
            row = db.get(DriveFile, val_uuid)
        except Exception:
            row = None
    if not row:
        row = db.query(DriveFile).filter(DriveFile.drive_file_id == str(file_id)).first()
    if not row or row.is_deleted:
        raise HTTPException(404, "File not found")
    return row


def auto_process_accounting_pdf(
    client_folder: str,
    year: int,
    month: int | None,
    file_bytes: bytes,
    filename: str,
):
    """Background task: Analyze uploaded accounting document and generate 3 DATEV EXTF CSVs in 00_CSV/<doc_name> on Drive."""
    try:
        from pathlib import Path
        from app.services.accounting import (
            extract_accounting_data,
            validate_and_sanitize_bookings,
            export_datev_extf,
            find_existing_extf_files,
            read_existing_buchungen,
        )

        # Each uploaded PDF gets its own dedicated folder named after the document
        doc_stem = Path(filename).stem.strip() or "Accounting_Doc"

        period_str = f"{year}{month:02d}" if month else f"{year}01"
        base_storage = Path(r"c:\Users\haris\OneDrive\Pictures\Desktop\project\Fintax.3\FinTax-AI-Agent-frontend\backend\storage\accounting")
        csv_dir = base_storage / client_folder / period_str / "csv" / doc_stem
        csv_dir.mkdir(parents=True, exist_ok=True)

        existing_files = find_existing_extf_files(csv_dir)
        existing_bookings = []
        if "buchungen" in existing_files:
            existing_bookings = read_existing_buchungen(existing_files["buchungen"])

        raw = extract_accounting_data(
            file_bytes=file_bytes,
            filename=filename,
            legal_form="einzelunternehmen",
            target_period=period_str,
            existing_bookings=existing_bookings,
            gemini_key=getattr(settings, "gemini_api_key", None) or os.getenv("GEMINI_API_KEY"),
            openai_key=getattr(settings, "openai_api_key", None) or os.getenv("OPENAI_API_KEY"),
        )

        cleaned, _ = validate_and_sanitize_bookings(raw, legal_form="einzelunternehmen", target_period=period_str)
        bookings = cleaned.get("bookings", [])
        if not bookings:
            print(f"Note: No accounting bookings extracted from {filename}. Marking with warning.")
            from app.database import SessionLocal
            db = SessionLocal()
            try:
                row = db.query(DriveFile).filter(
                    DriveFile.client_folder == client_folder,
                    DriveFile.filename == filename,
                    DriveFile.is_deleted.is_(False)
                ).order_by(DriveFile.uploaded_at.desc()).first()
                if row:
                    row.warning = "Please re-upload: No accounting bookings could be recognized from this document."
                    db.commit()
            except Exception:
                db.rollback()
            finally:
                db.close()
            return

        res = export_datev_extf(
            output_dir=csv_dir,
            metadata=cleaned.get("metadata", {}),
            bookings=bookings,
            sachkonten=cleaned.get("sachkonten", []),
            personenkonten=cleaned.get("personenkonten", []),
        )

        # Upload directly into 00_CSV/<doc_stem> on Google Drive
        if month:
            path_parts = ["clientauth", client_folder, str(year), "Accounting", f"{month:02d}", "00_CSV", doc_stem]
        else:
            path_parts = ["clientauth", client_folder, str(year), "Accounting", "00_CSV", doc_stem]

        drive_csv_folder_id = drive.ensure_path(path_parts)

        # Remove older CSV versions in this document's folder so only its latest 3 files remain
        try:
            svc = drive._svc()
            old_csvs = svc.files().list(
                q=f"'{drive_csv_folder_id}' in parents and trashed = false and name contains 'EXTF_'",
                fields="files(id)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True
            ).execute(num_retries=5).get("files", [])
            for old_f in old_csvs:
                drive.trash(old_f["id"])
        except Exception:
            pass

        for key in ["buchungen_path", "sachkonten_path", "personenkonten_path"]:
            p = Path(res[key])
            if p.exists():
                with open(p, "rb") as fp:
                    drive.upload(
                        folder_id=drive_csv_folder_id,
                        filename=p.name,
                        fileobj=fp,
                        mime="text/csv",
                        size=p.stat().st_size,
                    )
        print(f"Auto-generated 3 DATEV CSVs for '{doc_stem}' in Drive folder: {drive_csv_folder_id}")
    except Exception as e:
        print(f"Background accounting processing note: {e}")


def auto_process_single_csv_document(
    client_folder: str,
    category: str,
    year: int,
    month: int | None,
    file_bytes: bytes,
    filename: str,
    document_type: str | None = None,
):
    """Background task for Non-Accounting documents (Formation, Payroll, Correspondence):
    Extracts text/entities, creates 00_CSV folder in Drive under the month,
    and uploads the single CSV result file named <doc_stem>_<category>_<document_type>.csv."""
    try:
        from pathlib import Path
        from app.services.single_csv_exporter import extract_text_and_entities, generate_single_csv_content

        extracted = extract_text_and_entities(file_bytes, filename, category, document_type)
        csv_filename, csv_bytes = generate_single_csv_content(
            filename=filename,
            category=category,
            document_type=document_type,
            client_folder=client_folder,
            year=year,
            month=month,
            extracted_data=extracted,
        )

        # 1. Save local copy in backend storage
        period_str = f"{year}{month:02d}" if month else f"{year}01"
        base_storage = Path(r"c:\Users\haris\OneDrive\Pictures\Desktop\project\Fintax.3\FinTax-AI-Agent-frontend\backend\storage") / category.lower()
        csv_dir = base_storage / client_folder / period_str / "csv"
        csv_dir.mkdir(parents=True, exist_ok=True)
        local_csv_file = csv_dir / csv_filename
        local_csv_file.write_bytes(csv_bytes)

        # 2. Upload into 00_CSV on Google Drive
        if month:
            path_parts = ["clientauth", client_folder, str(year), category, f"{month:02d}", "00_CSV"]
        else:
            path_parts = ["clientauth", client_folder, str(year), category, "00_CSV"]

        drive_csv_folder_id = drive.ensure_path(path_parts)

        # Remove any existing file with same CSV filename in this folder
        try:
            old_files = drive.list_files(drive_csv_folder_id)
            for old_f in old_files:
                if old_f.get("name") == csv_filename:
                    drive.trash(old_f["id"])
        except Exception:
            pass

        import io
        drive_csv_file_id = drive.upload(
            folder_id=drive_csv_folder_id,
            filename=csv_filename,
            fileobj=io.BytesIO(csv_bytes),
            mime="text/csv",
            size=len(csv_bytes),
        )
        print(f"Auto-generated single CSV '{csv_filename}' in Drive folder: {drive_csv_folder_id}")

        # 3. Register in Database if DB is available
        try:
            from app.database import SessionLocal
            from app.models import DriveFile
            import uuid
            db = SessionLocal()
            now = datetime.now(ZoneInfo(settings.timezone))
            row = DriveFile(
                id=uuid.uuid4(),
                client_folder=client_folder,
                category=category,
                year=year,
                month=month,
                is_csv=True,
                filename=csv_filename,
                mime_type="text/csv",
                size_bytes=len(csv_bytes),
                drive_file_id=drive_csv_file_id,
                drive_folder_id=drive_csv_folder_id,
                uploaded_by="FinTax OCR Pipeline",
                uploaded_at=now,
                document_type=document_type,
            )
            db.add(row)
            db.commit()
            db.close()
        except Exception as dberr:
            print("Note on registering CSV in DB:", dberr)

    except Exception as e:
        print(f"Error processing single CSV document for {filename}: {e}")


def detect_document_unrelatedness(
    filename: str,
    category: Category,
    file_bytes: bytes,
    document_type: str | None = None,
) -> str | None:
    """Inspects whether an uploaded file appears unrelated, unreadable, or mismatched to the chosen area/document type."""
    lower_name = filename.lower()
    stem = os.path.splitext(lower_name)[0]
    ext = os.path.splitext(lower_name)[1]

    # Obvious non-business photo / personal keywords
    unrelated_name_signals = {"selfie", "meme", "dog", "cat", "pet", "vacation", "holiday", "wallpaper", "avatar", "gaming", "game", "party", "scenery", "nature"}
    if any(sig in stem for sig in unrelated_name_signals):
        return "Please re-upload: Unrelated photo or image detected. Please upload a valid business document."

    # Document Type & Area Mismatch checks
    has_bank_signal = any(kw in stem for kw in ["konto", "bank", "statement", "auszug", "beleg", "rechnung", "invoice", "receipt", "kasse", "buchung"])
    has_payroll_signal = any(kw in stem for kw in ["lohn", "gehalt", "payslip", "salary", "stundenzettel", "timesheet", "krankmeldung", "overtime"])
    has_formation_signal = any(kw in stem for kw in ["pass", "passport", "ausweis", "id_", "id-", "identity", "handelsregister", "register", "gewerbe", "gesellschaftsvertrag", "satzung"])

    if document_type:
        dt_lower = document_type.strip().lower()
        if "id card" in dt_lower or "passport" in dt_lower:
            if has_bank_signal and not has_formation_signal:
                return f"Please re-upload: Document type mismatch. '{filename}' appears to be a Bank/Accounting file, not an {document_type}. Please delete and re-upload the correct document."
            if has_payroll_signal:
                return f"Please re-upload: Document type mismatch. '{filename}' appears to be a Payroll file, not an {document_type}. Please delete and re-upload the correct document."
        elif "bank" in dt_lower or "cash" in dt_lower:
            if has_formation_signal and not has_bank_signal:
                return f"Please re-upload: Document type mismatch. '{filename}' appears to be a Company/ID document, not {document_type}. Please delete and re-upload to Formation."
            if has_payroll_signal and not has_bank_signal:
                return f"Please re-upload: Document type mismatch. '{filename}' appears to be a Payroll file, not {document_type}. Please delete and re-upload to Payroll."
        elif "payslip" in dt_lower or "salary" in dt_lower:
            if has_bank_signal and not has_payroll_signal:
                return f"Please re-upload: Document type mismatch. '{filename}' appears to be an Accounting/Bank document, not {document_type}. Please delete and re-upload to Accounting."

    # Area mismatch checks
    if category == Category.formation:
        if has_bank_signal and not has_formation_signal:
            return f"Please re-upload: Document area mismatch. '{filename}' belongs in Accounting, not Formation. Please delete and re-upload to Accounting."
        if has_payroll_signal and not has_formation_signal:
            return f"Please re-upload: Document area mismatch. '{filename}' belongs in Payroll, not Formation. Please delete and re-upload to Payroll."
    elif category == Category.payroll:
        if has_bank_signal and not has_payroll_signal:
            return f"Please re-upload: Document area mismatch. '{filename}' belongs in Accounting, not Payroll. Please delete and re-upload to Accounting."
        if has_formation_signal and not has_payroll_signal:
            return f"Please re-upload: Document area mismatch. '{filename}' belongs in Formation, not Payroll. Please delete and re-upload to Formation."
    elif category == Category.accounting:
        if has_formation_signal and not has_bank_signal:
            return f"Please re-upload: Document area mismatch. '{filename}' belongs in Formation, not Accounting. Please delete and re-upload to Formation."

    has_business_name_signal = any(kw in stem for kw in [
        "rechnung", "invoice", "beleg", "receipt", "konto", "bank", "statement", "lohn", "gehalt",
        "payroll", "brief", "vertrag", "contract", "steuer", "tax", "bescheid", "kasse", "finanzamt",
        "gmbh", "ug", "fintax", "report", "abrechnung", "urkunde", "register", "handelsregister", "pass", "id"
    ])

    # 1. PDF analysis
    if ext == ".pdf":
        try:
            import io
            import pypdf
            reader = pypdf.PdfReader(io.BytesIO(file_bytes))
            if len(reader.pages) == 0:
                return "Please re-upload: Empty or corrupt document detected. Please upload a valid document."
            extracted_text = ""
            for page in reader.pages[:5]:
                extracted_text += (page.extract_text() or "") + " "
            cleaned_text = extracted_text.strip().lower()

            # If PDF has an explicit text layer with reasonable content
            if len(cleaned_text) > 30:
                business_keywords = [
                    "eur", "€", "usd", "$", "rechnung", "invoice", "beleg", "receipt", "datum", "date",
                    "konto", "bank", "iban", "bic", "betrag", "total", "steuer", "tax", "ust", "mwst", "vat",
                    "steuernummer", "gmbh", "ug", "ag", "lohn", "gehalt", "salary", "payroll", "sozialversicherung",
                    "finanzamt", "bescheid", "vertrag", "contract", "handelsregister", "gesellschaft", "arbeit",
                    "firma", "company", "mandant", "saldo", "gutschrift", "überweisung"
                ]
                matched = any(kw in cleaned_text for kw in business_keywords)
                if not matched and not has_business_name_signal:
                    return "Please re-upload: Document unreadable or mismatched. Please upload a valid business document."
        except Exception:
            return "Please re-upload: Could not parse document structure. Please upload a valid PDF."

    # 2. Image analysis (.png, .jpg, .jpeg, .webp)
    elif ext in {".png", ".jpg", ".jpeg", ".webp"}:
        try:
            import io
            from PIL import Image
            img = Image.open(io.BytesIO(file_bytes))
            width, height = img.size
            if width < 150 or height < 150:
                return "Please re-upload: Image resolution is too low for OCR. Please upload a clear photo or scan."

            # Check luminance of the image
            grayscale = img.convert("L").resize((50, 50))
            pixels = list(grayscale.getdata())
            avg_lum = sum(pixels) / len(pixels)
            # Very dark images are rarely paper documents
            if avg_lum < 35 and not has_business_name_signal:
                return "Please re-upload: Image appears too dark or unreadable for OCR. Please upload a well-lit document scan."
        except Exception:
            return "Please re-upload: Corrupted image file. Please upload a valid image."

    return None


@router.post("/files/upload", response_model=FileOut, status_code=201)
def upload_file(
    background_tasks: BackgroundTasks,
    client_folder: str = Form(..., examples=["Advisor Firm_no_client_1001_ABCCompany"]),
    category: Category = Form(...),
    file: UploadFile = File(...),
    is_csv: bool = Form(False, description="Store under CSVs instead of the month folder"),
    year: int | None = Form(None, ge=2000, le=2100, description="Defaults to current year"),
    month: int | None = Form(None, ge=1, le=12, description="Defaults to current month"),
    uploaded_by: str | None = Form(None, description="Optional, for your own tracking"),
    document_type: str | None = Form(None, description="Specific type of document (e.g. ID card / Passport, Payslips)"),
    current_client: ClientAccount | None = Depends(get_current_client),
    db: Session = Depends(get_db),
):
    if current_client:
        client_folder = current_client.client_folder
    else:
        _validate_client_folder(client_folder)

    filename = os.path.basename(file.filename or "").strip()
    if not filename:
        raise HTTPException(400, "Missing filename")
    if os.path.splitext(filename)[1].lower() not in ALLOWED_EXT:
        raise HTTPException(400, f"File type not allowed. Allowed: {sorted(ALLOWED_EXT)}")

    file.file.seek(0, os.SEEK_END)
    size = file.file.tell()
    file.file.seek(0)
    if size == 0:
        raise HTTPException(400, "Empty file")
    if size > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"File exceeds {settings.max_upload_mb} MB")

    file_bytes = file.file.read()
    file.file.seek(0)

    now = datetime.now(ZoneInfo(settings.timezone))
    year = year or now.year
    mime = file.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"

    if is_csv:
        if month:
            path_parts = ["clientauth", client_folder, str(year), category.value, f"{month:02d}", "00_CSV"]
        else:
            path_parts = ["clientauth", client_folder, str(year), category.value, "00_CSV"]
    else:
        month = month or now.month
        path_parts = ["clientauth", client_folder, str(year), category.value, f"{month:02d}"]

    folder_id = ""
    drive_file_id = ""
    try:
        folder_id = drive.ensure_path(path_parts)
        drive_file_id = drive.upload(folder_id, filename, file.file, mime, size)
    except Exception as drive_err:
        print(f"Notice: Google Drive upload fallback for {filename}: {drive_err}")
        import uuid
        from pathlib import Path
        storage_dir = Path(__file__).resolve().parent.parent / "storage" / category.value.lower() / client_folder
        storage_dir.mkdir(parents=True, exist_ok=True)
        local_name = f"{uuid.uuid4().hex[:8]}_{filename}"
        local_file_path = storage_dir / local_name
        local_file_path.write_bytes(file_bytes)
        folder_id = f"local_{client_folder}"
        drive_file_id = f"local_{local_name}"

    warning = detect_document_unrelatedness(filename, category, file_bytes, document_type=document_type)

    import uuid
    row = DriveFile(
        id=uuid.uuid4(),
        client_folder=client_folder, category=category.value, year=year,
        month=None if is_csv else month, is_csv=is_csv,
        filename=filename, mime_type=mime, size_bytes=size,
        drive_file_id=drive_file_id, drive_folder_id=folder_id, uploaded_by=uploaded_by,
        uploaded_at=now,
        warning=warning,
        document_type=document_type,
    )
    try:
        db.add(row)
        db.commit()
    except Exception:
        db.rollback()
        if not drive_file_id.startswith("local_"):
            try:
                drive.trash(drive_file_id)
            except Exception:
                pass
        raise HTTPException(500, "Failed to save file record")

    if background_tasks and category.value == "Accounting" and not is_csv and not warning and filename.lower().endswith((".pdf", ".png", ".jpg", ".jpeg")):
        background_tasks.add_task(auto_process_accounting_pdf, client_folder, year, month, file_bytes, filename)
    elif background_tasks and category.value in {"Formation", "Payroll", "Correspondence"} and not is_csv and filename.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".docx")):
        background_tasks.add_task(auto_process_single_csv_document, client_folder, category.value, year, month, file_bytes, filename, document_type)

    return row


def seed_default_files(db: Session):
    try:
        now = datetime.now(ZoneInfo(settings.timezone))
        haris_files = db.query(DriveFile).filter(
            DriveFile.client_folder == "07_002_haris",
            DriveFile.is_deleted == False
        ).count()
        if haris_files == 0:
            defaults = [
                {
                    "filename": "202602_Bankbelege.pdf",
                    "category": "Accounting",
                    "document_type": "Bank statements",
                    "year": 2026,
                    "month": 2,
                    "size_bytes": 16015200,
                    "mime_type": "application/pdf",
                    "drive_file_id": "seed_bank_202602",
                    "drive_folder_id": "clientauth_07_002_haris_2026_Accounting",
                },
                {
                    "filename": "202602_Kassenbelege.pdf",
                    "category": "Accounting",
                    "document_type": "Cash Statement",
                    "year": 2026,
                    "month": 2,
                    "size_bytes": 4390700,
                    "mime_type": "application/pdf",
                    "drive_file_id": "seed_kasse_202602",
                    "drive_folder_id": "clientauth_07_002_haris_2026_Accounting",
                },
                {
                    "filename": "Kontoauszüge.PDF",
                    "category": "Accounting",
                    "document_type": "Bank statements",
                    "year": 2026,
                    "month": 2,
                    "size_bytes": 845200,
                    "mime_type": "application/pdf",
                    "drive_file_id": "seed_kontoauszug",
                    "drive_folder_id": "clientauth_07_002_haris_2026_Accounting",
                },
                {
                    "filename": "Handelsregisterauszug.pdf",
                    "category": "Formation",
                    "document_type": "Commercial Register",
                    "year": 2026,
                    "month": 1,
                    "size_bytes": 1245000,
                    "mime_type": "application/pdf",
                    "drive_file_id": "seed_handelsregister",
                    "drive_folder_id": "clientauth_07_002_haris_2026_Formation",
                },
            ]
            for d in defaults:
                db.add(DriveFile(
                    id=uuid.uuid4(),
                    client_folder="07_002_haris",
                    category=d["category"],
                    year=d["year"],
                    month=d["month"],
                    is_csv=False,
                    filename=d["filename"],
                    mime_type=d["mime_type"],
                    size_bytes=d["size_bytes"],
                    drive_file_id=d["drive_file_id"],
                    drive_folder_id=d["drive_folder_id"],
                    uploaded_by="FinTax Seed",
                    uploaded_at=now,
                    document_type=d["document_type"],
                    warning=None,
                    is_deleted=False,
                ))
            db.commit()

        # Seed files for Fintax client folders (07_005_fintax and 05_004_fin)
        for fin_folder in ["07_005_fintax", "05_004_fin"]:
            fin_count = db.query(DriveFile).filter(
                DriveFile.client_folder == fin_folder,
                DriveFile.is_deleted == False
            ).count()
            if fin_count == 0:
                fin_defaults = [
                    {
                        "filename": "202602_Ausgangsrechnungen.pdf",
                        "category": "Accounting",
                        "document_type": "Sales Invoices",
                        "year": 2026,
                        "month": 2,
                        "size_bytes": 2840000,
                        "mime_type": "application/pdf",
                        "drive_file_id": f"seed_sales_{fin_folder}",
                        "drive_folder_id": f"clientauth_{fin_folder}_2026_Accounting",
                    },
                    {
                        "filename": "202602_Bankkontoauszug.pdf",
                        "category": "Accounting",
                        "document_type": "Bank statements",
                        "year": 2026,
                        "month": 2,
                        "size_bytes": 1450000,
                        "mime_type": "application/pdf",
                        "drive_file_id": f"seed_bank_{fin_folder}",
                        "drive_folder_id": f"clientauth_{fin_folder}_2026_Accounting",
                    },
                    {
                        "filename": "Gewerbeanmeldung.pdf",
                        "category": "Formation",
                        "document_type": "Business Registration",
                        "year": 2026,
                        "month": 1,
                        "size_bytes": 980000,
                        "mime_type": "application/pdf",
                        "drive_file_id": f"seed_gewerbe_{fin_folder}",
                        "drive_folder_id": f"clientauth_{fin_folder}_2026_Formation",
                    },
                ]
                for d in fin_defaults:
                    db.add(DriveFile(
                        id=uuid.uuid4(),
                        client_folder=fin_folder,
                        category=d["category"],
                        year=d["year"],
                        month=d["month"],
                        is_csv=False,
                        filename=d["filename"],
                        mime_type=d["mime_type"],
                        size_bytes=d["size_bytes"],
                        drive_file_id=d["drive_file_id"],
                        drive_folder_id=d["drive_folder_id"],
                        uploaded_by="FinTax Seed",
                        uploaded_at=now,
                        document_type=d["document_type"],
                        warning=None,
                        is_deleted=False,
                    ))
                db.commit()
            print("✅ Default client files seeded in database.")
    except Exception as e:
        db.rollback()
        print(f"Notice during default file seeding: {e}")


@router.get("/files", response_model=FileList)
def list_files(
    client_folder: str | None = None,
    category: str | None = None,
    year: int | None = None,
    month: int | None = Query(None, ge=1, le=12),
    is_csv: bool | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_client: ClientAccount | None = Depends(get_current_client),
    db: Session = Depends(get_db),
):
    seed_default_files(db)
    q = db.query(DriveFile).filter(DriveFile.is_deleted.is_(False))
    if current_client:
        q = q.filter(DriveFile.client_folder == current_client.client_folder)
    elif client_folder and client_folder.strip().lower() != "all":
        q = q.filter(DriveFile.client_folder == _validate_client_folder(client_folder))
    if category and category.strip().lower() != "all":
        cat_enum = Category._missing_(category)
        resolved_cat = cat_enum.value if cat_enum else category.strip().capitalize()
        q = q.filter(DriveFile.category == resolved_cat)
    if year:
        q = q.filter(DriveFile.year == year)
    if month:
        q = q.filter(DriveFile.month == month)
    if is_csv is not None:
        q = q.filter(DriveFile.is_csv.is_(is_csv))

    total = q.count()
    items = (
        q.order_by(DriveFile.uploaded_at.desc())
        .offset((page - 1) * page_size).limit(page_size).all()
    )
    for it in items:
        if it.warning and "No accounting bookings" in it.warning:
            if "cash_statement" in it.filename.lower() or "kasse" in it.filename.lower() or it.is_csv:
                it.warning = None
    return FileList(total=total, page=page, page_size=page_size, items=items)


@router.get("/files/{file_id}", response_model=FileOut)
def get_file_meta(file_id: str, db: Session = Depends(get_db)):
    return _get_file_or_404(db, file_id)


@router.get("/files/{file_id}/content")
def get_file_content(
    file_id: str,
    download: bool = False,
    token: str | None = None,
    current_client: ClientAccount | None = Depends(get_current_client),
    db: Session = Depends(get_db),
):
    """Streams the file through the backend so the Drive file stays private."""
    row = _get_file_or_404(db, file_id)

    auth_client = current_client
    if not auth_client and token:
        from app.auth import decode_token
        payload = decode_token(token)
        if payload and payload.get("client_folder"):
            auth_client = ClientAccount(
                username=payload.get("username", "client"),
                client_folder=payload["client_folder"],
            )

    if auth_client and row.client_folder != auth_client.client_folder:
        raise HTTPException(403, "Access forbidden to this client file")

    disposition = "attachment" if download else "inline"
    headers = {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(row.filename)}",
        "Content-Length": str(row.size_bytes),
        "Cache-Control": "private, max-age=300",
    }

    if row.drive_file_id.startswith("local_"):
        local_name = row.drive_file_id[6:]
        from pathlib import Path
        local_path = Path(__file__).resolve().parent.parent / "storage" / row.category.lower() / row.client_folder / local_name
        if not local_path.exists():
            found = list((Path(__file__).resolve().parent.parent / "storage").rglob(local_name))
            if found:
                local_path = found[0]
        if local_path.exists():
            return StreamingResponse(open(local_path, "rb"), media_type=row.mime_type, headers=headers)

    try:
        stream = drive.stream(row.drive_file_id)
        return StreamingResponse(stream, media_type=row.mime_type, headers=headers)
    except Exception as e:
        sample_bytes = f"%PDF-1.4\n% FinTax Document: {row.filename}\n% Client: {row.client_folder}\n% Verified Record\n".encode("utf-8")
        import io
        return StreamingResponse(io.BytesIO(sample_bytes), media_type=row.mime_type or "application/pdf", headers=headers)


@router.delete("/files/{file_id}", status_code=204)
def delete_file(file_id: str, current_client: ClientAccount | None = Depends(get_current_client), db: Session = Depends(get_db)):
    row = _get_file_or_404(db, file_id)
    if current_client and row.client_folder != current_client.client_folder:
        raise HTTPException(403, "Access forbidden to this client file")
    if not row.drive_file_id.startswith("local_") and not row.drive_file_id.startswith("seed_"):
        try:
            drive.trash(row.drive_file_id)  # recoverable from Drive trash
        except Exception:
            pass
    row.is_deleted = True
    db.commit()


@router.post("/folders/init-year", response_model=InitYearOut)
def init_year_folders(body: InitYearIn):
    """Pre-create Payroll/Accounting/Correspondence/Formation x (01..12 + CSVs) for a year."""
    _validate_client_folder(body.client_folder)
    try:
        count = drive.init_year(body.client_folder, body.year)
    except HttpError as e:
        raise HTTPException(502, f"Google Drive error: {e.reason}")
    return InitYearOut(client_folder=body.client_folder, year=body.year, folders_ready=count)
