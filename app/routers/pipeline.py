import uuid
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Security, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import decode_token, security
from app.database import get_db
from app.drive_service import drive
from app.models import (
    Booking,
    BookingAudit,
    ClientAccountOverride,
    ClientAccountingSettings,
    ClientAccount,
    DriveFile,
    ExtractedDocument,
    Skr03Account,
    StaffAccount,
)
from app.services.accounting.anthropic_pipeline import map_document, process_document
from app.services.accounting.pipeline import (
    sync_ocr_json_records,
    validate_account_mapping,
)
from app.services.accounting.datev_batch_exporter import (
    DatevSchemaNotVerified,
    create_datev_batch,
)
from app.services.accounting.monthly_batches import (
    collect_monthly_batch,
    submit_monthly_classification,
)

router = APIRouter(prefix="/api", tags=["accounting-pipeline"])
STAFF_ROLES = {"admin", "staff", "advisor", "manager"}


def require_staff(
    credentials: HTTPAuthorizationCredentials | None = Security(security),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Staff authentication is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    claims = decode_token(credentials.credentials)
    if not claims or claims.get("role") not in STAFF_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Staff access is required.")
    subject = str(claims.get("sub") or "")
    if subject.startswith("staff:"):
        try:
            staff_id = uuid.UUID(subject.removeprefix("staff:"))
        except ValueError as error:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Staff account is invalid.") from error
        account = db.get(StaffAccount, staff_id)
        if (
            account is None
            or not account.is_active
            or account.role != claims.get("role")
            or account.username != claims.get("username")
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Staff account is inactive or invalid.")
    return claims


class BookingCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    debit_account: str | None = Field(default=None, pattern=r"^\d{4,5}$")
    credit_account: str | None = Field(default=None, pattern=r"^\d{4,5}$")
    tax_code: str | None = Field(default=None, max_length=10)
    text: str | None = Field(default=None, max_length=60)


class ExportRequest(BaseModel):
    client_id: uuid.UUID
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)


class MonthlyBatchRequest(BaseModel):
    client_id: uuid.UUID
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)


class ClientAccountingSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    legal_form: str = Field(pattern=r"^(einzelunternehmen|ug_gmbh)$")
    accounting_basis: str = Field(pattern=r"^(balance_sheet|cash_basis)$")
    consultant_number: str | None = Field(default=None, pattern=r"^\d{1,7}$")
    datev_client_number: str | None = Field(default=None, pattern=r"^\d{1,5}$")
    fiscal_year_start: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    bank_account_nr: str | None = Field(default=None, pattern=r"^\d{4}$")
    tax_code_by_vat_rate: dict[str, str] | None = None
    export_enabled: bool = False


class ClientAccountOverrideInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    custom_name: str | None = Field(default=None, max_length=255)
    disabled: bool = False


def _client_settings(db: Session, client_id: uuid.UUID | None):
    if client_id is None:
        return None
    return db.get(ClientAccountingSettings, client_id)


def _client_settings_payload(row: ClientAccountingSettings) -> dict[str, Any]:
    return {
        "client_id": str(row.client_id),
        "legal_form": row.legal_form,
        "accounting_basis": row.accounting_basis,
        "consultant_number": row.consultant_number,
        "datev_client_number": row.datev_client_number,
        "fiscal_year_start": row.fiscal_year_start,
        "bank_account_nr": row.bank_account_nr,
        "tax_code_by_vat_rate": row.tax_code_by_vat_rate,
        "export_enabled": row.export_enabled,
    }


