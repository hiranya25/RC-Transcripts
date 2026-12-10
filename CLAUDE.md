# CLAUDE.md — RingCentral Call Transcripts → Zoho CRM

This file is the project brief. Read it fully before writing any code, and follow it in every session.

**Two rules that override everything else:**

1. **Build order: frontend first.** Build the admin dashboard (with demo data) before any backend integration. See §16.
2. **Every secret lives in `.env` only.** No key, password, token or credential may appear anywhere in code, tests, fixtures, logs, Git history, the database (except as described in §5.1), or chat. See §5.1.

---

## 1. What we are building

A fully automated system that:

1. Finds new **recorded calls** in our RingCentral account.
2. Decides whether each call should be transcribed, using **selection rules** (chosen people/extensions, chosen customer numbers, or a call picked by hand on the dashboard).
3. Downloads the recording of selected calls.
4. Transcribes it with **self-hosted Whisper (faster-whisper)** on our own server. Calls are in Hindi, English and mixed Hindi-English.
5. Finds the customer in **Zoho CRM** by phone number and creates a **Call record** linked to the Contact or Lead, with the transcript attached.
6. Deletes the audio and marks the call done.

It also has an **admin dashboard** (website) with a **notifications bar** that shows failures and warnings.

**Why:** RingCentral deletes call recordings after about 90 days. Transcripts saved in Zoho are kept permanently.

### Hard requirements

- **No human in the loop** for normal processing. Everything runs on schedules and services.
- **No emails of any kind.** All problems are surfaced in the dashboard's notifications bar.
- **Every step retries automatically** after a failure, from the step that failed, and keeps retrying while the recording still exists in RingCentral.
- **Only selected calls are transcribed.** Non-selected calls are listed but not downloaded or transcribed unless an admin picks them.
- **Never create duplicate Zoho records**, even if a job runs twice or crashes mid-way.
- **Polling, not webhooks.** The server does not accept incoming connections from RingCentral.

### Out of scope (do not build unless asked)

- Speaker labels (Agent/Customer), AI summaries, sentiment
- Full-text transcript search on the dashboard
- Email or SMS alerts
- Webhook subscriptions

---

## 2. Environment

| Item | Value |
|---|---|
| Hosting | InMotion **dedicated server** with cPanel/WHM, root SSH access |
| OS | AlmaLinux / CentOS-family (confirm with `cat /etc/os-release`) |
| Language | Python **3.11+** |
| Database | **PostgreSQL** (created via cPanel → PostgreSQL Databases) |
| Dashboard hosting | cPanel **Setup Python App** (Passenger, WSGI) on a subdomain, e.g. `calls.example.com`, HTTPS via AutoSSL |
| Background jobs | **systemd** services and timers, running as the cPanel user (not root) |
| Time zone | Store everything in **UTC** (`TIMESTAMPTZ`). Display in **Asia/Kolkata (IST)** on the dashboard. |
| GPU | Unknown — assume **CPU only** unless told otherwise |

Server specs (CPU cores, RAM, GPU) are not yet confirmed. Make the Whisper model, thread count and compute type **configurable**.

---

## 3. Tech stack

- `requests` — thin HTTP clients for RingCentral and Zoho (do not use the RingCentral SDK; keep control of retries and rate limits)
- `faster-whisper` — transcription
- `SQLAlchemy 2.x` + `psycopg[binary]` (v3) + `alembic` — database and migrations
- `Flask`, `Flask-Login`, `Flask-WTF` (CSRF), `Jinja2` — dashboard
- `argon2-cffi` — password hashing (no second factor — see §12)
- `python-dotenv` — config from `.env`
- `cryptography` (Fernet) — encrypt cached tokens in the database
- `pytest`, `responses` (HTTP mocking), `freezegun` — tests
- Light CSS only (e.g. Pico.css from a CDN). No React/Vue/build step.

Pin all versions in `requirements.txt`.

---

## 4. Project structure

