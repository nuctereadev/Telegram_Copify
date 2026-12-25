"""T-002 regression tests: durable attempts, journal recovery, uncertain sends."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import respx
from sqlalchemy import create_engine, inspect, update
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import QueueJob, utcnow
from app.processing import pipeline
from app.queue.publish_journal import records as journal_records
from app.queue.worker import PublisherWorker, QueueJobRepository, RateLimiter, recover_incomplete_publishes
from app.repositories import SettingsRepository
from app.telegram.bot_api import ApiError, BotApi
from tests.conftest import make_destination, make_message, make_route, make_source

BOT = BotApi("123456:TESTBOTTOKEN", proxy=None)
API = "https://api.telegram.org/bot123456:TESTBOTTOKEN"


@pytest.fixture(autouse=True)
def clean_journal():
    for record in journal_records():
        from app.queue.publish_journal import delete

        delete(record.get("attempt_id"))
    yield
    for record in journal_records():
        from app.queue.publish_journal import delete

        delete(record.get("attempt_id"))


def _limiter() -> RateLimiter:
    return RateLimiter(
        global_settings=lambda: {"max_posts": 1000, "window_seconds": 3600},
        destination_limits=lambda _dest_id: (0, 3600),
    )


def _make_job(session):
    source = make_source(session, "testtest152dew")
    destination = make_destination(session, "@gdcopier")
    route = make_route(session, source, destination)
    message = make_message(session, source, text="idempotency test")
    job = QueueJob(
        message_id=message.id,
        route_id=route.id,
        destination_id=destination.id,
        status="pending",
        next_attempt_at=utcnow(),
    )
    session.add(job)
    session.commit()
    SettingsRepository(session).set("footer.global_template", "")
    session.commit()
    return job


def _refresh(session, job):
    session.expire_all()
    session.refresh(job)
    return job


@respx.mock
def test_successful_publish_persists_message_ids_and_clears_journal(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 55}})
    )
    job = _make_job(session)

    assert PublisherWorker(BOT, None, _limiter(), worker_id="idem-success")._process_one() is True

    job = _refresh(session, job)
    assert job.status == "published"
    assert job.published_message_ids_json == "[55]"
    assert job.publish_state == "confirmed"
    assert job.publish_attempt_id
    assert journal_records() == []
    assert len([c for c in respx.calls if "copyMessage" in str(c.request.url)]) == 1


@respx.mock
def test_crash_after_telegram_success_recovers_without_republishing(session, monkeypatch):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})
    )
    job = _make_job(session)
    original_complete = QueueJobRepository.complete

    def crashing_complete(self, job_id, published_ids):
        original_complete(self, job_id, published_ids)
        raise RuntimeError("simulated crash before DB commit")

    monkeypatch.setattr(QueueJobRepository, "complete", crashing_complete)

    PublisherWorker(BOT, None, _limiter(), worker_id="idem-crash")._process_one()

    job = _refresh(session, job)
    assert job.status == "processing"
    assert job.publish_state == "in_flight"
    assert job.publish_attempt_id
    assert len(journal_records()) == 1
    assert journal_records()[0]["message_ids"] == [77]
    assert len([c for c in respx.calls if "copyMessage" in str(c.request.url)]) == 1

    # Simulated crash is over; recovery uses the real repository method.
    monkeypatch.setattr(QueueJobRepository, "complete", original_complete)
    stats = recover_incomplete_publishes()

    assert stats["confirmed"] == 1
    job = _refresh(session, job)
    assert job.status == "published"
    assert job.published_message_ids_json == "[77]"
    assert journal_records() == []
    assert len([c for c in respx.calls if "copyMessage" in str(c.request.url)]) == 1


@respx.mock
def test_db_commit_failure_keeps_journal_and_recovers(session, monkeypatch):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 88}})
    )
    job = _make_job(session)
    original_commit = Session.commit
    original_complete = QueueJobRepository.complete

    def flaky_commit(self):
        if getattr(self, "_fail_next_publish_commit", False):
            self._fail_next_publish_commit = False
            raise RuntimeError("simulated DB commit failure")
        return original_commit(self)

    def complete_and_poison_commit(self, job_id, published_ids):
        original_complete(self, job_id, published_ids)
        self.session._fail_next_publish_commit = True

    monkeypatch.setattr(Session, "commit", flaky_commit)
    monkeypatch.setattr(QueueJobRepository, "complete", complete_and_poison_commit)

    PublisherWorker(BOT, None, _limiter(), worker_id="idem-db-fail")._process_one()

    job = _refresh(session, job)
    assert job.status == "processing"
    assert job.publish_state == "in_flight"
    assert len(journal_records()) == 1
    assert len([c for c in respx.calls if "copyMessage" in str(c.request.url)]) == 1

    monkeypatch.setattr(QueueJobRepository, "complete", original_complete)
    recover_incomplete_publishes()
    job = _refresh(session, job)
    assert job.status == "published"
    assert job.published_message_ids_json == "[88]"
    assert len([c for c in respx.calls if "copyMessage" in str(c.request.url)]) == 1


@respx.mock
def test_uncertain_network_error_requires_manual_confirmation(session, monkeypatch):
    job = _make_job(session)

    def uncertain_copy(self, *args, **kwargs):
        raise ApiError(0, "network error: simulated disconnect", "copyMessage")

    monkeypatch.setattr(BotApi, "copy_message", uncertain_copy)

    PublisherWorker(BOT, None, _limiter(), worker_id="idem-uncertain")._process_one()

    job = _refresh(session, job)
    assert job.status == "needs_confirm"
    assert job.publish_state == "uncertain"
    assert job.error_type == "uncertain_send"
    assert job.next_attempt_at > utcnow() + timedelta(days=3000)

    with SessionLocal() as stale_session:
        stale_session.execute(
            update(QueueJob)
            .where(QueueJob.id == job.id)
            .values(updated_at=utcnow() - timedelta(hours=1))
        )
        stale_session.commit()
        stale = QueueJobRepository(stale_session).stale_processing(timedelta(minutes=15))
        assert all(item.id != job.id for item in stale)

    assert pipeline.requeue_dead_job(session, job.id) == "manual_confirm_required"
    job = _refresh(session, job)
    assert job.status == "needs_confirm"


def test_error_classification_ignores_local_download_failures():
    from app.telegram.bot_api import error_is_retryable, error_is_uncertain_send

    download = ApiError(0, "media download failed (protected content or network error)", "download")
    assert error_is_uncertain_send(download) is False
    assert error_is_retryable(download) is True

    network = ApiError(0, "network error: simulated disconnect", "copyMessage")
    assert error_is_uncertain_send(network) is True
    assert error_is_retryable(network) is False


@respx.mock
def test_local_download_failure_stays_retryable_not_uncertain(session, monkeypatch):
    """A failed media download never reached Telegram, so the job must not
    demand manual confirmation (regression for job #23)."""
    job = _make_job(session)

    def download_fail(self, *args, **kwargs):
        raise ApiError(0, "media download failed (protected content or network error)", "download")

    monkeypatch.setattr(BotApi, "copy_message", download_fail)

    PublisherWorker(BOT, None, _limiter(), worker_id="idem-download")._process_one()

    job = _refresh(session, job)
    assert job.status == "pending"  # retried automatically, not dead-lettered
    assert job.publish_state != "uncertain"
    assert job.error_type != "uncertain_send"
    assert job.attempts == 1


def test_restart_without_journal_moves_in_flight_to_manual_confirm(session):
    job = _make_job(session)
    session.execute(
        update(QueueJob)
        .where(QueueJob.id == job.id)
        .values(
            status="processing",
            publish_attempt_id="token-without-result",
            publish_state="in_flight",
            attempt_started_at=utcnow() - timedelta(minutes=20),
            updated_at=utcnow() - timedelta(minutes=20),
        )
    )
    session.commit()

    stats = recover_incomplete_publishes()

    assert stats["needs_confirm"] == 1
    job = _refresh(session, job)
    assert job.status == "needs_confirm"
    assert job.publish_state == "uncertain"
    assert "no Telegram result" in (job.uncertain_reason or "")


def test_legacy_database_gets_new_columns_without_data_loss(tmp_path):
    from app.runtime import Application

    legacy_db = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{legacy_db.as_posix()}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE queue_jobs (id INTEGER PRIMARY KEY, status VARCHAR(32), error TEXT)"
        )
        connection.exec_driver_sql(
            "INSERT INTO queue_jobs (id, status, error) VALUES (1, 'published', 'historical')"
        )

    Application._ensure_publish_attempt_columns(engine)

    columns = {column["name"] for column in inspect(engine).get_columns("queue_jobs")}
    assert {
        "publish_attempt_id",
        "publish_state",
        "attempt_started_at",
        "candidate_message_ids_json",
        "uncertain_reason",
    } <= columns
    with engine.connect() as connection:
        row = connection.exec_driver_sql("SELECT status, error FROM queue_jobs WHERE id = 1").one()
    assert row == ("published", "historical")


def test_requeue_dead_job_clears_attempt_state(session):
    job = _make_job(session)
    session.execute(
        update(QueueJob)
        .where(QueueJob.id == job.id)
        .values(
            status="dead",
            publish_attempt_id="old-token",
            publish_state="confirmed",
            candidate_message_ids_json="[12]",
            uncertain_reason="stale",
        )
    )
    session.commit()

    assert pipeline.requeue_dead_job(session, job.id) == "ok"

    job = _refresh(session, job)
    assert job.status == "pending"
    assert job.publish_attempt_id is None
    assert job.publish_state is None
    assert job.candidate_message_ids_json is None
    assert job.uncertain_reason is None
