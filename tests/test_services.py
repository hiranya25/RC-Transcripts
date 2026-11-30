"""Notifications, selection, users/crypto, logging redaction, time helpers."""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pyotp
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import notifications as notif
from app import users as user_svc
from app.config import Settings
from app.crypto import DecryptionError, decrypt, encrypt
from app.db import Call, CallEvent, Notification, SelectionRule
from app.logging_setup import RedactingFormatter
from app.selection import (
    apply_rule_to_past,
    call_extension_ids,
    describe_selected_by,
    first_matching_rule,
    manual_pick,
    rule_matches,
)
from app.timeutil import UTC, format_duration, format_local, humanize_ago, local_day_start, utcnow

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# notifications
# ---------------------------------------------------------------------------
def test_notify_creates_then_dedupes(db: Session) -> None:
    n = notif.notify(db, "error", "call_failed", "call_failed:1", "first", now=NOW)
    db.commit()
    assert n.count == 1 and n.first_seen == NOW
    later = NOW + timedelta(minutes=5)
    n2 = notif.notify(db, "error", "call_failed", "call_failed:1", "second", now=later)
    db.commit()
    assert n2.id == n.id and n2.count == 2 and n2.message == "second" and n2.last_seen == later
    assert n2.first_seen == NOW
    assert db.scalar(select(Notification).where(Notification.dedupe_key == "call_failed:1")).count == 2


def test_resolve_and_reopen(db: Session) -> None:
    notif.notify(db, "warning", "disk_low", "disk_low", "low", now=NOW)
    notif.mark_all_read(db, now=NOW)
    assert notif.resolve(db, "disk_low", now=NOW + timedelta(hours=1)) is True
    assert notif.resolve(db, "disk_low") is False  # already resolved
    assert notif.resolve(db, "missing") is False
    db.commit()
    n = notif.notify(db, "warning", "disk_low", "disk_low", "low again", now=NOW + timedelta(hours=2))
    db.commit()
    assert n.resolved_at is None and n.read_at is None and n.count == 2


def test_unread_count_and_latest(db: Session) -> None:
    for i in range(12):
        notif.notify(db, "info", "k", f"k:{i}", f"m{i}", now=NOW + timedelta(minutes=i))
    db.commit()
    assert notif.unread_count(db) == 12
    first = db.scalar(select(Notification).where(Notification.dedupe_key == "k:0"))
    assert notif.mark_read(db, first.id) is True
    assert notif.mark_read(db, 999_999) is False
    notif.resolve(db, "k:1")
    db.commit()
    assert notif.unread_count(db) == 10
    latest = notif.latest(db, 10)
    assert len(latest) == 10
    assert all(n.resolved_at is None for n in latest)  # unresolved first
    assert latest[0].dedupe_key == "k:11"


def test_notify_rejects_unknown_level(db: Session) -> None:
    with pytest.raises(ValueError):
        notif.notify(db, "critical", "k", "k", "m")


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------
def _call(**kw) -> Call:  # type: ignore[no-untyped-def]
    base = dict(rc_call_id=secrets.token_hex(6), status="not_selected", direction="Inbound",
                customer_number="+919000011111", agent_extension_id="100", start_time=NOW - timedelta(days=1),
                duration_sec=60, raw_data={})
    base.update(kw)
    return Call(**base)


def _rule(rid: int, **kw) -> SelectionRule:  # type: ignore[no-untyped-def]
    base = dict(id=rid, type="agent", value="100", direction="both", active=True)
    base.update(kw)
    return SelectionRule(**base)


def test_agent_rule_matches_agent_and_legs() -> None:
    legs = {"legs": [{"from": {"phoneNumber": "+919000011111"}, "to": {"extensionId": "200"}},
                     {"to": {"extensionId": "300"}}]}
    call = _call(agent_extension_id="200", raw_data=legs)
    assert call_extension_ids(call) == {"200", "300"}
    assert rule_matches(_rule(1, value="300"), call)
    assert not rule_matches(_rule(1, value="999"), call)


