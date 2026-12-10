# Deploying calltx on cPanel / WHM

A step-by-step guide to installing **calltx** on a cPanel/WHM dedicated server
(AlmaLinux / CentOS-family) and running it in production. Follow the steps in
order. Each step says **where** it happens.

| Tag | Where | Who |
|---|---|---|
| 🛠 **WHM** | WHM web interface, or SSH as `root` | server administrator |
| 🖥 **cPanel** | cPanel web interface of the account that owns the app | account owner |
| ⌨ **Terminal** | SSH (or **cPanel → Advanced → Terminal**) **as the cPanel user**, not root | account owner |

Placeholders used throughout:

| Placeholder | Meaning | Example |
|---|---|---|
| `USER` | the cPanel account that owns the app | `amipi` |
| `calls.example.com` | the dashboard's subdomain | `calls.amipi.com` |
| `VENV` | the Python virtualenv folder (created in step 7) | `/home/USER/virtualenv/calltx/3.11` |

> **Secrets go only in `/home/USER/calltx/.env`.** Never put them in cPanel's
> "Environment variables" fields, in systemd files, in tickets, email or chat.

---

## Contents

1. [Before you start](#1-before-you-start)
2. [Python 3.11](#2--whm-python-311)
3. [PostgreSQL](#3--whm-postgresql)
4. [Shell access and outbound HTTPS](#4--whm-shell-access-and-outbound-https)
5. [Subdomain, database and SSL](#5--cpanel-subdomain-database-and-ssl)
6. [Get the code](#6--terminal-get-the-code)
7. [Create the Python app (dashboard)](#7--cpanel-create-the-python-app-dashboard)
8. [Install the Python packages](#8--terminal-install-the-python-packages)
9. [Create `.env`](#9--terminal-create-env)
10. [Database tables and the first admin](#10--terminal-database-tables-and-the-first-admin)
11. [RingCentral app](#11-ringcentral-app)
12. [Zoho CRM app](#12-zoho-crm-app)
13. [Choose and download the Whisper model](#13--terminal-choose-and-download-the-whisper-model)
14. [Start the dashboard](#14--cpanel-start-the-dashboard)
15. [Test run: staging, then one real call](#15--terminal-test-run-staging-then-one-real-call)
16. [Background services](#16--whm-background-services)
17. [Optional: backfill the last 90 days](#17--terminal-optional-backfill-the-last-90-days)
18. [Go-live checklist](#18-go-live-checklist)
19. [Operations: updates, logs, backups, troubleshooting](#19-operations)

---

## 1. Before you start

**Server**

- cPanel/WHM with root access (check the OS with `cat /etc/os-release`).
- 4+ CPU cores and 8 GB RAM at least (16 GB for the `large-v3` model), plus
  10 GB+ free disk. No GPU needed.

**Accounts you will need**

- RingCentral: an **admin** user (to create a JWT app; the account-wide call
  log needs admin rights).
- Zoho CRM: an administrator (to create a custom field and an API client).
- GitHub access to the private repository (a deploy key or access token).

**Time:** about 1–2 hours, plus the Whisper benchmark (step 13).

---

## 2. 🛠 WHM: Python 3.11

As `root`:

```bash
cat /etc/os-release                         # AlmaLinux 8 or 9 expected
dnf install -y python3.11 python3.11-devel git
python3.11 --version                        # 3.11 or newer
```

`ffmpeg` is **not required**: the transcription library ships its own audio
decoder. Install it only if you want to inspect or convert recordings by hand
(`dnf install -y epel-release`, then RPM Fusion, then `dnf install -y ffmpeg`).

---

## 3. 🛠 WHM: PostgreSQL

If cPanel does not yet have a **PostgreSQL Databases** page:

1. **WHM → SQL Services → Configure PostgreSQL → Install / Upgrade.**
2. Wait for the install to finish, then click **Create Config** if WHM offers
   it.

---

## 4. 🛠 WHM: shell access and outbound HTTPS

1. **Shell for the cPanel user:** **WHM → Account Functions → Manage Shell
   Access** → give `USER` a normal shell, or use **cPanel → Terminal**
   instead. All ⌨ Terminal steps run as `USER`.
2. **Outbound HTTPS (port 443)** must be allowed from the server to:
   - `platform.ringcentral.com` and `media.ringcentral.com`
   - `accounts.zoho.in` and `www.zohoapis.in` (or your Zoho data centre's domains)
   - `huggingface.co` (one-time Whisper model download)
   - `github.com` (to fetch the code)

   With CSF, check `TCP_OUT` contains `443`. No **inbound** ports are needed
   besides the normal web server.

---

## 5. 🖥 cPanel: subdomain, database and SSL

**5.1 Subdomain:** **cPanel → Domains → Create A New Domain** →
`calls.example.com`. Keep the suggested document root. The app does **not**
live there.

**5.2 Database:** **cPanel → Databases → PostgreSQL Databases:**

1. **Create New Database:** `calltx` (cPanel names it `USER_calltx`).
2. **Add New User:** e.g. `calltxapp` (becomes `USER_calltxapp`), with a long
   password. Prefer letters and digits only, or URL-encode the symbols
   `@ : / ? # %` later (`@` → `%40`).
3. **Add User to Database:** `USER_calltxapp` → `USER_calltx`, **ALL
   privileges**.

Your connection string, needed in step 9:

```
postgresql+psycopg://USER_calltxapp:PASSWORD@localhost:5432/USER_calltx
```

**5.3 SSL:**

1. **cPanel → Security → SSL/TLS Status** → select `calls.example.com` →
   **Run AutoSSL**.
2. **cPanel → Domains** → turn **Force HTTPS Redirect** on for
   `calls.example.com`.

---

## 6. ⌨ Terminal: get the code

The project must live in the home folder, **not** inside `public_html` or the
subdomain's document root.

```bash
cd ~
git clone https://github.com/hiranya25/RC-Transcripts.git calltx
cd ~/calltx && ls          # app/  deploy/  scripts/  passenger_wsgi.py  requirements.txt …
```

Clone **before** step 7, so cPanel uses the existing folder.

---

## 7. 🖥 cPanel: create the Python app (dashboard)

Your server has one of two options.

### Option A: "Setup Python App" (CloudLinux servers)

**cPanel → Software → Setup Python App → Create Application:**

| Field | Value |
|---|---|
| Python version | **3.11** |
| Application root | `calltx` |
| Application URL | `calls.example.com` (leave the path empty) |
| Application startup file | `passenger_wsgi.py` |
| Application entry point | `application` |
| Environment variables | **leave empty**: the app reads `.env` |

Click **Create**. The page then shows the virtualenv command, for example:

```
source /home/USER/virtualenv/calltx/3.11/bin/activate && cd /home/USER/calltx
```

Your `VENV` is `/home/USER/virtualenv/calltx/3.11`.

cPanel may have replaced `passenger_wsgi.py` with its own template. Restore
the project's version:

```bash
cd ~/calltx && git checkout -- passenger_wsgi.py && git status --short   # should print nothing
```

Leave the app **stopped**, or ignore errors, until step 14.

### Option B: no "Setup Python App" (plain cPanel)

1. 🛠 **WHM → Software → EasyApache 4 → Customize → Apache Modules**: install
   **`ea-apache24-mod_env`**. Under **Ruby via Passenger** (or **Additional
   Packages**), install **`ea-ruby27-mod_passenger`**. Provision.
2. ⌨ Create the virtualenv: `python3.11 -m venv ~/calltx/venv`. Your `VENV`
   is `/home/USER/calltx/venv`.
3. 🖥 **cPanel → Software → Application Manager → Register Application:**
   - Name: `calltx`
   - Deployment domain: `calls.example.com`
   - Base application URL: `/`
   - Application path: `calltx`
   - Deployment environment: **Production**
   - Environment variables: none

---

## 8. ⌨ Terminal: install the Python packages

```bash
VENV=/home/USER/virtualenv/calltx/3.11        # or /home/USER/calltx/venv (Option B)
cd ~/calltx
$VENV/bin/python -m pip install --upgrade pip
$VENV/bin/python -m pip install -r requirements.txt
```

The transcription packages are large, so this takes a few minutes. Use the
terminal rather than cPanel's "Run Pip Install" button, which can time out.

---

## 9. ⌨ Terminal: create `.env`

```bash
cd ~/calltx
cp .env.example .env
chmod 600 .env
nano .env
```

Fill in what you have now. The RingCentral, Zoho and Whisper values come in
steps 11–13.

| Key | Value |
|---|---|
| `ENV` | `staging` for now (step 15 switches to `production`) |
| `DATABASE_URL` | from step 5.2 |
| `INITIAL_ADMIN_EMAIL` | the first dashboard admin's email |
| `INITIAL_ADMIN_PASSWORD` | 6+ characters with a capital letter, a small letter and a number (removed again in step 10) |
| `DASHBOARD_ALLOWED_IPS` | optional: office/VPN IPs or ranges allowed to open the dashboard |
| `ZOHO_ACCOUNTS_URL`, `ZOHO_API_BASE` | your Zoho data centre (`.in`, `.com`, `.eu` …) |

Rules for `.env`:

- **Folders:** leave `AUDIO_DIR`, `TRANSCRIPT_DIR`, `WHISPER_MODEL_DIR` and
  `LOG_DIR` empty, which uses folders inside `~/calltx`.
- **Comments:** keep every comment on **its own line**. The background
  services would read an inline `# …` as part of the value.
- **Keys:** leave `SECRET_KEY` and `TOKEN_ENCRYPTION_KEY` as their `YOUR_…`
  placeholders and let the script generate them.

```bash
$VENV/bin/python scripts/check_env.py --generate-missing-keys   # writes both keys into .env; prints no values
$VENV/bin/python scripts/check_env.py --db                      # checks the dashboard settings + database connection
```

`check_env.py` never prints a value. It shows *configured / missing* and warns
about common mistakes.

---

## 10. ⌨ Terminal: database tables and the first admin

```bash
cd ~/calltx
$VENV/bin/python -m alembic upgrade head        # creates the tables
$VENV/bin/python scripts/create_admin.py        # creates the admin from INITIAL_ADMIN_EMAIL / _PASSWORD
nano .env                                       # DELETE the INITIAL_ADMIN_PASSWORD line now
```

---

## 11. RingCentral app

In the **RingCentral Developer Console** (developers.ringcentral.com), signed
in as an admin:

1. **Create App → REST API App**, auth: **JWT auth flow**.
2. Scopes: **ReadCallLog**, **ReadCallRecording**, **ReadAccounts**, and
   nothing else.
3. Create a **JWT credential** for an **admin** user.
4. Put the values in `.env`:
   - `RC_CLIENT_ID`
   - `RC_CLIENT_SECRET`
   - `RC_JWT`
   - `RC_SERVER_URL`: production `https://platform.ringcentral.com`, or the sandbox `https://platform.devtest.ringcentral.com` for testing

⌨ Check it and load the list of people (used by the Rules page):

```bash
$VENV/bin/python scripts/check_env.py --component poller --db
$VENV/bin/python scripts/poll.py --sync-extensions
```

---

## 12. Zoho CRM app

1. **Custom field:** in Zoho CRM go to **Setup → Customization → Modules and
   Fields → Calls → add a Single Line field**, e.g. "RC Call ID". Tick **Do
   not allow duplicate values** if offered. Note its **API name** (Setup →
   Developer Hub → APIs → API names) and put it in `ZOHO_RC_CALL_ID_FIELD`
   (default `RC_Call_ID`).
2. **API client:** in the **Zoho API Console** for your data centre
   (`https://api-console.zoho.in`, `.com`, …) → **Add Client → Self Client**.
3. **Generate a code:** in the Self Client's **Generate Code** tab, use these
   scopes (one line), a 10-minute duration and a description, then copy the
   code:

   ```
   ZohoCRM.modules.calls.ALL,ZohoCRM.modules.contacts.READ,ZohoCRM.modules.leads.ALL,ZohoCRM.modules.attachments.ALL,ZohoCRM.users.READ,ZohoCRM.coql.READ,ZohoSearch.securesearch.READ
   ```

4. **Exchange the code for a refresh token** within 10 minutes, following
   Zoho's *Self Client → Generate tokens* instructions. Use your data centre's
   accounts URL and send the values as form fields, so the secret is not
   saved in shell history or proxy logs.
5. **Put the values in `.env`:**
   - `ZOHO_CLIENT_ID`
   - `ZOHO_CLIENT_SECRET`
   - `ZOHO_REFRESH_TOKEN`
   - `ZOHO_DEFAULT_OWNER_EMAIL`: the CRM user who owns calls whose agent has no CRM account
   - optionally `ZOHO_CRM_WEB_URL` (e.g. `https://crm.zoho.in/crm/orgNNNNNNN`) for "Open in Zoho" links
   - optionally `ZOHO_UNMATCHED_MODE=create_lead`, to create a Lead for unknown callers instead of leaving the call unlinked

⌨ `$VENV/bin/python scripts/check_env.py --component all --db` should now
pass, apart from Whisper choices you haven't made yet.

---

## 13. ⌨ Terminal: choose and download the Whisper model

1. Download 5–10 typical recordings from RingCentral (Hindi, English, mixed;
   short and long). Put them in `~/benchmark-audio/`, outside `public_html`.
2. Benchmark (start with 3 files; `large-v3` on a CPU can be slow):

   ```bash
   $VENV/bin/python scripts/benchmark_whisper.py ~/benchmark-audio --max-files 3
   ```

3. Read the summary (speed, peak RAM, *audio hours per day*), and open
   `benchmark_results/<date-time>/side_by_side.html` to compare transcript
   quality.
4. Set `WHISPER_MODEL` and `WHISPER_CPU_THREADS` in `.env`, then download the
   chosen model so the first call doesn't wait:

   ```bash
   $VENV/bin/python scripts/benchmark_whisper.py --download-only --models large-v3-turbo   # your choice
   rm -rf ~/benchmark-audio ~/calltx/benchmark_results        # they contain real call content
   ```

**Rule of thumb:** one worker must transcribe your daily *selected* call audio
with 2–3× headroom. Among the models fast enough, pick the one whose Hindi and
Hinglish read best.

---

## 14. 🖥 cPanel: start the dashboard

1. **Restart the app:**
   - Option A: **Setup Python App → calltx → Restart**.
   - Option B: ⌨ `mkdir -p ~/calltx/tmp && touch ~/calltx/tmp/restart.txt`.
2. Open **https://calls.example.com** and sign in with the admin email and
   password from step 10.
3. **Health:** every key you filled in shows *configured*.
4. **Rules:** add the people and customer numbers whose calls should be
   transcribed.
5. **Users:** add the other dashboard users, each with an email and a
   temporary password (6+ characters with a capital letter, a small letter and a number) that you hand over in person. Viewers
   can see but not change anything. Users change their password under **My
   account**.

Sign-in is **email + password only** (no authenticator app). Keep admin
passwords long and unique, keep the number of admins small, and set
`DASHBOARD_ALLOWED_IPS` to your office/VPN addresses if you can.

If the page shows an error, see
[Troubleshooting](#troubleshooting): usually `.env`, the database, or the
startup file.

---

## 15. ⌨ Terminal: test run (staging, then one real call)

**Staging** (`ENV=staging`) runs everything but only *logs* what it would send
to Zoho:

```bash
cd ~/calltx
$VENV/bin/python scripts/poll.py               # finds calls, applies rules, downloads selected recordings
$VENV/bin/python scripts/worker.py --once      # transcribes them and "syncs" them (logged only)
grep STAGING logs/worker.log                   # the Zoho records it WOULD create (no transcript text, masked numbers)
```

Check the dashboard. Selected calls should show *Synced to Zoho*, with a
transcript preview if you set `DASHBOARD_SHOW_TRANSCRIPTS=true`.

**One real call.** Set `ENV=production` in `.env`, make or wait for one short
call that matches a rule, then:

```bash
$VENV/bin/python scripts/poll.py && $VENV/bin/python scripts/worker.py --once --max-calls 1
```

Open it in Zoho (**Calls** module, or the dashboard's *Open in Zoho* link) and
check:

- **Call Duration** is correct. If it isn't, set
  `ZOHO_CALL_DURATION_FORMAT=hh:mm` (default `mm:ss`); later calls use the new
  format.
- It is linked to the right **Contact** or **Lead**.
- The **transcript is attached** and the description starts with it.

Restart the dashboard after changing `ENV` (step 14.1).

---

## 16. 🛠 WHM: background services

As `root`, with the real paths. Root's shell doesn't know `$VENV`.

```bash
bash /home/USER/calltx/deploy/install_units.sh USER /home/USER/calltx /home/USER/virtualenv/calltx/3.11 400%
#                                              ^user ^project folder      ^virtualenv (step 7)             ^worker CPU cap (400% = 4 cores)
```

It checks the folder, the virtualenv and `.env`, then fixes `.env`
permissions. It installs and starts:

| Unit | What it does |
|---|---|
| `calltx-worker.service` | always on: transcribes and syncs to Zoho; restarts after 10 s if it stops |
| `calltx-poll.timer` | runs the RingCentral poll every 5 minutes |
| `calltx-catchup.timer` | daily at 02:00 IST: re-checks the last 7 days, refreshes user lists, cleans up |
| `/etc/logrotate.d/calltx` | rotates `~/calltx/logs/*.log` daily and keeps 30 days |

Check:

```bash
systemctl status calltx-worker --no-pager
systemctl list-timers 'calltx-*'
```

Within 5 minutes the dashboard Overview shows a recent **Last poll** and
**Worker heartbeat**. Running the installer again is safe; do it after any
change in `deploy/`.

---

## 17. ⌨ Terminal: optional, backfill the last 90 days

Only after your rules are in place:

```bash
$VENV/bin/python scripts/backfill.py           # or: --days 30
```

It loads every recorded call RingCentral still has and queues the matching
ones. New calls always go first. It is safe to run again.

---

## 18. Go-live checklist

- [ ] `$VENV/bin/python scripts/check_env.py --component all --db` passes with **no warnings**.
- [ ] `ls -l ~/calltx/.env` shows `-rw-------`, and `INITIAL_ADMIN_PASSWORD` is gone.
- [ ] `ENV=production`, and `DEV_AUTO_LOGIN` is absent or `false` (production refuses to start otherwise).
- [ ] `http://calls.example.com` redirects to **https**; admin passwords are long and unique; `DASHBOARD_ALLOWED_IPS` set if possible.
- [ ] The project is **outside** `public_html` (`check_env.py` warns if not).
- [ ] `systemctl list-timers 'calltx-*'` lists both timers; the Overview shows a fresh poll and heartbeat.
- [ ] One real call verified in Zoho (duration, link, attachment).
- [ ] Database backups on, and `.env` backed up **separately and securely** (see below).
- [ ] Benchmark recordings and `benchmark_results/` deleted.

---

## 19. Operations

### Everyday

| Task | How |
|---|---|
| Is it healthy? | Dashboard **Overview** and **Health**; the 🔔 bell lists problems |
| Log files | `~/calltx/logs/poll.log`, `worker.log`, `catchup.log`, `dashboard.log`: daily rotation, 30 days, no secrets, no transcript text |
| Live worker output | 🛠 `journalctl -u calltx-worker -f` |
| Next runs | 🛠 `systemctl list-timers 'calltx-*'` |
| Run a poll / catch-up now | 🛠 `systemctl start calltx-poll.service` / `calltx-catchup.service` |
| Pause everything | 🛠 `systemctl stop calltx-worker calltx-poll.timer calltx-catchup.timer` (`start` to resume) |
| Restart the dashboard | 🖥 Setup Python App → Restart, or ⌨ `touch ~/calltx/tmp/restart.txt` |

### Updating to a new version

⌨ as `USER`:

```bash
cd ~/calltx
git pull
$VENV/bin/python -m pip install -r requirements.txt
$VENV/bin/python -m alembic upgrade head
touch ~/calltx/tmp/restart.txt              # restart the dashboard
```

🛠 then as `root`:

```bash
systemctl restart calltx-worker
bash /home/USER/calltx/deploy/install_units.sh USER /home/USER/calltx /home/USER/virtualenv/calltx/3.11 400%   # only if deploy/ changed
```

**Rolling back:**

1. `git log --oneline` to find the previous version.
2. `git checkout <commit>`, then reinstall packages and restart as above.
3. Database migrations: if the new version added one, run
   `$VENV/bin/python -m alembic downgrade -1` **before** checking out the old
   code. Take a database backup first.

### Backups

- **Database:** holds call metadata, customer phone numbers and the audit
  log. Include it in cPanel/WHM backups, or dump it daily:
  `pg_dump USER_calltx | gzip > ~/backups/calltx-$(date +%F).sql.gz`.
- **`.env`:** back it up **separately and securely**, never next to the
  database dump. Whoever has both could decrypt the cached API tokens.
- **If `TOKEN_ENCRYPTION_KEY` is lost:** blank it in `.env` and run
  `check_env.py --generate-missing-keys`; cached tokens renew automatically.
- **Forgotten dashboard password:** another admin sets a temporary one on the
  **Users** page (this also unlocks the account). If no admin can sign in, use
  the server's terminal:
  1. In `.env`, set `INITIAL_ADMIN_EMAIL` to the account's email and
     `INITIAL_ADMIN_PASSWORD` to a new password (6+ characters with a capital letter, a small letter and a number).
  2. Run `$VENV/bin/python scripts/create_admin.py --reset-password`. This sets
     the password, clears any lockout and re-activates the account. The role
     is unchanged, and the reset is recorded in the Audit log.
  3. Delete the `INITIAL_ADMIN_PASSWORD` line from `.env` again.

### Changing credentials

Edit `.env`, then:

- 🛠 `systemctl restart calltx-worker`
- 🖥 restart the dashboard (step 14.1)

The poll and catch-up pick up the change on their next run. Changing
`SECRET_KEY` signs every dashboard user out.

### Troubleshooting

| Symptom | Check |
|---|---|
| Dashboard shows a cPanel/Passenger error page | 🖥 Setup Python App → the app's log (or `~/calltx/logs/dashboard.log`): usually a `.env` problem (`check_env.py --db`), the database URL, or `passenger_wsgi.py` replaced by cPanel (`git checkout -- passenger_wsgi.py`) |
| *Invalid configuration — missing required setting(s): …* | Fill in the named key in `.env`; `check_env.py` lists every missing key |
| *database contains demo data* | Staging and production never run on demo data. Point `DATABASE_URL` at the real database, or run `scripts/seed_demo.py --clear` (only ever deletes a database that contains demo data) |
| 🔔 *RingCentral sign-in failed* | `RC_*` values; the JWT user must be an admin; app scopes (step 11) |
| 🔔 *Zoho token refresh failed* / scope message | `ZOHO_*` values and data centre URLs; regenerate the refresh token with the scopes in step 12 |
| 🔔 *No successful RingCentral poll …* | 🛠 `systemctl status calltx-poll.timer calltx-poll.service`; `logs/poll.log` |
| Worker heartbeat old | 🛠 `systemctl status calltx-worker`; `journalctl -u calltx-worker -n 100`; RAM (try a smaller model) |
| Calls *Failed at Zoho sync: INVALID_DATA: Owner* (or another field) | That field in Zoho, e.g. the owner must be an active CRM user (`ZOHO_DEFAULT_OWNER_EMAIL`) |
| Wrong call duration in Zoho | Switch `ZOHO_CALL_DURATION_FORMAT` between `mm:ss` and `hh:mm` |
| 🔔 *Free disk space is low* | Free space; audio is deleted after each sync; lower `TRANSCRIPT_LOCAL_RETENTION_DAYS` |
| `install_units.sh: Not the project folder` / `No Python virtualenv` | Use the real paths from steps 6 and 7 |

More detail on each component (poller, worker, Zoho mapping, retries,
notifications) is in [README.md](README.md#reference). The security review is
in [docs/SECURITY_REVIEW.md](docs/SECURITY_REVIEW.md).
