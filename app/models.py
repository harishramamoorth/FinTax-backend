import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


class DriveFile(Base):
    __tablename__ = "drive_files"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_folder: Mapped[str] = mapped_column(String(255))
    category: Mapped[str] = mapped_column(String(50))
    year: Mapped[int] = mapped_column(Integer)
    month: Mapped[int | None] = mapped_column(Integer, nullable=True)  # None when stored in CSVs
    is_csv: Mapped[bool] = mapped_column(Boolean, default=False)

    filename: Mapped[str] = mapped_column(String(500))
    mime_type: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(BigInteger)

    drive_file_id: Mapped[str] = mapped_column(String(100), unique=True)
    drive_folder_id: Mapped[str] = mapped_column(String(100))

    uploaded_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    deleted_by_role: Mapped[str | None] = mapped_column(String(30), nullable=True, default=None)
    deleted_by: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    warning: Mapped[str | None] = mapped_column(String(500), nullable=True, default=None)
    document_type: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)

    __table_args__ = (
        Index("ix_drive_files_lookup", "client_folder", "category", "year", "month"),
    )


class ClientAccount(Base):
    __tablename__ = "client_accounts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    company_name: Mapped[str] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, default=None)
    advisor_id: Mapped[str] = mapped_column(String(50), default="7")
    advisor_firm: Mapped[str] = mapped_column(String(255), default="FinTax Consulting")
    client_folder: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    country: Mapped[str] = mapped_column(String(100), default="Germany")
    currency: Mapped[str] = mapped_column(String(10), default="EUR")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class ClientAreaRecord(Base):
    __tablename__ = "client_area_records"
    __table_args__ = (
        Index("ix_client_area_records_scope", "client_folder", "area", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_folder: Mapped[str] = mapped_column(String(255), index=True)
    area: Mapped[str] = mapped_column(String(20))
    record_type: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(30), default="draft")
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class ClientTodoState(Base):
    __tablename__ = "client_todo_states"

    client_folder: Mapped[str] = mapped_column(String(255), primary_key=True)
    configuration: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True, default=None)
    statuses: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class CalendarAppointment(Base):
    __tablename__ = "calendar_appointments"
    __table_args__ = (
        Index("ix_calendar_appointments_time", "start_utc", "end_utc"),
        Index("ix_calendar_appointments_client", "client_folder", "start_utc"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_folder: Mapped[str | None] = mapped_column(String(255), nullable=True)
    client_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    title: Mapped[str] = mapped_column(String(255))
    start_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    meeting_type: Mapped[str] = mapped_column(String(20))
    people: Mapped[list[str]] = mapped_column(JSON, default=list)
    location: Mapped[str] = mapped_column(String(500), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="confirmed", index=True)
    source: Mapped[str] = mapped_column(String(20), default="team")
    prospect: Mapped[bool] = mapped_column(Boolean, default=False)
    proposed_start_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class StaffAccount(Base):
    __tablename__ = "staff_accounts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(255))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), default="staff")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientAccountingSettings(Base):
    __tablename__ = "client_accounting_settings"

    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("client_accounts.id"), primary_key=True
    )
    legal_form: Mapped[str | None] = mapped_column(String(20), nullable=True)
    accounting_basis: Mapped[str | None] = mapped_column(String(20), nullable=True)
    consultant_number: Mapped[str | None] = mapped_column(String(7), nullable=True)
    datev_client_number: Mapped[str | None] = mapped_column(String(5), nullable=True)
    fiscal_year_start: Mapped[str | None] = mapped_column(String(10), nullable=True)
    bank_account_nr: Mapped[str | None] = mapped_column(String(4), nullable=True)
    tax_code_by_vat_rate: Mapped[dict[str, str] | None] = mapped_column(JSON, nullable=True)
    export_enabled: Mapped[bool] = mapped_column(Boolean, default=False)


class Skr03Account(Base):
    __tablename__ = "skr03_account"

    account_nr: Mapped[str] = mapped_column(String(4), primary_key=True)
    name_de: Mapped[str] = mapped_column(String(255))
    name_en: Mapped[str | None] = mapped_column(String(255), nullable=True)
    flag: Mapped[str | None] = mapped_column(String(10), nullable=True)
    flags: Mapped[list[str]] = mapped_column(JSON, default=list)
    program_link: Mapped[str | None] = mapped_column(String(20), nullable=True)
    range_end: Mapped[str | None] = mapped_column(String(4), nullable=True)
    account_class: Mapped[str] = mapped_column(String(1))
    account_group: Mapped[str | None] = mapped_column(String(100), nullable=True)
    is_core: Mapped[bool] = mapped_column(Boolean, default=False)
    catalog_version: Mapped[str] = mapped_column(String(50), default="compass-1")


class ClientAccountOverride(Base):
    __tablename__ = "client_account_override"
    __table_args__ = (
        UniqueConstraint("client_id", "account_nr", name="uq_client_account_override"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("client_accounts.id"))
    account_nr: Mapped[str] = mapped_column(String(4), ForeignKey("skr03_account.account_nr"))
    custom_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)


class Counterparty(Base):
    __tablename__ = "counterparty"
    __table_args__ = (
        UniqueConstraint("client_id", "account_nr", name="uq_counterparty_client_account"),
        Index("ix_counterparty_client_vat", "client_id", "vat_id"),
        Index("ix_counterparty_client_iban", "client_id", "iban"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("client_accounts.id"), nullable=True
    )
    client_folder: Mapped[str] = mapped_column(String(255), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    name_normalized: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(255))
    vat_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    iban: Mapped[str | None] = mapped_column(String(34), nullable=True)
    address: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    account_nr: Mapped[str] = mapped_column(String(5))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ExtractedDocument(Base):
    __tablename__ = "extracted_document"
    __table_args__ = (
        Index("ix_extracted_document_client_status", "client_id", "status"),
        Index("ix_extracted_document_client_period", "client_id", "year", "month"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_drive_file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("drive_files.id"), unique=True
    )
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("client_accounts.id"), nullable=True
    )
    client_folder: Mapped[str] = mapped_column(String(255), index=True)
    ocr_record_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    year: Mapped[int] = mapped_column(Integer)
    month: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30), default="unprocessed", index=True)
    doc_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    language: Mapped[str | None] = mapped_column(String(10), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Numeric(5, 4), nullable=True)
    ocr_payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    extraction_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Booking(Base):
    __tablename__ = "booking"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_booking_idempotency_key"),
        Index("ix_booking_client_status", "client_id", "status"),
        Index("ix_booking_client_period", "client_id", "year", "month"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("extracted_document.id"))
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("client_accounts.id"), nullable=True
    )
    client_folder: Mapped[str] = mapped_column(String(255), index=True)
    counterparty_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("counterparty.id"), nullable=True
    )
    year: Mapped[int] = mapped_column(Integer)
    month: Mapped[int] = mapped_column(Integer)
    booking_date: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    document_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    document_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)
    debit_account: Mapped[str] = mapped_column(String(5))
    credit_account: Mapped[str] = mapped_column(String(5))
    tax_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    net: Mapped[Any] = mapped_column(Numeric(14, 2))
    vat: Mapped[Any] = mapped_column(Numeric(14, 2))
    gross: Mapped[Any] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3), default="EUR")
    text: Mapped[str] = mapped_column(String(60))
    mapping_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    confidence: Mapped[Any] = mapped_column(Numeric(5, 4), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="mapped", index=True)
    review_reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    exported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    export_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("export_batch.id"), nullable=True
    )
    # Bank-statement pipeline fields (added for DATEV EXTF deterministic pipeline)
    statement_line_no: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    line_part: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    signed_amount: Mapped[Any | None] = mapped_column(Numeric(14, 2), nullable=True)


