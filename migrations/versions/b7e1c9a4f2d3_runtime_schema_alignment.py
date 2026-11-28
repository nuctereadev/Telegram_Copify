"""Align the baseline revision with current ORM models.

Revision ID: b7e1c9a4f2d3
Revises: c83031523328
Create Date: 2026-11-28 18:00:00.000000

The original baseline was generated before T-002/T-017. Runtime used to add
these columns with idempotent ``ALTER TABLE`` calls at startup; this revision
moves that work into Alembic so there is one schema authority. Every operation
checks the live schema first, so it is safe on both a legacy unversioned DB and
a fresh DB upgraded from the baseline. No rows are deleted.
"""
from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa


revision = "b7e1c9a4f2d3"
down_revision = "c83031523328"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

QUEUE_COLUMNS = {
    "publish_attempt_id": lambda: sa.Column("publish_attempt_id", sa.String(length=64), nullable=True),
    "publish_state": lambda: sa.Column("publish_state", sa.String(length=32), nullable=True),
    "attempt_started_at": lambda: sa.Column("attempt_started_at", sa.DateTime(timezone=True), nullable=True),
    "candidate_message_ids_json": lambda: sa.Column("candidate_message_ids_json", sa.Text(), nullable=True),
    "uncertain_reason": lambda: sa.Column("uncertain_reason", sa.Text(), nullable=True),
}

REPLACEMENT_COLUMNS = {
    "name": lambda: sa.Column("name", sa.String(length=255), nullable=False, server_default=""),
    "operation": lambda: sa.Column("operation", sa.String(length=32), nullable=False, server_default="replace"),
    "match_type": lambda: sa.Column("match_type", sa.String(length=16), nullable=False, server_default="identifier"),
    "priority": lambda: sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
    "case_sensitive": lambda: sa.Column("case_sensitive", sa.Boolean(), nullable=False, server_default="0"),
    "section_start": lambda: sa.Column("section_start", sa.Text(), nullable=True),
    "section_end": lambda: sa.Column("section_end", sa.Text(), nullable=True),
}

UNIQUE_INDEX = "uq_queue_jobs_message_route"


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def _indexes(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    names = {item["name"] for item in inspector.get_indexes(table_name) if item.get("name")}
    names.update(
        item["name"]
        for item in inspector.get_unique_constraints(table_name)
        if item.get("name")
    )
    return names


def upgrade() -> None:
    existing = _columns("queue_jobs")
    for name, column_factory in QUEUE_COLUMNS.items():
        if name not in existing:
            op.add_column("queue_jobs", column_factory())
            logger.info("added queue_jobs column %s", name)

    existing = _columns("replacement_rules")
    for name, column_factory in REPLACEMENT_COLUMNS.items():
        if name not in existing:
            op.add_column("replacement_rules", column_factory())
            logger.info("added replacement_rules column %s", name)
    op.execute(
        "UPDATE replacement_rules SET match_type='identifier' "
        "WHERE match_type IS NULL OR match_type=''"
    )

    if UNIQUE_INDEX not in _indexes("queue_jobs"):
        duplicates = op.get_bind().execute(
            sa.text(
                "SELECT COUNT(*) FROM (SELECT message_id, route_id FROM queue_jobs "
                "GROUP BY message_id, route_id HAVING COUNT(*) > 1)"
            )
        ).scalar_one()
        if duplicates:
            logger.warning(
                "queue_jobs has %s duplicate (message_id, route_id) groups; "
                "unique guard skipped to preserve historical data",
                duplicates,
            )
        else:
            op.create_index(
                UNIQUE_INDEX,
                "queue_jobs",
                ["message_id", "route_id"],
                unique=True,
            )
            logger.info("added queue_jobs unique index %s", UNIQUE_INDEX)


def downgrade() -> None:
    """Remove additive fields only; core rows and legacy columns stay intact.

    Dropping these columns necessarily discards data stored only in them, so
    take a backup before downgrading. The batch mode rebuilds SQLite tables
    instead of issuing an unsupported ``ALTER TABLE DROP COLUMN``.
    """
    if UNIQUE_INDEX in _indexes("queue_jobs"):
        op.drop_index(UNIQUE_INDEX, table_name="queue_jobs")

    existing = _columns("queue_jobs")
    removable = [name for name in reversed(QUEUE_COLUMNS) if name in existing]
    if removable:
        with op.batch_alter_table("queue_jobs") as batch_op:
            for name in removable:
                batch_op.drop_column(name)

    existing = _columns("replacement_rules")
    removable = [name for name in reversed(REPLACEMENT_COLUMNS) if name in existing]
    if removable:
        with op.batch_alter_table("replacement_rules") as batch_op:
            for name in removable:
                batch_op.drop_column(name)