@router.get("/clients/{client_id}/accounting-settings")
def get_client_accounting_settings(
    client_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    row = _client_settings(db, client_id)
    if row is None:
        raise HTTPException(404, "Client accounting settings have not been configured.")
    return _client_settings_payload(row)


@router.put("/clients/{client_id}/accounting-settings")
def put_client_accounting_settings(
    client_id: uuid.UUID,
    values: ClientAccountingSettingsInput,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    if db.get(ClientAccount, client_id) is None:
        raise HTTPException(404, "Client not found.")
    row = _client_settings(db, client_id)
    if row is None:
        row = ClientAccountingSettings(client_id=client_id)
        db.add(row)
    for key, value in values.model_dump().items():
        setattr(row, key, value)
    db.commit()
    db.refresh(row)
    return _client_settings_payload(row)


@router.get("/clients/{client_id}/account-overrides")
def list_client_account_overrides(
    client_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    if db.get(ClientAccount, client_id) is None:
        raise HTTPException(404, "Client not found.")
    rows = (
        db.query(ClientAccountOverride)
        .filter(ClientAccountOverride.client_id == client_id)
        .order_by(ClientAccountOverride.account_nr)
        .all()
    )
    return [
        {
            "account_nr": row.account_nr,
            "custom_name": row.custom_name,
            "disabled": row.disabled,
        }
        for row in rows
    ]


@router.put("/clients/{client_id}/account-overrides/{account_nr}")
def put_client_account_override(
    client_id: uuid.UUID,
    account_nr: str,
    values: ClientAccountOverrideInput,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    if db.get(ClientAccount, client_id) is None:
        raise HTTPException(404, "Client not found.")
    if db.get(Skr03Account, account_nr) is None:
        raise HTTPException(404, "Account is not in the SKR03 catalog.")
    row = (
        db.query(ClientAccountOverride)
        .filter(
            ClientAccountOverride.client_id == client_id,
            ClientAccountOverride.account_nr == account_nr,
        )
        .first()
    )
    if row is None:
        row = ClientAccountOverride(client_id=client_id, account_nr=account_nr)
        db.add(row)
    row.custom_name = values.custom_name
    row.disabled = values.disabled
    db.commit()
    return {
        "account_nr": row.account_nr,
        "custom_name": row.custom_name,
        "disabled": row.disabled,
    }


def _booking_payload(db: Session, booking: Booking) -> dict[str, Any]:
    document = db.get(ExtractedDocument, booking.document_id)
    source = db.get(DriveFile, document.source_drive_file_id) if document else None
    return {
        "id": str(booking.id),
        "document_id": str(booking.document_id),
        "source_filename": source.filename if source else None,
        "client_id": str(booking.client_id) if booking.client_id else None,
        "year": booking.year,
        "month": booking.month,
        "booking_date": booking.booking_date.date().isoformat(),
        "document_date": booking.document_date.date().isoformat() if booking.document_date else None,
        "document_ref": booking.document_ref,
        "debit_account": booking.debit_account,
        "credit_account": booking.credit_account,
        "tax_code": booking.tax_code,
        "net": str(booking.net),
        "vat": str(booking.vat),
        "gross": str(booking.gross),
        "currency": booking.currency,
        "text": booking.text,
        "confidence": str(booking.confidence) if booking.confidence is not None else None,
        "status": booking.status,
        "review_reasons": booking.review_reasons or [],
    }


def _validate_booking(db: Session, booking: Booking) -> list[str]:
    client_settings = _client_settings(db, booking.client_id)
    if client_settings is None:
        return ["Client accounting settings must be configured before approval."]
    if not client_settings.legal_form or not client_settings.accounting_basis:
        return ["Client legal form and accounting basis must be configured before approval."]
    document = db.get(ExtractedDocument, booking.document_id)
    return validate_account_mapping(
        db,
        debit_account=booking.debit_account,
        credit_account=booking.credit_account,
        tax_code=booking.tax_code,
        net=Decimal(booking.net),
        vat=Decimal(booking.vat),
        gross=Decimal(booking.gross),
        legal_form=client_settings.legal_form,
        tax_code_by_vat_rate=client_settings.tax_code_by_vat_rate,
        client_id=booking.client_id,
        balance_sheet_client=client_settings.accounting_basis == "balance_sheet",
        client_folder=booking.client_folder,
        doc_type=document.doc_type if document else None,
    )


@router.post("/pipeline/ocr-sync")
def sync_ocr_records(
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    return {"imported": sync_ocr_json_records(db)}


@router.post("/pipeline/monthly-batches")
def submit_monthly_batch(
    request: MonthlyBatchRequest,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    try:
        run = submit_monthly_classification(
            db,
            client_id=request.client_id,
            year=request.year,
            month=request.month,
        )
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(503, str(error)) from error
    return {
        "run_id": str(run.id),
        "anthropic_batch_id": run.anthropic_batch_id,
        "stage": run.stage,
        "status": run.status,
        "document_count": len(run.document_ids),
    }


@router.get("/pipeline/monthly-batches/{run_id}")
def poll_monthly_batch(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    try:
        return collect_monthly_batch(db, run_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(502, str(error)) from error


@router.get("/pipeline/documents")
def list_pipeline_documents(
    status_filter: str | None = Query(None, alias="status"),
    client_folder: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    query = db.query(ExtractedDocument)
    if status_filter:
        query = query.filter(ExtractedDocument.status == status_filter)
    if client_folder:
        query = query.filter(ExtractedDocument.client_folder == client_folder)
    documents = query.order_by(ExtractedDocument.created_at.desc()).limit(limit).all()
    return [
        {
            "id": str(document.id),
            "source_drive_file_id": str(document.source_drive_file_id),
            "client_folder": document.client_folder,
            "year": document.year,
            "month": document.month,
            "doc_type": document.doc_type,
            "status": document.status,
            "confidence": str(document.confidence) if document.confidence is not None else None,
            "error_message": document.error_message,
        }
        for document in documents
    ]


@router.post("/pipeline/documents/{document_id}/process")
def process_pipeline_document(
    document_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    try:
        document = process_document(db, document_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error
    return {
        "id": str(document.id),
        "status": document.status,
        "doc_type": document.doc_type,
        "error_message": document.error_message,
    }


@router.post("/pipeline/documents/{document_id}/map")
def map_pipeline_document(
    document_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    document = db.get(ExtractedDocument, document_id)
    if document is None:
        raise HTTPException(404, "Extracted document was not found.")
    if not document.extraction_payload:
        raise HTTPException(409, "Run document extraction before account mapping.")
    mapped = map_document(db, document)
    return {
        "id": str(mapped.id),
        "status": mapped.status,
        "error_message": mapped.error_message,
    }


@router.get("/bookings")
def list_bookings(
    status_filter: str = Query("needs_review", alias="status"),
    client_id: uuid.UUID | None = None,
    year: int | None = Query(None, ge=2000, le=2100),
    month: int | None = Query(None, ge=1, le=12),
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    query = db.query(Booking).filter(Booking.status == status_filter)
    if client_id:
        query = query.filter(Booking.client_id == client_id)
    if year is not None:
        query = query.filter(Booking.year == year)
    if month is not None:
        query = query.filter(Booking.month == month)
    return [_booking_payload(db, booking) for booking in query.order_by(Booking.booking_date).limit(500)]


@router.patch("/bookings/{booking_id}")
def correct_booking(
    booking_id: uuid.UUID,
    correction: BookingCorrection,
    db: Session = Depends(get_db),
    claims: dict[str, Any] = Depends(require_staff),
):
    booking = db.get(Booking, booking_id)
    if booking is None:
        raise HTTPException(404, "Booking not found.")
    if booking.status == "exported":
        raise HTTPException(409, "Exported bookings cannot be edited.")
    changes = correction.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "Provide at least one booking field to correct.")
    before = {key: getattr(booking, key) for key in changes}
    for key, value in changes.items():
        setattr(booking, key, value)
    issues = _validate_booking(db, booking)
    if issues:
        db.rollback()
        raise HTTPException(422, {"message": "Booking correction failed validation.", "reasons": issues})

    db.add(
        BookingAudit(
            booking_id=booking.id,
            actor=str(claims.get("username") or claims.get("sub") or "staff"),
            action="corrected",
            before={key: str(value) if value is not None else None for key, value in before.items()},
            after={key: getattr(booking, key) for key in changes},
        )
    )
    db.commit()
    db.refresh(booking)
    from app.ws_events import publish_event
    publish_event("booking_updated", client_folder=booking.client_folder)
    return _booking_payload(db, booking)


@router.post("/bookings/{booking_id}/approve")
def approve_booking(
    booking_id: uuid.UUID,
    db: Session = Depends(get_db),
    claims: dict[str, Any] = Depends(require_staff),
):
    booking = db.get(Booking, booking_id)
    if booking is None:
        raise HTTPException(404, "Booking not found.")
    if booking.status not in {"needs_review", "mapped"}:
        raise HTTPException(409, f"Booking cannot be approved from status {booking.status}.")
    issues = _validate_booking(db, booking)
    if issues:
        raise HTTPException(422, {"message": "Booking is not valid for approval.", "reasons": issues})

    booking.status = "ready_for_export"
    if booking.counterparty_id:
        from app.models import Counterparty
        from app.services.accounting.rules_engine import save_confirmed_rule
        cp = db.get(Counterparty, booking.counterparty_id)
        if cp is not None:
            save_confirmed_rule(
                db,
                client_id=booking.client_id,
                counterparty_name=cp.display_name,
                debit_account=booking.debit_account,
                credit_account=booking.credit_account,
                tax_code=booking.tax_code or "",
            )
    db.add(
        BookingAudit(
            booking_id=booking.id,
            actor=str(claims.get("username") or claims.get("sub") or "staff"),
            action="approved",
            before={"status": "needs_review"},
            after={"status": "ready_for_export"},
        )
    )
    db.commit()
    db.refresh(booking)
    from app.ws_events import publish_event
    publish_event("booking_updated", client_folder=booking.client_folder)
    return _booking_payload(db, booking)


@router.post("/exports")
def create_export_batch(
    request: ExportRequest,
    db: Session = Depends(get_db),
    _: dict[str, Any] = Depends(require_staff),
):
    try:
        return create_datev_batch(
            db,
            client_id=request.client_id,
            year=request.year,
            month=request.month,
            drive_service=drive,
        )
    except DatevSchemaNotVerified as error:
        raise HTTPException(503, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(502, str(error)) from error
