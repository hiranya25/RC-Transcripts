"""RingCentral client: JWT sign-in, encrypted token cache, 401/429 handling, paging, downloads."""

from __future__ import annotations

import base64
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest
import responses
from freezegun import freeze_time
from sqlalchemy.orm import Session

from app.crypto import decrypt
from app.db import OAuthToken, make_sessionmaker
from app.http import ApiError, AuthError, NotFound, RateLimited, parse_retry_after
from app.ringcentral_client import JWT_GRANT, EmptyRecording, RingCentralClient, is_ringcentral_url
from app.timeutil import utcnow
from tests.rc_helpers import (
    CALL_LOG_URL,
    MEDIA,
    TOKEN_URL,
    add_call_log,
    add_extensions,
    add_recording,
    add_token,
    rc_settings,
)


@pytest.fixture
def rcs(db_url: str, tmp_path: Path, engine: Any) -> Any:
    return rc_settings(db_url, tmp_path)


@pytest.fixture
def client(rcs: Any, engine: Any) -> RingCentralClient:
    return RingCentralClient(rcs, make_sessionmaker(engine), sleep=lambda _s: None)


@responses.activate
def test_jwt_grant_request(client: RingCentralClient, rcs: Any, db: Session) -> None:
    add_token(responses)
    assert client.access_token() == "FAKE-ACCESS-TOKEN-ONE"
    req = responses.calls[0].request
    form = parse_qs(req.body)
    assert form["grant_type"] == [JWT_GRANT]
    assert form["assertion"] == [rcs.rc_jwt.reveal()]
    expected = base64.b64encode(f"{rcs.rc_client_id.reveal()}:{rcs.rc_client_secret.reveal()}".encode()).decode()
    assert req.headers["Authorization"] == f"Basic {expected}"


@responses.activate
def test_token_cached_encrypted_and_reused(client: RingCentralClient, rcs: Any, db: Session, engine: Any) -> None:
    add_token(responses)
    client.access_token()
    row = db.get(OAuthToken, "ringcentral")
    assert row is not None and "FAKE-ACCESS-TOKEN-ONE" not in row.access_token_encrypted
    assert decrypt(rcs, row.access_token_encrypted) == "FAKE-ACCESS-TOKEN-ONE"
    # the refresh token is never stored anywhere
    assert "REFRESH" not in row.access_token_encrypted and "REFRESH" not in decrypt(rcs, row.access_token_encrypted)
    # a second client (new process) reuses the cached token: no new sign-in
    other = RingCentralClient(rcs, make_sessionmaker(engine))
    assert other.access_token() == "FAKE-ACCESS-TOKEN-ONE"
    assert len(responses.calls) == 1


@responses.activate
def test_token_renewed_before_expiry(client: RingCentralClient) -> None:
    with freeze_time(utcnow()) as frozen:
        add_token(responses, token="FIRST", expires_in=3600)
        assert client.access_token() == "FIRST"
        frozen.tick(timedelta(minutes=50))
        assert client.access_token() == "FIRST"
        responses.replace(responses.POST, TOKEN_URL, json={"access_token": "SECOND", "expires_in": 3600})
        frozen.tick(timedelta(minutes=6))  # within the 5-minute margin
        assert client.access_token() == "SECOND"


@responses.activate
def test_sign_in_rejected(client: RingCentralClient) -> None:
    add_token(responses, status=400)
    with pytest.raises(AuthError) as exc:
        client.access_token()
    assert "HTTP 400" in str(exc.value) and "invalid_grant" in str(exc.value)


@responses.activate
def test_401_refreshes_once_and_retries(client: RingCentralClient) -> None:
    add_token(responses, token="OLD")
    responses.add(responses.GET, "https://platform.ringcentral.com/restapi/v1.0/account/~/extension", status=401)
    add_extensions(responses)
    client.access_token()
    responses.replace(responses.POST, TOKEN_URL, json={"access_token": "NEW", "expires_in": 3600})
    exts = client.list_extensions()
    assert len(exts) == 5
    gets = [c for c in responses.calls if c.request.method == "GET"]
    assert gets[0].request.headers["Authorization"] == "Bearer OLD"
    assert gets[1].request.headers["Authorization"] == "Bearer NEW"


@responses.activate
def test_401_twice_raises_auth_error(client: RingCentralClient) -> None:
    add_token(responses)
    responses.add(responses.GET, "https://platform.ringcentral.com/restapi/v1.0/account/~/extension", status=401)
    with pytest.raises(AuthError):
        client.list_extensions()


