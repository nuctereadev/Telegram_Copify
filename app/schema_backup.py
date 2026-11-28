"""Consistent SQLite backups taken before a schema upgrade.

Alembic is the schema authority (see ``app/schema.py``). When an existing
SQLite database must be upgraded, a verified copy is written to
``DATA_DIR/backups`` first. The backup uses SQLite's online backup API so a
WAL-mode database is snapshotted consistently without deleting or rewriting
the live file.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from sqlalchemy.engine.url import make_url

from app.config import config
from app.file_permissions import restrict_sensitive_path


class BackupError(RuntimeError):
    """Raised when a pre-migration backup cannot be created or verified."""


def sqlite_database_path(url: str | None = None) -> Path:
    """Resolve the on-disk SQLite file from a SQLAlchemy URL."""
    parsed = make_url(url or config.database_url)
    if parsed.get_backend_name() != "sqlite":
        raise BackupError("automatic file backup is only available for SQLite databases")
    database = parsed.database
    if not database or database == ":memory:":
        raise BackupError("in-memory SQLite databases cannot be backed up to a file")
    return Path(database).expanduser().resolve()


def backup_sqlite_database(destination_dir: Path | str | None = None) -> Path:
    """Create and integrity-check a timestamped copy of the live SQLite DB."""
    source = sqlite_database_path()
    if not source.exists():
        raise BackupError(f"database file does not exist: {source.name}")

    target_dir = Path(destination_dir) if destination_dir is not None else config.data_dir / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    restrict_sensitive_path(target_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = target_dir / f"{source.stem}-pre-migration-{stamp}.db"
    if target.exists():  # pragma: no cover - timestamp collision is unlikely
        raise BackupError(f"backup target already exists: {target.name}")

    source_uri = "file:" + quote(source.as_posix(), safe="/:") + "?mode=ro"
    src = sqlite3.connect(source_uri, uri=True)
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    except sqlite3.Error as exc:
        target.unlink(missing_ok=True)
        raise BackupError(f"SQLite backup failed: {exc}") from exc
    finally:
        dst.close()
        src.close()

    try:
        with sqlite3.connect(str(target)) as check:
            result = check.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise BackupError(f"backup integrity check failed: {result[0] if result else 'no result'}")
    except sqlite3.Error as exc:
        target.unlink(missing_ok=True)
        raise BackupError(f"backup integrity check failed: {exc}") from exc

    restrict_sensitive_path(target)
    return target


__all__ = ["BackupError", "backup_sqlite_database", "sqlite_database_path"]
