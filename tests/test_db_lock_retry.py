"""T-013: transient SQLite lock handling (no main DB access)."""
from __future__ import annotations

from sqlalchemy.exc import OperationalError

from app.db import call_with_db_lock_retry, is_database_lock_error


def _lock_error() -> OperationalError:
    return OperationalError("INSERT INTO sources (id) VALUES (?)", {}, Exception("database is locked"))


def test_detects_only_sqlite_lock_errors():
    assert is_database_lock_error(_lock_error()) is True
    assert is_database_lock_error(OperationalError("SELECT 1", {}, Exception("no such table"))) is False
    assert is_database_lock_error(ValueError("database is locked")) is False


def test_retries_transient_lock_then_succeeds():
    attempts = []

    def operation() -> str:
        attempts.append(1)
        if len(attempts) < 3:
            raise _lock_error()
        return "ok"

    assert call_with_db_lock_retry(operation, description="test operation", attempts=4, base_delay=0.001) == "ok"
    assert len(attempts) == 3


def test_non_lock_errors_are_not_retried():
    attempts = []

    def operation() -> None:
        attempts.append(1)
        raise OperationalError("SELECT 1", {}, Exception("disk I/O error"))

    try:
        call_with_db_lock_retry(operation, attempts=5, base_delay=0.001)
    except OperationalError as exc:
        assert "disk I/O error" in str(exc)
    else:
        raise AssertionError("expected OperationalError")
    assert len(attempts) == 1
