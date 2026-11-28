"""Structured logging setup.

Every logger in the application should use this configuration so logs are
machine-parseable and secrets never leak into log output.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
from pathlib import Path
from typing import Any

from app.file_permissions import restrict_path
from app.security_utils import redact_text

# Only explicitly declared application fields are copied into ``extra``.
# Copying LogRecord.__dict__ leaked msg/args/exc_text and allowed precedence
# bugs to bypass redaction.
_ALLOWED_EXTRAS = frozenset({"reasons", "taskName"})


class StructuredFormatter(logging.Formatter):
    """JSON formatter that redacts message, exception text, and extras."""

    def format(self, record: logging.LogRecord) -> str:
        base: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        if record.exc_info:
            base["exception"] = redact_text(self.formatException(record.exc_info))
        elif record.exc_text:
            base["exception"] = redact_text(record.exc_text)
        if record.stack_info:
            base["stack"] = redact_text(record.stack_info)

        extras: dict[str, Any] = {}
        for key in _ALLOWED_EXTRAS:
            if key not in record.__dict__:
                continue
            extras[key] = self._safe_value(record.__dict__[key])
        if extras:
            base["extra"] = extras
        return json.dumps(base, ensure_ascii=False, default=str)

    @staticmethod
    def _safe_value(value: Any) -> Any:
        if isinstance(value, (str, int, float, bool)) or value is None:
            return redact_text(value) if isinstance(value, str) else value
        try:
            normalized = json.loads(json.dumps(value, default=str))
        except (TypeError, ValueError):
            return redact_text(str(value))
        return _redact_nested(normalized)


def _redact_nested(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [_redact_nested(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact_nested(item) for key, item in value.items()}
    return value


def setup_logging(level: str = "INFO", log_file: str | None = None) -> None:
    root = logging.getLogger()
    if root.handlers:  # already configured (e.g. under pytest)
        return
    root.setLevel(level.upper())

    console = logging.StreamHandler()
    console.setFormatter(StructuredFormatter())
    root.addHandler(console)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            str(path), maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        restrict_path(path)
        file_handler.setFormatter(StructuredFormatter())
        root.addHandler(file_handler)

    # Telethon is very chatty at INFO; keep it at WARNING unless debugging.
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
