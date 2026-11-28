"""Queue semantics: claims, backoff, dead-letter, sweeper, rate limiting."""
from datetime import timedelta

from sqlalchemy import select

from app.models import Destination, QueueJob, Route, Source, utcnow
from app.queue.rate_limiter import RateLimiter, WindowLimiter
from app.repositories import QueueJobRepository
from tests.conftest import make_destination, make_message, make_route, make_source


def _job(session, message, **kwargs):
    destination_id = kwargs.pop("destination_id", None)
    route_id = kwargs.pop("route_id", None)
    if destination_id is None:
        destination = session.scalar(select(Destination).limit(1))
        destination_id = (destination.id if destination else make_destination(session).id)
    if route_id is None:
        source = session.get(Source, message.source_id)
        destination = session.get(Destination, destination_id)
        route = session.scalar(
            select(Route).where(Route.source_id == source.id, Route.destination_id == destination_id)
        )
        route_id = route.id if route else make_route(session, source, destination).id
    job = QueueJob(
        message_id=message.id,
        route_id=route_id,
        destination_id=destination_id,
        status=kwargs.pop("status", "pending"),
        next_attempt_at=kwargs.pop("next_attempt_at", utcnow()),
        **kwargs,
    )
    session.add(job)
    session.flush()
    return job


def test_claim_orders_by_priority(session):
    source = make_source(session)
    destination_low = make_destination(session, chat_id="@dest-low")
    destination_high = make_destination(session, chat_id="@dest-high")
    route_low = make_route(session, source, destination_low)
    route_high = make_route(session, source, destination_high)
    message = make_message(session, source)
    low = _job(session, message, route_id=route_low.id, destination_id=destination_low.id, priority=1)
    high = _job(session, message, route_id=route_high.id, destination_id=destination_high.id, priority=10)
    session.commit()
    repo = QueueJobRepository(session)
    claimed = repo.claim_next("w1")
    assert claimed.id == high.id
    claimed2 = repo.claim_next("w1")
    assert claimed2.id == low.id
    assert repo.claim_next("w1") is None


def test_claim_respects_next_attempt_and_schedule(session):
    source = make_source(session)
    destination_future = make_destination(session, chat_id="@dest-future")
    destination_scheduled = make_destination(session, chat_id="@dest-scheduled")
    route_future = make_route(session, source, destination_future)
    route_scheduled = make_route(session, source, destination_scheduled)
    message = make_message(session, source)
    future = _job(
        session,
        message,
        route_id=route_future.id,
        destination_id=destination_future.id,
        next_attempt_at=utcnow() + timedelta(hours=1),
    )
    scheduled = _job(
        session,
        message,
        route_id=route_scheduled.id,
        destination_id=destination_scheduled.id,
        scheduled_at=utcnow() + timedelta(hours=2),
    )
    session.commit()
    repo = QueueJobRepository(session)
    assert repo.claim_next("w1") is None
    future.next_attempt_at = utcnow()
    scheduled.scheduled_at = utcnow() - timedelta(minutes=1)
    session.commit()
    claimed = repo.claim_next("w1")
    assert claimed is not None


def test_fail_backoff_and_dead_letter(session):
    source = make_source(session)
    message = make_message(session, source)
    job = _job(session, message)
    session.commit()
    repo = QueueJobRepository(session)

    status = repo.fail(job.id, "boom", error_type="api_retryable", retry_in=timedelta(seconds=30))
    session.commit()
    assert status == "pending"
    assert job.attempts == 1
    assert job.next_attempt_at > utcnow()
    assert job.error == "boom"

    # A fatal API error dead-letters immediately without rewriting the policy.
    original_max_attempts = job.max_attempts
    status = repo.fail(job.id, "boom again", error_type="api_fatal", fatal=True)
    session.commit()
    assert status == "dead"
    assert job.status == "dead"
    assert job.attempts == 2
    assert job.max_attempts == original_max_attempts


def test_requeue_resets_job(session):
    source = make_source(session)
    message = make_message(session, source)
    job = _job(session, message, status="dead", attempts=7, error="old")
    session.commit()
    repo = QueueJobRepository(session)
    repo.requeue(job.id)
    session.commit()
    assert job.status == "pending"
    assert job.attempts == 0
    assert job.error is None


def test_stale_processing_sweep(session):
    source = make_source(session)
    message = make_message(session, source)
    job = _job(session, message, status="processing")
    job.updated_at = utcnow() - timedelta(hours=2)
    session.commit()
    stale = QueueJobRepository(session).stale_processing(timedelta(minutes=15))
    assert any(j.id == job.id for j in stale)


def test_complete_records_published_ids(session):
    source = make_source(session)
    message = make_message(session, source)
    job = _job(session, message)
    session.commit()
    QueueJobRepository(session).complete(job.id, [101, 102])
    session.commit()
    job = session.get(QueueJob, job.id)
    assert job.status == "published"
    assert job.published_message_ids_json == "[101, 102]"
    assert job.published_at is not None


# ---- rate limiting ---------------------------------------------------------
def test_window_limiter_basic():
    limiter = WindowLimiter(max_posts=2, window_seconds=60)
    assert limiter.delay_until_allowed(now=0) == 0
    limiter.record(now=0)
    limiter.record(now=1)
    # Third post must wait until the first timestamp expires.
    delay = limiter.delay_until_allowed(now=2)
    assert delay == 58


def test_window_limiter_expiry_frees_slot():
    limiter = WindowLimiter(max_posts=1, window_seconds=60)
    limiter.record(now=0)
    assert limiter.delay_until_allowed(now=61) == 0


def test_rate_limiter_combines_global_and_destination():
    global_settings = {"max_posts": 2, "window_seconds": 3600}
    limiter = RateLimiter(
        global_settings=lambda: global_settings,
        destination_limits=lambda dest_id: (1, 3600),
    )
    assert limiter.delay_until_allowed(1) == 0
    limiter.acquire(1, extra_delay=0)
    # Global has room but destination limit (1/hour) now blocks.
    assert limiter.delay_until_allowed(1) > 0
    # A different destination is still allowed.
    assert limiter.delay_until_allowed(2) == 0


def test_rate_limiter_no_limit_when_zero():
    limiter = RateLimiter(
        global_settings=lambda: {"max_posts": 60, "window_seconds": 3600},
        destination_limits=lambda dest_id: (0, 3600),  # 0 = unlimited
    )
    assert limiter.delay_until_allowed(1) == 0
