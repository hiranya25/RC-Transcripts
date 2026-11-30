"""Phone number normalization and masking (CLAUDE.md §8)."""

from __future__ import annotations

import re

_NON_DIGITS = re.compile(r"\D+")
#: Anything with fewer digits is an extension or short code, not a phone number.
MIN_PHONE_DIGITS = 7


def digits_only(number: str | None) -> str:
    """Strip everything except digits."""
    return _NON_DIGITS.sub("", number or "")


def normalize(number: str | None) -> str | None:
    """Normalize a phone number to E.164-style text.

    Rules (§8): strip non-digits; drop a leading ``00``; 12 digits starting with
    ``91`` are kept; 10 digits get ``91`` prefixed; 11 digits starting with ``0``
    lose the ``0`` and get ``91`` prefixed. Indian numbers come back as
    ``+91XXXXXXXXXX``, anything else as ``+<digits>``.

    Returns ``None`` for empty input or numbers shorter than
    :data:`MIN_PHONE_DIGITS` digits (internal extensions such as ``101``).
    """
    digits = digits_only(number)
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) < MIN_PHONE_DIGITS:
        return None
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 11 and digits.startswith("0"):
        return "+91" + digits[1:]
    return "+" + digits


def match_key(number: str | None) -> str:
    """Last 10 digits, used to compare with Zoho Phone/Mobile fields."""
    return digits_only(number)[-10:]


def is_indian(number: str | None) -> bool:
    """True for a normalized ``+91`` + 10-digit number."""
    return bool(number) and number.startswith("+91") and len(number) == 13


def mask(number: str | None) -> str:
    """Mask a number for lists and logs: ``+919000012345`` → ``+91XXXXXXXX45``.

    Indian numbers keep the ``+91`` country code and the last two digits.
    Other numbers keep ``+`` plus the first two digits and the last two.
    Very short values are fully masked.
    """
    if not number:
        return "—"
    normalized = normalize(number)
    if normalized is None:
        digits = digits_only(number)
        return "X" * len(digits) if digits else "—"
    if is_indian(normalized):
        return "+91" + "X" * 8 + normalized[-2:]
    body = normalized[1:]
    if len(body) <= 4:
        return "+" + "X" * len(body)
    return "+" + body[:2] + "X" * (len(body) - 4) + body[-2:]


def format_display(number: str | None) -> str:
    """Readable full number for the call detail page: ``+91 90000 12345``."""
    normalized = normalize(number)
    if normalized is None:
        return number or "—"
    if is_indian(normalized):
        return f"+91 {normalized[3:8]} {normalized[8:]}"
    return normalized


#: Phone-like runs: digits with spaces/dashes/brackets, not glued to words, times (``14:05``) or decimals.
_PHONE_IN_TEXT = re.compile(r"(?<![\w:.\-+])\+?\d[\d \-()]{8,}\d(?![\w:\-]|\.\d)")


def mask_in_text(text: str) -> str:
    """Mask every phone-number-looking sequence (10–15 digits) inside free text (used by logging).

    Dates and times such as ``2026-11-30 14:05:00`` are left alone.
    """

    def _sub(match: re.Match[str]) -> str:
        candidate = match.group(0)
        if not 10 <= len(digits_only(candidate)) <= 15:
            return candidate
        return mask(candidate)

    return _PHONE_IN_TEXT.sub(_sub, text)
