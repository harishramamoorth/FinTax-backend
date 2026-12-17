from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.database import Base, get_db  # noqa: E402
from app.auth import create_staff_token  # noqa: E402
from app.config import settings  # noqa: E402
from app.models import ClientAccount, ClientAreaRecord, MoneyAlert, MoneyDocument, MoneyMatch, MoneyStatement, MoneyTransaction, StaffAccount  # noqa: E402
from app.services.money_tracking_service import run_reconciliation_checks  # noqa: E402
from app.routers import money_tracking as money_tracking_router  # noqa: E402
from main import app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    jwt_secret_patch = patch.object(
        settings, "jwt_secret", SecretStr("test-only-money-tracking-secret-with-48-characters")
    )
    jwt_secret_patch.start()
    db_file = tmp_path / "test_money_v2.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    TestingSession = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)
    db = TestingSession()
    staff = StaffAccount(
        id=uuid.uuid4(),
        username=f"money-admin-{uuid.uuid4().hex[:8]}",
        email=f"money-{uuid.uuid4().hex[:8]}@example.test",
        display_name="Money Admin",
        password_hash="test-hash",
        role="admin",
        is_active=True,
    )
    db.add(staff)
    db.commit()
    staff_token = create_staff_token(staff)
    db.close()

    def _override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db
    drive_folder_patch = patch("app.drive_service.drive.ensure_path", return_value="test-drive-folder")
    drive_upload_patch = patch(
        "app.drive_service.drive.upload",
        side_effect=lambda **kwargs: f"test-drive-{uuid.uuid4()}",
    )
    drive_folder_patch.start()
    drive_upload_patch.start()
    with TestClient(app) as tc:
        tc.headers.update({"Authorization": f"Bearer {staff_token}"})
        yield tc
    app.dependency_overrides.clear()
    drive_upload_patch.stop()
    drive_folder_patch.stop()
    jwt_secret_patch.stop()


def test_de_iban_20_chars_shows_exact_error_and_blocks(client: TestClient):
    csv_bytes = b"Date,Description,Amount\n2026-12-01,Test,100.00\n"
    resp = client.post(
        "/api/money/statements/upload",
        data={
            "client_id": "client_a",
            "type": "bank",
            "country": "DE",
            "month": "2026-12",
            "currency": "EUR",
            "opening_balance": "1000",
            "closing_balance": "1100",
            "bank_name": "Sparkasse",
            "iban": "DE893704004405320130",  # 20 chars instead of 22
        },
        files={"file": ("stmt.csv", csv_bytes, "text/csv")},
        headers={"x-user-role": "client"},
    )
    assert resp.status_code == 422
    assert "DE IBAN must be 22 characters, you entered 20." in resp.json()["detail"]


def test_admin_money_endpoints_ignore_role_header_without_staff_token(client: TestClient):
    response = client.get(
        "/api/money/admin/clients",
        headers={"Authorization": "Bearer invalid-token", "x-user-role": "admin"},
    )
    assert response.status_code == 403


def test_admin_money_tracking_hides_archived_clients_but_keeps_provisional_clients(client: TestClient):
    db = next(app.dependency_overrides[get_db]())
    archived_folder = f"archived-{uuid.uuid4().hex[:8]}"
    active_folder = f"active-{uuid.uuid4().hex[:8]}"
    provisional_folder = f"provisional-{uuid.uuid4().hex[:8]}"
    try:
        db.add_all([
            ClientAccount(
                id=uuid.uuid4(),
                username=f"archived-{uuid.uuid4().hex[:8]}",
                password_hash="test-password",
                company_name="Archived client",
                client_folder=archived_folder,
                is_active=False,
            ),
            ClientAccount(
                id=uuid.uuid4(),
                username=f"active-{uuid.uuid4().hex[:8]}",
                password_hash="test-password",
                company_name="Active client",
                client_folder=active_folder,
                is_active=True,
            ),
            MoneyStatement(
                id=f"stmt-{uuid.uuid4().hex[:12]}",
                client_id=archived_folder,
                type="bank",
                month="2026-12",
            ),
            MoneyStatement(
                id=f"stmt-{uuid.uuid4().hex[:12]}",
                client_id=provisional_folder,
                type="bank",
                month="2026-12",
            ),
        ])
        db.commit()
    finally:
        db.close()

    response = client.get("/api/money/admin/clients")
    assert response.status_code == 200
    client_ids = {row["client_id"] for row in response.json()["clients"]}
    assert active_folder in client_ids
    assert provisional_folder in client_ids
    assert archived_folder not in client_ids

    archived_detail = client.get(f"/api/money/admin/client/{archived_folder}")
    assert archived_detail.status_code == 404


def test_duplicate_upload_triggers_warning_and_manual_fallback_works(client: TestClient):
    # Simulate a PDF/file with 0 auto-extracted rows, rescued via Step 3 manual_transactions_json
    raw_pdf = b"%PDF-1.4\n% empty scan\n%%EOF"
    manual_rows = [
        {"date": "2026-12-02", "description": "Manual Rent", "amount_in": "0.00", "amount_out": "500.00"}
    ]
    r1 = client.post(
        "/api/money/statements/upload",
        data={
            "client_id": "client_a",
            "type": "bank",
            "country": "DE",
            "month": "2026-12",
            "currency": "EUR",
            "opening_balance": "1000",
            "closing_balance": "500",
            "bank_name": "Sparkasse",
            "iban": "DE89370400440532013000",
            "manual_transactions_json": json.dumps(manual_rows),
        },
        files={"file": ("Konto_Auszug_2026_0008.PDF", raw_pdf, "application/pdf")},
        headers={"x-user-role": "admin"},
    )
    assert r1.status_code == 200
    assert r1.json()["statement"]["balance_status"] == "verified"

    preview_form = {
        "client_id": "client_a",
        "type": "bank",
        "month": "2026-12",
        "iban": "DE89370400440532013000",
    }
    identical_preview = client.post(
        "/api/money/statements/extract-preview",
        data=preview_form,
        files={"file": ("renamed-copy.pdf", raw_pdf, "application/pdf")},
        headers={"x-user-role": "admin"},
    )
    assert identical_preview.status_code == 200
    assert identical_preview.json()["duplicate"]["filename"] == "Konto_Auszug_2026_0008.PDF"

    different_csv = b"Date,Description,In,Out\n2026-12-03,Another deposit,50,0\n"
    different_preview = client.post(
        "/api/money/statements/extract-preview",
        data=preview_form,
        files={"file": ("another-statement.csv", different_csv, "text/csv")},
        headers={"x-user-role": "admin"},
    )
    assert different_preview.status_code == 200
    assert different_preview.json()["duplicate"] is None

    different_upload = client.post(
        "/api/money/statements/upload",
        data={
            "client_id": "client_a",
            "type": "bank",
            "country": "DE",
            "month": "2026-12",
            "currency": "EUR",
            "opening_balance": "500",
            "closing_balance": "550",
            "bank_name": "Sparkasse",
            "iban": "DE89370400440532013000",
        },
        files={"file": ("another-statement.csv", different_csv, "text/csv")},
        headers={"x-user-role": "admin"},
    )
    assert different_upload.status_code == 200

    # The same bytes still trigger 409 even when uploaded with another filename.
    r2 = client.post(
        "/api/money/statements/upload",
        data={
            "client_id": "client_a",
            "type": "bank",
            "country": "DE",
            "month": "2026-12",
            "currency": "EUR",
            "opening_balance": "1000",
            "closing_balance": "500",
            "bank_name": "Sparkasse",
            "iban": "DE89370400440532013000",
        },
        files={"file": ("Konto_Auszug_2026_0008.PDF", raw_pdf, "application/pdf")},
        headers={"x-user-role": "admin"},
    )
    assert r2.status_code == 409
    assert "already uploaded" in r2.json()["detail"]

    replace_response = client.post(
        "/api/money/statements/upload",
        data={
            "client_id": "client_a",
            "type": "bank",
            "country": "DE",
            "month": "2026-12",
            "currency": "EUR",
            "opening_balance": "1000",
            "closing_balance": "500",
            "bank_name": "Sparkasse",
            "iban": "DE89370400440532013000",
            "manual_transactions_json": json.dumps(manual_rows),
            "replace_existing": "true",
        },
        files={"file": ("Konto_Auszug_2026_0008.PDF", raw_pdf, "application/pdf")},
        headers={"x-user-role": "admin"},
    )
    assert replace_response.status_code == 200
    assert replace_response.json()["statement"]["balance_status"] == "verified"


def test_drive_upload_failure_is_reported_without_claiming_statement_saved(client: TestClient):
    csv_bytes = b"Date,Description,In,Out\n2026-12-10,Test deposit,10,0\n"
    with patch("app.drive_service.drive.upload", side_effect=OSError("Drive unavailable")):
        response = client.post(
            "/api/money/statements/upload",
            data={
                "client_id": "client_a",
                "type": "bank",
                "country": "DE",
                "month": "2026-12",
                "currency": "EUR",
                "opening_balance": "0",
                "closing_balance": "10",
                "bank_name": "Test Bank",
                "iban": "DE89370400440532013000",
            },
            files={"file": ("drive-failure.csv", csv_bytes, "text/csv")},
            headers={"x-user-role": "admin"},
        )

    assert response.status_code == 503
    assert "Google Drive upload failed" in response.json()["detail"]


def test_generic_client_upload_is_persisted_and_available_from_drive_and_database(client: TestClient):
    file_bytes = b"%PDF-1.4\n" + (b"Client invoice content with amount 125.00 EUR and date 2026-12-10.\n" * 8) + b"%%EOF"
    with (
        patch("app.drive_service.drive.upload", return_value="gdrive-client-file-id") as drive_upload,
        patch("app.services.paddle_ocr_service.extract_with_paddle_ocr", return_value=None),
        patch("app.api.drive.stream", return_value=iter([file_bytes])) as drive_stream,
        patch("app.api.drive.is_file_active", return_value=True),
    ):
        response = client.post(
            "/api/files/upload",
            data={
                "client_folder": "client_a",
                "category": "Accounting",
                "document_type": "Purchase Invoice",
            },
            files={"file": ("client-invoice.pdf", file_bytes, "application/pdf")},
        )
        assert response.status_code == 201
        uploaded = response.json()
        drive_upload.assert_called_once()
        assert drive_upload.call_args.kwargs["fileobj"].getvalue() == file_bytes

        database_record = client.get(f"/api/files/{uploaded['id']}")
        assert database_record.status_code == 200
        assert database_record.json()["filename"] == "client-invoice.pdf"

        admin_files = client.get("/api/files?client_folder=client_a&page_size=100")
        assert admin_files.status_code == 200
        assert any(item["id"] == uploaded["id"] for item in admin_files.json()["items"])

        file_content = client.get(f"/api/files/{uploaded['id']}/content")
        assert file_content.status_code == 200
        assert file_content.content == file_bytes
        drive_stream.assert_called_once_with("gdrive-client-file-id")


