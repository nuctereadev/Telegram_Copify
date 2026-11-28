# Copify VPS Deployment & Test Report

**Date:** 2026-11-29 (tests executed 2026-11-28 UTC)
**Target:** dedicated test VPS `169.40.32.163`
**Panel:** `http://169.40.32.163:8080`
**Overall status:** **Ready for manual acceptance testing**, with publishing intentionally paused and Telegram re-authorization blocked (see **Blocked**).

---

## 1. Deployment summary

| Item | Value |
| --- | --- |
| OS | Ubuntu 24.04.4 LTS (kernel 6.8.0-117-generic) |
| Resources | 1 vCPU, 961 MiB RAM, 2 GiB swap, 19 GiB disk (15 GiB free) |
| Python | 3.12.3, virtualenv `/opt/copify/.venv` |
| App directory | `/opt/copify` |
| Data directory | `/opt/copify/data` |
| Log | `/var/log/copify/copify.log` |
| Service | `copify.service` (systemd, enabled, starts on boot) |
| Listening port | `8080/tcp` only (no dev/debug server) |
| Firewall | UFW active; only `22/tcp` (SSH) and `8080/tcp` allowed |
| Timezone | UTC |
| Source | Git commit chain ending `28b753f` (deployed base `b00644a` + reviewed fixes `37b69b9`, `28b753f`) |
| Alembic revision | `b2c3d4e5f6a7` (head, unchanged) |

**Preserved data:** all existing users, settings, sources, destinations, routes, queue jobs, reviews, filters, replacement rules, logs, and Telegram session files were copied from the populated local database; no fresh/empty database was created.

**Verified backup (before any change):**
`C:\Users\Asus\AppData\Local\Temp\opencode\copify-backups\20261128T200435Z`
- Original DB SHA256: `ce6047d45f02d342c48fcd71b5506f4934d18596c6399c82fb05deba20e0ba12`
- `PRAGMA integrity_check` = `ok`, foreign-key check = `[]`
- All 21 table counts matched the source manifest.
- Backup also contains `pre-rule-change\copier-before-cleanup-rules-20261128T202411Z.db`.
- A further VPS-side backup was taken before adding cleanup rules:
  `/opt/copify/data/backups/copier-before-cleanup-rules-20261128T202431Z.db`.

**SSH access:** key-based only (ed25519); the one-time password helper was removed and no password is stored on the VPS.

---

## 2. Foreign channel name/link cleanup

Implemented through the **existing Text Replacement** page — no new cleanup code was added.

- 11 explicit delete rules were inserted into both the local database and the VPS database (global scope).
- VPS `replacement_rules` count changed from `1` to `12`.
- Keywords removed: `ورزش سه`, `https://www.varzesh3.ir`, `@varzesh3`, `t.me/varzesh3`, `سروتونین`, `@llFreak`, `t.me/llFreak`, combined `@llFreak | سروتونین` variants, and a `delete_section` block from `آدرس سایت:` through `@varzesh3`.
- Preview verification confirmed the foreign channel name/promo block is removed while the main post text and `https://t.me/gdcopier` remain intact.
- Only explicitly defined items are matched; no broad/heuristic deletion is performed.

---

## 3. Passed

### 3.1 Database, schema and data integrity
- DB integrity: `ok`; foreign-key violations: `[]` (before and after reboot).
- Alembic head: `b2c3d4e5f6a7 (head)`; no migrations were applied and no `ALLOW_SCHEMA_UPGRADE=1` was needed.
- Final representative counts: `messages=22`, `queue_jobs=14`, `publishing_logs=21`, `reviews=1`, `activity_log=38`, `replacement_rules=12`, `admins=2`.
- Queue statuses: `published=12`, `dead=2`, no `pending`/`processing`.
- Admins present: `adminmmad` and `copify_qa` (temporary QA account retained per user decision).

### 3.2 Service and infrastructure
- `copify.service` is `active` and `enabled`; panel returns HTTP 200 after boot.
- Controlled service restart and full VPS **reboot** both recovered automatically: service active, port 8080 listening, HTTP 200, schema/data/counts unchanged, UFW still active with only SSH + panel allowed.
- Restart race (waitress briefly holding port 8080 after shutdown) was hardened by adding `ExecStopPost=/usr/bin/sleep 8` to the systemd unit; a subsequent controlled restart completed without a restart loop.
- Single-instance lock is respected; no second manual process or separate worker unit is used.

### 3.3 Automated test suites
- **Local:** `275 passed, 48 warnings` (`pytest -q --ignore=release`).
- **VPS:** `275 passed, 48 warnings` (same command in `/opt/copify` with isolated test `DATA_DIR`).
- Added regression tests are included in both counts:
  - `/channel-network` renders with routes (detached-relationship bug).
  - `/telegram` survives an invalid Telegram session error (no 500).
  - Windows ACL tests are portable to POSIX without weakening assertions.

