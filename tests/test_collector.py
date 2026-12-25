"""Collector: message extraction, dedupe, album finalization (fake Telethon)."""
from datetime import timedelta

from sqlalchemy import select

from app.models import Message, QueueJob, Source, utcnow
from app.telegram.client import TelegramNotConnectedError
from app.telegram.collector import CollectorWorker, extract_content, extract_entities, extract_buttons


class MessageEntityBold:
    def __init__(self, offset, length):
        self.offset = offset
        self.length = length


class FakeButton:
    def __init__(self, text, url=None):
        self.text = text
        self.url = url


class FakeMessage:
    def __init__(self, id, text="", grouped_id=None, photo=False, entities=None, buttons=None):
        self.id = id
        self.message = text
        self.text = text
        self.grouped_id = grouped_id
        self.photo = {"width": 100, "height": 80} if photo else None
        self.video = None
        self.video_note = None
        self.animation = None
        self.sticker = None
        self.voice = None
        self.audio = None
        self.document = None
        self.poll = None
        self.entities = entities or []
        self.buttons = buttons or None


class FakeTelethon:
    """Emulates Telethon ordering: messages arrive newest-first, filtered by
    min_id/max_id (0 = unbounded) or by exact ids, capped at ``limit``."""

    def __init__(self, messages):
        self.messages = list(messages)
        self.resolved = 0

    def resolve_peer(self, identifier):
        self.resolved += 1
        return {"title": "Fake Channel"}

    def fetch_messages(self, entity, min_id=0, limit=100, ids=None, max_id=0):
        pool = self.messages
        if ids is not None:
            pool = [m for m in pool if m.id == ids]
        else:
            pool = [m for m in pool if m.id >= min_id and (not max_id or m.id <= max_id)]
        return sorted(pool, key=lambda m: m.id, reverse=True)[:limit]


def test_extract_content_basic():
    msg = FakeMessage(id=10, text="hello", entities=[MessageEntityBold(0, 5)])
    content = extract_content(msg)
    assert content["content_type"] == "text"
    assert content["text"] == "hello"
    assert content["entities"][0]["type"] == "bold"


def test_extract_content_photo():
    msg = FakeMessage(id=11, text="caption", photo=True)
    content = extract_content(msg)
    assert content["content_type"] == "photo"
    assert content["media_attributes"]["width"] == 100


def test_extract_buttons():
    msg = FakeMessage(id=12, text="click", buttons=[[FakeButton("buy", "https://shop.com")]])
    buttons = extract_buttons(msg)
    assert buttons == [[{"text": "buy", "url": "https://shop.com"}]]


def test_collector_stores_and_dedupes(session):
    source = Source(username="chan", title="chan", is_active=True, monitor_interval=60)
    session.add(source)
    session.commit()
    fake = FakeTelethon([FakeMessage(id=5, text="first"), FakeMessage(id=6, text="second")])
    worker = CollectorWorker(fake, stop_event=__import__("threading").Event())
    worker.collect_source(source.id)
    session.refresh(source)
    rows = session.scalars(select(Message).where(Message.source_id == source.id)).all()
    assert len(rows) == 2
    assert source.last_message_id == 6
    assert source.collected_count == 2
    assert source.connection_status == "connected"

    # Re-collecting the same range adds nothing (dedupe by source+message id).
    worker.collect_source(source.id)
    session.refresh(source)
    rows = session.scalars(select(Message).where(Message.source_id == source.id)).all()
    assert len(rows) == 2
    assert source.collected_count == 2


def test_collector_handles_unreachable_source(session):
    class FailingTelethon:
        def resolve_peer(self, identifier):
            raise RuntimeError("peer not found")

        def fetch_messages(self, *a, **k):
            return []

    source = Source(username="gone", title="gone", is_active=True)
    session.add(source)
    session.commit()
    worker = CollectorWorker(FailingTelethon())
    worker.collect_source(source.id)
    session.refresh(source)
    assert source.connection_status == "error"
    assert source.error_count == 1


def test_collector_waits_for_reconnect_without_marking_source_dead(session):
    class DisconnectedTelethon:
        connection_status = "reconnecting"

        def ensure_connected(self):
            return False

        def resolve_peer(self, identifier):
            raise TelegramNotConnectedError("Telegram client is not connected")

    source = Source(username="offline", title="offline", is_active=True)
    session.add(source)
    session.commit()
    original_last_checked = source.last_checked_at
    worker = CollectorWorker(DisconnectedTelethon())
    worker.collect_source(source.id)

    session.refresh(source)
    assert source.connection_status == "reconnecting"
    assert source.last_checked_at == original_last_checked
    assert source.error_count == 1
    assert worker._cooldowns[source.id] > 0


