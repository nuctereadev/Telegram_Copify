"""Text processing: channel identity replacement, footers, entity handling.

Entities are stored and emitted in UTF-16 offsets (the convention used by
both Telethon and the Bot API). Internally, replacement math happens in
Python code-point space and is converted back to UTF-16 at the end.
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

_URL_RE = re.compile(r"https?://\S+|t\.me/\S+", re.IGNORECASE)
_MENTION_RE = re.compile(r"(?<![\w])@([A-Za-z0-9_]{4,})")

# Markdown-style markers frequently left raw in channel posts (cross-posted by
# bots that render them as formatting). Matching Telegram's parse rules: a pair
# must not touch word characters on either side and cannot span lines.
_MARKDOWN_BOLD_RE = re.compile(r"(?<![\w])\*\*(.+?)\*\*(?![\w])")
_MARKDOWN_ITALIC_RE = re.compile(r"(?<![\w])__([^_\n]+?)__(?![\w])")
_MARKDOWN_CODE_RE = re.compile(r"`([^`\n]+?)`")


@dataclass
class ReplacementSpec:
    source_identifier: str
    destination_identifier: str


@dataclass
class ProcessedText:
    text: str
    entities: list[dict] | None
    changed: bool = False
    applied_replacements: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _identifier_pattern(identifier: str) -> re.Pattern:
    """Build a boundary-safe pattern for an identifier like @name, t.me/name or bare name."""
    ident = re.escape(identifier.strip())
    if identifier.startswith("@"):
        return re.compile(r"(?<![\w])" + ident + r"(?![\w])")
    if "t.me/" in identifier or identifier.startswith("http"):
        # Match inside https://t.me/... URLs as a substring (allowed right
        # after "//"), but not in the middle of a longer path segment.
        return re.compile(r"(?:^|(?<![\w/])|(?<=//))" + ident + r"(?![\w])", re.IGNORECASE)
    return re.compile(r"(?<![\w])" + ident + r"(?![\w])", re.IGNORECASE)


def identifier_pattern(identifier: str) -> re.Pattern:
    """Public access to the boundary-safe identifier pattern used by legacy rules."""
    return _identifier_pattern(identifier)


def _utf16_units(text: str) -> list[int]:
    return [2 if ord(ch) > 0xFFFF else 1 for ch in text]


def utf16_to_codepoint(text: str, utf16_offset: int) -> int:
    """Convert a UTF-16 offset into a Python code-point index."""
    units = _utf16_units(text)
    if utf16_offset <= 0:
        return 0
    total = 0
    for i, u in enumerate(units):
        if total >= utf16_offset:
            return i
        total += u
    return len(text)


def codepoint_to_utf16(text: str, cp_offset: int) -> int:
    return sum(_utf16_units(text[:cp_offset]))


def entities_to_codepoint(text: str, entities: Iterable[dict] | None) -> list[dict]:
    result = []
    for e in entities or []:
        item = dict(e)
        start = utf16_to_codepoint(text, int(item.get("offset", 0)))
        end = utf16_to_codepoint(text, int(item.get("offset", 0)) + int(item.get("length", 0)))
        item["offset"] = start
        item["length"] = max(0, end - start)
        result.append(item)
    return result


def entities_to_utf16(text: str, entities: Iterable[dict] | None) -> list[dict]:
    result = []
    text_len_cp = len(text)
    for e in entities or []:
        item = dict(e)
        start = int(item["offset"])
        length = int(item["length"])
        start = max(0, min(start, text_len_cp))
        length = max(0, min(length, text_len_cp - start))
        item["offset"] = codepoint_to_utf16(text, start)
        item["length"] = codepoint_to_utf16(text, start + length) - item["offset"]
        if item["length"] > 0:
            result.append(item)
    return result


def _entity_anchor_is_valid(entity: dict, anchor: str) -> bool:
    """Validate the text an entity points at before carrying it into an edit."""
    entity_type = entity.get("type")
    if not isinstance(entity_type, str) or not entity_type:
        return False
    if entity_type == "url":
        match = _URL_RE.match(anchor)
        return bool(match and match.end() == len(anchor))
    if entity_type == "mention":
        return anchor.startswith("@") and len(anchor) > 1
    if entity_type == "text_mention":
        return bool(entity.get("user_id"))
    if entity_type == "text_link":
        url = entity.get("url")
        return isinstance(url, str) and bool(url.strip())
    return True


def recover_link_entities(text: str, entities: Iterable[dict] | None) -> list[dict]:
    """Add URL/mention entities that can be safely parsed from ``text``."""
    result = [dict(entity) for entity in entities or [] if isinstance(entity, dict)]
    spans = {(int(e["offset"]), int(e["length"])) for e in result if "offset" in e and "length" in e}
    url_spans = [(match.start(), match.end()) for match in _URL_RE.finditer(text)]
    for match_start, match_end in url_spans:
        start = codepoint_to_utf16(text, match_start)
        length = codepoint_to_utf16(text, match_end) - start
        if (start, length) in spans:
            continue
        result.append({"type": "url", "offset": start, "length": length})
        spans.add((start, length))
    for match in _MENTION_RE.finditer(text):
        if any(start <= match.start() < end for start, end in url_spans):
            continue
        start = codepoint_to_utf16(text, match.start())
        length = codepoint_to_utf16(text, match.end()) - start
        if (start, length) in spans:
            continue
        result.append({"type": "mention", "offset": start, "length": length})
        spans.add((start, length))
    result.sort(key=lambda e: (int(e["offset"]), int(e["length"]), str(e.get("type"))))
    return result


def remap_entities_after_edit(
    old_text: str | None,
    old_entities: Iterable[dict] | None,
    new_text: str | None,
) -> list[dict]:
    """Re-anchor UTF-16 entities after a human edit.

    Entities are never copied by raw offset: each entity's original text span
    must still exist in the edited text. Validated entities are re-anchored at
    the closest matching occurrence, converted back to UTF-16, and supplemented
    with URLs/mentions that can be safely parsed from the new text.
    """
    old_text = old_text or ""
    new_text = new_text or ""
    old_utf16_len = codepoint_to_utf16(old_text, len(old_text))
    cp_entities: list[dict] = []

    for raw in old_entities or []:
        if not isinstance(raw, dict):
            continue
        try:
            start = int(raw.get("offset"))
            length = int(raw.get("length"))
        except (TypeError, ValueError):
            continue
        if start < 0 or length <= 0 or start + length > old_utf16_len:
            continue
        cp_start = utf16_to_codepoint(old_text, start)
        cp_end = utf16_to_codepoint(old_text, start + length)
        if cp_end <= cp_start or cp_end > len(old_text):
            continue
        anchor = old_text[cp_start:cp_end]
        if not anchor or not _entity_anchor_is_valid(raw, anchor):
            continue

        expected = int(cp_start * len(new_text) / max(1, len(old_text)))
        occurrences: list[int] = []
        position = new_text.find(anchor)
        while position != -1:
            occurrences.append(position)
            position = new_text.find(anchor, position + 1)
        if not occurrences:
            # The anchored text was deleted or changed: do not guess.
            continue
        new_start = min(occurrences, key=lambda pos: (abs(pos - expected), pos))
        item = dict(raw)
        item["offset"] = new_start
        item["length"] = len(anchor)
        cp_entities.append(item)

    # Drop exact duplicates (e.g. two identical entities after a paste).
    deduped: list[dict] = []
    seen: set[tuple] = set()
    for entity in cp_entities:
        key = (
            entity.get("type"),
            int(entity["offset"]),
            int(entity["length"]),
            str(entity.get("url") or ""),
            str(entity.get("user_id") or ""),
        )
        if key not in seen:
            seen.add(key)
            deduped.append(entity)

    # Recover entities whose anchored text changed (notably a rewritten URL)
    # from the edited text itself. Never overwrite a preserved entity.
    return recover_link_entities(new_text, entities_to_utf16(new_text, deduped))


def _merge_non_overlapping(primary: list[dict], secondary: list[dict]) -> list[dict]:
    """Merge entity lists; ``primary`` wins any overlap with ``secondary``."""
    combined = [(int(e["offset"]), int(e["length"]), 0, e) for e in primary]
    combined += [(int(e["offset"]), int(e["length"]), 1, e) for e in secondary]
    combined.sort(key=lambda item: (item[0], item[2], -item[1]))
    result: list[dict] = []
    last_end = -1
    for start, length, _priority, entity in combined:
        if start < last_end:
            continue
        result.append(entity)
        last_end = start + length
    return result


def normalize_markdown(
    text: str | None, entities: Iterable[dict] | None
) -> tuple[str, list[dict] | None, bool]:
    """Turn raw markdown markers (``**bold**``, ``__italic__``, `` `code` ``) into entities.

    Channel posts cross-posted by bots often keep literal markers in the text
    while readers see formatted output. Publishing such text verbatim shows
    the asterisks in the destination, so the markers are stripped here and
    replaced with real formatting entities, mirroring Telegram's markdown
    parsing rules (pairs must not touch word characters or span lines).
    """
    old_text = text or ""
    matches: list[tuple[int, int, str, str]] = []
    for pattern, entity_type in (
        (_MARKDOWN_BOLD_RE, "bold"),
        (_MARKDOWN_ITALIC_RE, "italic"),
        (_MARKDOWN_CODE_RE, "code"),
    ):
        for match in pattern.finditer(old_text):
            content = match.group(1)
            if not content or content.strip() != content:
                continue
            matches.append((match.start(), match.end(), content, entity_type))
    if not matches:
        return old_text, list(entities) if entities else None, False

    matches.sort(key=lambda m: (m[0], -m[1]))
    selected: list[tuple[int, int, str, str]] = []
    last_end = -1
    for start, end, content, entity_type in matches:
        if start < last_end:
            continue
        selected.append((start, end, content, entity_type))
        last_end = end

    new_parts: list[str] = []
    parsed: list[dict] = []  # code-point offsets
    cursor = 0
    for start, end, content, entity_type in selected:
        new_parts.append(old_text[cursor:start])
        parsed.append(
            {"type": entity_type, "offset": sum(len(p) for p in new_parts), "length": len(content)}
        )
        new_parts.append(content)
        cursor = end
    new_parts.append(old_text[cursor:])
    new_text = "".join(new_parts)

    parsed_utf16 = entities_to_utf16(new_text, parsed)
    remapped = remap_entities_after_edit(old_text, entities, new_text)
    merged = _merge_non_overlapping(parsed_utf16, remapped)
    return new_text, merged, True


def _delta_function(replacements: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    """Cumulative delta at each replaced span end, sorted by end position."""
    events: dict[int, int] = {}
    for start, end, delta in replacements:
        events[end] = events.get(end, 0) + delta
    return sorted(events.items())


def apply_replacements(
    text: str,
    entities: list[dict] | None,
    specs: Sequence[ReplacementSpec],
) -> ProcessedText:
    """Replace configured identifiers, preserving entity offsets."""
    if not text or not specs:
        return ProcessedText(text=text, entities=entities, changed=False)

    cp_entities = entities_to_codepoint(text, entities)
    spans: list[tuple[int, int, str, str]] = []  # start, end, new, source
    for spec in specs:
        pattern = _identifier_pattern(spec.source_identifier)
        for match in pattern.finditer(text):
            spans.append((match.start(), match.end(), spec.destination_identifier, spec.source_identifier))
    if not spans:
        return ProcessedText(text=text, entities=entities, changed=False)

    spans.sort(key=lambda s: (s[0], -s[1]))
    selected: list[tuple[int, int, str, str]] = []
    last_end = -1
    for span in spans:
        if span[0] < last_end:  # overlapping: keep the first, deterministic
            continue
        selected.append(span)
        last_end = span[1]

    pieces: list[str] = []
    cursor = 0
    deltas: list[tuple[int, int, int]] = []
    applied: list[dict] = []
    for start, end, new, source in selected:
        pieces.append(text[cursor:start])
        pieces.append(new)
        deltas.append((start, end, len(new) - (end - start)))
        applied.append({"source": source, "destination": new})
        cursor = end
    pieces.append(text[cursor:])
    new_text = "".join(pieces)

    events = _delta_function(deltas)
    ends = [e[0] for e in events]

    def delta_at(pos: int) -> int:
        idx = bisect.bisect_right(ends, pos)
        return events[idx - 1][1] if idx > 0 else 0

    new_entities: list[dict] = []
    for ent in cp_entities:
        start = int(ent["offset"])
        end = start + int(ent["length"])
        new_start = start + delta_at(start)
        new_end = end + delta_at(end)
        new_ent = dict(ent)
        new_ent["offset"] = max(0, new_start)
        new_ent["length"] = max(0, new_end - new_start)
        if new_ent["length"] <= 0:
            continue
        if ent.get("type") == "text_link" and ent.get("url"):
            for start_s, end_s, new_s, source_s in selected:
                if start_s <= start and end <= end_s:
                    new_ent["url"] = new_s
                    break
        new_entities.append(new_ent)

    new_entities = [e for e in new_entities if int(e["offset"]) + int(e["length"]) <= len(new_text)]
    utf16_entities = entities_to_utf16(new_text, new_entities)
    return ProcessedText(
        text=new_text,
        entities=utf16_entities or None,
        changed=True,
        applied_replacements=applied,
    )


def strip_links(text: str | None, entities: Iterable[dict] | None) -> ProcessedText:
    """Remove links and usernames from the text: visible URLs and @mentions
    are deleted and ``url`` / ``text_link`` / ``mention`` / ``text_mention``
    entities dropped. Remaining entities are re-anchored to their surviving
    spans; formatting inside a deleted span is lost."""
    text = text or ""
    if not text:
        return ProcessedText(text=text, entities=list(entities) if entities else None, changed=False)

    removable_types = ("url", "text_link", "mention", "text_mention")
    cp_entities = entities_to_codepoint(text, entities)
    spans: list[tuple[int, int]] = []
    for ent in cp_entities:
        if not isinstance(ent, dict) or ent.get("type") not in removable_types:
            continue
        try:
            start = int(ent["offset"])
            length = int(ent["length"])
        except (KeyError, TypeError, ValueError):
            continue
        if start < 0 or length <= 0 or start + length > len(text):
            continue
        spans.append((start, start + length))
    url_spans: list[tuple[int, int]] = []
    for match in _URL_RE.finditer(text):
        # Don't swallow trailing punctuation right after the URL.
        end = match.end()
        while end > match.start() and text[end - 1] in ".,;:!?،؛؟\"'":
            end -= 1
        if end > match.start():
            url_spans.append((match.start(), end))
            spans.append((match.start(), end))
    for match in _MENTION_RE.finditer(text):
        if any(s <= match.start() < e for s, e in url_spans):
            continue
        spans.append((match.start(), match.end()))
    if not spans:
        return ProcessedText(text=text, entities=entities, changed=False)

    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    # Absorb one adjacent space so words don't end up double-spaced. Prefer
    # the space after the link; fall back to the one before it.
    extended: list[tuple[int, int]] = []
    for start, end in merged:
        if end < len(text) and text[end] == " ":
            end += 1
        elif start > 0 and text[start - 1] == " ":
            start -= 1
        extended.append((start, end))
    extended.sort()
    merged = []
    for start, end in extended:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    pieces: list[str] = []
    cursor = 0
    deltas: list[tuple[int, int, int]] = []
    for start, end in merged:
        pieces.append(text[cursor:start])
        deltas.append((start, end, start - end))
        cursor = end
    pieces.append(text[cursor:])
    new_text = "".join(pieces)

    events = _delta_function(deltas)
    ends = [e[0] for e in events]

    def delta_at(pos: int) -> int:
        idx = bisect.bisect_right(ends, pos)
        return events[idx - 1][1] if idx > 0 else 0

    def surviving(start: int, end: int) -> list[tuple[int, int]]:
        result: list[tuple[int, int]] = []
        cursor = start
        for s, e in merged:
            if e <= start or s >= end:
                continue
            if s > cursor:
                result.append((cursor, min(s, end)))
            cursor = max(cursor, e)
        if cursor < end:
            result.append((cursor, end))
        return result

    new_entities: list[dict] = []
    for ent in cp_entities:
        if not isinstance(ent, dict) or ent.get("type") in removable_types:
            continue
        try:
            start = int(ent["offset"])
            length = int(ent["length"])
        except (KeyError, TypeError, ValueError):
            continue
        if start < 0 or length <= 0 or start + length > len(text):
            continue
        survivors = surviving(start, start + length)
        if not survivors:
            continue
        new_start, new_end = max(survivors, key=lambda s: s[1] - s[0])
        new_ent = dict(ent)
        new_ent["offset"] = new_start + delta_at(new_start)
        new_ent["length"] = (new_end - new_start) + (delta_at(new_end) - delta_at(new_start))
        if new_ent["length"] <= 0:
            continue
        new_entities.append(new_ent)

    new_entities = [e for e in new_entities if int(e["offset"]) + int(e["length"]) <= len(new_text)]
    utf16_entities = entities_to_utf16(new_text, new_entities)
    return ProcessedText(text=new_text, entities=utf16_entities or None, changed=True)


def append_footer(text: str, entities: list[dict] | None, footer_template: str | None, context: dict | None = None) -> ProcessedText:
    """Append a configurable footer. URLs inside the footer get `url` entities."""
    if not footer_template:
        return ProcessedText(text=text, entities=entities, changed=False)
    footer = footer_template
    for key, value in (context or {}).items():
        footer = footer.replace("{" + key + "}", str(value))
    if not footer.strip():
        return ProcessedText(text=text, entities=entities, changed=False)

    separator = "\n\n" if text else ""
    new_text = text + separator + footer
    cp_entities = entities_to_codepoint(text, entities)
    footer_start = len(text) + len(separator)
    for match in _URL_RE.finditer(footer):
        cp_entities.append(
            {"type": "url", "offset": footer_start + match.start(), "length": match.end() - match.start()}
        )
    return ProcessedText(
        text=new_text,
        entities=entities_to_utf16(new_text, cp_entities),
        changed=True,
    )


def process_text(
    text: str,
    entities: list[dict] | None,
    replacement_specs: Sequence[ReplacementSpec],
    footer_template: str | None = None,
    footer_context: dict | None = None,
) -> ProcessedText:
    result = apply_replacements(text, entities, replacement_specs)
    if result.changed:
        text, entities = result.text, result.entities
        applied = result.applied_replacements
        changed = True
    else:
        applied = []
        changed = False
    footer_result = append_footer(text, entities, footer_template, footer_context)
    return ProcessedText(
        text=footer_result.text,
        entities=footer_result.entities,
        changed=changed or footer_result.changed,
        applied_replacements=applied,
    )


def extract_links(text: str, entities: list[dict] | None) -> list[str]:
    """Collect all URLs from text and text_link entities."""
    links: list[str] = []
    for match in _URL_RE.finditer(text or ""):
        links.append(match.group(0))
    cp_entities = entities_to_codepoint(text or "", entities)
    for ent in cp_entities:
        if ent.get("type") == "text_link" and ent.get("url"):
            links.append(ent["url"])
    return links


def extract_usernames(text: str, entities: list[dict] | None) -> list[str]:
    """Collect @usernames and text_mention user ids from text and entities."""
    usernames: list[str] = []
    for match in re.finditer(r"(?<![\w])@([A-Za-z0-9_]{4,})", text or ""):
        usernames.append(match.group(1))
    cp_entities = entities_to_codepoint(text or "", entities)
    for ent in cp_entities:
        if ent.get("type") == "text_mention" and ent.get("user_id"):
            usernames.append(str(ent["user_id"]))
    return usernames
