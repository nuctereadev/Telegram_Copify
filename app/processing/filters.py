"""Content filtering engine: configurable rules applied before publishing."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from app.processing.text_processor import extract_links, extract_usernames


@dataclass
class FilterContext:
    text: str | None
    entities: list[dict] | None
    buttons: list[dict] | None
    media_kinds: list[str]
    content_type: str
    source_id: int
    destination_id: int | None = None
    route_id: int | None = None


@dataclass
class FilterResult:
    allowed: bool = True
    reason: str = ""
    # Set when a rule rewrote the message text (e.g. keyword removal).
    modified_text: str | None = None


class FilterEngine:
    """Evaluates FilterRule rows (global/source/destination/route scoped)."""

    def __init__(self, rules) -> None:
        self.rules = rules  # SQLAlchemy FilterRule instances

    def _value(self, rule) -> object:
        return json.loads(rule.value_json or "{}")

    def check(self, ctx: FilterContext) -> FilterResult:
        scoped = [r for r in self.rules if self._applies(r, ctx)]
        text = ctx.text
        for rule in scoped:
            result = self._evaluate(rule, ctx, text)
            if not result.allowed:
                return result
            if result.modified_text is not None:
                text = result.modified_text
        if text != ctx.text:
            return FilterResult(allowed=True, modified_text=text)
        return FilterResult(allowed=True)

    def _applies(self, rule, ctx: FilterContext) -> bool:
        if rule.scope == "global":
            return True
        if rule.scope == "source":
            return rule.scope_id == ctx.source_id
        if rule.scope == "destination":
            return rule.scope_id == ctx.destination_id
        if rule.scope == "route":
            return rule.scope_id == ctx.route_id
        return False

    def _evaluate(self, rule, ctx: FilterContext, text: str | None) -> FilterResult:
        rule_type = rule.rule_type
        value = self._value(rule)
        text = text or ""
        lowered = text.lower()

        if rule_type == "keyword_blacklist":
            keywords = value.get("keywords", []) if isinstance(value, dict) else [value]
            for word in keywords:
                if re.search(r"(?<![\w])" + re.escape(str(word).lower()) + r"(?![\w])", lowered):
                    return FilterResult(False, f"keyword blacklist: {word}")
        elif rule_type == "keyword_redact":
            # Remove forbidden words from the text and let the message through.
            keywords = value.get("keywords", []) if isinstance(value, dict) else [value]
            new_text = text
            changed = False
            for word in keywords:
                pattern = r"(?<![\w])" + re.escape(str(word)) + r"(?![\w])"
                new_text, count = re.subn(pattern, "", new_text, flags=re.IGNORECASE)
                changed = changed or count > 0
            if changed:
                new_text = re.sub(r"[ \t\u200c]+", " ", new_text).strip()
                if not new_text and not ctx.media_kinds:
                    return FilterResult(False, "message became empty after keyword removal")
                if new_text != text:
                    return FilterResult(allowed=True, modified_text=new_text)
        elif rule_type == "keyword_whitelist":
            keywords = value.get("keywords", []) if isinstance(value, dict) else [value]
            if keywords and not any(
                re.search(r"(?<![\w])" + re.escape(str(word).lower()) + r"(?![\w])", lowered)
                for word in keywords
            ):
                return FilterResult(False, "missing required whitelist keyword")
        elif rule_type == "min_text_length":
            if len(text.strip()) < int(value.get("length", 0)):
                return FilterResult(False, f"text shorter than {value.get('length', 0)} chars")
        elif rule_type == "max_text_length":
            if len(text.strip()) > int(value.get("length", 10000)):
                return FilterResult(False, f"text longer than {value.get('length', 10000)} chars")
        elif rule_type == "require_media":
            if not ctx.media_kinds:
                return FilterResult(False, "media required")
        elif rule_type == "text_only":
            if ctx.media_kinds:
                return FilterResult(False, "text-only posts required")
        elif rule_type == "media_type":
            allowed_kinds = value.get("kinds", []) if isinstance(value, dict) else [value]
            if not any(kind in allowed_kinds for kind in ctx.media_kinds):
                return FilterResult(False, f"media type not in {allowed_kinds}")
        elif rule_type == "url_contains":
            fragments = value.get("urls", []) if isinstance(value, dict) else [value]
            links = extract_links(text, ctx.entities)
            if fragments and not any(frag in link for frag in fragments for link in links):
                return FilterResult(False, "required URL not found")
        elif rule_type == "username_contains":
            usernames = value.get("usernames", []) if isinstance(value, dict) else [value]
            found = extract_usernames(text, ctx.entities)
            if usernames and not any(u.lower().lstrip("@") in found for u in usernames):
                return FilterResult(False, "required username not found")
        elif rule_type == "reject_empty_text":
            if not text.strip() and not ctx.media_kinds:
                return FilterResult(False, "empty message")
        return FilterResult(allowed=True)


def rule_from_payload(scope: str, scope_id: int | None, rule_type: str, value: object, is_active: bool = True):
    return {
        "scope": scope,
        "scope_id": scope_id,
        "rule_type": rule_type,
        "value_json": json.dumps(value, ensure_ascii=False),
        "is_active": is_active,
    }
