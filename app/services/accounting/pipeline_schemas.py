from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

CENT = Decimal("0.01")


def parse_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, (int, float)):
        parsed = Decimal(str(value))
    else:
        normalized = str(value).strip().replace("€", "").replace("EUR", "").replace(" ", "")
        if "," in normalized:
            normalized = normalized.replace(".", "").replace(",", ".")
        try:
            parsed = Decimal(normalized)
        except InvalidOperation as error:
            raise ValueError(f"Invalid German monetary value: {value!r}") from error
    if not parsed.is_finite():
        raise ValueError("Monetary values must be finite")
    return parsed.quantize(CENT, rounding=ROUND_HALF_UP)


def parse_date(value: object) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for pattern in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    raise ValueError(f"Unsupported date value: {value!r}")


class StrictSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LlmResponseSchema(BaseModel):
    """Base for schemas that parse Cloud AI (LLM) responses.
    Uses 'ignore' instead of 'forbid' so that extra fields Claude occasionally
    adds (e.g. 'currency', 'note') do not cause a ValidationError and trigger
    the expensive retry round-trip."""
    model_config = ConfigDict(extra="ignore")


class DocumentClassification(StrictSchema):
    doc_type: Literal[
        "invoice_incoming",
        "invoice_outgoing",
        "bank_statement",
        "receipt",
        "other",
    ]
    confidence: Decimal = Field(ge=0, le=1)
    language: str = Field(min_length=2, max_length=10)


class InvoiceLineItem(StrictSchema):
    description: str
    net: Decimal
    vat_rate: Decimal = Field(ge=0, le=100)
    vat: Decimal
    gross: Decimal

    @field_validator("net", "vat", "gross", mode="before")
    @classmethod
    def parse_amounts(cls, value: object) -> Decimal:
        return parse_decimal(value)


class InvoiceExtraction(StrictSchema):
    supplier_or_customer_name: str
    address: str | None = None
    vat_id: str | None = None
    tax_number: str | None = None
    invoice_number: str | None = None
    invoice_date: date | None = None
    service_date: date | None = None
    currency: str = Field(default="EUR", min_length=3, max_length=3)
    line_items: list[InvoiceLineItem] = Field(default_factory=list)
    total_net: Decimal
    vat_by_rate: dict[str, Decimal] = Field(default_factory=dict)
    total_vat: Decimal
    total_gross: Decimal
    payment_terms: str | None = None
    iban: str | None = None
    is_reverse_charge: bool = False
    is_eu_supplier: bool = False
    field_confidence: dict[str, Decimal] = Field(default_factory=dict)

    @field_validator("total_net", "total_vat", "total_gross", mode="before")
    @classmethod
    def parse_totals(cls, value: object) -> Decimal:
        return parse_decimal(value)

    @field_validator("vat_by_rate", mode="before")
    @classmethod
    def parse_vat_totals(cls, value: dict[str, object]) -> dict[str, Decimal]:
        return {key: parse_decimal(amount) for key, amount in value.items()}

    @field_validator("invoice_date", "service_date", mode="before")
    @classmethod
    def parse_invoice_dates(cls, value: object) -> date | None:
        return parse_date(value)


class BankTransaction(StrictSchema):
    booking_date: date
    value_date: date | None = None
    amount: Decimal
    counterparty_name: str | None = None
    counterparty_iban: str | None = None
    purpose: str
    reference: str | None = None

    @field_validator("amount", mode="before")
    @classmethod
    def parse_amount(cls, value: object) -> Decimal:
        return parse_decimal(value)

    @field_validator("booking_date", "value_date", mode="before")
    @classmethod
    def parse_transaction_dates(cls, value: object) -> date | None:
        return parse_date(value)


