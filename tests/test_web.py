"""Web panel: setup, auth, CSRF, CRUD flows, review, queue actions."""
import re

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Admin, Destination, QueueJob, Review, Route, Setting, Source, utcnow
from app.processing import pipeline

from conftest import make_destination, make_message, make_route, make_source


# ------------------------------------------------------------------ setup


def test_setup_flow_creates_first_admin(web_app):
    client = web_app.test_client()
    response = client.get("/")
    assert response.status_code == 302
    assert "/setup" in response.headers["Location"]

    response = client.get("/setup")
    assert response.status_code == 200

    response = client.post(
        "/setup",
        data={
            "username": "boss",
            "password": "supersecret1",
            "confirm": "supersecret1",
        },
    )
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]

    with SessionLocal() as session:
        admin = session.scalar(select(Admin).where(Admin.username == "boss"))
        assert admin is not None

    # Setup page is closed once an admin exists.
    response = client.get("/setup")
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_setup_rejects_mismatched_passwords(web_app):
    client = web_app.test_client()
    response = client.post(
        "/setup",
        data={
            "username": "boss",
            "password": "supersecret1",
            "confirm": "different1",
        },
    )
    assert response.status_code == 200
    with SessionLocal() as session:
        assert session.scalar(select(Admin)) is None


# ------------------------------------------------------------------- auth


def test_protected_routes_redirect_to_login(client):
    for path in ("/", "/sources", "/destinations", "/routing", "/queue", "/review", "/ads", "/settings", "/logs"):
        response = client.get(path)
        assert response.status_code == 302, path
        assert "/login" in response.headers["Location"], path


def test_login_rejects_bad_credentials(client):
    client.get("/lang/en")
    response = client.post("/login", data={"username": "admin", "password": "wrongpassword"})
    assert response.status_code == 200
    assert b"Invalid username or password" in response.data
    response = client.get("/")
    assert response.status_code == 302


def test_login_and_logout(logged_in_client):
    response = logged_in_client.get("/")
    assert response.status_code == 200
    # Logout is state-changing and therefore POST-only with CSRF protection.
    assert logged_in_client.get("/logout").status_code == 405
    response = logged_in_client.post("/logout")
    assert response.status_code == 302
    response = logged_in_client.get("/")
    assert response.status_code == 302


def test_csrf_token_required_for_posts():
    from app.web import create_app

    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)
    with SessionLocal() as session:
        from conftest import make_admin

        make_admin(session)
        session.commit()
    client = app.test_client()
    response = client.get("/login")
    token = re.search(rb'name="csrf_token"[^>]*value="([^"]+)"', response.data)
    assert token is not None
    response = client.post(
        "/login",
        data={"csrf_token": token.group(1).decode(), "username": "admin", "password": "password123"},
    )
    assert response.status_code == 302

    response = client.post("/sources/add", data={"username": "@hacked"})
    assert response.status_code == 400


# ----------------------------------------------------------- CRUD flows


def test_source_add_and_duplicate(sources_and_destination, logged_in_client):
    response = logged_in_client.post(
        "/sources/add",
        data={"username": "@newchannel", "monitor_interval": 120, "priority": 3},
    )
    assert response.status_code == 302
    with SessionLocal() as session:
        source = session.scalar(select(Source).where(Source.username == "newchannel"))
        assert source is not None
        assert source.monitor_interval == 120
        assert source.priority == 3

    response = logged_in_client.post(
        "/sources/add", data={"username": "newchannel", "monitor_interval": 60, "priority": 0}
    )
    assert response.status_code == 302
    with SessionLocal() as session:
        assert len(session.scalars(select(Source).where(Source.username == "newchannel")).all()) == 1


def test_source_toggle_and_delete(sources_and_destination, logged_in_client):
    source, _ = sources_and_destination
    response = logged_in_client.post(f"/sources/{source.id}/toggle")
    assert response.status_code == 302
    with SessionLocal() as session:
        assert session.get(Source, source.id).is_active is False

    response = logged_in_client.post(f"/sources/{source.id}/delete")
    assert response.status_code == 302
    with SessionLocal() as session:
        assert session.get(Source, source.id) is None