def test_generic_client_upload_fails_without_drive_and_does_not_create_database_record(client: TestClient):
    file_bytes = b"%PDF-1.4\n" + (b"Client invoice content with amount 125.00 EUR.\n" * 8) + b"%%EOF"
    with (
        patch("app.drive_service.drive.upload", side_effect=OSError("Drive unavailable")),
        patch("app.api.drive.is_file_active", return_value=True),
    ):
        response = client.post(
            "/api/files/upload",
            data={"client_folder": "client_a", "category": "Accounting"},
            files={"file": ("drive-failure.pdf", file_bytes, "application/pdf")},
        )

    assert response.status_code == 503
    assert "Google Drive upload failed" in response.json()["detail"]
    admin_files = client.get("/api/files?client_folder=client_a&page_size=100")
    assert admin_files.status_code == 200
    assert not any(item["filename"] == "drive-failure.pdf" for item in admin_files.json()["items"])


def test_uploaded_statement_is_persisted_and_visible_in_admin(client: TestClient):
    csv_bytes = b"Date,Description,In,Out\n2026-12-10,Customer deposit,125,0\n"
    with patch("app.api.drive.stream", return_value=iter([csv_bytes])) as drive_stream:
        response = client.post(
            "/api/money/statements/upload",
            data={
                "client_id": "client_a",
                "type": "bank",
                "country": "DE",
                "month": "2026-12",
                "currency": "EUR",
                "opening_balance": "0",
                "closing_balance": "125",
                "bank_name": "Test Bank",
                "iban": "DE89370400440532013000",
            },
            files={"file": ("statement.csv", csv_bytes, "text/csv")},
            headers={"x-user-role": "admin"},
        )
        assert response.status_code == 200
        uploaded_statement = response.json()["statement"]
        content = client.get(f"/api/files/{uploaded_statement['drive_file_id']}/content")
        drive_stream.assert_called_once()

    assert content.status_code == 200
    assert content.content == csv_bytes
    assert uploaded_statement["drive_sync_status"] == "synced"

    clients = client.get("/api/money/admin/clients").json()["clients"]
    client_summary = next(row for row in clients if row["client_id"] == "client_a")
    assert client_summary["statements_count"] == 1

    detail = client.get("/api/money/admin/client/client_a").json()
    admin_statement = next(row for row in detail["statements"] if row["id"] == uploaded_statement["id"])
    assert admin_statement["filename"] == "statement.csv"
    assert admin_statement["file_url"] == uploaded_statement["file_url"]
    assert admin_statement["drive_sync_status"] == "synced"


def test_admin_cash_account_counts_only_include_accounts_with_activity(client: TestClient):
    from app.models import MoneyAccount

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        client_id = "cash-activity-only"
        db.add_all(
            [
                MoneyAccount(
                    id="cash-unused",
                    client_id=client_id,
                    type="cash",
                    cash_method="Unused register",
                    custodian="Office",
                    active=True,
                ),
                MoneyAccount(
                    id="cash-statement",
                    client_id=client_id,
                    type="cash",
                    cash_method="Main register",
                    custodian="Office",
                    active=True,
                ),
                MoneyAccount(
                    id="cash-entry",
                    client_id=client_id,
                    type="cash",
                    cash_method="Client app cash book",
                    custodian="Client app",
                    active=True,
                ),
                MoneyAccount(
                    id="bank-unused",
                    client_id=client_id,
                    type="bank",
                    iban="DE89370400440532013000",
                    active=True,
                ),
                MoneyStatement(
                    id="cash-activity-statement",
                    client_id=client_id,
                    account_id="cash-statement",
                    type="cash",
                    month="2026-12",
                    currency="EUR",
                ),
                ClientAreaRecord(
                    client_folder=client_id,
                    area="fibu",
                    record_type="bookkeeping_submission",
                    status="submitted",
                    data={
                        "document_group": "cash_entry",
                        "money_account_id": "cash-entry",
                    },
                ),
                MoneyAccount(
                    id="cash-idle-one",
                    client_id="cash-idle-only",
                    type="cash",
                    cash_method="Unused register 1",
                    active=True,
                ),
                MoneyAccount(
                    id="cash-idle-two",
                    client_id="cash-idle-only",
                    type="cash",
                    cash_method="Unused register 2",
                    active=True,
                ),
                ClientAreaRecord(
                    client_folder="cash-idle-only",
                    area="fibu",
                    record_type="bank_account",
                    status="submitted",
                    data={},
                ),
            ]
        )
        db.commit()
    finally:
        db.close()
        db_dependency.close()

    summary = next(
        row
        for row in client.get("/api/money/admin/clients").json()["clients"]
        if row["client_id"] == client_id
    )
    assert summary["cash_accounts_count"] == 2
    assert summary["bank_accounts_count"] == 1
    idle_summary = next(
        row
        for row in client.get("/api/money/admin/clients").json()["clients"]
        if row["client_id"] == "cash-idle-only"
    )
    assert idle_summary["cash_accounts_count"] == 0
    assert idle_summary["accounts_count"] == 0
    idle_detail = client.get("/api/money/admin/client/cash-idle-only").json()
    assert idle_detail["accounts"] == []

    detail = client.get(f"/api/money/admin/client/{client_id}").json()
    assert {account["id"] for account in detail["accounts"]} == {
        "cash-statement",
        "cash-entry",
        "bank-unused",
    }


def test_balance_mismatch_500_detected(client: TestClient):
    csv_bytes = (
        b"Date,Description,In,Out\n"
        b"2026-12-02,Customer Payment,2000.00,0.00\n"
        b"2026-12-03,Office Rent,0.00,1000.00\n"
    )
    resp = client.post(
        "/api/money/statements/upload",
        data={
            "client_id": "client_a",
            "type": "bank",
            "country": "AE",
            "month": "2026-12",
            "currency": "AED",
            "opening_balance": "5000",
            "closing_balance": "6500",
            "bank_name": "ENBD",
            "iban": "AE070331234567890123456",
        },
        files={"file": ("enbd_dec.csv", csv_bytes, "text/csv")},
        headers={"x-user-role": "admin"},
    )
    assert resp.status_code == 200
    stmt = resp.json()["statement"]
    assert stmt["balance_status"] == "mismatch"
    assert stmt["balance_diff"] == "500.00"

    admin_detail = client.get("/api/money/admin/client/client_a").json()
    assert any("Balance mismatch: 500.00" in a["message"] for a in admin_detail["alerts"])


def test_1000_withdrawal_with_850_receipts_shows_150_unexplained_partial(client: TestClient):
    csv_bytes = b"Date,Description,In,Out\n2026-12-05,Office Supplies Store,0.00,1000.00\n"
    up = client.post(
        "/api/money/statements/upload",
        data={
            "client_id": "client_a",
            "type": "bank",
            "country": "AE",
            "month": "2026-12",
            "currency": "AED",
            "opening_balance": "2000",
            "closing_balance": "1000",
            "bank_name": "ADCB",
            "iban": "AE070331234567890123456",
        },
        files={"file": ("adcb_dec.csv", csv_bytes, "text/csv")},
        headers={"x-user-role": "admin"},
    )
    assert up.status_code == 200

    reg = client.post(
        "/api/money/documents/register",
        json={
            "client_id": "client_a",
            "filename": "receipt_850.pdf",
            "document_type": "Receipt",
            "vendor": "Office Supplies Store",
            "date": "2026-12-05",
            "amount": "850.00",
            "currency": "AED",
            "month": "2026-12",
        },
        headers={"x-user-role": "admin"},
    )
    assert reg.status_code == 200

    detail = client.get("/api/money/admin/client/client_a?month=2026-12").json()
    tx = detail["transactions"][0]
    assert tx["amount_out"] == "1000.00"
    assert tx["matched_amount"] == "850.00"
    assert tx["difference"] == "150.00"
    assert tx["status"] == "partial"
    assert detail["summary"]["unexplained"] == "150.00"


def test_zero_uploads_shows_no_data_not_healthy_and_client_isolation(client: TestClient):
    # Seed a client with 0 uploads via admin/client endpoint
    empty_detail = client.get("/api/money/admin/client/empty_client").json()
    assert empty_detail["health"] == "no_data"

    # Client isolation
    csv_a = b"Date,Description,Out\n2026-12-10,Client A Expense,300.00\n"
    csv_b = b"Date,Description,Out\n2026-12-10,Client B Expense,900.00\n"
    for cid, csv_data, closing in [("client_a", csv_a, "700"), ("client_b", csv_b, "100")]:
        r = client.post(
            "/api/money/statements/upload",
            data={
                "client_id": cid,
                "type": "cash",
                "month": "2026-12",
                "currency": "EUR",
                "opening_balance": "1000",
                "closing_balance": closing,
                "cash_method": "Petty cash box",
                "custodian": "Main till",
            },
            files={"file": (f"{cid}.csv", csv_data, "text/csv")},
            headers={"x-user-role": "admin"},
        )
        assert r.status_code == 200

    detail_a = client.get("/api/money/admin/client/client_a").json()
    assert len(detail_a["transactions"]) == 1
    assert detail_a["transactions"][0]["description"] == "Client A Expense"


