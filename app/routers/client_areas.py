import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_current_client
from app.database import get_db
from app.models import ClientAccount, ClientAreaRecord, DriveFile
from app.routers.pipeline import require_staff

router = APIRouter(prefix="/api/client/areas", tags=["client-areas"])
AREA_KEYS = {"stamm", "inv", "vert", "post", "fibu", "lohn", "term"}
MAX_RECORD_DATA_BYTES = 64_000


class ClientAreaRecordCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_type: str = Field(min_length=1, max_length=100)
    status: Literal["draft", "submitted"]
    data: dict[str, Any] = Field(default_factory=dict)


class ClientAreaRecordUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: dict[str, Any]


class ClientAreaReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000)
    file_ids: list[str] = Field(default_factory=list, max_length=10)


class ClientAreaStaffUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["submitted", "in_review", "needs_information", "approved", "rejected", "done"]
    query_text: str | None = Field(default=None, max_length=4000)
    fintax_reply: str | None = Field(default=None, max_length=4000)
    is_assessment: bool | None = None
    assessment_checked: bool | None = None


def _validate_area(area: str) -> None:
    if area not in AREA_KEYS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client area not found.")


def _validate_record_data(data: dict[str, Any]) -> None:
    try:
        size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError) as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Record data must be valid JSON.") from error
    if size > MAX_RECORD_DATA_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Record data exceeds the 64 KB limit.")


def _validate_owned_files(db: Session, client: ClientAccount, file_ids: list[str]) -> None:
    if len(file_ids) > 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A record can reference at most 10 files.")
    for file_id in file_ids:
        row = None
        try:
            row = db.get(DriveFile, uuid.UUID(file_id))
        except ValueError:
            pass
        if row is None:
            row = db.query(DriveFile).filter(DriveFile.drive_file_id == file_id).first()
        if row is None or row.is_deleted or row.client_folder != client.client_folder:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "One or more attached files were not found.")


def _get_scoped_record(
    db: Session,
    client: ClientAccount,
    area: str,
    record_id: str,
) -> ClientAreaRecord:
    try:
        record_uuid = uuid.UUID(record_id)
    except ValueError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found.") from error
    record = (
        db.query(ClientAreaRecord)
        .filter(
            ClientAreaRecord.id == record_uuid,
            ClientAreaRecord.client_folder == client.client_folder,
            ClientAreaRecord.area == area,
        )
        .first()
    )
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found.")
    return record


def _serialize(record: ClientAreaRecord) -> dict[str, Any]:
    return {
        "id": str(record.id),
        "area": record.area,
        "record_type": record.record_type,
        "status": record.status,
        "data": record.data or {},
        "created_at": record.created_at.isoformat() if record.created_at else "",
        "updated_at": record.updated_at.isoformat() if record.updated_at else "",
    }


