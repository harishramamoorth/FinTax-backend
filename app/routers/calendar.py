from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_current_client
from app.database import get_db
from app.models import CalendarAppointment, ClientAccount, StaffAccount
from app.routers.pipeline import require_staff
from app.ws_events import publish_event

router = APIRouter(prefix="/api/calendar", tags=["calendar"])
UTC = timezone.utc
CLIENT_BOOKING_TEAM = "FinTax appointment team"
CLIENT_TIME_ZONE = ZoneInfo("Europe/Berlin")
ACTIVE_STATUSES = (
    "confirmed",
    "requested",
    "reschedule_requested",
    "cancellation_requested",
    "proposal_pending",
)


class StaffAppointmentWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=255)
    start_utc: datetime
    end_utc: datetime
    meeting_type: Literal["office", "video", "phone", "internal", "private"]
    people: list[str] = Field(min_length=1, max_length=30)
    location: str = Field(default="", max_length=500)
    note: str = Field(default="", max_length=5000)
    client_folder: str | None = Field(default=None, max_length=255)
    client_label: str | None = Field(default=None, max_length=255)
    prospect: bool = False


class StaffAppointmentDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["confirm", "cancel", "propose"]
    proposed_start_utc: datetime | None = None


class ClientAppointmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=255)
    start_utc: datetime
    end_utc: datetime
    meeting_type: Literal["office", "video", "phone"]
    note: str = Field(default="", max_length=2000)


class ClientAppointmentAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["cancel", "reschedule", "accept_proposal"]
    start_utc: datetime | None = None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Appointment times must include a timezone.")
    return value.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    normalized = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return normalized.isoformat().replace("+00:00", "Z")


def _serialize(
    appointment: CalendarAppointment,
    client: ClientAccount | None = None,
) -> dict[str, Any]:
    return {
        "id": str(appointment.id),
        "title": appointment.title,
        "startUtc": _iso(appointment.start_utc),
        "endUtc": _iso(appointment.end_utc),
        "type": appointment.meeting_type,
        "people": appointment.people or [],
        "location": appointment.location or "",
        "note": appointment.note or "",
        "status": appointment.status,
        "source": appointment.source,
        "clientId": str(client.id) if client else None,
        "clientFolder": appointment.client_folder,
        "clientName": client.company_name if client else appointment.client_label,
        "prospect": appointment.prospect,
        "proposedStartUtc": _iso(appointment.proposed_start_utc),
    }


def _clients_by_folder(db: Session, rows: list[CalendarAppointment]) -> dict[str, ClientAccount]:
    folders = {row.client_folder for row in rows if row.client_folder}
    if not folders:
        return {}
    return {
        client.client_folder: client
        for client in db.query(ClientAccount).filter(ClientAccount.client_folder.in_(folders)).all()
    }


