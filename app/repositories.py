"""Repository layer.

All database access goes through repositories so the storage backend can be
swapped (SQLite -> PostgreSQL) without touching business logic. Repositories
accept an existing SQLAlchemy session for composability inside transactions.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Generic, Iterable, Sequence, TypeVar

from sqlalchemy import Select, and_, delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.models import (
    ActivityLog,
    AdDetection,
    AuditLog,
    AdKeyword,
    Admin,
    ApiError,
    Destination,
    DomainListEntry,
    FilterRule,
    MediaItem,
    Message,
    PublishingLog,
    QueueJob,
    ReplacementRule,
    Review,
    Route,
    Setting,
    Source,
    UsernameListEntry,
    utcnow,
)

T = TypeVar("T")

_json_columns = ("entities_json", "buttons_json", "attributes_json", "value_json", "details_json")


class BaseRepository(Generic[T]):
    model: type[T]

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, id_: int) -> T | None:
        return self.session.get(self.model, id_)

    def all(self) -> Sequence[T]:
        return self.session.scalars(select(self.model)).all()

    def delete(self, entity: T) -> None:
        self.session.delete(entity)


class SourceRepository(BaseRepository[Source]):
    model = Source

    def list_active(self) -> Sequence[Source]:
        return self.session.scalars(
            select(Source).where(Source.is_active.is_(True)).order_by(Source.priority.desc(), Source.id)
        ).all()

    def find_by_username(self, username: str) -> Source | None:
        return self.session.scalar(
            select(Source).where(func.lower(Source.username) == username.strip().lower().lstrip("@"))
        )

    def create(self, **kwargs: Any) -> Source:
        source = Source(**kwargs)
        self.session.add(source)
        self.session.flush()
        return source


class DestinationRepository(BaseRepository[Destination]):
    model = Destination

    def list_active(self) -> Sequence[Destination]:
        return self.session.scalars(
            select(Destination).where(Destination.is_active.is_(True)).order_by(Destination.id)
        ).all()

    def find_by_chat_id(self, chat_id: str) -> Destination | None:
        return self.session.scalar(select(Destination).where(Destination.chat_id == chat_id))

    def create(self, **kwargs: Any) -> Destination:
        destination = Destination(**kwargs)
        self.session.add(destination)
        self.session.flush()
        return destination


class RouteRepository(BaseRepository[Route]):
    model = Route

    def for_source(self, source_id: int) -> Sequence[Route]:
        return self.session.scalars(
            select(Route)
            .where(Route.source_id == source_id, Route.is_active.is_(True))
            .join(Route.destination)
            .where(Destination.is_active.is_(True))
        ).all()

    def create(self, **kwargs: Any) -> Route:
        route = Route(**kwargs)
        self.session.add(route)
        self.session.flush()
        return route


class MessageRepository(BaseRepository[Message]):
    model = Message

    def exists(self, source_id: int, source_message_id: int) -> bool:
        return (
            self.session.scalar(
                select(func.count(Message.id)).where(
                    Message.source_id == source_id,
                    Message.source_message_id == source_message_id,
                )
            )
            or 0
        ) > 0

    def create(self, **kwargs: Any) -> Message:
        message = Message(**kwargs)
        self.session.add(message)
        self.session.flush()
        return message

    def by_status(self, status: str, limit: int = 100) -> Sequence[Message]:
        return self.session.scalars(
            select(Message).where(Message.status == status).order_by(Message.id.desc()).limit(limit)
        ).all()

    def group_members(self, source_id: int, media_group_id: int) -> Sequence[Message]:
        return self.session.scalars(
            select(Message)
            .where(Message.source_id == source_id, Message.media_group_id == media_group_id)
            .order_by(Message.source_message_id)
        ).all()

    def unfinished_groups(self, grace: timedelta) -> Sequence[tuple[int, int]]:
        """(source_id, media_group_id) pairs whose oldest member is old enough to finalize."""
        cutoff = utcnow() - grace
        return self.session.execute(
            select(Message.source_id, Message.media_group_id)
            .where(
                Message.media_group_id.is_not(None),
                Message.album_parent_id.is_(None),
                Message.collected_at <= cutoff,
            )
            .group_by(Message.source_id, Message.media_group_id)
            .order_by(func.min(Message.source_message_id))
        ).all()

    def find_similar_text_hash(self, text_hash: str, exclude_source_id: int | None = None) -> Message | None:
        stmt: Select = select(Message).where(
            Message.normalized_text_hash == text_hash, Message.status.in_(["queued", "published"])
        )
        if exclude_source_id is not None:
            stmt = stmt.where(Message.source_id != exclude_source_id)
        return self.session.scalar(stmt.limit(1))

    def set_status(self, message_id: int, status: str, **extra: Any) -> None:
        self.session.execute(update(Message).where(Message.id == message_id).values(status=status, **extra))


class QueueJobRepository(BaseRepository[QueueJob]):
    model = QueueJob

    def create(self, **kwargs: Any) -> QueueJob:
        # The UI setting is a policy for *new* work. Existing rows keep the
        # value they were created with until an operator explicitly requeues.
        if kwargs.get("max_attempts") is None:
            kwargs["max_attempts"] = SettingsRepository(self.session).max_attempts()
        job = QueueJob(**kwargs)
        self.session.add(job)
        self.session.flush()
        return job

    def counts(self) -> dict[str, int]:
        rows = self.session.execute(
            select(QueueJob.status, func.count(QueueJob.id)).group_by(QueueJob.status)
        ).all()
        counts = {status: 0 for status in ("pending", "processing", "published", "rejected", "failed", "dead", "cancelled", "review", "needs_confirm")}
        counts.update({status: count for status, count in rows})
        return counts

    def claim_next(self, worker_id: str) -> QueueJob | None:
        """Claim the highest-priority due job.

        Two-phase claim: select a candidate, then conditionally flip its
        status with `WHERE status = 'pending'`. The rowcount tells us whether
        another worker got there first, which makes this safe across threads.
        """
        now = utcnow()
        self.session.rollback()  # drop any open read transaction first
        job = self.session.scalar(
            select(QueueJob)
            .where(
                QueueJob.status == "pending",
                QueueJob.next_attempt_at <= now,
                (QueueJob.scheduled_at.is_(None)) | (QueueJob.scheduled_at <= now),
            )
            .order_by(QueueJob.priority.desc(), QueueJob.id.asc())
            .limit(1)
        )
        if job is None:
            self.session.rollback()
            return None
        result = self.session.execute(
            update(QueueJob)
            .where(QueueJob.id == job.id, QueueJob.status == "pending")
            .values(status="processing", updated_at=now)
        )
        if result.rowcount == 0:
            self.session.rollback()  # claimed by another worker
            return None
        self.session.commit()
        self.session.refresh(job)
        return job

    def due_jobs(self, limit: int = 50) -> Sequence[QueueJob]:
        now = utcnow()
        return self.session.scalars(
            select(QueueJob)
            .where(
                QueueJob.status == "pending",
                QueueJob.next_attempt_at <= now,
                (QueueJob.scheduled_at.is_(None)) | (QueueJob.scheduled_at <= now),
            )
            .order_by(QueueJob.priority.desc(), QueueJob.id.asc())
            .limit(limit)
        ).all()

    def mark_processing(self, job_id: int) -> None:
        self.session.execute(
            update(QueueJob)
            .where(QueueJob.id == job_id, QueueJob.status == "pending")
            .values(status="processing")
        )

    def complete(self, job_id: int, published_ids: Sequence[int]) -> None:
        job = self.session.get(QueueJob, job_id)
        if job is None:
            return
        job.status = "published"
        job.publish_state = "confirmed"
        job.published_message_ids_json = json.dumps(list(published_ids))
        job.published_at = utcnow()
        job.error = None
        job.error_type = None
        job.candidate_message_ids_json = None
        job.uncertain_reason = None
        job.updated_at = utcnow()
        self.session.flush()

    @staticmethod
    def _clear_attempt(job: QueueJob) -> None:
        job.publish_attempt_id = None
        job.publish_state = None
        job.attempt_started_at = None
        job.candidate_message_ids_json = None
        job.uncertain_reason = None

    def begin_attempt(self, job_id: int, token: str, state: str = "in_flight") -> None:
        """Persist the attempt token before any Telegram call is made."""
        job = self.session.get(QueueJob, job_id)
        if job is None:
            return
        job.status = "processing"
        job.publish_attempt_id = token
        job.publish_state = state
        job.attempt_started_at = utcnow()
        job.candidate_message_ids_json = None
        job.uncertain_reason = None
        job.updated_at = utcnow()
        self.session.flush()

    def set_in_flight(self, job_id: int, token: str) -> None:
        """Mark that the Telegram call is about to start for an owned attempt."""
        self.session.execute(
            update(QueueJob)
            .where(
                QueueJob.id == job_id,
                QueueJob.publish_attempt_id == token,
                QueueJob.publish_state == "preparing",
            )
            .values(publish_state="in_flight", updated_at=utcnow())
        )

    def mark_uncertain(
        self,
        job_id: int,
        reason: str,
        message_ids: Sequence[int] | None = None,
    ) -> None:
        """Move a possibly-sent job out of the automatic retry path."""
        job = self.session.get(QueueJob, job_id)
        if job is None:
            return
        job.status = "needs_confirm"
        job.publish_state = "uncertain"
        job.candidate_message_ids_json = (
            json.dumps([int(value) for value in message_ids]) if message_ids else None
        )
        job.uncertain_reason = reason[:1000]
        job.error = reason[:1000]
        job.error_type = "uncertain_send"
        job.next_attempt_at = utcnow() + timedelta(days=3650)
        job.updated_at = utcnow()
        self.session.flush()

    def confirm_published(self, job_id: int, published_ids: Sequence[int]) -> None:
        """Manual operator confirmation for an uncertain publish."""
        self.complete(job_id, published_ids)

    def _complete_values(self, published_ids: Sequence[int]) -> dict[str, Any]:
        return {
            "status": "published",
            "publish_state": "confirmed",
            "published_message_ids_json": json.dumps([int(value) for value in published_ids]),
            "published_at": utcnow(),
            "error": None,
            "error_type": None,
            "candidate_message_ids_json": None,
            "uncertain_reason": None,
            "updated_at": utcnow(),
        }

    def confirm_published_if_attempt(
        self, job_id: int, token: str, published_ids: Sequence[int]
    ) -> bool:
        """Compare-and-swap completion keyed by the original attempt token."""
        result = self.session.execute(
            update(QueueJob)
            .where(
                QueueJob.id == job_id,
                QueueJob.publish_attempt_id == token,
                QueueJob.publish_state == "in_flight",
            )
            .values(**self._complete_values(published_ids))
        )
        return result.rowcount == 1

    def mark_uncertain_if_attempt(
        self, job_id: int, token: str, reason: str, message_ids: Sequence[int] | None = None
    ) -> bool:
        """Compare-and-swap uncertain state keyed by the attempt token."""
        result = self.session.execute(
            update(QueueJob)
            .where(
                QueueJob.id == job_id,
                QueueJob.publish_attempt_id == token,
                QueueJob.publish_state == "in_flight",
            )
            .values(
                status="needs_confirm",
                publish_state="uncertain",
                candidate_message_ids_json=(
                    json.dumps([int(value) for value in message_ids]) if message_ids else None
                ),
                uncertain_reason=reason[:1000],
                error=reason[:1000],
                error_type="uncertain_send",
                next_attempt_at=utcnow() + timedelta(days=3650),
                updated_at=utcnow(),
            )
        )
        return result.rowcount == 1

    def fail(
        self,
        job_id: int,
        error: str,
        error_type: str = "error",
        retry_in: timedelta | None = None,
        fatal: bool = False,
    ) -> str:
        """Record a failure. Returns the new status (pending/dead).

        Temporary errors consume an attempt and retry up to the job's stored
        ``max_attempts``. Fatal errors dead-letter immediately without mutating
        that stored policy.
        """
        job = self.session.get(QueueJob, job_id)
        if job is None:
            return "dead"
        self._clear_attempt(job)
        job.attempts += 1
        job.error = error
        job.error_type = error_type
        if fatal or job.attempts >= job.max_attempts:
            job.status = "dead"
            self.session.flush()
            return "dead"
        if retry_in is None:
            retry_in = timedelta(seconds=min(60 * (2 ** (job.attempts - 1)), 3600))
        job.next_attempt_at = utcnow() + retry_in
        job.status = "pending"
        self.session.flush()
        return "pending"

    def set_status(self, job_id: int, status: str) -> None:
        self.session.execute(update(QueueJob).where(QueueJob.id == job_id).values(status=status))

    def requeue(self, job_id: int, refresh_max_attempts: bool = True) -> None:
        """Explicitly retry a job, optionally refreshing the current policy."""
        job = self.session.get(QueueJob, job_id)
        if job is None:
            return
        self._clear_attempt(job)
        job.status = "pending"
        job.next_attempt_at = utcnow()
        job.attempts = 0
        job.error = None
        job.error_type = None
        if refresh_max_attempts:
            job.max_attempts = SettingsRepository(self.session).max_attempts()
        self.session.flush()

    def in_flight_jobs(self) -> Sequence[QueueJob]:
        """Jobs whose Telegram publish result was never durably reconciled."""
        return self.session.scalars(
            select(QueueJob).where(
                (QueueJob.publish_state == "in_flight")
                | (
                    (QueueJob.status == "processing")
                    & (QueueJob.publish_attempt_id.is_not(None))
                    & (QueueJob.publish_state.is_(None))
                )
            )
        ).all()

    def preparing_jobs(self) -> Sequence[QueueJob]:
        """Claimed jobs that have a token but never called Telegram."""
        return self.session.scalars(
            select(QueueJob).where(QueueJob.publish_state == "preparing")
        ).all()

    def stale_processing(self, timeout: timedelta) -> Sequence[QueueJob]:
        """Stale claims from before any Telegram call are safe to requeue.

        Jobs with a publish attempt token are handled by recovery instead:
        their result may already be in Telegram even if the DB is stale.
        """
        return self.session.scalars(
            select(QueueJob).where(
                QueueJob.status == "processing",
                QueueJob.publish_attempt_id.is_(None),
                QueueJob.updated_at <= utcnow() - timeout,
            )
        ).all()


class SettingsRepository:
    DEFAULTS: dict[str, Any] = {
        "ad.thresholds": {"review": 35, "reject": 60},
        "ad.score_weights": {
            "sponsored_label": 50,
            "keyword": 15,
            "multiple_links": 20,
            "affiliate_link": 30,
            "shortener_link": 15,
            "blacklisted_domain": 30,
            "promo_username": 15,
            "promo_channel_link": 10,
            "call_to_action": 20,
            "discount_pattern": 10,
            "excluded_keyword": -20,
            "informational_hint": -10,
        },
        "queue.global_rate_limit": {"max_posts": 60, "window_seconds": 3600},
        "queue.max_attempts": 5,
        "queue.publishing_enabled": True,
        "dedupe.cross_source": False,
        "dedupe.smart_enabled": True,
        "dedupe.min_consecutive": 5,
        "dedupe.similarity_threshold": 0.75,
        "dedupe.min_length": 8,
        "footer.global_template": "---\n📢 Follow: @MyChannel",
        "telegram.connected": False,
        "telegram.phone": "",
        "publisher.strategy": "copy",  # copy | reupload | auto
    }

    SHORTENER_DOMAINS = [
        "t.co", "bit.ly", "tinyurl.com", "cutt.ly", "rebrand.ly", "goo.gl", "is.gd",
        "buff.ly", "ow.ly", "shorturl.at", "rb.gy", "tiny.cc", "s.id", "zil.ink",
        "da.gd", "t.ly", "v.ht",
    ]

    DEFAULT_KEYWORDS: list[tuple[str, int, str]] = [
        # Persian promotional keywords
        ("تبلیغات", 15, "keyword"),
        ("تبلیغ", 50, "label"),
        ("اسپانسر", 50, "label"),
        ("اسپانسری", 50, "label"),
        ("حمایت مالی", 50, "label"),
        ("خرید کنید", 20, "cta"),
        ("سفارش دهید", 20, "cta"),
        ("همین حالا سفارش", 20, "cta"),
        ("تخفیف", 10, "keyword"),
        ("فروش ویژه", 15, "keyword"),
        ("ثبت سفارش", 20, "cta"),
        ("تبلیغ متقابل", 50, "label"),
        ("همکاری تبلیغاتی", 50, "label"),
        ("پست تبلیغاتی", 50, "label"),
        ("تبلیغات در کانال", 50, "label"),
        # English promotional keywords
        ("Sponsored", 50, "label"),
        ("Advertisement", 50, "label"),
        ("Advertise", 50, "label"),
        ("Promotion", 15, "keyword"),
        ("Discount", 10, "keyword"),
        ("Buy now", 20, "cta"),
        ("Order now", 20, "cta"),
        ("Special offer", 15, "keyword"),
        ("Limited time offer", 20, "cta"),
        # Informational hints that reduce false positives
        ("آموزش", 0, "excluded"),
        ("آموزشی", 0, "excluded"),
        ("مقاله", 0, "excluded"),
        ("خبر", 0, "excluded"),
        ("اطلاعیه", 0, "excluded"),
        ("راهنما", 0, "excluded"),
        ("tutorial", 0, "excluded"),
        ("guide", 0, "excluded"),
        ("news", 0, "excluded"),
        ("announcement", 0, "excluded"),
    ]

    def __init__(self, session: Session) -> None:
        self.session = session

    def seed_defaults(self) -> None:
        """Insert default settings and ad keywords on first run."""
        for key, value in self.DEFAULTS.items():
            if self.session.get(Setting, key) is None:
                self.session.add(Setting(key=key, value_json=json.dumps(value, ensure_ascii=False)))
        for keyword, weight, kind in self.DEFAULT_KEYWORDS:
            if self.session.scalar(select(AdKeyword).where(AdKeyword.keyword == keyword)) is None:
                self.session.add(AdKeyword(keyword=keyword, weight=weight, kind=kind))
        for domain in self.SHORTENER_DOMAINS:
            exists = self.session.scalar(
                select(DomainListEntry).where(
                    DomainListEntry.domain == domain, DomainListEntry.list_type == "blacklist"
                )
            )
            if exists is None:
                self.session.add(DomainListEntry(domain=domain, list_type="blacklist"))
        self.session.flush()

    def get(self, key: str, default: Any = None) -> Any:
        setting = self.session.get(Setting, key)
        if setting is None:
            return default
        return json.loads(setting.value_json)

    def max_attempts(self) -> int:
        """Return the configured retry limit, clamped to the UI's valid range."""
        try:
            value = int(self.get("queue.max_attempts", 5))
        except (TypeError, ValueError):
            return 5
        return max(1, min(20, value))

    def set(self, key: str, value: Any) -> None:
        setting = self.session.get(Setting, key)
        if setting is None:
            self.session.add(Setting(key=key, value_json=json.dumps(value, ensure_ascii=False)))
        else:
            setting.value_json = json.dumps(value, ensure_ascii=False)
            setting.updated_at = utcnow()
        self.session.flush()

    def all(self) -> dict[str, Any]:
        return {s.key: json.loads(s.value_json) for s in self.session.scalars(select(Setting)).all()}


class AdRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def keywords(self, active_only: bool = True) -> Sequence[AdKeyword]:
        stmt = select(AdKeyword).order_by(AdKeyword.kind, AdKeyword.keyword)
        if active_only:
            stmt = stmt.where(AdKeyword.is_active.is_(True))
        return self.session.scalars(stmt).all()

    def domains(self, list_type: str, active_only: bool = True) -> list[str]:
        stmt = select(DomainListEntry.domain).where(DomainListEntry.list_type == list_type)
        if active_only:
            stmt = stmt.where(DomainListEntry.is_active.is_(True))
        return list(self.session.scalars(stmt).all())

    def usernames(self, list_type: str, active_only: bool = True) -> list[str]:
        stmt = select(UsernameListEntry.username).where(UsernameListEntry.list_type == list_type)
        if active_only:
            stmt = stmt.where(UsernameListEntry.is_active.is_(True))
        return list(self.session.scalars(stmt).all())

    def create_detection(self, message_id: int, score: int, reasons: list[dict], decision: str) -> AdDetection:
        detection = AdDetection(
            message_id=message_id,
            score=score,
            reasons_json=json.dumps(reasons, ensure_ascii=False),
            decision=decision,
        )
        self.session.add(detection)
        self.session.flush()
        return detection


class FilterRuleRepository(BaseRepository[FilterRule]):
    model = FilterRule

    def active_for(self, scope: str, scope_id: int | None = None, include_global: bool = True) -> Sequence[FilterRule]:
        conditions = [FilterRule.is_active.is_(True), FilterRule.scope == scope]
        if scope_id is not None:
            conditions.append(FilterRule.scope_id == scope_id)
        rules = list(self.session.scalars(select(FilterRule).where(*conditions)).all())
        if include_global and scope != "global":
            rules += list(
                self.session.scalars(
                    select(FilterRule).where(FilterRule.is_active.is_(True), FilterRule.scope == "global")
                ).all()
            )
        return rules


