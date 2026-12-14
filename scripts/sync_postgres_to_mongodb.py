"""Sync all existing PostgreSQL records into MongoDB Atlas."""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.database import SessionLocal
from app.mongo_session import check_mongo_connection, sync_all_postgres_to_mongo


def main() -> int:
    ok, err = check_mongo_connection()
    if not ok:
        print(f"MongoDB connection failed: {err}")
        return 1
    db = SessionLocal()
    try:
        counts = sync_all_postgres_to_mongo(db)
        print("Synced PostgreSQL -> MongoDB Atlas:", counts)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
