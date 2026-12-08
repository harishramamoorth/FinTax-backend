import uuid
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_client_token
from app.config import settings
from app.database import Base, get_db
from app.models import ClientAccount, ClientAreaRecord
from app.routers.pipeline import require_staff
from main import app


class ClientAreaRouteTests(unittest.TestCase):
    def setUp(self):
        self.jwt_secret_patch = patch.object(
            settings, "jwt_secret", SecretStr("test-only-client-area-secret-with-48-characters")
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
        self.client_account = ClientAccount(
            id=uuid.uuid4(),
            username=f"area-{uuid.uuid4().hex[:8]}",
            password_hash="hash",
            company_name="Test UG",
            client_folder=f"area-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        self.other_client = ClientAccount(
            id=uuid.uuid4(),
            username=f"area-{uuid.uuid4().hex[:8]}",
            password_hash="hash",
            company_name="Other UG",
            client_folder=f"area-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        self.db.add_all([self.client_account, self.other_client])
        self.db.commit()

        def override_db():
            yield self.db

        app.dependency_overrides[get_db] = override_db
        self.http = TestClient(app)
        self.token = create_client_token(self.client_account)
        self.other_token = create_client_token(self.other_client)

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(require_staff, None)
        self.db.close()
        self.engine.dispose()
        self.jwt_secret_patch.stop()

    def test_records_are_client_scoped_and_only_drafts_are_editable(self):
        created = self.http.post(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "correspondence",
                "status": "draft",
                "data": {"subject": "Tax assessment"},
            },
        )
        self.assertEqual(created.status_code, 201)
        record_id = created.json()["id"]

        own_records = self.http.get(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual([record["id"] for record in own_records.json()], [record_id])

        other_records = self.http.get(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.other_token}"},
        )
        self.assertEqual(other_records.json(), [])

        updated = self.http.patch(
            f"/api/client/areas/post/records/{record_id}",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"data": {"subject": "Updated tax assessment"}},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["data"]["subject"], "Updated tax assessment")

        not_owned = self.http.patch(
            f"/api/client/areas/post/records/{record_id}",
            headers={"Authorization": f"Bearer {self.other_token}"},
            json={"data": {}},
        )
        self.assertEqual(not_owned.status_code, 404)

        submitted = self.http.post(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"record_type": "letter", "status": "submitted", "data": {"subject": "Sent"}},
        )
        locked = self.http.patch(
            f"/api/client/areas/post/records/{submitted.json()['id']}",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"data": {"subject": "Changed"}},
        )
        self.assertEqual(locked.status_code, 409)

    def test_invoices_are_read_only_and_authentication_is_required(self):
        unauthenticated = self.http.get("/api/client/areas/post/records")
        self.assertEqual(unauthenticated.status_code, 401)

        invoice = self.http.post(
            "/api/client/areas/inv/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"record_type": "invoice", "status": "submitted", "data": {}},
        )
        self.assertEqual(invoice.status_code, 403)

    def test_client_can_reply_to_open_query_and_mark_assessment_paid(self):
        query_record = self.http.post(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "correspondence",
                "status": "submitted",
                "data": {"query": "Please provide the receipt."},
            },
        )
        stored_query = self.db.get(ClientAreaRecord, uuid.UUID(query_record.json()["id"]))
        stored_query.status = "needs_information"
        self.db.commit()
        reply = self.http.post(
            f"/api/client/areas/post/records/{query_record.json()['id']}/reply",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"text": "The receipt is attached.", "file_ids": []},
        )
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json()["data"]["client_replies"][0]["text"], "The receipt is attached.")

        assessment = self.http.post(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "correspondence",
                "status": "submitted",
                "data": {"is_assessment": True, "amount": "125.00"},
            },
        )
        paid = self.http.post(
            f"/api/client/areas/post/records/{assessment.json()['id']}/paid",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(paid.status_code, 200)
        self.assertTrue(paid.json()["data"]["client_paid_marked"])

    def test_only_staff_can_set_letter_workflow_state(self):
        created = self.http.post(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"record_type": "correspondence", "status": "submitted", "data": {"subject": "Tax letter"}},
        )
        record_id = created.json()["id"]
        forbidden = self.http.patch(
            f"/api/client/areas/staff/post/records/{record_id}",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"status": "done"},
        )
        self.assertEqual(forbidden.status_code, 403)

        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        updated = self.http.patch(
            f"/api/client/areas/staff/post/records/{record_id}",
            json={"status": "needs_information", "query_text": "Please confirm the receipt date."},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["status"], "needs_information")
        self.assertEqual(updated.json()["data"]["query_text"], "Please confirm the receipt date.")