```
calltx/
├── CLAUDE.md
├── README.md                    setup + operations guide (write this)
├── requirements.txt
├── .env.example                 every setting, with comments, no real values
├── alembic.ini
├── migrations/
├── passenger_wsgi.py            dashboard entry point for cPanel
├── app/
│   ├── __init__.py
│   ├── config.py                loads and validates settings from .env
│   ├── db.py                    engine, session, models
│   ├── logging_setup.py         rotating file logs, no PII
│   ├── phone.py                 phone number normalization
│   ├── ringcentral_client.py    JWT auth, call log, extensions, recording download
│   ├── zoho_client.py           token refresh, search, users, create call, attach file
│   ├── transcriber.py           faster-whisper wrapper (model loaded once)
│   ├── selection.py             selection rule matching
│   ├── retry.py                 retry schedule + failure handling
│   ├── notifications.py         create / update / auto-resolve notifications
│   ├── pipeline/
│   │   ├── poll.py              discover calls + apply selection
│   │   ├── download.py
│   │   ├── transcribe.py
│   │   ├── zoho_sync.py
│   │   └── cleanup.py
│   ├── health.py                health checks stored in DB
│   └── dashboard/
│       ├── __init__.py          Flask app factory
│       ├── auth.py
│       ├── routes.py
│       ├── api.py               JSON endpoints (notifications)
│       ├── templates/
│       └── static/
├── scripts/
│   ├── poll.py                  run by timer every 5 min
│   ├── worker.py                long-running service
│   ├── catchup.py               daily 7-day re-scan
│   ├── backfill.py              one-time 90-day backfill
│   ├── benchmark_whisper.py     speed/accuracy test (Phase 2)
│   ├── seed_demo.py             fills the database with fake demo data (Phase 1)
│   ├── check_env.py             validates .env and reports missing settings (never prints values)
│   └── create_admin.py          create first dashboard admin from .env values
├── deploy/
│   ├── calltx-worker.service
│   ├── calltx-poll.service
│   ├── calltx-poll.timer
│   ├── calltx-catchup.service
│   └── calltx-catchup.timer
├── storage/
│   ├── audio/                   temporary, deleted after sync
│   └── transcripts/             kept 30 days
├── logs/
└── tests/
    ├── fixtures/                saved sample API responses (anonymized)
    └── ...
```

The whole project lives **outside `public_html`**.

---

## 5. Configuration (`.env`)

Create `.env.example` with all of these. The app must refuse to start with a clear error if a required value is missing.

Settings are grouped so each phase only needs its own group: the dashboard phase needs only **General**, **Database** and **Dashboard**; RingCentral, Zoho and Whisper settings are only required once those parts exist. `config.py` must validate per component (e.g. the dashboard must start without Zoho keys).

```
# --- General ---
ENV=production                      # production | staging | demo
TIMEZONE_DISPLAY=Asia/Kolkata
SECRET_KEY=                         # Flask session key
TOKEN_ENCRYPTION_KEY=               # Fernet key for cached tokens
DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/dbname

# --- RingCentral ---
RC_SERVER_URL=https://platform.ringcentral.com
RC_CLIENT_ID=
RC_CLIENT_SECRET=
RC_JWT=
RC_RECORDING_RETENTION_DAYS=90
RC_POLL_OVERLAP_MINUTES=30
RC_MIN_CALL_SECONDS=5

# --- Zoho ---
ZOHO_ACCOUNTS_URL=https://accounts.zoho.in     # .com / .eu etc. depending on data centre
ZOHO_API_BASE=https://www.zohoapis.in/crm/v7   # keep version configurable
ZOHO_CLIENT_ID=
ZOHO_CLIENT_SECRET=
ZOHO_REFRESH_TOKEN=
ZOHO_RC_CALL_ID_FIELD=RC_Call_ID               # API name of the custom field on Calls
ZOHO_DEFAULT_OWNER_EMAIL=
ZOHO_UNMATCHED_MODE=unlinked                    # unlinked | create_lead
ZOHO_DESCRIPTION_MAX_CHARS=2000

# --- Whisper ---
WHISPER_MODEL=large-v3              # large-v3 | large-v3-turbo | medium | small
WHISPER_DEVICE=cpu                  # cpu | cuda
WHISPER_COMPUTE_TYPE=int8           # int8 for CPU, float16 for GPU
WHISPER_CPU_THREADS=4
WHISPER_LANGUAGE=                   # empty = auto-detect
WHISPER_TRANSLATE_TO_ENGLISH=false  # also store an English translation
WHISPER_MODEL_DIR=/home/USER/calltx/models

# --- Storage ---
AUDIO_DIR=/home/USER/calltx/storage/audio
TRANSCRIPT_DIR=/home/USER/calltx/storage/transcripts
TRANSCRIPT_LOCAL_RETENTION_DAYS=30
MIN_FREE_DISK_GB=10

# --- Dashboard ---
DASHBOARD_SHOW_TRANSCRIPTS=false
DASHBOARD_ALLOWED_IPS=              # optional comma-separated allowlist
SESSION_IDLE_MINUTES=30
INITIAL_ADMIN_EMAIL=                # used once by scripts/create_admin.py
INITIAL_ADMIN_PASSWORD=             # remove from .env after the first admin is created
```

### 5.1 Secrets rules (mandatory)

**Every secret is read from `.env` and nowhere else.** Secrets in this project:

