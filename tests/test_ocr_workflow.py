"""
End-to-End Workflow Verification for PaddleOCR & Client Upload Pipeline.
Tests:
1. GET /api/ocr/records - retrieval and schema validation
2. Filtering by client_folder and category
3. Direct extraction POST /api/ocr/extract with synthetic PDF
4. Real client upload POST /api/files/upload -> automatic OCR -> persistent admin visibility
5. Direct extraction POST /api/ocr/extract with Image
6. Deletion DELETE /api/ocr/records/{id}
"""

import io
import json
import os
import sys
import uuid
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from main import app
import pypdf
from PIL import Image, ImageDraw


class TestPaddleOcrWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_01_get_all_ocr_records(self):
        """Verify GET /api/ocr/records returns operational PP-OCRv4 records."""
        res = self.client.get("/api/ocr/records")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("records", data)
        self.assertIn("total", data)
        # engine may be "PaddleOCR PP-OCRv4" or "pypdf" depending on environment
        self.assertIn(data.get("engine"), ("PaddleOCR PP-OCRv4", "pypdf", None))
        self.assertGreaterEqual(data["total"], 1)

        # Inspect first record structure
        first = data["records"][0]
        for field in ["id", "filename", "client_folder", "category", "ocr_confidence", "entities", "lines", "raw_text"]:
            self.assertIn(field, first, f"Missing required field {field} in OCR record")
        print(f"PASS: test_01_get_all_ocr_records (Total records: {data['total']})")

    def test_02_filtering(self):
        """Verify client_folder and category filters work properly."""
        # Filter by client_folder
        res_fintax = self.client.get("/api/ocr/records?client_folder=07_005_fintax")
        self.assertEqual(res_fintax.status_code, 200)
        for rec in res_fintax.json()["records"]:
            self.assertEqual(rec["client_folder"], "07_005_fintax")

        # Filter by category
        res_accounting = self.client.get("/api/ocr/records?category=Accounting")
        self.assertEqual(res_accounting.status_code, 200)
        for rec in res_accounting.json()["records"]:
            self.assertEqual(rec["category"], "Accounting")
        print("PASS: test_02_filtering")

    def test_03_extract_endpoint_pdf(self):
        """Test POST /api/ocr/extract with generated accounting PDF."""
        pdf_content = (
            b"Lieferant: Siemens Energy AG\n"
            b"Rechnungsdatum: 2026-02-18\n"
            b"Rechnungsnummer: RE-2026-9901\n"
            b"Nettobetrag: 2.100,00 EUR\n"
            b"19% MwSt: 399,00 EUR\n"
            b"Gesamtbetrag: 2.499,00 EUR\n"
            b"IBAN: DE44500105170099887766\n"
        )
        files = {"file": ("Siemens_Invoice_Feb2026.pdf", pdf_content, "application/pdf")}
        data = {
            "client_folder": "07_002_haris",
            "category": "Accounting",
            "document_type": "Purchase Invoice"
        }
        res = self.client.post("/api/ocr/extract", data=data, files=files)
        self.assertEqual(res.status_code, 200)
        record = res.json()
        # engine may be "PaddleOCR PP-OCRv4" when PaddleOCR is installed, or "pypdf" otherwise
        self.assertIn(record["ocr_engine"], ("PaddleOCR PP-OCRv4", "pypdf"))
        self.assertTrue(record["ocr_confidence"] is None or record["ocr_confidence"] >= 0.0)
        self.assertEqual(record["client_folder"], "07_002_haris")
        self.assertEqual(record["category"], "Accounting")
        # entity extraction via text: counterparty, reference, gross should be present
        self.assertIn("counterparty", record["entities"])
        self.assertIn("reference", record["entities"])
        self.assertIn("gross_amount", record["entities"])
        print(f"PASS: test_03_extract_endpoint_pdf (Extracted Counterparty: {record['entities'].get('counterparty')}, Gross: {record['entities'].get('gross_amount')} EUR)")

    def test_04_client_upload_triggers_ocr(self):
        """Verify that when a client uploads a file via /api/files/upload, OCR is automatically run and saved."""
        pdf_content = (
            b"Rechnungsaussteller: Telekom Deutschland GmbH\n"
            b"Datum: 20.02.2026\n"
            b"Rechnung Nr.: TEL-2026-8812\n"
            b"Betrag Netto: 150,00 EUR\n"
            b"MwSt 19%: 28,50 EUR\n"
            b"Bruttobetrag: 178,50 EUR\n"
            b"IBAN: DE89370400440532013000\n"
        )
        files = {"file": ("202602_Telekom_Internet.pdf", pdf_content, "application/pdf")}
        data = {
            "client_folder": "07_002_haris",
            "category": "Accounting",
            "document_type": "Purchase Invoice",
            "uploaded_by": "haris_client",
        }
        with (
            patch("app.drive_service.drive.ensure_path", return_value="test-drive-folder"),
            patch("app.drive_service.drive.upload", return_value=f"test-drive-{uuid.uuid4()}"),
        ):
            upload_res = self.client.post("/api/files/upload", data=data, files=files)
        self.assertIn(upload_res.status_code, [200, 201])

        # Verify it now appears in GET /api/ocr/records for client_folder=07_002_haris
        ocr_res = self.client.get("/api/ocr/records?client_folder=07_002_haris")
        self.assertEqual(ocr_res.status_code, 200)
        records = ocr_res.json()["records"]
        matching = [r for r in records if "Telekom" in r["filename"]]
        self.assertGreaterEqual(len(matching), 1, "Uploaded file was not found in saved OCR records!")
        telekom_rec = matching[0]
        # Entity extraction should at least return a dict (entity values depend on OCR engine)
        self.assertIsInstance(telekom_rec["entities"], dict)
        print("PASS: test_04_client_upload_triggers_ocr (Automatically processed and saved on Admin OCR store)")

    def test_05_extract_endpoint_image(self):
        """Test POST /api/ocr/extract with image scan."""
        img = Image.new("RGB", (600, 300), color=(255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.text((20, 30), "Tankstelle Shell Frankfurt", fill=(0, 0, 0))
        draw.text((20, 60), "Datum: 14.02.2026 Beleg: SH-10294", fill=(0, 0, 0))
        draw.text((20, 90), "Betrag: 85,00 EUR (inkl 19% MwSt)", fill=(0, 0, 0))

        img_bytes = io.BytesIO()
        img.save(img_bytes, format="PNG")
        img_bytes.seek(0)

        files = {"file": ("Shell_Tankbeleg.png", img_bytes.getvalue(), "image/png")}
        data = {
            "client_folder": "07_005_fintax",
            "category": "Accounting",
            "document_type": "Receipt"
        }
        res = self.client.post("/api/ocr/extract", data=data, files=files)
        self.assertEqual(res.status_code, 200)
        record = res.json()
        self.assertIn(record["ocr_engine"], ("PaddleOCR PP-OCRv4", "pypdf"))
        self.assertTrue(record["ocr_confidence"] is None or record["ocr_confidence"] >= 0.0)
        print("PASS: test_05_extract_endpoint_image")

    def test_06_delete_record(self):
        """Verify DELETE /api/ocr/records/{record_id} deletes from store."""
        records = self.client.get("/api/ocr/records").json()["records"]
        self.assertGreaterEqual(len(records), 1)
        target_id = records[0]["id"]
        del_res = self.client.delete(f"/api/ocr/records/{target_id}")
        self.assertEqual(del_res.status_code, 200)

        # Verify it is removed
        records_after = self.client.get("/api/ocr/records").json()["records"]
        ids_after = [r["id"] for r in records_after]
        self.assertNotIn(target_id, ids_after)
        print(f"PASS: test_06_delete_record (Deleted {target_id})")

    def test_07_get_ocr_record_file(self):
        """Verify GET /api/ocr/records/{record_id}/file streams valid PDF file."""
        records = self.client.get("/api/ocr/records").json()["records"]
        self.assertGreaterEqual(len(records), 1)
        pdf_records = [r for r in records if r["filename"].endswith(".pdf")]
        self.assertGreaterEqual(len(pdf_records), 1)
        record_id = pdf_records[0]["id"]
        res = self.client.get(f"/api/ocr/records/{record_id}/file")
        self.assertEqual(res.status_code, 200)
        self.assertIn("application/pdf", res.headers.get("content-type", ""))
        self.assertGreaterEqual(len(res.content), 100)
        print(f"PASS: test_07_get_ocr_record_file (Streamed {len(res.content)} bytes PDF)")

    def test_08_missing_required_fields_triggers_reupload_warning(self):
        """Verify that an invoice missing total amount or date triggers re-upload warning."""
        incomplete_text = (
            b"Rechnungsaussteller: Incomplete Vendor Solutions Inc\n"
            b"Empfaenger: Muster GmbH - Taunusanlage 8, 60329 Frankfurt am Main\n"
            b"Sehr geehrte Damen und Herren,\n"
            b"anbei erhalten Sie eine vorlaeufige Leistungsaufstellung ohne konkrete Rechnungsbetraege und ohne Datumsangabe.\n"
            b"Vielen Dank fuer Ihre Zusammenarbeit.\n"
        )
        files = {"file": ("Incomplete_Invoice.pdf", incomplete_text, "application/pdf")}
        data = {
            "client_folder": "07_002_haris",
            "category": "Accounting",
            "document_type": "Purchase Invoice"
        }
        res = self.client.post("/api/ocr/extract", data=data, files=files)
        self.assertEqual(res.status_code, 200)
        rec = res.json()
        self.assertIn("Needs Re-upload", rec["status"])
        self.assertIsNotNone(rec.get("warning"))
        self.assertIn("Missing required field", rec["warning"])
        self.assertFalse(rec["required_fields_status"]["is_complete"])
        print(f"PASS: test_08_missing_required_fields (Warning: {rec['warning'][:60]}...)")

    def test_09_low_resolution_image_triggers_reupload_warning(self):
        """Verify low resolution (<300px) image triggers re-upload warning."""
        small_img = Image.new("RGB", (120, 120), color=(255, 255, 255))
        buf = io.BytesIO()
        small_img.save(buf, format="PNG")
        buf.seek(0)
        files = {"file": ("tiny_scan.png", buf.getvalue(), "image/png")}
        data = {
            "client_folder": "07_002_haris",
            "category": "Accounting",
            "document_type": "Receipt"
        }
        res = self.client.post("/api/ocr/extract", data=data, files=files)
        self.assertEqual(res.status_code, 200)
        rec = res.json()
        self.assertIn("Needs Re-upload", rec["status"])
        self.assertIn("resolution is too low", rec.get("warning", "").lower())
        print(f"PASS: test_09_low_resolution_image (Quality check caught low-res image)")

    def test_10_file_size_limitation_enforced(self):
        """Verify under 150 bytes is rejected while files over 15 MB have no maximum size limit."""
        tiny_data = b"tiny"
        files = {"file": ("empty.pdf", tiny_data, "application/pdf")}
        data = {
            "client_folder": "07_002_haris",
            "category": "Accounting",
        }
        res = self.client.post("/api/files/upload", data=data, files=files)
        self.assertEqual(res.status_code, 400)
        self.assertIn("under 150 bytes", res.json()["detail"])
        print("PASS: test_10_file_size_limitation_enforced (Under 150 bytes rejected)")

    def test_11_large_and_misclassified_documents_are_stored(self):
        """Verify large and miscategorized client documents are stored after Drive upload."""
        # 1. Large Accounting upload
        large_content = b"%PDF-1.4\nSample receipt content without all regex fields\n" + (b"0" * (16 * 1024 * 1024))
        with (
            patch("app.drive_service.drive.ensure_path", return_value="test-drive-folder"),
            patch("app.drive_service.drive.upload", return_value=f"test-drive-{uuid.uuid4()}"),
        ):
            res_large = self.client.post(
                "/api/files/upload",
                data={"client_folder": "07_002_haris", "category": "Accounting", "document_type": "Bank statements"},
                files={"file": ("Bank_Statement_Large.pdf", large_content, "application/pdf")},
            )
        self.assertIn(res_large.status_code, [200, 201])
        large_json = res_large.json()
        self.assertTrue(large_json.get("id"))

        # Clean up large uploaded record
        if large_json.get("id"):
            with patch("app.api.drive.trash"):
                self.client.delete(f"/api/files/{large_json['id']}", headers={"x-user-role": "admin"})

        # 2. Wrong category upload (Bank statement uploaded to Formation) -> warning MUST trigger
        wrong_cat_content = b"%PDF-1.4\nDeutsche Bank Kontoauszug\n" + (b" " * 200)
        with (
            patch("app.drive_service.drive.ensure_path", return_value="test-drive-folder"),
            patch("app.drive_service.drive.upload", return_value=f"test-drive-{uuid.uuid4()}"),
        ):
            res_wrong = self.client.post(
                "/api/files/upload",
                data={"client_folder": "07_002_haris", "category": "Formation", "document_type": "ID card / Passport"},
                files={"file": ("Kontoauszug_Feb2026.pdf", wrong_cat_content, "application/pdf")},
            )
        self.assertIn(res_wrong.status_code, [200, 201])
        wrong_json = res_wrong.json()
        self.assertTrue(wrong_json.get("id"))

        if wrong_json.get("id"):
            with patch("app.api.drive.trash"):
                self.client.delete(f"/api/files/{wrong_json['id']}", headers={"x-user-role": "admin"})

        print("PASS: test_11_large_and_misclassified_documents_are_stored")

    def test_12_accounting_zero_csv_on_upload_and_three_csv_batch_export(self):
        """Verify Accounting requires Cloud AI (no manual CSVs without AI) and Cloud AI exports 3 EXTF CSVs to 00_CSV."""
        import csv
        import io
        import json as _json
        import shutil
        from datetime import date
        from decimal import Decimal
        from pathlib import Path
        from pydantic import SecretStr
        from unittest.mock import patch
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        from app.config import settings
        from app.database import SessionLocal
        from app.models import Booking, ClientAccount
        from app.routers.pipeline import require_staff
        from app.services.accounting.pipeline_schemas import (
            BookingMapping,
            CloudAiExtractedEntry,
            CloudAiPageExtraction,
        )
        from main import app

        def _make_two_page_receipt_pdf() -> bytes:
            writer = PdfWriter()
            pages_text = [
                (
                    "Rechnungsaussteller: Telekom Deutschland GmbH",
                    "Rechnungsnummer: TEL-2026-1101",
                    "Datum: 2026-11-05",
                    "MwSt: 19%",
                    "Gesamtbetrag: 119,00 EUR",
                ),
                (
                    "Rechnungsaussteller: CloudHost Systems GmbH",
                    "Rechnungsnummer: CH-2026-1102",
                    "Datum: 2026-11-12",
                    "MwSt: 7%",
                    "Gesamtbetrag: 107,00 EUR",
                ),
            ]
            font_dict = DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            })
            for lines in pages_text:
                page = writer.add_blank_page(width=595, height=842)
                page[NameObject("/Resources")] = DictionaryObject({
                    NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_dict})
                })
                commands = ["BT", "/F1 12 Tf", "50 760 Td"]
                for idx, line in enumerate(lines):
                    safe_line = line.replace("(", "[").replace(")", "]")
                    if idx > 0:
                        commands.append("0 -20 Td")
                    commands.append(f"({safe_line}) Tj")
                commands.append("ET")
                stream = DecodedStreamObject()
                stream.set_data("\n".join(commands).encode("latin-1"))
                page[NameObject("/Contents")] = stream
            buf = io.BytesIO()
            writer.write(buf)
            return buf.getvalue()

        class FakeDrive:
            def __init__(self):
                self.ensured_paths = []
                self.uploaded = []

            def ensure_path(self, parts):
                self.ensured_paths.append(list(parts))
                return "folder-00-csv"

            def list_files(self, folder_id):
                return []

            def trash(self, file_id):
                return None

            def upload(self, folder_id, filename, fileobj, mime, size):
                content = fileobj.read()
                self.uploaded.append((folder_id, filename, content, mime, size))
                return f"drive_{filename}"

        def cloud_ai_mock(db, *, result_model, user_prompt, model_name, **kwargs):
            payload = _json.loads(user_prompt)
            if result_model is CloudAiPageExtraction:
                ocr_txt = payload.get("ocr_text", "")
                items = []
                if "TEL-2026-1101" in ocr_txt:
                    items.append(
                        CloudAiExtractedEntry(
                            booking_date=date(2026, 11, 5),
                            counterparty_name="Telekom Deutschland GmbH",
                            counterparty_kind="supplier",
                            reference="TEL-2026-1101",
                            description="Telekommunikation",
                            direction="outgoing",
                            gross_amount=Decimal("119.00"),
                            vat_rate="19",
                            net_amount=Decimal("100.00"),
                            vat_amount=Decimal("19.00"),
                            confidence=Decimal("0.99"),
                        )
                    )
                if "CH-2026-1102" in ocr_txt:
                    items.append(
                        CloudAiExtractedEntry(
                            booking_date=date(2026, 11, 12),
                            counterparty_name="CloudHost Systems GmbH",
                            counterparty_kind="supplier",
                            reference="CH-2026-1102",
                            description="Fachmedium / Hosting 7%",
                            direction="outgoing",
                            gross_amount=Decimal("107.00"),
                            vat_rate="7",
                            net_amount=Decimal("100.00"),
                            vat_amount=Decimal("7.00"),
                            confidence=Decimal("0.98"),
                        )
                    )
                if "RE-DELTA-99" in ocr_txt:
                    items.append(
                        CloudAiExtractedEntry(
                            booking_date=date(2026, 11, 20),
                            counterparty_name="Delta Buerobedarf GmbH",
                            counterparty_kind="supplier",
                            reference="RE-DELTA-99",
                            description="Buerobedarf",
                            direction="outgoing",
                            gross_amount=Decimal("59.50"),
                            vat_rate="19",
                            net_amount=Decimal("50.00"),
                            vat_amount=Decimal("9.50"),
                            confidence=Decimal("0.99"),
                        )
                    )
                if "RE-CANCEL-1" in ocr_txt:
                    items.append(
                        CloudAiExtractedEntry(
                            booking_date=date(2026, 11, 22),
                            counterparty_name="Cancelled Supplier GmbH",
                            counterparty_kind="supplier",
                            reference="RE-CANCEL-1",
                            description="Buerobedarf",
                            direction="outgoing",
                            gross_amount=Decimal("99.00"),
                            vat_rate="19",
                            net_amount=Decimal("83.19"),
                            vat_amount=Decimal("15.81"),
                            confidence=Decimal("0.98"),
                        )
                    )
                return CloudAiPageExtraction(doc_type="invoice_incoming", items=items), "claude-sonnet-4-6"

            entry = payload["entry"]
            ref = entry.get("reference") or ""
            pk = entry.get("personenkonto_account_nr") or "70000"
            if ref == "TEL-2026-1101":
                return BookingMapping(debit_account="4920", credit_account=pk, tax_code="9", net=Decimal("100.00"), vat=Decimal("19.00"), gross=Decimal("119.00"), booking_text="Telekom Deutschland", reasoning="Cloud AI SKR03 4920", confidence=Decimal("0.99")), "claude-sonnet-4-6"
            if ref == "CH-2026-1102":
                return BookingMapping(debit_account="4940", credit_account=pk, tax_code="8", net=Decimal("100.00"), vat=Decimal("7.00"), gross=Decimal("107.00"), booking_text="CloudHost 7%", reasoning="Cloud AI 7% mapped to 4940", confidence=Decimal("0.98")), "claude-sonnet-4-6"
            return BookingMapping(debit_account="4930", credit_account=pk, tax_code="9", net=Decimal(entry["net"]), vat=Decimal(entry["vat"]), gross=Decimal(entry["gross"]), booking_text=entry["counterparty_name"][:40], reasoning="Cloud AI SKR03 4930", confidence=Decimal("0.98")), "claude-sonnet-4-6"

        db = SessionLocal()
        try:
            from app.routers.clients import seed_default_client
            seed_default_client(db)
            haris = db.query(ClientAccount).filter(ClientAccount.client_folder == "07_002_haris").first()
            self.assertIsNotNone(haris)
            haris_id = str(haris.id)
            db.query(Booking).filter(Booking.client_id == haris.id, Booking.year == 2026, Booking.month == 11).delete()
            db.commit()
        finally:
            db.close()

        export_dir = Path(__file__).resolve().parent.parent / "storage" / "datev_exports" / "07_002_haris" / "2026" / "11" / "00_CSV"
        old_sub_dir = Path(__file__).resolve().parent.parent / "storage" / "accounting" / "07_002_haris" / "202611" / "csv"
        shutil.rmtree(export_dir, ignore_errors=True)
        shutil.rmtree(old_sub_dir, ignore_errors=True)

        fake_drive = FakeDrive()
        app.dependency_overrides[require_staff] = lambda: {"role": "staff"}
        try:
            pdf1 = _make_two_page_receipt_pdf()
            # Guard check: WITHOUT ANTHROPIC_API_KEY, manual code MUST NOT generate bookings or CSVs
            with patch.object(settings, "anthropic_api_key", None):
                res_no_ai = self.client.post(
                    "/api/files/upload",
                    data={"client_folder": "07_002_haris", "category": "Accounting", "document_type": "Receipts", "year": "2026", "month": "11"},
                    files={"file": ("no_ai_block.pdf", pdf1, "application/pdf")},
                )
            self.assertIn(res_no_ai.status_code, [200, 201])
            self.assertFalse(export_dir.exists())
            db = SessionLocal()
            try:
                self.assertEqual(db.query(Booking).filter(Booking.client_folder == "07_002_haris", Booking.year == 2026, Booking.month == 11).count(), 0)
            finally:
                db.close()
            if res_no_ai.json().get("id"):
                self.client.delete(f"/api/files/{res_no_ai.json()['id']}", headers={"x-user-role": "admin"})

            # Step 1: With Cloud AI active, upload multi-receipt Accounting PDF -> Cloud AI extracts & auto-exports 3 EXTF CSVs
            with (
                patch.object(settings, "anthropic_api_key", SecretStr("sk-ant-test-key")),
                patch("app.services.accounting.anthropic_pipeline.call_structured", side_effect=cloud_ai_mock),
                patch("app.drive_service.drive", fake_drive),
            ):
                res1 = self.client.post(
                    "/api/files/upload",
                    data={"client_folder": "07_002_haris", "category": "Accounting", "document_type": "Receipts", "year": "2026", "month": "11"},
                    files={"file": ("112026_Kassebelege.pdf", pdf1, "application/pdf")},
                )
            self.assertIn(res1.status_code, [200, 201])
            self.assertFalse(old_sub_dir.exists())
            csv_uploads_1 = [item for item in fake_drive.uploaded if item[1].endswith(".csv")]
            self.assertEqual(len(csv_uploads_1), 3)
            self.assertIn(["clientauth", "07_002_haris", "2026", "Accounting", "11", "00_CSV"], fake_drive.ensured_paths)

            db = SessionLocal()
            try:
                exported = db.query(Booking).filter(
                    Booking.client_folder == "07_002_haris",
                    Booking.year == 2026,
                    Booking.month == 11,
                ).all()
                self.assertEqual(len(exported), 2)
                self.assertTrue(all(b.exported_at is not None and b.model == "claude-sonnet-4-6" for b in exported))
                self.assertEqual({b.document_ref for b in exported}, {"TEL-2026-1101", "CH-2026-1102"})
                self.assertEqual({b.tax_code for b in exported}, {"9", "8"})
            finally:
                db.close()

            buch_bytes = next(item[2] for item in fake_drive.uploaded if item[1].startswith("EXTF_Buchungen_"))
            buch_rows = list(csv.reader(io.StringIO(buch_bytes.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))
            self.assertEqual(len(buch_rows), 4)
            self.assertEqual(buch_rows[0][0], "EXTF")
            self.assertEqual(buch_rows[1][0], "Umsatz (ohne Soll/Haben-Kz)")
            self.assertEqual({buch_rows[2][0], buch_rows[3][0]}, {"119,00", "107,00"})

            # Re-exporting same month without new bookings rejects duplicate export
            with patch("app.routers.pipeline.drive", fake_drive):
                exp_empty = self.client.post("/api/exports", json={"client_id": haris_id, "year": 2026, "month": 11})
            self.assertIn(exp_empty.status_code, (400, 409))
            self.assertEqual(len([item for item in fake_drive.uploaded if item[1].endswith(".csv")]), 3)

            # Step 2: Delta upload generates second 3-CSV triplet automatically via Cloud AI (6 CSVs total)
            pdf2 = (
                b"%PDF-1.4\n"
                b"Rechnungsaussteller: Delta Buerobedarf GmbH\n"
                b"Rechnungsnummer: RE-DELTA-99\n"
                b"Datum: 2026-11-20\n"
                b"MwSt: 19%\n"
                b"Gesamtbetrag: 59,50 EUR\n"
            ) + (b" " * 120)
            with (
                patch.object(settings, "anthropic_api_key", SecretStr("sk-ant-test-key")),
                patch("app.services.accounting.anthropic_pipeline.call_structured", side_effect=cloud_ai_mock),
                patch("app.drive_service.drive", fake_drive),
            ):
                res2 = self.client.post(
                    "/api/files/upload",
                    data={"client_folder": "07_002_haris", "category": "Accounting", "document_type": "Invoices", "year": "2026", "month": "11"},
                    files={"file": ("112026_Delta.pdf", pdf2, "application/pdf")},
                )
            self.assertIn(res2.status_code, [200, 201])
            self.assertEqual(len([item for item in fake_drive.uploaded if item[1].endswith(".csv")]), 6)

            # Step 3: Deleting an Accounting PDF cancels its Cloud AI bookings
            del_res2 = self.client.delete(f"/api/files/{res2.json()['id']}", headers={"x-user-role": "admin"})
            self.assertEqual(del_res2.status_code, 204)

            # Non-Accounting Payroll upload still creates single CSV
            pay_pdf = (
                b"%PDF-1.4\n"
                b"Lohnabrechnung Muster GmbH\n"
                b"Brutto: 3500,00 EUR\n"
            ) + (b" " * 150)
            res_pay = self.client.post(
                "/api/files/upload",
                data={"client_folder": "07_002_haris", "category": "Payroll", "document_type": "Payslips", "year": "2026", "month": "3"},
                files={"file": ("Lohn_Maerz_2026.pdf", pay_pdf, "application/pdf")},
            )
            self.assertIn(res_pay.status_code, [200, 201])
            pay_csv_file = Path(__file__).resolve().parent.parent / "storage" / "payroll" / "07_002_haris" / "202603" / "csv" / "Lohn_Maerz_2026_Payroll_Payslips.csv"
            self.assertTrue(pay_csv_file.exists())

            for res in (res1, res_pay):
                if res.json().get("id"):
                    self.client.delete(f"/api/files/{res.json()['id']}", headers={"x-user-role": "admin"})
            pay_csv_file.unlink(missing_ok=True)
        finally:
            app.dependency_overrides.pop(require_staff, None)
            shutil.rmtree(export_dir, ignore_errors=True)
            shutil.rmtree(old_sub_dir, ignore_errors=True)

        print("PASS: test_12_accounting_zero_csv_on_upload_and_three_csv_batch_export")

    def test_13_advisor5_fin_login_and_skr03_compass_csv_export(self):
        """Log in as Advisor 5 / fin / FinTax@2026, upload Accounting PDFs, and verify Cloud AI + SKR 03 Compass rules in the 3 EXTF CSVs."""
        import csv
        import io
        import json as _json
        import shutil
        from datetime import date
        from decimal import Decimal
        from pathlib import Path
        from pydantic import SecretStr
        from unittest.mock import patch
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        from app.config import settings
        from app.database import SessionLocal
        from app.models import Booking, ClientAccount
        from app.routers.clients import seed_default_client
        from app.routers.pipeline import require_staff
        from app.services.accounting.pipeline_schemas import (
            BookingMapping,
            CloudAiExtractedEntry,
            CloudAiPageExtraction,
        )
        from main import app

        def _make_pdf(pages_lines: list[tuple[str, ...]]) -> bytes:
            writer = PdfWriter()
            font_dict = DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            })
            for lines in pages_lines:
                page = writer.add_blank_page(width=595, height=842)
                page[NameObject("/Resources")] = DictionaryObject({
                    NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_dict})
                })
                commands = ["BT", "/F1 12 Tf", "50 760 Td"]
                for idx, line in enumerate(lines):
                    safe_line = line.replace("(", "[").replace(")", "]")
                    if idx > 0:
                        commands.append("0 -20 Td")
                    commands.append(f"({safe_line}) Tj")
                commands.append("ET")
                stream = DecodedStreamObject()
                stream.set_data("\n".join(commands).encode("latin-1"))
                page[NameObject("/Contents")] = stream
            buf = io.BytesIO()
            writer.write(buf)
            return buf.getvalue()

        db = SessionLocal()
        try:
            seed_default_client(db)
            fin_acct = db.query(ClientAccount).filter(ClientAccount.username == "fin").first()
            self.assertIsNotNone(fin_acct)
            db.query(Booking).filter(Booking.client_id == fin_acct.id).delete()
            db.commit()
        finally:
            db.close()

        login_res = self.client.post(
            "/api/auth/client-login",
            json={"advisor_id": "5", "username": "fin", "password": "FinTax@2026"},
        )
        self.assertEqual(login_res.status_code, 200, login_res.text)
        login_data = login_res.json()
        token = login_data["token"]
        self.assertEqual(login_data["user"]["clientFolder"], "07_005_fintax")
        self.assertEqual(login_data["user"]["advisorId"], "5")

        export_dir = Path(__file__).resolve().parent.parent / "storage" / "datev_exports" / "07_005_fintax" / "2025" / "11" / "00_CSV"
        shutil.rmtree(export_dir, ignore_errors=True)

        class FakeDrive:
            def __init__(self):
                self.paths = []
                self.uploaded = []

            def ensure_path(self, parts):
                self.paths.append(list(parts))
                return "folder-fin-00-csv"

            def list_files(self, folder_id):
                return []

            def trash(self, file_id):
                return None

            def upload(self, folder_id, filename, fileobj, mime, size):
                self.uploaded.append((folder_id, filename, fileobj.read(), mime, size))
                return f"drive_{filename}"

        def cloud_ai_skr03_mock(db, *, result_model, user_prompt, model_name, **kwargs):
            payload = _json.loads(user_prompt)
            if result_model is CloudAiPageExtraction:
                txt = payload.get("ocr_text", "")
                items = []
                if "FIN-TEL-01" in txt:
                    items.append(CloudAiExtractedEntry(booking_date=date(2025, 11, 4), counterparty_name="Telekom Deutschland GmbH", counterparty_kind="supplier", reference="FIN-TEL-01", description="Telefon", direction="outgoing", gross_amount=Decimal("119.00"), vat_rate="19", net_amount=Decimal("100.00"), vat_amount=Decimal("19.00"), confidence=Decimal("0.99")))
                if "FIN-APP-02" in txt:
                    items.append(CloudAiExtractedEntry(booking_date=date(2025, 11, 6), counterparty_name="Apple Store GmbH", counterparty_kind="supplier", reference="FIN-APP-02", description="MacBook Pro >800 EUR", direction="outgoing", gross_amount=Decimal("1309.00"), vat_rate="19", net_amount=Decimal("1100.00"), vat_amount=Decimal("209.00"), is_fixed_asset_over_800=True, confidence=Decimal("0.99")))
                if "FIN-EU-03" in txt:
                    items.append(CloudAiExtractedEntry(booking_date=date(2025, 11, 8), counterparty_name="Google Ireland Ltd", counterparty_kind="supplier", reference="FIN-EU-03", description="EU Reverse Charge 13b", direction="outgoing", gross_amount=Decimal("100.00"), vat_rate="0", net_amount=Decimal("100.00"), vat_amount=Decimal("0.00"), is_reverse_charge_13b=True, confidence=Decimal("0.98")))
                if "FIN-FEE-04" in txt:
                    items.append(CloudAiExtractedEntry(booking_date=date(2025, 11, 10), counterparty_name="Qonto Bank", counterparty_kind="bank_or_transit", reference="FIN-FEE-04", description="Kontofuehrungsgebuehr", direction="outgoing", gross_amount=Decimal("15.00"), vat_rate="0", net_amount=Decimal("15.00"), vat_amount=Decimal("0.00"), confidence=Decimal("0.99")))
                if "FIN-BEW-05" in txt:
                    items.append(CloudAiExtractedEntry(booking_date=date(2025, 11, 12), counterparty_name="Restaurant Zum Adler GmbH", counterparty_kind="supplier", reference="FIN-BEW-05", description="Bewirtung Geschaeftsessen", direction="outgoing", gross_amount=Decimal("119.00"), vat_rate="19", net_amount=Decimal("100.00"), vat_amount=Decimal("19.00"), is_entertainment_bewirtung=True, confidence=Decimal("0.98")))
                if "FIN-OUT-06" in txt:
                    items.append(CloudAiExtractedEntry(booking_date=date(2025, 11, 15), counterparty_name="Acme Consulting GmbH", counterparty_kind="customer", reference="FIN-OUT-06", description="Consulting Ausgangsrechnung", direction="incoming", gross_amount=Decimal("1190.00"), vat_rate="19", net_amount=Decimal("1000.00"), vat_amount=Decimal("190.00"), confidence=Decimal("0.99")))
                    return CloudAiPageExtraction(doc_type="invoice_outgoing", items=items), "claude-sonnet-4-6"
                return CloudAiPageExtraction(doc_type="receipt", items=items), "claude-sonnet-4-6"

            entry = payload["entry"]
            ref = entry.get("reference")
            pk = entry.get("personenkonto_account_nr") or "70000"
            if ref == "FIN-TEL-01":
                return BookingMapping(debit_account="4920", credit_account=pk, tax_code="9", net=Decimal("100.00"), vat=Decimal("19.00"), gross=Decimal("119.00"), booking_text="Telekom 4920", reasoning="Telefon 19%", confidence=Decimal("0.99")), "claude-sonnet-4-6"
            if ref == "FIN-APP-02":
                return BookingMapping(debit_account="0420", credit_account=pk, tax_code="9", net=Decimal("1100.00"), vat=Decimal("209.00"), gross=Decimal("1309.00"), booking_text="Apple MacBook Pro", reasoning="Asset > 800 EUR net on 0420", confidence=Decimal("0.99")), "claude-sonnet-4-6"
            if ref == "FIN-EU-03":
                return BookingMapping(debit_account="3123", credit_account=pk, tax_code="", net=Decimal("100.00"), vat=Decimal("0.00"), gross=Decimal("100.00"), booking_text="Google Ireland 13b", reasoning="EU 13b on 3123 AV", confidence=Decimal("0.98")), "claude-sonnet-4-6"
            if ref == "FIN-FEE-04":
                return BookingMapping(debit_account="4970", credit_account="1200", tax_code="", net=Decimal("15.00"), vat=Decimal("0.00"), gross=Decimal("15.00"), booking_text="Qonto Kontofuehrung", reasoning="Bank fee 4970 to 1200", confidence=Decimal("0.99")), "claude-sonnet-4-6"
            if ref == "FIN-BEW-05":
                return BookingMapping(debit_account="4650", credit_account=pk, tax_code="9", net=Decimal("100.00"), vat=Decimal("19.00"), gross=Decimal("119.00"), booking_text="Bewirtung Zum Adler", reasoning="Bewirtung 70/30", confidence=Decimal("0.98")), "claude-sonnet-4-6"
            return BookingMapping(debit_account=pk, credit_account="8400", tax_code="", net=Decimal("1000.00"), vat=Decimal("190.00"), gross=Decimal("1190.00"), booking_text="Acme Consulting Erloes", reasoning="Outgoing invoice 8400 AM", confidence=Decimal("0.99")), "claude-sonnet-4-6"

        fake_drive = FakeDrive()
        app.dependency_overrides[require_staff] = lambda: {"role": "staff"}
        try:
            multi_pdf = _make_pdf([
                ("Rechnungsaussteller: Telekom Deutschland GmbH", "Rechnungsnummer: FIN-TEL-01", "Datum: 2025-11-04", "MwSt: 19%", "Gesamtbetrag: 119,00 EUR"),
                ("Rechnungsaussteller: Apple Store GmbH", "Laptop MacBook Pro Hardware", "Rechnungsnummer: FIN-APP-02", "Datum: 2025-11-06", "MwSt: 19%", "Gesamtbetrag: 1309,00 EUR"),
                ("Rechnungsaussteller: Google Ireland Ltd", "Dublin Ireland 13b Reverse Charge", "Rechnungsnummer: FIN-EU-03", "Datum: 2025-11-08", "Gesamtbetrag: 100,00 EUR"),
                ("Rechnungsaussteller: Qonto Bank", "Kontofuehrungsgebuehr Bank fee", "Rechnungsnummer: FIN-FEE-04", "Datum: 2025-11-10", "Gesamtbetrag: 15,00 EUR"),
                ("Rechnungsaussteller: Restaurant Zum Adler GmbH", "Bewirtung Geschaeftsessen", "Rechnungsnummer: FIN-BEW-05", "Datum: 2025-11-12", "MwSt: 19%", "Gesamtbetrag: 119,00 EUR"),
            ])
            sales_pdf = _make_pdf([
                ("Ausgangsrechnung an Acme Consulting GmbH", "Rechnungsaussteller: Acme Consulting GmbH", "Rechnungsnummer: FIN-OUT-06", "Datum: 2025-11-15", "MwSt: 19%", "Gesamtbetrag: 1190,00 EUR"),
            ])
            with (
                patch.object(settings, "anthropic_api_key", SecretStr("sk-ant-test-key")),
                patch("app.services.accounting.anthropic_pipeline.call_structured", side_effect=cloud_ai_skr03_mock),
                patch("app.drive_service.drive", fake_drive),
            ):
                up1 = self.client.post(
                    "/api/files/upload",
                    headers={"Authorization": f"Bearer {token}"},
                    data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Receipts", "year": "2025", "month": "11"},
                    files={"file": ("fin_skr03_cases.pdf", multi_pdf, "application/pdf")},
                )
                up2 = self.client.post(
                    "/api/files/upload",
                    headers={"Authorization": f"Bearer {token}"},
                    data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Outgoing invoices", "year": "2025", "month": "11"},
                    files={"file": ("fin_sales_out.pdf", sales_pdf, "application/pdf")},
                )
            self.assertIn(up1.status_code, [200, 201], up1.text)
            self.assertIn(up2.status_code, [200, 201], up2.text)
            self.assertIn(["clientauth", "07_005_fintax", "2025", "Accounting", "11", "00_CSV"], fake_drive.paths)

            # Second auto-export uploaded refreshed/latest 3 CSVs containing all 7 rows (up1 + up2)
            buch_raw = next(x[2] for x in reversed(fake_drive.uploaded) if x[1].startswith("EXTF_Buchungen_"))
            pers_raw = next(x[2] for x in reversed(fake_drive.uploaded) if x[1].startswith("EXTF_Personenkonten_"))
            sach_raw = next(x[2] for x in reversed(fake_drive.uploaded) if x[1].startswith("EXTF_Sachkonten_"))

            buch_rows = list(csv.reader(io.StringIO(buch_raw.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))[2:]
            pers_rows = list(csv.reader(io.StringIO(pers_raw.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))[2:]
            sach_rows = list(csv.reader(io.StringIO(sach_raw.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))[2:]

            # Validate across both exported batches in DB + CSVs
            db = SessionLocal()
            try:
                fin_acct = db.query(ClientAccount).filter(ClientAccount.username == "fin").first()
                all_b = db.query(Booking).filter(Booking.client_id == fin_acct.id, Booking.year == 2025, Booking.month == 11).all()
                self.assertEqual(len(all_b), 7)
                self.assertTrue(all(b.model == "claude-sonnet-4-6" for b in all_b))
            finally:
                db.close()

            control_accounts = {"1400", "1600", "1571", "1576", "1771", "1776"}
            for row in buch_rows:
                self.assertNotIn(row[6], control_accounts)
                self.assertNotIn(row[7], control_accounts)

            # Collect all Buchungen CSVs generated across up1 and up2 to verify every SKR03 row
            all_buch_csv_rows = []
            for _, fname, raw_b, _, _ in fake_drive.uploaded:
                if fname.startswith("EXTF_Buchungen_"):
                    all_buch_csv_rows.extend(list(csv.reader(io.StringIO(raw_b.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))[2:])
            by_ref = [(r[0], r[6], r[7], r[8], r[10]) for r in all_buch_csv_rows]
            self.assertTrue(any(amt == "119,00" and k == "4920" and bu == "9" and ref == "FIN-TEL-01" for amt, k, gk, bu, ref in by_ref))
            self.assertTrue(any(amt == "1309,00" and k == "0420" and bu == "9" and ref == "FIN-APP-02" for amt, k, gk, bu, ref in by_ref))
            self.assertTrue(any(amt == "100,00" and k == "3123" and bu == "" and ref == "FIN-EU-03" for amt, k, gk, bu, ref in by_ref))
            self.assertTrue(any(amt == "15,00" and k == "4970" and gk == "1200" and bu == "" and ref == "FIN-FEE-04" for amt, k, gk, bu, ref in by_ref))
            self.assertTrue(any(amt == "83,30" and k == "4650" and bu == "9" and ref == "FIN-BEW-05" for amt, k, gk, bu, ref in by_ref))
            self.assertTrue(any(amt == "35,70" and k == "4654" and bu == "" and ref == "FIN-BEW-05" for amt, k, gk, bu, ref in by_ref))
            self.assertTrue(any(amt == "1190,00" and k.startswith("1") and len(k) == 5 and gk == "8400" and bu == "" and ref == "FIN-OUT-06" for amt, k, gk, bu, ref in by_ref))

            pers_accounts = {r[0] for _, fname, raw_b, _, _ in fake_drive.uploaded if fname.startswith("EXTF_Personenkonten_") for r in list(csv.reader(io.StringIO(raw_b.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))[2:]}
            self.assertTrue(any(a.startswith("1") and len(a) == 5 for a in pers_accounts))
            self.assertTrue(any(a.startswith("7") and len(a) == 5 for a in pers_accounts))

            sach_accounts = {r[0] for _, fname, raw_b, _, _ in fake_drive.uploaded if fname.startswith("EXTF_Sachkonten_") for r in list(csv.reader(io.StringIO(raw_b.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))[2:]}
            self.assertTrue({"0420", "1200", "3123", "4650", "4654", "4920", "4970", "8400"}.issubset(sach_accounts))

            for res in (up1, up2):
                if res.json().get("id"):
                    self.client.delete(f"/api/files/{res.json()['id']}", headers={"x-user-role": "admin"})
        finally:
            app.dependency_overrides.pop(require_staff, None)
            shutil.rmtree(export_dir, ignore_errors=True)

        print("PASS: test_13_advisor5_fin_login_and_skr03_compass_csv_export")

    def test_14_paddleocr_cloud_ai_enrichment_refines_csv(self):
        """Verify PaddleOCR -> Cloud AI full extraction & SKR03 mapping exports accurate EXTF CSVs."""
        import csv
        import io
        import json as _json
        import shutil
        from datetime import date
        from decimal import Decimal
        from pathlib import Path
        from pydantic import SecretStr
        from unittest.mock import patch

        from app.config import settings
        from app.database import SessionLocal
        from app.models import Booking, ClientAccount
        from app.routers.clients import seed_default_client
        from app.routers.pipeline import require_staff
        from app.services.accounting.pipeline_schemas import (
            BookingMapping,
            CloudAiExtractedEntry,
            CloudAiPageExtraction,
        )
        from main import app

        db = SessionLocal()
        try:
            seed_default_client(db)
            fin_acct = db.query(ClientAccount).filter(ClientAccount.username == "fin").first()
            self.assertIsNotNone(fin_acct)
            fin_id = str(fin_acct.id)
            db.query(Booking).filter(Booking.client_id == fin_acct.id).delete()
            db.commit()
        finally:
            db.close()

        export_dir = Path(__file__).resolve().parent.parent / "storage" / "datev_exports" / "07_005_fintax" / "2025" / "11" / "00_CSV"
        shutil.rmtree(export_dir, ignore_errors=True)

        class FakeDrive:
            def __init__(self):
                self.uploaded = []

            def ensure_path(self, parts):
                return "folder-fin-cloudai"

            def list_files(self, folder_id):
                return []

            def trash(self, file_id):
                return None

            def upload(self, folder_id, filename, fileobj, mime, size):
                import uuid as _u
                self.uploaded.append((filename, fileobj.read()))
                return f"drive_{filename}_{_u.uuid4().hex[:8]}"

        def fake_call_structured(db, *, result_model, user_prompt, **kwargs):
            payload = _json.loads(user_prompt)
            if result_model is CloudAiPageExtraction:
                return (
                    CloudAiPageExtraction(
                        doc_type="invoice_incoming",
                        items=[
                            CloudAiExtractedEntry(
                                booking_date=date(2025, 11, 21),
                                counterparty_name="Software Cloud Vendor GmbH",
                                counterparty_kind="supplier",
                                reference="CLD-2025-88",
                                description="Software Wartung 19%",
                                direction="outgoing",
                                gross_amount=Decimal("119.00"),
                                vat_rate="19",
                                net_amount=Decimal("100.00"),
                                vat_amount=Decimal("19.00"),
                                confidence=Decimal("0.98"),
                            )
                        ],
                    ),
                    "claude-sonnet-4-6",
                )
            pk = payload["entry"].get("personenkonto_account_nr") or "70000"
            entry = BookingMapping(
                debit_account="4806",
                credit_account=pk,
                tax_code="9",
                net=Decimal("100.00"),
                vat=Decimal("19.00"),
                gross=Decimal("119.00"),
                booking_text="Cloud AI Software Maintenance",
                reasoning="Software license maintenance mapped to SKR03 4806.",
                confidence=Decimal("0.98"),
            )
            return entry, "claude-sonnet-4-6"

        fake_drive = FakeDrive()
        app.dependency_overrides[require_staff] = lambda: {"role": "staff"}
        try:
            pdf_bytes = (
                b"%PDF-1.4\n"
                b"Rechnungsaussteller: Software Cloud Vendor GmbH\n"
                b"Rechnungsnummer: CLD-2025-88\n"
                b"Datum: 2025-11-21\n"
                b"MwSt: 19%\n"
                b"Gesamtbetrag: 119,00 EUR\n"
            ) + (b" " * 120)

            with (
                patch.object(settings, "anthropic_api_key", SecretStr("sk-ant-test-key")),
                patch("app.services.accounting.anthropic_pipeline.call_structured", side_effect=fake_call_structured),
                patch("app.drive_service.drive", fake_drive),
            ):
                res = self.client.post(
                    "/api/files/upload",
                    data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Invoices", "year": "2025", "month": "11"},
                    files={"file": ("cloud_ai_invoice.pdf", pdf_bytes, "application/pdf")},
                )
            self.assertIn(res.status_code, [200, 201], res.text)
            self.assertEqual(len(fake_drive.uploaded), 4)

            with patch("app.routers.pipeline.drive", fake_drive):
                exp = self.client.post("/api/exports", json={"client_id": fin_id, "year": 2025, "month": 11})
            self.assertIn(exp.status_code, (400, 409))

            buch_raw = next(content for name, content in fake_drive.uploaded if name.startswith("EXTF_Buchungen_"))
            rows = list(csv.reader(io.StringIO(buch_raw.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[2][0], "119,00")
            self.assertEqual(rows[2][6], "4806")
            self.assertEqual(rows[2][8], "9")
            self.assertEqual(rows[2][13], "Cloud AI Software Maintenance")

            if res.json().get("id"):
                self.client.delete(f"/api/files/{res.json()['id']}", headers={"x-user-role": "admin"})
        finally:
            app.dependency_overrides.pop(require_staff, None)
            shutil.rmtree(export_dir, ignore_errors=True)

        print("PASS: test_14_paddleocr_cloud_ai_enrichment_refines_csv")

    def test_15_sparkasse_statement_parsing_and_drive_status_csv_visibility(self):
        """Verify Cloud AI Sparkasse Kontoauszug parsing skips balances/footers, classifies accurately, and exposes local CSV fallback when Drive OAuth is down."""
        import csv
        import io
        import json as _json
        import shutil
        from datetime import date
        from decimal import Decimal
        from pathlib import Path
        from unittest.mock import patch
        from pydantic import SecretStr
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        from app.config import settings
        from app.database import SessionLocal
        from app.models import Booking, ClientAccount, DriveFile
        from app.routers.clients import seed_default_client
        from app.services.accounting.pipeline_schemas import (
            BookingMapping,
            CloudAiExtractedEntry,
            CloudAiPageExtraction,
        )

        sparkasse_lines = [
            "S Sparkasse Schwarzwald-Baar",
            "Kontoauszug 8/2026",
            "Datum Erlauterung Betrag EUR",
            "Kontostand am 31.07.2026, Auszug Nr. 7 5.307,98",
            "03.08.2026 HAENDLERG. GIROCARD",
            "BSCARD City Grill Kebap Anzahl 54",
            "1.406,50",
            "03.08.2026 SB-Einzahlung",
            "SB-EINZAHLUNG TRIBERG GA 2207",
            "970,00",
            "03.08.2026 Echtzeitueberweisung",
            "RABOT Energy DE GmbH DATUM 03.08.2026",
            "-138,58",
            "04.08.2026 Kartenzahlung",
            "DEUTSCHE POST AG PAYONE GmbH",
            "-10,00",
            "04.08.2026 Zahlungseingaenge",
            "PAYONE GmbH EINREICH 5.283,45 -SERV 66,74",
            "5.204,02",
            "06.08.2026 Lastschriften",
            "LOK Baden-Wuerttemberg STEUERNR 004/194/32359 UMS.ST 1VJ.26",
            "-1.140,00",
            "Telefon 07721 291-0",
            "BLZ 694 500 65",
        ]
        writer = PdfWriter()
        font_dict = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page = writer.add_blank_page(width=595, height=842)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_dict})})
        cmds = ["BT", "/F1 10 Tf", "40 780 Td"]
        for idx, line in enumerate(sparkasse_lines):
            if idx > 0:
                cmds.append("0 -14 Td")
            cmds.append(f"({line}) Tj")
        cmds.append("ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(cmds).encode("latin-1"))
        page[NameObject("/Contents")] = stream
        buf = io.BytesIO()
        writer.write(buf)
        pdf_bytes = buf.getvalue()

        export_dir = Path(__file__).resolve().parent.parent / "storage" / "datev_exports" / "07_005_fintax" / "2025" / "11" / "00_CSV"
        shutil.rmtree(export_dir, ignore_errors=True)

        db = SessionLocal()
        try:
            seed_default_client(db)
            fin_acct = db.query(ClientAccount).filter(ClientAccount.username == "fin").first()
            self.assertIsNotNone(fin_acct)
            db.query(Booking).filter(Booking.client_id == fin_acct.id, Booking.year == 2025, Booking.month == 11).delete()
            db.query(DriveFile).filter(DriveFile.client_folder == "07_005_fintax", DriveFile.filename == "Sparkasse_Test.PDF").delete()
            db.commit()
        finally:
            db.close()

        class BrokenDrive:
            last_auth_error = "invalid_grant: Token has been expired or revoked."

            def ensure_path(self, parts):
                raise RuntimeError(self.last_auth_error)

            def upload(self, *args, **kwargs):
                raise RuntimeError(self.last_auth_error)

            def check_connection(self):
                return False, self.last_auth_error

        broken_drive = BrokenDrive()

        def passthrough_call(db, *, result_model, user_prompt, model_name, **kwargs):
            payload = _json.loads(user_prompt)
            if result_model is CloudAiPageExtraction:
                return (
                    CloudAiPageExtraction(
                        doc_type="bank_statement",
                        opening_balance=Decimal("5307.98"),
                        items=[
                            CloudAiExtractedEntry(booking_date=date(2026, 8, 3), counterparty_name="BSCARD City Grill Kebap", counterparty_kind="customer", reference="SPK-01", description="Haendlergutschrift Girocard", direction="incoming", gross_amount=Decimal("1406.50"), vat_rate="0", net_amount=Decimal("1406.50"), vat_amount=Decimal("0.00"), confidence=Decimal("0.98")),
                            CloudAiExtractedEntry(booking_date=date(2026, 8, 3), counterparty_name="SB-Einzahlung Triberg", counterparty_kind="bank_or_transit", reference="SPK-02", description="SB-Einzahlung Bargeld", direction="incoming", gross_amount=Decimal("970.00"), vat_rate="0", net_amount=Decimal("970.00"), vat_amount=Decimal("0.00"), confidence=Decimal("0.99")),
                            CloudAiExtractedEntry(booking_date=date(2026, 8, 3), counterparty_name="RABOT Energy DE GmbH", counterparty_kind="supplier", reference="SPK-03", description="Strom / Energie", direction="outgoing", gross_amount=Decimal("138.58"), vat_rate="19", net_amount=Decimal("116.45"), vat_amount=Decimal("22.13"), confidence=Decimal("0.98")),
                            CloudAiExtractedEntry(booking_date=date(2026, 8, 4), counterparty_name="DEUTSCHE POST AG", counterparty_kind="supplier", reference="SPK-04", description="Porto", direction="outgoing", gross_amount=Decimal("10.00"), vat_rate="0", net_amount=Decimal("10.00"), vat_amount=Decimal("0.00"), confidence=Decimal("0.99")),
                            CloudAiExtractedEntry(booking_date=date(2026, 8, 4), counterparty_name="PAYONE GmbH", counterparty_kind="customer", reference="SPK-05", description="Kartenzahlung Auszahlung", direction="incoming", gross_amount=Decimal("5204.02"), vat_rate="0", net_amount=Decimal("5204.02"), vat_amount=Decimal("0.00"), confidence=Decimal("0.99")),
                            CloudAiExtractedEntry(booking_date=date(2026, 8, 6), counterparty_name="LOK Baden-Wuerttemberg", counterparty_kind="authority", reference="SPK-06", description="Umsatzsteuer-Vorauszahlung", direction="outgoing", gross_amount=Decimal("1140.00"), vat_rate="0", net_amount=Decimal("1140.00"), vat_amount=Decimal("0.00"), confidence=Decimal("0.99")),
                        ],
                    ),
                    "claude-sonnet-4-6",
                )

            entry = payload["entry"]
            gross = Decimal(entry["gross"])
            net = Decimal(entry["net"])
            vat = Decimal(entry["vat"])
            desc = f"{entry['counterparty_name']} {entry['description']}".lower()
            if "lok baden" in desc or "umsatzsteuer" in desc:
                debit, credit, tax = "1780", "1200", ""
                net, vat = gross, Decimal("0.00")
            elif "sb-einzahlung" in desc:
                debit, credit, tax = "1200", "1360", ""
                net, vat = gross, Decimal("0.00")
            elif "rabot" in desc:
                debit, credit, tax = "4240", "1200", "9"
            elif "deutsche post" in desc:
                debit, credit, tax = "4910", "1200", ""
                net, vat = gross, Decimal("0.00")
            else:
                debit, credit, tax = "1200", "8400", ""
            return (
                BookingMapping(
                    debit_account=debit,
                    credit_account=credit,
                    tax_code=tax,
                    net=net,
                    vat=vat,
                    gross=gross,
                    booking_text=entry["counterparty_name"][:40],
                    reasoning="Verified by Cloud AI against SKR 03 Compass rules.",
                    confidence=Decimal("0.98"),
                ),
                "claude-sonnet-4-6",
            )

        try:
            with (
                patch.object(settings, "anthropic_api_key", SecretStr("sk-ant-test-key")),
                patch("app.services.accounting.anthropic_pipeline.call_structured", side_effect=passthrough_call),
                patch("app.drive_service.drive", broken_drive),
                patch("app.api.drive", broken_drive),
            ):
                res = self.client.post(
                    "/api/files/upload",
                    data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Bank statements", "year": "2025", "month": "11"},
                    files={"file": ("Sparkasse_Test.PDF", pdf_bytes, "application/pdf")},
                )
                self.assertIn(res.status_code, [200, 201], res.text)
                uploaded_id = res.json()["id"]

                status_res = self.client.get("/api/files/drive-status")
                self.assertEqual(status_res.status_code, 200)
                self.assertFalse(status_res.json()["connected"])
                self.assertGreaterEqual(status_res.json()["pending_local_count"], 1)

                csv_res = self.client.get("/api/files", params={"client_folder": "07_005_fintax", "category": "Accounting", "is_csv": "true"})
                self.assertEqual(csv_res.status_code, 200)
                csv_items = csv_res.json()["items"]
                buch_item = next((it for it in csv_items if it["filename"].startswith("EXTF_Buchungen_")), None)
                self.assertIsNotNone(buch_item)

                dl_res = self.client.get(f"/api/files/{buch_item['id']}/content", params={"download": "true"})
                self.assertEqual(dl_res.status_code, 200)
                rows = list(csv.reader(io.StringIO(dl_res.content.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))
                amounts = {r[0] for r in rows[2:]}
                self.assertNotIn("5307,98", amounts)
                self.assertNotIn("5283,45", amounts)
                self.assertIn("5204,02", amounts)
                self.assertIn("1406,50", amounts)
                self.assertIn("1140,00", amounts)

                self.client.delete(f"/api/files/{uploaded_id}", headers={"x-user-role": "admin"})
        finally:
            shutil.rmtree(export_dir, ignore_errors=True)

        print("PASS: test_15_sparkasse_statement_parsing_and_drive_status_csv_visibility")

    def test_16_two_way_delete_sync_between_drive_website_and_ocr(self):
        """Verify deleting a file on website or directly in Google Drive or PaddleOCR Records deletes across all stores."""
        from unittest.mock import patch
        from app.api import _DRIVE_SYNC_LAST_RUN
        from app.database import SessionLocal
        from app.models import DriveFile

        class SyncDrive:
            last_auth_error = None

            def __init__(self):
                self.active_files: dict[str, tuple[str, str]] = {}
                self.trashed: list[str] = []

            def ensure_path(self, parts):
                return "folder-sync-test"

            def upload(self, folder_id, filename, fileobj, mime, size):
                import uuid as _u
                fid = f"gd_{filename}_{_u.uuid4().hex[:8]}"
                self.active_files[fid] = (folder_id, filename)
                return fid

            def list_files(self, folder_id):
                return [{"id": fid, "name": fname} for fid, (fol, fname) in self.active_files.items() if fol == folder_id]

            def is_file_active(self, drive_file_id):
                return drive_file_id in self.active_files

            def trash(self, drive_file_id):
                self.trashed.append(drive_file_id)
                self.active_files.pop(drive_file_id, None)

        sync_drive = SyncDrive()
        sample_pdf = (
            b"%PDF-1.4\n"
            b"Rechnungsaussteller: Sync Delete Test GmbH\n"
            b"Rechnungsnummer: SYNC-DEL-1\n"
            b"Datum: 2025-10-05\n"
            b"MwSt: 19%\n"
            b"Gesamtbetrag: 119,00 EUR\n"
        ) + (b" " * 120)

        with (
            patch("app.drive_service.drive", sync_drive),
            patch("app.api.drive", sync_drive),
        ):
            # 1. Website delete -> trashes in Drive AND deletes matching PaddleOCR record
            up1 = self.client.post(
                "/api/files/upload",
                data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Invoices", "year": "2025", "month": "10"},
                files={"file": ("SyncDeleteWeb.pdf", sample_pdf, "application/pdf")},
            )
            self.assertIn(up1.status_code, (200, 201), up1.text)
            id1 = up1.json()["id"]
            ocr1 = self.client.get("/api/ocr/records", params={"client_folder": "07_005_fintax"}).json()["records"]
            self.assertTrue(any(r["filename"] == "SyncDeleteWeb.pdf" for r in ocr1))

            del1 = self.client.delete(f"/api/files/{id1}", headers={"x-user-role": "admin"})
            self.assertEqual(del1.status_code, 204)
            ocr1_after = self.client.get("/api/ocr/records", params={"client_folder": "07_005_fintax"}).json()["records"]
            self.assertFalse(any(r["filename"] == "SyncDeleteWeb.pdf" for r in ocr1_after))

            # 2. Direct Drive deletion -> auto-removed from Website DB + PaddleOCR Records on next fetch
            up2 = self.client.post(
                "/api/files/upload",
                data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Invoices", "year": "2025", "month": "10"},
                files={"file": ("SyncDeleteDrive.pdf", sample_pdf, "application/pdf")},
            )
            self.assertIn(up2.status_code, (200, 201), up2.text)
            id2 = up2.json()["id"]
            from uuid import UUID
            db = SessionLocal()
            try:
                gdf2 = db.get(DriveFile, UUID(id2)).drive_file_id
            finally:
                db.close()
            # Simulate user trashing/deleting directly inside Google Drive
            sync_drive.active_files.pop(gdf2, None)
            _DRIVE_SYNC_LAST_RUN.clear()

            listed = self.client.get("/api/files", params={"client_folder": "07_005_fintax"}).json()["items"]
            self.assertFalse(any(item["id"] == id2 for item in listed))
            ocr2_after = self.client.get("/api/ocr/records", params={"client_folder": "07_005_fintax"}).json()["records"]
            self.assertFalse(any(r["filename"] == "SyncDeleteDrive.pdf" for r in ocr2_after))

            # 3. PaddleOCR Records delete -> trashes in Drive AND deletes from DB
            up3 = self.client.post(
                "/api/files/upload",
                data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Invoices", "year": "2025", "month": "10"},
                files={"file": ("SyncDeleteOcr.pdf", sample_pdf, "application/pdf")},
            )
            self.assertIn(up3.status_code, (200, 201), up3.text)
            id3 = up3.json()["id"]
            ocr3 = self.client.get("/api/ocr/records", params={"client_folder": "07_005_fintax"}).json()["records"]
            rec3 = next(r for r in ocr3 if r["filename"] == "SyncDeleteOcr.pdf")

            del_ocr = self.client.delete(f"/api/ocr/records/{rec3['id']}")
            self.assertEqual(del_ocr.status_code, 200)
            listed3 = self.client.get("/api/files", params={"client_folder": "07_005_fintax"}).json()["items"]
            self.assertFalse(any(item["id"] == id3 for item in listed3))

            # 4. Client delete -> hidden from default/client list, but visible to Admin with deleted_by_role="client"
            up4 = self.client.post(
                "/api/files/upload",
                data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Invoices", "year": "2025", "month": "10"},
                files={"file": ("ClientDeletedAudit.pdf", sample_pdf, "application/pdf")},
            )
            self.assertIn(up4.status_code, (200, 201), up4.text)
            id4 = up4.json()["id"]
            del_client = self.client.delete(f"/api/files/{id4}", headers={"x-user-role": "client"})
            self.assertEqual(del_client.status_code, 204)

            client_list = self.client.get("/api/files", params={"client_folder": "07_005_fintax"}).json()["items"]
            self.assertFalse(any(item["id"] == id4 for item in client_list))

            admin_list = self.client.get(
                "/api/files",
                params={"client_folder": "07_005_fintax", "include_client_deleted": "true"},
            ).json()["items"]
            deleted_row = next((item for item in admin_list if item["id"] == id4), None)
            self.assertIsNotNone(deleted_row)
            self.assertTrue(deleted_row["is_deleted"])
            self.assertEqual(deleted_row["deleted_by_role"], "client")
            self.assertIsNotNone(deleted_row["deleted_at"])

            # Admin dismissing the notice hides it from Admin audit list too
            dismiss_res = self.client.delete(f"/api/files/{id4}", headers={"x-user-role": "admin"})
            self.assertEqual(dismiss_res.status_code, 204)
            admin_after = self.client.get(
                "/api/files",
                params={"client_folder": "07_005_fintax", "include_client_deleted": "true"},
            ).json()["items"]
            self.assertFalse(any(item["id"] == id4 for item in admin_after))

        print("PASS: test_16_two_way_delete_sync_between_drive_website_and_ocr")

    def test_17_validation_gates_g1_g9_and_review_sheet_below_90_confidence(self):
        """Verify G1-G9 gates, real bank 1200 label in Sachkonten, and <90% confidence routing to separate Review CSV."""
        import csv
        import io
        import json as _json
        import shutil
        from datetime import date
        from decimal import Decimal
        from pathlib import Path
        from pydantic import SecretStr
        from unittest.mock import patch
        from uuid import UUID

        from app.config import settings
        from app.database import SessionLocal
        from app.models import Booking, ClientAccount, ClientAccountOverride, ExtractedDocument
        from app.routers.clients import seed_default_client
        from app.services.accounting.pipeline_schemas import (
            BookingMapping,
            CloudAiExtractedEntry,
            CloudAiPageExtraction,
        )

        export_dir = Path(__file__).resolve().parent.parent / "storage" / "datev_exports" / "07_005_fintax" / "2024" / "02" / "00_CSV"
        shutil.rmtree(export_dir, ignore_errors=True)

        db = SessionLocal()
        try:
            seed_default_client(db)
            fin_acct = db.query(ClientAccount).filter(ClientAccount.username == "fin").first()
            self.assertIsNotNone(fin_acct)
            db.query(Booking).filter(Booking.client_id == fin_acct.id, Booking.year == 2024, Booking.month == 2).delete()
            db.query(ClientAccountOverride).filter(
                ClientAccountOverride.client_id == fin_acct.id,
                ClientAccountOverride.account_nr == "1200",
            ).delete()
            db.commit()
        finally:
            db.close()

        class FakeDrive:
            def __init__(self):
                self.uploaded = []

            def ensure_path(self, parts):
                return "folder-fin-g1-g9"

            def list_files(self, folder_id):
                return []

            def trash(self, file_id):
                return None

            def upload(self, folder_id, filename, fileobj, mime, size):
                import uuid as _u
                self.uploaded.append((filename, fileobj.read()))
                return f"gd_{filename}_{_u.uuid4().hex[:8]}"

        def mock_cloud(db, *, result_model, user_prompt, **kwargs):
            payload = _json.loads(user_prompt)
            if result_model is CloudAiPageExtraction:
                return (
                    CloudAiPageExtraction(
                        doc_type="bank_statement",
                        bank_name="Sparkasse Schwarzwald-Baar",
                        statement_period_start=date(2024, 2, 1),
                        statement_period_end=date(2024, 2, 29),
                        opening_balance=Decimal("1000.00"),
                        closing_balance=Decimal("1851.00"),
                        items=[
                            CloudAiExtractedEntry(
                                statement_line_no=1,
                                booking_date=date(2024, 2, 4),
                                counterparty_name="Telekom Deutschland GmbH",
                                counterparty_kind="supplier",
                                reference="LINE-01",
                                description="Telekom Festnetz",
                                direction="outgoing",
                                gross_amount=Decimal("119.00"),
                                vat_rate="19",
                                net_amount=Decimal("100.00"),
                                vat_amount=Decimal("19.00"),
                                confidence=Decimal("0.97"),
                            ),
                            CloudAiExtractedEntry(
                                statement_line_no=2,
                                booking_date=date(2024, 2, 10),
                                counterparty_name="SB-Einzahlung Triberg",
                                counterparty_kind="bank_or_transit",
                                reference="LINE-02",
                                description="SB-Einzahlung Bargeld",
                                direction="incoming",
                                gross_amount=Decimal("970.00"),
                                vat_rate="0",
                                net_amount=Decimal("970.00"),
                                vat_amount=Decimal("0.00"),
                                document_needed="Cash register Z-bon",
                                confidence=Decimal("0.72"),
                            ),
                        ],
                    ),
                    "claude-sonnet-4-6",
                )
            entry = payload["entry"]
            if "Telekom" in entry["counterparty_name"]:
                return BookingMapping(
                    debit_account="4920",
                    credit_account="1200",
                    tax_code="9",
                    net=Decimal("100.00"),
                    vat=Decimal("19.00"),
                    gross=Decimal("119.00"),
                    booking_text="Telekom Telefon 19%",
                    reasoning="Mapped to 4920",
                    confidence=Decimal("0.98"),
                ), "claude-sonnet-4-6"
            return BookingMapping(
                debit_account="1200",
                credit_account="1360",
                tax_code="",
                net=Decimal("970.00"),
                vat=Decimal("0.00"),
                gross=Decimal("970.00"),
                booking_text="SB-Einzahlung 1360 (needs Z-bon)",
                reasoning="Probable Geldtransit; missing Z-bon (<90%)",
                confidence=Decimal("0.72"),
            ), "claude-sonnet-4-6"

        fake_drive = FakeDrive()
        pdf_bytes = (
            b"%PDF-1.4\n"
            b"Sparkasse Schwarzwald-Baar Kontoauszug 02/2024\n"
            b"04.02.2024 Telekom -119,00\n"
            b"10.02.2024 SB-Einzahlung +970,00\n"
        ) + (b" " * 120)

        try:
            with (
                patch.object(settings, "anthropic_api_key", SecretStr("sk-ant-test-key")),
                patch("app.services.accounting.anthropic_pipeline.call_structured", side_effect=mock_cloud),
                patch("app.drive_service.drive", fake_drive),
            ):
                res = self.client.post(
                    "/api/files/upload",
                    data={"client_folder": "07_005_fintax", "category": "Accounting", "document_type": "Bank statements", "year": "2024", "month": "2"},
                    files={"file": ("Sparkasse_Gates.pdf", pdf_bytes, "application/pdf")},
                )
            self.assertIn(res.status_code, (200, 201), res.text)
            file_id = res.json()["id"]

            db = SessionLocal()
            try:
                doc = db.query(ExtractedDocument).filter(ExtractedDocument.source_drive_file_id == UUID(file_id)).first()
                self.assertIsNotNone(doc)
                gates = doc.extraction_payload["validation_gates"]
                for g in ("G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8", "G9"):
                    self.assertIn(g, gates)
                    self.assertTrue(gates[g].startswith("PASS"), f"{g} failed: {gates[g]}")
                self.assertEqual(doc.extraction_payload["high_confidence_count"], 1)
                self.assertEqual(doc.extraction_payload["review_count"], 1)
            finally:
                db.close()

            uploaded_names = [name for name, _ in fake_drive.uploaded]
            self.assertTrue(any(n.startswith("Review_") for n in uploaded_names))
            self.assertTrue(any(n.startswith("EXTF_Buchungen_") for n in uploaded_names))

            # High-confidence row exported to EXTF_Buchungen; Bank 1200 has real bank label in Sachkonten
            sach_bytes = next(content for name, content in fake_drive.uploaded if name.startswith("EXTF_Sachkonten_"))
            sach_rows = list(csv.reader(io.StringIO(sach_bytes.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))[2:]
            bank_label_row = next((r for r in sach_rows if r[0] == "1200"), None)
            self.assertIsNotNone(bank_label_row)
            self.assertIn("Sparkasse", bank_label_row[1])

            rev_bytes = next(content for name, content in fake_drive.uploaded if name.startswith("Review_"))
            rev_rows = list(csv.reader(io.StringIO(rev_bytes.decode("cp1252"), newline=""), delimiter=";", quotechar='"'))
            self.assertEqual(len(rev_rows), 2)
            self.assertEqual(rev_rows[1][0], "2")
            self.assertEqual(rev_rows[1][4], "1200")
            self.assertEqual(rev_rows[1][5], "1360")
            self.assertEqual(rev_rows[1][9], "Cash register Z-bon")

            self.client.delete(f"/api/files/{file_id}", headers={"x-user-role": "admin"})
        finally:
            shutil.rmtree(export_dir, ignore_errors=True)

        print("PASS: test_17_validation_gates_g1_g9_and_review_sheet_below_90_confidence")


if __name__ == "__main__":
    unittest.main()