def test_iban_mismatch_statement_remains_visible_but_is_excluded_from_account_totals(client: TestClient):
    db_dependency = app.dependency_overrides[get_db]()
    db = next(db_dependency)
    try:
        matched = MoneyStatement(
            id="stmt-matched",
            client_id="client_a",
            account_id="account-a",
            type="bank",
            month="2026-08",
            iban="DE89370400440532013000",
            file_iban="DE89370400440532013000",
            filename="real-statement.pdf",
            total_in_cents=10_000,
            total_out_cents=4_000,
        )
        mismatched = MoneyStatement(
            id="stmt-mismatched",
            client_id="client_a",
            account_id="account-a",
            type="bank",
            month="2026-08",
            iban="DE89370400440532013000",
            file_iban="DE12500105170648489890",
            iban_mismatch=True,
            filename="test-statement.pdf",
            total_in_cents=90_000,
            total_out_cents=70_000,
        )
        db.add_all(
            [
                matched,
                mismatched,
                MoneyTransaction(
                    id="tx-matched",
                    statement_id=matched.id,
                    client_id="client_a",
                    date="2026-08-01",
                    description="Real income",
                    amount_in_cents=10_000,
                    amount_out_cents=4_000,
                ),
                MoneyTransaction(
                    id="tx-mismatched",
                    statement_id=mismatched.id,
                    client_id="client_a",
                    date="2026-08-02",
                    description="Test income",
                    amount_in_cents=90_000,
                    amount_out_cents=70_000,
                ),
            ]
        )
        db.commit()
        run_reconciliation_checks(db, "client_a", month="2026-08")
        db.add(
            MoneyDocument(
                id="doc-test-receipt",
                client_id="client_a",
                drive_file_id="receipt-drive-id",
                filename="client-receipt.pdf",
                document_type="receipt",
                vendor="Fuel Station",
                date="2026-08-03",
                amount_cents=1_000,
                currency="EUR",
                month="2026-08",
                file_url="/api/files/receipt-drive-id/content",
            )
        )
        db.commit()
    finally:
        db.close()
        db_dependency.close()

    clients = client.get("/api/money/admin/clients?month=2026-08").json()["clients"]
    summary = next(item for item in clients if item["client_id"] == "client_a")
    assert summary["total_in"] == "100.00"
    assert summary["total_out"] == "40.00"
    assert summary["transactions_count"] == 1
    assert summary["excluded_iban_mismatch_statements_count"] == 1
    assert summary["excluded_iban_mismatch_transactions_count"] == 1
    assert summary["excluded_iban_mismatch_total_in"] == "900.00"
    assert summary["excluded_iban_mismatch_total_out"] == "700.00"

    detail = client.get("/api/money/admin/client/client_a?month=2026-08").json()
    assert detail["summary"]["total_in"] == "100.00"
    assert detail["summary"]["total_out"] == "40.00"
    assert len(detail["statements"]) == 2
    assert detail["monthly_flow"] == [
        {"month": "2026-08", "total_in": "100.00", "total_out": "40.00"}
    ]
    assert detail["excluded_iban_mismatch"] == {
        "statements_count": 1,
        "transactions_count": 1,
        "total_in": "900.00",
        "total_out": "700.00",
    }
    assert {tx["iban_mismatch"] for tx in detail["transactions"]} == {False, True}
    missing_receipts = next(alert for alert in detail["alerts"] if alert["type"] == "missing_receipts")
    assert missing_receipts["message"] == "1 transaction(s) missing receipts (40.00 EUR unexplained)"
    assert not any(alert["type"] == "round_amount_outlier" for alert in detail["alerts"])
    iban_alert = next(alert for alert in detail["alerts"] if alert["type"] == "iban_mismatch")
    correction_request = client.post(
        f"/api/money/admin/alerts/{iban_alert['id']}/request-document",
        json={},
    )
    assert correction_request.status_code == 200
    assert "corrected statement" in correction_request.json()["message_sent"]

    client_summary = client.get(
        "/api/money/client/summary?client_id=client_a&month=2026-08"
    ).json()
    assert [item["transaction_id"] for item in client_summary["documents_needed"]] == ["tx-matched"]
    needed_document = client_summary["documents_needed"][0]
    assert needed_document["statement_id"] == "stmt-matched"
    assert needed_document["account_id"] == "account-a"
    assert needed_document["iban"] == "DE89370400440532013000"
    receipt_detail = next(item for item in client_summary["documents"] if item["id"] == "doc-test-receipt")
    assert receipt_detail["drive_file_id"] == "receipt-drive-id"
    assert receipt_detail["vendor"] == "Fuel Station"
    assert receipt_detail["date"] == "2026-08-03"
    assert receipt_detail["amount"] == "10.00"
    assert receipt_detail["receipt_status"] == "Not found on this statement"

    receipt_request = client.post(
        f"/api/money/admin/alerts/{missing_receipts['id']}/request-document",
        json={},
    )
    assert receipt_request.status_code == 200
    assert receipt_request.json()["transactions_count"] == 1
    assert "Real income" in receipt_request.json()["message_sent"]
    assert "Test income" not in receipt_request.json()["message_sent"]

    match_excluded = client.post(
        "/api/money/admin/transactions/tx-mismatched/match",
        json={"document_id": "doc-test-receipt"},
    )
    assert match_excluded.status_code == 422
    explain_excluded = client.post(
        "/api/money/admin/transactions/tx-mismatched/explain",
        json={"note": "Test-only statement"},
    )
    assert explain_excluded.status_code == 422
    bulk_request = client.post(
        "/api/money/admin/transactions/bulk-request",
        json={"client_id": "client_a", "transaction_ids": ["tx-matched", "tx-mismatched"]},
    )
    assert bulk_request.status_code == 200
    assert bulk_request.json()["count"] == 1
    assert bulk_request.json()["skipped"] == 1


def test_staff_bookkeeping_records_include_statement_content_hash_for_deduplication(client: TestClient):
    db_dependency = app.dependency_overrides[get_db]()
    db = next(db_dependency)
    try:
        statement = MoneyStatement(
            id="stmt-file-hash",
            client_id="client_a",
            account_id="account-a",
            type="bank",
            month="2026-08",
            filename="statement.pdf",
            file_hash="same-content-hash",
            drive_file_id="current-file-id",
        )
        db.add(statement)
        for file_id in ("old-file-id", "current-file-id"):
            db.add(
                ClientAreaRecord(
                    client_folder="client_a",
                    area="fibu",
                    record_type="bookkeeping_submission",
                    status="submitted",
                    data={
                        "period": "2026-08",
                        "document_group": "bank_statement",
                        "file_id": file_id,
                        "file_name": "statement.pdf",
                    },
                )
            )
        db.commit()
    finally:
        db.close()
        db_dependency.close()

    response = client.get(
        "/api/client/areas/staff/fibu/records?client_folder=client_a"
    )
    assert response.status_code == 200
    records = response.json()["records"]
    statement_records = [r for r in records if r["record_type"] == "bookkeeping_submission"]
    assert len(statement_records) == 2
    assert {r["data"]["file_hash"] for r in statement_records} == {"same-content-hash"}


def test_iban_mismatch_is_not_used_for_statement_continuity(client: TestClient):
    db_dependency = app.dependency_overrides[get_db]()
    db = next(db_dependency)
    try:
        db.add_all(
            [
                MoneyStatement(
                    id="stmt-correct-iban",
                    client_id="client_a",
                    account_id="account-a",
                    type="bank",
                    month="2026-08",
                    iban="DE89370400440532013000",
                    file_iban="DE89370400440532013000",
                    opening_balance_cents=530_798,
                    closing_balance_cents=355_102,
                    balance_status="verified",
                ),
                MoneyStatement(
                    id="stmt-wrong-iban",
                    client_id="client_a",
                    account_id="account-a",
                    type="bank",
                    month="2026-08",
                    iban="DE89370400440532013000",
                    file_iban="DE12500105170648489890",
                    iban_mismatch=True,
                    opening_balance_cents=500_000,
                    closing_balance_cents=425_000,
                    balance_status="verified",
                ),
            ]
        )
        db.commit()
        run_reconciliation_checks(db, "client_a")
        db.commit()
        alerts = db.query(MoneyAlert).filter(MoneyAlert.client_id == "client_a").all()
    finally:
        db.close()
        db_dependency.close()

    assert not any(alert.type == "balance_continuity" for alert in alerts)
    assert any(alert.type == "iban_mismatch" and alert.statement_id == "stmt-wrong-iban" for alert in alerts)


def test_iban_mismatch_transactions_cannot_consume_receipt_matches(client: TestClient):
    db_dependency = app.dependency_overrides[get_db]()
    db = next(db_dependency)
    try:
        db.add_all(
            [
                MoneyStatement(
                    id="stmt-real",
                    client_id="client_a",
                    account_id="account-a",
                    type="bank",
                    month="2026-08",
                    iban="DE89370400440532013000",
                    file_iban="DE89370400440532013000",
                ),
                MoneyStatement(
                    id="stmt-sample",
                    client_id="client_a",
                    account_id="account-a",
                    type="bank",
                    month="2026-08",
                    iban="DE89370400440532013000",
                    file_iban="DE12500105170648489890",
                    iban_mismatch=True,
                ),
                MoneyTransaction(
                    id="tx-sample",
                    statement_id="stmt-sample",
                    client_id="client_a",
                    date="2026-08-03",
                    description="Shop payment",
                    counterparty="Shop",
                    amount_out_cents=10_000,
                ),
                MoneyTransaction(
                    id="tx-real",
                    statement_id="stmt-real",
                    client_id="client_a",
                    date="2026-08-03",
                    description="Shop payment",
                    counterparty="Shop",
                    amount_out_cents=10_000,
                ),
                MoneyDocument(
                    id="doc-shop",
                    client_id="client_a",
                    filename="shop-receipt.pdf",
                    document_type="receipt",
                    vendor="Shop",
                    date="2026-08-03",
                    amount_cents=10_000,
                    currency="EUR",
                    month="2026-08",
                ),
            ]
        )
        db.commit()
        run_reconciliation_checks(db, "client_a", month="2026-08")
        matches = db.query(MoneyMatch).filter(MoneyMatch.client_id == "client_a").all()
    finally:
        db.close()
        db_dependency.close()

    assert [(match.transaction_id, match.status) for match in matches] == [("tx-real", "confirmed")]


def test_volksbank_sh_statement_parsing_and_carryover_exclusion():
    from app.services.money_tracking_service import (
        _extract_transactions_from_text,
        extract_statement_metadata,
        looks_like_bank_statement,
    )

    sample_text = (
        "Volksbank Schwarzwald-Baar eG\n"
        "Kontoauszug 06/2026\n"
        "IBAN: DE89370400440532013000\n"
        "Zeitraum: 01.06.2026 - 30.06.2026\n"
        "alter Kontostand 1.000,00 H\n"
        "03.06. 03.06. Kundenzahlung Rechnung 101 2.500,00 H\n"
        "10.06. 10.06. Miete Metro Immobilien 1.200,00 S\n"
        "15.06. 15.06. Erstattung Lieferant 150,00 Н\n"
        "Übertrag auf Blatt 2 2.450,00 H\n"
        "Gesamtumsatz 3.850,00\n"
        "neuer Kontostand 2.450,00 H\n"
    )
    assert looks_like_bank_statement(sample_text, "062026_Kontoauszug.pdf") is True
    meta = extract_statement_metadata(sample_text, fallback_month="2026-06")
    assert meta["iban"] == "DE89370400440532013000"
    assert meta["opening_balance_cents"] == 100_000
    assert meta["closing_balance_cents"] == 245_000

    txs, file_iban = _extract_transactions_from_text(sample_text, fallback_month="2026-06")
    assert file_iban == "DE89370400440532013000"
    assert len(txs) == 3
    assert txs[0]["date"] == "2026-06-03"
    assert txs[0]["amount_in_cents"] == 250_000
    assert txs[1]["amount_out_cents"] == 120_000
    assert txs[2]["amount_in_cents"] == 15_000


def test_pdf_statement_uses_embedded_text_statement_year_and_booking_date(monkeypatch):
    from types import SimpleNamespace

    import pypdf
    from app.services.money_tracking_service import extract_transactions_from_file

    statement_text = (
        "Frankfurter Volksbank Rhein/Main eG\n"
        "Kontoauszug Nr. 8/2024\n"
        "IBAN: DE89370400440532013000\n"
        "alter Kontostand vom 30.08.2024 100,00 H\n"
        "02.09. 02.09. Kundenzahlung 10,00 H\n"
        "02.09. 31.08. EURO-UEBERWEISUNG Lieferant 20,00 S\n"
        "neuer Kontostand vom 30.09.2024 90,00 H\n"
        "Rechnung Nr. 123/2024\n"
    )
    page = SimpleNamespace(extract_text=lambda: statement_text)
    monkeypatch.setattr(pypdf, "PdfReader", lambda _: SimpleNamespace(pages=[page]))
    monkeypatch.setitem(
        sys.modules,
        "app.services.paddle_ocr_service",
        SimpleNamespace(
            extract_with_paddle_ocr=lambda **_: pytest.fail("Text-based bank statement should not use OCR")
        ),
    )

    txs, file_iban, source = extract_transactions_from_file(
        b"%PDF-test", "Kontoauszug.pdf", fallback_month="2026-12"
    )

    assert source == "pdf_text"
    assert file_iban == "DE89370400440532013000"
    assert [tx["date"] for tx in txs] == ["2024-09-02", "2024-09-02"]
    assert sum(tx["amount_in_cents"] for tx in txs) == 1_000
    assert sum(tx["amount_out_cents"] for tx in txs) == 2_000


