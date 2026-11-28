"""Database engine and session management (SQLite default, PostgreSQL ready)."""
from __future__ import annotations

import random
import time
from contextlib import contextmanager
from typing import Callable, Iterator, TypeVar

from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.config import config
from app.logging_config import get_logger

logger = get_logger(__name__)

engine = create_engine(
    config.database_url,
    connect_args={"check_same_thread": False} if config.database_url.startswith("sqlite") else {},
    pool_pre_ping=True,
)

if config.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record) -> None:  # pragma: no cover - runtime only
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)

_DB_LOCK_MARKERS = (
    "database is locked",
    "database table is locked",
    "database schema is locked",
)
_DB_LOCK_ATTEMPTS = 5
_DB_LOCK_BASE_DELAY = 0.05
_DB_LOCK_MAX_DELAY = 0.50

_T = TypeVar("_T")


def is_database_lock_error(exc: BaseException) -> bool:
    """True for transient SQLite writer contention, false for real DB errors."""
    if not isinstance(exc, OperationalError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _DB_LOCK_MARKERS)


def call_with_db_lock_retry(
    func: Callable[[], _T],
    *,
    description: str = "database operation",
    attempts: int = _DB_LOCK_ATTEMPTS,
    base_delay: float = _DB_LOCK_BASE_DELAY,
    max_delay: float = _DB_LOCK_MAX_DELAY,
) -> _T:
    """Retry a short DB operation when SQLite reports writer contention.

    The engine already waits up to 10s via ``busy_timeout``; these retries only
    cover the tail case where collector, publishers and sweeper overlap. The
    callable must be safe to repeat after a rollback (claim/dedupe logic in the
    workers is idempotent).
    """
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return func()
        except OperationalError as exc:
            if not is_database_lock_error(exc) or attempt == attempts:
                raise
            delay = min(max_delay, base_delay * (2 ** (attempt - 1))) + random.uniform(0, base_delay)
            logger.warning(
                "%s hit SQLite lock; retry %s/%s in %.2fs",
                description,
                attempt,
                attempts,
                delay,
            )
            time.sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def _commit_with_retry(session: Session) -> None:
    def commit() -> None:
        session.commit()

    try:
        call_with_db_lock_retry(commit, description="session commit")
    except OperationalError:
        session.rollback()
        raise


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional session scope; rolls back on any exception.

    Commit-time SQLite contention is retried transparently. Exceptions raised
    by the caller's ``with`` block are never swallowed; the session is rolled
    back and closed as before.
    """
    session = SessionLocal()
    try:
        yield session
        _commit_with_retry(session)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


__all__ = [
    "SessionLocal",
    "call_with_db_lock_retry",
    "engine",
    "is_database_lock_error",
    "session_scope",
]
