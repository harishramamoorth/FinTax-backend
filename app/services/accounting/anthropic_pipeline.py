import logging
import hashlib
import json
import time
from datetime import datetime, time as datetime_time
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from app.config import DEFAULT_ANTHROPIC_MODEL, settings
from app.models import (
    Booking,
    ClientAccountingSettings,
    Counterparty,
    ExtractedDocument,
    LlmCallLog,
)
from .pipeline import (
    load_mapping_examples,
    lookup_account,
    resolve_counterparty,
    retrieve_account_candidates,
    validate_account_mapping,
    validate_bank_statement_arithmetic,
    validate_invoice_arithmetic,
)
from .pipeline_schemas import (
    BankStatementExtraction,
    BookingMapping,
    DocumentClassification,
    InvoiceExtraction,
)

logger = logging.getLogger("fintax.accounting.pipeline")
PROMPT_DIR = Path(__file__).resolve().parents[3] / "prompts"
PROMPT_VERSION = "v1"
T = TypeVar("T", bound=BaseModel)


def _read_prompt(name: str) -> str:
    return (PROMPT_DIR / name).read_text(encoding="utf-8")


def call_structured(
    db: Session,
    *,
    document_id: UUID,
    stage: str,
    model_name: str,
    prompt_version: str,
    system_prompt: str,
    user_prompt: str,
    result_model: type[T],
    cache_system_prompt: bool = False,
    max_tokens: int = 3000,
) -> tuple[T, str]:
    api_key = settings.anthropic_api_key
    if api_key is None or not api_key.get_secret_value().strip():
        raise RuntimeError("ANTHROPIC_API_KEY is required to process documents")
    if not model_name:
        raise RuntimeError(f"No Anthropic model is configured for stage {stage}")

    from anthropic import APIConnectionError, APIStatusError, Anthropic

    client = Anthropic(api_key=api_key.get_secret_value())
    schema = result_model.model_json_schema()
    system_content: str | list[dict[str, Any]]
    if cache_system_prompt:
        system_content = [
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ]
    else:
        system_content = system_prompt
    validation_feedback = ""
    active_tool_choice: dict[str, str] = {"type": "tool", "name": "submit_result"}

    for validation_attempt in range(2):
        response = None
        started = time.monotonic()
        for retry in range(4):
            try:
                response = client.messages.create(
                    model=model_name,
                    max_tokens=max_tokens,
                    system=system_content,
                    messages=[
                        {
                            "role": "user",
                            "content": user_prompt + validation_feedback,
                        }
                    ],
                    tools=[
                        {
                            "name": "submit_result",
                            "description": "Return the required structured result.",
                            "input_schema": schema,
                        }
                    ],
                    tool_choice=active_tool_choice,
                )
                break
            except APIStatusError as error:
                status_code = error.status_code
                if (
                    status_code == 400
                    and "tool_choice" in str(error).lower()
                    and active_tool_choice.get("type") != "auto"
                ):
                    active_tool_choice = {"type": "auto"}
                    continue
                db.add(
                    LlmCallLog(
                        document_id=document_id,
                        stage=stage,
                        model=model_name,
                        prompt_version=prompt_version,
                        status="failed",
                        error_code=str(status_code),
                        latency_ms=int((time.monotonic() - started) * 1000),
                    )
                )
                db.commit()
                # Billing errors (credit balance, payment) affect ALL models and
                # ALL retries — raise immediately without sleeping or looping.
                error_body = str(error).lower()
                if status_code == 402 or (
                    status_code == 400
                    and (
                        "credit balance is too low" in error_body
                        or "billing" in error_body
                        or "payment" in error_body
                    )
                ):
                    raise
                if status_code != 429 and status_code < 500 or retry == 3:
                    raise
                time.sleep(2**retry)
            except APIConnectionError:
                db.add(
                    LlmCallLog(
                        document_id=document_id,
                        stage=stage,
                        model=model_name,
                        prompt_version=prompt_version,
                        status="failed",
                        error_code="connection_error",
                        latency_ms=int((time.monotonic() - started) * 1000),
                    )
                )
                db.commit()
                if retry == 2:
                    raise
                time.sleep(2**retry)

        if response is None:
            raise RuntimeError(f"Anthropic returned no response for stage {stage}")

        input_tokens = int(response.usage.input_tokens)
        output_tokens = int(response.usage.output_tokens)
        cache_write_tokens = int(
            getattr(response.usage, "cache_creation_input_tokens", 0) or 0
        )
        cache_read_tokens = int(getattr(response.usage, "cache_read_input_tokens", 0) or 0)
        result_block = next(
            (
                block
                for block in response.content
                if getattr(block, "type", None) == "tool_use"
                and getattr(block, "name", None) == "submit_result"
            ),
            None,
        )
        output = getattr(result_block, "input", None)
        call_log = LlmCallLog(
            document_id=document_id,
            stage=stage,
            model=model_name,
            prompt_version=prompt_version,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_write_tokens=cache_write_tokens,
            cache_read_tokens=cache_read_tokens,
            latency_ms=int((time.monotonic() - started) * 1000),
            status="succeeded" if output is not None else "invalid_output",
            error_code=None if output is not None else "missing_tool_result",
        )
        db.add(call_log)
        db.commit()

        try:
            if not isinstance(output, dict):
                raise ValueError("The structured result tool was not returned")
            return result_model.model_validate(output), model_name
        except (ValidationError, ValueError) as error:
            call_log.status = "invalid_output"
            call_log.error_code = "schema_validation"
            db.commit()
            if validation_attempt == 1:
                raise ValueError(
                    f"Structured {stage} response remained invalid after one retry"
                ) from error
            validation_feedback = (
                "\n\nYour previous tool response failed validation. Correct these "
                f"issues and return the tool again: {str(error)[:1000]}"
            )
    raise RuntimeError(f"Could not validate structured output for stage {stage}")


