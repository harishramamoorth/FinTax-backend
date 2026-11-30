import unittest
import uuid
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.models import (
    Booking,
    BookingAudit,
    ClientAccountingSettings,
    ClientAccount,
    Counterparty,
    DriveFile,
    ExtractedDocument,
    StaffAccount,
)
from app.auth import hash_staff_password
from app.routers.pipeline import require_staff
from app.services.accounting.pipeline import load_skr03_catalog
from main import app


class PipelineRouteTests(unittest.TestCase):
    def setUp(self):
        self.jwt_secret_patch = patch.object(
            settings, "jwt_secret", SecretStr("test-only-jwt-secret-with-48-characters")
        )
        self.jwt_secret_patch.start()
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.db = self.Session()
        load_skr03_catalog(self.db)
        self.client_id = uuid.uuid4()
        client = ClientAccount(
            id=self.client_id,
            username=f"pipeline-{uuid.uuid4().hex[:8]}",
            password_hash="hash",
            company_name="Test UG",
            client_folder=f"pipeline-{uuid.uuid4().hex[:8]}",
        )
        self.db.add(client)
        self.db.add(
            ClientAccountingSettings(
                client_id=self.client_id,
                legal_form="ug_gmbh",
                accounting_basis="balance_sheet",
                tax_code_by_vat_rate={"19": "9"},
            )
        )
        drive_file = DriveFile(
            client_folder=client.client_folder,
            category="Accounting",
            year=2026,
            month=2,
            is_csv=False,
            filename="invoice.pdf",
            mime_type="application/pdf",
            size_bytes=123,
            drive_file_id=f"local_{uuid.uuid4().hex}",
            drive_folder_id="local_client",
        )
        self.db.add(drive_file)
        self.db.flush()
        document = ExtractedDocument(
            source_drive_file_id=drive_file.id,
            client_id=self.client_id,
            client_folder=client.client_folder,
            year=2026,
            month=2,
            status="mapped",
            doc_type="invoice_incoming",
            ocr_payload={"raw_text": "invoice"},
            extraction_payload={},
        )
        self.db.add(document)
        counterparty = Counterparty(
            client_id=self.client_id,
            client_folder=client.client_folder,
            kind="supplier",
            name_normalized="supplier",
            display_name="Supplier GmbH",
            account_nr="70000",
        )
        self.db.add(counterparty)
        self.db.flush()
        self.booking = Booking(
            document_id=document.id,
            client_id=self.client_id,
            client_folder=client.client_folder,
            counterparty_id=counterparty.id,
            year=2026,
            month=2,
            booking_date=datetime(2026, 2, 1),
            document_date=datetime(2026, 2, 1),
            debit_account="4930",
            credit_account="70000",
            tax_code="9",
            net=Decimal("100.00"),
            vat=Decimal("19.00"),
            gross=Decimal("119.00"),
            currency="EUR",
            text="Office costs",
            confidence=Decimal("0.95"),
            status="needs_review",
            review_reasons=[],
            idempotency_key=uuid.uuid4().hex,
        )
        self.db.add(self.booking)
        self.db.commit()

        def override_db():
            yield self.db

        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(require_staff, None)
        self.db.close()
        self.engine.dispose()
        self.jwt_secret_patch.stop()

    def test_bookings_are_staff_protected(self):
        response = self.client.get("/api/bookings")
        self.assertEqual(response.status_code, 401)

    def test_review_edit_audit_and_approval(self):
        app.dependency_overrides[require_staff] = lambda: {
            "role": "staff",
            "username": "reviewer",
        }
        queue = self.client.get(
            f"/api/bookings?status=needs_review&client_id={self.client_id}&year=2026&month=2"
        )
        self.assertEqual(queue.status_code, 200)
        self.assertEqual(len(queue.json()), 1)

        invalid = self.client.patch(
            f"/api/bookings/{self.booking.id}",
            json={"debit_account": "1400"},
        )
        self.assertEqual(invalid.status_code, 422)

        corrected = self.client.patch(
            f"/api/bookings/{self.booking.id}",
            json={"text": "Office supplies"},
        )
        self.assertEqual(corrected.status_code, 200)
        self.assertEqual(corrected.json()["text"], "Office supplies")
        self.assertEqual(self.db.query(BookingAudit).count(), 1)

        approved = self.client.post(f"/api/bookings/{self.booking.id}/approve")
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()["status"], "ready_for_export")

    def test_export_route_stays_disabled_by_default(self):
        app.dependency_overrides[require_staff] = lambda: {"role": "staff"}
        with patch.object(settings, "datev_export_enabled", False):
            response = self.client.post(
                "/api/exports",
                json={
                    "client_id": str(self.client_id),
                    "year": 2026,
                    "month": 2,
                },
            )
        self.assertEqual(response.status_code, 503)

    def test_legacy_accounting_upload_returns_gone(self):
        response = self.client.post("/api/accounting/upload")
        self.assertEqual(response.status_code, 410)

    def test_default_adminfintax_login_issues_admin_token(self):
        response = self.client.post(
            "/api/auth/staff-login",
            json={"username": "adminfintax", "password": "adminft"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["user"]["role"], "admin")
        self.assertEqual(payload["user"]["username"], "adminfintax")
        bookings_res = self.client.get(
            "/api/bookings",
            headers={"Authorization": f"Bearer {payload['access_token']}"},
        )
        self.assertEqual(bookings_res.status_code, 200)

    def test_staff_login_issues_token_for_review_routes_and_respects_deactivation(self):
        staff = StaffAccount(
            username="reviewer",
            email="reviewer@example.test",
            display_name="Test Reviewer",
            password_hash=hash_staff_password("a-secure-test-password"),
            role="staff",
        )
        self.db.add(staff)
        self.db.commit()

        rejected = self.client.post(
            "/api/auth/staff-login",
            json={"username": "reviewer", "password": "incorrect-password"},
        )
        self.assertEqual(rejected.status_code, 401)

        login = self.client.post(
            "/api/auth/staff-login",
            json={"username": "reviewer@example.test", "password": "a-secure-test-password"},
        )
        self.assertEqual(login.status_code, 200)
        token = login.json()["access_token"]
        response = self.client.get(
            "/api/bookings",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200)

        staff.is_active = False
        self.db.commit()
        revoked = self.client.get(
            "/api/bookings",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(revoked.status_code, 403)

    def test_staff_login_fails_closed_without_configured_jwt_secret(self):
        staff = StaffAccount(
            username="no-secret",
            email="no-secret@example.test",
            display_name="Test Reviewer",
            password_hash=hash_staff_password("a-secure-test-password"),
            role="staff",
        )
        self.db.add(staff)
        self.db.commit()
        with patch.object(settings, "jwt_secret", None):
            response = self.client.post(
                "/api/auth/staff-login",
                json={"username": "no-secret", "password": "a-secure-test-password"},
            )
        self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
