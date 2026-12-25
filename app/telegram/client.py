"""Telethon (MTProto) client manager.

Runs a Telethon client on a dedicated asyncio event loop in a worker thread
so the rest of the application (which is thread-based) can interact with it
through plain synchronous calls.

Security notes:
- Session files live in DATA_DIR/sessions. POSIX modes are owner-only; on
  Windows the same restriction is applied with ACLs by ``file_permissions``.
- Phone numbers and auth codes are kept in memory only.
- 2FA passwords are never stored anywhere.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

from app.config import config
from app.file_permissions import restrict_sensitive_path
from app.security_utils import redact_text

logger = logging.getLogger(__name__)

RECONNECT_BACKOFF_START = 5.0
RECONNECT_BACKOFF_MAX = 60.0

STATE_CONNECTED = "connected"
STATE_CONNECTING = "connecting"
STATE_RECONNECTING = "reconnecting"
STATE_RATE_LIMITED = "rate_limited"
STATE_AUTH_FAILED = "auth_failed"
STATE_DISCONNECTED = "disconnected"

_PERMANENT_RPC_ERRORS = (
    "UnauthorizedError",
    "AuthKeyError",
    "ApiIdInvalidError",
    "SessionPasswordNeededError",
    "PhoneNumberBannedError",
    "InputUserDeactivatedError",
)


class TelegramAuthError(Exception):
    pass


class TelegramNotConnectedError(Exception):
    pass


def _looks_like_disconnect(exc: BaseException, message: str) -> bool:
    lowered = message.lower()
    return (
        "cannot send requests while disconnected" in lowered
        or "not connected" in lowered
        or isinstance(exc, (ConnectionError, OSError))
    )


class TelethonManager:
    def __init__(
        self,
        api_id: int | None = None,
        api_hash: str | None = None,
        session_name: str | None = None,
    ) -> None:
        self.api_id = api_id if api_id is not None else config.api_id
        self.api_hash = api_hash if api_hash is not None else config.api_hash
        self.session_name = session_name or config.session_name
        self.session_path: Path = config.sessions_dir / self.session_name
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: Any = None
        self._lock = threading.Lock()
        self._local = threading.local()
        self._stop_event = threading.Event()
        # Connection state, written by the loop thread and read across threads.
        self._connected = False
        self._authorized = False
        self._state = STATE_DISCONNECTED
        self._connect_error: str | None = None
        self._connect_done = threading.Event()
        self._reconnect_backoff = RECONNECT_BACKOFF_START
        self._last_reconnect_attempt: float | None = None
        self._flood_wait_until: float = 0.0
        # Set when the failure cannot be fixed by retrying (e.g. invalid
        # API credentials); auto-reconnection stops until the next start().
        self._retry_disabled = False
        # In-memory login state; never persisted.
        self._pending_phone: str | None = None
        self._pending_code_hash: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.api_id and self.api_hash)

    @property
    def authorized(self) -> bool:
        """Whether the user session is signed in (cached by the loop thread).

        ``connected`` only proves the MTProto socket is up; without an
        authorized session every resolve_peer call fails with an auth RPC
        error. The collector uses this to wait for sign-in instead of
        spamming Telegram with doomed requests.
        """
        return self._authorized

    @property
    def connected(self) -> bool:
        """Low-level connection state (sync check, safe from any thread)."""
        if self._client is None:
            self._connected = False
            return False
        try:
            ok = bool(self._client.is_connected())
        except Exception:
            ok = False
        self._connected = ok
        return ok

    @property
    def connection_status(self) -> str:
        """Operator-facing state; keeps ``connected``/``disconnected`` stable."""
        if self._retry_disabled:
            return STATE_AUTH_FAILED
        if self._flood_wait_until > time.monotonic():
            return STATE_RATE_LIMITED
        if self.connected:
            return STATE_CONNECTED
        if not self._stop_event.is_set() and self._state in (STATE_CONNECTING, STATE_RECONNECTING):
            return self._state
        return STATE_DISCONNECTED

    @property
    def last_connect_error(self) -> str | None:
        """Last MTProto connection error message (sanitized, truncated)."""
        if not self._connect_error:
            return None
        return redact_text(self._connect_error)[:500]

    @property
    def session_file(self) -> Path:
        return self.session_path.with_suffix(".session")

    # ---- lifecycle -----------------------------------------------------
    def start(self) -> None:
        """Start the event-loop thread and connect the client.

        Idempotent: a no-op while the loop thread is alive. Raises
        TelegramNotConnectedError if the initial connection attempt fails, so
        callers can report the actual state instead of a silent disconnect.
        Background reconnection continues after a transient failure.
        """
        if not self.configured:
            logger.warning("Telethon not configured (API_ID/API_HASH missing); source monitoring disabled")
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._connected = False
            self._authorized = False
            self._state = STATE_CONNECTING
            self._connect_error = None
            self._connect_done.clear()
            self._reconnect_backoff = RECONNECT_BACKOFF_START
            self._last_reconnect_attempt = None
            self._flood_wait_until = 0.0
            self._retry_disabled = False
            thread = threading.Thread(target=self._run_loop, name="telethon-loop", daemon=True)
            self._thread = thread
            thread.start()
        self._wait_ready(timeout=15)

    def ensure_connected(self) -> bool:
        """Start/restart the client if needed. Returns the real connection state."""
        if self._retry_disabled:
            return False
        if self._thread is None or not self._thread.is_alive():
            try:
                self.start()
            except TelegramNotConnectedError:
                return False
        return self.connected

    def _wait_ready(self, timeout: float) -> None:
        """Wait until the loop thread finishes its initial connection attempt."""
        if not self._connect_done.wait(timeout=timeout):
            self._state = STATE_RECONNECTING
            raise TelegramNotConnectedError("Telethon client did not start in time (network timeout?)")
        if not self._connected:
            detail = f": {self.last_connect_error}" if self.last_connect_error else ""
            raise TelegramNotConnectedError(f"Telethon connection failed{detail}")

    def stop(self) -> None:
        """Disconnect and join the loop thread; idempotent and safe from signals."""
        self._stop_event.set()
        self._state = STATE_DISCONNECTED
        loop = self._loop
        if loop is not None and not loop.is_closed():
            coro = self._shutdown_client()
            try:
                future = asyncio.run_coroutine_threadsafe(coro, loop)
            except Exception:  # pragma: no cover - loop died concurrently
                coro.close()
            else:
                try:
                    future.result(timeout=10)
                except Exception:
                    future.cancel()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=10)
        self._loop = None
        self._thread = None
        self._client = None
        self._connected = False
        self._authorized = False

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._connect_client())
            while not self._stop_event.is_set():
                self._loop.run_until_complete(asyncio.sleep(1.0))
                if self._stop_event.is_set():
                    break
                if self._client is not None and not self.connected:
                    if self._state == STATE_CONNECTED:
                        self._mark_disconnected("MTProto connection dropped", advance_backoff=True)
                    if not self._retry_disabled:
                        try:
                            self._loop.run_until_complete(self._reconnect_client())
                        except Exception:  # pragma: no cover - defensive; reconnect handles errors
                            logger.exception("Telethon reconnect loop failed")
                elif self.connected and self._state != STATE_CONNECTED:
                    self._state = STATE_CONNECTED
                    self._connect_error = None
        finally:
            if self._client is not None:
                try:
                    self._loop.run_until_complete(self._shutdown_client())
                except Exception:  # pragma: no cover - best-effort shutdown
                    pass
            self._loop.close()
            self._loop = None
            self._client = None
            self._connected = False

    def _classify_failure(self, exc: BaseException) -> tuple[str, str, int | None]:
        """Return (kind, safe message, FloodWait seconds)."""
        from telethon import errors as tg_errors

        if isinstance(exc, tg_errors.FloodWaitError):
            seconds = max(1, int(getattr(exc, "seconds", 5) or 5))
            return "flood_wait", f"rate limited; retry in {seconds}s", seconds
        if isinstance(exc, tg_errors.RPCError):
            permanent = tuple(
                cls for name in _PERMANENT_RPC_ERRORS if (cls := getattr(tg_errors, name, None))
            )
            if permanent and isinstance(exc, permanent):
                return "permanent", f"authentication or session failure ({type(exc).__name__})", None
            return "transient", f"Telegram RPC error: {type(exc).__name__}", None
        message = redact_text(str(exc))[:500]
        return "transient", message, None

    def _handle_connection_failure(self, exc: BaseException, *, initial: bool = False) -> None:
        kind, message, wait_seconds = self._classify_failure(exc)
        self._connected = False
        self._connect_error = message
        if kind == "flood_wait":
            self._flood_wait_until = time.monotonic() + int(wait_seconds or 1)
            self._last_reconnect_attempt = None
            self._state = STATE_RATE_LIMITED
            logger.warning(
                "Telethon reconnect delayed by FloodWait session=%s retry_in=%ss",
                self.session_name,
                wait_seconds,
            )
        elif kind == "permanent":
            self._retry_disabled = True
            self._state = STATE_AUTH_FAILED
            logger.error(
                "Telethon retries disabled after auth/session failure session=%s type=%s",
                self.session_name,
                type(exc).__name__,
            )
        else:
            self._reconnect_backoff = min(self._reconnect_backoff * 2, RECONNECT_BACKOFF_MAX)
            self._last_reconnect_attempt = time.monotonic()
            self._state = STATE_RECONNECTING
            log = logger.error if initial else logger.warning
            log(
                "Telethon connection failed session=%s type=%s detail=%s",
                self.session_name,
                type(exc).__name__,
                message,
            )

    def _advance_backoff(self) -> None:
        """Exponential backoff for the next reconnect attempt."""
        self._reconnect_backoff = min(self._reconnect_backoff * 2, RECONNECT_BACKOFF_MAX)
        self._last_reconnect_attempt = time.monotonic()

    def _mark_disconnected(self, reason: str, *, advance_backoff: bool = False) -> None:
        self._connected = False
        self._connect_error = redact_text(str(reason))[:500]
        loop_alive = self._thread is not None and self._thread.is_alive()
        if loop_alive and not self._retry_disabled and self._flood_wait_until <= time.monotonic():
            self._state = STATE_RECONNECTING
            if advance_backoff:
                self._advance_backoff()
        else:
            self._state = STATE_DISCONNECTED

    async def _connect_client(self) -> None:
        from telethon import TelegramClient

        self._state = STATE_CONNECTING
        logger.info(
            "Telethon connecting: session=%s proxy=%s",
            self.session_name,
            "configured" if config.mtproto_proxy else "none",
        )
        try:
            client: Any = None
            if config.mtproto_proxy:
                # Obfuscated MTProto proxy: host:port:secret
                parts = str(config.mtproto_proxy).rsplit(":", 2)
                if len(parts) == 3 and parts[1].isdigit():
                    try:
                        from telethon.network import ConnectionTcpMTProxyRandomizedIntermediate

                        client = TelegramClient(
                            str(self.session_path),
                            self.api_id,
                            self.api_hash,
                            connection=ConnectionTcpMTProxyRandomizedIntermediate,
                            proxy=(parts[0], int(parts[1]), parts[2]),
                        )
                    except Exception as exc:  # pragma: no cover - config dependent
                        logger.error("invalid MT_PROTO_PROXY value; connecting directly (reason: %s)", exc)
                else:
                    logger.error("invalid MT_PROTO_PROXY format (expected host:port:secret); connecting directly")
            if client is None:
                client = TelegramClient(str(self.session_path), self.api_id, self.api_hash)
            self._client = client
            await client.connect()
            if await client.is_user_authorized():
                self._authorized = True
                me = await client.get_me()
                logger.info(
                    "Telethon connected and authorized: session=%s user_id=%s",
                    self.session_name,
                    getattr(me, "id", None),
                )
            else:
                self._authorized = False
                logger.info("Telethon connected (not signed in yet): session=%s", self.session_name)
            self._connected = True
            self._connect_error = None
            self._flood_wait_until = 0.0
            self._last_reconnect_attempt = None
            self._reconnect_backoff = RECONNECT_BACKOFF_START
            self._state = STATE_CONNECTED
            restrict_sensitive_path(self.session_path.parent)
            restrict_sensitive_path(self.session_file)
        except Exception as exc:  # noqa: BLE001 - full detail goes to the log
            self._handle_connection_failure(exc, initial=True)
        finally:
            self._connect_done.set()

    async def _reconnect_client(self) -> None:
        """Retry with backoff; FloodWait is transient, auth errors are permanent."""
        if self._stop_event.is_set() or self._retry_disabled:
            return
        now = time.monotonic()
        if now < self._flood_wait_until:
            self._state = STATE_RATE_LIMITED
            return
        if self._last_reconnect_attempt is not None and now - self._last_reconnect_attempt < self._reconnect_backoff:
            return
        if self.connected:
            client = self._client
            if client is not None:
                try:
                    self._authorized = bool(await client.is_user_authorized())
                except Exception:  # pragma: no cover - defensive; keeps the cached value
                    pass
            self._connected = True
            self._connect_error = None
            self._state = STATE_CONNECTED
            return

        client = self._client
        if client is None:
            await self._connect_client()
            return

        self._state = STATE_RECONNECTING
        try:
            await client.connect()
            self._connected = True
            self._authorized = bool(await client.is_user_authorized())
            self._connect_error = None
            self._reconnect_backoff = RECONNECT_BACKOFF_START
            self._last_reconnect_attempt = None
            self._flood_wait_until = 0.0
            self._state = STATE_CONNECTED
            restrict_sensitive_path(self.session_file)
            logger.info("Telethon reconnected: session=%s", self.session_name)
        except Exception as exc:  # noqa: BLE001 - network/RPC errors handled by classifier
            self._handle_connection_failure(exc)

    async def _shutdown_client(self) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:  # pragma: no cover
                pass

    # ---- plumbing --------------------------------------------------------
    def _submit(self, coro):
        loop = self._loop
        if loop is None or loop.is_closed():
            raise TelegramNotConnectedError("Telethon client is not running")
        return asyncio.run_coroutine_threadsafe(coro, loop)

    def _ensure_request_ready(self) -> Any:
        if self._client is None or not self.connected:
            raise TelegramNotConnectedError("Telegram client is not connected")
        return self._client

    def _call(self, coro, timeout: float = 30):
        from telethon.errors import RPCError

        # Local session reads/writes (is_user_authorized, session.save) use
        # _call_local() and do not require an MTProto connection.
        if not getattr(self._local, "allow_offline", False):
            try:
                self._ensure_request_ready()
            except TelegramNotConnectedError:
                coro.close()
                self._mark_disconnected("request submitted while disconnected")
                raise

        try:
            future = self._submit(coro)
        except TelegramNotConnectedError:
            coro.close()
            raise
        except Exception as exc:
            coro.close()
            message = redact_text(str(exc))
            if _looks_like_disconnect(exc, message):
                self._advance_backoff()
                self._mark_disconnected(message or "disconnected during submit")
                raise TelegramNotConnectedError("Telegram client disconnected during request") from exc
            raise TelegramAuthError(message) from exc
        try:
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            self._advance_backoff()
            self._mark_disconnected("Telegram request timed out")
            raise TelegramAuthError("Telegram operation timed out") from exc
        except RPCError:
            # Telethon API errors keep their type so callers can branch on
            # them (e.g. SessionPasswordNeededError for the 2FA flow).
            raise
        except Exception as exc:
            message = redact_text(str(exc))
            if _looks_like_disconnect(exc, message):
                self._advance_backoff()
                self._mark_disconnected(message or "disconnected during request")
                raise TelegramNotConnectedError("Telegram client disconnected during request") from exc
            raise TelegramAuthError(message) from exc

    def _call_local(self, coro, timeout: float = 10):
        """Run session-local work without requiring a live MTProto connection."""
        self._local.allow_offline = True
        try:
            return self._call(coro, timeout)
        finally:
            self._local.allow_offline = False

    # ---- auth flow -------------------------------------------------------
    def is_authorized(self) -> bool:
        if self._client is None:
            return self.session_file.exists()
        # Session authorization is local state and must work while offline.
        self._authorized = bool(self._call_local(self._client.is_user_authorized(), timeout=10))
        return self._authorized

    def send_code(self, phone: str) -> str:
        """Send a login code; returns the phone_code_hash (needed for sign_in)."""
        client = self._ensure_request_ready()
        sent = self._call(client.send_code_request(phone), timeout=60)
        self._pending_phone = phone
        self._pending_code_hash = sent.phone_code_hash
        logger.info("Login code sent (phone number kept out of logs)")
        return sent.phone_code_hash

    def sign_in(self, phone: str, code: str, password: str | None = None) -> dict:
        """Complete sign-in; password (2FA) is used once and never stored."""
        from telethon.errors import SessionPasswordNeededError

        client = self._client
        if client is None:
            raise TelegramNotConnectedError("Telegram client is not connected")
        # The real _call() enforces the connection check; keeping this check
        # local avoids rejecting a sign-in that is already in flight when the
        # low-level state flips for a moment.
        phone = phone or self._pending_phone or ""
        code_hash = self._pending_code_hash
        try:
            try:
                me = self._call(client.sign_in(phone, code, phone_code_hash=code_hash), timeout=60)
            except SessionPasswordNeededError:
                if not password:
                    raise TelegramAuthError("two-step verification password required")
                me = self._call(client.sign_in(password=password), timeout=60)
        finally:
            self._pending_phone = None
            self._pending_code_hash = None
        # Telethon's session.save() is synchronous local I/O; a drop
        # immediately after sign-in must not discard the authorization.
        client.session.save()
        self._authorized = True
        restrict_sensitive_path(self.session_file)
        logger.info("Telegram sign-in complete (user_id=%s)", getattr(me, "id", None))
        return {
            "id": getattr(me, "id", None),
            "username": getattr(me, "username", None),
            "first_name": getattr(me, "first_name", None),
        }

    def reset_session(self) -> None:
        """Drop the current session and start a fresh client.

        Required after an invalid/duplicated auth key: the failed auth key is
        stored on disk, so simply retrying or logging out remotely cannot
        recover. A fresh client generates a new auth key and allows a new
        phone-code sign-in.
        """
        self.stop()
        self.session_file.unlink(missing_ok=True)
        with self._lock:
            self._retry_disabled = False
            self._authorized = False
            self._connect_error = None
            self._connect_done.clear()
            self._state = STATE_DISCONNECTED
            self._flood_wait_until = 0.0
            self._reconnect_backoff = RECONNECT_BACKOFF_START
            self._last_reconnect_attempt = None
        try:
            self.start()
        except TelegramNotConnectedError as exc:
            # The stale session is already gone. A network failure on the
            # immediate reconnect must not be reported as a reset failure.
            logger.warning("Telegram reconnect after session reset pending: %s", exc)

    def log_out(self) -> None:
        # Remote logout is best-effort: an invalidated auth key can make the
        # RPC fail, but the local session must still be removed and reset.
        try:
            if self._client is not None and self.is_authorized():
                self._call(self._client.log_out(), timeout=60)
        except Exception as exc:  # noqa: BLE001 - detail stays in server logs
            logger.warning(
                "Telegram logout failed locally; resetting session anyway (type=%s)",
                type(exc).__name__,
            )
        self.reset_session()

    def get_me(self) -> dict | None:
        if self._client is None:
            return None
        try:
            me = self._call(self._client.get_me(), timeout=15)
        except TelegramNotConnectedError:
            return None
        return {
            "id": getattr(me, "id", None),
            "username": getattr(me, "username", None),
            "first_name": getattr(me, "first_name", None),
        } if me else None

    # ---- source monitoring ------------------------------------------------
    def resolve_peer(self, username: str):
        """Resolve a public username or private peer id to a Telethon entity."""
        from telethon.tl.types import PeerChannel

        username = (username or "").strip()
        if not username:
            raise TelegramAuthError("empty source identifier")
        if username.startswith("-100") and username[4:].isdigit():
            return PeerChannel(int(username))
        client = self._ensure_request_ready()
        return self._call(client.get_entity(username), timeout=30)

    def fetch_messages(self, entity, min_id: int = 0, limit: int = 100, ids=None, max_id: int = 0) -> list:
        """Fetch channel messages, newest first (Telethon order).

        ``ids`` fetches exact message ids. Otherwise the range is
        ``min_id``..``max_id`` (0 = unbounded on that side).
        """
        client = self._ensure_request_ready()
        if ids is not None:
            # Telethon returns a single Message for a bare int; a list of ids
            # always returns a list of messages.
            ids = list(ids) if isinstance(ids, (list, tuple)) else [ids]
            return list(self._call(client.get_messages(entity, ids=ids), timeout=60))
        kwargs = {}
        if max_id:
            kwargs["max_id"] = max_id
        return list(self._call(client.get_messages(entity, min_id=min_id, limit=limit, **kwargs), timeout=60))

    def download_media(self, message, file_path: str) -> str | None:
        """Download media attached to a message; returns path or None."""
        client = self._ensure_request_ready()
        result = self._call(
            client.download_media(message, file=str(file_path)), timeout=600
        )
        return str(result) if result else None

    def test_connection(self, username: str) -> dict:
        """Validate that a source is reachable; used by the panel's test button."""
        try:
            entity = self.resolve_peer(username)
            title = getattr(entity, "title", "") or getattr(entity, "first_name", "") or username
            return {"ok": True, "title": title, "id": getattr(entity, "id", None)}
        except Exception as exc:
            return {"ok": False, "error": redact_text(str(exc))}


__all__ = ["TelegramAuthError", "TelegramNotConnectedError", "TelethonManager"]
