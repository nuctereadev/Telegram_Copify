"""Lightweight translation helper."""
from __future__ import annotations

import json
from pathlib import Path

_BASE = Path(__file__).resolve().parent
_CACHE: dict[str, dict] = {}


def load(lang: str) -> dict:
    if lang not in _CACHE:
        path = _BASE / f"{lang}.json"
        _CACHE[lang] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return _CACHE[lang]


def t(key: str, lang: str = "fa", **kwargs) -> str:
    value = load(lang).get(key, key)
    try:
        return value.format(**kwargs)
    except Exception:
        return value