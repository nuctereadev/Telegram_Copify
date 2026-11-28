# Telegram Auto Copier Pro — Remaining Tasks

Generated from the read-only audit in `PROJECT_AUDIT_REPORT.md`.

**Audit rule reminder:** these are proposed tasks only. None was executed during the audit phase. Do not start development until the user gives explicit instruction.

## Priority legend

- **P0 — Critical:** stability/correctness risk; do first.
- **P1 — Very important:** real feature or setting does not behave as presented.
- **P2 — Important:** verification, documentation or hardening gap.
- **P3 — Improvement:** quality, automation and maintainability.

## Complexity legend

- **Low:** small, isolated change with existing patterns.
- **Medium:** multiple files or state transitions; needs targeted tests.
- **High:** concurrency, persistence or live-integration semantics; needs careful design and verification.

---

## T-001 — Enforce single application instance / clean duplicate processes

- **Priority:** P0
- **Complexity:** Low
- **Task type:** Operations / stability
- **Status:** Tested — implementation and local regression tests pass. The two pre-existing processes were stopped with explicit user authorization, but the one-hour supervised run was interrupted by duplicate supervisor launches; `queue.publishing_enabled` was restored to `true`. Not marked `Verified`.
- **Development version:** `DEV-T-001` (2026-11-28)
- **Description:** At audit time two `run.py` processes were running: PID `5236` and PID `7300`. Establish one authoritative runtime instance and prevent accidental duplicate starts. This task requires explicit permission to stop/start processes; the audit itself did not touch them.
- **Why needed:** Historical logs contain SQLite `database is locked` during Telethon reconnect; duplicate processes mean duplicate workers, duplicate collectors and ambiguous shutdown state.
- **Files / modules:** `run.py`, `app/runtime.py`, `deploy/telegram-copier.service`, process supervisor/service configuration.
- **Dependencies:** None. This should be first.
- **Acceptance criteria:**
  1. Only one `run.py` process exists after startup.
  2. Exactly one process listens on `127.0.0.1:8000`.
  3. Startup either fails clearly or detects an existing instance instead of silently starting a second one.
  4. A one-hour supervised run shows no new `database is locked` warnings attributable to duplicate processes.
  5. Evidence (process list + port owner + log excerpt) is recorded.

**Implementation note:** `run.py` now takes an OS-held byte lock in `DATA_DIR/copier-instance.lock` before any DB/worker startup and performs an exclusive bind preflight for the web host/port. `app/runtime.py` makes `start_workers()` idempotent and `stop()` idempotent, wakes the collector, joins workers and logs any overdue worker. Regression tests cover two simultaneous processes, lock reuse after process termination, port conflict, duplicate-start rejection before DB init, and worker shutdown. See `DEVELOPMENT_CHANGELOG.md` for evidence.

---

## T-002 — Add publish idempotency and safe crash-recovery semantics

- **Priority:** P0
- **Complexity:** High
- **Task type:** Queue correctness
- **Status:** `Tested` — implementation and mocked regression tests pass; full suite green. Best-effort duplicate-publish protection only, **not** an exactly-once guarantee.
- **Development version:** `DEV-T-002` (2026-11-28)
- **Description:** Introduce a durable idempotency mechanism so a job that reached Telegram cannot be published again after a crash, DB failure or sweeper requeue. Current flow is `engine.publish()` → `jobs_repo.complete()`; if the process dies between those calls, the job remains `processing` and the sweeper can requeue it after 15 minutes.
- **Why needed:** Telegram Bot API calls are not transactional with the local DB. Duplicate-publish risk is real and acknowledged in the audit.
- **Files / modules:** `app/queue/worker.py:143-168`, `app/repositories.py:244-253`, `app/repositories.py:297-302`, `app/models.py:163-187`; possibly a new idempotency/state column or table.
- **Dependencies:** T-001 recommended first.
- **Acceptance criteria:**
  1. Every publish attempt has a persisted idempotency token or equivalent state transition that survives restart.
  2. A simulated crash after Telegram success but before DB completion does not republish the same job.
  3. Sweeper requeue cannot produce a second Telegram message for the same job.
  4. Tests cover: normal success, crash-after-send, DB commit failure, stale `processing` requeue.
  5. Full local suite remains green.

