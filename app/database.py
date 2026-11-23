import logging
import socket
from pathlib import Path
from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

logger = logging.getLogger("fintax.database")


def _init_engine():
    db_url = settings.database_url
    if db_url.startswith("postgresql"):
        try:
            # Fast 0.4s socket probe to immediately avoid 20-30s psycopg2 timeout when PostgreSQL is offline
            s = socket.create_connection(("localhost", 5432), timeout=0.4)
            s.close()
            test_engine = create_engine(db_url, pool_pre_ping=True, connect_args={"connect_timeout": 2})
            with test_engine.connect():
                pass
            return test_engine
        except Exception:
            logger.info("PostgreSQL is offline on localhost:5432. Using fast local SQLite fintax.db")
            db_file = Path(__file__).resolve().parent.parent / "fintax.db"
            eng = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
            return eng
    eng = create_engine(db_url, pool_pre_ping=True)
    return eng


engine = _init_engine()

# Ultra-fast SQLite WAL mode & caching optimization
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    if "sqlite" in str(engine.url):
        try:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA cache_size=10000;")
            cursor.execute("PRAGMA temp_store=MEMORY;")
            cursor.close()
        except Exception:
            pass

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


_TABLES_ENSURED = False


def ensure_tables(eng=None):
    global _TABLES_ENSURED
    if _TABLES_ENSURED:
        return
    try:
        from . import models  # noqa: F401 - registers models
        Base.metadata.create_all(bind=eng or engine)
        _TABLES_ENSURED = True
    except Exception as err:
        logger.warning("Table verification notice: %s", err)


ensure_tables(engine)


def get_db():
    if not _TABLES_ENSURED:
        ensure_tables(engine)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
