"""Content rewriting engine with intensity and safe fallback."""
from __future__ import annotations

from typing import Any

from app.ai.provider import AIProvider
from app.logging_config import get_logger

logger = get_logger(__name__)


def rewrite_text(
    text: str,
    *,
    intensity: int = 0,
    style: str = "professional",
    instructions: str | None = None,
    provider: AIProvider | None = None,
    fallback_policy: str = "original",
) -> tuple[str, str]:
    """Return (text, status). status is 'original', 'rewritten', or 'fallback'."""
    if intensity <= 0 or provider is None or not provider.enabled:
        return text, "original"
    result = provider.rewrite(text, intensity=intensity, style=style, instructions=instructions)
    if result:
        return result, "rewritten"
    if fallback_policy == "original":
        return text, "fallback"
    # review/queued policies are handled by caller; here return original marked fallback
    return text, "fallback"