- **Implementation note:** `app/models.py` adds `publish_attempt_id`, `publish_state`, `attempt_started_at`, `candidate_message_ids_json` and `uncertain_reason`, applied to existing DBs by an additive migration in `app/runtime.py`. `app/queue/publish_journal.py` fsyncs Telegram message IDs to disk before the DB commit; `app/queue/worker.py` commits the attempt token before the Telegram call, journals success, and reconciles in-flight jobs at startup and in the sweeper without republishing. Uncertain sends move to `needs_confirm` for manual confirm/reject in the Queue panel; `stale_processing()` requeues only claims with no attempt token. `README.md` documents the no-exactly-once limitation. Coverage: `tests/test_publish_idempotency.py` plus Queue web tests. No live Telegram send was used.

---

## T-003 — Correct chat-not-found failure classification

- **Priority:** P0
- **Complexity:** Medium
- **Task type:** Bug fix / publishing
- **Status:** `Tested` — implementation and mocked regression tests pass; full suite green.
- **Development version:** `DEV-T-003` (2026-11-28)
- **Description:** `PublishingEngine._copy_source_unavailable()` treats any 400 containing `chat not found` as source-side unavailability. That description can also refer to an invalid/misconfigured destination. Separate source-side fallback triggers from destination fatal errors.
- **Why needed:** Historical jobs #2/#4 died with `Bad Request: chat not found`; current fallback can hide destination errors and cause needless re-uploads.
- **Files / modules:** `app/telegram/publisher.py:108-149`, `app/telegram/bot_api.py:94-101`, `app/telegram/chat_ids.py:18-51`, `tests/test_destination_resolution.py`.
- **Dependencies:** None.
- **Acceptance criteria:**
  1. Source-invisible `copyMessage` errors still fall back to `sendMessage` / re-upload.
  2. Destination `chat not found` is recorded as a destination/fatal error and does not trigger source fallback.
  3. Log messages clearly state whether the failure was source-side or destination-side.
  4. Regression tests cover both cases with mocked Bot API responses.
  5. Existing tests `test_copy_*_fallback_*` and `test_chat_not_found_never_marks_job_published` still pass.

- **Implementation note:** `app/telegram/publisher.py` restricts source-side fallback hints to explicit source errors, probes the configured destination with a read-only `getChat` call for ambiguous `chat not found`, and raises `DestinationUnavailableError` when the destination is invalid (fatal/dead-letter, no re-upload). `app/queue/worker.py` records `error_type=destination_unavailable` and safe Route/Job/Destination IDs in logs. `tests/test_destination_resolution.py` covers both ambiguous branches with mocked Bot API responses; no live Telegram call was used.

---

## T-004 — Fix album re-upload filename collision

- **Priority:** P0
- **Complexity:** Medium
- **Task type:** Bug fix / media
- **Status:** `Tested` — implementation and mocked regression tests pass; full suite green.
- **Development version:** `DEV-T-004` (2026-11-28)
- **Description:** Album re-upload downloads every item using a path derived from the parent message ID and `media.get('position', 0)`. `_media_items()` does not include `position`, so multiple album items can resolve to the same local file path and overwrite each other.
- **Why needed:** A fallback album upload can send the wrong file or lose items.
- **Files / modules:** `app/telegram/publisher.py:151-159`, `:179-205`, `:255-293`, `tests/test_publisher.py`, `tests/test_destination_resolution.py`.
- **Dependencies:** None.
- **Acceptance criteria:**
  1. Each album item has a unique local download path during re-upload.
  2. File extension still follows media kind (photo/video/audio/etc.).
  3. Downloaded files are cleaned up even when one item fails.
  4. Test with at least three album items lacking `file_id` verifies distinct paths and correct media ordering.
  5. Existing `copyMessages` and `sendMediaGroup` tests still pass.

- **Implementation note:** `app/telegram/publisher.py` retains `position` and the DB message ID in `_media_items()`, builds unique per-item download paths (`message ID + position + UUID`) with kind-appropriate extensions (including the document `file_name` suffix), tracks paths before opening them, and removes every downloaded file in `finally` even if one download fails. `tests/test_destination_resolution.py` verifies three-file albums, distinct/ordered paths, cleanup, and no send on partial failure.

---

## T-005 — Wire destination/route filter scopes into the pipeline

