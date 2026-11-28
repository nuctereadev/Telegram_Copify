"""Add priority fields to destinations and routes.

Revision ID: a1b2c3d4e5f6
Revises: f5a6b7c8d9e0
Create Date: 2026-11-28 24:00:00.000000
"""
from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa


revision = "a1b2c3d4e5f6"
down_revision = "f5a6b7c8d9e0"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    for table in ("destinations", "routes"):
        existing = _columns(table)
        if "priority" not in existing:
            op.add_column(table, sa.Column("priority", sa.Integer(), nullable=False, server_default="0"))
            logger.info("added %s column priority", table)


def downgrade() -> None:
    for table in ("destinations", "routes"):
        existing = _columns(table)
        if "priority" in existing:
            with op.batch_alter_table(table) as batch_op:
                batch_op.drop_column("priority")