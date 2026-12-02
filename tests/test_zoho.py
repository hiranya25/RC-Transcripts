"""Zoho client and Zoho sync step (§7.6), cleanup (§7.7), catch-up (§7.8) and backfill (§7.9)."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest
import responses
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.crypto import decrypt
from app.db import Call, CallEvent, Notification, OAuthToken, RcExtension, Run, ZohoUser, make_sessionmaker
from app.http import ApiError, AuthError, RateLimited
from app.pipeline.cleanup import daily_cleanup
from app.pipeline.zoho_sync import ATTACHED_MARK, format_call_duration, sync_call, sync_zoho_users
from app.timeutil import UTC
from app.zoho_client import ZohoClient, ZohoRecordError
from tests.zoho_helpers import (
    API,
    TOKEN_URL,
    add_attachment,
    add_coql,
    add_create,
    add_search,
    add_token,
    add_users,
    posted_json,
    zfixture,
    zoho_settings,
)

NOW = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)


@pytest.fixture
def zs(db_url: str, tmp_path: Path, engine: Any) -> Any:
    return zoho_settings(db_url, tmp_path)


@pytest.fixture
def zoho(zs: Any, engine: Any) -> ZohoClient:
    return ZohoClient(zs, make_sessionmaker(engine))


def _call(db: Session, s: Any, name: str = "RC1", *, number: str | None = "+919000011111", direction: str = "Inbound",
          status: str = "transcribed", translation: bool = False, **kw: Any) -> Call:
    s.transcript_dir.mkdir(parents=True, exist_ok=True)
    s.audio_dir.mkdir(parents=True, exist_ok=True)
    tpath = s.transcript_dir / f"{name}.txt"
    tpath.write_text("Call: Inbound · +91XXXXXXXX11 · Priya\nLanguage: hi\n" + "-" * 40 + "\n[00:00:03] "
                     + "namaste " * 600, encoding="utf-8")
    (s.audio_dir / f"{name}.mp3").write_bytes(b"audio")
    call = Call(rc_call_id=name, status=status, direction=direction, customer_number=number, agent_name="Priya Test",
                agent_email=kw.pop("agent_email", "priya@example.com"), start_time=datetime(2026, 11, 30, 5, 0, tzinfo=UTC),
                duration_sec=125, transcript_path=str(tpath), next_attempt_at=NOW, **kw)
    if translation:
        tr = s.transcript_dir / f"{name}.en.txt"
        tr.write_text("english", encoding="utf-8")
        call.translation_path = str(tr)
    db.add(call)
    db.commit()
    return call


# ---------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------
@responses.activate
def test_token_refresh_uses_form_body_not_url(zoho: ZohoClient, zs: Any, db: Session) -> None:
    add_token(responses)
    assert zoho.access_token() == "FAKE-ZOHO-ACCESS-TOKEN"
    req = responses.calls[0].request
    assert "?" not in req.url  # secrets never in the URL
    form = parse_qs(req.body)
    assert form["grant_type"] == ["refresh_token"]
    assert form["refresh_token"] == [zs.zoho_refresh_token.reveal()]
    assert form["client_secret"] == [zs.zoho_client_secret.reveal()]
    row = db.get(OAuthToken, "zoho")
    assert "FAKE-ZOHO" not in row.access_token_encrypted and decrypt(zs, row.access_token_encrypted) == "FAKE-ZOHO-ACCESS-TOKEN"


@responses.activate
def test_token_refresh_rejected(zoho: ZohoClient) -> None:
    add_token(responses, status=400)
    with pytest.raises(AuthError, match="Zoho token refresh failed"):
        zoho.access_token()


@responses.activate
def test_401_refreshes_once(zoho: ZohoClient) -> None:
    add_token(responses)
    responses.add(responses.POST, f"{API}/coql", status=401, json={"code": "INVALID_TOKEN"})
    add_coql(responses, found=True)
    assert zoho.find_call_by_rc_id("RC1") == "600000000000099"
    assert len([c for c in responses.calls if c.request.url == TOKEN_URL]) == 2
    coql_calls = [c for c in responses.calls if c.request.url.endswith("/coql")]
    assert coql_calls[0].request.headers["Authorization"] == "Zoho-oauthtoken FAKE-ZOHO-ACCESS-TOKEN"


@responses.activate
def test_401_twice_is_auth_error(zoho: ZohoClient) -> None:
    add_token(responses)
    responses.add(responses.POST, f"{API}/coql", status=401)
    with pytest.raises(AuthError):
        zoho.find_call_by_rc_id("RC1")


@responses.activate
@pytest.mark.parametrize("status, body", [(429, {}), (400, {"code": "TOO_MANY_REQUESTS", "message": "limit"})])
def test_rate_limits(zoho: ZohoClient, status: int, body: dict[str, Any]) -> None:
    add_token(responses)
    responses.add(responses.GET, f"{API}/Contacts/search", status=status, json=body)
    with pytest.raises(RateLimited) as exc:
        zoho.search_by_phone("Contacts", "+919000011111")
    assert exc.value.retry_after == 60


@responses.activate
def test_scope_error_is_auth_error(zoho: ZohoClient) -> None:
    add_token(responses)
    responses.add(responses.POST, f"{API}/coql", status=401, json={"code": "OAUTH_SCOPE_MISMATCH"})
    responses.add(responses.POST, f"{API}/coql", status=403, json={"code": "OAUTH_SCOPE_MISMATCH"})
    with pytest.raises(AuthError, match="scope"):
        zoho.find_call_by_rc_id("RC1")


@responses.activate
def test_coql_query_and_empty(zoho: ZohoClient) -> None:
    add_token(responses)
    add_coql(responses, found=False)
    assert zoho.find_call_by_rc_id("Abc123") is None
    import json

    body = json.loads([c for c in responses.calls if c.request.url.endswith("/coql")][0].request.body)
    assert body == {"select_query": "select id from Calls where RC_Call_ID = 'Abc123' limit 1"}
    with pytest.raises(ApiError):
        zoho.find_call_by_rc_id("x' or id is not null or '")


@responses.activate
def test_create_record_success_and_error(zoho: ZohoClient) -> None:
    add_token(responses)
    add_create(responses)
    assert zoho.create_record("Calls", {"Subject": "x"}) == "600000000000001"
    responses.replace(responses.POST, f"{API}/Calls", json=zfixture("create_call_invalid_owner.json"), status=400)
    with pytest.raises(ZohoRecordError) as exc:
        zoho.create_record("Calls", {"Subject": "x"})
    assert exc.value.code == "INVALID_DATA" and "Owner" in str(exc.value)


@responses.activate
def test_upload_uses_file_field(zoho: ZohoClient, tmp_path: Path) -> None:
    add_token(responses)
    add_attachment(responses, "42")
    f = tmp_path / "t.txt"
    f.write_text("hello", encoding="utf-8")
    assert zoho.upload_attachment("Calls", "42", f) == "500000000000001"
    req = [c for c in responses.calls if "Attachments" in c.request.url][0].request
    assert b'name="file"; filename="t.txt"' in req.body


def test_token_only_sent_to_api_host(zoho: ZohoClient) -> None:
    with pytest.raises(ApiError, match="ZOHO_API_BASE"):
        zoho._url("https://evil.example.com/crm/v7/Calls")


def test_zoho_urls_validated(db_url: str, tmp_path: Path) -> None:
    from app.config import ConfigError

    with pytest.raises(ConfigError, match="ZOHO_API_BASE"):
        zoho_settings(db_url, tmp_path, ZOHO_API_BASE="http://www.zohoapis.in/crm/v7")


@responses.activate
def test_users_sync(zoho: ZohoClient, db: Session) -> None:
    add_token(responses)
    add_users(responses)
    db.add(ZohoUser(zoho_user_id="gone", email="left@example.com", active=True))
    db.commit()
    assert sync_zoho_users(db, zoho, NOW) == 2
    db.commit()
    assert db.get(ZohoUser, "900000000000001").email == "priya@example.com"  # lower-cased
    assert db.get(ZohoUser, "gone").active is False


@responses.activate
def test_tokens_not_logged(zoho: ZohoClient, zs: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    add_token(responses)
    add_users(responses)
    zoho.list_users()
    for secret in ("FAKE-ZOHO-ACCESS-TOKEN", zs.zoho_refresh_token.reveal(), zs.zoho_client_secret.reveal()):
        assert secret not in caplog.text


# ---------------------------------------------------------------------------
# sync step
# ---------------------------------------------------------------------------
def _mock_happy(rsps: Any, *, contacts: str | None = "search_contacts_two.json", leads: str | None = None) -> None:
    add_token(rsps)
    add_users(rsps)
    add_coql(rsps)
    add_search(rsps, "Contacts", contacts)
    add_search(rsps, "Leads", leads)
    add_create(rsps)
    add_attachment(rsps)


@responses.activate
def test_sync_contact_match(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs, translation=True)
    _mock_happy(responses)
    assert sync_call(db, zs, zoho, call, now=lambda: NOW) == "synced"
    payload = posted_json(responses, "/Calls")[0]["data"][0]
    assert payload == {
        "Subject": "Inbound call – +91XXXXXXXX11",
        "Call_Type": "Inbound",
        "Call_Start_Time": "2026-11-30T10:30:00+05:30",
        "Call_Duration": "02:05",
        "Description": payload["Description"],
        "RC_Call_ID": "RC1",
        "Owner": {"id": "900000000000001"},  # agent email matched case-insensitively
        "Who_Id": {"id": "800000000000012"},  # newest modified of the two matching contacts
    }
    assert len(payload["Description"]) <= zs.zoho_description_max_chars
    assert payload["Description"].endswith("… full transcript attached")
    db.refresh(call)
    assert call.status == "synced" and call.zoho_call_id == "600000000000001"
    assert call.zoho_module == "Contacts" and call.zoho_parent_id == "800000000000012"
    uploads = [c for c in responses.calls if "Attachments" in c.request.url]
    assert len(uploads) == 2  # transcript + translation
    assert not (zs.audio_dir / "RC1.mp3").exists()  # cleanup deleted the audio


@responses.activate
def test_sync_lead_match_and_outbound(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs, number="+919000022222", direction="Outbound")
    _mock_happy(responses, contacts=None, leads="search_leads_one.json")
    sync_call(db, zs, zoho, call, now=lambda: NOW)
    payload = posted_json(responses, "/Calls")[0]["data"][0]
    assert payload["What_Id"] == {"id": "700000000000021"} and payload["$se_module"] == "Leads"
    assert "Who_Id" not in payload
    assert payload["Call_Type"] == "Outbound" and payload["Outbound_Call_Status"] == "Completed"
    assert payload["Subject"] == "Outbound call – +91XXXXXXXX22"
    db.refresh(call)
    assert call.zoho_module == "Leads"
    # both the E.164 form and the bare 10 digits were tried on Contacts before moving on
    contact_searches = [c.request.url for c in responses.calls if "/Contacts/search" in c.request.url]
    assert len(contact_searches) == 2 and "9000022222" in contact_searches[1]


@responses.activate
def test_sync_unmatched_unlinked(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs, agent_email="nobody@example.com")
    _mock_happy(responses, contacts=None, leads=None)
    sync_call(db, zs, zoho, call, now=lambda: NOW)
    payload = posted_json(responses, "/Calls")[0]["data"][0]
    assert payload["Subject"] == "[Unmatched] Inbound call – +91XXXXXXXX11"
    assert "Who_Id" not in payload and "What_Id" not in payload
    assert payload["Owner"] == {"id": "900000000000002"}  # ZOHO_DEFAULT_OWNER_EMAIL fallback
    db.refresh(call)
    assert call.zoho_module == "Unmatched" and call.zoho_parent_id is None and call.status == "synced"


@responses.activate
def test_sync_unmatched_creates_lead(zs: Any, db: Session, engine: Any) -> None:
    s = replace(zs, zoho_unmatched_mode="create_lead")
    zoho = ZohoClient(s, make_sessionmaker(engine))
    call = _call(db, s)
    _mock_happy(responses, contacts=None, leads=None)
    add_create(responses, "Leads", "create_lead_success.json")
    sync_call(db, s, zoho, call, now=lambda: NOW)
    lead = posted_json(responses, "/Leads")[0]["data"][0]
    assert lead == {"Last_Name": "Unknown caller", "Phone": "+919000011111", "Lead_Source": "Phone call"}
    payload = posted_json(responses, "/Calls")[0]["data"][0]
    assert payload["What_Id"] == {"id": "700000000000077"} and payload["$se_module"] == "Leads"
    assert not payload["Subject"].startswith("[Unmatched]")
    db.refresh(call)
    assert call.zoho_module == "Leads" and call.zoho_parent_id == "700000000000077"


@responses.activate
def test_owner_omitted_when_no_user_matches(zs: Any, db: Session, engine: Any) -> None:
    s = replace(zs, zoho_default_owner_email="unknown@example.com")
    call = _call(db, s, agent_email=None)
    _mock_happy(responses)
    sync_call(db, s, ZohoClient(s, make_sessionmaker(engine)), call, now=lambda: NOW)
    assert "Owner" not in posted_json(responses, "/Calls")[0]["data"][0]


@responses.activate
def test_duplicate_check_existing_id_skips_create(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs, zoho_call_id="600000000000555")
    db.add(CallEvent(call_id=call.id, step="attachment", message=ATTACHED_MARK, from_status="transcribed",
                     to_status="transcribed"))
    db.commit()
    add_token(responses)
    add_users(responses)
    assert sync_call(db, zs, zoho, call, now=lambda: NOW) == "synced"
    assert posted_json(responses, "/Calls") == [] and not any("coql" in c.request.url for c in responses.calls)


@responses.activate
def test_duplicate_check_finds_call_in_zoho(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs)
    add_token(responses)
    add_users(responses)
    add_coql(responses, found=True)
    assert sync_call(db, zs, zoho, call, now=lambda: NOW) == "synced"
    assert posted_json(responses, "/Calls") == []
    db.refresh(call)
    assert call.zoho_call_id == "600000000000099" and call.status == "synced"


@responses.activate
def test_attachment_only_retry(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs)
    _mock_happy(responses)
    responses.replace(responses.POST, f"{API}/Calls/600000000000001/Attachments", status=500, json={"code": "INTERNAL_ERROR"})
    assert sync_call(db, zs, zoho, call, now=lambda: NOW) == "failed"
    db.refresh(call)
    assert call.status == "failed" and call.failed_step == "attachment" and call.zoho_call_id == "600000000000001"
    assert (zs.audio_dir / "RC1.mp3").exists()  # not cleaned up yet
    responses.calls.reset()
    responses.replace(responses.POST, f"{API}/Calls/600000000000001/Attachments", json=zfixture("attachment_success.json"))
    assert sync_call(db, zs, zoho, call, now=lambda: NOW + timedelta(minutes=5)) == "synced"
    urls = [c.request.url for c in responses.calls]
    assert not any(u.endswith("/coql") or u.endswith("/Calls") or "/search" in u for u in urls)  # attachment only
    db.refresh(call)
    assert call.status == "synced" and call.attempt_count == 0


@responses.activate
def test_zoho_rejects_record(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs)
    _mock_happy(responses)
    responses.replace(responses.POST, f"{API}/Calls", json=zfixture("create_call_invalid_owner.json"), status=400)
    assert sync_call(db, zs, zoho, call, now=lambda: NOW) == "failed"
    db.refresh(call)
    assert call.status == "failed" and call.failed_step == "zoho_sync" and "INVALID_DATA: Owner" in call.last_error
    assert call.zoho_call_id is None and call.next_attempt_at == NOW + timedelta(minutes=5)


@responses.activate
def test_rate_limit_defers(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs)
    add_token(responses)
    add_users(responses)
    responses.add(responses.POST, f"{API}/coql", status=429)
    assert sync_call(db, zs, zoho, call, now=lambda: NOW) == "deferred"
    db.refresh(call)
    assert call.status == "transcribed" and call.attempt_count == 0 and call.next_attempt_at == NOW + timedelta(seconds=60)


@responses.activate
def test_auth_failure_notifies_and_resolves(zs: Any, zoho: ZohoClient, db: Session) -> None:
    call = _call(db, zs)
    add_token(responses, status=400)
    assert sync_call(db, zs, zoho, call, now=lambda: NOW) == "auth_failed"
    db.refresh(call)
    assert call.attempt_count == 0 and call.next_attempt_at == NOW + timedelta(minutes=15)
    note = db.scalar(select(Notification).where(Notification.dedupe_key == "auth_failed:zoho"))
    assert note.level == "error" and "ZOHO_REFRESH_TOKEN" in note.message
    responses.reset()
    _mock_happy(responses)
    assert sync_call(db, zs, zoho, call, now=lambda: NOW + timedelta(minutes=15)) == "synced"
    db.refresh(note)
    assert note.resolved_at is not None


@responses.activate
def test_staging_logs_instead_of_writing(db_url: str, tmp_path: Path, engine: Any, db: Session,
                                         caplog: pytest.LogCaptureFixture) -> None:
    s = replace(zoho_settings(db_url, tmp_path), env="staging")
    zoho = ZohoClient(s, make_sessionmaker(engine))
    call = _call(db, s)
    add_token(responses)
    add_users(responses)
    add_coql(responses)
    add_search(responses, "Contacts", "search_contacts_two.json")
    caplog.set_level(logging.INFO)
    assert sync_call(db, s, zoho, call, now=lambda: NOW) == "synced"
    assert posted_json(responses, "/Calls") == [] and not any("Attachments" in c.request.url for c in responses.calls)
    assert "STAGING: would create Zoho Call" in caplog.text and '"Who_Id": {"id": "800000000000012"}' in caplog.text
    assert "namaste" not in caplog.text and "+919000011111" not in caplog.text  # no transcript, no full number
    db.refresh(call)
    assert call.status == "synced" and call.zoho_call_id is None and call.zoho_module == "Contacts"


def test_demo_env_never_writes(zs: Any, zoho: ZohoClient, db: Session) -> None:
    """Only ENV=production writes to Zoho; demo behaves like staging."""
    call = _call(db, zs)
    with responses.RequestsMock() as rsps:
        add_token(rsps)
        add_users(rsps)
        add_coql(rsps)
        add_search(rsps, "Contacts", "search_contacts_two.json")
        assert sync_call(db, replace(zs, env="demo"), zoho, call, now=lambda: NOW) == "synced"
        assert posted_json(rsps, "/Calls") == []


@pytest.mark.parametrize("seconds, fmt, expected", [
    (125, "mm:ss", "02:05"), (0, "mm:ss", "00:01"), (3725, "mm:ss", "62:05"),
    (125, "hh:mm", "00:03"), (20, "hh:mm", "00:01"), (3725, "hh:mm", "01:03"),
])
def test_call_duration_format(seconds: int, fmt: str, expected: str) -> None:
    assert format_call_duration(seconds, fmt) == expected


# ---------------------------------------------------------------------------
# worker end-to-end: downloaded → transcribed → synced
# ---------------------------------------------------------------------------
@responses.activate
def test_worker_runs_all_steps(zs: Any, engine: Any, db: Session) -> None:
    from app.worker import Worker
    from tests.test_worker import FakeTranscriber

    zs.audio_dir.mkdir(parents=True, exist_ok=True)
    (zs.audio_dir / "W1.mp3").write_bytes(b"audio")
    call = Call(rc_call_id="W1", status="downloaded", direction="Inbound", customer_number="+919000011111",
                agent_email="priya@example.com", start_time=NOW - timedelta(hours=1), duration_sec=120,
                next_attempt_at=NOW - timedelta(minutes=1))
    db.add(call)
    db.commit()
    _mock_happy(responses)
    w = Worker(zs, engine, make_sessionmaker(engine), transcriber_factory=lambda _s: FakeTranscriber(),
               clock=lambda: NOW)
    assert w.run_once() == 2  # transcribe, then Zoho sync
    db.expire_all()
    call = db.get(Call, call.id)
    assert call.status == "synced" and call.locked_by is None and call.zoho_call_id == "600000000000001"
    steps = [e.to_status for e in db.scalars(select(CallEvent).where(CallEvent.call_id == call.id).order_by(CallEvent.id))]
    assert steps[0] == "transcribed" and steps[-1] == "synced"


# ---------------------------------------------------------------------------
# daily cleanup, catch-up, backfill
# ---------------------------------------------------------------------------
def _age(path: Path, days: float) -> None:
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def test_daily_cleanup(zs: Any, db: Session) -> None:
    from datetime import datetime as dt

    now = dt.now(UTC)
    synced = _call(db, zs, "OLDSYNCED", status="synced")
    pending = _call(db, zs, "OLDPENDING", status="failed", failed_step="zoho_sync")
    fresh = _call(db, zs, "FRESH", status="synced")
    for name in ("OLDSYNCED", "OLDPENDING"):
        _age(zs.transcript_dir / f"{name}.txt", 40)
    _age(zs.audio_dir / "OLDSYNCED.mp3", 3)
    (zs.audio_dir / "x.part").write_bytes(b"p")
    _age(zs.audio_dir / "x.part", 2)
    selected = Call(rc_call_id="NEEDED", status="selected")
    db.add(selected)
    (zs.audio_dir / "NEEDED.mp3").write_bytes(b"a")
    _age(zs.audio_dir / "NEEDED.mp3", 3)
    db.add(Run(job="poll", started_at=now - timedelta(days=100), ok=True))
    db.add(Notification(level="info", kind="k", dedupe_key="old", message="m", resolved_at=now - timedelta(days=40)))
    db.add(Notification(level="info", kind="k", dedupe_key="open", message="m"))
    db.commit()
    stats = daily_cleanup(db, zs, now)
    db.commit()
    assert not (zs.transcript_dir / "OLDSYNCED.txt").exists()
    assert (zs.transcript_dir / "OLDPENDING.txt").exists()  # not in Zoho yet — kept
    assert (zs.transcript_dir / "FRESH.txt").exists()
    assert not (zs.audio_dir / "OLDSYNCED.mp3").exists() and not (zs.audio_dir / "x.part").exists()
    assert (zs.audio_dir / "NEEDED.mp3").exists() and (zs.audio_dir / "FRESH.mp3").exists()  # needed / too new
    assert stats.runs_deleted == 1 and stats.notifications_deleted == 1
    assert db.scalar(select(func.count()).select_from(Notification)) == 1
    assert synced.id and pending.id and fresh.id


@responses.activate
def test_catchup(zs: Any, db: Session, engine: Any, db_url: str, tmp_path: Path) -> None:
    from app.pipeline.catchup import run_catchup
    from app.ringcentral_client import RingCentralClient
    from tests import rc_helpers

    s = load_all(db_url, tmp_path)
    factory = make_sessionmaker(engine)
    rc_helpers.add_token(responses)
    rc_helpers.add_extensions(responses)
    rc_helpers.add_call_log(responses)
    add_token(responses)
    add_users(responses)
    result = run_catchup(engine, factory, s, RingCentralClient(s, factory, sleep=lambda _x: None),
                         ZohoClient(s, factory), now=NOW)
    assert result.ok and result.calls.inserted == 6 and result.extensions == 5 and result.zoho_users == 2
    first = next(c for c in responses.calls if "call-log" in c.request.url)
    assert "dateFrom=2026-11-23T06%3A00%3A00.000Z" in first.request.url  # 7 days back
    run = db.scalar(select(Run).where(Run.job == "catchup"))
    assert run.ok and run.items_processed == 6
    assert db.scalar(select(func.count()).select_from(RcExtension)) == 5


@responses.activate
def test_backfill_is_idempotent_and_windowed(db: Session, engine: Any, db_url: str, tmp_path: Path) -> None:
    from app.pipeline.catchup import run_backfill
    from app.ringcentral_client import RingCentralClient
    from tests import rc_helpers

    s = load_all(db_url, tmp_path)
    factory = make_sessionmaker(engine)
    rc_helpers.add_token(responses)
    rc_helpers.add_extensions(responses)
    rc_helpers.add_call_log(responses)
    client = RingCentralClient(s, factory, sleep=lambda _x: None)
    first = run_backfill(engine, factory, s, client, days=14, now=NOW)
    assert first.ok and first.calls.inserted == 6
    windows = [c.request.url for c in responses.calls if "call-log" in c.request.url and "page=2" not in c.request.url]
    assert len(windows) == 2  # two weekly slices, newest first
    second = run_backfill(engine, factory, s, client, days=14, now=NOW)
    assert second.ok and second.calls.inserted == 0
    assert db.scalar(select(func.count()).select_from(Call)) == 6
    assert [r.ok for r in db.scalars(select(Run).where(Run.job == "backfill"))] == [True, True]


def load_all(db_url: str, tmp_path: Path) -> Any:
    from app.config import ALL_COMPONENTS, BOOTSTRAP, load_settings
    from tests.conftest import fake_env

    env = fake_env(db_url, tmp_path, RC_CLIENT_ID="a", RC_CLIENT_SECRET="b", RC_JWT="c", ZOHO_CLIENT_ID="d",
                   ZOHO_CLIENT_SECRET="e", ZOHO_REFRESH_TOKEN="f", ZOHO_DEFAULT_OWNER_EMAIL="owner@example.com")
    from dataclasses import replace as _replace

    return _replace(load_settings(ALL_COMPONENTS - {BOOTSTRAP}, environ=env), env="production")
