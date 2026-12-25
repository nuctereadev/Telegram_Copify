"""Text processing: replacement, entities, footers, RTL."""
from app.processing.text_processor import (
    ReplacementSpec,
    append_footer,
    apply_replacements,
    codepoint_to_utf16,
    entities_to_codepoint,
    entities_to_utf16,
    normalize_markdown,
    process_text,
    strip_links,
    utf16_to_codepoint,
)


def test_normalize_markdown_strips_bold_markers_and_adds_entities():
    text, entities, changed = normalize_markdown(
        "**Source:**\n**Source:**\nGhuuugg\nHuhjjj",
        [{"type": "bold", "offset": 0, "length": 7}, {"type": "bold", "offset": 8, "length": 7}],
    )
    assert text == "Source:\nSource:\nGhuuugg\nHuhjjj"
    assert entities == [
        {"type": "bold", "offset": 0, "length": 7},
        {"type": "bold", "offset": 8, "length": 7},
    ]
    assert changed


def test_normalize_markdown_handles_italic_and_code():
    text, entities, changed = normalize_markdown(
        "say **hello** and __bye__ and `code` here", None
    )
    assert text == "say hello and bye and code here"
    assert entities == [
        {"type": "bold", "offset": 4, "length": 5},
        {"type": "italic", "offset": 14, "length": 3},
        {"type": "code", "offset": 22, "length": 4},
    ]
    assert changed


def test_normalize_markdown_leaves_literal_asterisks_and_underscores():
    for literal in ("2**2=4", "@my__channel__", "a_b_c", "** spaced **", "**\n**"):
        text, entities, changed = normalize_markdown(literal, None)
        assert (text, entities, changed) == (literal, None, False)


def test_normalize_markdown_preserves_non_overlapping_entities():
    text, entities, _ = normalize_markdown(
        "go to https://t.me/foo and **bold**",
        [{"type": "url", "offset": 6, "length": 15}],
    )
    assert text == "go to https://t.me/foo and bold"
    assert {"type": "url", "offset": 6, "length": 16} in entities
    assert {"type": "bold", "offset": 27, "length": 4} in entities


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


def test_strip_links_removes_urls_and_keeps_rest():
    result = strip_links("Check this: https://example.com/x?y=1 and t.me/channel now", None)
    assert result.text == "Check this: and now"
    assert result.changed
    assert not result.entities


def test_strip_links_keeps_trailing_punctuation():
    result = strip_links("visit https://example.com. ادامه", None)
    assert result.text == "visit. ادامه"


def test_strip_links_removes_text_link_anchor():
    result = strip_links(
        "Click here for more",
        [{"type": "text_link", "offset": 0, "length": 10, "url": "https://example.com"}],
    )
    assert result.text == "for more"
    assert result.changed
    assert not result.entities


def test_strip_links_remaps_surrounding_entities():
    text = "see https://t.me/foo now"
    entities = [
        {"type": "bold", "offset": 0, "length": 3},   # "see"
        {"type": "url", "offset": 4, "length": 16},   # "https://t.me/foo"
        {"type": "italic", "offset": 21, "length": 3},  # "now"
    ]
    result = strip_links(text, entities)
    assert result.text == "see now"
    assert result.entities == [
        {"type": "bold", "offset": 0, "length": 3},
        {"type": "italic", "offset": 4, "length": 3},
    ]


def test_strip_links_trims_entity_spanning_a_link():
    text = "go to https://example.com quickly"
    entities = [{"type": "bold", "offset": 6, "length": 27}]  # spans the URL + " quickly"
    result = strip_links(text, entities)
    assert result.text == "go to quickly"
    assert result.entities == [{"type": "bold", "offset": 6, "length": 7}]  # "quickly"


def test_strip_links_removes_mentions():
    result = strip_links("برو به @tegfdd4 سر بزن", None)
    assert result.text == "برو به سر بزن"
    assert result.changed


def test_strip_links_removes_mention_entities():
    result = strip_links(
        "see @someone here",
        [{"type": "mention", "offset": 4, "length": 8}, {"type": "bold", "offset": 13, "length": 4}],
    )
    assert result.text == "see here"
    assert result.entities == [{"type": "bold", "offset": 4, "length": 4}]


def test_strip_links_unchanged_without_links():
    text = "plain text without anything"
    entities = [{"type": "bold", "offset": 0, "length": 5}]
    result = strip_links(text, entities)
    assert not result.changed
    assert result.text == text
    assert result.entities == entities


def test_strip_links_persian_text():
    result = strip_links("لینک را ببینید https://t.me/testtest152dew ممنون", None)
    assert result.text == "لینک را ببینید ممنون"
    assert result.changed


def test_strip_links_only_link_becomes_empty():
    result = strip_links("https://example.com/a", None)
    assert result.text == ""
    assert result.changed
