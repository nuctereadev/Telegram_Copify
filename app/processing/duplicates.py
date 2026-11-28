"""Duplicate detection: per-source message identity, content fingerprints, and similarity."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Iterable

# Persian/Arabic character normalization map
_CHAR_MAP = str.maketrans({
    "ي": "ی", "ك": "ک", "ى": "ی", "ئ": "ی", "ؤ": "و", "أ": "ا", "إ": "ا",
    "آ": "ا", "ة": "ه", "ٔ": "", "ٓ": "", "‌": " ", "‍": "",
})
_ARABIC_NUMERALS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_PERSIAN_NUMERALS = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")


def normalize_text(text: str | None) -> str:
    """Basic normalization for hashing (preserves punctuation differences)."""
    if not text:
        return ""
    normalized = text.strip()
    # Character normalization (Persian/Arabic)
    normalized = normalized.translate(_CHAR_MAP)
    normalized = normalized.translate(_ARABIC_NUMERALS)
    normalized = normalized.translate(_PERSIAN_NUMERALS)
    normalized = normalized.lower()
    # Strip URLs
    normalized = re.sub(r"https?://\S+", " ", normalized)
    normalized = re.sub(r"t\.me/\S+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def normalize_for_similarity(text: str | None) -> str:
    """Aggressive normalization for similarity comparison."""
    normalized = normalize_text(text)
    # Remove punctuation
    normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def text_hash(text: str | None) -> str | None:
    normalized = normalize_text(text)
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def content_hash(content_type: str, text: str | None, media_items: Iterable[dict]) -> str:
    """Fingerprint of the message content (text + media metadata)."""
    payload = {
        "content_type": content_type,
        "text": normalize_text(text),
        "media": sorted(
            [{"kind": m.get("kind"), **{k: v for k, v in m.items() if k != "kind"}} for m in media_items],
            key=lambda m: json.dumps(m, sort_keys=True, default=str),
        ),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def album_key(source_id: int, media_group_id: int | None, source_message_id: int) -> str:
    return f"{source_id}:{media_group_id or source_message_id}"


def _words(text: str | None) -> list[str]:
    return normalize_for_similarity(text).split()


def consecutive_match_count(text_a: str | None, text_b: str | None) -> int:
    """Longest run of consecutive matching words."""
    wa, wb = _words(text_a), _words(text_b)
    if not wa or not wb:
        return 0
    # Dynamic: longest common substring of word sequences
    best = 0
    for i in range(len(wa)):
        for j in range(len(wb)):
            k = 0
            while i + k < len(wa) and j + k < len(wb) and wa[i + k] == wb[j + k]:
                k += 1
            if k > best:
                best = k
    return best


def jaccard_similarity(text_a: str | None, text_b: str | None, n: int = 3) -> float:
    """Jaccard similarity over word n-grams (shingles)."""
    wa, wb = _words(text_a), _words(text_b)
    if len(wa) < n or len(wb) < n:
        # For short texts, fall back to word-set Jaccard
        sa, sb = set(wa), set(wb)
        if not sa or not sb:
            return 0.0
        return len(sa & sb) / len(sa | sb)
    def shingles(words, n):
        return set(tuple(words[i:i + n]) for i in range(len(words) - n + 1))
    sa, sb = shingles(wa, n), shingles(wb, n)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def is_duplicate(
    text_a: str | None,
    text_b: str | None,
    *,
    min_consecutive: int = 5,
    similarity_threshold: float = 0.75,
    min_length: int = 8,
) -> tuple[bool, float, int]:
    """Return (is_dup, similarity, consecutive_match)."""
    wa, wb = _words(text_a), _words(text_b)
    if len(wa) < min_length and len(wb) < min_length:
        # Too short: only exact match
        if normalize_text(text_a) and normalize_text(text_a) == normalize_text(text_b):
            return True, 1.0, len(wa)
        return False, 0.0, 0
    if normalize_text(text_a) == normalize_text(text_b):
        return True, 1.0, len(wa)
    consec = consecutive_match_count(text_a, text_b)
    if consec >= min_consecutive:
        return True, 1.0, consec
    sim = jaccard_similarity(text_a, text_b)
    if sim >= similarity_threshold:
        return True, sim, consec
    return False, sim, consec