- **Priority:** P1
- **Complexity:** Medium
- **Task type:** Feature integrity
- **Status:** `Tested` — implementation and independent mocked regression tests pass; full suite green.
- **Development version:** `DEV-T-005` (2026-11-28)
- **Description:** UI and model support `global`, `source`, `destination`, `route` filter scopes, but `pipeline._filter_context()` only sets `source_id`; destination and route IDs remain `None`. Move or extend filtering so destination/route-scoped rules are evaluated for each candidate route.
- **Why needed:** Operators can create rules that silently never apply.
- **Files / modules:** `app/processing/pipeline.py:67-75`, `:185-198`, `:246-250`; `app/processing/filters.py:46-55`; `app/web/forms.py:89-92`; `tests/test_filters.py`, `tests/test_pipeline.py`.
- **Dependencies:** None.
- **Acceptance criteria:**
  1. Global and source filters behave exactly as before.
  2. A destination-scoped filter blocks only jobs for that destination.
  3. A route-scoped filter blocks only jobs for that route.
  4. Rejection reason stored in `messages.reject_reason` includes the filter identity/reason.
  5. Tests cover all four scopes.

- **Implementation note:** `_filter_context()` now accepts optional `destination_id`/`route_id`. Global/source rules remain message-level; `_create_jobs()` evaluates active destination and route rules per candidate route with `include_global=False`, records `decision="filtered"` plus a `route_filtered` activity, and skips only that route. `tests/test_route_filters.py` adds six independent tests covering destination, route, inactive rules, all-routes-filtered rejection, unchanged global/source behavior, and edited approval.

---

## T-006 — Make `queue.max_attempts` effective

- **Priority:** P1
- **Complexity:** Low
- **Task type:** Settings correctness
- **Status:** `Tested` — implementation and independent mocked regression tests pass; full suite green.
- **Development version:** `DEV-T-006` (2026-11-28)
- **Description:** Settings UI saves `queue.max_attempts`, but new jobs use the ORM default (`models.py:173`) and `QueueJobRepository.fail()` only overrides `max_attempts` for fatal API errors. Apply the configured value when jobs are created, or have `fail()` consult settings consistently.
- **Why needed:** Retry policy displayed in Settings does not control actual behavior.
- **Files / modules:** `app/repositories.py:255-281`, `:305-330`; `app/models.py:173`; `app/processing/pipeline.py:97-148`; `app/web/routes_config.py:380-401`; `app/web/forms.py:125`; `tests/test_queue.py`.
- **Dependencies:** None.
- **Acceptance criteria:**
  1. Changing `queue.max_attempts` in UI affects newly created jobs.
  2. `fail()` marks a job `dead` at the configured attempt count.
  3. Existing jobs keep their stored `max_attempts` unless explicitly requeued.
  4. Test verifies two different configured values produce two different dead-letter thresholds.

- **Implementation note:** `QueueJobRepository.create()` reads `SettingsRepository.max_attempts()` (clamped 1..20) for new jobs; stored jobs keep their value. `fail()` uses `fatal=True` for immediate dead-lettering and never rewrites `max_attempts`; temporary errors retry until `attempts >= max_attempts`. Explicit `requeue()` refreshes the current policy. The worker's fatal API/destination branches now use the new flag. Coverage: `tests/test_max_attempts.py` plus the updated fatal case in `tests/test_queue.py`.

---

## T-007 — Preserve/recompute entities after review edit

- **Priority:** P1
- **Complexity:** Medium
- **Task type:** Bug fix / text integrity
- **Status:** `Tested` — implementation and independent mocked regression tests pass; full suite green.
- **Development version:** `DEV-T-007` (2026-11-28)
- **Description:** `approve_review_with_edit()` sets `message.entities_json = "[]"` and re-analyzes the new text without preserving link/mention entities. Preserve and remap entities where possible, or recompute them from edited text via a safe parser.
- **Why needed:** Edited posts can lose clickable links, mentions and formatting, especially in Persian/Unicode text.
- **Files / modules:** `app/processing/pipeline.py:318-367`, `app/processing/text_processor.py:43-89`, `app/processing/ad_detector.py:186-225`, `tests/test_pipeline.py:105`, `tests/test_text_processor.py`.
- **Dependencies:** None.
- **Acceptance criteria:**
  1. Edited text with a URL keeps a `text_link`/`url` entity with correct UTF-16 offsets.
  2. Edited text with a mention keeps or intentionally rebuilds the mention entity.
  3. Ad detection receives entities from the edited text.
  4. Persian/emoji offsets remain valid.
  5. Test covers edit → approve → publish entity payload.

