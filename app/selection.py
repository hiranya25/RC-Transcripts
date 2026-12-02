"""Selection rules (CLAUDE.md §7.2).

Phase 1 provides rule matching, manual picks and "apply rule to past calls",
which the dashboard uses. Phase 3 adds automatic selection of new calls.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.calls import set_status
from app.db import Call, SelectionRule
from app.timeutil import utcnow


def call_extension_ids(call: Call) -> set[str]:
    """Every RingCentral extension id involved in the call (agent + all legs)."""
    ids: set[str] = set()
    if call.agent_extension_id:
        ids.add(str(call.agent_extension_id))
    raw: dict[str, Any] = call.raw_data or {}
    parties: list[dict[str, Any]] = [raw]
    parties.extend(leg for leg in raw.get("legs", []) or [] if isinstance(leg, dict))
    for party in parties:
        for side in ("from", "to"):
            ext = (party.get(side) or {}).get("extensionId")
            if ext:
                ids.add(str(ext))
        ext = (party.get("extension") or {}).get("id")
        if ext:
            ids.add(str(ext))
    return ids


def direction_matches(rule: SelectionRule, call: Call) -> bool:
    """True if the rule's direction (inbound/outbound/both) covers the call."""
    return rule.direction == "both" or (call.direction or "").lower() == rule.direction


def rule_matches(rule: SelectionRule, call: Call) -> bool:
    """True if an **active** rule selects ``call``."""
    if not rule.active or not direction_matches(rule, call):
        return False
    if rule.type == "agent":
        return str(rule.value) in call_extension_ids(call)
    if rule.type == "number":
        return bool(call.customer_number) and call.customer_number == rule.value
    return False


def first_matching_rule(rules: Iterable[SelectionRule], call: Call) -> SelectionRule | None:
    """The first active rule (by id) that matches ``call``."""
    for rule in sorted(rules, key=lambda r: r.id):
        if rule_matches(rule, call):
            return rule
    return None


def classify_new_call(
    session: Session,
    call: Call,
    rules: Iterable[SelectionRule],
    *,
    is_internal: bool,
    has_recording: bool,
    min_seconds: int,
    now: datetime | None = None,
) -> str:
    """Decide a newly discovered call (§7.2): skipped, selected or not_selected.

    Skipped first: internal calls, calls shorter than ``min_seconds`` and calls
    without a recording. Otherwise the first matching **active** rule selects it.
    Returns the new status.
    """
    now = now or utcnow()
    if is_internal:
        set_status(session, call, "skipped", message="Internal call (both parties are our extensions)", at=now)
    elif (call.duration_sec or 0) < min_seconds:
        set_status(session, call, "skipped", message=f"Shorter than {min_seconds} s", at=now)
    elif not has_recording:
        set_status(session, call, "skipped", message="No recording in RingCentral", at=now)
    else:
        rule = first_matching_rule([r for r in rules if r.active], call)
        if rule is not None:
            call.selected_by = rule.selected_by_tag
            call.next_attempt_at = now
            set_status(session, call, "selected", message=f"Matched rule #{rule.id}", at=now)
        else:
            set_status(session, call, "not_selected", message="No rule matched", at=now)
    return call.status


def manual_pick(session: Session, call: Call, user_id: int, now: datetime | None = None) -> bool:
    """Select a ``not_selected`` call by hand. Returns False if the call is not eligible."""
    if call.status != "not_selected":
        return False
    now = now or utcnow()
    call.selected_by = f"manual:{user_id}"
    call.next_attempt_at = now
    set_status(session, call, "selected", message="Picked by hand on the dashboard", actor=f"user:{user_id}", at=now)
    return True


def apply_rule_to_past(
    session: Session,
    rule: SelectionRule,
    days: int,
    retention_days: int,
    actor: str = "system",
    now: datetime | None = None,
) -> int:
    """Re-check ``not_selected`` calls from the last ``days`` days against one rule.

    ``days`` is capped at ``retention_days`` (older recordings no longer exist).
    Returns the number of calls that became ``selected``.
    """
    now = now or utcnow()
    days = max(1, min(days, retention_days))
    since = now - timedelta(days=days)
    candidates = session.scalars(
        select(Call).where(Call.status == "not_selected", Call.start_time >= since).order_by(Call.start_time.desc())
    )
    changed = 0
    for call in candidates:
        if rule_matches(rule, call):
            call.selected_by = rule.selected_by_tag
            call.next_attempt_at = now
            set_status(
                session, call, "selected", message=f"Matched rule #{rule.id} (applied to past calls)", actor=actor, at=now
            )
            changed += 1
    return changed


def describe_selected_by(selected_by: str | None, rules: dict[int, SelectionRule], users: dict[int, str]) -> str:
    """Human explanation of ``calls.selected_by``."""
    if not selected_by:
        return "Not selected by any rule"
    parts = selected_by.split(":")
    if parts[0] == "manual" and len(parts) == 2:
        uid = int(parts[1]) if parts[1].isdigit() else None
        who = users.get(uid, f"user #{parts[1]}") if uid is not None else parts[1]
        return f"Picked by hand by {who}"
    if parts[0] == "rule" and len(parts) == 3 and parts[2].isdigit():
        rule = rules.get(int(parts[2]))
        kind = "Person" if parts[1] == "agent" else "Customer number"
        if rule is None:
            return f"{kind} rule #{parts[2]} (deleted)"
        return f"{kind} rule #{rule.id}: {rule.label or rule.value}"
    return selected_by
