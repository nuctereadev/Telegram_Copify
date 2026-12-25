"""Processing pipeline: filters -> ad detection -> queue/review.

Every collected message flows through this pipeline exactly once. The
pipeline is idempotent-friendly: it refuses to process messages whose
status has already moved past 'collected'.
"""
from __future__ import annotations

from datetime import timedelta
import json
from collections.abc import Sequence
from typing import Any, Callable

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.events import emit
from app.logging_config import get_logger
from app.models import AdDetection, Destination, Message, QueueJob, Review, Route, Source, utcnow
from app.processing.ad_detector import Detection, build_detector
from app.processing.duplicates import content_hash, text_hash
from app.processing.filters import FilterContext, FilterEngine
from app.processing.text_processor import remap_entities_after_edit
from app.repositories import (
    ActivityRepository,
    AdRepository,
    FilterRuleRepository,
    MessageRepository,
    QueueJobRepository,
    ReviewRepository,
    SettingsRepository,
)

logger = get_logger(__name__)

_TERMINAL_MESSAGE_STATUSES = {"published", "rejected"}


def _known_identities(session: Session) -> set[str]:
    identities: set[str] = set()
    for source in session.scalars(select(Source)).all():
        if source.username:
            identities.add(source.username.lstrip("@").lower())
    for destination in session.scalars(select(Destination)).all():
        chat = destination.chat_id.strip()
        if chat.startswith("@"):
            identities.add(chat.lstrip("@").lower())
    return identities


def build_engine(session: Session, thresholds: dict | None = None):
    """Assemble a fully configured AdDetector from database state."""
    settings = SettingsRepository(session)
    ads = AdRepository(session)
    keywords = [
        {"keyword": k.keyword, "weight": k.weight, "kind": k.kind} for k in ads.keywords()
    ]
    return build_detector(
        keywords=keywords,
        whitelist_domains=ads.domains("whitelist"),
        blacklist_domains=ads.domains("blacklist"),
        whitelist_usernames=ads.usernames("whitelist"),
        blacklist_usernames=ads.usernames("blacklist"),
        score_weights=settings.get("ad.score_weights", {}),
        thresholds=thresholds or settings.get("ad.thresholds", {"review": 35, "reject": 60}),
        known_identities=_known_identities(session),
    )


def _filter_context(
    session: Session,
    message: Message,
    destination_id: int | None = None,
    route_id: int | None = None,
) -> FilterContext:
    """Build the filter context, optionally scoped to a route/destination.

    Global and source rules are message-level and are checked once before
    ad detection. Destination/route rules need the concrete IDs, which are
    only known while iterating routes in :func:`_create_jobs`.
    """
    return FilterContext(
        text=message.text,
        entities=json.loads(message.entities_json) if message.entities_json else None,
        buttons=json.loads(message.buttons_json) if message.buttons_json else None,
        media_kinds=[m.kind for m in message.media_items],
        content_type=message.content_type,
        source_id=message.source_id,
        destination_id=destination_id,
        route_id=route_id,
    )


def _route_filter_reason(session: Session, message: Message, route: Route) -> str | None:
    """Return the first destination/route filter rejection reason, if any.

    ``include_global=False`` is deliberate: global and source rules were
    already applied to the message as a whole. Re-applying them here would
    turn a message-level rejection into a per-route skip and change existing
    behavior.
    """
    rules_repo = FilterRuleRepository(session)
    rules = list(rules_repo.active_for("destination", route.destination_id, include_global=False))
    rules += list(rules_repo.active_for("route", route.id, include_global=False))
    if not rules:
        return None
    result = FilterEngine(rules).check(
        _filter_context(session, message, destination_id=route.destination_id, route_id=route.id)
    )
    return None if result.allowed else result.reason


def _decision_for_score(score: int, thresholds: dict) -> str:
    review_t = int(thresholds.get("review", 35))
    reject_t = int(thresholds.get("reject", 60))
    if score >= reject_t:
        return "reject"
    if score >= review_t:
        return "review"
    return "accept"


