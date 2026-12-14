import io
import logging
import mimetypes
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

try:
    import pypdf  # type: ignore
except ImportError:
    pypdf = None

try:
    from PIL import Image  # type: ignore
except ImportError:
    Image = None

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, HTTPException, Query, Security, UploadFile, Response
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session

from .config import settings
from .database import get_db
from .drive_service import drive
from .models import DriveFile, ClientAccount
from .schemas import Category, FileList, FileOut, InitYearIn, InitYearOut
from app.auth import get_current_client, security, decode_token
from app.routers.pipeline import require_staff

logger = logging.getLogger("fintax.api")
router = APIRouter(prefix="/api", tags=["files"])

CLIENT_FOLDER_RE = re.compile(r"^[A-Za-z0-9 _.\-]{1,200}$")  # blocks path tricks like "../"
ALLOWED_EXT = {
    ".pdf", ".csv", ".xlsx", ".xlsm", ".xls", ".doc", ".docx",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif",
    ".txt", ".json", ".xml", ".zip",
}


@router.get("/drive/status", tags=["health"])
def drive_status():
    """Return Google Drive connection health. Called by frontend to show/hide Drive warning banners."""
    try:
        from app.drive_service import drive, settings
        ok, err = drive.check_connection()
        return {
            "connected": ok,
            "root_folder_id": settings.drive_root_folder_id,
            "error": err,
            "message": "Google Drive connected" if ok else f"Drive not reachable: {err}",
        }
    except Exception as exc:
        return {"connected": False, "error": str(exc), "message": f"Drive status check failed: {exc}"}


def _validate_client_folder(name: str) -> str:
    if not CLIENT_FOLDER_RE.match(name):
        raise HTTPException(400, "Invalid client_folder")
    return name


def _get_file_or_404(db: Session, file_id, *, allow_deleted: bool = False) -> DriveFile:
    val_uuid = None
    if isinstance(file_id, uuid.UUID):
        val_uuid = file_id
    elif isinstance(file_id, str):
        try:
            val_uuid = uuid.UUID(file_id.strip())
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
    if not row or (row.is_deleted and not allow_deleted):
        raise HTTPException(404, "File not found")
    return row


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
        from app.database import SessionLocal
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
        base_storage = Path(__file__).resolve().parent.parent / "storage" / category.lower()
        csv_dir = base_storage / client_folder / period_str / "csv"
        csv_dir.mkdir(parents=True, exist_ok=True)
        local_csv_file = csv_dir / csv_filename
        local_csv_file.write_bytes(csv_bytes)

        # 2. Upload into 00_CSV on Google Drive
        if month:
            path_parts = ["clientauth", client_folder, str(year), category, f"{month:02d}", "00_CSV"]
        else:
            path_parts = ["clientauth", client_folder, str(year), category, "00_CSV"]

        drive_csv_folder_id = f"local_{client_folder}_csv"
        drive_csv_file_id = f"local_csv_{csv_filename}"
        try:
            drive_csv_folder_id = drive.ensure_path(path_parts)

            # Remove any existing file with same CSV filename in this folder
            try:
                old_files = drive.list_files(drive_csv_folder_id)
                for old_f in old_files:
                    if old_f.get("name") == csv_filename:
                        drive.trash(old_f["id"])
            except Exception:
                pass

            drive_csv_file_id = drive.upload(
                folder_id=drive_csv_folder_id,
                filename=csv_filename,
                fileobj=io.BytesIO(csv_bytes),
                mime="text/csv",
                size=len(csv_bytes),
            )
            logger.info("Generated single CSV '%s' in Drive folder: %s", csv_filename, drive_csv_folder_id)
        except Exception as drive_err:
            logger.warning("Google Drive single CSV upload skipped for %s: %s", filename, drive_err)

        # 3. Register in Database if DB is available
        try:
            with SessionLocal() as db:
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
        except Exception as dberr:
            logger.warning("Registering single CSV in DB failed for %s: %s", csv_filename, dberr)

    except Exception as e:
        logger.warning("Single CSV document processing failed for %s: %s", filename, e)


