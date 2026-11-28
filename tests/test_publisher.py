"""Publishing engine with mocked Bot API (respx) and worker behavior."""
import json

import httpx
import pytest
import respx

from app.models import Message, QueueJob, utcnow
from app.processing.text_processor import ProcessedText
from app.queue.worker import PublisherWorker, RateLimiter, build_processed_text
from app.telegram.bot_api import ApiError, BotApi, FloodWaitError
from app.telegram.publisher import PublishTarget, PublishingEngine
from tests.conftest import make_destination, make_message, make_route, make_source

BOT = BotApi("123456:TESTBOTTOKEN", proxy=None)

API = "https://api.telegram.org/bot123456:TESTBOTTOKEN"


def _target(message, destination, source, processed=None, strategy="copy"):
    return PublishTarget(
        message=message,
        destination=destination,
        source=source,
        processed=processed or ProcessedText(text=message.text or "", entities=None),
        from_chat_id=source.username or "@src",
        strategy=strategy,
    )


def _no_footer(session):
    """Workers append the global footer by default; disable it so text stays unchanged."""
    from app.repositories import SettingsRepository

    SettingsRepository(session).set("footer.global_template", "")
    session.commit()


@respx.mock
def test_text_unchanged_uses_copy_message(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})
    )
    source = make_source(session)
    destination = make_destination(session)
    message = make_message(session, source, text="hello")
    session.commit()
    engine = PublishingEngine(BOT, telethon_manager=None)
    ids = engine.publish(_target(message, destination, source))
    assert ids == [77]
    request = respx.calls[0].request
    body = json.loads(request.content)
    # Bot API requires the leading @ for public usernames, even though the
    # source row stores the bare username for MTProto.
    assert body["from_chat_id"] == f"@{source.username}"
    assert body["chat_id"] == destination.chat_id
    assert body["message_id"] == message.source_message_id


@respx.mock
def test_text_changed_uses_send_message(session):
    respx.post(f"{API}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})
    )
    source = make_source(session)
    destination = make_destination(session)
    message = make_message(session, source, text="Follow @Old")
    session.commit()
    processed = ProcessedText(
        text="Follow @New", entities=[{"type": "bold", "offset": 0, "length": 6}], changed=True
    )
    engine = PublishingEngine(BOT, telethon_manager=None)
    ids = engine.publish(_target(message, destination, source, processed))
    assert ids == [5]
    body = json.loads(respx.calls[0].request.content)
    assert body["text"] == "Follow @New"
    assert body["entities"]


@respx.mock
def test_photo_caption_changed_uses_copy_with_caption(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})
    )
    source = make_source(session)
    destination = make_destination(session)
    message = make_message(session, source, text="old caption", content_type="photo", media=[{"kind": "photo"}])
    session.commit()
    processed = ProcessedText(text="new caption", entities=[], changed=True)
    engine = PublishingEngine(BOT, telethon_manager=None)
    ids = engine.publish(_target(message, destination, source, processed))
    assert ids == [9]
    body = json.loads(respx.calls[0].request.content)
    assert body["caption"] == "new caption"
    assert "caption_entities" in body


@respx.mock
def test_album_unchanged_uses_copy_messages(session):
    respx.post(f"{API}/copyMessages").mock(
        return_value=httpx.Response(
            200, json={"ok": True, "result": [{"message_id": 1}, {"message_id": 2}]}
        )
    )
    source = make_source(session)
    destination = make_destination(session)
    parent = make_message(session, source, text="album cap", content_type="album")
    members = [parent]
    for offset in (1, 2):
        members.append(
            make_message(
                session,
                source,
                text="",
                content_type="photo",
                source_message_id=parent.source_message_id + offset,
                album_parent_id=parent.id,
            )
        )
    session.commit()
    parent.album_members = members
    engine = PublishingEngine(BOT, telethon_manager=None)
    ids = engine.publish(_target(parent, destination, source))
    assert ids == [1, 2]
    body = json.loads(respx.calls[0].request.content)
    assert body["message_ids"] == [m.source_message_id for m in members]


@respx.mock
def test_album_caption_changed_copy_then_edit_caption(session):
    respx.post(f"{API}/copyMessages").mock(
        return_value=httpx.Response(
            200, json={"ok": True, "result": [{"message_id": 11}, {"message_id": 12}]}
        )
    )
    respx.post(f"{API}/editMessageCaption").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 11}})
    )
    source = make_source(session)
    destination = make_destination(session)
    parent = make_message(session, source, text="old cap", content_type="album")
    parent.album_members = [parent]
    session.commit()
    processed = ProcessedText(text="new cap", entities=None, changed=True)
    engine = PublishingEngine(BOT, telethon_manager=None)
    ids = engine.publish(_target(parent, destination, source, processed))
    assert ids == [11, 12]
    edit_request = [c.request for c in respx.calls if "editMessageCaption" in str(c.request.url)]
    assert edit_request
    body = json.loads(edit_request[0].content)
    assert body["caption"] == "new cap"
    assert body["message_id"] == 11


@respx.mock
def test_flood_wait_raises_with_retry_after(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            429,
            json={"ok": False, "error_code": 429, "description": "Too Many Requests",
                  "parameters": {"retry_after": 37}},
        )
    )
    source = make_source(session)
    destination = make_destination(session)
    message = make_message(session, source, text="hi")
    session.commit()
    engine = PublishingEngine(BOT, telethon_manager=None)
    with pytest.raises(FloodWaitError) as exc_info:
        engine.publish(_target(message, destination, source))
    assert exc_info.value.retry_after == 37


