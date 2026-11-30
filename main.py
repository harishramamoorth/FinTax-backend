import asyncio
import logging

from fastapi import FastAPI, Depends, Header, Query, Security, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.database import Base, SessionLocal, engine, get_db
from app import api
from app.routers import accounting, clients, pipeline
from app.routers.clients import seed_default_client, seed_default_staff
from app.auth import get_current_client, security

_fintax_logger = logging.getLogger("fintax")
_fintax_logger.setLevel(logging.INFO)
if not _fintax_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    _fintax_logger.addHandler(_handler)
_fintax_logger.propagate = False

app = FastAPI(title="Drive Document API")

# CORS configuration supporting localhost, 127.0.0.1 on any port with credentials
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
    ],
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Quick start only - use Alembic migrations for real environments
try:
    from sqlalchemy import text
    Base.metadata.create_all(bind=engine)
    if "postgresql" in str(engine.url):
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE drive_files ADD COLUMN IF NOT EXISTS warning VARCHAR(500);"))
            conn.execute(text("ALTER TABLE drive_files ADD COLUMN IF NOT EXISTS document_type VARCHAR(100);"))
            conn.commit()
    with SessionLocal() as seed_db:
        seed_default_client(seed_db)
        seed_default_staff(seed_db)
except Exception as e:
    print(f"Note: Database initialization deferred ({e})")

app.include_router(api.router)
app.include_router(accounting.router)
app.include_router(clients.router)
app.include_router(pipeline.router)

# Support direct delete endpoint /files/{file_id} without /api prefix
@app.delete("/files/{file_id}", status_code=204)
def delete_file_no_prefix(
    file_id: str,
    current_client: api.ClientAccount | None = Depends(get_current_client),
    credentials: HTTPAuthorizationCredentials | None = Security(security),
    x_user_role: str | None = Header(None, alias="x-user-role"),
    role: str | None = Query(None),
    db: Session = Depends(get_db),
):
    return api.delete_file(
        file_id=file_id,
        current_client=current_client,
        credentials=credentials,
        x_user_role=x_user_role,
        role=role,
        db=db,
    )


@app.websocket("/ws/events")
async def websocket_events(websocket: WebSocket):
    from app.ws_events import register_client, set_event_loop, unregister_client

    await websocket.accept()
    set_event_loop(asyncio.get_running_loop())
    register_client(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        unregister_client(websocket)
    except Exception:
        unregister_client(websocket)