def test_volksbank_cash_withdrawal_labels_are_recognized():
    from app.services.money_tracking_service import _is_cash_withdrawal_desc

    assert _is_cash_withdrawal_desc("BAR-AUSZAHLUNG PN:5635")
    assert _is_cash_withdrawal_desc("Auszahlung girocard PN:4679")


def test_volksbank_cash_withdrawals_are_not_reported_as_missing_receipts(client: TestClient):
    from app.services.money_tracking_service import create_statement_from_upload

    client_id = f"cash-withdrawal-{uuid.uuid4().hex[:8]}"
    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        result = create_statement_from_upload(
            db,
            client_id=client_id,
            stmt_type="bank",
            month="2024-09",
            currency="EUR",
            opening_balance="1000.00",
            closing_balance="700.00",
            file_bytes=b"",
            filename="cash-withdrawals.pdf",
            bank_name="Volksbank",
            iban="DE89370400440532013000",
            manual_transactions=[
                {
                    "date": "2024-09-02",
                    "description": "BAR-AUSZAHLUNG PN:5635",
                    "amount_in": "0.00",
                    "amount_out": "100.00",
                },
                {
                    "date": "2024-09-03",
                    "description": "Auszahlung girocard PN:4679",
                    "amount_in": "0.00",
                    "amount_out": "200.00",
                },
            ],
        )

        transactions = (
            db.query(MoneyTransaction)
            .filter(MoneyTransaction.statement_id == result["id"])
            .all()
        )
        assert len(transactions) == 2
        assert all(tx.status == "matched" for tx in transactions)
        assert all(tx.is_cash_withdrawal for tx in transactions)
        assert db.query(MoneyAlert).filter(
            MoneyAlert.client_id == client_id,
            MoneyAlert.type == "missing_receipts",
        ).count() == 0
    finally:
        db.close()
        db_dependency.close()


def test_ingest_statement_routes_to_statement_only_never_receipt(client: TestClient):
    from app.services.money_tracking_service import ingest_bookkeeping_upload_to_money_tracking

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        ocr_rec = {
            "raw_text": (
                "Sparkasse\nKontoauszug 12/2026\nIBAN: DE89370400440532013000\n"
                "alter Kontostand 500,00 H\n"
                "05.12.2026 Shop Verkauf 250,00 H\n"
                "neuer Kontostand 750,00 H\n"
            ),
            "entities": {},
        }
        res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id="client_auto_test",
            file_bytes=ocr_rec["raw_text"].encode("utf-8"),
            filename="122026_Kontoauszug.pdf",
            ocr_record=ocr_rec,
            document_type="Bank statements",
            month="2026-12",
        )
        assert res["kind"] == "statement"
        assert db.query(MoneyStatement).filter(MoneyStatement.client_id == "client_auto_test").count() == 1
        assert db.query(MoneyDocument).filter(MoneyDocument.client_id == "client_auto_test").count() == 0
    finally:
        db.close()
        db_dependency.close()


def test_register_document_blocks_bank_statement(client: TestClient):
    resp = client.post(
        "/api/money/documents/register",
        json={
            "client_id": "client_a",
            "filename": "062026_Kontoauszug.pdf",
            "document_type": "Receipt",
            "vendor": "Volksbank",
            "date": "2026-06-30",
            "amount": "100.00",
            "currency": "EUR",
        },
    )
    assert resp.status_code == 422


def test_zero_seed_records_and_non_monetary_masking():
    from app.services.paddle_ocr_service import _get_default_seed_records, extract_entities_from_text

    assert _get_default_seed_records() == []
    text = (
        "REWE Markt GmbH\n"
        "Kontonummer: 6000434602\n"
        "TSE-Beleg-Nr: 99887766\n"
        "USt-IdNr: DE123456789\n"
        "Gesamtbetrag (Brutto): 42,50 EUR\n"
    )
    ent = extract_entities_from_text(text, "rewe_beleg.pdf")
    assert ent["gross_amount"] == "42.50"


def test_volksbank_multiline_header_month_carryover_and_auto_explain_fees(client: TestClient):
    from app.services.money_tracking_service import (
        extract_statement_metadata,
        ingest_bookkeeping_upload_to_money_tracking,
    )

    volksbank_text = (
        "Volksbank Schwarzwald-Baar eG\n"
        "Kontoauszug Nr. 6/2026\n"
        "IBAN: DE89370400440532013000\n"
        "alter Kontostand vom 29.05.2026 | 4.152,96 H\n"
        "03.06. 03.06. Kundenzahlung Rechnung 201 1.000,00 H\n"
        "15.06. 15.06. Abschluss lt. Anlage Grundpreis Kontoführung 19,57 S\n"
        "20.06. 20.06. Finanzamt Umsatzsteuer 1.200,00 S\n"
        "25.06. 25.06. Lieferant Metro GmbH 500,00 S\n"
        "Übertrag auf Blatt 2 | 3.433,39 H\n"
        "Übertrag von Blatt 1 | 3.433,39 H\n"
        "Summe Abschlussposten 19,57 S\n"
        "neuer Kontostand vom 30.06.2026 | 3.433,39 H\n"
    )
    meta = extract_statement_metadata(volksbank_text, fallback_month="2026-12")
    assert meta["month"] == "2026-06"
    assert meta["opening_balance_cents"] == 415_296
    assert meta["closing_balance_cents"] == 343_339

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id="client_vb_test",
            file_bytes=volksbank_text.encode("utf-8"),
            filename="062026_Kontoauszug.pdf",
            ocr_record={"raw_text": volksbank_text, "entities": {}},
            document_type="Bank statements",
            month="2026-12",
        )
        stmt = db.query(MoneyStatement).filter(MoneyStatement.id == res["statement_id"]).first()
        assert stmt is not None
        assert stmt.month == "2026-06"
        assert stmt.balance_diff_cents == 0
        assert stmt.balance_status == "verified"

        txs = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == stmt.id).all()
        assert len(txs) == 4
        fee_tx = next(t for t in txs if "Abschluss" in t.description)
        tax_tx = next(t for t in txs if "Finanzamt" in t.description)
        vendor_tx = next(t for t in txs if "Metro" in t.description)
        assert fee_tx.status == "matched"
        assert fee_tx.explained_amount_cents == 1957
        assert "Bank fee" in fee_tx.note
        assert tax_tx.status == "matched"
        assert tax_tx.explained_amount_cents == 120_000
        assert "statutory payment" in tax_tx.note
        assert vendor_tx.status == "unmatched"
    finally:
        db.close()
        db_dependency.close()


def test_reference_id_matching_internal_transfer_and_stale_alert_cleanup(client: TestClient):
    from app.models import MoneyAccount, MoneyAlert, MoneyDocument, MoneyTransaction
    from app.services.money_tracking_service import create_statement_from_upload, run_reconciliation_checks

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_010_refmatch"
        # Seed an old unresolved alert from a different month (2026-01)
        db.add(MoneyAlert(
            client_id=cid,
            month="2026-01",
            type="missing_receipt",
            severity="yellow",
            message="Stale alert from 2026-01",
            resolved=False,
        ))
        # Seed a second active bank account for internal transfer IBAN detection
        db.add(MoneyAccount(
            client_id=cid,
            type="bank",
            country="DE",
            bank_name="Commerzbank",
            iban="DE89370400440532013000",
            currency="EUR",
            active=True,
        ))
        # Seed a receipt whose filename carries the invoice reference RE-2026-8841
        db.add(MoneyDocument(
            id="doc-ref-8841",
            client_id=cid,
            filename="Invoice_RE-2026-8841.pdf",
            document_type="Invoice",
            vendor="Office Supplies",
            date="2026-06-05",
            amount_cents=23800,
            currency="EUR",
            month="2026-06",
        ))
        db.commit()

        res = create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="1000.00",
            closing_balance="262.00",
            file_bytes=b"%PDF-1.4\nrefmatch-stmt",
            filename="stmt_2026_06.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {
                    "date": "2026-06-10",
                    "description": "SEPA Ueberweisung RE-2026-8841 Buerobedarf",
                    "amount_in": "0.00",
                    "amount_out": "238.00",
                },
                {
                    "date": "2026-06-11",
                    "description": "Geldtransit an eigenes Konto DE89370400440532013000",
                    "amount_in": "0.00",
                    "amount_out": "500.00",
                },
            ],
            replace_existing=True,
        )
        assert res["balance_status"] == "verified"

        run_reconciliation_checks(db, cid, month="2026-06")

        # Stale 2026-01 alert must be cleared
        old_alerts = db.query(MoneyAlert).filter(MoneyAlert.client_id == cid, MoneyAlert.month == "2026-01", MoneyAlert.resolved.is_(False)).all()
        assert old_alerts == []

        txs = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).all()
        ref_tx = next(t for t in txs if "RE-2026-8841" in t.description)
        xfer_tx = next(t for t in txs if "Geldtransit" in t.description)
        assert ref_tx.status == "matched"
        assert ref_tx.explained_amount_cents == 23800
        assert xfer_tx.status == "matched"
        assert xfer_tx.explained_amount_cents == 50000
        assert "Internal account transfer" in xfer_tx.note
    finally:
        db.close()
        db_dependency.close()


def test_multipage_receipt_bundle_splits_and_skips_continuation_pages(client: TestClient):
    from app.models import MoneyDocument
    from app.services.money_tracking_service import ingest_bookkeeping_upload_to_money_tracking

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_011_bundle"
        ocr_rec = {
            "raw_text": "Page 1 Telekom 49,90 EUR\nPage 2 Seite 2 von 2 Fortsetzung\nPage 3 Shell Tankstelle 85,50 EUR",
            "lines": [
                {"page": 1, "text": "Telekom Deutschland GmbH"},
                {"page": 1, "text": "Rechnungsdatum: 04.06.2026"},
                {"page": 1, "text": "Gesamtbetrag: 49,90 EUR"},
                {"page": 2, "text": "Seite 2 von 2"},
                {"page": 2, "text": "Einzelverbindungsnachweis Fortsetzung"},
                {"page": 3, "text": "Shell Deutschland GmbH"},
                {"page": 3, "text": "Datum: 08.06.2026"},
                {"page": 3, "text": "Summe Brutto: 85,50 EUR"},
            ],
            "entities": {},
        }
        res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=b"%PDF-1.4\nbundle",
            filename="June_Receipts_Bundle.pdf",
            ocr_record=ocr_rec,
            document_type="Receipt",
            month="2026-06",
        )
        assert res["kind"] == "documents"
        docs = db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).order_by(MoneyDocument.amount_cents.asc()).all()
        assert len(docs) == 2
        assert [d.amount_cents for d in docs] == [4990, 8550]
    finally:
        db.close()
        db_dependency.close()