def detect_document_unrelatedness(
    filename: str,
    category: Category,
    file_bytes: bytes,
    document_type: str | None = None,
) -> str | None:
    """Category/type mismatch checks are relaxed for now so uploads and CSV generation are not blocked."""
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
    account_id: str | None = Form(None),
    expected_iban: str | None = Form(None),
    document_group: str | None = Form(None),
    current_client: ClientAccount | None = Depends(get_current_client),
    db: Session = Depends(get_db),
):
    if current_client:
        client_folder = current_client.client_folder
        if not uploaded_by:
            uploaded_by = current_client.username or current_client.company_name or "client"
    else:
        _validate_client_folder(client_folder)
        if not uploaded_by:
            uploaded_by = "client"

    filename = os.path.basename(file.filename or "").strip()
    if not filename:
        raise HTTPException(400, "Missing filename")
    if os.path.splitext(filename)[1].lower() not in ALLOWED_EXT:
        raise HTTPException(400, f"File type not allowed. Allowed: {sorted(ALLOWED_EXT)}")

    file.file.seek(0, os.SEEK_END)
    size = file.file.tell()
    file.file.seek(0)
    if size < 150:
        raise HTTPException(400, "Please re-upload: The uploaded file is empty or corrupted (under 150 bytes). Please upload a valid document.")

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

    existing_dup = (
        db.query(DriveFile)
        .filter(
            DriveFile.client_folder == client_folder,
            DriveFile.filename == filename,
            DriveFile.size_bytes == size,
            DriveFile.is_deleted.is_(False),
        )
        .first()
    )
    if existing_dup is not None:
        from app.models import ClientAreaRecord, MoneyStatement
        has_active_stmt = (
            db.query(MoneyStatement)
            .filter(MoneyStatement.client_id == client_folder, MoneyStatement.filename == filename)
            .first()
            is not None
        )
        has_active_rec = any(
            r.record_type != "action_request"
            and r.status != "deleted"
            and str((r.data or {}).get("file_name") or "").strip().lower() == filename.lower()
            for r in db.query(ClientAreaRecord)
            .filter(ClientAreaRecord.client_folder == client_folder, ClientAreaRecord.area == "fibu")
            .all()
        )
        if has_active_stmt or has_active_rec:
            raise HTTPException(
                status_code=409,
                detail=f"Duplicate file blocked: '{filename}' has already been uploaded.",
            )
        existing_dup.is_deleted = True
        db.flush()

    # Fast IBAN pre-check for bank statements BEFORE uploading to Drive/DB
    if expected_iban and (
        (document_group or "").strip().lower() == "bank_statement"
        or "statement" in (document_type or "").lower()
    ):
        try:
            from app.services.money_tracking_service import extract_iban_from_text, extract_statement_metadata, looks_like_bank_statement, normalize_iban
            norm_exp = normalize_iban(expected_iban)
            p1_text = ""
            if filename.lower().endswith(".pdf") and b"%%EOF" in file_bytes[-4096:]:
                import pypdf
                reader = pypdf.PdfReader(io.BytesIO(file_bytes))
                if reader.pages:
                    p1_text = (reader.pages[0].extract_text() or "").strip()
            elif filename.lower().endswith((".csv", ".txt", ".xml", ".sta", ".mt940")):
                p1_text = file_bytes[:16384].decode("utf-8", errors="ignore")
            if norm_exp and p1_text and looks_like_bank_statement(p1_text, filename, document_group=document_group or ""):
                hdr_lines = "\n".join(p1_text.splitlines()[:35])
                det_iban = normalize_iban(extract_iban_from_text(hdr_lines))
                if det_iban and det_iban != norm_exp:
                    meta_p1 = extract_statement_metadata(p1_text)
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "status": "iban_mismatch",
                            "expected_iban": norm_exp,
                            "detected_iban": det_iban,
                            "detected_bank_name": meta_p1.get("bank_name") or "",
                            "message": (
                                f"This bank statement belongs to IBAN {det_iban}, "
                                f"which does not belong to the selected account ({norm_exp})."
                            ),
                        },
                    )
        except HTTPException:
            raise
        except Exception:
            pass

    file_uuid = uuid.uuid4()
    try:
        from .drive_service import drive
        folder_id = drive.ensure_path(path_parts)
        if not folder_id:
            raise RuntimeError("Google Drive did not return a folder ID.")
        drive_file_id = drive.upload(
            folder_id=folder_id,
            filename=filename,
            fileobj=io.BytesIO(file_bytes),
            mime=mime,
            size=size,
        )
        if not drive_file_id:
            raise RuntimeError("Google Drive did not return a file ID.")
    except Exception as exc:
        logger.exception("Google Drive upload failed for %s (client=%s)", filename, client_folder)
        raise HTTPException(
            status_code=503,
            detail="Google Drive upload failed. The file was not saved; please retry.",
        ) from exc

    warning = detect_document_unrelatedness(filename, category, file_bytes, document_type=document_type)

    row = DriveFile(
        id=file_uuid,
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
        db.refresh(row)
    except Exception as exc:
        db.rollback()
        try:
            from .drive_service import drive
            drive.trash(drive_file_id)
        except Exception:
            logger.exception(
                "Could not remove Drive file after database save failed (client=%s, file_id=%s)",
                client_folder,
                drive_file_id,
            )
        logger.exception("Failed to save uploaded file record (client=%s, file_id=%s)", client_folder, drive_file_id)
        raise HTTPException(
            status_code=500,
            detail="The file reached Google Drive, but its database record could not be saved.",
        ) from exc

    from app.ws_events import publish_event
    publish_event("files_updated", client_folder=client_folder, extra={"action": "upload"})

    def _run_post_upload_pipeline() -> None:
        import sys
        from app.database import SessionLocal

        main_mod = sys.modules.get("main")
        fastapi_app = getattr(main_mod, "app", None)
        override_db = fastapi_app.dependency_overrides.get(get_db) if fastapi_app else None
        bg_gen = override_db() if override_db else None
        bg_db = next(bg_gen) if bg_gen else SessionLocal()
        try:
            bg_row = bg_db.get(DriveFile, file_uuid)
            if not bg_row or bg_row.is_deleted:
                return
            bg_client = None
            if current_client:
                bg_client = bg_db.get(ClientAccount, current_client.id)

            ocr_record = None
            local_warning = warning
            try:
                from app.services.paddle_ocr_service import extract_with_paddle_ocr

                ocr_record = extract_with_paddle_ocr(
                    file_bytes=file_bytes,
                    filename=filename,
                    client_folder=client_folder,
                    category=category.value,
                    document_type=document_type,
                    enforce_field_warnings=False,
                    override_warning=local_warning,
                )
            except Exception as ocr_err:
                logger.warning("PaddleOCR auto-extraction warning for %s: %s", filename, ocr_err)

            if ocr_record and category.value == "Accounting" and not is_csv and month:
                from app.services.accounting.cloud_ai_engine import run_cloud_ai_accounting_pipeline
                from app.services.accounting.pipeline import ingest_ocr_record

                try:
                    ocr_record_for_db = dict(ocr_record)
                    pages_payload: list[dict[str, Any]] = []
                    if filename.lower().endswith(".pdf") and b"%%EOF" in file_bytes[-4096:]:
                        try:
                            import pypdf
                            from app.services.paddle_ocr_service import _extract_page_text_layout

                            reader = pypdf.PdfReader(io.BytesIO(file_bytes))
                            for page_num, pdf_page in enumerate(reader.pages, start=1):
                                txt = _extract_page_text_layout(pdf_page).strip()
                                if txt:
                                    pages_payload.append({"page": page_num, "text": txt})
                        except Exception:
                            pages_payload = []
                    if not pages_payload and isinstance(ocr_record.get("lines"), list):
                        lines_by_page: dict[int, list[str]] = {}
                        for line_item in ocr_record["lines"]:
                            if isinstance(line_item, dict) and str(line_item.get("text") or "").strip():
                                p_no = int(line_item.get("page") or 1)
                                lines_by_page.setdefault(p_no, []).append(str(line_item["text"]).strip())
                        for p_no in sorted(lines_by_page):
                            pages_payload.append({"page": p_no, "text": "\n".join(lines_by_page[p_no])})
                    if pages_payload:
                        ocr_record_for_db["pages"] = pages_payload
                        ocr_record_for_db["raw_text"] = "\n\n".join(
                            f"--- PAGE {p['page']} ---\n{p['text']}" for p in pages_payload
                        )

                    raw_ocr_text = str(ocr_record_for_db.get("raw_text") or "").strip()
                    lower_ocr = raw_ocr_text.lower()
                    has_amount = bool(re.search(r"\d+[.,]\d{2}", raw_ocr_text))
                    has_date = bool(re.search(r"\b\d{2}\.\d{2}\.\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b", raw_ocr_text))
                    strong_formation = any(
                        kw in lower_ocr for kw in ("reisepass", "personalausweis", "gewerbeanmeldung", "handelsregisterauszug", "gesellschaftsvertrag")
                    )
                    strong_payroll = any(
                        kw in lower_ocr for kw in ("entgeltabrechnung", "lohnabrechnung", "gehaltsabrechnung", "brutto-entgelt", "netto-auszahlung")
                    )
                    if len(raw_ocr_text) < 20:
                        local_warning = (
                            "Please re-upload: Missing required field(s): Readable text, Transaction dates, Amounts. "
                            "OCR could not read any text from this file to generate a CSV."
                        )
                    elif strong_formation and not has_amount:
                        local_warning = (
                            "Please re-upload: Wrong category — OCR detected a Formation/ID document "
                            "(Missing required field(s): Accounting transactions, Amounts, Dates). "
                            "Please upload an Accounting document or move this file to Formation."
                        )
                    elif strong_payroll and not ("kontoauszug" in lower_ocr or "iban" in lower_ocr):
                        local_warning = (
                            "Please re-upload: Wrong category — OCR detected a Payroll payslip "
                            "(Missing required field(s): Accounting invoice/statement details). "
                            "Please upload this file to Payroll instead."
                        )
                    elif not has_amount or not has_date:
                        missing_parts = []
                        if not has_amount:
                            missing_parts.append("Amounts (Net/Gross)")
                        if not has_date:
                            missing_parts.append("Document/Transaction Date")
                        local_warning = (
                            f"Please re-upload: Missing required field(s): {', '.join(missing_parts)}. "
                            "Cannot generate DATEV CSV without these details. Please upload a complete, clear document."
                        )

                    if local_warning:
                        bg_row.warning = local_warning

                    document = ingest_ocr_record(bg_db, bg_row, ocr_record_for_db, bg_client)
                    has_ai_key = bool(settings.anthropic_api_key and settings.anthropic_api_key.get_secret_value().strip())
                    if not local_warning:
                        if has_ai_key:
                            document.status = "unprocessed"
                            document.error_message = None
                        else:
                            document.status = "needs_review"
                            document.error_message = (
                                "Cloud AI (ANTHROPIC_API_KEY) is required to process accounting documents and generate CSVs."
                            )
                    bg_db.commit()
                    try:
                        from app.services.money_tracking_service import ingest_bookkeeping_upload_to_money_tracking

                        period_month = f"{year}-{int(month):02d}"
                        ingest_res = ingest_bookkeeping_upload_to_money_tracking(
                            bg_db,
                            client_id=client_folder,
                            file_bytes=file_bytes,
                            filename=filename,
                            ocr_record=ocr_record,
                            document_type=document_type or "",
                            month=period_month,
                            file_url=f"/api/files/{file_uuid}/content",
                            drive_file_id=str(file_uuid),
                            uploaded_by=uploaded_by or "",
                            expected_iban=expected_iban or "",
                            expected_account_id=account_id or "",
                            document_group=document_group or "",
                        )
                        if isinstance(ingest_res, dict) and ingest_res.get("status") == "iban_mismatch":
                            bg_row.is_deleted = True
                            bg_row.warning = str(ingest_res.get("message") or "Statement IBAN mismatch.")[:500]
                            bg_db.commit()
                        publish_event("money_tracking_updated", client_folder=client_folder)
                        publish_event("client_area_updated", client_folder=client_folder)
                        publish_event("files_updated", client_folder=client_folder)
                    except Exception as money_err:
                        logger.warning("Money Tracking auto-ingestion skipped: %s", money_err)
                    if not local_warning and has_ai_key:
                        run_cloud_ai_accounting_pipeline(str(document.id))
                except Exception:
                    bg_db.rollback()
                    failed_row = bg_db.get(DriveFile, file_uuid)
                    if failed_row:
                        failed_row.warning = "OCR completed, but accounting pipeline registration failed."
                        try:
                            bg_db.commit()
                        except Exception:
                            bg_db.rollback()
                    logger.exception(
                        "File was saved to Drive and the database, but its accounting pipeline failed (file_id=%s)",
                        file_uuid,
                    )
            if category.value in {"Formation", "Payroll", "Correspondence"} and not is_csv and not local_warning and filename.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".webp", ".docx")):
                auto_process_single_csv_document(client_folder, category.value, year, month, file_bytes, filename, document_type)
        finally:
            if bg_gen:
                try:
                    next(bg_gen)
                except StopIteration:
                    pass
            else:
                bg_db.close()

    if background_tasks:
        background_tasks.add_task(_run_post_upload_pipeline)
    else:
        _run_post_upload_pipeline()

    return row


