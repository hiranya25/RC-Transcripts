"""Load and validate settings from ``.env``.

This is the **only** module that reads environment variables (CLAUDE.md §5.1).
Everything else receives a :class:`Settings` object.

Settings are validated per *component*, so each process only needs the keys it
actually uses (e.g. the dashboard starts without any Zoho keys)::

    settings = load_settings(DASHBOARD)

Secret values are wrapped in :class:`Secret`, whose ``str()``/``repr()`` is
``***``, so an accidental log line or traceback never shows them. Call
``.reveal()`` only at the point where the raw value is handed to a library.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"

# ---------------------------------------------------------------------------
# Components and the keys each one requires
# ---------------------------------------------------------------------------
GENERAL = "general"
DATABASE = "database"
DASHBOARD_GROUP = "dashboard"
RINGCENTRAL = "ringcentral"
ZOHO = "zoho"
WHISPER = "whisper"
STORAGE = "storage"
BOOTSTRAP = "bootstrap"  # scripts/create_admin.py only

#: Component sets used by the different processes.
DASHBOARD = frozenset({GENERAL, DATABASE, DASHBOARD_GROUP, STORAGE})
SEED = frozenset({GENERAL, DATABASE, STORAGE})
CREATE_ADMIN = frozenset({GENERAL, DATABASE, BOOTSTRAP})
POLLER = frozenset({GENERAL, DATABASE, RINGCENTRAL, STORAGE})
#: The worker transcribes and syncs to Zoho; it never calls RingCentral (the poller downloads).
WORKER = frozenset({GENERAL, DATABASE, WHISPER, STORAGE, ZOHO})
CATCHUP = frozenset({GENERAL, DATABASE, RINGCENTRAL, STORAGE, ZOHO})
BACKFILL = frozenset({GENERAL, DATABASE, RINGCENTRAL, STORAGE})
ALL_COMPONENTS = frozenset(
    {GENERAL, DATABASE, DASHBOARD_GROUP, RINGCENTRAL, ZOHO, WHISPER, STORAGE, BOOTSTRAP}
)

#: Secret keys (no defaults, never printed) and the component that needs them.
SECRET_KEYS: dict[str, str] = {
    "SECRET_KEY": GENERAL,
    "TOKEN_ENCRYPTION_KEY": GENERAL,
    "DATABASE_URL": DATABASE,
    "RC_CLIENT_ID": RINGCENTRAL,
    "RC_CLIENT_SECRET": RINGCENTRAL,
    "RC_JWT": RINGCENTRAL,
    "ZOHO_CLIENT_ID": ZOHO,
    "ZOHO_CLIENT_SECRET": ZOHO,
    "ZOHO_REFRESH_TOKEN": ZOHO,
    "INITIAL_ADMIN_EMAIL": BOOTSTRAP,
    "INITIAL_ADMIN_PASSWORD": BOOTSTRAP,
}

#: Non-secret keys that are still required (no sensible default) per component.
REQUIRED_PLAIN_KEYS: dict[str, str] = {
    "ZOHO_DEFAULT_OWNER_EMAIL": ZOHO,
}

ENVIRONMENTS = ("production", "staging", "demo")
WHISPER_DEVICES = ("cpu", "cuda", "auto")
WHISPER_COMPUTE_TYPES = (
    "int8", "int8_float32", "int8_float16", "int8_bfloat16", "int16",
    "float16", "bfloat16", "float32", "default", "auto",
)
UNMATCHED_MODES = ("unlinked", "create_lead")
CALL_DURATION_FORMATS = ("mm:ss", "hh:mm")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


class ConfigError(Exception):
    """Raised when settings are missing or invalid. Messages name keys, never values."""


class Secret:
    """A secret value that never shows itself in str/repr/logs."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        """Return the raw value. Use only when passing it to a library."""
        return self._value

    def __str__(self) -> str:
        return "***"

    __repr__ = __str__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)

    def __bool__(self) -> bool:
        return bool(self._value)


@dataclass(frozen=True)
class Settings:
    """Validated application settings. Secrets are :class:`Secret` or ``None``."""

    components: frozenset[str]
    env: str
    timezone_display: str
    project_root: Path
    log_dir: Path

    secret_key: Secret | None = field(default=None, repr=False)
    token_encryption_key: Secret | None = field(default=None, repr=False)
    database_url: Secret | None = field(default=None, repr=False)

    rc_server_url: str = "https://platform.ringcentral.com"
    rc_client_id: Secret | None = field(default=None, repr=False)
    rc_client_secret: Secret | None = field(default=None, repr=False)
    rc_jwt: Secret | None = field(default=None, repr=False)
    rc_recording_retention_days: int = 90
    rc_poll_overlap_minutes: int = 30
    rc_min_call_seconds: int = 5

    zoho_accounts_url: str = "https://accounts.zoho.in"
    zoho_api_base: str = "https://www.zohoapis.in/crm/v7"
    zoho_client_id: Secret | None = field(default=None, repr=False)
    zoho_client_secret: Secret | None = field(default=None, repr=False)
    zoho_refresh_token: Secret | None = field(default=None, repr=False)
    zoho_rc_call_id_field: str = "RC_Call_ID"
    zoho_default_owner_email: str = ""
    zoho_unmatched_mode: str = "unlinked"
    zoho_description_max_chars: int = 2000
    zoho_crm_web_url: str = ""
    zoho_call_duration_format: str = "mm:ss"

    whisper_model: str = "large-v3"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    whisper_cpu_threads: int = 4
    whisper_language: str = ""
    whisper_translate_to_english: bool = False
    whisper_model_dir: Path = PROJECT_ROOT / "models"

    audio_dir: Path = PROJECT_ROOT / "storage" / "audio"
    transcript_dir: Path = PROJECT_ROOT / "storage" / "transcripts"
    transcript_local_retention_days: int = 30
    min_free_disk_gb: int = 10

    dashboard_show_transcripts: bool = False
    dashboard_allowed_ips: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    session_idle_minutes: int = 30
    dev_auto_login: bool = False
    initial_admin_email: Secret | None = field(default=None, repr=False)
    initial_admin_password: Secret | None = field(default=None, repr=False)

    # -- convenience -------------------------------------------------------
    @property
    def is_demo(self) -> bool:
        return self.env == "demo"

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_display)

    def require(self, *components: str) -> None:
        """Fail if this Settings object was not validated for ``components``."""
        missing = [c for c in components if c not in self.components]
        if missing:
            raise ConfigError(
                "Settings were not loaded for component(s): " + ", ".join(sorted(missing))
            )

    def secret_status(self) -> list[tuple[str, str, bool]]:
        """Return ``(key, component, configured)`` for every secret. Never values."""
        out = []
        for key, component in SECRET_KEYS.items():
            value = getattr(self, key.lower(), None)
            out.append((key, component, bool(value)))
        return out


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def _read_environment(env_file: Path | None) -> dict[str, str]:
    """Merge the .env file with the process environment (process env wins)."""
    from dotenv import dotenv_values  # local import keeps module import cheap

    values: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        values.update({k: v for k, v in dotenv_values(env_file).items() if v is not None})
    values.update(os.environ)
    return values


def env_file_path() -> Path:
    """Path of the .env file in use (``CALLTX_ENV_FILE`` overrides the default)."""
    override = os.environ.get("CALLTX_ENV_FILE", "").strip()
    return Path(override) if override else DEFAULT_ENV_FILE


def _is_placeholder(value: str) -> bool:
    return value.startswith("YOUR_") or "YOUR_DB_" in value


def _clean(raw: Mapping[str, str], key: str) -> str:
    value = (raw.get(key) or "").strip()
    return "" if _is_placeholder(value) else value


def load_settings(
    components: Iterable[str],
    *,
    environ: Mapping[str, str] | None = None,
    env_file: Path | None = None,
) -> Settings:
    """Load settings and validate the given components.

    Args:
        components: component names (use the sets such as :data:`DASHBOARD`).
        environ: explicit key/value mapping (used by tests). When given, neither
            the process environment nor any .env file is read.
        env_file: .env path; defaults to :func:`env_file_path`.

    Raises:
        ConfigError: naming every missing or invalid key (never a value).
    """
    comps = frozenset(components)
    unknown = comps - ALL_COMPONENTS
    if unknown:
        raise ConfigError("Unknown component(s): " + ", ".join(sorted(unknown)))
    raw = dict(environ) if environ is not None else _read_environment(env_file or env_file_path())

    errors: list[str] = []
    missing: list[str] = []

    def text(key: str, default: str = "") -> str:
        return _clean(raw, key) or default

    def integer(key: str, default: int, minimum: int = 0) -> int:
        value = text(key)
        if not value:
            return default
        try:
            number = int(value)
        except ValueError:
            errors.append(f"{key} must be a whole number")
            return default
        if number < minimum:
            errors.append(f"{key} must be at least {minimum}")
        return number

    def boolean(key: str, default: bool) -> bool:
        value = text(key).lower()
        if not value:
            return default
        if value in _TRUE:
            return True
        if value in _FALSE:
            return False
        errors.append(f"{key} must be true or false")
        return default

    def path(key: str, default: Path) -> Path:
        value = text(key)
        if not value:
            return default
        p = Path(value)
        return p if p.is_absolute() else PROJECT_ROOT / p

    def secret(key: str) -> Secret | None:
        value = _clean(raw, key)
        if not value:
            if SECRET_KEYS[key] in comps:
                missing.append(key)
            return None
        return Secret(value)

    env = text("ENV", "production").lower()
    if env not in ENVIRONMENTS:
        errors.append("ENV must be one of: " + ", ".join(ENVIRONMENTS))

    tz_name = text("TIMEZONE_DISPLAY", "Asia/Kolkata")
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        errors.append("TIMEZONE_DISPLAY is not a known time zone")

    secrets_ = {key.lower(): secret(key) for key in SECRET_KEYS}

    for key, component in REQUIRED_PLAIN_KEYS.items():
        if component in comps and not text(key):
            missing.append(key)

    # --- format checks on secrets (messages never include values) ---------
    if GENERAL in comps:
        sk = secrets_["secret_key"]
        if sk is not None and len(sk.reveal()) < 32:
            errors.append("SECRET_KEY must be at least 32 characters")
        tek = secrets_["token_encryption_key"]
        if tek is not None and not _valid_fernet_key(tek.reveal()):
            errors.append("TOKEN_ENCRYPTION_KEY is not a valid Fernet key")

    if DATABASE in comps and secrets_["database_url"] is not None:
        dialect = _db_dialect(secrets_["database_url"].reveal())
        if dialect is None:
            errors.append("DATABASE_URL is not a valid database URL")
        elif env != "demo" and dialect != "postgresql":
            errors.append("DATABASE_URL must be PostgreSQL unless ENV=demo")

    if BOOTSTRAP in comps:
        pw = secrets_["initial_admin_password"]
        if pw is not None:
            from app.password_policy import error_message

            message = error_message(pw.reveal(), subject="INITIAL_ADMIN_PASSWORD")
            if message:
                errors.append(message.rstrip("."))

    unmatched = text("ZOHO_UNMATCHED_MODE", "unlinked").lower()
    if unmatched not in UNMATCHED_MODES:
        errors.append("ZOHO_UNMATCHED_MODE must be one of: " + ", ".join(UNMATCHED_MODES))

    whisper_device = text("WHISPER_DEVICE", "cpu").lower()
    if whisper_device not in WHISPER_DEVICES:
        errors.append("WHISPER_DEVICE must be one of: " + ", ".join(WHISPER_DEVICES))
    whisper_compute_type = text("WHISPER_COMPUTE_TYPE", "int8").lower()
    if whisper_compute_type not in WHISPER_COMPUTE_TYPES:
        errors.append("WHISPER_COMPUTE_TYPE must be one of: " + ", ".join(WHISPER_COMPUTE_TYPES))

    dev_auto_login = boolean("DEV_AUTO_LOGIN", False)
    if dev_auto_login and env != "demo":
        errors.append("DEV_AUTO_LOGIN is only allowed when ENV=demo")

    duration_format = text("ZOHO_CALL_DURATION_FORMAT", "mm:ss").lower()
    if duration_format not in CALL_DURATION_FORMATS:
        errors.append("ZOHO_CALL_DURATION_FORMAT must be one of: " + ", ".join(CALL_DURATION_FORMATS))
    if ZOHO in comps:
        for key, prefixes in (("ZOHO_ACCOUNTS_URL", ("https://accounts.zoho.",)),
                              ("ZOHO_API_BASE", ("https://www.zohoapis.", "https://zohoapis."))):
            if not text(key, "https://accounts.zoho.in" if key == "ZOHO_ACCOUNTS_URL" else "https://www.zohoapis.in/crm/v7").startswith(prefixes):
                errors.append(f"{key} must be an https Zoho address ({prefixes[0]}…)")

    allowed_ips = []
    for item in [s.strip() for s in text("DASHBOARD_ALLOWED_IPS").split(",") if s.strip()]:
        try:
            allowed_ips.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            errors.append("DASHBOARD_ALLOWED_IPS contains an invalid IP or CIDR range")
            break

    settings = Settings(
        components=comps,
        env=env,
        timezone_display=tz_name,
        project_root=PROJECT_ROOT,
        log_dir=path("LOG_DIR", PROJECT_ROOT / "logs"),
        rc_server_url=text("RC_SERVER_URL", "https://platform.ringcentral.com").rstrip("/"),
        rc_recording_retention_days=integer("RC_RECORDING_RETENTION_DAYS", 90, 2),
        rc_poll_overlap_minutes=integer("RC_POLL_OVERLAP_MINUTES", 30),
        rc_min_call_seconds=integer("RC_MIN_CALL_SECONDS", 5),
        zoho_accounts_url=text("ZOHO_ACCOUNTS_URL", "https://accounts.zoho.in").rstrip("/"),
        zoho_api_base=text("ZOHO_API_BASE", "https://www.zohoapis.in/crm/v7").rstrip("/"),
        zoho_rc_call_id_field=text("ZOHO_RC_CALL_ID_FIELD", "RC_Call_ID"),
        zoho_default_owner_email=text("ZOHO_DEFAULT_OWNER_EMAIL"),
        zoho_unmatched_mode=unmatched,
        zoho_description_max_chars=integer("ZOHO_DESCRIPTION_MAX_CHARS", 2000, 100),
        zoho_crm_web_url=text("ZOHO_CRM_WEB_URL").rstrip("/"),
        zoho_call_duration_format=duration_format,
        whisper_model=text("WHISPER_MODEL", "large-v3"),
        whisper_device=whisper_device,
        whisper_compute_type=whisper_compute_type,
        whisper_cpu_threads=integer("WHISPER_CPU_THREADS", 4, 1),
        whisper_language=text("WHISPER_LANGUAGE"),
        whisper_translate_to_english=boolean("WHISPER_TRANSLATE_TO_ENGLISH", False),
        whisper_model_dir=path("WHISPER_MODEL_DIR", PROJECT_ROOT / "models"),
        audio_dir=path("AUDIO_DIR", PROJECT_ROOT / "storage" / "audio"),
        transcript_dir=path("TRANSCRIPT_DIR", PROJECT_ROOT / "storage" / "transcripts"),
        transcript_local_retention_days=integer("TRANSCRIPT_LOCAL_RETENTION_DAYS", 30, 1),
        min_free_disk_gb=integer("MIN_FREE_DISK_GB", 10),
        dashboard_show_transcripts=boolean("DASHBOARD_SHOW_TRANSCRIPTS", False),
        dashboard_allowed_ips=tuple(allowed_ips),
        session_idle_minutes=integer("SESSION_IDLE_MINUTES", 30, 1),
        dev_auto_login=dev_auto_login,
        **secrets_,
    )

    problems = []
    if missing:
        problems.append("missing required setting(s): " + ", ".join(sorted(set(missing))))
    problems.extend(errors)
    if problems:
        raise ConfigError("Invalid configuration — " + "; ".join(problems))
    return settings


def _valid_fernet_key(value: str) -> bool:
    from cryptography.fernet import Fernet

    try:
        Fernet(value.encode())
    except (ValueError, TypeError):
        return False
    return True


def _db_dialect(url: str) -> str | None:
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    try:
        return make_url(url).get_backend_name()
    except (ArgumentError, ValueError):
        return None
