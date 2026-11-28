# Telegram Auto Copier Pro — Full Project Audit Report

**Audit date:** 2026-11-28  
**Project root:** `C:\Users\pc\Documents\Default Project\telegram-auto-copier-pro`  
**Audit mode:** Read-only. No source code, database records, Telegram session files, or running processes were changed during this audit. Only this report and `REMAINING_TASKS.md` were created.  
**Evidence sources:** direct source reading, read-only SQLite (`mode=ro`), read-only log inspection, read-only process/port checks, and the previously executed local pytest suite. No live Telegram publishing was executed during the audit phase.

> Secrets policy: tokens, API hashes, passwords, session strings, database credentials and similar values are **not** reproduced in this report. Only variable names, file paths, line numbers, counts, statuses and non-sensitive identifiers are shown.

---

## A. Executive Summary

### A.1 Current stage

The project is **runnable and substantially implemented**, but **not ready for unattended production use**. All 12 requested modules have real backend code and persistence; however, only one module has both automated tests and operational evidence sufficient to be marked fully verified.

The application starts through `run.py`, initializes SQLite via SQLAlchemy `create_all()`, starts a Telethon collector thread, two publisher worker threads, a queue sweeper, and serves the Flask admin panel through Waitress on `127.0.0.1:8000`.

At audit time:

- One `run.py` process owned port 8000 and returned `HTTP 200 OK`.
- A second duplicate `run.py` process was also running. This was **not stopped** because the audit rules forbid process changes.
- Historical logs contain MTProto disconnect warnings and SQLite `database is locked` warnings consistent with duplicate-process/concurrent-writer pressure.
- The current production database contains 12 queue jobs: **10 published** and **2 dead** (`Bad Request: chat not found` from the earlier pre-fix period).
- The full local pytest suite previously completed with **164 passed, 23 warnings**. This verifies mocked/local behavior only; it is not a full live Telegram end-to-end certification.

### A.2 Evidence-based percentage calculation

Counting method (explicit, not estimated):

1. Counting unit = the **12 modules named by the requester**.
2. A module is counted as **🟢 COMPLETE & VERIFIED** only when both exist:
   - automated tests covering its core flow, and
   - operational evidence in DB/log/runtime state for that flow.
3. A module is **🟡 IMPLEMENTED BUT NOT VERIFIED** when code and tests exist but no operational/live verification was performed in this audit.
4. A module is **🟠 PARTIALLY IMPLEMENTED** when a material sub-capability is missing or not actually wired end-to-end.

Observed counts:

| Status | Count | Share of 12 |
|---|---:|---:|
| 🟢 COMPLETE & VERIFIED | 1 | 8.3% |
| 🟡 IMPLEMENTED BUT NOT VERIFIED | 9 | 75.0% |
| 🟠 PARTIALLY IMPLEMENTED | 2 | 16.7% |
| 🔴 NOT IMPLEMENTED | 0 | 0% |
| ⚫ BROKEN | 0 | 0% |
| 🔵 BLOCKED | 0 | 0% |

Derived, explicitly labeled ratios:

- **Verified-complete share = 1 / 12 = 8.3%**
- **Code-present share = 12 / 12 = 100%**
- **Not fully verified share = 11 / 12 = 91.7%**
- **Executed local test pass rate = 164 / 164 = 100%** (23 warnings; mocked/local tests)
- **Historical queue-job success rate = 10 / 12 = 83.3%**; dead-job rate = 2 / 12 = 16.7%

These are different measures and must not be interchanged. “100% code present” does **not** mean “100% verified” or “production ready”.

### A.3 Most important problems

1. **Duplicate publisher processes** are running; audit rules forbade stopping them. This is an operational stability risk and matches historical `database is locked` evidence.
2. **No publish idempotency guard**: if Telegram accepts a message but the DB update fails or the process dies, the sweeper can requeue and republish the same job.
3. **Destination-side `chat not found` is misclassified as source-side unavailability** by the generic fallback matcher, which can hide an invalid destination and cause unnecessary re-upload attempts.
4. **Album re-upload can overwrite local media files** because all album items can resolve to the same download path.
5. **Destination/route-scoped filter rules are stored and shown in the UI but are not evaluated per route** because the pipeline filter context omits `destination_id` and `route_id`.
6. **`queue.max_attempts` in Settings is not applied to newly created jobs**; jobs use the model default.
7. **Review edit clears stored entities**, so edited posts can lose link/mention formatting.
8. **Settings page displays the database URL/DSN**, which may expose embedded credentials to any authenticated admin.
9. **Documentation/runtime mismatch**: README says schema is managed by Alembic; runtime actually uses `Base.metadata.create_all()`.
10. **Live end-to-end verification is incomplete**: no live publishing test was performed during this audit, and earlier live checks covered only specific publishing regressions.

Development note: audit items 5–7 were subsequently addressed by `DEV-T-005`, `DEV-T-006` and `DEV-T-007`; item 8 (T-008) was addressed in the same P1 batch. See Section P.6 for current status.

### A.4 Is the project runnable?

Yes. The entrypoint is valid, dependencies import successfully under the identified Python runtime, HTTP serves successfully, and workers start.

### A.5 Is it ready for real use?

**Not yet.** It is suitable for controlled, supervised use after the P0 items in `REMAINING_TASKS.md` are completed and a permissioned live end-to-end verification is performed.

---

## B. Project Structure

### B.1 Top level

```text
C:\Users\pc\Documents\Default Project\telegram-auto-copier-pro\
├─ .env                       # present; contents deliberately not inspected/reported
├─ .env.example               # configuration template
├─ .gitignore                 # ignores .env, data/, *.db, .venv, caches
├─ alembic.ini
├─ README.md
├─ requirements.txt
├─ requirements-dev.txt
├─ run.py                     # real entrypoint
├─ app\
├─ data\
│  ├─ copier.db
│  ├─ copier.log
│  └─ sessions\                # Telegram session storage; contents not displayed
├─ deploy\
│  └─ telegram-copier.service
├─ migrations\
│  ├─ env.py
│  ├─ script.py.mako
│  └─ versions\
│     └─ c83031523328_initial_schema.py
├─ tests\
├─ .venv\
└─ .pytest_cache\
```

### B.2 Application package

```text
app\
├─ __init__.py
├─ config.py                  # env/.env configuration
├─ db.py                      # SQLAlchemy engine/sessions, SQLite WAL pragmas
├─ events.py                  # in-memory SSE event bus
├─ logging_config.py          # JSON logging + secret-key redaction
├─ models.py                  # 18 ORM tables
├─ repositories.py            # DB access layer, settings defaults
├─ runtime.py                 # wires DB, Telethon, Bot API, workers
├─ processing\
│  ├─ ad_detector.py
│  ├─ duplicates.py
│  ├─ filters.py
│  ├─ pipeline.py
│  └─ text_processor.py
├─ queue\
│  ├─ rate_limiter.py
│  └─ worker.py
├─ telegram\
│  ├─ bot_api.py
│  ├─ chat_ids.py
│  ├─ client.py
│  ├─ collector.py
│  └─ publisher.py
└─ web\
   ├─ __init__.py
   ├─ auth.py
   ├─ events_api.py
   ├─ forms.py
   ├─ routes_config.py
   ├─ routes_main.py
   ├─ routes_telegram.py
   ├─ static\
   └─ templates\
```

