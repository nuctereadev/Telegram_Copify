"""Regression tests for destination/from-chat resolution across publishing.

The original failure was not media-specific: Bot API calls that copied from a
source used the bare source username (``testtest152dew``) as ``from_chat_id``,
which Telegram rejects with ``Bad Request: chat not found``. Text jobs happened
to succeed because the footer made them use sendMessage, which has no
``from_chat_id``. These tests pin every publishing path to the configured
destination and to a Bot API-compatible source identifier.
"""
import io
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from sqlalchemy import select

from app.models import MediaItem, QueueJob, utcnow
from app.processing.text_processor import ProcessedText
from app.queue.worker import PublisherWorker, RateLimiter, source_chat_id
from app.telegram.bot_api import BotApi
from app.telegram.chat_ids import normalize_chat_id
from app.telegram.publisher import DestinationUnavailableError, PublishTarget, PublishingEngine
from tests.conftest import make_destination, make_message, make_route, make_source

BOT = BotApi("123456:TESTBOTTOKEN", proxy=None)
API = "https://api.telegram.org/bot123456:TESTBOTTOKEN"


def _ok(method: str) -> httpx.Response:
    result: object = [{"message_id": 1}, {"message_id": 2}] if method in ("copyMessages", "sendMediaGroup") else {"message_id": 1}
    return httpx.Response(200, json={"ok": True, "result": result})


def _body(request) -> dict:
    """Parse a JSON or multipart Bot API request body into a plain dict."""
    content = request.content.decode("utf-8", "replace")
    try:
        return json.loads(content)
    except ValueError:
        fields = ("chat_id", "from_chat_id", "caption", "text")
        parsed = {}
        for name in fields:
            match = re.search(rf'name="{name}"\r\n\r\n([^\r]*)', content)
            if match:
                parsed[name] = match.group(1)
        return parsed


def _limiters():
    return RateLimiter(
        global_settings=lambda: {"max_posts": 1000, "window_seconds": 3600},
        destination_limits=lambda _dest_id: (0, 3600),
    )


def _target(message, destination, source, *, processed=None, strategy="copy", job_id=42, route_id=7, from_chat_id=None):
    return PublishTarget(
        message=message,
        destination=destination,
        source=source,
        processed=processed or ProcessedText(text=message.text or "", entities=None),
        from_chat_id=from_chat_id or source_chat_id(source),
        strategy=strategy,
        job_id=job_id,
        route_id=route_id,
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("gdcopier", "@gdcopier"),
        ("@gdcopier", "@gdcopier"),
        ("https://t.me/gdcopier", "@gdcopier"),
        ("-1005610238940", "-1005610238940"),
        ("-1005610238940 ", "-1005610238940"),
    ],
)
def test_normalize_chat_id(raw, expected):
    assert normalize_chat_id(raw) == expected


@pytest.mark.parametrize("raw", ["", None, "!!", "@ab"])
def test_normalize_chat_id_rejects_invalid(raw):
    with pytest.raises(ValueError):
        normalize_chat_id(raw)


def test_source_chat_id_is_bot_api_compatible(session):
    source = make_source(session, "testtest152dew")
    assert source_chat_id(source) == "@testtest152dew"

    private_source = make_source(session, None, peer_id=5917030441)
    assert source_chat_id(private_source) == "-1005917030441"


@pytest.mark.parametrize(
    "method,endpoint,extra",
    [
        ("send_message", "sendMessage", {"text": "hello"}),
        ("send_photo", "sendPhoto", {"photo": "file-id"}),
        ("send_document", "sendDocument", {"document": "file-id"}),
        ("send_video", "sendVideo", {"video": "file-id"}),
        ("copy_message", "copyMessage", {"from_chat_id": "testtest152dew", "message_id": 10}),
        ("copy_messages", "copyMessages", {"from_chat_id": "testtest152dew", "message_ids": [10, 11]}),
        ("send_media_group", "sendMediaGroup", {"media": [{"type": "photo", "media": "file-id"}]}),
    ],
)
@pytest.mark.parametrize("destination", ["gdcopier", "@gdcopier", "-1005610238940"])
@respx.mock
def test_bot_api_normalizes_destination_in_every_publish_method(method, endpoint, extra, destination):
    respx.post(f"{API}/{endpoint}").mock(return_value=_ok(endpoint))
    expected = normalize_chat_id(destination)

    getattr(BOT, method)(chat_id=destination, **extra)

    body = _body(respx.calls[0].request)
    assert body["chat_id"] == expected
    if "from_chat_id" in body:
        assert body["from_chat_id"] == "@testtest152dew"


