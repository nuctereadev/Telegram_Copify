"""Single-instance and web-port guards for the application entrypoint.

The lock is an OS-held byte lock on a small file inside ``DATA_DIR``. The file
is intentionally not deleted: on clean exit, kill or crash the operating
system releases the lock, while the stale file itself remains harmless and
reusable. This works on Windows (``msvcrt``) and POSIX (``fcntl``) without an
extra dependency.

The port preflight binds the configured web address without enabling
``SO_REUSEADDR``. This matters on Windows, where address reuse can otherwise
allow two Waitress listeners to coexist on the same port.
"""
from __future__ import annotations

import json
import os
import socket
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

if sys.platform == "win32":  # pragma: no cover - platform specific
    import msvcrt
else:  # pragma: no cover - platform specific
    import fcntl

LOCK_FILENAME = "copier-instance.lock"
_LOCK_BYTES = 1
_METADATA_OFFSET = 1


class InstanceAlreadyRunningError(RuntimeError):
    """Raised when another runtime process already holds the instance lock."""


class PortUnavailableError(RuntimeError):
    """Raised when the configured web port cannot be bound exclusively."""


@dataclass(frozen=True)
class InstanceLock:
    """A live OS lock. Keep this object alive for the process lifetime."""

    path: Path
    pid: int
    _handle: BinaryIO

    def release(self) -> None:
        """Release the OS lock. Safe to call more than once."""
        if self._handle.closed:
            return
        try:
            self._handle.seek(0)
            if sys.platform == "win32":  # pragma: no cover - platform specific
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, _LOCK_BYTES)
            else:  # pragma: no cover - platform specific
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()

    def __enter__(self) -> "InstanceLock":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def default_instance_lock_path() -> Path:
    """Return the lock path for the configured data directory."""
    from app.config import config

    return config.data_dir / LOCK_FILENAME


def _lock_handle(handle: BinaryIO) -> None:
    if sys.platform == "win32":  # pragma: no cover - platform specific
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, _LOCK_BYTES)
    else:  # pragma: no cover - platform specific
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _read_owner(path: Path) -> dict[str, Any]:
    """Read lock metadata without touching the locked byte."""
    try:
        with path.open("rb") as handle:
            handle.seek(_METADATA_OFFSET)
            payload = handle.read(4096)
        value = json.loads(payload.decode("utf-8"))
        if isinstance(value, dict):
            return value
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    return {}


def _write_owner(handle: BinaryIO, metadata: dict[str, Any]) -> None:
    payload = json.dumps(metadata, sort_keys=True).encode("utf-8")
    handle.seek(0)
    handle.write(b"\0" + payload)
    handle.truncate()
    handle.flush()
    os.fsync(handle.fileno())


def acquire_instance_lock(
    path: str | Path | None = None,
    metadata: dict[str, Any] | None = None,
) -> InstanceLock:
    """Acquire the single-instance lock or raise ``InstanceAlreadyRunningError``.

    No process is stopped or killed here. If the lock is held, the caller gets
    a clear error containing the owner PID when it is known.
    """
    lock_path = Path(path) if path is not None else default_instance_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    # O_RDWR|O_CREAT (not append mode): metadata writes must honor seek(0)
    # while the lock byte stays at offset 0.
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    handle = os.fdopen(fd, "r+b")
    try:
        # Do not read byte 0 here: on Windows a live msvcrt byte lock denies
        # reads of that byte even to another handle in the same process.
        handle.seek(0, os.SEEK_END)
        if handle.tell() < _LOCK_BYTES:
            handle.seek(0)
            handle.write(b"\0")
            handle.flush()
            os.fsync(handle.fileno())

        handle.seek(0)
        try:
            _lock_handle(handle)
        except OSError as exc:
            owner = _read_owner(lock_path)
            pid = owner.get("pid")
            owner_text = f"PID {pid}" if isinstance(pid, int) else "unknown PID"
            raise InstanceAlreadyRunningError(
                f"another application instance is already running ({owner_text}); "
                f"lock file: {lock_path}"
            ) from exc

        info: dict[str, Any] = {
            "pid": os.getpid(),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        if metadata:
            info.update(metadata)
        _write_owner(handle, info)
        return InstanceLock(path=lock_path, pid=os.getpid(), _handle=handle)
    except Exception:
        handle.close()
        raise


def assert_port_available(host: str, port: int) -> None:
    """Check that ``host:port`` can be bound without address reuse.

    The probe binds and immediately closes; it never listens. A failure means
    a runtime (or another process) already owns the port.
    """
    try:
        infos = socket.getaddrinfo(host or "0.0.0.0", port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise PortUnavailableError(f"cannot resolve web bind address {host}:{port}: {exc}") from exc

    if not infos:
        raise PortUnavailableError(f"cannot resolve web bind address {host}:{port}")

    failure: OSError | None = None
    for family, socktype, proto, _canonical, sockaddr in infos:
        probe = socket.socket(family, socktype, proto)
        try:
            # Explicitly off: Windows otherwise permits two bind() calls when
            # both sockets set SO_REUSEADDR, which is how two run.py processes
            # were able to listen on 127.0.0.1:8000 at the same time.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            probe.bind(sockaddr)
        except OSError as exc:
            failure = exc
        finally:
            probe.close()

    if failure is not None:
        raise PortUnavailableError(
            f"web port {host}:{port} is already in use; only one runtime may bind it ({failure})"
        ) from failure
