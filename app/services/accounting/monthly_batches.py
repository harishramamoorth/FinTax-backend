import logging
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.config import DEFAULT_ANTHROPIC_MODEL, settings
from app.models import AnthropicBatchRun, ExtractedDocument, LlmCallLog
from .anthropic_pipeline import (
    PROMPT_VERSION,
    _read_prompt,
)
from .pipeline import validate_bank_statement_arithmetic, validate_invoice_arithmetic
from .pipeline_schemas import (
    BankStatementExtraction,
    DocumentClassification,
    InvoiceExtraction,
)

logger = logging.getLogger("fintax.accounting.batches")


def _client(client: Any | None = None) -> Any:
    if client is not None:
        return client
    api_key = settings.anthropic_api_key
    if api_key is None or not api_key.get_secret_value().strip():
        raise RuntimeError("ANTHROPIC_API_KEY is required to submit monthly processing.")
    from anthropic import Anthropic

    return Anthropic(api_key=api_key.get_secret_value())


def _request(document: ExtractedDocument, stage: str) -> dict[str, Any]:
    raw_text = str(document.ocr_payload.get("raw_text") or "").strip()
    if stage == "classification":
        result_model = DocumentClassification
        system_prompt = _read_prompt("classification_v1.txt")
        user_prompt = f"OCR text:\n{raw_text}"
    elif document.doc_type == "bank_statement":
        result_model = BankStatementExtraction
        system_prompt = _read_prompt("extraction_bank_v1.txt")
        user_prompt = f"Document type: {document.doc_type}\nOCR text:\n{raw_text}"
    else:
        result_model = InvoiceExtraction
        system_prompt = _read_prompt("extraction_invoice_v1.txt")
        user_prompt = f"Document type: {document.doc_type}\nOCR text:\n{raw_text}"

    return {
        "custom_id": str(document.id),
        "params": {
            "model": DEFAULT_ANTHROPIC_MODEL,
            "max_tokens": 3000,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "tools": [
                {
                    "name": "submit_result",
                    "description": "Return the required structured result.",
                    "input_schema": result_model.model_json_schema(),
                }
            ],
            "tool_choice": {"type": "tool", "name": "submit_result"},
        },
    }


