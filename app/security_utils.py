"""Security helpers for redaction and local input hardening.

These helpers are intentionally dependency-free and deterministic. They are
used by logging, web responses, startup output, and error handling so that a
secret which reaches one layer is masked at every other layer too.
"""
from __future__ import annotations

import logging
import re
import secrets
from typing import Any, Mapping
from urllib.parse import urlsplit

# Order matters: longer patterns must run before shorter hex patterns.
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b[0-9a-f]{64}\b", re.IGNORECASE), "<redacted-secret-key>"),
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{10,}\b"), "<redacted-bot-token>"),
    (re.compile(r"\b[0-9a-f]{32}\b", re.IGNORECASE), "<redacted-hex-secret>"),
    (
        re.compile(r"(?i)\b([a-z][a-z0-9_]*://)[^/@\s]+@"),
        r"\1<redacted-credentials>@",
    ),
    (re.compile(r"(?<!\w)\+\d[\d\s()-]{7,}\d(?!\w)"), "<redacted-phone>"),
)

_KEY_VALUE_RE = re.compile(
    r"(?i)(?P<key>\b(?:bot_token|api_hash|api_id|password|phone_code_hash|secret|secret_key|token)\b\s*[=:]\s*)(?P<quote>[\"']?)(?P<value>[^\s\"',;]+)"
)

_SENSITIVE_DETAIL_KEYS = {
    "token",
    "bot_token",
    "api_hash",
    "password",
    "phone_code_hash",
    "secret",
    "secret_key",
    "authorization",
    "proxy",
}

_USERNAME_RE = re.compile(r"^@?[A-Za-z0-9_]{5,32}$")
_NUMERIC_ID_RE = re.compile(r"^-?\d{1,19}$")


def redact_text(value: Any) -> str:
    """Return a string with known secret shapes and key/value pairs masked."""
    text = value if isinstance(value, str) else str(value)

    def mask_key_value(match: re.Match[str]) -> str:
        return f"{match.group('key')}{match.group('quote')}<redacted>"

    text = _KEY_VALUE_RE.sub(mask_key_value, text)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def redact_url(url: Any) -> str:
    """Return a safe representation of a connection URL for UI/log/stdout."""
    if not isinstance(url, str) or not url.strip():
        return "<unset>"
    candidate = url.strip()
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return "<invalid-url>"
    if parts.scheme.lower() == "sqlite":
        return "sqlite:///***"
    if parts.username or parts.password:
        host = parts.hostname or "<host>"
        port = f":{parts.port}" if parts.port else ""
        path = parts.path or ""
        return f"{parts.scheme}://<redacted-credentials>@{host}{port}{path}"
    return redact_text(candidate)


def redact_mapping(values: Mapping[str, Any] | None) -> dict[str, str]:
    """Redact a details mapping, dropping keys that are sensitive by name."""
    result: dict[str, str] = {}
    for key, value in (values or {}).items():
        if str(key).lower() in _SENSITIVE_DETAIL_KEYS:
            continue
        result[str(key)] = redact_text(value)
    return result


def public_error(operation: str) -> tuple[str, str]:
    """Return a generic user-facing message and a short correlation id."""
    from app.i18n import t

    reference = secrets.token_hex(4)
    try:
        from flask import g

        lang = getattr(g, "lang", "fa")
    except RuntimeError:  # outside a request context (e.g. worker logs/tests)
        lang = "en"
    label = t(operation, lang)
    template = t("public_error_template", lang)
    return template.format(operation=label, reference=reference), reference


def log_sensitive_error(
    logger: logging.Logger,
    operation: str,
    exc: BaseException,
    reference: str,
    **details: Any,
) -> None:
    """Log sanitized error detail with a correlation id (never raw secrets)."""
    logger.error(
        "%s failed reference=%s type=%s detail=%s details=%s",
        operation,
        reference,
        type(exc).__name__,
        redact_text(exc)[:500],
        redact_mapping(details),
    )


def is_safe_telegram_identifier(value: Any) -> bool:
    """Validate a source/destination identifier without contacting Telegram."""
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or len(candidate) > 255:
        return False
    if candidate.startswith("@"):
        candidate = candidate[1:]
    if _USERNAME_RE.fullmatch(candidate):
        return True
    return bool(_NUMERIC_ID_RE.fullmatch(candidate))


__all__ = [
    "is_safe_telegram_identifier",
    "log_sensitive_error",
    "public_error",
    "redact_mapping",
    "redact_text",
    "redact_url",
]