_DEFAULT_FILES_SEEDED = False


def seed_default_files(db: Session):
    global _DEFAULT_FILES_SEEDED
    _DEFAULT_FILES_SEEDED = True
    return


_DRIVE_SYNC_LAST_RUN: dict[str, float] = {}


def _purge_drive_file_artifacts(
    db: Session,
    row: DriveFile,
    *,
    delete_ocr: bool = True,
    deleted_by_role: str | None = None,
    deleted_by: str | None = None,
) -> None:
    """Soft-delete DriveFile row and clean up linked bookings, local storage, and PaddleOCR records."""
    from app.models import Booking, ExtractedDocument
    from app.services.paddle_ocr_service import delete_matching_ocr_records

    row.is_deleted = True
    if row.deleted_at is None:
        row.deleted_at = datetime.now(timezone.utc)
    if deleted_by_role is not None:
        row.deleted_by_role = deleted_by_role
    if deleted_by is not None:
        row.deleted_by = deleted_by
    linked_docs = (
        db.query(ExtractedDocument)
        .filter(ExtractedDocument.source_drive_file_id == row.id)
        .all()
    )
    linked_ocr_ids = [str(doc.ocr_record_id) for doc in linked_docs if doc.ocr_record_id]
    if linked_docs:
        doc_ids = [doc.id for doc in linked_docs]
        db.query(Booking).filter(
            Booking.document_id.in_(doc_ids),
            Booking.exported_at.is_(None),
        ).update({"status": "cancelled"}, synchronize_session=False)
        for doc in linked_docs:
            if doc.status != "exported":
                doc.status = "deleted"
    db.flush()

    storage_root = Path(__file__).resolve().parent.parent / "storage"
    other_same_name = (
        db.query(DriveFile)
        .filter(
            DriveFile.id != row.id,
            DriveFile.client_folder == row.client_folder,
            DriveFile.filename == row.filename,
            DriveFile.is_deleted.is_(False),
        )
        .first()
    )

    if row.drive_file_id.startswith("local_") and not row.is_csv:
        local_path = storage_root / row.category.lower() / row.client_folder / row.drive_file_id[6:]
        local_path.unlink(missing_ok=True)
    elif row.is_csv and row.month and other_same_name is None:
        (
            storage_root / "datev_exports" / row.client_folder / str(row.year) / f"{row.month:02d}" / "00_CSV" / row.filename
        ).unlink(missing_ok=True)
        (
            storage_root / row.category.lower() / row.client_folder / f"{row.year}{row.month:02d}" / "csv" / row.filename
        ).unlink(missing_ok=True)

    if delete_ocr:
        for ocr_id in linked_ocr_ids:
            delete_matching_ocr_records(record_id=ocr_id)
        if other_same_name is None:
            delete_matching_ocr_records(client_folder=row.client_folder, filename=row.filename)

    # Cascade cleanup to Money Tracking & ClientAreaRecord (fibu)
    try:
        from app.models import ClientAreaRecord, MoneyAlert, MoneyDocument, MoneyMatch, MoneyStatement, MoneyTransaction
        from app.services.money_tracking_service import run_reconciliation_checks

        fid_str = str(row.id)
        stmts = [
            s for s in db.query(MoneyStatement).filter(MoneyStatement.client_id == row.client_folder).all()
            if s.drive_file_id == fid_str or (other_same_name is None and s.filename == row.filename)
        ]
        for s in stmts:
            tx_ids = [t.id for t in db.query(MoneyTransaction.id).filter(MoneyTransaction.statement_id == s.id).all()]
            if tx_ids:
                db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(tx_ids)).delete(synchronize_session=False)
                db.query(MoneyAlert).filter(MoneyAlert.transaction_id.in_(tx_ids)).delete(synchronize_session=False)
                db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(tx_ids)).delete(synchronize_session=False)
            db.query(MoneyAlert).filter(MoneyAlert.statement_id == s.id).delete(synchronize_session=False)
            db.delete(s)

        docs = [
            d for d in db.query(MoneyDocument).filter(MoneyDocument.client_id == row.client_folder).all()
            if d.drive_file_id == fid_str
            or (other_same_name is None and (d.filename == row.filename or d.filename.startswith(f"{row.filename} (p.")))
        ]
        for d in docs:
            db.query(MoneyMatch).filter(MoneyMatch.document_id == d.id).delete(synchronize_session=False)
            db.delete(d)

        for rec in (
            db.query(ClientAreaRecord)
            .filter(ClientAreaRecord.client_folder == row.client_folder, ClientAreaRecord.area == "fibu")
            .all()
        ):
            rdata = rec.data if isinstance(rec.data, dict) else {}
            if str(rdata.get("file_id") or "") == fid_str or (other_same_name is None and str(rdata.get("file_name") or "") == row.filename):
                db.delete(rec)

        db.flush()
        if stmts or docs:
            run_reconciliation_checks(db, row.client_folder)
    except Exception:
        logger.warning("Money Tracking cascade cleanup skipped for DriveFile %s", row.id)


