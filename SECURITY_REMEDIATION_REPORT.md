# Security Remediation Report — Telegram Auto Copier Pro

**Date:** 2026-11-28  
**Status:** Code changes complete and locally tested. Live deployment verification is **not** performed.  
**Pre-change backup:** `C:\Users\pc\AppData\Local\Temp\opencode\backups\telegram-auto-copier-pro-pre-security-remediation-20261128-170938`  
**Initial findings:** `SECURITY_AUDIT_REPORT.md`

## Executive summary

No CRITICAL issue was confirmed in the audit. All confirmed HIGH findings were addressed in code, and most MEDIUM findings were either fixed or reduced. Several LOW/operational items remain open by design because they require explicit authorization, a deployment decision, or external verification.

No real secret values were printed, committed, or copied into reports. No live Telegram message was sent. The main database, session files, and historical queues were not edited during remediation; tests used isolated temporary databases and synthetic values.

**Overall status:** `Tested` (local automated tests pass), **not** `Verified` in a live deployment.

---

## 1. Changes by confirmed finding

| Finding | Severity | Remediation status | Summary |
|---|---:|---|---|
| SEC-01 Log formatter leaks message/args/exception/attributes | HIGH | Fixed | Explicit `extra` allowlist; redaction of final message, exception text, stack, and nested extras. |
| SEC-02 Full `DATABASE_URL` disclosed | HIGH | Fixed | DSN masked in settings, startup logs, stdout, and error output. |
| SEC-03 Sweeper destroys live publish proof | HIGH | Fixed | Active-attempt registry, `preparing` state, CAS transitions, protected journals, startup/sweeper separation. |
| SEC-04 Reconnect FloodWait disables retries | HIGH | Fixed | FloodWait handled before generic RPC errors; cooldown instead of permanent retry shutdown. |
| SEC-05 Weak chat identifier validation | MEDIUM-HIGH | Partially fixed | Local identifier validation and same-chat route block. Canonical Telegram resolution, membership/right checks remain operator/deployment work. |
| SEC-06 No login brute-force throttle | MEDIUM | Fixed (process-local) | Per-IP and per-username failure throttling with temporary lockout and redacted failure logs. Reverse-proxy limit still recommended. |
| SEC-07 Forced long-lived remember cookie | MEDIUM | Fixed | Remember is opt-in, 12 hours, `Secure` when non-loopback/TLS, `SameSite=Lax`, `HttpOnly`. |
| SEC-08 SSE thread exhaustion | MEDIUM | Fixed | Two streams per user, 10-minute hard lifetime, explicit unsubscribe/release. |
| SEC-09 Duplicate queue jobs | MEDIUM | Fixed | Unique `(message_id, route_id)` constraint, safe creation, conditional review approval, additive migration that preserves historical rows. |
| SEC-10 Stale claim / uninterruptible wait | MEDIUM | Partially fixed | `preparing` state, active registry, interruptible waits, safe shutdown requeue. Cross-process lease heartbeat is still not implemented. |
| SEC-11 Rate limiter TOCTOU | MEDIUM | Fixed | Prune/check/reserve in one lock; atomic `try_acquire`; re-check after waits. |
| SEC-12 Migration authority conflict | MEDIUM | Open | Runtime `create_all()` plus additive DDL remains authoritative; Alembic history was not rewritten. |
| SEC-13 Sensitive file permissions | MEDIUM | Partially fixed | POSIX owner-only modes and atomic `secret.key` creation. Windows NTFS ACLs were not changed. |
| SEC-14 Raw exception text in flashes/UI | MEDIUM | Fixed | Generic user messages with correlation IDs; sanitized server logs; redaction filter on logs/queue/Telegram views. |
| SEC-15 Collector treats FloodWait as routine failure | MEDIUM | Fixed | Dedicated FloodWait branch, per-source cooldown, `last_checked_at` not advanced. |
| SEC-16 Session cookie/lifecycle weaknesses | LOW | Fixed | Session rotation/clear on login, permanent 12-hour lifetime, strong session protection, POST-only logout. |
| SEC-17 First-admin setup race | LOW | Fixed | Unique `setup.claimed` sentinel inside a nested transaction makes one admin claim win. |
| SEC-18 Missing security headers | LOW | Fixed | `nosniff`, `DENY`, `no-referrer`, restrictive CSP. |
| SEC-19 No key separation/validation | LOW | Fixed | Derived purpose-separated CSRF key, `SECRET_KEY` validation, separate `CSRF_SECRET_KEY` option. Fallback keys during rotation remain unimplemented. |
| SEC-20 Publish journal token validation | LOW | Fixed | Tokens must be 32 lowercase hex characters; resolved path containment check. |
| SEC-21 Unbounded retention | LOW | Open | No TTL pruning added; no historical data deleted. |
| SEC-22 Dependency pinning/hashes | LOW | Open | Requirements unchanged; CVE lookup was not authorized. |
| SEC-23 Single-tier admin model | LOW | Open | No role model added. |

---

## 2. Key implementation details

### Secret redaction
- Added `app/security_utils.py` with deterministic redaction of bot-token shapes, hex secrets, DSN userinfo, phone numbers, and key/value pairs.
- Replaced the broad `LogRecord.__dict__` copy in `app/logging_config.py` with an explicit allowlist (`reasons`, `taskName`). Final messages, exception text, stacks, and nested extras are redacted.
- DSNs are displayed via `redact_url()` in `run.py`, `app/runtime.py`, and the settings route. Proxy-style credential URLs are masked by the same helper.
- Worker error storage and web flashes use redacted text plus correlation IDs; raw provider errors remain in server logs in sanitized form.

