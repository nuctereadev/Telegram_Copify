"""Regression tests for the confirmed security findings and their fixes.

All values are synthetic. No real credentials, sessions, or network calls are
used. Tests exercise local logic only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from telethon.errors import FloodWaitError

from app.config import config as app_config
from app.db import SessionLocal
from app.logging_config import StructuredFormatter
from app.models import QueueJob, Source, utcnow
from app.queue import worker as worker_module
from app.queue.publish_journal import delete as journal_delete
from app.queue.publish_journal import read as journal_read
from app.queue.publish_journal import write as journal_write
from app.queue.rate_limiter import RateLimiter, RateLimiterInterrupted
from app.security_utils import public_error, redact_text, redact_url
from app.telegram.client import TelethonManager
from app.telegram.collector import CollectorWorker
from app.web import create_app, events_api
from tests.conftest import make_destination, make_message, make_route, make_source


# ---- redaction --------------------------------------------------------------


def test_structured_formatter_redacts_message_args_exception_and_extras():
    formatter = StructuredFormatter()
    record = logging.LogRecord(
        "test",
        logging.ERROR,
        __file__,
        1,
        "token=%s api_hash=%s",
        ("123456:TESTBOTTOKEN", "0123456789abcdef0123456789abcdef"),
        None,
    )
    record.exc_text = "password=hunter2 was rejected"
    record.reasons = ["phone +15551234567"]

    rendered = formatter.format(record)
    parsed = json.loads(rendered)

    assert "123456:TESTBOTTOKEN" not in rendered
    assert "0123456789abcdef0123456789abcdef" not in rendered
    assert "hunter2" not in rendered
    assert "+15551234567" not in rendered
    assert "args" not in parsed.get("extra", {})
    assert "exc_text" not in parsed.get("extra", {})
    assert parsed["extra"]["reasons"] == ["phone <redacted-phone>"]


def test_redact_url_masks_dsn_credentials():
    safe = redact_url("postgresql://user:syntheticpass@db.internal:5432/copier")
    assert "syntheticpass" not in safe
    assert "<redacted-credentials>@db.internal:5432/copier" in safe
    assert redact_url("sqlite:////tmp/test.db") == "sqlite:///***"


def test_public_error_carries_reference_without_detail():
    message, reference = public_error("Publish")
    assert "Publish failed" in message
    assert reference in message
    assert len(reference) == 8


def test_settings_page_never_renders_dsn_password(monkeypatch, logged_in_client):
    monkeypatch.setattr(
        app_config, "database_url", "postgresql://user:syntheticpass@db.internal:5432/copier"
    )
    response = logged_in_client.get("/settings")
    assert response.status_code == 200
    assert b"syntheticpass" not in response.data
    assert b"redacted-credentials" in response.data


# ---- web/session hardening --------------------------------------------------


def test_app_config_uses_separate_csrf_key_and_secure_cookies_when_remote(monkeypatch):
    monkeypatch.setattr(app_config, "web_host", "0.0.0.0")
    monkeypatch.delenv("SESSION_COOKIE_SECURE", raising=False)
    app = create_app()
    assert app.config["WTF_CSRF_SECRET_KEY"] != app.config["SECRET_KEY"]
    assert app.config["SESSION_COOKIE_SECURE"] is True
    assert app.config["REMEMBER_COOKIE_SECURE"] is True
    assert app.config["REMEMBER_COOKIE_DURATION"].total_seconds() == 12 * 60 * 60


def test_security_headers_present(client):
    response = client.get("/login")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]


def test_session_cookie_is_httponly_and_samesite():
    from tests.conftest import make_admin

    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    with SessionLocal() as session:
        make_admin(session)
        session.commit()
    client = app.test_client()
    response = client.post("/login", data={"username": "admin", "password": "password123"})
    assert response.status_code == 302
    cookie = response.headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie


def test_login_throttle_locks_repeated_failures(client):
    client.get("/lang/en")
    for _ in range(5):
        response = client.post("/login", data={"username": "admin", "password": "wrong"})
        assert response.status_code == 200
    response = client.post("/login", data={"username": "admin", "password": "password123"})
    assert response.status_code == 429
    assert b"Too many failed attempts" in response.data


def test_events_stream_is_capped(logged_in_client, monkeypatch):
    monkeypatch.setattr(events_api, "_stream_key", lambda: "security-test-user")
    events_api._active_streams["security-test-user"] = events_api._MAX_STREAMS_PER_USER
    try:
        response = logged_in_client.get("/api/events")
        assert response.status_code == 429
    finally:
        events_api._active_streams.clear()


# ---- Telegram lifecycle -----------------------------------------------------


class FloodWaitClient:
    def __init__(self) -> None:
        self.connect_calls = 0

    def is_connected(self) -> bool:
        return False

    async def connect(self) -> None:
        self.connect_calls += 1
        exc = FloodWaitError(None)
        exc.seconds = 30
        raise exc


def test_reconnect_flood_wait_does_not_disable_retries():
    manager = TelethonManager(api_id=1, api_hash="synthetic-hash", session_name="sec-flood")
    client = FloodWaitClient()
    manager._client = client

    asyncio.run(manager._reconnect_client())
    assert manager._retry_disabled is False
    assert manager._flood_wait_until > time.monotonic()
    assert "retry in 30s" in (manager.last_connect_error or "")

    asyncio.run(manager._reconnect_client())
    assert client.connect_calls == 1  # still inside FloodWait cooldown


def test_collector_flood_wait_keeps_source_due():
    with SessionLocal() as setup_session:
        source = make_source(setup_session)
        setup_session.commit()
        source_id = source.id
        original_last_checked = source.last_checked_at

    class StubTelethon:
        def resolve_peer(self, identifier: str):
            exc = FloodWaitError(None)
            exc.seconds = 45
            raise exc

    worker = CollectorWorker(StubTelethon(), interval=1)
    worker.collect_source(source_id)

    with SessionLocal() as check:
        refreshed = check.get(Source, source_id)
        assert refreshed.connection_status == "rate_limited"
        assert refreshed.last_checked_at == original_last_checked
    assert worker._cooldowns[source_id] > time.monotonic()


# ---- queue/rate-limit correctness -----------------------------------------


def test_rate_limiter_try_acquire_is_atomic():
    limiter = RateLimiter(
        global_settings=lambda: {"max_posts": 2, "window_seconds": 60},
        destination_limits=lambda destination_id: None,
    )
    barrier = Barrier(4)
    results: list[bool] = []

    def attempt() -> None:
        barrier.wait()
        results.append(limiter.try_acquire(1))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: attempt(), range(4)))

    assert sum(results) == 2


def test_rate_limiter_wait_can_be_interrupted():
    stop = threading.Event()
    stop.set()
    limiter = RateLimiter(
        global_settings=lambda: {"max_posts": 1, "window_seconds": 60},
        destination_limits=lambda destination_id: None,
        stop_event=stop,
    )
    limiter.acquire(1)  # consume the only slot
    with pytest.raises(RateLimiterInterrupted):
        limiter.acquire(1)


def _make_job(session: Session, state: str, token: str) -> QueueJob:
    source = make_source(session, username=f"sec-{token[:6]}")
    destination = make_destination(session, chat_id=f"@{token[:8]}")
    route = make_route(session, source, destination)
    message = make_message(session, source, status="queued", source_message_id=int(token[:6], 16))
    job = QueueJob(
        message_id=message.id,
        route_id=route.id,
        destination_id=destination.id,
        status="processing",
        publish_state=state,
        publish_attempt_id=token,
        attempt_started_at=utcnow(),
    )
    session.add(job)
    session.commit()
    return job


def test_sweeper_ignores_live_attempt_and_preserves_journal(session):
    token = "a" * 32
    job = _make_job(session, "in_flight", token)
    journal_write(token, job.id, [4242])
    worker_module.register_active_attempt(token)
    try:
        stats = worker_module.recover_incomplete_publishes(skip_active=True)
        assert stats["confirmed"] == 0
        assert stats["needs_confirm"] == 0
        assert stats["stale_journals_removed"] == 0
        session.expire_all()
        current = session.get(QueueJob, job.id)
        assert current.status == "processing"
        assert current.publish_state == "in_flight"
        assert journal_read(token)["message_ids"] == [4242]
    finally:
        worker_module.unregister_active_attempt(token)
        journal_delete(token)


def test_recovery_does_not_confirm_with_a_different_token(session):
    token = "b" * 32
    wrong_token = "c" * 32
    job = _make_job(session, "in_flight", token)
    journal_write(wrong_token, job.id, [9999])
    try:
        stats = worker_module.recover_incomplete_publishes(skip_active=False)
        assert stats["confirmed"] == 0
        assert stats["needs_confirm"] == 1
        session.expire_all()
        current = session.get(QueueJob, job.id)
        assert current.status == "needs_confirm"
        assert journal_read(wrong_token) is not None
    finally:
        journal_delete(wrong_token)


def test_journal_rejects_unsafe_tokens():
    for token in ("", "../escape", "x" * 32, "A" * 32, "0" * 31):
        with pytest.raises(ValueError):
            journal_write(token, 1, [1])


def test_duplicate_job_for_same_message_route_rejected(session):
    source = make_source(session)
    destination = make_destination(session)
    route = make_route(session, source, destination)
    message = make_message(session, source)
    payload = dict(
        message_id=message.id,
        route_id=route.id,
        destination_id=destination.id,
        status="pending",
    )
    session.add(QueueJob(**payload))
    session.commit()
    session.add(QueueJob(**payload))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_worker_error_text_is_redacted():
    marker = "123456:TESTBOTTOKEN"
    assert marker not in redact_text(f"publish failed for {marker}")
