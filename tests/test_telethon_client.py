"""Telethon manager unit tests.

No network access: the TelegramClient factory is monkeypatched with fakes and
the manager is always constructed with explicit test credentials.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

import pytest
import telethon
from telethon.errors import FloodWaitError, SessionPasswordNeededError

from app.telegram.client import (
    TelegramAuthError,
    TelegramNotConnectedError,
    TelethonManager,
)


class _FakeSession:
    def save(self):
        return None


class FakeClient:
    """Minimal stand-in for telethon.TelegramClient (sync is_connected)."""

    connect_calls = 0
    fail_with: Exception | None = None

    def __init__(self, session=None, api_id=None, api_hash=None, **kwargs):
        self.connected = False
        self.authorized = False
        self.session = _FakeSession()

    async def connect(self):
        type(self).connect_calls += 1
        if type(self).fail_with is not None:
            raise type(self).fail_with
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def is_connected(self) -> bool:
        return bool(getattr(self, "connected", False))

    async def is_user_authorized(self) -> bool:
        return getattr(self, "authorized", False)

    async def send_code_request(self, phone: str):
        return StubSent()

    async def sign_in(self, *args, **kwargs):
        return StubMe()

    async def log_out(self):
        return None


class FlakyClient(FakeClient):
    def __init__(self, session=None, api_id=None, api_hash=None, **kwargs):
        super().__init__()
        self.connected = False

    async def connect(self):
        type(self).connect_calls += 1
        raise OSError("network unreachable")


class StubSent:
    phone_code_hash = "phone-code-hash-123"


class StubMe:
    id = 42
    username = "tester"
    first_name = "Test"


def make_manager(**kwargs):
    return TelethonManager(api_id=12345, api_hash="test-hash-not-secret", **kwargs)


def test_configured_reflects_credentials():
    assert make_manager().configured is True
    assert TelethonManager(api_id=None, api_hash=None).configured is False
    assert TelethonManager(api_id=1, api_hash=None).configured is False
    assert TelethonManager(api_id=None, api_hash="x").configured is False


def test_connection_status_reflects_client_state():
    manager = make_manager()
    assert manager.connection_status == "disconnected"  # no client yet
    manager._client = FakeClient()
    manager._client.connected = True
    assert manager.connection_status == "connected"
    manager._client.connected = False
    assert manager.connection_status == "disconnected"
    manager._client = None
    assert manager.connection_status == "disconnected"


def test_start_unconfigured_is_noop():
    manager = TelethonManager(api_id=None, api_hash=None)
    manager.start()
    assert manager._thread is None
    assert manager.connection_status == "disconnected"


def test_wait_ready_reports_failure_detail():
    manager = make_manager()
    manager._connect_done.set()
    manager._connected = False
    manager._connect_error = "Connection to Telegram failed"
    with pytest.raises(TelegramNotConnectedError, match="Connection to Telegram failed"):
        manager._wait_ready(timeout=1)
    manager._connected = True
    manager._wait_ready(timeout=1)


def test_wait_ready_times_out_when_loop_never_reports():
    manager = make_manager()
    with pytest.raises(TelegramNotConnectedError, match="did not start in time"):
        manager._wait_ready(timeout=0.1)


def test_connect_client_success_sets_state(monkeypatch):
    monkeypatch.setattr(telethon, "TelegramClient", FakeClient)
    manager = make_manager(session_name="t-success")
    asyncio.run(manager._connect_client())
    assert manager.connected is True


def test_authorized_reflects_user_session(monkeypatch):
    monkeypatch.setattr(telethon, "TelegramClient", FakeClient)
    manager = make_manager(session_name="t-authorized")
    assert manager.authorized is False  # unknown before any connection

    asyncio.run(manager._connect_client())
    assert manager.connected is True
    assert manager.authorized is False  # connected but not signed in

    manager._client.authorized = True
    asyncio.run(manager._reconnect_client())  # re-reads the session state
    assert manager.authorized is True

    manager.stop()
    assert manager.authorized is False


def test_connect_client_failure_sets_error_and_never_logs_secrets(monkeypatch, caplog):
    class BrokenClient(FakeClient):
        async def connect(self):
            type(self).connect_calls += 1
            raise RuntimeError("network down")

    monkeypatch.setattr(telethon, "TelegramClient", BrokenClient)
    manager = make_manager(session_name="t-fail")
    with caplog.at_level(logging.ERROR):
        asyncio.run(manager._connect_client())
    assert manager.connected is False
    assert manager.last_connect_error == "network down"
    assert manager._connect_done.is_set()
    log_text = caplog.text
    assert "network down" in log_text
    assert "test-hash-not-secret" not in log_text  # API_HASH never logged


def test_reconnect_transient_retries_with_backoff(monkeypatch):
    monkeypatch.setattr(telethon, "TelegramClient", FlakyClient)
    FlakyClient.connect_calls = 0
    manager = make_manager(session_name="t-retry")
    manager._client = FlakyClient()
    manager._connect_error = "network unreachable"
    asyncio.run(manager._reconnect_client())
    assert manager.connected is False
    assert FlakyClient.connect_calls == 1
    assert manager._reconnect_backoff > 5.0
    # A second attempt within the backoff window is skipped.
    asyncio.run(manager._reconnect_client())
    assert FlakyClient.connect_calls == 1


def test_reconnect_stops_after_telegram_rpc_errors(monkeypatch):
    class AuthBrokenClient(FakeClient):
        async def connect(self):
            type(self).connect_calls += 1
            raise SessionPasswordNeededError(request=None)

    monkeypatch.setattr(telethon, "TelegramClient", AuthBrokenClient)
    AuthBrokenClient.connect_calls = 0
    manager = make_manager(session_name="t-rpc")
    manager._client = AuthBrokenClient()
    asyncio.run(manager._reconnect_client())
    assert manager.connected is False
    assert manager._retry_disabled is True
    asyncio.run(manager._reconnect_client())
    assert AuthBrokenClient.connect_calls == 1  # no endless retry loop


def test_reconnect_succeeds_and_resets_state(monkeypatch):
    monkeypatch.setattr(telethon, "TelegramClient", FakeClient)
    FakeClient.connect_calls = 0
    manager = make_manager(session_name="t-ok")
    manager._client = FakeClient()
    manager._client.connected = False
    manager._connect_error = "was down"
    asyncio.run(manager._reconnect_client())
    assert manager.connected is True
    assert manager.last_connect_error is None
    assert manager._reconnect_backoff == 5.0


def test_ensure_connected_starts_real_loop_with_fake_client(monkeypatch):
    monkeypatch.setattr(telethon, "TelegramClient", FakeClient)
    manager = make_manager(session_name="t-lifecycle")
    try:
        assert manager.ensure_connected() is True
        assert manager._thread is not None and manager._thread.is_alive()
        assert manager.connection_status == "connected"
        # Idempotent: second call must not spawn a duplicate client.
        manager.ensure_connected()
        assert len([t for t in threading.enumerate() if t.name == "telethon-loop"]) == 1
    finally:
        manager.stop()
    assert manager._thread is None or not manager._thread.is_alive()
    assert manager.connection_status == "disconnected"


def test_send_code_requires_connection(monkeypatch):
    manager = make_manager(session_name="t-code")
    with pytest.raises(TelegramNotConnectedError):
        manager.send_code("+15551234567")


def test_send_code_never_logs_phone_number(caplog):
    manager = make_manager(session_name="t-log")
    manager._client = FakeClient()
    manager._client.connected = True
    def fake_call(coro, timeout=30):
        coro.close()
        return StubSent()

    manager._call = fake_call
    with caplog.at_level(logging.INFO):
        code_hash = manager.send_code("+15551234567")
    assert code_hash == "phone-code-hash-123"
    assert manager._pending_phone == "+15551234567"  # in-memory only
    assert "+15551234567" not in caplog.text


def test_sign_in_handles_2fa_and_never_logs_phone(caplog):
    manager = make_manager(session_name="t-2fa")
    manager._client = FakeClient()
    manager._pending_phone = "+15551234567"
    manager._pending_code_hash = "hash123"
    responses = iter([SessionPasswordNeededError(request=None), StubMe(), StubMe()])

    def fake_call(coro, timeout=30):
        coro.close()
        item = next(responses, StubMe())
        if isinstance(item, Exception):
            raise item
        return item

    manager._call = fake_call
    with caplog.at_level(logging.INFO):
        me = manager.sign_in("", "54321", password="2fa-secret")
    assert me["id"] == 42
    assert me["username"] == "tester"
    assert manager._pending_phone is None
    assert manager._pending_code_hash is None
    assert "+15551234567" not in caplog.text
    assert "2fa-secret" not in caplog.text


def test_sign_in_without_2fa_password_raises_hint():
    manager = make_manager(session_name="t-2fa2")
    manager._client = FakeClient()
    manager._pending_code_hash = "hash123"

    def fake_call(coro, timeout=30):
        coro.close()
        raise SessionPasswordNeededError(request=None)

    manager._call = fake_call
    with pytest.raises(TelegramAuthError, match="two-step verification"):
        manager.sign_in("", "54321")


def test_pending_login_state_cleared_after_failure():
    manager = make_manager(session_name="t-clear")
    manager._client = FakeClient()
    manager._pending_phone = "+15551234567"
    manager._pending_code_hash = "hash123"

    def fake_call(coro, timeout=30):
        coro.close()
        raise TelegramAuthError("boom")

    manager._call = fake_call
    with pytest.raises(TelegramAuthError):
        manager.sign_in("", "54321")
    assert manager._pending_phone is None
    assert manager._pending_code_hash is None


# ---- T-013: disconnected requests and accurate state ----------------------


def test_call_refuses_request_while_disconnected():
    manager = make_manager(session_name="t-offline")

    async def never_run():
        return None

    coro = never_run()
    with pytest.raises(TelegramNotConnectedError, match="not connected"):
        manager._call(coro, timeout=1)
    assert manager.connection_status == "disconnected"


def test_disconnect_during_request_is_transient(monkeypatch):
    manager = make_manager(session_name="t-drop")
    client = FakeClient()
    client.connected = True
    manager._client = client
    manager._state = "connected"

    async def target():
        return None

    def fake_submit(_coro):
        client.connected = False
        raise RuntimeError("Cannot send requests while disconnected")

    monkeypatch.setattr(manager, "_submit", fake_submit)
    with pytest.raises(TelegramNotConnectedError, match="disconnected"):
        manager._call(target(), timeout=1)
    assert manager.connection_status == "disconnected"
    assert manager._reconnect_backoff > 5.0


def test_initial_connect_flood_wait_is_rate_limited_not_permanent(monkeypatch):
    class WaitingClient(FakeClient):
        async def connect(self):
            exc = FloodWaitError(None)
            exc.seconds = 30
            raise exc

    monkeypatch.setattr(telethon, "TelegramClient", WaitingClient)
    manager = make_manager(session_name="t-flood-connect")
    asyncio.run(manager._connect_client())
    assert manager.connection_status == "rate_limited"
    assert manager._retry_disabled is False
    assert manager._flood_wait_until > time.monotonic()
    assert "retry in 30s" in (manager.last_connect_error or "")


def test_connection_status_exposes_reconnecting_and_auth_failed():
    manager = make_manager(session_name="t-state")
    manager._state = "reconnecting"
    assert manager.connection_status == "reconnecting"
    manager._retry_disabled = True
    assert manager.connection_status == "auth_failed"
    manager._retry_disabled = False
    manager._flood_wait_until = time.monotonic() + 30
    assert manager.connection_status == "rate_limited"


def test_reset_session_clears_auth_failed_and_allows_new_code(monkeypatch):
    monkeypatch.setattr(telethon, "TelegramClient", FakeClient)
    manager = make_manager(session_name="t-reset-session")
    manager.session_file.write_bytes(b"stale-auth-key")
    manager._retry_disabled = True
    manager._connect_error = "AuthKeyDuplicatedError"
    assert manager.connection_status == "auth_failed"

    manager.reset_session()
    try:
        assert not manager.session_file.exists()
        assert manager._retry_disabled is False
        assert manager.last_connect_error is None
        assert manager.connection_status == "connected"
        # The fresh auth key can now be used to request a login code.
        assert manager.send_code("+15550000000") == "phone-code-hash-123"
    finally:
        manager.stop()


def test_log_out_resets_session_even_when_remote_logout_fails(monkeypatch):
    class BadLogoutClient(FakeClient):
        async def log_out(self):
            raise RuntimeError("AuthKeyDuplicatedError")

    monkeypatch.setattr(telethon, "TelegramClient", BadLogoutClient)
    manager = make_manager(session_name="t-logout-reset")
    manager.start()
    try:
        manager._client.authorized = True
        manager.session_file.write_bytes(b"stale-auth-key")
        manager._retry_disabled = True
        manager.log_out()
        assert not manager.session_file.exists()
        assert manager._retry_disabled is False
        assert manager.connection_status == "connected"
    finally:
        manager.stop()