def test_collector_waits_for_authorization_without_error_spam(session):
    class UnauthorizedTelethon:
        connected = True
        authorized = False

        def ensure_connected(self):
            return True

        def resolve_peer(self, identifier):
            raise AssertionError("must not resolve while unauthorized")

    source = Source(username="chan", title="chan", is_active=True)
    session.add(source)
    session.commit()
    worker = CollectorWorker(UnauthorizedTelethon())
    worker.collect_source(source.id)

    session.refresh(source)
    assert source.connection_status == "auth_failed"
    assert source.error_count == 1
    assert worker._cooldowns[source.id] > 0

    # Repeated checks must not spam Telegram or inflate the error counter.
    worker.collect_source(source.id)
    session.refresh(source)
    assert source.error_count == 1


def test_album_finalization_creates_single_job(session):
    from tests.conftest import make_destination, make_route

    source = Source(username="chan", title="chan", is_active=True)
    session.add(source)
    session.commit()
    destination = make_destination(session, "@albumdest")
    make_route(session, source, destination)
    session.commit()
    fake = FakeTelethon([
        FakeMessage(id=1, text="album caption", grouped_id=777, photo=True),
        FakeMessage(id=2, text="", grouped_id=777, photo=True),
        FakeMessage(id=3, text="", grouped_id=777, photo=True),
    ])
    worker = CollectorWorker(fake, album_grace_seconds=15)
    worker.collect_source(source.id)

    # Nothing finalized yet: members stay grouped.
    members = session.scalars(select(Message).where(Message.media_group_id == 777)).all()
    assert len(members) == 3
    assert all(m.status == "grouped" for m in members)

    # Age the members past the grace period, then finalize.
    for m in members:
        m.collected_at = utcnow() - timedelta(seconds=30)
    session.commit()
    worker.finalize_albums()
    session.expire_all()

    parent = session.scalar(
        select(Message).where(Message.source_id == source.id, Message.content_type == "album")
    )
    assert parent is not None
    assert parent.status == "queued"
    assert len(parent.media_items) == 3
    jobs = session.scalars(select(QueueJob).where(QueueJob.message_id == parent.id)).all()
    assert len(jobs) == 1
    assert jobs[0].destination_id == destination.id


def test_single_message_album_becomes_normal_post(session):
    from tests.conftest import make_destination, make_route

    source = Source(username="chan", title="chan", is_active=True)
    session.add(source)
    session.commit()
    destination = make_destination(session, "@singledest")
    make_route(session, source, destination)
    session.commit()
    fake = FakeTelethon([FakeMessage(id=9, text="solo", grouped_id=999)])
    worker = CollectorWorker(fake, album_grace_seconds=15)
    worker.collect_source(source.id)
    row = session.scalar(select(Message).where(Message.source_id == source.id))
    row.collected_at = utcnow() - timedelta(seconds=30)
    session.commit()
    worker.finalize_albums()
    session.expire_all()
    session.refresh(row)
    assert row.status == "queued"
    assert row.media_group_id is None


def test_incremental_collection_only_fetches_new(session):
    source = Source(username="chan", title="chan", is_active=True, last_message_id=4)
    session.add(source)
    session.commit()
    fake = FakeTelethon([FakeMessage(id=5, text="new one")])
    worker = CollectorWorker(fake)
    worker.collect_source(source.id)
    session.refresh(source)
    assert source.last_message_id == 5
    assert source.collected_count == 1


def test_collector_catches_up_across_multiple_pages(session):
    """A backlog larger than one page must be drained completely."""
    source = Source(username="chan", title="chan", is_active=True)
    session.add(source)
    session.commit()
    messages = [FakeMessage(id=i, text=f"post {i}") for i in range(1, 251)]
    fake = FakeTelethon(messages)
    worker = CollectorWorker(fake)
    worker.collect_source(source.id)
    session.refresh(source)
    rows = session.scalars(select(Message).where(Message.source_id == source.id)).all()
    assert len(rows) == 250
    assert source.last_message_id == 250
    assert source.collected_count == 250
