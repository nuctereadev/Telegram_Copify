"""Add AI rewriting settings to destinations and routes.

Revision ID: f5a6b7c8d9e0
Revises: e4f5a6b7c8d9
Create Date: 2026-11-28 23:00:00.000000
"""
from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa


revision = "f5a6b7c8d9e0"
down_revision = "e4f5a6b7c8d9"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")


def _columns(table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    for table in ("destinations", "routes"):
        existing = _columns(table)
        additions = {
            "ai_enabled": sa.Column("ai_enabled", sa.Boolean(), nullable=False, server_default="0"),
            "ai_intensity": sa.Column("ai_intensity", sa.Integer(), nullable=False, server_default="0"),
            "ai_style": sa.Column("ai_style", sa.String(length=64), nullable=True),
            "ai_instructions": sa.Column("ai_instructions", sa.Text(), nullable=True),
        }
        for name, column in additions.items():
            if name not in existing:
                op.add_column(table, column)
                logger.info("added %s column %s", table, name)


def downgrade() -> None:
    for table in ("destinations", "routes"):
        existing = _columns(table)
        removable = [name for name in ("ai_enabled", "ai_intensity", "ai_style", "ai_instructions") if name in existing]
        if removable:
            with op.batch_alter_table(table) as batch_op:
                for name in removable:
                    batch_op.drop_column(name)