### B.3 Entrypoint and runtime wiring

- `run.py:19-58` is the real entrypoint. It:
  - parses `--init-db`, `--no-workers`, `--host`, `--port`;
  - calls `runtime.init_database()` unconditionally (`run.py:31-35`);
  - starts workers unless `--no-workers` (`run.py:36-37`);
  - installs SIGINT/SIGTERM handlers (`run.py:39-44`);
  - serves the Flask app with Waitress using 16 threads (`run.py:46-57`).
- `app/runtime.py:60-70` initializes schema with `Base.metadata.create_all(engine)`, seeds settings, cleans orphan jobs and optionally bootstraps an admin.
- `app/runtime.py:85-124` starts:
  - `TelethonManager` / MTProto loop;
  - one `CollectorWorker` thread;
  - `config.publisher_workers` publisher threads (default 2);
  - one `QueueSweeper` thread.
- Web layer: Flask blueprints registered in `app/web/__init__.py:48-54`, served by Waitress.

### B.4 Configuration and dependencies

- `app/config.py:15-16` loads `.env` via `python-dotenv`.
- Secret-bearing variable **names** are read at `app/config.py:37-51`: `BOT_TOKEN`, `BOT_API_PROXY`, `MT_PROTO_PROXY`, `API_ID`, `API_HASH`, `SESSION_NAME`, plus admin bootstrap variables at `:62-63`.
- Flask `SECRET_KEY` is env-provided or generated once and persisted in `data/secret.key` (`app/config.py:70-85`).
- Runtime dependencies are listed in `requirements.txt:1-11`; dev/test dependencies in `requirements-dev.txt:1-5`.
- Verified with `C:\Users\pc\AppData\Local\Temp\opencode\py313-embed\python.exe`: Python `3.13.5`; all runtime and dev top-level packages import successfully. Nothing was installed during the audit.
- No import or dependency failure was found.

### B.5 Missing essential files

No essential source file is missing. The only notable structural inconsistency is not a missing file but a **strategy mismatch**: Alembic migration files exist and the DB revision matches, but startup does not run `alembic upgrade head`.

---

## C. Module Status Table

Statuses follow the requester-defined legend. “Operational evidence” means DB/log/runtime evidence, not merely a button or template.

| # | Module | Backend evidence | Frontend evidence | DB linkage | Automated tests | Operational evidence | Status | Reason |
|---:|---|---|---|---|---|---|---|---|
| 1 | Dashboard | `routes_main.py:43-68` counts messages/jobs/activity | `dashboard.html` | messages, queue_jobs, activity_log | `test_web.py` login/protected routes | HTTP 200; dashboard counters backed by DB | 🟡 IMPLEMENTED BUT NOT VERIFIED | Code and tests exist; no live browser walkthrough recorded in audit. |
| 2 | Sources | `routes_main.py:81-199` CRUD/test/rescan | `sources.html` | sources, routes, messages | `test_web.py:116-149`, `test_collector.py` | 1 source row; collector logs show message collection | 🟡 IMPLEMENTED BUT NOT VERIFIED | Real MTProto test button exists, but no live source test was executed during audit. |
| 3 | Destinations | `routes_main.py:203-330` CRUD/test | `destinations.html` | destinations, routes, queue_jobs | `test_web.py:149`, `test_destination_resolution.py` | 1 destination row; jobs #9-#12 published to it | 🟡 IMPLEMENTED BUT NOT VERIFIED | Publishing works historically, but destination access test was not clicked in audit. |
| 4 | Routing | `routes_main.py:334-472` CRUD, thresholds, default replacements | `routing.html` | routes, destinations, settings | `test_web.py:170-190`, `test_pipeline.py:137` | 1 route row; job-to-route relation preserved in worker | 🟡 IMPLEMENTED BUT NOT VERIFIED | Core wiring exists; no live UI mutation verified. |
| 5 | Publishing Queue | `routes_main.py:475-556`; `worker.py`; `repositories.py:173-302` | `queue.html` | queue_jobs, publishing_logs, api_errors | `test_queue.py`, `test_publisher.py`, `test_destination_resolution.py` | 12 jobs, retries/dead/published states, requeue activity, IDs `[21]`-`[24]` | 🟢 COMPLETE & VERIFIED | Tests plus DB/log evidence cover claim, retry, complete, dead-letter, requeue and worker publish. |
| 6 | Review Center | `routes_main.py:558-650`; `pipeline.py:270-367` | `review.html` | reviews, messages, queue_jobs | `test_pipeline.py:63-211`, `test_web.py:225-276` | `reviews` table currently empty; no live approval observed | 🟡 IMPLEMENTED BUT NOT VERIFIED | Approve/reject/edit/learn are real, but not operationally exercised in this audit. |
| 7 | Ad Detection | `ad_detector.py:56-225`; `routes_config.py:30-220` | `ads.html` | ad_detections, ad_keywords, domain_lists, username_lists, settings | `test_ad_detector.py` (17 tests) | 18 ad_detections, 34 keywords, 17 domain entries | 🟡 IMPLEMENTED BUT NOT VERIFIED | Scoring engine and UI are real; live rule changes not tested. |
| 8 | Filters | `filters.py:29-104`; `routes_config.py:222-292` | `filters.html` | filter_rules | `test_filters.py` | `filter_rules` table currently empty | 🟡 IMPLEMENTED BUT NOT VERIFIED | Audit snapshot: global/source evaluation works in code/tests; destination/route scopes are not wired into pipeline context. See bug BUG-05. Development note: `DEV-T-005` wires them per route. |
| 9 | Text Replacement | `text_replacement.py`; `text_processor.py`; `worker.py:63-95`; `routes_config.py:317-...` | `replacement.html` | replacement_rules, settings, destinations, routes | `test_text_replacement.py` (9 tests), `test_text_processor.py` (12 tests), `test_publisher.py`, `test_web.py` | 1 legacy rule row exists at audit time | 🟡 IMPLEMENTED BUT NOT VERIFIED | Development note: `DEV-T-017` adds ordered phrase/delete/section rules, four scopes, safe regex, entity-preserving UTF-16 edits and a real before/after preview. No live publish verified. |
| 10 | Telegram Account | `client.py`, `routes_telegram.py:18-104` | `telegram.html` | settings/session file (not table data) | `test_telethon_client.py` (15 tests), `test_web.py:389-416` | Session file persists; logs show both successful auth and later disconnect warnings | 🟡 IMPLEMENTED BUT NOT VERIFIED | Auth/2FA/logout/reconnect code exists; current live health not fully confirmed and no login flow was exercised in audit. |
| 11 | Settings | `routes_config.py:354-401`; `repositories.py:305-330` | `settings.html` | settings | `test_web.py:318` | 10 settings rows | 🟠 PARTIALLY IMPLEMENTED | Most settings persist, but `queue.max_attempts` is ignored by job creation and the DSN is displayed. |
| 12 | Logs | `routes_config.py:405-430`; `logging_config.py:14-27` | `logs.html` | api_errors, publishing_logs, log file | `test_web.py` protected routes | 9 api_errors, 19 publishing_logs, live `copier.log` tail | 🟡 IMPLEMENTED BUT NOT VERIFIED | Log pages and redaction are real; no browser verification in audit. |

