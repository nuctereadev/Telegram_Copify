"""Ordered, scope-aware text replacement engine.

Legacy identifier rules keep their original boundary-safe behavior. Newer
rules can replace/delete phrases, delete delimited sections, or use a
conservatively validated regex. Every operation re-anchors UTF-16 entities.
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from app.processing.text_processor import (
    entities_to_codepoint,
    entities_to_utf16,
    identifier_pattern,
    recover_link_entities,
)

MAX_PATTERN_LENGTH = 200
MAX_TEXT_LENGTH = 20_000
MAX_MATCHES = 1000
MAX_GROUPS = 10
MAX_REPEAT = 100

OPERATIONS = ("replace", "delete", "delete_section")
MATCH_TYPES = ("identifier", "phrase", "regex", "section")

_BRACE_QUANTIFIER = re.compile(r"^\{(\d+)(?:,(\d*))?\}")
_URL_LIKE = re.compile(r"^(?:https?://|t\.me/)\S+$", re.IGNORECASE)


@dataclass(frozen=True)
class TextRule:
    id: int | None = None
    name: str = ""
    operation: str = "replace"
    source: str = ""
    replacement: str = ""
    match_type: str = "phrase"
    case_sensitive: bool = False
    priority: int = 0
    section_start: str | None = None
    section_end: str | None = None

    @property
    def label(self) -> str:
        return self.name or self.source or self.operation


@dataclass
class RuleOutcome:
    rule: TextRule
    matches: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.rule.id,
            "name": self.rule.label,
            "operation": self.rule.operation,
            "match_type": self.rule.match_type,
            "matches": self.matches,
            "priority": self.rule.priority,
        }


@dataclass
class ReplacementResult:
    text: str
    entities: list[dict] | None
    changed: bool = False
    applied: list[RuleOutcome] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def rule_from_model(row: Any) -> TextRule:
    """Adapt a ``ReplacementRule`` ORM row to the processing engine."""
    return TextRule(
        id=getattr(row, "id", None),
        name=(getattr(row, "name", "") or ""),
        operation=(getattr(row, "operation", "replace") or "replace"),
        source=(getattr(row, "source_identifier", "") or ""),
        replacement=(getattr(row, "destination_identifier", "") or ""),
        match_type=(getattr(row, "match_type", "identifier") or "identifier"),
        case_sensitive=bool(getattr(row, "case_sensitive", False)),
        priority=int(getattr(row, "priority", 0) or 0),
        section_start=getattr(row, "section_start", None),
        section_end=getattr(row, "section_end", None),
    )


def regex_safety_error(pattern: str) -> str | None:
    """Reject regex constructs that can backtrack catastrophically.

    Python's ``re`` has no match timeout, so the engine accepts only a small,
    linear-safe subset: bounded quantifiers, no backreferences, no lookarounds,
    no inline flags, and no quantified groups that contain quantifiers or
    alternation.
    """
    if not pattern:
        return "pattern is empty"
    if len(pattern) > MAX_PATTERN_LENGTH:
        return f"pattern is too long (max {MAX_PATTERN_LENGTH})"

    groups: list[dict[str, bool]] = []
    in_class = False
    last_was_quantifier = False
    pending_group: dict[str, bool] | None = None

    def mark_quantified() -> None:
        for group in groups:
            group["quant"] = True

    def mark_alternation() -> None:
        for group in groups:
            group["alt"] = True

    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            if index + 1 >= len(pattern):
                return "trailing escape"
            following = pattern[index + 1]
            if following.isdigit() or (following == "g" and pattern[index + 2 : index + 3] == "<"):
                return "backreferences are not allowed"
            index += 2
            pending_group = None
            last_was_quantifier = False
            continue
        if in_class:
            if char == "]":
                in_class = False
            index += 1
            continue
        if char == "[":
            in_class = True
            pending_group = None
            last_was_quantifier = False
            index += 1
            continue
        if char == "(":
            if pattern.startswith("(?:", index):
                groups.append({"quant": False, "alt": False})
                index += 3
            elif pattern.startswith("(?", index):
                return "lookarounds, flags and named groups are not allowed"
            else:
                groups.append({"quant": False, "alt": False})
                index += 1
            if len(groups) > MAX_GROUPS:
                return f"too many groups (max {MAX_GROUPS})"
            pending_group = None
            last_was_quantifier = False
            continue
        if char == ")":
            if not groups:
                return "unbalanced parentheses"
            pending_group = groups.pop()
            index += 1
            last_was_quantifier = False
            continue
        if char == "|":
            mark_alternation()
            pending_group = None
            last_was_quantifier = False
            index += 1
            continue
        if char in "+*?":
            if last_was_quantifier:
                return "repeated quantifiers are not allowed"
            if pending_group is not None:
                if pending_group["quant"] or pending_group["alt"]:
                    return "quantified groups containing quantifiers or alternation are not allowed"
                pending_group["quant"] = True
            mark_quantified()
            pending_group = None
            last_was_quantifier = True
            index += 1
            continue
        if char == "{":
            match = _BRACE_QUANTIFIER.match(pattern[index:])
            if match:
                if last_was_quantifier:
                    return "repeated quantifiers are not allowed"
                minimum = int(match.group(1))
                upper = match.group(2)
                if upper == "":
                    return "open-ended repeats are not allowed"
                maximum = int(upper) if upper else minimum
                if minimum > MAX_REPEAT or maximum > MAX_REPEAT or maximum < minimum:
                    return f"repeat count is too large (max {MAX_REPEAT})"
                if pending_group is not None:
                    if pending_group["quant"] or pending_group["alt"]:
                        return "quantified groups containing quantifiers or alternation are not allowed"
                    pending_group["quant"] = True
                mark_quantified()
                pending_group = None
                last_was_quantifier = True
                index += match.end()
            else:
                # A literal brace is valid in a regex; let re.compile decide.
                pending_group = None
                last_was_quantifier = False
                index += 1
            continue
        pending_group = None
        last_was_quantifier = False
        index += 1

    if in_class:
        return "unterminated character class"
    if groups:
        return "unbalanced parentheses"
    return None


def compile_rule_pattern(rule: TextRule) -> re.Pattern:
    """Compile a validated rule to a bounded, Unicode-aware pattern."""
    flags = 0 if rule.case_sensitive else re.IGNORECASE
    if rule.match_type == "identifier":
        return identifier_pattern(rule.source)
    if rule.match_type == "phrase":
        escaped = re.escape(rule.source)
        left = r"(?<!\w)" if rule.source and (rule.source[0].isalnum() or rule.source[0] == "_") else ""
        right = r"(?!\w)" if rule.source and (rule.source[-1].isalnum() or rule.source[-1] == "_") else ""
        return re.compile(left + escaped + right, flags)
    if rule.match_type == "regex":
        safety_error = regex_safety_error(rule.source)
        if safety_error:
            raise ValueError(safety_error)
        return re.compile(rule.source, flags)
    raise ValueError(f"unsupported match type: {rule.match_type}")


def validate_rule(rule: TextRule) -> str | None:
    """Return a human-readable validation error, or None when safe to apply."""
    if rule.operation not in OPERATIONS:
        return f"unsupported operation: {rule.operation}"
    if rule.match_type not in MATCH_TYPES:
        return f"unsupported match type: {rule.match_type}"
    if not -1000 <= rule.priority <= 1000:
        return "priority must be between -1000 and 1000"
    if rule.operation == "delete_section":
        if not rule.section_start or not rule.section_end:
            return "section start and end are required"
        if len(rule.section_start) > 512 or len(rule.section_end) > 512:
            return "section boundaries must be at most 512 characters"
        return None
    if not rule.source:
        return "source text is required"
    if rule.operation == "replace" and not rule.replacement:
        return "replacement text is required"
    if len(rule.replacement) > 2000:
        return "replacement text is too long"
    if rule.match_type == "regex":
        error = regex_safety_error(rule.source)
        if error:
            return error
    elif len(rule.source) > 512:
        return "source text is too long"
    try:
        compile_rule_pattern(rule)
    except re.error as exc:
        return f"invalid regex: {exc}"
    except ValueError as exc:
        return str(exc)
    return None


def _splice(text: str, spans: Sequence[tuple[int, int, str]]) -> str:
    pieces: list[str] = []
    cursor = 0
    for start, end, replacement in spans:
        pieces.append(text[cursor:start])
        pieces.append(replacement)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _remap_entities(
    text: str,
    entities: Iterable[dict],
    spans: Sequence[tuple[int, int, str]],
) -> list[dict]:
    """Shift entity offsets after a set of non-overlapping code-point spans."""
    cp_entities = entities_to_codepoint(text, entities)
    new_text = _splice(text, spans)
    events: dict[int, int] = {}
    for start, end, replacement in spans:
        events[end] = events.get(end, 0) + len(replacement) - (end - start)
    ends = sorted(events)

    def delta_at(position: int) -> int:
        index = bisect.bisect_right(ends, position)
        return events[ends[index - 1]] if index > 0 else 0

    new_entities: list[dict] = []
    for entity in cp_entities:
        start = int(entity["offset"])
        end = start + int(entity["length"])
        new_start = max(0, start + delta_at(start))
        new_end = max(new_start, end + delta_at(end))
        item = dict(entity)
        item["offset"] = new_start
        item["length"] = new_end - new_start
        if item["length"] <= 0 or new_end > len(new_text):
            continue
        if item.get("type") == "text_link" and item.get("url"):
            for span_start, span_end, replacement in spans:
                if span_start <= start and end <= span_end and _URL_LIKE.match(replacement):
                    item["url"] = replacement
                    break
        new_entities.append(item)
    return entities_to_utf16(new_text, new_entities)


def _spans_for_rule(
    text: str,
    rule: TextRule,
    errors: list[str],
) -> list[tuple[int, int, str]]:
    if rule.operation == "delete_section":
        start = text.find(rule.section_start or "")
        if start < 0:
            return []
        end_search = start + len(rule.section_start or "")
        end = text.find(rule.section_end or "", end_search)
        if end < 0:
            return []
        return [(start, end + len(rule.section_end or ""), "")]

    try:
        pattern = compile_rule_pattern(rule)
    except (re.error, ValueError) as exc:
        errors.append(f"{rule.label}: {exc}")
        return []
    matches = list(pattern.finditer(text))
    if len(matches) > MAX_MATCHES:
        errors.append(f"{rule.label}: too many matches (max {MAX_MATCHES})")
        return []

    template = "" if rule.operation == "delete" else rule.replacement
    spans: list[tuple[int, int, str]] = []
    for match in matches:
        if match.start() == match.end():
            continue
        replacement = template
        if template and rule.match_type == "regex":
            try:
                replacement = match.expand(template)
            except re.error:
                # A literal backslash in the replacement is kept verbatim.
                replacement = template
        if text[match.start() : match.end()] == replacement:
            continue
        spans.append((match.start(), match.end(), replacement))
    return spans


def apply_text_rules(
    text: str | None,
    entities: Iterable[dict] | None,
    rules: Sequence[TextRule],
) -> ReplacementResult:
    """Apply rules in priority order and keep UTF-16 entities aligned."""
    current_text = text or ""
    current_entities = [dict(entity) for entity in entities or [] if isinstance(entity, dict)]
    applied: list[RuleOutcome] = []
    errors: list[str] = []

    if len(current_text) > MAX_TEXT_LENGTH:
        return ReplacementResult(
            text=current_text,
            entities=recover_link_entities(current_text, current_entities),
            errors=[f"text is too long for replacement rules (max {MAX_TEXT_LENGTH})"],
        )

    for rule in sorted(rules, key=lambda item: (item.priority, item.id or 0)):
        validation_error = validate_rule(rule)
        if validation_error:
            errors.append(f"{rule.label}: {validation_error}")
            continue
        spans = _spans_for_rule(current_text, rule, errors)
        if not spans:
            continue
        new_text = _splice(current_text, spans)
        current_entities = _remap_entities(current_text, current_entities, spans)
        current_text = new_text
        applied.append(RuleOutcome(rule=rule, matches=len(spans)))

    return ReplacementResult(
        text=current_text,
        entities=recover_link_entities(current_text, current_entities) or None,
        changed=bool(applied),
        applied=applied,
        errors=errors,
    )


__all__ = [
    "TextRule",
    "RuleOutcome",
    "ReplacementResult",
    "apply_text_rules",
    "compile_rule_pattern",
    "regex_safety_error",
    "rule_from_model",
    "validate_rule",
]