| Secret | `.env` key |
|---|---|
| Flask session key | `SECRET_KEY` |
| Token encryption key | `TOKEN_ENCRYPTION_KEY` |
| Database username + password | inside `DATABASE_URL` |
| RingCentral Client ID / Client Secret / JWT | `RC_CLIENT_ID`, `RC_CLIENT_SECRET`, `RC_JWT` |
| Zoho Client ID / Client Secret / Refresh token | `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN` |
| First admin login | `INITIAL_ADMIN_EMAIL`, `INITIAL_ADMIN_PASSWORD` |

Rules:

- **Only `app/config.py` reads environment variables.** Every other module gets settings from `config`. No `os.environ` / `os.getenv` anywhere else.
- **No hard-coded secrets, ever** — not in code, defaults, tests, fixtures, migrations, comments, README examples or systemd units. Use obvious placeholders like `YOUR_CLIENT_ID` only in `.env.example`.
- Secret settings have **no default values**. Missing → fail fast with a message naming the missing key (never its value).
- `.env` is in `.gitignore` from the very first commit. Add `.env.*` too (except `.env.example`).
- `.env` file permissions: `600`, owned by the cPanel user. `scripts/check_env.py` warns if the permissions are wider.
- systemd units load secrets with `EnvironmentFile=` pointing at `.env` — never inline `Environment=KEY=value` for secrets.
- cPanel Python App: load `.env` in `passenger_wsgi.py` via `config.py`; do **not** paste secrets into cPanel's environment-variable UI.
- Never log, print, display or return secrets: mask them in error messages, exception traces and the dashboard. The health page may show "configured / missing", never a value.
- **What may be stored in the database:** short-lived access tokens obtained at runtime (encrypted with `TOKEN_ENCRYPTION_KEY`), and password **hashes**. Long-lived credentials (JWT, refresh token, client secrets) are **never** written to the database.
- Tests use fake values set inside the test setup (e.g. `monkeypatch.setenv`) — never a real `.env`.
- Never ask me to paste a secret into chat. If a secret is needed, tell me which `.env` key to fill in.

---

## 6. Database schema (PostgreSQL, via Alembic)

### `calls`

| Column | Type | Notes |
|---|---|---|
| id | BIGSERIAL PK | |
| rc_call_id | TEXT UNIQUE NOT NULL | RingCentral call log record id |
| rc_session_id | TEXT | |
| recording_id | TEXT | |
| recording_content_uri | TEXT | |
| direction | TEXT | Inbound / Outbound |
| from_number, to_number | TEXT | raw |
| customer_number | TEXT | normalized external party (see §8) |
| agent_extension_id | TEXT | |
| agent_name, agent_email | TEXT | |
| start_time | TIMESTAMPTZ | |
| duration_sec | INTEGER | |
| selected_by | TEXT NULL | `rule:agent:<rule_id>`, `rule:number:<rule_id>`, `manual:<user_id>`, or NULL |
| status | TEXT NOT NULL | see status list below |
| failed_step | TEXT NULL | download / transcribe / zoho_sync / cleanup |
| attempt_count | INTEGER NOT NULL DEFAULT 0 | failures for the current step |
| next_attempt_at | TIMESTAMPTZ NOT NULL DEFAULT now() | |
| last_error | TEXT | short, no secrets |
| locked_by, locked_at | TEXT, TIMESTAMPTZ | worker lease; stale after 2 h |
| language | TEXT | detected by Whisper |
| transcribe_seconds | NUMERIC | |
| transcript_path | TEXT | |
| translation_path | TEXT NULL | |
| transcript_chars | INTEGER | |
| zoho_module | TEXT | Contacts / Leads / Unmatched |
| zoho_parent_id | TEXT | |
| zoho_call_id | TEXT | |
| raw_data | JSONB | original call log record |
| created_at, updated_at | TIMESTAMPTZ | |

Indexes: `(status, next_attempt_at)`, `(start_time DESC)`, `(customer_number)`, `(agent_extension_id)`.

**Statuses**

```
discovered → selected → downloaded → transcribed → synced
           ↘ not_selected            (can become selected via manual pick)
           ↘ skipped                 (internal call, or shorter than RC_MIN_CALL_SECONDS)
any step   → failed                  (failed_step set; retried later)
failed     → expired                 (recording no longer exists in RingCentral)
```

### Other tables

