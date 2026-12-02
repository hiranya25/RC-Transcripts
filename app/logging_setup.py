"""Logging: one file per process name in LOG_DIR, with secrets and phone numbers redacted.

On the server (Linux) files are opened with ``WatchedFileHandler`` and rotated
daily, 30 days kept, by ``logrotate`` (``deploy/calltx.logrotate``). That is safe
when several processes (e.g. Passenger dashboard workers) write the same file.
On Windows (local demo) Python rotates the file itself at midnight.

Redaction happens in the formatter, so it also covers exception tracebacks.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from logging.handlers import TimedRotatingFileHandler, WatchedFileHandler

from app.config import Settings
from app.phone import mask_in_text

_TOKEN_PATTERNS = [
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)((?:access|refresh)_token[\"'=: ]+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"),  # JWT
    re.compile(r"\b1000\.[0-9a-f]{16,}\.[0-9a-f]{16,}\b"),  # Zoho token format
    re.compile(r"(?i)(postgres(?:ql)?(?:\+\w+)?://[^:/\s]+:)[^@\s]+@"),  # DB password in URL
]


class RedactingFormatter(logging.Formatter):
    """Formatter that removes known secret values, token-like strings and phone numbers."""

    def __init__(self, fmt: str, secrets: list[str] | None = None) -> None:
        super().__init__(fmt)
        # longest first so a secret that contains another is fully removed
        self._secrets = sorted({s for s in (secrets or []) if len(s) >= 6}, key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        return self.redact(super().format(record))

    def redact(self, text: str) -> str:
        for value in self._secrets:
            text = text.replace(value, "***")
        for pattern in _TOKEN_PATTERNS:
            if pattern.groups:
                text = pattern.sub(lambda m: m.group(1) + "***" + ("@" if m.group(0).endswith("@") else ""), text)
            else:
                text = pattern.sub("***", text)
        return mask_in_text(text)


def _secret_values(settings: Settings) -> list[str]:
    values = []
    for key, _component, configured in settings.secret_status():
        if configured:
            values.append(getattr(settings, key.lower()).reveal())
    return values


def file_handler(path: "os.PathLike[str]") -> logging.Handler:
    """Log file handler: logrotate-friendly on Linux, self-rotating elsewhere."""
    if os.name == "posix":
        return WatchedFileHandler(path, encoding="utf-8", delay=True)
    return TimedRotatingFileHandler(path, when="midnight", backupCount=30, utc=True, encoding="utf-8", delay=True)


def configure_logging(settings: Settings, name: str, level: int = logging.INFO) -> logging.Logger:
    """Configure the root logger for process ``name`` (writes ``<LOG_DIR>/<name>.log``)."""
    formatter = RedactingFormatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s", secrets=_secret_values(settings)
    )
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        if getattr(handler, "_calltx", False):
            root.removeHandler(handler)
            handler.close()

    handlers: list[logging.Handler] = []
    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(file_handler(settings.log_dir / f"{name}.log"))
    except OSError:
        pass  # fall back to stderr only; the stderr handler below still works
    handlers.append(logging.StreamHandler(sys.stderr))
    for handler in handlers:
        handler.setFormatter(formatter)
        handler._calltx = True  # type: ignore[attr-defined]
        root.addHandler(handler)

    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    return logging.getLogger(name)
