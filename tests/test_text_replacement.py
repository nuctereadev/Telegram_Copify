"""Ordered text replacement engine, safety validation, and additive migration."""
from __future__ import annotations

from sqlalchemy import inspect

from app.models import ReplacementRule
from app.processing.text_replacement import (
    TextRule,
    apply_text_rules,
    regex_safety_error,
    validate_rule,
)
from app.processing.text_processor import codepoint_to_utf16, entities_to_codepoint
from app.repositories import ReplacementRuleRepository
from tests.conftest import make_destination, make_route, make_source


def test_persian_and_emoji_phrase_replacement():
    rules = [
        TextRule(source="تخفیف", replacement="پاداش", match_type="phrase"),
        TextRule(source="😀", replacement="🚀", match_type="phrase"),
    ]
    result = apply_text_rules("تخفیف ویژه 😀 امروز", None, rules)
    assert result.text == "پاداش ویژه 🚀 امروز"
    assert not result.errors
    assert [outcome.rule.source for outcome in result.applied] == ["تخفیف", "😀"]


def test_delete_word_and_delete_section():
    rules = [
        TextRule(operation="delete", match_type="phrase", source="اسپم"),
        TextRule(
            operation="delete_section",
            match_type="section",
            section_start="[ad]",
            section_end="[/ad]",
        ),
    ]
    result = apply_text_rules("اسپم سلام [ad]hidden[/ad] دنیا", None, rules)
    assert result.text == " سلام  دنیا"
    assert len(result.applied) == 2
    assert not result.errors


def test_sequential_rules_follow_priority_order():
    rules = [
        TextRule(id=2, source="new", replacement="final", priority=2, match_type="phrase"),
        TextRule(id=1, source="old", replacement="new", priority=1, match_type="phrase"),
    ]
    result = apply_text_rules("old", None, rules)
    assert result.text == "final"
    assert [outcome.rule.id for outcome in result.applied] == [1, 2]


def test_conflicting_rules_are_resolved_by_priority():
    rules = [
        TextRule(id=2, source="old", replacement="second", priority=10, match_type="phrase"),
        TextRule(id=1, source="old", replacement="first", priority=1, match_type="phrase"),
    ]
    result = apply_text_rules("old old", None, rules)
    assert result.text == "first first"
    assert len(result.applied) == 1


def test_valid_regex_supports_capture_groups():
    rule = TextRule(
        match_type="regex",
        source=r"سفارش\s+(\d+)",
        replacement=r"کد \1",
    )
    assert validate_rule(rule) is None
    result = apply_text_rules("سفارش 123", None, [rule])
    assert result.text == "کد 123"
    assert not result.errors


def test_invalid_regex_is_rejected_without_changing_text():
    rule = TextRule(match_type="regex", source="(", replacement="x")
    assert validate_rule(rule) is not None
    result = apply_text_rules("safe (", None, [rule])
    assert result.text == "safe ("
    assert not result.changed
    assert result.errors


def test_redos_patterns_are_rejected():
    unsafe = [
        r"(a+)+$",
        r"(a|aa)+$",
        r"((a+)+)b",
        r"(a{100000})",
        r"(a)\1+",
        r"(?=a)a+",
        "a{2}{3}",
    ]
    for pattern in unsafe:
        assert regex_safety_error(pattern) is not None, pattern
        rule = TextRule(match_type="regex", source=pattern, replacement="x")
        result = apply_text_rules("aaaaaaaaaa", None, [rule])
        assert not result.changed
        assert result.errors