def _sync_deleted_from_drive(db: Session, client_folder: str | None = None, *, force: bool = False) -> int:
    """Detect files trashed/removed directly in Google Drive and remove them from DB, local storage, and OCR records."""
    import time

    if not hasattr(drive, "is_file_active") or not hasattr(drive, "list_files"):
        return 0
    if getattr(drive, "last_auth_error", None):
        return 0

    scope_key = (client_folder or "all").strip().lower()
    now_mono = time.monotonic()
    if not force and now_mono - _DRIVE_SYNC_LAST_RUN.get(scope_key, 0.0) < 60.0:
        return 0
    _DRIVE_SYNC_LAST_RUN[scope_key] = now_mono

    q = db.query(DriveFile).filter(
        DriveFile.is_deleted.is_(False),
        ~DriveFile.drive_file_id.like("local_%"),
        ~DriveFile.drive_file_id.like("seed_%"),
    )
    if client_folder and scope_key != "all":
        q = q.filter(DriveFile.client_folder == client_folder)
    rows = q.all()
    if not rows:
        return 0

    folder_ids = {r.drive_folder_id for r in rows if r.drive_folder_id and not r.drive_folder_id.startswith("local") and not r.drive_folder_id.startswith("clientauth_")}
    if not folder_ids:
        return 0
    active_ids_by_folder: dict[str, set[str]] = {}
    if hasattr(drive, "list_files_in_folders"):
        active_ids_by_folder = drive.list_files_in_folders(folder_ids)
        if getattr(drive, "last_auth_error", None) or not active_ids_by_folder:
            return 0
    else:
        for fid in folder_ids:
            try:
                listed = drive.list_files(fid)
                if getattr(drive, "last_auth_error", None):
                    return 0
                active_ids_by_folder[fid] = {str(item.get("id")) for item in listed if item.get("id")}
            except Exception:
                return 0

    removed_count = 0
    for row in rows:
        folder_active = active_ids_by_folder.get(row.drive_folder_id)
        if folder_active is not None and row.drive_file_id in folder_active:
            continue
        if getattr(drive, "last_auth_error", None):
            break
        # Confirm via direct Drive lookup before deleting so network/cache misses never purge live files
        if not drive.is_file_active(row.drive_file_id):
            _purge_drive_file_artifacts(db, row)
            removed_count += 1

    if removed_count:
        db.commit()
    return removed_count


