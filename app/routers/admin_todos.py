from __future__ import annotations

import re
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ClientAccount, ClientTodoState
from app.routers.pipeline import require_staff
from app.ws_events import publish_event

router = APIRouter(prefix="/api/admin/todos", tags=["admin-todos"])

class TodoConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lohn: bool
    fibu_enabled: bool
    lfa: Literal["m", "q", "j"]
    fibu: Literal["m", "q", "j"]
    annual_enabled: bool
    rf: Literal["eu", "kg"]
    start: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class TodoStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: str = Field(min_length=1, max_length=20)
    task_id: str = Field(pattern=r"^(l[1-6]|lfa|f[1-2]|j[0-4])$")
    value: Literal["o", "b", "e"]


def _get_active_client(db: Session, client_folder: str) -> ClientAccount:
    client = (
        db.query(ClientAccount)
        .filter(
            ClientAccount.client_folder == client_folder,
            ClientAccount.is_active.is_(True),
        )
        .first()
    )
    if not client:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active client was not found.")
    return client


def _get_or_create_state(db: Session, client_folder: str) -> ClientTodoState:
    state = db.get(ClientTodoState, client_folder)
    if state is None:
        state = ClientTodoState(client_folder=client_folder, configuration=None, statuses={})
        db.add(state)
    return state


@router.get("")
def list_todo_clients(
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    clients = (
        db.query(ClientAccount)
        .filter(ClientAccount.is_active.is_(True))
        .order_by(ClientAccount.company_name.asc())
        .all()
    )
    states = {
        row.client_folder: row
        for row in db.query(ClientTodoState)
        .filter(ClientTodoState.client_folder.in_([c.client_folder for c in clients]))
        .all()
    } if clients else {}
    return [
        {
            "client_folder": client.client_folder,
            "company_name": client.company_name,
            "configuration": states[client.client_folder].configuration if client.client_folder in states else None,
            "statuses": states[client.client_folder].statuses or {} if client.client_folder in states else {},
        }
        for client in clients
    ]


@router.put("/{client_folder}/configuration")
def update_todo_configuration(
    client_folder: str,
    configuration: TodoConfiguration,
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    _get_active_client(db, client_folder)
    state = _get_or_create_state(db, client_folder)
    state.configuration = configuration.model_dump()
    db.commit()
    publish_event("todos_updated", client_folder=client_folder)
    return {"client_folder": client_folder, "configuration": state.configuration}


@router.put("/{client_folder}/status")
def update_todo_status(
    client_folder: str,
    update: TodoStatusUpdate,
    _: dict[str, Any] = Depends(require_staff),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    _get_active_client(db, client_folder)
    if not re.fullmatch(r"(?:\d{4}-(?:0[1-9]|1[0-2])|Q[1-4]-\d{4}|\d{4})", update.period):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Invalid task period.")
    state = _get_or_create_state(db, client_folder)
    configuration = state.configuration or {}
    task_enabled = (
        (update.task_id.startswith("l") and configuration.get("lohn"))
        or (update.task_id.startswith("f") and configuration.get("fibu_enabled"))
        or (
            update.task_id.startswith("j")
            and configuration.get("annual_enabled")
            and (
                (configuration.get("rf") == "kg" and update.task_id != "j4")
                or (configuration.get("rf") == "eu" and update.task_id not in {"j0", "j3"})
            )
        )
    )
    if not task_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "Task is not enabled for this client.")
    statuses = dict(state.statuses or {})
    period_statuses = dict(statuses.get(update.period) or {})
    period_statuses[update.task_id] = update.value
    statuses[update.period] = period_statuses
    state.statuses = statuses
    db.commit()
    publish_event("todos_updated", client_folder=client_folder)
    return {"client_folder": client_folder, "statuses": state.statuses}