def _thresholds_for_route(session: Session, route: Route) -> dict:
    if route.ad_thresholds_json:
        try:
            return json.loads(route.ad_thresholds_json)
        except (ValueError, TypeError):
            pass
    return SettingsRepository(session).get("ad.thresholds", {"review": 35, "reject": 60})


def _create_job_once(
    session: Session,
    jobs_repo: QueueJobRepository,
    existing_jobs: dict[int, QueueJob],
    message: Message,
    route: Route,
    **kwargs: Any,
) -> QueueJob | None:
    """Create a job, tolerating a concurrent insert for the same route."""
    payload = {
        "message_id": message.id,
        "route_id": route.id,
        "destination_id": route.destination_id,
        "priority": (route.source.priority if route.source else 0) + (route.priority or 0) + (route.destination.priority or 0),
        **kwargs,
    }
    try:
        with session.begin_nested():
            job = jobs_repo.create(**payload)
        existing_jobs[route.id] = job
        return job
    except IntegrityError:
        job = session.scalar(
            select(QueueJob).where(
                QueueJob.message_id == message.id, QueueJob.route_id == route.id
            )
        )
        existing_jobs[route.id] = job
        return job


def _create_jobs(
    session: Session,
    message: Message,
    decision_fn: Callable[[dict], str],
) -> tuple[int, int, list[dict]]:
    """Reconcile queue jobs with the active routes.

    At most one job exists for each ``(message_id, route_id)``. Returns the
    number of publishable jobs, pending jobs, and per-route decisions.
    """
    jobs_repo = QueueJobRepository(session)
    routes = session.scalars(
        select(Route)
        .join(Destination)
        .where(Route.source_id == message.source_id, Route.is_active.is_(True), Destination.is_active.is_(True))
    ).all()
    existing_jobs = {
        job.route_id: job
        for job in session.scalars(select(QueueJob).where(QueueJob.message_id == message.id)).all()
    }
    created = 0
    pending = 0
    decisions: list[dict] = []
    for route in routes:
        # Destination/route filters are evaluated here because only this loop
        # knows which concrete destination and route a job would target.
        filter_reason = _route_filter_reason(session, message, route)
        if filter_reason:
            decisions.append(
                {
                    "route_id": route.id,
                    "destination_id": route.destination_id,
                    "decision": "filtered",
                    "reason": filter_reason,
                }
            )
            ActivityRepository(session).log(
                "route_filtered",
                {"message_id": message.id, "route_id": route.id, "destination_id": route.destination_id, "reason": filter_reason},
            )
            emit("route_filtered", {"message_id": message.id, "route_id": route.id, "reason": filter_reason})
            continue

        # Smart duplicate detection (destination-aware)
        settings = SettingsRepository(session)
        if settings.get("dedupe.smart_enabled", True):
            min_consec = int(settings.get("dedupe.min_consecutive", 5))
            threshold = float(settings.get("dedupe.similarity_threshold", 0.75))
            min_len = int(settings.get("dedupe.min_length", 8))
            # Check recent messages already queued/published to this destination
            from app.processing.duplicates import is_duplicate
            recent_msgs = session.scalars(
                select(Message)
                .join(QueueJob, QueueJob.message_id == Message.id)
                .where(
                    QueueJob.destination_id == route.destination_id,
                    Message.id != message.id,
                )
                .order_by(Message.id.desc())
                .limit(50)
            ).all()
            dup_found = False
            for rm in recent_msgs:
                is_dup, sim, consec = is_duplicate(
                    message.text, rm.text,
                    min_consecutive=min_consec,
                    similarity_threshold=threshold,
                    min_length=min_len,
                )
                if is_dup:
                    dup_found = True
                    # Record duplicate detection
                    from app.models import DuplicateDetection
                    session.add(DuplicateDetection(
                        original_message_id=rm.id,
                        duplicate_message_id=message.id,
                        destination_id=route.destination_id,
                        similarity=sim,
                        consecutive_match=consec,
                        action="skipped",
                    ))
                    break
            if dup_found:
                decisions.append(
                    {
                        "route_id": route.id,
                        "destination_id": route.destination_id,
                        "decision": "duplicate",
                        "reason": "smart_duplicate",
                    }
                )
                emit("duplicate_detected", {"message_id": message.id, "destination_id": route.destination_id})
                continue
        thresholds = _thresholds_for_route(session, route)
        decision = decision_fn(thresholds)
        decisions.append({"route_id": route.id, "destination_id": route.destination_id, "decision": decision})
        job = existing_jobs.get(route.id)

        if decision == "reject":
            if job is None:
                _create_job_once(
                    session,
                    jobs_repo,
                    existing_jobs,
                    message,
                    route,
                    status="rejected",
                    error="rejected by advertisement detection",
                    error_type="ad_rejected",
                )
            continue
        if decision == "review":
            if job is None:
                _create_job_once(
                    session,
                    jobs_repo,
                    existing_jobs,
                    message,
                    route,
                    status="review",
                )
            _ensure_pending_review(session, message.id)
            continue

        # Human approval / accepted detection: reuse this route's job rather
        # than creating a second one during a later pass.
        if job is None:
            delay_seconds = (route.publish_delay_seconds or 0) + (route.destination.publish_delay_seconds or 0)
            scheduled = utcnow() + timedelta(seconds=max(0, delay_seconds))
            new_job = _create_job_once(
                session,
                jobs_repo,
                existing_jobs,
                message,
                route,
                status="pending",
                next_attempt_at=scheduled,
                scheduled_at=scheduled,
            )
            if new_job is not None:
                created += 1
                pending += 1
        elif job.status in ("pending", "processing"):
            created += 1
            if job.status == "pending":
                pending += 1
        elif job.status in ("rejected", "review", "dead", "failed", "cancelled"):
            # An explicit approval resurrects the existing job in place.
            jobs_repo.requeue(job.id, refresh_max_attempts=False)
            created += 1
            pending += 1
        # published / needs_confirm are intentionally left untouched.
    return created, pending, decisions