No module was classified 🔴 NOT IMPLEMENTED, ⚫ BROKEN, or 🔵 BLOCKED at module level. Specific broken or blocked **sub-capabilities** are listed in sections G-I.

---

## D. Database Audit

### D.1 Storage and engine

- Default DSN is SQLite at `data/copier.db` (`app/config.py:34-35`).
- Engine creation is in `app/db.py:12-16`; SQLite pragmas at `:18-26` enable WAL, foreign keys and a 10-second busy timeout.
- All web requests receive a scoped SQLAlchemy session (`app/web/__init__.py:56-64`).
- Workers use `session_scope()` (`app/db.py:32-43`) with commit/rollback.

No database records were changed during this audit. All DB reads used `file:...?mode=ro`.

### D.2 Tables and current row counts

19 physical tables were observed: 18 ORM tables plus `alembic_version`.

| Table | Rows | Purpose |
|---|---:|---|
| sources | 1 | Monitored source channels |
| destinations | 1 | Publish targets |
| routes | 1 | source → destination mapping |
| messages | 18 | Collected messages |
| media_items | 6 | Per-message media metadata |
| queue_jobs | 12 | Publishing jobs |
| ad_detections | 18 | Detection scores/reasons/decisions |
| reviews | 0 | Manual review decisions |
| ad_keywords | 34 | Keyword rules |
| domain_lists | 17 | Whitelist/blacklist domains |
| username_lists | 0 | Whitelist/blacklist usernames |
| filter_rules | 0 | Content filters |
| replacement_rules | 1 | Identifier replacement rules |
| settings | 10 | Runtime settings |
| admins | 1 | Web administrator |
| api_errors | 9 | Telegram/API error records |
| activity_log | 32 | UI/activity events |
| publishing_logs | 19 | Publish success/error history |
| alembic_version | 1 | Migration revision marker |

### D.3 Relationships and constraints

Key relationships from `app/models.py`:

- `sources.id` → `routes.source_id` (`models.py:106`) and `messages.source_id` (`:125`).
- `destinations.id` → `routes.destination_id` (`:107`) and `queue_jobs.destination_id` (`:169`).
- `messages.id` → `media_items.message_id` (`:154`), `queue_jobs.message_id` (`:167`), `ad_detections.message_id` (`:194`), `reviews.message_id` (`:205`).
- `reviews.queue_job_id` → `queue_jobs.id` with `SET NULL` (`:207`).
- `publishing_logs.queue_job_id` → `queue_jobs.id` with `SET NULL` (`:314`).

Notable uniqueness/index rules:

- `destinations.chat_id` unique (`models.py:86`).
- `routes(source_id, destination_id)` unique (`:103`).
- `messages(source_id, source_message_id)` unique (`:119`).
- `media_items(message_id, position)` unique (`:151`).
- `queue_jobs` has claim index `(status, next_attempt_at, priority)` (`:164`).
- `ad_keywords.keyword`, `admins.username` unique (`:220`, `:284`).
- `domain_lists(domain, list_type)` and `username_lists(username, list_type)` unique (`:228`, `:238`).

Observation: `sources.username` is nullable and **not** database-unique (`models.py:60`); duplicate-source prevention is application-level only.

### D.4 Migration status

- Migration file: `migrations/versions/c83031523328_initial_schema.py`.
- DB `alembic_version` value: `c83031523328`.
- Migration revision matches the single revision file.
- Runtime does **not** call Alembic; it calls `Base.metadata.create_all()` at `app/runtime.py:64`. README states schema is managed by Alembic (`README.md:67-71`). This is a documentation/runtime mismatch (BUG-10).

### D.5 Queue-job snapshot

| Job | Status | Attempts | Error | Published IDs |
|---:|---|---:|---|---|
| 1 | published | 0 | — | `[2]` |
| 2 | dead | 1 | `Bad Request: chat not found` | — |
| 3 | published | 0 | — | `[4]` |
| 4 | dead | 1 | `Bad Request: chat not found` | — |
| 5 | published | 0 | — | `[5]` |
| 6 | published | 0 | — | `[7]` |
| 7 | published | 0 | — | `[8]` |
| 8 | published | 0 | — | `[19]` |
| 9 | published | 3 | — | `[21]` |
| 10 | published | 3 | — | `[22]` |
| 11 | published | 0 | — | `[23]` |
| 12 | published | 0 | — | `[24]` |

### D.6 Secret and session handling

- Telegram session path is derived from `data/sessions/<SESSION_NAME>.session` (`client.py:47`, `:89-91`). Contents were not displayed.
- Login codes, phone numbers and 2FA password remain in memory only (`client.py:7-10`, `:62-64`).
- Logging redacts keys matching `token`, `password`, `api_hash`, `phone_code_hash`, `secret` (`logging_config.py:14-27`).
- Settings are stored as JSON/text in `settings` via `SettingsRepository` (`repositories.py:305-330`).
- Settings page passes `app_config` to the template (`routes_config.py:373`) and the template renders the database URL (`templates/settings.html:43`). See BUG-09.

---

## E. Telegram Integration Audit

### E.1 MTProto / Telethon

Implemented in `app/telegram/client.py`:

- Configuration: `API_ID` / `API_HASH` / `SESSION_NAME` (`config.py:49-51`).
- Dedicated asyncio loop in a daemon thread (`client.py:94-117`).
- Connection state is polled safely across threads (`:70-87`).
- Reconnect uses exponential backoff from 5s to 60s (`:25-26`, `:57`, `:119-...`).
- Fatal RPC errors disable retry until explicit restart (`:59-61`).
- Login: `send_code()` at `:300`, `sign_in()` with optional 2FA at `:310`; `log_out()` at `:337`; `get_me()` at `:343`.
- Source operations: `resolve_peer()` at `:354`, `fetch_messages()` at `:365`, `download_media()` at `:368`, `test_connection()` at `:375`.
- Session persistence across restart is real: Telethon uses the `.session` file; restart logs showed “authorized and authorized” state for the configured account.
- Collector uses Telethon polling (`collector.py:185-248`) with bounded catch-up (`range(10)`, `limit=200`) and dedupe via `uq_source_message`.

Limitations/evidence:

- Historical/current logs contain `Server closed the connection...` and `Cannot send requests while disconnected`; one log line also reported `database is locked` during high-level reconnect handling.
- The stale settings key `telegram.connected` exists only as a default (`repositories.py:327`) and is not what the UI displays; UI uses `runtime.telethon.connection_status` (`routes_telegram.py:32`, `events_api.py:76`).
- No live login/2FA flow was executed during this audit.

Status: **implemented, restart-persistent, but not fully health-verified**.

### E.2 Bot API / publishing bot

Implemented in `app/telegram/bot_api.py`:

- Synchronous `httpx` client on worker threads (`bot_api.py:1-6`).
- Token from env; base URL `https://api.telegram.org`; URL built at `:54-55`.
- `call()` at `:57-102` handles:
  - dropping `None` params (`:60-61`);
  - chat ID normalization for `chat_id` / `from_chat_id` (`:62-71`);
  - multipart JSON encoding of complex fields (`:73-81`);
  - timeouts/network errors (`:84-87`);
  - `ok=false`, `ApiError`, 429 `FloodWaitError` (`:89-101`).