| Table | Columns |
|---|---|
| `selection_rules` | id, type (`agent` / `number`), value (extension id or normalized number), label, direction (`inbound` / `outbound` / `both`), active, created_by, created_at |
| `notifications` | id, level (`info` / `warning` / `error`), kind, dedupe_key UNIQUE, message, call_id NULL, count, first_seen, last_seen, read_at NULL, resolved_at NULL |
| `runs` | id, job, started_at, finished_at, ok, items_processed, error |
| `checkpoints` | name PK, value TIMESTAMPTZ |
| `oauth_tokens` | provider PK, access_token_encrypted, expires_at |
| `rc_extensions` | extension_id PK, name, email, extension_number, status, synced_at (cached daily for the dashboard) |
| `zoho_users` | zoho_user_id PK, email, name, active, synced_at |
| `dashboard_users` | id, email UNIQUE, password_hash, role (`viewer` / `admin`), failed_logins, locked_until, last_login |
| `audit_log` | id, user_id, action, target, details JSONB, at |

---

## 7. Pipeline — exact behaviour

### 7.1 Poller (`scripts/poll.py`, systemd timer every 5 minutes)

1. Take an exclusive lock (`flock` in the unit, plus a PostgreSQL advisory lock in code). If already running, exit quietly.
2. Get a RingCentral access token (JWT bearer grant). Cache it encrypted in `oauth_tokens`; refresh before expiry.
3. Read checkpoint `rc_poll`. `dateFrom = checkpoint − RC_POLL_OVERLAP_MINUTES` (first run: now − 1 day).
4. `GET /restapi/v1.0/account/~/call-log` with `view=Detailed`, `withRecording=true`, `dateFrom`, `perPage=250`, following all pages.
5. For each record, build a row (see §8 for customer number and agent), and `INSERT ... ON CONFLICT (rc_call_id) DO NOTHING`.
6. For each **newly inserted** row, run selection (§7.2).
7. Save the checkpoint **only after** all pages are stored successfully.
8. Run the downloader (§7.3) for due calls, limited to a batch (e.g. 20 per run).
9. Run health checks (§11) and store results.
10. Record a row in `runs`.

### 7.2 Selection (`app/selection.py`)

- Skip first: internal calls (both parties are our extensions) and calls shorter than `RC_MIN_CALL_SECONDS` → `skipped`.
- A call is **selected** if any **active** rule matches:
  - `agent` rule: any leg's extension id equals `value`, and direction matches the rule's direction.
  - `number` rule: `customer_number` equals `value`, and direction matches.
- Selected → status `selected`, `selected_by` set to the first matching rule.
- Not matched → status `not_selected`.
- **Manual pick** (dashboard): a `not_selected` call becomes `selected` with `selected_by = manual:<user_id>`, `next_attempt_at = now()`.
- **Apply rule to past calls** (dashboard button): re-evaluate `not_selected` calls from the last N days (max = retention days) against one rule.

### 7.3 Downloader (`app/pipeline/download.py`)

- Picks `selected` calls (and `failed` with `failed_step=download`) where `next_attempt_at <= now()`.
- Downloads `recording_content_uri` with the bearer token, streaming to `AUDIO_DIR/<rc_call_id>.<ext>` (write to `.part`, then rename).
- **Recording not ready yet** (404 / empty body) **and** the call ended less than 2 hours ago → set `next_attempt_at = now + 5 min` **without** incrementing `attempt_count`.
- **Recording gone** (404) **and** the call is older than `RC_RECORDING_RETENTION_DAYS − 1` days → `expired` + error notification.
- Success → `downloaded`, reset `attempt_count`, clear `failed_step`.

### 7.4 Worker (`scripts/worker.py`, always-on systemd service)

A loop that:

1. Claims the next due call with `SELECT ... FOR UPDATE SKIP LOCKED`, ordered by `start_time` (newest selected calls first; backfill calls have lower priority — use an ordering that processes calls from the last 24 h before older ones). Sets `locked_by/locked_at`.
2. Runs the next step for that call's status: `downloaded` → transcribe; `transcribed` → Zoho sync; `synced` → cleanup is done inline after sync.
3. Releases the lock. Sleeps 10 s when the queue is empty.
4. Handles `SIGTERM` gracefully (finish or release the current call, then exit).
5. Clears stale locks older than 2 hours at start-up.

### 7.5 Transcriber (`app/transcriber.py`)

- Load `WhisperModel` **once** per worker process (`device`, `compute_type`, `cpu_threads`, `download_root=WHISPER_MODEL_DIR`).
- `transcribe(audio_path, language=WHISPER_LANGUAGE or None, task="transcribe", vad_filter=True, beam_size=5)`.
- Output file `TRANSCRIPT_DIR/<rc_call_id>.txt`:
  ```
  Call: Inbound · +91XXXXXXXX12 · Agent Name · 2026-11-30 14:05 IST · 04:32
  Language: hi
  ----------------------------------------
  [00:00:03] text...
  [00:00:09] text...
  ```
