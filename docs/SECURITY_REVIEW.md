# Security review — calltx

Reviewed against CLAUDE.md §5.1 (secrets), §12 (dashboard security) and §13
(security and privacy) at the end of Phase 6. Each requirement links to where it
is implemented and how it is checked. Residual risks and recommendations are at
the end.

Status key: **OK**: implemented and covered by an automated test. **OK
(manual)**: implemented; verify on the server. **Risk**: accepted or open
item, see the end.

## 1. Secrets (§5.1)

| Requirement | Where | Status |
|---|---|---|
| Every secret is read from `.env` only; **only `app/config.py` reads environment variables** | `app/config.py`; `tests/test_repo_rules.py::test_only_config_reads_environment` scans the repo | OK |
| No hard-coded secrets in code, tests, fixtures, docs or units | `tests/test_repo_rules.py::test_no_secrets_in_repository` (private keys, JWT-like strings, Zoho `1000.` tokens, high-entropy strings); fixtures use obvious fakes; tests generate keys at runtime | OK |
| Secret settings have no defaults; missing → fail fast naming the key, never the value | `load_settings` builds the error from key names only; `tests/test_config.py::test_missing_secret_names_key_not_value` | OK |
| `.env`, `.env.*` (except `.env.example`) in `.gitignore` from the first commit | `.gitignore`; `test_gitignore_protects_env`, `test_env_not_tracked_by_git` | OK |
| `.env` permissions `600`, owned by the cPanel user | `scripts/check_env.py` warns when wider; `deploy/install_units.sh` fixes the mode and owner | OK (manual) |
| systemd loads secrets with `EnvironmentFile=`, never `Environment=KEY=value` | `deploy/*.service`; `tests/test_deploy.py::test_services_load_secrets_only_from_env_file` | OK |
| cPanel app loads `.env` through `config.py`; nothing in cPanel's env-var UI | `passenger_wsgi.py` → `create_app()` → `load_settings`; [DEPLOY.md](../DEPLOY.md) step 7 | OK (manual) |
| Secrets never logged, printed, displayed or returned | `Secret` wrapper prints `***`; `RedactingFormatter` removes every configured secret value, bearer / JWT / Zoho tokens and DB passwords (tracebacks included); the Health page shows *configured / missing* only; tests in `test_config.py`, `test_services.py`, `test_ringcentral.py`, `test_zoho.py`, `test_routes.py::test_health_never_shows_secret_values`, `test_deploy.py::test_logs_redact_in_files` | OK |
| Only short-lived access tokens (encrypted) and password hashes in the DB; long-lived credentials never | `oauth_tokens` holds Fernet-encrypted access tokens only. The RingCentral refresh token is discarded; the Zoho refresh token stays in `.env`. Passwords are Argon2 hashes. `test_token_cached_encrypted_and_reused` | OK |
| Tests never use a real `.env` | Settings are built from explicit mappings with generated values (`tests/conftest.py::fake_env`) | OK |
| Secrets never in URLs | RingCentral sign-in uses Basic auth + form body; the Zoho refresh uses a **form body** (Zoho's docs show query parameters; deliberately not followed); `test_token_refresh_uses_form_body_not_url` | OK |

## 2. Dashboard (§12)

| Requirement | Where | Status |
|---|---|---|
| HTTPS only; Secure, HttpOnly, SameSite=Lax cookies | `create_app` cookie flags (Secure except `ENV=demo`); HSTS header outside demo; HTTPS itself via AutoSSL + *Force HTTPS Redirect* ([DEPLOY.md](../DEPLOY.md) step 5.3); `test_session_cookie_flags_in_production` | OK / OK (manual) |
| Idle timeout `SESSION_IDLE_MINUTES` | `_idle_timeout`; background bell polling does not count as activity; `test_idle_timeout` | OK |
| Argon2 hashing; lock for 15 min after 5 failures | `app/users.py`; the same generic message for unknown emails, with equal hashing work; `test_lockout_after_five_failures`, `test_admin_lockout_still_applies` | OK |
| ~~TOTP required for admins~~: **removed by decision on 2026-12-03**; sign-in is email + password | No second factor (see risk 1). Roles are re-checked on every request; `test_admin_signs_in_with_password_only`, `test_no_two_factor_pages`, `test_role_change_applies_on_next_request`. Migration `0002` dropped the stored TOTP secrets | Risk (accepted) |
| CSRF on all POST forms and JSON POSTs | Flask-WTF `CSRFProtect` app-wide; JSON uses the `X-CSRFToken` header; `test_csrf_required`, `test_json_post_needs_csrf_header` | OK |
| Optional IP allowlist | `DASHBOARD_ALLOWED_IPS` (IPs or CIDR); `TestIpAllowlist` | OK |
| Roles enforced on every route | `@login_required` / `@admin_required`; `test_routes.py` checks every page and every admin POST for 403 | OK |
| Every admin action audited | `audit()` on every admin route, plus sign-ins and sign-outs | OK |
| Dashboard never loads Whisper or calls RingCentral / Zoho | The dashboard imports neither client; only the Rules page reads the cached `rc_extensions` table | OK |
| Other web hardening | Content-Security-Policy `'self'` only (Pico.css vendored, no CDN); `X-Frame-Options: DENY`; `nosniff`; `Cache-Control: no-store` on pages; open-redirect protection on `next`; transcript preview limited to `TRANSCRIPT_DIR` (path-traversal test); Jinja auto-escaping; no debug mode | OK |
| Demo conveniences cannot reach production | `DEV_AUTO_LOGIN` rejected unless `ENV=demo` (and then localhost only); `seed_demo.py` refuses production; the production dashboard, poller and worker refuse a database with demo data; `test_deploy.py` | OK |

## 3. Security and privacy (§13)

| Requirement | Where | Status |
|---|---|---|
| Cached access tokens encrypted with Fernet | `app/crypto.py`, both clients | OK |
| Logs: no transcript text, no tokens, masked numbers; daily rotation, 30 days | Transcript text is never passed to a logger (only metrics); the Zoho staging log replaces `Description` with a character count; numbers masked by the formatter; `deploy/calltx.logrotate` (daily, `rotate 30`) + `WatchedFileHandler` | OK |
| Audio deleted after sync; local transcripts deleted after 30 days | `cleanup_call` after every sync; `daily_cleanup` (keeps transcripts not yet in Zoho); `test_daily_cleanup` | OK |
| Parameterized SQL only | SQLAlchemy everywhere; the only text SQL is constant with bound parameters (advisory locks, `SELECT 1`). The one string-built query, Zoho COQL (not SQL), accepts only `[A-Za-z0-9._:@+-]` values; `test_coql_query_and_empty` | OK |
| RingCentral scopes: ReadCallLog, ReadCallRecording, ReadAccounts only | The client uses only call-log, extension and recording-content endpoints; [DEPLOY.md](../DEPLOY.md) step 11 | OK (manual) |
| Tokens sent only to the right hosts | RingCentral bearer only to `https://*.ringcentral.com`; Zoho token only to the `ZOHO_API_BASE` host; tests cover both | OK |
| Files private to the service user | systemd `UMask=0077` (audio, transcripts, logs `0600`); the installer creates folders `0700` | OK (manual) |
| Explicit timeouts on every external request | `app/http.py` (connect 10 s / read 120 s; downloads 600 s; uploads 300 s) | OK |

## 4. Residual risks and recommendations

1. **No second factor (accepted on 2026-12-03).** A stolen or guessed admin
   password is enough to change rules and users, retry calls and read call
   data. What still protects the accounts:
   - Argon2 hashes and passwords of 6+ characters with a capital letter, a
     small letter and a number (the minimum was lowered from 12 to 6 on
     2026-12-03; longer passwords are still accepted and much harder to guess)
   - a 15-minute lockout after 5 failures
   - HTTPS-only cookies and the idle timeout
   - the optional IP allowlist

   *Recommendations:* set `DASHBOARD_ALLOWED_IPS` to office/VPN addresses (the
   strongest single control now), keep admins few and their passwords long and
   unique, and review the **Audit log** for unexpected sign-ins.
2. **Login throttling is per account, not per IP.** Someone guessing one common
   password across many emails is not slowed down. With few accounts the
   exposure is small. *Recommendation:* set `DASHBOARD_ALLOWED_IPS` to office
   and VPN addresses (`check_env.py` reminds you in production), or enable
   cPHulk / ModSecurity on the server.
3. **HTTPS is enforced by cPanel, not the app.** The app sends Secure cookies
   and HSTS, but the plain-HTTP redirect relies on *Force HTTPS Redirect*.
   Verify it once after setup ([DEPLOY.md](../DEPLOY.md) steps 5.3 and 18).
4. **Call data at rest:** transcripts and audio are plain files on the server
   (mode `0600`, short-lived). The database holds customer numbers and the
   audit log. Protect server backups and **back up `.env` separately**:
   whoever has `.env` and a database dump can decrypt the cached API tokens.
5. **By design, some full data is visible:**
   - Zoho `Description` carries a transcript excerpt.
   - Admins can view the raw RingCentral record (full phone numbers) on the
     call detail page.
   - With `DASHBOARD_SHOW_TRANSCRIPTS=true`, every dashboard user can read
     transcripts. It is off by default, and `check_env.py` warns when it is on
     in production.
6. **Rotating `TOKEN_ENCRYPTION_KEY`** only invalidates cached API tokens,
   which renew by themselves.
7. **Dependencies are pinned** (`requirements.txt`). *Recommendation:* run
   `pip install pip-audit && pip-audit -r requirements.txt` monthly and
   update.
8. **Not yet exercised against the live services:** RingCentral and Zoho
   behaviour is verified against their documentation and mocked responses. Run
   the staging and single-call checks in [DEPLOY.md](../DEPLOY.md) step 15 before enabling the
   timers.