- Methods include `getMe`, `getChat`, `getChatMember`, `sendMessage`, `sendPhoto`, `sendVideo`, `sendDocument`, `sendAudio`, `sendVoice`, `sendVideoNote`, `sendMediaGroup`, `copyMessage`, `copyMessages`, `editMessageCaption`, plus generic `call()` for methods such as `deleteMessage`.
- Destination access check button calls `getChat`, `getMe`, `getChatMember` and verifies administrator/creator status (`routes_main.py:306-330`).

Verified fixes present in current code:

- **Chat ID normalization**: `chat_ids.py:18-51` converts bare usernames and `t.me/...` links to `@username`, leaves numeric `-100...` IDs unchanged, and rejects malformed values. Normalization is enforced at the Bot API boundary (`bot_api.py:65-71`) and in the worker source resolver (`worker.py:45-51`).
- **Multipart entity fix**: complex fields are JSON-encoded before multipart upload (`bot_api.py:74-80`). This resolved the job #9 `TypeError` caused by `caption_entities` dicts.
- **Source-invisible copy fallback**: `publisher.py:108-149` falls back to re-upload when the bot cannot see the source channel.

Operational evidence:

- Jobs #9-#12 published successfully with real Bot API message IDs `[21]`, `[22]`, `[23]`, `[24]`.
- No Bot token or API hash is shown.

Status: **implemented and partially operationally verified**; full per-method live matrix remains unverified.

---

## F. Publishing Pipeline Audit

### F.1 Text diagram

```text
.env / Settings
  │
  ├─ TelethonManager (MTProto thread) ──> CollectorWorker
  │                                        │
  │                                        ├─ extract_content()
  │                                        ├─ Message + MediaItem rows (dedupe)
  │                                        └─ process_collected_message()
  │
  └─ BotApi (httpx) <── PublisherWorker x2 <── QueueJob (pending)
                                              │
Processing chain:
  Message(status=collected)
    → FilterEngine (global/source; route/destination gap)
    → optional cross-source duplicate check
    → AdDetector (score / review / reject)
    → Review row OR QueueJob per active route
    → Review approve/reject/edit (optional)
    → QueueJob(pending)
    → RateLimiter
    → PublishingEngine.publish()
    → copyMessage / copyMessages / sendMessage / send* / sendMediaGroup
    → QueueJob(published) + Message(published) + logs + SSE event
```

### F.2 Stage-by-stage findings

| Stage | Real implementation | Evidence | Notes |
|---|---|---|---|
| Source Channel | `Source` model, collector polling | 1 source row; collector logs | MTProto source resolution is real. |
| Telethon Collector | `collector.py:185-284` | messages=18, media_items=6 | Album grouping uses `media_group_id`; dedupe via unique constraint. |
| Message Processing | `pipeline.py:185-267` | ad_detections=18 | Refuses to reprocess non-`collected` messages (`:190-192`). |
| Filters | `filters.py:29-104` | tests pass; 0 DB rules | Global/source works; destination/route scope not supplied by pipeline. |
| Ad Detection | `ad_detector.py:56-225` | 34 keywords, 17 domain entries | Deterministic scoring; thresholds configurable globally and per route. |
| Review Center | `pipeline.py:270-367` | reviews=0 currently | Approve/reject/edit persist decisions and can create jobs. |
| Queue | `repositories.py:173-302`, `worker.py:96-224` | 12 jobs, logs, requeue evidence | Claim is conditional and thread-safe; idempotency gap remains. |
| Publisher | `publisher.py:296-473` | jobs #9-#12 IDs `[21]`-`[24]` | Copy-first, re-upload fallback; multipart fix verified. |
| Destination | `Destination` row + Bot API | jobs published to configured destination | Destination-side errors were the historical failure cause. |

### F.3 Content-type coverage

| Content | Code path | Local test evidence | Live evidence |
|---|---|---|---|
| Text | `publisher.py:304-323` copyMessage or sendMessage | `test_publisher.py:40-61`, `test_destination_resolution.py:282` | Historical jobs #1/#3 published; no fresh live text test in audit. |
| Photo + caption | `publisher.py:354-389`, `bot_api.py:165-180` | `test_destination_resolution.py:403/422` | Jobs #9/#10 published after multipart fix. |
| Document / video / audio | `publisher.py:208-253`, `bot_api.py:181-260` | `test_destination_resolution.py:133` | No fresh live test for each kind. |
| Album | `publisher.py:424-473`, `255-293` | `test_publisher.py:99-155`, `test_destination_resolution.py:164/333/366` | No live album re-upload verification; filename collision bug open. |
| Caption links / usernames | `text_processor.py:43-89`, `100-160` | `test_text_processor.py` all pass | Job #9 mention entity fixed and published. |
| Persian / Unicode | UTF-16 offset conversion in `text_processor.py` | `test_text_processor.py:97` (`persian_rtl_text_survives`) | Persian caption published in job #9. |
| Duplicate prevention | `collector.py:252-253`, unique constraint; optional cross-source hash | `test_collector.py:75`, `test_pipeline.py:170` | No duplicate rows observed in current counts. |

### F.4 Chat-not-found investigation

Historical failed jobs #2 and #4 both ended `dead` with `Bad Request: chat not found`.

Evidence-based root cause from the earlier pre-fix period:

- Source usernames were stored without `@` for MTProto (`Source.username` convention).
- Bot API requires public usernames in `chat_id` / `from_chat_id` as `@name`.
- A bare source username could be passed as `from_chat_id`, producing `chat not found`.
- Current code fixes this in two places:
  - `chat_ids.py:18-51` normalization;
  - `bot_api.py:65-71` boundary normalization for every method;
  - `worker.py:45-51` source chat ID construction.

Current residual issue:

- `publisher.py:108-128` treats any 400 whose description contains `chat not found` as a **source-side** copy failure and falls back to re-upload.
- That same description can also mean the **destination** is invalid. The fallback then retries against the same bad destination and obscures the true classification.
- This is BUG-01; no fix was applied during audit.

Status of the original historical bug: **fixed in current code and verified by tests/jobs #9-#12**.  
Status of the residual classifier bug at audit time: **open**. Development status after this audit: **addressed and tested** in `DEV-T-003`; see Section P.

---

## G. Known Bugs

Severity: P0 critical, P1 very important, P2 important, P3 improvement.

