"""Thin RingCentral REST client (CLAUDE.md §7.1, §7.3, §9).

* JWT bearer sign-in with RC_CLIENT_ID / RC_CLIENT_SECRET / RC_JWT from ``.env``
  (via ``config``). Only the short-lived **access token** is cached, encrypted,
  in ``oauth_tokens``; the refresh token is never stored — we sign in again with
  the JWT when the access token is about to expire.
* 401 → fresh token and one immediate retry; still 401 → :class:`AuthError`.
* 429 → :class:`RateLimited` with ``Retry-After`` (call-log paging waits and retries).
* The bearer token is only ever sent to ``https://*.ringcentral.com``.
* Explicit timeouts on every request. Tokens never appear in logs or errors.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

import requests
from sqlalchemy.orm import Session, sessionmaker

from app.config import RINGCENTRAL, Settings
from app.crypto import DecryptionError, decrypt, encrypt
from app.db import OAuthToken
from app.http import (
    API_TIMEOUT,
    DOWNLOAD_TIMEOUT,
    ApiError,
    AuthError,
    NotFound,
    RateLimited,
    parse_retry_after,
    short_error_text,
)
from app.timeutil import utcnow

log = logging.getLogger(__name__)

PROVIDER = "ringcentral"
JWT_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
TOKEN_REFRESH_MARGIN = timedelta(minutes=5)
CALL_LOG_PATH = "/restapi/v1.0/account/~/call-log"
EXTENSIONS_PATH = "/restapi/v1.0/account/~/extension"
CALL_LOG_PAGE_SIZE = 250
MAX_RATE_LIMIT_WAIT = 180.0  # seconds a pager will sleep for one 429 before giving up
CONTENT_TYPES = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
}


class EmptyRecording(ApiError):
    """The recording endpoint answered but returned no audio (not ready yet)."""


def is_ringcentral_url(url: str) -> bool:
    """True for https URLs on ringcentral.com (where our bearer token may be sent)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "ringcentral.com" or host.endswith(".ringcentral.com"))


