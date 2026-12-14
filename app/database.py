import logging
from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

logger = logging.getLogger("fintax.database")


def _use_mongo() -> bool:
    return bool((settings.mongodb_uri or "").strip())


def _init_engine():
    if _use_mongo():
        return None
    db_url = settings.database_url
    engine_options = {"pool_pre_ping": True}
    if db_url.startswith("sqlite"):
        engine_options["connect_args"] = {"check_same_thread": False}
    return create_engine(db_url, **engine_options)


engine = _init_engine()

# Ultra-fast SQLite WAL mode & caching optimization
if engine is not None:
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


def _make_session_local():
    if _use_mongo():
        def _mongo_session_factory():
            from .mongo_session import get_mongo_db
            from .mongo_orm import MongoSession

            mdb = get_mongo_db()
            if mdb is None:
                raise RuntimeError("MongoDB is configured (MONGODB_URI) but could not connect.")
            return MongoSession(mdb)

        return _mongo_session_factory
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


SessionLocal = _make_session_local()


class Base(DeclarativeBase):
    pass


_TABLES_ENSURED = False


def ensure_tables(eng=None):
    global _TABLES_ENSURED
    if _TABLES_ENSURED and eng is None:
        return
    if eng is None and _use_mongo():
        try:
            from .mongo_session import get_mongo_db

            mdb = get_mongo_db()
            if mdb is not None:
                mdb["staff_accounts"].create_index("username", unique=False)
                mdb["client_accounts"].create_index("client_folder", unique=False)
                mdb["drive_files"].create_index("client_folder", unique=False)
                mdb["client_area_records"].create_index("client_folder", unique=False)
                mdb["money_statements"].create_index("client_id", unique=False)
                mdb["money_transactions"].create_index("statement_id", unique=False)
                mdb["money_documents"].create_index("client_id", unique=False)
                _TABLES_ENSURED = True
                return
        except Exception as err:
            logger.warning("MongoDB index setup notice: %s", err)
            return
    try:
        from sqlalchemy import inspect, text
        from . import models  # noqa: F401 - registers models

        target_engine = eng or engine
        if target_engine is None:
            return
        Base.metadata.create_all(bind=target_engine)
        inspector = inspect(target_engine)
        if inspector.has_table("drive_files"):
            existing_cols = {col["name"] for col in inspector.get_columns("drive_files")}
            with target_engine.begin() as conn:
                if "deleted_by_role" not in existing_cols:
                    conn.execute(text("ALTER TABLE drive_files ADD COLUMN deleted_by_role VARCHAR(30)"))
                if "deleted_by" not in existing_cols:
                    conn.execute(text("ALTER TABLE drive_files ADD COLUMN deleted_by VARCHAR(100)"))
                if "deleted_at" not in existing_cols:
                    col_type = "TIMESTAMP WITH TIME ZONE" if "postgresql" in str(target_engine.url) else "DATETIME"
                    conn.execute(text(f"ALTER TABLE drive_files ADD COLUMN deleted_at {col_type}"))
        _money_migrations = {
            "money_statements": [
                ("account_id", "VARCHAR(64) DEFAULT ''"),
                ("country", "VARCHAR(8) DEFAULT 'DE'"),
                ("bic", "VARCHAR(32) DEFAULT ''"),
                ("linked_bank_account_id", "VARCHAR(64) DEFAULT ''"),
                ("period_from", "VARCHAR(20) DEFAULT ''"),
                ("period_to", "VARCHAR(20) DEFAULT ''"),
                ("file_hash", "VARCHAR(64) DEFAULT ''"),
                ("source", "VARCHAR(16) DEFAULT 'ocr'"),
                ("uploaded_by", "VARCHAR(120) DEFAULT ''"),
                ("client_note", "VARCHAR(500) DEFAULT ''"),
            ],
            "money_transactions": [("currency", "VARCHAR(8) DEFAULT 'EUR'")],
            "money_matches": [
                ("status", "VARCHAR(16) DEFAULT 'confirmed'"),
                ("score", "INTEGER DEFAULT 100"),
                ("matched_by", "VARCHAR(16) DEFAULT 'auto'"),
            ],
            "money_alerts": [("resolved_by", "VARCHAR(120) DEFAULT ''")],
            "money_audit_logs": [
                ("before", "JSON"),
                ("after", "JSON"),
            ],
        }
        for tbl_name, cols in _money_migrations.items():
            if inspector.has_table(tbl_name):
                existing = {c["name"] for c in inspector.get_columns(tbl_name)}
                with target_engine.begin() as conn:
                    for col_name, col_def in cols:
                        if col_name not in existing:
                            conn.execute(text(f"ALTER TABLE {tbl_name} ADD COLUMN {col_name} {col_def}"))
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
