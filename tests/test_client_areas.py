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
from app.models import (
    ClientAccount,
    ClientAreaRecord,
    DriveFile,
    MoneyAccount,
    MoneyDocument,
    MoneyStatement,
    MoneyTransaction,
)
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

        submitted_draft = self.http.patch(
            f"/api/client/areas/post/records/{record_id}",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"data": {"subject": "Updated tax assessment"}, "status": "submitted"},
        )
        self.assertEqual(submitted_draft.status_code, 200)
        self.assertEqual(submitted_draft.json()["status"], "submitted")

        locked_draft = self.http.patch(
            f"/api/client/areas/post/records/{record_id}",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"data": {"subject": "Changed after submit"}},
        )
        self.assertEqual(locked_draft.status_code, 409)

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

    def test_file_listing_does_not_seed_demo_files_for_clients(self):
        self.client_account.client_folder = "07_005_fintax"
        self.db.commit()

        with patch("app.api.seed_default_files") as seed_files:
            response = self.http.get(
                "/api/files",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["items"], [])
            seed_files.assert_not_called()

        with patch("app.api.seed_default_files") as seed_files:
            response = self.http.get("/api/files")
            self.assertEqual(response.status_code, 200)
            seed_files.assert_called_once()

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
        self.assertEqual(reply.json()["status"], "submitted")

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

    def test_client_can_answer_one_item_in_a_bookkeeping_action_request(self):
        record = ClientAreaRecord(
            id=uuid.uuid4(),
            client_folder=self.client_account.client_folder,
            area="fibu",
            record_type="action_request",
            status="needs_information",
            data={
                "items": [
                    {"transaction_id": "tx-1", "resolved": False},
                    {"transaction_id": "tx-2", "resolved": False},
                ],
            },
        )
        self.db.add(record)
        self.db.commit()

        response = self.http.post(
            f"/api/client/areas/fibu/records/{record.id}/action-reply",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"transaction_id": "tx-1", "answer": "receipt_will_follow"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "needs_information")
        items = response.json()["data"]["items"]
        self.assertEqual(items[0]["client_response"]["answer"], "receipt_will_follow")
        self.assertFalse(items[1].get("client_response"))

        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        staff_records = self.http.get(
            f"/api/client/areas/staff/fibu/records?client_folder={self.client_account.client_folder}",
        ).json()["records"]
        visible_record = next(item for item in staff_records if item["id"] == str(record.id))
        self.assertEqual(
            visible_record["data"]["items"][0]["client_response"]["answer"],
            "receipt_will_follow",
        )

        other_client_response = self.http.post(
            f"/api/client/areas/fibu/records/{record.id}/action-reply",
            headers={"Authorization": f"Bearer {self.other_token}"},
            json={"transaction_id": "tx-2", "answer": "no_receipt_available"},
        )
        self.assertEqual(other_client_response.status_code, 404)

        invalid_comment = self.http.post(
            f"/api/client/areas/fibu/records/{record.id}/action-reply",
            headers={"Authorization": f"Bearer {self.token}"},
            json={"transaction_id": "tx-2", "answer": "comment", "comment": "   "},
        )
        self.assertEqual(invalid_comment.status_code, 422)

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

    def test_staff_company_details_are_client_scoped_and_share_workflow_updates(self):
        created_records = []
        for account, token, company_name in (
            (self.client_account, self.token, "Company details for Test UG"),
            (self.other_client, self.other_token, "Company details for Other UG"),
        ):
            response = self.http.post(
                "/api/client/areas/stamm/records",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "record_type": "company_details",
                    "status": "submitted",
                    "data": {"company_name": company_name, "file_ids": []},
                },
            )
            self.assertEqual(response.status_code, 201)
            created_records.append((account, response.json()))

        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        response = self.http.get("/api/client/areas/staff/stamm/records?limit=500")
        self.assertEqual(response.status_code, 200)
        staff_records = {record["client_folder"]: record for record in response.json()["records"]}
        self.assertEqual(set(staff_records), {self.client_account.client_folder, self.other_client.client_folder})
        self.assertEqual(staff_records[self.client_account.client_folder]["company_name"], "Test UG")

        record_id = created_records[0][1]["id"]
        updated = self.http.patch(
            f"/api/client/areas/staff/stamm/records/{record_id}",
            json={
                "status": "needs_information",
                "query_text": "Please upload a clearer ID image.",
                "data": {"staff_checklist": {"documents": True}, "assignee": "Reviewer"},
            },
        )
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(updated.json()["data"]["staff_checklist"]["documents"])
        self.assertEqual(updated.json()["data"]["assignee"], "Reviewer")

        client_view = self.http.get(
            "/api/client/areas/stamm/records",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(len(client_view.json()), 1)
        self.assertEqual(client_view.json()[0]["status"], "needs_information")
        self.assertEqual(client_view.json()[0]["data"]["query_text"], "Please upload a clearer ID image.")
        other_client_view = self.http.get(
            "/api/client/areas/stamm/records",
            headers={"Authorization": f"Bearer {self.other_token}"},
        )
        self.assertEqual([item["id"] for item in other_client_view.json()], [created_records[1][1]["id"]])

    def test_staff_company_details_workspace_lists_clients_without_submissions(self):
        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        response = self.http.get("/api/client/areas/staff/stamm/records?limit=500")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["records"], [])
        clients = {client["client_folder"]: client for client in response.json()["clients"]}
        self.assertEqual(set(clients), {self.client_account.client_folder, self.other_client.client_folder})
        self.assertEqual(clients[self.client_account.client_folder]["company_name"], "Test UG")
        self.assertNotIn("password", clients[self.client_account.client_folder])

    def test_staff_correspondence_view_exposes_submitted_details_and_persists_workflow(self):
        created = self.http.post(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "correspondence",
                "status": "submitted",
                "data": {
                    "subject": "Tax assessment",
                    "sender": "Finanzamt",
                    "file_ids": [],
                    "file_names": ["assessment.pdf"],
                },
            },
        )
        self.assertEqual(created.status_code, 201)

        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        response = self.http.get("/api/client/areas/staff/post/records?limit=500")
        self.assertEqual(response.status_code, 200)
        record = response.json()["records"][0]
        self.assertEqual(record["client_folder"], self.client_account.client_folder)
        self.assertEqual(record["company_name"], "Test UG")
        self.assertEqual(record["data"]["subject"], "Tax assessment")
        self.assertEqual(record["data"]["file_names"], ["assessment.pdf"])

        updated = self.http.patch(
            f"/api/client/areas/staff/post/records/{created.json()['id']}",
            json={
                "status": "done",
                "fintax_reply": "We reviewed the assessment.",
                "data": {"assignee": "Reviewer", "payable_amount_eur": "125.00"},
            },
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["data"]["fintax_reply"], "We reviewed the assessment.")
        self.assertEqual(updated.json()["data"]["assignee"], "Reviewer")
        self.assertEqual(updated.json()["data"]["payable_amount_eur"], "125.00")
        client_view = self.http.get(
            "/api/client/areas/post/records",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(client_view.json()[0]["status"], "done")
        self.assertEqual(client_view.json()[0]["data"]["fintax_reply"], "We reviewed the assessment.")

    def test_staff_bookkeeping_view_returns_client_bank_and_cash_records_without_full_iban(self):
        headers = {"Authorization": f"Bearer {self.token}"}
        bank_account = self.http.post(
            "/api/client/areas/fibu/records",
            headers=headers,
            json={
                "record_type": "bank_account",
                "status": "submitted",
                "data": {"bank_name": "Test Bank", "iban": "DE89370400440532013000", "last4": "3000"},
            },
        )
        self.assertEqual(bank_account.status_code, 201)
        bank_account_data = bank_account.json()["data"]
        money_account = self.db.query(MoneyAccount).filter_by(client_id=self.client_account.client_folder).one()
        self.assertEqual(bank_account_data["money_account_id"], money_account.id)
        self.assertEqual(money_account.iban, "DE89370400440532013000")

        saved_accounts = self.http.get(
            f"/api/money/saved-accounts?client_id={self.client_account.client_folder}",
            headers=headers,
        )
        self.assertEqual(saved_accounts.status_code, 200)
        self.assertEqual(saved_accounts.json()["accounts"][0]["id"], money_account.id)
        other_scope = self.http.get(
            f"/api/money/saved-accounts?client_id={self.other_client.client_folder}",
            headers=headers,
        )
        self.assertEqual(other_scope.status_code, 200)
        self.assertEqual(other_scope.json()["client_id"], self.client_account.client_folder)
        forged_admin = self.http.get(
            "/api/money/admin/clients",
            headers={"Authorization": f"Bearer {self.token}", "x-user-role": "admin"},
        )
        self.assertEqual(forged_admin.status_code, 403)

        duplicate_account = self.http.post(
            "/api/client/areas/fibu/records",
            headers=headers,
            json={
                "record_type": "bank_account",
                "status": "submitted",
                "data": {"bank_name": "Test Bank", "iban": "DE89370400440532013000", "last4": "3000"},
            },
        )
        self.assertEqual(duplicate_account.status_code, 409)

        cash_entry = self.http.post(
            "/api/client/areas/fibu/records",
            headers=headers,
            json={
                "record_type": "bookkeeping_submission",
                "status": "submitted",
                "data": {
                    "document_group": "cash_entry",
                    "period": "2026-03",
                    "amount": "25.50",
                    "direction": "expense",
                    "description": "Office supplies",
                },
            },
        )
        self.assertEqual(cash_entry.status_code, 201)
        cash_transaction = self.db.query(MoneyTransaction).filter_by(client_id=self.client_account.client_folder).one()
        self.assertEqual(cash_transaction.description, "Office supplies")
        self.assertEqual(cash_transaction.amount_out_cents, 2550)

        for file_id in ("statement-copy-1", "statement-copy-2"):
            self.db.add(
                ClientAreaRecord(
                    client_folder=self.client_account.client_folder,
                    area="fibu",
                    record_type="bookkeeping_submission",
                    status="submitted",
                    data={
                        "document_group": "bank_statement",
                        "period": "2026-03",
                        "file_id": file_id,
                        "file_name": "march-statement.pdf",
                    },
                )
            )
        self.db.commit()

        path = f"/api/client/areas/staff/fibu/records?client_folder={self.client_account.client_folder}"
        forbidden = self.http.get(path, headers=headers)
        self.assertEqual(forbidden.status_code, 403)
        forbidden_file = self.http.get("/api/files/missing-file/staff-content", headers=headers)
        self.assertEqual(forbidden_file.status_code, 403)

        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        admin_clients = self.http.get("/api/money/admin/clients")
        self.assertEqual(admin_clients.status_code, 200)
        client_summary = next(
            item for item in admin_clients.json()["clients"]
            if item["client_id"] == self.client_account.client_folder
        )
        self.assertEqual(client_summary["accounts_count"], 2)
        self.assertEqual(client_summary["bank_accounts_count"], 1)
        self.assertEqual(client_summary["cash_accounts_count"], 1)
        self.assertEqual(client_summary["cash_statements_count"], 1)
        self.assertEqual(client_summary["bookkeeping_submissions_count"], 2)
        self.assertTrue(client_summary["latest_bookkeeping_update_at"])
        admin_detail = self.http.get(f"/api/money/admin/client/{self.client_account.client_folder}?month=2026-03")
        self.assertEqual(admin_detail.status_code, 200)
        self.assertEqual(admin_detail.json()["transactions"][0]["description"], "Office supplies")
        response = self.http.get(path)
        self.assertEqual(response.status_code, 200)
        records = response.json()["records"]
        self.assertEqual({record["record_type"] for record in records}, {"bank_account", "bookkeeping_submission"})
        self.assertTrue(all(record["updated_at"] for record in records))
        bank_data = next(record["data"] for record in records if record["record_type"] == "bank_account")
        self.assertEqual(bank_data["last4"], "3000")
        self.assertNotIn("iban", bank_data)
        self.assertEqual(bank_data["money_account_id"], money_account.id)
        self.assertEqual(response.json()["client_folder"], self.client_account.client_folder)
        self.assertEqual(self.http.get("/api/files/missing-file/staff-content").status_code, 404)

    def test_cash_statement_ocr_corrects_receipt_misclassification_and_is_idempotent(self):
        file_id = uuid.uuid4()
        self.db.add(
            DriveFile(
                id=file_id,
                client_folder=self.client_account.client_folder,
                category="Accounting",
                year=2026,
                month=12,
                is_csv=False,
                filename="sample_3_cash_statement_2026_12.pdf",
                mime_type="application/pdf",
                size_bytes=100,
                drive_file_id=f"local_{file_id}",
                drive_folder_id="accounting-folder",
            )
        )
        receipt_record = ClientAreaRecord(
            client_folder=self.client_account.client_folder,
            area="fibu",
            record_type="bookkeeping_submission",
            status="submitted",
            data={
                "document_group": "cash_receipt",
                "period": "2026-12",
                "file_id": str(file_id),
                "file_name": "sample_3_cash_statement_2026_12.pdf",
            },
        )
        self.db.add(receipt_record)
        self.db.add(
            MoneyDocument(
                client_id=self.client_account.client_folder,
                drive_file_id=str(file_id),
                filename="sample_3_cash_statement_2026_12.pdf",
                document_type="cash_receipt",
                vendor="Cash statement",
                date="2026-12-18",
                amount_cents=88650,
                currency="EUR",
                month="2026-12",
            )
        )
        self.db.commit()
        headers = {"Authorization": f"Bearer {self.token}"}
        legacy = self.http.post(
            "/api/client/areas/fibu/records",
            headers=headers,
            json={
                "record_type": "bookkeeping_submission",
                "status": "submitted",
                "data": {
                    "document_group": "cash_entry",
                    "period": "2026-12",
                    "amount": 886.50,
                    "direction": "expense",
                    "description": "Cash statement",
                    "date": "2026-12-18",
                    "source_type": "receipt_ocr",
                    "source_file_id": str(file_id),
                    "source_file_name": "sample_3_cash_statement_2026_12.pdf",
                },
            },
        )
        self.assertEqual(legacy.status_code, 201, legacy.text)

        statement_data = {
            "document_group": "cash_statement",
            "period": "2026-12",
            "file_id": str(file_id),
            "file_name": "sample_3_cash_statement_2026_12.pdf",
            "source_file_id": str(file_id),
            "source_file_name": "sample_3_cash_statement_2026_12.pdf",
            "source_document_group": "cash_receipt",
            "import_status": "complete",
            "opening_balance": 500.00,
            "closing_balance": 886.50,
            "total_in": 450.00,
            "total_out": 63.50,
            "transactions": [
                {"date": "2026-12-05", "description": "Daily Shop Cash Sales", "direction": "income", "amount": 450.00},
                {"date": "2026-12-12", "description": "Office Coffee & Supplies REWE", "direction": "expense", "amount": 45.50},
                {"date": "2026-12-18", "description": "Courier Postage DHL", "direction": "expense", "amount": 18.00},
            ],
        }
        invalid_import = self.http.post(
            "/api/client/areas/fibu/records",
            headers=headers,
            json={
                "record_type": "bookkeeping_submission",
                "status": "submitted",
                "data": {**statement_data, "closing_balance": 900.00},
            },
        )
        self.assertEqual(invalid_import.status_code, 422)
        self.assertEqual(self.db.query(MoneyTransaction).filter_by(client_id=self.client_account.client_folder).count(), 1)

        imported = self.http.post(
            "/api/client/areas/fibu/records",
            headers=headers,
            json={
                "record_type": "bookkeeping_submission",
                "status": "submitted",
                "data": statement_data,
            },
        )
        self.assertEqual(imported.status_code, 201, imported.text)

        statement = self.db.query(MoneyStatement).filter_by(
            client_id=self.client_account.client_folder,
            month="2026-12",
        ).one()
        self.assertEqual(statement.opening_balance_cents, 50000)
        self.assertEqual(statement.total_in_cents, 45000)
        self.assertEqual(statement.total_out_cents, 6350)
        self.assertEqual(statement.closing_balance_cents, 88650)
        transactions = self.db.query(MoneyTransaction).filter_by(statement_id=statement.id).all()
        self.assertEqual(len(transactions), 3)
        self.assertEqual(
            self.db.query(MoneyDocument).filter_by(
                client_id=self.client_account.client_folder,
                drive_file_id=str(file_id),
            ).count(),
            0,
        )
        legacy_record = self.db.get(ClientAreaRecord, uuid.UUID(legacy.json()["id"]))
        self.db.refresh(legacy_record)
        self.assertEqual(legacy_record.data["superseded_by_cash_statement_id"], imported.json()["id"])

        repeated_import = self.http.post(
            "/api/client/areas/fibu/records",
            headers=headers,
            json={
                "record_type": "bookkeeping_submission",
                "status": "submitted",
                "data": statement_data,
            },
        )
        self.assertEqual(repeated_import.status_code, 201, repeated_import.text)
        self.assertEqual(repeated_import.json()["id"], imported.json()["id"])
        self.assertEqual(
            self.db.query(MoneyTransaction).filter_by(statement_id=statement.id).count(),
            3,
        )

        later_entry = self.http.post(
            "/api/client/areas/fibu/records",
            headers=headers,
            json={
                "record_type": "bookkeeping_submission",
                "status": "submitted",
                "data": {
                    "document_group": "cash_entry",
                    "period": "2026-12",
                    "amount": 10.00,
                    "direction": "expense",
                    "description": "Later cash expense",
                    "date": "2026-12-20",
                },
            },
        )
        self.assertEqual(later_entry.status_code, 201, later_entry.text)
        self.db.refresh(statement)
        self.assertEqual(statement.total_out_cents, 7350)
        self.assertEqual(statement.closing_balance_cents, 87650)

        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        staff_records = self.http.get(
            f"/api/client/areas/staff/fibu/records?client_folder={self.client_account.client_folder}"
        )
        self.assertEqual(staff_records.status_code, 200, staff_records.text)
        old_record = next(item for item in staff_records.json()["records"] if item["id"] == legacy.json()["id"])
        self.assertEqual(old_record["data"]["superseded_by_cash_statement_id"], imported.json()["id"])
        old_receipt = next(item for item in staff_records.json()["records"] if item["id"] == str(receipt_record.id))
        self.assertEqual(old_receipt["data"]["superseded_by_cash_statement_id"], imported.json()["id"])
        imported_record = next(item for item in staff_records.json()["records"] if item["id"] == imported.json()["id"])
        self.assertEqual(imported_record["data"]["source_document_group"], "cash_receipt")

    def test_staff_delete_removes_portal_record_without_deleting_drive_file(self):
        file_id = uuid.uuid4()
        drive_file = DriveFile(
            id=file_id,
            client_folder=self.client_account.client_folder,
            category="Accounting",
            year=2026,
            month=3,
            is_csv=False,
            filename="statement.pdf",
            mime_type="application/pdf",
            size_bytes=10,
            drive_file_id="drive-file-preserved",
            drive_folder_id="drive-folder",
        )
        self.db.add(drive_file)
        record = ClientAreaRecord(
            client_folder=self.client_account.client_folder,
            area="fibu",
            record_type="bookkeeping_submission",
            status="submitted",
            data={
                "document_group": "bank_statement",
                "period": "2026-03",
                "file_id": str(file_id),
                "file_name": "statement.pdf",
            },
        )
        self.db.add(record)
        self.db.commit()
        record_id = str(record.id)

        forbidden_delete = self.http.delete(
            f"/api/client/areas/staff/fibu/records/{record_id}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(forbidden_delete.status_code, 403)

        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        deleted = self.http.delete(f"/api/client/areas/staff/fibu/records/{record_id}")

        self.assertEqual(deleted.status_code, 204)
        self.assertIsNone(self.db.get(ClientAreaRecord, record.id))
        retained_drive_file = self.db.get(DriveFile, file_id)
        self.assertIsNotNone(retained_drive_file)
        self.assertFalse(retained_drive_file.is_deleted)
        client_records = self.http.get(
            "/api/client/areas/fibu/records",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(client_records.status_code, 200)
        self.assertEqual(client_records.json(), [])

    def test_staff_delete_archives_bank_account_without_deleting_its_history(self):
        response = self.http.post(
            "/api/client/areas/fibu/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "bank_account",
                "status": "submitted",
                "data": {"bank_name": "Test Bank", "iban": "DE89370400440532013000", "last4": "3000"},
            },
        )
        self.assertEqual(response.status_code, 201)
        record_id = response.json()["id"]
        account = self.db.query(MoneyAccount).filter_by(client_id=self.client_account.client_folder).one()

        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}
        deleted = self.http.delete(f"/api/client/areas/staff/fibu/records/{record_id}")

        self.assertEqual(deleted.status_code, 204)
        self.db.refresh(account)
        self.assertFalse(account.active)

    def test_staff_file_download_reports_storage_failure_instead_of_returning_placeholder(self):
        file_id = uuid.uuid4()
        self.db.add(
            DriveFile(
                id=file_id,
                client_folder=self.client_account.client_folder,
                category="Accounting",
                year=2026,
                month=3,
                is_csv=False,
                filename="statement.pdf",
                mime_type="application/pdf",
                size_bytes=10,
                drive_file_id="remote-file-id",
                drive_folder_id="drive-folder",
            )
        )
        self.db.commit()
        app.dependency_overrides[require_staff] = lambda: {"role": "staff", "username": "reviewer"}

        with patch("app.api.drive.stream", side_effect=RuntimeError("Drive is unavailable")):
            response = self.http.get(f"/api/files/{file_id}/staff-content")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json()["detail"],
            "The uploaded file could not be retrieved from storage.",
        )

    def test_uploaded_bookkeeping_receipt_is_added_to_money_tracking(self):
        drive_file_id = uuid.uuid4()
        self.db.add(
            DriveFile(
                id=drive_file_id,
                client_folder=self.client_account.client_folder,
                category="Accounting",
                document_type="receipt",
                year=2026,
                month=3,
                is_csv=False,
                filename="office-supplies.pdf",
                mime_type="application/pdf",
                size_bytes=123,
                drive_file_id=f"local_{drive_file_id}",
                drive_folder_id="accounting-folder",
            )
        )
        self.db.commit()

        response = self.http.post(
            "/api/client/areas/fibu/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "bookkeeping_submission",
                "status": "submitted",
                "data": {
                    "period": "2026-03",
                    "document_group": "receipt",
                    "file_id": str(drive_file_id),
                    "file_name": "office-supplies.pdf",
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        document = self.db.query(MoneyDocument).filter_by(client_id=self.client_account.client_folder).one()
        self.assertEqual(document.filename, "office-supplies.pdf")
        self.assertEqual(document.month, "2026-03")
        self.assertEqual(document.drive_file_id, str(drive_file_id))
        app.dependency_overrides[require_staff] = lambda: {"role": "admin", "username": "reviewer"}
        admin_detail = self.http.get(
            f"/api/money/admin/client/{self.client_account.client_folder}?month=2026-03"
        )
        self.assertEqual(admin_detail.status_code, 200)
        self.assertEqual(admin_detail.json()["documents"][0]["filename"], "office-supplies.pdf")

    def test_account_registration_links_prior_statement_account_without_duplicating_it(self):
        account = MoneyAccount(
            id=f"acct-{uuid.uuid4().hex[:12]}",
            client_id=self.client_account.client_folder,
            type="bank",
            country="DE",
            bank_name="Test Bank",
            iban="DE89370400440532013000",
            currency="EUR",
        )
        self.db.add(account)
        self.db.commit()

        response = self.http.post(
            "/api/client/areas/fibu/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "bank_account",
                "status": "submitted",
                "data": {"bank_name": "Test Bank", "iban": account.iban, "last4": "3000"},
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["data"]["money_account_id"], account.id)
        self.assertEqual(
            self.db.query(MoneyAccount).filter_by(client_id=self.client_account.client_folder).count(),
            1,
        )

    def test_client_statement_upload_is_visible_in_bookkeeping_records(self):
        created_account = self.http.post(
            "/api/client/areas/fibu/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "bank_account",
                "status": "submitted",
                "data": {"bank_name": "Test Bank", "iban": "DE89370400440532013000", "last4": "3000"},
            },
        )
        self.assertEqual(created_account.status_code, 201)

        with (
            patch("app.drive_service.drive.ensure_path", side_effect=["bank-folder", "cash-folder"]) as ensure_path,
            patch("app.drive_service.drive.upload", side_effect=["bank-drive-id", "cash-drive-id"]),
        ):
            statement = self.http.post(
                "/api/money/statements/upload",
                headers={"Authorization": f"Bearer {self.token}"},
                data={
                    "client_id": self.client_account.client_folder,
                    "type": "bank",
                    "month": "2026-03",
                    "currency": "EUR",
                    "opening_balance": "100",
                    "closing_balance": "125",
                    "country": "DE",
                    "bank_name": "Test Bank",
                    "iban": "DE89370400440532013000",
                    "period_from": "2026-03-01",
                    "period_to": "2026-03-31",
                },
                files={"file": ("statement.csv", b"Date,Description,In,Out\n2026-03-10,Client transfer,25,0\n", "text/csv")},
            )
            cash_statement = self.http.post(
                "/api/money/statements/upload",
                headers={"Authorization": f"Bearer {self.token}"},
                data={
                    "client_id": self.client_account.client_folder,
                    "type": "cash",
                    "month": "2026-03",
                    "currency": "EUR",
                    "opening_balance": "0",
                    "closing_balance": "20",
                    "cash_method": "Petty cash box",
                    "custodian": "Main till",
                    "period_from": "2026-03-01",
                    "period_to": "2026-03-31",
                },
                files={"file": ("cash-book.csv", b"Date,Description,In,Out\n2026-03-11,Cash sale,20,0\n", "text/csv")},
            )
        self.assertEqual(statement.status_code, 200, statement.text)
        self.assertEqual(statement.json()["statement"]["drive_sync_status"], "synced")
        self.assertEqual(cash_statement.status_code, 200, cash_statement.text)
        self.assertEqual(cash_statement.json()["statement"]["drive_sync_status"], "synced")
        self.assertEqual(
            ensure_path.call_args_list[0].args[0],
            ["clientauth", self.client_account.client_folder, "2026", "Accounting", "03", "00_CSV"],
        )
        self.assertEqual(
            ensure_path.call_args_list[1].args[0],
            ["clientauth", self.client_account.client_folder, "2026", "Accounting", "03", "00_CSV"],
        )
        self.assertEqual(
            self.db.query(DriveFile).filter_by(filename="statement.csv").one().drive_file_id,
            "bank-drive-id",
        )

        records = self.http.get(
            "/api/client/areas/fibu/records",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        statement_record = next(
            record for record in records.json()
            if record["record_type"] == "bookkeeping_submission"
            and record["data"].get("document_group") == "bank_statement"
        )
        self.assertEqual(statement_record["data"]["period"], "2026-03")
        self.assertEqual(statement_record["data"]["account_id"], created_account.json()["id"])
        self.assertEqual(statement_record["data"]["file_name"], "statement.csv")
        cash_statement_record = next(
            record for record in records.json()
            if record["record_type"] == "bookkeeping_submission"
            and record["data"].get("document_group") == "cash_statement"
        )
        self.assertEqual(cash_statement_record["data"]["file_name"], "cash-book.csv")
        app.dependency_overrides[require_staff] = lambda: {"role": "admin", "username": "reviewer"}
        admin_detail = self.http.get(
            f"/api/money/admin/client/{self.client_account.client_folder}?month=2026-03"
        )
        self.assertEqual(admin_detail.status_code, 200)
        self.assertEqual(len(admin_detail.json()["statements"]), 2)
        self.assertEqual(len(admin_detail.json()["transactions"]), 2)

    def test_staff_can_read_client_contract_submissions_by_client(self):
        created = self.http.post(
            "/api/client/areas/vert/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "contract_submission",
                "status": "submitted",
                "data": {
                    "update_type": "new_contract",
                    "partner": "Test Leasing GmbH",
                    "category": "leasing",
                    "amount_eur": 429,
                    "billing_cycle": "monthly",
                    "start_date": "2026-12-01",
                },
            },
        )
        self.assertEqual(created.status_code, 201)

        app.dependency_overrides[require_staff] = lambda: {"role": "admin", "username": "reviewer"}
        response = self.http.get(
            f"/api/client/areas/staff/vert/records?client_folder={self.client_account.client_folder}"
        )
        self.assertEqual(response.status_code, 200)
        record = next(item for item in response.json()["records"] if item["id"] == created.json()["id"])
        self.assertEqual(record["client_folder"], self.client_account.client_folder)
        self.assertEqual(record["data"]["partner"], "Test Leasing GmbH")

        all_clients = self.http.get("/api/client/areas/staff/vert/records?limit=500")
        self.assertEqual(all_clients.status_code, 200)
        self.assertTrue(any(item["id"] == created.json()["id"] for item in all_clients.json()["records"]))

        forbidden_scope = self.http.get(
            f"/api/client/areas/staff/vert/records?client_folder={self.other_client.client_folder}"
        )
        self.assertEqual(forbidden_scope.status_code, 200)
        self.assertEqual(forbidden_scope.json()["records"], [])

    def test_staff_can_read_client_payroll_submissions_across_clients(self):
        created = self.http.post(
            "/api/client/areas/lohn/records",
            headers={"Authorization": f"Bearer {self.token}"},
            json={
                "record_type": "payroll_sofortmeldung",
                "status": "submitted",
                "data": {
                    "employee_name": "Test Employee",
                    "start_date": "2026-12-01",
                    "social_security_number": "123456789",
                },
            },
        )
        self.assertEqual(created.status_code, 201)

        forbidden = self.http.get(
            "/api/client/areas/staff/lohn/records",
            headers={"Authorization": f"Bearer {self.token}", "x-user-role": "admin"},
        )
        self.assertEqual(forbidden.status_code, 403)

        app.dependency_overrides[require_staff] = lambda: {"role": "admin", "username": "reviewer"}
        response = self.http.get("/api/client/areas/staff/lohn/records")
        self.assertEqual(response.status_code, 200)
        payroll_records = response.json()["records"]
        record = next(item for item in payroll_records if item["id"] == created.json()["id"])
        self.assertEqual(record["client_folder"], self.client_account.client_folder)
        self.assertEqual(record["record_type"], "payroll_sofortmeldung")
        self.assertEqual(record["data"]["employee_name"], "Test Employee")
        self.assertTrue(record["created_at"])

        filtered = self.http.get(
            f"/api/client/areas/staff/lohn/records?client_folder={self.other_client.client_folder}"
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["records"], [])
