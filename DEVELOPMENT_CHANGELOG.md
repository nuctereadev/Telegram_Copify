# Development Changelog

Development phase after `PROJECT_AUDIT_REPORT.md`. Only the explicitly requested task is executed in each entry. Secrets, database credentials, Telegram session contents and token values are never recorded.

---

## `DEV-T-001` – Runtime Stabilization (2026-11-28)

**Task:** T-001 (single application instance / clean duplicate processes)  
**Status:** `Tested` – implementation and local tests pass; not `Verified`. The two pre-existing processes were later stopped with explicit user authorization, but duplicate supervisor launches interrupted the one-hour supervised run; `queue.publishing_enabled` was restored to `true`.

### Pre-change inspection

- Git is not installed (`git` command not found). A filesystem backup was created instead, including source, docs, tests, `.env`, DB and session files:
  `C:\Users\pc\AppData\Local\Temp\opencode\backups\telegram-auto-copier-pro-T-001-20261128-145854`
- Baseline suite: `164 passed, 23 warnings`.
- Processes found (not stopped):
  - PID `5236`, parent `9928`, started `2026-11-28 12:31:14`, `python run.py`.
  - PID `7300`, parent `14748`, started `2026-11-28 12:38:19`, `python run.py`.
- `netstat -ano -p tcp` showed two `LISTENING` sockets on `127.0.0.1:8000`: PID `5236` and PID `7300`.
- Read-only SQLite PRAGMAs: `journal_mode=wal`, `busy_timeout=5000`, `foreign_keys=0` (read-only connection). Engine configuration requests WAL, `foreign_keys=ON` and `busy_timeout=10000`.
- Recent log window contained 32 `database is locked` events and repeated `Cannot send requests while disconnected` warnings from PID `5236`.

### Root cause

`run.py` had no single-instance guard. On Windows, Waitress sockets can use `SO_REUSEADDR`, which permitted two `run.py` processes to listen on the same port. Each process started its own Telethon collector, publisher workers and sweeper against the same SQLite DB and session, explaining duplicate worker evidence and lock contention. The OS port state alone was not a sufficient guard.

### Changes

| File | Change |
|---|---|
| `app/single_instance.py` | New. OS-held byte lock (`msvcrt` on Windows, `fcntl` on POSIX) in `DATA_DIR/copier-instance.lock`; owner PID metadata; `InstanceAlreadyRunningError`; `assert_port_available()` with `SO_REUSEADDR` explicitly disabled. |
| `run.py` | Acquires the lock and preflights the web port before logging, DB init, Telegram clients or workers. Exit `2` on duplicate instance, exit `3` on occupied port. Releases the lock in `finally`, including startup failure and `KeyboardInterrupt`. |
| `app/runtime.py` | `start_workers()` is idempotent. `stop()` is idempotent, wakes the collector, stops Telethon, joins all workers with one shared 15-second deadline, closes the Bot API client and logs overdue daemon workers. |
| `tests/test_single_instance.py` | New. Five regression tests for concurrent instances, crash/kill lock reuse, lock file preservation, port conflict, duplicate-start rejection before DB init, and worker shutdown/idempotence. |
| `README.md` | Documents single-runtime behavior, exit codes, lock lifecycle, Windows current run method and read-only process/port checks. |
| `deploy/telegram-copier.service` | Comment warning not to run a second unit/manual process against the same data directory. |
| `REMAINING_TASKS.md` | T-001 status, version and implementation note. |
| `PROJECT_AUDIT_REPORT.md` | New section O with pre-change evidence, changes, verification and remaining blockers. |

### Database / Telegram safety

- `data/copier.db`, WAL/SHM files, queue rows, publishing history, Telegram session files and `.env` were not modified, deleted or reset.
- No live Telegram message was sent.
- No running process was stopped, restarted or killed by the assistant.
- Lock file is a new non-secret runtime file; it is never deleted by the application and contains only PID, timestamp and web host/port.

### Tests

```powershell
$env:PYTHONIOENCODING='utf-8'
python -m pytest tests/test_single_instance.py -q
python -m pytest tests/ -q
```

Results:

- Initial targeted run exposed two Windows-specific issues: reading the locked byte with another handle raised `PermissionError`, and append-mode writes shifted metadata past the locked byte. Both were fixed by checking file size instead of reading byte 0 and opening the lock with `O_RDWR|O_CREAT`/`r+b` so `seek(0)` works.
- Targeted suite after fixes: `5 passed`.
- Full suite after changes: `169 passed, 23 warnings` (baseline `164 passed, 23 warnings`; +5 new tests).
- Warnings are pre-existing async mock and dependency deprecation warnings; no new warning was introduced by this task.

