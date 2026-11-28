# Security Audit Report — Telegram Auto Copier Pro

**Audit date:** 2026-11-28  
**Mode:** Read-only audit first. No source changes, no main DB reset/edit, no Telegram messages, no external network requests, no real secret values reproduced.  
**Project:** `C:\Users\pc\Documents\Default Project\telegram-auto-copier-pro`  
**Backup before remediation:** `C:\Users\pc\AppData\Local\Temp\opencode\backups\telegram-auto-copier-pro-pre-security-remediation-20261128-170938`

## Executive summary

No **CRITICAL** vulnerability was confirmed. The highest confirmed severity is **HIGH**.

The most important confirmed issues are:

1. The structured log formatter does not redact the final log message, `args`, or exception text, and leaks raw `LogRecord` attributes into `extra`.
2. A credential-bearing `DATABASE_URL` is displayed in Settings and written to stdout/log in full.
3. The queue sweeper can treat a live in-flight publish as orphaned and delete its proof journal, which can lead to duplicate publishing.
4. A Telegram `FloodWaitError` during reconnect permanently disables retries until restart.
5. Login has no brute-force throttling, and remember-me cookies are forced, long-lived, and insecure by default.

The application has a good baseline: global CSRF, login-required routes, Jinja autoescaping, ORM-only SQL, bound parameters, `scrypt` password hashing, 2 MB request limit, static ReDoS validation, and no `pickle`/`eval`/`yaml.load` sinks. The confirmed weaknesses are mainly secret redaction, lifecycle controls, queue/race handling, and deployment hardening.

---

## 1. Security architecture and attack surface

### Components

- **Web UI:** Flask 3.1.3 + Flask-WTF/CSRF + Flask-Login, served by Waitress with 16 threads.
- **Persistence:** SQLite by default; PostgreSQL is supported via `DATABASE_URL`; SQLAlchemy 2.x ORM plus a small number of additive raw DDL migrations at startup.
- **Automation:** Telethon MTProto client for collecting sources; Bot API via `httpx` for publishing; background collector, publisher, and sweeper threads.
- **Secrets:** `.env` for bot/API credentials; `data/secret.key` signs sessions and CSRF tokens; Telethon session file under `data/sessions/`; admin password hash in SQLite.
- **Exposure surfaces:**
  - Authenticated web routes and JSON APIs (`/api/status`, `/api/events`).
  - Admin-only pages rendering message text, errors, logs, and settings.
  - Log file and rotated log backups.
  - Signed but unencrypted Flask session cookies and flash messages.
  - SQLite and file artifacts inside `data/`.
  - Telegram source/destination configuration and publish actions.
  - Dependency/supply chain via `requirements*.txt`.

### Endpoint access summary

All non-setup application routes require login. All unsafe HTTP methods are covered by global Flask-WTF CSRF protection. The only anonymous routes are `/setup` while zero admins exist, `/login`, and `/static/*`.

| Area | Methods | Auth | CSRF | Mutation / sensitive data |
|---|---|---|---|---|
| `auth` `/setup` | GET, POST | Anonymous only while zero admins exist | POST: yes | Creates first admin and settings; password handled |
| `auth` `/login` | GET, POST | Anonymous | POST: yes | Creates session; credentials processed |
| `auth` `/logout` | GET | Authenticated | No | Clears session; state-changing GET |
| `main` sources/destinations/routing CRUD | GET, POST | Authenticated admin | POST: yes | Chat identifiers, footers, routes; Telegram test actions via POST |
| `main` `/queue`, `/review` | GET, POST | Authenticated admin | POST: yes | Message text, errors, retries, approvals, publishes |
| `config` ads/filters/replacements/settings/logs | GET, POST | Authenticated admin | POST: yes | Rules, settings, log output, DSN display |
| `telegram` connect/verify/logout/test | GET, POST | Authenticated admin | POST: yes | Phone/code/2FA in memory; session file actions |
| `api/status` | GET | Authenticated admin | N/A | JSON queue/status data; JSON 401 when anonymous |
| `api/events` | GET | Authenticated admin | N/A | Long-lived SSE stream; no mid-stream re-auth |
| `static` | GET | Anonymous | N/A | Public CSS/JS only |

