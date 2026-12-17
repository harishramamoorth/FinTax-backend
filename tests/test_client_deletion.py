import uuid
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.drive_service import drive
from app.models import (
    AnthropicBatchRun,
    Booking,
    BookingAudit,
    CalendarAppointment,
    ClientAccount,
    ClientAccountingSettings,
    ClientAreaRecord,
    ClientCounterpartyRule,
    ClientTodoState,
    Counterparty,
    DriveFile,
    ExportBatch,
    ExtractedDocument,
    LlmCallLog,
    MoneyAccount,
    MoneyAlert,
    MoneyAuditLog,
    MoneyDocument,
    MoneyMatch,
    MoneyStatement,
    MoneyTransaction,
)
from app.routers.pipeline import require_staff
from main import app


class ClientDeletionRouteTests(unittest.TestCase):
    def setUp(self):
        self.jwt_secret_patch = patch.object(
            settings, "jwt_secret", SecretStr("test-only-client-delete-secret-with-48-characters")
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
        self.client_folder = f"delete-{uuid.uuid4().hex[:8]}"
        self.client_account = ClientAccount(
            id=uuid.uuid4(),
            username=f"delete-{uuid.uuid4().hex[:8]}",
            password_hash="temporary-password",
            company_name="Deletion Test Ltd",
            client_folder=self.client_folder,
            is_active=True,
        )
        self.other_client = ClientAccount(
            id=uuid.uuid4(),
            username=f"keep-{uuid.uuid4().hex[:8]}",
            password_hash="keep-password",
            company_name="Keep Test Ltd",
            client_folder=f"keep-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        self.db.add_all([self.client_account, self.other_client])
        self.db.commit()

        def override_db():
            yield self.db

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides.pop(require_staff, None)
        self.http = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(require_staff, None)
        self.db.close()
        self.engine.dispose()
        self.jwt_secret_patch.stop()

    def test_staff_delete_removes_credentials_and_client_scoped_data(self):
        folder = self.client_folder
        account_id = self.client_account.id
        other_folder = self.other_client.client_folder
        drive_file = DriveFile(
            id=uuid.uuid4(),
            client_folder=folder,
            category="Accounting",
            year=2026,
            month=12,
            is_csv=False,
            filename="deletion-test.pdf",
            mime_type="application/pdf",
            size_bytes=1,
            drive_file_id=f"drive-{uuid.uuid4().hex}",
            drive_folder_id="test-folder",
        )
        document = ExtractedDocument(
            id=uuid.uuid4(),
            source_drive_file_id=drive_file.id,
            client_id=account_id,
            client_folder=folder,
            year=2026,
            month=12,
            ocr_payload={},
        )
        counterparty = Counterparty(
            id=uuid.uuid4(),
            client_id=account_id,
            client_folder=folder,
            kind="vendor",
            name_normalized="test vendor",
            display_name="Test Vendor",
            account_nr="70000",
        )
        export_batch = ExportBatch(
            id=uuid.uuid4(),
            client_id=account_id,
            client_folder=folder,
            year=2026,
            month=12,
            timestamp="20261216T120000",
        )
        booking = Booking(
            id=uuid.uuid4(),
            document_id=document.id,
            client_id=account_id,
            client_folder=folder,
            counterparty_id=counterparty.id,
            year=2026,
            month=12,
            booking_date=datetime.now(),
            debit_account="1200",
            credit_account="8400",
            net=Decimal("10.00"),
            vat=Decimal("1.90"),
            gross=Decimal("11.90"),
            text="Deletion test",
            idempotency_key=uuid.uuid4().hex,
            export_batch_id=export_batch.id,
        )
        money_statement = MoneyStatement(
            id=f"stmt-{uuid.uuid4().hex[:12]}",
            client_id=folder,
            type="cash",
            month="2026-12",
            drive_file_id=drive_file.drive_file_id,
        )
        money_transaction = MoneyTransaction(
            id=f"tx-{uuid.uuid4().hex[:12]}",
            statement_id=money_statement.id,
            client_id=folder,
            date="2026-12-16",
        )
        money_document = MoneyDocument(
            id=f"doc-{uuid.uuid4().hex[:12]}",
            client_id=folder,
            drive_file_id=drive_file.drive_file_id,
            filename=drive_file.filename,
        )
        money_records = [
            MoneyAccount(id=f"acct-{uuid.uuid4().hex[:12]}", client_id=folder, type="cash"),
            money_statement,
            money_transaction,
            money_document,
            MoneyMatch(
                id=f"match-{uuid.uuid4().hex[:12]}",
                transaction_id=money_transaction.id,
                document_id=money_document.id,
                client_id=folder,
            ),
            MoneyAlert(
                id=f"alert-{uuid.uuid4().hex[:12]}",
                client_id=folder,
                type="review",
                message="Deletion test",
            ),
            MoneyAuditLog(
                id=f"audit-{uuid.uuid4().hex[:12]}",
                client_id=folder,
                action="create",
                target_type="statement",
                target_id=money_statement.id,
            ),
        ]
        client_records = [
            ClientAreaRecord(
                id=uuid.uuid4(),
                client_folder=folder,
                area="stamm",
                record_type="company_details",
                status="submitted",
                data={"company_name": "Deletion Test Ltd"},
            ),
            ClientTodoState(client_folder=folder, configuration={}, statuses={}),
            CalendarAppointment(
                id=uuid.uuid4(),
                client_folder=folder,
                client_label="Deletion Test Ltd",
                title="Deletion test",
                start_utc=datetime.now(timezone.utc),
                end_utc=datetime.now(timezone.utc) + timedelta(minutes=30),
                meeting_type="meeting",
            ),
            ClientAccountingSettings(client_id=account_id),
            ClientCounterpartyRule(
                id=uuid.uuid4(),
                client_id=account_id,
                counterparty_name_normalized="test vendor",
                debit_account="1200",
                credit_account="8400",
            ),
            AnthropicBatchRun(
                id=uuid.uuid4(),
                client_id=account_id,
                client_folder=folder,
                year=2026,
                month=12,
                stage="extract",
                document_ids={"document": str(document.id)},
            ),
            LlmCallLog(
                id=uuid.uuid4(),
                document_id=document.id,
                stage="extract",
                model="test-model",
                prompt_version="test",
            ),
            BookingAudit(
                id=uuid.uuid4(),
                booking_id=booking.id,
                actor="test",
                action="create",
            ),
            ClientAreaRecord(
                id=uuid.uuid4(),
                client_folder=other_folder,
                area="stamm",
                record_type="company_details",
                status="submitted",
                data={"company_name": "Keep Test Ltd"},
            ),
        ]
        self.db.add_all([drive_file, document, counterparty, export_batch, booking, *money_records, *client_records])
        self.db.commit()
        booking_id = booking.id
        document_id = document.id
        other_client_id = self.other_client.id
        username = self.client_account.username
        advisor_id = self.client_account.advisor_id
        password = self.client_account.password_hash

        app.dependency_overrides[require_staff] = lambda: {"role": "admin"}
        with (
            patch("app.routers.clients.drive.is_file_active", return_value=True),
            patch("app.routers.clients.drive.trash") as trash_file,
            patch("app.routers.clients.drive.trash_client_folder", return_value=False) as trash_folder,
        ):
            response = self.http.delete(f"/api/clients/{account_id}")

        self.assertEqual(response.status_code, 204)
        trash_file.assert_called_once_with(drive_file.drive_file_id)
        trash_folder.assert_called_once_with(folder)
        self.db.expire_all()
        self.assertIsNone(self.db.get(ClientAccount, account_id))
        self.assertEqual(self.db.query(ClientAreaRecord).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(ClientTodoState).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(CalendarAppointment).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(DriveFile).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(ExtractedDocument).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(Booking).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(BookingAudit).filter_by(booking_id=booking_id).count(), 0)
        self.assertEqual(self.db.query(Counterparty).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(ExportBatch).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(AnthropicBatchRun).filter_by(client_folder=folder).count(), 0)
        self.assertEqual(self.db.query(LlmCallLog).filter_by(document_id=document_id).count(), 0)
        self.assertEqual(self.db.query(ClientAccountingSettings).filter_by(client_id=account_id).count(), 0)
        self.assertEqual(self.db.query(ClientCounterpartyRule).filter_by(client_id=account_id).count(), 0)
        for model in (
            MoneyAccount,
            MoneyStatement,
            MoneyTransaction,
            MoneyDocument,
            MoneyMatch,
            MoneyAlert,
            MoneyAuditLog,
        ):
            self.assertEqual(self.db.query(model).filter_by(client_id=folder).count(), 0)
        self.assertIsNotNone(self.db.get(ClientAccount, other_client_id))

        workspace = self.http.get("/api/client/areas/staff/stamm/records?limit=500")
        self.assertEqual(workspace.status_code, 200)
        self.assertNotIn(folder, [client["client_folder"] for client in workspace.json()["clients"]])
        self.assertNotIn(folder, [record["client_folder"] for record in workspace.json()["records"]])
        self.assertIn(other_folder, [client["client_folder"] for client in workspace.json()["clients"]])

        login = self.http.post(
            "/api/auth/client-login",
            json={"username": username, "password": password, "advisor_id": advisor_id},
        )
        self.assertEqual(login.status_code, 401)

    def test_delete_requires_staff_authentication(self):
        response = self.http.delete(f"/api/clients/{self.client_account.id}")
        self.assertEqual(response.status_code, 401)
        self.assertIsNotNone(self.db.get(ClientAccount, self.client_account.id))

    def test_company_details_hides_archived_client_and_its_records(self):
        self.client_account.is_active = False
        self.db.add_all([
            ClientAreaRecord(
                id=uuid.uuid4(),
                client_folder=self.client_folder,
                area="stamm",
                record_type="company_details",
                status="submitted",
                data={"company_name": "Archived Client"},
            ),
            ClientAreaRecord(
                id=uuid.uuid4(),
                client_folder=self.other_client.client_folder,
                area="stamm",
                record_type="company_details",
                status="submitted",
                data={"company_name": "Active Client"},
            ),
        ])
        self.db.commit()
        app.dependency_overrides[require_staff] = lambda: {"role": "admin"}

        response = self.http.get("/api/client/areas/staff/stamm/records?limit=500")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [client["client_folder"] for client in response.json()["clients"]],
            [self.other_client.client_folder],
        )
        self.assertEqual(
            [record["client_folder"] for record in response.json()["records"]],
            [self.other_client.client_folder],
        )

    def test_drive_folder_deletion_trashes_all_descendants(self):
        tree = {
            "client-folder": [
                {"id": "year-folder", "mimeType": "application/vnd.google-apps.folder"},
                {"id": "root-file", "mimeType": "application/pdf"},
            ],
            "year-folder": [
                {"id": "month-folder", "mimeType": "application/vnd.google-apps.folder"},
            ],
            "month-folder": [
                {"id": "nested-file", "mimeType": "application/pdf"},
            ],
        }
        drive_api = Mock()

        def list_side_effect(**kwargs):
            query = kwargs["q"]
            if query.startswith("name = 'clientauth'"):
                result = {"files": [{"id": "clientauth-folder"}]}
            elif query.startswith("name = 'drive-delete-test'"):
                result = {"files": [{"id": "client-folder"}]}
            else:
                parent_id = query.split("'")[1]
                result = {"files": tree.get(parent_id, [])}
            request = Mock()
            request.execute.return_value = result
            return request

        drive_api.files.return_value.list.side_effect = list_side_effect
        drive_api.files.return_value.update.return_value.execute.return_value = {}
        with (
            patch.object(drive, "_svc", return_value=drive_api),
            patch.object(drive, "_path_cache", {"clientauth/drive-delete-test": "client-folder"}),
            patch.object(drive, "_cache", {}),
            patch.object(drive, "_verified_folders", {}),
            patch.object(drive, "_save_cache"),
        ):
            self.assertTrue(drive.trash_client_folder("drive-delete-test"))

        trashed_ids = [call.kwargs["fileId"] for call in drive_api.files.return_value.update.call_args_list]
        self.assertEqual(set(trashed_ids), {
            "client-folder",
            "year-folder",
            "root-file",
            "month-folder",
            "nested-file",
        })
        self.assertEqual(trashed_ids[-1], "client-folder")