@pytest.mark.parametrize(
    "kind,endpoint",
    [("photo", "sendPhoto"), ("document", "sendDocument"), ("video", "sendVideo")],
)
@pytest.mark.parametrize("destination", ["gdcopier", "-1005610238940"])
@respx.mock
def test_publisher_reupload_uses_job_destination(session, caplog, kind, endpoint, destination):
    respx.post(f"{API}/{endpoint}").mock(return_value=_ok(endpoint))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, destination)
    message = make_message(session, source, text="old caption", content_type=kind, media=[{"kind": kind}])
    item = session.scalars(select(MediaItem).where(MediaItem.message_id == message.id)).one()
    item.attributes_json = json.dumps({"file_id": "file-id-123", "duration": 1, "width": 10, "height": 10})
    session.commit()

    with caplog.at_level(logging.INFO):
        ids = PublishingEngine(BOT, None).publish(
            _target(
                message,
                dest,
                source,
                processed=ProcessedText(text="new caption", entities=None, changed=True),
                strategy="reupload",
            )
        )

    assert ids == [1]
    body = _body(respx.calls[0].request)
    assert body["chat_id"] == normalize_chat_id(destination)
    assert body["caption"] == "new caption"
    assert f"job=42" in caplog.text
    assert f"api={endpoint}" in caplog.text
    assert f"chat_id={normalize_chat_id(destination)}" in caplog.text
    assert f"media_type={kind}" in caplog.text


@respx.mock
def test_album_reupload_uses_job_destination(session):
    respx.post(f"{API}/sendMediaGroup").mock(return_value=_ok("sendMediaGroup"))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "gdcopier")
    parent = make_message(session, source, text="album caption", content_type="album")
    for position in range(2):
        session.add(
            MediaItem(
                message_id=parent.id,
                position=position,
                kind="photo",
                attributes_json=json.dumps({"file_id": f"file-parent-{position}"}),
            )
        )
    members = [parent]
    for offset in (1, 2):
        member = make_message(
            session,
            source,
            text="",
            content_type="photo",
            source_message_id=parent.source_message_id + offset,
            album_parent_id=parent.id,
        )
        for position in range(2):
            session.add(
                MediaItem(
                    message_id=member.id,
                    position=position,
                    kind="photo",
                    attributes_json=json.dumps({"file_id": f"file-{offset}-{position}"}),
                )
            )
        members.append(member)
    session.commit()
    parent.album_members = members

    ids = PublishingEngine(BOT, None).publish(
        _target(parent, dest, source, strategy="reupload")
    )

    assert ids == [1, 2]
    body = _body(respx.calls[0].request)
    assert body["chat_id"] == "@gdcopier"
    assert len(body["media"]) == 2
    assert [item["media"] for item in body["media"]] == ["file-parent-0", "file-parent-1"]


@respx.mock
def test_worker_uses_job_destination_and_normalized_source(session, caplog):
    respx.post(f"{API}/copyMessage").mock(return_value=_ok("copyMessage"))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "gdcopier")
    route = make_route(session, source, dest)
    message = make_message(session, source, text="unchanged")
    job = QueueJob(
        message_id=message.id,
        route_id=route.id,
        destination_id=dest.id,
        status="pending",
        next_attempt_at=utcnow(),
    )
    session.add(job)
    session.commit()
    from app.repositories import SettingsRepository

    SettingsRepository(session).set("footer.global_template", "")
    session.commit()

    with caplog.at_level(logging.INFO):
        assert PublisherWorker(BOT, None, _limiters(), worker_id="regression")._process_one() is True

    body = _body(respx.calls[0].request)
    assert body["chat_id"] == "@gdcopier"
    assert body["from_chat_id"] == "@testtest152dew"
    assert f"job={job.id}" in caplog.text
    assert "api=copyMessage" in caplog.text


