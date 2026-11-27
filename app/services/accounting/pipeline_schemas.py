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
