"""Notifications JSON API used by the bell."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import AuditLog, Notification
from app.notifications import notify, unread_count
from app.timeutil import utcnow
from tests.conftest import csrf_token


def _json_post(client: Any, path: str) -> Any:
    token = csrf_token(client, "/")
    return client.post(path, json={}, headers={"X-CSRFToken": token, "Accept": "application/json"})


def _make(db: Session, n: int = 12) -> None:
    now = utcnow()
    for i in range(n):
        notify(db, ["info", "warning", "error"][i % 3], "test", f"test:{i}", f"Message {i}", now=now - timedelta(minutes=i))
    db.commit()


def test_summary_shape(viewer_client: Any, db: Session) -> None:
    _make(db)
    data = viewer_client.get("/api/notifications/summary").get_json()
    assert data["unread"] == 12
    assert len(data["items"]) == 10
    item = data["items"][0]
    assert set(item) >= {"id", "level", "kind", "message", "count", "last_seen", "last_seen_display", "read",
                         "resolved", "call_url"}
    assert item["message"] == "Message 0" and item["last_seen_display"].endswith("IST")


def test_mark_one_read(viewer_client: Any, db: Session) -> None:
    _make(db, 3)
    nid = db.scalar(select(Notification.id).where(Notification.dedupe_key == "test:1"))
    r = _json_post(viewer_client, f"/api/notifications/{nid}/read")
    assert r.status_code == 200 and r.get_json() == {"ok": True, "unread": 2}
    db.expire_all()
    assert db.get(Notification, nid).read_at is not None
    assert _json_post(viewer_client, "/api/notifications/999999/read").status_code == 404


def test_read_all(viewer_client: Any, db: Session) -> None:
    _make(db, 5)
    r = _json_post(viewer_client, "/api/notifications/read-all")
    assert r.get_json()["changed"] == 5
    assert unread_count(db) == 0
    assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "notifications_read_all")) == 1


def test_json_post_needs_csrf_header(viewer_client: Any, db: Session) -> None:
    _make(db, 1)
    r = viewer_client.post("/api/notifications/read-all", json={})
    assert r.status_code == 400 and r.get_json() == {"error": "form_expired"}
    assert unread_count(db) == 1


def test_form_post_redirects_back(viewer_client: Any, db: Session) -> None:
    _make(db, 2)
    token = csrf_token(viewer_client, "/notifications")
    r = viewer_client.post("/api/notifications/read-all", data={"csrf_token": token, "next": "/notifications?level=info"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/notifications?level=info")
    assert unread_count(db) == 0


def test_resolved_not_counted(viewer_client: Any, db: Session) -> None:
    _make(db, 2)
    from app.notifications import resolve

    resolve(db, "test:0")
    db.commit()
    assert viewer_client.get("/api/notifications/summary").get_json()["unread"] == 1


def test_get_not_allowed_on_post_endpoints(viewer_client: Any) -> None:
    assert viewer_client.get("/api/notifications/read-all").status_code == 405
