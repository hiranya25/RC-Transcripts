"""Thin Zoho CRM REST client (CLAUDE.md §7.6). Checked against the Zoho CRM v7 docs.

* Access token from the refresh token: ``POST {ZOHO_ACCOUNTS_URL}/oauth/v2/token``,
  ``grant_type=refresh_token``. Credentials go in the **form body**, never the URL.
  Only the 1-hour access token is cached, encrypted, in ``oauth_tokens``.
* ``Authorization: Zoho-oauthtoken …``; 401 → one refresh + retry, then AuthError.
* Rate limit (HTTP 429 or code ``TOO_MANY_REQUESTS``) → RateLimited (60 s default;
  Zoho documents no Retry-After).
* Duplicate checks use the **Query API (COQL)**, which — unlike search — has no
  indexing delay for records created moments ago.
* The token is only ever sent to the configured ``ZOHO_API_BASE`` host.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests
from sqlalchemy.orm import Session, sessionmaker

from app.config import ZOHO, Settings
from app.crypto import DecryptionError, decrypt, encrypt
from app.db import OAuthToken
from app.http import API_TIMEOUT, ApiError, AuthError, NotFound, RateLimited, parse_retry_after, short_error_text
from app.timeutil import utcnow

log = logging.getLogger(__name__)

PROVIDER = "zoho"
TOKEN_REFRESH_MARGIN = timedelta(minutes=5)
DEFAULT_RATE_LIMIT_WAIT = 60.0
UPLOAD_TIMEOUT = (10, 300)
_SAFE_COQL_VALUE = re.compile(r"^[A-Za-z0-9._:@+-]{1,200}$")


class ZohoRecordError(ApiError):
    """Zoho rejected a record (e.g. INVALID_DATA, MANDATORY_NOT_FOUND, DUPLICATE_DATA)."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None, status: int = 400) -> None:
        super().__init__(message, status)
        self.code = code
        self.details = details or {}


def _error_message(code: str, details: dict[str, Any] | None, message: str | None) -> str:
    field = (details or {}).get("api_name") or (details or {}).get("api_names")
    parts = [f"Zoho API {code}"]
    if field:
        parts.append(f"{field}" if isinstance(field, str) else ", ".join(map(str, field)))
    text = f"{parts[0]}: {parts[1]}" if len(parts) > 1 else parts[0]
    if message and not field:
        text += f" ({short_error_text(message)})"
    return text


