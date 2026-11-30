"""Jinja filters: IST display, durations, masked numbers, status labels."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from flask import Flask

from app import phone
from app.timeutil import format_duration, format_local, humanize_ago

STATUS_LABELS = {
    "discovered": "Discovered",
    "selected": "Queued",
    "downloaded": "Downloaded",
    "transcribed": "Transcribed",
    "synced": "Synced to Zoho",
    "not_selected": "Not selected",
    "skipped": "Skipped",
    "failed": "Failed",
    "expired": "Expired",
}

STEP_LABELS = {
    "download": "download",
    "transcribe": "transcription",
    "zoho_sync": "Zoho sync",
    "attachment": "Zoho attachment",
    "cleanup": "cleanup",
}


def register(app: Flask) -> None:
    settings = app.extensions["calltx_settings"]
    tz = settings.tz

    @app.template_filter("local")
    def _local(value: datetime | None, fmt: str = "%d %b %Y, %H:%M") -> str:
        return format_local(value, tz, fmt)

    @app.template_filter("local_short")
    def _local_short(value: datetime | None) -> str:
        return format_local(value, tz, "%d %b, %H:%M")

    @app.template_filter("iso")
    def _iso(value: datetime | None) -> str:
        return value.isoformat() if value else ""

    @app.template_filter("ago")
    def _ago(value: datetime | None) -> str:
        return humanize_ago(value)

    @app.template_filter("duration")
    def _duration(value: Any) -> str:
        return format_duration(value)

    @app.template_filter("masked")
    def _masked(value: str | None) -> str:
        return phone.mask(value)

    @app.template_filter("phone_full")
    def _phone_full(value: str | None) -> str:
        return phone.format_display(value)

    @app.template_filter("status_label")
    def _status_label(value: str | None) -> str:
        return STATUS_LABELS.get(value or "", value or "—")

    @app.template_filter("step_label")
    def _step_label(value: str | None) -> str:
        return STEP_LABELS.get(value or "", value or "—")

    @app.template_filter("number")
    def _number(value: Any) -> str:
        if value is None:
            return "—"
        if isinstance(value, float):
            return f"{value:,.1f}"
        return f"{int(value):,}"

    app.jinja_env.globals["STATUS_LABELS"] = STATUS_LABELS
    app.jinja_env.globals["STEP_LABELS"] = STEP_LABELS
