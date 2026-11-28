"""Provider-independent AI client with safe fallback."""
from __future__ import annotations

import json
from typing import Any

import httpx

from app.logging_config import get_logger
from app.security_utils import redact_text

logger = get_logger(__name__)


class AIProviderError(Exception):
    pass


class AIProvider:
    def __init__(
        self,
        *,
        enabled: bool = False,
        provider: str = "openai-compatible",
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        temperature: float = 0.3,
        timeout_seconds: int = 30,
    ) -> None:
        self.enabled = enabled
        self.provider = provider
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        self.api_key = api_key
        self.model = model or "gpt-4o-mini"
        self.temperature = temperature
        self.timeout_seconds = timeout_seconds

    def rewrite(
        self,
        text: str,
        *,
        intensity: int = 0,
        style: str = "professional",
        instructions: str | None = None,
        preserve_facts: bool = True,
    ) -> str | None:
        if not self.enabled or not text.strip():
            return None
        if intensity <= 0:
            return text
        prompt = self._build_prompt(text, intensity, style, instructions, preserve_facts)
        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                json={
                    "model": self.model,
                    "temperature": self.temperature,
                    "messages": [
                        {"role": "system", "content": "You are a careful editor. Preserve facts, names, numbers, links and meaning."},
                        {"role": "user", "content": prompt},
                    ],
                },
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            return content.strip() if content else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("AI rewrite failed: %s", redact_text(str(exc)))
            return None

    @staticmethod
    def _build_prompt(text: str, intensity: int, style: str, instructions: str | None, preserve_facts: bool) -> str:
        return (
            f"Rewrite the following message with intensity {intensity}/100 in a {style} style. "
            "Preserve all facts, names, numbers, prices, dates, links and technical details. "
            "Do not add fabricated information. "
            f"Additional instructions: {instructions or 'none'}\n\n"
            f"Original:\n{text}"
        )