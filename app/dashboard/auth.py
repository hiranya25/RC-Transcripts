"""Login (email + password), logout and the user's own account page.

Users are created by an admin on the Users page; they sign in with that email
and password. Protection: Argon2 hashes, the password rule in app/password_policy.py, a 15-minute
lockout after 5 failed attempts, idle timeout, CSRF, HTTPS-only cookies and the
optional IP allowlist (DASHBOARD_ALLOWED_IPS). There is no second factor.
"""

from __future__ import annotations

from functools import wraps
from typing import Any, Callable

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_login import UserMixin, current_user, login_required, login_user, logout_user

from app import users as user_svc
from app.audit import audit
from app.dashboard import get_db
from app.dashboard.extensions import login_manager
from app.db import DashboardUser
from app.timeutil import utcnow

bp = Blueprint("auth", __name__)

LOGIN_FAILED_MESSAGE = (
    "Sign-in failed. Check your email and password. "
    "After 5 failed attempts the account is locked for 15 minutes."
)


class CurrentUser(UserMixin):
    """Lightweight user object kept by Flask-Login (no ORM instance across requests)."""

    def __init__(self, row: DashboardUser) -> None:
        self.id = row.id
        self.email = row.email
        self.role = row.role

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@login_manager.user_loader
def _load_user(user_id: str) -> CurrentUser | None:
    if not user_id.isdigit():
        return None
    row = get_db().get(DashboardUser, int(user_id))
    if row is None or not row.active:
        return None
    return CurrentUser(row)


@login_manager.unauthorized_handler
def _unauthorized() -> Any:
    from flask import jsonify

    if request.path.startswith("/api/"):
        return jsonify(error="not_authenticated"), 401
    flash("Please sign in to continue.", "info")
    return redirect(url_for("auth.login", next=request.full_path if request.method == "GET" else None))


def admin_required(view: Callable[..., Any]) -> Callable[..., Any]:
    """Allow only signed-in admins (role checked on every request)."""

    @wraps(view)
    @login_required
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)

    return wrapper


def _safe_next(target: str | None) -> str:
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target.rstrip("?") or url_for("main.overview")
    return url_for("main.overview")


def start_session(row: DashboardUser) -> None:
    """Begin a fresh session for ``row`` (old session data is dropped: no fixation)."""
    session.clear()
    login_user(CurrentUser(row))
    session.permanent = True
    session["last_active"] = utcnow().timestamp()


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
@bp.route("/login", methods=["GET", "POST"])
def login() -> Any:
    if current_user.is_authenticated:
        return redirect(url_for("main.overview"))
    next_url = request.values.get("next")
    if request.method == "GET":
        return render_template("login.html", next_url=next_url)

    db = get_db()
    email = user_svc.normalize_email(request.form.get("email", ""))
    password = request.form.get("password", "")
    row = user_svc.get_by_email(db, email)
    now = utcnow()

    if row is not None and (not row.active or user_svc.is_locked(row, now)):
        user_svc.verify_password(None, password)  # same work as a normal attempt
        audit(db, row.id, "login_blocked", f"user:{row.id}", {"reason": "locked" if row.active else "inactive"})
        db.commit()
        flash(LOGIN_FAILED_MESSAGE, "error")
        return render_template("login.html", next_url=next_url, email=email), 401

    if not user_svc.verify_password(row, password):
        if row is not None:
            user_svc.register_failure(row, now)
            audit(db, row.id, "login_failed", f"user:{row.id}")
            db.commit()
        flash(LOGIN_FAILED_MESSAGE, "error")
        return render_template("login.html", next_url=next_url, email=email), 401

    assert row is not None
    user_svc.register_success(row, now)
    audit(db, row.id, "login", f"user:{row.id}")
    db.commit()
    start_session(row)
    return redirect(_safe_next(next_url))


@bp.route("/logout", methods=["GET", "POST"])
def logout() -> Any:
    if current_user.is_authenticated:
        db = get_db()
        audit(db, current_user.id, "logout", f"user:{current_user.id}")
        db.commit()
    logout_user()
    session.clear()
    flash("You have been signed out.", "info")
    return redirect(url_for("auth.login"))


# ---------------------------------------------------------------------------
# Own account: change password
# ---------------------------------------------------------------------------
@bp.route("/account")
@login_required
def account() -> Any:
    row = get_db().get(DashboardUser, current_user.id)
    return render_template("account.html", row=row)


@bp.route("/account/password", methods=["POST"])
@login_required
def account_password() -> Any:
    db = get_db()
    row = db.get(DashboardUser, current_user.id)
    if not user_svc.verify_password(row, request.form.get("current_password", "")):
        flash("Your current password is not correct.", "error")
        return redirect(url_for("auth.account"))
    new = request.form.get("new_password", "")
    if new != request.form.get("confirm_password", ""):
        flash("The new passwords do not match.", "error")
        return redirect(url_for("auth.account"))
    try:
        user_svc.check_password_policy(new)
    except user_svc.PasswordPolicyError as exc:
        flash(str(exc), "error")
        return redirect(url_for("auth.account"))
    row.password_hash = user_svc.hash_password(new)
    audit(db, row.id, "password_changed", f"user:{row.id}")
    db.commit()
    flash("Password changed.", "success")
    return redirect(url_for("auth.account"))