class ExportBatch(Base):
    __tablename__ = "export_batch"
    __table_args__ = (
        UniqueConstraint("client_id", "timestamp", name="uq_export_batch_client_timestamp"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("client_accounts.id"), nullable=True
    )
    client_folder: Mapped[str] = mapped_column(String(255), index=True)
    year: Mapped[int] = mapped_column(Integer)
    month: Mapped[int] = mapped_column(Integer)
    timestamp: Mapped[str] = mapped_column(String(15))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    file_paths: Mapped[dict[str, str] | None] = mapped_column(JSON, nullable=True)
    row_counts: Mapped[dict[str, int] | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # For superseding old export batches on re-run
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )


class AnthropicBatchRun(Base):
    __tablename__ = "anthropic_batch_run"
    __table_args__ = (
        Index(
            "ix_anthropic_batch_period_status",
            "client_id",
            "year",
            "month",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("client_accounts.id"), nullable=True
    )
    client_folder: Mapped[str] = mapped_column(String(255), index=True)
    year: Mapped[int] = mapped_column(Integer)
    month: Mapped[int] = mapped_column(Integer)
    stage: Mapped[str] = mapped_column(String(30))
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    anthropic_batch_id: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    document_ids: Mapped[dict[str, str]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(30), default="submitting")
    result_summary: Mapped[dict[str, int] | None] = mapped_column(JSON, nullable=True)
    next_run_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LlmCallLog(Base):
    __tablename__ = "llm_call_log"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("extracted_document.id"), nullable=True
    )
    stage: Mapped[str] = mapped_column(String(30))
    model: Mapped[str] = mapped_column(String(100))
    prompt_version: Mapped[str] = mapped_column(String(50))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[Any | None] = mapped_column(Numeric(12, 6), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="succeeded")
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BookingAudit(Base):
    __tablename__ = "booking_audit"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    booking_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("booking.id"), index=True)
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(30))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientCounterpartyRule(Base):
    """
    Per-client learned mapping rule.  When an advisor confirms a Review booking
    the mapping is saved here so the same payee bypasses the LLM on future runs.
    """
    __tablename__ = "client_counterparty_rule"
    __table_args__ = (
        UniqueConstraint(
            "client_id", "counterparty_name_normalized",
            name="uq_client_counterparty_rule",
        ),
        Index("ix_ccr_client_name", "client_id", "counterparty_name_normalized"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("client_accounts.id"), index=True)
    counterparty_name_normalized: Mapped[str] = mapped_column(String(120))
    debit_account: Mapped[str] = mapped_column(String(5))
    credit_account: Mapped[str] = mapped_column(String(5))
    tax_code: Mapped[str] = mapped_column(String(10), default="")
    confirmed_count: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MoneyAccount(Base):
    """Saved bank or cash account belonging to a client."""
    __tablename__ = "money_accounts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"acct-{uuid.uuid4().hex[:12]}")
    client_id: Mapped[str] = mapped_column(String(200), index=True)
    type: Mapped[str] = mapped_column(String(16), index=True)  # bank | cash
    country: Mapped[str] = mapped_column(String(8), default="DE")
    bank_name: Mapped[str] = mapped_column(String(120), default="")
    bic: Mapped[str] = mapped_column(String(32), default="")
    iban: Mapped[str] = mapped_column(String(64), default="", index=True)
    account_no: Mapped[str] = mapped_column(String(80), default="")
    currency: Mapped[str] = mapped_column(String(8), default="EUR")
    cash_method: Mapped[str] = mapped_column(String(120), default="")
    custodian: Mapped[str] = mapped_column(String(120), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    needs_admin_check: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MoneyStatement(Base):
    """Bank or Cash statement uploaded by a client for a given month."""
    __tablename__ = "money_statements"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"stmt-{uuid.uuid4().hex[:12]}")
    client_id: Mapped[str] = mapped_column(String(200), index=True)
    account_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    type: Mapped[str] = mapped_column(String(16), index=True)  # bank | cash
    country: Mapped[str] = mapped_column(String(8), default="DE")
    bank_name: Mapped[str] = mapped_column(String(120), default="")
    bic: Mapped[str] = mapped_column(String(32), default="")
    iban: Mapped[str] = mapped_column(String(64), default="", index=True)
    account_no: Mapped[str] = mapped_column(String(80), default="")
    cash_method: Mapped[str] = mapped_column(String(120), default="")
    custodian: Mapped[str] = mapped_column(String(120), default="")
    linked_bank_account_id: Mapped[str] = mapped_column(String(64), default="")
    currency: Mapped[str] = mapped_column(String(8), default="EUR")
    month: Mapped[str] = mapped_column(String(32), index=True)  # e.g. 2026-12
    period_from: Mapped[str] = mapped_column(String(20), default="")
    period_to: Mapped[str] = mapped_column(String(20), default="")
    opening_balance_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    closing_balance_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    total_in_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    total_out_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    balance_status: Mapped[str] = mapped_column(String(32), default="pending")  # verified | mismatch | pending
    balance_diff_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    iban_mismatch: Mapped[bool] = mapped_column(Boolean, default=False)
    file_iban: Mapped[str] = mapped_column(String(64), default="")
    file_url: Mapped[str] = mapped_column(String(500), default="")
    file_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    source: Mapped[str] = mapped_column(String(16), default="ocr")  # pdf_text | ocr | csv | manual
    uploaded_by: Mapped[str] = mapped_column(String(120), default="")
    client_note: Mapped[str] = mapped_column(String(500), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    drive_file_id: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(32), default="Received")  # Received | Needs attention | Verified
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MoneyTransaction(Base):
    """Extracted transaction line belonging to a MoneyStatement."""
    __tablename__ = "money_transactions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"tx-{uuid.uuid4().hex[:12]}")
    statement_id: Mapped[str] = mapped_column(ForeignKey("money_statements.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[str] = mapped_column(String(200), index=True)
    date: Mapped[str] = mapped_column(String(20), index=True)  # YYYY-MM-DD
    description: Mapped[str] = mapped_column(String(500), default="")
    counterparty: Mapped[str] = mapped_column(String(200), default="")
    amount_in_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    amount_out_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="EUR")
    status: Mapped[str] = mapped_column(String(24), default="unmatched", index=True)  # matched | partial | unmatched | pending
    explained_amount_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    is_cash_withdrawal: Mapped[bool] = mapped_column(Boolean, default=False)
    duplicate_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MoneyDocument(Base):
    """Supporting document (invoice, receipt, fuel ticket) for spend matching."""
    __tablename__ = "money_documents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"doc-{uuid.uuid4().hex[:12]}")
    client_id: Mapped[str] = mapped_column(String(200), index=True)
    drive_file_id: Mapped[str] = mapped_column(String(255), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    document_type: Mapped[str] = mapped_column(String(120), default="Receipt")
    vendor: Mapped[str] = mapped_column(String(200), default="")
    date: Mapped[str] = mapped_column(String(20), default="")  # YYYY-MM-DD
    amount_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="EUR")
    month: Mapped[str] = mapped_column(String(32), default="", index=True)
    file_url: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MoneyMatch(Base):
    """Link between a MoneyTransaction and a MoneyDocument (supports 1:N and N:1)."""
    __tablename__ = "money_matches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"match-{uuid.uuid4().hex[:12]}")
    transaction_id: Mapped[str] = mapped_column(ForeignKey("money_transactions.id", ondelete="CASCADE"), index=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("money_documents.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[str] = mapped_column(String(200), index=True)
    matched_amount_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    match_type: Mapped[str] = mapped_column(String(16), default="auto")  # auto | manual
    status: Mapped[str] = mapped_column(String(16), default="confirmed", index=True)  # confirmed | suggested | rejected
    score: Mapped[int] = mapped_column(Integer, default=100)
    matched_by: Mapped[str] = mapped_column(String(16), default="auto")  # auto | admin
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MoneyAlert(Base):
    """Automated check alert per client and month."""
    __tablename__ = "money_alerts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"alert-{uuid.uuid4().hex[:12]}")
    client_id: Mapped[str] = mapped_column(String(200), index=True)
    month: Mapped[str] = mapped_column(String(32), default="", index=True)
    statement_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    transaction_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    severity: Mapped[str] = mapped_column(String(16), default="red")  # red | yellow | info
    message: Mapped[str] = mapped_column(String(500))
    resolved: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    resolved_by: Mapped[str] = mapped_column(String(120), default="")
    note: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MoneyAuditLog(Base):
    """Immutable audit trail for money-tracking actions."""
    __tablename__ = "money_audit_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"audit-{uuid.uuid4().hex[:12]}")
    client_id: Mapped[str] = mapped_column(String(200), index=True)
    actor_role: Mapped[str] = mapped_column(String(32), default="admin")
    actor_name: Mapped[str] = mapped_column(String(120), default="Admin")
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(64))
    note: Mapped[str] = mapped_column(String(500), default="")
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