- **Implementation note:** `text_processor.remap_entities_after_edit()` converts old UTF-16 offsets to code points, validates each entity's anchored text, re-anchors it at the closest occurrence in the edited text, drops entities whose anchor disappeared, converts back to UTF-16, and safely recovers URLs/mentions from the new text. `approve_review_with_edit()` stores the remapped entities and passes them (plus media count) to ad detection. Coverage: `tests/test_review_entities.py`, including Persian/emoji offsets and the publish payload.

---

## T-008 — Prevent duplicate Review rows and job fan-out after edited approval

- **Priority:** P1
- **Complexity:** Medium
- **Task type:** Review integrity
- **Status:** `Tested` — implementation and independent mocked regression tests pass; full suite green.
- **Development version:** `DEV-T-008` (2026-11-28)
- **Description:** `approve_review_with_edit()` calls `_create_jobs()`, which can create another `Review(decision="pending")` if route thresholds return `review`, while the original review row is marked `edited`. Ensure one active pending review per message and no duplicate job fan-out.
- **Why needed:** A message can appear twice in Review Center or create inconsistent job sets.
- **Files / modules:** `app/processing/pipeline.py:127-136`, `:318-367`, `app/models.py:202-215`, `tests/test_pipeline.py`.
- **Dependencies:** T-007 recommended but not required.
- **Acceptance criteria:**
  1. At most one `reviews` row per message has `decision='pending'`.
  2. Re-approving an already decided review does not create new jobs.
  3. Edited approval creates exactly one job per eligible active route.
  4. Test covers edit → route threshold `review` → no duplicate pending review.

- **Implementation note:** `_create_jobs()` now reconciles against existing `(message_id, route_id)` jobs instead of appending: accepted routes reuse/revive one job, review routes call `_ensure_pending_review()`, and rejected/published/uncertain states are left intact. `_close_pending_reviews()` resolves stale pending rows on approve/edit/reject, and edited approval forces per-route `accept` so strict route thresholds cannot create a second review. Coverage: `tests/test_review_duplicates.py`.

---

## T-009 — Remove DSN from settings UI

- **Priority:** P1
- **Complexity:** Low
- **Task type:** Security hardening
- **Description:** Settings page passes `app_config` to the template and renders `app_config.database_url`. Display only a safe label such as `SQLite (local file)` or a redacted host name.
- **Why needed:** `DATABASE_URL` can contain embedded credentials; any authenticated admin sees the full DSN.
- **Files / modules:** `app/web/routes_config.py:354-377`, `app/web/templates/settings.html:43`, `tests/test_web.py:318`.
- **Dependencies:** None.
- **Acceptance criteria:**
  1. Rendered settings HTML contains no full database URL or credential substring.
  2. Non-sensitive diagnostic information remains available.
  3. Test asserts the rendered page does not include the configured DSN value.

---

## T-010 – Align migration docs with runtime schema strategy

- **Priority:** P2
- **Complexity:** Medium
- **Task type:** Documentation / deployment
- **Status:** `Tested` – Alembic is the single schema authority; runtime calls `prepare_and_upgrade()` (no `create_all()`); fresh/legacy temp DB tests pass; full suite green.
- **Development version:** `DEV-T-010` (2026-11-28)
- **Description:** README states schema is managed by Alembic, but runtime uses `Base.metadata.create_all()`. Decide on one authority and make docs, startup and deployment consistent.
- **Why needed:** Fresh installs and upgrades can drift; operators may run the wrong procedure.
- **Files / modules:** `README.md:67-71`, `app/runtime.py:60-70`, `migrations/`, `deploy/telegram-copier.service`.
- **Dependencies:** None.
- **Acceptance criteria:**
  1. Documentation matches actual startup behavior.
  2. If Alembic is authoritative, startup runs or verifies `alembic upgrade head`; if `create_all()` is authoritative, docs remove the Alembic claim and explain migration handling.
  3. A fresh temporary DB can be created using only documented commands.
  4. No drift between `models.py` and `c83031523328_initial_schema.py`.

---

## T-011 — Permissioned live end-to-end verification matrix