@respx.mock
def test_chat_not_found_never_marks_job_published(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )
    )
    # The same description is returned by getChat when the configured
    # destination is invalid: this is a destination error, not a source error.
    respx.post(f"{API}/getChat").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )
    )
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "gdcopier")
    route = make_route(session, source, dest)
    message = make_message(session, source, text="unchanged", content_type="photo")
    session.add(
        MediaItem(message_id=message.id, position=0, kind="photo", attributes_json="{}")
    )
    job = QueueJob(
        message_id=message.id,
        route_id=route.id,
        destination_id=dest.id,
        status="pending",
        next_attempt_at=utcnow(),
    )
    session.add(job)
    session.commit()
    from app.repositories import SettingsRepository

    SettingsRepository(session).set("footer.global_template", "")
    session.commit()

    PublisherWorker(BOT, None, _limiters(), worker_id="regression-error")._process_one()

    session.refresh(job)
    assert job.status == "dead"
    assert job.error_type == "destination_unavailable"
    assert job.published_message_ids_json is None
    session.refresh(message)
    assert message.status != "published"


@respx.mock
def test_copy_text_falls_back_to_send_message_when_source_invisible(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: message to copy not found"}
        )
    )
    respx.post(f"{API}/sendMessage").mock(return_value=_ok("sendMessage"))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "@gdcopier")
    message = make_message(session, source, text="hello")
    session.commit()

    ids = PublishingEngine(BOT, None).publish(_target(message, dest, source))

    assert ids == [1]
    send_calls = [c for c in respx.calls if "sendMessage" in str(c.request.url)]
    assert len(send_calls) == 1
    assert _body(send_calls[0].request)["chat_id"] == "@gdcopier"


@respx.mock
def test_copy_media_falls_back_to_reupload_when_source_invisible(session):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: message to copy not found"}
        )
    )
    respx.post(f"{API}/sendPhoto").mock(return_value=_ok("sendPhoto"))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "gdcopier")
    message = make_message(session, source, text="old", content_type="photo", media=[{"kind": "photo"}])
    item = session.scalars(select(MediaItem).where(MediaItem.message_id == message.id)).one()
    item.attributes_json = json.dumps({"file_id": "file-id-123"})
    session.commit()

    ids = PublishingEngine(BOT, None).publish(
        _target(
            message,
            dest,
            source,
            processed=ProcessedText(text="new", entities=None, changed=True),
        )
    )

    assert ids == [1]
    send_calls = [c for c in respx.calls if "sendPhoto" in str(c.request.url)]
    assert len(send_calls) == 1
    assert _body(send_calls[0].request)["chat_id"] == "@gdcopier"


@respx.mock
def test_copy_album_falls_back_to_send_media_group(session):
    respx.post(f"{API}/copyMessages").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: message to copy not found"}
        )
    )
    respx.post(f"{API}/sendMediaGroup").mock(return_value=_ok("sendMediaGroup"))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "@gdcopier")
    parent = make_message(session, source, text="cap", content_type="album")
    for position in range(2):
        session.add(
            MediaItem(
                message_id=parent.id,
                position=position,
                kind="photo",
                attributes_json=json.dumps({"file_id": f"file-{position}"}),
            )
        )
    session.commit()
    parent.album_members = [parent]

    ids = PublishingEngine(BOT, None).publish(_target(parent, dest, source))

    assert ids == [1, 2]
    send_calls = [c for c in respx.calls if "sendMediaGroup" in str(c.request.url)]
    assert len(send_calls) == 1
    body = _body(send_calls[0].request)
    assert body["chat_id"] == "@gdcopier"
    assert [item["media"] for item in body["media"]] == ["file-0", "file-1"]


