"""Create the Zoho CRM Call record for a transcribed call (CLAUDE.md §7.6) and clean up (§7.7).

Order of work, each step safe to repeat:
 1. duplicate check — ``zoho_call_id`` already set, or a Zoho Call whose
    ZOHO_RC_CALL_ID_FIELD equals the RingCentral id (COQL: no search-index delay);
 2. find the customer: Contacts, then Leads, by phone (compare last 10 digits of
    the phone fields; several matches → most recently modified);
 3. owner: agent email → Zoho user, else ZOHO_DEFAULT_OWNER_EMAIL;
 4. create the Call (id saved immediately), 5. attach transcript (+ translation);
 6. unmatched: ``unlinked`` → no link, ``create_lead`` → new Lead, then link;
 7. → ``synced``; the audio file is deleted (cleanup step).
If the Call exists but an attachment failed, only the attachment is retried.

Writes to Zoho happen **only when ENV=production**. With ENV=staging (or demo)
everything is read from Zoho as normal but nothing is written — the payload that
would be sent is logged (transcript text and numbers redacted).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import notifications, phone, retry
from app.calls import record_event
from app.config import Settings
from app.db import Call, CallEvent, ZohoUser
from app.http import AuthError, RateLimited
from app.storage import audio_path
from app.timeutil import utcnow
from app.zoho_client import ZohoClient, ZohoRecordError

log = logging.getLogger(__name__)

ATTACHED_MARK = "Transcript attached in Zoho"
USERS_MAX_AGE = timedelta(hours=24)
AUTH_PAUSE = timedelta(minutes=15)
PHONE_FIELD_HINTS = ("phone", "mobile")
TRUNCATION_NOTE = "\n… full transcript attached"


@dataclass
class CustomerMatch:
    module: str  # Contacts | Leads
    record_id: str
    name: str | None = None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def format_call_duration(seconds: int | None, fmt: str) -> str:
    """Zoho Call_Duration: ``mm:ss`` (default) or ``hh:mm``. Never zero (Zoho rejects zero)."""
    total = max(1, int(seconds or 0))
    if fmt == "hh:mm":
        minutes = max(1, (total + 59) // 60)
        return f"{minutes // 60:02d}:{minutes % 60:02d}"
    return f"{total // 60:02d}:{total % 60:02d}"


def _phone_values(record: dict[str, Any]) -> list[str]:
    return [str(v) for k, v in record.items() if v and isinstance(v, (str, int))
            and any(h in k.lower() for h in PHONE_FIELD_HINTS)]


def _modified(record: dict[str, Any]) -> str:
    return str(record.get("Modified_Time") or "")


def find_customer(zoho: ZohoClient, number: str | None) -> CustomerMatch | None:
    """Contacts first, then Leads; compare by the last 10 digits; newest modified wins."""
    if not number:
        return None
    key = phone.match_key(number)
    if len(key) < 7:
        return None
    for module in ("Contacts", "Leads"):
        matches: dict[str, dict[str, Any]] = {}
        for query in dict.fromkeys([number, key]):  # E.164 first, then the bare 10 digits
            for rec in zoho.search_by_phone(module, query):
                if any(phone.match_key(v) == key for v in _phone_values(rec)):
                    matches[str(rec.get("id"))] = rec
            if matches:
                break
        if matches:
            best = max(matches.values(), key=_modified)
            return CustomerMatch(module, str(best["id"]), best.get("Full_Name") or best.get("Last_Name"))
    return None


def sync_zoho_users(session: Session, zoho: ZohoClient, now: datetime | None = None) -> int:
    """Refresh the ``zoho_users`` cache (users missing from Zoho are marked inactive)."""
    now = now or utcnow()
    seen: set[str] = set()
    for user in zoho.list_users():
        uid = str(user.get("id") or "")
        if not uid:
            continue
        seen.add(uid)
        row = session.get(ZohoUser, uid) or ZohoUser(zoho_user_id=uid)
        row.email = (user.get("email") or "").strip().lower() or None
        row.name = user.get("full_name")
        row.active = str(user.get("status") or "active").lower() == "active"
        row.synced_at = now
        session.add(row)
    if seen:
        for row in session.scalars(select(ZohoUser).where(ZohoUser.zoho_user_id.not_in(seen))):
            row.active = False
            row.synced_at = now
    return len(seen)


def ensure_zoho_users(session: Session, zoho: ZohoClient, now: datetime) -> None:
    last = session.scalar(select(func.max(ZohoUser.synced_at)))
    if last is None or now - last > USERS_MAX_AGE:
        sync_zoho_users(session, zoho, now)
        session.commit()


def owner_id(session: Session, settings: Settings, agent_email: str | None) -> str | None:
    """Zoho user id for the agent, else for ZOHO_DEFAULT_OWNER_EMAIL, else None (token owner)."""
    for email in (agent_email, settings.zoho_default_owner_email):
        if not email:
            continue
        row = session.scalar(select(ZohoUser).where(func.lower(ZohoUser.email) == email.strip().lower(),
                                                    ZohoUser.active.is_(True)))
        if row is not None:
            return row.zoho_user_id
    return None


def _transcript_text(call: Call) -> str:
    if call.transcript_path and Path(call.transcript_path).is_file():
        return Path(call.transcript_path).read_text(encoding="utf-8", errors="replace")
    return ""


def description(call: Call, limit: int) -> str:
    """First ``limit`` characters of the transcript + "… full transcript attached"."""
    text = _transcript_text(call).strip()
    room = max(0, limit - len(TRUNCATION_NOTE))
    return (text[:room].rstrip() + TRUNCATION_NOTE) if text else "Transcript attached."


def build_call_payload(session: Session, settings: Settings, call: Call, match: CustomerMatch | None) -> dict[str, Any]:
    """The Zoho Calls record (field names per the Zoho CRM v7 docs)."""
    direction = call.direction if call.direction in ("Inbound", "Outbound") else "Inbound"
    subject = f"{direction} call – {phone.mask(call.customer_number)}"
    if match is None:
        subject = "[Unmatched] " + subject
    record: dict[str, Any] = {
        "Subject": subject[:255],
        "Call_Type": direction,
        "Call_Start_Time": (call.start_time or utcnow()).astimezone(settings.tz).isoformat(timespec="seconds"),
        "Call_Duration": format_call_duration(call.duration_sec, settings.zoho_call_duration_format),
        "Description": description(call, settings.zoho_description_max_chars),
        settings.zoho_rc_call_id_field: call.rc_call_id,
    }
    if direction == "Outbound":
        record["Outbound_Call_Status"] = "Completed"
    owner = owner_id(session, settings, call.agent_email)
    if owner:
        record["Owner"] = {"id": owner}
    if match is not None and match.module == "Contacts":
        record["Who_Id"] = {"id": match.record_id}
    elif match is not None and match.module == "Leads":
        record["What_Id"] = {"id": match.record_id}
        record["$se_module"] = "Leads"
    return record


def redacted_payload(record: dict[str, Any]) -> str:
    """Payload for staging logs: no transcript text, no full numbers."""
    shown = dict(record)
    if "Description" in shown:
        shown["Description"] = f"<{len(record['Description'])} characters of transcript>"
    return json.dumps(shown, ensure_ascii=False)


def _attachments_done(session: Session, call: Call) -> bool:
    return session.scalar(
        select(func.count()).select_from(CallEvent).where(CallEvent.call_id == call.id, CallEvent.step == "attachment",
                                                          CallEvent.message == ATTACHED_MARK)
    ) > 0


def _files_to_attach(call: Call) -> list[Path]:
    files = [Path(p) for p in (call.transcript_path, call.translation_path) if p]
    return [f for f in files if f.is_file()]


# ---------------------------------------------------------------------------
# the step
# ---------------------------------------------------------------------------
def cleanup_call(session: Session, settings: Settings, call: Call, now: datetime) -> str:
    """Delete the audio file of a synced call (§7.7)."""
    path = audio_path(settings, call)
    try:
        if path is not None:
            path.unlink()
    except OSError as exc:
        retry.record_failure(session, call, "cleanup", exc, now)
        return "failed"
    if call.status == "failed" and call.failed_step == "cleanup":
        retry.record_success(session, call, "synced", "cleanup", "Audio file deleted", now)
    return "synced"


def sync_call(session: Session, settings: Settings, zoho: ZohoClient, call: Call, *,
              now: Callable[[], datetime] = utcnow) -> str:
    """Run the Zoho step (resuming where it stopped). Returns an outcome keyword; commits as it goes."""
    staging = settings.env != "production"  # staging / demo: read-only, log the payloads
    try:
        ensure_zoho_users(session, zoho, now())
        if not call.zoho_call_id:
            existing = zoho.find_call_by_rc_id(call.rc_call_id)
            if existing:
                call.zoho_call_id = existing
                record_event(session, call, from_status=call.status, to_status=call.status, step="zoho_sync",
                             message="Zoho Call already exists for this RingCentral call; not creating another", at=now())
                return _finish(session, settings, call, now, "Found existing Zoho Call")

            match = find_customer(zoho, call.customer_number)
            if match is None and call.zoho_parent_id and call.zoho_module == "Leads":
                match = CustomerMatch("Leads", call.zoho_parent_id)  # lead we created on an earlier attempt
            if match is None and settings.zoho_unmatched_mode == "create_lead" and call.customer_number:
                lead = {"Last_Name": "Unknown caller", "Phone": call.customer_number, "Lead_Source": "Phone call"}
                if staging:
                    log.info("STAGING: would create Zoho Lead for call %s: %s", call.id,
                             json.dumps({**lead, "Phone": phone.mask(call.customer_number)}))
                else:
                    lead_id = zoho.create_record("Leads", lead)
                    call.zoho_module, call.zoho_parent_id = "Leads", lead_id
                    session.commit()  # never create the same lead twice
                    match = CustomerMatch("Leads", lead_id, "Unknown caller")

            payload = build_call_payload(session, settings, call, match)
            call.zoho_module = match.module if match else "Unmatched"
            call.zoho_parent_id = match.record_id if match else None
            if staging:
                log.info("STAGING: would create Zoho Call for call %s: %s", call.id, redacted_payload(payload))
                for f in _files_to_attach(call):
                    log.info("STAGING: would attach %s (%d bytes) to it", f.name, f.stat().st_size)
                record_event(session, call, from_status=call.status, to_status=call.status, step="zoho_sync",
                             message="STAGING: Zoho write skipped — payload written to the worker log", at=now())
                return _finish(session, settings, call, now, "STAGING: not sent to Zoho")
            call.zoho_call_id = zoho.create_record("Calls", payload)
            record_event(session, call, from_status=call.status, to_status=call.status, step="zoho_sync",
                         message=f"Zoho Call created ({call.zoho_module})", at=now())
            session.commit()  # the id is safe before attaching — a crash can never duplicate the Call

        if not staging and not _attachments_done(session, call):
            try:
                for f in _files_to_attach(call):
                    zoho.upload_attachment("Calls", call.zoho_call_id, f)
            except (AuthError, RateLimited):
                raise
            except Exception as exc:  # noqa: BLE001 — retry only the attachment next time
                retry.record_failure(session, call, "attachment", exc, now())
                session.commit()
                return "failed"
            record_event(session, call, from_status=call.status, to_status=call.status, step="attachment",
                         message=ATTACHED_MARK, at=now())
        return _finish(session, settings, call, now, "Synced to Zoho")
    except RateLimited as exc:
        session.rollback()
        retry.defer(session, call, now() + timedelta(seconds=max(exc.retry_after, 1)),
                    f"Zoho API limit; waiting {exc.retry_after:.0f} s", step="zoho_sync", now=now())
        session.commit()
        return "deferred"
    except AuthError as exc:
        session.rollback()
        notifications.notify(session, "error", "auth_failed", "auth_failed:zoho",
                             f"{retry.short_error(exc)}. Check ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET / "
                             "ZOHO_REFRESH_TOKEN in .env and the app's scopes.", now=now())
        retry.defer(session, call, now() + AUTH_PAUSE, "Zoho sign-in failed; trying again in 15 minutes",
                    step="zoho_sync", now=now())
        session.commit()
        return "auth_failed"
    except ZohoRecordError as exc:
        session.rollback()
        dup_id = exc.details.get("id") or (exc.details.get("duplicate_record") or {}).get("id")
        if exc.code == "DUPLICATE_DATA" and dup_id and not call.zoho_call_id:
            call.zoho_call_id = str(dup_id)  # Zoho says the Call already exists (unique RC id field)
            session.commit()
            return sync_call(session, settings, zoho, call, now=now)
        retry.record_failure(session, call, "zoho_sync", exc, now())
        session.commit()
        return "failed"
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        retry.record_failure(session, call, "zoho_sync", exc, now())
        session.commit()
        return "failed"


def _finish(session: Session, settings: Settings, call: Call, now: Callable[[], datetime], message: str) -> str:
    retry.record_success(session, call, "synced", "zoho_sync", message, now())
    notifications.resolve(session, "auth_failed:zoho", now=now())
    outcome = cleanup_call(session, settings, call, now())
    session.commit()
    log.info("Call %s synced to Zoho (%s)%s", call.id, call.zoho_module or "Unmatched",
             " — audio kept, cleanup will retry" if outcome == "failed" else "")
    return "synced" if outcome != "failed" else "cleanup_failed"
