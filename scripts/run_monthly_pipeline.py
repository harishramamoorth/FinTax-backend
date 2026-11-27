import argparse
import logging
import time
import uuid

from app.database import SessionLocal
from app.models import AnthropicBatchRun, ExtractedDocument
from app.services.accounting.anthropic_pipeline import map_document
from app.services.accounting.monthly_batches import (
    collect_monthly_batch,
    submit_monthly_classification,
)

logger = logging.getLogger("fintax.accounting.monthly_job")


def main() -> None:
    parser = argparse.ArgumentParser(description="Process one client's monthly accounting documents.")
    parser.add_argument("--client-id", type=uuid.UUID)
    parser.add_argument("--year", type=int)
    parser.add_argument("--month", type=int, choices=range(1, 13))
    parser.add_argument("--poll-seconds", type=int, default=30)
    parser.add_argument("--timeout-hours", type=int, default=24)
    parser.add_argument("--resume-run-id", type=uuid.UUID)
    args = parser.parse_args()
    if args.poll_seconds < 5 or args.timeout_hours < 1:
        parser.error("poll-seconds must be at least 5 and timeout-hours at least 1")

    deadline = time.monotonic() + args.timeout_hours * 3600
    with SessionLocal() as db:
        if args.resume_run_id:
            resume_run = db.get(AnthropicBatchRun, args.resume_run_id)
            if resume_run is None:
                raise SystemExit(f"Batch run {args.resume_run_id} was not found.")
            args.client_id = resume_run.client_id
            args.year = resume_run.year
            args.month = resume_run.month
            pending_runs = [args.resume_run_id]
        else:
            if args.client_id is None or args.year is None or args.month is None:
                parser.error("--client-id, --year, and --month are required unless --resume-run-id is supplied")
            first_run = submit_monthly_classification(
                db,
                client_id=args.client_id,
                year=args.year,
                month=args.month,
            )
            pending_runs = [first_run.id]
        while pending_runs:
            run_id = pending_runs.pop(0)
            result = collect_monthly_batch(db, run_id)
            while result["status"] == "processing":
                if time.monotonic() >= deadline:
                    raise SystemExit(
                        f"Batch {run_id} is still processing; its run ID is persisted for later polling."
                    )
                time.sleep(args.poll_seconds)
                result = collect_monthly_batch(db, run_id)
            if result["status"] != "completed":
                raise SystemExit(f"Monthly batch run ended with status {result['status']}.")
            pending_runs.extend(
                uuid.UUID(next_id) for next_id in result.get("next_run_ids", [])
            )

        documents = (
            db.query(ExtractedDocument)
            .filter(
                ExtractedDocument.client_id == args.client_id,
                ExtractedDocument.year == args.year,
                ExtractedDocument.month == args.month,
                ExtractedDocument.status == "extracted",
                ExtractedDocument.extraction_payload.is_not(None),
                ExtractedDocument.doc_type.in_(
                    ("invoice_incoming", "invoice_outgoing", "receipt", "bank_statement")
                ),
            )
            .all()
        )
        mapped = 0
        needs_review = 0
        failed = 0
        for document in documents:
            try:
                mapped_document = map_document(db, document)
                if mapped_document.status in {"ready_for_export", "mapped"}:
                    mapped += 1
                else:
                    needs_review += 1
            except Exception:
                db.rollback()
                failed += 1
                logger.exception("Mapping failed for document_id=%s", document.id)
        print(
            f"Monthly processing finished: {len(documents)} extracted, {mapped} mapped, "
            f"{needs_review} need review, {failed} mapping errors."
        )


if __name__ == "__main__":
    main()
