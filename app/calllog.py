"""Turn RingCentral call-log records into ``calls`` rows (CLAUDE.md §8).

* Customer number: **Inbound** → ``from.phoneNumber``; **Outbound** → ``to.phoneNumber``.
* Agent: the extension on our side (inbound → ``to``, outbound → ``from``),
  falling back to the record's ``extension`` and then the legs. Name/email come
  from the cached ``rc_extensions`` table, else the party name.
* Internal call: both parties are our extensions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from app import phone
from app.timeutil import UTC


@dataclass(frozen=True)
class ExtensionInfo:
    name: str | None
    email: str | None


@dataclass
class ParsedCall:
    values: dict[str, Any]  # column values for a new ``calls`` row
    is_internal: bool
    has_recording: bool


def parse_time(value: str | None) -> datetime | None:
    """``2026-11-30T08:35:12.000Z`` → aware UTC datetime."""
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _party(record: Mapping[str, Any], side: str) -> dict[str, Any]:
    value = record.get(side)
    return value if isinstance(value, dict) else {}


def _is_our_party(party: Mapping[str, Any]) -> bool:
    return bool(party.get("extensionId") or party.get("extensionNumber"))


def _ext_id(party: Mapping[str, Any]) -> str | None:
    ext = party.get("extensionId")
    return str(ext) if ext else None


def is_internal(record: Mapping[str, Any]) -> bool:
    """Both parties are extensions of our account."""
    return _is_our_party(_party(record, "from")) and _is_our_party(_party(record, "to"))


def agent_extension_id(record: Mapping[str, Any]) -> str | None:
    """Extension id on our side of the call."""
    direction = record.get("direction")
    ours = _party(record, "to") if direction == "Inbound" else _party(record, "from")
    ext = _ext_id(ours)
    if ext:
        return ext
    top = record.get("extension")
    if isinstance(top, dict) and top.get("id"):
        return str(top["id"])
    legs = [leg for leg in record.get("legs") or [] if isinstance(leg, dict)]
    side = "to" if direction == "Inbound" else "from"
    for leg in legs:  # same side on the legs, in order (the answering/placing extension)
        ext = _ext_id(_party(leg, side))
        if ext:
            return ext
    for leg in legs:
        leg_ext = leg.get("extension")
        if isinstance(leg_ext, dict) and leg_ext.get("id"):
            return str(leg_ext["id"])
    return None


def parse_record(record: Mapping[str, Any], extensions: Mapping[str, ExtensionInfo] | None = None) -> ParsedCall:
    """Build the ``calls`` row for one call-log record."""
    extensions = extensions or {}
    direction = record.get("direction")
    frm, to = _party(record, "from"), _party(record, "to")
    internal = is_internal(record)
    if internal:
        customer = None
    elif direction == "Inbound":
        customer = phone.normalize(frm.get("phoneNumber"))
    else:
        customer = phone.normalize(to.get("phoneNumber"))

    agent_id = agent_extension_id(record)
    info = extensions.get(agent_id) if agent_id else None
    party_name = (to if direction == "Inbound" else frm).get("name")
    recording = record.get("recording") if isinstance(record.get("recording"), dict) else {}
    content_uri = recording.get("contentUri")
    try:
        duration = int(record.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0

    values = {
        "rc_call_id": str(record["id"]),
        "rc_session_id": str(record.get("sessionId") or record.get("telephonySessionId") or "") or None,
        "recording_id": str(recording["id"]) if recording.get("id") else None,
        "recording_content_uri": content_uri,
        "direction": direction,
        "from_number": frm.get("phoneNumber") or frm.get("extensionNumber"),
        "to_number": to.get("phoneNumber") or to.get("extensionNumber"),
        "customer_number": customer,
        "agent_extension_id": agent_id,
        "agent_name": (info.name if info else None) or party_name,
        "agent_email": info.email if info else None,
        "start_time": parse_time(record.get("startTime")),
        "duration_sec": duration,
        "status": "discovered",
        "raw_data": dict(record),
    }
    return ParsedCall(values=values, is_internal=internal, has_recording=bool(content_uri))
