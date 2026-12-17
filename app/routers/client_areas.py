import json
import re
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_current_client
from app.database import get_db
from app.models import (
    ClientAccount,
    ClientAreaRecord,
    DriveFile,
    MoneyAccount,
    MoneyAlert,
    MoneyMatch,
    MoneyDocument,
    MoneyStatement,
    MoneyTransaction,
)
from app.routers.pipeline import require_staff
from app.services.money_tracking_service import normalize_iban, run_reconciliation_checks, to_cents, validate_iban_mod97
from app.ws_events import publish_event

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
    status: Literal["draft", "submitted"] | None = None


class ClientAreaReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(default="", max_length=4000)
    file_ids: list[str] = Field(default_factory=list, max_length=10)


class ClientAreaActionReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction_id: str | None = Field(default=None, min_length=1, max_length=64)
    statement_id: str | None = Field(default=None, min_length=1, max_length=64)
    answer: Literal["receipt_will_follow", "no_receipt_available", "comment"]
    comment: str | None = Field(default=None, max_length=4000)


class ClientAreaStaffUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["submitted", "in_review", "needs_information", "approved", "rejected", "done"]
    query_text: str | None = Field(default=None, max_length=4000)
    fintax_reply: str | None = Field(default=None, max_length=4000)
    is_assessment: bool | None = None
    assessment_checked: bool | None = None
    data: dict[str, Any] | None = None


class ClientAreaStaffCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_folder: str = Field(min_length=1, max_length=255)
    record_type: str = Field(default="company_details", min_length=1, max_length=100)
    status: Literal["draft", "submitted", "in_review", "needs_information", "approved", "done"] = "submitted"
    data: dict[str, Any] = Field(default_factory=dict)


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