| ID | Title | Severity | File / line | Cause / evidence | Impact |
|---|---|---|---|---|---|
| BUG-01 | Destination `chat not found` misclassified as source fallback | **P0** | `app/telegram/publisher.py:108-128`, `:130-149` | Generic hint list includes `chat not found`; `_try_copy` falls back without distinguishing destination failure. Historical jobs #2/#4 show the error text. | Invalid destination is masked, extra re-upload attempts occur, operator sees misleading fallback logs. |
| BUG-02 | No publish idempotency / duplicate-publish window | **P0** | `app/queue/worker.py:143-168`; `app/repositories.py:244-253`, `:297-302` | Telegram send succeeds before DB `complete()`. Crash/DB failure leaves job `processing`; sweeper requeues after 15 min. No idempotency key is sent to Bot API. | Same post can be published twice. |
| BUG-03 | Album re-upload filename collision | **P0** | `app/telegram/publisher.py:179-205`, `:255-293` | `_download()` builds path from `target.message.source_message_id` and `media.get('position', 0)`; `_media_items()` does not include `position`; album items can all resolve to `job-media-<id>-0.*`. | Album items can overwrite each other locally, causing wrong/missing media in re-upload fallback. |
| BUG-04 | Duplicate app processes | **P0** | Runtime evidence: PID `5236`, PID `7300`; port owned by `5236` | Two `run.py` processes observed. Logs contain SQLite `database is locked` during reconnect handling. | Concurrent workers/writers, duplicate collections, DB lock warnings, unpredictable shutdown. |
| BUG-05 | Destination/route filter scopes are inert | **P1** | `app/processing/pipeline.py:67-75`, `:197-198`; `app/processing/filters.py:46-55`; `app/web/forms.py:89-92` | `_filter_context()` sets `destination_id=None`, `route_id=None`; filtering runs once before routes are iterated. UI allows destination/route scopes, but they never match. | Operators believe per-destination/per-route filters work; they do not. |
| BUG-06 | `queue.max_attempts` setting ignored | **P1** | `app/repositories.py:323`; `app/models.py:173`; `app/processing/pipeline.py:138-145`; `app/web/routes_config.py:395` | UI saves the setting, but new jobs use the model default `5`; `fail()` only overrides for fatal API errors. | Retry policy shown in UI does not control behavior. |
| BUG-07 | Review edit clears message entities | **P1** | `app/processing/pipeline.py:333-337` | Edited review sets `message.entities_json = "[]"` and re-analyzes without passing stored entities. | Links, mentions and formatting can be lost after an edited approval. |
| BUG-08 | Possible duplicate Review rows / job fan-out after edited approval | **P1** | `app/processing/pipeline.py:127-136`, `:318-367` | `approve_review_with_edit()` calls `_create_jobs()`, which can add another `Review(decision="pending")` if route thresholds return `review`, while the original review is marked `edited`. | Multiple pending reviews for one message; duplicate/confusing job creation. |
| BUG-09 | Database DSN rendered in settings page | **P1** | `app/web/templates/settings.html:43`; `app/web/routes_config.py:373` | `app_config.database_url` is passed directly to the template. | Any authenticated admin can see the DSN; if credentials are embedded in `DATABASE_URL`, they leak into HTML. |
| BUG-10 | Docs say Alembic manages schema; runtime uses `create_all()` | **P2** | `README.md:67-71`; `app/runtime.py:60-70` | No `alembic upgrade head` call at startup. | Fresh installs and upgrades can drift from documented procedure. |
| BUG-11 | Stale `telegram.connected` settings key | **P2** | `app/repositories.py:327` | Default is seeded but never updated; UI reads runtime state instead. | Misleading diagnostics for anyone inspecting settings directly. |
| BUG-12 | MTProto reconnect instability under concurrent load | **P2** | Logs: `Cannot send requests while disconnected`, `database is locked`; `app/telegram/client.py:167-...` | Combined disconnect and duplicate-process/DB-writer pressure. | Source monitoring can pause; collection may be delayed. |
| BUG-13 | Source username not unique at DB level | **P3** | `app/models.py:56-77` | No unique constraint on `sources.username`; duplicate prevention is application-level only. | Race or direct DB insert can create duplicate monitored sources. |

### Development status of P0 bugs (after the read-only audit)

| ID | Development task | Status | Evidence |
|---|---|---|---|
| BUG-01 | T-003 / `DEV-T-003` | `Tested` — destination probed with `getChat`; invalid destination dead-lettered with no re-upload. | Section P.2; `tests/test_destination_resolution.py`. |
| BUG-02 | T-002 / `DEV-T-002` | `Tested` — best-effort attempt journal + restart recovery; **not** an exactly-once guarantee. | Section P.4; `tests/test_publish_idempotency.py`. |
| BUG-03 | T-004 / `DEV-T-004` | `Tested` — unique album paths, correct extensions, cleanup on partial failure. | Section P.3; `tests/test_destination_resolution.py`. |
| BUG-04 | T-001 / `DEV-T-001` | `Tested`, not `Verified` — duplicate-start guard implemented; one-hour supervision incomplete. | Section O; `tests/test_single_instance.py`. |

The table above records post-audit development; the Known Bugs table remains the original audit snapshot.

### Development status of P1 bugs (after the read-only audit)

| ID | Development task | Status | Evidence |
|---|---|---|---|
| BUG-05 | T-005 / `DEV-T-005` | `Tested` — destination/route scopes evaluated per route; global/source behavior unchanged. | `tests/test_route_filters.py`; changelog P1 section. |
| BUG-06 | T-006 / `DEV-T-006` | `Tested` — configured limit applied to new jobs; fatal vs temporary retry semantics enforced. | `tests/test_max_attempts.py`; `tests/test_queue.py`. |
| BUG-07 | T-007 / `DEV-T-007` | `Tested` — validated UTF-16 entity remapping after edit; URL/mention/text_link and publish payload covered. | `tests/test_review_entities.py`. |
| BUG-08 | T-008 / `DEV-T-008` | `Tested` — one pending review per message, one job per route, no repeat approval fan-out. | `tests/test_review_duplicates.py`. |

### Resolved historical bugs present as fixed in current code

| Issue | Current fix evidence | Verification |
|---|---|---|
| Bare source username as `from_chat_id` → `chat not found` | `chat_ids.py:18-51`, `bot_api.py:65-71`, `worker.py:45-51` | `test_destination_resolution.py:83-244`; jobs #9-#12 published |
| Bot cannot see source channel | `publisher.py:108-149` fallback | `test_destination_resolution.py:282-364`; job #9 log shows fallback then success |
| Multipart `caption_entities` dict `TypeError` | `bot_api.py:74-80` JSON encoding | `test_destination_resolution.py:403/422`; jobs #9/#10 published with IDs `[21]`/`[22]` |
| Media upload path/format issues | `publisher.py:208-253`, `bot_api.py:165-260`, `303-324` | `test_destination_resolution.py:133/164/366`; full suite passed |

---

## H. Missing Features

No complete module is absent. The following **sub-capabilities** are missing:

1. **Idempotent publishing**: no Bot API idempotency key; duplicate publish window remains (BUG-02). Development note: `DEV-T-002` adds a best-effort local attempt journal and recovery, but does not make publishing exactly-once.
2. **Arbitrary text replacement / deletion rules**: originally absent; `DEV-T-017` adds an additive rule engine for phrase replace/delete, section deletion, priority order, four scopes and statically validated regex while preserving legacy identifier rows.
3. **Effective destination/route filters**: originally inert (BUG-05). Development note: `DEV-T-005` evaluates them per route; global/source rules remain message-level.
4. **Runtime-enforced retry setting**: originally stored but not applied (BUG-06). Development note: `DEV-T-006` applies it to new jobs and enforces fatal/temporary retry semantics.
5. **Entity-preserving review edit**: originally cleared entities (BUG-07). Development note: `DEV-T-007` validates and re-anchors entities in UTF-16 offsets after an edit.
6. **Automated live end-to-end publishing verification**: no permissioned, repeatable live matrix for text/photo/video/document/album/filter/review paths.
7. **Aligned migration workflow**: no runtime Alembic upgrade path despite docs and migration files.
8. **Single-instance enforcement**: no lock or check existed at audit time (BUG-04). Development note: `DEV-T-001` adds an OS-held lock and port preflight; operational supervision is still incomplete.
9. **Browser-level automated UI tests**: Playwright is listed in dev requirements; no Playwright test files were found.

