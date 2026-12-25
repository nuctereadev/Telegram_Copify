"""Publishing engine.

Publishes collected messages to destination channels without ordinary
forwarding attribution, using the most appropriate Bot API method for each
content type:

- copyMessage / copyMessages when the content is unchanged (this preserves
  original media quality and formatting, and never exposes the source
  channel's forwarding attribution).
- sendMessage / sendMediaGroup / sendPhoto & co. when the text was modified
  (identity replacement, footer) or the operator forces a re-upload.

If Telegram rejects a copy because the bot cannot see the source channel
(not a member, message not found), the engine falls back to an MTProto
re-upload through the authorized user session. Protected content cannot be
downloaded; in that case publishing fails explicitly and is never marked
successful.
"""
from __future__ import annotations

import json
import logging
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.file_permissions import restrict_path
from app.processing.text_processor import ProcessedText
from app.telegram.bot_api import ApiError, BotApi
from app.telegram.chat_ids import normalize_chat_id

logger = logging.getLogger(__name__)

CAPTIONABLE = {"photo", "video", "document", "audio", "voice", "animation"}
# Values are BotApi Python method names; the Telegram API method name used in
# logs is derived from them (send_video_note -> sendVideoNote).
MEDIA_KIND_TO_API = {
    "photo": "send_photo",
    "video": "send_video",
    "document": "send_document",
    "audio": "send_audio",
    "voice": "send_voice",
    "video_note": "send_video_note",
    "animation": "send_animation",
    "sticker": "send_sticker",
}


def _telegram_api_method(bot_method: str) -> str:
    head, *rest = bot_method.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


@dataclass
class PublishTarget:
    message: Any  # Message ORM row
    destination: Any  # Destination ORM row
    source: Any  # Source ORM row
    processed: ProcessedText
    from_chat_id: str
    strategy: str = "copy"
    job_id: int | None = None
    route_id: int | None = None


class DestinationUnavailableError(Exception):
    """The destination chat cannot receive the publish attempt.

    Raised from a copy error only after the destination itself was checked.
    It is a fatal, operator-actionable failure: falling back to a re-upload
    would send to the same unusable chat and hide the real problem.
    """

    def __init__(
        self,
        description: str,
        method: str,
        *,
        job_id: int | None = None,
        route_id: int | None = None,
        destination_id: int | None = None,
    ) -> None:
        self.description = description
        self.method = method
        self.job_id = job_id
        self.route_id = route_id
        self.destination_id = destination_id
        super().__init__(f"destination unavailable on {method}: {description}")


