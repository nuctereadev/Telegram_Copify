"""T-010: Alembic is the single schema authority.

Every database in this module is temporary. The main ``data/copier.db`` is
never opened or modified.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

from app.config import config
from app.schema import (
    BASE_REVISION,
    SchemaUpgradeRequired,
    alembic_config,
    current_revision,
    head_revision,
    prepare_and_upgrade,
    schema_drift,
)


def _url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def _use_db(monkeypatch, path: Path) -> None:
    monkeypatch.setattr(config, "database_url", _url(path))
    monkeypatch.setattr(config, "data_dir", path.parent / "runtime-data")


def _now() -> str:
    return "2026-11-28 18:00:00"


def _insert_legacy_rows(path: Path) -> None:
    """Insert representative rows into the immutable baseline schema."""
    with sqlite3.connect(str(path)) as conn:
        conn.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("queue.publishing_enabled", "true", _now()),
        )
        conn.execute(
            """INSERT INTO sources (
                   username, peer_id, title, is_active, connection_status,
                   connection_error, monitor_interval, priority, last_checked_at,
                   last_message_id, collected_count, published_count,
                   rejected_count, error_count, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("legacy-channel", None, "Legacy channel", 1, "unknown", None, 60, 0,
             None, 42, 3, 1, 0, 0, _now(), _now()),
        )
        conn.execute(
            """INSERT INTO queue_jobs (
                   message_id, route_id, destination_id, priority, status, attempts,
                   max_attempts, next_attempt_at, scheduled_at, error, error_type,
                   published_message_ids_json, published_at, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (1, 1, 1, 0, "published", 1, 5, _now(), None, None, None, "[7]", _now(), _now(), _now()),
        )
        conn.commit()


def test_fresh_database_created_by_documented_alembic_command(tmp_path, monkeypatch):
    db = tmp_path / "fresh.db"
    _use_db(monkeypatch, db)

    command.upgrade(alembic_config(), "head")

    assert current_revision() == head_revision()
    assert schema_drift() == []
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("probe", "1", _now()),
        )
        conn.commit()
        assert conn.execute("SELECT value_json FROM settings WHERE key='probe'").fetchone()[0] == "1"


def test_existing_database_upgrade_preserves_rows_and_requires_confirmation(tmp_path, monkeypatch):
    db = tmp_path / "legacy.db"
    _use_db(monkeypatch, db)

    command.upgrade(alembic_config(), BASE_REVISION)
    # Simulate a pre-Alembic runtime-managed DB: tables exist, no version row.
    with sqlite3.connect(str(db)) as conn:
        conn.execute("DROP TABLE alembic_version")
        conn.commit()
    _insert_legacy_rows(db)

    with pytest.raises(SchemaUpgradeRequired, match="ALLOW_SCHEMA_UPGRADE"):
        prepare_and_upgrade(allow_existing_change=False)

    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='alembic_version'").fetchone() is None
        assert conn.execute("SELECT title FROM sources").fetchone()[0] == "Legacy channel"

    result = prepare_and_upgrade(allow_existing_change=True)
    assert result == "upgraded"
    assert current_revision() == head_revision()
    assert schema_drift() == []

    backups = list((tmp_path / "runtime-data" / "backups").glob("*-pre-migration-*.db"))
    assert len(backups) == 1
    assert backups[0].stat().st_size > 0
    with sqlite3.connect(str(backups[0])) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT title FROM sources").fetchone()[0] == "Legacy channel"

    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT value_json FROM settings WHERE key='queue.publishing_enabled'").fetchone()[0] == "true"
        assert conn.execute("SELECT published_message_ids_json FROM queue_jobs").fetchone()[0] == "[7]"
        columns = {row[1] for row in conn.execute("PRAGMA table_info(queue_jobs)")}
        assert {
            "publish_attempt_id",
            "publish_state",
            "attempt_started_at",
            "candidate_message_ids_json",
            "uncertain_reason",
        } <= columns
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(queue_jobs)")}
        assert "uq_queue_jobs_message_route" in indexes

    # Reversibility: downgrade removes only the additive fields.
    command.downgrade(alembic_config(), BASE_REVISION)
    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT title FROM sources").fetchone()[0] == "Legacy channel"
        assert conn.execute("SELECT published_message_ids_json FROM queue_jobs").fetchone()[0] == "[7]"
        columns = {row[1] for row in conn.execute("PRAGMA table_info(queue_jobs)")}
        assert "publish_attempt_id" not in columns


def test_duplicate_history_rows_are_preserved_when_unique_guard_is_skipped(tmp_path, monkeypatch):
    db = tmp_path / "duplicates.db"
    _use_db(monkeypatch, db)
    command.upgrade(alembic_config(), BASE_REVISION)
    _insert_legacy_rows(db)
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            """INSERT INTO queue_jobs (
                   message_id, route_id, destination_id, priority, status, attempts,
                   max_attempts, next_attempt_at, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (1, 1, 2, 0, "pending", 0, 5, _now(), _now(), _now()),
        )
        conn.commit()

    prepare_and_upgrade(allow_existing_change=True)

    engine = create_engine(_url(db))
    try:
        names = {item["name"] for item in inspect(engine).get_indexes("queue_jobs") if item.get("name")}
    finally:
        engine.dispose()
    assert "uq_queue_jobs_message_route" not in names
    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM queue_jobs").fetchone()[0] == 2
