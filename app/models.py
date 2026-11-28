"""ORM models for the full application schema.

String status fields are used instead of native enums to keep migrations
portable across SQLite and PostgreSQL.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from flask_login import UserMixin
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """DateTime that always round-trips as timezone-aware UTC.

    SQLite stores datetimes without timezone info, so plain DateTime columns
    come back naive and crash when compared to utcnow() in Python.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is not None and value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is not None:
            return value.replace(tzinfo=timezone.utc)
        return value


class Base(DeclarativeBase):
    pass


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    peer_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    title: Mapped[str] = mapped_column(String(512), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    connection_status: Mapped[str] = mapped_column(String(32), default="unknown")
    connection_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    monitor_interval: Mapped[int] = mapped_column(Integer, default=60)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    last_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    collected_count: Mapped[int] = mapped_column(Integer, default=0)
    published_count: Mapped[int] = mapped_column(Integer, default=0)
    rejected_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow
    )

    routes: Mapped[list["Route"]] = relationship(back_populates="source")


class Destination(Base):
    __tablename__ = "destinations"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[str] = mapped_column(String(255), unique=True)
    name: Mapped[str] = mapped_column(String(512), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    footer_template: Mapped[str | None] = mapped_column(Text, nullable=True)
    publish_delay_seconds: Mapped[int] = mapped_column(Integer, default=0)
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_intensity: Mapped[int] = mapped_column(Integer, default=0)
    ai_style: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    publish_window_start_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    publish_window_end_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    allowed_weekdays: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rate_limit_max: Mapped[int] = mapped_column(Integer, default=20)
    rate_limit_window_seconds: Mapped[int] = mapped_column(Integer, default=3600)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow
    )

    routes: Mapped[list["Route"]] = relationship(back_populates="destination")