- If `WHISPER_TRANSLATE_TO_ENGLISH=true` and the language is not English, also run `task="translate"` and save `<rc_call_id>.en.txt`.
- Save `language`, `transcribe_seconds`, `transcript_chars`. Status → `transcribed`.
- An empty transcript (silence) is still a success; note "(no speech detected)".

### 7.6 Zoho sync (`app/pipeline/zoho_sync.py`)

1. Get a Zoho access token from the refresh token (`POST {ZOHO_ACCOUNTS_URL}/oauth/v2/token`, `grant_type=refresh_token`). Cache encrypted.
2. **Duplicate check:** if `zoho_call_id` is already set → skip to cleanup. Otherwise search Calls where `ZOHO_RC_CALL_ID_FIELD` equals `rc_call_id` (criteria search or COQL). If found, store its id and skip to cleanup.
3. **Find customer:** search **Contacts**, then **Leads**, by phone (`/search?phone=`), using the normalized number. Compare results by last 10 digits of Phone/Mobile. Several matches → most recently modified.
4. **Owner:** map `agent_email` to a Zoho user (cache `zoho_users` daily); otherwise `ZOHO_DEFAULT_OWNER_EMAIL`.
5. **Create the Call record** (`POST /Calls`) with: Subject (`"Inbound call – +91XXXXXXXX12"`, prefixed `[Unmatched] ` if no match), Call_Type (Inbound/Outbound), Call_Start_Time (ISO 8601 with offset), Call_Duration, Owner, the RC call id custom field, Description (first `ZOHO_DESCRIPTION_MAX_CHARS` of the transcript + "… full transcript attached"), and the link to the Contact or Lead.
   - **Verify against current Zoho CRM API docs** the exact field names and formats for the Calls module (Call_Duration format, Who_Id for Contacts vs What_Id + `$se_module` for Leads), and write a test fixture for each.
6. **Attach** the transcript file (and translation if present) via the Attachments API.
7. **Unmatched:** `ZOHO_UNMATCHED_MODE=unlinked` → create the Call with no linked record. `create_lead` → create a Lead (Last_Name = "Unknown caller", Phone = number, Lead_Source = "Phone call") and link to it.
8. Store `zoho_module`, `zoho_parent_id`, `zoho_call_id`. Status → `synced`.
9. If the Call was created but the attachment failed, keep `zoho_call_id` and retry **only the attachment** next time.

### 7.7 Cleanup

- After `synced`: delete the audio file.
- Daily (in catch-up job): delete transcript files older than `TRANSCRIPT_LOCAL_RETENTION_DAYS`; delete `runs` older than 90 days; delete resolved notifications older than 30 days.

### 7.8 Catch-up (`scripts/catchup.py`, daily 02:00 IST)

- Re-fetch the call log for the last 7 days; insert anything missing (same code path as the poller).
- Refresh `rc_extensions` and `zoho_users` caches.
- Run the daily cleanup.

### 7.9 Backfill (`scripts/backfill.py`, run manually once)

- Fetch the last `RC_RECORDING_RETENTION_DAYS` days of call logs; insert and apply selection rules.
- Backfilled calls must never delay new calls (see worker ordering).
- Idempotent: safe to run again.

---

## 8. Phone numbers and agents

`app/phone.py`:

- `normalize(number) -> str | None`: strip everything except digits; drop a leading `00`; if the result starts with `91` and has 12 digits, keep it; if 10 digits, prefix `91`; if it starts with `0` and has 11 digits, drop the `0` and prefix `91`. Return in the form `+91XXXXXXXXXX` for Indian numbers, `+<digits>` otherwise.
- `match_key(number) -> str`: last 10 digits (used to compare with Zoho fields).
- Customer number: **Inbound** → `from.phoneNumber`; **Outbound** → `to.phoneNumber`.
- Agent: the extension on our side of the call (inbound → `to`, outbound → `from`; fall back to the legs). Resolve name/email from `rc_extensions`.
- Mask numbers in logs and on the dashboard list as `+91XXXXXXXX12` (show full number only on the call detail page).

Write thorough unit tests for this module.

---

## 9. Retries and failure handling (`app/retry.py`)

Applies to **every** step (download, transcribe, Zoho sync, attachment, cleanup).

- On any exception in a step: status `failed`, `failed_step` = that step, `attempt_count += 1`, `last_error` = short message (no tokens, no transcript text), `next_attempt_at` from this schedule:

  | Attempt | Wait |
  |---|---|
  | 1 | 5 minutes |
  | 2 | 15 minutes |
  | 3 | 1 hour |
  | 4 | 3 hours |
  | 5+ | every 6 hours, forever |

