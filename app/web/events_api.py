"""Live monitoring: Server-Sent Events stream + JSON status snapshot."""
from __future__ import annotations

import json
import threading
import time

from flask import Blueprint, Response, g, jsonify
from flask_login import current_user, login_required
from sqlalchemy import func, select

from app.events import bus
from app.models import Destination, Message, QueueJob, Source
from app.repositories import QueueJobRepository, SettingsRepository
from app.runtime import app as runtime

bp = Blueprint("api", __name__)

_MAX_STREAMS_PER_USER = 2
_MAX_STREAM_SECONDS = 10 * 60
_active_streams: dict[str, int] = {}
_stream_lock = threading.Lock()


def _stream_key() -> str:
    return str(current_user.get_id() or "anonymous")


@bp.route("/api/events")
@login_required
def events():
    """SSE stream of live system events with keepalives and hard limits."""
    key = _stream_key()
    with _stream_lock:
        if _active_streams.get(key, 0) >= _MAX_STREAMS_PER_USER:
            return Response("too many event streams", status=429, mimetype="text/plain")
        _active_streams[key] = _active_streams.get(key, 0) + 1

    released = False

    def release():
        nonlocal released
        if released:
            return
        released = True
        with _stream_lock:
            remaining = _active_streams.get(key, 1) - 1
            if remaining <= 0:
                _active_streams.pop(key, None)
            else:
                _active_streams[key] = remaining

    def generate():
        subscriber_id, queue = bus.subscribe()
        try:
            yield "retry: 3000\n\n"
            yield "data: " + json.dumps({"type": "hello", "payload": {}, "ts": time.time()}) + "\n\n"
            deadline = time.monotonic() + _MAX_STREAM_SECONDS
            while time.monotonic() < deadline:
                timeout = min(15.0, max(0.0, deadline - time.monotonic()))
                try:
                    event = queue.get(timeout=timeout)
                    yield "data: " + json.dumps(event, ensure_ascii=False, default=str) + "\n\n"
                except Exception:  # queue.Empty on timeout -> keepalive
                    yield ": keepalive\n\n"
            yield "event: close\ndata: \"stream lifetime exceeded\"\n\n"
        finally:
            bus.unsubscribe(subscriber_id)

    response = Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
    # Flask closes responses even when the generator is never iterated.
    response.call_on_close(release)
    return response


@bp.route("/api/status")
@login_required
def status():
    with g.session as session:
        counts = QueueJobRepository(session).counts()
        sources = [
            {
                "id": s.id,
                "username": s.username,
                "title": s.title,
                "is_active": s.is_active,
                "connection_status": s.connection_status,
                "last_checked_at": s.last_checked_at.isoformat() if s.last_checked_at else None,
            }
            for s in session.scalars(select(Source)).all()
        ]
        destinations = [
            {"id": d.id, "chat_id": d.chat_id, "name": d.name, "is_active": d.is_active}
            for d in session.scalars(select(Destination)).all()
        ]
        review_count = session.scalar(select(func.count(Message.id)).where(Message.status == "review")) or 0
        settings = SettingsRepository(session).get("queue.publishing_enabled", True)
    return jsonify(
        {
            "queue": counts,
            "sources": sources,
            "destinations": destinations,
            "review_count": review_count,
            "publishing_enabled": settings,
            "telegram": runtime.telethon.connection_status,
            "workers": {
                "collector": any(t.name == "collector" and t.is_alive() for t in runtime.threads),
                "publishers": sum(
                    1 for t in runtime.threads if t.name.startswith("publisher-") and t.is_alive()
                ),
            },
        }
    )
