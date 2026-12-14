from __future__ import annotations

import logging
import threading
from typing import Any

from pymongo import MongoClient
from pymongo.database import Database

from app.config import settings

logger = logging.getLogger("fintax.mongo")

_MONGO_CLIENT: MongoClient | None = None
_MONGO_LOCK = threading.Lock()


def get_mongo_client() -> MongoClient | None:
    """Return a cached PyMongo client when MONGODB_URI is configured."""
    global _MONGO_CLIENT
    uri = (settings.mongodb_uri or "").strip()
    if not uri:
        return None
    if _MONGO_CLIENT is not None:
        return _MONGO_CLIENT
    with _MONGO_LOCK:
        if _MONGO_CLIENT is None:
            kwargs: dict[str, Any] = {
                "serverSelectionTimeoutMS": 5000,
                "connectTimeoutMS": 5000,
            }
            try:
                import certifi

                kwargs["tlsCAFile"] = certifi.where()
            except Exception:
                pass
            try:
                _MONGO_CLIENT = MongoClient(uri, **kwargs)
            except Exception as exc:
                logger.warning("Failed to initialize MongoClient: %s", exc)
                return None
    return _MONGO_CLIENT


def get_mongo_db() -> Database | None:
    """Return the configured MongoDB database handle, or None if unconfigured."""
    client = get_mongo_client()
    if client is None:
        return None
    db_name = (settings.mongodb_db_name or "fintax").strip() or "fintax"
    return client[db_name]


def check_mongo_connection() -> tuple[bool, str | None]:
    """Ping MongoDB Atlas / server and return (ok, error_message)."""
    client = get_mongo_client()
    if client is None:
        return False, "MONGODB_URI is not configured"
    try:
        client.admin.command("ping")
        return True, None
    except Exception as exc:
        return False, str(exc)


def sync_to_mongo(collection_name: str, filter_doc: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Upsert a document into MongoDB without blocking primary request flow on transient issues."""
    db = get_mongo_db()
    if db is None:
        return False
    try:
        db[collection_name].update_one(filter_doc, {"$set": payload}, upsert=True)
        return True
    except Exception as exc:
        logger.debug("MongoDB sync skipped for %s: %s", collection_name, exc)
        return False


def _serialize_row(row: Any) -> dict[str, Any]:
    from datetime import date, datetime
    import uuid as _uuid

    out: dict[str, Any] = {}
    for col in row.__table__.columns:
        val = getattr(row, col.name)
        if isinstance(val, _uuid.UUID):
            val = str(val)
        elif isinstance(val, (datetime, date)):
            val = val.isoformat()
        out[col.name] = val
    out["_id"] = str(out.get("id"))
    return out


def sync_all_postgres_to_mongo(sa_db: Any) -> dict[str, int]:
    """Mirror all existing PostgreSQL tables into MongoDB Atlas collections."""
    mongo_db = get_mongo_db()
    if mongo_db is None:
        raise RuntimeError("MONGODB_URI is not configured.")
    mongo_db.client.admin.command("ping")

    from app.models import (
        CalendarAppointment,
        ClientAccount,
        ClientAreaRecord,
        ClientTodoState,
        DriveFile,
        MoneyAccount,
        MoneyAlert,
        MoneyAuditLog,
        MoneyDocument,
        MoneyMatch,
        MoneyStatement,
        MoneyTransaction,
        StaffAccount,
    )

    models_map = [
        ("clients", ClientAccount),
        ("staff", StaffAccount),
        ("drive_files", DriveFile),
        ("client_area_records", ClientAreaRecord),
        ("client_todo_states", ClientTodoState),
        ("money_accounts", MoneyAccount),
        ("money_statements", MoneyStatement),
        ("money_transactions", MoneyTransaction),
        ("money_documents", MoneyDocument),
        ("money_matches", MoneyMatch),
        ("money_alerts", MoneyAlert),
        ("money_audit_logs", MoneyAuditLog),
        ("calendar_appointments", CalendarAppointment),
    ]
    counts: dict[str, int] = {}
    for coll_name, model_cls in models_map:
        rows = sa_db.query(model_cls).all()
        coll = mongo_db[coll_name]
        for row in rows:
            doc = _serialize_row(row)
            coll.replace_one({"_id": doc["_id"]}, doc, upsert=True)
        counts[coll_name] = len(rows)
    return counts
