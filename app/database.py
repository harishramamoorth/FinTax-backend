import logging
from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

logger = logging.getLogger("fintax.database")


def _init_engine():
    db_url = settings.database_url
    engine_options = {"pool_pre_ping": True}
    if db_url.startswith("sqlite"):
        engine_options["connect_args"] = {"check_same_thread": False}
    return create_engine(db_url, **engine_options)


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
