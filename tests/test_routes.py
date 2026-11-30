"""Every page: 200 for the right role, 403 for the wrong one; content checks."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import Call, Notification, SelectionRule
from app.phone import mask
from tests.conftest import csrf_token

VIEWER_PAGES = [
    "/",
    "/calls",
    "/calls?status=failed",
    "/calls?direction=Inbound&selected=yes&matched=matched",
    "/calls?date_from=2026-01-01&date_to=2026-12-31",
    "/calls?q=90000",
    "/calls?page=2",
    "/calls?page=999",
    "/calls?status=bogus&date_from=not-a-date",
    "/notifications",
    "/notifications?state=unread&level=error",
    "/notifications?state=resolved&kind=auth_failed",
    "/account",
]
ADMIN_PAGES = ["/rules", "/health", "/users", "/audit", "/audit?action=login&target=user"]

ADMIN_POSTS = [
    "/calls/{call}/transcribe",
    "/calls/transcribe-bulk",
    "/calls/{call}/retry",
    "/rules",
    "/rules/{rule}/toggle",
    "/rules/{rule}/direction",
    "/rules/{rule}/delete",
    "/rules/{rule}/apply",
    "/users",
    "/users/{user}/role",
    "/users/{user}/toggle-active",
    "/users/{user}/reset-2fa",
    "/users/{user}/unlock",
    "/users/{user}/password",
]


def _ids(db: Session, admin: dict[str, Any]) -> dict[str, int]:
    return {
        "call": db.scalar(select(Call.id).where(Call.status == "not_selected").limit(1)),
        "rule": db.scalar(select(SelectionRule.id).limit(1)),
        "user": admin["id"],
    }


@pytest.mark.parametrize("path", VIEWER_PAGES)
def test_viewer_pages(viewer_client: Any, seeded: Session, path: str) -> None:
    assert viewer_client.get(path).status_code == 200


@pytest.mark.parametrize("path", VIEWER_PAGES + ADMIN_PAGES)
def test_admin_pages(admin_client: Any, seeded: Session, path: str) -> None:
    assert admin_client.get(path).status_code == 200


@pytest.mark.parametrize("path", ADMIN_PAGES)
def test_admin_pages_forbidden_for_viewer(viewer_client: Any, seeded: Session, path: str) -> None:
    assert viewer_client.get(path).status_code == 403


@pytest.mark.parametrize("path", VIEWER_PAGES + ADMIN_PAGES)
def test_anonymous_redirected(client: Any, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


@pytest.mark.parametrize("template", ADMIN_POSTS)
def test_admin_posts_forbidden_for_viewer(viewer_client: Any, seeded: Session, admin: dict[str, Any],
                                          template: str) -> None:
    before = [(c.id, c.status, c.next_attempt_at) for c in seeded.scalars(select(Call).order_by(Call.id))]
    path = template.format(**_ids(seeded, admin))
    token = csrf_token(viewer_client, "/")
    r = viewer_client.post(path, data={"csrf_token": token, "call_ids": ["1", "2"], "role": "viewer",
                                       "direction": "both", "type": "number", "number": "9000012345",
                                       "password": "x" * 20, "days": "7", "email": "z@example.com"})
    assert r.status_code == 403
    seeded.expire_all()
    after = [(c.id, c.status, c.next_attempt_at) for c in seeded.scalars(select(Call).order_by(Call.id))]
    assert before == after


def test_every_call_detail_renders(admin_client: Any, seeded: Session) -> None:
    for status in ("synced", "failed", "not_selected", "skipped", "expired", "selected", "discovered"):
        call = seeded.scalar(select(Call).where(Call.status == status).limit(1))
        if call is None:
            continue
        r = admin_client.get(f"/calls/{call.id}")
        assert r.status_code == 200, status
    assert admin_client.get("/calls/99999999").status_code == 404


def test_viewer_call_detail(viewer_client: Any, seeded: Session) -> None:
    call = seeded.scalar(select(Call).where(Call.status == "not_selected").limit(1))
    page = viewer_client.get(f"/calls/{call.id}").get_data(as_text=True)
    assert "Transcribe this call" not in page  # no admin buttons for viewers
    assert "Original RingCentral record" not in page


def test_numbers_masked_in_list_full_on_detail(admin_client: Any, seeded: Session) -> None:
    call = seeded.scalar(select(Call).where(Call.customer_number.is_not(None)).order_by(Call.start_time.desc()).limit(1))
    listing = admin_client.get("/calls").get_data(as_text=True)
    assert mask(call.customer_number) in listing
    assert call.customer_number not in listing
    digits = call.customer_number[3:]
    detail = admin_client.get(f"/calls/{call.id}").get_data(as_text=True)
    assert f"+91 {digits[:5]} {digits[5:]}" in detail


def test_calls_status_filter(admin_client: Any, seeded: Session) -> None:
    page = admin_client.get("/calls?status=failed").get_data(as_text=True)
    n_failed = len(list(seeded.scalars(select(Call).where(Call.status == "failed"))))
    assert page.count('class="status status-failed"') == n_failed
    assert 'class="status status-synced"' not in page


def test_calls_search_by_number(admin_client: Any, seeded: Session) -> None:
    call = seeded.scalar(select(Call).where(Call.customer_number.is_not(None)).limit(1))
    digits = call.customer_number[-10:]
    page = admin_client.get(f"/calls?q=0{digits[:5]} {digits[5:]}").get_data(as_text=True)
    assert f"/calls/{call.id}\"" in page
    expected = len(list(seeded.scalars(select(Call).where(Call.customer_number == call.customer_number))))
    assert page.count("/calls/") - page.count('href="/calls/transcribe') >= expected


def test_overview_counts(admin_client: Any, seeded: Session) -> None:
    page = admin_client.get("/").get_data(as_text=True)
    assert "Calls today" in page and "Waiting in queue" in page and "Worker heartbeat" in page
    assert "Needs attention" in page  # seeded health snapshot is amber


def test_bell_count_rendered(admin_client: Any, seeded: Session) -> None:
    from app.notifications import unread_count

    page = admin_client.get("/").get_data(as_text=True)
    assert f'id="bell-count" aria-live="polite">{unread_count(seeded)}<' in page


def test_health_never_shows_secret_values(admin_client: Any, seeded: Session, settings: Any) -> None:
    page = admin_client.get("/health").get_data(as_text=True)
    assert "SECRET_KEY" in page and "configured" in page
    for key, _c, configured in settings.secret_status():
        if configured:
            assert getattr(settings, key.lower()).reveal() not in page


class TestTranscriptPreview:
    @pytest.fixture
    def env_overrides(self) -> dict[str, str]:
        return {"DASHBOARD_SHOW_TRANSCRIPTS": "true"}

    def test_preview_and_traversal(self, admin_client: Any, seeded: Session, settings: Any, tmp_path: Any) -> None:
        calls = seeded.scalars(select(Call).where(Call.status == "synced", Call.transcript_path.is_not(None)))
        call = next(c for c in calls if (settings.transcript_dir / c.transcript_path).is_file())
        assert "DEMO DATA" in admin_client.get(f"/calls/{call.id}").get_data(as_text=True)
        outside = tmp_path / "outside.txt"
        outside.write_text("TOP-SECRET-OUTSIDE")
        call.transcript_path = "../outside.txt"
        seeded.commit()
        page = admin_client.get(f"/calls/{call.id}").get_data(as_text=True)
        assert "TOP-SECRET-OUTSIDE" not in page and "No local transcript file" in page


def test_transcripts_hidden_by_default(admin_client: Any, seeded: Session) -> None:
    call = seeded.scalar(select(Call).where(Call.status == "synced", Call.transcript_path.is_not(None)).limit(1))
    page = admin_client.get(f"/calls/{call.id}").get_data(as_text=True)
    assert "DEMO DATA" not in page and ">Transcript<" not in page


def test_notification_links_to_call(admin_client: Any, seeded: Session) -> None:
    n = seeded.scalar(select(Notification).where(Notification.call_id.is_not(None)).limit(1))
    page = admin_client.get("/notifications").get_data(as_text=True)
    assert f"/calls/{n.call_id}" in page