class ZohoClient:
    """Zoho CRM API access for the worker (sync) and the catch-up job (users)."""

    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        *,
        http: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        settings.require(ZOHO)
        self.settings = settings
        self.api_base = settings.zoho_api_base.rstrip("/")
        self.accounts = settings.zoho_accounts_url.rstrip("/")
        self._api_host = (urlparse(self.api_base).hostname or "").lower()
        self.session_factory = session_factory
        self.http = http or requests.Session()
        self.http.headers.update({"User-Agent": "calltx/1.0"})
        self.sleep = sleep
        self._token: str | None = None
        self._expires_at: datetime | None = None

    # ------------------------------------------------------------------ auth --
    def _load_cached_token(self) -> bool:
        with self.session_factory() as db:
            row = db.get(OAuthToken, PROVIDER)
            if row is None or row.expires_at is None or row.expires_at - TOKEN_REFRESH_MARGIN <= utcnow():
                return False
            try:
                self._token = decrypt(self.settings, row.access_token_encrypted)
            except DecryptionError:
                return False
            self._expires_at = row.expires_at
            return True

    def _refresh_token(self) -> None:
        s = self.settings
        try:
            resp = self.http.post(
                f"{self.accounts}/oauth/v2/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": s.zoho_refresh_token.reveal(),  # type: ignore[union-attr]
                    "client_id": s.zoho_client_id.reveal(),  # type: ignore[union-attr]
                    "client_secret": s.zoho_client_secret.reveal(),  # type: ignore[union-attr]
                },
                timeout=API_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise ApiError(f"Zoho sign-in failed: {type(exc).__name__}") from None
        body: dict[str, Any] = {}
        try:
            body = resp.json()
        except ValueError:
            pass
        token = body.get("access_token")
        if resp.status_code == 429 or body.get("error") == "Access Denied":
            raise RateLimited(DEFAULT_RATE_LIMIT_WAIT, "Zoho sign-in rate limited")
        if resp.status_code != 200 or not token:
            detail = short_error_text(str(body.get("error") or ""))
            message = f"Zoho token refresh failed (HTTP {resp.status_code}{' ' + detail if detail else ''})"
            if resp.status_code < 500:
                raise AuthError(message, resp.status_code)
            raise ApiError(message, resp.status_code)
        expires_in = int(body.get("expires_in") or 3600)
        self._token = token
        self._expires_at = utcnow() + timedelta(seconds=expires_in)
        with self.session_factory() as db:
            row = db.get(OAuthToken, PROVIDER) or OAuthToken(provider=PROVIDER, access_token_encrypted="")
            row.access_token_encrypted = encrypt(self.settings, token)
            row.expires_at = self._expires_at
            db.add(row)
            db.commit()
        log.info("Zoho access token obtained (valid %d min)", expires_in // 60)

    def access_token(self, force_new: bool = False) -> str:
        if not force_new:
            if self._token and self._expires_at and self._expires_at - TOKEN_REFRESH_MARGIN > utcnow():
                return self._token
            if self._load_cached_token():
                return self._token  # type: ignore[return-value]
        self._refresh_token()
        return self._token  # type: ignore[return-value]

    def invalidate_token(self) -> None:
        self._token = None
        self._expires_at = None
        with self.session_factory() as db:
            row = db.get(OAuthToken, PROVIDER)
            if row is not None:
                db.delete(row)
                db.commit()

    # -------------------------------------------------------------- requests --
    def _url(self, path: str) -> str:
        url = path if path.startswith("https://") else f"{self.api_base}/{path.lstrip('/')}"
        parsed = urlparse(url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != self._api_host:
            raise ApiError("refusing to send the Zoho token to an address other than ZOHO_API_BASE")
        return url

    def _send(self, method: str, path: str, *, timeout: Any = API_TIMEOUT, **kwargs: Any) -> requests.Response:
        url = self._url(path)
        for attempt in (1, 2):
            token = self.access_token(force_new=attempt == 2)
            try:
                resp = self.http.request(method, url, headers={"Authorization": f"Zoho-oauthtoken {token}"},
                                         timeout=timeout, **kwargs)
            except requests.RequestException as exc:
                raise ApiError(f"Zoho request failed: {type(exc).__name__}") from None
            if resp.status_code == 401 and attempt == 1:
                log.info("Zoho returned 401; refreshing the token and retrying once")
                self.invalidate_token()
                continue
            code = ""
            body: dict[str, Any] = {}
            if resp.status_code >= 400:
                try:
                    body = resp.json()
                    if not body.get("code") and isinstance(body.get("data"), list) and body["data"]:
                        body = body["data"][0]  # record-level error: {"data": [{"code", "details", ...}]}
                    code = str(body.get("code") or "")
                except (ValueError, AttributeError, IndexError, TypeError):
                    body = {}
            if resp.status_code == 429 or code == "TOO_MANY_REQUESTS":
                raise RateLimited(parse_retry_after(resp.headers.get("Retry-After"), DEFAULT_RATE_LIMIT_WAIT),
                                  "Zoho API limit reached (TOO_MANY_REQUESTS)")
            if resp.status_code == 401:
                raise AuthError(f"Zoho rejected a fresh access token (HTTP 401 {code})".strip(), 401)
            if resp.status_code == 404:
                raise NotFound(f"Zoho: not found (HTTP 404 {code})".strip(), 404)
            if resp.status_code >= 400:
                message = body.get("message") if isinstance(body, dict) else None
                details = body.get("details") if isinstance(body, dict) else None
                if code in ("OAUTH_SCOPE_MISMATCH", "NO_PERMISSION", "INVALID_TOKEN"):
                    raise AuthError(f"Zoho {code}: the app is missing a scope or permission", resp.status_code)
                raise ZohoRecordError(code or f"HTTP {resp.status_code}",
                                      _error_message(code or f"HTTP {resp.status_code}", details, message),
                                      details, resp.status_code)
            return resp
        raise AssertionError("unreachable")  # pragma: no cover

    def _json_or_empty(self, resp: requests.Response) -> dict[str, Any]:
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    # ------------------------------------------------------------------ reads --
    def coql(self, query: str) -> list[dict[str, Any]]:
        """Run a COQL select; returns the records (empty list when nothing matches)."""
        body = self._json_or_empty(self._send("POST", "coql", json={"select_query": query}))
        return list(body.get("data") or [])

    def find_call_by_rc_id(self, rc_call_id: str) -> str | None:
        """Zoho Call id whose RingCentral-call-id field equals ``rc_call_id`` (duplicate check)."""
        field = self.settings.zoho_rc_call_id_field
        if not re.fullmatch(r"[A-Za-z0-9_]+", field) or not _SAFE_COQL_VALUE.match(rc_call_id):
            raise ApiError("RingCentral call id or ZOHO_RC_CALL_ID_FIELD contains unexpected characters")
        rows = self.coql(f"select id from Calls where {field} = '{rc_call_id}' limit 1")
        return str(rows[0]["id"]) if rows else None

    def search_by_phone(self, module: str, number: str) -> list[dict[str, Any]]:
        """Records of ``module`` with ``number`` in any phone field (Zoho search)."""
        resp = self._send("GET", f"{module}/search", params={"phone": number, "per_page": 200})
        return list(self._json_or_empty(resp).get("data") or [])

    def list_users(self) -> list[dict[str, Any]]:
        """Active CRM users (id, email, full_name, status)."""
        users: list[dict[str, Any]] = []
        page = 1
        while True:
            body = self._json_or_empty(self._send("GET", "users", params={"type": "ActiveUsers", "page": page,
                                                                         "per_page": 200}))
            users.extend(body.get("users") or [])
            if not (body.get("info") or {}).get("more_records"):
                return users
            page += 1

    # ----------------------------------------------------------------- writes --
    def create_record(self, module: str, record: dict[str, Any]) -> str:
        """Insert one record; returns its id. Raises ZohoRecordError when Zoho rejects it."""
        body = self._json_or_empty(self._send("POST", module, json={"data": [record]}))
        item = (body.get("data") or [{}])[0]
        if item.get("status") == "success" and (item.get("details") or {}).get("id"):
            return str(item["details"]["id"])
        code = str(item.get("code") or "UNKNOWN")
        raise ZohoRecordError(code, _error_message(code, item.get("details"), item.get("message")), item.get("details"))

    def upload_attachment(self, module: str, record_id: str, path: Path) -> str:
        """Attach a file to a record; returns the attachment id."""
        with path.open("rb") as fh:
            resp = self._send("POST", f"{module}/{record_id}/Attachments", timeout=UPLOAD_TIMEOUT,
                              files={"file": (path.name, fh, "text/plain; charset=utf-8")})
        item = (self._json_or_empty(resp).get("data") or [{}])[0]
        if item.get("status") == "success":
            return str((item.get("details") or {}).get("id") or "")
        code = str(item.get("code") or "UNKNOWN")
        raise ZohoRecordError(code, _error_message(code, item.get("details"), item.get("message")), item.get("details"))
