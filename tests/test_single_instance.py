"""Regression tests for T-001 single-instance and shutdown behavior."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.single_instance import (
    InstanceAlreadyRunningError,
    PortUnavailableError,
    acquire_instance_lock,
    assert_port_available,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_CHILD_SCRIPT = r"""
import sys
import time
from pathlib import Path

from app.single_instance import InstanceAlreadyRunningError, acquire_instance_lock

lock_path, ready_path = sys.argv[1], sys.argv[2]
try:
    lock = acquire_instance_lock(lock_path, {"web_host": "127.0.0.1", "web_port": 8000})
except InstanceAlreadyRunningError as exc:
    print(str(exc), file=sys.stderr, flush=True)
    raise SystemExit(3)

Path(ready_path).write_text("ready", encoding="utf-8")
try:
    time.sleep(10)
finally:
    lock.release()
"""


def _child_env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["DATA_DIR"] = str(tmp_path / "data")
    return env


def _wait_for(path: Path, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.05)
    return False


def _stop_child(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive cleanup
        proc.kill()
        proc.wait(timeout=5)


def test_two_simultaneous_instances_second_fails_clearly(tmp_path: Path) -> None:
    lock_path = tmp_path / "copier-instance.lock"
    first_ready = tmp_path / "first.ready"
    third_ready = tmp_path / "third.ready"
    env = _child_env(tmp_path)

    first = subprocess.Popen(
        [sys.executable, "-c", _CHILD_SCRIPT, str(lock_path), str(first_ready)],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    third = None
    try:
        assert _wait_for(first_ready), "first instance did not acquire the lock"

        second = subprocess.run(
            [sys.executable, "-c", _CHILD_SCRIPT, str(lock_path), str(tmp_path / "second.ready")],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert second.returncode == 3
        assert "already running" in second.stderr
        assert "PID" in second.stderr

        with lock_path.open("rb") as handle:
            handle.seek(1)
            owner = json.loads(handle.read(4096).decode("utf-8"))
        assert owner["pid"] > 0

        # Simulated crash/kill: the OS releases the lock and a later start works.
        _stop_child(first)
        third = subprocess.Popen(
            [sys.executable, "-c", _CHILD_SCRIPT, str(lock_path), str(third_ready)],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert _wait_for(third_ready), "lock was not reusable after process termination"
    finally:
        _stop_child(first)
        if third is not None:
            _stop_child(third)


def test_instance_lock_is_released_and_file_is_not_deleted(tmp_path: Path) -> None:
    lock_path = tmp_path / "nested" / "copier-instance.lock"

    with acquire_instance_lock(lock_path, {"web_port": 8000}) as lock:
        assert lock.path == lock_path
        assert lock.pid == os.getpid()
        with pytest.raises(InstanceAlreadyRunningError):
            acquire_instance_lock(lock_path)

    assert lock_path.exists()
    reacquired = acquire_instance_lock(lock_path)
    try:
        assert reacquired.pid == os.getpid()
    finally:
        reacquired.release()


def test_port_preflight_rejects_existing_listener() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        with pytest.raises(PortUnavailableError, match="already in use"):
            assert_port_available("127.0.0.1", port)
    finally:
        listener.close()

    assert_port_available("127.0.0.1", port)


def test_run_rejects_duplicate_before_database_initialization(tmp_path: Path, monkeypatch, capsys) -> None:
    import run

    monkeypatch.setattr(run, "default_instance_lock_path", lambda: tmp_path / "copier-instance.lock")

    def duplicate(*_args, **_kwargs):
        raise InstanceAlreadyRunningError("another application instance is already running (PID 42)")

    monkeypatch.setattr(run, "acquire_instance_lock", duplicate)
    monkeypatch.setattr(sys, "argv", ["run.py"])

    assert run.main() == 2
    assert "already running" in capsys.readouterr().err


def test_start_workers_is_idempotent_and_stop_joins_threads(monkeypatch) -> None:
    from app import runtime as runtime_module

    class FakeThread:
        def __init__(self, name: str) -> None:
            self.name = name
            self.daemon = True
            self._alive = False

        def start(self) -> None:
            self._alive = True

        def join(self, timeout: float | None = None) -> None:
            self._alive = False

        def is_alive(self) -> bool:
            return self._alive

    started: list[str] = []

    def make_thread(name: str):
        def factory(*_args, **_kwargs):
            thread = FakeThread(name)
            started.append(name)
            return thread

        return factory

    telethon = SimpleNamespace(start=lambda: None, stop=lambda: None)
    bot_api = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(runtime_module, "TelethonManager", lambda: telethon)
    monkeypatch.setattr(runtime_module, "BotApi", lambda *_a, **_k: bot_api)
    monkeypatch.setattr(runtime_module, "CollectorWorker", make_thread("collector"))
    monkeypatch.setattr(runtime_module, "PublisherWorker", make_thread("publisher"))
    monkeypatch.setattr(runtime_module, "QueueSweeper", make_thread("sweeper"))
    monkeypatch.setattr(runtime_module, "emit", lambda *_a, **_k: None)

    instance = runtime_module.Application()
    instance.start_workers()
    first_start = list(started)
    instance.start_workers()
    assert started == first_start
    assert len(instance.threads) == len(first_start)

    instance.stop()
    assert instance.stop_event.is_set()
    assert all(not thread.is_alive() for thread in instance.threads)
    instance.stop()  # idempotent: signal handler + finally must be safe
