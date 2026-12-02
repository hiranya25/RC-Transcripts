"""Realistic **fake** demo data for the dashboard (Phase 1).

All names, numbers and ids are invented. Phone numbers follow the pattern
``+91 90000 0XXXX``. Only allowed when ``ENV`` is ``demo`` or ``staging``.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.calls import record_event
from app.config import Settings
from app.db import (
    AuditLog,
    Call,
    CallEvent,
    Checkpoint,
    DashboardUser,
    HealthSnapshot,
    Notification,
    OAuthToken,
    RcExtension,
    Run,
    SelectionRule,
    ZohoUser,
)
from app.phone import mask
from app.selection import first_matching_rule
from app.timeutil import UTC, format_duration, format_local, utcnow

DEMO_PREFIX = "demo-"
COMPANY_NUMBER = "+918000000100"  # fake main line

EXTENSIONS = [
    # (name, extension number, status)
    ("Front Desk", "100", "Enabled"),
    ("Aarav Mehta", "101", "Enabled"),
    ("Priya Nair", "102", "Enabled"),
    ("Rohan Gupta", "103", "Enabled"),
    ("Sneha Iyer", "104", "Enabled"),
    ("Vikram Singh", "105", "Enabled"),
    ("Ananya Rao", "106", "Enabled"),
    ("Kabir Das", "107", "Enabled"),
    ("Meera Joshi", "108", "Disabled"),
]

PHRASES_HI = [
    "Namaste, main {agent} bol rahi hoon, aapka order ke baare mein call kiya tha.",
    "Haan ji, consignment kal tak dispatch ho jayega.",
    "Aap invoice number bata dijiye, main check kar leti hoon.",
    "Payment ka status abhi pending dikha raha hai.",
    "Theek hai, main aapko WhatsApp par details bhej deti hoon.",
    "Rate thoda kam ho sakta hai agar quantity zyada ho.",
    "Kal subah das baje tak confirm kar dijiye.",
    "Dhanyavaad, aapka din shubh ho.",
]
PHRASES_EN = [
    "Hello, this is {agent} calling about your recent enquiry.",
    "Could you share the purchase order number, please?",
    "The samples were shipped yesterday by courier.",
    "I'll send the updated quotation by this evening.",
    "We can offer a better rate for orders above fifty pieces.",
    "Please confirm the delivery address once more.",
    "Sure, I'll check with accounts and call you back.",
    "Thank you for your time, have a good day.",
]

FAILURES = [
    # (failed_step, unused, last_error) — attempt counts follow from the call's age
    ("download", 1, "HTTP 503 from RingCentral media server"),
    ("download", 2, "Read timeout after 300 s while downloading recording"),
    ("download", 5, "HTTP 500 from RingCentral media server"),
    ("download", 7, "Connection reset by peer"),
    ("transcribe", 1, "Audio could not be decoded (ffmpeg exit code 1)"),
    ("transcribe", 3, "Worker stopped during transcription (lease expired)"),
    ("transcribe", 4, "MemoryError while loading Whisper model"),
    ("zoho_sync", 1, "Zoho API HTTP 500 INTERNAL_ERROR"),
    ("zoho_sync", 2, "Zoho API INVALID_DATA: Owner"),
    ("zoho_sync", 3, "Zoho API HTTP 502 Bad Gateway"),
    ("zoho_sync", 6, "Zoho API INVALID_DATA: Call_Start_Time"),
    ("attachment", 2, "Attachment upload failed: HTTP 500"),
    ("attachment", 3, "Attachment upload failed: read timeout"),
    ("cleanup", 1, "Permission denied deleting audio file"),
]

#: Retry schedule from CLAUDE.md §9 (minutes after the failure).
RETRY_MINUTES = {1: 5, 2: 15, 3: 60, 4: 180}


class DemoNotAllowed(Exception):
    """Raised when seeding is attempted outside ENV=demo/staging."""


def has_demo_data(session: Session) -> bool:
    """True if the database contains seeded demo calls (pipeline jobs refuse to run then)."""
    return session.scalar(select(Call.id).where(Call.rc_call_id.startswith(DEMO_PREFIX)).limit(1)) is not None


@dataclass
class SeedResult:
    calls: int
    statuses: dict[str, int]
    rules: int
    notifications: int
    runs: int
    extensions: int
    transcripts_written: int


def _retry_wait(attempt: int) -> timedelta:
    return timedelta(minutes=RETRY_MINUTES.get(attempt, 360))


def reset(session: Session, settings: Settings) -> None:
    """Delete demo/pipeline data (dashboard users are kept)."""
    for model in (CallEvent, Notification, AuditLog, Call, SelectionRule, Run, Checkpoint, OAuthToken,
                  RcExtension, ZohoUser, HealthSnapshot):
        session.execute(delete(model))
    session.flush()
    folder = settings.transcript_dir
    if folder.is_dir():
        for path in folder.glob(f"{DEMO_PREFIX}*.txt"):
            path.unlink(missing_ok=True)


def seed(
    session: Session,
    settings: Settings,
    *,
    n_calls: int = 300,
    rng_seed: int = 42,
    now: datetime | None = None,
    write_transcripts: bool = True,
) -> SeedResult:
    """Fill the database with fake demo data. Caller commits."""
    if settings.env not in ("demo", "staging"):
        raise DemoNotAllowed("Demo data can only be seeded when ENV=demo or ENV=staging.")
    rng = random.Random(rng_seed)
    now = (now or utcnow()).replace(microsecond=0)
    tz = settings.tz
    admin = session.scalar(
        select(DashboardUser).where(DashboardUser.role == "admin").order_by(DashboardUser.id).limit(1)
    )
    admin_id = admin.id if admin else None

    # --- extensions & Zoho users ----------------------------------------------
    exts: list[RcExtension] = []
    for i, (name, number, status) in enumerate(EXTENSIONS):
        email = None if name == "Front Desk" else f"{name.lower().replace(' ', '.')}@example.com"
        exts.append(RcExtension(
            extension_id=str(62_000_000 + i * 1_017), name=name, email=email or "frontdesk@example.com",
            extension_number=number, status=status, synced_at=now - timedelta(hours=7),
        ))
    session.add_all(exts)
    for i, ext in enumerate(exts[1:7]):
        session.add(ZohoUser(zoho_user_id=str(5_725_767_000_000_100_000 + i), email=ext.email, name=ext.name,
                             active=True, synced_at=now - timedelta(hours=7)))
    by_name = {e.name: e for e in exts}

    # --- rules ----------------------------------------------------------------
    rule_specs = [
        ("agent", by_name["Priya Nair"].extension_id, "Priya Nair", "both", True, 40),
        ("agent", by_name["Vikram Singh"].extension_id, "Vikram Singh — inbound sales", "inbound", True, 38),
        ("number", "+919000001234", "Key account — Sharma Traders (demo)", "both", True, 35),
        ("agent", by_name["Meera Joshi"].extension_id, "Meera Joshi", "both", True, 60),
        ("number", "+919000005678", "Old distributor (demo)", "outbound", False, 50),
        ("agent", by_name["Kabir Das"].extension_id, "Kabir Das — follow-ups", "outbound", True, 20),
    ]
    rules: list[SelectionRule] = []
    for rtype, value, label, direction, active, age_days in rule_specs:
        rule = SelectionRule(type=rtype, value=value, label=label, direction=direction, active=active,
                             created_by=admin_id, created_at=now - timedelta(days=age_days))
        session.add(rule)
        rules.append(rule)
    session.flush()
    for rule in rules:
        session.add(AuditLog(user_id=admin_id, action="rule_created", target=f"rule:{rule.id}",
                             details={"type": rule.type, "direction": rule.direction}, at=rule.created_at))

    # --- calls -----------------------------------------------------------------
    customers = [f"+91900000{n:04d}" for n in rng.sample(range(1000, 9999), 70)]
    customers[:2] = ["+919000001234", "+919000005678"]
    agent_pool = [e for e in exts if e.name not in ("Meera Joshi",)]
    times = _call_times(rng, now, tz, n_calls)
    calls: list[Call] = []
    internal: set[str] = set()
    for idx, start in enumerate(times):
        call, is_internal = _make_call(rng, idx, start, customers, agent_pool, now)
        calls.append(call)
        if is_internal:
            internal.add(call.rc_call_id)
    session.add_all(calls)
    session.flush()

    active_rules = [r for r in rules if r.active]
    failures = list(FAILURES)
    rng.shuffle(failures)
    manual_budget = 9
    expired_budget = 3
    stats: dict[str, int] = {}
    transcripts = 0

    for call in sorted(calls, key=lambda c: c.start_time):
        end = call.start_time + timedelta(seconds=call.duration_sec or 0)
        found = min(end + timedelta(minutes=rng.randint(1, 5)), now)
        age = now - end
        record_event(session, call, from_status=None, to_status="discovered", message="Found in RingCentral call log", at=found)

        if call.rc_call_id in internal or (call.duration_sec or 0) < settings.rc_min_call_seconds:
            reason = "Internal call" if call.rc_call_id in internal else f"Shorter than {settings.rc_min_call_seconds} s"
            _move(session, call, "discovered", "skipped", found, message=reason)
            stats["skipped"] = stats.get("skipped", 0) + 1
            continue

        if age < timedelta(minutes=4) and not stats.get("discovered"):
            call.status = "discovered"
            stats["discovered"] = stats.get("discovered", 0) + 1
            continue

        rule = first_matching_rule(active_rules, call)
        if rule is not None:
            call.selected_by = rule.selected_by_tag
            _move(session, call, "discovered", "selected", found, message=f"Matched rule #{rule.id}")
        else:
            _move(session, call, "discovered", "not_selected", found, message="No rule matched")
            too_old = age > timedelta(days=settings.rc_recording_retention_days - 4)
            if (too_old and expired_budget > 0) or (
                manual_budget and timedelta(hours=3) < age < timedelta(days=20) and rng.random() < 0.06
            ):
                if too_old:  # an admin picked a very old call — its recording is already gone
                    picked_at = now - timedelta(days=rng.randint(1, 5), hours=rng.randint(0, 8))
                else:
                    manual_budget -= 1
                    picked_at = min(found + timedelta(hours=rng.randint(1, 40)), now - timedelta(minutes=30))
                call.selected_by = f"manual:{admin_id or 1}"
                _move(session, call, "not_selected", "selected", picked_at, message="Picked by hand on the dashboard",
                      actor=f"user:{admin_id}" if admin_id else "system")
                session.add(AuditLog(user_id=admin_id, action="call_manual_pick", target=f"call:{call.id}",
                                     details={"rc_call_id": call.rc_call_id}, at=picked_at))
                found = picked_at
            else:
                stats["not_selected"] = stats.get("not_selected", 0) + 1
                continue

        transcripts += _progress_selected(session, settings, rng, call, found, now, age, failures, expired_budget, stats,
                                          write_transcripts, admin_id)
        if call.status == "expired":
            expired_budget -= 1

    session.flush()
    notes = _notifications(session, rng, now, calls, rules)
    runs = _runs(session, rng, now)
    _health_and_checkpoints(session, rng, now, calls, settings)
    if admin_id:
        for days_ago in (6, 3, 1, 0):
            session.add(AuditLog(user_id=admin_id, action="login", target=f"user:{admin_id}", details={"2fa": True},
                                 at=now - timedelta(days=days_ago, hours=rng.randint(0, 5))))
    session.flush()

    final: dict[str, int] = {}
    for call in calls:
        final[call.status] = final.get(call.status, 0) + 1
    return SeedResult(calls=len(calls), statuses=final, rules=len(rules), notifications=notes, runs=runs,
                      extensions=len(exts), transcripts_written=transcripts)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _move(session: Session, call: Call, old: str | None, new: str, at: datetime, **kw: Any) -> None:
    call.status = new
    call.updated_at = at
    record_event(session, call, from_status=old, to_status=new, at=at, **kw)


def _call_times(rng: random.Random, now: datetime, tz: Any, n: int) -> list[datetime]:
    """Office-hours call times (IST), weighted to recent days; ~8% 60–89 days old."""
    out: list[datetime] = []
    local_now = now.astimezone(tz)
    attempts = 0
    while len(out) < n and attempts < n * 50:
        attempts += 1
        if rng.random() < 0.08:
            days_ago = rng.randint(60, 89)
        else:
            days_ago = min(int(rng.expovariate(1 / 8)), 30)
        day = (local_now - timedelta(days=days_ago)).date()
        if day.weekday() == 6 and rng.random() < 0.85:  # few calls on Sundays
            continue
        minute = rng.randint(9 * 60 + 30, 19 * 60 + 30)
        local = datetime(day.year, day.month, day.day, minute // 60, minute % 60, rng.randint(0, 59), tzinfo=tz)
        start = local.astimezone(UTC)
        if start > now - timedelta(minutes=2):
            continue
        out.append(start)
    # a few calls right at the RingCentral retention limit (some become "expired")
    for days_ago in (86, 87, 88, 89):
        day = (local_now - timedelta(days=days_ago)).date()
        local = datetime(day.year, day.month, day.day, rng.randint(10, 17), rng.randint(0, 59), tzinfo=tz)
        out.append(local.astimezone(UTC))
    # make sure a few calls are very recent so "queued" and "discovered" appear
    for minutes in (3, 6, 10, 15, 24):  # → discovered, queued, downloaded ×2, transcribed
        out.append(now - timedelta(minutes=minutes, seconds=rng.randint(0, 50)))
    return sorted(out)


def _make_call(rng: random.Random, idx: int, start: datetime, customers: list[str], agents: list[RcExtension],
               now: datetime) -> tuple[Call, bool]:
    direction = "Inbound" if rng.random() < 0.55 else "Outbound"
    weights = [4 if e.name == "Front Desk" and direction == "Inbound" else 2 for e in agents]
    agent = rng.choices(agents, weights=weights)[0]
    if now - start < timedelta(minutes=30):
        customer = customers[0]  # newest calls hit the key-account rule, so the queue is visible
    elif rng.random() < 0.12:
        customer = rng.choice(customers[:2])
    else:
        customer = rng.choice(customers[2:])
    r = rng.random()
    duration = rng.randint(1, 4) if r < 0.05 else int(min(1800, max(8, rng.lognormvariate(4.9, 0.8))))
    if now - start < timedelta(minutes=30):
        duration = rng.randint(40, 90)  # newest calls are short so each pending stage is shown
    # a call only appears in the call log after it has ended
    latest_end = int((now - start).total_seconds()) - 60
    if duration > latest_end:
        duration = max(min(duration, 5), latest_end)
    internal = rng.random() < 0.03
    rc_id = f"{DEMO_PREFIX}{idx:05d}{rng.randrange(16**6):06x}"
    rec_id = str(rng.randint(10**10, 10**11 - 1))
    session_id = str(rng.randint(10**11, 10**12 - 1))
    content_uri = f"https://media.ringcentral.com/restapi/v1.0/account/~/recording/{rec_id}/content"
    agent_party = {"extensionId": agent.extension_id, "extensionNumber": agent.extension_number, "name": agent.name}

    legs: list[dict[str, Any]] = []
    if internal:
        other = rng.choice([a for a in agents if a is not agent])
        frm = dict(agent_party)
        to = {"extensionId": other.extension_id, "extensionNumber": other.extension_number, "name": other.name}
        from_number = to_number = customer_number = None
        legs.append({"legType": "PstnToSip", "from": frm, "to": to, "direction": "Outbound"})
    elif direction == "Inbound":
        frm = {"phoneNumber": customer, "name": "CUSTOMER (DEMO)"}
        to = {"phoneNumber": COMPANY_NUMBER, **agent_party}
        from_number, to_number, customer_number = customer, COMPANY_NUMBER, customer
        if agent.name == "Front Desk" and rng.random() < 0.4:
            # answered at the front desk, then transferred to a colleague (multi-leg)
            colleague = rng.choice([a for a in agents if a.name != "Front Desk"])
            legs.append({"legType": "Accept", "from": frm, "to": dict(to), "direction": "Inbound"})
            legs.append({"legType": "FollowMe", "from": frm,
                         "to": {"phoneNumber": COMPANY_NUMBER, "extensionId": colleague.extension_id,
                                "extensionNumber": colleague.extension_number, "name": colleague.name},
                         "direction": "Inbound"})
        else:
            legs.append({"legType": "Accept", "from": frm, "to": to, "direction": "Inbound"})
    else:
        frm = {"phoneNumber": COMPANY_NUMBER, **agent_party}
        to = {"phoneNumber": customer}
        from_number, to_number, customer_number = COMPANY_NUMBER, customer, customer
        legs.append({"legType": "SipToPstnMetered", "from": frm, "to": to, "direction": "Outbound"})

    raw = {
        "id": rc_id,
        "sessionId": session_id,
        "startTime": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "duration": duration,
        "type": "Voice",
        "direction": "Outbound" if internal else direction,
        "action": "Phone Call",
        "result": "Call connected" if direction == "Outbound" else "Accepted",
        "from": frm,
        "to": to,
        "recording": {"id": rec_id, "uri": content_uri.rsplit("/content", 1)[0], "type": "Automatic",
                      "contentUri": content_uri},
        "legs": legs,
        "_demo": True,
    }
    return Call(
        rc_call_id=rc_id,
        rc_session_id=session_id,
        recording_id=rec_id,
        recording_content_uri=content_uri,
        direction="Outbound" if internal else direction,
        from_number=from_number,
        to_number=to_number,
        customer_number=customer_number,
        agent_extension_id=agent.extension_id,
        agent_name=agent.name,
        agent_email=agent.email,
        start_time=start,
        duration_sec=duration,
        status="discovered",
        attempt_count=0,
        next_attempt_at=start,
        raw_data=raw,
        created_at=start,
        updated_at=start,
    ), internal


def _progress_selected(session: Session, settings: Settings, rng: random.Random, call: Call, selected_at: datetime,
                       now: datetime, age: timedelta, failures: list[tuple[str, int, str]], expired_budget: int,
                       stats: dict[str, int], write_transcripts: bool, admin_id: int | None) -> int:
    """Move a selected call along the pipeline according to its age. Returns transcripts written."""
    call.next_attempt_at = selected_at
    # very old calls: some recordings had already expired before they were picked up
    if age > timedelta(days=settings.rc_recording_retention_days - 4) and expired_budget > 0:
        at = selected_at + timedelta(minutes=3)
        call.failed_step = "download"
        call.attempt_count = 1
        call.last_error = "Recording not found (HTTP 404) — older than the RingCentral retention period"
        _move(session, call, "selected", "expired", at, step="download", message=call.last_error)
        return 0
    if age < timedelta(minutes=8):
        return 0  # still queued for download

    downloaded_at = selected_at + timedelta(minutes=rng.randint(1, 5))
    fail = failures and timedelta(minutes=40) < age < timedelta(days=5) and rng.random() < 0.6
    step = attempts = error = None
    if fail:
        step, attempts, error = failures.pop()
    if step == "download":
        return _fail(session, call, "selected", step, attempts, error, downloaded_at, now, admin_id, rng)
    _move(session, call, "selected", "downloaded", downloaded_at, step="download", message="Recording downloaded")
    if age < timedelta(minutes=15):
        return 0

    duration = call.duration_sec or 60
    tx_secs = round(duration * rng.uniform(0.35, 1.1), 1)
    transcribed_at = downloaded_at + timedelta(seconds=tx_secs + rng.randint(5, 300))
    if step == "transcribe":
        return _fail(session, call, "downloaded", step, attempts, error, transcribed_at, now, admin_id, rng)
    call.language = "hi" if rng.random() < 0.55 else "en"
    call.transcribe_seconds = tx_secs
    call.transcript_chars = int(duration * rng.uniform(9, 14))
    call.transcript_path = f"{call.rc_call_id}.txt"
    _move(session, call, "downloaded", "transcribed", transcribed_at, step="transcribe",
          message=f"Transcribed ({call.language}) in {tx_secs:.0f} s")
    if age < timedelta(minutes=25):
        return _write_transcript(settings, rng, call, now) if write_transcripts else 0

    synced_at = transcribed_at + timedelta(seconds=rng.randint(10, 120))
    if step in ("zoho_sync", "attachment"):
        if step == "attachment":
            call.zoho_call_id = str(5_725_767_000_000_000_000 + rng.randint(10**6, 10**7))
            call.zoho_module = rng.choice(["Contacts", "Leads"])
            call.zoho_parent_id = str(5_725_767_000_000_000_000 + rng.randint(10**6, 10**7))
        written = _write_transcript(settings, rng, call, now) if write_transcripts else 0
        return written + _fail(session, call, "transcribed", step, attempts, error, synced_at, now, admin_id, rng)
    r = rng.random()
    call.zoho_module = "Contacts" if r < 0.6 else ("Leads" if r < 0.85 else "Unmatched")
    call.zoho_parent_id = None if call.zoho_module == "Unmatched" else str(5_725_767_000_000_000_000 + rng.randint(10**6, 10**7))
    call.zoho_call_id = str(5_725_767_000_000_000_000 + rng.randint(10**6, 10**7))
    _move(session, call, "transcribed", "synced", synced_at, step="zoho_sync",
          message=f"Zoho Call created ({call.zoho_module}), transcript attached; audio deleted")
    if step == "cleanup":
        _fail(session, call, "synced", step, attempts, error, synced_at + timedelta(seconds=5), now, admin_id, rng)
    in_retention = age < timedelta(days=settings.transcript_local_retention_days)
    return _write_transcript(settings, rng, call, now) if (write_transcripts and in_retention) else 0


def _fail(session: Session, call: Call, old: str, step: str, _attempts: int, error: str, first_failure: datetime,
          now: datetime, admin_id: int | None, rng: random.Random) -> int:
    """Record failed attempts on the real retry schedule (§9) from ``first_failure`` until now.

    The attempt count therefore follows from how long the call has been failing,
    and the next attempt is always in the future — as the worker would leave it.
    """
    if rng.random() < 0.5:  # a fresh outage: the step kept failing only recently
        first_failure = max(first_failure, now - timedelta(minutes=rng.randint(8, 240)))
    times = [first_failure]
    while times[-1] + _retry_wait(len(times)) <= now:
        times.append(times[-1] + _retry_wait(len(times)))
    for attempt, at in enumerate(times, start=1):
        record_event(session, call, from_status=old if attempt == 1 else "failed", to_status="failed", step=step,
                     message=f"Attempt {attempt}: {error}", at=at)
    attempts = len(times)
    call.status = "failed"
    call.failed_step = step
    call.attempt_count = attempts
    call.last_error = error
    call.next_attempt_at = times[-1] + _retry_wait(attempts)
    call.updated_at = times[-1]
    if attempts >= 3 and rng.random() < 0.5 and admin_id:
        retry_at = times[rng.randint(1, attempts - 1)] + timedelta(minutes=1)
        session.add(AuditLog(user_id=admin_id, action="call_retry", target=f"call:{call.id}",
                             details={"status": "failed", "failed_step": step}, at=retry_at))
    return 0


def _write_transcript(settings: Settings, rng: random.Random, call: Call, now: datetime) -> int:
    folder = settings.transcript_dir
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0
    phrases = PHRASES_HI if call.language == "hi" else PHRASES_EN
    lines = [
        f"Call: {call.direction} · {mask(call.customer_number)} · {call.agent_name} · "
        f"{format_local(call.start_time, settings.tz, '%Y-%m-%d %H:%M')} · {format_duration(call.duration_sec)}",
        f"Language: {call.language}",
        "-" * 40,
        "[00:00:00] *** DEMO DATA — invented conversation, not a real call ***",
    ]
    t = 2
    while t < (call.duration_sec or 30) and len(lines) < 60:
        who = "reception" if call.agent_name == "Front Desk" else (call.agent_name or "").split(" ")[0]
        text = rng.choice(phrases).format(agent=who)
        lines.append(f"[{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}] {text}")
        t += rng.randint(4, 18)
    path = folder / f"{call.rc_call_id}.txt"
    try:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        return 0
    return 1


def _notifications(session: Session, rng: random.Random, now: datetime, calls: list[Call],
                   rules: list[SelectionRule]) -> int:
    created = 0

    def add(level: str, kind: str, key: str, message: str, *, call_id: int | None = None, count: int = 1,
            first: timedelta, last: timedelta, read: bool = False, resolved: timedelta | None = None) -> None:
        nonlocal created
        session.add(Notification(
            level=level, kind=kind, dedupe_key=key, message=message, call_id=call_id, count=count,
            first_seen=now - first, last_seen=now - last,
            read_at=(now - last + timedelta(minutes=20)) if read else None,
            resolved_at=(now - resolved) if resolved is not None else None,
        ))
        created += 1

    failed = sorted([c for c in calls if c.status == "failed"], key=lambda c: -c.attempt_count)
    for i, call in enumerate([c for c in failed if c.attempt_count >= 3][:6]):
        add("error", "call_failed", f"call_failed:{call.id}",
            f"Call {mask(call.customer_number)} has failed {call.attempt_count} times at {call.failed_step.replace('_', ' ')}: {call.last_error}",
            call_id=call.id, count=call.attempt_count - 2, first=timedelta(hours=20 + i * 7), last=timedelta(minutes=35 + i * 50),
            read=(i == 2))
    for i, call in enumerate([c for c in calls if c.status == "expired"]):
        add("error", "call_expired", f"call_expired:{call.id}",
            f"Recording for call {mask(call.customer_number)} ({call.start_time.date()}) no longer exists in RingCentral; it cannot be transcribed.",
            call_id=call.id, first=timedelta(days=2 + i), last=timedelta(days=2 + i), read=(i == 0))
    synced = [c for c in calls if c.status == "synced"]
    if synced:
        call = synced[len(synced) // 2]
        add("error", "call_failed", f"call_failed:{call.id}",
            f"Call {mask(call.customer_number)} has failed 3 times at zoho sync: Zoho API HTTP 503",
            call_id=call.id, first=timedelta(days=4), last=timedelta(days=3, hours=20), read=True,
            resolved=timedelta(days=3, hours=18))
    add("error", "auth_failed", "auth_failed:zoho",
        "Zoho token refresh failed (invalid_client). Check ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET / ZOHO_REFRESH_TOKEN in .env.",
        count=4, first=timedelta(days=3, hours=6), last=timedelta(days=3, hours=5), read=True, resolved=timedelta(days=3, hours=4))
    add("error", "auth_failed", "auth_failed:ringcentral",
        "RingCentral JWT sign-in failed (HTTP 401). Check RC_JWT in .env.",
        count=2, first=timedelta(days=12), last=timedelta(days=12), read=True, resolved=timedelta(days=11, hours=23))
    add("warning", "poller_stale", "poller_stale", "No successful RingCentral poll for 35 minutes.",
        count=3, first=timedelta(hours=9, minutes=40), last=timedelta(hours=9, minutes=5), resolved=timedelta(hours=8, minutes=55))
    add("warning", "backlog_old", "backlog_old", "Oldest pending selected call is 14 h old (limit 12 h).",
        count=6, first=timedelta(hours=2), last=timedelta(minutes=4))
    add("warning", "disk_low", "disk_low", "Free disk space is 8.7 GB (minimum 10 GB).",
        count=2, first=timedelta(days=9), last=timedelta(days=9), read=True, resolved=timedelta(days=8, hours=22))
    add("warning", "no_calls", "no_calls", "No new calls found for 24 hours on a working day.",
        first=timedelta(days=16), last=timedelta(days=16), read=True, resolved=timedelta(days=15, hours=21))
    meera = next((r for r in rules if r.label == "Meera Joshi"), None)
    if meera:
        add("info", "rule_inactive", f"rule_inactive:{meera.id}",
            f"Rule #{meera.id} (Meera Joshi): the extension is disabled in RingCentral, so the rule cannot match.",
            first=timedelta(days=5), last=timedelta(hours=7))
    kabir = next((r for r in rules if r.label and r.label.startswith("Kabir")), None)
    if kabir:
        add("info", "rule_inactive", f"rule_inactive:{kabir.id}",
            f"Rule #{kabir.id} (Kabir Das — follow-ups) matched no calls for 30 days.",
            first=timedelta(days=14), last=timedelta(days=13), read=True, resolved=timedelta(days=10))
    return created


def _runs(session: Session, rng: random.Random, now: datetime) -> int:
    count = 0
    # poller every 5 minutes for the last 24 h (two failures about 9 h ago)
    for i in range(288):
        started = now - timedelta(minutes=5 * i + 2)
        failed = i in (108, 109)
        session.add(Run(job="poll", started_at=started, finished_at=started + timedelta(seconds=rng.randint(2, 14)),
                        ok=not failed, items_processed=0 if failed else rng.choice([0, 0, 1, 1, 2, 3, 4, 6]),
                        error="RingCentral API HTTP 503 Service Unavailable" if failed else None))
        count += 1
    # daily catch-up at 02:00 IST (20:30 UTC)
    for d in range(1, 15):
        day = (now - timedelta(days=d)).replace(hour=20, minute=30, second=0)
        session.add(Run(job="catchup", started_at=day, finished_at=day + timedelta(minutes=rng.randint(1, 4)),
                        ok=True, items_processed=rng.randint(0, 3)))
        count += 1
    started = now - timedelta(days=20, hours=3)
    session.add(Run(job="backfill", started_at=started, finished_at=started + timedelta(minutes=41), ok=True,
                    items_processed=412))
    return count + 1


def _health_and_checkpoints(session: Session, rng: random.Random, now: datetime, calls: list[Call],
                            settings: Settings) -> None:
    session.add(Checkpoint(name="rc_poll", value=now - timedelta(minutes=2)))
    session.add(Checkpoint(name="worker_heartbeat", value=now - timedelta(seconds=15)))
    session.add(Checkpoint(name="catchup", value=(now - timedelta(days=1)).replace(hour=20, minute=30, second=0)))
    queue: dict[str, int] = {}
    for call in calls:
        queue[call.status] = queue.get(call.status, 0) + 1
    session.add(HealthSnapshot(checked_at=now - timedelta(minutes=2), overall="amber", data={
        "checks": [
            {"name": "ringcentral_token", "label": "RingCentral token", "status": "ok", "detail": "Valid, expires in 47 min"},
            {"name": "zoho_token", "label": "Zoho token", "status": "ok", "detail": "Valid, expires in 38 min"},
            {"name": "last_poll", "label": "Last poll", "status": "ok", "detail": "2 min ago"},
            {"name": "worker_heartbeat", "label": "Worker heartbeat", "status": "ok", "detail": "15 s ago"},
            {"name": "backlog", "label": "Oldest pending call", "status": "warn", "detail": "14 h old (warning after 12 h)"},
            {"name": "disk", "label": "Free disk", "status": "ok", "detail": "182.4 GB free"},
            {"name": "load", "label": "CPU load", "status": "ok", "detail": "1.82 on 8 cores"},
            {"name": "transcription_speed", "label": "Transcription speed", "status": "ok", "detail": "1.9× real time (24 h)"},
        ],
        "metrics": {
            "queue": queue,
            "disk_free_gb": 182.4,
            "disk_total_gb": 480.0,
            "load_avg": [1.82, 2.1, 1.95],
            "cpu_count": 8,
            "transcription_speed": 1.9,
            "whisper_model": settings.whisper_model,
            "demo": True,
        },
    }))