def _get_appointment(db: Session, appointment_id: str) -> CalendarAppointment:
    try:
        parsed_id = uuid.UUID(appointment_id)
    except ValueError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found.") from error
    row = db.get(CalendarAppointment, parsed_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found.")
    return row


def _get_active_client(db: Session, client_folder: str | None) -> ClientAccount | None:
    if not client_folder:
        return None
    client = (
        db.query(ClientAccount)
        .filter(
            ClientAccount.client_folder == client_folder,
            ClientAccount.is_active.is_(True),
        )
        .first()
    )
    if client is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active client was not found.")
    return client


def _validate_interval(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    start_utc = _utc(start)
    end_utc = _utc(end)
    if end_utc <= start_utc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Appointment end must be after its start.")
    if end_utc - start_utc > timedelta(hours=12):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Appointments cannot be longer than 12 hours.")
    return start_utc, end_utc


def _has_conflict(
    db: Session,
    start: datetime,
    end: datetime,
    people: list[str],
    *,
    exclude_id: uuid.UUID | None = None,
) -> bool:
    query = db.query(CalendarAppointment).filter(
        CalendarAppointment.status.in_(ACTIVE_STATUSES),
        CalendarAppointment.start_utc < end,
        CalendarAppointment.end_utc > start,
    )
    if exclude_id:
        query = query.filter(CalendarAppointment.id != exclude_id)
    wanted_people = {person.casefold() for person in people}
    for existing in query.all():
        if existing.source == "client":
            return True
        if wanted_people.intersection(person.casefold() for person in existing.people or []):
            return True
        if existing.proposed_start_utc:
            proposed = existing.proposed_start_utc
            proposed = proposed.replace(tzinfo=UTC) if proposed.tzinfo is None else proposed.astimezone(UTC)
            duration = _duration(existing)
            if proposed < end and proposed + duration > start and wanted_people.intersection(
                person.casefold() for person in existing.people or []
            ):
                return True
    return False


def _duration(appointment: CalendarAppointment) -> timedelta:
    start = appointment.start_utc
    end = appointment.end_utc
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    return end - start


def _available_client_slots(
    db: Session,
    *,
    days: int = 14,
    exclude_id: uuid.UUID | None = None,
) -> list[str]:
    now = datetime.now(UTC)
    today = now.astimezone(CLIENT_TIME_ZONE).date()
    busy_rows = (
        db.query(CalendarAppointment)
        .filter(CalendarAppointment.status.in_(ACTIVE_STATUSES))
        .all()
    )
    busy: list[tuple[datetime, datetime]] = []
    for appointment in busy_rows:
        if appointment.id == exclude_id or appointment.meeting_type == "private":
            continue
        start = appointment.start_utc
        end = appointment.end_utc
        start = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
        end = end.replace(tzinfo=UTC) if end.tzinfo is None else end.astimezone(UTC)
        busy.append((start, end))
        if appointment.proposed_start_utc:
            proposed = appointment.proposed_start_utc
            proposed = proposed.replace(tzinfo=UTC) if proposed.tzinfo is None else proposed.astimezone(UTC)
            busy.append((proposed, proposed + _duration(appointment)))

    slots: list[str] = []
    for offset in range(days + 1):
        local_day = today + timedelta(days=offset)
        if local_day.weekday() >= 5:
            continue
        for hour in range(9, 17):
            for minute in (0, 30):
                local_start = datetime.combine(local_day, time(hour, minute), tzinfo=CLIENT_TIME_ZONE)
                start = local_start.astimezone(UTC)
                end = start + timedelta(minutes=30)
                if start <= now or any(start < busy_end and end > busy_start for busy_start, busy_end in busy):
                    continue
                slots.append(_iso(start) or "")
    return slots


def _client_interval_is_available(
    db: Session,
    start: datetime,
    end: datetime,
    *,
    exclude_id: uuid.UUID | None = None,
) -> bool:
    query = db.query(CalendarAppointment).filter(
        CalendarAppointment.status.in_(ACTIVE_STATUSES),
        CalendarAppointment.meeting_type != "private",
    )
    if exclude_id:
        query = query.filter(CalendarAppointment.id != exclude_id)
    for appointment in query.all():
        existing_start = appointment.start_utc
        existing_end = appointment.end_utc
        existing_start = existing_start.replace(tzinfo=UTC) if existing_start.tzinfo is None else existing_start.astimezone(UTC)
        existing_end = existing_end.replace(tzinfo=UTC) if existing_end.tzinfo is None else existing_end.astimezone(UTC)
        if start < existing_end and end > existing_start:
            return False
        if appointment.proposed_start_utc:
            proposed = appointment.proposed_start_utc
            proposed = proposed.replace(tzinfo=UTC) if proposed.tzinfo is None else proposed.astimezone(UTC)
            if start < proposed + _duration(appointment) and end > proposed:
                return False
    return True


def _ensure_client_slot(
    db: Session,
    start: datetime,
    end: datetime,
    *,
    exclude_id: uuid.UUID | None = None,
) -> tuple[datetime, datetime]:
    start_utc, end_utc = _validate_interval(start, end)
    if end_utc - start_utc != timedelta(minutes=30):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Client appointments must use a 30-minute slot.")
    if (
        (_iso(start_utc) or "") not in set(_available_client_slots(db, exclude_id=exclude_id))
        or start_utc <= datetime.now(UTC)
        or not _client_interval_is_available(
            db,
            start_utc,
            end_utc,
            exclude_id=exclude_id,
        )
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "That appointment time is no longer available. Refresh the available times.")
    return start_utc, end_utc


def _publish_calendar_change() -> None:
    publish_event("calendar_updated")


@router.get("/appointments")
def list_staff_appointments(
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.query(CalendarAppointment).order_by(CalendarAppointment.start_utc.asc()).limit(2000).all()
    clients = _clients_by_folder(db, rows)
    return [_serialize(row, clients.get(row.client_folder or "")) for row in rows]


@router.get("/staff")
def list_calendar_staff(
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> list[dict[str, str]]:
    return [
        {"id": str(staff.id), "name": staff.display_name}
        for staff in db.query(StaffAccount)
        .filter(StaffAccount.is_active.is_(True))
        .order_by(StaffAccount.display_name.asc())
        .all()
    ]


@router.post("/appointments", status_code=status.HTTP_201_CREATED)
def create_staff_appointment(
    request: StaffAppointmentWrite,
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    start, end = _validate_interval(request.start_utc, request.end_utc)
    if request.prospect and request.client_folder:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "An appointment cannot be both a client and a prospect.")
    client = _get_active_client(db, request.client_folder)
    people = list(dict.fromkeys(person.strip() for person in request.people if person.strip()))
    if not people:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Assign at least one person.")
    if _has_conflict(db, start, end, people):
        raise HTTPException(status.HTTP_409_CONFLICT, "An assigned person already has an appointment at that time.")
    appointment = CalendarAppointment(
        client_folder=client.client_folder if client else None,
        client_label=None if client else (request.client_label or "").strip() or None,
        title=request.title.strip(),
        start_utc=start,
        end_utc=end,
        meeting_type=request.meeting_type,
        people=people,
        location="" if request.meeting_type == "private" else request.location.strip(),
        note=request.note.strip(),
        status="confirmed",
        source="team",
        prospect=request.prospect,
    )
    db.add(appointment)
    db.commit()
    db.refresh(appointment)
    _publish_calendar_change()
    return _serialize(appointment, client)


@router.put("/appointments/{appointment_id}")
def update_staff_appointment(
    appointment_id: str,
    request: StaffAppointmentWrite,
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    appointment = _get_appointment(db, appointment_id)
    start, end = _validate_interval(request.start_utc, request.end_utc)
    if request.prospect and request.client_folder:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "An appointment cannot be both a client and a prospect.")
    client = _get_active_client(db, request.client_folder)
    people = list(dict.fromkeys(person.strip() for person in request.people if person.strip()))
    if not people:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Assign at least one person.")
    if _has_conflict(db, start, end, people, exclude_id=appointment.id):
        raise HTTPException(status.HTTP_409_CONFLICT, "An assigned person already has an appointment at that time.")
    appointment.client_folder = client.client_folder if client else None
    appointment.client_label = None if client else (request.client_label or "").strip() or None
    appointment.title = request.title.strip()
    appointment.start_utc = start
    appointment.end_utc = end
    appointment.meeting_type = request.meeting_type
    appointment.people = people
    appointment.location = "" if request.meeting_type == "private" else request.location.strip()
    appointment.note = request.note.strip()
    appointment.prospect = request.prospect
    db.commit()
    db.refresh(appointment)
    _publish_calendar_change()
    return _serialize(appointment, client)


@router.patch("/appointments/{appointment_id}/status")
def decide_staff_appointment(
    appointment_id: str,
    decision: StaffAppointmentDecision,
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    appointment = _get_appointment(db, appointment_id)
    if decision.action == "cancel":
        appointment.status = "cancelled"
        appointment.proposed_start_utc = None
    elif decision.action == "propose":
        if decision.proposed_start_utc is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A proposed date and time are required.")
        proposed = _utc(decision.proposed_start_utc)
        end = proposed + _duration(appointment)
        if proposed <= datetime.now(UTC):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Proposed time must be in the future.")
        if _has_conflict(db, proposed, end, appointment.people or [], exclude_id=appointment.id):
            raise HTTPException(status.HTTP_409_CONFLICT, "An assigned person already has an appointment at that time.")
        appointment.proposed_start_utc = proposed
        appointment.status = "proposal_pending"
    else:
        if appointment.status == "cancellation_requested":
            appointment.status = "cancelled"
            appointment.proposed_start_utc = None
        else:
            if appointment.proposed_start_utc:
                proposed = appointment.proposed_start_utc
                proposed = proposed.replace(tzinfo=UTC) if proposed.tzinfo is None else proposed.astimezone(UTC)
                if _has_conflict(db, proposed, proposed + _duration(appointment), appointment.people or [], exclude_id=appointment.id):
                    raise HTTPException(status.HTTP_409_CONFLICT, "The proposed time is no longer available.")
                duration = _duration(appointment)
                appointment.start_utc = proposed
                appointment.end_utc = proposed + duration
            appointment.status = "confirmed"
            appointment.proposed_start_utc = None
    db.commit()
    db.refresh(appointment)
    client = _get_active_client(db, appointment.client_folder) if appointment.client_folder else None
    _publish_calendar_change()
    return _serialize(appointment, client)


@router.delete("/appointments/{appointment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_staff_appointment(
    appointment_id: str,
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> None:
    appointment = _get_appointment(db, appointment_id)
    db.delete(appointment)
    db.commit()
    _publish_calendar_change()


@router.get("/client/appointments")
def list_client_appointments(
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = (
        db.query(CalendarAppointment)
        .filter(CalendarAppointment.client_folder == client.client_folder)
        .order_by(CalendarAppointment.start_utc.asc())
        .all()
    )
    return [_serialize(row, client) for row in rows]


@router.get("/client/availability")
def get_client_availability(
    days: int = Query(14, ge=1, le=31),
    _: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return {
        "slots": _available_client_slots(db, days=days),
        "timezone": "Europe/Berlin",
        "slot_minutes": 30,
    }


@router.post("/client/appointments", status_code=status.HTTP_201_CREATED)
def create_client_appointment(
    request: ClientAppointmentCreate,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    start, end = _ensure_client_slot(db, request.start_utc, request.end_utc)
    appointment = CalendarAppointment(
        client_folder=client.client_folder,
        title=request.title.strip(),
        start_utc=start,
        end_utc=end,
        meeting_type=request.meeting_type,
        people=[CLIENT_BOOKING_TEAM],
        location={
            "office": "FinTax office · Hanau",
            "video": "Video link will be shared after confirmation",
            "phone": "FinTax will call you",
        }[request.meeting_type],
        note=request.note.strip(),
        status="requested",
        source="client",
    )
    db.add(appointment)
    db.commit()
    db.refresh(appointment)
    _publish_calendar_change()
    return _serialize(appointment, client)


@router.patch("/client/appointments/{appointment_id}")
def update_client_appointment(
    appointment_id: str,
    request: ClientAppointmentAction,
    client: ClientAccount = Depends(require_current_client),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    appointment = _get_appointment(db, appointment_id)
    if appointment.client_folder != client.client_folder:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found.")

    if request.action == "cancel":
        if appointment.status not in {"confirmed", "requested", "reschedule_requested", "proposal_pending"}:
            raise HTTPException(status.HTTP_409_CONFLICT, "This appointment can no longer be cancelled.")
        appointment.status = "cancellation_requested"
        appointment.proposed_start_utc = None
    elif request.action == "reschedule":
        if appointment.status != "confirmed" or request.start_utc is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Only confirmed appointments can be rescheduled.")
        proposed = _utc(request.start_utc)
        proposed_end = proposed + _duration(appointment)
        if (
            (_iso(proposed) or "") not in set(_available_client_slots(db, exclude_id=appointment.id))
            or proposed <= datetime.now(UTC)
            or not _client_interval_is_available(
                db,
                proposed,
                proposed_end,
                exclude_id=appointment.id,
            )
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "That appointment time is no longer available. Refresh the available times.")
        appointment.proposed_start_utc = proposed
        appointment.status = "reschedule_requested"
    else:
        if appointment.status != "proposal_pending" or appointment.proposed_start_utc is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "There is no proposed time to accept.")
        proposed = appointment.proposed_start_utc
        proposed = proposed.replace(tzinfo=UTC) if proposed.tzinfo is None else proposed.astimezone(UTC)
        duration = _duration(appointment)
        if not _client_interval_is_available(db, proposed, proposed + duration, exclude_id=appointment.id):
            raise HTTPException(status.HTTP_409_CONFLICT, "The proposed time is no longer available.")
        appointment.start_utc = proposed
        appointment.end_utc = proposed + duration
        appointment.proposed_start_utc = None
        appointment.status = "confirmed"

    db.commit()
    db.refresh(appointment)
    _publish_calendar_change()
    return _serialize(appointment, client)
