"""
Accounting & DATEV EXTF Export Router.
"""

import io
import os
import zipfile
from pathlib import Path
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from app.config import settings
from app.services.accounting import (
    extract_accounting_data,
    validate_and_sanitize_bookings,
    export_datev_extf,
    find_existing_extf_files,
    read_existing_buchungen,
)

router = APIRouter(prefix="/api/accounting", tags=["accounting"])

BASE_STORAGE = Path(r"c:\Users\haris\OneDrive\Pictures\Desktop\project\Fintax.3\FinTax-AI-Agent-frontend\backend\storage\accounting")

@router.post("/upload")
async def upload_and_process_accounting_document(
    file: UploadFile = File(...),
    client_id: str = Form(..., description="Client ID or folder name e.g. 07_002_haris"),
    period: str = Form(..., description="Target period YYYYMM e.g. 202602"),
    legal_form: str = Form("einzelunternehmen", description="einzelunternehmen or ug_gmbh"),
):
    """
    Upload an accounting PDF/image, extract bookings with SKR 03 rules,
    and generate or update the 3 DATEV EXTF files inside the csv/ folder.
    """
    if not file.filename:
        raise HTTPException(400, "Missing filename")

    content = await file.read()
    if len(content) == 0:
        raise HTTPException(400, "Uploaded file is empty")

    # Local csv folder: storage/accounting/{client_id}/{period}/csv/
    csv_dir = BASE_STORAGE / client_id / period / "csv"
    csv_dir.mkdir(parents=True, exist_ok=True)

    # Check for existing bookings for deduplication
    existing_files = find_existing_extf_files(csv_dir)
    existing_bookings = []
    if "buchungen" in existing_files:
        existing_bookings = read_existing_buchungen(existing_files["buchungen"])

    # 1. Extract transactions via LLM / parser
    raw_data = extract_accounting_data(
        file_bytes=content,
        filename=file.filename,
        legal_form=legal_form,
        target_period=period,
        existing_bookings=existing_bookings,
        gemini_key=getattr(settings, "gemini_api_key", None) or os.getenv("GEMINI_API_KEY"),
        openai_key=getattr(settings, "openai_api_key", None) or os.getenv("OPENAI_API_KEY"),
    )

    # 2. Validate and sanitize with strict SKR 03 & DATEV rules
    cleaned_data, warnings = validate_and_sanitize_bookings(
        raw_data,
        legal_form=legal_form,
        target_period=period,
    )

    # 3. Export or update the 3 DATEV EXTF CSV files
    result = export_datev_extf(
        output_dir=csv_dir,
        metadata=cleaned_data.get("metadata", {}),
        bookings=cleaned_data.get("bookings", []),
        sachkonten=cleaned_data.get("sachkonten", []),
        personenkonten=cleaned_data.get("personenkonten", []),
    )

    # 4. Also upload the updated CSVs to Google Drive 00_CSV folder if configured
    drive_status = "Drive upload skipped (not configured)"
    try:
        from app.drive_service import drive
        if len(period) == 6:
            year_str = period[:4]
            month_str = period[4:6]
            drive_folder_id = drive.ensure_path(["clientauth", client_id, year_str, "Accounting", month_str, "00_CSV"])
            
            for f_key in ["buchungen_path", "sachkonten_path", "personenkonten_path"]:
                local_fpath = Path(result[f_key])
                if local_fpath.exists():
                    with open(local_fpath, "rb") as fp:
                        drive.upload(
                            folder_id=drive_folder_id,
                            filename=local_fpath.name,
                            fileobj=fp,
                            mime="text/csv",
                            size=local_fpath.stat().st_size,
                        )
            drive_status = f"Uploaded 3 EXTF CSVs to Google Drive (Folder ID: {drive_folder_id})"
    except Exception as drive_err:
        drive_status = f"Drive upload note: {drive_err}"

    base_download_url = f"/api/accounting/download/{client_id}/{period}"
    return {
        "status": "success",
        "client_id": client_id,
        "period": period,
        "legal_form": legal_form,
        "total_bookings_in_period": result["total_bookings"],
        "new_bookings_count": result["new_bookings"],
        "total_sachkonten": result["total_sachkonten"],
        "warnings": warnings,
        "drive_status": drive_status,
        "files": {
            "buchungen": {
                "filename": result["buchungen_file"],
                "download_url": f"{base_download_url}/buchungen",
            },
            "sachkonten": {
                "filename": result["sachkonten_file"],
                "download_url": f"{base_download_url}/sachkonten",
            },
            "personenkonten": {
                "filename": result["personenkonten_file"],
                "download_url": f"{base_download_url}/personenkonten",
            },
            "zip": {
                "filename": f"DATEV_EXTF_{client_id}_{period}.zip",
                "download_url": f"{base_download_url}/zip",
            },
        },
    }

@router.get("/download/{client_id}/{period}/{file_type}")
def download_accounting_file(client_id: str, period: str, file_type: str):
    """
    Download individual DATEV EXTF CSV or complete ZIP package.
    file_type: buchungen, sachkonten, personenkonten, or zip.
    """
    csv_dir = BASE_STORAGE / client_id / period / "csv"
    if not csv_dir.exists():
        raise HTTPException(404, f"No accounting files found for client {client_id} period {period}")

    files = find_existing_extf_files(csv_dir)

    if file_type == "zip":
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for k, p in files.items():
                zf.write(p, arcname=p.name)
        zip_buffer.seek(0)
        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename=DATEV_EXTF_{client_id}_{period}.zip"},
        )

    if file_type not in files:
        raise HTTPException(404, f"File of type '{file_type}' not found for period {period}")

    target_file = files[file_type]
    return FileResponse(
        path=target_file,
        media_type="text/csv",
        filename=target_file.name,
        headers={"Content-Disposition": f"attachment; filename={target_file.name}"},
    )