@pytest.mark.parametrize("rule_dir, call_dir, expected", [
    ("both", "Inbound", True), ("both", "Outbound", True),
    ("inbound", "Inbound", True), ("inbound", "Outbound", False),
    ("outbound", "Outbound", True), ("outbound", "Inbound", False),
])
def test_rule_direction(rule_dir: str, call_dir: str, expected: bool) -> None:
    assert rule_matches(_rule(1, direction=rule_dir), _call(direction=call_dir)) is expected


def test_number_rule_and_inactive() -> None:
    call = _call()
    assert rule_matches(_rule(1, type="number", value="+919000011111"), call)
    assert not rule_matches(_rule(1, type="number", value="+919000022222"), call)
    assert not rule_matches(_rule(1, type="number", value="+919000011111", active=False), call)
    assert not rule_matches(_rule(1, type="number", value="+919000011111"), _call(customer_number=None))


def test_first_matching_rule_lowest_id() -> None:
    call = _call()
    rules = [_rule(5), _rule(2, type="number", value="+919000011111"), _rule(1, active=False)]
    assert first_matching_rule(rules, call).id == 2
    assert first_matching_rule([], call) is None


def test_manual_pick(db: Session) -> None:
    call = _call()
    db.add(call)
    db.flush()
    assert manual_pick(db, call, user_id=7, now=NOW) is True
    assert call.status == "selected" and call.selected_by == "manual:7" and call.next_attempt_at == NOW
    event = db.scalar(select(CallEvent).where(CallEvent.call_id == call.id))
    assert event.from_status == "not_selected" and event.to_status == "selected" and event.actor == "user:7"
    assert manual_pick(db, call, user_id=7) is False  # already selected


def test_apply_rule_to_past(db: Session) -> None:
    rule = SelectionRule(type="agent", value="100", direction="inbound", active=True)
    db.add(rule)
    recent = _call(start_time=NOW - timedelta(days=2))
    old = _call(start_time=NOW - timedelta(days=20))
    outbound = _call(start_time=NOW - timedelta(days=1), direction="Outbound")
    other_agent = _call(start_time=NOW - timedelta(days=1), agent_extension_id="555")
    synced = _call(start_time=NOW - timedelta(days=1), status="synced")
    db.add_all([recent, old, outbound, other_agent, synced])
    db.flush()
    assert apply_rule_to_past(db, rule, days=7, retention_days=90, now=NOW) == 1
    assert recent.status == "selected" and recent.selected_by == f"rule:agent:{rule.id}"
    assert old.status == "not_selected" and outbound.status == "not_selected" and synced.status == "synced"
    # days capped at retention
    assert apply_rule_to_past(db, rule, days=500, retention_days=30, now=NOW) == 1
    assert old.status == "selected"


def test_describe_selected_by() -> None:
    rules = {3: _rule(3, label="Priya")}
    users = {7: "a@example.com"}
    assert describe_selected_by(None, rules, users) == "Not selected by any rule"
    assert describe_selected_by("manual:7", rules, users) == "Picked by hand by a@example.com"
    assert "Priya" in describe_selected_by("rule:agent:3", rules, users)
    assert "deleted" in describe_selected_by("rule:number:9", rules, users)


# ---------------------------------------------------------------------------
# users, crypto
# ---------------------------------------------------------------------------
def test_encrypt_roundtrip_and_wrong_key(settings: Settings) -> None:
    token = encrypt(settings, "hello")
    assert token != "hello" and decrypt(settings, token) == "hello"
    from dataclasses import replace

    from app.config import Secret

    other = replace(settings, token_encryption_key=Secret(Fernet.generate_key().decode()))
    with pytest.raises(DecryptionError) as exc:
        decrypt(other, token)
    assert "hello" not in str(exc.value)


def test_password_hashing_and_policy(db: Session) -> None:
    with pytest.raises(user_svc.PasswordPolicyError):
        user_svc.create_user(db, "x@example.com", "short", "viewer")
    pw = "Pw-" + secrets.token_urlsafe(12)
    row = user_svc.create_user(db, "  X@Example.com ", pw, "viewer")
    assert row.email == "x@example.com" and row.password_hash.startswith("$argon2")
    assert pw not in row.password_hash
    assert user_svc.verify_password(row, pw) and not user_svc.verify_password(row, pw + "x")
    assert user_svc.verify_password(None, pw) is False
    assert user_svc.get_by_email(db, "X@EXAMPLE.COM").id == row.id
    with pytest.raises(ValueError):
        user_svc.create_user(db, "x@example.com", pw, "viewer")
    with pytest.raises(ValueError):
        user_svc.create_user(db, "y@example.com", pw, "superuser")