---

## I. Incomplete Features

| Feature | What works | What is incomplete |
|---|---|---|
| Filters | Global/source keyword, length, media, URL, username rules | Destination/route scopes are stored but never evaluated. |
| Text Replacement | `@name` / `t.me/...` identifier replacement, UTF-16-safe entities, footer, global/route scope | Originally no arbitrary phrase replacement, regex replacement or section deletion. Development note: `DEV-T-017` implements these, adds source/destination scopes, priority ordering and preview; live verification is still pending. |
| Settings | Strategy, rate limit, dedupe, publishing enable/disable, footer, thresholds persist | `queue.max_attempts` ignored; DSN exposed. |
| Review Center | Approve, reject, edit, learn rule; decisions persisted | Edit drops entities; edited re-approval can duplicate review rows/jobs. |
| Albums | `copyMessages` and `sendMediaGroup` implemented | Audit found a re-upload filename collision; `DEV-T-004` fixes it in code and tests, but no live album verification has been done. |
| Telegram Account | Auth, 2FA, logout, reconnect, session persistence | Reconnect reliability under duplicate-process/DB-lock pressure unresolved. |
| Documentation | README covers install/run/config/test/deploy | Migration strategy contradicts runtime. |
| Logs | API errors, publishing logs, log tail, redaction | No browser-verified walkthrough in audit; no retention policy implemented. |

---

## J. Testing Report

### J.1 Inventory

11 test files were found:

```text
tests/conftest.py
tests/test_ad_detector.py
tests/test_collector.py
tests/test_destination_resolution.py
tests/test_filters.py
tests/test_pipeline.py
tests/test_publisher.py
tests/test_queue.py
tests/test_telethon_client.py
tests/test_text_processor.py
tests/test_web.py
```

`grep` found **132 named `def test_` functions**. After parametrization, pytest collected **164 cases**.

### J.2 Executed result

Previously executed with the identified Python runtime:

```text
python -m pytest tests -q
164 passed, 23 warnings in 115.26s
```

Warnings are `RuntimeWarning: coroutine ... was never awaited` from fake-client test doubles in `test_telethon_client.py`. They are test-double warnings, not a production import failure.

### J.3 Coverage by area

| Area | Test file(s) | Nature |
|---|---|---|
| Ad detection | `test_ad_detector.py` | Unit tests with synthetic text/entities/buttons |
| Filters | `test_filters.py` | Unit tests with synthetic rules/context |
| Text processing | `test_text_processor.py` | Unit tests, Unicode/UTF-16, Persian, footer |
| Pipeline/review | `test_pipeline.py` | DB fixture integration; temp DB, not main DB |
| Queue | `test_queue.py` | DB fixture integration + limiter unit tests |
| Publisher | `test_publisher.py`, `test_destination_resolution.py` | `respx` mocked Bot API + fake Telethon |
| Collector | `test_collector.py` | Fake Telethon messages + DB fixture |
| Telethon client | `test_telethon_client.py` | Fake client/monkeypatch; no live MTProto |
| Web | `test_web.py` | Flask test client, CSRF, CRUD, login, settings |

### J.4 Limitations

- Tests are predominantly mocked/local. They do **not** prove real Telegram delivery.
- No live publishing test was executed during this audit.
- No test DB was created on or against the main DB; fixtures use temporary DB state.
- A live diagnostic photo with the job #9 entity shape was executed **before** the audit phase and the diagnostic message was deleted. It was not repeated during the audit.
- No browser automation test exists.
- Live matrix still needed: text, photo, video, document, album, caption links/usernames, Persian text, filter rejection, review approval and retry/dead-letter behavior.

---

## K. Security & Stability

### K.1 Security controls observed

- Flask-Login protects all non-setup routes (`app/web/__init__.py:17-31`, `:45`).
- Flask-WTF CSRF protection is enabled (`app/web/__init__.py:8`, `:18`, `:46`), and templates include CSRF tokens for POST forms.
- Session cookie flags: `HTTPONLY=True`, `SameSite=Lax`, `Secure=False` with a comment to enable behind HTTPS (`app/web/__init__.py:36-43`).
- `SECRET_KEY` is environment-provided or generated once into `data/secret.key` with a chmod attempt (`config.py:70-85`).
- Password hashing uses Werkzeug (`auth.py:6`, `:25-28`, `:44-45`).
- Logging redacts common secret keys (`logging_config.py:14-27`).
- API errors are truncated before logging (`worker.py:226-251`).
- Bot API calls normalize chat IDs before sending (`bot_api.py:65-71`).

### K.2 Security findings

- DSN display in settings (BUG-09) is the only direct secret-adjacent exposure found. No token/hash/password value was observed in templates or logs.
- `SESSION_COOKIE_SECURE=False` is acceptable for local HTTP but must be enabled behind HTTPS.
- `os.chmod(key_file, 0o600)` may not produce POSIX-equivalent ACL restrictions on Windows; verify ACLs during hardening (task T-016).
- Logs page renders the last 100 lines of `copier.log`; redaction exists, but log content should still be treated as sensitive operational data.

### K.3 Stability findings

- Duplicate `run.py` processes are active; port 8000 is owned by PID `5236`, PID `7300` is also running.
- SQLite WAL and `busy_timeout=10000` mitigate but do not eliminate write contention.
- Queue claim is thread-safe via conditional update (`repositories.py:190-222`), but cross-process duplicate publishing after a crash remains possible (BUG-02).
- Sweeper requeues jobs stuck in `processing` for 15 minutes (`worker.py:254-268`, `repositories.py:297-302`).
- Rate limiting is re-read from settings on every acquire and applies global plus per-destination limits (`rate_limiter.py:30-93`).
- MTProto reconnect has backoff but has produced disconnect/`database is locked` warnings under current operating conditions.

---

## L. Remaining Tasks

Full task cards are also saved in `REMAINING_TASKS.md`. Summary:

| Task ID | Title | Priority | Complexity | Dependencies |
|---|---|---|---|---|
| T-001 | Enforce single application instance / clean duplicate processes | P0 | Low | — |
| T-002 | Add publish idempotency and safe crash-recovery semantics | P0 | High | T-001 |
| T-003 | Correct chat-not-found failure classification | P0 | Medium | — |
| T-004 | Fix album re-upload filename collision | P0 | Medium | — |
| T-005 | Wire destination/route filter scopes into the pipeline | P1 | Medium | — |
| T-006 | Make `queue.max_attempts` effective | P1 | Low | — |
| T-007 | Preserve/recompute entities after review edit | P1 | Medium | — |
| T-008 | Prevent duplicate Review rows and job fan-out after edited approval | P1 | Medium | T-007 |
| T-009 | Remove DSN from settings UI | P1 | Low | — |
| T-010 | Align migration docs with runtime schema strategy | P2 | Medium | — |
| T-011 | Permissioned live end-to-end verification matrix | P2 | Medium | T-001-T-004 |
| T-012 | Browser-level verification of all 12 modules | P2 | Medium | T-011 |
| T-013 | Harden MTProto reconnect / DB contention behavior | P2 | High | T-001 |
| T-014 | Add Playwright UI regression tests | P3 | Medium | T-012 |
| T-015 | Targeted code-quality refactor of long publisher/worker paths | P3 | Medium | T-002-T-008 |
| T-016 | Verify Windows secret/session file ACLs | P2 | Low | — |
| T-017 | Complete text replacement engine and preview | P1 | High | T-007 |

Detailed acceptance criteria for each task are in `REMAINING_TASKS.md`.

---

## M. Recommended Development Roadmap

### Phase 0 — Stabilize operations (before code changes)

1. Resolve duplicate processes (T-001) only after explicit user permission to stop/start processes.
2. Confirm one listener on port 8000 and no further `database is locked` warnings.
3. Freeze behavior; do not change DB records manually.

### Phase 1 — P0 correctness

1. T-002 idempotency and crash-safe completion.
2. T-003 failure classification.
3. T-004 album media path uniqueness.
4. Re-run full local suite; require no regressions.

Exit criterion: no known path can publish the same job twice or silently misclassify a destination failure.

### Phase 2 — P1 feature integrity

1. T-005 filter scopes.
2. T-006 retry setting.
3. T-007 + T-008 review edit integrity.
4. T-017 text replacement engine and preview.
5. T-009 DSN redaction.

Exit criterion: UI settings and rules match actual runtime behavior.

### Phase 3 — Verification and documentation

1. T-010 migration/runtime alignment.
2. T-011 permissioned live E2E matrix.
3. T-012 browser verification of all modules.
4. T-013 reconnect hardening and T-016 ACL verification.

Exit criterion: statuses can be upgraded from 🟡/🟠 to 🟢 with recorded evidence.

### Phase 4 — Quality and automation

1. T-014 Playwright UI regression tests.
2. T-015 targeted refactor.
3. Add retention/monitoring for logs and API errors.

---

## N. Final Recommendation

1. **First task:** T-001 — resolve the duplicate `run.py` processes, because every other stability conclusion depends on a single known runtime instance. This requires explicit permission to touch processes; the audit did not do it.

2. **What blocks further development:**  
   - No confirmed single-instance runtime.  
   - No idempotency guard.  
   - Destination/source failure classification is ambiguous.  
   - Album fallback has a concrete file-collision defect.  
   - Live E2E verification is not available without user permission.

3. **What must not be touched casually:**  
   - `data/copier.db` records and schema outside reviewed migrations.  
   - Telegram session files under `data/sessions`.  
   - `.env` secret values.  
   - Current queue rows #1-#12; historical evidence should be preserved until the new tests are in place.

4. **Needed for the next phase:**  
   - Explicit permission to stop/start the app process for single-instance cleanup.  
   - Explicit permission for a controlled live publishing matrix, with a designated test destination and a deletion/cleanup plan.  
   - Confirmation of whether Alembic or `create_all()` is the intended schema authority.  
   - A browser/testing account for UI verification.

**End of original read-only audit report. No development task was executed during the audit phase.**

---

## O. Development Update — T-001 Runtime Stabilization (2026-11-28)

**Task status:** `Tested` (not `Verified`: stopping the pre-existing processes and a one-hour supervised run require explicit user permission).  
**Development version:** `DEV-T-001`.  
**Backup before changes:** `C:\Users\pc\AppData\Local\Temp\opencode\backups\telegram-auto-copier-pro-T-001-20261128-145854` (source, tests, docs, `.env`, DB and session files copied; no secret values printed). Git is not installed in this environment, so this filesystem backup was used.

### O.1 Runtime evidence collected before code changes

- `run.py` processes identified:
  - PID `5236`, parent `9928` (PowerShell), started `2026-11-28 12:31:14`, command `python run.py`.
  - PID `7300`, parent `14748` (cmd), started `2026-11-28 12:38:19`, command `python run.py`.
- `netstat -ano -p tcp` showed **two LISTENING sockets** on `127.0.0.1:8000`, owned by PID `5236` and PID `7300`. `Get-NetTCPConnection -LocalPort 8000` showed only one of them at a time, so `netstat` was used as the authoritative port-owner check.
- Root cause of the dual listener: Windows address reuse permits two `bind()` calls when both sockets set `SO_REUSEADDR`; Waitress can therefore allow two `run.py` processes to share `127.0.0.1:8000`. Neither process was stopped.
- Log-window summary (last 20,000 JSON lines): 19 `collector worker started`, 19 `Serving on`, 60 `shutting down workers`, 38 `shutdown complete`, 32 `database is locked` events (including 15 collector and 5 Telethon connection failures). Both PIDs appear in recent logs; PID `5236` continued to log repeated `Cannot send requests while disconnected` warnings.
- SQLite read-only PRAGMAs: `journal_mode=wal`, `busy_timeout=5000` observed on a fresh read-only connection (engine startup requests `10000`), `foreign_keys=0` on that read-only connection (engine startup requests `ON`). No DB file, row, WAL, SHM, session or `.env` value was changed or deleted.

### O.2 Changes made

- Added `app/single_instance.py`: cross-platform OS byte lock file in `DATA_DIR`, owner PID metadata, clear duplicate-start exception and exclusive web-port preflight.
- Updated `run.py`: acquires the lock and checks the port **before** logging, DB init, Telegram clients or workers; duplicate start exits `2`; occupied port exits `3`; lock is always released in `finally`.
- Updated `app/runtime.py`: `start_workers()` is idempotent; `stop()` is idempotent, wakes the collector, stops Telethon, joins all workers with a shared 15-second deadline, and logs any overdue daemon worker instead of silently leaving it unnoticed.
- Added `tests/test_single_instance.py` with five regression tests.
- Updated `README.md` and `deploy/telegram-copier.service` to document the single-runtime rule and Windows/Linux operational checks.

### O.3 Verification

- Targeted suite: `5 passed`.
- Full local suite after changes: `169 passed, 23 warnings` (`python -m pytest tests/ -q`), up from the `164 passed, 23 warnings` baseline because of the five new tests.
- The lock test verifies: first process acquires; second simultaneous process exits `3` with `already running` and owner PID; after terminating the first process (simulated crash/kill) a third process can acquire the lock; the lock file is not deleted.
- Port test verifies an existing listener is rejected and the port becomes available after the listener closes.
- No live Telegram message was sent and no running process was stopped or restarted.

### O.4 Remaining operational blockers

- PID `5236` and PID `7300` were still running at the end of this task. They predate the lock implementation, so they must be stopped by the user/operator before the current runtime can be considered single-instance. The assistant did not stop them.
- The one-hour supervised run required by acceptance criterion 4 was not started because it would require process control and live runtime observation beyond the granted task scope.
- Historical `database is locked` events remain in the log as evidence; no claim is made that contention is resolved until a single supervised runtime has been observed.