### Queue and publish safety
- Jobs now persist a `preparing` attempt before any wait. The active-attempt registry prevents the sweeper from touching a live attempt.
- The transition to `in_flight` happens only immediately before the Telegram call, using a compare-and-swap on the attempt token.
- Confirmation and uncertain transitions use CAS (`confirm_published_if_attempt`, `mark_uncertain_if_attempt`), so a stale sweeper cannot overwrite a newer result.
- Journal pruning protects jobs in `needs_confirm`, `in_flight`, `preparing`, and `uncertain`, and skips tokens owned by live attempts.
- Startup recovery explicitly calls `recover_incomplete_publishes(skip_active=False)`; the periodic sweeper uses the default `skip_active=True`.
- A unique `(message_id, route_id)` guard was added to the model plus an additive runtime index. If historical duplicates exist, the index is skipped with a warning rather than deleting data.

### Rate limiting
- `RateLimiter.try_acquire()` performs pruning, checking, and slot recording under one lock, removing the TOCTOU window.
- Waits use `stop_event.wait()` and raise `RateLimiterInterrupted`; the worker requeues a job when shutdown interrupts a pre-call wait.

### Web/auth hardening
- Login is throttled by remote address and hashed username fingerprint; failures are logged without credentials.
- Login clears the pre-auth session, sets `permanent=True`, and uses opt-in `remember` with 12-hour duration.
- Logout is POST-only with CSRF protection; the sidebar uses a form instead of a GET link.
- Security headers, derived CSRF key, cookie flags, and SSE limits were added.
- Setup uses a unique claim sentinel to make concurrent first-admin creation deterministic.

### Telegram lifecycle
- Reconnect handles `FloodWaitError` before generic `RPCError` and delays retries instead of disabling them.
- Only explicit auth/session failures (`UnauthorizedError`) disable retries until restart.
- The collector gives each source a FloodWait cooldown and does not mark its check as completed during a rate limit.

### File permissions
- `app/file_permissions.py` applies owner-only modes on POSIX only. It deliberately does not mutate Windows ACLs.
- `secret.key` creation is exclusive (`O_EXCL`, `O_NOFOLLOW` where available), fsynced, and validated on read.
- Session, log, journal, and media paths use the same POSIX helper where created.

---

## 3. Compatibility and behavior changes

Existing users/operators should be aware of these intentional changes:

1. **Logout is now POST-only.** External scripts/bookmarks using `GET /logout` will receive HTTP 405.
2. **Remember-me is opt-in** and expires after 12 hours.
3. **Setup passwords must be at least 12 characters.**
4. **Duplicate `(message, route)` jobs are rejected.** Historical duplicates are not deleted; if present, the unique index is skipped and a warning is logged.
5. **Chat identifier validation rejects phone numbers/free text** but still accepts usernames, numeric IDs, and `t.me/...` links.
6. **SSE streams are capped** at two per user and ten minutes. Dashboards will need to reconnect after the lifetime ends.
7. **Windows ACLs are unchanged.** This code cannot make a Windows deployment owner-only by itself.

---

## 4. Files changed

New files:
- `app/security_utils.py`
- `app/file_permissions.py`
- `tests/test_security_regressions.py`
- `SECURITY_AUDIT_REPORT.md`
- `SECURITY_REMEDIATION_REPORT.md`
- `SECURITY_TEST_REPORT.md`

Modified application files:
- `app/logging_config.py`, `app/config.py`, `app/runtime.py`, `run.py`
- `app/models.py`, `app/repositories.py`, `app/processing/pipeline.py`
- `app/queue/worker.py`, `app/queue/rate_limiter.py`, `app/queue/publish_journal.py`
- `app/telegram/client.py`, `app/telegram/collector.py`, `app/telegram/publisher.py`
- `app/web/__init__.py`, `app/web/auth.py`, `app/web/forms.py`, `app/web/events_api.py`
- `app/web/routes_main.py`, `app/web/routes_config.py`, `app/web/routes_telegram.py`
- `app/web/templates/base.html`, `login.html`, `logs.html`, `queue.html`, `telegram.html`
- `app/web/static/js/app.js`, `app/web/static/css/style.css`

Modified tests:
- `tests/conftest.py`, `tests/test_queue.py`, `tests/test_web.py`

---

## 5. Residual risks and required operator actions

The following were **not** performed because they need explicit authorization, external access, or a deployment decision:

1. **Windows ACL hardening.** No NTFS ACL was changed. The operator should verify/assign ACLs for `.env`, `data/`, `data/sessions/`, logs, journal files, lock files, and copied media so only SYSTEM, Administrators, and the service account have access.
2. **Secret rotation.** No token, API hash, password, `SECRET_KEY`, or DSN credential was rotated. If any value may have appeared in older logs or screenshots, rotate it through the normal controlled process.
3. **Historical log/DB cleanup.** Existing log lines and stored errors were not rewritten or purged.
4. **CVE verification.** No external advisory lookup was performed. Dependency pinning/hashes remain a supply-chain improvement.
5. **Migration authority.** Alembic history was not reconciled with runtime additive DDL. Choose one authoritative path before relying on `alembic upgrade/downgrade`.
6. **Canonical Telegram validation.** Resolution, chat type, membership, and publish-right checks still require live Telegram verification or an operator-controlled implementation.
7. **Multi-process deployments.** Login throttling, SSE caps, rate-limit windows, and the active-attempt registry are process-local. The current service is single-process Waitress; a multi-process deployment needs a shared store.
8. **Retention.** No TTL pruning was added for terminal jobs, messages, logs, or media.
9. **Authorization model.** All authenticated users remain full admins.
10. **Live Telegram end-to-end verification.** No real account was used and no message was published.

---

## 6. Verification reference

See `SECURITY_TEST_REPORT.md` for the exact commands, results, adjusted tests, and limitations.