class ReplacementRuleRepository(BaseRepository[ReplacementRule]):
    model = ReplacementRule

    def active_for_scope(self, scope: str, scope_id: int | None = None) -> Sequence[ReplacementRule]:
        conditions = [ReplacementRule.is_active.is_(True), ReplacementRule.scope == scope]
        if scope_id is not None:
            conditions.append(ReplacementRule.scope_id == scope_id)
        return self.session.scalars(
            select(ReplacementRule)
            .where(*conditions)
            .order_by(ReplacementRule.priority, ReplacementRule.id)
        ).all()

    def active_for_context(
        self,
        source_id: int | None = None,
        destination_id: int | None = None,
        route_id: int | None = None,
    ) -> Sequence[ReplacementRule]:
        """Active rules for one publish context, in execution order.

        Global rules are always included. Scoped rules match their own entity
        id; no fuzzy or cross-scope matching is performed.
        """
        clauses = [and_(ReplacementRule.scope == "global", ReplacementRule.scope_id.is_(None))]
        if source_id is not None:
            clauses.append(
                and_(ReplacementRule.scope == "source", ReplacementRule.scope_id == source_id)
            )
        if destination_id is not None:
            clauses.append(
                and_(ReplacementRule.scope == "destination", ReplacementRule.scope_id == destination_id)
            )
        if route_id is not None:
            clauses.append(
                and_(ReplacementRule.scope == "route", ReplacementRule.scope_id == route_id)
            )
        return self.session.scalars(
            select(ReplacementRule)
            .where(ReplacementRule.is_active.is_(True), or_(*clauses))
            .order_by(ReplacementRule.priority, ReplacementRule.id)
        ).all()


