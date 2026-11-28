"""Durable on-disk journal for Telegram publish attempts.

The Bot API cannot participate in a local database transaction. Before the
first publish call the worker persists an attempt token in the queue row; as
soon as Telegram returns message IDs they are written here with fsync. If the
database commit then fails or the process crashes, startup recovery reads this
journal and confirms the job instead of publishing it again.

If no result was journaled, recovery moves the job to ``needs_confirm`` rather
than guessing: an uncertain send is never retried blindly.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from app.config import config
from app.file_permissions import restrict_path

logger = logging.getLogger(__name__)


_TOKEN_RE = re.compile(r"[0-9a-f]{32}\Z")


def journal_dir() -> Path:
    path = config.data_dir / "publish-attempts"
    path.mkdir(parents=True, exist_ok=True)
    restrict_path(path)
    return path


def _path(token: str) -> Path:
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        raise ValueError("invalid publish attempt token")
    target = (journal_dir() / f"{token}.json").resolve()
    if target.parent != journal_dir().resolve():
        raise ValueError("publish attempt path escaped journal directory")
    return target


def write(token: str, job_id: int, message_ids: list[int]) -> Path:
    """Atomically and durably store the Telegram result for one attempt."""
    target = _path(token)
    payload = {
        "attempt_id": token,
        "job_id": int(job_id),
        "message_ids": [int(value) for value in message_ids],
    }
    fd, tmp_name = tempfile.mkstemp(prefix=f".{token}-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
        try:  # best effort: Windows may not allow opening a directory handle
            dir_fd = os.open(str(target.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return target


def read(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        payload = json.loads(_path(token).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def delete(token: str | None) -> None:
    if not token:
        return
    try:
        _path(token).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def records() -> list[dict[str, Any]]:
    """All journal records currently on disk (used to prune stale entries)."""
    result: list[dict[str, Any]] = []
    for path in journal_dir().glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("ignoring unreadable publish journal %s", path.name)
            continue
        if isinstance(payload, dict):
            result.append(payload)
    return result


__all__ = ["journal_dir", "write", "read", "delete", "records"]