- A failed call **resumes from `failed_step`**, never from the beginning (a Zoho error must not re-run Whisper).
- **Never give up** while the recording can still exist. After `start_time + RC_RECORDING_RETENTION_DAYS`, a call that has not been downloaded becomes `expired`. A call that is already downloaded/transcribed keeps retrying (the audio/transcript is local).
- HTTP 429 → respect `Retry-After`; this does **not** count as an attempt.
- HTTP 401 → refresh the token once and retry immediately; if still 401, create an `auth_failed` error notification.
- Network timeouts: use explicit timeouts on every request (connect 10 s, read 120 s; downloads longer).
- From attempt 3 onward, create/update a notification for that call (§10). On later success, auto-resolve it.
- Dashboard "Retry now" sets `next_attempt_at = now()` (does not reset `attempt_count`).

---

## 10. Notifications (`app/notifications.py`)

No emails. Everything goes to the `notifications` table and appears in the dashboard's notifications bar.

- `notify(level, kind, dedupe_key, message, call_id=None)`: upsert by `dedupe_key` — if it exists and is unresolved, increment `count`, update `last_seen` and `message`; if resolved, reopen it.
- `resolve(dedupe_key)`: set `resolved_at`.

| Kind | Level | When | Auto-resolves when |
|---|---|---|---|
| `call_failed:<call_id>` | error | attempt_count ≥ 3 | the call succeeds |
| `call_expired:<call_id>` | error | call becomes expired | never (admin marks read) |
| `auth_failed:ringcentral` / `auth_failed:zoho` | error | token refresh fails | next successful API call |
| `poller_stale` | warning | no successful poll for 30 min | next successful poll |
| `backlog_old` | warning | oldest pending selected call > 12 h old | backlog clears |
| `disk_low` | warning | free disk < `MIN_FREE_DISK_GB` | disk OK again |
| `no_calls` | warning | no new calls for 24 h on a weekday (Mon–Sat IST) | next new call |
| `rule_inactive:<rule_id>` | info | an agent rule's extension is disabled/deleted, or a rule matched nothing for 30 days | rule matches again or is removed |

---

## 11. Health checks (`app/health.py`)

Run inside the poller; store the latest result (a small `health` row or `runs` details). Checks: RingCentral token OK, Zoho token OK, last poll time, last worker heartbeat (worker updates a heartbeat every loop), queue sizes per status, oldest pending call, free disk, CPU load average, average transcription speed (audio minutes per wall-clock minute over the last 24 h).

---

## 12. Dashboard

Flask app factory in `app/dashboard`, served by `passenger_wsgi.py`. Server-rendered Jinja pages, minimal JS.

### Layout

Top bar on every page: app name, navigation, **notifications bell with unread count**, user menu.

**Notifications bar:** clicking the bell opens a dropdown/panel listing unresolved and recent notifications (level colour, message, count, last seen in IST, link to the call). Actions: mark one / all as read. Polls `GET /api/notifications/summary` every **30 seconds** to update the count without reloading.

### Pages and routes

| Route | Page | Role |
|---|---|---|
| `/login`, `/logout` | Login (email + password) | — |
| `/` | **Overview**: counts today / 7 days by status, minutes transcribed, queue sizes, oldest pending, last poll, worker heartbeat, health badge (green/amber/red) | viewer |
| `/calls` | **Calls list**: filters (date range, status, agent, direction, selected/not selected, matched/unmatched), search by number, 50 per page, masked numbers | viewer |
| `/calls/<id>` | **Call detail**: all fields, why selected, status history (from audit/runs), last error, next attempt time, Zoho link, transcript preview if `DASHBOARD_SHOW_TRANSCRIPTS=true` | viewer |
| `POST /calls/<id>/transcribe` | Manual pick of a not-selected call | admin |
| `POST /calls/transcribe-bulk` | Manual pick of several calls | admin |
| `POST /calls/<id>/retry` | Retry now | admin |
| `/rules` | **Selection rules**: list, add (pick a person from `rc_extensions` or type a number), set direction, pause/resume, delete, "apply to last N days" | admin |
| `/notifications` | Full notifications history with filters | viewer |
| `/health` | Health details | admin |
| `/users` | Manage dashboard users, roles, passwords, unlock | admin |
| `GET /api/notifications/summary` | JSON `{unread, items:[...latest 10]}` | viewer |
| `POST /api/notifications/<id>/read`, `POST /api/notifications/read-all` | | viewer |

Every admin action writes to `audit_log`.

### Dashboard security