- **Priority:** P2
- **Complexity:** Medium
- **Task type:** Verification
- **Description:** With explicit user permission, execute a controlled live matrix using a designated test destination and a cleanup plan. Do not run without permission.
- **Why needed:** Local tests are mocked and cannot prove real Telegram delivery for every content type.
- **Files / modules:** `tests/`, manual verification checklist, designated test destination.
- **Dependencies:** T-001, T-002, T-003, T-004.
- **Acceptance criteria:**
  1. User explicitly authorizes each live send window.
  2. Matrix covers: text, photo+caption, document, video, album, link/username entities, Persian text, filter rejection, review approval, retry/dead-letter.
  3. Telegram message IDs are recorded without secrets.
  4. Diagnostic messages are deleted where appropriate.
  5. No DB records are manually edited to force results.

---

## T-012 — Browser-level verification of all 12 modules

- **Priority:** P2
- **Complexity:** Medium
- **Task type:** Verification
- **Description:** Walk through every module in a real browser and record evidence. Upgrade 🟡/🟠 statuses to 🟢 only after successful verification.
- **Why needed:** Module statuses are currently based on code/tests, not live UI operation.
- **Files / modules:** All `app/web` routes and templates.
- **Dependencies:** T-011 recommended.
- **Acceptance criteria:**
  1. Each of the 12 modules has a recorded route walkthrough.
  2. CRUD actions persist and reflect in DB read-only checks.
  3. Login, CSRF, SSE status/events, logout and setup/login guard are verified.
  4. No JavaScript console errors block core flows.
  5. Evidence is appended to the audit report or a separate verification log.

---

## T-013 – Harden MTProto reconnect / DB contention behavior

- **Priority:** P2
- **Complexity:** High
- **Task type:** Stability
- **Status:** `Tested` – disconnected requests are refused, reconnect uses backoff, connection state is reported accurately, SQLite lock retries are covered; full suite green.
- **Development version:** `DEV-T-013` (2026-11-28)
- **Description:** Address `Cannot send requests while disconnected` and `database is locked` patterns. Separate Telethon session DB access from application DB writes where possible, and improve reconnect state reporting.
- **Why needed:** Source monitoring can pause after disconnect; concurrent writes can fail.
- **Files / modules:** `app/telegram/client.py:167-...`, `app/telegram/collector.py:185-284`, `app/db.py:18-26`, logs.
- **Dependencies:** T-001.
- **Acceptance criteria:**
  1. Simulated network drop recovers without manual restart.
  2. `connection_status` and last error reflect real state.
  3. No `database is locked` errors during normal collector + publisher operation.
  4. Retry backoff respects fatal vs transient Telegram errors.

---

## T-014 — Add Playwright UI regression tests

- **Priority:** P3
- **Complexity:** Medium
- **Task type:** Automation
- **Description:** Playwright is already listed in `requirements-dev.txt:5`, but no Playwright test files exist. Add browser tests for the critical UI flows.
- **Why needed:** Protect against template/form regressions and verify real browser behavior.
- **Files / modules:** `tests/`, `app/web/templates`.
- **Dependencies:** T-012.
- **Acceptance criteria:**
  1. Tests cover login, CSRF rejection, source/destination/route CRUD, queue retry/cancel, review approve/reject/edit, settings save, logs page.
  2. Tests use an isolated temporary DB and never touch `data/copier.db`.
  3. Tests never send Telegram messages unless explicitly enabled.
  4. CI/local command documented.

---

## T-015 — Targeted code-quality refactor of long publisher/worker paths

- **Priority:** P3
- **Complexity:** Medium
- **Task type:** Maintainability
- **Description:** Split long functions such as `PublishingEngine.publish()` and `PublisherWorker._publish_job()` into smaller, testable units; remove duplicated fallback logic and UI action patterns.
- **Why needed:** Current long methods mix logging, strategy decisions, API calls, DB updates and events, making regressions harder to isolate.
- **Files / modules:** `app/telegram/publisher.py:296-473`, `app/queue/worker.py:119-224`, `app/web/routes_config.py`, `app/web/routes_main.py`.
- **Dependencies:** T-002 through T-008 should land first.
- **Acceptance criteria:**
  1. No behavior change.
  2. Full local suite passes before and after refactor.
  3. Each extracted unit has a focused test.
  4. Cyclomatic complexity and duplicated blocks visibly reduced.

---

## T-016 – Verify Windows secret/session file ACLs