There is a single admin role. No ownership/IDOR model exists because all authenticated users have full privileges. Authorization is enforced in `before_request`; hidden UI buttons are not the only control.

---

## 2. Confirmed findings

Severity uses the requested CRITICAL/HIGH/MEDIUM/LOW/INFO scale. “Condition” describes the precondition needed for exploitation or impact.

### SEC-01 — Log formatter leaks raw message, args, exception text, and record attributes — **HIGH**

**Files:** `app/logging_config.py:14`, `app/logging_config.py:17-42`; related sinks: `app/runtime.py:136`, `app/queue/worker.py:336-342`, `app/telegram/client.py:193`, `app/telegram/client.py:214-220`, `app/telegram/client.py:252-259`, `app/web/routes_config.py:619-633`, `app/web/templates/logs.html:54-56`.

**Evidence:** `_SECRET_KEYS` purports to prevent secret logging, but `StructuredFormatter.format()` writes `record.getMessage()` unredacted and copies nearly every `LogRecord` attribute into `extra`. The condition at line 29 has an operator-precedence bug: `key.startswith("_") or key in LogRecord.__dict__ and key not in ("taskName",)`, so `args`, `msg`, `exc_text`, `pathname`, `funcName`, and similar fields are not excluded. In an isolated in-memory reproduction using synthetic marker strings, every marker appeared in both `message` and `extra.args`. The current `data/copier.log` also contains the full local DSN in `message` and `extra.args`.

**Impact:** Secrets or sensitive text passed as logging arguments, interpolated into messages, or present in exception descriptions are persisted to `copier.log`, rotated logs, stdout, and the authenticated `/logs` page. Current log/DB scans found no live bot token or API hash, but the disclosure path is real.

**Condition:** Any code path that logs a secret-bearing value, or any exception whose text contains one.

**Remediation:** Replace the general `record.__dict__` copy with an explicit app-defined `extra` allowlist; filter reserved `LogRecord` fields; redact the final message, args, exception text, proxy URLs, credential-bearing DSNs, and Telegram token shapes; log sanitized exception type plus correlation ID rather than raw exception text.

---

### SEC-02 — Full `DATABASE_URL` disclosed in Settings, log, and stdout — **HIGH**

**Files:** `app/web/templates/settings.html:43`, `app/web/routes_config.py:587`, `app/runtime.py:136`, `run.py:88`, `.env.example:31-32`.

**Evidence:** The Settings template renders `{{ app_config.database_url }}`; startup logs and prints `config.database_url` verbatim. The local default DSN has no password and the credential-bearing form is commented in `.env`, but the code path for `postgresql://user:password@host/db` is fully supported. The current log contains the local DSN more than once.

**Impact:** If an operator configures credentials in the DSN, the password is exposed to any authenticated admin, log readers, service journals, stdout captures, screenshots, and browser caches.

**Condition:** `DATABASE_URL` contains userinfo/credentials.

**Remediation:** Add a URL redaction helper; show only scheme/host/port/database and a “credentials present” indicator; never print or log raw DSN; apply the same treatment to proxy URLs.

---

### SEC-03 — Queue sweeper can destroy live publish proof and cause duplicate publishing — **HIGH**

**Files:** `app/queue/worker.py:345-387`, `app/queue/worker.py:398-415`, `app/runtime.py:133-135`, `app/runtime.py:189-191`, `app/repositories.py:361-371`, `app/queue/publish_journal.py:88-99`; live state set at `app/queue/worker.py:192-193`.