### Acceptance criteria review

| Criterion | Result |
|---|---|
| Only one Runtime allowed | Implemented for all future starts; two pre-existing processes remain and require operator action. |
| Duplicate start fails clearly | Yes: exit `2` with owner PID and lock path; regression-tested. |
| Port 8000 has one owner | Exclusive preflight added; regression-tested. Existing dual listener remains until operator cleanup. |
| Shutdown leaves no orphan workers | `stop_event`, collector wake, Telethon stop and bounded joins added; daemon threads cannot survive process exit; regression-tested with fake threads. |
| Concurrent-instance test exists | Yes, subprocess-based test. |
| Windows/current run method reviewed | Yes: documented in `README.md`; root cause verified with `netstat`. |
| One-hour supervised run | Not performed; requires explicit permission for process/restart control. |

### Remaining issues

1. PID `5236` and PID `7300` are still running. Stopping either requires explicit user permission; the lock cannot retroactively eject processes that started before it existed.
2. The current live runtime still has two Waitress listeners until restarted under the new code.
3. The one-hour no-lock-warning observation window is pending.
4. T-002 (publish idempotency) remains the next P0 correctness task and was not touched.

---

## `DEV-T-010` – Migration Authority Alignment (2026-11-28)

**Task:** T-010 (align migration docs with runtime schema strategy)  
**Status:** `Tested` – Alembic is the single schema authority; runtime uses `prepare_and_upgrade()`; fresh and legacy temporary databases pass; full suite green.

### Changes

| File | Change |
|---|---|
| `app/schema.py` | Alembic-only schema authority, confirmed upgrade, verified backup, drift check. |
| `app/runtime.py` | `init_database()` calls `prepare_and_upgrade()` and logs drift; no `create_all()`. |
| `migrations/versions/` | Immutable baseline plus runtime alignment revision. |
| `README.md` | Documents Alembic-only install/upgrade/rollback flow. |
| `tests/test_schema_migration.py` | Fresh DB, legacy upgrade, backup and reversibility coverage. |

### Verification

- `tests/test_schema_migration.py`: passed.
- Full suite: `256 passed, 38 warnings`.

---

## `DEV-T-013` – MTProto Reconnect / DB Contention Hardening (2026-11-28)

**Task:** T-013 (harden MTProto reconnect / DB contention behavior)  
**Status:** `Tested` – disconnected requests are refused, reconnect uses backoff, connection state is reported accurately, SQLite lock retries are covered; full suite green.

### Changes

| File | Change |
|---|---|
| `app/telegram/client.py` | Connection state machine, backoff, FloodWait handling, permanent vs transient classification, safe `_call()` refusal while disconnected. |
| `app/telegram/collector.py` | Reconnect-aware collection, cooldowns, DB lock retry. |
| `app/db.py` | `busy_timeout`, WAL, `call_with_db_lock_retry`, commit retry. |
| `tests/test_telethon_client.py` | Disconnected request and reconnect state coverage. |
| `tests/test_collector.py` | Reconnect wait behavior coverage. |
| `tests/test_db_lock_retry.py` | SQLite lock retry coverage. |

### Verification

- Targeted reconnect/collector/db-lock tests: passed.
- Full suite: `256 passed, 38 warnings`.

---

## `DEV-T-016` – Windows ACL Hardening (2026-11-28)

**Task:** T-016 (verify Windows secret/session file ACLs)  
**Status:** `Tested` – sensitive paths restricted to the current Windows account; non-ASCII paths supported; backups directory restricted; full suite green.

### Changes

| File | Change |
|---|---|
| `app/file_permissions.py` | Windows `icacls` helper, ACL trustee parsing with non-ASCII path fallback, directory-tree restriction. |
| `app/config.py` | Restricts data dir, sessions dir and `secret.key`. |
| `app/runtime.py` | Restricts SQLite DB, sidecars and backups directory during init. |
| `app/schema_backup.py` | Restricts backup directory and backup file. |
| `app/telegram/client.py` | Restricts session directory and session file after connect. |
| `tests/test_file_permissions.py` | ACL helper coverage. |

### ACL evidence (current account: `TEST\MiAD`)

```
data\secret.key TEST\MiAD:(F)
data\copier.db TEST\MiAD:(F)
data\sessions TEST\MiAD:(F)
              TEST\MiAD:(OI)(CI)(F)
data\sessions\default.session TEST\MiAD:(F)
```

No file contents were displayed.

### Verification

- `tests/test_file_permissions.py`: passed.
- Full suite: `256 passed, 38 warnings`.

---

**End of `DEV-T-017`.**