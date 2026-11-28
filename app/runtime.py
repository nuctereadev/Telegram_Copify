"""Application runtime: wires database, Telegram clients, and workers together."""
from __future__ import annotations

import threading
import time
from typing import Any

from app.config import config
from app.db import SessionLocal, session_scope
from app.events import emit
from app.logging_config import get_logger
from app.models import Admin
from app.queue.rate_limiter import RateLimiter
from app.queue.worker import PublisherWorker, QueueSweeper
from app.repositories import SettingsRepository, cleanup_orphan_jobs
from app.security_utils import redact_url
from app.telegram.bot_api import BotApi
from app.telegram.client import TelethonManager
from app.telegram.collector import CollectorWorker
from werkzeug.security import generate_password_hash

logger = get_logger(__name__)


class Application:
    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.telethon: TelethonManager = TelethonManager()
        self.bot_api: BotApi | None = (
            BotApi(config.bot_token, proxy=config.bot_api_proxy) if config.bot_token else None
        )
        self.rate_limiter: RateLimiter = RateLimiter(
            global_settings=self._global_rate_settings,
            destination_limits=self._destination_limits,
            stop_event=self.stop_event,
        )
        self.threads: list[threading.Thread] = []
        self._workers_started = False
        self._stopped = False
        self._stop_lock = threading.Lock()

    # ---- settings providers for the rate limiter --------------------------
    def _global_rate_settings(self) -> dict:
        try:
            with SessionLocal() as session:
                return SettingsRepository(session).get("queue.global_rate_limit", {})
        except Exception:
            return {}

    def _destination_limits(self, destination_id: int) -> tuple[int, int] | None:
        from app.models import Destination

        try:
            with SessionLocal() as session:
                destination = session.get(Destination, destination_id)
                if destination is None or not destination.rate_limit_max:
                    return None
                return (
                    destination.rate_limit_max,
                    destination.rate_limit_window_seconds or 3600,
                )
        except Exception:
            return None

    # ---- lifecycle ----------------------------------------------------------
    @staticmethod
    def _ensure_publish_attempt_columns(engine: Any) -> None:
        """Legacy additive helper kept for old tests and manual recovery.

        Runtime startup uses Alembic as the single schema authority. This
        helper is not called by ``init_database()``; it remains available so
        historical regression tests can still build pre-revision databases.
        """
        from sqlalchemy import inspect

        existing = {column["name"] for column in inspect(engine).get_columns("queue_jobs")}
        additions = {
            "publish_attempt_id": "ALTER TABLE queue_jobs ADD COLUMN publish_attempt_id VARCHAR(64)",
            "publish_state": "ALTER TABLE queue_jobs ADD COLUMN publish_state VARCHAR(32)",
            "attempt_started_at": "ALTER TABLE queue_jobs ADD COLUMN attempt_started_at DATETIME",
            "candidate_message_ids_json": "ALTER TABLE queue_jobs ADD COLUMN candidate_message_ids_json TEXT",
            "uncertain_reason": "ALTER TABLE queue_jobs ADD COLUMN uncertain_reason TEXT",
        }
        missing = [(name, ddl) for name, ddl in additions.items() if name not in existing]
        if not missing:
            return
        with engine.begin() as connection:
            for name, ddl in missing:
                connection.exec_driver_sql(ddl)
                logger.info("added queue_jobs column %s", name)

    @staticmethod
    def _ensure_replacement_rule_columns(engine: Any) -> None:
        """Legacy additive helper retained for old tests and manual recovery.

        Alembic revision ``b7e1c9a4f2d3`` now owns these columns. Legacy rows
        keep their source/replacement text and are interpreted as
        ``identifier`` rules by the processing engine.
        """
        from sqlalchemy import inspect

        existing = {column["name"] for column in inspect(engine).get_columns("replacement_rules")}
        additions = {
            "name": "ALTER TABLE replacement_rules ADD COLUMN name VARCHAR(255) NOT NULL DEFAULT ''",
            "operation": "ALTER TABLE replacement_rules ADD COLUMN operation VARCHAR(32) NOT NULL DEFAULT 'replace'",
            "match_type": "ALTER TABLE replacement_rules ADD COLUMN match_type VARCHAR(16) NOT NULL DEFAULT 'identifier'",
            "priority": "ALTER TABLE replacement_rules ADD COLUMN priority INTEGER NOT NULL DEFAULT 0",
            "case_sensitive": "ALTER TABLE replacement_rules ADD COLUMN case_sensitive BOOLEAN NOT NULL DEFAULT 0",
            "section_start": "ALTER TABLE replacement_rules ADD COLUMN section_start TEXT",
            "section_end": "ALTER TABLE replacement_rules ADD COLUMN section_end TEXT",
        }
        missing = [(name, ddl) for name, ddl in additions.items() if name not in existing]
        if not missing:
            return
        with engine.begin() as connection:
            for name, ddl in missing:
                connection.exec_driver_sql(ddl)
                logger.info("added replacement_rules column %s", name)
            connection.exec_driver_sql(
                "UPDATE replacement_rules SET match_type='identifier' "
                "WHERE match_type IS NULL OR match_type=''"
            )

    @staticmethod
    def _ensure_queue_job_uniqueness(engine: Any) -> None:
        """Add the (message_id, route_id) uniqueness guard without deleting data.

        Existing databases with historical duplicates are left untouched and a
        warning is logged; a fresh schema gets the constraint from the model.
        """
        from sqlalchemy import inspect

        inspector = inspect(engine)
        if "queue_jobs" not in inspector.get_table_names():
            return
        columns = {item["name"] for item in inspector.get_columns("queue_jobs")}
        if not {"message_id", "route_id"} <= columns:
            return
        names = {item["name"] for item in inspector.get_indexes("queue_jobs")}
        names.update(item["name"] for item in inspector.get_unique_constraints("queue_jobs") if item.get("name"))
        if "uq_queue_jobs_message_route" in names:
            return
        with engine.connect() as connection:
            duplicates = connection.exec_driver_sql(
                "SELECT COUNT(*) FROM (SELECT message_id, route_id FROM queue_jobs "
                "GROUP BY message_id, route_id HAVING COUNT(*) > 1)"
            ).scalar_one()
        if duplicates:
            logger.warning(
                "queue_jobs contains %s duplicate (message_id, route_id) groups; "
                "unique guard skipped to preserve historical data",
                duplicates,
            )
            return
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX uq_queue_jobs_message_route "
                "ON queue_jobs (message_id, route_id)"
            )
            logger.info("added queue_jobs unique index uq_queue_jobs_message_route")

    def init_database(self) -> None:
        from app.file_permissions import restrict_sensitive_path
        from app.schema import prepare_and_upgrade, schema_drift
        from app.schema_backup import BackupError, sqlite_database_path

        # A fresh DB is created from Alembic automatically. Changing an
        # existing DB requires an explicit operator flag AND a verified
        # backup taken by prepare_and_upgrade() before the first DDL statement.
        outcome = prepare_and_upgrade()
        logger.info("schema is at Alembic head (%s)", outcome)
        drift = schema_drift()
        if drift:
            logger.warning("schema drift detected after Alembic upgrade: %s", "; ".join(drift[:10]))

        # T-016: a fresh install gets the same Windows ACL restriction as an
        # existing installation. Sidecars and backup copies are included when
        # present; non-SQLite deployments simply skip this step.
        if config.database_url.startswith("sqlite"):
            try:
                db_path = sqlite_database_path()
            except BackupError:
                db_path = None
            if db_path is not None:
                for candidate in (
                    db_path,
                    db_path.with_name(db_path.name + "-wal"),
                    db_path.with_name(db_path.name + "-shm"),
                ):
                    restrict_sensitive_path(candidate)
                restrict_sensitive_path(config.data_dir / "backups")

        with session_scope() as session:
            SettingsRepository(session).seed_defaults()
            cleanup_orphan_jobs(session)
            if config.admin_username and config.admin_password:
                self._bootstrap_admin(session)

        from app.queue.worker import recover_incomplete_publishes

        recover_incomplete_publishes(skip_active=False)
        logger.info("database ready at %s", redact_url(config.database_url))

    def _bootstrap_admin(self, session: Any) -> None:
        from sqlalchemy import select

        existing = session.scalar(select(Admin).where(Admin.username == config.admin_username))
        if existing is None:
            session.add(
                Admin(
                    username=config.admin_username,
                    password_hash=generate_password_hash(config.admin_password),
                )
            )
            logger.info("bootstrap admin '%s' created from environment", config.admin_username)

    def start_workers(self) -> None:
        """Start background workers. Safe to call even without Telegram credentials;
        unconfigured components log a warning and stay idle."""
        if self._workers_started:
            logger.warning("workers already started; ignoring duplicate start_workers() call")
            return
        self._workers_started = True
        try:
            self.telethon.start()
        except Exception as exc:
            # MTProto unreachable must not take the whole app down; the panel
            # stays usable and the Telegram page reports the real state.
            logger.error(
                "Telethon startup failed; source monitoring stays idle until "
                "reconnection (error: %s)",
                exc,
            )

        collector = CollectorWorker(
            self.telethon,
            interval=config.collector_interval,
            album_grace_seconds=config.album_grace_seconds,
            stop_event=self.stop_event,
        )
        collector.start()
        self.threads.append(collector)

        if self.bot_api is not None:
            for index in range(config.publisher_workers):
                worker = PublisherWorker(
                    self.bot_api,
                    self.telethon,
                    self.rate_limiter,
                    stop_event=self.stop_event,
                    worker_id=f"w{index + 1}",
                )
                worker.start()
                self.threads.append(worker)
            sweeper = QueueSweeper(stop_event=self.stop_event)
            sweeper.start()
            self.threads.append(sweeper)
            emit("worker_status", {"publishers": config.publisher_workers, "collector": True})
        else:
            logger.warning("BOT_TOKEN not set; publishing workers disabled")

    def stop(self) -> None:
        """Stop all workers once. Safe to call from a signal handler and finally."""
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True

        logger.info("shutting down workers")
        self.stop_event.set()

        # Do not wait a full collector interval just to notice shutdown.
        for thread in self.threads:
            wake = getattr(thread, "wake", None)
            if callable(wake):
                try:
                    wake()
                except Exception:
                    logger.debug("failed to wake %s during shutdown", thread.name, exc_info=True)

        try:
            self.telethon.stop()
        except Exception:
            logger.exception("Telethon shutdown failed")

        deadline = time.monotonic() + 15
        for thread in self.threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
            if thread.is_alive():
                # Threads are daemon threads, so process exit cannot leave a
                # live orphan; still make an overdue worker visible in logs.
                logger.error("worker %s did not stop before the shutdown deadline", thread.name)

        if self.bot_api is not None:
            try:
                self.bot_api.close()
            except Exception:
                logger.exception("Bot API client shutdown failed")
        logger.info("shutdown complete")

    @property
    def publishing_enabled(self) -> bool:
        if self.bot_api is None:
            return False
        try:
            with SessionLocal() as session:
                return bool(SettingsRepository(session).get("queue.publishing_enabled", True))
        except Exception:
            return False


app = Application()