**Evidence:** `QueueSweeper` runs every 120 seconds while publishers are active. `recover_incomplete_publishes()` treats every `publish_state='in_flight'` row as orphaned, moves it to `needs_confirm/uncertain`, then deletes journal files not in that run’s snapshot. There is no owner/liveness check and no compare-and-swap on `publish_attempt_id`. In an isolated temp DB, a live-state job was converted to `needs_confirm`; after a journal was written, the next sweep removed it (`stale_journals_removed=1`, journal became `None`).

**Impact:** A successful Telegram publish can lose its proof journal and be left uncertain. Operator rejection requeues it, causing a duplicate post. On PostgreSQL, a stale sweeper commit can overwrite a newer `published` state.

**Condition:** Sweeper runs while a publish is in flight, especially when Telegram accepts before the DB commit completes.

**Remediation:** Add owner/lease identity; only recover expired leases; use conditional updates keyed by `(id, publish_attempt_id, publish_state)`; prune journals only for terminal jobs older than a safe grace period; verify ownership before journal completion.

---

### SEC-04 — Reconnect `FloodWaitError` permanently disables Telegram retries — **HIGH**

**Files:** `app/telegram/client.py:248-251`; generic retry path at `app/telegram/client.py:260-265`.

**Evidence:** The reconnect handler catches `RPCError` broadly and sets `_retry_disabled = True`. `FloodWaitError` is an `RPCError` subclass. A local mocked reconnect with a short FloodWait produced one attempt, disabled retries, and no second attempt.

**Impact:** A normal Telegram rate-limit response causes a prolonged outage until process restart. This is an availability failure caused by ordinary Telegram behavior.

**Condition:** Telegram returns FloodWait during reconnect.

**Remediation:** Catch `FloodWaitError` before `RPCError`; schedule reconnect after the requested wait plus jitter; reserve `_retry_disabled` for confirmed auth/session failures; add bounded retries for transient RPC errors.

---

### SEC-05 — Weak source/destination/route validation permits wrong-chat publishing — **MEDIUM-HIGH**

**Files:** `app/web/forms.py:35`, `app/web/routes_main.py:101-113`, `app/web/routes_main.py:223-227`, `app/web/routes_main.py:306-330`, `app/web/routes_main.py:356-389`, `app/repositories.py:90-94`, `app/queue/worker.py:140-196`, `app/telegram/chat_ids.py:43-46`.

**Evidence:** Source validation accepts arbitrary strings after basic normalization. Destination validation accepts numeric IDs without canonical resolution, chat-type checks, membership checks, or publish-right verification. The Telegram test route performs admin checks only when manually invoked. Route creation checks duplicate routes but not `source == destination` after canonical resolution.

**Impact:** Operator misconfiguration or misuse can persist unintended peers and publish to the wrong chat/user or create source-to-same-destination loops. No live Telegram publish was performed, so exploitability depends on deployment configuration and operator input.

**Condition:** An authenticated admin enters an unintended identifier, or a direct repository/worker call bypasses the web form.

**Remediation:** Resolve and store canonical peer ID/type at add/update time; reject user peers if only channels/supergroups are supported; verify bot/admin rights; block same-chat routes after canonical resolution; revalidate destinations before publish or use a short-TTL canonical peer cache; enforce validation in the service/repository layer.

---

### SEC-06 — No brute-force protection on admin login — **MEDIUM**

**Files:** `app/web/auth.py:37-53`, `app/web/forms.py:29-32`, `app/web/__init__.py:36-43`.

**Evidence:** `/login` calls `check_password_hash()` on every submission. There is no attempt counter, backoff, lockout, CAPTCHA, or failure logging. Password policy is only `Length(min=8)` in the web form; environment bootstrap bypasses it.

**Impact:** Unlimited online password guessing against a full-privilege admin. Werkzeug `scrypt` slows guessing, but weak 8-character or environment-supplied passwords remain guessable. Default bind is loopback, but `WEB_HOST=0.0.0.0` is documented.

**Condition:** Panel is reachable by an attacker, directly or through a proxy.