def test_destination_add_edit(sources_and_destination, logged_in_client):
    response = logged_in_client.post(
        "/destinations/add",
        data={
            "chat_id": "@mydest",
            "name": "My Destination",
            "footer_template": "Follow @mydest",
            "publish_delay_seconds": 10,
            "rate_limit_max": 30,
            "rate_limit_window_seconds": 1800,
        },
    )
    assert response.status_code == 302
    with SessionLocal() as session:
        destination = session.scalar(select(Destination).where(Destination.chat_id == "@mydest"))
        assert destination is not None
        assert destination.footer_template == "Follow @mydest"
        assert destination.publish_delay_seconds == 10
        assert destination.rate_limit_max == 30


def test_routing_add(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    response = logged_in_client.post(
        "/routing/add",
        data={"source_id": str(source.id), "destination_id": str(destination.id)},
    )
    assert response.status_code == 302
    with SessionLocal() as session:
        route = session.scalar(select(Route).where(Route.source_id == source.id))
        assert route is not None
        assert route.destination_id == destination.id
        assert route.is_active is True


def test_routing_form_lists_existing_sources_and_destinations(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    response = logged_in_client.get("/routing")
    assert response.status_code == 200
    html = response.data.decode("utf-8")
    assert '<select id="source_id"' in html
    assert f'<option value="{source.id}">' in html
    assert source.username in html
    assert '<select id="destination_id"' in html
    assert f'<option value="{destination.id}">' in html
    assert destination.chat_id in html


def test_routing_add_rejects_unknown_source_or_destination(sources_and_destination, logged_in_client):
    response = logged_in_client.post(
        "/routing/add",
        data={"source_id": "99999", "destination_id": "99999"},
    )
    assert response.status_code == 302
    with SessionLocal() as session:
        assert session.scalars(select(Route)).all() == []


def test_routing_page_renders_empty(logged_in_client):
    response = logged_in_client.get("/routing")
    assert response.status_code == 200
    assert b"No routes configured" in response.data or b"\xd9\x87\xd9\x86\xd9\x88\xd8\xb2 \xd9\x85\xd8\xb3\xdb\x8c\xd8\xb1\xdb\x8c \xd9\x86\xdb\x8c\xd8\xb3\xd8\xaa" in response.data


def test_routing_page_renders_with_route(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    with SessionLocal() as session:
        session.add(Route(source_id=source.id, destination_id=destination.id, is_active=True))
        session.commit()
    # Session is closed here; the page must render via eager loading,
    # not lazy loading of route.source / route.destination.
    response = logged_in_client.get("/routing")
    assert response.status_code == 200
    assert source.username.encode() in response.data
    assert destination.chat_id.encode() in response.data


def test_queue_page_renders_with_job(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    with SessionLocal() as session:
        route = make_route(session, source, destination)
        message = make_message(session, source, text="queue page payload")
        session.add(
            QueueJob(
                message_id=message.id,
                route_id=route.id,
                destination_id=destination.id,
                status="pending",
                next_attempt_at=utcnow(),
            )
        )
        session.commit()
    # Session is closed here; job.message / job.destination must be eager-loaded.
    response = logged_in_client.get("/queue")
    assert response.status_code == 200
    assert b"queue page payload" in response.data
    assert destination.chat_id.encode() in response.data


def test_queue_data_endpoint_returns_live_rows(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    with SessionLocal() as session:
        route = make_route(session, source, destination)
        message = make_message(session, source, text="live queue payload")
        session.add(
            QueueJob(
                message_id=message.id,
                route_id=route.id,
                destination_id=destination.id,
                status="pending",
                next_attempt_at=utcnow(),
            )
        )
        session.commit()

    response = logged_in_client.get("/queue/data")
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert b"live queue payload" in response.data
    assert b'name="csrf_token"' in response.data  # action forms stay usable

    # A status filter applies to the AJAX view as well.
    response = logged_in_client.get("/queue/data?status=published")
    assert response.status_code == 200
    assert b"live queue payload" not in response.data


def test_queue_data_requires_login(client):
    assert client.get("/queue/data").status_code == 302


def test_review_approve_creates_jobs(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    with SessionLocal() as session:
        make_route(session, source, destination)
        session.commit()
        message = make_message(
            session, source, text="🔥 فروش ویژه این هفته! خرید کنید", status="collected"
        )
        session.commit()
        message_id = message.id
        result = pipeline.process_collected_message(session, message_id)
        assert result == "review"
        review = session.scalar(select(Review).where(Review.message_id == message_id))
        assert review is not None
        review_id = review.id
        session.commit()

    response = logged_in_client.post(f"/review/{review_id}/approve")
    assert response.status_code == 302

    with SessionLocal() as session:
        message = session.get(__import__("app.models", fromlist=["Message"]).Message, message_id)
        assert message.status == "queued"
        jobs = session.scalars(select(QueueJob).where(QueueJob.message_id == message_id)).all()
        assert len(jobs) == 1
        assert jobs[0].destination_id == destination.id


def test_review_reject(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    with SessionLocal() as session:
        make_route(session, source, destination)
        session.commit()
        message = make_message(
            session, source, text="پیشنهاد ویژه: https://shop.com/?ref=abc", status="collected"
        )
        session.commit()
        message_id = message.id
        pipeline.process_collected_message(session, message_id)
        review = session.scalar(select(Review).where(Review.message_id == message_id))
        review_id = review.id
        session.commit()

    response = logged_in_client.post(f"/review/{review_id}/reject")
    assert response.status_code == 302

    with SessionLocal() as session:
        message = session.get(__import__("app.models", fromlist=["Message"]).Message, message_id)
        assert message.status == "rejected"


def test_review_page_lists_pending_review(sources_and_destination, logged_in_client):
    """The review center must render pending reviews, not the empty state."""
    from app.i18n import load

    source, destination = sources_and_destination
    with SessionLocal() as session:
        make_route(session, source, destination)
        session.commit()
        message = make_message(
            session,
            source,
            text="🔥 فروش ویژه ReviewCenterXYZ خرید کنید",
            status="collected",
        )
        session.commit()
        assert pipeline.process_collected_message(session, message.id) == "review"
        session.commit()

    logged_in_client.get("/lang/en")
    response = logged_in_client.get("/review")
    assert response.status_code == 200
    assert load("en")["review_page"] in response.data.decode("utf-8")
    assert load("en")["no_reviews"] not in response.data.decode("utf-8")
    assert b"ReviewCenterXYZ" in response.data


def test_queue_retry_and_cancel(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    with SessionLocal() as session:
        route = make_route(session, source, destination)
        session.commit()
        message = make_message(session, source, text="hello", status="queued")
        session.commit()
        common = dict(
            route_id=route.id,
            message_id=message.id,
            destination_id=destination.id,
            status="dead",
            attempts=5,
            max_attempts=5,
            priority=0,
            next_attempt_at=utcnow(),
            error="MESSAGE_ID_INVALID",
            error_type="api_fatal",
        )
        dead = QueueJob(**common)
        session.add(dead)
        session.commit()
        dead_id = dead.id
        message2 = make_message(
            session, source, text="hello-2", status="queued", source_message_id=9001
        )
        session.commit()
        job2 = QueueJob(**dict(common, message_id=message2.id, error="x"))
        session.add(job2)
        session.commit()
        job2_id = job2.id

    response = logged_in_client.post(f"/queue/{dead_id}/retry")
    assert response.status_code == 302
    with SessionLocal() as session:
        job = session.get(QueueJob, dead_id)
        assert job.status == "pending"
        assert job.attempts == 0

    response = logged_in_client.post(f"/queue/{job2_id}/cancel")
    assert response.status_code == 302
    with SessionLocal() as session:
        job = session.get(QueueJob, job2_id)
        assert job.status == "cancelled"


def test_queue_uncertain_job_requires_manual_confirmation(sources_and_destination, logged_in_client):
    source, destination = sources_and_destination
    with SessionLocal() as session:
        route = make_route(session, source, destination)
        session.commit()
        message = make_message(session, source, text="uncertain", status="queued")
        session.commit()
        common = dict(
            route_id=route.id,
            message_id=message.id,
            destination_id=destination.id,
            status="needs_confirm",
            publish_state="uncertain",
            publish_attempt_id="web-token",
            candidate_message_ids_json="[99]",
            uncertain_reason="network error: simulated disconnect",
            next_attempt_at=utcnow(),
        )
        job = QueueJob(**common)
        session.add(job)
        session.commit()
        job_id = job.id

    logged_in_client.get("/lang/en")
    response = logged_in_client.get("/queue?status=needs_confirm")
    assert response.status_code == 200
    assert b"Manual confirm required" in response.data
    assert b"candidate: [99]" in response.data

    response = logged_in_client.post(f"/queue/{job_id}/retry")
    assert response.status_code == 302
    with SessionLocal() as session:
        assert session.get(QueueJob, job_id).status == "needs_confirm"

    response = logged_in_client.post(f"/queue/{job_id}/confirm-published", data={"message_ids": "99"})
    assert response.status_code == 302
    with SessionLocal() as session:
        job = session.get(QueueJob, job_id)
        assert job.status == "published"
        assert job.published_message_ids_json == "[99]"


def test_settings_save(sources_and_destination, logged_in_client):
    response = logged_in_client.post(
        "/settings/save",
        data={
            "footer_template": "---\nMy footer",
            "publisher_strategy": "copy",
            "global_rate_max": 100,
            "global_rate_window": 7200,
            "max_attempts": 4,
            "publishing_enabled": "y",
            "strip_links": "y",
            "smart_dedupe": "y",
        },
    )
    assert response.status_code == 302
    with SessionLocal() as session:
        footer = session.scalar(select(Setting).where(Setting.key == "footer.global_template"))
        assert footer is not None
        assert footer.value_json == '"---\\nMy footer"'
        strategy = session.scalar(select(Setting).where(Setting.key == "publisher.strategy"))
        assert strategy.value_json == '"copy"'
        rate = session.scalar(select(Setting).where(Setting.key == "queue.global_rate_limit"))
        assert rate is not None
        assert "100" in rate.value_json
        strip = session.scalar(select(Setting).where(Setting.key == "processing.strip_links"))
        assert strip is not None
        assert strip.value_json == "true"
        smart = session.scalar(select(Setting).where(Setting.key == "dedupe.smart_enabled"))
        assert smart is not None
        assert smart.value_json == "true"


def test_settings_save_strip_links_off_by_default(sources_and_destination, logged_in_client):
    response = logged_in_client.post(
        "/settings/save",
        data={
            "footer_template": "",
            "publisher_strategy": "copy",
            "global_rate_max": 60,
            "global_rate_window": 3600,
            "max_attempts": 5,
            "publishing_enabled": "y",
        },
    )
    assert response.status_code == 302
    with SessionLocal() as session:
        strip = session.scalar(select(Setting).where(Setting.key == "processing.strip_links"))
        assert strip is None or strip.value_json == "false"


def test_settings_save_can_disable_smart_dedupe(sources_and_destination, logged_in_client):
    response = logged_in_client.post(
        "/settings/save",
        data={
            "footer_template": "",
            "publisher_strategy": "copy",
            "global_rate_max": 60,
            "global_rate_window": 3600,
            "max_attempts": 5,
            "publishing_enabled": "y",
        },
    )
    assert response.status_code == 302
    with SessionLocal() as session:
        smart = session.scalar(select(Setting).where(Setting.key == "dedupe.smart_enabled"))
        # checkbox unchecked -> False, so duplicates are no longer skipped
        assert smart is not None
        assert smart.value_json == "false"


def test_api_status_requires_login(client):
    response = client.get("/api/status")
    assert response.status_code == 401


class StubTelethonManager:
    """Stand-in for the Telethon manager used by the Telegram account routes."""

    def __init__(self, connected=True, configured=True, last_error=None, status=None):
        self._connected = connected
        self._configured = configured
        self._last_error = last_error
        self._status = status
        self.sent_phones = []
        self.ensure_calls = 0
        self.reset_calls = 0
        self.sign_in_calls = []

    @property
    def configured(self):
        return self._configured

    @property
    def connection_status(self):
        return self._status or ("connected" if self._connected else "disconnected")

    def reset_session(self):
        self.reset_calls += 1
        self._status = None
        self._connected = True
        self._last_error = None

    @property
    def last_connect_error(self):
        return self._last_error

    def ensure_connected(self):
        self.ensure_calls += 1
        return self._connected

    def get_me(self):
        return None

    def send_code(self, phone):
        self.sent_phones.append(phone)
        return "hash"

    def sign_in(self, phone, code, password=None):
        self.sign_in_calls.append((phone, code, password))
        return {"id": 42, "username": "tester", "first_name": "Test"}


def _stub_telethon(monkeypatch, **kwargs):
    from app.runtime import app as runtime_instance

    stub = StubTelethonManager(**kwargs)
    monkeypatch.setattr(runtime_instance, "telethon", stub)
    return stub


def test_telegram_page_reports_connection_state(logged_in_client, monkeypatch):
    stub = _stub_telethon(monkeypatch, connected=True)
    logged_in_client.get("/lang/en")
    response = logged_in_client.get("/telegram")
    assert response.status_code == 200
    assert b"connected" in response.data
    assert stub.ensure_calls >= 1  # page visit ensures the client runs


def test_telegram_page_survives_auth_key_error(logged_in_client, monkeypatch):
    """A duplicated/invalid Telegram session must not turn /telegram into a 500."""
    stub = _stub_telethon(monkeypatch, connected=True)

    def broken_get_me():
        from telethon.errors import AuthKeyDuplicatedError

        raise AuthKeyDuplicatedError("session invalid")

    stub.get_me = broken_get_me
    logged_in_client.get("/lang/en")
    response = logged_in_client.get("/telegram")
    assert response.status_code == 200
    assert b"Connection details are available in server logs." in response.data
    assert b"Traceback" not in response.data


def test_channel_network_renders_with_routes(logged_in_client, session):
    """The template reads Route.source/destination; they must stay attached."""
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    session.commit()
    response = logged_in_client.get("/channel-network")
    assert response.status_code == 200
    assert b"@destchannel" in response.data


def test_telegram_send_code_when_connected(logged_in_client, monkeypatch):
    logged_in_client.get("/lang/en")
    stub = _stub_telethon(monkeypatch, connected=True)
    response = logged_in_client.post("/telegram/connect", data={"phone": "+15551234567"})
    assert response.status_code == 302
    assert stub.sent_phones == ["+15551234567"]
    page = logged_in_client.get("/telegram")
    assert b"Login code sent" in page.data


def test_telegram_send_code_resets_invalid_session(logged_in_client, monkeypatch):
    """The send-code button must clear a stale auth key before requesting a code."""
    logged_in_client.get("/lang/en")
    stub = _stub_telethon(monkeypatch, connected=False, status="auth_failed")
    response = logged_in_client.post(
        "/telegram/connect", data={"phone": "+15551234567"}, follow_redirects=True
    )
    assert stub.reset_calls == 1
    assert stub.sent_phones == ["+15551234567"]
    assert b"Login code sent" in response.data


def test_telegram_verify_accepts_code_without_reentering_phone(logged_in_client, monkeypatch):
    """The verify form does not render the phone field; it must not be required."""
    logged_in_client.get("/lang/en")
    stub = _stub_telethon(monkeypatch, connected=True)
    response = logged_in_client.post(
        "/telegram/verify", data={"code": "12345"}, follow_redirects=True
    )
    assert b"Invalid code." not in response.data
    assert stub.sign_in_calls == [("", "12345", None)]


def test_telegram_send_code_blocked_when_disconnected(logged_in_client, monkeypatch):
    logged_in_client.get("/lang/en")
    stub = _stub_telethon(monkeypatch, connected=False, last_error="network down")
    response = logged_in_client.post(
        "/telegram/connect", data={"phone": "+15551234567"}, follow_redirects=True
    )
    # Raw connection errors stay in server logs with a correlation reference.
    assert b"Telegram connection check failed" in response.data
    assert b"Reference:" in response.data
    assert b"network down" not in response.data
    assert stub.sent_phones == []


def test_telegram_connect_rejects_missing_config(logged_in_client, monkeypatch):
    logged_in_client.get("/lang/en")
    stub = _stub_telethon(monkeypatch, connected=False, configured=False)
    response = logged_in_client.post(
        "/telegram/connect", data={"phone": "+15551234567"}, follow_redirects=True
    )
    assert b"set API_ID and API_HASH" in response.data
    assert stub.sent_phones == []


# ----------------------------------------------------------- text replacement


def test_replacement_add_saves_full_rule(logged_in_client):
    from app.models import ReplacementRule

    response = logged_in_client.post(
        "/replacement/add",
        data={
            "name": "Campaign rename",
            "scope": "global",
            "scope_id": "",
            "operation": "replace",
            "match_type": "phrase",
            "source_identifier": "تخفیف",
            "destination_identifier": "پاداش",
            "priority": "5",
            "is_active": "y",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    with SessionLocal() as session:
        row = session.scalars(select(ReplacementRule)).one()
        assert row.name == "Campaign rename"
        assert row.scope == "global"
        assert row.operation == "replace"
        assert row.match_type == "phrase"
        assert row.source_identifier == "تخفیف"
        assert row.destination_identifier == "پاداش"
        assert row.priority == 5
        assert row.is_active is True


def test_replacement_edit_prefills_and_updates_rule(logged_in_client):
    from app.models import ReplacementRule

    with SessionLocal() as session:
        session.add(
            ReplacementRule(
                name="Old name",
                scope="global",
                scope_id=None,
                source_identifier="old",
                destination_identifier="new",
                operation="replace",
                match_type="phrase",
                priority=1,
                is_active=True,
            )
        )
        session.commit()
        rule_id = session.scalars(select(ReplacementRule)).one().id

    edit_page = logged_in_client.get(f"/replacement?edit={rule_id}")
    assert edit_page.status_code == 200
    html = edit_page.data.decode("utf-8")
    assert f"/replacement/{rule_id}/edit" in html
    assert 'value="old"' in html

    response = logged_in_client.post(
        f"/replacement/{rule_id}/edit",
        data={
            "name": "New name",
            "scope": "global",
            "scope_id": "",
            "operation": "delete",
            "match_type": "phrase",
            "source_identifier": "spam",
            "destination_identifier": "",
            "priority": "7",
            "is_active": "y",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    with SessionLocal() as session:
        row = session.get(ReplacementRule, rule_id)
        assert row.name == "New name"
        assert row.operation == "delete"
        assert row.source_identifier == "spam"
        assert row.priority == 7


def test_replacement_add_rejects_unsafe_regex(logged_in_client):
    from app.models import ReplacementRule

    logged_in_client.get("/lang/en")
    response = logged_in_client.post(
        "/replacement/add",
        data={
            "name": "Unsafe",
            "scope": "global",
            "scope_id": "",
            "operation": "replace",
            "match_type": "regex",
            "source_identifier": "(a+)+$",
            "destination_identifier": "x",
            "priority": "0",
            "is_active": "y",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Invalid replacement rule" in response.data
    with SessionLocal() as session:
        assert session.scalars(select(ReplacementRule)).all() == []


def test_replacement_preview_shows_before_and_after(logged_in_client):
    from app.models import ReplacementRule

    with SessionLocal() as session:
        session.add(
            ReplacementRule(
                name="Persian phrase",
                scope="global",
                scope_id=None,
                source_identifier="تخفیف",
                destination_identifier="پاداش",
                operation="replace",
                match_type="phrase",
                priority=0,
                is_active=True,
            )
        )
        session.commit()
    logged_in_client.get("/lang/en")
    response = logged_in_client.post(
        "/replacement/preview",
        data={"scope": "global", "scope_id": "", "text": "تخفیف 😀", "entities_json": ""},
    )
    assert response.status_code == 200
    html = response.data.decode("utf-8")
    assert "Before" in html and "After" in html
    assert "تخفیف 😀" in html
    assert "پاداش 😀" in html


def test_replacement_preview_rejects_malformed_entities(logged_in_client):
    logged_in_client.get("/lang/en")
    response = logged_in_client.post(
        "/replacement/preview",
        data={
            "scope": "global",
            "scope_id": "",
            "text": "hello",
            "entities_json": '[{"type": "bold", "offset": "bad", "length": 2}]',
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Entities JSON must be an array" in response.data

