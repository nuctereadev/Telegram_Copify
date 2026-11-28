# Copify

Production-ready Telegram content collection, filtering and publishing
platform: monitor source channels over MTProto (Telethon), analyze and
filter content, then publish to destination channels through the Bot API
**without forwarding attribution** — original media quality, captions,
formatting and albums are preserved via `copyMessage` / `copyMessages`.

## Features

- **Source monitoring** — persistent Telethon sessions, multiple sources,
  album (media group) buffering finalized in the database (restart-safe),
  catch-up after downtime, connection health tracking.
- **Copy engine without forwarding attribution** — `copyMessage` /
  `copyMessages` when content is unchanged, `sendMessage` / `sendMediaGroup` /
  per-kind `send*` when text was modified, caption override on single media,
  album caption fix via `editMessageCaption`, MTProto download fallback for
  re-uploads. Protected content is always copied (never downloaded).
- **Advertisement detection** — deterministic weighted scoring
  (sponsored labels, keywords, links, shorteners, discounts, CTAs,
  whitelists/blacklists, informational-hint dampening), per-route threshold
  overrides, accept / review / reject outcomes, learn-from-review rules.
- **Text processing** — channel-identity replacement
  (`@OldChannel` → `@NewChannel`, `t.me/...` links), footer templates with
  `{source_title}` and `{source_username}` placeholders, UTF-16 ↔ code-point
  entity offset adjustment.
- **Content filters** — keyword filters, duplicate detection
  ((source, message_id), media-group id, text fingerprints, cross-source
  hashes).
- **Persistent queue** — database-backed jobs with priorities, exponential
  backoff, FloodWait-aware retries, dead-letter queue, retry / cancel /
  pause / resume, scheduled publishing, global + per-destination rate
  limits, stale-processing sweeper.
- **Review center** — manual approve / reject / edit-then-reapprove of
  flagged messages.
- **Admin panel** — responsive Flask UI: Dashboard, Sources, Destinations,
  Routing, Queue, Ad Detection, Text Replacement, Review Center, Publishing
  Settings, Logs, System Settings. Secure auth (salted password hashes),
  CSRF protection, confirmation dialogs, SSE live monitoring with an
  `/api/status` fallback.
- **Reliability** — FloodWait handling with Telegram's returned retry
  values, invalid channel / missing permission / deleted message error
  classification, automatic session re-login flow, no uncontrolled publish
  bursts.
- **Publish recovery** — a durable per-attempt token is committed before the
  Telegram call and a successful result is journaled to disk before the DB
  commit. Restart recovery confirms journaled sends without republishing;
  uncertain sends move to `needs_confirm` in the Queue panel for manual
  verification. This reduces duplicate-publish risk but **does not provide an
  exactly-once guarantee**: the Telegram Bot API is not transactional with the
  local database, and a crash before any result is recorded can still require
  operator confirmation.

## Requirements

