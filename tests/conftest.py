"""Shared pytest fixtures.

Environment variables are set before any `app.*` import so the application
binds to an isolated test database. No real Telegram credentials are used.
"""
from __future__ import annotations

import os
import tempfile

_TEST_DIR = tempfile.mkdtemp(prefix="tg-copier-test-")
os.environ["DATA_DIR"] = _TEST_DIR
os.environ["SECRET_KEY"] = "test-secret-key-not-for-production"
os.environ["BOT_TOKEN"] = "123456:TESTBOTTOKEN"
# Empty strings (not just absent): python-dotenv would otherwise pull the
# user's real credentials from a local .env into the test environment.
os.environ["API_ID"] = ""
os.environ["API_HASH"] = ""
os.environ["BOT_API_PROXY"] = ""
os.environ["MT_PROTO_PROXY"] = ""

import pytest
from sqlalchemy import delete, text

from app.db import SessionLocal, engine
from app.models import (
    AdDetection,
    AdKeyword,
    ActivityLog,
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
)
from app.repositories import SettingsRepository
from werkzeug.security import generate_password_hash

ALL_TABLES = (
    PublishingLog, ApiError, ActivityLog, AdDetection, Review, QueueJob, MediaItem,
    Message, ReplacementRule, FilterRule, UsernameListEntry, DomainListEntry,
    AdKeyword, Route, Destination, Source, Setting, Admin,
)


@pytest.fixture(autouse=True)
def clean_db():
    """Recreate a clean schema + defaults before every test."""
    from app.models import Base
    from app.queue.worker import clear_active_attempts
    from app.web.auth import login_throttler
    from app.web.events_api import _active_streams

    login_throttler.reset()
    clear_active_attempts()
    _active_streams.clear()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as session:
        SettingsRepository(session).seed_defaults()
        session.commit()
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture
def session():
    with SessionLocal() as s:
        yield s
        s.rollback()


def make_source(session, username="testchannel", **kwargs):
    source = Source(username=username, title=username, is_active=True, monitor_interval=60, **kwargs)
    session.add(source)
    session.flush()
    return source


def make_destination(session, chat_id="@destchannel", **kwargs):
    destination = Destination(chat_id=chat_id, name=chat_id, is_active=True, **kwargs)
    session.add(destination)
    session.flush()
    return destination


def make_route(session, source, destination, **kwargs):
    route = Route(source_id=source.id, destination_id=destination.id, is_active=True, **kwargs)
    session.add(route)
    session.flush()
    return route


def make_message(session, source, text=None, content_type="text", **kwargs):
    from app.processing.duplicates import content_hash, text_hash

    media = kwargs.pop("media", [])
    message = Message(
        source_id=source.id,
        source_message_id=kwargs.pop("source_message_id", 1000 + (source.id or 1)),
        content_type=content_type,
        text=text,
        status=kwargs.pop("status", "collected"),
        content_hash="x",
        **kwargs,
    )
    session.add(message)
    session.flush()
    for position, item in enumerate(media):
        session.add(MediaItem(message_id=message.id, position=position, kind=item["kind"], attributes_json="{}"))
    session.flush()
    message.content_hash = content_hash(message.content_type, message.text, media)
    message.normalized_text_hash = text_hash(message.text)
    session.flush()
    return message


def make_admin(session, username="admin", password="password123"):
    admin = Admin(username=username, password_hash=generate_password_hash(password))
    session.add(admin)
    session.flush()
    return admin


@pytest.fixture
def sources_and_destination(session):
    source = make_source(session)
    destination = make_destination(session)
    session.commit()
    return source, destination


@pytest.fixture
def web_app():
    from app.web import create_app

    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    return app


@pytest.fixture
def client(web_app):
    with SessionLocal() as session:
        make_admin(session)
        session.commit()
    return web_app.test_client()


@pytest.fixture
def logged_in_client(client):
    client.post("/login", data={"username": "admin", "password": "password123"})
    return client
