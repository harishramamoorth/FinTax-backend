import uuid
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import require_current_client
from app.config import settings
from app.database import Base, get_db
from app.models import CalendarAppointment, ClientAccount
from app.routers.pipeline import require_staff
from main import app


class CalendarRouteTests(unittest.TestCase):
    def setUp(self):
        self.secret_patch = patch.object(
            settings, "jwt_secret", SecretStr("calendar-test-secret-with-at-least-48-characters")
        )
        self.secret_patch.start()
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.db = self.Session()
        self.client_folder = f"calendar-{uuid.uuid4().hex[:8]}"
        self.client_account = ClientAccount(
            id=uuid.uuid4(),
            username=f"calendar-{uuid.uuid4().hex[:8]}",
            password_hash="hash",
            company_name="Calendar Client GmbH",
            client_folder=self.client_folder,
            is_active=True,
        )
        self.other_client = ClientAccount(
            id=uuid.uuid4(),
            username=f"calendar-{uuid.uuid4().hex[:8]}",
            password_hash="hash",
            company_name="Other Client GmbH",
            client_folder=f"calendar-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        self.db.add_all([self.client_account, self.other_client])
        self.db.commit()

        def override_db():
            yield self.db

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[require_staff] = lambda: {"role": "admin"}
        app.dependency_overrides[require_current_client] = lambda: self.client_account
        self.http = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(require_staff, None)
        app.dependency_overrides.pop(require_current_client, None)
        self.db.close()
        self.engine.dispose()
        self.secret_patch.stop()

    def test_client_request_is_shared_with_staff_and_can_be_confirmed(self):
        availability = self.http.get("/api/calendar/client/availability").json()
        self.assertEqual(availability["slot_minutes"], 30)
        self.assertTrue(availability["slots"])
        start = datetime.fromisoformat(availability["slots"][0].replace("Z", "+00:00"))
        end = start + timedelta(minutes=30)

        created = self.http.post(
            "/api/calendar/client/appointments",
            json={
                "title": "Tax consultation",
                "start_utc": start.isoformat(),
                "end_utc": end.isoformat(),
                "meeting_type": "video",
                "note": "Question about the tax assessment",
            },
        )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["status"], "requested")
        self.assertEqual(created.json()["clientName"], "Calendar Client GmbH")

        staff_rows = self.http.get("/api/calendar/appointments").json()
        self.assertEqual(len(staff_rows), 1)
        self.assertEqual(staff_rows[0]["id"], created.json()["id"])

        confirmed = self.http.patch(
            f"/api/calendar/appointments/{created.json()['id']}/status",
            json={"action": "confirm"},
        )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.assertEqual(len(self.http.get("/api/calendar/client/appointments").json()), 1)

    def test_client_cannot_access_another_clients_appointment(self):
        appointment = CalendarAppointment(
            client_folder=self.other_client.client_folder,
            title="Private client appointment",
            start_utc=datetime.now().astimezone() + timedelta(days=2),
            end_utc=datetime.now().astimezone() + timedelta(days=2, minutes=30),
            meeting_type="office",
            people=["FinTax appointment team"],
            location="FinTax office",
            note="",
            status="confirmed",
            source="client",
        )
        self.db.add(appointment)
        self.db.commit()

        response = self.http.patch(
            f"/api/calendar/client/appointments/{appointment.id}",
            json={"action": "cancel"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.http.get("/api/calendar/client/appointments").json(), [])

    def test_staff_event_removes_booking_slot_and_rejects_stale_client_request(self):
        slots = self.http.get("/api/calendar/client/availability").json()["slots"]
        start = datetime.fromisoformat(slots[0].replace("Z", "+00:00"))
        end = start + timedelta(minutes=30)
        staff_event = self.http.post(
            "/api/calendar/appointments",
            json={
                "title": "Staff meeting",
                "start_utc": start.isoformat(),
                "end_utc": end.isoformat(),
                "meeting_type": "internal",
                "people": ["Staff Member"],
                "location": "Hanau",
                "note": "",
                "client_folder": None,
                "client_label": None,
                "prospect": False,
            },
        )
        self.assertEqual(staff_event.status_code, 201)
        refreshed_slots = self.http.get("/api/calendar/client/availability").json()["slots"]
        self.assertNotIn(slots[0], refreshed_slots)

        stale_request = self.http.post(
            "/api/calendar/client/appointments",
            json={
                "title": "Tax consultation",
                "start_utc": start.isoformat(),
                "end_utc": end.isoformat(),
                "meeting_type": "video",
                "note": "",
            },
        )
        self.assertEqual(stale_request.status_code, 409)

    def test_client_reschedule_stays_pending_until_staff_confirms(self):
        availability = self.http.get("/api/calendar/client/availability").json()["slots"]
        start = datetime.fromisoformat(availability[0].replace("Z", "+00:00"))
        end = start + timedelta(minutes=30)
        created = self.http.post(
            "/api/calendar/client/appointments",
            json={
                "title": "Bookkeeping review",
                "start_utc": start.isoformat(),
                "end_utc": end.isoformat(),
                "meeting_type": "office",
                "note": "",
            },
        ).json()

        confirmed_initial = self.http.patch(
            f"/api/calendar/appointments/{created['id']}/status",
            json={"action": "confirm"},
        )
        self.assertEqual(confirmed_initial.status_code, 200)

        updated_slots = self.http.get("/api/calendar/client/availability").json()["slots"]
        proposed_start = next(
            slot for slot in updated_slots
            if datetime.fromisoformat(slot.replace("Z", "+00:00")) != start
        )
        reschedule = self.http.patch(
            f"/api/calendar/client/appointments/{created['id']}",
            json={"action": "reschedule", "start_utc": proposed_start},
        )
        self.assertEqual(reschedule.status_code, 200)
        self.assertEqual(reschedule.json()["status"], "reschedule_requested")
        self.assertEqual(reschedule.json()["startUtc"], created["startUtc"])
        self.assertEqual(reschedule.json()["proposedStartUtc"], proposed_start)

        confirmed = self.http.patch(
            f"/api/calendar/appointments/{created['id']}/status",
            json={"action": "confirm"},
        )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")
        self.assertEqual(confirmed.json()["startUtc"], proposed_start)
        self.assertIsNone(confirmed.json()["proposedStartUtc"])

    def test_staff_creates_shared_event_and_conflicts_are_rejected(self):
        start = (datetime.now().astimezone() + timedelta(days=3)).replace(second=0, microsecond=0)
        end = start + timedelta(minutes=45)
        payload = {
            "title": "Planning meeting",
            "start_utc": start.isoformat(),
            "end_utc": end.isoformat(),
            "meeting_type": "internal",
            "people": ["Staff Member"],
            "location": "Hanau",
            "note": "",
            "client_folder": None,
            "client_label": None,
            "prospect": False,
        }
        first = self.http.post("/api/calendar/appointments", json=payload)
        self.assertEqual(first.status_code, 201)
        conflict = self.http.post("/api/calendar/appointments", json=payload)
        self.assertEqual(conflict.status_code, 409)

    def test_staff_routes_require_authentication(self):
        app.dependency_overrides.pop(require_staff, None)
        response = self.http.get("/api/calendar/appointments")
        self.assertEqual(response.status_code, 401)

    def test_client_routes_require_client_authentication(self):
        app.dependency_overrides.pop(require_current_client, None)
        response = self.http.get("/api/calendar/client/appointments")
        self.assertEqual(response.status_code, 401)
