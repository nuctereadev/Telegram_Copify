# Security Test Report — Telegram Auto Copier Pro

**Date:** 2026-11-28  
**Environment:** Windows, Python 3.13 embedded interpreter used by the audit harness; project virtualenv `.venv` for installed dependencies.  
**Mode:** Local automated tests only. No live Telegram account, no external network lookup, no real credentials, no main DB/session mutation.

## 1. Commands executed

```powershell
$env:PYTHONIOENCODING='utf-8'
& 'C:\Users\pc\AppData\Local\Temp\opencode\py313-embed\python.exe' -m compileall -q app run.py tests
& 'C:\Users\pc\AppData\Local\Temp\opencode\py313-embed\python.exe' -m pytest tests/ -q
```

Syntax check: **passed** (no output, exit 0).

## 2. Final full-suite result

```text
236 passed, 43 warnings in 159.30s (0:02:39)
```

Baseline before remediation: `218 passed, 65 warnings`.  
New regression tests added: **18**. Existing tests adjusted: **5**. Net increase: **18 passing tests**.

### Warnings
All warnings are non-failing and pre-existing or test-fixture related:
- WTForms `SelectField` tuple-choice deprecation warnings.
- `RuntimeWarning: coroutine ... was never awaited` from pre-existing fake Telethon clients.
- No security assertion failed.

---

## 3. New regression tests (`tests/test_security_regressions.py`)

| Test | Covers |
|---|---|
| `test_structured_formatter_redacts_message_args_exception_and_extras` | SEC-01: final message, `args`, exception text, and nested extras are redacted; reserved `LogRecord` fields are not copied. |
| `test_redact_url_masks_dsn_credentials` | SEC-02: DSN credentials masked; SQLite DSN collapsed. |
| `test_public_error_carries_reference_without_detail` | SEC-14: generic error plus correlation reference. |
| `test_settings_page_never_renders_dsn_password` | SEC-02: Settings UI does not render a credential-bearing DSN. |
| `test_app_config_uses_separate_csrf_key_and_secure_cookies_when_remote` | SEC-07/SEC-19: separate CSRF key, 12-hour remember duration, Secure cookies for non-loopback hosts. |
| `test_security_headers_present` | SEC-18: nosniff, frame denial, referrer policy, CSP. |
| `test_session_cookie_is_httponly_and_samesite` | SEC-07/SEC-16: HttpOnly and SameSite attributes. |
| `test_login_throttle_locks_repeated_failures` | SEC-06: repeated failures trigger HTTP 429. |
| `test_events_stream_is_capped` | SEC-08: SSE stream cap returns 429. |
| `test_reconnect_flood_wait_does_not_disable_retries` | SEC-04: FloodWait schedules cooldown and does not disable retries. |
| `test_collector_flood_wait_keeps_source_due` | SEC-15: collector cooldown and unchanged `last_checked_at`. |
| `test_rate_limiter_try_acquire_is_atomic` | SEC-11: concurrent reservations never exceed configured max. |
| `test_rate_limiter_wait_can_be_interrupted` | SEC-10: shutdown interrupts rate-limit waits. |
| `test_sweeper_ignores_live_attempt_and_preserves_journal` | SEC-03: live attempt and journal are untouched by sweeper. |
| `test_recovery_does_not_confirm_with_a_different_token` | SEC-03: CAS prevents confirmation from a mismatched attempt token. |
| `test_journal_rejects_unsafe_tokens` | SEC-20: path traversal and malformed tokens rejected. |
| `test_duplicate_job_for_same_message_route_rejected` | SEC-09: unique constraint enforced. |
| `test_worker_error_text_is_redacted` | SEC-01/SEC-14: bot-token shape removed from worker error text. |

Targeted run result: `18 passed, 1 warning`.

---

## 4. Adjusted existing tests

These tests were changed only because the fixed behavior is intentionally different:

| Test | Reason |
|---|---|
| `tests/test_queue.py::test_claim_orders_by_priority` | Uses distinct routes now; duplicate `(message, route)` jobs are no longer legal. Claim ordering behavior is still asserted. |
| `tests/test_queue.py::test_claim_respects_next_attempt_and_schedule` | Same reason; scheduling behavior is still asserted. |
| `tests/test_web.py::test_login_and_logout` | Logout is now POST-only; asserts GET returns 405 and POST succeeds. |
| `tests/test_web.py::test_queue_retry_and_cancel` | Uses a second message for the second job to respect the new uniqueness guard. |
| `tests/test_web.py::test_telegram_send_code_blocked_when_disconnected` | Asserts generic flash with reference instead of raw provider error; also asserts the raw reason is absent from HTML. |
| `tests/conftest.py` | Resets in-memory login throttler, active-attempt registry, and SSE stream counters between tests. |

Targeted run of security regressions plus queue/web suites: `56 passed, 38 warnings`.

---

## 5. Checks not run

The following were deliberately **not** executed:

1. Live Telegram connect, source resolution, or publishing.
2. External network/CVE lookups.
3. PostgreSQL race-interleaving tests (no PostgreSQL instance used).
4. Windows NTFS ACL mutation or verification beyond read-only inspection.
5. Service restart/stop on the deployed host.
6. Secret rotation.
7. Historical log/DB rewriting or deletion.
8. Multi-process rate-limit/SSE/throttle verification.
9. Alembic upgrade/downgrade against a production-like database.

---

## 6. Result interpretation

- **Automated local regression outcome:** PASS.
- **Security status:** `Tested`, not `Verified`.
- Passing tests demonstrate that the implemented controls work under isolated local conditions and that the existing functional suite still passes.
- They do **not** prove live Telegram publish safety, Windows ACL enforcement, external advisory status, or multi-process behavior.
- No real secret value appeared in test output, reports, or screenshots.
