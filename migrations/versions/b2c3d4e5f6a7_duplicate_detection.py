"""Add duplicate detection history table.

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-11-28 25:00:00.000000
"""
from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa


revision = "b2c3d4e5f6a7"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    op.create_table(
        "duplicate_detections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("original_message_id", sa.Integer(), sa.ForeignKey("messages.id", ondelete="SET NULL"), nullable=True),
        sa.Column("duplicate_message_id", sa.Integer(), sa.ForeignKey("messages.id", ondelete="SET NULL"), nullable=True),
        sa.Column("destination_id", sa.Integer(), sa.ForeignKey("destinations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("similarity", sa.Float(), nullable=False, server_default="0"),
        sa.Column("consecutive_match", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("action", sa.String(length=32), nullable=False, server_default="skipped"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_duplicate_detections_created_at", "duplicate_detections", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_duplicate_detections_created_at", table_name="duplicate_detections")
    op.drop_table("duplicate_detections")