- Python 3.12+
- A Telegram Bot token (from [@BotFather](https://t.me/BotFather))
- Telethon API credentials (`API_ID` / `API_HASH` from
  [my.telegram.org](https://my.telegram.org) → API development)
- A Telegram user account to authorize for reading source channels

## Install

```bash
# clone / copy the project, then:
cd telegram-auto-copier-pro
python -m venv .venv
# Linux:
.venv/bin/pip install -r requirements.txt
# Windows:
.venv\Scripts\pip install -r requirements.txt
cp .env.example .env      # then edit .env and fill in credentials
```

### Database schema (Alembic is the single authority)

Runtime startup does **not** call `Base.metadata.create_all()` for the
application schema. `python run.py` calls `alembic upgrade head` internally;
the legacy additive `ALTER TABLE` helpers remain only for historical tests and
manual recovery. Do not mix the two paths.

**Fresh install** (no database file yet):

```bash
# Linux / macOS
.venv/bin/alembic upgrade head
python run.py                    # init_database() verifies head and seeds defaults
# Windows
.venv\Scripts\alembic upgrade head
python run.py
```

Both commands are equivalent for a fresh DB; `run.py` is safe to repeat.

**Upgrading an existing installation** (runtime-managed DB with data, no
`alembic_version` table):

```powershell
# 1. Stop the application first (one process per DATA_DIR).
# 2. Back up DATA_DIR; the runtime also creates a verified SQLite snapshot in
#    DATA_DIR/backups immediately before any DDL.
Copy-Item -Recurse .\data .\data-backup-pre-alembic

# 3. Confirm the upgrade explicitly. This stamps the historical baseline
#    c83031523328 without dropping tables, then applies revision b7e1c9a4f2d3.
$env:ALLOW_SCHEMA_UPGRADE = '1'
python run.py --init-db
Remove-Item Env:\ALLOW_SCHEMA_UPGRADE
```

Without `ALLOW_SCHEMA_UPGRADE=1`, startup refuses to change an existing DB and
prints the required steps. No migration is ever applied to the main DB without
that flag and a valid backup.

**Rollback:** additive columns and the unique index can be removed with
`.venv\Scripts\alembic downgrade -1` (Linux: `.venv/bin/alembic downgrade -1`).
This preserves every row but discards data stored only in the additive fields;
restore the backup instead if those fields matter.

`migrations/versions/c83031523328_initial_schema.py` is the immutable baseline.
Revision `b7e1c9a4f2d3` reconciles it with `app/models.py` (T-002/T-017 columns
and the queue-job uniqueness guard). Tests create temporary databases only;
`data/copier.db` is never migrated by the test suite.

## Run

```bash
python run.py              # start everything (web panel + workers)
python run.py --init-db    # initialize DB and seed defaults, then start
python run.py --no-workers # web panel only
python run.py --host 0.0.0.0 --port 8080
```

Open the panel (default `http://127.0.0.1:8000`). The first visitor of
`/setup` creates the admin account (or pre-seed one with
`ADMIN_USERNAME` / `ADMIN_PASSWORD` in `.env`).

### Single instance

Only one `run.py` process may use a given `DATA_DIR`. Startup acquires an
OS-held lock at `DATA_DIR/copier-instance.lock` **before** touching the
database, Telegram clients or workers:

- a second startup exits with code `2` and prints the owner PID;
- if the configured web port is already bound, startup exits with code `3`;
- a clean stop (`Ctrl+C` / SIGTERM) joins workers and releases the lock;
- after a kill or crash the OS releases the lock automatically, so a restart
  works without deleting the lock file.

On Windows the current execution method is a single `python run.py` process
in one terminal (or a single supervisor process). Do not start a second
terminal against the same `DATA_DIR`. Useful read-only checks:

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'run\.py' } |
  Select-Object ProcessId,ParentProcessId,CreationDate,CommandLine
netstat -ano -p tcp | Select-String ':8000'
```

Stop the existing instance first if a restart is needed; do not run two
copies with different `WEB_PORT` values either, because the database and
Telethon session would still be shared. On Linux, keep exactly one systemd
unit using the service in `deploy/telegram-copier.service`.

### First-run walkthrough

1. **Connect account** — `/telegram`: enter the phone number, authorize the
   Telethon session (code + 2FA password if enabled; the password is used
   once and never stored).
2. **Add sources** — channel usernames or invite links you are a member of.
3. **Add destinations** — channels/chats where your bot is an admin.
4. **Routing** — map sources to destinations (one-to-many supported).
5. **Auto-detect** — leave defaults; adjust ad-detection thresholds and
   replacement rules per route as needed.
6. The collector starts pulling content; ads score into accept / review /
   reject, texts get identity replacement + footer, jobs enter the queue
   and are published without forwarding attribution.
7. Watch **Dashboard** (stats, SSE live feed), **Queue** (retry / cancel /
   dead letters) and **Logs**. Restart-safe: everything is in the database.

## Configuration

All settings come from `.env` (see `.env.example` for the full list):

| Variable              | Purpose                                            |
| --------------------- | -------------------------------------------------- |
| `BOT_TOKEN`           | Bot API token for publishing                       |
| `API_ID` / `API_HASH` | Telethon MTProto credentials                       |
| `TELEGRAM_PHONE`      | Phone for first-time session authorization         |
| `BOT_API_PROXY`       | HTTP proxy for Bot API (falls back to `HTTPS_PROXY`) |
| `MT_PROTO_PROXY`      | Obfuscated MTProto proxy `host:port:secret`        |
| `DATA_DIR`            | Database / sessions / logs directory               |
| `DATABASE_URL`        | SQLAlchemy URL (SQLite default; PostgreSQL-ready)  |
| `WEB_HOST` / `WEB_PORT` | Admin panel bind                                 |
| `SECRET_KEY`          | Flask secret; auto-generated and persisted if unset |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Bootstrap admin account          |
| `COLLECTOR_INTERVAL`, `PUBLISHER_WORKERS`, `ALBUM_GRACE_SECONDS` | Worker tuning |
| `LOG_LEVEL`, `LOG_FILE` | Logging verbosity and destination                |

Runtime-tunable settings (rate limits, footers, thresholds, etc.) are stored
in the database and edited from the panel — no restart needed.

## Testing

Automated tests mock the Telegram APIs (respx for the Bot API, fake Telethon
managers); no real credentials are required:

```bash
.venv/bin/pytest tests/ -q
```

On Windows, use `PYTHONIOENCODING=utf-8` when running the suite from a
non-UTF-8 console.

## Linux VPS deployment

1. Create the service user and directory:

   ```bash
   sudo useradd -r -m -d /opt/telegram-copier copier
   sudo mkdir -p /opt/telegram-copier
   sudo chown copier:copier /opt/telegram-copier
   ```

2. Copy the project, create the venv, install requirements, and set up
   `.env` (with `WEB_HOST=127.0.0.1` — expose it only through a reverse
   proxy with TLS).

3. Install the systemd unit from `deploy/telegram-copier.service`:

   ```bash
   sudo cp deploy/telegram-copier.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now telegram-copier
   sudo systemctl status telegram-copier
   ```

4. Optional reverse proxy (nginx + TLS) in front of `127.0.0.1:8000`:

   ```nginx
   server {
       listen 443 ssl;
       server_name copier.example.com;
       # ssl_certificate / ssl_certificate_key ...
       location / {
           proxy_pass http://127.0.0.1:8000;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-Proto https;
           # SSE live monitoring
           proxy_buffering off;
           proxy_read_timeout 3600s;
       }
   }
   ```

## Release

Current stable version: `1.0.0` (see `app/__init__.py` and `RELEASE_READINESS_REPORT.md`).

## Backup and restore

The entire state lives in `DATA_DIR` (default `./data`): the SQLite
database (`copier.db`), Telethon session files (`sessions/`) and the
generated secret key (`secret.key`).

```bash
# Backup
sudo systemctl stop telegram-copier
tar czf backup-$(date +%F).tar.gz data/
sudo systemctl start telegram-copier
```

```bash
# Restore
sudo systemctl stop telegram-copier
tar xzf backup-2026-11-28.tar.gz -C /opt/telegram-copier
sudo chown -R copier:copier /opt/telegram-copier/data
sudo systemctl start telegram-copier
```

Keep backups private: the session files grant access to the connected
Telegram account.

## Logging

- Logs go to `DATA_DIR/copier.log` (rotating) and/or stdout when
  `LOG_FILE` is empty.
- `LOG_LEVEL` in `.env` controls verbosity (`DEBUG` for troubleshooting).
- Credential values are sanitized: tokens, API hashes, proxy secrets and
  session data are never written to logs.
- Recent errors are also surfaced in the panel's Logs page.

## Security notes

- `.env` and the `data/` directory are gitignored and must never be
  committed; `.env.example` is the only environment template.
- Telethon session files and the generated secret key are stored with
  restrictive permissions under `DATA_DIR`.
- The Flask secret key is randomly generated on first start — there is no
  hardcoded key, and no hardcoded credentials exist anywhere in the code.
- Admin passwords are salted and hashed; the panel is CSRF-protected and
  all routes require login. Confirmation dialogs guard destructive actions.
- The system only processes content the operator is authorized to access;
  it does not bypass private-channel permissions, protected content or
  Telegram access restrictions, and it never publishes fake or simulated
  results.