def test_xlsx_and_pdf_exports_return_valid_formatted_documents(client: TestClient):
    from app.services.money_tracking_service import create_statement_from_upload

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_012_export"
        create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="1000.00",
            closing_balance="900.00",
            file_bytes=b"%PDF-1.4\nexport-test",
            filename="export_stmt.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {
                    "date": "2026-06-12",
                    "description": "Amazon\x00EU\ufffdPurchase",
                    "amount_in": "0.00",
                    "amount_out": "100.00",
                },
            ],
            replace_existing=True,
        )
    finally:
        db.close()
        db_dependency.close()

    xlsx_resp = client.get(f"/api/money/admin/client/{cid}/export.xlsx?month=2026-06")
    assert xlsx_resp.status_code == 200
    assert "spreadsheetml" in xlsx_resp.headers["content-type"]
    assert len(xlsx_resp.content) > 1000

    pdf_resp = client.get(f"/api/money/admin/client/{cid}/export.pdf?month=2026-06")
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"].startswith("application/pdf")
    assert pdf_resp.content.startswith(b"%PDF-1.4")
    assert b"???" not in pdf_resp.content


def test_reconciliation_prunes_carryover_rows_and_cleanup_endpoint_works(client: TestClient):
    from app.models import MoneyAlert, MoneyDocument, MoneyStatement, MoneyTransaction
    from app.services.money_tracking_service import create_statement_from_upload, run_reconciliation_checks

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_013_cleanup"
        res = create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="1000.00",
            closing_balance="900.00",
            file_bytes=b"%PDF-1.4\ncleanup-test",
            filename="cleanup_stmt.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {
                    "date": "2026-06-12",
                    "description": "Office Depot",
                    "amount_in": "0.00",
                    "amount_out": "100.00",
                },
            ],
            replace_existing=True,
        )
        stmt_id = res["id"]

        # Inject a stale carryover row, a zero-amount row, and an orphaned transaction
        db.add(MoneyTransaction(
            statement_id=stmt_id,
            client_id=cid,
            date="2026-06-01",
            description="alter Kontostand vom 29.05.2026",
            amount_in_cents=100000,
            amount_out_cents=0,
            currency="EUR",
            status="matched",
        ))
        db.add(MoneyTransaction(
            statement_id=stmt_id,
            client_id=cid,
            date="2026-06-15",
            description="Informational zero line",
            amount_in_cents=0,
            amount_out_cents=0,
            currency="EUR",
            status="pending",
        ))
        db.add(MoneyTransaction(
            statement_id="non-existent-stmt-id",
            client_id=cid,
            date="2026-06-16",
            description="Orphan row",
            amount_in_cents=0,
            amount_out_cents=5000,
            currency="EUR",
            status="unmatched",
        ))
        db.add(MoneyDocument(
            client_id=cid,
            filename="receipt.pdf",
            document_type="Receipt",
            vendor="Office Depot",
            date="2026-06-12",
            amount_cents=10000,
            currency="EUR",
            month="2026-06",
        ))
        db.commit()

        # Normal cleanup removes orphan and prunes carryover/zero rows
        clean_resp = client.post(f"/api/money/admin/client/{cid}/cleanup")
        assert clean_resp.status_code == 200
        clean_data = clean_resp.json()
        assert clean_data["ok"] is True
        assert clean_data["reset_all"] is False
        assert clean_data["orphans_deleted"] == 1

        db.expire_all()
        rem_txs = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).all()
        assert len(rem_txs) == 1
        assert rem_txs[0].description == "Office Depot"
        stmt = db.get(MoneyStatement, stmt_id)
        assert stmt is not None
        assert stmt.total_in_cents == 0
        assert stmt.total_out_cents == 10000
        assert stmt.balance_diff_cents == 0
        assert stmt.balance_status == "verified"

        # reset_all=true wipes all Money Tracking data for the client
        reset_resp = client.post(f"/api/money/admin/client/{cid}/cleanup?reset_all=true")
        assert reset_resp.status_code == 200
        reset_data = reset_resp.json()
        assert reset_data["ok"] is True
        assert reset_data["reset_all"] is True
        assert db.query(MoneyStatement).filter(MoneyStatement.client_id == cid).count() == 0
        assert db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).count() == 0
        assert db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).count() == 0
        assert db.query(MoneyAlert).filter(MoneyAlert.client_id == cid).count() == 0
    finally:
        db.close()
        db_dependency.close()


def test_action_request_itemized_creation_deduplication_and_auto_resolution(client: TestClient):
    from app.models import ClientAreaRecord, MoneyTransaction
    from app.services.money_tracking_service import create_statement_from_upload

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_014_actionreq"
        create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="1000.00",
            closing_balance="881.00",
            file_bytes=b"%PDF-1.4\naction-req",
            filename="stmt_action.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {
                    "date": "2026-06-14",
                    "description": "EURO-UEBERWEISUNG PN:412 Telekom Deutschland GmbH",
                    "amount_in": "0.00",
                    "amount_out": "119.00",
                },
            ],
            replace_existing=True,
        )
        tx = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).first()
        assert tx is not None

        # Send bulk request twice for the same tx -> should deduplicate into 1 open ClientAreaRecord item
        r1 = client.post(
            "/api/money/admin/transactions/bulk-request",
            json={"client_id": cid, "transaction_ids": [tx.id], "note": "Please upload invoice"},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["count"] == 1
        assert d1["requested_items"][0]["clean_counterparty"] == "Telekom Deutschland GmbH"

        r2 = client.post(
            "/api/money/admin/transactions/bulk-request",
            json={"client_id": cid, "transaction_ids": [tx.id], "note": "Reminder: upload invoice"},
        )
        assert r2.status_code == 200

        open_recs = (
            db.query(ClientAreaRecord)
            .filter(
                ClientAreaRecord.client_folder == cid,
                ClientAreaRecord.area == "fibu",
                ClientAreaRecord.record_type == "action_request",
            )
            .all()
        )
        assert len(open_recs) == 1
        assert open_recs[0].status == "needs_information"
        assert len(open_recs[0].data["items"]) == 1

        # Marking the transaction explained triggers reconciliation -> auto-resolves the action_request
        exp_resp = client.post(
            f"/api/money/admin/transactions/{tx.id}/explain",
            json={"note": "Verified by phone"},
        )
        assert exp_resp.status_code == 200

        db.expire_all()
        updated_rec = db.get(ClientAreaRecord, open_recs[0].id)
        assert updated_rec is not None
        assert updated_rec.status == "done"
        assert updated_rec.data["items"][0]["resolved"] is True
    finally:
        db.close()
        db_dependency.close()


def test_bank_juni_receipt_bundle_not_statement_merges_two_page_invoice_and_matches(client: TestClient):
    from app.models import MoneyDocument, MoneyTransaction
    from app.services.money_tracking_service import (
        create_statement_from_upload,
        ingest_bookkeeping_upload_to_money_tracking,
        looks_like_bank_statement,
    )

    assert looks_like_bank_statement("QA24 GmbH Rechnung 42,90 EUR", "Bank Juni.pdf") is False

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_015_bankjuni"
        create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="1000.00",
            closing_balance="837.10",
            file_bytes=b"%PDF-1.4\nbankjuni-stmt",
            filename="Kontoauszug_2026_06.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {
                    "date": "2026-06-30",
                    "description": "QA24 GmbH Autoteile",
                    "amount_in": "0.00",
                    "amount_out": "42.90",
                },
                {
                    "date": "2026-06-29",
                    "description": "Dutch Supplier BV",
                    "amount_in": "0.00",
                    "amount_out": "120.00",
                },
            ],
            replace_existing=True,
        )

        ocr_rec = {
            "raw_text": "Multi-page receipt bundle",
            "pages": [
                "Scanned with CamScanner\nQA24 GmbH\nRechnungsdatum: 30.06.2026\nHRB 12345\nGesamtbetrag: 42,90 EUR",
                "Dutch Supplier BV\nKVK 98765432 BTW NL123456789B01\nSeite 1 von 2\nDatum: 29.06.2026\nPos 1: Consulting",
                "Dutch Supplier BV\nSeite 2 von 2\nTotaalbedrag incl. BTW: 120,00 EUR",
            ],
            "entities": {},
        }
        res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=b"%PDF-1.4\nbankjuni-receipts",
            filename="Bank Juni.pdf",
            ocr_record=ocr_rec,
            document_type="Receipt",
            month="2026-06",
            drive_file_id="drive-bank-juni-01",
        )
        assert res["kind"] == "documents"
        docs = db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).order_by(MoneyDocument.amount_cents.asc()).all()
        assert len(docs) == 2
        assert [d.amount_cents for d in docs] == [4290, 12000]

        # Re-running ingestion with same drive_file_id must deduplicate instead of duplicating
        res2 = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=b"%PDF-1.4\nbankjuni-receipts",
            filename="Bank Juni.pdf",
            ocr_record=ocr_rec,
            document_type="Receipt",
            month="2026-06",
            drive_file_id="drive-bank-juni-01",
        )
        assert len(res2["document_ids"]) == 2
        assert db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).count() == 2

        txs = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).all()
        assert all(t.status == "matched" for t in txs)
    finally:
        db.close()
        db_dependency.close()


def test_cleanup_reprocesses_zero_amount_multipage_receipt_and_gutschrift(client: TestClient):
    from unittest.mock import patch
    from app.models import MoneyDocument
    from app.services.paddle_ocr_service import extract_receipt_items_from_ocr_record

    # Verify Gutschrift (negative credit note) + dot-decimal + Page 1 of 2 / Page 2 of 2
    items = extract_receipt_items_from_ocr_record(
        {
            "pages": [
                "AutoParts GmbH\nGutschrift Nr. GS-2026-11\nDatum: 15.06.2026\nGesamtbetrag: 20,36 EUR",
                "Cloud Vendor Inc.\nPage 1 of 2\nDatum: 16.06.2026\nItem A",
                "Cloud Vendor Inc.\nPage 2 of 2\nTOTAL: 40.02 EUR",
            ]
        },
        "bundle.pdf",
    )
    assert len(items) == 2
    assert items[0]["amount_cents"] == -2036
    assert items[1]["amount_cents"] == 4002

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_016_reproc"
        db.add(MoneyDocument(
            id="stale-zero-doc",
            client_id=cid,
            drive_file_id="drive-reproc-01",
            filename="Scanned_Bundle.pdf",
            document_type="Receipt",
            vendor="",
            date="2026-12-01",
            amount_cents=0,
            currency="EUR",
            month="2026-12",
        ))
        db.commit()

        fake_ocr = [{
            "id": "ocr-reproc-01",
            "filename": "Scanned_Bundle.pdf",
            "client_folder": cid,
            "raw_text": "--- PAGE 1 OF 2 ---\nTelekom GmbH\nDatum: 10.06.2026\nGesamtbetrag: 59,50 EUR\n--- PAGE 2 OF 2 ---\nShell GmbH\nDatum: 11.06.2026\nGesamtbetrag: 75,00 EUR",
            "lines": [
                {"page": 1, "text": "Telekom GmbH"},
                {"page": 1, "text": "Datum: 10.06.2026"},
                {"page": 1, "text": "Gesamtbetrag: 59,50 EUR"},
                {"page": 2, "text": "Shell GmbH"},
                {"page": 2, "text": "Datum: 11.06.2026"},
                {"page": 2, "text": "Gesamtbetrag: 75,00 EUR"},
            ],
        }]
        with patch("app.services.paddle_ocr_service.get_all_ocr_records", return_value=fake_ocr):
            resp = client.post(f"/api/money/admin/client/{cid}/cleanup")
            assert resp.status_code == 200
            data = resp.json()
            assert data["reprocessed_documents"] == 2

        db.expire_all()
        docs = db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).order_by(MoneyDocument.amount_cents.asc()).all()
        assert len(docs) == 2
        assert [d.amount_cents for d in docs] == [5950, 7500]
    finally:
        db.close()
        db_dependency.close()