@responses.activate
def test_429_waits_and_retries_paging(rcs: Any, engine: Any) -> None:
    waits: list[float] = []
    c = RingCentralClient(rcs, make_sessionmaker(engine), sleep=waits.append)
    add_token(responses)
    responses.add(responses.GET, CALL_LOG_URL, status=429, headers={"Retry-After": "42"})
    add_call_log(responses)
    pages = list(c.iter_call_log(utcnow() - timedelta(days=1)))
    assert waits == [42.0]
    assert [len(p) for p in pages] == [3, 3]


@responses.activate
def test_call_log_follows_next_page_and_params(client: RingCentralClient) -> None:
    add_token(responses)
    add_call_log(responses)
    since = utcnow().replace(microsecond=0) - timedelta(hours=1)
    pages = list(client.iter_call_log(since, utcnow()))
    assert [r["id"] for p in pages for r in p][:2] == ["CALLINBOUND01", "CALLOUTBOUND02"]
    first = [c for c in responses.calls if c.request.method == "GET"][0].request
    q = parse_qs(first.url.split("?", 1)[1])
    assert q["view"] == ["Detailed"] and q["withRecording"] == ["true"] and q["perPage"] == ["250"]
    assert q["dateFrom"] == [since.strftime("%Y-%m-%dT%H:%M:%S.000Z")] and "dateTo" in q


@responses.activate
def test_download_streams_to_part_then_renames(client: RingCentralClient, tmp_path: Path) -> None:
    add_token(responses)
    add_recording(responses, "700000000001", body=b"x" * 5000)
    path = client.download_recording(f"{MEDIA}/700000000001/content", tmp_path / "audio", "CALLINBOUND01")
    assert path.name == "CALLINBOUND01.mp3" and path.read_bytes() == b"x" * 5000
    assert not list((tmp_path / "audio").glob("*.part"))


@responses.activate
def test_download_wav_extension(client: RingCentralClient, tmp_path: Path) -> None:
    add_token(responses)
    responses.add(responses.GET, f"{MEDIA}/9/content", body=b"RIFF", content_type="audio/wav")
    assert client.download_recording(f"{MEDIA}/9/content", tmp_path, "c").suffix == ".wav"


@responses.activate
def test_download_404_and_empty(client: RingCentralClient, tmp_path: Path) -> None:
    add_token(responses)
    add_recording(responses, "1", status=404, body=b"")
    add_recording(responses, "2", body=b"")
    audio = tmp_path / "audio"
    with pytest.raises(NotFound):
        client.download_recording(f"{MEDIA}/1/content", audio, "a")
    with pytest.raises(EmptyRecording):
        client.download_recording(f"{MEDIA}/2/content", audio, "b")
    assert list(audio.iterdir()) == []  # no partial files left behind


@responses.activate
def test_download_429_raises_rate_limited(client: RingCentralClient, tmp_path: Path) -> None:
    add_token(responses)
    add_recording(responses, "3", status=429, body=b"", headers={"Retry-After": "30"})
    with pytest.raises(RateLimited) as exc:
        client.download_recording(f"{MEDIA}/3/content", tmp_path, "c")
    assert exc.value.retry_after == 30


def test_token_never_sent_outside_ringcentral(client: RingCentralClient, tmp_path: Path) -> None:
    for url in ("https://evil.example.com/rec.mp3", "http://media.ringcentral.com/x",
                "https://ringcentral.com.evil.example/x"):
        with pytest.raises(ApiError, match="non-RingCentral"):
            client.download_recording(url, tmp_path, "x")
    assert is_ringcentral_url("https://media.devtest.ringcentral.com/x")


def test_server_url_must_be_ringcentral(db_url: str, tmp_path: Path, engine: Any) -> None:
    s = rc_settings(db_url, tmp_path, RC_SERVER_URL="https://rc.example.com")
    with pytest.raises(ValueError):
        RingCentralClient(s, make_sessionmaker(engine))


@responses.activate
def test_tokens_never_logged(client: RingCentralClient, caplog: pytest.LogCaptureFixture, rcs: Any) -> None:
    caplog.set_level(logging.DEBUG)
    add_token(responses)
    add_extensions(responses)
    client.list_extensions()
    text = caplog.text
    for secret in ("FAKE-ACCESS-TOKEN-ONE", rcs.rc_jwt.reveal(), rcs.rc_client_secret.reveal()):
        assert secret not in text


def test_parse_retry_after() -> None:
    assert parse_retry_after("17") == 17
    assert parse_retry_after(None, default=60) == 60
    assert parse_retry_after("garbage", default=5) == 5
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0