**Remediation:** Add per-IP and per-username throttling with temporary lockout and failure logging; strengthen setup/bootstrap password policy; apply matching limits at the reverse proxy.

---

### SEC-07 — Forced, long-lived, insecure remember-me cookie — **MEDIUM**

**Files:** `app/web/auth.py:47`, `app/web/__init__.py:36-43`.

**Evidence:** `login_user(admin, remember=True)` is unconditional. No `REMEMBER_COOKIE_SECURE`, `REMEMBER_COOKIE_SAMESITE`, or `REMEMBER_COOKIE_DURATION` is configured. Installed Flask-Login defaults are 365 days, `Secure=False`, `SameSite=None`, `HttpOnly=True`.

**Impact:** Every login issues a bearer token valid for one year, sent over plaintext HTTP and on cross-site requests. Theft grants long-lived admin access and is not bound to password change.

**Condition:** Cookie theft or cross-site transmission over HTTP.

**Remediation:** Make remember-me opt-in; configure `Secure`, `SameSite=Lax`, and a short duration; rotate `SECRET_KEY` on deployment and clear old cookies.

---

### SEC-08 — SSE endpoint can exhaust the 16-thread web server — **MEDIUM**

**Files:** `app/web/events_api.py:19-44`, `app/events.py:17-23`, `run.py:89`.

**Evidence:** The generator loops forever and blocks on `queue.get(timeout=15)`. There is no subscriber cap, per-user limit, or maximum stream lifetime. Waitress executes the WSGI iterable in the worker thread, so each open stream pins one of 16 threads.

**Impact:** An authenticated user can open 16 concurrent streams and make all other HTTP requests queue indefinitely.

**Condition:** Authenticated access to `/api/events` and concurrent streams.

**Remediation:** Cap subscribers per user/IP; enforce maximum stream duration; use an async server or dedicated pool; add reverse-proxy connection/timeouts; ensure unsubscribe on disconnect.

---

### SEC-09 — Duplicate queue jobs are not prevented by a unique constraint — **MEDIUM**

**Files:** `app/models.py:162-190`, `app/processing/pipeline.py:131-225`, `app/repositories.py:176-184`, `app/web/routes_main.py:630-642`, `app/processing/pipeline.py:394-422`.

**Evidence:** `QueueJob.__table_args__` has only `ix_jobs_claim`; no unique constraint exists on `(message_id, route_id)`. Creation reads existing jobs then inserts. In an isolated temp DB, two jobs for the same message/route were accepted and both were claimable. Concurrent review approvals can both read `pending` before either writes.

**Impact:** Two workers can publish the same message to the same destination, producing duplicate posts. PostgreSQL does not serialize the read-write pattern the way SQLite sometimes does.

**Condition:** Concurrent approval/ingest or repeated job creation for the same message/route.

**Remediation:** Add a unique constraint via a safe migration; use upsert or catch `IntegrityError`; wrap approval in a conditional state transition; refuse requeue of non-terminal jobs.

---

### SEC-10 — Stale-claim requeue and uninterruptible rate-limiter sleep allow duplicate work — **MEDIUM**

**Files:** `app/queue/worker.py:168`, `app/queue/rate_limiter.py:76-93`, `app/repositories.py:373-385`, `app/repositories.py:703-709`, `app/runtime.py:220-227`, `app/web/forms.py:46-48`.

**Evidence:** A job claimed with `publish_delay_seconds` can sleep uninterruptibly for up to 24 hours without an attempt token or heartbeat. The stale sweep returns jobs after 15 minutes. In an isolated reproduction, a backdated claim was returned by the stale sweep and could be claimed again while the original worker was still waiting.

**Impact:** Same job published twice; shutdown can block on daemon threads holding claimed jobs.

**Condition:** Long configured delay, slow rate limiter, or worker stall.