def _no_jobs_reason(decisions: list[dict], fallback: str) -> str:
    """Describe why no job was created; prefer a concrete filter reason."""
    filtered = [d for d in decisions if d.get("decision") == "filtered"]
    non_reject = [d for d in decisions if d.get("decision") != "reject"]
    if filtered and non_reject and all(d.get("decision") == "filtered" for d in non_reject):
        return f"filter: {filtered[0].get('reason', 'route filtered')}"
    return fallback


def _ensure_pending_review(session: Session, message_id: int, note: str | None = None) -> Review:
    """Return the single pending review for a message, creating it if needed."""
    review = session.scalar(
        select(Review).where(Review.message_id == message_id, Review.decision == "pending")
    )
    if review is not None:
        return review
    review = Review(message_id=message_id, decision="pending", note=note)
    session.add(review)
    session.flush()
    ActivityRepository(session).log("review_created", {"message_id": message_id})
    emit("review_created", {"message_id": message_id})
    return review


def _close_pending_reviews(
    session: Session,
    message_id: int,
    decision: str,
    reviewed_by: str | None = None,
    note: str | None = None,
) -> None:
    """Resolve any other pending reviews so a message cannot appear twice."""
    pending = session.scalars(
        select(Review).where(Review.message_id == message_id, Review.decision == "pending")
    ).all()
    for review in pending:
        review.decision = decision
        review.reviewed_by = reviewed_by
        review.note = note


