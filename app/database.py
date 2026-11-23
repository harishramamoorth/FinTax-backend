import logging
import socket
from sqlalchemy import create_engine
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
            return create_engine("sqlite:///./fintax.db", connect_args={"check_same_thread": False})
    return create_engine(db_url, pool_pre_ping=True)


engine = _init_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def ensure_tables(eng=None):
    try:
        from . import models  # noqa: F401 - registers models
        Base.metadata.create_all(bind=eng or engine)
    except Exception as err:
        logger.warning("Table verification notice: %s", err)


ensure_tables(engine)


def get_db():
    ensure_tables(engine)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
