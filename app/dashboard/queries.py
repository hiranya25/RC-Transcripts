"""Read-only queries used by the dashboard pages."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Generic, Mapping, Sequence, TypeVar

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app import phone
from app.config import Settings
from app.db import (
    DIRECTIONS,
    PENDING_STATUSES,
    STATUSES,
    Call,
    Checkpoint,
    HealthSnapshot,
    RcExtension,
    Run,
    SelectionRule,
)
from app.timeutil import local_day_start, local_today, utcnow

T = TypeVar("T")
PER_PAGE = 50


@dataclass
class Page(Generic[T]):
    items: Sequence[T]
    page: int
    per_page: int
    total: int

    @property
    def pages(self) -> int:
        return max(1, math.ceil(self.total / self.per_page))

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.pages

    @property
    def first_index(self) -> int:
        return 0 if self.total == 0 else (self.page - 1) * self.per_page + 1

    @property
    def last_index(self) -> int:
        return min(self.total, self.page * self.per_page)


def paginate(session: Session, stmt: Select[Any], page: int, per_page: int = PER_PAGE) -> Page[Any]:
    """Run ``stmt`` for one page and count the total."""
    total = int(session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)
    pages = max(1, math.ceil(total / per_page))
    page = min(max(1, page), pages)
    items = list(session.scalars(stmt.limit(per_page).offset((page - 1) * per_page)))
    return Page(items=items, page=page, per_page=per_page, total=total)


def parse_page(value: str | None) -> int:
    try:
        return max(1, int(value or 1))
    except ValueError:
        return 1


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------
def _status_counts(session: Session, since: datetime | None = None) -> dict[str, int]:
    stmt = select(Call.status, func.count()).group_by(Call.status)
    if since is not None:
        stmt = stmt.where(Call.start_time >= since)
    counts = {status: 0 for status in STATUSES}
    for status, count in session.execute(stmt):
        counts[status] = int(count)
    return counts


def _minutes_transcribed(session: Session, since: datetime) -> float:
    seconds = session.scalar(
        select(func.coalesce(func.sum(Call.duration_sec), 0)).where(
            Call.status.in_(("transcribed", "synced")), Call.start_time >= since
        )
    )
    return round(float(seconds or 0) / 60.0, 1)


def checkpoint(session: Session, name: str) -> datetime | None:
    row = session.get(Checkpoint, name)
    return row.value if row else None


def last_run(session: Session, job: str, ok: bool | None = True) -> Run | None:
    stmt = select(Run).where(Run.job == job)
    if ok is not None:
        stmt = stmt.where(Run.ok.is_(ok))
    return session.scalar(stmt.order_by(Run.started_at.desc()).limit(1))


def latest_health(session: Session) -> HealthSnapshot | None:
    return session.scalar(select(HealthSnapshot).order_by(HealthSnapshot.checked_at.desc()).limit(1))


def queue_sizes(session: Session) -> dict[str, int]:
    counts = _status_counts(session)
    return {status: counts[status] for status in PENDING_STATUSES}


def failed_by_step(session: Session) -> dict[str, int]:
    rows = session.execute(
        select(Call.failed_step, func.count()).where(Call.status == "failed").group_by(Call.failed_step)
    )
    return {step or "unknown": int(count) for step, count in rows}


def oldest_pending(session: Session) -> Call | None:
    return session.scalar(
        select(Call)
        .where(Call.status.in_(("selected", "downloaded", "transcribed", "failed")))
        .order_by(Call.start_time.asc())
        .limit(1)
    )


def overview(session: Session, settings: Settings, now: datetime | None = None) -> dict[str, Any]:
    """Everything the Overview page shows."""
    now = now or utcnow()
    tz = settings.tz
    today_local = local_today(tz, now)
    today_start = local_day_start(today_local, tz)
    week_start = today_start - timedelta(days=6)
    today = _status_counts(session, today_start)
    week = _status_counts(session, week_start)
    poll = last_run(session, "poll")
    return {
        "today": today,
        "week": week,
        "today_total": sum(today.values()),
        "week_total": sum(week.values()),
        "minutes_today": _minutes_transcribed(session, today_start),
        "minutes_week": _minutes_transcribed(session, week_start),
        "queue": queue_sizes(session),
        "failed_by_step": failed_by_step(session),
        "oldest_pending": oldest_pending(session),
        "last_poll": poll.finished_at if poll else checkpoint(session, "rc_poll"),
        "last_poll_failed": last_run(session, "poll", ok=False),
        "worker_heartbeat": checkpoint(session, "worker_heartbeat"),
        "health": latest_health(session),
        "recent_failures": list(
            session.scalars(
                select(Call).where(Call.status.in_(("failed", "expired"))).order_by(Call.updated_at.desc()).limit(6)
            )
        ),
        "week_start": week_start,
        "week_start_date": (today_local - timedelta(days=6)).isoformat(),
    }


# ---------------------------------------------------------------------------
# Calls list
# ---------------------------------------------------------------------------
@dataclass
class CallFilters:
    date_from: date | None = None
    date_to: date | None = None
    status: str = ""
    agent: str = ""
    direction: str = ""
    selected: str = ""  # yes | no
    matched: str = ""  # matched | unmatched | pending
    q: str = ""

    @classmethod
    def from_args(cls, args: Mapping[str, str]) -> "CallFilters":
        def _date(key: str) -> date | None:
            try:
                return date.fromisoformat(args.get(key, ""))
            except ValueError:
                return None

        status = args.get("status", "")
        direction = args.get("direction", "")
        return cls(
            date_from=_date("date_from"),
            date_to=_date("date_to"),
            status=status if status in STATUSES else "",
            agent=args.get("agent", "").strip()[:64],
            direction=direction if direction in DIRECTIONS else "",
            selected=args.get("selected", "") if args.get("selected") in ("yes", "no") else "",
            matched=args.get("matched", "") if args.get("matched") in ("matched", "unmatched", "pending") else "",
            q=args.get("q", "").strip()[:64],
        )

    def as_args(self) -> dict[str, str]:
        out = {
            "date_from": self.date_from.isoformat() if self.date_from else "",
            "date_to": self.date_to.isoformat() if self.date_to else "",
            "status": self.status,
            "agent": self.agent,
            "direction": self.direction,
            "selected": self.selected,
            "matched": self.matched,
            "q": self.q,
        }
        return {k: v for k, v in out.items() if v}

    @property
    def active(self) -> bool:
        return bool(self.as_args())


def calls_query(filters: CallFilters, settings: Settings) -> Select[Any]:
    """Filtered, newest-first calls query."""
    tz = settings.tz
    stmt = select(Call)
    if filters.date_from:
        stmt = stmt.where(Call.start_time >= local_day_start(filters.date_from, tz))
    if filters.date_to:
        stmt = stmt.where(Call.start_time < local_day_start(filters.date_to + timedelta(days=1), tz))
    if filters.status:
        stmt = stmt.where(Call.status == filters.status)
    if filters.agent:
        stmt = stmt.where(Call.agent_extension_id == filters.agent)
    if filters.direction:
        stmt = stmt.where(Call.direction == filters.direction)
    if filters.selected == "yes":
        stmt = stmt.where(Call.selected_by.is_not(None))
    elif filters.selected == "no":
        stmt = stmt.where(Call.selected_by.is_(None))
    if filters.matched == "matched":
        stmt = stmt.where(Call.zoho_module.in_(("Contacts", "Leads")))
    elif filters.matched == "unmatched":
        stmt = stmt.where(Call.zoho_module == "Unmatched")
    elif filters.matched == "pending":
        stmt = stmt.where(Call.zoho_module.is_(None))
    if filters.q:
        digits = phone.digits_only(filters.q)
        if len(digits) >= 3:
            # compare on the last 10 digits so "+91 90000 12345", "09000012345" and "12345" all work
            needle = digits[-10:]
            stmt = stmt.where(
                or_(
                    Call.customer_number.contains(needle, autoescape=True),
                    Call.from_number.contains(needle, autoescape=True),
                    Call.to_number.contains(needle, autoescape=True),
                )
            )
        else:
            stmt = stmt.where(Call.rc_call_id == filters.q)
    return stmt.order_by(Call.start_time.desc(), Call.id.desc())


def extensions(session: Session) -> list[RcExtension]:
    return list(session.scalars(select(RcExtension).order_by(RcExtension.name)))


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------
def rule_usage(session: Session, rules: Sequence[SelectionRule], now: datetime | None = None) -> dict[int, dict[str, Any]]:
    """Calls selected by each rule in the last 30 days, and the last match."""
    now = now or utcnow()
    since = now - timedelta(days=30)
    tags = {rule.selected_by_tag: rule.id for rule in rules}
    usage = {rule.id: {"count_30d": 0, "last_match": None} for rule in rules}
    if not tags:
        return usage
    rows = session.execute(
        select(Call.selected_by, func.count(), func.max(Call.start_time))
        .where(Call.selected_by.in_(list(tags)), Call.start_time >= since)
        .group_by(Call.selected_by)
    )
    for tag, count, last in rows:
        usage[tags[tag]]["count_30d"] = int(count)
        usage[tags[tag]]["last_match"] = last
    missing = [tags[t] for t in tags if usage[tags[t]]["last_match"] is None]
    if missing:
        rows = session.execute(
            select(Call.selected_by, func.max(Call.start_time))
            .where(Call.selected_by.in_([t for t, rid in tags.items() if rid in missing]))
            .group_by(Call.selected_by)
        )
        for tag, last in rows:
            usage[tags[tag]]["last_match"] = last
    return usage
