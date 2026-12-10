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
from app.models import StaffAccount  # noqa: E402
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
    with TestClient(app) as tc:
        tc.headers.update({"Authorization": f"Bearer {staff_token}"})
        yield tc
    app.dependency_overrides.clear()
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

    # Uploading same file again triggers 409 duplicate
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
