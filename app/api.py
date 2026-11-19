import mimetypes
import os
import re
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session

from .config import settings
from .database import get_db
from .drive_service import drive
from .models import DriveFile
from .schemas import Category, FileList, FileOut, InitYearIn, InitYearOut

# AUTH LATER: add `dependencies=[Depends(get_current_user)]` here to protect every route at once.
router = APIRouter(prefix="/api", tags=["files"])

CLIENT_FOLDER_RE = re.compile(r"^[A-Za-z0-9 _.\-]{1,200}$")  # blocks path tricks like "../"
ALLOWED_EXT = {".pdf", ".csv", ".xlsx", ".xls", ".doc", ".docx", ".png", ".jpg", ".jpeg", ".txt", ".zip"}


def _validate_client_folder(name: str) -> str:
    if not CLIENT_FOLDER_RE.match(name):
        raise HTTPException(400, "Invalid client_folder")
    return name


def _get_file_or_404(db: Session, file_id) -> DriveFile:
    try:
        row = db.get(DriveFile, file_id)
    except Exception:  # malformed UUID
        raise HTTPException(404, "File not found")
    if not row or row.is_deleted:
        raise HTTPException(404, "File not found")
    return row


@router.post("/files/upload", response_model=FileOut, status_code=201)
def upload_file(
    client_folder: str = Form(..., examples=["Advisor Firm_no_client_1001_ABCCompany"]),
    category: Category = Form(...),
    file: UploadFile = File(...),
    is_csv: bool = Form(False, description="Store under CSVs instead of the month folder"),
    year: int | None = Form(None, ge=2000, le=2100, description="Defaults to current year"),
    month: int | None = Form(None, ge=1, le=12, description="Defaults to current month"),
    uploaded_by: str | None = Form(None, description="Optional, for your own tracking"),
    db: Session = Depends(get_db),
):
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

    now = datetime.now(ZoneInfo(settings.timezone))
    year = year or now.year
    month = month or now.month
    leaf = "CSVs" if is_csv else f"{month:02d}"
    mime = file.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"

    try:
        folder_id = drive.ensure_path(["clientauth", client_folder, str(year), category.value, leaf])
        drive_file_id = drive.upload(folder_id, filename, file.file, mime, size)
    except HttpError as e:
        raise HTTPException(502, f"Google Drive error: {e.reason}")

    row = DriveFile(
        client_folder=client_folder, category=category.value, year=year,
        month=None if is_csv else month, is_csv=is_csv,
        filename=filename, mime_type=mime, size_bytes=size,
        drive_file_id=drive_file_id, drive_folder_id=folder_id, uploaded_by=uploaded_by,
    )
    try:
        db.add(row)
        db.commit()
    except Exception:
        db.rollback()
        try:  # don't leave an orphan in Drive
            drive.trash(drive_file_id)
        except HttpError:
            pass
        raise HTTPException(500, "Failed to save file record")
    return row


@router.get("/files", response_model=FileList)
def list_files(
    client_folder: str | None = None,
    category: Category | None = None,
    year: int | None = None,
    month: int | None = Query(None, ge=1, le=12),
    is_csv: bool | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    q = db.query(DriveFile).filter(DriveFile.is_deleted.is_(False))
    if client_folder:
        q = q.filter(DriveFile.client_folder == _validate_client_folder(client_folder))
    if category:
        q = q.filter(DriveFile.category == category.value)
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
    return FileList(total=total, page=page, page_size=page_size, items=items)


@router.get("/files/{file_id}", response_model=FileOut)
def get_file_meta(file_id: str, db: Session = Depends(get_db)):
    return _get_file_or_404(db, file_id)


@router.get("/files/{file_id}/content")
def get_file_content(file_id: str, download: bool = False, db: Session = Depends(get_db)):
    """Streams the file through the backend so the Drive file stays private."""
    row = _get_file_or_404(db, file_id)

    try:
        stream = drive.stream(row.drive_file_id)
    except HttpError as e:
        if e.resp.status == 404:
            raise HTTPException(404, "File missing in Google Drive")
        raise HTTPException(502, f"Google Drive error: {e.reason}")

    disposition = "attachment" if download else "inline"
    headers = {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(row.filename)}",
        "Content-Length": str(row.size_bytes),
        "Cache-Control": "private, max-age=300",
    }
    return StreamingResponse(stream, media_type=row.mime_type, headers=headers)


@router.delete("/files/{file_id}", status_code=204)
def delete_file(file_id: str, db: Session = Depends(get_db)):
    row = _get_file_or_404(db, file_id)
    try:
        drive.trash(row.drive_file_id)  # recoverable from Drive trash
    except HttpError as e:
        if e.resp.status != 404:
            raise HTTPException(502, f"Google Drive error: {e.reason}")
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
