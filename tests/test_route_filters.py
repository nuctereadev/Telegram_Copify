"""T-005: destination/route scoped filters are evaluated for every route."""
import json

from sqlalchemy import select

from app.models import FilterRule, Message, QueueJob, Review
from app.processing import pipeline as pl
from tests.conftest import make_destination, make_message, make_route, make_source


def _rule(session, scope, scope_id, keywords, is_active=True):
    rule = FilterRule(
        scope=scope,
        scope_id=scope_id,
        rule_type="keyword_blacklist",
        value_json=json.dumps({"keywords": keywords}, ensure_ascii=False),
        is_active=is_active,
    )
    session.add(rule)
    session.flush()
    return rule


def _jobs(session, message_id):
    return {
        job.route_id: job
        for job in session.scalars(select(QueueJob).where(QueueJob.message_id == message_id)).all()
    }


def test_destination_filter_skips_only_that_destination(session):
    source = make_source(session)
    d1 = make_destination(session, "@dest1")
    d2 = make_destination(session, "@dest2")
    r1 = make_route(session, source, d1)
    r2 = make_route(session, source, d2)
    _rule(session, "destination", d2.id, ["casino"])
    session.commit()

    message = make_message(session, source, text="news from casino tonight")
    session.commit()

    assert pl.process_collected_message(session, message.id) == "queued"
    jobs = _jobs(session, message.id)
    assert r1.id in jobs and jobs[r1.id].status == "pending"
    assert r2.id not in jobs
    assert message.status == "queued"


def test_route_filter_skips_only_that_route(session):
    source = make_source(session)
    d1 = make_destination(session, "@dest1")
    d2 = make_destination(session, "@dest2")
    r1 = make_route(session, source, d1)
    r2 = make_route(session, source, d2)
    _rule(session, "route", r1.id, ["casino"])
    session.commit()

    message = make_message(session, source, text="news from casino tonight")
    session.commit()

    assert pl.process_collected_message(session, message.id) == "queued"
    jobs = _jobs(session, message.id)
    assert r1.id not in jobs
    assert r2.id in jobs


def test_inactive_scoped_rule_does_not_block(session):
    source = make_source(session)
    destination = make_destination(session)
    route = make_route(session, source, destination)
    _rule(session, "destination", destination.id, ["casino"], is_active=False)
    session.commit()

    message = make_message(session, source, text="news from casino tonight")
    session.commit()

    assert pl.process_collected_message(session, message.id) == "queued"
    assert route.id in _jobs(session, message.id)


def test_all_routes_filtered_rejects_message_with_filter_reason(session):
    source = make_source(session)
    d1 = make_destination(session, "@dest1")
    d2 = make_destination(session, "@dest2")
    make_route(session, source, d1)
    r2 = make_route(session, source, d2)
    _rule(session, "destination", d1.id, ["casino"])
    _rule(session, "route", r2.id, ["casino"])
    session.commit()

    message = make_message(session, source, text="news from casino tonight")
    session.commit()

    assert pl.process_collected_message(session, message.id) == "rejected"
    assert "filter:" in (message.reject_reason or "")
    assert "casino" in (message.reject_reason or "")
    assert _jobs(session, message.id) == {}


def test_global_and_source_filters_still_reject_the_whole_message(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    _rule(session, "global", None, ["globalban"])
    _rule(session, "source", source.id, ["sourceban"])
    # Scoped rules exist but do not match the text.
    _rule(session, "destination", destination.id, ["other"])
    session.commit()

    for source_message_id, text in ((2001, "a globalban post"), (2002, "a sourceban post")):
        message = make_message(session, source, text=text, source_message_id=source_message_id)
        session.commit()
        assert pl.process_collected_message(session, message.id) == "rejected"
        assert "filter:" in (message.reject_reason or "")
        assert _jobs(session, message.id) == {}


def test_review_approval_honors_destination_filter(session):
    source = make_source(session)
    d1 = make_destination(session, "@dest1")
    d2 = make_destination(session, "@dest2")
    r1 = make_route(session, source, d1)
    r2 = make_route(session, source, d2)
    _rule(session, "destination", d2.id, ["casino"])
    session.commit()

    message = make_message(session, source, text="casino news", status="review")
    review = Review(message_id=message.id, decision="pending")
    session.add(review)
    session.commit()

    assert pl.approve_review(session, review.id, "admin") == "queued"
    jobs = _jobs(session, message.id)
    assert r1.id in jobs and r2.id not in jobs
    assert review.decision == "approved"