def test_gross_total_priority_over_netto_and_finanzamt_notice_parsing():
    from app.services.paddle_ocr_service import extract_receipt_items_from_ocr_record

    items = extract_receipt_items_from_ocr_record(
        {
            "pages": [
                # Page 1: Both Nettosumme and Gesamtbetrag -> must pick Gesamtbetrag 129,90
                "TechShop GmbH\nDatum: 14.06.2026\nNettosumme: 109,16 €\nMwSt 19%: 20,74 €\nGesamtbetrag: 129,90 €",
                # Page 2: Finanzamt notice with date, postmark stamp, Verlustvortrag, and Noch zu zahlen
                "Finanzamt Berlin\nDV 06.26 0,95 Deutsche Post\nBescheid vom 12.06.2026\nFällig 12.06*\nvortragsfähiger Gewerbeverlust: 45.000,00 EUR\nNoch zu zahlen: 350,00 EUR",
                # Page 3: Zwangsgeldfestsetzung summing multiple Zwangsgeld rows
                "Finanzamt Hamburg\nZwangsgeldfestsetzung\nDatum: 18.06.2026\nZwangsgeld USt: 250,00 EUR\nZwangsgeld GewSt: 150,00 EUR",
            ]
        },
        "mixed_receipts_and_notices.pdf",
    )
    assert len(items) == 3
    assert items[0]["amount_cents"] == 12990
    assert items[1]["amount_cents"] == 35000
    assert items[2]["amount_cents"] == 40000


def test_excludes_client_company_from_vendor_and_auto_confirms_strong_match(client: TestClient):
    from app.models import MoneyDocument, MoneyTransaction
    from app.services.money_tracking_service import create_statement_from_upload, run_reconciliation_checks
    from app.services.paddle_ocr_service import extract_receipt_items_from_ocr_record

    items = extract_receipt_items_from_ocr_record(
        {
            "pages": [
                "Empfänger: Haris Logistics GmbH\nIndustriestr. 32\n65439 Flörsheim\nQA24 Autoteile GmbH\nDatum: 10.06.2026\nGesamtbetrag: 42,90 EUR"
            ]
        },
        "invoice.pdf",
        client_company_name="Haris Logistics GmbH",
    )
    assert items[0]["vendor"] == "QA24 Autoteile GmbH"

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_017_autoconfirm"
        create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="500.00",
            closing_balance="457.10",
            file_bytes=b"%PDF-1.4\nautoconfirm",
            filename="stmt_auto.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {
                    "date": "2026-06-12",
                    "description": "QA24 Autoteile",
                    "amount_in": "0.00",
                    "amount_out": "42.90",
                }
            ],
            replace_existing=True,
        )
        db.add(MoneyDocument(
            client_id=cid,
            filename="qa24_receipt.pdf",
            document_type="Receipt",
            vendor="QA24 Autoteile GmbH",
            date="2026-06-10",
            amount_cents=4290,
            currency="EUR",
            month="2026-06",
        ))
        db.commit()
        run_reconciliation_checks(db, cid, month="2026-06")
        tx = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).first()
        assert tx is not None
        assert tx.status == "matched"
        assert tx.explained_amount_cents == 4290
    finally:
        db.close()
        db_dependency.close()


def test_required_8_scenarios_repeat_unreadable_multipage_credit_part_balance_isolation(client: TestClient):
    """Covers all 8 required scenarios in item #18:
    1. Repeat upload (no duplicate statements/receipts, keeps genuine identical payments)
    2. Skipped/blank page accounted for as unreadable
    3. Multi-page invoice merged cleanly
    4. Credit note classified as credit_note
    5. Part payment shows calculation and remaining amount
    6. Wrong balance flagged as mismatch
    7. Unreadable scan flagged as Needs review and never matched on date alone
    8. Client data separation between two clients
    """
    from app.models import MoneyDocument, MoneyStatement, MoneyTransaction
    from app.services.money_tracking_service import (
        create_statement_from_upload,
        ingest_bookkeeping_upload_to_money_tracking,
        run_reconciliation_checks,
    )
    from app.services.paddle_ocr_service import extract_receipt_items_from_ocr_record

    # 2, 3, 4, 7: Page accounting (unreadable blank page), multi-page invoice, credit note
    ocr_bundle = {
        "pages": [
            {"page": 1, "text": "Acme Supplies GmbH\nRechnung Nr. RE-100\nSeite 1 von 2\nDatum: 05.06.2026"},
            {"page": 2, "text": "Seite 2 von 2\nGesamtbetrag brutto: 250,00 EUR"},
            {"page": 3, "text": ""},  # Blank / unreadable scan
            {"page": 4, "text": "Gutschrift Nr. GS-9\nMetro Cash & Carry\nDatum: 06.06.2026\nGesamtbetrag: -35,00 EUR"},
        ]
    }
    items = extract_receipt_items_from_ocr_record(ocr_bundle, "bundle.pdf", fallback_date="2026-06-30")
    assert len(items) == 3
    assert items[0]["page_label"] == "p.1-2"
    assert items[0]["doc_class"] == "invoice"
    assert items[0]["amount_cents"] == 25000
    assert items[1]["page"] == 3
    assert items[1]["doc_class"] == "unreadable"
    assert items[1]["needs_review"] is True
    assert items[2]["doc_class"] == "credit_note"
    assert items[2]["amount_cents"] == -3500

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid_a = "05_018_client_a"
        cid_b = "05_018_client_b"

        # 1. Repeat upload with two genuine identical payments (50.00 EUR each)
        stmt_payload = dict(
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="500.00",
            closing_balance="150.00",
            file_bytes=b"%PDF-1.4\nrepeat-stmt",
            filename="stmt_june.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {"date": "2026-06-05", "description": "Coffee Shop Card", "amount_in": "0.00", "amount_out": "50.00"},
                {"date": "2026-06-05", "description": "Coffee Shop Card", "amount_in": "0.00", "amount_out": "50.00"},
                {"date": "2026-06-06", "description": "Acme Supplies RE-100", "amount_in": "0.00", "amount_out": "250.00"},
            ],
            replace_existing=True,
        )
        create_statement_from_upload(db, client_id=cid_a, **stmt_payload)
        create_statement_from_upload(db, client_id=cid_a, **stmt_payload)
        assert db.query(MoneyStatement).filter(MoneyStatement.client_id == cid_a).count() == 1
        assert db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid_a).count() == 3

        # Re-ingest receipt bundle twice for cid_a -> no duplicate MoneyDocument rows
        ingest_bookkeeping_upload_to_money_tracking(
            db, client_id=cid_a, file_bytes=b"bundle", filename="bundle.pdf",
            ocr_record=ocr_bundle, document_type="receipt", drive_file_id="drive-bundle-1",
        )
        ingest_bookkeeping_upload_to_money_tracking(
            db, client_id=cid_a, file_bytes=b"bundle", filename="bundle.pdf",
            ocr_record=ocr_bundle, document_type="receipt", drive_file_id="drive-bundle-1",
        )
        docs_a = db.query(MoneyDocument).filter(MoneyDocument.client_id == cid_a).all()
        assert len(docs_a) == 3

        # 5. Part payment: link a 100 EUR receipt against a 250 EUR tx
        part_tx = db.query(MoneyTransaction).filter(
            MoneyTransaction.client_id == cid_a,
            MoneyTransaction.amount_out_cents == 25000,
        ).first()
        part_doc = MoneyDocument(
            id="doc-part-100",
            client_id=cid_a,
            filename="partial_100.pdf",
            document_type="invoice",
            vendor="Acme Supplies GmbH",
            date="2026-06-06",
            amount_cents=10000,
            currency="EUR",
            month="2026-06",
        )
        db.add(part_doc)
        db.commit()
        res_link = client.post(
            f"/api/money/admin/transactions/{part_tx.id}/match",
            json={"document_id": part_doc.id, "matched_amount": "100.00"},
        )
        assert res_link.status_code == 200
        detail_a = client.get(f"/api/money/admin/client/{cid_a}").json()
        linked_row = next(t for t in detail_a["transactions"] if t["id"] == part_tx.id)
        assert linked_row["status"] == "partial"
        assert "Part paid" in linked_row["result_label"]
        assert "remaining 150.00" in linked_row["result_label"]

        # 7. Unreadable scan has Needs review status & never matches
        unreadable_row = next(d for d in detail_a["documents"] if d["document_type"] == "unreadable")
        assert unreadable_row["receipt_status"] == "Needs review"
        assert unreadable_row["is_linked"] is False

        # 6 & 8. Client B with wrong balance stays isolated from Client A
        bad_stmt = create_statement_from_upload(
            db,
            client_id=cid_b,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="1000.00",
            closing_balance="999.00",  # Wrong balance (should be 900.00)
            file_bytes=b"%PDF-1.4\nbad-bal",
            filename="bad_stmt.pdf",
            bank_name="Sparkasse",
            iban="DE89370400440532013000",
            manual_transactions=[
                {"date": "2026-06-10", "description": "Office Rent", "amount_in": "0.00", "amount_out": "100.00"}
            ],
            replace_existing=True,
        )
        assert bad_stmt["balance_status"] == "mismatch"
        run_reconciliation_checks(db, cid_b)
        detail_b = client.get(f"/api/money/admin/client/{cid_b}").json()
        assert len(detail_b["statements"]) == 1
        assert len(detail_b["documents"]) == 0
        assert any(a["type"] == "balance_mismatch" and not a["resolved"] for a in detail_b["alerts"])
        assert all(s["filename"] != "bad_stmt.pdf" for s in detail_a["statements"])
    finally:
        db.close()
        db_dependency.close()