class PublishingEngine:
    def __init__(
        self,
        bot_api: BotApi,
        telethon_manager: Any = None,
        media_dir: Path | None = None,
    ) -> None:
        self.bot = bot_api
        self.telethon = telethon_manager
        self.media_dir = media_dir or Path(tempfile.gettempdir()) / "tg-copier-media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        restrict_path(self.media_dir)

    # ---- helpers ----------------------------------------------------------
    def _chat_id(self, target: PublishTarget) -> str:
        """Destination used by every Bot API call for this job."""
        return normalize_chat_id(target.destination.chat_id)

    def _invoke(
        self,
        target: PublishTarget,
        api_method: str,
        media_type: str,
        call: Callable[[], Any],
        detail: str | None = None,
    ) -> Any:
        """Log a safe publish attempt, then call the Bot API method.

        Logged fields: job id, chosen strategy, media type, exact Telegram API
        method and the resolved destination. No tokens or hashes are included.
        """
        job_id, route_id, destination_id = self._job_ids(target)
        logger.info(
            "publish attempt job=%s route_id=%s destination_id=%s strategy=%s "
            "media_type=%s api=%s chat_id=%s%s",
            job_id,
            route_id,
            destination_id,
            target.strategy,
            media_type,
            api_method,
            self._chat_id(target),
            f" detail={detail}" if detail else "",
        )
        return call()

    @staticmethod
    def _job_ids(target: PublishTarget) -> tuple[int | str, int | str, int | str]:
        """Safe identifiers used in publish logs (no tokens, no secrets)."""
        job_id: int | str = target.job_id if target.job_id is not None else "-"
        route_id: int | str = target.route_id if target.route_id is not None else "-"
        destination_id: int | str = (
            getattr(target.destination, "id", None)
            if getattr(target.destination, "id", None) is not None
            else "-"
        )
        return job_id, route_id, destination_id

    @staticmethod
    def _copy_source_unavailable(exc: ApiError) -> bool:
        """Whether the error explicitly names a *source-side* copy problem.

        ``chat not found`` is deliberately excluded: Bot API returns it both
        for an invalid ``chat_id`` (destination) and for an invisible
        ``from_chat_id`` (source). Ambiguous cases are resolved by checking
        the destination with ``getChat`` in :meth:`_classify_copy_error`.
        """
        if exc.code != 400:
            return False
        description = exc.description.lower()
        return any(
            hint in description
            for hint in (
                "message to copy not found",
                "bot is not a member",
                "member list is inaccessible",
                "message id invalid",
            )
        )

    @staticmethod
    def _chat_not_found(exc: ApiError) -> bool:
        description = exc.description.lower()
        return "chat not found" in description or "chat_id_invalid" in description

    def _destination_is_unavailable(self, target: PublishTarget, exc: ApiError) -> bool:
        """Resolve an ambiguous 'chat not found' by asking about the destination.

        getChat is read-only and never publishes. If Telegram cannot resolve
        the configured destination either, the failure is destination-side.
        """
        try:
            self._invoke(target, "getChat", "none", lambda: self.bot.get_chat(self._chat_id(target)))
        except ApiError as probe_error:
            if self._chat_not_found(probe_error):
                return True
            # Network/timeout/flood on the probe is not evidence of a bad
            # destination. Propagate it rather than guessing and re-uploading.
            raise probe_error from exc
        return False

    def _classify_copy_error(self, target: PublishTarget, exc: ApiError) -> bool:
        """Return True for a source-side fallback, raise for a bad destination."""
        if self._copy_source_unavailable(exc):
            return True
        if exc.code != 400 or not self._chat_not_found(exc):
            return False
        if self._destination_is_unavailable(target, exc):
            job_id, route_id, destination_id = self._job_ids(target)
            logger.error(
                "publish error job=%s route_id=%s destination_id=%s api=%s "
                "error_type=destination_unavailable reason=%s",
                job_id,
                route_id,
                destination_id,
                exc.method,
                exc.description,
            )
            raise DestinationUnavailableError(
                exc.description,
                exc.method,
                job_id=target.job_id,
                route_id=target.route_id,
                destination_id=destination_id if isinstance(destination_id, int) else None,
            ) from exc
        return True

    def _try_copy(
        self,
        target: PublishTarget,
        api_method: str,
        media_type: str,
        call: Callable[[], Any],
    ) -> Any | None:
        """Try a copy call; return None only for a verified source-side failure."""
        try:
            return self._invoke(target, api_method, media_type, call)
        except ApiError as exc:
            if not self._classify_copy_error(target, exc):
                raise
            job_id, route_id, destination_id = self._job_ids(target)
            logger.warning(
                "publish error job=%s route_id=%s destination_id=%s api=%s "
                "error_type=source_unavailable reason=%s; falling back to re-upload",
                job_id,
                route_id,
                destination_id,
                api_method,
                exc.description,
            )
            return None

    def _media_items(self, target: PublishTarget) -> list[dict]:
        """Album/media rows in their original order, with position retained.

        ``position`` is required by :meth:`_download` to build a distinct local
        path for every item. Dropping it made all album items share ``-0``.
        """
        items = sorted(target.message.media_items, key=lambda m: m.position)
        return [
            {
                **(json.loads(item.attributes_json) if item.attributes_json else {}),
                "kind": item.kind,
                "position": item.position,
            }
            for item in items
        ]

    def _reply_markup(self, target: PublishTarget) -> dict | None:
        if not target.message.buttons_json:
            return None
        try:
            buttons = json.loads(target.message.buttons_json)
            if buttons:
                return {"inline_keyboard": buttons}
        except (ValueError, TypeError):
            pass
        return None

    def _caption_changed(self, target: PublishTarget) -> bool:
        return target.processed.changed and target.processed.text != (target.message.text or "")

    def _text_changed(self, target: PublishTarget) -> bool:
        original = target.message.text or ""
        return target.processed.text != original

    @staticmethod
    def _media_suffix(media: dict) -> str:
        """Bot API-compatible file extension for this media item."""
        kind = media.get("kind", "document")
        if kind == "document":
            file_name = str(media.get("file_name") or "")
            suffix = Path(file_name).suffix.lower()
            if suffix and suffix[1:].isalnum() and len(suffix) <= 16:
                return suffix
        return {
            "photo": ".jpg",
            "video": ".mp4",
            "animation": ".mp4",
            "video_note": ".mp4",
            "voice": ".ogg",
            "audio": ".ogg",
            "sticker": ".webp",
        }.get(kind, ".bin")

    def _download(self, target: PublishTarget, media: dict) -> str | None:
        """Download one media item to a unique local path via MTProto.

        Every item gets a path derived from its own DB row, position and a
        random attempt token. Albums therefore cannot overwrite each other,
        and a failed download cleans up its partial file before raising.
        """
        if self.telethon is None:
            return None
        try:
            entity = self.telethon.resolve_peer(target.source.username or str(target.source.peer_id))
        except Exception as exc:
            logger.error("cannot resolve source peer for download: %s", exc)
            return None
        # ``media["message_id"]`` is the local DB row id (messages.id), NOT a
        # Telegram id; fetching by it grabs the wrong message (no media ->
        # download fails). Use the target's Telegram id, or for albums the
        # member matching the item position.
        position = media.get("position", 0)
        message_ref = target.message.source_message_id
        if target.message.content_type == "album":
            members = getattr(target.message, "album_members", None) or []
            if position < len(members):
                message_ref = int(members[position].source_message_id)
        messages = self.telethon.fetch_messages(entity, ids=message_ref)
        if not messages:
            return None
        source_message = messages[0]
        position = media.get("position", 0)
        token = uuid.uuid4().hex[:12]
        path = self.media_dir / (
            f"job-media-{message_ref}-pos{position}-{token}{self._media_suffix(media)}"
        )
        try:
            downloaded = self.telethon.download_media(source_message, str(path))
            if downloaded:
                restrict_path(Path(downloaded))
            return downloaded
        except Exception:
            Path(path).unlink(missing_ok=True)
            raise

    # ---- single media send helpers ----------------------------------------
    def _send_media_via_file(
        self, target: PublishTarget, media: dict, caption: str, caption_entities: list[dict] | None
    ) -> dict:
        """Re-upload path: send media by file_id, falling back to a fresh download."""
        kind = media["kind"]
        file_id = media.get("file_id")
        chat_id = self._chat_id(target)
        extra: dict[str, Any] = {}
        if kind in ("video", "animation"):
            extra.update(
                duration=media.get("duration"),
                width=media.get("width"),
                height=media.get("height"),
            )
            if kind == "video":
                extra["supports_streaming"] = True
        elif kind in ("audio", "voice"):
            extra["duration"] = media.get("duration")
        elif kind == "video_note":
            extra.update(duration=media.get("duration"), length=media.get("width"))

        def send(payload: Any, detail: str) -> dict:
            bot_method = MEDIA_KIND_TO_API[kind]
            method = getattr(self.bot, bot_method)
            api_method = _telegram_api_method(bot_method)

            def call() -> dict:
                if kind in CAPTIONABLE:
                    return method(chat_id, payload, caption=caption or None, caption_entities=caption_entities, **extra)
                return method(chat_id, payload, **extra)

            return self._invoke(target, api_method, kind, call, detail)

        if file_id:
            try:
                return send(file_id, "file_id")
            except ApiError as exc:
                logger.info("file_id send failed (%s); falling back to download", exc.description)
        path = self._download(target, media)
        if not path:
            raise ApiError(0, "media download failed (protected content or network error)", "download")
        try:
            with open(path, "rb") as fh:
                return send(fh, "upload")
        finally:
            Path(path).unlink(missing_ok=True)

    def _album_reupload(
        self,
        target: PublishTarget,
        media_items: list[dict],
        caption: str,
        caption_entities: list[dict] | None,
    ) -> list[int]:
        """Re-upload an album via sendMediaGroup, with local file attachments."""
        chat_id = self._chat_id(target)
        opened: list[Any] = []
        downloaded: list[str] = []
        media: list[dict[str, Any]] = []
        try:
            for index, item in enumerate(media_items):
                file_id = item.get("file_id")
                if file_id:
                    media_value: Any = file_id
                else:
                    path = self._download(target, item)
                    if not path:
                        raise ApiError(0, "media download failed (protected content or network error)", "download")
                    # Track the path before opening so cleanup also runs if
                    # open() itself fails after a successful download.
                    downloaded.append(path)
                    handle = open(path, "rb")
                    opened.append(handle)
                    media_value = handle
                entry: dict[str, Any] = {"type": item["kind"], "media": media_value}
                if index == 0 and caption:
                    entry["caption"] = caption
                    entry["caption_entities"] = caption_entities
                media.append(entry)
            result = self._invoke(
                target, "sendMediaGroup", "album", lambda: self.bot.send_media_group(chat_id, media)
            )
            return [int(r["message_id"]) for r in result]
        finally:
            for handle in opened:
                handle.close()
            for path in downloaded:
                Path(path).unlink(missing_ok=True)

    # ---- main entry ---------------------------------------------------------
    def publish(self, target: PublishTarget) -> list[int]:
        """Publish one job. Returns the list of destination message ids."""
        message = target.message
        chat_id = self._chat_id(target)
        caption = target.processed.text
        caption_entities = target.processed.entities
        reply_markup = self._reply_markup(target)

        if message.content_type == "text":
            if not self._text_changed(target) and target.strategy in ("copy", "auto"):
                result = self._try_copy(
                    target,
                    "copyMessage",
                    "text",
                    lambda: self.bot.copy_message(chat_id, target.from_chat_id, message.source_message_id),
                )
                if result is not None:
                    return [int(result["message_id"])]
                # Source not visible to the bot: send the processed text instead.
            result = self._invoke(
                target,
                "sendMessage",
                "text",
                lambda: self.bot.send_message(
                    chat_id, caption, entities=caption_entities, reply_markup=reply_markup
                ),
            )
            return [int(result["message_id"])]

        media_items = self._media_items(target)

        if message.content_type == "album":
            return self._publish_album(target, media_items, caption, caption_entities, reply_markup)

        if not media_items:
            # Unsupported/edge content: copy preserves everything natively.
            if not self._text_changed(target):
                result = self._try_copy(
                    target,
                    "copyMessage",
                    message.content_type,
                    lambda: self.bot.copy_message(chat_id, target.from_chat_id, message.source_message_id),
                )
                if result is not None:
                    return [int(result["message_id"])]
            result = self._invoke(
                target,
                "sendMessage",
                message.content_type,
                lambda: self.bot.send_message(
                    chat_id, caption, entities=caption_entities, reply_markup=reply_markup
                ),
            )
            return [int(result["message_id"])]

        media = media_items[0]
        kind = media["kind"]

        if kind in CAPTIONABLE:
            caption_changed = self._caption_changed(target)
            if not caption_changed and target.strategy in ("copy", "auto"):
                result = self._try_copy(
                    target,
                    "copyMessage",
                    kind,
                    lambda: self.bot.copy_message(
                        chat_id, target.from_chat_id, message.source_message_id, reply_markup=reply_markup
                    ),
                )
                if result is not None:
                    return [int(result["message_id"])]
                return [int(self._send_media_via_file(target, media, None, None)["message_id"])]
            if not caption_changed and target.strategy == "reupload":
                result = self._send_media_via_file(target, media, None, None)
                return [int(result["message_id"])]
            if caption_changed and target.strategy in ("copy", "auto"):
                # copyMessage supports overriding the caption of single media.
                result = self._try_copy(
                    target,
                    "copyMessage",
                    kind,
                    lambda: self.bot.copy_message(
                        chat_id,
                        target.from_chat_id,
                        message.source_message_id,
                        caption=caption,
                        caption_entities=caption_entities,
                        reply_markup=reply_markup,
                    ),
                )
                if result is not None:
                    return [int(result["message_id"])]
            result = self._send_media_via_file(target, media, caption, caption_entities)
            return [int(result["message_id"])]

        # Non-captionable single media (sticker, video_note, ...)
        if not self._text_changed(target) or not caption.strip():
            if target.strategy in ("copy", "auto"):
                result = self._try_copy(
                    target,
                    "copyMessage",
                    kind,
                    lambda: self.bot.copy_message(chat_id, target.from_chat_id, message.source_message_id),
                )
                if result is not None:
                    return [int(result["message_id"])]
            return [int(self._send_media_via_file(target, media, None, None)["message_id"])]

        # Modified text + non-captionable media: publish text and media separately.
        first = self._invoke(
            target,
            "sendMessage",
            kind,
            lambda: self.bot.send_message(chat_id, caption, entities=caption_entities, reply_markup=reply_markup),
        )
        if target.strategy in ("copy", "auto"):
            second = self._try_copy(
                target,
                "copyMessage",
                kind,
                lambda: self.bot.copy_message(chat_id, target.from_chat_id, message.source_message_id),
            )
            if second is None:
                second = self._send_media_via_file(target, media, None, None)
        else:
            second = self._send_media_via_file(target, media, None, None)
        return [int(first["message_id"]), int(second["message_id"])]

    def _publish_album(
        self,
        target: PublishTarget,
        media_items: list[dict],
        caption: str,
        caption_entities: list[dict] | None,
        reply_markup: dict | None,
    ) -> list[int]:
        chat_id = self._chat_id(target)
        # Album member rows are recovered from the DB by the worker; the
        # engine receives them via target.message.album_members when present.
        album_members = getattr(target.message, "album_members", None) or []
        member_ids = sorted(int(m.source_message_id) for m in album_members)

        if not self._caption_changed(target) and target.strategy in ("copy", "auto"):
            result = self._try_copy(
                target,
                "copyMessages",
                "album",
                lambda: self.bot.copy_messages(chat_id, target.from_chat_id, member_ids),
            )
            if result is not None:
                return [int(r["message_id"]) for r in result]
            return self._album_reupload(target, media_items, "", None)

        if not self._caption_changed(target) and target.strategy == "reupload":
            return self._album_reupload(target, media_items, "", None)

        if target.strategy in ("copy", "auto"):
            # Copy the album unchanged, then fix the caption on the first item.
            result = self._try_copy(
                target,
                "copyMessages",
                "album",
                lambda: self.bot.copy_messages(chat_id, target.from_chat_id, member_ids),
            )
            if result is not None:
                published = [int(r["message_id"]) for r in result]
                if published:
                    self._invoke(
                        target,
                        "editMessageCaption",
                        "album",
                        lambda: self.bot.edit_message_caption(chat_id, published[0], caption, caption_entities),
                    )
                return published

        # Full re-upload with a modified caption (Bot API: only the first item
        # of a media group may carry a caption).
        return self._album_reupload(target, media_items, caption, caption_entities)