- HTTPS only; secure, HttpOnly, SameSite=Lax cookies; idle timeout `SESSION_IDLE_MINUTES`.
- Argon2 password hashing; lock account for 15 min after 5 failed logins.
- **Password rule** (decision 2026-12-03): at least 6 characters, with a capital letter, a small letter and a number. Enforced wherever a password is set (Users page, Account page, `create_admin.py`, `INITIAL_ADMIN_PASSWORD`); defined once in `app/password_policy.py`.
- **No second factor:** users sign in with the email and password an admin set for them (decision 2026-12-03, replacing the earlier TOTP requirement for admins). Lockout, idle timeout, HTTPS and the optional IP allowlist still apply; `DASHBOARD_ALLOWED_IPS` is strongly recommended.
- CSRF on all POST forms and JSON POSTs.
- Optional IP allowlist (`DASHBOARD_ALLOWED_IPS`).
- The dashboard process **never** loads Whisper or calls RingCentral/Zoho, except the rules page reading the cached `rc_extensions` table.

---

## 13. Security and privacy rules (apply everywhere)

- Secrets only in `.env`, exactly as in §5.1. Never commit `.env`, never log secrets, never put secrets in URLs.
- Cached access tokens encrypted with Fernet (`TOKEN_ENCRYPTION_KEY`).
- Logs: no transcript text, no tokens, masked phone numbers. Daily rotation, 30 days.
- Audio deleted after sync; local transcripts deleted after 30 days.
- Parameterized SQL only (SQLAlchemy).
- RingCentral scopes: ReadCallLog, ReadCallRecording, ReadAccounts. Nothing else.

---

## 14. Deployment

Write `README.md` with step-by-step setup, and the files in `deploy/`:

- `calltx-worker.service`: `User=<cpanel user>`, `WorkingDirectory`, `EnvironmentFile=.env`, `ExecStart=venv/bin/python scripts/worker.py`, `Restart=always`, `RestartSec=10`, `Nice=10`, `CPUQuota=` configurable (default 400%).
- `calltx-poll.service` + `calltx-poll.timer`: `OnCalendar=*:0/5`, `ExecStart=/usr/bin/flock -n /tmp/calltx-poll.lock venv/bin/python scripts/poll.py`.
- `calltx-catchup.service` + `calltx-catchup.timer`: `OnCalendar=*-*-* 20:30:00 UTC` (= 02:00 IST), `Persistent=true`.
- `passenger_wsgi.py` for cPanel Setup Python App.
- README must cover: installing Python 3.11 and ffmpeg, venv, creating `.env` from `.env.example` and setting `chmod 600`, running `scripts/check_env.py`, `alembic upgrade head`, pre-downloading the Whisper model, `scripts/create_admin.py` (then removing `INITIAL_ADMIN_PASSWORD` from `.env`), enabling units, deploying updates (`git pull` → `pip install` → `alembic upgrade head` → restart worker → restart Python app), and how to read logs.

---

## 15. Testing

- `pytest` with **no real network calls** — mock RingCentral and Zoho with `responses`, using anonymized fixtures in `tests/fixtures/`.
- Required tests:
  - phone normalization and masking
  - call log parsing (inbound, outbound, internal, multi-leg, missing recording)
  - selection rules (agent, number, direction, inactive rule, manual pick, apply-to-past)
  - status transitions and the retry schedule (with `freezegun`)
  - resume from `failed_step`; 429 and 401 handling; expiry
  - Zoho: duplicate check, contact vs lead vs unmatched, owner fallback, attachment-only retry
  - notifications: dedupe, count, auto-resolve, reopen
  - poller idempotency (same page twice → no duplicates; checkpoint only after success)
  - dashboard: login, lockout, roles, CSRF, notifications API
- Transcriber tests use a tiny model (`tiny`) and a short sample WAV, marked `@pytest.mark.slow`.
- `ENV=staging` must allow running the full pipeline with Zoho writes disabled (log what would be sent instead).
- `ENV=demo` runs the dashboard on seeded fake data with no RingCentral, Zoho or Whisper settings required.
- A test scans the repository for likely secrets (long random strings, `-----BEGIN`, `eyJ`-style JWTs, `1000.` Zoho tokens) outside `.env.example` and fails if any are found.

---

## 16. Build phases

Work **one phase at a time**. At the end of each phase: run the tests, then stop and give me a short summary of what was built, what was assumed, and anything I need to do (for example which `.env` keys to fill in, or server steps). Do not start the next phase until I confirm.

**Order: frontend first, then backend.** The dashboard is built and reviewed first on demo data, so we agree on how it looks and works before any API integration. The backend phases then fill the same database tables the dashboard already reads, so the dashboard should need little or no change later.

Every phase starts by checking that `.env.example` lists every setting that phase uses, and that no secret appears anywhere outside `.env` (§5.1).

