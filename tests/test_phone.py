"""Phone number normalization and masking (CLAUDE.md §8)."""

import pytest

from app import phone


@pytest.mark.parametrize(
    "raw, expected",
    [
        # 10-digit Indian mobile → +91 prefix
        ("9000012345", "+919000012345"),
        ("90000 12345", "+919000012345"),
        ("(900) 001-2345", "+919000012345"),
        # already with country code
        ("+919000012345", "+919000012345"),
        ("919000012345", "+919000012345"),
        ("+91 90000 12345", "+919000012345"),
        ("+91-90000-12345", "+919000012345"),
        # leading 00 international prefix
        ("00919000012345", "+919000012345"),
        ("0091 90000 12345", "+919000012345"),
        # trunk prefix 0 + 10 digits
        ("09000012345", "+919000012345"),
        ("0 90000 12345", "+919000012345"),
        # landline with STD code written with trunk 0 (11 digits)
        ("022 2345 6789", "+912223456789"),
        # non-Indian numbers keep their digits
        ("+12125551234", "+12125551234"),
        ("0044 20 7946 0958", "+442079460958"),
        ("+971 50 123 4567", "+971501234567"),
        ("12125551234", "+12125551234"),
    ],
)
def test_normalize(raw: str, expected: str) -> None:
    assert phone.normalize(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "abc", "101", "+1 (2)", "123456"])
def test_normalize_rejects_empty_and_short(raw: str | None) -> None:
    assert phone.normalize(raw) is None


def test_normalize_is_idempotent() -> None:
    for raw in ["9000012345", "+12125551234", "09000012345", "0091 90000 12345"]:
        once = phone.normalize(raw)
        assert phone.normalize(once) == once


def test_twelve_digits_not_starting_91_is_not_indian() -> None:
    assert phone.normalize("441234567890") == "+441234567890"
    assert not phone.is_indian(phone.normalize("441234567890"))


@pytest.mark.parametrize(
    "raw, key",
    [
        ("+919000012345", "9000012345"),
        ("09000012345", "9000012345"),
        ("90000 12345", "9000012345"),
        ("+12125551234", "2125551234"),
        ("12345", "12345"),
        (None, ""),
    ],
)
def test_match_key(raw: str | None, key: str) -> None:
    assert phone.match_key(raw) == key


def test_match_key_equal_for_formats_of_same_number() -> None:
    forms = ["+91 90000 12345", "09000012345", "9000012345", "0091-9000012345"]
    assert len({phone.match_key(f) for f in forms}) == 1


@pytest.mark.parametrize(
    "raw, masked",
    [
        ("+919000012345", "+91XXXXXXXX45"),
        ("9000012312", "+91XXXXXXXX12"),
        ("09000012345", "+91XXXXXXXX45"),
        ("+12125551234", "+12XXXXXXX34"),
        ("+971501234567", "+97XXXXXXXX67"),
        (None, "—"),
        ("", "—"),
        ("101", "XXX"),
    ],
)
def test_mask(raw: str | None, masked: str) -> None:
    assert phone.mask(raw) == masked


def test_mask_never_reveals_middle_digits() -> None:
    masked = phone.mask("+919876543210")
    assert "98765432" not in masked
    assert masked.startswith("+91") and masked.endswith("10")


def test_format_display() -> None:
    assert phone.format_display("+919000012345") == "+91 90000 12345"
    assert phone.format_display("+12125551234") == "+12125551234"
    assert phone.format_display(None) == "—"
    assert phone.format_display("101") == "101"


def test_mask_in_text() -> None:
    text = "Calling +91 90000 12345 and 09000054321 about order 12345 at 10:30"
    out = phone.mask_in_text(text)
    assert "90000 12345" not in out and "09000054321" not in out
    assert "+91XXXXXXXX45" in out and "+91XXXXXXXX21" in out
    assert "order 12345" in out  # short numbers are left alone
    assert "10:30" in out


@pytest.mark.parametrize(
    "text",
    [
        "2026-11-30 14:05:00,123 INFO [poll] started",
        "at 2026-11-30T14:05:00Z",
        "took 1234.567890 s",
        "zoho id 5725767000005524723 created",  # 19 digits: an id, not a phone
    ],
)
def test_mask_in_text_leaves_dates_and_ids(text: str) -> None:
    assert phone.mask_in_text(text) == text