class BankStatementExtraction(StrictSchema):
    account_iban: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    opening_balance: Decimal
    closing_balance: Decimal
    transactions: list[BankTransaction]
    field_confidence: dict[str, Decimal] = Field(default_factory=dict)

    @field_validator("opening_balance", "closing_balance", mode="before")
    @classmethod
    def parse_balances(cls, value: object) -> Decimal:
        return parse_decimal(value)

    @field_validator("period_start", "period_end", mode="before")
    @classmethod
    def parse_period_dates(cls, value: object) -> date | None:
        return parse_date(value)


class StructuredExtraction(StrictSchema):
    invoice: InvoiceExtraction | None = None
    bank_statement: BankStatementExtraction | None = None


class BookingMapping(StrictSchema):
    debit_account: str = Field(pattern=r"^\d{4,5}$")
    credit_account: str = Field(pattern=r"^\d{4,5}$")
    tax_code: str | None = None
    net: Decimal
    vat: Decimal
    gross: Decimal
    booking_text: str = Field(max_length=60)
    reasoning: str = Field(max_length=500)
    confidence: Decimal = Field(ge=0, le=1)

    @field_validator("net", "vat", "gross", mode="before")
    @classmethod
    def parse_booking_amounts(cls, value: object) -> Decimal:
        return parse_decimal(value)


class BatchBookingMappingItem(BookingMapping):
    group_sig: str


class BatchBookingMapping(LlmResponseSchema):
    mappings: list[BatchBookingMappingItem] = Field(default_factory=list)


class CloudAiExtractedEntry(LlmResponseSchema):
    statement_line_no: int | None = None
    booking_date: date | None = None
    counterparty_name: str = Field(min_length=1, max_length=120)
    counterparty_kind: Literal["supplier", "customer", "authority", "bank_or_transit"]
    counterparty_iban: str | None = None
    vat_id: str | None = None
    reference: str | None = None
    description: str = Field(min_length=1, max_length=240)
    direction: Literal["outgoing", "incoming"]
    gross_amount: Decimal
    vat_rate: Literal["0", "7", "19"]
    net_amount: Decimal
    vat_amount: Decimal
    is_explicit_split: bool = False
    is_reverse_charge_13b: bool = False
    is_entertainment_bewirtung: bool = False
    is_fixed_asset_over_800: bool = False
    document_needed: str | None = None
    confidence: Decimal = Field(ge=0, le=1)

    @field_validator("gross_amount", "net_amount", "vat_amount", mode="before")
    @classmethod
    def parse_entry_amounts(cls, value: object) -> Decimal:
        try:
            return abs(parse_decimal(value))
        except (ValueError, Exception):
            # Claude occasionally returns OCR garbage (e.g. '4olean', 'n/a', '').
            # Return zero so the entry is filtered out by the gross_amount <= 0 guard
            # in cloud_ai_engine rather than crashing the entire document pipeline.
            return Decimal("0.00")

    @field_validator("booking_date", mode="before")
    @classmethod
    def parse_entry_date(cls, value: object) -> date | None:
        return parse_date(value)

    @field_validator("vat_rate", mode="before")
    @classmethod
    def normalize_vat_rate(cls, value: object) -> str:
        text = str(value or "0").replace("%", "").strip()
        if text in {"19", "19.0", "19.00"}:
            return "19"
        if text in {"7", "7.0", "7.00"}:
            return "7"
        return "0"


class CloudAiPageExtraction(LlmResponseSchema):
    doc_type: Literal["bank_statement", "invoice_incoming", "invoice_outgoing", "receipt", "other"]
    bank_name: str | None = None
    statement_period_start: date | None = None
    statement_period_end: date | None = None
    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    items: list[CloudAiExtractedEntry] = Field(default_factory=list)

    @field_validator("opening_balance", "closing_balance", mode="before")
    @classmethod
    def parse_optional_balances(cls, value: object) -> Decimal | None:
        if value is None or value == "":
            return None
        return parse_decimal(value)

    @field_validator("statement_period_start", "statement_period_end", mode="before")
    @classmethod
    def parse_optional_period_dates(cls, value: object) -> date | None:
        return parse_date(value)
