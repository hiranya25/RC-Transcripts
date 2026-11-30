"""Admin actions really change the right rows and are audited."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pyotp
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import users as user_svc
from app.db import AuditLog, Call, CallEvent, DashboardUser, Notification, RcExtension, SelectionRule
from app.notifications import notify
from app.timeutil import utcnow
from tests.conftest import PASSWORD, create_user, csrf_token, get_user, login, post


def _audits(db: Session, action: str) -> int:
    return int(db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == action)) or 0)


def _call(db: Session, status: str) -> Call:
    call = db.scalar(select(Call).where(Call.status == status).order_by(Call.id).limit(1))
    assert call is not None, status
    return call


# --- calls -----------------------------------------------------------------
def test_manual_pick(admin_client: Any, seeded: Session, admin: dict[str, Any]) -> None:
    call = _call(seeded, "not_selected")
    before = _audits(seeded, "call_manual_pick")
    r = post(admin_client, f"/calls/{call.id}/transcribe", token_page=f"/calls/{call.id}")
    assert r.status_code == 302
    seeded.expire_all()
    call = seeded.get(Call, call.id)
    assert call.status == "selected" and call.selected_by == f"manual:{admin['id']}"
    assert abs((call.next_attempt_at - utcnow()).total_seconds()) < 60
    event = seeded.scalar(select(CallEvent).where(CallEvent.call_id == call.id).order_by(CallEvent.id.desc()).limit(1))
    assert event.to_status == "selected" and event.actor == f"user:{admin['id']}"
    assert _audits(seeded, "call_manual_pick") == before + 1


def test_manual_pick_rejects_other_statuses(admin_client: Any, seeded: Session) -> None:
    call = _call(seeded, "synced")
    r = post(admin_client, f"/calls/{call.id}/transcribe")
    assert r.status_code == 302
    seeded.expire_all()
    assert seeded.get(Call, call.id).status == "synced"


def test_bulk_pick(admin_client: Any, seeded: Session) -> None:
    eligible = list(seeded.scalars(select(Call).where(Call.status == "not_selected").limit(3)))
    synced = _call(seeded, "synced")
    ids = [str(c.id) for c in eligible] + [str(synced.id), "abc"]
    r = post(admin_client, "/calls/transcribe-bulk", {"call_ids": ids, "next": "/calls?status=not_selected"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/calls?status=not_selected")
    seeded.expire_all()
    assert all(seeded.get(Call, c.id).status == "selected" for c in eligible)
    assert seeded.get(Call, synced.id).status == "synced"
    page = admin_client.get("/calls").get_data(as_text=True)
    assert "3 call(s) queued for transcription. 1 skipped" in page


def test_bulk_pick_blocks_external_redirect(admin_client: Any, seeded: Session) -> None:
    r = post(admin_client, "/calls/transcribe-bulk", {"call_ids": [], "next": "//evil.example.com"})
    assert "evil" not in r.headers["Location"]


def test_retry_now(admin_client: Any, seeded: Session) -> None:
    call = _call(seeded, "failed")
    attempts = call.attempt_count
    assert call.next_attempt_at > utcnow()
    r = post(admin_client, f"/calls/{call.id}/retry")
    assert r.status_code == 302
    seeded.expire_all()
    call = seeded.get(Call, call.id)
    assert call.next_attempt_at <= utcnow() + timedelta(seconds=5)
    assert call.attempt_count == attempts and call.status == "failed"
    assert _audits(seeded, "call_retry") >= 1


def test_retry_not_allowed_for_synced(admin_client: Any, seeded: Session) -> None:
    call = _call(seeded, "synced")
    before = call.next_attempt_at
    post(admin_client, f"/calls/{call.id}/retry")
    seeded.expire_all()
    assert seeded.get(Call, call.id).next_attempt_at == before


# --- rules -------------------------------------------------------------------
def test_add_person_rule(admin_client: Any, seeded: Session) -> None:
    ext = seeded.scalar(select(RcExtension).where(RcExtension.name == "Aarav Mehta"))
    before = _audits(seeded, "rule_created")
    r = post(admin_client, "/rules", {"type": "agent", "extension_id": ext.extension_id, "direction": "inbound"})
    assert r.status_code == 302
    rule = seeded.scalar(select(SelectionRule).where(SelectionRule.value == ext.extension_id))
    assert rule.type == "agent" and rule.direction == "inbound" and rule.label == "Aarav Mehta" and rule.active
    assert _audits(seeded, "rule_created") == before + 1
    # identical rule is refused
    post(admin_client, "/rules", {"type": "agent", "extension_id": ext.extension_id, "direction": "inbound"})
    assert len(list(seeded.scalars(select(SelectionRule).where(SelectionRule.value == ext.extension_id)))) == 1


def test_add_number_rule_normalizes(admin_client: Any, seeded: Session) -> None:
    post(admin_client, "/rules", {"type": "number", "number": "090000 99999", "direction": "both", "label": "Test"})
    rule = seeded.scalar(select(SelectionRule).where(SelectionRule.label == "Test"))
    assert rule.value == "+919000099999"
    audit = seeded.scalar(select(AuditLog).where(AuditLog.target == f"rule:{rule.id}"))
    assert "+919000099999" not in str(audit.details)  # numbers are masked in the audit log


@pytest.mark.parametrize("data", [
    {"type": "number", "number": "123", "direction": "both"},
    {"type": "agent", "extension_id": "does-not-exist", "direction": "both"},
    {"type": "other", "direction": "both"},
    {"type": "number", "number": "9000012345", "direction": "sideways"},
])
def test_add_rule_validation(admin_client: Any, seeded: Session, data: dict[str, str]) -> None:
    before = seeded.scalar(select(func.count()).select_from(SelectionRule))
    post(admin_client, "/rules", data)
    assert seeded.scalar(select(func.count()).select_from(SelectionRule)) == before


def test_toggle_direction_delete(admin_client: Any, seeded: Session) -> None:
    rule = seeded.scalar(select(SelectionRule).where(SelectionRule.active.is_(True)).limit(1))
    rid = rule.id
    post(admin_client, f"/rules/{rid}/toggle")
    seeded.expire_all()
    assert seeded.get(SelectionRule, rid).active is False
    post(admin_client, f"/rules/{rid}/toggle")
    seeded.expire_all()
    assert seeded.get(SelectionRule, rid).active is True
    post(admin_client, f"/rules/{rid}/direction", {"direction": "outbound"})
    seeded.expire_all()
    assert seeded.get(SelectionRule, rid).direction == "outbound"
    notify(seeded, "info", "rule_inactive", f"rule_inactive:{rid}", "inactive")
    seeded.commit()
    post(admin_client, f"/rules/{rid}/delete")
    seeded.expire_all()
    assert seeded.get(SelectionRule, rid) is None
    note = seeded.scalar(select(Notification).where(Notification.dedupe_key == f"rule_inactive:{rid}"))
    assert note.resolved_at is not None
    for action in ("rule_paused", "rule_resumed", "rule_direction_changed", "rule_deleted"):
        assert _audits(seeded, action) == 1


def test_apply_rule_to_past(admin_client: Any, seeded: Session) -> None:
    target = seeded.scalar(
        select(Call).where(Call.status == "not_selected", Call.customer_number.is_not(None),
                           Call.start_time >= utcnow() - timedelta(days=5)).limit(1)
    )
    post(admin_client, "/rules", {"type": "number", "number": target.customer_number, "direction": "both",
                                  "label": "Apply test"})
    rule = seeded.scalar(select(SelectionRule).where(SelectionRule.label == "Apply test"))
    matching = list(seeded.scalars(select(Call).where(
        Call.status == "not_selected", Call.customer_number == target.customer_number,
        Call.start_time >= utcnow() - timedelta(days=7))))
    r = post(admin_client, f"/rules/{rule.id}/apply", {"days": "7"})
    assert r.status_code == 302
    seeded.expire_all()
    for c in matching:
        c = seeded.get(Call, c.id)
        assert c.status == "selected" and c.selected_by == f"rule:number:{rule.id}"
    audit = seeded.scalar(select(AuditLog).where(AuditLog.action == "rule_applied_to_past"))
    assert audit.details == {"days": 7, "selected": len(matching)}


def test_apply_caps_days_at_retention(admin_client: Any, seeded: Session) -> None:
    rule = seeded.scalar(select(SelectionRule).where(SelectionRule.active.is_(True)).limit(1))
    post(admin_client, f"/rules/{rule.id}/apply", {"days": "9999"})
    audit = seeded.scalar(select(AuditLog).where(AuditLog.action == "rule_applied_to_past"))
    assert audit.details["days"] == 90


# --- users -------------------------------------------------------------------
def test_create_user_and_manage(admin_client: Any, db: Session, settings: Any, admin: dict[str, Any]) -> None:
    r = post(admin_client, "/users", {"email": "New@Example.com", "password": PASSWORD, "role": "viewer"})
    assert r.status_code == 302
    row = db.scalar(select(DashboardUser).where(DashboardUser.email == "new@example.com"))
    assert row is not None and row.role == "viewer"
    uid = row.id
    post(admin_client, f"/users/{uid}/role", {"role": "admin"})
    assert get_user(db, uid).role == "admin"
    post(admin_client, f"/users/{uid}/toggle-active")
    assert get_user(db, uid).active is False
    post(admin_client, f"/users/{uid}/toggle-active")
    assert get_user(db, uid).active is True
    u = get_user(db, uid)
    u.failed_logins, u.locked_until = 3, utcnow() + timedelta(minutes=10)
    user_svc.set_totp_secret(settings, u, user_svc.new_totp_secret())
    db.commit()
    post(admin_client, f"/users/{uid}/unlock")
    post(admin_client, f"/users/{uid}/reset-2fa")
    u = get_user(db, uid)
    assert u.locked_until is None and u.failed_logins == 0 and u.totp_secret_encrypted is None
    new_pw = "Pw-new-" + PASSWORD
    post(admin_client, f"/users/{uid}/password", {"password": new_pw})
    assert user_svc.verify_password(get_user(db, uid), new_pw)
    for action in ("user_created", "user_role_changed", "user_deactivated", "user_activated", "user_unlocked",
                   "user_2fa_reset", "user_password_reset"):
        assert _audits(db, action) == 1, action


def test_user_validation(admin_client: Any, db: Session, admin: dict[str, Any]) -> None:
    post(admin_client, "/users", {"email": "weak@example.com", "password": "short", "role": "viewer"})
    post(admin_client, "/users", {"email": "not-an-email", "password": PASSWORD, "role": "viewer"})
    post(admin_client, "/users", {"email": admin["email"], "password": PASSWORD, "role": "viewer"})
    assert db.scalar(select(func.count()).select_from(DashboardUser)) == 1


def test_cannot_lock_yourself_out(admin_client: Any, db: Session, admin: dict[str, Any]) -> None:
    post(admin_client, f"/users/{admin['id']}/role", {"role": "viewer"})
    post(admin_client, f"/users/{admin['id']}/toggle-active")
    row = get_user(db, admin["id"])
    assert row.role == "admin" and row.active


def test_last_admin_protected(admin_client: Any, db: Session, settings: Any, admin: dict[str, Any]) -> None:
    uid, _ = create_user(db, settings, "second@example.com", "admin", totp=True)
    post(admin_client, f"/users/{uid}/role", {"role": "viewer"})
    assert get_user(db, uid).role == "viewer"  # allowed: another admin remains
    me = get_user(db, admin["id"])
    assert user_svc.active_admin_count(db) == 1 and me.role == "admin"


# --- own account -----------------------------------------------------------
def test_change_own_password(viewer_client: Any, db: Session, viewer: dict[str, Any]) -> None:
    new_pw = "Pw-changed-" + PASSWORD
    post(viewer_client, "/account/password", {"current_password": "wrong", "new_password": new_pw,
                                              "confirm_password": new_pw})
    assert user_svc.verify_password(get_user(db, viewer["id"]), PASSWORD)
    post(viewer_client, "/account/password", {"current_password": PASSWORD, "new_password": new_pw,
                                              "confirm_password": new_pw})
    assert user_svc.verify_password(get_user(db, viewer["id"]), new_pw)
    assert _audits(db, "password_changed") == 1


def test_viewer_enables_and_disables_2fa(viewer_client: Any, db: Session, settings: Any,
                                         viewer: dict[str, Any]) -> None:
    import re

    page = viewer_client.get("/account/2fa").get_data(as_text=True)
    secret = re.search(r'class="secret-key">([A-Z2-7]+)<', page).group(1)
    token = csrf_token(viewer_client, "/account/2fa")
    viewer_client.post("/account/2fa", data={"csrf_token": token, "code": pyotp.TOTP(secret).now()})
    assert user_svc.get_totp_secret(settings, get_user(db, viewer["id"])) == secret
    post(viewer_client, "/account/2fa/disable", {"current_password": PASSWORD})
    assert get_user(db, viewer["id"]).totp_secret_encrypted is None


def test_admin_cannot_disable_own_2fa(admin_client: Any, db: Session, admin: dict[str, Any]) -> None:
    post(admin_client, "/account/2fa/disable", {"current_password": PASSWORD})
    assert get_user(db, admin["id"]).totp_secret_encrypted is not None


def test_login_after_password_reset_by_admin(admin_client: Any, app: Any, db: Session, viewer: dict[str, Any]) -> None:
    new_pw = "Pw-temp-" + PASSWORD
    post(admin_client, f"/users/{viewer['id']}/password", {"password": new_pw})
    from tests.conftest import _https_client

    c = _https_client(app)
    assert login(c, viewer["email"], password=new_pw).status_code == 302