@router.get("/files", response_model=FileList)
def list_files(
    client_folder: str | None = None,
    category: str | None = None,
    year: int | None = None,
    month: int | None = Query(None, ge=1, le=12),
    is_csv: bool | None = None,
    include_client_deleted: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_client: ClientAccount | None = Depends(get_current_client),
    db: Session = Depends(get_db),
):
    if current_client is None:
        seed_default_files(db)
    sync_folder = current_client.client_folder if current_client else (
        client_folder if client_folder and client_folder.strip().lower() != "all" else None
    )
    try:
        _sync_deleted_from_drive(db, sync_folder)
    except Exception as sync_err:
        logger.debug("Drive delete sync skipped: %s", sync_err)
    if not current_client and include_client_deleted:
        q = db.query(DriveFile).filter(
            (DriveFile.is_deleted.is_(False))
            | ((DriveFile.is_deleted.is_(True)) & (DriveFile.deleted_by_role == "client"))
        )
    else:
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
    if isinstance(month, int):
        q = q.filter(DriveFile.month == month)
    if is_csv is not None:
        q = q.filter(DriveFile.is_csv.is_(is_csv))
    elif current_client:
        # Client vault listings default to uploaded document files (not background CSV export artifacts)
        q = q.filter(DriveFile.is_csv.is_(False))

    total = q.count()
    items = (
        q.order_by(DriveFile.uploaded_at.desc())
        .offset((page - 1) * page_size).limit(page_size).all()
    )
    for it in items:
        if it.warning and "No accounting bookings" in it.warning:
            if "cash_statement" in it.filename.lower() or "kasse" in it.filename.lower() or it.is_csv:
                it.warning = None
    if items:
        from app.models import ExtractedDocument
        item_ids = [it.id for it in items]
        doc_rows = (
            db.query(ExtractedDocument.source_drive_file_id, ExtractedDocument.status)
            .filter(ExtractedDocument.source_drive_file_id.in_(item_ids))
            .all()
        )
        status_by_file_id = {df_id: st for df_id, st in doc_rows if df_id is not None}
        for it in items:
            setattr(it, "pipeline_status", status_by_file_id.get(it.id))
    return FileList(total=total, page=page, page_size=page_size, items=items)