def _sync_message_status(session: Session, message: Message) -> None:
    jobs = message.jobs
    if not jobs:
        if message.status in _TERMINAL_MESSAGE_STATUSES:
            return
        message.status = "review" if session.scalar(
            select(Review).where(Review.message_id == message.id, Review.decision == "pending")
        ) else "collected"
        return
    statuses = {job.status for job in jobs}
    if statuses <= {"published", "rejected", "cancelled"}:
        message.status = "published" if "published" in statuses else "rejected"
    elif statuses <= {"dead", "failed", "rejected", "cancelled"} and not statuses & {"published"}:
        message.status = "failed"
    elif statuses & {"pending", "processing"}:
        message.status = "queued"
    elif statuses & {"review"}:
        message.status = "review"
    else:
        message.status = "queued"
    message.processed_at = utcnow()


def _record_rejection(session: Session, message: Message, reason: str, kind: str = "rejected") -> None:
    message.status = "rejected"
    message.reject_reason = reason
    message.processed_at = utcnow()
    source = session.get(Source, message.source_id)
    if source is not None:
        source.rejected_count = (source.rejected_count or 0) + 1
    ActivityRepository(session).log(kind, {"message_id": message.id, "reason": reason})
    emit("message_rejected", {"message_id": message.id, "reason": reason})


def simulate_message(session: Session, message_id: int) -> dict:
    """Run the full processing pipeline in memory without publishing."""
    message = session.get(Message, message_id)
    if message is None:
        return {"error": "message not found"}
    from app.processing.ad_detector import build_detector
    from app.repositories import AdKeywordRepository, DomainListRepository, UsernameListRepository, SettingsRepository

    settings = SettingsRepository(session)
    keywords = AdKeywordRepository(session).all_active()
    domains = DomainListRepository(session).all_active()
    usernames = UsernameListRepository(session).all_active()
    detector = build_detector(
        keywords=[{"phrase": k.phrase, "weight": k.weight, "match_type": k.match_type} for k in keywords],
        whitelist_domains=[d.domain for d in domains if d.list_type == "whitelist"],
        blacklist_domains=[d.domain for d in domains if d.list_type == "blacklist"],
        whitelist_usernames=[u.username for u in usernames if u.list_type == "whitelist"],
        blacklist_usernames=[u.username for u in usernames if u.list_type == "blacklist"],
        score_weights=settings.get("ad.score_weights", {}),
        thresholds=settings.get("ad.thresholds", {"review": 35, "reject": 60}),
        known_identities=_known_identities(session),
    )
    result = detector.analyze(message.text or "", [])
    routes = session.scalars(select(Route).where(Route.source_id == message.source_id, Route.is_active.is_(True))).all()
    route_decisions = []
    for route in routes:
        thr = _thresholds_for_route(session, route)
        decision = _decision_for_score(result.score, thr)
        route_decisions.append({"route_id": route.id, "decision": decision, "thresholds": thr})
    return {
        "message_id": message.id,
        "ad_score": result.score,
        "ad_decision": result.decision,
        "ad_reasons": [r.as_dict() if hasattr(r, "as_dict") else str(r) for r in result.reasons],
        "route_decisions": route_decisions,
        "original_text": message.text or "",
    }


