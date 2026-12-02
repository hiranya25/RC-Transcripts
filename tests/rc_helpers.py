"""Shared helpers for RingCentral / poller tests (no real network: ``responses`` mocks)."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

import responses
from responses import matchers

from app.config import DASHBOARD, POLLER, Settings, load_settings
from tests.conftest import fake_env

FIXTURES = Path(__file__).parent / "fixtures" / "ringcentral"
SERVER = "https://platform.ringcentral.com"
TOKEN_URL = f"{SERVER}/restapi/oauth/token"
CALL_LOG_URL = f"{SERVER}/restapi/v1.0/account/~/call-log"
EXT_URL = f"{SERVER}/restapi/v1.0/account/~/extension"
MEDIA = "https://media.ringcentral.com/restapi/v1.0/account/100/recording"


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def rc_settings(db_url: str, tmp_path: Path, **overrides: str) -> Settings:
    env = fake_env(
        db_url, tmp_path,
        RC_CLIENT_ID="test-client-" + secrets.token_hex(4),
        RC_CLIENT_SECRET="test-secret-" + secrets.token_hex(8),
        RC_JWT="test-jwt-" + secrets.token_hex(16),
        **overrides,
    )
    return load_settings(POLLER | DASHBOARD, environ=env)


def add_token(rsps: responses.RequestsMock, token: str = "FAKE-ACCESS-TOKEN-ONE", expires_in: int = 3600,
              status: int = 200) -> None:
    body = fixture("token.json")
    body.update({"access_token": token, "expires_in": expires_in})
    rsps.add(responses.POST, TOKEN_URL, json=body if status == 200 else {"error": "invalid_grant"}, status=status)


def add_call_log(rsps: responses.RequestsMock, page2_status: int = 200) -> None:
    rsps.add(responses.GET, CALL_LOG_URL, json=fixture("call_log_page1.json"),
             match=[matchers.query_param_matcher({"view": "Detailed", "withRecording": "true", "perPage": "250"},
                                                 strict_match=False)])
    if page2_status == 200:
        rsps.add(responses.GET, CALL_LOG_URL, json=fixture("call_log_page2.json"),
                 match=[matchers.query_param_matcher({"page": "2"}, strict_match=False)])
    else:
        rsps.add(responses.GET, CALL_LOG_URL, json={"message": "server error"}, status=page2_status,
                 match=[matchers.query_param_matcher({"page": "2"}, strict_match=False)])


def add_extensions(rsps: responses.RequestsMock) -> None:
    rsps.add(responses.GET, EXT_URL, json=fixture("extensions.json"))


def add_recording(rsps: responses.RequestsMock, rec_id: str, *, status: int = 200, body: bytes = b"ID3fake-mp3-bytes",
                  headers: dict[str, str] | None = None) -> None:
    rsps.add(responses.GET, f"{MEDIA}/{rec_id}/content", body=body, status=status,
             content_type="audio/mpeg", headers=headers or {})
