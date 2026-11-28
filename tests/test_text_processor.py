"""Text processing: replacement, entities, footers, RTL."""
from app.processing.text_processor import (
    ReplacementSpec,
    append_footer,
    apply_replacements,
    codepoint_to_utf16,
    entities_to_codepoint,
    entities_to_utf16,
    process_text,
    utf16_to_codepoint,
)


def test_username_replacement():
    result = apply_replacements(
        "Follow us: @OldChannel for updates",
        None,
        [ReplacementSpec("@OldChannel", "@MyChannel")],
    )
    assert result.text == "Follow us: @MyChannel for updates"
    assert result.changed


def test_tme_link_replacement_inside_https():
    result = apply_replacements(
        "Visit https://t.me/OldChannel now",
        None,
        [ReplacementSpec("t.me/OldChannel", "t.me/MyChannel")],
    )
    assert result.text == "Visit https://t.me/MyChannel now"


def test_no_blind_replacement_of_similar_usernames():
    result = apply_replacements(
        "@OldChannel and @OldChannelNews",
        None,
        [ReplacementSpec("@OldChannel", "@MyChannel")],
    )
    assert result.text == "@MyChannel and @OldChannelNews"


def test_entity_offsets_preserved_after_replacement():
    text = "Follow @OldChannel today!"
    entities = [{"type": "bold", "offset": 7, "length": 11}]  # UTF-16 offsets
    result = apply_replacements(text, entities, [ReplacementSpec("@OldChannel", "@NewChannel")])
    assert result.text == "Follow @NewChannel today!"
    assert result.entities == [{"type": "bold", "offset": 7, "length": 11}]


def test_entity_offsets_shift_when_length_changes():
    text = "abc @Old def"
    entities = [{"type": "italic", "offset": 9, "length": 3}]  # "def" starts at cp 9
    result = apply_replacements(text, entities, [ReplacementSpec("@Old", "@BrandNew")])
    assert result.text == "abc @BrandNew def"
    # "def" now starts at 9 + 5 = 14 (code points; @Old is 4 chars, @BrandNew is 9)
    assert result.entities == [{"type": "italic", "offset": 14, "length": 3}]


def test_entity_spanning_replaced_text_extends():
    text = "Join @Old today"
    entities = [{"type": "bold", "offset": 5, "length": 4}]
    result = apply_replacements(text, entities, [ReplacementSpec("@Old", "@VeryLongName")])
    assert result.text == "Join @VeryLongName today"
    assert result.entities[0]["offset"] == 5
    assert result.entities[0]["length"] == 13


def test_utf16_conversion_roundtrip_with_emoji():
    text = "a😀b"
    assert utf16_to_codepoint(text, 3) == 2  # utf16 offset 3 = after emoji
    assert codepoint_to_utf16(text, 2) == 3
    entities = [{"type": "bold", "offset": 0, "length": 4}]
    cp = entities_to_codepoint(text, entities)
    assert cp[0]["length"] == 3
    back = entities_to_utf16(text, cp)
    assert back[0]["length"] == 4


def test_footer_appended_with_url_entity():
    result = append_footer("Hello", None, "---\n📢 https://t.me/MyChannel")
    assert result.text.startswith("Hello\n\n---\n📢 https://t.me/MyChannel")
    assert result.changed
    url_entities = [e for e in (result.entities or []) if e["type"] == "url"]
    assert url_entities


def test_footer_placeholders():
    result = append_footer("x", None, "by {dest_name} ({dest_chat_id})", {"dest_name": "My", "dest_chat_id": "@ch"})
    assert result.text == "x\n\nby My (@ch)"


def test_empty_footer_no_change():
    result = append_footer("x", None, None)
    assert not result.changed


def test_persian_rtl_text_survives():
    text = "برای عضویت به @OldChannel بپیوندید"
    result = apply_replacements(text, None, [ReplacementSpec("@OldChannel", "@MyChannel")])
    assert "MyChannel" in result.text
    assert text.replace("@OldChannel", "@MyChannel") == result.text


def test_process_text_combines_replacement_and_footer():
    result = process_text(
        "Follow @Old",
        None,
        [ReplacementSpec("@Old", "@New")],
        footer_template="---\n@New",
    )
    assert result.text == "Follow @New\n\n---\n@New"
    assert len(result.applied_replacements) == 1