@router.get("/{area}/records")
def list_client_area_records(
    area: str,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    records = (
        db.query(ClientAreaRecord)
        .filter(
            ClientAreaRecord.client_folder == client.client_folder,
            ClientAreaRecord.area == area,
        )
        .order_by(ClientAreaRecord.updated_at.desc(), ClientAreaRecord.created_at.desc())
        .all()
    )
    return [_serialize(record) for record in records]


@router.get("/staff/{area}/records")
def list_client_area_records_for_staff(
    area: str,
    client_folder: str = Query(..., min_length=1, max_length=255),
    limit: int = Query(200, ge=1, le=500),
    _staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    if area != "fibu":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client bookkeeping records not found.")

    query = db.query(ClientAreaRecord).filter(
        ClientAreaRecord.client_folder == client_folder,
        ClientAreaRecord.area == area,
        ClientAreaRecord.record_type.in_(("bank_account", "bookkeeping_submission")),
    )
    records = query.order_by(ClientAreaRecord.created_at.desc()).limit(limit).all()

    allowed_data_keys = {
        "account_id",
        "amount",
        "bank_name",
        "cash_method",
        "count",
        "custodian",
        "direction",
        "document_group",
        "drive_path",
        "file_id",
        "file_name",
        "label",
        "last4",
        "notes",
        "period",
    }
    results = []
    for record in records:
        data = record.data or {}
        results.append({
            "id": str(record.id),
            "record_type": record.record_type,
            "status": record.status,
            "data": {key: data[key] for key in allowed_data_keys if key in data},
            "created_at": record.created_at.isoformat() if record.created_at else "",
        })

    return {"client_folder": client_folder, "records": results}


@router.post("/{area}/records", status_code=status.HTTP_201_CREATED)
def create_client_area_record(
    area: str,
    request: ClientAreaRecordCreate,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    if area == "inv":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invoices are read-only for clients.")
    record_type = request.record_type.strip()
    if not record_type:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Record type is required.")
    file_ids = request.data.get("file_ids")
    if file_ids is not None:
        if not isinstance(file_ids, list) or not all(isinstance(item, str) for item in file_ids):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "file_ids must be an array of file IDs.")
        _validate_owned_files(db, client, file_ids)
    _validate_record_data(request.data)
    record = ClientAreaRecord(
        client_folder=client.client_folder,
        area=area,
        record_type=record_type,
        status=request.status,
        data=request.data,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return _serialize(record)


@router.patch("/{area}/records/{record_id}")
def update_client_area_draft(
    area: str,
    record_id: str,
    request: ClientAreaRecordUpdate,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    record = _get_scoped_record(db, client, area, record_id)
    if record.status != "draft":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only draft records can be edited.")
    file_ids = request.data.get("file_ids")
    if file_ids is not None:
        if not isinstance(file_ids, list) or not all(isinstance(item, str) for item in file_ids):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "file_ids must be an array of file IDs.")
        _validate_owned_files(db, client, file_ids)
    _validate_record_data(request.data)
    record.data = request.data
    db.commit()
    db.refresh(record)
    return _serialize(record)


@router.delete("/{area}/records/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_client_area_draft(
    area: str,
    record_id: str,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    record = _get_scoped_record(db, client, area, record_id)
    if record.status != "draft":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only draft records can be deleted.")
    db.delete(record)
    db.commit()


@router.post("/{area}/records/{record_id}/reply")
def reply_to_client_area_query(
    area: str,
    record_id: str,
    request: ClientAreaReply,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    record = _get_scoped_record(db, client, area, record_id)
    if record.status != "needs_information":
        raise HTTPException(status.HTTP_409_CONFLICT, "This record has no open FinTax query.")
    text = request.text.strip()
    if not text and not request.file_ids:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A reply or attachment is required.")
    _validate_owned_files(db, client, request.file_ids)
    data = dict(record.data or {})
    replies = list(data.get("client_replies") or [])
    replies.append({
        "text": text,
        "file_ids": request.file_ids,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    data["client_replies"] = replies
    _validate_record_data(data)
    record.data = data
    db.commit()
    db.refresh(record)
    return _serialize(record)


@router.post("/{area}/records/{record_id}/paid")
def mark_client_area_record_paid(
    area: str,
    record_id: str,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    record = _get_scoped_record(db, client, area, record_id)
    data = dict(record.data or {})
    if data.get("is_assessment") is not True:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only assessments can be marked as paid.")
    try:
        amount = Decimal(str(data.get("amount", "0")))
    except (InvalidOperation, ValueError):
        amount = Decimal("0")
    if amount <= 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "This assessment has no payable amount.")
    data["client_paid_marked"] = True
    data["client_paid_marked_at"] = datetime.now(timezone.utc).isoformat()
    _validate_record_data(data)
    record.data = data
    db.commit()
    db.refresh(record)
    return _serialize(record)


@router.patch("/staff/{area}/records/{record_id}")
def update_client_area_record_by_staff(
    area: str,
    record_id: str,
    request: ClientAreaStaffUpdate,
    _staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    try:
        record_uuid = uuid.UUID(record_id)
    except ValueError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found.") from error
    record = (
        db.query(ClientAreaRecord)
        .filter(ClientAreaRecord.id == record_uuid, ClientAreaRecord.area == area)
        .first()
    )
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found.")
    data = dict(record.data or {})
    updates = request.model_dump(exclude_unset=True)
    record.status = updates.pop("status")
    data.update(updates)
    _validate_record_data(data)
    record.data = data
    db.commit()
    db.refresh(record)
    return _serialize(record)