def process_document(db: Session, document_id: UUID) -> ExtractedDocument:
    document = db.get(ExtractedDocument, document_id)
    if document is None:
        raise ValueError("Extracted document was not found")
    if document.status == "extracted" and document.extraction_payload:
        return map_document(db, document)
        return document
    if document.status != "unprocessed":
        return document

    raw_text = str(document.ocr_payload.get("raw_text") or "").strip()
    if not raw_text:
        document.status = "needs_review"
        document.error_message = "OCR record did not contain readable text."
        db.commit()
        return document

    try:
        classification, _ = call_structured(
            db,
            document_id=document.id,
            stage="classification",
            model_name=DEFAULT_ANTHROPIC_MODEL,
            prompt_version=f"classification-{PROMPT_VERSION}",
            system_prompt=_read_prompt("classification_v1.txt"),
            user_prompt=f"OCR text:\n{raw_text}",
            result_model=DocumentClassification,
        )
        document.doc_type = classification.doc_type
        document.language = classification.language
        document.confidence = classification.confidence
        if classification.doc_type == "other":
            document.status = "extracted"
            document.extraction_payload = {"stopped": "other"}
            document.error_message = None
            db.commit()
            return document

        if classification.doc_type == "bank_statement":
            extraction_type = BankStatementExtraction
            extraction_prompt = "extraction_bank_v1.txt"
            stage = "bank_extraction"
        else:
            extraction_type = InvoiceExtraction
            extraction_prompt = "extraction_invoice_v1.txt"
            stage = "invoice_extraction"
        extraction, _ = call_structured(
            db,
            document_id=document.id,
            stage=stage,
            model_name=DEFAULT_ANTHROPIC_MODEL,
            prompt_version=f"{stage}-{PROMPT_VERSION}",
            system_prompt=_read_prompt(extraction_prompt),
            user_prompt=f"Document type: {classification.doc_type}\nOCR text:\n{raw_text}",
            result_model=extraction_type,
        )
        if isinstance(extraction, InvoiceExtraction):
            arithmetic_issues = validate_invoice_arithmetic(extraction)
        else:
            arithmetic_issues = validate_bank_statement_arithmetic(extraction)
        document.extraction_payload = extraction.model_dump(mode="json")
        if (
            classification.confidence < settings.booking_review_confidence_threshold
            or arithmetic_issues
        ):
            document.status = "needs_review"
            reasons = list(arithmetic_issues)
            if classification.confidence < settings.booking_review_confidence_threshold:
                reasons.append("Document classification confidence is below the review threshold.")
            document.error_message = " ".join(reasons)
        else:
            document.status = "extracted"
            document.error_message = None
        db.commit()
        if document.status == "extracted":
            return map_document(db, document)
    except Exception as error:
        db.rollback()
        failed_document = db.get(ExtractedDocument, document_id)
        if failed_document is None:
            raise
        failed_document.status = "failed"
        failed_document.error_message = str(error)[:1000]
        db.commit()
        logger.exception("Document pipeline failed for document_id=%s", document_id)
    return db.get(ExtractedDocument, document_id)


