"""Content filters and duplicate detection."""
from app.processing.duplicates import content_hash, normalize_text, text_hash
from app.processing.filters import FilterContext, FilterEngine, rule_from_payload
from app.models import FilterRule


def rule(rule_type, value, scope="global", scope_id=None):
    return FilterRule(
        scope=scope,
        scope_id=scope_id,
        rule_type=rule_type,
        value_json=__import__("json").dumps(value, ensure_ascii=False),
        is_active=True,
    )


def ctx(**overrides):
    defaults = dict(
        text="hello world",
        entities=None,
        buttons=None,
        media_kinds=[],
        content_type="text",
        source_id=1,
        destination_id=None,
        route_id=None,
    )
    defaults.update(overrides)
    return FilterContext(**defaults)


def test_keyword_blacklist():
    engine = FilterEngine([rule("keyword_blacklist", {"keywords": ["casino", "bet"]})])
    assert not engine.check(ctx(text="win big at the casino")).allowed
    assert engine.check(ctx(text="normal post")).allowed


def test_keyword_whitelist_requires_keyword():
    engine = FilterEngine([rule("keyword_whitelist", {"keywords": ["news"]})])
    assert not engine.check(ctx(text="random post")).allowed
    assert engine.check(ctx(text="breaking news today")).allowed


def test_text_length_limits():
    engine = FilterEngine(
        [rule("min_text_length", {"length": 10}), rule("max_text_length", {"length": 100})]
    )
    assert not engine.check(ctx(text="short")).allowed
    assert not engine.check(ctx(text="x" * 150)).allowed
    assert engine.check(ctx(text="x" * 50)).allowed


def test_media_filters():
    engine = FilterEngine([rule("require_media", {})])
    assert not engine.check(ctx(media_kinds=[])).allowed
    assert engine.check(ctx(media_kinds=["photo"])).allowed

    engine2 = FilterEngine([rule("text_only", {})])
    assert not engine2.check(ctx(media_kinds=["photo"])).allowed
    assert engine2.check(ctx()).allowed

    engine3 = FilterEngine([rule("media_type", {"kinds": ["photo", "video"]})])
    assert engine3.check(ctx(media_kinds=["photo"])).allowed
    assert not engine3.check(ctx(media_kinds=["document"])).allowed


def test_url_and_username_filters():
    engine = FilterEngine([rule("url_contains", {"urls": ["example.com"]})])
    assert not engine.check(ctx(text="no links here")).allowed
    assert engine.check(ctx(text="see https://example.com/x")).allowed

    engine2 = FilterEngine([rule("username_contains", {"usernames": ["required_channel"]})])
    assert not engine2.check(ctx(text="nothing")).allowed
    assert engine2.check(ctx(text="follow @required_channel")).allowed


def test_scope_matching():
    engine = FilterEngine(
        [
            rule("keyword_blacklist", {"keywords": ["ban"]}, scope="global"),
            rule("keyword_blacklist", {"keywords": ["ban2"]}, scope="source", scope_id=5),
            rule("keyword_blacklist", {"keywords": ["ban3"]}, scope="destination", scope_id=9),
        ]
    )
    assert not engine.check(ctx(text="say ban", source_id=1)).allowed
    assert engine.check(ctx(text="say ban2", source_id=1)).allowed
    assert not engine.check(ctx(text="say ban2", source_id=5)).allowed
    assert not engine.check(ctx(text="say ban3", source_id=1, destination_id=9)).allowed
    assert engine.check(ctx(text="say ban3", source_id=1, destination_id=2)).allowed


def test_reject_reason_stored():
    engine = FilterEngine([rule("keyword_blacklist", {"keywords": ["gambling"]})])
    result = engine.check(ctx(text="try gambling now"))
    assert not result.allowed
    assert "gambling" in result.reason


def test_keyword_redact_removes_word_instead_of_blocking():
    engine = FilterEngine([rule("keyword_redact", {"keywords": ["casino", "bet"]})])
    result = engine.check(ctx(text="Visit our casino today"))
    assert result.allowed
    assert result.modified_text == "Visit our today"

    # No match: text is left untouched (no modified_text marker).
    untouched = engine.check(ctx(text="normal post"))
    assert untouched.allowed
    assert untouched.modified_text is None

    # Case-insensitive and multiple keywords.
    result2 = engine.check(ctx(text="CASINO and bet are gone"))
    assert result2.modified_text == "and are gone"


def test_keyword_redact_empty_text_only_message_is_rejected():
    engine = FilterEngine([rule("keyword_redact", {"keywords": ["casino"]})])
    result = engine.check(ctx(text="casino"))
    assert not result.allowed
    assert "empty" in result.reason

    # A media caption that becomes empty is still publishable.
    with_media = engine.check(ctx(text="casino", media_kinds=["photo"]))
    assert with_media.allowed
    assert with_media.modified_text == ""


# ---- duplicates -----------------------------------------------------------
def test_normalize_text():
    assert normalize_text("  Hello   WORLD ") == "hello world"
    assert normalize_text("See https://t.me/x and https://example.com/a") == "see and"
    assert normalize_text(None) == ""
    assert normalize_text("") == ""


def test_text_hash_stable_and_different():
    assert text_hash("Hello World") == text_hash("  hello   world ")
    assert text_hash("Hello World") != text_hash("Hello World!")
    assert text_hash("") is None


def test_content_hash_differs_by_media():
    text = "caption"
    a = content_hash("photo", text, [{"kind": "photo", "width": 100}])
    b = content_hash("photo", text, [{"kind": "photo", "width": 200}])
    c = content_hash("photo", text, [{"kind": "photo", "width": 100}])
    assert a != b
    assert a == c


def test_rule_from_payload():
    payload = rule_from_payload("source", 3, "keyword_blacklist", {"keywords": ["x"]})
    assert payload["scope"] == "source"
    assert payload["scope_id"] == 3