@respx.mock
def test_ambiguous_chat_not_found_with_reachable_destination_is_source_error(session, caplog):
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )
    )
    respx.post(f"{API}/getChat").mock(return_value=_ok("getChat"))
    respx.post(f"{API}/sendMessage").mock(return_value=_ok("sendMessage"))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "gdcopier")
    message = make_message(session, source, text="hello")
    session.commit()

    with caplog.at_level(logging.INFO):
        ids = PublishingEngine(BOT, None).publish(_target(message, dest, source))

    assert ids == [1]
    assert any("getChat" in str(call.request.url) for call in respx.calls)
    assert any("sendMessage" in str(call.request.url) for call in respx.calls)
    assert "error_type=source_unavailable" in caplog.text
    assert f"job=42" in caplog.text
    assert f"route_id=7" in caplog.text
    assert f"destination_id={dest.id}" in caplog.text
    assert "api=copyMessage" in caplog.text


@respx.mock
def test_ambiguous_chat_not_found_with_invalid_destination_never_reuploads(session, caplog):
    copy_route = respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )
    )
    respx.post(f"{API}/getChat").mock(
        return_value=httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )
    )
    send_route = respx.post(f"{API}/sendMessage").mock(return_value=_ok("sendMessage"))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "nonexistentdest")
    message = make_message(session, source, text="hello")
    session.commit()

    with caplog.at_level(logging.INFO), pytest.raises(DestinationUnavailableError) as exc_info:
        PublishingEngine(BOT, None).publish(_target(message, dest, source))

    assert exc_info.value.method == "copyMessage"
    assert copy_route.called
    assert not send_route.called
    assert "error_type=destination_unavailable" in caplog.text
    assert f"job=42" in caplog.text
    assert f"route_id=7" in caplog.text
    assert f"destination_id={dest.id}" in caplog.text
    assert "api=copyMessage" in caplog.text


class _RecordingTelethon:
    """Captures download paths; can fail on a chosen download call."""

    def __init__(self, fail_on_call: int | None = None) -> None:
        self.paths: list[str] = []
        self.fail_on_call = fail_on_call

    def resolve_peer(self, entity):
        return entity

    def fetch_messages(self, entity, min_id=0, limit=100, ids=None, max_id=0):
        return [SimpleNamespace(id=ids if ids is not None else min_id + 1)]

    def download_media(self, message, path):
        self.paths.append(path)
        if self.fail_on_call is not None and len(self.paths) == self.fail_on_call:
            Path(path).write_bytes(b"partial")
            raise RuntimeError("simulated download failure")
        Path(path).write_bytes(f"payload-{len(self.paths)}".encode())
        return path


def _album_with_three_files(session):
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "@gdcopier")
    parent = make_message(session, source, text="album caption", content_type="album")
    specs = [
        ("photo", {}),
        ("video", {}),
        ("document", {"file_name": "report.pdf"}),
    ]
    for position, (kind, attributes) in enumerate(specs):
        session.add(
            MediaItem(
                message_id=parent.id,
                position=position,
                kind=kind,
                attributes_json=json.dumps(attributes),
            )
        )
    session.commit()
    parent.album_members = [parent]
    return parent, dest, source


@respx.mock
def test_three_file_album_downloads_are_unique_ordered_and_cleaned(session):
    send_route = respx.post(f"{API}/sendMediaGroup").mock(
        return_value=httpx.Response(
            200, json={"ok": True, "result": [{"message_id": 21}, {"message_id": 22}, {"message_id": 23}]}
        )
    )
    parent, dest, source = _album_with_three_files(session)
    telethon = _RecordingTelethon()

    processed = ProcessedText(text="new album caption", entities=None, changed=True)
    ids = PublishingEngine(BOT, telethon).publish(
        _target(parent, dest, source, processed=processed, strategy="reupload")
    )

    assert ids == [21, 22, 23]
    assert len(telethon.paths) == 3
    assert len(set(telethon.paths)) == 3
    assert [Path(path).suffix for path in telethon.paths] == [".jpg", ".mp4", ".pdf"]
    assert all(not Path(path).exists() for path in telethon.paths)

    content = send_route.calls[0].request.content.decode("utf-8", "replace")
    assert content.index("attach://media0") < content.index("attach://media1") < content.index("attach://media2")
    assert "new album caption" in content