def test_delete_entire_uploaded_statement_and_receipt_cascade(client: TestClient):
    from app.models import ClientAreaRecord, MoneyDocument, MoneyStatement, MoneyTransaction
    from app.services.money_tracking_service import create_statement_from_upload, ingest_bookkeeping_upload_to_money_tracking

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_019_cascade_del"
        stmt = create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="100.00",
            closing_balance="80.00",
            file_bytes=b"%PDF-1.4\ncascade-stmt",
            filename="062026_Kontoauszug.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            drive_file_id="drive-stmt-del-1",
            manual_transactions=[
                {"date": "2026-06-10", "description": "Coffee", "amount_in": "0.00", "amount_out": "20.00"}
            ],
            replace_existing=True,
        )
        db.add(ClientAreaRecord(
            client_folder=cid,
            area="fibu",
            record_type="bookkeeping_submission",
            status="uploaded",
            data={"file_id": "drive-stmt-del-1", "file_name": "062026_Kontoauszug.pdf"},
        ))
        ocr_bundle = {
            "pages": [
                {"page": 1, "text": "Shop A\nDatum: 10.06.2026\nGesamtbetrag: 20,00 EUR"},
                {"page": 2, "text": "Shop B\nDatum: 11.06.2026\nGesamtbetrag: 15,00 EUR"},
            ]
        }
        ingest_bookkeeping_upload_to_money_tracking(
            db, client_id=cid, file_bytes=b"bundle", filename="Bank Juni.pdf",
            ocr_record=ocr_bundle, document_type="receipt", drive_file_id="drive-doc-del-1",
        )
        db.add(ClientAreaRecord(
            client_folder=cid,
            area="fibu",
            record_type="bookkeeping_submission",
            status="uploaded",
            data={"file_id": "drive-doc-del-1", "file_name": "Bank Juni.pdf"},
        ))
        db.commit()

        docs = db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).all()
        assert len(docs) == 2

        # Delete entire multi-page receipt file
        r_doc = client.delete(f"/api/money/admin/documents/{docs[0].id}?entire_file=true", headers={"x-user-role": "admin"})
        assert r_doc.status_code == 200
        assert r_doc.json()["deleted_count"] == 2
        assert db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).count() == 0

        # Delete uploaded statement file
        r_stmt = client.delete(f"/api/money/admin/statements/{stmt['id']}", headers={"x-user-role": "admin"})
        assert r_stmt.status_code == 200
        assert db.query(MoneyStatement).filter(MoneyStatement.client_id == cid).count() == 0
        assert db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).count() == 0
        assert db.query(ClientAreaRecord).filter(ClientAreaRecord.client_folder == cid, ClientAreaRecord.area == "fibu").count() == 0
    finally:
        db.close()
        db_dependency.close()


def test_strict_statement_classification_mutual_exclusivity_and_iban_mismatch_guard(client: TestClient):
    from app.models import MoneyAccount, MoneyDocument, MoneyStatement
    from app.services.money_tracking_service import (
        ingest_bookkeeping_upload_to_money_tracking,
        looks_like_bank_statement,
    )

    # Receipt bundle named "04_Bankbelege I.pdf" with invoice markers must NOT classify as bank statement
    invoice_text = "REWE Markt GmbH\nRechnung Nr: 9912\nNettobetrag: 84,03 EUR\nMwSt 19%: 15,97 EUR\nGesamtbetrag: 100,00 EUR"
    assert looks_like_bank_statement(invoice_text, "04_Bankbelege I.pdf") is False

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_020_iban_guard"
        # Mutual exclusivity: upload as statement first, then re-ingest same drive_file_id as receipt
        ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=b"%PDF-1.4\n",
            filename="04_Bankbelege I.pdf",
            ocr_record={"raw_text": invoice_text, "pages": [{"page": 1, "text": invoice_text}]},
            document_type="Receipt",
            month="2026-06",
            drive_file_id="drive-excl-1",
        )
        assert db.query(MoneyDocument).filter(MoneyDocument.client_id == cid, MoneyDocument.drive_file_id == "drive-excl-1").count() == 1
        assert db.query(MoneyStatement).filter(MoneyStatement.client_id == cid, MoneyStatement.drive_file_id == "drive-excl-1").count() == 0

        # IBAN mismatch guard: statement header IBAN != expected_iban -> returns iban_mismatch, creates NO statement or account
        stmt_text = (
            "Sparkasse Musterstadt\n"
            "Kontoauszug Nr. 6/2026\n"
            "IBAN: DE89 3704 0044 0532 0130 00\n"
            "alter Kontostand vom 29.05.2026 | 100,00 H\n"
            "neuer Kontostand vom 30.06.2026 | 100,00 H\n"
        )
        # Rule 4: New valid IBAN auto-creates a separate account marked needs_admin_check ("New, please check")
        new_acc_res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=stmt_text.encode("utf-8"),
            filename="other_stmt.pdf",
            ocr_record={"raw_text": stmt_text},
            document_type="Bank statement",
            document_group="bank_statement",
            month="2026-06",
            drive_file_id="drive-new-acct-1",
            expected_iban="DE69501900006000434602",
        )
        assert new_acc_res["status"] == "new_account_created"
        assert new_acc_res["iban"] == "DE89370400440532013000"
        new_acct = db.query(MoneyAccount).filter(MoneyAccount.client_id == cid, MoneyAccount.iban == "DE89370400440532013000").first()
        assert new_acct is not None
        assert new_acct.needs_admin_check is True

        # Admin approve endpoint clears needs_admin_check
        app_resp = client.post(f"/api/money/admin/accounts/{new_acct.id}/approve")
        assert app_resp.status_code == 200
        db.expire_all()
        assert db.get(MoneyAccount, new_acct.id).needs_admin_check is False

        # Rule 3: Same IBAN again with identical bytes skips duplicate statement
        dup_res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=stmt_text.encode("utf-8"),
            filename="other_stmt_copy.pdf",
            ocr_record={"raw_text": stmt_text},
            document_type="Bank statement",
            document_group="bank_statement",
            month="2026-06",
            drive_file_id="drive-new-acct-2",
        )
        assert dup_res["status"] == "duplicate_skipped"
        assert db.query(MoneyStatement).filter(MoneyStatement.client_id == cid).count() == 1

        # Rule 5: Unreadable/missing IBAN never guesses another account
        unreadable_res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=b"Kontoauszug ohne IBAN\nalter Kontostand vom 29.05.2026 | 10,00 H",
            filename="no_iban_stmt.pdf",
            ocr_record={"raw_text": "Kontoauszug ohne IBAN\nalter Kontostand vom 29.05.2026 | 10,00 H"},
            document_type="Bank statement",
            document_group="bank_statement",
            month="2026-06",
            drive_file_id="drive-no-iban-1",
        )
        assert unreadable_res["status"] == "iban_unreadable"

        # Rule 6: IBAN already owned by another client flags cross_client_iban without exposing other client's details
        other_cid = "05_022_other_owner"
        cross_res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=other_cid,
            file_bytes=stmt_text.encode("utf-8"),
            filename="cross_stmt.pdf",
            ocr_record={"raw_text": stmt_text},
            document_type="Bank statement",
            document_group="bank_statement",
            month="2026-06",
            drive_file_id="drive-cross-1",
        )
        assert cross_res["status"] == "cross_client_iban"
        assert cid not in cross_res["message"]

        # Rule 8: Cash has no IBAN and stays in Cash Book
        cash_res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=b"Kassenbuch Juni 2026\n10.06.2026 Barverkauf 50,00 H",
            filename="Kassenbuch_2026_06.pdf",
            ocr_record={"raw_text": "Kassenbuch Juni 2026\n10.06.2026 Barverkauf 50,00 H"},
            document_type="Cash statement",
            document_group="cash_statement",
            month="2026-06",
            drive_file_id="drive-cash-1",
        )
        assert cash_res["kind"] == "statement"
        assert cash_res["iban"] == ""
    finally:
        db.close()
        db_dependency.close()


def test_counterparty_and_pdf_text_cleanup_preserve_readable_export_values():
    from app.routers.money_tracking import _sanitize_export_text
    from app.services.money_tracking_service import _extract_counterparty

    assert _extract_counterparty(
        "EURO-UEBERWEISUNG PN:801 Ryan Ghomi SecureGo plus IBAN: DE75500700240135612000 BIC: DEUTDE"
    ) == "Ryan Ghomi"
    assert _extract_counterparty("UEBERWEISUNG PN:801 QA24 GmbH Übertrag Kasse") == "QA24 GmbH"
    assert _sanitize_export_text("Müller GmbH ───── Bürobedarf") == "Müller GmbH Bürobedarf"


def test_reconciliation_pdf_report_filters_provisional_versions_and_totals(client: TestClient):
    from app.models import ClientAreaRecord, MoneyDocument
    from app.services.money_tracking_service import create_statement_from_upload

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_021_pdf_report"
        create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="1000.00",
            closing_balance="850.00",
            file_bytes=b"%PDF-1.4\npdf-rep-june",
            filename="stmt_2026_06.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {
                    "date": "2026-06-10",
                    "description": "Müller GmbH ───── Bürobedarf",
                    "counterparty": "Müller GmbH",
                    "amount_in": "0.00",
                    "amount_out": "150.00",
                }
            ],
            replace_existing=True,
        )
        create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-05",
            currency="EUR",
            opening_balance="500.00",
            closing_balance="400.00",
            file_bytes=b"%PDF-1.4\npdf-rep-may",
            filename="stmt_2026_05.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {
                    "date": "2026-05-12",
                    "description": "May Only Expense",
                    "counterparty": "May Vendor",
                    "amount_in": "0.00",
                    "amount_out": "100.00",
                }
            ],
            replace_existing=True,
        )
        # Add a processing file record so report is Provisional
        proc_rec = ClientAreaRecord(
            client_folder=cid,
            area="fibu",
            record_type="bookkeeping_submission",
            status="checking",
            data={"file_id": "drive-proc-1", "file_name": "pending_scan.pdf"},
        )
        db.add(proc_rec)
        db.commit()

        screen_june = client.get(f"/api/money/admin/client/{cid}?month=2026-06&iban=DE69501900006000434602&type=bank").json()
        assert screen_june["is_provisional"] is True
        assert screen_june["summary"]["total_out"] == "150.00"

        pdf_1 = client.get(
            f"/api/money/admin/client/{cid}/export.pdf?month=2026-06&iban=DE69501900006000434602&type=bank&tz=Europe/Berlin"
        )
        assert pdf_1.status_code == 200
        assert pdf_1.headers["x-money-provisional"] == "1"
        v1 = pdf_1.headers["x-money-data-version"]
        assert v1 == screen_june["data_version"]
        body_1 = pdf_1.content
        assert b"PROVISIONAL" in body_1
        assert b"DE69501900006000434602" in body_1
        assert b"150.00" in body_1
        assert "Müller GmbH".encode("cp1252") in body_1
        assert "Bürobedarf".encode("cp1252") in body_1
        assert b"May Vendor" not in body_1  # Month filter respected
        assert b"????" not in body_1
        assert b"---" not in body_1
        assert b"Actions Needed" in body_1

        # Complete processing + add a new receipt -> version must change and appear in next PDF
        proc_rec.status = "done"
        db.add(MoneyDocument(
            client_id=cid,
            filename="new_upload_june.pdf",
            document_type="invoice",
            vendor="Müller GmbH",
            date="2026-06-10",
            amount_cents=15000,
            currency="EUR",
            month="2026-06",
        ))
        db.commit()

        pdf_2 = client.get(f"/api/money/admin/client/{cid}/export.pdf?month=2026-06")
        assert pdf_2.status_code == 200
        assert pdf_2.headers["x-money-provisional"] == "0"
        v2 = pdf_2.headers["x-money-data-version"]
        assert v2 != v1
        assert b"new_upload_june.pdf" in pdf_2.content
    finally:
        db.close()
        db_dependency.close()


