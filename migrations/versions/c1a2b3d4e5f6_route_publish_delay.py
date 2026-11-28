"""Add route-level publishing delay.

Revision ID: c1a2b3d4e5f6
Revises: b7e1c9a4f2d3
Create Date: 2026-11-28 20:00:00.000000
"""
from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa


revision = "c1a2b3d4e5f6"
down_revision = "b7e1c9a4f2d3"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    existing = _columns("routes")
    if "publish_delay_seconds" not in existing:
        op.add_column(
            "routes",
            sa.Column("publish_delay_seconds", sa.Integer(), nullable=False, server_default="0"),
        )
        logger.info("added routes column publish_delay_seconds")


def downgrade() -> None:
    existing = _columns("routes")
    if "publish_delay_seconds" in existing:
        with op.batch_alter_table("routes") as batch_op:
            batch_op.drop_column("publish_delay_seconds")