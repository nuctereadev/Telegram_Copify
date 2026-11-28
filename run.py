#!/usr/bin/env python
"""Application entry point.

Usage:
    python run.py                # start everything (web panel + workers)
    python run.py --init-db      # create database and seed defaults, then start
    python run.py --no-workers   # web panel only
"""
from __future__ import annotations

import argparse
import os
import signal
import sys

from app.config import config
from app.logging_config import get_logger, setup_logging
from app.security_utils import redact_url
from app.single_instance import (
    InstanceAlreadyRunningError,
    PortUnavailableError,
    acquire_instance_lock,
    assert_port_available,
    default_instance_lock_path,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Copify")
    parser.add_argument("--init-db", action="store_true", help="initialize the database before starting")
    parser.add_argument("--no-workers", action="store_true", help="start the web panel only")
    parser.add_argument("--host", default=None, help=f"web bind host (default: {config.web_host})")
    parser.add_argument("--port", type=int, default=None, help=f"web bind port (default: {config.web_port})")
    args = parser.parse_args()

    host = args.host or config.web_host
    port = args.port or config.web_port
    lock_path = default_instance_lock_path()

    # Acquire before logging, DB initialization, Telegram clients or workers.
    # A duplicate start must fail with a clear message and change nothing.
    try:
        instance_lock = acquire_instance_lock(
            lock_path,
            metadata={"web_host": host, "web_port": port},
        )
    except InstanceAlreadyRunningError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    runtime = None
    try:
        try:
            assert_port_available(host, port)
        except PortUnavailableError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 3

        setup_logging(config.log_level, str(config.log_file) if config.log_file else None)
        logger = get_logger("run")
        logger.info(
            "single-instance lock acquired (PID %s, lock=%s)",
            os.getpid(),
            lock_path,
        )

        from app.runtime import app as runtime

        def _shutdown(_signum, _frame):
            runtime.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        if args.init_db:
            runtime.init_database()
        else:
            runtime.init_database()  # Alembic upgrade head + seed defaults are idempotent

        if not args.no_workers:
            runtime.start_workers()

        from app.web import create_app
        from waitress import serve

        flask_app = create_app()
        print(f"* Admin panel: http://{host}:{port}")
        print(f"* Database:    {redact_url(config.database_url)}")
        serve(flask_app, host=host, port=port, threads=16)
        return 0
    finally:
        # Also runs on startup failure, KeyboardInterrupt and serve() errors.
        # Application.stop() is idempotent, so a signal + finally is harmless.
        if runtime is not None:
            runtime.stop()
        instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