def test_lockout_logic(db: Session) -> None:
    row = user_svc.create_user(db, "l@example.com", "Pw-" + secrets.token_urlsafe(12))
    for _ in range(4):
        user_svc.register_failure(row, NOW)
    assert not user_svc.is_locked(row, NOW)
    user_svc.register_failure(row, NOW)
    assert user_svc.is_locked(row, NOW) and row.failed_logins == 0
    assert user_svc.is_locked(row, NOW + timedelta(minutes=14))
    assert not user_svc.is_locked(row, NOW + timedelta(minutes=15, seconds=1))
    user_svc.register_success(row, NOW)
    assert row.locked_until is None and row.last_login == NOW


def test_totp(settings: Settings, db: Session) -> None:
    secret = user_svc.new_totp_secret()
    code = pyotp.TOTP(secret).now()
    assert user_svc.verify_totp_code(secret, code)
    assert user_svc.verify_totp_code(secret, code[:3] + " " + code[3:])
    assert not user_svc.verify_totp_code(secret, "12345")
    assert not user_svc.verify_totp_code(secret, "")
    row = user_svc.create_user(db, "t@example.com", "Pw-" + secrets.token_urlsafe(12))
    user_svc.set_totp_secret(settings, row, secret)
    assert secret not in row.totp_secret_encrypted
    assert user_svc.get_totp_secret(settings, row) == secret
    assert "otpauth://totp/" in user_svc.provisioning_uri(secret, row.email)


# ---------------------------------------------------------------------------
# logging redaction
# ---------------------------------------------------------------------------
def _format(fmt: RedactingFormatter, msg: str) -> str:
    record = logging.LogRecord("t", logging.INFO, __file__, 1, msg, None, None)
    return fmt.format(record)


def test_redacting_formatter() -> None:
    secret_value = secrets.token_urlsafe(24)
    fmt = RedactingFormatter("%(message)s", secrets=[secret_value])
    jwt_like = "ey" + "J" + "a" * 20 + "." + "b" * 20 + "." + "c" * 10
    zoho_like = "1000." + "a1" * 16 + "." + "b2" * 16
    out = _format(fmt, f"key={secret_value} Authorization: Bearer abc.def-123 jwt={jwt_like} z={zoho_like} "
                       f"url=postgresql+psycopg://user:hunter2pass@db/x caller=+91 90000 12345")
    assert secret_value not in out
    assert "abc.def-123" not in out and "Bearer ***" in out
    assert jwt_like not in out and zoho_like not in out
    assert "hunter2pass" not in out and "user:***@db" in out
    assert "90000 12345" not in out and "+91XXXXXXXX45" in out


def test_redaction_covers_tracebacks() -> None:
    secret_value = secrets.token_urlsafe(24)
    fmt = RedactingFormatter("%(message)s", secrets=[secret_value])
    try:
        raise RuntimeError(f"failed with {secret_value}")
    except RuntimeError:
        import sys

        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
    assert secret_value not in fmt.format(record)


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------
def test_time_helpers() -> None:
    ist = ZoneInfo("Asia/Kolkata")
    assert format_local(NOW, ist) == "30 Nov 2026, 14:30 IST"
    assert format_local(None, ist) == "—"
    assert local_day_start(NOW.astimezone(ist).date(), ist) == datetime(2026, 11, 29, 18, 30, tzinfo=timezone.utc)
    assert format_duration(272) == "04:32" and format_duration(3723) == "1:02:03" and format_duration(None) == "—"
    assert humanize_ago(NOW - timedelta(minutes=3), now=NOW) == "3 min ago"
    assert humanize_ago(None) == "never"
    assert utcnow().tzinfo is not None
