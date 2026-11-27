import unittest
import uuid
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import DEFAULT_ANTHROPIC_MODEL
from app.database import Base
from app.models import AnthropicBatchRun, ClientAccount, DriveFile, ExtractedDocument
from app.services.accounting.monthly_batches import (
    collect_monthly_batch,
    submit_monthly_classification,
)


class FakeBatches:
    def __init__(self):
        self.requests = {}
        self.results_by_id = {}

    def create(self, *, requests):
        batch_id = f"batch-{len(self.requests) + 1}"
        self.requests[batch_id] = list(requests)
        return SimpleNamespace(id=batch_id)

    def retrieve(self, _batch_id):
        return SimpleNamespace(
            processing_status="ended",
            created_at="2026-02-01T10:00:00Z",
            ended_at="2026-02-01T10:00:10Z",
        )

    def results(self, batch_id):
        return iter(self.results_by_id[batch_id])


def _success(custom_id, payload):
    return SimpleNamespace(
        custom_id=custom_id,
        result=SimpleNamespace(
            type="succeeded",
            message=SimpleNamespace(
                model="claude-test",
                content=[
                    SimpleNamespace(type="tool_use", name="submit_result", input=payload)
                ],
                usage=SimpleNamespace(
                    input_tokens=100,
                    output_tokens=50,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=0,
                ),
            ),
        ),
    )


class MonthlyBatchTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.client_id = uuid.uuid4()
        client = ClientAccount(
            id=self.client_id,
            username="monthly-client",
            password_hash="unused",
            company_name="Monthly Test GmbH",
            client_folder="monthly_test",
        )
        self.db.add(client)
        drive_file = DriveFile(
            client_folder=client.client_folder,
            category="Accounting",
            year=2026,
            month=2,
            is_csv=False,
            filename="invoice.pdf",
            mime_type="application/pdf",
            size_bytes=123,
            drive_file_id=f"batch-source-{uuid.uuid4().hex}",
            drive_folder_id="source-folder",
        )
        self.db.add(drive_file)
        self.db.flush()
        self.document = ExtractedDocument(
            source_drive_file_id=drive_file.id,
            client_id=self.client_id,
            client_folder=client.client_folder,
            year=2026,
            month=2,
            status="unprocessed",
            ocr_payload={"raw_text": "Invoice total 119.00 EUR"},
        )
        self.db.add(self.document)
        self.db.commit()
        self.batch_api = FakeBatches()
        self.client = SimpleNamespace(
            messages=SimpleNamespace(batches=self.batch_api)
        )

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_monthly_classification_chains_into_extraction_batch(self):
        classification = submit_monthly_classification(
            self.db,
            client_id=self.client_id,
            year=2026,
            month=2,
            anthropic_client=self.client,
        )
        request = self.batch_api.requests[classification.anthropic_batch_id][0]
        self.assertEqual(request["custom_id"], str(self.document.id))
        self.assertEqual(request["params"]["model"], DEFAULT_ANTHROPIC_MODEL)
        self.assertEqual(request["params"]["tool_choice"]["name"], "submit_result")

        self.batch_api.results_by_id[classification.anthropic_batch_id] = [
            _success(
                str(self.document.id),
                {"doc_type": "invoice_incoming", "confidence": "0.99", "language": "de"},
            )
        ]
        collected = collect_monthly_batch(
            self.db, classification.id, anthropic_client=self.client
        )
        self.assertEqual(collected["status"], "completed")
        self.assertEqual(collected["next_stage"], "extraction")
        repeated_poll = collect_monthly_batch(
            self.db, classification.id, anthropic_client=self.client
        )
        self.assertEqual(repeated_poll["next_run_id"], collected["next_run_id"])
        extraction_run = self.db.get(
            AnthropicBatchRun, uuid.UUID(collected["next_run_id"])
        )
        self.assertIsNotNone(extraction_run)
        self.assertEqual(
            self.batch_api.requests[extraction_run.anthropic_batch_id][0]["params"]["model"],
            DEFAULT_ANTHROPIC_MODEL,
        )

        self.batch_api.results_by_id[extraction_run.anthropic_batch_id] = [
            _success(
                str(self.document.id),
                {
                    "supplier_or_customer_name": "Supplier GmbH",
                    "invoice_date": "2026-02-01",
                    "currency": "EUR",
                    "line_items": [
                        {
                            "description": "Office supplies",
                            "net": "100.00",
                            "vat_rate": "19",
                            "vat": "19.00",
                            "gross": "119.00",
                        }
                    ],
                    "total_net": "100.00",
                    "vat_by_rate": {"19": "19.00"},
                    "total_vat": "19.00",
                    "total_gross": "119.00",
                    "field_confidence": {},
                },
            )
        ]
        final = collect_monthly_batch(
            self.db, extraction_run.id, anthropic_client=self.client
        )
        self.db.refresh(self.document)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(self.document.status, "extracted")
        self.assertEqual(self.document.extraction_payload["total_gross"], "119.00")

    def test_duplicate_monthly_submission_is_blocked_while_a_run_is_active(self):
        submit_monthly_classification(
            self.db,
            client_id=self.client_id,
            year=2026,
            month=2,
            anthropic_client=self.client,
        )
        with self.assertRaisesRegex(ValueError, "already active"):
            submit_monthly_classification(
                self.db,
                client_id=self.client_id,
                year=2026,
                month=2,
                anthropic_client=self.client,
            )

    def test_missing_batch_result_is_visible_as_failed_document(self):
        run = submit_monthly_classification(
            self.db,
            client_id=self.client_id,
            year=2026,
            month=2,
            anthropic_client=self.client,
        )
        self.batch_api.results_by_id[run.anthropic_batch_id] = []
        collect_monthly_batch(self.db, run.id, anthropic_client=self.client)
        self.db.refresh(self.document)
        self.assertEqual(self.document.status, "failed")
        self.assertIn("without a result", self.document.error_message)

    def test_invalid_structured_result_is_retried_once_then_sent_to_review(self):
        run = submit_monthly_classification(
            self.db,
            client_id=self.client_id,
            year=2026,
            month=2,
            anthropic_client=self.client,
        )
        self.batch_api.results_by_id[run.anthropic_batch_id] = [
            _success(str(self.document.id), {"doc_type": "unknown"})
        ]
        first = collect_monthly_batch(self.db, run.id, anthropic_client=self.client)
        retry_run = self.db.get(
            AnthropicBatchRun, uuid.UUID(first["next_run_id"])
        )
        self.assertEqual(retry_run.attempt, 2)

        self.batch_api.results_by_id[retry_run.anthropic_batch_id] = [
            _success(str(self.document.id), {"doc_type": "unknown"})
        ]
        second = collect_monthly_batch(
            self.db, retry_run.id, anthropic_client=self.client
        )
        self.db.refresh(self.document)
        self.assertIsNone(second["next_run_id"])
        self.assertEqual(self.document.status, "needs_review")


if __name__ == "__main__":
    unittest.main()