def process_collected_message(session: Session, message_id: int) -> str:
    """Run the full pipeline for a collected message. Returns the final status."""
    message = session.get(Message, message_id)
    if message is None:
        return "missing"
    if message.status != "collected":
        logger.debug("message %s already processed (status=%s)", message_id, message.status)
        return message.status

    settings = SettingsRepository(session)

    # 1. Content filters (global + per-source).
    rules = FilterRuleRepository(session).active_for("source", message.source_id, include_global=True)
    filter_result = FilterEngine(rules).check(_filter_context(session, message))
    if not filter_result.allowed:
        _record_rejection(session, message, f"filter: {filter_result.reason}", "message_filtered")
        session.flush()
        return "rejected"

    # Keyword-removal rules rewrite the text instead of dropping the message.
    new_text = getattr(filter_result, "modified_text", None)
    if new_text is not None and new_text != message.text:
        entities = json.loads(message.entities_json) if message.entities_json else None
        remapped = remap_entities_after_edit(message.text, entities, new_text) if entities else None
        media_items = [
            {"kind": item.kind, **json.loads(item.attributes_json or "{}")}
            for item in message.media_items
        ]
        message.text = new_text
        message.entities_json = json.dumps(remapped) if remapped else None
        message.content_hash = content_hash(message.content_type, new_text, media_items)
        message.normalized_text_hash = text_hash(new_text)
        ActivityRepository(session).log("text_redacted", {"message_id": message.id})
        emit("message_updated", {"message_id": message.id, "redacted": True})
        session.flush()

    # 2. Cross-source duplicate detection (optional).
    if settings.get("dedupe.cross_source", False):
        hash_value = text_hash(message.text)
        if hash_value:
            similar = MessageRepository(session).find_similar_text_hash(hash_value, exclude_source_id=message.source_id)
            if similar is not None:
                _record_rejection(session, message, "cross_source_duplicate", "message_duplicate")
                session.flush()
                return "rejected"

    # 3. Advertisement detection (global thresholds).
    detector = build_engine(session)
    detection: Detection = detector.analyze(
        text=message.text or "",
        entities=json.loads(message.entities_json) if message.entities_json else None,
        buttons=json.loads(message.buttons_json) if message.buttons_json else None,
        media_count=len(message.media_items),
    )
    AdRepository(session).create_detection(message.id, detection.score, detection.reasons, detection.decision)
    logger.info(
        "ad detection message=%s score=%s decision=%s",
        message.id,
        detection.score,
        detection.decision,
        extra={"reasons": detection.reasons[:5]},
    )

    if detection.decision == "reject":
        reason = f"ad_rejected (score={detection.score})"
        _record_rejection(session, message, reason, "ad_rejected")
        session.flush()
        return "rejected"

    if detection.decision == "review":
        message.status = "review"
        message.processed_at = utcnow()
        _ensure_pending_review(session, message.id)
        session.flush()
        return "review"

    # 4. Enqueue jobs for all active routes, honoring per-route thresholds.
    def decision_fn(thresholds: dict) -> str:
        return _decision_for_score(detection.score, thresholds)

    created, _pending, decisions = _create_jobs(session, message, decision_fn)
    if created == 0:
        has_review = any(d["decision"] == "review" for d in decisions)
        if has_review:
            message.status = "review"
            message.processed_at = utcnow()
        elif any(d["decision"] == "filtered" for d in decisions):
            _record_rejection(
                session,
                message,
                _no_jobs_reason(decisions, f"ad_rejected_by_route (score={detection.score})"),
                "message_filtered",
            )
        elif decisions and all(d["decision"] == "duplicate" for d in decisions):
            _record_rejection(session, message, "duplicate: smart_duplicate", "message_duplicate")
        elif decisions:
            _record_rejection(session, message, f"ad_rejected_by_route (score={detection.score})", "ad_rejected")
        else:
            _record_rejection(session, message, "no_active_route", "no_route")
        session.flush()
        return message.status

    message.status = "queued"
    message.processed_at = utcnow()
    ActivityRepository(session).log("message_queued", {"message_id": message.id, "jobs": created})
    emit("message_queued", {"message_id": message.id, "jobs": created})
    session.flush()
    return "queued"


def approve_review(session: Session, review_id: int, admin_username: str, note: str | None = None) -> str:
    result = session.execute(
        update(Review)
        .where(Review.id == review_id, Review.decision == "pending")
        .values(decision="approved")
    )
    if result.rowcount != 1:
        return "not_found"
    review = session.get(Review, review_id)
    message = session.get(Message, review.message_id) if review is not None else None
    if message is None:
        return "not_found"
    review.reviewed_by = admin_username
    review.note = note
    _close_pending_reviews(session, message.id, "approved", admin_username, note)

    def decision_fn(thresholds: dict) -> str:
        # Human approval overrides the detection score.
        return "accept"

    created, _pending, decisions = _create_jobs(session, message, decision_fn)
    if created == 0:
        message.status = "rejected"
        message.reject_reason = _no_jobs_reason(decisions, "review_rejected_no_route")
    else:
        message.status = "queued"
    message.processed_at = utcnow()
    ActivityRepository(session).log(
        "review_approved", {"review_id": review_id, "message_id": message.id, "by": admin_username}
    )
    emit("review_updated", {"message_id": message.id, "decision": "approved"})
    session.flush()
    return message.status