@respx.mock
def test_album_one_download_failure_cleans_all_partial_files(session):
    send_route = respx.post(f"{API}/sendMediaGroup").mock(return_value=_ok("sendMediaGroup"))
    parent, dest, source = _album_with_three_files(session)
    telethon = _RecordingTelethon(fail_on_call=2)

    with pytest.raises(RuntimeError, match="simulated download failure"):
        PublishingEngine(BOT, telethon).publish(_target(parent, dest, source, strategy="reupload"))

    assert len(telethon.paths) == 2
    assert telethon.paths[0] != telethon.paths[1]
    assert all(not Path(path).exists() for path in telethon.paths)
    assert not send_route.called


@respx.mock
def test_send_media_group_supports_file_uploads():
    respx.post(f"{API}/sendMediaGroup").mock(return_value=_ok("sendMediaGroup"))

    result = BOT.send_media_group(
        "@gdcopier",
        [
            {"type": "photo", "media": io.BytesIO(b"first-photo"), "caption": "album"},
            {"type": "photo", "media": io.BytesIO(b"second-photo")},
        ],
    )

    assert [item["message_id"] for item in result] == [1, 2]
    request = respx.calls[0].request
    content = request.content.decode("utf-8", "replace")
    assert 'name="chat_id"' in content and "@gdcopier" in content
    assert "attach://media0" in content and "attach://media1" in content
    assert "first-photo" in content and "second-photo" in content


class _LocalFileTelethon:
    """Minimal stand-in that writes a local file instead of downloading media."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def resolve_peer(self, entity):
        return entity

    def fetch_messages(self, entity, min_id=0, limit=100, ids=None, max_id=0):
        return [SimpleNamespace(id=ids if ids is not None else min_id + 1)]

    def download_media(self, message, path):
        Path(path).write_bytes(self.payload)
        return path


@respx.mock
def test_multipart_upload_json_encodes_message_entities():
    """Regression for job #9: mention entities broke local photo uploads."""
    respx.post(f"{API}/sendPhoto").mock(return_value=_ok("sendPhoto"))
    entities = [{"type": "mention", "offset": 24, "length": 8}]

    result = BOT.send_photo(
        "@gdcopier",
        io.BytesIO(b"photo-bytes"),
        caption="قطره ای از قدرت پول : @llFreak l سروتونین",
        caption_entities=entities,
    )

    assert result["message_id"] == 1
    content = respx.calls[0].request.content.decode("utf-8", "replace")
    assert 'name="caption_entities"' in content
    assert json.dumps(entities, ensure_ascii=False, separators=(",", ":")) in content


@respx.mock
def test_publisher_local_photo_upload_with_caption_entities(session):
    """End-to-end publisher regression using the exact job #9 entity shape."""
    respx.post(f"{API}/copyMessage").mock(
        return_value=httpx.Response(
            400,
            json={"ok": False, "error_code": 400, "description": "Bad Request: message to copy not found"},
        )
    )
    respx.post(f"{API}/sendPhoto").mock(return_value=_ok("sendPhoto"))
    source = make_source(session, "testtest152dew")
    dest = make_destination(session, "@gdcopier")
    source_text = "قطره ای از قدرت پول : @llFreak l سروتونین"
    caption = source_text + "\n#gdcopier"
    entities = [{"type": "mention", "offset": 24, "length": 8}]
    message = make_message(session, source, text=source_text, content_type="photo", media=[{"kind": "photo"}])
    item = session.scalars(select(MediaItem).where(MediaItem.message_id == message.id)).one()
    item.attributes_json = json.dumps({})
    session.commit()
    engine = PublishingEngine(BOT, _LocalFileTelethon(b"photo-bytes"))

    ids = engine.publish(
        _target(
            message,
            dest,
            source,
            processed=ProcessedText(text=caption, entities=entities, changed=True),
        )
    )

    assert ids == [1]
    send_calls = [c for c in respx.calls if "sendPhoto" in str(c.request.url)]
    assert len(send_calls) == 1
    content = send_calls[0].request.content.decode("utf-8", "replace")
    assert 'name="chat_id"' in content and "@gdcopier" in content
    assert json.dumps(entities, ensure_ascii=False, separators=(",", ":")) in content
