"""
Accounting & DATEV EXTF Export Router.
"""

import io
import zipfile
from pathlib import Path
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

from app.services.accounting import find_existing_extf_files

router = APIRouter(prefix="/api/accounting", tags=["accounting"])

BASE_STORAGE = Path(__file__).resolve().parent.parent.parent / "storage" / "accounting"

@router.post("/upload")
def upload_and_process_accounting_document():
    raise HTTPException(
        410,
        "Per-document export has been retired. Use the gated batch export workflow.",
    )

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
