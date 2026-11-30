# Call Transcripts (calltx)

Finds recorded RingCentral calls, transcribes the selected ones with self-hosted
Whisper, and saves the transcript to the matching Contact/Lead in Zoho CRM.
An admin dashboard shows every call, the selection rules, health and a
notifications bar. The full brief is in [CLAUDE.md](CLAUDE.md).

> **Status: Phase 1** — project skeleton, database schema and the dashboard on
> demo data. The RingCentral poller, Whisper worker and Zoho sync come in later
> phases; the server setup guide (systemd, cPanel) is completed in Phase 6.

---

## Try the dashboard locally (demo data)

Requires Python 3.11+. Commands are for Linux/macOS; on Windows use
`venv\Scripts\python` instead of `venv/bin/python`.

```bash
python3.11 -m venv venv
venv/bin/python -m pip install -r requirements-dev.txt

cp .env.example .env          # then edit .env (see below)
chmod 600 .env
```

In `.env`, set:

| Key | Value for a local demo |
|---|---|
| `ENV` | `demo` |
| `DATABASE_URL` | `sqlite:///storage/demo.db` (quickest), or a PostgreSQL URL |
| `INITIAL_ADMIN_EMAIL` | your email |
| `INITIAL_ADMIN_PASSWORD` | a password of at least 12 characters |
| `DASHBOARD_SHOW_TRANSCRIPTS` | `true` if you want to see the demo transcript preview |

Leave `SECRET_KEY` and `TOKEN_ENCRYPTION_KEY` as they are and let the script
generate them (they are written straight into `.env`, never printed):

```bash
venv/bin/python scripts/check_env.py --generate-missing-keys
venv/bin/python scripts/check_env.py --db        # validates .env; never prints values
venv/bin/python -m alembic upgrade head          # creates the tables
venv/bin/python scripts/create_admin.py          # then delete INITIAL_ADMIN_PASSWORD from .env
venv/bin/python scripts/seed_demo.py             # ~300 fake calls, rules, notifications…
venv/bin/python -m flask --app app.dashboard run
```

Open http://localhost:5000 and sign in. Admins must set up two-factor sign-in
on first login: scan the QR code with an authenticator app (Google
Authenticator, Microsoft Authenticator, 1Password…).

Seeded times are relative to when you ran the seed. Re-run
`scripts/seed_demo.py --reset` to refresh them (dashboard users are kept).
The seed script refuses to run unless `ENV=demo` or `ENV=staging`.

## Tests

```bash
venv/bin/python -m pytest                                   # SQLite, no setup needed
venv/bin/python -m pytest --pg-url postgresql+psycopg://user@localhost/calltx_test
```

`--pg-url` runs the same suite on PostgreSQL. **All tables in that database are
dropped**, so use a throwaway database. Tests never read `.env`: every key and
password is generated inside the test setup. `tests/test_repo_rules.py` fails
if anything that looks like a secret is committed, or if any module other than
`app/config.py` reads environment variables.

## Configuration

Every setting is in `.env` (template: [.env.example](.env.example)). Settings
are validated per component, so the dashboard starts without RingCentral, Zoho
or Whisper keys. Secrets never appear in code, logs, the database (except
encrypted short-lived tokens and TOTP secrets), or the dashboard. The Health
page shows only "configured / missing".

## Project layout

```
app/config.py           the only module that reads environment variables
app/db.py               SQLAlchemy models (schema in CLAUDE.md §6)
app/phone.py            phone normalization and masking
app/selection.py        rule matching, manual pick, apply-rule-to-past
app/notifications.py    notify / resolve / read (no emails)
app/users.py            Argon2 passwords, lockout, TOTP
app/demo.py             fake demo data (used by scripts/seed_demo.py)
app/dashboard/          Flask app factory, routes, templates, static files
migrations/             Alembic (URL comes from .env, not alembic.ini)
scripts/                check_env, create_admin, seed_demo
passenger_wsgi.py       entry point for cPanel "Setup Python App"
```

## Deploying the dashboard on cPanel (outline — full guide in Phase 6)

1. Put the project **outside `public_html`**, e.g. `/home/USER/calltx`.
2. cPanel → *Setup Python App*: Python 3.11, application root = the project
   folder, startup file `passenger_wsgi.py`, entry point `application`.
3. Create `.env` there (`chmod 600`). Do **not** use cPanel's
   environment-variable fields for secrets.
4. `pip install -r requirements.txt`, `alembic upgrade head`,
   `scripts/create_admin.py`, then restart the app.
5. Turn on AutoSSL and *Force HTTPS Redirect* for the subdomain. Outside
   `ENV=demo` the session cookie is HTTPS-only.