**Phase 1 — Project skeleton + database + dashboard (frontend) on demo data**
- Project structure, `.gitignore` (including `.env` and `.env.*` except `.env.example`), `requirements.txt`, `app/config.py` with per-component validation, logging, `.env.example`, `scripts/check_env.py`.
- All database models and the first Alembic migration (§6) — the dashboard needs the real schema from day one.
- `scripts/seed_demo.py`: fills the database with realistic **fake** data: ~300 calls across all statuses (synced, failed with different steps and attempt counts, not selected, skipped, expired), 8–10 fake RingCentral extensions, a few selection rules, ~15 notifications at all levels (some read, some resolved), runs, and audit entries. Fake names and numbers only (e.g. `+91 90000 0XXXX`). Refuses to run unless `ENV=demo` (demo data is local only; staging and production dashboards and jobs refuse a database containing it). `--clear` removes demo data, and only acts on a database that contains it.
- `scripts/create_admin.py`: creates the first admin from `INITIAL_ADMIN_EMAIL` / `INITIAL_ADMIN_PASSWORD` in `.env`, then tells me to remove the password line. `--reset-password` sets that existing user's password to `INITIAL_ADMIN_PASSWORD`, unlocks and re-activates it (role unchanged, audited); for a forgotten or locked-out admin.
- The full dashboard from §12: login, lockout, layout and top bar, **notifications bell + panel** (polling every 30 s), Overview, Calls list with filters and search, Call detail, Transcribe/Retry actions, Selection rules page, Notifications history, Health (showing demo values), Users, audit log.
- Admin actions (manual pick, retry, rule changes, mark read) **really update the database** — they just do nothing further until the backend exists.
- `passenger_wsgi.py` so it can run under cPanel; also runnable locally with `flask run`.
- Tests: auth, lockout, roles, CSRF, every route returns 200 for the right role and 403 for the wrong one, notifications API, admin actions change the right rows, secret-scan test.
- Done when: with `ENV=demo`, I can log in, click through every page with seeded data, and use every button. **Stop here for my review of the UI.**

**Phase 2 — Whisper benchmark (go/no-go)**
- `scripts/benchmark_whisper.py`: takes a folder of audio files and a list of models (`large-v3`, `large-v3-turbo`, `medium`), prints per file and per model: audio length, time taken, speed ratio, detected language; writes transcripts side by side to compare; prints CPU/RAM info.
- Done when: I can run it on the server with real recordings and choose the model.

**Phase 3 — RingCentral: poller, selection, downloader**
- `ringcentral_client.py` (JWT auth with keys from `.env` via `config`, encrypted token cache, call log paging, extensions, download with not-ready handling).
- `phone.py`, `selection.py`, `retry.py`, `notifications.py`, `health.py`, poller, downloader, `rc_extensions` sync.
- The dashboard now shows real calls and real extensions on the Selection rules page.
- Done when: `scripts/poll.py` stores real calls, applies rules, downloads selected recordings, and failures retry per §9 and appear in the notifications bar.

**Phase 4 — Transcription worker**
- `transcriber.py`, worker loop with `SKIP LOCKED`, leases, heartbeat, graceful shutdown, priority for new calls.
- Done when: selected calls go `downloaded → transcribed` automatically and failures retry per §9.

**Phase 5 — Zoho sync**
- `zoho_client.py` (keys from `.env` via `config`), sync step, unmatched handling, attachment-only retry, cleanup, catch-up and backfill scripts, `zoho_users` sync.
- Done when: in staging mode the payloads are logged correctly; in production mode test calls appear in Zoho without duplicates.

**Phase 6 — Deployment + hardening**
- systemd units (secrets only via `EnvironmentFile=`), README, log rotation, `.env` permission check, final security review against §5.1 and §13, remove or lock down demo mode in production.
- Done when: a fresh server can be set up by following the README alone, and the secret-scan test passes.

---

## 17. Coding conventions

- Type hints everywhere; small functions; docstrings on public functions.
- All external calls go through the client modules; no `requests` calls elsewhere.
- Every pipeline step is **idempotent** and safe to re-run.
- All times as timezone-aware UTC `datetime`; convert to IST only for display.
- Use `logging`, never `print` (except CLI scripts' summaries).
- No new dependencies without a reason noted in the phase summary.
- If something in this brief is unclear or conflicts with what an API actually does, **stop and ask** rather than guess. Note every assumption in the phase summary.

---

## 18. Open decisions (use the defaults until told otherwise)

| Decision | Default |
|---|---|
| Whisper model | `large-v3` (change after the Phase 2 benchmark) |
| English translation | off |
| Unmatched callers | `unlinked` |
| Transcripts visible on dashboard | off |
| Initial selection rules | none — admin adds them on the dashboard |
| Backfill | not run automatically; run `scripts/backfill.py` manually |
