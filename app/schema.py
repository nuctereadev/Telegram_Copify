"""Single schema authority: Alembic.

Runtime startup no longer calls ``Base.metadata.create_all()`` for the
application schema. A fresh database is created by ``alembic upgrade head``.
An existing unversioned database is *stamped* with the historical baseline and
then upgraded, but only after an explicit confirmation flag and a verified
backup. This keeps existing rows intact and makes the upgrade reversible with
``alembic downgrade -1``.

``migrations/versions/c83031523328_initial_schema.py`` is the immutable
baseline. The revision after it owns every additive column/index that runtime
code used to apply with raw DDL.
"""
from __future__ import annotations

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import NullPool

from app.config import config
from app.models import Base
from app.schema_backup import backup_sqlite_database

BASE_REVISION = "c83031523328"
_UPGRADE_FLAG = "ALLOW_SCHEMA_UPGRADE"


class SchemaUpgradeRequired(RuntimeError):
    """An existing DB needs a confirmed, backed-up Alembic upgrade."""


def alembic_config() -> Config:
    root = Path(__file__).resolve().parents[1]
    return Config(str(root / "alembic.ini"))


def head_revision() -> str:
    heads = ScriptDirectory.from_config(alembic_config()).get_heads()
    if len(heads) != 1:  # pragma: no cover - guard against a bad future revision graph
        raise RuntimeError(f"expected one Alembic head, found {heads}")
    return heads[0]


def _engine():
    return create_engine(config.database_url, poolclass=NullPool)


def current_revision() -> str | None:
    """Return the revision stored in ``alembic_version``, or None."""
    engine = _engine()
    try:
        if not inspect(engine).has_table("alembic_version"):
            return None
        with engine.connect() as connection:
            return connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
    finally:
        engine.dispose()


def database_has_tables() -> bool:
    """True when core application tables already exist."""
    engine = _engine()
    try:
        existing = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    return bool({"settings", "sources", "queue_jobs"} & existing)


def upgrade_allowed() -> bool:
    return os.getenv(_UPGRADE_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def prepare_and_upgrade(*, allow_existing_change: bool | None = None) -> str:
    """Bring the configured DB to the Alembic head.

    Returns ``"current"`` or ``"upgraded"``. Fresh databases are safe to create
    automatically. Any change to a database that already contains tables needs
    ``allow_existing_change=True`` (runtime maps this to ``ALLOW_SCHEMA_UPGRADE``)
    and, for SQLite, a verified backup created immediately before the change.
    """
    cfg = alembic_config()
    head = head_revision()
    current = current_revision()
    if current == head:
        return "current"

    existing = database_has_tables()
    if current is None and not existing:
        command.upgrade(cfg, "head")
        return "upgraded"

    if allow_existing_change is None:
        allow_existing_change = upgrade_allowed()
    if not allow_existing_change:
        raise SchemaUpgradeRequired(
            "existing database needs an Alembic upgrade; set ALLOW_SCHEMA_UPGRADE=1 "
            "after backing up DATA_DIR and stopping the application"
        )

    if config.database_url.startswith("sqlite"):
        backup = backup_sqlite_database()
        # The path is intentionally not logged: backups can contain sensitive rows.
        if backup.stat().st_size == 0:  # pragma: no cover - verified by backup helper
            raise RuntimeError("pre-migration backup is empty")

    if current is None:
        # Legacy runtime-managed DB: stamp the original baseline without
        # creating or dropping a single table, then apply later revisions.
        command.stamp(cfg, BASE_REVISION)
        current = BASE_REVISION

    command.upgrade(cfg, "head")
    return "upgraded"


def schema_drift() -> list[str]:
    """Return human-readable differences between Alembic head and the ORM.

    This is a lightweight guard used by startup logs and tests. It compares
    table/column/index/constraint names and column nullability rather than
    dialect-specific type spellings.
    """
    engine = _engine()
    drift: list[str] = []
    try:
        inspector = inspect(engine)
        actual_tables = set(inspector.get_table_names()) - {"alembic_version"}
        expected_tables = set(Base.metadata.tables)
        for name in sorted(expected_tables - actual_tables):
            drift.append(f"missing table {name}")
        for name in sorted(actual_tables - expected_tables):
            drift.append(f"unexpected table {name}")
        for table_name in sorted(expected_tables & actual_tables):
            table = Base.metadata.tables[table_name]
            actual_columns = {item["name"]: item for item in inspector.get_columns(table_name)}
            expected_columns = {column.name: column for column in table.columns}
            for column_name in sorted(expected_columns.keys() - actual_columns.keys()):
                drift.append(f"{table_name}: missing column {column_name}")
            for column_name in sorted(actual_columns.keys() - expected_columns.keys()):
                drift.append(f"{table_name}: unexpected column {column_name}")
            for column_name in sorted(expected_columns.keys() & actual_columns.keys()):
                expected_nullable = bool(expected_columns[column_name].nullable)
                actual_nullable = bool(actual_columns[column_name]["nullable"])
                if expected_nullable != actual_nullable:
                    drift.append(
                        f"{table_name}.{column_name}: nullable {actual_nullable}, expected {expected_nullable}"
                    )
            actual_indexes = {item["name"] for item in inspector.get_indexes(table_name) if item.get("name")}
            actual_uniques = {
                item["name"]
                for item in inspector.get_unique_constraints(table_name)
                if item.get("name")
            }
            expected_indexes = {index.name for index in table.indexes if index.name}
            expected_uniques = {
                constraint.name for constraint in table.constraints if getattr(constraint, "name", None)
            }
            for name in sorted(expected_indexes - actual_indexes):
                drift.append(f"{table_name}: missing index {name}")
            for name in sorted((expected_indexes | expected_uniques) - actual_indexes - actual_uniques):
                drift.append(f"{table_name}: missing constraint {name}")
    finally:
        engine.dispose()
    return drift


__all__ = [
    "BASE_REVISION",
    "SchemaUpgradeRequired",
    "alembic_config",
    "current_revision",
    "database_has_tables",
    "head_revision",
    "prepare_and_upgrade",
    "schema_drift",
    "upgrade_allowed",
]
