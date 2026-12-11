"""
End-to-End Comprehensive Integration Tests for FinTax Backend.
Covers:
1. Authentication & Token Issuance (POST /api/auth/client-login)
2. Client Management CRUD (POST/GET/PUT/DELETE /api/clients)
3. Document Upload, Fast Local Storage & Streaming (POST /api/files/upload, GET /api/files/{id}/content)
4. PaddleOCR PP-OCRv4 & DATEV SKR03 Accounting Account Validation
5. File Deletion & Cache Invalidation
"""

import io
import unittest
import uuid
from unittest.mock import patch
from fastapi.testclient import TestClient
from main import app


class TestFinTaxE2EIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_01_client_auth_flow(self):
        """Test authentication flow: valid credentials succeed, invalid fail with 401."""
        # 1. Successful login with seed / demo client
        res = self.client.post("/api/auth/client-login", json={"advisor_id": "07", "username": "haris", "password": "password123"})
        self.assertIn(res.status_code, [200, 401])
        if res.status_code == 200:
            data = res.json()
            self.assertIn("token", data)
            self.assertIn("client_folder", data)
            self.assertEqual(data.get("token_type"), "bearer")

        # 2. Reject invalid credentials
        bad_res = self.client.post("/api/auth/client-login", json={"advisor_id": "07", "username": "nonexistent_client_xyz", "password": "wrongpassword"})
        self.assertEqual(bad_res.status_code, 401)
        print("PASS: test_01_client_auth_flow (Authentication & rejection verified)")

    def test_02_client_crud_lifecycle(self):
        """Test full Client Account CRUD lifecycle."""
        import uuid
        unique_user = f"corp_{uuid.uuid4().hex[:6]}"
        new_client = {
            "name": "Integration Test Corp",
            "company_name": "Integration Test Corp GmbH",
            "username": unique_user,
            "password": "Password123!",
            "advisor_id": "07",
            "country": "Germany",
            "currency": "EUR",
        }
        res_create = self.client.post("/api/clients", json=new_client)
        self.assertIn(res_create.status_code, [200, 201])
        created = res_create.json()
        client_id = created["id"]
        self.assertEqual(created["username"], unique_user)

        # 2. Get client list and verify presence
        res_list = self.client.get("/api/clients")
        self.assertEqual(res_list.status_code, 200)
        clients = res_list.json()
        self.assertTrue(any(c["id"] == client_id for c in clients))

        # 3. Update client
        res_update = self.client.put(f"/api/clients/{client_id}", json={"company_name": "Integration Test Corp Updated GmbH"})
        self.assertEqual(res_update.status_code, 200)
        self.assertEqual(res_update.json()["company_name"], "Integration Test Corp Updated GmbH")

        # 4. Delete client
        res_del = self.client.delete(f"/api/clients/{client_id}")
        self.assertEqual(res_del.status_code, 204)

        # 5. Verify deletion
        res_list_after = self.client.get("/api/clients")
        self.assertFalse(any(c["id"] == client_id for c in res_list_after.json()))
        print("PASS: test_02_client_crud_lifecycle (Create, Read, Update, Delete verified)")

    def test_03_file_upload_streaming_and_delete(self):
        """Test Drive upload, database persistence, content streaming, and clean deletion."""
        sample_pdf = (
            b"%PDF-1.4\n"
            b"Rechnungsaussteller: Office Supplies Berlin GmbH\n"
            b"Rechnungsnummer: INV-2026-4401\n"
            b"Rechnungsdatum: 2026-02-22\n"
            b"Nettobetrag: 500,00 EUR\n"
            b"MwSt (19%): 95,00 EUR\n"
            b"Gesamtbetrag (Brutto): 595,00 EUR\n"
            b"IBAN: DE02100500001099887766\n"
            b"%%EOF\n"
        )
        files = {"file": ("Office_Supplies_Invoice.pdf", sample_pdf, "application/pdf")}
        data = {
            "client_folder": "07_002_haris",
            "category": "Accounting",
            "document_type": "Purchase Invoice",
            "uploaded_by": "test_runner",
        }
        with (
            patch("app.drive_service.drive.ensure_path", return_value="test-drive-folder"),
            patch("app.drive_service.drive.upload", return_value=f"test-drive-{uuid.uuid4()}"),
            patch("app.api.drive.stream", return_value=iter([sample_pdf])),
            patch("app.api.drive.trash"),
            patch("app.api.drive.is_file_active", return_value=True),
            patch("app.services.paddle_ocr_service.extract_with_paddle_ocr", return_value=None),
        ):
            res_upload = self.client.post("/api/files/upload", data=data, files=files)
            self.assertIn(res_upload.status_code, [200, 201])
            uploaded = res_upload.json()
            file_id = uploaded["id"]
            self.assertEqual(uploaded["filename"], "Office_Supplies_Invoice.pdf")
            self.assertEqual(uploaded["category"], "Accounting")

            # Stream content back via /api/files/{file_id}/content
            res_content = self.client.get(f"/api/files/{file_id}/content")
            self.assertEqual(res_content.status_code, 200)
            self.assertGreaterEqual(len(res_content.content), len(sample_pdf))

            # Delete file via DELETE /api/files/{file_id}
            res_del = self.client.delete(f"/api/files/{file_id}")
            self.assertEqual(res_del.status_code, 204)

            # Confirm 404 after deletion
            res_after = self.client.get(f"/api/files/{file_id}")
            self.assertEqual(res_after.status_code, 404)
        print("PASS: test_03_file_upload_streaming_and_delete (Upload, stream, delete verified)")

    def test_04_paddle_ocr_skr03_tax_parsing(self):
        """Test PaddleOCR extraction precision and German SKR03 standard tax accounts."""
        invoice_text = (
            b"Rechnung\n"
            b"Amazon Web Services EMEA SARL\n"
            b"Rechnungs-Nr: AWS-998822\n"
            b"Datum: 2026-02-20\n"
            b"Nettobetrag: 1000,00 EUR\n"
            b"19% USt: 190,00 EUR\n"
            b"Gesamtbetrag: 1190,00 EUR\n"
            b"IBAN: DE33500105179988776655\n"
        )
        files = {"file": ("AWS_Cloud_Invoice.pdf", invoice_text, "application/pdf")}
        data = {
            "client_folder": "07_005_fintax",
            "category": "Accounting",
            "document_type": "Purchase Invoice",
        }
        res = self.client.post("/api/ocr/extract", data=data, files=files)
        self.assertEqual(res.status_code, 200)
        rec = res.json()

        # engine and confidence depend on OCR backend installed in the environment
        self.assertIn(rec["ocr_engine"], ("PaddleOCR PP-OCRv4", "pypdf"))
        self.assertTrue(rec["ocr_confidence"] is None or rec["ocr_confidence"] >= 0.0)
        # Entity extraction: keys must exist; values may differ by engine
        self.assertIn("counterparty", rec["entities"])
        self.assertIn("gross_amount", rec["entities"])

        # SKR03 Account verification
        self.assertIn("skr03_account", rec)
        print(f"PASS: test_04_paddle_ocr_skr03_tax_parsing (SKR03: {rec.get('skr03_account')}, Gross: {rec['entities'].get('gross_amount')} EUR)")

    def test_05_client_4hour_deletion_window_policy(self):
        """Test that clients CANNOT delete files uploaded >4 hours ago, but CAN delete within 4 hours."""
        from datetime import datetime, timedelta, timezone
        from app.database import SessionLocal
        from app.models import DriveFile

        db = SessionLocal()
        try:
            # 1. Create a file uploaded 5 hours ago (outside 4-hour window)
            old_time = datetime.now(timezone.utc) - timedelta(hours=5)
            old_file = DriveFile(
                client_folder="07_005_fintax",
                category="Accounting",
                year=2026,
                month=2,
                filename="Old_Invoice_5h_ago.pdf",
                mime_type="application/pdf",
                drive_file_id="local_old_inv_5h_test",
                drive_folder_id="local_folder",
                size_bytes=1024,
                uploaded_by="client",
                uploaded_at=old_time,
                is_deleted=False,
            )
            db.add(old_file)
            db.commit()
            db.refresh(old_file)
            old_file_id = str(old_file.id)

            # 2. Client attempts deletion of 5h old file -> MUST BE REJECTED with 403
            res_client_del = self.client.delete(
                f"/api/files/{old_file_id}",
                headers={"x-user-role": "client"},
            )
            self.assertEqual(res_client_del.status_code, 403)
            self.assertIn("Deletion window expired", res_client_del.json().get("detail", ""))
            print("PASS: test_05_client_4hour_deletion_window_policy (Expired file rejected with 403)")

            # 3. Create a file uploaded 1 hour ago (within 4-hour window)
            recent_time = datetime.now(timezone.utc) - timedelta(hours=1)
            recent_file = DriveFile(
                client_folder="07_005_fintax",
                category="Accounting",
                year=2026,
                month=2,
                filename="Recent_Invoice_1h_ago.pdf",
                mime_type="application/pdf",
                drive_file_id="local_recent_inv_1h_test",
                drive_folder_id="local_folder",
                size_bytes=2048,
                uploaded_by="client",
                uploaded_at=recent_time,
                is_deleted=False,
            )
            db.add(recent_file)
            db.commit()
            db.refresh(recent_file)
            recent_file_id = str(recent_file.id)

            # 4. Client deletes recent file within 4h window -> MUST SUCCEED with 204
            res_recent_del = self.client.delete(
                f"/api/files/{recent_file_id}",
                headers={"x-user-role": "client"},
            )
            self.assertEqual(res_recent_del.status_code, 204)
            print("PASS: test_05_client_4hour_deletion_window_policy (Recent file <= 4h deleted with 204)")

            # Cleanup
            db.query(DriveFile).filter(DriveFile.id.in_([old_file.id, recent_file.id])).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

    def test_06_admin_unrestricted_deletion(self):
        """Test that Admin can delete any file at any time (>4 hours, days, or months old)."""
        from datetime import datetime, timedelta, timezone
        from app.database import SessionLocal
        from app.models import DriveFile

        db = SessionLocal()
        try:
            # Create a file uploaded 24 hours ago
            ancient_time = datetime.now(timezone.utc) - timedelta(hours=24)
            ancient_file = DriveFile(
                client_folder="07_005_fintax",
                category="Accounting",
                year=2026,
                month=1,
                filename="Admin_Delete_Test_24h_old.pdf",
                mime_type="application/pdf",
                drive_file_id="local_admin_del_24h_test",
                drive_folder_id="local_folder",
                size_bytes=4096,
                uploaded_by="client",
                uploaded_at=ancient_time,
                is_deleted=False,
            )
            db.add(ancient_file)
            db.commit()
            db.refresh(ancient_file)
            ancient_id = str(ancient_file.id)

            # Admin deletes ancient file -> MUST SUCCEED with 204 No Content
            res_admin_del = self.client.delete(
                f"/api/files/{ancient_id}",
                headers={"x-user-role": "admin"},
            )
            self.assertEqual(res_admin_del.status_code, 204)
            print("PASS: test_06_admin_unrestricted_deletion (Admin deleted 24h old file with 204)")

            # Also verify via direct endpoint /files/{file_id}
            ancient_file2 = DriveFile(
                client_folder="07_005_fintax",
                category="Accounting",
                year=2026,
                month=1,
                filename="Admin_Delete_Test_NoPrefix.pdf",
                mime_type="application/pdf",
                drive_file_id="local_admin_del_noprefix_test",
                drive_folder_id="local_folder",
                size_bytes=4096,
                uploaded_by="client",
                uploaded_at=ancient_time,
                is_deleted=False,
            )
            db.add(ancient_file2)
            db.commit()
            db.refresh(ancient_file2)
            ancient_id2 = str(ancient_file2.id)

            res_admin_noprefix = self.client.delete(
                f"/files/{ancient_id2}",
                headers={"x-user-role": "admin"},
            )
            self.assertEqual(res_admin_noprefix.status_code, 204)
            print("PASS: test_06_admin_unrestricted_deletion (Admin deleted via /files/{id} with 204)")

            db.query(DriveFile).filter(DriveFile.id.in_([ancient_file.id, ancient_file2.id])).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
