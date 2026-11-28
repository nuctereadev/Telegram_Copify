"""T-008: one pending review per message and one job per eligible route."""
import json

from sqlalchemy import select

from app.models import QueueJob, Review
from app.processing import pipeline as pl
from app.processing.ad_detector import Detection
from app.processing.pipeline import _create_jobs
from tests.conftest import make_destination, make_message, make_route, make_source


class FakeEngine:
    def __init__(self, decision="accept", score=0):
        self.decision = decision
        self.score = score

    def analyze(self, **_kwargs):
        return Detection(score=self.score, decision=self.decision, reasons=[])


def _routes(session, count=2, thresholds=None):
    source = make_source(session, username="dupesource")
    routes = []
    for index in range(count):
        destination = make_destination(session, f"@dupedest{index}")
        routes.append(make_route(session, source, destination, ad_thresholds_json=thresholds))
    session.commit()
    return source, routes


def _jobs(session, message_id):
    return session.scalars(select(QueueJob).where(QueueJob.message_id == message_id)).all()


def _pending_reviews(session, message_id):
    return session.scalars(
        select(Review).where(Review.message_id == message_id, Review.decision == "pending")
    ).all()


def test_route_level_review_creates_only_one_pending_review(session, monkeypatch):
    monkeypatch.setattr(pl, "build_engine", lambda _session: FakeEngine(score=0))
    source, route_rows = _routes(session, 2, json.dumps({"review": 0, "reject": 100}))
    assert len(route_rows) == 2
    message = make_message(session, source, text="plain update", source_message_id=8001)
    session.commit()

    assert pl.process_collected_message(session, message.id) == "review"
    assert len(_jobs(session, message.id)) == 2
    assert len(_pending_reviews(session, message.id)) == 1


def test_reapproving_a_decided_review_creates_no_extra_jobs(session):
    source, routes = _routes(session, 1)
    message = make_message(session, source, text="plain update", source_message_id=8002, status="review")
    review = Review(message_id=message.id, decision="pending")
    session.add(review)
    session.commit()

    assert pl.approve_review(session, review.id, "admin") == "queued"
    assert pl.approve_review(session, review.id, "admin") == "not_found"

    jobs = _jobs(session, message.id)
    assert len(jobs) == 1
    assert jobs[0].route_id == routes[0].id
    assert jobs[0].status == "pending"
    assert review.decision == "approved"
    assert _pending_reviews(session, message.id) == []


def test_edited_approval_with_strict_routes_creates_no_duplicate_review_or_jobs(session, monkeypatch):
    monkeypatch.setattr(pl, "build_engine", lambda _session: FakeEngine(score=0))
    source, routes = _routes(session, 2, json.dumps({"review": 0, "reject": 100}))
    message = make_message(session, source, text="old text", source_message_id=8003, status="review")
    review = Review(message_id=message.id, decision="pending")
    session.add(review)
    session.commit()

    assert pl.approve_review_with_edit(session, review.id, "admin", "new text") == "queued"

    jobs = _jobs(session, message.id)
    assert len(jobs) == 2
    assert {job.route_id for job in jobs} == {route.id for route in routes}
    assert {job.status for job in jobs} == {"pending"}
    assert review.decision == "edited"
    assert _pending_reviews(session, message.id) == []

    # Decide/stale POSTs cannot fan out again.
    assert pl.approve_review(session, review.id, "admin") == "not_found"
    assert pl.approve_review_with_edit(session, review.id, "admin", "third text") == "not_found"
    assert len(_jobs(session, message.id)) == 2


def test_repeated_job_reconciliation_keeps_one_job_per_route(session):
    source, routes = _routes(session, 2)
    message = make_message(session, source, text="plain update", source_message_id=8004)
    session.commit()

    _create_jobs(session, message, lambda _thresholds: "accept")
    session.flush()
    _create_jobs(session, message, lambda _thresholds: "accept")
    session.flush()

    jobs = _jobs(session, message.id)
    assert len(jobs) == 2
    assert {job.route_id for job in jobs} == {route.id for route in routes}


def test_approval_reuses_an_existing_rejected_job(session, monkeypatch):
    monkeypatch.setattr(pl, "build_engine", lambda _session: FakeEngine(score=0))
    source, routes = _routes(session, 1, json.dumps({"review": 1, "reject": 0}))
    message = make_message(session, source, text="plain update", source_message_id=8005)
    session.commit()

    assert pl.process_collected_message(session, message.id) == "rejected"
    rejected_job = _jobs(session, message.id)[0]
    assert rejected_job.status == "rejected"

    review = Review(message_id=message.id, decision="pending")
    session.add(review)
    session.commit()
    assert pl.approve_review(session, review.id, "admin") == "queued"

    jobs = _jobs(session, message.id)
    assert len(jobs) == 1
    assert jobs[0].id == rejected_job.id
    assert jobs[0].status == "pending"