**Remediation:** Refresh a lease/heartbeat during waits; use `stop_event.wait()` instead of `time.sleep()`; require a claim token for completion; implement long delays via `scheduled_at`; cap configured delay.

---

### SEC-11 — Rate limiter TOCTOU permits exceeding configured limits — **MEDIUM**

**Files:** `app/queue/rate_limiter.py:66-74`, `app/queue/rate_limiter.py:76-93`.

**Evidence:** `delay_until_allowed()` checks under a lock and releases it; `acquire()` later re-locks only to record the slot. With `max_posts=2`, four threads held at a barrier after the check all recorded slots (`RECORDED 4`, `CONFIGURED_MAX 2`). The default of two publisher workers is enough to trigger it.

**Impact:** FloodWait, Telegram rate-limit bans, and spam to destinations.

**Condition:** Concurrent publishers and a configured limit.

**Remediation:** Prune, check, and record in one lock acquisition; re-check after any wait before recording.

---

### SEC-12 — Migration authority conflict and no Alembic stamping — **MEDIUM**

**Files:** `app/runtime.py:64-126`, `app/runtime.py:120-136`, `migrations/versions/c83031523328_initial_schema.py:19-237`, `README.md:75-78`.

**Evidence:** Fresh `alembic upgrade head --sql` in an isolated temp dir produced tables without later additive columns (`publish_attempt_id`, `publish_state`, `name`, `operation`, `match_type`, `priority`, etc.). Runtime startup adds them with raw DDL but does not stamp Alembic history.

**Impact:** Documented upgrade path yields a mismatched schema; `alembic upgrade head` can try to recreate existing tables; `downgrade base` drops data; migration state is not authoritative.

**Condition:** Deployment uses Alembic, or an operator follows README upgrade instructions.

**Remediation:** Choose one migration authority; add proper revisions for additive changes; stamp after `create_all`; add boot-time schema drift checks.

---

### SEC-13 — Sensitive files lack restrictive creation semantics; Windows `chmod` is ineffective — **MEDIUM**

**Files:** `app/config.py:31-32`, `app/config.py:70-85`, `app/telegram/client.py:7-10`, `app/telegram/client.py:47`, `app/telegram/publisher.py:102-103`, `app/logging_config.py:56-58`, `app/queue/publish_journal.py:26-35`, `app/single_instance.py:121`.

**Evidence:** Only `secret.key` attempts `chmod(0o600)`. Session/media/journal/log/DB paths use default creation modes. On Windows, `os.chmod(0o600)` does not produce equivalent NTFS ACLs; inspected ACLs on `.env`, `data/*`, sessions, log, and lock files currently show only `SYSTEM`, `Administrators`, and the owner user with Full control, with no broad `Users`/`Everyone` entries. No reparse points were found. POSIX umask 022 would create these files group/world-readable.

**Impact:** On a shared host or permissive deployment, the Flask signing key, Telethon auth key, copied message content, admin hash, and downloaded media can be read by other local users. The comment claiming restricted session permissions is inaccurate.

**Condition:** Data directory or profile is accessible to other local principals; POSIX default umask is permissive.

**Remediation:** Create directories `0700` and files `0600` on POSIX; apply explicit ACLs on Windows through deployment tooling rather than assuming `chmod`; verify permissions at startup; align documentation; use OS-level encryption for at-rest defense.

---

### SEC-14 — Raw exception text is flashed into signed cookies and HTML — **MEDIUM**

**Files:** `app/web/routes_telegram.py:60`, `app/web/routes_telegram.py:66`, `app/web/routes_telegram.py:90`, `app/web/routes_telegram.py:102`, `app/web/routes_main.py:185`, `app/web/routes_main.py:329`, `app/web/templates/telegram.html:12-14`, `app/web/templates/queue.html:55`, `app/web/templates/logs.html:24`.

**Evidence:** Several handlers call `flash(f"...{exc}")` without redaction. Flask stores flashed text in the signed, base64-encoded session cookie. Template autoescaping prevents XSS but does not prevent disclosure.