**Follow-up (recorded during the P0 publishing work):** with explicit user authorization the two pre-existing `run.py` processes were stopped and duplicate-start rejection was observed (exit `2`, one port listener). Two accidentally overlapping supervisor runs were terminated before completing an uninterrupted hour, so the evidence file is incomplete and T-001 remains `Tested`, not `Verified`. `queue.publishing_enabled` was restored to `true`; publishing was disabled during supervision, so no live Telegram message was sent.

---

## P. Development Update — P0 Publishing Core (2026-11-28)

**Scope:** only T-003, T-004 and T-002 were implemented, after separate analyses and in dependency-safe order T-003 → T-004 → T-002.  
**Status:** all three are `Tested`; none is `Verified` against live Telegram.  
**Pre-change backup:** `C:\Users\pc\AppData\Local\Temp\opencode\backups\telegram-auto-copier-pro-pre-p0-publishing-20261128-153808`. Git is unavailable, so a filesystem backup (source, docs, tests, DB and session files) was used; no secret value was printed.  
**Detailed record:** `DEVELOPMENT_CHANGELOG.md`, entries `DEV-T-003`, `DEV-T-004`, `DEV-T-002`.

### P.1 Verification method

- All Telegram Bot API calls were mocked with `respx`; album tests used a fake Telethon downloader; DB tests used temporary databases, never the main DB.
- No live Telegram message was sent. No DB reset, no manual edit of historical queue rows, no session/token disclosure.
- `py_compile` passed for every changed application module.
- Targeted runs: `59 passed` after T-003, `61 passed` after T-004 (`test_destination_resolution.py` + `test_publisher.py`), `7 passed` for T-002 idempotency and web confirmation tests.
- Final full suite: `181 passed, 24 warnings in 126.85s` (audit baseline `164 passed, 23 warnings`).
- The additive migration was exercised on a **copy** at `C:\Users\pc\AppData\Local\Temp\opencode\copier-schema-test.db`: all five new `queue_jobs` columns appeared and historical statuses were unchanged (`10 published`, `2 dead`).

### P.2 BUG-01 → T-003 (`DEV-T-003`)

Ambiguous `Bad Request: chat not found` was previously classified as source-side and triggered a re-upload. `app/telegram/publisher.py` now limits source hints to explicit source errors, probes the configured destination with read-only `getChat` for the ambiguous case, and raises `DestinationUnavailableError` when the destination is invalid. `app/queue/worker.py` dead-letters that case as `error_type=destination_unavailable` with no send attempt. Logs include Job ID, Route ID, Destination ID and API method; the fallback path logs `error_type=source_unavailable`. Two new mocked tests pin both branches.

### P.3 BUG-03 → T-004 (`DEV-T-004`)

`_media_items()` now retains `position` and the DB message ID in sorted order. Downloads use unique paths (message ID + position + UUID) with kind-appropriate extensions, including a validated `file_name` suffix for documents. Paths are registered before opening, partial downloads are deleted on failure, and `finally` cleans up every downloaded file on success or failure. Two new mocked tests verify a three-file album (photo, video, PDF), distinct/ordered attachments, caption text and no send when one download fails.

### P.4 BUG-02 → T-002 (`DEV-T-002`)

The worker now commits an attempt token before the Telegram call, writes returned message IDs to an fsynced disk journal before the DB commit, and distinguishes uncertain network/timeout errors from definitive failures. Startup and sweeper recovery confirm journaled sends without republishing or move unrecorded in-flight jobs to `needs_confirm` for manual confirm/reject in the Queue panel. Stale-claim requeue is limited to jobs with no attempt token. Five additive `QueueJob` columns plus an idempotent runtime migration support existing databases. `README.md` states the limitation explicitly.

### P.5 Remaining issues

1. **No exactly-once guarantee.** This is best-effort duplicate-publish protection only: the Telegram Bot API cannot participate in a local DB transaction, and a crash before any result is recorded still requires operator confirmation.
2. No live Telegram verification was authorized; the audit's live matrix (text/photo/video/document/album/filters/review) is still outstanding.
3. T-001 remains `Tested`, not `Verified`: supervision evidence is incomplete after the interrupted parallel runs.
4. BUG-05 through BUG-08 were subsequently addressed in the P1 batch below. BUG-09 through BUG-13 remain open as recorded in Section G.
5. Git is unavailable; all development changes are uncommitted and exist only in the workspace and the filesystem backups.
6. Test warnings are pre-existing async-mock `RuntimeWarning`s and dependency deprecations, not failures introduced by these tasks.

**End of development updates for the P0 publishing core.**

### P.6 BUG-05..BUG-08 → T-005..T-008 (P1 feature batch)

Per-route filtering now runs inside `_create_jobs()` with `include_global=False`, so destination/route rules skip only their own route while global/source rules stay message-level. New jobs read `queue.max_attempts` from settings (clamped 1..20); fatal worker errors dead-letter via `fail(fatal=True)` without rewriting stored job policies, and temporary errors retry up to that limit. Review edits validate and re-anchor entities through UTF-16 ↔ code-point conversion, dropping anchors that no longer exist and safely recovering URLs/mentions. Job creation is reconciled to one row per `(message_id, route_id)`, and approve/edit/reject flows resolve stale pending reviews so one message cannot appear twice in Review Center.

Independent coverage: `tests/test_route_filters.py` (6), `tests/test_max_attempts.py` (6), `tests/test_review_entities.py` (4), `tests/test_review_duplicates.py` (5), plus the updated fatal case in `tests/test_queue.py`. Final full suite: `202 passed, 24 warnings in 140.65s`. All four tasks are `Tested`, not `Verified`; no live Telegram action was performed. Pre-change backup: `C:\Users\pc\AppData\Local\Temp\opencode\backups\telegram-auto-copier-pro-pre-p1-features-20261128-160232`.

**End of P1 development updates.**

### P.7 T-017 — Text Replacement Completion

The legacy identifier path remains unchanged for old rows: migration adds new columns without deleting rows and defaults `match_type` to `identifier`. `apply_text_rules()` now runs active rules in `(priority, id)` order for a publish context, re-anchors UTF-16 entities after every edit, and safely recovers URLs/mentions. New operations are phrase replace, phrase delete and delimited section delete; scopes are global/source/destination/route. Regex support is optional and statically constrained because neither `regex` nor `re2` is installed: no backreferences, lookarounds, inline flags, nested quantified groups, repeated quantifiers or bounded repeats above 100 are accepted.

The Text Replacement page now edits all rule fields and runs a real preview through the same engine, showing before/after text, applied rules, warnings and output entities. `build_processed_text()` uses this engine before footer appending and records rule outcomes in publish logs.

Independent coverage: `tests/test_text_replacement.py` (9 tests) plus worker and web regressions in `tests/test_publisher.py` and `tests/test_web.py`. Final full suite: `218 passed, 65 warnings in 154.45s`. Status is `Tested`, not `Verified`; no live Telegram action was performed. Pre-change backup: `C:\Users\pc\AppData\Local\Temp\opencode\backups\telegram-auto-copier-pro-pre-text-replacement-20261128-162500`.

**End of text replacement development update.**
