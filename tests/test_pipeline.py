"""Processing pipeline: routing, review flow, rejections, dedupe."""
import json

from sqlalchemy import select

from app.models import AdDetection, Message, QueueJob, Review, Route
from app.processing import pipeline as pl
from tests.conftest import make_destination, make_message, make_route, make_source


def _add_keyword(session, keyword, weight, kind="label"):
    """Upsert a keyword: defaults are already seeded, so update instead of duplicating."""
    from app.models import AdKeyword

    row = session.scalar(select(AdKeyword).where(AdKeyword.keyword == keyword))
    if row is None:
        session.add(AdKeyword(keyword=keyword, weight=weight, kind=kind, is_active=True))
    else:
        row.weight = weight
        row.kind = kind
        row.is_active = True
    session.flush()


def test_clean_message_creates_jobs_per_route(session):
    source = make_source(session)
    d1 = make_destination(session, "@dest1")
    d2 = make_destination(session, "@dest2")
    make_route(session, source, d1)
    make_route(session, source, d2)
    session.commit()

    message = make_message(session, source, text="آموزش برنامه‌نویسی پایتون")
    session.commit()

    status = pl.process_collected_message(session, message.id)
    session.commit()
    assert status == "queued"
    jobs = session.scalars(select(QueueJob).where(QueueJob.message_id == message.id)).all()
    assert len(jobs) == 2
    assert all(j.status == "pending" for j in jobs)