**Impact:** Phone numbers, 2FA-related errors, internal paths, proxy/API error strings, and DB-stored error text can be exposed to the browser and persist until the next request.

**Condition:** Telegram/API/DB exception contains sensitive text.

**Remediation:** Show generic messages plus correlation IDs; log sanitized detail; redact `last_error`, job errors, and API error details before rendering.

---

### SEC-15 — Collector treats FloodWait as a routine check failure — **MEDIUM**

**Files:** `app/telegram/collector.py:215-224`, `app/telegram/client.py:287-290`, `app/web/forms.py:36-38`.

**Evidence:** Collector catches resolution exceptions broadly, records a generic error, increments counters, and advances `last_checked_at`. `FloodWaitError` is an `RPCError`, so transient rate limits are treated like completed checks. Minimum monitor interval is only form-enforced at 10 seconds.

**Impact:** Transient rate limits cause missed messages or repeated collisions.

**Condition:** Telegram returns FloodWait during source resolution/collection.

**Remediation:** Catch FloodWait separately; do not advance `last_checked_at`; schedule retry after requested wait with jitter; enforce minimum interval in the service layer.

---

### SEC-16 — Session cookie/lifecycle weaknesses — **LOW**

**Files:** `app/web/__init__.py:38-42`, `app/web/auth.py:47`, `app/web/auth.py:56-61`.

**Evidence:** `SESSION_COOKIE_SECURE=False` is hardcoded. `PERMANENT_SESSION_LIFETIME=12h` is set but `session.permanent` is never set, so the lifetime is not applied. No `session.clear()` before `login_user()`, `session_protection` remains `basic`, and logout is a GET route with no CSRF token.

**Impact:** Cookie exposure over HTTP, no enforced absolute timeout, no session rotation at login, and forced logout via cross-site top-level GET. No privilege escalation from the GET logout itself.

**Condition:** HTTP deployment or cross-site navigation.

**Remediation:** Derive `Secure` from host/TLS config; set `session.permanent=True` and clear/regenerate session on login; use `strong` protection and fresh-login checks for sensitive actions; make logout POST-only with CSRF.

---

### SEC-17 — First-admin setup race — **LOW**

**Files:** `app/web/auth.py:15-34`, `app/web/__init__.py:66-76`, `app/runtime.py:130-131`.

**Evidence:** The zero-admin check and insert occur in different DB sessions without a lock or atomic claim. Two concurrent `POST /setup` requests can both observe zero admins and create different admins.

**Impact:** Multiple first admins on a fresh exposed instance. By design, the first visitor can become admin.

**Condition:** Concurrent setup requests on a fresh install.

**Remediation:** Make setup atomic in one transaction with an admin-count recheck or unique setup-claim sentinel; disable `/setup` when environment bootstrap is configured; restrict initial setup to loopback or a one-time token.

---

### SEC-18 — Missing security response headers — **LOW**

**Files:** `app/web/__init__.py:34-93`.

**Evidence:** No `after_request` hook sets `X-Content-Type-Options`, `X-Frame-Options`/CSP frame ancestors, `Referrer-Policy`, or HSTS.

**Impact:** Clickjacking, MIME sniffing, and referrer leakage defense-in-depth gaps. CSRF and `SameSite=Lax` reduce practical clickjacking impact.

**Condition:** Victim admin visits an attacker-controlled framing/referring page.

**Remediation:** Add `nosniff`, `DENY`/`frame-ancestors 'none'`, `no-referrer`, and a restrictive CSP; set HSTS at TLS terminator.

---

### SEC-19 — No key separation, rotation, or env key strength validation — **LOW**

**Files:** `app/config.py:73-75`, `app/web/__init__.py:36-43`.

**Evidence:** One `SECRET_KEY` signs both Flask sessions and CSRF tokens. No `WTF_CSRF_SECRET_KEY`, no `SECRET_KEY_FALLBACKS`, and no minimum entropy check for an env-provided key.

