import asyncio
import logging
import threading

from fastapi import FastAPI, Depends, Header, Query, Security, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.database import Base, SessionLocal, engine, get_db
from app import api
from app.routers import accounting, admin_todos, calendar, client_areas, clients, money_tracking, pipeline
from app.routers.clients import seed_default_staff
from app.auth import get_current_client, security

_fintax_logger = logging.getLogger("fintax")
_fintax_logger.setLevel(logging.INFO)
if not _fintax_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    _fintax_logger.addHandler(_handler)
_fintax_logger.propagate = False

app = FastAPI(title="Drive Document API")

@app.middleware("http")
async def add_security_and_cache_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if request.url.path.startswith(("/api/drive/", "/api/paddleocr/", "/api/money/")):
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    else:
        response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "private, no-store")
    return response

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
    if engine is not None:
        from sqlalchemy import text
        Base.metadata.create_all(bind=engine)
        if "postgresql" in str(engine.url):
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE drive_files ADD COLUMN IF NOT EXISTS warning VARCHAR(500);"))
                conn.execute(text("ALTER TABLE drive_files ADD COLUMN IF NOT EXISTS document_type VARCHAR(100);"))
                conn.commit()
    with SessionLocal() as seed_db:
        seed_default_staff(seed_db)
except Exception as e:
    print(f"Note: Database initialization deferred ({e})")

# --- Google Drive health check on startup ---
def _check_drive_on_startup():
    try:
        from app.drive_service import drive, settings
        ok, err = drive.check_connection()
        if ok:
            print(f"[DRIVE] Google Drive connected OK (root folder: {settings.drive_root_folder_id})", flush=True)
        else:
            print(f"[DRIVE] Google Drive NOT connected: {err}", flush=True)
            print("[DRIVE] Files will be saved locally only. Check GOOGLE_REFRESH_TOKEN / credentials in .env", flush=True)
    except Exception as exc:
        print(f"[DRIVE] Drive startup check failed: {exc}", flush=True)

threading.Thread(target=_check_drive_on_startup, daemon=True, name="drive-health-check").start()

# --- Cloud AI (Anthropic) CSV creation status check on startup ---
def _check_cloud_ai_on_startup():
    try:
        from app.config import DEFAULT_ANTHROPIC_MODEL, settings
        key_val = settings.anthropic_api_key.get_secret_value().strip() if settings.anthropic_api_key else ""
        if not key_val:
            print("[Cloud AI] ANTHROPIC_API_KEY not set - CSV creation: LATER (add key to .env)", flush=True)
            return
        import anthropic
        client = anthropic.Anthropic(api_key=key_val, timeout=8.0)
        client.models.list(limit=1)
        print(
            f"[Cloud AI] Cloud AI connected OK (model={DEFAULT_ANTHROPIC_MODEL}) - CSV creation: NOW",
            flush=True,
        )
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if "credit" in low or "billing" in low or "quota" in low:
            print(f"[Cloud AI] Credits/Billing issue - CSV creation: LATER after top-up ({msg[:120]})", flush=True)
        else:
            print(f"[Cloud AI] Cloud AI NOT reachable - CSV creation: LATER ({msg[:120]})", flush=True)

threading.Thread(target=_check_cloud_ai_on_startup, daemon=True, name="cloud-ai-health-check").start()


def _check_mongo_on_startup():
    try:
        from app.config import settings
        from app.mongo_session import check_mongo_connection

        ok, err = check_mongo_connection()
        if ok:
            print(f"[MONGO] MongoDB connected OK (db={settings.mongodb_db_name})", flush=True)
        else:
            print(f"[MONGO] MongoDB NOT connected: {err}", flush=True)
    except Exception as exc:
        print(f"[MONGO] MongoDB startup check failed: {exc}", flush=True)


threading.Thread(target=_check_mongo_on_startup, daemon=True, name="mongo-health-check").start()


@app.get("/api/health/mongo")
def mongo_health():
    from app.config import settings
    from app.mongo_session import check_mongo_connection

    ok, err = check_mongo_connection()
    return {
        "ok": ok,
        "database": settings.mongodb_db_name,
        "error": err,
    }


@app.post("/api/health/mongo/sync")
def mongo_sync(db: Session = Depends(get_db)):
    from app.mongo_session import sync_all_postgres_to_mongo

    counts = sync_all_postgres_to_mongo(db)
    return {"ok": True, "synced": counts}

app.include_router(api.router)
app.include_router(accounting.router)
app.include_router(clients.router)
app.include_router(client_areas.router)
app.include_router(admin_todos.router)
app.include_router(calendar.router)
app.include_router(pipeline.router)
app.include_router(money_tracking.router)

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