def test_difficult_german_cash_book_pdf_ingestion_and_matching(client: TestClient):
    from app.models import MoneyDocument, MoneyStatement, MoneyTransaction
    from app.services.money_tracking_service import ingest_bookkeeping_upload_to_money_tracking

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_022_cash_pdf"
        cash_pdf_text = (
            "Kassenbuch Monat 06/2026\n"
            "Anfangsbestand vom 01.06.2026: 500,00 E\n"
            "02.06.2026 K-001 Barverkauf Tagesumsatz 1.250,00 E\n"
            "05.06.2026 K-002 Metro Cash & Carry Einkauf 185,40 A\n"
            "10.06.2026 K-003 Hanas Bazaar BAR 49,71 A\n"
            "15.06.2026 K-004 Trinkgeld / Einlage 100,00 H\n"
            "Endbestand vom 30.06.2026: 1.614,89 E\n"
        )
        # Upload as cash_book_page (even when filename does not say 'kassenbuch')
        res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=cash_pdf_text.encode("utf-8"),
            filename="June_Register_Scan.pdf",
            ocr_record={"raw_text": cash_pdf_text},
            document_type="cash_book_page",
            document_group="cash_book_page",
            month="2026-06",
            drive_file_id="drive-cash-pdf-1",
        )
        assert res["kind"] == "statement"
        assert res["iban"] == ""
        stmt = db.query(MoneyStatement).filter(MoneyStatement.client_id == cid).first()
        assert stmt is not None
        assert stmt.type == "cash"
        assert stmt.iban == ""
        assert stmt.opening_balance_cents == 50000
        assert stmt.closing_balance_cents == 161489
        assert stmt.total_in_cents == 135000
        assert stmt.total_out_cents == 23511
        assert stmt.balance_diff_cents == 0
        assert stmt.balance_status == "verified"

        txs = db.query(MoneyTransaction).filter(MoneyTransaction.client_id == cid).all()
        assert len(txs) == 4

        # Upload a matching cash_receipt -> must route to MoneyDocument and auto-match Hanas Bazaar 49,71
        rec_res = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=b"Hanas Bazaar 49,71 BAR",
            filename="hanas_bar.pdf",
            ocr_record={
                "pages": [
                    "Hanas Bazaar\nDatum: 10.06.2026\nZahlart: BAR\nGesamtbetrag: 49,71 EUR"
                ]
            },
            document_type="cash_receipt",
            document_group="cash_receipt",
            month="2026-06",
            drive_file_id="drive-cash-rec-1",
        )
        assert rec_res["kind"] == "documents"
        assert db.query(MoneyDocument).filter(MoneyDocument.client_id == cid).count() == 1
        hanas_tx = next(t for t in txs if "Hanas" in t.description)
        db.refresh(hanas_tx)
        assert hanas_tx.status == "matched"
        assert hanas_tx.explained_amount_cents == 4971
    finally:
        db.close()
        db_dependency.close()


def test_cash_tracking_only_preserves_bank_totals_and_covers_all_rules(client: TestClient):
    from app.models import MoneyAuditLog, MoneyDocument, MoneyMatch, MoneyStatement, MoneyTransaction
    from app.services.money_tracking_service import create_statement_from_upload, ingest_bookkeeping_upload_to_money_tracking

    db_dependency = next(app.dependency_overrides[get_db]())
    db = db_dependency
    try:
        cid = "05_023_cash_only_suite"
        # 1. Seed a Bank statement + bank-matched receipt and record baseline
        create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="bank",
            month="2026-06",
            currency="EUR",
            opening_balance="5000.00",
            closing_balance="4881.00",
            file_bytes=b"%PDF-1.4\nbank-baseline",
            filename="bank_june.pdf",
            bank_name="Volksbank",
            iban="DE69501900006000434602",
            manual_transactions=[
                {"date": "2026-06-10", "description": "Telekom Invoice", "amount_in": "0.00", "amount_out": "119.00"},
            ],
            replace_existing=True,
        )
        bank_doc = MoneyDocument(
            id="doc-bank-locked",
            client_id=cid,
            filename="telekom_bank.pdf",
            document_type="invoice",
            vendor="Telekom",
            date="2026-06-10",
            amount_cents=11900,
            currency="EUR",
            month="2026-06",
        )
        db.add(bank_doc)
        db.commit()

        from app.services.money_tracking_service import run_reconciliation_checks
        run_reconciliation_checks(db, cid)
        db.commit()

        bank_before = client.get(f"/api/money/admin/client/{cid}?type=bank").json()
        bank_snapshot = (
            bank_before["bank"],
            bank_before["summary"],
            len(bank_before["alerts"]),
            len(bank_before["transactions"]),
        )

        # 2. Wrapped Anfangsbestand / Endbestand on next line + separator stripping + identical cash payments kept
        wrapped_cash = (
            "Kassenbuch Monat 06/2026\n"
            "Anfangsbestand am 01.06.2026\n"
            "200,00\n"
            "02.06.2026 Barverkauf --- === 100,00 E\n"
            "05.06.2026 Coffee Shop 10,00 A\n"
            "05.06.2026 Coffee Shop 10,00 A\n"
            "Endbestand am 30.06.2026\n"
            "280,00\n"
        )
        res_wrap = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=wrapped_cash.encode("utf-8"),
            filename="wrapped_cash.pdf",
            ocr_record={"raw_text": wrapped_cash},
            document_type="cash_book_page",
            document_group="cash_book_page",
            month="2026-06",
            drive_file_id="drive-cash-wrap-1",
        )
        assert res_wrap["kind"] == "statement"
        wrap_stmt = db.get(MoneyStatement, res_wrap["statement_id"])
        assert wrap_stmt is not None
        assert wrap_stmt.opening_balance_cents == 20000
        assert wrap_stmt.closing_balance_cents == 28000
        assert wrap_stmt.balance_status == "verified"
        assert wrap_stmt.cash_method == "Paper OCR"
        wrap_txs = db.query(MoneyTransaction).filter(MoneyTransaction.statement_id == wrap_stmt.id).all()
        assert len(wrap_txs) == 3  # Both identical 10,00 Coffee Shop rows preserved
        assert all("---" not in t.description and "===" not in t.description for t in wrap_txs)

        # Duplicate upload of exact same cash statement is replaced/deduplicated (no 2 statements)
        ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=wrapped_cash.encode("utf-8"),
            filename="wrapped_cash.pdf",
            ocr_record={"raw_text": wrapped_cash},
            document_type="cash_book_page",
            document_group="cash_book_page",
            month="2026-06",
            drive_file_id="drive-cash-wrap-2",
        )
        assert db.query(MoneyStatement).filter(MoneyStatement.client_id == cid, MoneyStatement.type == "cash").count() == 1

        # 3. Missing opening balance -> "Not verified", never 0.00 verified
        no_open_txt = "Kassenbuch Monat 07/2026\n05.07.2026 K-001 Snack 15,00 A\nEndbestand 100,00"
        res_no_open = ingest_bookkeeping_upload_to_money_tracking(
            db,
            client_id=cid,
            file_bytes=no_open_txt.encode("utf-8"),
            filename="no_open_cash.pdf",
            ocr_record={"raw_text": no_open_txt},
            document_type="z_report",
            document_group="z_report",
            month="2026-07",
            drive_file_id="drive-cash-noopen-1",
        )
        no_open_stmt = db.get(MoneyStatement, res_no_open["statement_id"])
        assert no_open_stmt is not None
        assert no_open_stmt.balance_status == "not_verified"
        assert no_open_stmt.status == "Not verified"
        assert no_open_stmt.cash_method == "Z Report"

        # 4. Second separate cash box ("Till 2") with negative closing balance & future date
        create_statement_from_upload(
            db,
            client_id=cid,
            stmt_type="cash",
            month="2026-06",
            currency="EUR",
            opening_balance="50.00",
            closing_balance="-20.00",
            file_bytes=b"till2-neg",
            filename="till2.pdf",
            cash_method="App",
            custodian="Till 2",
            manual_transactions=[
                {"date": "2099-01-01", "description": "Future Cash Spend", "amount_in": "0.00", "amount_out": "70.00"},
            ],
            replace_existing=True,
        )
        db.commit()

        # 5. Unlinked cash income shows "No receipt linked" & bank-matched receipt cannot be reused on cash
        cash_only_detail = client.get(f"/api/money/admin/client/{cid}?type=cash").json()
        income_tx = next(t for t in cash_only_detail["transactions"] if float(t["amount_in"]) > 0)
        assert income_tx["result_label"] == "No receipt linked"
        assert any(a["type"] == "negative_cash_balance" for a in cash_only_detail["alerts"])
        assert any(a["type"] == "future_cash_date" for a in cash_only_detail["alerts"])

        cash_expense_tx = next(t for t in cash_only_detail["transactions"] if float(t["amount_out"]) > 0)
        reuse_resp = client.post(
            f"/api/money/admin/transactions/{cash_expense_tx['id']}/match",
            json={"document_id": "doc-bank-locked"},
        )
        assert reuse_resp.status_code == 409

        # 6. Admin-only cash repair preview & backup-first apply
        prev_resp = client.get(f"/api/money/admin/client/{cid}/cash-repair-preview").json()
        assert prev_resp["cash_statements_scanned"] == 3
        apply_resp = client.post(f"/api/money/admin/client/{cid}/cash-repair-apply?confirm=true").json()
        assert apply_resp["ok"] is True
        assert apply_resp["backup_logged"] is True
        assert db.query(MoneyAuditLog).filter(MoneyAuditLog.client_id == cid, MoneyAuditLog.action == "cash_repair_backup").count() == 1

        # 7. Filtered missing_receipts alert matches screen count & Bank totals/alerts are 100% identical
        all_detail = client.get(f"/api/money/admin/client/{cid}").json()
        mr_alert = next((a for a in all_detail["alerts"] if a["type"] == "missing_receipts"), None)
        open_out = [t for t in all_detail["transactions"] if float(t["amount_out"]) > 0 and t["status"] in ("unmatched", "partial")]
        assert mr_alert is not None
        assert f"{len(open_out)} transaction(s) missing receipts" in mr_alert["message"]

        bank_after = client.get(f"/api/money/admin/client/{cid}?type=bank").json()
        assert (
            bank_after["bank"],
            bank_after["summary"],
            len(bank_after["alerts"]),
            len(bank_after["transactions"]),
        ) == bank_snapshot
    finally:
        db.close()
        db_dependency.close()