### 3.4 HTTP / auth / security (VPS, 49/49 checks)
- Login page, CSRF token, default FA RTL, non-`Secure` session cookie on HTTP, static assets.
- Unauthenticated redirects for all 13 protected pages; `/api/health` requires auth.
- Invalid credentials rejected; valid login, logout, and session invalidation.
- Auth language persistence and FA/EN rendering verified.
- No unprotected internal/DB ports exposed.
- Final rerun after the full reboot and hardened restart: `SUMMARY: 49 passed, 0 failed, 49 total`.

### 3.5 Browser UI verification (VPS, 117/117 checks)
- 13 pages × {FA RTL, EN LTR} × {light, dark} = 52 checks: correct `lang`, `dir`, persisted theme.
- 13 pages × 5 widths (1920, 1366, 768, 390, 360) = 65 responsive checks: no horizontal overflow.
- Console JavaScript errors: **none**.
- Only 4xx responses were `429` on `/api/events` during the artificial rapid 117-page sweep; this is the intentional two-stream-per-user SSE limit, not a defect. A normal single SSE stream returns 200 `text/event-stream` with the hello event.

### 3.6 Queue / worker safety (14/14 checks)
- Publishing explicitly disabled (`queue.publishing_enabled=false`) and no pending/processing jobs.
- `/api/status` and `/api/health` report `publishing_enabled=false`.
- Workers alive: `collector`, `publisher-w1`, `publisher-w2`, `queue-sweeper`.
- DB counts unchanged over an 8-second idle observation window — no background publishing.
- No real Telegram messages were sent during this validation.

### 3.7 Gentle performance probe
- 18 concurrent read-only requests (4 workers) across representative pages: all HTTP 200.
- `p50=45.4 ms`, `p95=248.6 ms`, `max=248.6 ms` (threshold 2 s).

---

## 4. Failed / fixed during testing

These were real defects found on the VPS and corrected at the proper layer, with regression tests rerun:

1. **`/channel-network` returned 500** — `DetachedInstanceError` because the template lazily loaded `Route.source` / `Route.destination` after the DB session context closed. Fixed in `app/web/routes_main.py` by rendering inside the open session; regression test added.
2. **`/telegram` returned 500** — `get_me()` raised `AuthKeyDuplicatedError` from the invalidated session and was uncaught. Fixed in `app/web/routes_telegram.py` (safe status fallback + sensitive logging) and `templates/telegram.html` (display safe hint); regression test added.
3. **Login/CSRF/language could break over HTTP** — the inherited config issued `Secure` cookies. Fixed by setting `SESSION_COOKIE_SECURE=false` in the VPS `.env`.
4. **3 VPS pytest failures** — Windows ACL tests patched global `os.name`, which flips `pathlib` behavior on Linux. Fixed by introducing `app.file_permissions._is_windows()` and patching that helper in tests; assertions unchanged.
5. **Restart port conflict** — mitigated with the systemd `ExecStopPost` delay described above.

---

## 5. Not tested

- Real message collection, filtering, review decisions, or publishing to live channels (requires a valid Telegram session and explicit authorization).
- Financial transactions (explicitly out of scope).
- HTTPS/TLS termination (panel is HTTP on port 8080 only).
- Full backup **restore drill** (backups were created and verified, but not restored over the live DB).
- Long-duration soak testing (> 1 hour) and load beyond the gentle 4-worker probe.
- Physical/host-level failover or provider-level networking.

---

## 6. Blocked

- **Telegram account validation / real messaging:** the transferred Telethon session was invalidated with
  `The authorization key (session file) was used under two different IP addresses simultaneously, and can no longer be used` (`AuthKeyDuplicatedError`). Reauthorization requires a phone code / user action, or a dedicated session file. The panel now degrades safely instead of returning 500.
- **Real publishing:** disallowed by the test plan and kept disabled; no designated test source/destination was supplied.

---

## 7. Important disclosure

Two unintended real publishes occurred during early QA at **2026-11-28 20:28:04 UTC**, before publishing was paused:

- job 14 / message 22 → `@gdcopier` (Telegram ids `[29]`)
- job 13 / message 20 → `@gdcopier` (Telegram ids `[30]`)

Publishing was then paused and in-flight jobs were cancelled. Final state is `publishing_enabled=false` with no pending/processing jobs. These events remain in `publishing_logs` (count 21) and were not deleted.

---

## 8. Manual acceptance handoff

