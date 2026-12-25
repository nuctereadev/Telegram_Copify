"""Publisher workers: consume the persistent queue and publish to Telegram.

Publish idempotency is best-effort, not an exactly-once guarantee: the Bot API
is not transactional with the local DB. Every attempt is persisted before the
call, and a successful Telegram result is journaled to disk before the DB
commit. Restart recovery either confirms the job from that journal or moves it
to ``needs_confirm``; it never blindly republishes an uncertain send.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import call_with_db_lock_retry, session_scope
from app.events import emit
from app.logging_config import get_logger
from app.models import Destination, Message, QueueJob, Route, Source, utcnow
from app.processing.pipeline import _sync_message_status
from app.processing.text_replacement import apply_text_rules, rule_from_model
from app.processing.text_processor import ProcessedText, append_footer, normalize_markdown, strip_links
from app.processing.rewriter import rewrite_text
from app.ai.provider import AIProvider
from app.queue.publish_journal import delete as delete_publish_journal
from app.queue.publish_journal import read as read_publish_journal
from app.queue.publish_journal import records as publish_journal_records
from app.queue.publish_journal import write as write_publish_journal
from app.queue.rate_limiter import RateLimiter, RateLimiterInterrupted
from app.queue.scheduling import next_eligible_publish_time
from app.repositories import (
    ActivityRepository,
    ApiErrorRepository,
    AuditRepository,
    PublishingLogRepository,
    QueueJobRepository,
    ReplacementRuleRepository,
    SettingsRepository,
)
from app.security_utils import redact_text
from app.telegram.bot_api import (
    ApiError,
    BotApi,
    FloodWaitError,
    error_is_retryable,
    error_is_uncertain_send,
)
from app.telegram.chat_ids import normalize_chat_id
from app.telegram.publisher import DestinationUnavailableError, PublishTarget, PublishingEngine

logger = get_logger(__name__)

# Attempt tokens owned by live publisher threads. The sweeper runs in the same
# process, so this registry lets it distinguish an in-flight Telegram call from
# a crash without changing the durable journal format.
_active_attempts: dict[str, float] = {}
_active_attempts_lock = threading.Lock()


def register_active_attempt(token: str) -> None:
    with _active_attempts_lock:
        _active_attempts[token] = time.monotonic()


def unregister_active_attempt(token: str | None) -> None:
    if not token:
        return
    with _active_attempts_lock:
        _active_attempts.pop(token, None)


def active_attempts_snapshot() -> set[str]:
    with _active_attempts_lock:
        return set(_active_attempts)


def clear_active_attempts() -> None:
    with _active_attempts_lock:
        _active_attempts.clear()


def source_chat_id(source: Source) -> str:
    """Bot API chat identifier for a source: @username if public, -100<id> otherwise."""
    if source.username:
        return normalize_chat_id(source.username)
    if source.peer_id:
        return normalize_chat_id(f"-100{source.peer_id}")
    raise ValueError(f"source {source.id} has no identifier")


def build_processed_text(session: Session, message: Message, route: Route, destination: Destination) -> Any:
    """Apply scoped text rules and footers for this specific publish context."""
    settings = SettingsRepository(session)
    rules_repo = ReplacementRuleRepository(session)
    rules = [
        rule_from_model(row)
        for row in rules_repo.active_for_context(
            source_id=message.source_id,
            destination_id=destination.id,
            route_id=route.id,
        )
    ]
    entities = json.loads(message.entities_json) if message.entities_json else None
    text, entities, markdown_changed = normalize_markdown(message.text or "", entities)

    # Strip links/usernames from the RECEIVED post first, so anything the
    # admin configured (replacement rules, footers) is appended afterwards
    # and survives untouched.
    strip_changed = False
    if settings.get("processing.strip_links", False):
        link_result = strip_links(text, entities)
        if link_result.changed:
            text = link_result.text
            entities = link_result.entities
            strip_changed = True

    replacement = apply_text_rules(text, entities, rules)
    footer = destination.footer_template or settings.get("footer.global_template")
    source = session.get(Source, message.source_id)
    footer_result = append_footer(
        replacement.text,
        replacement.entities,
        footer_template=footer,
        context={
            "dest_name": destination.name,
            "dest_chat_id": destination.chat_id,
            "source_title": source.title if source else "",
        },
    )
    text = footer_result.text
    entities = footer_result.entities
    changed = strip_changed or markdown_changed or replacement.changed or footer_result.changed

    # AI rewriting (effective settings: route -> destination -> global)
    settings = SettingsRepository(session)
    ai_enabled = bool(getattr(route, "ai_enabled", False) or getattr(destination, "ai_enabled", False) or settings.get("ai.enabled", False))
    ai_intensity = getattr(route, "ai_intensity", 0) or getattr(destination, "ai_intensity", 0) or int(settings.get("ai.intensity", 0) or 0)
    ai_style = getattr(route, "ai_style", None) or getattr(destination, "ai_style", None) or settings.get("ai.style", "professional")
    ai_instructions = getattr(route, "ai_instructions", None) or getattr(destination, "ai_instructions", None) or settings.get("ai.instructions")
    if ai_enabled and ai_intensity > 0:
        provider = AIProvider(
            enabled=True,
            base_url=settings.get("ai.base_url"),
            api_key=settings.get("ai.api_key"),
            model=settings.get("ai.model"),
            temperature=float(settings.get("ai.temperature", 0.3) or 0.3),
            timeout_seconds=int(settings.get("ai.timeout_seconds", 30) or 30),
        )
        new_text, status = rewrite_text(
            text,
            intensity=ai_intensity,
            style=ai_style or "professional",
            instructions=ai_instructions,
            provider=provider,
            fallback_policy=str(settings.get("ai.fallback_policy", "original")),
        )
        if status == "rewritten":
            text = new_text
            changed = True
            logger.info("AI rewrote job text (intensity=%s)", ai_intensity)

    return ProcessedText(
        text=text,
        entities=entities,
        changed=changed,
        applied_replacements=[outcome.as_dict() for outcome in replacement.applied],
        errors=list(replacement.errors),
    )


class PublisherWorker(threading.Thread):
    def __init__(
        self,
        bot_api: BotApi,
        telethon_manager: Any,
        rate_limiter: RateLimiter,
        stop_event: threading.Event | None = None,
        worker_id: str | None = None,
        idle_sleep: float = 1.0,
    ) -> None:
        super().__init__(name=f"publisher-{worker_id or uuid.uuid4().hex[:6]}", daemon=True)
        self.bot = bot_api
        self.telethon = telethon_manager
        self.rate_limiter = rate_limiter
        self.stop_event = stop_event or threading.Event()
        self.worker_id = worker_id or self.name
        self.idle_sleep = idle_sleep

    def run(self) -> None:
        logger.info("publisher worker %s started", self.worker_id)
        while not self.stop_event.is_set():
            try:
                processed = call_with_db_lock_retry(
                    self._process_one,
                    description=f"publisher {self.worker_id}",
                    attempts=3,
                    base_delay=0.1,
                )
                if not processed:
                    self.stop_event.wait(timeout=self.idle_sleep)
            except Exception:
                logger.exception("publisher worker %s crashed on a job", self.worker_id)
                self.stop_event.wait(timeout=2.0)
        logger.info("publisher worker %s stopped", self.worker_id)

    def _process_one(self) -> bool:
        with session_scope() as session:
            settings = SettingsRepository(session)
            if not settings.get("queue.publishing_enabled", True):
                return False
            job = QueueJobRepository(session).claim_next(self.worker_id)
            if job is None:
                return False
            self._publish_job(session, job)
            return True

    def _publish_job(self, session: Session, job: QueueJob) -> None:
        message = session.get(Message, job.message_id)
        destination = session.get(Destination, job.destination_id)
        source = session.get(Source, message.source_id) if message else None
        jobs_repo = QueueJobRepository(session)

        if message is None or destination is None:
            jobs_repo.fail(job.id, "message or destination missing", error_type="missing_entity")
            return
        if not destination.is_active:
            jobs_repo.set_status(job.id, "cancelled")
            return

        eligible = next_eligible_publish_time(destination)
        if eligible is not None:
            job.status = "pending"
            job.next_attempt_at = eligible
            session.commit()
            logger.info("job=%s deferred by publishing window until %s", job.id, eligible.isoformat())
            return

        if message.content_type == "album":
            members = session.scalars(
                select(Message)
                .where(
                    (Message.id == message.id)
                    | (Message.album_parent_id == message.id)
                )
                .order_by(Message.source_message_id)
            ).all()
            message.album_members = members or [message]

        attempt_token = uuid.uuid4().hex
        journal_written = False
        try:
            # Own the job before any potentially long wait. ``preparing`` means
            # no Telegram call has happened, so recovery may safely requeue it.
            jobs_repo.begin_attempt(job.id, attempt_token, state="preparing")
            register_active_attempt(attempt_token)
            session.commit()

            processed = build_processed_text(session, message, job.route, destination)
            if (
                SettingsRepository(session).get("processing.strip_links", False)
                and processed.changed
                and not (processed.text or "").strip()
                and message.content_type == "text"
            ):
                # The post consisted only of links/usernames; nothing left to send.
                message.status = "filtered"
                message.reject_reason = "Post contained only links or usernames (removed by strip-links setting)"
                jobs_repo.set_status(job.id, "cancelled")
                session.commit()
                logger.info("job=%s cancelled: post contained only links", job.id)
                return
            waited = self.rate_limiter.acquire(job.destination_id, extra_delay=destination.publish_delay_seconds or 0)
            if waited > 0:
                logger.info("rate-limited job=%s waited %.1fs", job.id, waited)
            engine = PublishingEngine(self.bot, self.telethon)
            strategy = SettingsRepository(session).get("publisher.strategy", "copy")
            target = PublishTarget(
                message=message,
                destination=destination,
                source=source,
                processed=processed,
                from_chat_id=source_chat_id(source) if source else "",
                strategy=strategy,
                job_id=job.id,
                route_id=job.route_id,
            )
            logger.info(
                "publishing job=%s destination_id=%s chat_id=%s from_chat_id=%s content_type=%s",
                job.id,
                destination.id,
                normalize_chat_id(destination.chat_id),
                target.from_chat_id or "-",
                message.content_type,
            )
            # The Telegram call is now imminent: durably promote the attempt
            # before sending anything.
            jobs_repo.set_in_flight(job.id, attempt_token)
            session.commit()

            try:
                published_ids = engine.publish(target)
            except Exception as exc:
                if not error_is_uncertain_send(exc):
                    raise
                record = read_publish_journal(attempt_token)
                candidate_ids = record.get("message_ids") if record else None
                jobs_repo.mark_uncertain(job.id, redact_text(exc), candidate_ids)
                logger.warning(
                    "uncertain publish job=%s attempt=%s; manual confirmation required",
                    job.id,
                    attempt_token,
                )
                emit("job_updated", {"job_id": job.id, "status": "needs_confirm"})
                return

            # Telegram has accepted the message: journal the result before any
            # DB write so a crash or failed commit can be reconciled on restart.
            write_publish_journal(attempt_token, job.id, published_ids)
            journal_written = True
            jobs_repo.complete(job.id, published_ids)
            message.status = "published"
            message.published_at = utcnow()
            if source is not None:
                source.published_count = (source.published_count or 0) + 1
            PublishingLogRepository(session).log(
                action="publish",
                status="success",
                queue_job_id=job.id,
                destination_id=destination.id,
                details={
                    "published_ids": published_ids,
                    "strategy": strategy,
                    "replacements": processed.applied_replacements,
                },
            )
            ActivityRepository(session).log(
                "published",
                {"job_id": job.id, "destination_id": destination.id, "message_ids": published_ids},
            )
            AuditRepository(session).log(
                "publish",
                target_type="queue_job",
                target_id=str(job.id),
                details={"destination_id": destination.id, "published_ids": published_ids},
            )
            emit("job_updated", {"job_id": job.id, "status": "published", "destination_id": destination.id})
            logger.info(
                "published job=%s message=%s -> %s ids=%s",
                job.id,
                message.id,
                destination.chat_id,
                published_ids,
            )
            try:
                session.commit()
            except Exception as exc:
                session.rollback()
                logger.error(
                    "DB commit failed after Telegram success job=%s attempt=%s; "
                    "result journaled for restart recovery: %s",
                    job.id,
                    attempt_token,
                    redact_text(exc),
                )
                return
            delete_publish_journal(attempt_token)
        except RateLimiterInterrupted:
            # Shutdown during a wait: no Telegram call was made, so the job is
            # safe to requeue for the next start.
            jobs_repo.requeue(job.id)
            emit("job_updated", {"job_id": job.id, "status": "pending"})
            return
        except FloodWaitError as exc:
            self._record_error(session, job, "FloodWaitError", f"FloodWait retry in {exc.retry_after}s")
            status = jobs_repo.fail(
                job.id, redact_text(exc), error_type="flood_wait", retry_in=timedelta(seconds=exc.retry_after)
            )
            emit("job_updated", {"job_id": job.id, "status": status})
        except DestinationUnavailableError as exc:
            self._record_error(
                session,
                job,
                "DestinationUnavailableError",
                exc.description,
                method=exc.method,
                destination_id=exc.destination_id,
            )
            status = jobs_repo.fail(
                job.id,
                redact_text(exc.description),
                error_type="destination_unavailable",
                fatal=True,
            )
            emit("job_updated", {"job_id": job.id, "status": status})
        except ApiError as exc:
            self._record_error(
                session,
                job,
                f"ApiError{exc.code}",
                exc.description,
                method=exc.method,
                chat_id=exc.params.get("chat_id"),
                from_chat_id=exc.params.get("from_chat_id"),
                message_id=exc.params.get("message_id"),
            )
            if error_is_retryable(exc):
                status = jobs_repo.fail(job.id, redact_text(exc.description), error_type="api_retryable")
            else:
                status = jobs_repo.fail(
                    job.id, redact_text(exc.description), error_type="api_fatal", fatal=True
                )
            emit("job_updated", {"job_id": job.id, "status": status})
        except Exception as exc:
            if journal_written:
                # Never convert an accepted Telegram send into a retryable
                # failure. Recovery will reconcile it from the journal.
                session.rollback()
                logger.error(
                    "publish interrupted after Telegram success job=%s attempt=%s; "
                    "restart recovery will reconcile: %s",
                    job.id,
                    attempt_token,
                    redact_text(exc),
                )
                return
            self._record_error(session, job, exc.__class__.__name__, str(exc))
            status = jobs_repo.fail(job.id, redact_text(exc), error_type="exception")
            emit("job_updated", {"job_id": job.id, "status": status})
        finally:
            unregister_active_attempt(attempt_token)
            if hasattr(message, "album_members"):
                del message.album_members
            session.flush()
            if message.status in ("queued",):
                _sync_message_status(session, message)

    def _record_error(self, session: Session, job: QueueJob, error_type: str, message: str, **details: Any) -> None:
        safe_message = redact_text(message)
        ApiErrorRepository(session).log(
            context=f"job:{job.id}",
            error_type=error_type,
            message=safe_message[:1000],
            details=details,
        )
        PublishingLogRepository(session).log(
            action="publish",
            status="error",
            queue_job_id=job.id,
            destination_id=job.destination_id,
            details={"error_type": error_type, "message": safe_message[:500]},
        )
        safe_details = {
            key: value
            for key, value in details.items()
            if key in ("method", "chat_id", "from_chat_id", "message_id", "route_id", "destination_id")
        }
        logger.error(
            "publish error job=%s type=%s message=%s details=%s",
            job.id,
            error_type,
            safe_message[:300],
            safe_details,
        )


def recover_incomplete_publishes(skip_active: bool = True) -> dict[str, int]:
    """Reconcile jobs whose Telegram result was never committed to the DB.

    The startup path passes ``skip_active=False``. The periodic sweeper keeps
    the default so it never touches attempts still owned by live publishers.
    """
    stats = {
        "confirmed": 0,
        "needs_confirm": 0,
        "requeued_preparing": 0,
        "stale_journals_removed": 0,
    }
    active_tokens = active_attempts_snapshot() if skip_active else set()
    with session_scope() as session:
        repo = QueueJobRepository(session)
        processed_tokens: set[str] = set()

        for job in repo.preparing_jobs():
            token = job.publish_attempt_id or ""
            if token in active_tokens:
                processed_tokens.add(token)
                continue
            # No Telegram call happened before the in_flight transition.
            repo.requeue(job.id)
            stats["requeued_preparing"] += 1
            emit("job_updated", {"job_id": job.id, "status": "pending"})

        protected_job_ids = {
            int(row)
            for row in session.scalars(
                select(QueueJob.id).where(
                    (QueueJob.status == "needs_confirm")
                    | (QueueJob.publish_state.in_(("in_flight", "preparing", "uncertain")))
                )
            ).all()
        }

        for job in repo.in_flight_jobs():
            token = job.publish_attempt_id or ""
            if token in active_tokens:
                processed_tokens.add(token)
                continue
            record = read_publish_journal(token)
            message_ids = record.get("message_ids") if record else None
            if message_ids:
                if job.publish_state == "in_flight":
                    changed = repo.confirm_published_if_attempt(job.id, token, message_ids)
                else:  # legacy row without an explicit publish_state
                    repo.confirm_published(job.id, message_ids)
                    changed = True
                if not changed:
                    continue
                processed_tokens.add(token)
                delete_publish_journal(token)
                stats["confirmed"] += 1
                emit("job_updated", {"job_id": job.id, "status": "published"})
                logger.warning(
                    "recovered job=%s from publish journal with ids=%s; no republish performed",
                    job.id,
                    message_ids,
                )
            else:
                reason = "restarted during an in-flight publish; no Telegram result was recorded"
                if job.publish_state == "in_flight":
                    changed = repo.mark_uncertain_if_attempt(job.id, token, reason)
                else:
                    repo.mark_uncertain(job.id, reason)
                    changed = True
                if not changed:
                    continue
                processed_tokens.add(token)
                stats["needs_confirm"] += 1
                emit("job_updated", {"job_id": job.id, "status": "needs_confirm"})
                logger.warning(
                    "job=%s is uncertain after restart; manual confirmation required", job.id
                )

        for record in publish_journal_records():
            token = str(record.get("attempt_id") or "")
            if token in active_tokens or token in processed_tokens:
                continue
            try:
                job_id = int(record.get("job_id") or 0)
            except (TypeError, ValueError):
                job_id = 0
            if job_id in protected_job_ids:
                continue
            delete_publish_journal(token)
            stats["stale_journals_removed"] += 1
    return stats


class QueueSweeper(threading.Thread):
    """Periodically re-queues jobs stuck in 'processing' after a crash."""

    def __init__(self, stop_event: threading.Event | None = None, interval: int = 120) -> None:
        super().__init__(name="queue-sweeper", daemon=True)
        self.stop_event = stop_event or threading.Event()
        self.interval = interval

    def run(self) -> None:
        logger.info("queue sweeper started")
        while not self.stop_event.is_set():
            try:
                call_with_db_lock_retry(
                    self._sweep_once, description="queue sweeper", attempts=3, base_delay=0.1
                )
            except Exception:
                logger.exception("queue sweeper failed")
            self.stop_event.wait(timeout=self.interval)

    def _sweep_once(self) -> None:
        recovered = recover_incomplete_publishes()
        if recovered["confirmed"] or recovered["needs_confirm"]:
            logger.warning("publish recovery result: %s", recovered)
        with session_scope() as session:
            stale = QueueJobRepository(session).stale_processing(timedelta(minutes=15))
            for job in stale:
                # No attempt token means no Telegram call was made yet.
                logger.warning("job=%s was stuck in processing before publish; re-queued", job.id)
                job.status = "pending"
                job.next_attempt_at = utcnow()
                emit("job_updated", {"job_id": job.id, "status": "pending"})


__all__ = [
    "PublisherWorker",
    "QueueSweeper",
    "RateLimiter",
    "build_processed_text",
    "source_chat_id",
    "recover_incomplete_publishes",
]
