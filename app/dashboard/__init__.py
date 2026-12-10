"""Flask app factory for the admin dashboard (CLAUDE.md §12).

The dashboard only reads/writes the database. It never loads Whisper and never
calls RingCentral or Zoho.
"""

from __future__ import annotations

import ipaddress
import logging
from datetime import timedelta
from typing import Any

from flask import Flask, flash, g, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, logout_user
from flask_wtf.csrf import CSRFError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app import __version__, password_policy
from app.config import DASHBOARD, Settings, load_settings
from app.db import make_engine, make_sessionmaker
from app.dashboard.extensions import csrf, login_manager
from app.logging_setup import configure_logging
from app.timeutil import utcnow

log = logging.getLogger(__name__)

#: Endpoints that must not count as user activity for the idle timeout.
PASSIVE_ENDPOINTS = {"api.notifications_summary", "static"}


def get_settings() -> Settings:
    """Settings of the running app."""
    from flask import current_app

    return current_app.extensions["calltx_settings"]


def get_db() -> Session:
    """Request-scoped database session."""
    from flask import current_app

    if "db" not in g:
        g.db = current_app.extensions["calltx_sessionmaker"]()
    return g.db


def create_app(settings: Settings | None = None, *, engine: Engine | None = None) -> Flask:
    """Build the dashboard app. Loads settings from .env when none are given."""
    if settings is None:
        settings = load_settings(DASHBOARD)
        configure_logging(settings, "dashboard")
    settings.require(*DASHBOARD)

    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=settings.secret_key.reveal(),  # type: ignore[union-attr]
        SESSION_COOKIE_NAME="calltx_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # demo runs on http://localhost; everything else is HTTPS only
        SESSION_COOKIE_SECURE=not settings.is_demo,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        WTF_CSRF_TIME_LIMIT=None,  # token lives as long as the session
        WTF_CSRF_SSL_STRICT=not settings.is_demo,
        MAX_CONTENT_LENGTH=1024 * 1024,
        TEMPLATES_AUTO_RELOAD=settings.is_demo,
    )
    app.extensions["calltx_settings"] = settings
    app.extensions["calltx_sessionmaker"] = make_sessionmaker(engine or make_engine(settings))
    if not settings.is_demo:
        _refuse_demo_data(app)  # staging and production show real calls only

    csrf.init_app(app)
    login_manager.init_app(app)

    from app.dashboard import api, auth, filters, routes

    app.register_blueprint(auth.bp)
    app.register_blueprint(routes.bp)
    app.register_blueprint(api.bp)
    filters.register(app)

    _register_hooks(app, settings)
    _register_errors(app)
    return app


class DemoDataInProduction(RuntimeError):
    """The staging/production dashboard must never show seeded demo data."""


def _refuse_demo_data(app: Flask) -> None:
    from app.demo import has_demo_data

    settings = app.extensions["calltx_settings"]
    with app.extensions["calltx_sessionmaker"]() as session:
        try:
            demo = has_demo_data(session)
        except Exception:  # noqa: BLE001 — tables missing etc.: let the normal error pages report it
            return
    if demo:
        raise DemoDataInProduction(
            f"ENV={settings.env} but the database contains demo data. Run `scripts/seed_demo.py --clear` "
            "to remove it, or point DATABASE_URL at the real database."
        )


def _client_allowed(settings: Settings) -> bool:
    if not settings.dashboard_allowed_ips:
        return True
    try:
        addr = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    return any(addr in net for net in settings.dashboard_allowed_ips)


def _wants_json() -> bool:
    return request.path.startswith("/api/") or request.is_json


def _register_hooks(app: Flask, settings: Settings) -> None:
    @app.before_request
    def _ip_allowlist() -> Any:
        if not _client_allowed(settings):
            log.warning("Blocked request from address outside DASHBOARD_ALLOWED_IPS")
            return ("Forbidden", 403)
        return None

    @app.before_request
    def _idle_timeout() -> Any:
        if request.endpoint == "static" or not current_user.is_authenticated or settings.dev_auto_login:
            return None
        now = utcnow().timestamp()
        last = session.get("last_active")
        if last is None or now - float(last) > settings.session_idle_minutes * 60:
            logout_user()
            session.clear()
            if _wants_json():
                return jsonify(error="session_expired"), 401
            flash("You were signed out after a period of inactivity.", "info")
            return redirect(url_for("auth.login", next=request.full_path if request.method == "GET" else None))
        if request.endpoint not in PASSIVE_ENDPOINTS:
            session["last_active"] = now
        return None

    @app.before_request
    def _dev_auto_login() -> Any:
        """Local demo only (ENV=demo + DEV_AUTO_LOGIN=true): sign in as the first admin from localhost."""
        if not settings.dev_auto_login or request.endpoint == "static" or current_user.is_authenticated:
            return None
        try:
            if not ipaddress.ip_address(request.remote_addr or "").is_loopback:
                return None
        except ValueError:
            return None
        from sqlalchemy import select

        from app.audit import audit
        from app.dashboard.auth import start_session
        from app.db import DashboardUser

        db = get_db()
        row = db.scalar(
            select(DashboardUser)
            .where(DashboardUser.role == "admin", DashboardUser.active.is_(True))
            .order_by(DashboardUser.id)
            .limit(1)
        )
        if row is None:
            return None  # no admin yet → normal sign-in page
        start_session(row)
        audit(db, row.id, "dev_auto_login", f"user:{row.id}")
        db.commit()
        if request.endpoint in ("auth.login", "auth.logout"):
            return redirect(url_for("main.overview"))
        return None

    @app.after_request
    def _security_headers(response: Any) -> Any:
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'",
        )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if not settings.is_demo:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        if request.endpoint != "static":
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.teardown_appcontext
    def _close_db(exc: BaseException | None) -> None:
        db = g.pop("db", None)
        if db is not None:
            if exc is not None:
                db.rollback()
            db.close()

    @app.context_processor
    def _inject() -> dict[str, Any]:
        unread = 0
        if current_user.is_authenticated:
            from app.notifications import unread_count

            unread = unread_count(get_db())
        return {
            "settings": settings,
            "app_version": __version__,
            "unread_notifications": unread,
            "env_name": settings.env,
            "password_rule": password_policy.DESCRIPTION,
            "password_pattern": password_policy.HTML_PATTERN,
        }


def _register_errors(app: Flask) -> None:
    def _error(code: int, title: str, message: str) -> Any:
        if _wants_json():
            return jsonify(error=title.lower().replace(" ", "_")), code
        return render_template("error.html", code=code, title=title, message=message), code

    @app.errorhandler(CSRFError)
    def _csrf(_e: CSRFError) -> Any:
        return _error(400, "Form expired", "The form was out of date or missing its security token. Reload the page and try again.")

    @app.errorhandler(400)
    def _bad_request(_e: Exception) -> Any:
        return _error(400, "Bad request", "The request could not be understood.")

    @app.errorhandler(403)
    def _forbidden(e: Exception) -> Any:
        message = getattr(e, "description", None) or "You do not have permission to do that."
        if "permission" in str(message) and "server" in str(message):  # werkzeug default text
            message = "You do not have permission to do that."
        return _error(403, "Not allowed", message)

    @app.errorhandler(404)
    def _not_found(_e: Exception) -> Any:
        return _error(404, "Not found", "That page or record does not exist.")

    @app.errorhandler(405)
    def _method(_e: Exception) -> Any:
        return _error(405, "Not allowed", "That action is not available here.")

    @app.errorhandler(500)
    def _server_error(_e: Exception) -> Any:
        return _error(500, "Something went wrong", "The error has been logged.")