1. Open `http://169.40.32.163:8080`.
2. Log in with your existing admin `adminmmad`, or the temporary QA admin `copify_qa` (password retained locally in the secure QA file; not reproduced in this report). Per your decision, `copify_qa` remains active for manual testing.
3. Review the **جایگزینی متن / Text Replacement** page to see the 11 cleanup rules.
4. Publishing is **paused** by design. Do not enable it until you have re-authorized the Telegram session and approved the target channels. The setting key is `queue.publishing_enabled`.
5. The **حساب تلگرام / Telegram** page will show a safe connection error until the session is re-authorized; this is expected and no longer breaks the page.

**Secrets:** passwords, API hashes, session contents, and token values are intentionally omitted/redacted throughout this report.

---

## 9. Addendum — Review Center fix (reported after deployment)

**Issue reported:** the "مرکز بازبینی / Review Center" button/page appeared to work but did not display the pending review data.

**Root cause:** `app/web/templates/review.html` tested `{% if reviews %}` and iterated `reviews`, while `main.review()` passes `items` (a list of dicts containing `review`, `message`, `detection`, `reasons`). The variable was always undefined, so the page always rendered the empty-state message even though the DB contained one pending row (`reviews.id=1`, `message_id=19`).

**Fix:**
- Template now iterates `items` and renders each pending review with message text, source, detection score, reasons, and approve/reject/edit/learn actions.
- Added missing localized strings (`edited_text`, `learn_rule`, `reasons`) to both `fa.json` and `en.json`.
- The route now renders inside the open DB session to avoid detached-instance lazy loads.
- Added regression test `test_review_page_lists_pending_review`.

**Verification after redeploy:** HTTP check `[PASS]` in both FA RTL and EN LTR (review id `#1` present, empty state absent); full HTTP auth/security suite `49 passed, 0 failed`.

---

## 10. Addendum — Telegram login-code failure (`auth_failed`)

**Issue reported:** clicking "ارسال کد" never sent a code; status showed `auth_failed`, `مجاز: خیر`, with reference `2dbd615a`.

**Root cause (server logs, redacted):** the existing Telethon auth key had been used from two IPs (`AuthKeyDuplicatedError`). The manager sets `_retry_disabled=True` on that permanent failure, and `ensure_connected()` early-returns while that flag is set — so the send-code route never reached `send_code_request()`. `log_out()` also left `_retry_disabled=True` after deleting the session file, so logout could not recover the account either.

**Fix (commit `9d4a9bd`):**
- `TelethonManager.reset_session()` stops the client, deletes the stale `.session` file, clears all failure flags (`_retry_disabled`, `_connect_error`, flood-wait/backoff state), and starts a fresh client that generates a new auth key. A transient reconnect failure after the reset is logged but no longer reported as a reset failure.
- `log_out()` now performs a best-effort remote logout and always calls `reset_session()` locally.
- The "ارسال کد" route detects `auth_failed` and resets the stale session before requesting a new code.
- Regression tests: `test_reset_session_clears_auth_failed_and_allows_new_code`, `test_log_out_resets_session_even_when_remote_logout_fails`, `test_telegram_send_code_resets_invalid_session`.

---

## 11. Addendum — "کد نامعتبر است." on code verification

**Issue reported:** after sending the phone number, the page showed `کد نامعتبر است.` / `Invalid code.` even before a code was entered.

**Root cause:** `TelegramCodeForm.phone` was `DataRequired()`, but the verify card in `telegram.html` only renders the `code` and 2FA `password` fields — the phone field is not rendered. Any POST to `/telegram/verify` therefore failed form validation regardless of the code. The route also called `.strip()` on a possibly missing phone value.

**Fix (commit `1e7c33f`):**
- `TelegramCodeForm.phone` is now optional; `sign_in()` already falls back to the in-memory phone from the send-code step.
- Route uses `(form.phone.data or "").strip()` so a blank phone is safe.
- Regression test `test_telegram_verify_accepts_code_without_reentering_phone`.

---

## 12. Final verification after all addenda

- Local pytest: **280 passed**, 49 warnings.
- VPS pytest: **280 passed**, 49 warnings.
- HTTP auth/security suite: **49 passed, 0 failed** (after Review Center fix).
- Telegram page: no longer returns 500 on `AuthKeyDuplicatedError`; after a safe local session reset via `/telegram/logout`, status becomes `متصل`/`connected` with no server-error hint.
- A stray copy of the repo under `Documents/Qoder/...` was mistakenly selected by an automated upload script and briefly put older files on the VPS. It was corrected by uploading from the canonical repo path; the service was restarted with an explicit port-free check. Final service state: `active`, `login=200`, single process bound to `0.0.0.0:8080`.

**Remaining user action:** entering the Telegram login code (and 2FA password, if enabled) must be done by the account owner. No phone number, code, or password appears in this report or in application logs. `queue.publishing_enabled` remains `false` until reconnection is confirmed; it was not enabled by this deployment.