def _mapping_candidates_for_entry(
    db: Session,
    document: ExtractedDocument,
    description: str,
    counterparty: Counterparty | None,
    bank_account_nr: str | None,
) -> list[dict[str, Any]]:
    candidates = retrieve_account_candidates(
        db, description, document.client_id, limit=30
    )
    existing = {candidate["account_nr"] for candidate in candidates}
    for account_nr in (counterparty.account_nr if counterparty else None, bank_account_nr):
        if account_nr and account_nr not in existing:
            candidates.append(
                {
                    "account_nr": account_nr,
                    "name": (
                        counterparty.display_name
                        if counterparty and account_nr == counterparty.account_nr
                        else lookup_account(db, account_nr, document.client_id)["name"]
                    ),
                    "flags": [],
                    "group": "Personenkonto" if len(account_nr) == 5 else "Geldkonten",
                    "is_core": False,
                }
            )
    return candidates


def _previous_counterparty_bookings(
    db: Session, counterparty_id: UUID | None
) -> list[dict[str, str]]:
    if counterparty_id is None:
        return []
    rows = (
        db.query(Booking)
        .filter(
            Booking.counterparty_id == counterparty_id,
            Booking.status.in_(("ready_for_export", "exported")),
        )
        .order_by(Booking.booking_date.desc())
        .limit(10)
        .all()
    )
    return [
        {
            "debit_account": row.debit_account,
            "credit_account": row.credit_account,
            "tax_code": row.tax_code or "",
            "text": row.text,
        }
        for row in rows
    ]


