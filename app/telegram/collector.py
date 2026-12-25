"""Message collector: monitors source channels and stores new content.

Runs as a background thread. Albums (media groups) are buffered in the
database and finalized after a grace period so they are published as a
single unit, even across application restarts.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from telethon.errors import FloodWaitError

from app.db import call_with_db_lock_retry, session_scope
from app.events import emit
from app.logging_config import get_logger
from app.models import Message, Source, utcnow
from app.processing import pipeline as processing_pipeline
from app.processing.duplicates import content_hash, text_hash
from app.repositories import MessageRepository
from app.security_utils import redact_text
from app.telegram.client import TelegramNotConnectedError

logger = get_logger(__name__)

_ENTITY_TYPE_MAP = {
    "MessageEntityTextUrl": "text_link",
    "MessageEntityMentionName": "text_mention",
    "MessageEntityUrl": "url",
    "MessageEntityBold": "bold",
    "MessageEntityItalic": "italic",
    "MessageEntityUnderline": "underline",
    "MessageEntityStrikethrough": "strikethrough",
    "MessageEntitySpoiler": "spoiler",
    "MessageEntityCode": "code",
    "MessageEntityPre": "pre",
    "MessageEntityBlockquote": "blockquote",
    "MessageEntityHashtag": "hashtag",
    "MessageEntityCashtag": "cashtag",
    "MessageEntityMention": "mention",
    "MessageEntityEmail": "email",
    "MessageEntityPhone": "phone_number",
    "MessageEntityBotCommand": "bot_command",
    "MessageEntityCustomEmoji": "custom_emoji",
    "MessageEntityBankCard": "bank_card",
}


def extract_entities(tg_message: Any) -> list[dict] | None:
    entities = getattr(tg_message, "entities", None) or []
    result = []
    for ent in entities:
        name = ent.__class__.__name__
        item: dict[str, Any] = {
            "type": _ENTITY_TYPE_MAP.get(name, name.removeprefix("MessageEntity").lower()),
            "offset": getattr(ent, "offset", 0),
            "length": getattr(ent, "length", 0),
        }
        if item["type"] == "text_link":
            item["url"] = getattr(ent, "url", "")
        if item["type"] == "text_mention":
            item["user_id"] = getattr(getattr(ent, "user_id", None), "user_id", None) or getattr(ent, "user_id", None)
        if item["type"] == "pre":
            item["language"] = getattr(ent, "language", "")
        if item["type"] == "custom_emoji":
            item["document_id"] = getattr(ent, "document_id", None)
        result.append(item)
    return result or None


def extract_buttons(tg_message: Any) -> list[list[dict]] | None:
    buttons = getattr(tg_message, "buttons", None) or []
    result = []
    for row in buttons or []:
        parsed_row = []
        for button in row or []:
            if hasattr(button, "url") and button.url:
                parsed_row.append({"text": getattr(button, "text", "") or "", "url": button.url})
        if parsed_row:
            result.append(parsed_row)
    return result or None


def media_kind_of(tg_message: Any) -> str | None:
    if getattr(tg_message, "photo", None) is not None:
        return "photo"
    if getattr(tg_message, "video", None) is not None:
        return "video"
    if getattr(tg_message, "video_note", None) is not None:
        return "video_note"
    if getattr(tg_message, "animation", None) is not None:
        return "animation"
    if getattr(tg_message, "sticker", None) is not None:
        return "sticker"
    if getattr(tg_message, "voice", None) is not None:
        return "voice"
    if getattr(tg_message, "poll", None) is not None:
        return "poll"
    document = getattr(tg_message, "document", None)
    if document is not None:
        mime = getattr(document, "mime_type", "") or ""
        if mime.startswith("video/"):
            return "animation" if "gif" in mime else "video"
        if mime.startswith("audio/"):
            for attr in getattr(document, "attributes", []) or []:
                if attr.__class__.__name__ == "DocumentAttributeAudio":
                    return "voice" if getattr(attr, "voice", False) else "audio"
            return "audio"
        return "document"
    if getattr(tg_message, "audio", None) is not None:
        return "audio"
    return None


def media_attributes(tg_message: Any, kind: str) -> dict:
    attrs: dict[str, Any] = {}
    media = getattr(tg_message, kind, None) if kind != "poll" else None
    if media is None and kind in ("document", "video", "audio", "voice", "animation"):
        media = getattr(tg_message, "document", None)
    if media is None:
        return attrs

    def read(name: str) -> Any:
        if isinstance(media, dict):
            return media.get(name)
        return getattr(media, name, None)

    for name in ("width", "height", "duration", "mime_type", "file_name", "size"):
        value = read(name)
        if value is None and name == "width":
            value = read("w")
        if value is None and name == "height":
            value = read("h")
        if value is not None:
            attrs[name] = value
    return attrs


def extract_content(tg_message: Any) -> dict:
    kind = media_kind_of(tg_message)
    text = getattr(tg_message, "text", None) or None
    return {
        "content_type": kind or "text",
        "text": text,
        "entities": extract_entities(tg_message),
        "buttons": extract_buttons(tg_message),
        "media_kind": kind,
        "media_attributes": media_attributes(tg_message, kind) if kind else {},
        "grouped_id": getattr(tg_message, "grouped_id", None),
    }


class CollectorWorker(threading.Thread):
    def __init__(
        self,
        telethon_manager: Any,
        interval: int = 10,
        album_grace_seconds: int = 15,
        stop_event: threading.Event | None = None,
    ) -> None:
        super().__init__(name="collector", daemon=True)
        self.telethon = telethon_manager
        self.interval = interval
        self.album_grace = timedelta(seconds=album_grace_seconds)
        self.stop_event = stop_event or threading.Event()
        self._wake = threading.Event()
        self._cooldowns: dict[int, float] = {}
        self._running = False
        self._last_error: str | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def wake(self) -> None:
        self._wake.set()

    def run(self) -> None:
        logger.info("collector worker started (interval=%ss)", self.interval)
        self._running = True
        try:
            while not self.stop_event.is_set():
                try:
                    # A SQLite writer lock is transient; retry the whole tick
                    # after a rollback. Dedupe by (source, message id) makes
                    # this safe even if part of the tick already committed.
                    call_with_db_lock_retry(
                        self.tick, description="collector tick", attempts=3, base_delay=0.1
                    )
                except Exception as exc:
                    self._last_error = redact_text(str(exc))[:500]
                    logger.exception("collector tick failed")
                self._wake.wait(timeout=self.interval)
                self._wake.clear()
        finally:
            self._running = False
            logger.info("collector worker stopped")

    def tick(self) -> None:
        self.finalize_albums()
        due_sources = self._due_sources()
        for source in due_sources:
            if self.stop_event.is_set():
                return
            try:
                self.collect_source(source.id)
            except Exception:
                logger.exception("collect_source failed for source=%s", source.id)

    def _due_sources(self) -> list[Source]:
        now = utcnow()
        with session_scope() as session:
            sources = session.scalars(select(Source).where(Source.is_active.is_(True))).all()
            due = []
            for source in sources:
                if time.monotonic() < self._cooldowns.get(source.id, 0.0):
                    continue
                last = source.last_checked_at
                if last is None or (now - last).total_seconds() >= (source.monitor_interval or 60):
                    due.append(source)
            return due

    def collect_source(self, source_id: int) -> None:
        with session_scope() as session:
            source = session.get(Source, source_id)
            if source is None or not source.is_active:
                return
            identifier = source.username or (str(source.peer_id) if source.peer_id else None)
            if not identifier:
                return
            # Let a stopped manager restart before any MTProto request. A
            # failed restart is reported by resolve_peer as disconnected.
            ensure = getattr(self.telethon, "ensure_connected", None)
            if callable(ensure) and not getattr(self.telethon, "connected", False):
                try:
                    ensure()
                except Exception:
                    pass
            # A connected-but-unauthorized client fails every resolve with an
            # auth RPC error. Wait for the operator to sign in instead.
            if not getattr(self.telethon, "authorized", True):
                if source.connection_status != "auth_failed":
                    source.connection_status = "auth_failed"
                    source.connection_error = "Telegram account is not authorized (sign in from the Telegram page)"
                    source.error_count = (source.error_count or 0) + 1
                    logger.warning("source %s waiting for Telegram sign-in", source.username)
                    emit("source_updated", {"source_id": source.id, "connection_status": source.connection_status})
                self._cooldowns[source.id] = time.monotonic() + 15.0
                return
            try:
                entity = self.telethon.resolve_peer(identifier)
            except FloodWaitError as exc:
                wait_seconds = max(1, int(getattr(exc, "seconds", 5)))
                self._cooldowns[source.id] = time.monotonic() + wait_seconds
                source.connection_status = "rate_limited"
                source.connection_error = f"Telegram FloodWait; retry in {wait_seconds}s"
                logger.warning("source %s rate limited for %ss", source.username, wait_seconds)
                source.error_count = (source.error_count or 0) + 1
                emit("source_updated", {"source_id": source.id, "connection_status": source.connection_status})
                return
            except TelegramNotConnectedError as exc:
                reported = getattr(self.telethon, "connection_status", "disconnected")
                source.connection_status = reported if reported in {
                    "disconnected", "reconnecting", "rate_limited", "auth_failed"
                } else "disconnected"
                source.connection_error = redact_text(exc)[:500]
                # Keep the source due for the next tick, but avoid a tight loop.
                self._cooldowns[source.id] = time.monotonic() + 5.0
                source.error_count = (source.error_count or 0) + 1
                logger.warning(
                    "source %s waiting for Telegram (%s)", source.username, source.connection_status
                )
                emit("source_updated", {"source_id": source.id, "connection_status": source.connection_status})
                return
            except Exception as exc:
                source.connection_status = "error"
                source.connection_error = redact_text(exc)[:500]
                source.last_checked_at = utcnow()
                logger.warning("source %s unreachable: %s", source.username, redact_text(exc))
                source.error_count = (source.error_count or 0) + 1
                emit("source_updated", {"source_id": source.id, "connection_status": source.connection_status})
                return

            source.connection_status = "connected"
            source.connection_error = None
            if source.title == "":
                source.title = getattr(entity, "title", "") or identifier
            source.last_checked_at = utcnow()

            min_id = source.last_message_id or 0
            max_id = 0  # 0 = no upper bound on the first (newest) page
            collected = 0
            try:
                for _round in range(10):  # catch-up loop, bounded
                    messages = self.telethon.fetch_messages(entity, min_id=min_id, max_id=max_id, limit=200)
                    if not messages:
                        break
                    for tg_message in reversed(messages):
                        if self._store_message(session, source, tg_message):
                            collected += 1
                        if tg_message.id > (source.last_message_id or 0):
                            source.last_message_id = tg_message.id
                    if len(messages) < 200:
                        break
                    # Messages arrive newest-first; continue with the page just
                    # below the oldest message fetched so far.
                    max_id = messages[-1].id - 1
            except TelegramNotConnectedError as exc:
                reported = getattr(self.telethon, "connection_status", "disconnected")
                source.connection_status = reported if reported in {
                    "disconnected", "reconnecting", "rate_limited", "auth_failed"
                } else "disconnected"
                source.connection_error = redact_text(exc)[:500]
                self._cooldowns[source.id] = time.monotonic() + 5.0
                logger.warning(
                    "source %s lost Telegram connection while fetching (%s)",
                    source.username,
                    source.connection_status,
                )
                emit("source_updated", {"source_id": source.id, "connection_status": source.connection_status})
                return
            if collected:
                logger.info("source %s: collected %s new message(s)", source.username, collected)
                emit("source_updated", {"source_id": source.id, "collected": collected})

    def _store_message(self, session: Session, source: Source, tg_message: Any) -> bool:
        repo = MessageRepository(session)
        if repo.exists(source.id, tg_message.id):
            return False
        content = extract_content(tg_message)
        grouped_id = content["grouped_id"]
        row = Message(
            source_id=source.id,
            source_message_id=tg_message.id,
            media_group_id=grouped_id,
            content_type=content["content_type"],
            text=content["text"],
            entities_json=json.dumps(content["entities"]) if content["entities"] else None,
            buttons_json=json.dumps(content["buttons"]) if content["buttons"] else None,
            status="grouped" if grouped_id else "collected",
        )
        session.add(row)
        session.flush()
        media_items = []
        if content["media_kind"]:
            from app.repositories import MediaItemRepository

            MediaItemRepository(session).add(row.id, 0, content["media_kind"], content["media_attributes"])
            media_items = [{"kind": content["media_kind"], **content["media_attributes"]}]
        row.content_hash = content_hash(row.content_type, row.text, media_items)
        row.normalized_text_hash = text_hash(row.text)
        session.flush()

        source.collected_count = (source.collected_count or 0) + 1
        if not grouped_id:
            try:
                processing_pipeline.process_collected_message(session, row.id)
            except Exception:
                logger.exception("pipeline failed for message=%s", row.id)
                row.status = "failed"
                row.reject_reason = "pipeline_error"
        return True

    def finalize_albums(self) -> None:
        with session_scope() as session:
            repo = MessageRepository(session)
            groups = repo.unfinished_groups(self.album_grace)
            for source_id, group_id in groups:
                try:
                    self._finalize_group(session, source_id, group_id)
                except Exception:
                    logger.exception("album finalization failed for source=%s group=%s", source_id, group_id)

    def _finalize_group(self, session: Session, source_id: int, group_id: int) -> None:
        members = session.scalars(
            select(Message)
            .where(Message.source_id == source_id, Message.media_group_id == group_id)
            .order_by(Message.source_message_id)
        ).all()
        if not members:
            return
        parent = next((m for m in members if m.status != "grouped"), None)
        if parent is not None:
            # Album was already finalized; attach late members to the parent.
            for member in members:
                if member.id != parent.id and member.album_parent_id is None:
                    member.album_parent_id = parent.id
            logger.warning(
                "late member(s) joined finalized album source=%s group=%s; not republished",
                source_id,
                group_id,
            )
            return

        if len(members) == 1:
            member = members[0]
            member.status = "collected"
            member.media_group_id = None
            processing_pipeline.process_collected_message(session, member.id)
            return

        parent = members[0]
        parent.content_type = "album"
        parent.status = "collected"
        from app.repositories import MediaItemRepository

        media_repo = MediaItemRepository(session)
        # The parent already carries its own media item; append the other
        # members' media after it, preserving message order.
        parent_positions = [i.position for i in parent.media_items]
        position = (max(parent_positions) + 1) if parent_positions else 0
        for member in members:
            if member.id == parent.id:
                continue
            member.album_parent_id = parent.id
            for item in sorted(member.media_items, key=lambda i: i.position):
                media_repo.add(parent.id, position, item.kind, json.loads(item.attributes_json) if item.attributes_json else {})
                position += 1
        session.flush()
        processing_pipeline.process_collected_message(session, parent.id)
        logger.info(
            "album finalized source=%s group=%s items=%s",
            source_id,
            group_id,
            len(members),
        )


__all__ = ["CollectorWorker", "extract_content", "extract_entities", "extract_buttons"]
