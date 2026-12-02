"""Local file locations for recordings."""

from __future__ import annotations

import re
from pathlib import Path

from app.config import Settings
from app.db import Call

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def file_base(call: Call) -> str:
    """Safe file name stem for a call (its RingCentral call id)."""
    return _UNSAFE.sub("_", call.rc_call_id)[:120] or f"call-{call.id}"


def audio_path(settings: Settings, call: Call) -> Path | None:
    """The downloaded recording for ``call``, if present (any extension, never ``.part``)."""
    folder = settings.audio_dir
    if not folder.is_dir():
        return None
    base = file_base(call)
    for path in sorted(folder.glob(f"{base}.*")):
        if path.suffix != ".part" and path.stem == base and path.is_file():
            return path
    return None
