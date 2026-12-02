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

**Contents:** [Server setup](#server-setup-step-by-step) ·
[Operations](#operations) · [Reference](#reference) ·
[Local demo](#local-demo-windows--mac--linux) · [Tests](#tests) ·
[Project layout](#project-layout)

---

## Server setup (step by step)

Target: an InMotion dedicated server with cPanel/WHM, AlmaLinux (check with
`cat /etc/os-release`), root SSH access.

In the commands below, `USER` is the cPanel account that will own the app.
`calls.example.com` is the dashboard subdomain. Lines marked **(root)** run as
root; everything else runs as `USER` (`su - USER`).

### 0. Before you start

- **Hardware:** 4+ CPU cores and 8 GB RAM at least (16 GB if you will use
  `large-v3`), plus 10 GB+ free disk for models and temporary audio. No GPU
  needed.
- **Outbound HTTPS** from the server to `platform.ringcentral.com`,
  `media.ringcentral.com`, `accounts.zoho.in` and `www.zohoapis.in` (use your
  Zoho data centre's domains), plus `huggingface.co` once, to download the
  Whisper model. No inbound connections are needed except the dashboard.
- **Credentials**, created in steps 9 and 10:
  - a RingCentral JWT app
  - a Zoho Self Client
  - a custom field on Zoho **Calls** for the RingCentral call id

### 1. System packages (root)

```bash
dnf install -y python3.11 python3.11-devel git
python3.11 --version          # must be 3.11 or newer
```

`ffmpeg` is **optional**: faster-whisper ships its own audio decoder. Install
it only if you want to inspect or convert recordings by hand:

```bash
dnf install -y epel-release
dnf install -y https://mirrors.rpmfusion.org/free/el/rpmfusion-free-release-$(rpm -E %rhel).noarch.rpm
dnf install -y ffmpeg
```

### 2. PostgreSQL database

1. If cPanel has no *PostgreSQL Databases* page yet: **WHM → SQL Services →
   Configure PostgreSQL → Install** (root).
2. In **cPanel → PostgreSQL Databases**:
   - create a database (e.g. `calltx`, which becomes `USER_calltx`)
   - create a database user with a strong password
   - add the user to the database with **ALL privileges**
3. Your `DATABASE_URL` will be
   `postgresql+psycopg://USER_calltxuser:PASSWORD@localhost:5432/USER_calltx`.
   If the password contains `@ : / ? # %`, URL-encode those characters
   (`@` → `%40`), or use a long password of letters and digits only.

### 3. Get the code (outside `public_html`)

```bash
cd ~
git clone https://github.com/hiranya25/RC-Transcripts.git calltx
cd ~/calltx
```

The repository is private, so use a GitHub deploy key or personal access
token. The project must **not** live inside `public_html`.

### 4. Python environment and the dashboard app

**If cPanel shows "Setup Python App"** (CloudLinux):

1. **cPanel → Setup Python App → Create application:**
   - Python version **3.11**
   - Application root: `calltx`
   - Application URL: `calls.example.com`
   - Application startup file: `passenger_wsgi.py`
   - Application entry point: `application`
2. cPanel creates a virtualenv, usually `/home/USER/virtualenv/calltx/3.11`.
   Use it for everything below (`VENV=/home/USER/virtualenv/calltx/3.11`).
3. If cPanel replaced `passenger_wsgi.py`, restore it:
   `git checkout -- passenger_wsgi.py`.
4. Do **not** enter any settings in cPanel's "Environment variables" fields.
   The app reads `.env`.

**If there is no "Setup Python App"** (plain cPanel):

1. In **WHM → EasyApache 4**, install `ea-ruby27-mod_passenger` and
   `ea-apache24-mod_env`.
2. Create a venv: `python3.11 -m venv ~/calltx/venv` (`VENV=/home/USER/calltx/venv`).
3. Register the app in **cPanel → Application Manager**: deployment domain
   `calls.example.com`, base URL `/`, path `calltx`.

Then install the packages:

```bash
$VENV/bin/python -m pip install --upgrade pip
$VENV/bin/python -m pip install -r requirements.txt
```

### 5. Create `.env`

```bash
cd ~/calltx
cp .env.example .env
chmod 600 .env
nano .env
```

Fill in:

| Key | Value |
|---|---|
| `ENV` | `staging` for the first test run (step 11), then `production` |
| `DATABASE_URL` | from step 2 |
| `RC_CLIENT_ID`, `RC_CLIENT_SECRET`, `RC_JWT` | step 9 |
| `ZOHO_*` | step 10 (and set the URLs for your data centre) |
| `WHISPER_MODEL`, `WHISPER_CPU_THREADS` | step 8 |
| `INITIAL_ADMIN_EMAIL`, `INITIAL_ADMIN_PASSWORD` | the first dashboard admin (12+ characters) |
| `DASHBOARD_ALLOWED_IPS` | optional: office / VPN addresses allowed to open the dashboard |

Leave `AUDIO_DIR`, `TRANSCRIPT_DIR`, `WHISPER_MODEL_DIR` and `LOG_DIR` empty
to use the folders inside the project. Keep each comment on its **own line**:
systemd would read an inline `# comment` as part of the value. Leave
`SECRET_KEY` and `TOKEN_ENCRYPTION_KEY` as the `YOUR_…` placeholders and
generate them:

```bash
$VENV/bin/python scripts/check_env.py --generate-missing-keys   # writes them into .env, prints nothing secret
$VENV/bin/python scripts/check_env.py --component all --db      # checks every setting + the database connection
```

`check_env.py` never prints a value. It reports *configured / missing* and
warns about common mistakes: file permissions, inline comments, the admin
password left in `.env`, or the app inside `public_html`. Steps 9 and 10
fill in the RingCentral and Zoho keys. Until then, the `all` check will list
them as missing.

### 6. Create the tables

```bash
$VENV/bin/python -m alembic upgrade head
```

### 7. First dashboard admin

```bash
$VENV/bin/python scripts/create_admin.py
nano .env        # now DELETE the INITIAL_ADMIN_PASSWORD line
```

### 8. Choose the Whisper model

Run the [benchmark](#choosing-the-whisper-model-benchmark) with 5–10 real
recordings, set `WHISPER_MODEL` and `WHISPER_CPU_THREADS` in `.env`, then
pre-download the chosen model so the first call doesn't wait for it:

```bash
$VENV/bin/python scripts/benchmark_whisper.py --download-only --models large-v3-turbo   # your choice
```

### 9. RingCentral app

In the RingCentral Developer Console:

1. Create a **REST API App** with the **JWT auth flow** and only these
   scopes: **ReadCallLog, ReadCallRecording, ReadAccounts**.
2. Create a **JWT credential** for a user who is an **admin**. The
   account-wide call log needs admin rights.
3. Put the Client ID, Client Secret and JWT in `.env` (`RC_CLIENT_ID`,
   `RC_CLIENT_SECRET`, `RC_JWT`).

Then load the list of people for the Rules page:

```bash
$VENV/bin/python scripts/check_env.py --component poller --db
$VENV/bin/python scripts/poll.py --sync-extensions
```

### 10. Zoho CRM app

1. In Zoho CRM, create a custom field on the **Calls** module for the
   RingCentral call id (single line; ideally **unique**). Put its API name in
   `ZOHO_RC_CALL_ID_FIELD` (default `RC_Call_ID`).
2. In the API Console for your data centre (e.g. https://api-console.zoho.in),
   create a **Self Client**. Generate a code with the scopes below and
   exchange it for a refresh token as described in Zoho's *Self Client*
   guide:

   ```
   ZohoCRM.modules.calls.ALL,ZohoCRM.modules.contacts.READ,ZohoCRM.modules.leads.ALL,ZohoCRM.modules.attachments.ALL,ZohoCRM.users.READ,ZohoCRM.coql.READ,ZohoSearch.securesearch.READ
   ```

3. Fill in `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN` and
   `ZOHO_DEFAULT_OWNER_EMAIL`. Optionally set `ZOHO_CRM_WEB_URL`
   (e.g. `https://crm.zoho.in/crm/orgNNNNNNN`) for "Open in Zoho" links on the
   dashboard.

```bash
$VENV/bin/python scripts/check_env.py --component all --db
```

### 11. Dashboard, rules, and a staging test run

1. **HTTPS:** in **cPanel → SSL/TLS Status** run AutoSSL for
   `calls.example.com`, and in **cPanel → Domains** turn on **Force HTTPS
   Redirect**.
2. **Restart the app:** use the cPanel button, or
   `mkdir -p ~/calltx/tmp && touch ~/calltx/tmp/restart.txt`.
3. **Sign in** at `https://calls.example.com`. The admin sets up two-factor
   sign-in on first login by scanning the QR code with an authenticator app.
4. **Health page:** check that every key you need shows *configured*.
5. **Rules page:** add the people and customer numbers whose calls should be
   transcribed.
6. **Staging run.** With `ENV=staging` in `.env`, run one cycle by hand:

   ```bash
   $VENV/bin/python scripts/poll.py
   $VENV/bin/python scripts/worker.py --once
   grep "STAGING" logs/worker.log        # the Zoho records it WOULD create (no transcript text, masked numbers)
   ```

7. **One real call.** Set `ENV=production`, run the two commands again for
   one call, open it in Zoho and check:
   - the **Call Duration** is correct. If it isn't, switch
     `ZOHO_CALL_DURATION_FORMAT` between `mm:ss` and `hh:mm`.
   - it is linked to the right Contact or Lead.
   - the transcript is attached.

### 12. Background services (root)

Use the virtualenv path from step 4 (root's shell doesn't have `$VENV`):

```bash
bash /home/USER/calltx/deploy/install_units.sh USER /home/USER/calltx /home/USER/virtualenv/calltx/3.11 400%
systemctl list-timers 'calltx-*'
```

This installs and starts:

- `calltx-worker.service`: always on, transcribes and syncs to Zoho
  (restarts after 10 s if it stops; CPU capped at the last argument, 400% =
  4 cores).
- `calltx-poll.timer`: runs the RingCentral poll every 5 minutes.
- `calltx-catchup.timer`: daily at 02:00 IST; re-checks 7 days, refreshes the
  user lists, cleans up.
- `/etc/logrotate.d/calltx`: rotates the log files daily and keeps 30 days.

The units read secrets **only** from `.env` (`EnvironmentFile=`). Never add
`Environment=KEY=value` lines for secrets.

### 13. Optional: backfill the last 90 days

```bash
$VENV/bin/python scripts/backfill.py        # or --days 30
```

Only calls matching your rules are queued. New calls always go first.

### 14. Final checklist

- [ ] `scripts/check_env.py --component all --db` passes with no warnings.
- [ ] `ls -l .env` shows `-rw-------`, and `INITIAL_ADMIN_PASSWORD` is gone.
- [ ] `ENV=production`, and `DEV_AUTO_LOGIN` is absent or `false`. The app
      refuses to start otherwise.
- [ ] The dashboard is HTTPS only, and the admin has two-factor sign-in on.
- [ ] `systemctl list-timers 'calltx-*'` shows both timers, and the dashboard
      Overview shows *Last poll* within 5 minutes and a fresh *Worker
      heartbeat*.
- [ ] Database backups are on (see below).

---

## Operations

| What | How |
|---|---|
| Is it healthy? | Dashboard **Overview** / **Health**; the bell lists problems (from the 3rd failed attempt) |
| Log files | `~/calltx/logs/poll.log`, `worker.log`, `catchup.log`, `dashboard.log`: rotated daily, 30 days kept, no secrets, no transcript text, masked numbers |
| Live worker output | `journalctl -u calltx-worker -f` (root) |
| Next poll / catch-up | `systemctl list-timers 'calltx-*'` |
| Pause everything | `systemctl stop calltx-worker calltx-poll.timer calltx-catchup.timer` (root); `start` to resume |
| Run something now | `systemctl start calltx-poll.service` / `calltx-catchup.service` (root) |

**Updating to a new version:**

```bash
cd ~/calltx && git pull
$VENV/bin/python -m pip install -r requirements.txt
$VENV/bin/python -m alembic upgrade head
touch ~/calltx/tmp/restart.txt                    # restart the dashboard (or the cPanel button)
```

Then, as **(root)**:

```bash
systemctl restart calltx-worker
bash /home/USER/calltx/deploy/install_units.sh USER /home/USER/calltx /home/USER/virtualenv/calltx/3.11 400%   # only if deploy/ changed
```

**Backups:** the database holds call metadata, customer phone numbers and the
audit log. Include it in cPanel backups, or run
`pg_dump USER_calltx > backup.sql` daily. Back up `.env` separately and
securely. If `TOKEN_ENCRYPTION_KEY` is lost, cached tokens renew by
themselves, but admins must set up two-factor sign-in again (another admin can
reset it on the Users page).

**Changing credentials:** edit `.env`, then `systemctl restart calltx-worker`.
The poll picks up the change on its next run. Changing `SECRET_KEY` signs
everyone out.

**Troubleshooting:**

| Symptom | Likely cause / fix |
|---|---|
| Bell: *RingCentral sign-in failed* | `RC_*` values wrong or the JWT expired; the user must be an admin; app scopes |
| Bell: *Zoho token refresh failed* / scope message | `ZOHO_*` values or data centre URLs; regenerate the refresh token with the scopes in step 10 |
| *No successful RingCentral poll* | `systemctl status calltx-poll.timer`; `logs/poll.log` |
| Worker heartbeat late | `systemctl status calltx-worker`; `journalctl -u calltx-worker`; RAM (model too big?) |
| Calls stuck in *Failed* at Zoho sync with `INVALID_DATA: <field>` | That field's value or permissions in Zoho (e.g. `Owner` not an active user) |
| Wrong call duration in Zoho | Switch `ZOHO_CALL_DURATION_FORMAT` |
| *Free disk space is low* | Free space, or lower `TRANSCRIPT_LOCAL_RETENTION_DAYS`; audio is deleted after each sync |
| App says *database contains demo data* | Production never runs on seeded demo data; point `DATABASE_URL` at the real database |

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
tokens and TOTP secrets, plus password hashes.

| `ENV` | Meaning |
|---|---|
| `production` | Everything live; PostgreSQL required; demo data refused; auto sign-in impossible |
| `staging` | Full pipeline, but Zoho writes are only logged |
| `demo` | Dashboard on seeded fake data; SQLite allowed; `DEV_AUTO_LOGIN` possible (local only) |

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
venv/bin/python scripts/seed_demo.py            # ~300 fake calls; --reset to refresh
venv/bin/python -m flask --app app.dashboard run
```

Open http://localhost:5000.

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
app/dashboard/             Flask app: routes, auth (Argon2, TOTP, lockout), templates, static
app/users.py · audit.py · crypto.py · phone.py · logging_setup.py · demo.py · benchmark.py
scripts/                   poll, worker, catchup, backfill, check_env, create_admin, seed_demo, benchmark_whisper
deploy/                    systemd units, logrotate config, install_units.sh
passenger_wsgi.py          dashboard entry point for cPanel
docs/SECURITY_REVIEW.md    security review against CLAUDE.md §5.1 / §13
```
