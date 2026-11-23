import logging
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

logger = logging.getLogger("fintax.database")


def _init_engine():
    db_url = settings.database_url
    if db_url.startswith("postgresql"):
        try:
            # Test PostgreSQL connectivity with a short 2s timeout
            test_engine = create_engine(db_url, pool_pre_ping=True, connect_args={"connect_timeout": 2})
            with test_engine.connect():
                pass
            return test_engine
        except Exception as err:
            logger.warning("PostgreSQL unreachable at %s (%s). Falling back to SQLite fintax.db", db_url, err)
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
