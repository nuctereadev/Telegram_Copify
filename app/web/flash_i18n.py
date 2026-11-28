"""Localized flash messages.

Route modules use the English message as a translation key so the same call
renders Persian text when the UI language is Persian and English otherwise.
Messages without a translation key are passed through unchanged.
"""
from __future__ import annotations

from flask import flash as _flask_flash, g


def flash(message: str, category: str = "message") -> None:
    from app.i18n import t

    text = str(message)
    try:
        lang = getattr(g, "lang", "fa")
    except RuntimeError:  # outside a request context
        lang = "fa"
    _flask_flash(t(text, lang), category)