**Impact:** Rotation invalidates sessions and CSRF together; a weak env key is accepted silently.

**Condition:** Operator supplies a weak key or performs rotation.

**Remediation:** Separate CSRF signing key; support fallback keys during rotation; validate env key length/entropy.

---

### SEC-20 — Publish journal token validation is incomplete — **LOW**

**Files:** `app/queue/publish_journal.py:32-35`, `app/queue/publish_journal.py:46`, `app/single_instance.py:121`.

**Evidence:** `_path()` rejects `/`, `\`, and `..` but not absolute paths, NUL, or control characters. Normal tokens are `uuid4().hex`; no exploit was observed. Journal/lock files use default permissions.

**Impact:** A crafted DB-stored token could attempt out-of-directory access. Requires DB/token control.

**Condition:** Attacker can write a crafted token into the DB.

**Remediation:** Require `re.fullmatch(r"[0-9a-f]{32}", token)`; resolve and assert path containment; restrict journal/lock ACLs.

---

### SEC-21 — Unbounded DB/log retention — **LOW**

**Files:** `app/repositories.py:628-680`, `app/telegram/collector.py:234-248`, `app/models.py:116-141`, `app/models.py:307-340`, `app/logging_config.py:56-57`.

**Evidence:** No TTL pruning exists for terminal jobs, messages, media, reviews, activity, publishing logs, or API errors. Collector can process 10 rounds × 200 messages per source per tick. Log file rotates but DB tables do not.

**Impact:** Disk exhaustion and slow claim queries over long operation.

**Condition:** Continuous mirroring over time.

**Remediation:** Add TTL retention and per-tick budgets; monitor DB size; document retention policy.

---

### SEC-22 — Unpinned/unhashed dependencies and unused direct dependency — **LOW**

**Files:** `requirements.txt:1-11`, `requirements-dev.txt:1-5`.

**Evidence:** Requirements use lower bounds without exact pins or hashes. `pip check` reports no broken requirements. No direct URL installs, suspicious names, or typosquatting indicators found. `cryptography` is installed but not imported by app/test code in the reviewed workspace. CVE status was not checked because no approved offline advisory source or network permission was available.

**Impact:** Build drift and reduced supply-chain integrity. No known CVE claim is made.

**Condition:** Installation from a mutable or compromised index/mirror.

**Remediation:** Pin exact tested versions; generate hash-based locks from an approved source; remove unused `cryptography`; upgrade one package at a time with full regression tests.

---

### SEC-23 — Single-tier admin authorization model — **LOW**

**Files:** `app/models.py:298-305`, `app/web/routes_main.py:306-330`, `app/repositories.py:90-94`, `app/queue/worker.py:140-196`.

**Evidence:** `Admin` has no role/permission field. Any authenticated admin can configure destinations and publish. Telegram admin-right validation exists only in an optional manual test route.

**Impact:** No separation between viewing, configuring, and publishing. Exploitability depends on multiple admins or a compromised admin account.

**Condition:** More than one admin or compromised admin credentials.

**Remediation:** Add roles such as viewer/operator/admin; enforce elevated permissions in web, service, repository, and worker layers; log admin changes with actor identity and redacted values.

---

## 3. Positive controls / verified negatives

- Global CSRF is initialized; no `@csrf.exempt` or production `WTF_CSRF_ENABLED=False` found.
- Jinja autoescaping is active. No `|safe`, `autoescape false`, `Markup(`, `render_template_string`, `innerHTML`, `document.write`, or `eval` sinks were found in app templates/JS.
- SQL access is ORM-based with bound parameters; no request-controlled `text()`/`exec_driver_sql()` found.
- Login open-redirect check rejects values not starting with `/` and values starting with `//`.
- Password hashing uses Werkzeug `scrypt`.
- `data/secret.key` currently has 256-bit `token_hex(32)` shape; no whitespace; good entropy.
- Bot API base URL is HTTPS; httpx certificate verification and hostname checking are enabled; `trust_env=False` prevents ambient proxy use for Bot API.
- `telethon`, `httpx`, and `werkzeug` loggers are forced to `WARNING`.
- `MAX_CONTENT_LENGTH=2 MB`; preview text capped at 20k; regex rules are statically validated against catastrophic backtracking.
- No `pickle`, `eval`, `exec`, or unsafe `yaml.load` found in `app/`.
- Current log/DB scans showed no live bot token, API hash, session string, or secret-key value.
- Current Windows ACLs on inspected sensitive paths contain no broad `Users`, `Authenticated Users`, `Everyone`, or anonymous ACEs.

---

## 4. Unverified observations — not confirmed vulnerabilities

1. **Git history secrets:** no `.git` directory locally; `.gitignore` excludes `.env`, `data/`, `*.db`, `secret.key`. History outside the workspace could not be inspected.
2. **Bot token in httpx exception URL:** token is inherently in the Bot API URL path. Constructed local `httpx` exceptions did not include the URL; no confirmed leak via that path.
3. **Proxy credential leakage through exception text:** proxy variables are unset locally; custom live proxy error content was not tested.
4. **Host-header injection:** no `SERVER_NAME`, trusted-host validation, or `ProxyFix`. Absolute redirects could be hostile behind a permissive proxy; deployment-dependent.
5. **Timing-based username enumeration:** absent users skip `check_password_hash()`. Generic messages are used, but timing was not measured.
6. **Historical secrets in rotated logs/DB:** no rotated logs exist; current DB/log scans were clean.
7. **`SESSION_NAME` path traversal:** requires local env control; no malicious value was tested against a deployment.
8. **PostgreSQL-specific race interleavings:** reasoned from code; no PostgreSQL instance was used locally.
9. **CVE status of installed packages:** deliberately not verified without approved advisory source or network permission.

---

## 5. Existing security-relevant tests and gaps

Existing tests cover: setup and post-setup closure, password mismatch rejection, protected page redirects, generic bad-credential message, login/logout, one CSRF rejection case, `/api/status` JSON 401, stubbed Telegram connect, unsafe regex rejection, and malformed preview entity rejection.

Important caveat: the shared `web_app` test fixture disables CSRF (`tests/conftest.py:142`), so most CRUD tests would pass even if production CSRF were disabled.

Gaps include: brute-force throttling, cookie attributes, POST-only logout/session rotation, security headers, DSN redaction, log formatter redaction, secret leakage via flashes/exceptions, setup race, SSE limits, queue lease/CAS behavior, duplicate-job constraint, rate-limiter concurrency, migration parity, ACL verification, journal token validation, and retention limits.

---

## 6. Remediation priority

1. **Immediate:** SEC-01, SEC-02, SEC-14 — secret redaction across logs, UI, stdout, and flashes.
2. **Immediate:** SEC-03, SEC-04 — in-flight journal safety and FloodWait handling.
3. **High:** SEC-06, SEC-07, SEC-08 — login throttling, cookie hardening, SSE limits.
4. **High:** SEC-09, SEC-10, SEC-11 — duplicate/race/rate-limit correctness.
5. **Medium:** SEC-05, SEC-12, SEC-13, SEC-15 — canonical destination validation, migration authority, file permissions, collector FloodWait.
6. **Defense-in-depth:** SEC-16 through SEC-23.

Items requiring operator action or explicit authorization before change: external secret rotation, NTFS ACL changes on deployed hosts, service restarts, external advisory lookups, and any live Telegram verification.

---

## 7. Audit limitations

This audit did not use live Telegram accounts, did not send messages, did not access external networks, did not reset or edit the main database, and did not print secret values. Reproductions used isolated temporary directories and synthetic values. Passing static/local tests does not prove complete security; live deployment verification remains outstanding.
