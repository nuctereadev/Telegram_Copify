"""T-006: queue.max_attempts is a real policy for newly created jobs."""
from sqlalchemy import select

from app.models import QueueJob
from app.processing import pipeline as pl
from app.repositories import QueueJobRepository, SettingsRepository
from tests.conftest import make_destination, make_message, make_route, make_source


def _queue_message(session, text="plain update", source_message_id=5000):
    source = make_source(session, username=f"maxattempts{source_message_id}")
    destination = make_destination(session, f"@maxattempts{source_message_id}")
    make_route(session, source, destination)
    session.commit()
    message = make_message(session, source, text=text, source_message_id=source_message_id)
    session.commit()
    return message


def _only_job(session, message_id):
    return session.scalar(select(QueueJob).where(QueueJob.message_id == message_id))


def test_new_job_uses_configured_max_attempts(session):
    SettingsRepository(session).set("queue.max_attempts", 2)
    message = _queue_message(session, source_message_id=5101)

    assert pl.process_collected_message(session, message.id) == "queued"
    job = _only_job(session, message.id)
    assert job is not None
    assert job.max_attempts == 2


def test_two_configured_values_produce_two_thresholds(session):
    repo = SettingsRepository(session)

    repo.set("queue.max_attempts", 2)
    first = _queue_message(session, source_message_id=5201)
    assert pl.process_collected_message(session, first.id) == "queued"

    repo.set("queue.max_attempts", 7)
    second = _queue_message(session, source_message_id=5202)
    assert pl.process_collected_message(session, second.id) == "queued"

    assert _only_job(session, first.id).max_attempts == 2
    assert _only_job(session, second.id).max_attempts == 7


def test_temporary_errors_dead_letter_at_the_job_limit(session):
    SettingsRepository(session).set("queue.max_attempts", 3)
    message = _queue_message(session, source_message_id=5301)
    assert pl.process_collected_message(session, message.id) == "queued"
    job = _only_job(session, message.id)
    repo = QueueJobRepository(session)

    assert repo.fail(job.id, "temporary", error_type="api_retryable") == "pending"
    assert job.attempts == 1
    assert job.status == "pending"
    assert repo.fail(job.id, "temporary", error_type="api_retryable") == "pending"
    assert repo.fail(job.id, "temporary", error_type="api_retryable") == "dead"
    assert job.attempts == 3
    assert job.status == "dead"
    assert job.max_attempts == 3


def test_fatal_error_dead_letters_immediately_without_rewriting_policy(session):
    SettingsRepository(session).set("queue.max_attempts", 6)
    message = _queue_message(session, source_message_id=5401)
    assert pl.process_collected_message(session, message.id) == "queued"
    job = _only_job(session, message.id)

    status = QueueJobRepository(session).fail(job.id, "fatal", error_type="api_fatal", fatal=True)

    assert status == "dead"
    assert job.status == "dead"
    assert job.attempts == 1
    assert job.max_attempts == 6


def test_existing_job_keeps_its_limit_until_explicit_requeue(session):
    repo = SettingsRepository(session)
    repo.set("queue.max_attempts", 2)
    message = _queue_message(session, source_message_id=5501)
    assert pl.process_collected_message(session, message.id) == "queued"
    job = _only_job(session, message.id)
    assert job.max_attempts == 2

    # Changing the setting does not retroactively rewrite stored jobs.
    repo.set("queue.max_attempts", 9)
    QueueJobRepository(session).fail(job.id, "temporary", error_type="api_retryable")
    assert job.max_attempts == 2
    assert job.status == "pending"

    # An explicit operator retry picks up the current policy.
    QueueJobRepository(session).requeue(job.id)
    assert job.attempts == 0
    assert job.status == "pending"
    assert job.max_attempts == 9


def test_invalid_setting_is_clamped_to_the_ui_range(session):
    repo = SettingsRepository(session)
    repo.set("queue.max_attempts", 99)
    message = _queue_message(session, source_message_id=5601)
    assert pl.process_collected_message(session, message.id) == "queued"
    assert _only_job(session, message.id).max_attempts == 20