@router.get("/files/drive-status")
def get_drive_sync_status(
    check_live: bool = False,
    db: Session = Depends(get_db),
):
    pending_local_count = (
        db.query(DriveFile)
        .filter(
            DriveFile.is_deleted.is_(False),
            DriveFile.drive_file_id.like("local_%"),
        )
        .count()
    )
    if check_live or drive.last_auth_error is None:
        connected, auth_err = drive.check_connection()
    else:
        connected, auth_err = False, drive.last_auth_error
    return {
        "connected": connected,
        "error": auth_err,
        "pending_local_count": pending_local_count,
    }


@router.post("/files/sync-drive")
def sync_pending_files_to_drive(db: Session = Depends(get_db)):
    connected, auth_err = drive.check_connection()
    if not connected:
        raise HTTPException(
            502,
            f"Google Drive authentication failed ({auth_err or 'invalid credentials'}). Refresh GOOGLE_REFRESH_TOKEN first.",
        )

    storage_root = Path(__file__).resolve().parent.parent / "storage"
    pending_rows = (
        db.query(DriveFile)
        .filter(
            DriveFile.is_deleted.is_(False),
            DriveFile.drive_file_id.like("local_%"),
        )
        .all()
    )
    synced = 0
    failed = 0
    for row in pending_rows:
        candidate: Path | None = None
        if row.is_csv and row.month:
            export_path = (
                storage_root / "datev_exports" / row.client_folder / str(row.year) / f"{row.month:02d}" / "00_CSV" / row.filename
            )
            if export_path.exists():
                candidate = export_path
        if candidate is None:
            local_name = row.drive_file_id[6:] if row.drive_file_id.startswith("local_") else row.filename
            direct = storage_root / row.category.lower() / row.client_folder / local_name
            if direct.exists():
                candidate = direct
            else:
                matches = list(storage_root.rglob(f"*{row.filename}"))
                if matches:
                    candidate = matches[0]
        if candidate is None or not candidate.exists():
            failed += 1
            continue

        if row.is_csv:
            parts = ["clientauth", row.client_folder, str(row.year), row.category, f"{row.month:02d}", "00_CSV"] if row.month else ["clientauth", row.client_folder, str(row.year), row.category, "00_CSV"]
        else:
            parts = ["clientauth", row.client_folder, str(row.year), row.category, f"{(row.month or 1):02d}"]
        try:
            gfolder_id = drive.ensure_path(parts)
            with open(candidate, "rb") as fobj:
                gfile_id = drive.upload(gfolder_id, row.filename, fobj, row.mime_type, candidate.stat().st_size)
            row.drive_file_id = gfile_id
            row.drive_folder_id = gfolder_id
            db.commit()
            synced += 1
        except Exception as exc:
            logger.warning("Pending Drive sync failed for %s: %s", row.filename, exc)
            failed += 1

    return {"synced": synced, "failed": failed}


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

    storage_root = Path(__file__).resolve().parent.parent / "storage"

    def _stream_local_file(path: Path):
        with open(path, "rb") as fobj:
            while chunk := fobj.read(65536):
                yield chunk

    # Fast 0ms local storage streaming: check local storage first before hitting Google Drive
    if row.is_csv and row.month:
        export_csv_path = (
            storage_root
            / "datev_exports"
            / row.client_folder
            / str(row.year)
            / f"{row.month:02d}"
            / "00_CSV"
            / row.filename
        )
        if export_csv_path.exists():
            return StreamingResponse(_stream_local_file(export_csv_path), media_type=row.mime_type, headers=headers)
        single_csv_path = (
            storage_root
            / row.category.lower()
            / row.client_folder
            / f"{row.year}{row.month:02d}"
            / "csv"
            / row.filename
        )
        if single_csv_path.exists():
            return StreamingResponse(_stream_local_file(single_csv_path), media_type=row.mime_type, headers=headers)

    if row.drive_file_id.startswith("local_"):
        local_name = row.drive_file_id[6:]
        local_path = storage_root / row.category.lower() / row.client_folder / local_name
        if not local_path.exists():
            found = list(storage_root.rglob(local_name))
            if found:
                local_path = found[0]
        if local_path.exists():
            return StreamingResponse(_stream_local_file(local_path), media_type=row.mime_type, headers=headers)
    else:
        # Check if local storage copy exists for this client and filename
        folder_check = storage_root / row.category.lower() / row.client_folder
        if folder_check.exists():
            found = list(folder_check.glob(f"*_{row.filename}"))
            if found and found[0].exists():
                return StreamingResponse(_stream_local_file(found[0]), media_type=row.mime_type, headers=headers)

    try:
        stream = drive.stream(row.drive_file_id)
        return StreamingResponse(stream, media_type=row.mime_type, headers=headers)
    except Exception as exc:
        logger.warning("Could not retrieve uploaded file %s from storage: %s", row.filename, exc)
        raise HTTPException(502, "The uploaded file could not be retrieved from storage.") from exc