def test_entities_survive_phrase_replacement_with_emoji_and_links():
    text = "https://t.me/Old 😀 @OldChannel Here"
    url_end = len("https://t.me/Old")
    emoji_start = text.index("😀")
    mention_start = text.index("@OldChannel")
    here_start = text.index("Here")

    def utf16_span(start: int, end: int) -> tuple[int, int]:
        offset = codepoint_to_utf16(text, start)
        return offset, codepoint_to_utf16(text, end) - offset

    url_offset, url_length = utf16_span(0, url_end)
    emoji_offset, emoji_length = utf16_span(emoji_start, emoji_start + 1)
    mention_offset, mention_length = utf16_span(mention_start, mention_start + len("@OldChannel"))
    here_offset, here_length = utf16_span(here_start, here_start + 4)
    entities = [
        {"type": "url", "offset": url_offset, "length": url_length},
        {"type": "bold", "offset": emoji_offset, "length": emoji_length},
        {"type": "mention", "offset": mention_offset, "length": mention_length},
        {"type": "text_link", "offset": here_offset, "length": here_length, "url": "https://example.com"},
    ]

    result = apply_text_rules(
        text,
        entities,
        [TextRule(source="Old", replacement="NewBrand", match_type="phrase")],
    )
    assert result.text == "https://t.me/NewBrand 😀 @OldChannel Here"
    assert not result.errors
    cp_entities = entities_to_codepoint(result.text, result.entities)
    anchors = [result.text[e["offset"] : e["offset"] + e["length"]] for e in cp_entities]
    assert "https://t.me/NewBrand" in anchors
    assert "😀" in anchors
    assert "@OldChannel" in anchors
    assert "Here" in anchors
    text_link = next(e for e in result.entities if e.get("type") == "text_link")
    assert text_link["url"] == "https://example.com"


def test_repository_context_selects_scopes_in_priority_order(session):
    source = make_source(session, "scope-source")
    destination = make_destination(session, "@scope-dest")
    route = make_route(session, source, destination)
    session.add_all(
        [
            ReplacementRule(scope="route", scope_id=route.id, source_identifier="R", destination_identifier="r", priority=3),
            ReplacementRule(scope="global", scope_id=None, source_identifier="G", destination_identifier="g", priority=0),
            ReplacementRule(scope="source", scope_id=source.id, source_identifier="S", destination_identifier="s", priority=1),
            ReplacementRule(scope="destination", scope_id=destination.id, source_identifier="D", destination_identifier="d", priority=2),
            ReplacementRule(scope="route", scope_id=999999, source_identifier="X", destination_identifier="x", priority=-1),
            ReplacementRule(scope="global", scope_id=None, source_identifier="OFF", destination_identifier="off", priority=-2, is_active=False),
        ]
    )
    session.commit()
    rows = ReplacementRuleRepository(session).active_for_context(
        source_id=source.id,
        destination_id=destination.id,
        route_id=route.id,
    )
    assert [row.source_identifier for row in rows] == ["G", "S", "D", "R"]


def test_runtime_migration_is_additive_and_idempotent(tmp_path):
    from sqlalchemy import create_engine

    from app.runtime import Application

    legacy_db = tmp_path / "legacy-replacements.db"
    legacy_engine = create_engine(f"sqlite:///{legacy_db.as_posix()}")
    with legacy_engine.begin() as connection:
        connection.exec_driver_sql(
            """
            CREATE TABLE replacement_rules (
                id INTEGER PRIMARY KEY,
                scope VARCHAR(16),
                scope_id INTEGER,
                source_identifier VARCHAR(512),
                destination_identifier VARCHAR(512),
                is_active BOOLEAN,
                created_at DATETIME
            )
            """
        )
        connection.exec_driver_sql(
            "INSERT INTO replacement_rules "
            "(id, scope, scope_id, source_identifier, destination_identifier, is_active) "
            "VALUES (1, 'route', 7, '@Old', '@New', 1)"
        )

    Application._ensure_replacement_rule_columns(legacy_engine)
    columns = {column["name"] for column in inspect(legacy_engine).get_columns("replacement_rules")}
    assert {"name", "operation", "match_type", "priority", "case_sensitive", "section_start", "section_end"} <= columns
    with legacy_engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT source_identifier, destination_identifier, match_type, is_active "
            "FROM replacement_rules WHERE id = 1"
        ).one()
    assert row == ("@Old", "@New", "identifier", 1)

    Application._ensure_replacement_rule_columns(legacy_engine)
    with legacy_engine.connect() as connection:
        count = connection.exec_driver_sql("SELECT COUNT(*) FROM replacement_rules").scalar_one()
    assert count == 1
    legacy_engine.dispose()