def _submit(
    db: Session,
    documents: list[ExtractedDocument],
    *,
    stage: str,
    client: Any,
    attempt: int = 1,
) -> AnthropicBatchRun:
    if not documents:
        raise ValueError(f"No documents are ready for the {stage} batch.")

    run = AnthropicBatchRun(
        client_id=documents[0].client_id,
        client_folder=documents[0].client_folder,
        year=documents[0].year,
        month=documents[0].month,
        stage=stage,
        attempt=attempt,
        document_ids={str(document.id): str(document.id) for document in documents},
        status="submitting",
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    try:
        response = client.messages.batches.create(
            requests=[_request(document, stage) for document in documents]
        )
    except Exception as error:
        run.status = "failed"
        run.error_message = "Anthropic batch submission failed."
        for document in documents:
            document.status = "failed"
            document.error_message = "Monthly Anthropic batch submission failed."
        db.commit()
        logger.exception("Anthropic batch submission failed for batch_run_id=%s", run.id)
        raise RuntimeError("Anthropic batch submission failed.") from error
    run.anthropic_batch_id = response.id
    run.status = "processing"
    db.commit()
    return run


def submit_monthly_classification(
    db: Session,
    *,
    client_id: UUID,
    year: int,
    month: int,
    anthropic_client: Any | None = None,
) -> AnthropicBatchRun:
    active_run = (
        db.query(AnthropicBatchRun.id)
        .filter(
            AnthropicBatchRun.client_id == client_id,
            AnthropicBatchRun.year == year,
            AnthropicBatchRun.month == month,
            AnthropicBatchRun.status.in_(("submitting", "processing")),
        )
        .first()
    )
    if active_run:
        raise ValueError("A monthly Anthropic batch is already active for this client and period.")
    client = _client(anthropic_client)
    documents = (
        db.query(ExtractedDocument)
        .filter(
            ExtractedDocument.client_id == client_id,
            ExtractedDocument.year == year,
            ExtractedDocument.month == month,
            ExtractedDocument.status == "unprocessed",
        )
        .order_by(ExtractedDocument.created_at, ExtractedDocument.id)
        .all()
    )
    if not documents:
        raise ValueError("No unprocessed accounting documents exist for this period.")

    ready = []
    for document in documents:
        if str(document.ocr_payload.get("raw_text") or "").strip():
            ready.append(document)
        else:
            document.status = "needs_review"
            document.error_message = "OCR record did not contain readable text."
    db.commit()
    if not ready:
        raise ValueError("No documents with readable OCR text are available for batching.")
    return _submit(db, ready, stage="classification", client=client)


def _record_result(
    db: Session,
    document: ExtractedDocument,
    *,
    run: AnthropicBatchRun,
    result: Any,
    latency_ms: int,
) -> str:
    result_type = getattr(result, "type", "errored")
    if result_type != "succeeded":
        document.status = "failed"
        document.error_message = f"Anthropic batch request {result_type}."
        return "failed"

    message = result.message
    usage = message.usage
    content = next(
        (
            block
            for block in message.content
            if getattr(block, "type", None) == "tool_use"
            and getattr(block, "name", None) == "submit_result"
        ),
        None,
    )
    output = getattr(content, "input", None)
    model_name = str(getattr(message, "model", DEFAULT_ANTHROPIC_MODEL))
    log = LlmCallLog(
        document_id=document.id,
        stage=run.stage,
        model=model_name,
        prompt_version=f"{run.stage}-{PROMPT_VERSION}",
        input_tokens=int(usage.input_tokens),
        output_tokens=int(usage.output_tokens),
        cache_write_tokens=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
        cache_read_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        latency_ms=latency_ms,
        status="succeeded" if isinstance(output, dict) else "invalid_output",
        error_code=None if isinstance(output, dict) else "missing_tool_result",
    )
    db.add(log)

    if not isinstance(output, dict):
        if run.attempt == 1:
            return "retry"
        document.status = "needs_review"
        document.error_message = "Anthropic batch did not return a structured result after retry."
        return "review"
    try:
        if run.stage == "classification":
            classification = DocumentClassification.model_validate(output)
            document.doc_type = classification.doc_type
            document.language = classification.language
            document.confidence = classification.confidence
            if classification.doc_type == "other":
                document.status = "extracted"
                document.extraction_payload = {"stopped": "other"}
                document.error_message = None
            else:
                document.status = "classified"
                document.error_message = None
            return "succeeded"

        if document.doc_type == "bank_statement":
            extraction = BankStatementExtraction.model_validate(output)
            issues = validate_bank_statement_arithmetic(extraction)
        else:
            extraction = InvoiceExtraction.model_validate(output)
            issues = validate_invoice_arithmetic(extraction)
        document.extraction_payload = extraction.model_dump(mode="json")
        confidence_low = (
            document.confidence is not None
            and document.confidence < settings.booking_review_confidence_threshold
        )
        if issues or confidence_low:
            document.status = "needs_review"
            document.error_message = " ".join(issues + (
                ["Document classification confidence is below the review threshold."]
                if confidence_low
                else []
            ))
            return "review"
        document.status = "extracted"
        document.error_message = None
        return "succeeded"
    except (ValidationError, ValueError) as error:
        log.status = "invalid_output"
        log.error_code = "schema_validation"
        if run.attempt == 1:
            return "retry"
        document.status = "needs_review"
        document.error_message = f"Batch output failed validation: {str(error)[:800]}"
        return "review"


def collect_monthly_batch(
    db: Session,
    run_id: UUID,
    *,
    anthropic_client: Any | None = None,
) -> dict[str, Any]:
    run = db.get(AnthropicBatchRun, run_id)
    if run is None:
        raise ValueError("Monthly batch run was not found.")
    if run.status != "processing" or not run.anthropic_batch_id:
        return {
            "run_id": str(run.id),
            "status": run.status,
            "result_summary": run.result_summary,
            "next_run_id": run.next_run_ids[0] if run.next_run_ids else None,
            "next_run_ids": run.next_run_ids or [],
        }

    client = _client(anthropic_client)
    batch = client.messages.batches.retrieve(run.anthropic_batch_id)
    processing_status = str(getattr(batch, "processing_status", "in_progress"))
    if processing_status != "ended":
        if processing_status in {"canceled", "expired"}:
            run.status = "failed"
            run.error_message = f"Anthropic batch {processing_status}."
            for document_id in run.document_ids.values():
                document = db.get(ExtractedDocument, UUID(document_id))
                if document is not None:
                    document.status = "failed"
                    document.error_message = f"Anthropic batch {processing_status}."
            db.commit()
        return {
            "run_id": str(run.id),
            "status": run.status,
            "processing_status": processing_status,
            "next_run_id": None,
        }
    started_at = getattr(batch, "created_at", None)
    ended_at = getattr(batch, "ended_at", None)
    if not started_at or not ended_at:
        raise RuntimeError("Ended Anthropic batch did not include timing metadata.")
    try:
        started = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        ended = datetime.fromisoformat(str(ended_at).replace("Z", "+00:00"))
        batch_duration_ms = max(0, int((ended - started).total_seconds() * 1000))
    except (TypeError, ValueError) as error:
        raise RuntimeError("Anthropic batch timing metadata was invalid.") from error
    per_request_latency_ms = batch_duration_ms // max(1, len(run.document_ids))

    counts = {"succeeded": 0, "failed": 0, "review": 0, "retry": 0}
    seen: set[str] = set()
    extraction_documents: list[ExtractedDocument] = []
    retry_documents: list[ExtractedDocument] = []
    for item in client.messages.batches.results(run.anthropic_batch_id):
        custom_id = str(item.custom_id)
        document_id = run.document_ids.get(custom_id)
        document = db.get(ExtractedDocument, UUID(document_id)) if document_id else None
        if document is None:
            logger.warning("Batch result references unknown document for batch_run_id=%s", run.id)
            continue
        seen.add(custom_id)
        outcome = _record_result(
            db,
            document,
            run=run,
            result=item.result,
            latency_ms=per_request_latency_ms,
        )
        counts[outcome] += 1
        if outcome == "retry":
            retry_documents.append(document)
        if run.stage == "classification" and outcome == "succeeded" and document.status == "classified":
            extraction_documents.append(document)

    for custom_id, document_id in run.document_ids.items():
        if custom_id not in seen:
            document = db.get(ExtractedDocument, UUID(document_id))
            if document is not None:
                document.status = "failed"
                document.error_message = "Anthropic batch ended without a result for this document."
                counts["failed"] += 1

    run.status = "completed"
    run.result_summary = counts
    db.commit()
    next_runs = []
    if retry_documents and run.attempt == 1:
        next_runs.append(
            _submit(
                db,
                retry_documents,
                stage=run.stage,
                client=client,
                attempt=2,
            )
        )
    if run.stage == "classification" and extraction_documents:
        next_runs.append(
            _submit(
                db,
                extraction_documents,
                stage="extraction",
                client=client,
            )
        )
    run.next_run_ids = [str(next_run.id) for next_run in next_runs]
    db.commit()
    return {
        "run_id": str(run.id),
        "status": run.status,
        "stage": run.stage,
        "result_summary": counts,
        "next_run_id": run.next_run_ids[0] if run.next_run_ids else None,
        "next_run_ids": run.next_run_ids,
        "next_stage": next_runs[0].stage if next_runs else None,
    }
