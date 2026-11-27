import unittest
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import SecretStr
from sqlalchemy import create_engine, create_mock_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Counterparty, DriveFile, ExtractedDocument, LlmCallLog
from app.config import DEFAULT_ANTHROPIC_MODEL, settings
from app.services.accounting.anthropic_pipeline import call_structured, process_document
from app.services.accounting.pipeline import (
    ingest_ocr_record,
    load_skr03_catalog,
    normalize_counterparty_name,
    resolve_counterparty,
    retrieve_account_candidates,
    validate_account_mapping,
    validate_bank_statement_arithmetic,
    validate_invoice_arithmetic,
)
from app.services.accounting.pipeline_schemas import (
    BankStatementExtraction,
    DocumentClassification,
    InvoiceExtraction,
    parse_date,
    parse_decimal,
)


class AccountingPipelineTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        load_skr03_catalog(self.db)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_reference_catalog_count_and_flags_are_loaded(self):
        from app.models import Skr03Account

        self.assertEqual(self.db.query(Skr03Account).count(), 1813)
        self.assertEqual(self.db.get(Skr03Account, "8400").flags, ["AM"])

    def test_metadata_ddl_compiles_for_postgresql(self):
        statements = []
        engine = create_mock_engine(
            "postgresql+psycopg2://",
            lambda statement, *_: statements.append(
                str(statement.compile(dialect=engine.dialect))
            ),
        )
        Base.metadata.create_all(engine)
        self.assertTrue(any("CREATE TABLE booking" in statement for statement in statements))

    def test_candidate_retrieval_excludes_nonpostable_flags(self):
        candidates = retrieve_account_candidates(self.db, "Bürobedarf")
        account_numbers = {candidate["account_nr"] for candidate in candidates}
        self.assertIn("4930", account_numbers)
        self.assertNotIn("0001", account_numbers)
        self.assertNotIn("1400", account_numbers)

    def test_german_amount_rounding_and_date_parsing(self):
        self.assertEqual(parse_decimal("1.234,565"), Decimal("1234.57"))
        self.assertEqual(parse_decimal("-12,30 EUR"), Decimal("-12.30"))
        self.assertEqual(parse_date("03.11.2026"), date(2026, 11, 3))

    def test_invoice_arithmetic_flags_inconsistent_amounts(self):
        invoice = InvoiceExtraction.model_validate(
            {
                "supplier_or_customer_name": "Supplier GmbH",
                "line_items": [
                    {
                        "description": "Service",
                        "net": "100,00",
                        "vat_rate": "19",
                        "vat": "18,00",
                        "gross": "119,00",
                    }
                ],
                "total_net": "100,00",
                "vat_by_rate": {"19": "18,00"},
                "total_vat": "18,00",
                "total_gross": "118,00",
            }
        )
        self.assertTrue(validate_invoice_arithmetic(invoice))

    def test_bank_balance_continuity(self):
        statement = BankStatementExtraction.model_validate(
            {
                "opening_balance": "1000,00",
                "closing_balance": "950,00",
                "transactions": [
                    {"booking_date": "01.02.2026", "amount": "-50,00", "purpose": "Fee"}
                ],
            }
        )
        self.assertEqual(validate_bank_statement_arithmetic(statement), [])
        self.assertEqual(statement.transactions[0].booking_date, date(2026, 2, 1))

    def test_account_rules_reject_control_and_automatic_tax_code(self):
        control_issues = validate_account_mapping(
            self.db,
            debit_account="1400",
            credit_account="4930",
            tax_code=None,
            net=Decimal("100"),
            vat=Decimal("19"),
            gross=Decimal("119"),
            legal_form="ug_gmbh",
        )
        self.assertTrue(any("control account" in issue for issue in control_issues))

        automatic_issues = validate_account_mapping(
            self.db,
            debit_account="10000",
            credit_account="8400",
            tax_code="9",
            net=Decimal("100"),
            vat=Decimal("19"),
            gross=Decimal("119"),
            legal_form="ug_gmbh",
        )
        self.assertTrue(any("must not use a tax code" in issue for issue in automatic_issues))

    def test_counterparty_matching_and_sequential_account_allocation(self):
        first = resolve_counterparty(
            self.db,
            client_id=None,
            client_folder="client-a",
            kind="supplier",
            name="Müller GmbH",
            vat_id="DE 123456789",
        )
        self.db.commit()
        matched = resolve_counterparty(
            self.db,
            client_id=None,
            client_folder="client-a",
            kind="supplier",
            name="Mueller GmbH",
            vat_id="DE123456789",
        )
        next_supplier = resolve_counterparty(
            self.db,
            client_id=None,
            client_folder="client-a",
            kind="supplier",
            name="Another Supplier GmbH",
        )
        self.assertEqual(first.id, matched.id)
        self.assertEqual(first.account_nr, "70000")
        self.assertEqual(next_supplier.account_nr, "70001")
        self.assertEqual(normalize_counterparty_name("Müller GmbH"), "muller")
        self.assertEqual(self.db.query(Counterparty).count(), 2)

    def test_ocr_adapter_links_drive_file_period_and_is_idempotent(self):
        drive_file = DriveFile(
            client_folder="client-a",
            category="Accounting",
            year=2026,
            month=2,
            is_csv=False,
            filename="invoice.pdf",
            mime_type="application/pdf",
            size_bytes=123,
            drive_file_id="local_invoice",
            drive_folder_id="local_client",
        )
        self.db.add(drive_file)
        self.db.flush()
        payload = {"id": "ocr-1", "raw_text": "invoice text"}

        first = ingest_ocr_record(self.db, drive_file, payload)
        self.db.flush()
        second = ingest_ocr_record(self.db, drive_file, payload)

        self.assertEqual(first.id, second.id)
        self.assertEqual(second.year, 2026)
        self.assertEqual(second.month, 2)
        self.assertEqual(self.db.query(ExtractedDocument).count(), 1)

    def test_ocr_adapter_flags_multiple_invoice_references_for_manual_split(self):
        drive_file = DriveFile(
            client_folder="client-a",
            category="Accounting",
            year=2026,
            month=2,
            is_csv=False,
            filename="receipts.pdf",
            mime_type="application/pdf",
            size_bytes=123,
            drive_file_id="local_receipts",
            drive_folder_id="local_client",
        )
        self.db.add(drive_file)
        self.db.flush()
        document = ingest_ocr_record(
            self.db,
            drive_file,
            {
                "id": "ocr-receipts",
                "raw_text": (
                    "Rechnung Nr. INV-1001\nTotal 10 EUR\n"
                    "Rechnung Nr. INV-1002\nTotal 20 EUR"
                ),
            },
        )
        self.assertEqual(document.status, "needs_review")
        self.assertIn("Separate the documents", document.error_message)

    def test_document_extraction_stops_when_classified_other(self):
        drive_file = DriveFile(
            client_folder="client-a",
            category="Accounting",
            year=2026,
            month=2,
            is_csv=False,
            filename="admin.pdf",
            mime_type="application/pdf",
            size_bytes=123,
            drive_file_id="local_admin",
            drive_folder_id="local_client",
        )
        self.db.add(drive_file)
        self.db.flush()
        document = ingest_ocr_record(
            self.db,
            drive_file,
            {"id": "ocr-admin", "raw_text": "Payroll statement"},
        )
        self.db.commit()
        classification = DocumentClassification(
            doc_type="other", confidence=Decimal("0.99"), language="de"
        )
        with patch(
            "app.services.accounting.anthropic_pipeline.call_structured",
            return_value=(classification, "mock-model"),
        ) as call:
            result = process_document(self.db, document.id)
        self.assertEqual(result.status, "extracted")
        self.assertEqual(result.extraction_payload, {"stopped": "other"})
        self.assertEqual(call.call_count, 1)

    def test_anthropic_structured_call_logs_usage_without_cost_rates(self):
        drive_file = DriveFile(
            client_folder="client-a",
            category="Accounting",
            year=2026,
            month=2,
            is_csv=False,
            filename="invoice.pdf",
            mime_type="application/pdf",
            size_bytes=123,
            drive_file_id="local_llm_invoice",
            drive_folder_id="local_client",
        )
        self.db.add(drive_file)
        self.db.flush()
        document = ExtractedDocument(
            source_drive_file_id=drive_file.id,
            client_folder="client-a",
            year=2026,
            month=2,
            ocr_payload={"raw_text": "invoice"},
        )
        self.db.add(document)
        self.db.flush()

        result_block = SimpleNamespace(
            type="tool_use",
            name="submit_result",
            input={"doc_type": "other", "confidence": "0.95", "language": "de"},
        )
        response = SimpleNamespace(
            usage=SimpleNamespace(
                input_tokens=100,
                output_tokens=20,
                cache_creation_input_tokens=40,
                cache_read_input_tokens=10,
            ),
            content=[result_block],
        )
        messages = SimpleNamespace(create=unittest.mock.Mock(return_value=response))
        fake_client = SimpleNamespace(messages=messages)
        with (
            patch("anthropic.Anthropic", return_value=fake_client) as constructor,
            patch.object(settings, "anthropic_api_key", SecretStr("test-key")),
        ):
            classification, model = call_structured(
                self.db,
                document_id=document.id,
                stage="classification",
                model_name="test-model",
                prompt_version="test-v1",
                system_prompt="Cached account reference",
                user_prompt="Test text",
                result_model=DocumentClassification,
                cache_system_prompt=True,
            )

        self.assertEqual(classification.doc_type, "other")
        self.assertEqual(model, "test-model")
        self.assertTrue(constructor.called)
        request = messages.create.call_args.kwargs
        self.assertEqual(request["system"][0]["cache_control"]["type"], "ephemeral")
        call_log = self.db.query(LlmCallLog).one()
        self.assertEqual(call_log.input_tokens, 100)
        self.assertEqual(call_log.cache_write_tokens, 40)
        self.assertEqual(call_log.cache_read_tokens, 10)
        self.assertIsNone(call_log.cost)

    def test_classification_schema_rejects_unknown_type(self):
        with self.assertRaises(ValueError):
            DocumentClassification.model_validate(
                {"doc_type": "payroll", "confidence": "0.9", "language": "de"}
            )


if __name__ == "__main__":
    unittest.main()
