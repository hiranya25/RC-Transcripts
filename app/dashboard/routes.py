"""Dashboard pages and admin actions (CLAUDE.md §12)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, or_, select

from app import phone
from app import users as user_svc
from app.audit import audit
from app.dashboard import get_db, get_settings
from app.dashboard import queries as q
from app.dashboard.auth import admin_required
from app.db import (
    LEVELS,
    PENDING_STATUSES,
    ROLES,
    RULE_DIRECTIONS,
    RULE_TYPES,
    AuditLog,
    Call,
    CallEvent,
    DashboardUser,
    Notification,
    RcExtension,
    Run,
    SelectionRule,
)
from app.notifications import resolve
from app.selection import apply_rule_to_past, describe_selected_by, manual_pick
from app.timeutil import utcnow

bp = Blueprint("main", __name__)

#: Statuses for which "Retry now" makes sense.
RETRYABLE = ("failed", "selected", "downloaded", "transcribed")
TRANSCRIPT_PREVIEW_CHARS = 20_000
MAX_BULK = 200


def _user_names(session: Any) -> dict[int, str]:
    return {uid: email for uid, email in session.execute(select(DashboardUser.id, DashboardUser.email))}


def _back(default: str) -> str:
    """Safe redirect target from the ``next`` form field."""
    target = request.form.get("next", "")
    if target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return default


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------
@bp.route("/")
@login_required
def overview() -> Any:
    db = get_db()
    data = q.overview(db, get_settings())
    return render_template("overview.html", d=data)


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------
@bp.route("/calls")
@login_required
def calls() -> Any:
    db = get_db()
    settings = get_settings()
    filters = q.CallFilters.from_args(request.args)
    page = q.paginate(db, q.calls_query(filters, settings), q.parse_page(request.args.get("page")))
    return render_template(
        "calls.html",
        page=page,
        filters=filters,
        extensions=q.extensions(db),
        filter_args=filters.as_args(),
    )


@bp.route("/calls/<int:call_id>")
@login_required
def call_detail(call_id: int) -> Any:
    db = get_db()
    settings = get_settings()
    call = db.get(Call, call_id)
    if call is None:
        abort(404)
    events = list(db.scalars(select(CallEvent).where(CallEvent.call_id == call.id).order_by(CallEvent.at)))
    audits = list(
        db.scalars(select(AuditLog).where(AuditLog.target == f"call:{call.id}").order_by(AuditLog.at))
    )
    rules = {r.id: r for r in db.scalars(select(SelectionRule))}
    users = _user_names(db)
    notes = list(
        db.scalars(select(Notification).where(Notification.call_id == call.id).order_by(Notification.last_seen.desc()))
    )
    zoho_url = None
    zoho_parent_url = None
    if settings.zoho_crm_web_url and call.zoho_call_id:
        zoho_url = f"{settings.zoho_crm_web_url}/tab/Calls/{call.zoho_call_id}"
        if call.zoho_parent_id and call.zoho_module in ("Contacts", "Leads"):
            zoho_parent_url = f"{settings.zoho_crm_web_url}/tab/{call.zoho_module}/{call.zoho_parent_id}"
    return render_template(
        "call_detail.html",
        call=call,
        events=events,
        audits=audits,
        users=users,
        notes=notes,
        why=describe_selected_by(call.selected_by, rules, users),
        zoho_url=zoho_url,
        zoho_parent_url=zoho_parent_url,
        transcript=_transcript_preview(call) if settings.dashboard_show_transcripts else None,
        retryable=call.status in RETRYABLE,
        agent_ext=db.get(RcExtension, call.agent_extension_id) if call.agent_extension_id else None,
    )


def _transcript_preview(call: Call) -> str | None:
    """First part of the local transcript file (only inside TRANSCRIPT_DIR)."""
    if not call.transcript_path:
        return None
    base = get_settings().transcript_dir.resolve()
    path = Path(call.transcript_path)
    if not path.is_absolute():
        path = base / path
    try:
        path = path.resolve()
        if not path.is_relative_to(base) or not path.is_file():
            return None
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(TRANSCRIPT_PREVIEW_CHARS)
    except OSError:
        return None


@bp.route("/calls/<int:call_id>/transcribe", methods=["POST"])
@admin_required
def call_transcribe(call_id: int) -> Any:
    db = get_db()
    call = db.get(Call, call_id)
    if call is None:
        abort(404)
    if manual_pick(db, call, current_user.id):
        audit(db, current_user.id, "call_manual_pick", f"call:{call.id}", {"rc_call_id": call.rc_call_id})
        db.commit()
        flash("Call queued for transcription.", "success")
    else:
        flash("Only calls that are not selected can be picked for transcription.", "error")
    return redirect(_back(url_for("main.call_detail", call_id=call_id)))


@bp.route("/calls/transcribe-bulk", methods=["POST"])
@admin_required
def calls_transcribe_bulk() -> Any:
    db = get_db()
    ids = [int(v) for v in request.form.getlist("call_ids") if v.isdigit()][:MAX_BULK]
    picked = 0
    for call in db.scalars(select(Call).where(Call.id.in_(ids))) if ids else []:
        if manual_pick(db, call, current_user.id):
            audit(db, current_user.id, "call_manual_pick", f"call:{call.id}", {"rc_call_id": call.rc_call_id, "bulk": True})
            picked += 1
    db.commit()
    skipped = len(ids) - picked
    if not ids:
        flash("No calls were ticked.", "info")
    else:
        msg = f"{picked} call(s) queued for transcription."
        if skipped:
            msg += f" {skipped} skipped (already selected or not eligible)."
        flash(msg, "success" if picked else "info")
    return redirect(_back(url_for("main.calls")))


@bp.route("/calls/<int:call_id>/retry", methods=["POST"])
@admin_required
def call_retry(call_id: int) -> Any:
    db = get_db()
    call = db.get(Call, call_id)
    if call is None:
        abort(404)
    if call.status not in RETRYABLE:
        flash("This call has nothing to retry.", "error")
        return redirect(_back(url_for("main.call_detail", call_id=call_id)))
    call.next_attempt_at = utcnow()
    from app.calls import record_event

    record_event(
        db, call, from_status=call.status, to_status=call.status, step=call.failed_step,
        message="Retry requested from the dashboard", actor=f"user:{current_user.id}",
    )
    audit(db, current_user.id, "call_retry", f"call:{call.id}", {"status": call.status, "failed_step": call.failed_step})
    db.commit()
    flash("Retry scheduled — the next worker run will pick this call up.", "success")
    return redirect(_back(url_for("main.call_detail", call_id=call_id)))


# ---------------------------------------------------------------------------
# Selection rules
# ---------------------------------------------------------------------------
@bp.route("/rules")
@admin_required
def rules() -> Any:
    db = get_db()
    rows = list(db.scalars(select(SelectionRule).order_by(SelectionRule.id)))
    exts = q.extensions(db)
    return render_template(
        "rules.html",
        rules=rows,
        usage=q.rule_usage(db, rows),
        ext_by_id={e.extension_id: e for e in exts},
        extensions=exts,
        users=_user_names(db),
        retention_days=get_settings().rc_recording_retention_days,
    )


@bp.route("/rules", methods=["POST"])
@admin_required
def rules_add() -> Any:
    db = get_db()
    rtype = request.form.get("type", "")
    direction = request.form.get("direction", "both")
    label = request.form.get("label", "").strip()[:200] or None
    if rtype not in RULE_TYPES or direction not in RULE_DIRECTIONS:
        flash("Choose a rule type and direction.", "error")
        return redirect(url_for("main.rules"))
    if rtype == "agent":
        ext = db.get(RcExtension, request.form.get("extension_id", ""))
        if ext is None:
            flash("Pick a person from the list.", "error")
            return redirect(url_for("main.rules"))
        value = ext.extension_id
        label = label or ext.name
    else:
        value = phone.normalize(request.form.get("number", ""))
        if value is None:
            flash("Enter a valid phone number (at least 7 digits).", "error")
            return redirect(url_for("main.rules"))
    duplicate = db.scalar(
        select(SelectionRule).where(
            SelectionRule.type == rtype, SelectionRule.value == value, SelectionRule.direction == direction
        )
    )
    if duplicate is not None:
        flash(f"An identical rule already exists (#{duplicate.id}).", "error")
        return redirect(url_for("main.rules"))
    rule = SelectionRule(type=rtype, value=value, label=label, direction=direction, active=True, created_by=current_user.id)
    db.add(rule)
    db.flush()
    audit(db, current_user.id, "rule_created", f"rule:{rule.id}",
          {"type": rtype, "value": phone.mask(value) if rtype == "number" else value, "direction": direction})
    db.commit()
    flash(f"Rule #{rule.id} added. It applies to new calls; use “Apply to past calls” for older ones.", "success")
    return redirect(url_for("main.rules"))


def _rule_or_404(rule_id: int) -> SelectionRule:
    rule = get_db().get(SelectionRule, rule_id)
    if rule is None:
        abort(404)
    return rule


@bp.route("/rules/<int:rule_id>/toggle", methods=["POST"])
@admin_required
def rules_toggle(rule_id: int) -> Any:
    db = get_db()
    rule = _rule_or_404(rule_id)
    rule.active = not rule.active
    audit(db, current_user.id, "rule_resumed" if rule.active else "rule_paused", f"rule:{rule.id}")
    db.commit()
    flash(f"Rule #{rule.id} {'resumed' if rule.active else 'paused'}.", "success")
    return redirect(url_for("main.rules"))


@bp.route("/rules/<int:rule_id>/direction", methods=["POST"])
@admin_required
def rules_direction(rule_id: int) -> Any:
    db = get_db()
    rule = _rule_or_404(rule_id)
    direction = request.form.get("direction", "")
    if direction not in RULE_DIRECTIONS:
        abort(400)
    old = rule.direction
    rule.direction = direction
    audit(db, current_user.id, "rule_direction_changed", f"rule:{rule.id}", {"from": old, "to": direction})
    db.commit()
    flash(f"Rule #{rule.id} now applies to {direction} calls.", "success")
    return redirect(url_for("main.rules"))


@bp.route("/rules/<int:rule_id>/delete", methods=["POST"])
@admin_required
def rules_delete(rule_id: int) -> Any:
    db = get_db()
    rule = _rule_or_404(rule_id)
    audit(db, current_user.id, "rule_deleted", f"rule:{rule.id}",
          {"type": rule.type, "label": rule.label, "direction": rule.direction})
    resolve(db, f"rule_inactive:{rule.id}")
    db.delete(rule)
    db.commit()
    flash(f"Rule #{rule_id} deleted. Calls it already selected are not affected.", "success")
    return redirect(url_for("main.rules"))


@bp.route("/rules/<int:rule_id>/apply", methods=["POST"])
@admin_required
def rules_apply(rule_id: int) -> Any:
    db = get_db()
    settings = get_settings()
    rule = _rule_or_404(rule_id)
    if not rule.active:
        flash("Resume the rule before applying it to past calls.", "error")
        return redirect(url_for("main.rules"))
    try:
        days = int(request.form.get("days", "7"))
    except ValueError:
        days = 7
    days = max(1, min(days, settings.rc_recording_retention_days))
    changed = apply_rule_to_past(db, rule, days, settings.rc_recording_retention_days, actor=f"user:{current_user.id}")
    audit(db, current_user.id, "rule_applied_to_past", f"rule:{rule.id}", {"days": days, "selected": changed})
    db.commit()
    flash(f"Rule #{rule.id} applied to the last {days} day(s): {changed} call(s) queued for transcription.", "success")
    return redirect(url_for("main.rules"))


# ---------------------------------------------------------------------------
# Notifications history
# ---------------------------------------------------------------------------
@bp.route("/notifications")
@login_required
def notifications() -> Any:
    db = get_db()
    level = request.args.get("level", "")
    state = request.args.get("state", "")
    kind = request.args.get("kind", "").strip()[:64]
    stmt = select(Notification)
    if level in LEVELS:
        stmt = stmt.where(Notification.level == level)
    if state == "open":
        stmt = stmt.where(Notification.resolved_at.is_(None))
    elif state == "unread":
        stmt = stmt.where(Notification.read_at.is_(None), Notification.resolved_at.is_(None))
    elif state == "resolved":
        stmt = stmt.where(Notification.resolved_at.is_not(None))
    if kind:
        stmt = stmt.where(Notification.kind == kind)
    stmt = stmt.order_by(Notification.last_seen.desc())
    page = q.paginate(db, stmt, q.parse_page(request.args.get("page")))
    kinds = [k for (k,) in db.execute(select(Notification.kind).distinct().order_by(Notification.kind))]
    args = {k: v for k, v in {"level": level, "state": state, "kind": kind}.items() if v}
    return render_template("notifications.html", page=page, kinds=kinds, f=args, filter_args=args)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
@bp.route("/health")
@admin_required
def health() -> Any:
    db = get_db()
    settings = get_settings()
    snapshot = q.latest_health(db)
    runs = list(db.scalars(select(Run).order_by(Run.started_at.desc()).limit(40)))
    jobs = {}
    for job in [j for (j,) in db.execute(select(Run.job).distinct())]:
        jobs[job] = {"ok": q.last_run(db, job, ok=True), "failed": q.last_run(db, job, ok=False)}
    return render_template(
        "health.html",
        snapshot=snapshot,
        runs=runs,
        jobs=jobs,
        queue=q.queue_sizes(db),
        failed_by_step=q.failed_by_step(db),
        oldest=q.oldest_pending(db),
        heartbeat=q.checkpoint(db, "worker_heartbeat"),
        rc_poll=q.checkpoint(db, "rc_poll"),
        secrets=settings.secret_status(),
        pending_statuses=PENDING_STATUSES,
    )


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
@bp.route("/users")
@admin_required
def users() -> Any:
    db = get_db()
    rows = list(db.scalars(select(DashboardUser).order_by(DashboardUser.email)))
    return render_template("users.html", rows=rows, roles=ROLES, now=utcnow())


@bp.route("/users", methods=["POST"])
@admin_required
def users_create() -> Any:
    db = get_db()
    role = request.form.get("role", "viewer")
    try:
        row = user_svc.create_user(db, request.form.get("email", ""), request.form.get("password", ""), role)
    except (ValueError, user_svc.PasswordPolicyError) as exc:
        db.rollback()
        flash(str(exc) if str(exc) else "Could not create the user.", "error")
        return redirect(url_for("main.users"))
    audit(db, current_user.id, "user_created", f"user:{row.id}", {"email": row.email, "role": role})
    db.commit()
    note = " They will set up two-factor at first sign-in." if role == "admin" else ""
    flash(f"User {row.email} created. Share the temporary password with them in person.{note}", "success")
    return redirect(url_for("main.users"))


def _target_user(user_id: int) -> DashboardUser:
    row = get_db().get(DashboardUser, user_id)
    if row is None:
        abort(404)
    return row


def _would_remove_last_admin(row: DashboardUser) -> bool:
    return row.is_admin and row.active and user_svc.active_admin_count(get_db()) <= 1


@bp.route("/users/<int:user_id>/role", methods=["POST"])
@admin_required
def users_role(user_id: int) -> Any:
    db = get_db()
    row = _target_user(user_id)
    role = request.form.get("role", "")
    if role not in ROLES:
        abort(400)
    if row.id == current_user.id:
        flash("You cannot change your own role.", "error")
        return redirect(url_for("main.users"))
    if role != "admin" and _would_remove_last_admin(row):
        flash("At least one active admin is required.", "error")
        return redirect(url_for("main.users"))
    old = row.role
    row.role = role
    audit(db, current_user.id, "user_role_changed", f"user:{row.id}", {"from": old, "to": role})
    db.commit()
    flash(f"{row.email} is now {role}.", "success")
    return redirect(url_for("main.users"))


@bp.route("/users/<int:user_id>/toggle-active", methods=["POST"])
@admin_required
def users_toggle_active(user_id: int) -> Any:
    db = get_db()
    row = _target_user(user_id)
    if row.id == current_user.id:
        flash("You cannot deactivate yourself.", "error")
        return redirect(url_for("main.users"))
    if row.active and _would_remove_last_admin(row):
        flash("At least one active admin is required.", "error")
        return redirect(url_for("main.users"))
    row.active = not row.active
    audit(db, current_user.id, "user_activated" if row.active else "user_deactivated", f"user:{row.id}")
    db.commit()
    flash(f"{row.email} {'activated' if row.active else 'deactivated'}.", "success")
    return redirect(url_for("main.users"))


@bp.route("/users/<int:user_id>/reset-2fa", methods=["POST"])
@admin_required
def users_reset_2fa(user_id: int) -> Any:
    db = get_db()
    row = _target_user(user_id)
    user_svc.set_totp_secret(get_settings(), row, None)
    audit(db, current_user.id, "user_2fa_reset", f"user:{row.id}")
    db.commit()
    who = "Your" if row.id == current_user.id else f"{row.email}'s"
    flash(f"{who} two-factor was reset. It will be set up again at the next sign-in.", "success")
    return redirect(url_for("main.users"))


@bp.route("/users/<int:user_id>/unlock", methods=["POST"])
@admin_required
def users_unlock(user_id: int) -> Any:
    db = get_db()
    row = _target_user(user_id)
    user_svc.unlock(row)
    audit(db, current_user.id, "user_unlocked", f"user:{row.id}")
    db.commit()
    flash(f"{row.email} unlocked.", "success")
    return redirect(url_for("main.users"))


@bp.route("/users/<int:user_id>/password", methods=["POST"])
@admin_required
def users_password(user_id: int) -> Any:
    db = get_db()
    row = _target_user(user_id)
    password = request.form.get("password", "")
    try:
        user_svc.check_password_policy(password)
    except user_svc.PasswordPolicyError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.users"))
    row.password_hash = user_svc.hash_password(password)
    user_svc.unlock(row)
    audit(db, current_user.id, "user_password_reset", f"user:{row.id}")
    db.commit()
    flash(f"Temporary password set for {row.email}.", "success")
    return redirect(url_for("main.users"))


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------
@bp.route("/audit")
@admin_required
def audit_log() -> Any:
    db = get_db()
    action = request.args.get("action", "").strip()[:64]
    user = request.args.get("user", "")
    target = request.args.get("target", "").strip()[:64]
    stmt = select(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if user.isdigit():
        stmt = stmt.where(AuditLog.user_id == int(user))
    if target:
        stmt = stmt.where(or_(AuditLog.target == target, AuditLog.target.startswith(target + ":", autoescape=True)))
    stmt = stmt.order_by(AuditLog.at.desc(), AuditLog.id.desc())
    page = q.paginate(db, stmt, q.parse_page(request.args.get("page")))
    actions = [a for (a,) in db.execute(select(AuditLog.action).distinct().order_by(AuditLog.action))]
    args = {k: v for k, v in {"action": action, "user": user, "target": target}.items() if v}
    return render_template(
        "audit.html", page=page, actions=actions, users=_user_names(db), f=args, filter_args=args,
        user_count=db.scalar(select(func.count()).select_from(DashboardUser)),
    )