def reject_review(session: Session, review_id: int, admin_username: str, note: str | None = None) -> str:
    result = session.execute(
        update(Review)
        .where(Review.id == review_id, Review.decision == "pending")
        .values(decision="rejected", reviewed_by=admin_username, note=note)
    )
    if result.rowcount != 1:
        return "not_found"
    review = session.get(Review, review_id)
    if review is None:
        return "not_found"
    _close_pending_reviews(session, review.message_id, "rejected", admin_username, note)
    message = session.get(Message, review.message_id)
    if message is not None:
        _record_rejection(session, message, "rejected_in_review", "review_rejected")
    ActivityRepository(session).log(
        "review_rejected", {"review_id": review_id, "message_id": review.message_id, "by": admin_username}
    )
    emit("review_updated", {"message_id": review.message_id, "decision": "rejected"})
    session.flush()
    return "rejected"


def approve_review_with_edit(
    session: Session,
    review_id: int,
    admin_username: str,
    new_text: str,
    note: str | None = None,
) -> str:
    """Edit a reviewed post's text, re-run detection on the new text, then approve."""
    review = session.get(Review, review_id)
    if review is None or review.decision != "pending":
        return "not_found"
    message = session.get(Message, review.message_id)
    if message is None:
        return "not_found"

    old_text = message.text
    old_entities = json.loads(message.entities_json) if message.entities_json else None
    new_entities = remap_entities_after_edit(old_text, old_entities, new_text)

    message.text = new_text
    message.entities_json = json.dumps(new_entities, ensure_ascii=False)

    detector = build_engine(session)
    detection = detector.analyze(
        text=new_text,
        entities=new_entities,
        buttons=json.loads(message.buttons_json) if message.buttons_json else None,
        media_count=len(message.media_items),
    )
    AdRepository(session).create_detection(message.id, detection.score, detection.reasons, detection.decision)
    review.decision = "edited"
    review.reviewed_by = admin_username
    review.note = note or "edited then approved"
    _close_pending_reviews(session, message.id, "edited", admin_username, review.note)

    if detection.decision != "accept":
        # Only text that passes detection may be published after an edit.
        _record_rejection(
            session,
            message,
            f"ad_rejected_after_edit (score={detection.score}, decision={detection.decision})",
            "ad_rejected",
        )
        session.flush()
        return "rejected"

    def decision_fn(thresholds: dict) -> str:
        # Editing + approving is an explicit human decision; per-route
        # thresholds must not create a second pending review or a new job.
        return "accept"

    created, _pending, _decisions = _create_jobs(session, message, decision_fn)
    message.status = "queued" if created else "rejected"
    if created == 0:
        message.reject_reason = _no_jobs_reason(_decisions, "no_active_route")
    message.processed_at = utcnow()
    ActivityRepository(session).log(
        "review_edited", {"review_id": review_id, "message_id": message.id, "by": admin_username}
    )
    emit("review_updated", {"message_id": message.id, "decision": "edited"})
    session.flush()
    return message.status


