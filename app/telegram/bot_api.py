"""Thin, FloodWait-aware Telegram Bot API client (httpx, synchronous).

Used for publishing only; source monitoring runs over MTProto (Telethon).
Synchronous on purpose: it is called from worker threads, and the Bot API
returns definitive results on every call.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.telegram.chat_ids import normalize_chat_id

logger = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"


class FloodWaitError(Exception):
    def __init__(self, retry_after: float, method: str) -> None:
        self.retry_after = retry_after
        self.method = method
        super().__init__(f"FloodWait {retry_after}s on {method}")


class ApiError(Exception):
    def __init__(self, code: int, description: str, method: str, params: dict | None = None) -> None:
        self.code = code
        self.description = description
        self.method = method
        self.params = params or {}
        super().__init__(f"Telegram API error {code} on {method}: {description}")

    @property
    def is_flood(self) -> bool:
        return self.code == 429


class BotApi:
    def __init__(self, token: str, timeout: float = 120.0, proxy: str | None = None) -> None:
        if not token:
            raise ValueError("Bot token is required")
        self.token = token
        # trust_env=False: proxies are passed explicitly so broken NO_PROXY
        # values in the environment can never crash the client.
        self._client = httpx.Client(timeout=timeout, proxy=proxy, trust_env=False)

    def close(self) -> None:
        self._client.close()

    def _url(self, method: str) -> str:
        return f"{API_BASE}/bot{self.token}/{method}"

    def call(self, method: str, **params: Any) -> Any:
        """Call a Bot API method. Raises FloodWaitError on 429, ApiError otherwise."""
        files = params.pop("files", None)
        # Drop None values; Telegram rejects them.
        payload = {k: v for k, v in params.items() if v is not None}
        # Every Bot API method takes chat_id (copy* also take from_chat_id).
        # Normalize here so no publishing path can accidentally send a bare
        # username or a source identifier where Telegram expects "@name".
        for key in ("chat_id", "from_chat_id"):
            value = payload.get(key)
            if value is not None:
                try:
                    payload[key] = normalize_chat_id(value)
                except ValueError as exc:
                    raise ApiError(0, f"invalid {key}: {exc}", method, dict(payload)) from exc
        try:
            if files:
                # In multipart/form-data requests httpx only accepts primitive
                # field values. Telegram expects complex Bot API parameters
                # (MessageEntity lists, keyboards, media lists) to be sent as
                # JSON strings in those fields.
                for key, value in list(payload.items()):
                    if isinstance(value, (dict, list, tuple)):
                        payload[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                response = self._client.post(self._url(method), data=payload, files=files)
            else:
                response = self._client.post(self._url(method), json=payload)
        except httpx.TimeoutException as exc:
            raise ApiError(0, f"request timeout: {exc}", method, payload) from exc
        except httpx.NetworkError as exc:
            raise ApiError(0, f"network error: {exc}", method, payload) from exc

        try:
            data = response.json()
        except ValueError:
            raise ApiError(response.status_code, f"invalid response: {response.text[:200]}", method, payload)

        if not data.get("ok"):
            error_code = int(data.get("error_code", 0))
            description = str(data.get("description", "unknown error"))
            if error_code == 429:
                retry_after = float((data.get("parameters") or {}).get("retry_after", 30))
                logger.warning("FloodWait on %s: %ss", method, retry_after)
                raise FloodWaitError(retry_after, method)
            raise ApiError(error_code, description, method, payload)
        return data.get("result")

    # ---- Core methods -------------------------------------------------
    def get_me(self) -> dict:
        return self.call("getMe")

    def get_chat(self, chat_id: str) -> dict:
        return self.call("getChat", chat_id=chat_id)

    def get_chat_member(self, chat_id: str, user_id: int) -> dict:
        return self.call("getChatMember", chat_id=chat_id, user_id=user_id)

    def send_message(
        self,
        chat_id: str,
        text: str,
        entities: list[dict] | None = None,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
        reply_markup: dict | None = None,
    ) -> dict:
        return self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            entities=entities,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
            reply_markup=reply_markup,
        )

    def copy_message(
        self,
        chat_id: str,
        from_chat_id: str,
        message_id: int,
        caption: str | None = None,
        caption_entities: list[dict] | None = None,
        reply_markup: dict | None = None,
    ) -> dict:
        return self.call(
            "copyMessage",
            chat_id=chat_id,
            from_chat_id=from_chat_id,
            message_id=message_id,
            caption=caption,
            caption_entities=caption_entities,
            reply_markup=reply_markup,
        )

    def copy_messages(
        self,
        chat_id: str,
        from_chat_id: str,
        message_ids: list[int],
    ) -> dict:
        return self.call(
            "copyMessages",
            chat_id=chat_id,
            from_chat_id=from_chat_id,
            message_ids=message_ids,
        )

    def send_photo(
        self,
        chat_id: str,
        photo: Any,
        caption: str | None = None,
        caption_entities: list[dict] | None = None,
    ) -> dict:
        files = {"photo": photo}
        return self.call(
            "sendPhoto",
            chat_id=chat_id,
            caption=caption,
            caption_entities=caption_entities,
            files=files,
        )

    def send_video(
        self,
        chat_id: str,
        video: Any,
        caption: str | None = None,
        caption_entities: list[dict] | None = None,
        duration: int | None = None,
        width: int | None = None,
        height: int | None = None,
        supports_streaming: bool | None = None,
    ) -> dict:
        files = {"video": video}
        return self.call(
            "sendVideo",
            chat_id=chat_id,
            caption=caption,
            caption_entities=caption_entities,
            duration=duration,
            width=width,
            height=height,
            supports_streaming=supports_streaming,
            files=files,
        )

    def send_document(
        self,
        chat_id: str,
        document: Any,
        caption: str | None = None,
        caption_entities: list[dict] | None = None,
    ) -> dict:
        files = {"document": document}
        return self.call(
            "sendDocument",
            chat_id=chat_id,
            caption=caption,
            caption_entities=caption_entities,
            files=files,
        )

    def send_audio(
        self,
        chat_id: str,
        audio: Any,
        caption: str | None = None,
        caption_entities: list[dict] | None = None,
        duration: int | None = None,
        title: str | None = None,
        performer: str | None = None,
    ) -> dict:
        files = {"audio": audio}
        return self.call(
            "sendAudio",
            chat_id=chat_id,
            caption=caption,
            caption_entities=caption_entities,
            duration=duration,
            title=title,
            performer=performer,
            files=files,
        )

    def send_voice(
        self,
        chat_id: str,
        voice: Any,
        caption: str | None = None,
        caption_entities: list[dict] | None = None,
        duration: int | None = None,
    ) -> dict:
        files = {"voice": voice}
        return self.call(
            "sendVoice",
            chat_id=chat_id,
            caption=caption,
            caption_entities=caption_entities,
            duration=duration,
            files=files,
        )

    def send_video_note(
        self,
        chat_id: str,
        video_note: Any,
        duration: int | None = None,
        length: int | None = None,
    ) -> dict:
        files = {"video_note": video_note}
        return self.call(
            "sendVideoNote",
            chat_id=chat_id,
            duration=duration,
            length=length,
            files=files,
        )

    def send_animation(
        self,
        chat_id: str,
        animation: Any,
        caption: str | None = None,
        caption_entities: list[dict] | None = None,
        duration: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict:
        files = {"animation": animation}
        return self.call(
            "sendAnimation",
            chat_id=chat_id,
            caption=caption,
            caption_entities=caption_entities,
            duration=duration,
            width=width,
            height=height,
            files=files,
        )

    def send_sticker(self, chat_id: str, sticker: Any) -> dict:
        files = {"sticker": sticker}
        return self.call("sendSticker", chat_id=chat_id, files=files)

    def send_media_group(
        self,
        chat_id: str,
        media: list[dict],
    ) -> dict:
        """Send an album, supporting both file_ids and local file uploads.

        With uploads, Telegram requires multipart/form-data and `attach://`
        references inside the JSON media list.
        """
        files: dict[str, Any] = {}
        prepared: list[dict] = []
        for index, item in enumerate(media):
            entry = dict(item)
            value = entry.get("media")
            if hasattr(value, "read") or isinstance(value, (bytes, bytearray)):
                name = f"media{index}"
                files[name] = value
                entry["media"] = f"attach://{name}"
            prepared.append(entry)
        if files:
            return self.call("sendMediaGroup", chat_id=chat_id, media=json.dumps(prepared), files=files)
        return self.call("sendMediaGroup", chat_id=chat_id, media=prepared)

    def send_poll(
        self,
        chat_id: str,
        question: str,
        options: list[str],
        is_anonymous: bool | None = None,
    ) -> dict:
        return self.call(
            "sendPoll",
            chat_id=chat_id,
            question=question,
            options=options,
            is_anonymous=is_anonymous,
        )

    def edit_message_caption(
        self,
        chat_id: str,
        message_id: int,
        caption: str,
        caption_entities: list[dict] | None = None,
    ) -> dict:
        return self.call(
            "editMessageCaption",
            chat_id=chat_id,
            message_id=message_id,
            caption=caption,
            caption_entities=caption_entities,
        )


def error_is_uncertain_send(error: Exception) -> bool:
    """Whether a failed call may already have reached Telegram.

    Bot API is not transactional with the local database. A timeout/network
    response can arrive after Telegram accepted the message, so the job must
    not be blindly republished. Definitive API errors (including FloodWait)
    are ordinary failures and remain retryable by the normal queue policy.
    """
    if isinstance(error, FloodWaitError):
        return False
    if isinstance(error, ApiError) and error.code == 0:
        # Local media-download failures never reached the Bot API, so no
        # message could have been sent; they must stay ordinary retries.
        if getattr(error, "method", "") == "download":
            return False
        description = error.description.lower()
        return any(
            hint in description
            for hint in ("network error", "timeout", "timed out", "connection")
        )
    return False


def error_is_retryable(error: ApiError) -> bool:
    """Whether a Bot API error deserves a retry rather than dead-lettering."""
    if error.code == 429:
        return True
    if error.code >= 500:
        return True
    # Local media-download failures never reached Telegram; retry them.
    if getattr(error, "method", "") == "download":
        return True
    # Transient "try again later" responses
    if "try again later" in error.description.lower():
        return True
    if "timeout" in error.description.lower():
        return True
    return False