- **Priority:** P2
- **Complexity:** Low
- **Task type:** Security hardening
- **Status:** `Tested` – Windows ACL helper restricts sensitive paths to the current account; non-ASCII paths handled; backups directory restricted; full suite green.
- **Development version:** `DEV-T-016` (2026-11-28)
- **Description:** `app/config.py:81-84` attempts `os.chmod(key_file, 0o600)`, which may not provide POSIX-equivalent protection on Windows. Verify ACLs for `data/secret.key` and Telegram session files; apply Windows ACLs or document the limitation.
- **Why needed:** Secret key and Telegram session files are high-value local assets.
- **Files / modules:** `app/config.py:70-85`, `app/telegram/client.py:47`, `:89-91`, `data/sessions/`.
- **Dependencies:** None.
- **Acceptance criteria:**
  1. Only the intended Windows user/account can read/write `secret.key` and session files.
  2. ACL evidence is recorded without displaying file contents.
  3. Fresh installation applies the same restriction automatically.

---

## T-017 — Complete text replacement engine and preview

- **Priority:** P1
- **Complexity:** High
- **Task type:** Feature completion / text integrity
- **Status:** `Tested` — independent engine, repository, worker, migration and web tests pass; full suite green. Not marked `Verified` because no live Telegram publish was authorized.
- **Development version:** `DEV-T-017` (2026-11-28)
- **Description:** Extend identity-only replacement into a general ordered rule engine: replace/delete phrases, delete delimited sections, enable/disable, `global`/`source`/`destination`/`route` scopes, execution priority, optional safe regex, Unicode/emoji support, entity preservation, and a real before/after Preview page.
- **Why needed:** The audit found that arbitrary word replacement, deletion and preview were advertised but not implemented; legacy rows also had to keep their exact identifier behavior.
- **Files / modules:** `app/processing/text_replacement.py`, `app/processing/text_processor.py`, `app/models.py`, `app/runtime.py`, `app/repositories.py`, `app/queue/worker.py`, `app/web/forms.py`, `app/web/routes_config.py`, `app/web/routes_main.py`, `app/web/templates/replacement.html`, `app/web/static/css/style.css`, `tests/test_text_replacement.py`, `tests/test_text_processor.py`, `tests/test_publisher.py`, `tests/test_web.py`.
- **Dependencies:** T-007 recommended for the shared entity helpers; no live dependency.
- **Acceptance criteria:**
  1. Word/phrase replace, word/phrase delete, and delimited section delete work in one message.
  2. Multiple rules run in priority order; disabling a rule prevents it from running.
  3. Global/source/destination/route scopes apply only to matching publish contexts.
  4. Persian/Arabic text and emoji survive replacement with valid UTF-16 entity offsets.
  5. URL, mention and text_link entities are preserved through every rule.
  6. Regex is optional, validated, and rejects known ReDoS shapes and oversized repeats.
  7. UI manages name, operation, source, replacement, scope, active state, priority, regex and section boundaries, and previews before/after text.
  8. Additive migration preserves legacy rows as `identifier` rules and is idempotent.
  9. Full local suite remains green with mocked Telegram only.

- **Implementation note:** `ReplacementRule` gained only additive columns; legacy `source_identifier`/`destination_identifier` remain authoritative. `app/runtime.py` adds an idempotent `ALTER TABLE` migration that defaults old rows to `match_type='identifier'`. The new `app/processing/text_replacement.py` engine applies rules in priority order and re-anchors UTF-16 entities after each edit; regex uses a conservative static allowlist (no backrefs, lookarounds, inline flags, nested quantified groups or large bounded repeats) because `regex`/`re2` are not installed. `ReplacementRuleRepository.active_for_context()` selects global plus matching source/destination/route rows. `build_processed_text()` now uses the engine before appending footers. The Web page supports full CRUD, edit, and a Preview that runs the same engine. Coverage: `tests/test_text_replacement.py` (9 tests), plus worker and web regressions. Final suite: `218 passed, 65 warnings in 154.45s`.

---

## Suggested execution order

```text
T-001
  ├─ T-002
  ├─ T-013
  └─ T-016

T-003
T-004
T-005
T-006
T-007 → T-008 → T-017
T-009
T-010

T-011 (after P0 items)
  └─ T-012
       └─ T-014

T-015 (after correctness work)
```

## Do-not-do list for the next phase

- Do not reset, delete or recreate `data/copier.db`.
- Do not edit queue rows manually to force states.
- Do not modify or delete Telegram session files.
- Do not print or commit `.env` values.
- Do not run live publishing tests without explicit user permission.
- Do not declare a module verified merely because a route, button or template exists.
