"""Normalization of Telegram Bot API chat identifiers.

Telegram requires public usernames to be sent with a leading ``@`` in Bot API
``chat_id`` / ``from_chat_id`` parameters. The application stores source
usernames without ``@`` (useful for MTProto) and destinations with or without
it, depending on how the operator entered them. Normalizing at the Bot API
boundary keeps every publishing method consistent.
"""
from __future__ import annotations

import re

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{4,32}$")
_NUMERIC_RE = re.compile(r"^-?\d+$")
_T_ME_RE = re.compile(r"^(?:https?://)?t\.me/([A-Za-z0-9_]{4,32})/?$", re.IGNORECASE)


def normalize_chat_id(value: str | int | None) -> str:
    """Return the Bot API representation of a chat identifier.

    - ``gdcopier`` / ``@gdcopier`` / ``https://t.me/gdcopier`` -> ``@gdcopier``
    - ``-1001234567890`` -> ``-1001234567890`` (unchanged)

    A ValueError is raised for empty or malformed values so a bad identifier
    never silently turns into a request to the wrong chat.
    """
    if value is None:
        raise ValueError("empty chat id")
    raw = str(value).strip()
    if not raw:
        raise ValueError("empty chat id")

    link = _T_ME_RE.match(raw)
    if link:
        raw = "@" + link.group(1)

    if raw.startswith("@"):
        username = raw.lstrip("@").strip()
        if not _USERNAME_RE.fullmatch(username):
            raise ValueError(f"invalid username: {raw[:64]!r}")
        return f"@{username}"

    if _NUMERIC_RE.fullmatch(raw):
        # Channel/supergroup IDs already carry the -100 prefix; leave any
        # numeric identifier untouched rather than guessing its chat type.
        return raw

    if _USERNAME_RE.fullmatch(raw):
        return f"@{raw}"

    raise ValueError(f"invalid chat id: {raw[:64]!r}")


__all__ = ["normalize_chat_id"]