class ReviewRepository(BaseRepository[Review]):
    model = Review

    def open_reviews(self) -> Sequence[Review]:
        return self.session.scalars(
            select(Review).where(Review.decision == "pending").order_by(Review.id.desc())
        ).all()

    def for_message(self, message_id: int) -> Review | None:
        return self.session.scalar(
            select(Review).where(Review.message_id == message_id).order_by(Review.id.desc()).limit(1)
        )


class AdminRepository(BaseRepository[Admin]):
    model = Admin

    def find_by_username(self, username: str) -> Admin | None:
        return self.session.scalar(select(Admin).where(Admin.username == username))

    def count(self) -> int:
        return int(self.session.scalar(select(func.count(Admin.id))) or 0)


class ActivityRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def log(self, kind: str, details: dict[str, Any] | None = None) -> None:
        self.session.add(ActivityLog(kind=kind, details_json=json.dumps(details or {}, ensure_ascii=False)))
        self.session.flush()

    def recent(self, limit: int = 30) -> Sequence[ActivityLog]:
        return self.session.scalars(
            select(ActivityLog).order_by(ActivityLog.id.desc()).limit(limit)
        ).all()


class ApiErrorRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def log(self, context: str, error_type: str, message: str, details: dict | None = None) -> None:
        self.session.add(
            ApiError(
                context=context,
                error_type=error_type,
                message=message,
                details_json=json.dumps(details or {}, ensure_ascii=False, default=str),
            )
        )
        self.session.flush()

    def recent(self, limit: int = 50) -> Sequence[ApiError]:
        return self.session.scalars(select(ApiError).order_by(ApiError.id.desc()).limit(limit)).all()


class PublishingLogRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def log(self, action: str, status: str, queue_job_id: int | None = None, destination_id: int | None = None, details: dict | None = None) -> None:
        self.session.add(
            PublishingLog(
                queue_job_id=queue_job_id,
                destination_id=destination_id,
                action=action,
                status=status,
                details_json=json.dumps(details or {}, ensure_ascii=False, default=str),
            )
        )
        self.session.flush()

    def recent(self, limit: int = 50) -> Sequence[PublishingLog]:
        return self.session.scalars(
            select(PublishingLog).order_by(PublishingLog.id.desc()).limit(limit)
        ).all()


class MediaItemRepository(BaseRepository[MediaItem]):
    model = MediaItem

    def add(self, message_id: int, position: int, kind: str, attributes: dict) -> None:
        self.session.add(
            MediaItem(
                message_id=message_id,
                position=position,
                kind=kind,
                attributes_json=json.dumps(attributes, ensure_ascii=False),
            )
        )


def delete_detached(session: Session, entities: Iterable[Any]) -> None:
    for entity in entities:
        session.delete(entity)
    session.flush()


def cleanup_orphan_jobs(session: Session) -> None:
    """Safety sweep: release stale processing jobs after a crash/restart."""
    jobs = QueueJobRepository(session).stale_processing(timedelta(minutes=15))
    for job in jobs:
        job.status = "pending"
        job.next_attempt_at = utcnow()
    session.flush()


class AuditRepository(BaseRepository[AuditLog]):
    model = AuditLog

    def log(
        self,
        action: str,
        actor: str = "system",
        target_type: str | None = None,
        target_id: str | None = None,
        details: dict | None = None,
    ) -> AuditLog:
        import json

        row = AuditLog(
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details_json=json.dumps(details or {}, ensure_ascii=False),
        )
        self.session.add(row)
        self.session.flush()
        return row
