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
from app.models import ClientAreaRecord, MoneyAlert, MoneyDocument, MoneyMatch, MoneyStatement, MoneyTransaction, StaffAccount  # noqa: E402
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
    assert uploaded_statement["drive_sync_status"] == "synced"

    clients = client.get("/api/money/admin/clients").json()["clients"]
    client_summary = next(row for row in clients if row["client_id"] == "client_a")
    assert client_summary["statements_count"] == 1

    detail = client.get("/api/money/admin/client/client_a").json()
    admin_statement = next(row for row in detail["statements"] if row["id"] == uploaded_statement["id"])
    assert admin_statement["filename"] == "statement.csv"
    assert admin_statement["file_url"] == uploaded_statement["file_url"]
    assert admin_statement["drive_sync_status"] == "synced"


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
                filename="client-receipt.pdf",
                document_type="receipt",
                amount_cents=1_000,
                currency="EUR",
                month="2026-08",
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
