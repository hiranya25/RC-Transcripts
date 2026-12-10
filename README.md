# Call Transcripts (calltx)

Finds recorded RingCentral calls, transcribes the selected ones with self-hosted
Whisper (Hindi, English and mixed), and saves the transcript to the matching
Contact or Lead in Zoho CRM. An admin dashboard shows every call, the selection
rules, health and a notifications bar. Nothing is emailed. The full brief is in
[CLAUDE.md](CLAUDE.md) and the security review in
[docs/SECURITY_REVIEW.md](docs/SECURITY_REVIEW.md).

```
RingCentral ──(every 5 min: poll.py)──► calls table ──► download recording
                                                  │
                         worker.py (always on): transcribe with Whisper ──► Zoho CRM Call + transcript ──► delete audio
                                                  │
                         dashboard (cPanel Python app) ◄── reads the same database
```

**Contents:** [Deployment (DEPLOY.md)](DEPLOY.md) · [Reference](#reference) ·
[Local demo](#local-demo-windows--mac--linux) · [Tests](#tests) ·
[Project layout](#project-layout)

---

## Deployment and operations

**→ See [DEPLOY.md](DEPLOY.md)** for the complete cPanel/WHM guide:

- Python 3.11, PostgreSQL, the subdomain and SSL
- the cPanel Python app (dashboard)
- `.env` and the RingCentral and Zoho apps
- choosing the Whisper model
- a staging test run
- the systemd background services and the go-live checklist
- updates, logs, backups and troubleshooting

---

## Reference

### Choosing the Whisper model (benchmark)

Run this **on the server** with a handful of real recordings. It shows how
fast each model runs on that hardware, how much RAM it needs and which
language it detects, and lets you compare transcript quality.

1. Download 5–10 representative recordings from RingCentral (Hindi, English
   and mixed; short and long calls). Put them in a folder **outside
   `public_html`**, e.g. `/home/USER/benchmark-audio/`.
2. Optional: pre-download the models (large-v3 is about 3 GB, medium 1.5 GB,
   large-v3-turbo 1.6 GB):
   `$VENV/bin/python scripts/benchmark_whisper.py --download-only`
3. Run it. Start with 2–3 files, because large-v3 on a CPU can be slower than
   real time:

   ```bash
   $VENV/bin/python scripts/benchmark_whisper.py /home/USER/benchmark-audio --max-files 3
   $VENV/bin/python scripts/benchmark_whisper.py /home/USER/benchmark-audio --models large-v3-turbo,medium --threads 8
   ```

   Options: `--models` (default `large-v3,large-v3-turbo,medium`), `--threads`,
   `--compute-type`, `--language hi`, `--translate`, `--max-files`, `--output`.
4. Read the results:
   - **Console:** CPU/RAM/GPU details, one line per file (length, time taken,
     speed, language), and a summary per model with peak RAM and *audio hours
     per day* (what one worker could transcribe in 24 h).
   - **`benchmark_results/<date-time>/side_by_side.html`:** every model's
     transcript in 30-second windows. Judge the Hindi/Hinglish quality here.
5. Set `WHISPER_MODEL` / `WHISPER_CPU_THREADS` in `.env`. Then **delete the
   recordings and `benchmark_results/`**, because they contain real call
   content.

How to decide: the speed must comfortably exceed your daily volume of
*selected* call audio (e.g. 4 h of selected calls a day needs at least about
0.2× real time; aim for 2–3× headroom). Among the models fast enough, choose
the one whose transcripts read best.

### Poller: `scripts/poll.py` (every 5 minutes)

- **Lock:** takes a lock (systemd `flock` plus a PostgreSQL advisory lock), so two polls never overlap.
- **People list:** refreshes the cached extensions when they are more than a day old.
- **Fetch:** reads the call log (`view=Detailed`, recorded calls only) from the last checkpoint minus `RC_POLL_OVERLAP_MINUTES` (first run: the last 24 h), following every page.
- **Store:** inserts new calls without ever duplicating one.
- **Select:** skips internal calls, calls shorter than `RC_MIN_CALL_SECONDS` and calls without a recording. A person rule or customer-number rule selects the rest.
- **Checkpoint:** saved only after every page is stored.
- **Download:** fetches up to 20 due recordings into `AUDIO_DIR`, newest first.
  - A recording that isn't ready yet is retried in 5 minutes without counting as a failure.
  - A 404 for a call older than 89 days marks it *expired*.
- **Health:** runs the health checks (Health page and system notifications).

### Worker: `scripts/worker.py` (always on)

- **One call at a time:** calls from the last 24 h come first (newest first), then older or backfilled calls. Several workers can run safely: each call is leased to one worker (`FOR UPDATE SKIP LOCKED`, 2-hour lease).
- **Steps:** *Downloaded* → transcribe (Whisper model loaded once) → *Transcribed* → Zoho sync → *Synced* → audio deleted.
- **Transcript files:** `TRANSCRIPT_DIR/<call id>.txt`, plus `.en.txt` when `WHISPER_TRANSLATE_TO_ENGLISH=true` and the call isn't English. A silent call is still a success ("(no speech detected)").
- **Failures:** resume at the failed step; a Zoho error never re-runs Whisper.
- **Heartbeat:** updated every 30 s, even during a long transcription.
- **Stopping:** `systemctl stop` (SIGTERM) releases the current call without counting a failure.

### Zoho sync (per call, §7.6)

- **Duplicate check:** looks for a Zoho Call whose `ZOHO_RC_CALL_ID_FIELD` equals the RingCentral id, using Zoho's Query API (COQL), which has no search-index delay.
- **Customer:** found in Contacts, then Leads, by phone (compared on the last 10 digits of every phone field; if several match, the most recently modified wins).
- **Owner:** the agent's email mapped to a Zoho user, else `ZOHO_DEFAULT_OWNER_EMAIL`.
- **Call record:** `Subject`, `Call_Type`, `Call_Start_Time` (IST with offset), `Call_Duration`, `Owner`, the RingCentral id field, and `Description` (the first `ZOHO_DESCRIPTION_MAX_CHARS` characters of the transcript).
  - It is linked to a Contact with `Who_Id`, or to a Lead with `What_Id` and `$se_module=Leads`.
  - Its id is saved immediately, so a crash can never create a second one.
- **Attachments:** the transcript and translation are attached. If only the upload fails, only the upload is retried.
- **Unmatched callers:** `ZOHO_UNMATCHED_MODE=unlinked` creates the Call with no link and an `[Unmatched]` subject. `create_lead` creates a Lead ("Unknown caller") and links the Call to it.
- **Writes only when `ENV=production`.** Staging and demo read from Zoho but only log the payload.

### Daily catch-up and backfill

- **`scripts/catchup.py`** (02:00 IST):
  - re-fetches the last 7 days of the call log, the same way the poller does
  - refreshes the RingCentral extension and Zoho user caches
  - deletes local transcripts older than `TRANSCRIPT_LOCAL_RETENTION_DAYS`, but only once they are in Zoho
  - deletes stray audio and `.part` files
  - deletes runs older than 90 days and resolved notifications older than 30 days
- **`scripts/backfill.py`** (run once by hand): loads the last
  `RC_RECORDING_RETENTION_DAYS` days and applies the rules. It is idempotent.

### Retries and notifications

Every step retries after a failure: 5 min → 15 min → 1 h → 3 h → every 6 h,
forever while the recording can still exist. Rate limits (HTTP 429) wait
without counting as an attempt. A 401 refreshes the token once; if that fails,
an *auth failed* notification appears. From the 3rd failed attempt a call
appears in the bell; the notification clears itself when the call succeeds.

| Notification | When it appears |
|---|---|
| *Call failed* | A call has failed 3+ times |
| *Call expired* | A recording is gone from RingCentral |
| *Sign-in failed* | RingCentral or Zoho rejected the credentials |
| *Poller stale* | No successful poll for 30 min |
| *Backlog old* | The oldest pending call has waited more than 12 h |
| *Disk low* | Free disk is below `MIN_FREE_DISK_GB` |
| *No calls* | No new calls for 24 h on Mon–Sat (IST) |
| *Rule inactive* | A person rule's extension is disabled, or a rule matched nothing for 30 days |

### Configuration

Every setting lives in `.env` (template with comments:
[.env.example](.env.example)), and `app/config.py` is the only code that reads
it. Settings are validated per component, so the dashboard starts without
RingCentral, Zoho or Whisper keys. Secrets never appear in code, logs, the
dashboard or the database. The only exceptions are encrypted short-lived access
API tokens, plus password hashes.

| `ENV` | Meaning |
|---|---|
| `production` | Everything live; PostgreSQL required; demo data refused; auto sign-in impossible |
| `staging` | Full pipeline on real calls, but Zoho writes are only logged; demo data refused |
| `demo` | Your own computer only: dashboard on seeded fake data; SQLite allowed; `DEV_AUTO_LOGIN` possible |

---

## Local demo (Windows / Mac / Linux)

Requires Python 3.11+. On Windows use `venv\Scripts\python`.

```bash
python -m venv venv
venv/bin/python -m pip install -r requirements-dev.txt
cp .env.example .env
```

In `.env` set `ENV=demo` and `DATABASE_URL=sqlite:///storage/demo.db`, plus
`INITIAL_ADMIN_EMAIL` / `INITIAL_ADMIN_PASSWORD`. Optionally set
`DASHBOARD_SHOW_TRANSCRIPTS=true`, or `DEV_AUTO_LOGIN=true` to skip sign-in on
your own computer (demo only). Then:

```bash
venv/bin/python scripts/check_env.py --generate-missing-keys
venv/bin/python -m alembic upgrade head
venv/bin/python scripts/create_admin.py
venv/bin/python scripts/seed_demo.py            # ~300 fake calls; --reset to refresh, --clear to remove
venv/bin/python -m flask --app app.dashboard run
```

Open http://localhost:5000.

Forgot the password? Put a new one (6+ characters with a capital letter, a small letter and a number) in `INITIAL_ADMIN_PASSWORD`,
then run `venv/bin/python scripts/create_admin.py --reset-password`. It also
unlocks the account.

## Tests

```bash
venv/bin/python -m pytest                                   # SQLite, no setup needed
venv/bin/python -m pytest --pg-url postgresql+psycopg://user@localhost/calltx_test
venv/bin/python -m pytest --run-slow                        # also runs the real Whisper 'tiny' model (~75 MB download)
```

Notes:

- **`--pg-url`** runs the same suite on PostgreSQL and **drops every table in
  that database**, so use a throwaway one.
- **No network:** RingCentral and Zoho are mocked with anonymized fixtures in
  `tests/fixtures/`.
- **No real `.env`:** tests never read it.
- **Repository rules:** `tests/test_repo_rules.py` fails if anything that looks
  like a secret is committed, or if any module other than `app/config.py`
  reads environment variables.

## Project layout

```
app/config.py              the only module that reads environment variables
app/db.py                  SQLAlchemy models (schema: CLAUDE.md §6) · migrations/ (Alembic)
app/ringcentral_client.py  JWT sign-in, call log, extensions, recording download
app/zoho_client.py         token refresh, COQL, search, users, create record, attachments
app/transcriber.py         faster-whisper wrapper (model loaded once)
app/calllog.py             call-log record → calls row (customer number, agent, internal)
app/selection.py           selection rules, manual pick, apply-rule-to-past
app/retry.py               retry schedule, failure / success / expiry handling
app/notifications.py       notifications bar (no emails) · app/health.py health checks
app/pipeline/              poll · download · transcribe · zoho_sync · cleanup · catchup (+ backfill)
app/worker.py              worker loop: leases, priority, heartbeat, graceful stop
app/dashboard/             Flask app: routes, auth (Argon2 passwords, lockout), templates, static
app/users.py · audit.py · crypto.py · phone.py · logging_setup.py · demo.py · benchmark.py
scripts/                   poll, worker, catchup, backfill, check_env, create_admin, seed_demo, benchmark_whisper
deploy/                    systemd units, logrotate config, install_units.sh
passenger_wsgi.py          dashboard entry point for cPanel
docs/SECURITY_REVIEW.md    security review against CLAUDE.md §5.1 / §13
```
