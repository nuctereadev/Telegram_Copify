"""Add destination publishing windows and allowed weekdays.

Revision ID: d3e4f5a6b7c8
Revises: c1a2b3d4e5f6
Create Date: 2026-11-28 21:00:00.000000
"""
from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa


revision = "d3e4f5a6b7c8"
down_revision = "c1a2b3d4e5f6"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    existing = _columns("destinations")
    additions = {
        "publish_window_start_minute": sa.Column("publish_window_start_minute", sa.Integer(), nullable=True),
        "publish_window_end_minute": sa.Column("publish_window_end_minute", sa.Integer(), nullable=True),
        "allowed_weekdays": sa.Column("allowed_weekdays", sa.String(length=32), nullable=True),
    }
    for name, column in additions.items():
        if name not in existing:
            op.add_column("destinations", column)
            logger.info("added destinations column %s", name)


def downgrade() -> None:
    existing = _columns("destinations")
    removable = [name for name in ("publish_window_start_minute", "publish_window_end_minute", "allowed_weekdays") if name in existing]
    if removable:
        with op.batch_alter_table("destinations") as batch_op:
            for name in removable:
                batch_op.drop_column(name)