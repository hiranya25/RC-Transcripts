"""Shared helpers for Zoho tests (``responses`` mocks, anonymized fixtures)."""

from __future__ import annotations

import json
import secrets
from dataclasses import replace
from pathlib import Path
from typing import Any

import responses

from app.config import DASHBOARD, WORKER, Settings, load_settings
from tests.conftest import fake_env

FIXTURES = Path(__file__).parent / "fixtures" / "zoho"
ACCOUNTS = "https://accounts.zoho.in"
API = "https://www.zohoapis.in/crm/v7"
TOKEN_URL = f"{ACCOUNTS}/oauth/v2/token"


def zfixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def zoho_settings(db_url: str, tmp_path: Path, **overrides: str) -> Settings:
    env = fake_env(
        db_url, tmp_path,
        ZOHO_CLIENT_ID="1000.TESTCLIENT",
        ZOHO_CLIENT_SECRET="test-zsecret-" + secrets.token_hex(8),
        ZOHO_REFRESH_TOKEN="test-refresh-" + secrets.token_hex(8),
        ZOHO_DEFAULT_OWNER_EMAIL="owner@example.com",
        **overrides,
    )
    settings = load_settings(WORKER | DASHBOARD, environ=env)
    # the test DB may be SQLite (ENV=demo); these tests exercise real writes unless they ask otherwise
    return settings if "ENV" in overrides else replace(settings, env="production")


def add_token(rsps: responses.RequestsMock, status: int = 200) -> None:
    rsps.add(responses.POST, TOKEN_URL, json=zfixture("token.json") if status == 200 else {"error": "invalid_code"},
             status=status)


def add_users(rsps: responses.RequestsMock) -> None:
    rsps.add(responses.GET, f"{API}/users", json=zfixture("users.json"))


def add_coql(rsps: responses.RequestsMock, found: bool = False) -> None:
    if found:
        rsps.add(responses.POST, f"{API}/coql", json=zfixture("coql_found.json"))
    else:
        rsps.add(responses.POST, f"{API}/coql", status=204)


def add_search(rsps: responses.RequestsMock, module: str, fixture_name: str | None) -> None:
    if fixture_name:
        rsps.add(responses.GET, f"{API}/{module}/search", json=zfixture(fixture_name))
    else:
        rsps.add(responses.GET, f"{API}/{module}/search", status=204)


def add_create(rsps: responses.RequestsMock, module: str = "Calls", fixture_name: str = "create_call_success.json",
               status: int = 201) -> None:
    rsps.add(responses.POST, f"{API}/{module}", json=zfixture(fixture_name), status=status)


def add_attachment(rsps: responses.RequestsMock, call_id: str = "600000000000001", status: int = 200) -> None:
    body = zfixture("attachment_success.json") if status == 200 else {"code": "INTERNAL_ERROR", "message": "oops"}
    rsps.add(responses.POST, f"{API}/Calls/{call_id}/Attachments", json=body, status=status)


def posted_json(rsps: responses.RequestsMock, url_suffix: str) -> list[dict[str, Any]]:
    return [json.loads(c.request.body) for c in rsps.calls
            if c.request.method == "POST" and c.request.url.split("?")[0].endswith(url_suffix)]