@router.get("/files/{file_id}/staff-content")
def get_staff_file_content(
    file_id: str,
    download: bool = False,
    _staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    return get_file_content(file_id, download, None, None, db)


@router.delete("/files/{file_id}", status_code=204)
def delete_file(
    file_id: str,
    current_client: ClientAccount | None = Depends(get_current_client),
    credentials: HTTPAuthorizationCredentials | None = Security(security),
    x_user_role: str | None = Header(None, alias="x-user-role"),
    role: str | None = Query(None),
    db: Session = Depends(get_db),
):
    row = _get_file_or_404(db, file_id, allow_deleted=True)

    # Decode claims if token present
    claims = None
    if credentials and credentials.credentials:
        try:
            claims = decode_token(credentials.credentials.strip())
        except Exception:
            claims = None

    # Determine whether caller is acting in admin/staff role vs client role
    is_admin = False
    if x_user_role and x_user_role.lower() in ["admin", "staff", "advisor", "manager"]:
        is_admin = True
    elif role and role.lower() in ["admin", "staff", "advisor", "manager"]:
        is_admin = True
    elif claims and claims.get("role") in ["admin", "staff", "advisor", "manager"]:
        is_admin = True

    if row.is_deleted and not is_admin:
        raise HTTPException(404, "File not found")

    is_client = False
    if not is_admin:
        if current_client is not None:
            is_client = True
        elif x_user_role and x_user_role.lower() == "client":
            is_client = True
        elif role and role.lower() == "client":
            is_client = True
        elif claims and claims.get("role") == "client":
            is_client = True

    # Folder boundary restriction for authenticated client
    if current_client and row.client_folder != current_client.client_folder:
        raise HTTPException(403, "Access forbidden to this client file")

    # 30-minute client deletion window rule: clients may only delete within 30 minutes of upload
    if is_client and row.uploaded_at:
        upload_time = row.uploaded_at
        if upload_time.tzinfo is None:
            upload_time = upload_time.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        elapsed_seconds = (now - upload_time).total_seconds()
        if elapsed_seconds > 30 * 60:
            raise HTTPException(
                status_code=403,
                detail="Deletion window expired: Clients may only delete documents within 30 minutes of upload. Please contact your accountant or administrator to delete this document."
            )

    # Google Drive is separate archive storage: uploaded files are saved to Drive and
    # are NEVER deleted/trashed from Drive when deleted in the website.
    drive_id = row.drive_file_id or ""
    if not row.is_deleted and drive_id and not drive_id.startswith("seed_"):
        print(
            f"[DRIVE] ℹ️  Website delete only for '{row.filename}' (id={drive_id}) — Google Drive copy is preserved as separate storage.",
            flush=True,
        )

    actor_role = "client" if is_client else "admin"
    actor_name = (
        current_client.username
        if current_client
        else (str(claims.get("username")) if claims and claims.get("username") else actor_role)
    )
    _purge_drive_file_artifacts(
        db,
        row,
        deleted_by_role=actor_role,
        deleted_by=actor_name,
    )
    db.commit()
    from app.ws_events import publish_event
    publish_event("files_updated", client_folder=row.client_folder, extra={"action": "delete"})


@router.post("/folders/init-year", response_model=InitYearOut)
def init_year_folders(body: InitYearIn):
    """Pre-create Payroll/Accounting/Correspondence/Formation x (01..12 + CSVs) for a year."""
    _validate_client_folder(body.client_folder)
    try:
        count = drive.init_year(body.client_folder, body.year)
    except HttpError as e:
        raise HTTPException(502, f"Google Drive error: {e.reason}")
    return InitYearOut(client_folder=body.client_folder, year=body.year, folders_ready=count)


# ---------------------------------------------------------------------------
# PaddleOCR Extraction & Record Management Endpoints
# ---------------------------------------------------------------------------

@router.get("/ocr/records")
def get_ocr_records(
    client_folder: str | None = None,
    category: str | None = None,
    db: Session = Depends(get_db),
):
    """Retrieve persisted PaddleOCR extraction records after syncing any Drive deletions."""
    try:
        _sync_deleted_from_drive(db, client_folder)
    except Exception:
        pass
    from app.services.paddle_ocr_service import get_all_ocr_records
    records = get_all_ocr_records(client_folder=client_folder, category=category)
    return {
        "records": records,
        "total": len(records),
        "engine": "PaddleOCR PP-OCRv4",
        "status": "operational",
    }


@router.post("/ocr/extract")
def extract_ocr_endpoint(
    file: UploadFile = File(...),
    client_folder: str = Form("07_002_haris"),
    category: str = Form("Accounting"),
    document_type: str | None = Form(None),
):
    """Run PaddleOCR on uploaded file and save record to persistent store."""
    from app.services.paddle_ocr_service import extract_with_paddle_ocr
    filename = os.path.basename(file.filename or "uploaded_document.pdf")
    file_bytes = file.file.read()
    record = extract_with_paddle_ocr(
        file_bytes=file_bytes,
        filename=filename,
        client_folder=client_folder,
        category=category,
        document_type=document_type,
    )
    return record


@router.delete("/ocr/records/{record_id}")
def delete_ocr_record_endpoint(record_id: str, db: Session = Depends(get_db)):
    """Delete an OCR record by ID and automatically remove matching Drive/DB files."""
    from app.models import ExtractedDocument
    from app.services.paddle_ocr_service import delete_ocr_record, get_ocr_record

    rec = get_ocr_record(record_id)
    deleted = delete_ocr_record(record_id)
    if not deleted:
        raise HTTPException(404, "OCR record not found")

    linked_docs = (
        db.query(ExtractedDocument)
        .filter(ExtractedDocument.ocr_record_id == record_id)
        .all()
    )
    matching_files: list[DriveFile] = []
    if linked_docs:
        file_ids = [d.source_drive_file_id for d in linked_docs if d.source_drive_file_id]
        if file_ids:
            matching_files = db.query(DriveFile).filter(DriveFile.id.in_(file_ids), DriveFile.is_deleted.is_(False)).all()
    if not matching_files and rec and rec.get("client_folder") and rec.get("filename"):
        matching_files = (
            db.query(DriveFile)
            .filter(
                DriveFile.client_folder == rec["client_folder"],
                DriveFile.filename == rec["filename"],
                DriveFile.is_deleted.is_(False),
            )
            .all()
        )
    for frow in matching_files:
        # Google Drive is separate archive storage — never trash Drive files from code
        _purge_drive_file_artifacts(db, frow, delete_ocr=False)
    if matching_files:
        db.commit()
    return {"status": "ok", "deleted": True}


@router.get("/ocr/records/{record_id}/file")
def get_ocr_record_file_endpoint(record_id: str, download: bool = False):
    """Retrieve and stream the actual document file associated with an OCR record."""
    from app.services.paddle_ocr_service import get_ocr_record, get_or_create_record_file
    record = get_ocr_record(record_id)
    if not record:
        raise HTTPException(404, "OCR record not found")

    file_bytes, media_type = get_or_create_record_file(record)
    filename = record.get("filename", "document.pdf")
    disposition = "attachment" if download else "inline"
    headers = {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename)}",
        "Content-Length": str(len(file_bytes)),
        "Cache-Control": "public, max-age=3600",
    }
    return Response(content=file_bytes, media_type=media_type, headers=headers)