def map_document(db: Session, document: ExtractedDocument) -> ExtractedDocument:
    if (
        settings.anthropic_api_key is None
        or not settings.anthropic_api_key.get_secret_value().strip()
    ):
        document.status = "needs_review"
        document.error_message = "Configure the Anthropic API key before mapping."
        db.commit()
        return document
    if document.client_id is None:
        document.status = "needs_review"
        document.error_message = "Link this document to a client account before mapping."
        db.commit()
        return document
    client_settings = db.get(ClientAccountingSettings, document.client_id)
    if (
        client_settings is None
        or not client_settings.legal_form
        or not client_settings.accounting_basis
    ):
        document.status = "needs_review"
        document.error_message = "Configure the client's legal form and accounting basis before mapping."
        db.commit()
        return document

    if document.doc_type in {"invoice_incoming", "invoice_outgoing", "receipt"}:
        extraction = InvoiceExtraction.model_validate(document.extraction_payload)
        arithmetic_issues = validate_invoice_arithmetic(extraction)
        if arithmetic_issues:
            document.status = "needs_review"
            document.error_message = " ".join(arithmetic_issues)
            db.commit()
            return document
        if not extraction.line_items:
            document.status = "needs_review"
            document.error_message = "No invoice line items were extracted for account mapping."
            db.commit()
            return document
        kind = "customer" if document.doc_type == "invoice_outgoing" else "supplier"
        counterparty = resolve_counterparty(
            db,
            client_id=document.client_id,
            client_folder=document.client_folder,
            kind=kind,
            name=extraction.supplier_or_customer_name,
            vat_id=extraction.vat_id,
            iban=extraction.iban,
            address={"raw": extraction.address} if extraction.address else None,
        )
        entry_values = [
            {
                "date": extraction.invoice_date,
                "description": item.description,
                "net": item.net,
                "vat": item.vat,
                "gross": item.gross,
                "counterparty": counterparty,
            }
            for item in extraction.line_items
        ]
        if extraction.invoice_date is None:
            document.status = "needs_review"
            document.error_message = "Invoice date is required before bookings can be mapped."
            db.commit()
            return document
    elif document.doc_type == "bank_statement":
        extraction = BankStatementExtraction.model_validate(document.extraction_payload)
        arithmetic_issues = validate_bank_statement_arithmetic(extraction)
        if arithmetic_issues:
            document.status = "needs_review"
            document.error_message = " ".join(arithmetic_issues)
            db.commit()
            return document
        if not client_settings.bank_account_nr:
            document.status = "needs_review"
            document.error_message = "Configure the client's bank account SKR03 number before mapping."
            db.commit()
            return document
        bank_account = lookup_account(
            db, client_settings.bank_account_nr, document.client_id
        )
        if bank_account is None or bank_account["disabled"]:
            document.status = "needs_review"
            document.error_message = "The configured client bank account is missing or disabled."
            db.commit()
            return document
        entry_values = [
            {
                "date": transaction.booking_date,
                "description": transaction.purpose,
                "net": abs(transaction.amount),
                "vat": Decimal("0.00"),
                "gross": abs(transaction.amount),
                "counterparty": None,
                "signed_amount": transaction.amount,
            }
            for transaction in extraction.transactions
        ]
        counterparty = None
    else:
        document.status = "extracted"
        document.error_message = None
        db.commit()
        return document

    if not entry_values:
        document.status = "needs_review"
        document.error_message = "No booking entries were extracted."
        db.commit()
        return document
    db.flush()
    document.status = "mapped"
    created_bookings: list[Booking] = []
    for index, entry in enumerate(entry_values):
        if entry["date"] is None:
            document.status = "needs_review"
            document.error_message = f"Entry {index + 1} has no booking date."
            continue
        description = str(entry["description"])
        entry_counterparty = entry["counterparty"]
        candidates = _mapping_candidates_for_entry(
            db,
            document,
            description,
            entry_counterparty,
            client_settings.bank_account_nr
            if document.doc_type == "bank_statement"
            else None,
        )
        core_catalog = json.loads(
            (CATALOG_DIR / "core_accounts.json").read_text(encoding="utf-8")
        )
        system_prompt = (
            _read_prompt("mapping_v1.txt")
            + "\n\nCached core-account reference:\n"
            + json.dumps(core_catalog, ensure_ascii=False, separators=(",", ":"))
        )
        user_prompt = json.dumps(
            {
                "document_type": document.doc_type,
                "client_legal_form": client_settings.legal_form,
                "accounting_basis": client_settings.accounting_basis,
                "tax_code_by_vat_rate": client_settings.tax_code_by_vat_rate or {},
                "entry": {
                    "description": description,
                    "date": entry["date"].isoformat(),
                    "net": str(entry["net"]),
                    "vat": str(entry["vat"]),
                    "gross": str(entry["gross"]),
                },
                "candidates": candidates,
                "standard_postings": load_mapping_examples(),
                "previous_approved_bookings": _previous_counterparty_bookings(
                    db, entry_counterparty.id if entry_counterparty else None
                ),
            },
            ensure_ascii=False,
        )
        try:
            mapping, model_name = call_structured(
                db,
                document_id=document.id,
                stage="account_mapping",
                model_name=DEFAULT_ANTHROPIC_MODEL,
                prompt_version=f"mapping-{PROMPT_VERSION}",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                result_model=BookingMapping,
                cache_system_prompt=True,
            )
        except ValueError as error:
            document.status = "needs_review"
            document.error_message = (
                f"Account mapping response failed validation for entry {index + 1}: {error}"
            )[:1000]
            continue

        expected_net = Decimal(entry["net"])
        expected_vat = Decimal(entry["vat"])
        expected_gross = Decimal(entry["gross"])
        reasons = validate_account_mapping(
            db,
            debit_account=mapping.debit_account,
            credit_account=mapping.credit_account,
            tax_code=mapping.tax_code,
            net=mapping.net,
            vat=mapping.vat,
            gross=mapping.gross,
            legal_form=client_settings.legal_form,
            tax_code_by_vat_rate=client_settings.tax_code_by_vat_rate,
            client_id=document.client_id,
            balance_sheet_client=client_settings.accounting_basis == "balance_sheet",
            client_folder=document.client_folder,
            doc_type=document.doc_type,
        )
        if (
            mapping.net != expected_net
            or mapping.vat != expected_vat
            or mapping.gross != expected_gross
        ):
            reasons.append("Mapped amounts do not match the extracted source amounts.")
        if mapping.vat != 0 and not client_settings.tax_code_by_vat_rate:
            reasons.append("Client VAT tax-code mapping is not configured.")
        if mapping.confidence < settings.booking_review_confidence_threshold:
            reasons.append("Account mapping confidence is below the review threshold.")

        if document.doc_type == "bank_statement":
            signed_amount = Decimal(entry["signed_amount"])
            bank_account_nr = client_settings.bank_account_nr
            if signed_amount >= 0:
                debit_account, credit_account = bank_account_nr, mapping.credit_account
            else:
                debit_account, credit_account = mapping.debit_account, bank_account_nr
            reasons.extend(
                validate_account_mapping(
                    db,
                    debit_account=debit_account,
                    credit_account=credit_account,
                    tax_code=mapping.tax_code,
                    net=mapping.net,
                    vat=mapping.vat,
                    gross=mapping.gross,
                    legal_form=client_settings.legal_form,
                    tax_code_by_vat_rate=client_settings.tax_code_by_vat_rate,
                    client_id=document.client_id,
                    balance_sheet_client=client_settings.accounting_basis == "balance_sheet",
                    client_folder=document.client_folder,
                )
            )
        else:
            debit_account, credit_account = (
                mapping.debit_account,
                mapping.credit_account,
            )

        idempotency_key = hashlib.sha256(
            f"{document.id}:{index}:{description}:{entry['gross']}".encode("utf-8")
        ).hexdigest()
        if (
            db.query(Booking)
            .filter(Booking.idempotency_key == idempotency_key)
            .first()
        ):
            continue
        booking = Booking(
            document_id=document.id,
            client_id=document.client_id,
            client_folder=document.client_folder,
            counterparty_id=entry_counterparty.id if entry_counterparty else None,
            year=document.year,
            month=document.month,
            booking_date=datetime.combine(entry["date"], datetime_time.min),
            document_date=(
                datetime.combine(extraction.invoice_date, datetime_time.min)
                if document.doc_type != "bank_statement" and extraction.invoice_date
                else None
            ),
            document_ref=(
                extraction.invoice_number
                if document.doc_type != "bank_statement"
                else None
            ),
            debit_account=debit_account,
            credit_account=credit_account,
            tax_code=mapping.tax_code,
            net=mapping.net,
            vat=mapping.vat,
            gross=mapping.gross,
            currency=(
                extraction.currency
                if document.doc_type != "bank_statement"
                else "EUR"
            ),
            text=mapping.booking_text,
            mapping_reason=mapping.reasoning,
            confidence=mapping.confidence,
            status="needs_review" if reasons else "ready_for_export",
            review_reasons=list(dict.fromkeys(reasons)),
            model=model_name,
            prompt_version=f"mapping-{PROMPT_VERSION}",
            idempotency_key=idempotency_key,
        )
        db.add(booking)
        created_bookings.append(booking)

    db.flush()
    all_bookings = (
        db.query(Booking)
        .filter(Booking.document_id == document.id)
        .all()
    )
    if document.status != "needs_review":
        document.status = (
            "ready_for_export"
            if all_bookings and all(item.status == "ready_for_export" for item in all_bookings)
            else "needs_review"
        )
    if document.status == "needs_review" and not document.error_message:
        document.error_message = "One or more generated bookings require human review."
    db.commit()
    return db.get(ExtractedDocument, document.id)