def _validate_cash_statement_import(data: dict[str, Any]) -> dict[str, Any] | None:
    if data.get("import_status") != "complete":
        return None

    month = str(data.get("period") or "")
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement imports need a valid YYYY-MM period.")
    if str(data.get("currency") or "EUR").upper() != "EUR":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement imports must be in EUR.")
    if not str(data.get("source_file_id") or data.get("file_id") or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement imports need a source file.")
    if data.get("opening_balance") is None or data.get("closing_balance") is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement opening and closing balances are required.")

    try:
        opening_cents = to_cents(data.get("opening_balance"))
        closing_cents = to_cents(data.get("closing_balance"))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement balances must be valid amounts.") from error

    raw_transactions = data.get("transactions")
    if not isinstance(raw_transactions, list) or not raw_transactions or len(raw_transactions) > 500:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statements need between 1 and 500 transactions.")

    transactions: list[dict[str, Any]] = []
    total_in_cents = 0
    total_out_cents = 0
    for item in raw_transactions:
        if not isinstance(item, dict):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement transactions must be objects.")
        date = str(item.get("date") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement transaction dates must use YYYY-MM-DD.")
        try:
            parsed_date = datetime.strptime(date, "%Y-%m-%d")
        except ValueError as error:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement transaction dates must use YYYY-MM-DD.") from error
        if parsed_date.strftime("%Y-%m") != month:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement transaction dates must match the statement month.")
        direction = str(item.get("direction") or "").lower()
        if direction not in {"income", "expense"}:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement transaction direction must be income or expense.")
        description = str(item.get("description") or "").strip()[:500]
        if not description:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement transactions need a description.")
        try:
            amount_cents = to_cents(item.get("amount"))
        except (InvalidOperation, TypeError, ValueError) as error:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement transaction amounts must be valid.") from error
        if amount_cents <= 0:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash statement transaction amounts must be positive.")
        if direction == "income":
            total_in_cents += amount_cents
        else:
            total_out_cents += amount_cents
        transactions.append({
            "date": date,
            "description": description,
            "direction": direction,
            "amount_cents": amount_cents,
        })

    if abs(opening_cents + total_in_cents - total_out_cents - closing_cents) > 1:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Cash statement transactions do not reconcile with the opening and closing balances.",
        )
    return {
        "month": month,
        "opening_balance_cents": opening_cents,
        "closing_balance_cents": closing_cents,
        "total_in_cents": total_in_cents,
        "total_out_cents": total_out_cents,
        "transactions": transactions,
    }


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


def _get_owned_file(db: Session, client: ClientAccount, file_id: str) -> DriveFile:
    row = None
    try:
        row = db.get(DriveFile, uuid.UUID(file_id))
    except ValueError:
        pass
    if row is None:
        row = db.query(DriveFile).filter(DriveFile.drive_file_id == file_id).first()
    if row is None or row.is_deleted or row.client_folder != client.client_folder:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Uploaded file was not found.")
    return row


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


def _publish_area_change(record: ClientAreaRecord, action: str) -> None:
    publish_event(
        "client_area_updated",
        client_folder=record.client_folder,
        extra={"area": record.area, "record_type": record.record_type, "action": action},
    )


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
    client_folder: str | None = Query(None, min_length=1, max_length=255),
    limit: int = Query(200, ge=1, le=500),
    _staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    if area not in {"fibu", "lohn", "vert", "stamm", "post"}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client area records not found.")
    if area == "fibu" and not client_folder:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A client folder is required for bookkeeping records.")
    query = db.query(ClientAreaRecord).filter(ClientAreaRecord.area == area)
    if client_folder:
        query = query.filter(ClientAreaRecord.client_folder == client_folder)
    client_accounts: list[ClientAccount] = []
    if area in {"stamm", "post", "vert"}:
        client_accounts = (
            db.query(ClientAccount)
            .filter(ClientAccount.is_active.is_(True))
            .order_by(ClientAccount.company_name)
            .all()
        )
        query = query.filter(
            ClientAreaRecord.client_folder.in_({client.client_folder for client in client_accounts})
        )
    if area == "fibu":
        query = query.filter(
            ClientAreaRecord.record_type.in_(("bank_account", "bookkeeping_submission", "action_request"))
        )
    records = query.order_by(ClientAreaRecord.updated_at.desc(), ClientAreaRecord.created_at.desc()).limit(limit).all()
    if area in {"stamm", "post", "vert"}:
        clients = {client.client_folder: client.company_name for client in client_accounts}
        client_directory = [
            {
                "id": str(client.id),
                "client_folder": client.client_folder,
                "company_name": client.company_name,
                "username": client.username,
                "email": client.email or "",
                "country": client.country,
                "currency": client.currency,
                "created_at": client.created_at.isoformat() if client.created_at else "",
                "is_active": client.is_active,
            }
            for client in client_accounts
        ]
    else:
        clients = {
            client.client_folder: client.company_name
            for client in db.query(ClientAccount)
            .filter(ClientAccount.client_folder.in_({record.client_folder for record in records}))
            .all()
        } if records else {}
        client_directory = []

    statement_hash_by_file_id: dict[str, str] = {}
    statement_hashes_by_file_period: dict[tuple[str, str], set[str]] = defaultdict(set)
    if area == "fibu":
        statement_query = db.query(MoneyStatement).filter(MoneyStatement.client_id == client_folder)
        for statement in statement_query.all():
            if not statement.file_hash:
                continue
            statement_hash_by_file_id[statement.drive_file_id] = statement.file_hash
            statement_hashes_by_file_period[(statement.filename, statement.month)].add(statement.file_hash)

    allowed_data_keys = {
        "account_id",
        "amount",
        "bank_name",
        "cash_method",
        "count",
        "custodian",
        "date",
        "direction",
        "description",
        "document_group",
        "drive_path",
        "file_id",
        "file_name",
        "label",
        "last4",
        "money_account_id",
        "notes",
        "period",
        "source_document_group",
        "superseded_by_cash_statement_id",
    }
    results = []
    for record in records:
        data = record.data or {}
        visible_data = dict(data) if area in {"lohn", "vert", "stamm", "post"} or record.record_type == "action_request" else {
            key: data[key] for key in allowed_data_keys if key in data
        }
        file_id = str(data.get("file_id") or "")
        file_name = str(data.get("file_name") or "")
        period = str(data.get("period") or "")
        document_group = str(data.get("document_group") or "")
        content_hash = statement_hash_by_file_id.get(file_id) if area == "fibu" and document_group in {
            "bank_statement",
            "cash_statement",
        } else None
        if not content_hash and document_group in {"bank_statement", "cash_statement"}:
            matching_hashes = statement_hashes_by_file_period.get((file_name, period), set())
            if len(matching_hashes) == 1:
                content_hash = next(iter(matching_hashes))
        if content_hash:
            visible_data["file_hash"] = content_hash
        results.append({
            "id": str(record.id),
            "client_folder": record.client_folder,
            "company_name": clients.get(record.client_folder, record.client_folder),
            "record_type": record.record_type,
            "status": record.status,
            "data": visible_data,
            "created_at": record.created_at.isoformat() if record.created_at else "",
            "updated_at": record.updated_at.isoformat() if record.updated_at else "",
        })

    return {"client_folder": client_folder, "records": results, "clients": client_directory}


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
    record_data = dict(request.data)
    document_group = str(record_data.get("document_group") or "")
    is_ocr_cash_statement = (
        area == "fibu"
        and record_type == "bookkeeping_submission"
        and document_group == "cash_statement"
        and str(record_data.get("import_status") or "") in {"complete", "needs_review"}
    )
    cash_statement_import = (
        _validate_cash_statement_import(record_data)
        if is_ocr_cash_statement and str(record_data.get("import_status")) == "complete"
        else None
    )
    if cash_statement_import:
        source_file_id = str(record_data.get("source_file_id") or record_data.get("file_id") or "").strip()
        _get_owned_file(db, client, source_file_id)
        existing_import = (
            db.query(ClientAreaRecord)
            .filter(
                ClientAreaRecord.client_folder == client.client_folder,
                ClientAreaRecord.area == "fibu",
                ClientAreaRecord.record_type == "bookkeeping_submission",
            )
            .all()
        )
        for existing in existing_import:
            existing_data = existing.data or {}
            if (
                existing_data.get("document_group") == "cash_statement"
                and existing_data.get("import_status") == "complete"
                and str(existing_data.get("source_file_id") or existing_data.get("file_id") or "") == source_file_id
            ):
                return _serialize(existing)
    if area == "fibu" and record_type == "bank_account":
        iban = normalize_iban(str(record_data.get("iban") or ""))
        country = str(record_data.get("country") or iban[:2]).upper()
        valid, error = validate_iban_mod97(iban, expected_country=country or None)
        if not valid:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, error)
        money_account = (
            db.query(MoneyAccount)
            .filter(
                MoneyAccount.client_id == client.client_folder,
                MoneyAccount.type == "bank",
                MoneyAccount.iban == iban,
                MoneyAccount.active.is_(True),
            )
            .first()
        )
        existing_area_accounts = (
            db.query(ClientAreaRecord)
            .filter(
                ClientAreaRecord.client_folder == client.client_folder,
                ClientAreaRecord.area == "fibu",
                ClientAreaRecord.record_type == "bank_account",
            )
            .all()
        )
        if any(
            normalize_iban(str((row.data or {}).get("iban") or "")) == iban
            for row in existing_area_accounts
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "This IBAN is already registered.")
        if money_account is None:
            money_account = MoneyAccount(
                client_id=client.client_folder,
                type="bank",
                country=country,
                bank_name=str(record_data.get("bank_name") or "")[:120],
                bic=str(record_data.get("bic") or "")[:32],
                iban=iban,
                account_no=str(record_data.get("account_no") or "")[:80],
                currency=str(record_data.get("currency") or client.currency or "EUR")[:8].upper(),
            )
            db.add(money_account)
            db.flush()
        record_data["money_account_id"] = money_account.id

    money_document = None
    cash_entry_cents: int | None = None
    cash_entry_direction = ""
    cash_entry_month = ""
    cash_account: MoneyAccount | None = None
    if area == "fibu" and record_type == "bookkeeping_submission" and document_group == "cash_entry":
        cash_entry_month = str(record_data.get("period") or "")
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", cash_entry_month):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash entries need a valid YYYY-MM period.")
        cash_entry_direction = str(record_data.get("direction") or "").lower()
        if cash_entry_direction not in {"income", "expense"}:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash entry direction must be income or expense.")
        cash_entry_cents = abs(to_cents(record_data.get("amount")))
        if cash_entry_cents <= 0:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Cash entry amount must be greater than zero.")
        cash_account = (
            db.query(MoneyAccount)
            .filter(
                MoneyAccount.client_id == client.client_folder,
                MoneyAccount.type == "cash",
                MoneyAccount.cash_method == "Client app cash book",
                MoneyAccount.custodian == "Client app",
                MoneyAccount.active.is_(True),
            )
            .first()
        )
        if cash_account is None:
            cash_account = MoneyAccount(
                client_id=client.client_folder,
                type="cash",
                cash_method="Client app cash book",
                custodian="Client app",
                currency=(client.currency or "EUR").upper(),
            )
            db.add(cash_account)
            db.flush()
        record_data["money_account_id"] = cash_account.id

    if area == "fibu" and record_type == "bookkeeping_submission" and document_group in {
        "bank_statement",
        "cash_statement",
        "receipt",
        "cash_receipt",
        "z_report",
        "cash_book_page",
    }:
        file_id = str(record_data.get("file_id") or "")
        if file_id:
            drive_file = _get_owned_file(db, client, file_id)
            drive_file_id = str(drive_file.id)
            from app.services.money_tracking_service import ingest_bookkeeping_upload_to_money_tracking
            from app.services.paddle_ocr_service import get_all_ocr_records

            expected_iban = normalize_iban(str(record_data.get("account_iban") or record_data.get("expected_iban") or ""))
            expected_acc_id = str(record_data.get("money_account_id") or record_data.get("account_id") or "")
            if not expected_iban and expected_acc_id:
                acc_obj = db.get(MoneyAccount, expected_acc_id)
                if acc_obj and acc_obj.client_id == client.client_folder:
                    expected_iban = normalize_iban(acc_obj.iban or "")

            ocr_recs = get_all_ocr_records(client_folder=client.client_folder)
            matched_ocr = next(
                (r for r in ocr_recs if r.get("filename") == drive_file.filename),
                None,
            )
            doc_type_map = {
                "bank_statement": "Bank statement",
                "cash_statement": "Cash statement",
                "cash_receipt": "Cash receipt",
                "z_report": "Z-Report",
                "cash_book_page": "Paper cash book",
                "receipt": "Receipt",
            }
            possible_drive_ids = {x for x in (drive_file_id, str(drive_file.drive_file_id or "").strip()) if x}
            already_ingested_stmt = (
                db.query(MoneyStatement)
                .filter(
                    MoneyStatement.client_id == client.client_folder,
                    MoneyStatement.drive_file_id.in_(list(possible_drive_ids)),
                )
                .first()
            )
            already_ingested_doc = (
                db.query(MoneyDocument)
                .filter(
                    MoneyDocument.client_id == client.client_folder,
                    MoneyDocument.drive_file_id.in_(list(possible_drive_ids)),
                )
                .first()
            )
            already_ingested = already_ingested_stmt is not None or already_ingested_doc is not None
            if already_ingested_stmt is not None and document_group == "z_report" and already_ingested_stmt.type == "cash":
                already_ingested_stmt.cash_method = "Z Report"
                db.commit()
            if (
                not is_ocr_cash_statement
                and not already_ingested
                and (matched_ocr is not None or document_group not in {"bank_statement", "cash_statement"})
            ):
                ingest_res = ingest_bookkeeping_upload_to_money_tracking(
                    db,
                    client_id=client.client_folder,
                    file_bytes=b"",
                    filename=drive_file.filename,
                    ocr_record=matched_ocr,
                    document_type=doc_type_map.get(document_group, "Receipt"),
                    month=str(record_data.get("period") or ""),
                    file_url=f"/api/files/{drive_file_id}/content",
                    drive_file_id=drive_file_id,
                    uploaded_by=client.username,
                    expected_iban=expected_iban,
                    expected_account_id=expected_acc_id,
                    document_group=document_group,
                )
                if isinstance(ingest_res, dict) and ingest_res.get("status") == "iban_mismatch":
                    drive_file.is_deleted = True
                    db.commit()
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ingest_res)

    record = ClientAreaRecord(
        client_folder=client.client_folder,
        area=area,
        record_type=record_type,
        status=request.status,
        data=record_data,
    )
    db.add(record)
    if cash_entry_cents is not None and cash_account is not None:
        db.flush()
        statement = (
            db.query(MoneyStatement)
            .filter(
                MoneyStatement.client_id == client.client_folder,
                MoneyStatement.account_id == cash_account.id,
                MoneyStatement.month == cash_entry_month,
            )
            .first()
        )
        if statement is None:
            statement = MoneyStatement(
                client_id=client.client_folder,
                account_id=cash_account.id,
                type="cash",
                cash_method="Client app cash book",
                custodian="Client app",
                country="",
                currency=(client.currency or "EUR").upper(),
                month=cash_entry_month,
                opening_balance_cents=0,
                closing_balance_cents=0,
                total_in_cents=0,
                total_out_cents=0,
                balance_status="pending",
                source="manual",
                filename=f"Client cash entries - {cash_entry_month}",
                status="Received",
            )
            db.add(statement)
            db.flush()
        entry_date = str(record_data.get("date") or "")
        try:
            datetime.strptime(entry_date, "%Y-%m-%d")
        except ValueError:
            entry_date = record.created_at.date().isoformat() if record.created_at else ""
        db.add(
            MoneyTransaction(
                statement_id=statement.id,
                client_id=client.client_folder,
                date=entry_date,
                description=str(record_data.get("description") or record_data.get("notes") or "Cash entry")[:500],
                amount_in_cents=cash_entry_cents if cash_entry_direction == "income" else 0,
                amount_out_cents=cash_entry_cents if cash_entry_direction == "expense" else 0,
                currency=statement.currency,
                note=f"Client cash entry {record.id}",
            )
        )
        db.flush()
        transactions = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == statement.id).all()
        statement.total_in_cents = sum(item.amount_in_cents for item in transactions)
        statement.total_out_cents = sum(item.amount_out_cents for item in transactions)
        statement.closing_balance_cents = (
            statement.opening_balance_cents + statement.total_in_cents - statement.total_out_cents
        )

    if cash_statement_import:
        db.flush()
        source_file_id = str(record_data.get("source_file_id") or record_data.get("file_id") or "").strip()
        source_file = _get_owned_file(db, client, source_file_id)
        statement_month = cash_statement_import["month"]
        cash_account = (
            db.query(MoneyAccount)
            .filter(
                MoneyAccount.client_id == client.client_folder,
                MoneyAccount.type == "cash",
                MoneyAccount.cash_method == "Client app cash book",
                MoneyAccount.custodian == "Client app",
                MoneyAccount.active.is_(True),
            )
            .first()
        )
        if cash_account is None:
            cash_account = MoneyAccount(
                client_id=client.client_folder,
                type="cash",
                cash_method="Client app cash book",
                custodian="Client app",
                currency="EUR",
            )
            db.add(cash_account)
            db.flush()

        statement = (
            db.query(MoneyStatement)
            .filter(
                MoneyStatement.client_id == client.client_folder,
                MoneyStatement.account_id == cash_account.id,
                MoneyStatement.month == statement_month,
                MoneyStatement.type == "cash",
            )
            .first()
        )
        if statement is None:
            statement = MoneyStatement(
                client_id=client.client_folder,
                account_id=cash_account.id,
                type="cash",
                cash_method="Client app cash book",
                custodian="Client app",
                country="",
                currency="EUR",
                month=statement_month,
                opening_balance_cents=cash_statement_import["opening_balance_cents"],
                closing_balance_cents=cash_statement_import["closing_balance_cents"],
                total_in_cents=0,
                total_out_cents=0,
                balance_status="matched",
                balance_diff_cents=0,
                source="ocr",
                filename=source_file.filename,
                drive_file_id=source_file_id,
                file_url=f"/api/files/{source_file_id}/content",
                status="Received",
            )
            db.add(statement)
            db.flush()

        source_file_ids = {
            source_file_id,
            str(source_file.drive_file_id or "").strip(),
        } - {""}
        stale_documents = [
            document
            for document in db.query(MoneyDocument)
            .filter(MoneyDocument.client_id == client.client_folder)
            .all()
            if document.drive_file_id in source_file_ids
        ]
        for document in stale_documents:
            db.query(MoneyMatch).filter(MoneyMatch.document_id == document.id).delete(
                synchronize_session=False
            )
            db.delete(document)

        legacy_records = (
            db.query(ClientAreaRecord)
            .filter(
                ClientAreaRecord.client_folder == client.client_folder,
                ClientAreaRecord.area == "fibu",
                ClientAreaRecord.record_type == "bookkeeping_submission",
            )
            .all()
        )
        for legacy_record in legacy_records:
            legacy_data = dict(legacy_record.data or {})
            legacy_group = str(legacy_data.get("document_group") or "")
            same_file = str(legacy_data.get("source_file_id") or legacy_data.get("file_id") or "") == source_file_id
            is_legacy_ocr_entry = legacy_group == "cash_entry" and legacy_data.get("source_type") == "receipt_ocr"
            is_source_receipt = legacy_group == "cash_receipt" and same_file
            if not same_file or not (is_legacy_ocr_entry or is_source_receipt):
                continue
            if legacy_data.get("superseded_by_cash_statement_id"):
                continue
            legacy_data["superseded_by_cash_statement_id"] = str(record.id)
            legacy_record.data = legacy_data
            if is_legacy_ocr_entry:
                linked_transactions = (
                    db.query(MoneyTransaction)
                    .filter(
                        MoneyTransaction.client_id == client.client_folder,
                        MoneyTransaction.note == f"Client cash entry {legacy_record.id}",
                    )
                    .all()
                )
                for transaction in linked_transactions:
                    db.query(MoneyMatch).filter(MoneyMatch.transaction_id == transaction.id).delete(
                        synchronize_session=False
                    )
                    db.query(MoneyAlert).filter(MoneyAlert.transaction_id == transaction.id).delete(
                        synchronize_session=False
                    )
                    db.delete(transaction)
        db.flush()

        def transaction_key(date: str, amount_in: int, amount_out: int) -> tuple[str, int, int]:
            return date, amount_in, amount_out

        existing_transactions = (
            db.query(MoneyTransaction)
            .filter(MoneyTransaction.statement_id == statement.id)
            .all()
        )
        existing_keys: dict[tuple[str, int, int], int] = {}
        for transaction in existing_transactions:
            key = transaction_key(
                transaction.date,
                transaction.amount_in_cents,
                transaction.amount_out_cents,
            )
            existing_keys[key] = existing_keys.get(key, 0) + 1
        for transaction in cash_statement_import["transactions"]:
            amount_in = transaction["amount_cents"] if transaction["direction"] == "income" else 0
            amount_out = transaction["amount_cents"] if transaction["direction"] == "expense" else 0
            key = transaction_key(transaction["date"], amount_in, amount_out)
            duplicate_count = existing_keys.get(key, 0)
            if duplicate_count:
                existing_keys[key] = duplicate_count - 1
                continue
            db.add(
                MoneyTransaction(
                    statement_id=statement.id,
                    client_id=client.client_folder,
                    date=transaction["date"],
                    description=transaction["description"],
                    amount_in_cents=amount_in,
                    amount_out_cents=amount_out,
                    currency="EUR",
                    note=f"Client cash statement {record.id}",
                )
            )
        statement.opening_balance_cents = cash_statement_import["opening_balance_cents"]
        statement.cash_method = "Client app cash book"
        statement.custodian = "Client app"
        statement.currency = "EUR"
        statement.month = statement_month
        statement.filename = source_file.filename
        statement.drive_file_id = source_file_id
        statement.file_url = f"/api/files/{source_file_id}/content"
        statement.source = "ocr"
        statement.status = "Received"
        statement.balance_status = "matched"
        statement.balance_diff_cents = 0
        db.flush()
        statement_transactions = (
            db.query(MoneyTransaction)
            .filter(MoneyTransaction.statement_id == statement.id)
            .all()
        )
        statement.total_in_cents = sum(item.amount_in_cents for item in statement_transactions)
        statement.total_out_cents = sum(item.amount_out_cents for item in statement_transactions)
        statement.closing_balance_cents = (
            statement.opening_balance_cents + statement.total_in_cents - statement.total_out_cents
        )

    db.commit()
    db.refresh(record)
    if money_document is not None:
        run_reconciliation_checks(db, client.client_folder, month=money_document.month or None)
    if cash_entry_cents is not None:
        run_reconciliation_checks(db, client.client_folder, month=cash_entry_month)
    if cash_statement_import:
        run_reconciliation_checks(db, client.client_folder, month=cash_statement_import["month"])
    _publish_area_change(record, "create")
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
    if request.status is not None:
        record.status = request.status
    db.commit()
    db.refresh(record)
    _publish_area_change(record, "update")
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
    client_folder = record.client_folder
    record_type = record.record_type

    if record_type == "bookkeeping_submission":
        from app.models import DriveFile, MoneyDocument, MoneyMatch, MoneyStatement, MoneyTransaction
        from app.services.money_tracking_service import run_reconciliation_checks

        file_id = str(record_data.get("file_id") or "").strip()
        file_name = str(record_data.get("file_name") or "").strip()

        stmt_q = db.query(MoneyStatement).filter(MoneyStatement.client_id == client_folder)
        stmts = [
            s for s in stmt_q.all()
            if (file_id and (s.drive_file_id == file_id or s.id == file_id))
            or (file_name and s.filename == file_name)
        ]
        for s in stmts:
            tx_ids = [t.id for t in db.query(MoneyTransaction.id).filter(MoneyTransaction.statement_id == s.id).all()]
            if tx_ids:
                db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(tx_ids)).delete(synchronize_session=False)
                db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(tx_ids)).delete(synchronize_session=False)
            db.delete(s)

        doc_q = db.query(MoneyDocument).filter(MoneyDocument.client_id == client_folder)
        docs_to_del = [
            d for d in doc_q.all()
            if (file_id and (d.drive_file_id == file_id or d.id == file_id))
            or (file_name and (d.filename == file_name or d.filename.startswith(f"{file_name} (p.")))
        ]
        for d in docs_to_del:
            db.query(MoneyMatch).filter(MoneyMatch.document_id == d.id).delete(synchronize_session=False)
            db.delete(d)

        # Clean up typed cash_entry transactions linked via note = "Client cash entry <id>"
        entry_note = f"Client cash entry {record.id}"
        entry_txs = (
            db.query(MoneyTransaction)
            .filter(
                MoneyTransaction.client_id == client_folder,
                MoneyTransaction.note == entry_note,
            )
            .all()
        )
        affected_stmt_ids = {t.statement_id for t in entry_txs if t.statement_id}
        for t in entry_txs:
            db.query(MoneyMatch).filter(MoneyMatch.transaction_id == t.id).delete(synchronize_session=False)
            db.delete(t)
        db.flush()
        for sid in affected_stmt_ids:
            parent_stmt = db.get(MoneyStatement, sid)
            if parent_stmt is None:
                continue
            remaining = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == sid).all()
            if not remaining and parent_stmt.source == "manual":
                db.delete(parent_stmt)
            else:
                parent_stmt.total_in_cents = sum(item.amount_in_cents for item in remaining)
                parent_stmt.total_out_cents = sum(item.amount_out_cents for item in remaining)
                parent_stmt.closing_balance_cents = parent_stmt.total_in_cents - parent_stmt.total_out_cents

    db.delete(record)
    db.commit()
    if record_type == "bookkeeping_submission":
        try:
            from app.services.money_tracking_service import run_reconciliation_checks
            run_reconciliation_checks(db, client_folder)
        except Exception:
            pass
        try:
            from app.services.paddle_ocr_service import delete_ocr_records
            fn = str(record_data.get("file_name") or "").strip()
            if fn:
                delete_ocr_records(client_folder=client_folder, filename=fn)
        except Exception:
            pass
        publish_event("money_tracking_updated", client_folder=client_folder)
        publish_event("files_updated", client_folder=client_folder)
    publish_event(
        "client_area_updated",
        client_folder=client_folder,
        extra={"area": area, "record_type": record_type, "action": "delete"},
    )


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
    record.status = "submitted"
    db.commit()
    db.refresh(record)
    _publish_area_change(record, "reply")
    return _serialize(record)