def test_ad_rejected_message_gets_no_jobs(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    _add_keyword(session, "اسپانسر", 50, "label")
    session.commit()

    message = make_message(session, source, text="این پست اسپانسر دارد! خرید کنید")
    session.commit()
    status = pl.process_collected_message(session, message.id)
    session.commit()
    assert status == "rejected"
    assert "ad_rejected" in (message.reject_reason or "")
    jobs = session.scalars(select(QueueJob).where(QueueJob.message_id == message.id)).all()
    assert jobs == []
    detection = session.scalar(select(AdDetection).where(AdDetection.message_id == message.id))
    assert detection is not None and detection.decision == "reject"


def test_review_flow_approve_creates_jobs(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    _add_keyword(session, "تبلیغات", 40, "keyword")  # 40 -> review band (35..59)
    session.commit()

    message = make_message(session, source, text="این تبلیغات را ببینید")
    session.commit()
    status = pl.process_collected_message(session, message.id)
    session.commit()
    assert status == "review"
    assert message.status == "review"
    review = session.scalar(select(Review).where(Review.message_id == message.id))
    assert review is not None and review.decision == "pending"

    result = pl.approve_review(session, review.id, "admin")
    session.commit()
    assert result == "queued"
    jobs = session.scalars(select(QueueJob).where(QueueJob.message_id == message.id)).all()
    assert len(jobs) == 1 and jobs[0].status == "pending"
    assert review.decision == "approved"


def test_review_reject_marks_message_rejected(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    _add_keyword(session, "تبلیغات", 40, "keyword")
    session.commit()
    message = make_message(session, source, text="این تبلیغات را ببینید")
    session.commit()
    pl.process_collected_message(session, message.id)
    session.commit()
    review = session.scalar(select(Review).where(Review.message_id == message.id))
    result = pl.reject_review(session, review.id, "admin", note="too promotional")
    session.commit()
    assert result == "rejected"
    assert message.status == "rejected"
    assert message.reject_reason == "rejected_in_review"


def test_edit_review_reanalyzes(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    _add_keyword(session, "اسپانسر", 50, "label")
    session.commit()
    message = make_message(session, source, text="این پست اسپانسر دارد")
    session.commit()
    pl.process_collected_message(session, message.id)
    session.commit()
    review = session.scalar(select(Review).where(Review.message_id == message.id))

    # Editing to clean text re-runs detection and queues the post.
    result = pl.approve_review_with_edit(session, review.id, "admin", "مطلب آموزشی جدید")
    session.commit()
    assert result == "queued"
    assert message.text == "مطلب آموزشی جدید"

    # Editing to still-promotional text rejects it.
    source2 = make_source(session, "s2")
    make_route(session, source2, destination)
    session.commit()
    message2 = make_message(session, source2, text="این پست اسپانسر دارد")
    session.commit()
    pl.process_collected_message(session, message2.id)
    session.commit()
    review2 = session.scalar(select(Review).where(Review.message_id == message2.id))
    result2 = pl.approve_review_with_edit(session, review2.id, "admin", "اسپانسر رسمی ما")
    session.commit()
    assert result2 == "rejected"


def test_route_threshold_override(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination, ad_thresholds_json=json.dumps({"review": 10, "reject": 15}))
    _add_keyword(session, "تبلیغات", 15, "keyword")  # 15 global-accept, route-reject
    session.commit()
    message = make_message(session, source, text="این تبلیغات را ببینید")
    session.commit()
    status = pl.process_collected_message(session, message.id)
    session.commit()
    job = session.scalar(select(QueueJob).where(QueueJob.message_id == message.id))
    assert job is not None and job.status == "rejected"
    assert message.status == "rejected"


def test_filter_rejection_reason_stored(session):
    from app.models import FilterRule

    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    session.add(
        FilterRule(scope="global", rule_type="keyword_blacklist", value_json='{"keywords": ["casino"]}', is_active=True)
    )
    session.commit()
    message = make_message(session, source, text="try casino tonight")
    session.commit()
    status = pl.process_collected_message(session, message.id)
    session.commit()
    assert status == "rejected"
    assert "casino" in message.reject_reason


def test_cross_source_duplicate_rejected(session):
    from app.repositories import SettingsRepository

    SettingsRepository(session).set("dedupe.cross_source", True)
    source_a = make_source(session, "a_channel")
    source_b = make_source(session, "b_channel")
    destination = make_destination(session)
    make_route(session, source_a, destination)
    make_route(session, source_b, destination)
    session.commit()

    first = make_message(session, source_a, text="Same exact content here", status="published")
    session.commit()
    dup = make_message(session, source_b, text="same exact content here")
    session.commit()
    status = pl.process_collected_message(session, dup.id)
    session.commit()
    assert status == "rejected"
    assert dup.reject_reason == "cross_source_duplicate"


def test_smart_duplicate_reported_as_duplicate_not_ad_rejection(session):
    """A same-destination duplicate must be labeled 'duplicate', not ad-rejected."""
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    session.commit()

    text = "این یک کپشن طولانی تستی است که برای بررسی تکراری بودن استفاده میشود"
    first = make_message(session, source, text=text)
    session.commit()
    assert pl.process_collected_message(session, first.id) == "queued"
    session.commit()
    first_job = session.scalar(select(QueueJob).where(QueueJob.message_id == first.id))
    first_job.status = "published"
    session.commit()

    dup = make_message(session, source, text=text, source_message_id=2000)
    session.commit()
    assert pl.process_collected_message(session, dup.id) == "rejected"
    session.commit()
    assert dup.reject_reason == "duplicate: smart_duplicate"
    assert session.scalar(select(QueueJob).where(QueueJob.message_id == dup.id)) is None


def test_smart_duplicate_detection_disabled_queues_duplicate(session):
    """With dedupe.smart_enabled off, an identical post must still be queued."""
    from app.repositories import SettingsRepository

    SettingsRepository(session).set("dedupe.smart_enabled", False)
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    session.commit()

    text = "این یک کپشن طولانی تستی است که برای بررسی تکراری بودن استفاده میشود"
    first = make_message(session, source, text=text)
    session.commit()
    assert pl.process_collected_message(session, first.id) == "queued"
    session.commit()
    first_job = session.scalar(select(QueueJob).where(QueueJob.message_id == first.id))
    first_job.status = "published"
    session.commit()

    dup = make_message(session, source, text=text, source_message_id=2001)
    session.commit()
    assert pl.process_collected_message(session, dup.id) == "queued"
    session.commit()
    assert session.scalar(select(QueueJob).where(QueueJob.message_id == dup.id)) is not None


def test_keyword_redact_removes_word_and_queues(session):
    from app.models import FilterRule

    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    session.add(
        FilterRule(
            scope="global",
            rule_type="keyword_redact",
            value_json='{"keywords": ["casino"]}',
            is_active=True,
        )
    )
    session.commit()
    message = make_message(session, source, text="سلام casino عزیز خوش آمدید")
    session.commit()

    assert pl.process_collected_message(session, message.id) == "queued"
    session.commit()
    assert message.text == "سلام عزیز خوش آمدید"
    job = session.scalar(select(QueueJob).where(QueueJob.message_id == message.id))
    assert job is not None and job.status == "pending"


def test_learn_rule_from_review(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    _add_keyword(session, "تبلیغات", 40, "keyword")
    session.commit()
    message = make_message(session, source, text="این تبلیغات را ببینید")
    session.commit()
    pl.process_collected_message(session, message.id)
    session.commit()
    review = session.scalar(select(Review).where(Review.message_id == message.id))
    result = pl.learn_rule_from_review(session, review.id, "domain", "badshop.ir")
    session.commit()
    assert result == "ok"
    learned = json.loads(review.learned_rule_json)
    assert learned["rule"] == "domain"
    assert learned["value"] == "badshop.ir"
    assert learned["list_type"] == "blacklist"


def test_requeue_and_cancel_job(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    session.commit()
    message = make_message(session, source, text="plain text")
    session.commit()
    pl.process_collected_message(session, message.id)
    session.commit()
    job = session.scalar(select(QueueJob).where(QueueJob.message_id == message.id))

    job.status = "dead"
    job.attempts = 5
    session.commit()
    assert pl.requeue_dead_job(session, job.id) == "ok"
    session.commit()
    assert job.status == "pending" and job.attempts == 0

    assert pl.cancel_job(session, job.id) == "ok"
    session.commit()
    assert job.status == "cancelled"
    assert message.status == "rejected"  # no publishable jobs left


def test_processing_is_idempotent(session):
    source = make_source(session)
    destination = make_destination(session)
    make_route(session, source, destination)
    session.commit()
    message = make_message(session, source, text="idempotent check")
    session.commit()
    assert pl.process_collected_message(session, message.id) == "queued"
    session.commit()
    # Second run must not create duplicate jobs.
    assert pl.process_collected_message(session, message.id) == "queued"
    session.commit()
    jobs = session.scalars(select(QueueJob).where(QueueJob.message_id == message.id)).all()
    assert len(jobs) == 1