class RingCentralClient:
    """RingCentral API access for the poller and downloader."""

    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        *,
        http: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        settings.require(RINGCENTRAL)
        self.settings = settings
        self.server = settings.rc_server_url.rstrip("/")
        if not is_ringcentral_url(self.server):
            raise ValueError("RC_SERVER_URL must be an https://…ringcentral.com address")
        self.session_factory = session_factory
        self.http = http or requests.Session()
        self.http.headers.update({"User-Agent": "calltx/1.0", "Accept": "application/json"})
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

    def _request_token(self) -> None:
        """JWT bearer grant. Raises AuthError on rejection, ApiError on other failures."""
        s = self.settings
        try:
            resp = self.http.post(
                f"{self.server}/restapi/oauth/token",
                data={"grant_type": JWT_GRANT, "assertion": s.rc_jwt.reveal()},  # type: ignore[union-attr]
                auth=(s.rc_client_id.reveal(), s.rc_client_secret.reveal()),  # type: ignore[union-attr]
                timeout=API_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise ApiError(f"RingCentral sign-in failed: {type(exc).__name__}") from None
        if resp.status_code == 429:
            raise RateLimited(parse_retry_after(resp.headers.get("Retry-After")))
        if resp.status_code != 200:
            detail = ""
            try:
                body = resp.json()
                detail = short_error_text(body.get("error") or body.get("errorCode") or "")
            except ValueError:
                pass
            message = f"RingCentral sign-in failed (HTTP {resp.status_code}{' ' + detail if detail else ''})"
            if resp.status_code in (400, 401, 403):
                raise AuthError(message, resp.status_code)
            raise ApiError(message, resp.status_code)
        body = resp.json()
        token = body.get("access_token")
        if not token:
            raise AuthError("RingCentral sign-in returned no access token", resp.status_code)
        expires_in = int(body.get("expires_in") or 3600)
        self._token = token
        self._expires_at = utcnow() + timedelta(seconds=expires_in)
        with self.session_factory() as db:
            row = db.get(OAuthToken, PROVIDER) or OAuthToken(provider=PROVIDER, access_token_encrypted="")
            row.access_token_encrypted = encrypt(self.settings, token)
            row.expires_at = self._expires_at
            db.add(row)
            db.commit()
        log.info("RingCentral access token obtained (valid %d min)", expires_in // 60)

    def access_token(self, force_new: bool = False) -> str:
        """A valid access token (cached, or a new one from the JWT grant)."""
        if not force_new:
            if self._token and self._expires_at and self._expires_at - TOKEN_REFRESH_MARGIN > utcnow():
                return self._token
            if self._load_cached_token():
                return self._token  # type: ignore[return-value]
        self._request_token()
        return self._token  # type: ignore[return-value]

    def invalidate_token(self) -> None:
        self._token = None
        self._expires_at = None
        with self.session_factory() as db:
            row = db.get(OAuthToken, PROVIDER)
            if row is not None:
                db.delete(row)
                db.commit()

    # --------------------------------------------------------------- requests --
    def _send(self, method: str, url: str, *, stream: bool = False, timeout: Any = API_TIMEOUT,
              **kwargs: Any) -> requests.Response:
        if not is_ringcentral_url(url):
            raise ApiError("refusing to send the RingCentral token to a non-RingCentral address")
        for attempt in (1, 2):
            token = self.access_token(force_new=attempt == 2)
            try:
                resp = self.http.request(method, url, headers={"Authorization": f"Bearer {token}"},
                                         timeout=timeout, stream=stream, **kwargs)
            except requests.RequestException as exc:
                raise ApiError(f"RingCentral request failed: {type(exc).__name__}") from None
            if resp.status_code == 401 and attempt == 1:
                resp.close()
                log.info("RingCentral returned 401; getting a fresh token and retrying once")
                self.invalidate_token()
                continue
            if resp.status_code == 401:
                resp.close()
                raise AuthError("RingCentral rejected a fresh access token (HTTP 401)", 401)
            if resp.status_code == 429:
                retry_after = parse_retry_after(resp.headers.get("Retry-After"))
                resp.close()
                raise RateLimited(retry_after)
            if resp.status_code == 404:
                resp.close()
                raise NotFound("not found (HTTP 404)", 404)
            if resp.status_code >= 400:
                detail = ""
                if not stream:
                    try:
                        detail = short_error_text(resp.json().get("message") or resp.json().get("errorCode"))
                    except ValueError:
                        pass
                resp.close()
                raise ApiError(f"RingCentral API HTTP {resp.status_code}{' ' + detail if detail else ''}",
                               resp.status_code)
            return resp
        raise AssertionError("unreachable")  # pragma: no cover

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._send("GET", url, params=params).json()

    def _get_json_waiting(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET JSON; on 429 sleep for Retry-After (up to a limit) and retry."""
        waited = 0.0
        while True:
            try:
                return self.get_json(url, params)
            except RateLimited as exc:
                if waited + exc.retry_after > MAX_RATE_LIMIT_WAIT * 3:
                    raise
                wait = min(exc.retry_after, MAX_RATE_LIMIT_WAIT)
                log.info("RingCentral rate limit: waiting %.0f s", wait)
                self.sleep(wait)
                waited += wait

    def _paged(self, path: str, params: dict[str, Any]) -> Iterator[list[dict[str, Any]]]:
        """Yield each page's ``records``, following ``navigation.nextPage.uri``."""
        url: str | None = f"{self.server}{path}"
        query: dict[str, Any] | None = params
        while url:
            body = self._get_json_waiting(url, query)
            yield list(body.get("records") or [])
            nxt = ((body.get("navigation") or {}).get("nextPage") or {}).get("uri")
            url, query = (nxt, None) if nxt else (None, None)

    # ---------------------------------------------------------------- calls --
    def iter_call_log(self, date_from: datetime, date_to: datetime | None = None) -> Iterator[list[dict[str, Any]]]:
        """Pages of recorded calls from the account call log (detailed view)."""
        params: dict[str, Any] = {
            "view": "Detailed",
            "withRecording": "true",
            "dateFrom": date_from.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "perPage": CALL_LOG_PAGE_SIZE,
        }
        if date_to is not None:
            params["dateTo"] = date_to.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        yield from self._paged(CALL_LOG_PATH, params)

    def list_extensions(self) -> list[dict[str, Any]]:
        """Every extension of the account (users, departments, …)."""
        out: list[dict[str, Any]] = []
        for page in self._paged(EXTENSIONS_PATH, {"perPage": 1000}):
            out.extend(page)
        return out

    # ------------------------------------------------------------- download --
    def download_recording(self, content_uri: str, dest_dir: Path, base_name: str) -> Path:
        """Stream a recording to ``dest_dir/<base_name>.<ext>`` via a ``.part`` file.

        Raises NotFound (404), EmptyRecording (no bytes), RateLimited, AuthError, ApiError.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        resp = self._send("GET", content_uri, stream=True, timeout=DOWNLOAD_TIMEOUT)
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = CONTENT_TYPES.get(ctype, "mp3")
        part = dest_dir / f"{base_name}.part"
        size = 0
        try:
            with part.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        fh.write(chunk)
                        size += len(chunk)
        except requests.RequestException as exc:
            part.unlink(missing_ok=True)
            raise ApiError(f"recording download interrupted: {type(exc).__name__}") from None
        finally:
            resp.close()
        if size == 0:
            part.unlink(missing_ok=True)
            raise EmptyRecording("recording returned no audio yet", 200)
        final = dest_dir / f"{base_name}.{ext}"
        os.replace(part, final)
        return final
