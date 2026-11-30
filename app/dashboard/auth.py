"""Login, TOTP two-factor, logout and the user's own account page."""

from __future__ import annotations

import base64
import io
from functools import wraps
from typing import Any, Callable

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_login import UserMixin, current_user, login_required, login_user, logout_user

from app import users as user_svc
from app.audit import audit
from app.crypto import DecryptionError, decrypt, encrypt
from app.dashboard import get_db, get_settings
from app.dashboard.extensions import login_manager
from app.db import DashboardUser
from app.timeutil import utcnow

bp = Blueprint("auth", __name__)

PENDING_2FA_SECONDS = 300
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
        self.has_totp = row.has_totp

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
    """Allow only admins who signed in with two-factor."""

    @wraps(view)
    @login_required
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not current_user.is_admin:
            abort(403)
        if not session.get("mfa"):
            abort(403, description="Admin pages need two-factor sign-in. Sign out and sign in again.")
        return view(*args, **kwargs)

    return wrapper


def _safe_next(target: str | None) -> str:
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target.rstrip("?") or url_for("main.overview")
    return url_for("main.overview")


def _start_session(row: DashboardUser, *, mfa: bool) -> None:
    session.clear()
    login_user(CurrentUser(row))
    session.permanent = True
    session["mfa"] = mfa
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
    if row.is_admin or row.has_totp:
        session.clear()
        session["pending_2fa"] = {"uid": row.id, "at": now.timestamp(), "next": next_url}
        db.commit()  # persists a possible password re-hash
        return redirect(url_for("auth.login_2fa"))

    user_svc.register_success(row, now)
    audit(db, row.id, "login", f"user:{row.id}")
    db.commit()
    _start_session(row, mfa=False)
    return redirect(_safe_next(next_url))


def _pending_user() -> DashboardUser | None:
    pending = session.get("pending_2fa")
    if not pending:
        return None
    if utcnow().timestamp() - float(pending.get("at", 0)) > PENDING_2FA_SECONDS:
        session.pop("pending_2fa", None)
        session.pop("enroll_secret", None)
        return None
    row = get_db().get(DashboardUser, int(pending["uid"]))
    if row is None or not row.active:
        return None
    return row


def qr_data_uri(uri: str) -> str:
    """Render an otpauth:// URI as an SVG QR code data URI."""
    import qrcode
    import qrcode.image.svg

    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


@bp.route("/login/2fa", methods=["GET", "POST"])
def login_2fa() -> Any:
    settings = get_settings()
    row = _pending_user()
    if row is None:
        flash("Your sign-in expired. Please sign in again.", "info")
        return redirect(url_for("auth.login"))
    db = get_db()

    enrolling = not row.has_totp
    if enrolling:
        token = session.get("enroll_secret")
        secret = None
        if token:
            try:
                secret = decrypt(settings, token)
            except DecryptionError:
                secret = None
        if secret is None:
            secret = user_svc.new_totp_secret()
            session["enroll_secret"] = encrypt(settings, secret)
    else:
        try:
            secret = user_svc.get_totp_secret(settings, row)
        except DecryptionError:
            flash("Two-factor data could not be read. Ask another admin to reset your two-factor.", "error")
            return redirect(url_for("auth.login"))

    def _render(status: int = 200) -> Any:
        uri = user_svc.provisioning_uri(secret, row.email) if enrolling else None
        return (
            render_template(
                "login_2fa.html",
                enrolling=enrolling,
                qr=qr_data_uri(uri) if uri else None,
                secret=secret if enrolling else None,
                email=row.email,
            ),
            status,
        )

    if request.method == "GET":
        return _render()

    if user_svc.is_locked(row):
        session.clear()
        flash(LOGIN_FAILED_MESSAGE, "error")
        return redirect(url_for("auth.login"))

    if not user_svc.verify_totp_code(secret, request.form.get("code", "")):
        user_svc.register_failure(row)
        audit(db, row.id, "login_2fa_failed", f"user:{row.id}")
        db.commit()
        if user_svc.is_locked(row):
            session.clear()
            flash(LOGIN_FAILED_MESSAGE, "error")
            return redirect(url_for("auth.login"))
        flash("That code is not valid. Check the time on your phone and try again.", "error")
        return _render(401)

    if enrolling:
        user_svc.set_totp_secret(settings, row, secret)
        audit(db, row.id, "2fa_enrolled", f"user:{row.id}")
    next_url = (session.get("pending_2fa") or {}).get("next")
    user_svc.register_success(row)
    audit(db, row.id, "login", f"user:{row.id}", {"2fa": True})
    db.commit()
    _start_session(row, mfa=True)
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
# Own account: change password, optional 2FA for viewers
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


@bp.route("/account/2fa", methods=["GET", "POST"])
@login_required
def account_2fa() -> Any:
    settings = get_settings()
    db = get_db()
    row = db.get(DashboardUser, current_user.id)
    if row.has_totp:
        flash("Two-factor sign-in is already on.", "info")
        return redirect(url_for("auth.account"))
    token = session.get("enroll_secret")
    secret = None
    if token:
        try:
            secret = decrypt(settings, token)
        except DecryptionError:
            secret = None
    if secret is None:
        secret = user_svc.new_totp_secret()
        session["enroll_secret"] = encrypt(settings, secret)
    if request.method == "POST":
        if user_svc.verify_totp_code(secret, request.form.get("code", "")):
            user_svc.set_totp_secret(settings, row, secret)
            audit(db, row.id, "2fa_enrolled", f"user:{row.id}")
            db.commit()
            session.pop("enroll_secret", None)
            session["mfa"] = True
            flash("Two-factor sign-in is now on.", "success")
            return redirect(url_for("auth.account"))
        flash("That code is not valid. Try again.", "error")
    uri = user_svc.provisioning_uri(secret, row.email)
    return render_template("account_2fa.html", qr=qr_data_uri(uri), secret=secret)


@bp.route("/account/2fa/disable", methods=["POST"])
@login_required
def account_2fa_disable() -> Any:
    db = get_db()
    row = db.get(DashboardUser, current_user.id)
    if row.is_admin:
        flash("Two-factor sign-in is required for admins.", "error")
        return redirect(url_for("auth.account"))
    if not user_svc.verify_password(row, request.form.get("current_password", "")):
        flash("Your current password is not correct.", "error")
        return redirect(url_for("auth.account"))
    user_svc.set_totp_secret(get_settings(), row, None)
    audit(db, row.id, "2fa_disabled", f"user:{row.id}")
    db.commit()
    flash("Two-factor sign-in is now off.", "success")
    return redirect(url_for("auth.account"))