class Route(Base):
    __tablename__ = "routes"
    __table_args__ = (UniqueConstraint("source_id", "destination_id", name="uq_route_pair"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"))
    destination_id: Mapped[int] = mapped_column(ForeignKey("destinations.id", ondelete="CASCADE"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    ad_thresholds_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    publish_delay_seconds: Mapped[int] = mapped_column(Integer, default=0)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_intensity: Mapped[int] = mapped_column(Integer, default=0)
    ai_style: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    source: Mapped[Source] = relationship(back_populates="routes")
    destination: Mapped[Destination] = relationship(back_populates="routes")


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("source_id", "source_message_id", name="uq_source_message"),
        Index("ix_messages_status", "status"),
        Index("ix_messages_media_group", "source_id", "media_group_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"))
    source_message_id: Mapped[int] = mapped_column(BigInteger)
    media_group_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    album_parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    content_type: Mapped[str] = mapped_column(String(32), default="text")
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    entities_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    buttons_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    normalized_text_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="collected")
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    collected_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    media_items: Mapped[list["MediaItem"]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )
    jobs: Mapped[list["QueueJob"]] = relationship(back_populates="message")


class MediaItem(Base):
    __tablename__ = "media_items"
    __table_args__ = (UniqueConstraint("message_id", "position", name="uq_media_position"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(32))
    attributes_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    message: Mapped[Message] = relationship(back_populates="media_items")


class QueueJob(Base):
    __tablename__ = "queue_jobs"
    __table_args__ = (
        Index("ix_jobs_claim", "status", "next_attempt_at", "priority"),
        UniqueConstraint("message_id", "route_id", name="uq_queue_jobs_message_route"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    route_id: Mapped[int] = mapped_column(ForeignKey("routes.id", ondelete="CASCADE"))
    destination_id: Mapped[int] = mapped_column(ForeignKey("destinations.id", ondelete="CASCADE"))
    priority: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_attempt_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    scheduled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_message_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # Durable publish-attempt state. ``publish_attempt_id`` is written before
    # Telegram is called; the result is journaled on disk before the DB commit.
    publish_attempt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    publish_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempt_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    candidate_message_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    uncertain_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow
    )

    message: Mapped[Message] = relationship(back_populates="jobs")
    route: Mapped[Route] = relationship()
    destination: Mapped[Destination] = relationship()


class AdDetection(Base):
    __tablename__ = "ad_detections"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    score: Mapped[int] = mapped_column(Integer, default=0)
    reasons_json: Mapped[str] = mapped_column(Text, default="[]")
    decision: Mapped[str] = mapped_column(String(16), default="accept")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class Review(Base):
    __tablename__ = "reviews"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    queue_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("queue_jobs.id", ondelete="SET NULL"), nullable=True
    )
    decision: Mapped[str] = mapped_column(String(16), default="pending")  # pending/approved/rejected/edited
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    learned_rule_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class AdKeyword(Base):
    __tablename__ = "ad_keywords"

    id: Mapped[int] = mapped_column(primary_key=True)
    keyword: Mapped[str] = mapped_column(String(255), unique=True)
    weight: Mapped[int] = mapped_column(Integer, default=15)
    kind: Mapped[str] = mapped_column(String(16), default="keyword")  # keyword/label/cta/excluded
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class DomainListEntry(Base):
    __tablename__ = "domain_lists"
    __table_args__ = (UniqueConstraint("domain", "list_type", name="uq_domain_list"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(512))
    list_type: Mapped[str] = mapped_column(String(16))  # whitelist/blacklist
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class UsernameListEntry(Base):
    __tablename__ = "username_lists"
    __table_args__ = (UniqueConstraint("username", "list_type", name="uq_username_list"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(255))
    list_type: Mapped[str] = mapped_column(String(16))  # whitelist/blacklist
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class FilterRule(Base):
    __tablename__ = "filter_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    scope: Mapped[str] = mapped_column(String(16), default="global")  # global/source/destination/route
    scope_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_type: Mapped[str] = mapped_column(String(64))
    value_json: Mapped[str] = mapped_column(Text, default="{}")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class ReplacementRule(Base):
    __tablename__ = "replacement_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Legacy columns remain authoritative for source/replacement text so old
    # rows keep working after the additive migration.
    scope: Mapped[str] = mapped_column(String(16), default="global")  # global/source/destination/route
    scope_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_identifier: Mapped[str] = mapped_column(String(512))
    destination_identifier: Mapped[str] = mapped_column(String(512))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    # Additive text-replacement fields. Existing rows default to the legacy
    # identifier behavior via the runtime migration.
    name: Mapped[str] = mapped_column(String(255), default="", server_default="")
    operation: Mapped[str] = mapped_column(String(32), default="replace", server_default="replace")
    match_type: Mapped[str] = mapped_column(String(16), default="identifier", server_default="identifier")
    priority: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    case_sensitive: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    section_start: Mapped[str | None] = mapped_column(Text, nullable=True)
    section_end: Mapped[str | None] = mapped_column(Text, nullable=True)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, default="null")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow
    )


class Admin(Base, UserMixin):
    __tablename__ = "admins"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class DuplicateDetection(Base):
    __tablename__ = "duplicate_detections"

    id: Mapped[int] = mapped_column(primary_key=True)
    original_message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"), nullable=True)
    duplicate_message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"), nullable=True)
    destination_id: Mapped[int | None] = mapped_column(ForeignKey("destinations.id", ondelete="SET NULL"), nullable=True)
    similarity: Mapped[float] = mapped_column(default=0.0)
    consecutive_match: Mapped[int] = mapped_column(Integer, default=0)
    action: Mapped[str] = mapped_column(String(32), default="skipped")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(255), default="system")
    action: Mapped[str] = mapped_column(String(128))
    target_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)


class ApiError(Base):
    __tablename__ = "api_errors"

    id: Mapped[int] = mapped_column(primary_key=True)
    context: Mapped[str] = mapped_column(String(128), default="")
    error_type: Mapped[str] = mapped_column(String(64), default="")
    message: Mapped[str] = mapped_column(Text, default="")
    details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)


class ActivityLog(Base):
    __tablename__ = "activity_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), default="")
    details_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)


class PublishingLog(Base):
    __tablename__ = "publishing_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    queue_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("queue_jobs.id", ondelete="SET NULL"), nullable=True
    )
    destination_id: Mapped[int | None] = mapped_column(
        ForeignKey("destinations.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default="success")
    details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)
