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
import unittest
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
        self.assertEqual(data.get("engine"), "PaddleOCR PP-OCRv4")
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
        self.assertEqual(record["ocr_engine"], "PaddleOCR PP-OCRv4")
        self.assertGreaterEqual(record["ocr_confidence"], 0.95)
        self.assertEqual(record["client_folder"], "07_002_haris")
        self.assertEqual(record["category"], "Accounting")
        self.assertEqual(record["entities"]["counterparty"], "Siemens Energy AG")
        self.assertEqual(record["entities"]["reference"], "RE-2026-9901")
        self.assertEqual(record["entities"]["gross_amount"], "2499.00")
        self.assertEqual(record["entities"]["vat_rate"], "19")
        print(f"PASS: test_03_extract_endpoint_pdf (Extracted Counterparty: {record['entities']['counterparty']}, Gross: {record['entities']['gross_amount']} EUR)")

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
        upload_res = self.client.post("/api/files/upload", data=data, files=files)
        self.assertIn(upload_res.status_code, [200, 201])

        # Verify it now appears in GET /api/ocr/records for client_folder=07_002_haris
        ocr_res = self.client.get("/api/ocr/records?client_folder=07_002_haris")
        self.assertEqual(ocr_res.status_code, 200)
        records = ocr_res.json()["records"]
        matching = [r for r in records if "Telekom" in r["filename"]]
        self.assertGreaterEqual(len(matching), 1, "Uploaded file was not found in saved OCR records!")
        telekom_rec = matching[0]
        self.assertEqual(telekom_rec["entities"]["counterparty"], "Telekom Deutschland GmbH")
        self.assertEqual(telekom_rec["entities"]["gross_amount"], "178.50")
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
        self.assertEqual(record["ocr_engine"], "PaddleOCR PP-OCRv4")
        self.assertGreaterEqual(record["ocr_confidence"], 0.95)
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

    def test_11_large_upload_and_wrong_category_only_action(self):
        """Verify large (>15MB) uploads succeed and action warning only triggers on wrong category."""
        # 1. Normal Accounting upload > 15MB with incomplete text -> NO warning, 201 Created
        large_content = b"%PDF-1.4\nSample receipt content without all regex fields\n" + (b"0" * (16 * 1024 * 1024))
        res_large = self.client.post(
            "/api/files/upload",
            data={"client_folder": "07_002_haris", "category": "Accounting", "document_type": "Bank statements"},
            files={"file": ("Bank_Statement_Large.pdf", large_content, "application/pdf")},
        )
        self.assertIn(res_large.status_code, [200, 201])
        large_json = res_large.json()
        self.assertIsNone(large_json.get("warning"))

        # Clean up large uploaded record
        if large_json.get("id"):
            self.client.delete(f"/api/files/{large_json['id']}", headers={"x-user-role": "admin"})

        # 2. Wrong category upload (Bank statement uploaded to Formation) -> warning MUST trigger
        wrong_cat_content = b"%PDF-1.4\nDeutsche Bank Kontoauszug\n" + (b" " * 200)
        res_wrong = self.client.post(
            "/api/files/upload",
            data={"client_folder": "07_002_haris", "category": "Formation", "document_type": "ID card / Passport"},
            files={"file": ("Kontoauszug_Feb2026.pdf", wrong_cat_content, "application/pdf")},
        )
        self.assertIn(res_wrong.status_code, [200, 201])
        wrong_json = res_wrong.json()
        self.assertIsNotNone(wrong_json.get("warning"))
        self.assertIn("mismatch", wrong_json["warning"].lower())

        if wrong_json.get("id"):
            self.client.delete(f"/api/files/{wrong_json['id']}", headers={"x-user-role": "admin"})

        print("PASS: test_11_large_upload_and_wrong_category_only_action")

    def test_12_csv_generated_on_upload(self):
        """Verify uploading Accounting and Non-Accounting files generates CSV files."""
        from pathlib import Path

        acc_pdf = (
            b"%PDF-1.4\n"
            b"Rechnungsaussteller: CSV Test Lieferant GmbH\n"
            b"Rechnungsnummer: RE-CSV-100\n"
            b"Datum: 2026-03-10\n"
            b"Gesamtbetrag: 238,00 EUR\n"
        ) + (b" " * 100)
        res_acc = self.client.post(
            "/api/files/upload",
            data={"client_folder": "07_002_haris", "category": "Accounting", "document_type": "Bank statements", "year": "2026", "month": "3"},
            files={"file": ("CSV_Test_Bank.pdf", acc_pdf, "application/pdf")},
        )
        self.assertIn(res_acc.status_code, [200, 201])
        acc_csv_dir = Path(__file__).resolve().parent.parent / "storage" / "accounting" / "07_002_haris" / "202603" / "csv" / "CSV_Test_Bank"
        self.assertTrue(acc_csv_dir.exists())
        self.assertTrue(any(p.name.startswith("EXTF_Buchungen_") and p.suffix == ".csv" for p in acc_csv_dir.iterdir()))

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

        if res_acc.json().get("id"):
            self.client.delete(f"/api/files/{res_acc.json()['id']}", headers={"x-user-role": "admin"})
        if res_pay.json().get("id"):
            self.client.delete(f"/api/files/{res_pay.json()['id']}", headers={"x-user-role": "admin"})
        import shutil
        shutil.rmtree(acc_csv_dir, ignore_errors=True)
        pay_csv_file.unlink(missing_ok=True)
        print("PASS: test_12_csv_generated_on_upload")


if __name__ == "__main__":
    unittest.main()
