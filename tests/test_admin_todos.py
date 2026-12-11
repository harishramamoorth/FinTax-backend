import uuid
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models import ClientAccount
from app.routers.pipeline import require_staff
from main import app


class AdminTodoRouteTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.db = self.Session()
        self.client_folder = f"todo-{uuid.uuid4().hex[:8]}"
        self.db.add(ClientAccount(
            id=uuid.uuid4(),
            username=f"todo-{uuid.uuid4().hex[:8]}",
            password_hash="hash",
            company_name="Real Client GmbH",
            client_folder=self.client_folder,
            is_active=True,
        ))
        self.db.add(ClientAccount(
            id=uuid.uuid4(),
            username=f"inactive-{uuid.uuid4().hex[:8]}",
            password_hash="hash",
            company_name="Inactive Client GmbH",
            client_folder=f"inactive-{uuid.uuid4().hex[:8]}",
            is_active=False,
        ))
        self.db.commit()

        def override_db():
            yield self.db

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[require_staff] = lambda: {"role": "admin"}
        self.http = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(require_staff, None)
        self.db.close()
        self.engine.dispose()

    def test_todo_configuration_and_status_are_persisted_for_active_clients(self):
        response = self.http.get("/api/admin/todos")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]["company_name"], "Real Client GmbH")
        self.assertIsNone(response.json()[0]["configuration"])
        self.assertEqual(response.json()[0]["statuses"], {})

        configuration = {
            "lohn": True,
            "fibu_enabled": True,
            "lfa": "q",
            "fibu": "m",
            "annual_enabled": True,
            "rf": "kg",
            "start": "2026-01",
        }
        saved = self.http.put(
            f"/api/admin/todos/{self.client_folder}/configuration",
            json=configuration,
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["configuration"], configuration)

        status_response = self.http.put(
            f"/api/admin/todos/{self.client_folder}/status",
            json={"period": "2026-01", "task_id": "f1", "value": "e"},
        )
        self.assertEqual(status_response.status_code, 200)

        refreshed = self.http.get("/api/admin/todos").json()[0]
        self.assertEqual(refreshed["configuration"], configuration)
        self.assertEqual(refreshed["statuses"], {"2026-01": {"f1": "e"}})

    def test_rejects_invalid_todo_period_and_unknown_client(self):
        invalid_period = self.http.put(
            f"/api/admin/todos/{self.client_folder}/status",
            json={"period": "not-a-period", "task_id": "f1", "value": "e"},
        )
        self.assertEqual(invalid_period.status_code, 422)

        invalid_month = self.http.put(
            f"/api/admin/todos/{self.client_folder}/status",
            json={"period": "2026-13", "task_id": "f1", "value": "e"},
        )
        self.assertEqual(invalid_month.status_code, 422)

        invalid_task = self.http.put(
            f"/api/admin/todos/{self.client_folder}/status",
            json={"period": "2026-01", "task_id": "fake-task", "value": "e"},
        )
        self.assertEqual(invalid_task.status_code, 422)

        missing_client = self.http.put(
            "/api/admin/todos/missing-client/configuration",
            json={
                "lohn": False,
                "fibu_enabled": False,
                "lfa": "m",
                "fibu": "m",
                "annual_enabled": False,
                "rf": "eu",
                "start": "2026-01",
            },
        )
        self.assertEqual(missing_client.status_code, 404)

    def test_cannot_save_status_for_a_service_not_enabled_for_client(self):
        response = self.http.put(
            f"/api/admin/todos/{self.client_folder}/status",
            json={"period": "2026-01", "task_id": "f1", "value": "e"},
        )
        self.assertEqual(response.status_code, 409)

    def test_todo_routes_require_staff_authentication(self):
        app.dependency_overrides.pop(require_staff, None)
        response = self.http.get("/api/admin/todos")
        self.assertEqual(response.status_code, 401)
