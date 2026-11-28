"""T-007: review edits preserve/recompute validated UTF-16 entities."""
import json

from app.models import Review
from app.processing import pipeline as pl
from app.processing.ad_detector import Detection
from app.processing.text_processor import codepoint_to_utf16, utf16_to_codepoint
from app.queue.worker import build_processed_text
from app.repositories import SettingsRepository
from tests.conftest import make_destination, make_message, make_route, make_source


class FakeEngine:
    """Keeps ad detection deterministic and records what the pipeline passed."""

    def __init__(self, decision="accept", score=0):
        self.decision = decision
        self.score = score
        self.calls = []

    def analyze(self, **kwargs):
        self.calls.append(kwargs)
        return Detection(score=self.score, decision=self.decision, reasons=[])


def _entity(text, anchor, entity_type, **attributes):
    start = text.index(anchor)
    offset = codepoint_to_utf16(text, start)
    length = codepoint_to_utf16(text, start + len(anchor)) - offset
    return {"type": entity_type, "offset": offset, "length": length, **attributes}


def _span(text, entity):
    start = utf16_to_codepoint(text, int(entity["offset"]))
    end = utf16_to_codepoint(text, int(entity["offset"]) + int(entity["length"]))
    return text[start:end]


def _setup_review(session, old_text, entities, monkeypatch):
    engine = FakeEngine()
    monkeypatch.setattr(pl, "build_engine", lambda _session: engine)
    source = make_source(session, username="entitysource")
    destination = make_destination(session, "@entitydest")
    route = make_route(session, source, destination)
    session.commit()
    message = make_message(
        session,
        source,
        text=old_text,
        entities_json=json.dumps(entities, ensure_ascii=False),
        source_message_id=7001,
        status="review",
    )
    review = Review(message_id=message.id, decision="pending")
    session.add(review)
    session.commit()
    return engine, message, review, route, destination


def _entities(message):
    return json.loads(message.entities_json or "[]")


def test_remap_preserves_url_mention_and_text_link_with_valid_utf16_offsets(session, monkeypatch):
    old_text = "سلام 😀 کانال @oldchan و https://example.com/پیشنهاد لینک"
    entities = [
        _entity(old_text, "@oldchan", "mention"),
        _entity(old_text, "https://example.com/پیشنهاد", "url"),
        _entity(old_text, "لینک", "text_link", url="https://t.me/deal"),
    ]
    _engine, message, review, _route, _destination = _setup_review(
        session, old_text, entities, monkeypatch
    )
    new_text = "ویرایش شد: سلام 😀 کانال @oldchan و https://example.com/پیشنهاد لینک تازه"

    assert pl.approve_review_with_edit(session, review.id, "admin", new_text) == "queued"

    result = _entities(message)
    by_type = {}
    for entity in result:
        by_type.setdefault(entity["type"], []).append(entity)

    assert _span(new_text, by_type["mention"][0]) == "@oldchan"
    assert _span(new_text, by_type["url"][0]) == "https://example.com/پیشنهاد"
    assert by_type["text_link"][0]["url"] == "https://t.me/deal"
    assert _span(new_text, by_type["text_link"][0]) == "لینک"
    # Emoji is a surrogate pair in UTF-16; code-point offsets would be wrong.
    assert by_type["mention"][0]["offset"] > new_text.index("@oldchan")


def test_detection_receives_remapped_entities_and_media_count(session, monkeypatch):
    old_text = "متن @oldchan https://old.example"
    entities = [
        _entity(old_text, "@oldchan", "mention"),
        _entity(old_text, "https://old.example", "url"),
    ]
    engine, message, review, _route, _destination = _setup_review(
        session, old_text, entities, monkeypatch
    )
    new_text = "متن تازه @oldchan https://old.example"

    pl.approve_review_with_edit(session, review.id, "admin", new_text)

    assert len(engine.calls) == 1
    assert engine.calls[0]["text"] == new_text
    assert engine.calls[0]["entities"] == _entities(message)
    assert engine.calls[0]["media_count"] == len(message.media_items)


def test_edited_url_is_recomputed_when_original_anchor_disappears(session, monkeypatch):
    old_text = "پیام @oldchan https://old.example"
    entities = [
        _entity(old_text, "@oldchan", "mention"),
        _entity(old_text, "https://old.example", "url"),
    ]
    _engine, message, review, _route, _destination = _setup_review(
        session, old_text, entities, monkeypatch
    )
    new_text = "پیام @oldchan https://new.example/پیشنهاد"

    assert pl.approve_review_with_edit(session, review.id, "admin", new_text) == "queued"

    result = _entities(message)
    urls = [entity for entity in result if entity["type"] == "url"]
    assert len(urls) == 1
    assert _span(new_text, urls[0]) == "https://new.example/پیشنهاد"
    assert not any(_span(new_text, entity) == "https://old.example" for entity in result)


def test_publish_payload_keeps_entities_after_edit(session, monkeypatch):
    old_text = "😀 @oldchan https://example.com لینک"
    entities = [
        _entity(old_text, "@oldchan", "mention"),
        _entity(old_text, "https://example.com", "url"),
        _entity(old_text, "لینک", "text_link", url="https://t.me/deal"),
    ]
    engine, message, review, route, destination = _setup_review(
        session, old_text, entities, monkeypatch
    )
    # Keep the publish payload focused on the edited message's own entities.
    SettingsRepository(session).set("footer.global_template", None)
    new_text = "😀 ویرایش @oldchan https://example.com لینک"

    assert pl.approve_review_with_edit(session, review.id, "admin", new_text) == "queued"
    processed = build_processed_text(session, message, route, destination)

    assert processed.text == new_text
    assert processed.entities == _entities(message)
    payload_spans = [_span(new_text, entity) for entity in processed.entities]
    assert "@oldchan" in payload_spans
    assert "https://example.com" in payload_spans
    assert "لینک" in payload_spans