@router.post("/{area}/records/{record_id}/action-reply")
def reply_to_client_area_action_request(
    area: str,
    record_id: str,
    request: ClientAreaActionReply,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    if area != "fibu":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Action request not found.")
    if bool(request.transaction_id) == bool(request.statement_id):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Provide exactly one transaction_id or statement_id.",
        )
    if request.answer == "comment" and not (request.comment or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A comment is required.")

    record = _get_scoped_record(db, client, area, record_id)
    if record.record_type != "action_request" or record.status != "needs_information":
        raise HTTPException(status.HTTP_409_CONFLICT, "This action request is no longer open.")

    data = dict(record.data or {})
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise HTTPException(status.HTTP_409_CONFLICT, "This action request has no items.")
    matches = [
        item
        for item in raw_items
        if isinstance(item, dict)
        and (
            (request.transaction_id and str(item.get("transaction_id") or "") == request.transaction_id)
            or (request.statement_id and str(item.get("statement_id") or "") == request.statement_id)
        )
    ]
    if len(matches) != 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Action request item not found.")
    if matches[0].get("resolved"):
        raise HTTPException(status.HTTP_409_CONFLICT, "This action request item is already resolved.")

    matches[0]["client_response"] = {
        "answer": request.answer,
        "comment": (request.comment or "").strip(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    data["items"] = raw_items
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    _validate_record_data(data)
    record.data = data
    db.commit()
    db.refresh(record)
    _publish_area_change(record, "action_reply")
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
    _publish_area_change(record, "paid")
    return _serialize(record)


@router.post("/staff/{area}/records", status_code=status.HTTP_201_CREATED)
def create_client_area_record_by_staff(
    area: str,
    request: ClientAreaStaffCreate,
    _staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    client_account = (
        db.query(ClientAccount)
        .filter(ClientAccount.client_folder == request.client_folder)
        .first()
    )
    if client_account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client account not found.")
    data = dict(request.data or {})
    _validate_record_data(data)
    record = ClientAreaRecord(
        client_folder=request.client_folder,
        area=area,
        record_type=request.record_type,
        status=request.status,
        data=data,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    _publish_area_change(record, "staff_create")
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
    data_updates = updates.pop("data", None)
    if data_updates is not None:
        data.update(data_updates)
    data.update(updates)
    _validate_record_data(data)
    record.data = data
    db.commit()
    db.refresh(record)
    _publish_area_change(record, "staff_update")
    return _serialize(record)


@router.delete("/staff/{area}/records/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_client_area_record_by_staff(
    area: str,
    record_id: str,
    _staff: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
):
    _validate_area(area)
    if area != "fibu":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client bookkeeping record not found.")
    try:
        record_uuid = uuid.UUID(record_id)
    except ValueError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found.") from error
    record = (
        db.query(ClientAreaRecord)
        .filter(
            ClientAreaRecord.id == record_uuid,
            ClientAreaRecord.area == area,
        )
        .first()
    )
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found.")

    record_data = dict(record.data or {})
    if record.record_type == "bank_account":
        account_id = str(record_data.get("money_account_id") or "")
        account = (
            db.query(MoneyAccount)
            .filter(
                MoneyAccount.id == account_id,
                MoneyAccount.client_id == record.client_folder,
            )
            .first()
        )
        if account is not None:
            account.active = False

    client_folder = record.client_folder
    record_type = record.record_type

    if record_type == "bookkeeping_submission":
        from app.models import DriveFile, MoneyDocument, MoneyMatch, MoneyStatement, MoneyTransaction
        from app.services.money_tracking_service import run_reconciliation_checks

        file_id = str(record_data.get("file_id") or "").strip()
        file_name = str(record_data.get("file_name") or "").strip()

        stmt_q = db.query(MoneyStatement).filter(MoneyStatement.client_id == client_folder)
        stmts = [
            s for s in stmt_q.all()
            if (file_id and (s.drive_file_id == file_id or s.id == file_id))
            or (file_name and s.filename == file_name)
        ]
        for s in stmts:
            tx_ids = [t.id for t in db.query(MoneyTransaction.id).filter(MoneyTransaction.statement_id == s.id).all()]
            if tx_ids:
                db.query(MoneyMatch).filter(MoneyMatch.transaction_id.in_(tx_ids)).delete(synchronize_session=False)
                db.query(MoneyTransaction).filter(MoneyTransaction.id.in_(tx_ids)).delete(synchronize_session=False)
            db.delete(s)

        doc_q = db.query(MoneyDocument).filter(MoneyDocument.client_id == client_folder)
        docs_to_del = [
            d for d in doc_q.all()
            if (file_id and (d.drive_file_id == file_id or d.id == file_id))
            or (file_name and (d.filename == file_name or d.filename.startswith(f"{file_name} (p.")))
        ]
        for d in docs_to_del:
            db.query(MoneyMatch).filter(MoneyMatch.document_id == d.id).delete(synchronize_session=False)
            db.delete(d)

        # Clean up typed cash_entry transactions linked via note = "Client cash entry <id>"
        entry_note = f"Client cash entry {record.id}"
        entry_txs = (
            db.query(MoneyTransaction)
            .filter(
                MoneyTransaction.client_id == client_folder,
                MoneyTransaction.note == entry_note,
            )
            .all()
        )
        affected_stmt_ids = {t.statement_id for t in entry_txs if t.statement_id}
        for t in entry_txs:
            db.query(MoneyMatch).filter(MoneyMatch.transaction_id == t.id).delete(synchronize_session=False)
            db.delete(t)
        db.flush()
        for sid in affected_stmt_ids:
            parent_stmt = db.get(MoneyStatement, sid)
            if parent_stmt is None:
                continue
            remaining = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == sid).all()
            if not remaining and parent_stmt.source == "manual":
                db.delete(parent_stmt)
            else:
                parent_stmt.total_in_cents = sum(item.amount_in_cents for item in remaining)
                parent_stmt.total_out_cents = sum(item.amount_out_cents for item in remaining)
                parent_stmt.closing_balance_cents = parent_stmt.total_in_cents - parent_stmt.total_out_cents

    db.delete(record)
    db.commit()
    if record_type == "bookkeeping_submission":
        try:
            from app.services.money_tracking_service import run_reconciliation_checks
            run_reconciliation_checks(db, client_folder)
        except Exception:
            pass
        try:
            from app.services.paddle_ocr_service import delete_ocr_records
            fn = str(record_data.get("file_name") or "").strip()
            if fn:
                delete_ocr_records(client_folder=client_folder, filename=fn)
        except Exception:
            pass
        publish_event("money_tracking_updated", client_folder=client_folder)
        publish_event("files_updated", client_folder=client_folder)
    publish_event(
        "client_area_updated",
        client_folder=client_folder,
        extra={"area": area, "record_type": record_type, "action": "staff_delete"},
    )