@respx.mock
def test_fatal_api_error_raised(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "MESSAGE_ID_INVALID"}
        )
    )
    source = make_source(session)
    destination = make_destination(session)
    message = make_message(session, source, text="hi")
    session.commit()
    engine = PublishingEngine(BOT, telethon_manager=None)
    with pytest.raises(ApiError) as exc_info:
        engine.publish(_target(message, destination, source))
    assert exc_info.value.code == 400
    assert not exc_info.value.is_flood


@respx.mock
def test_worker_publishes_job_end_to_end(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 55}})
    )
    source = make_source(session)
    destination = make_destination(session)
    route = make_route(session, source, destination)
    message = make_message(session, source, text="worker test")
    job = QueueJob(
        message_id=message.id,
        route_id=route.id,
        destination_id=destination.id,
        status="pending",
        next_attempt_at=utcnow(),
    )
    session.add(job)
    session.commit()
    _no_footer(session)

    limiter = RateLimiter(
        global_settings=lambda: {"max_posts": 1000, "window_seconds": 3600},
        destination_limits=lambda dest_id: (0, 3600),
    )
    worker = PublisherWorker(BOT, None, limiter, worker_id="test-worker")
    assert worker._process_one() is True
    session.refresh(job)
    assert job.status == "published"
    assert job.published_message_ids_json == "[55]"
    session.refresh(message)
    assert message.status == "published"
    session.refresh(source)
    assert source.published_count == 1


@respx.mock
def test_worker_floodwait_retries_job(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            429,
            json={"ok": False, "error_code": 429, "description": "Too Many Requests",
                  "parameters": {"retry_after": 60}},
        )
    )
    source = make_source(session)
    destination = make_destination(session)
    route = make_route(session, source, destination)
    message = make_message(session, source, text="flood")
    job = QueueJob(
        message_id=message.id, route_id=route.id, destination_id=destination.id,
        status="pending", next_attempt_at=utcnow(),
    )
    session.add(job)
    session.commit()
    _no_footer(session)

    limiter = RateLimiter(
        global_settings=lambda: {"max_posts": 1000, "window_seconds": 3600},
        destination_limits=lambda dest_id: (0, 3600),
    )
    worker = PublisherWorker(BOT, None, limiter, worker_id="w-flood")
    worker._process_one()
    session.refresh(job)
    assert job.status == "pending"
    assert job.error_type == "flood_wait"
    assert job.attempts == 1
    assert (job.next_attempt_at - utcnow()).total_seconds() > 40


@respx.mock
def test_worker_fatal_error_dead_letters(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "MESSAGE_ID_INVALID"}
        )
    )
    source = make_source(session)
    destination = make_destination(session)
    route = make_route(session, source, destination)
    message = make_message(session, source, text="gone")
    job = QueueJob(
        message_id=message.id, route_id=route.id, destination_id=destination.id,
        status="pending", next_attempt_at=utcnow(),
    )
    session.add(job)
    session.commit()
    _no_footer(session)
    limiter = RateLimiter(
        global_settings=lambda: {"max_posts": 1000, "window_seconds": 3600},
        destination_limits=lambda dest_id: (0, 3600),
    )
    worker = PublisherWorker(BOT, None, limiter, worker_id="w-fatal")
    worker._process_one()
    session.refresh(job)
    assert job.status == "dead"
    assert job.error_type == "api_fatal"


def test_build_processed_text_applies_rules_and_footer(session):
    from app.models import ReplacementRule

    source = make_source(session, "oldchannel")
    destination = make_destination(session, "@newchannel", footer_template="---\n{source_title}")
    route = make_route(session, source, destination)
    session.add(
        ReplacementRule(
            scope="route", scope_id=route.id,
            source_identifier="@oldchannel", destination_identifier="@newchannel", is_active=True,
            name="Identity replacement", operation="replace", match_type="identifier", priority=0,
        )
    )
    message = make_message(session, source, text="Follow @oldchannel")
    session.commit()
    processed = build_processed_text(session, message, route, destination)
    assert processed.text == "Follow @newchannel\n\n---\noldchannel"
    assert processed.changed


def test_build_processed_text_applies_all_scopes_in_priority_order(session):
    from app.models import ReplacementRule

    source = make_source(session, "scoped-source")
    destination = make_destination(session, "@scoped-dest")
    route = make_route(session, source, destination)
    session.add_all(
        [
            ReplacementRule(scope="global", scope_id=None, source_identifier="GLOBAL", destination_identifier="G", match_type="phrase", priority=0, is_active=True),
            ReplacementRule(scope="source", scope_id=source.id, source_identifier="SOURCE", destination_identifier="S", match_type="phrase", priority=1, is_active=True),
            ReplacementRule(scope="destination", scope_id=destination.id, source_identifier="DEST", destination_identifier="D", match_type="phrase", priority=2, is_active=True),
            ReplacementRule(scope="route", scope_id=route.id, source_identifier="ROUTE", destination_identifier="R", match_type="phrase", priority=3, is_active=True),
            ReplacementRule(scope="global", scope_id=None, source_identifier="KEEP", destination_identifier="X", match_type="phrase", priority=-1, is_active=False),
        ]
    )
    message = make_message(session, source, text="GLOBAL SOURCE DEST ROUTE KEEP")
    session.commit()
    _no_footer(session)

    processed = build_processed_text(session, message, route, destination)
    assert processed.text == "G S D R KEEP"
    assert len(processed.applied_replacements) == 4
    assert not processed.errors

