"""JSON endpoints for the notifications bar.

The POST endpoints also accept plain form posts (no JavaScript) and then
redirect back, so the notifications page works without JS.
"""

from __future__ import annotations

from typing import Any

from flask import Blueprint, abort, jsonify, redirect, request, url_for
from flask_login import current_user, login_required

from app.audit import audit
from app.dashboard import get_db, get_settings
from app.db import Notification
from app.notifications import latest, mark_all_read, mark_read, unread_count
from app.timeutil import format_local, humanize_ago

bp = Blueprint("api", __name__, url_prefix="/api")


def serialize(n: Notification) -> dict[str, Any]:
    tz = get_settings().tz
    return {
        "id": n.id,
        "level": n.level,
        "kind": n.kind,
        "message": n.message,
        "count": n.count,
        "first_seen": n.first_seen.isoformat() if n.first_seen else None,
        "last_seen": n.last_seen.isoformat() if n.last_seen else None,
        "last_seen_display": format_local(n.last_seen, tz),
        "last_seen_ago": humanize_ago(n.last_seen),
        "read": n.read_at is not None,
        "resolved": n.resolved_at is not None,
        "call_url": url_for("main.call_detail", call_id=n.call_id) if n.call_id else None,
    }


def _form_post() -> bool:
    return not request.is_json and request.accept_mimetypes.best != "application/json"


def _redirect_back() -> Any:
    target = request.form.get("next", "")
    if not (target.startswith("/") and not target.startswith("//") and "\\" not in target):
        target = url_for("main.notifications")
    return redirect(target)


@bp.route("/notifications/summary")
@login_required
def notifications_summary() -> Any:
    db = get_db()
    return jsonify(unread=unread_count(db), items=[serialize(n) for n in latest(db, 10)])


@bp.route("/notifications/<int:notification_id>/read", methods=["POST"])
@login_required
def notification_read(notification_id: int) -> Any:
    db = get_db()
    if not mark_read(db, notification_id):
        abort(404)
    audit(db, current_user.id, "notification_read", f"notification:{notification_id}")
    db.commit()
    if _form_post():
        return _redirect_back()
    return jsonify(ok=True, unread=unread_count(db))


@bp.route("/notifications/read-all", methods=["POST"])
@login_required
def notifications_read_all() -> Any:
    db = get_db()
    changed = mark_all_read(db)
    audit(db, current_user.id, "notifications_read_all", None, {"count": changed})
    db.commit()
    if _form_post():
        return _redirect_back()
    return jsonify(ok=True, changed=changed, unread=0)