def learn_rule_from_review(
    session: Session,
    review_id: int,
    rule: str,  # keyword | domain | username
    value: str,
    list_type: str = "blacklist",
) -> str:
    """Turn a review decision into a reusable detection rule."""
    from app.models import AdKeyword, DomainListEntry, UsernameListEntry

    review = session.get(Review, review_id)
    if review is None:
        return "not_found"
    if rule == "keyword":
        if session.scalar(select(AdKeyword).where(AdKeyword.keyword == value)) is None:
            session.add(AdKeyword(keyword=value, weight=15, kind="keyword", is_active=True))
    elif rule == "domain":
        entry = session.scalar(
            select(DomainListEntry).where(DomainListEntry.domain == value, DomainListEntry.list_type == list_type)
        )
        if entry is None:
            session.add(DomainListEntry(domain=value, list_type=list_type, is_active=True))
    elif rule == "username":
        entry = session.scalar(
            select(UsernameListEntry).where(UsernameListEntry.username == value, UsernameListEntry.list_type == list_type)
        )
        if entry is None:
            session.add(UsernameListEntry(username=value, list_type=list_type, is_active=True))
    else:
        return "unknown_rule"
    review.learned_rule_json = json.dumps({"rule": rule, "value": value, "list_type": list_type})
    ActivityRepository(session).log("rule_learned", {"review_id": review_id, "rule": rule, "value": value})
    session.flush()
    return "ok"


def confirm_manual_publish(session: Session, job_id: int, message_ids: Sequence[int]) -> str:
    """Operator confirms an uncertain Telegram publish with its message IDs."""
    job = session.get(QueueJob, job_id) if isinstance(job_id, int) else None
    if job is None:
        return "not_found"
    if job.status != "needs_confirm":
        return "invalid_state"
    ids = [int(value) for value in message_ids if int(value) > 0]
    if not ids:
        return "missing_ids"
    QueueJobRepository(session).confirm_published(job.id, ids)
    message = session.get(Message, job.message_id)
    if message is not None:
        message.status = "published"
        message.published_at = utcnow()
    ActivityRepository(session).log("publish_confirmed_manually", {"job_id": job.id, "message_ids": ids})
    emit("job_updated", {"job_id": job.id, "status": "published"})
    session.flush()
    return "ok"


def reject_manual_publish(session: Session, job_id: int) -> str:
    """Operator verifies the message was not published; retry is now allowed."""
    job = session.get(QueueJob, job_id) if isinstance(job_id, int) else None
    if job is None:
        return "not_found"
    if job.status != "needs_confirm":
        return "invalid_state"
    QueueJobRepository(session).requeue(job.id)
    message = session.get(Message, job.message_id)
    if message is not None:
        message.status = "queued"
        message.processed_at = utcnow()
    ActivityRepository(session).log("publish_uncertain_rejected", {"job_id": job.id})
    emit("job_updated", {"job_id": job.id, "status": "pending"})
    session.flush()
    return "ok"


def requeue_dead_job(session: Session, job_id: int) -> str:
    job = session.get(QueueJob, job_id) if isinstance(job_id, int) else None
    if job is None:
        return "not_found"
    if job.status == "needs_confirm":
        # Uncertain sends must never be requeued by the ordinary Retry button.
        return "manual_confirm_required"
    QueueJobRepository(session).requeue(job.id)
    message = session.get(Message, job.message_id)
    if message is not None:
        message.status = "queued"
        message.processed_at = utcnow()
    ActivityRepository(session).log("job_requeued", {"job_id": job.id})
    emit("job_updated", {"job_id": job.id, "status": "pending"})
    session.flush()
    return "ok"


def cancel_job(session: Session, job_id: int) -> str:
    job = session.get(QueueJob, job_id) if isinstance(job_id, int) else None
    if job is None:
        return "not_found"
    if job.status in ("published",):
        return "already_published"
    job.status = "cancelled"
    _sync_message_status(session, job.message)
    ActivityRepository(session).log("job_cancelled", {"job_id": job.id})
    emit("job_updated", {"job_id": job.id, "status": "cancelled"})
    session.flush()
    return "ok"


__all__ = [
    "process_collected_message",
    "approve_review",
    "reject_review",
    "approve_review_with_edit",
    "learn_rule_from_review",
    "confirm_manual_publish",
    "reject_manual_publish",
    "requeue_dead_job",
    "cancel_job",
    "build_engine",
    "AdDetection",
]
