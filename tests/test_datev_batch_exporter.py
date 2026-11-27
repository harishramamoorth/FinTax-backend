import unittest
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import uuid
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base
from app.models import (
    Booking,
    ClientAccount,
    ClientAccountingSettings,
    DriveFile,
    ExtractedDocument,
    ExportBatch,
    Skr03Account,
)
from app.services.accounting import datev_batch_exporter
from app.services.accounting.datev_batch_exporter import (
    DatevSchemaNotVerified,
    create_datev_batch,
    load_verified_schemas,
    render_csv,
    validate_csv_bytes,
)


class MockDrive:
    def __init__(self, fail_on_upload=None):
        self.fail_on_upload = fail_on_upload
        self.upload_count = 0
        self.files = {}

    def ensure_path(self, _parts):
        return "mock-export-folder"

    def list_files(self, _folder_id):
        return [{"id": file_id, "name": name} for file_id, name in self.files.items()]

    def trash(self, file_id):
        self.files.pop(file_id, None)

    def upload(self, *, filename, **_kwargs):
        self.upload_count += 1
        if self.upload_count == self.fail_on_upload:
            raise RuntimeError("simulated Drive outage")
        self.files[filename] = filename


class DatevBatchExporterTests(unittest.TestCase):
    def setUp(self):
        self.schema = {
            "verified": True,
            "file_type": "Buchungsstapel",
            "delimiter": ";",
            "line_terminator": "\r\n",
            "metadata_header": ["{format_name}", "{year}", "{month}"],
            "column_headers": ["Betrag", "Buchungstext"],
            "row_fields": [
                {"source": "gross", "format": "decimal_de"},
                {"source": "text"},
            ],
        }
        self.metadata = {"format_name": "EXTF", "year": 2026, "month": "02"}

    def test_writer_uses_decimal_commas_quotes_and_crlf(self):
        content = render_csv(
            self.schema,
            [{"gross": Decimal("1234.56"), "text": 'Büro "A"'}],
            self.metadata,
            "cp1252",
        )
        self.assertIn(b'"1234,56";"B\xfcro ""A"""', content)
        self.assertIn(b"\r\n", content)
        self.assertNotIn(b"\n", content.replace(b"\r\n", b""))
        validate_csv_bytes(content, self.schema, "cp1252", expected_rows=1)

    def test_unverified_reference_schemas_block_exports(self):
        schema_dir = Path(__file__).resolve().parents[1] / "data" / "datev"
        with self.assertRaises(DatevSchemaNotVerified):
            load_verified_schemas(schema_dir)

    def test_writer_rejects_unrepresentable_text(self):
        with self.assertRaises(ValueError):
            render_csv(
                self.schema,
                [{"gross": Decimal("1.00"), "text": "unsupported \u2603"}],
                self.metadata,
                "cp1252",
            )

    def test_csv_validator_rejects_wrong_row_width(self):
        broken_schema = dict(self.schema)
        broken_schema["row_fields"] = [{"source": "gross", "format": "decimal_de"}]
        with self.assertRaises(ValueError):
            render_csv(
                broken_schema,
                [{"gross": Decimal("1.00")}],
                self.metadata,
                "cp1252",
            )

    def test_partial_drive_upload_is_retryable_and_only_complete_upload_exports_bookings(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        db = Session()
        client_id = uuid.uuid4()
        client = ClientAccount(
            id=client_id,
            username="export-client",
            password_hash="unused",
            company_name="Export Test GmbH",
            client_folder="export_test",
        )
        db.add(client)
        db.add(
            ClientAccountingSettings(
                client_id=client_id,
                consultant_number="12345",
                datev_client_number="12345",
                fiscal_year_start="20260101",
                tax_code_by_vat_rate={"19": "9"},
                export_enabled=True,
            )
        )
        account = Skr03Account(
            account_nr="4930",
            name_de="Buerobedarf",
            account_class="4",
            account_group="Operating costs",
        )
        db.add(account)
        drive_file = DriveFile(
            client_folder=client.client_folder,
            category="Accounting",
            year=2026,
            month=2,
            is_csv=False,
            filename="invoice.pdf",
            mime_type="application/pdf",
            size_bytes=123,
            drive_file_id="mock-source-file",
            drive_folder_id="mock-source-folder",
        )
        db.add(drive_file)
        db.flush()
        document = ExtractedDocument(
            source_drive_file_id=drive_file.id,
            client_id=client_id,
            client_folder=client.client_folder,
            year=2026,
            month=2,
            status="mapped",
            doc_type="invoice_incoming",
            ocr_payload={"raw_text": "invoice"},
            extraction_payload={},
        )
        db.add(document)
        db.flush()
        booking = Booking(
            document_id=document.id,
            client_id=client_id,
            client_folder=client.client_folder,
            year=2026,
            month=2,
            booking_date=datetime(2026, 2, 1),
            document_date=datetime(2026, 2, 1),
            debit_account="4930",
            credit_account="1200",
            tax_code="9",
            net=Decimal("100.00"),
            vat=Decimal("19.00"),
            gross=Decimal("119.00"),
            currency="EUR",
            text="Office supplies",
            confidence=Decimal("0.95"),
            status="ready_for_export",
            review_reasons=[],
            idempotency_key=uuid.uuid4().hex,
        )
        db.add(booking)
        db.commit()

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            schema_dir = temp_root / "schemas"
            schema_dir.mkdir()
            schemas = {
                "buchungen": (
                    "Buchungsstapel",
                    "EXTF_Buchungen_{timestamp}_{year}_{month}.csv",
                    ["Betrag", "Buchungstext"],
                    [
                        {"source": "gross", "format": "decimal_de"},
                        {"source": "text"},
                    ],
                ),
                "personenkonten": (
                    "Debitoren-Kreditoren",
                    "EXTF_Personenkonten_{timestamp}_{year}.csv",
                    ["Kontonummer", "Name"],
                    [{"source": "account_nr"}, {"source": "name"}],
                ),
                "sachkonten": (
                    "Sachkontenbeschriftungen",
                    "EXTF_Sachkonten_{timestamp}_{year}.csv",
                    ["Kontonummer", "Name"],
                    [{"source": "account_nr"}, {"source": "name"}],
                ),
            }
            for key, (file_type, filename_pattern, headers, row_fields) in schemas.items():
                (schema_dir / f"{key}.json").write_text(
                    json.dumps(
                        {
                            "verified": True,
                            "file_type": file_type,
                            "delimiter": ";",
                            "line_terminator": "\r\n",
                            "metadata_header": ["{format_name}", "{timestamp}", "{year}"],
                            "column_headers": headers,
                            "row_fields": row_fields,
                            "filename_pattern": filename_pattern,
                        }
                    ),
                    encoding="utf-8",
                )
            patched_file = temp_root / "app" / "services" / "accounting" / "datev_batch_exporter.py"
            patched_file.parent.mkdir(parents=True)
            patched_file.touch()
            failed_drive = MockDrive(fail_on_upload=2)
            with (
                patch.object(settings, "datev_export_enabled", True),
                patch.object(settings, "datev_encoding", "cp1252"),
                patch.object(datev_batch_exporter, "__file__", str(patched_file)),
            ):
                with self.assertRaisesRegex(RuntimeError, "Drive upload failed"):
                    create_datev_batch(
                        db,
                        client_id=client_id,
                        year=2026,
                        month=2,
                        drive_service=failed_drive,
                        schema_dir=schema_dir,
                    )

                db.refresh(booking)
                pending = db.query(ExportBatch).one()
                self.assertEqual(booking.status, "ready_for_export")
                self.assertEqual(booking.exported_at, None)
                self.assertEqual(pending.status, "pending")
                original_timestamp = pending.timestamp

                successful_drive = MockDrive()
                result = create_datev_batch(
                    db,
                    client_id=client_id,
                    year=2026,
                    month=2,
                    drive_service=successful_drive,
                    schema_dir=schema_dir,
                )

            db.refresh(booking)
            self.assertEqual(result["timestamp"], original_timestamp)
            self.assertEqual(len(successful_drive.files), 3)
            self.assertEqual(booking.status, "exported")
            self.assertIsNotNone(booking.exported_at)

        db.close()
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
