"""The dashboard password rule, in one place.

A password needs at least 6 characters, including one capital letter, one small
letter and one number. It applies everywhere a password is set: the Users page,
the Account page, ``scripts/create_admin.py`` and ``INITIAL_ADMIN_PASSWORD`` in
.env. No dependencies, so ``app.config`` can use it too.
"""

from __future__ import annotations

import re

MIN_LENGTH = 6

#: One sentence for forms and error messages.
DESCRIPTION = f"At least {MIN_LENGTH} characters, with a capital letter, a small letter and a number."

#: For the HTML ``pattern`` attribute (browser-side hint; the server always checks again).
HTML_PATTERN = rf"(?=.*[a-z])(?=.*[A-Z])(?=.*\d).{{{MIN_LENGTH},}}"


def problems(password: str | None) -> list[str]:
    """What the password is missing (empty list = it meets the rule)."""
    password = password or ""
    missing: list[str] = []
    if len(password) < MIN_LENGTH:
        missing.append(f"at least {MIN_LENGTH} characters")
    if not re.search(r"[A-Z]", password):
        missing.append("a capital letter")
    if not re.search(r"[a-z]", password):
        missing.append("a small letter")
    if not re.search(r"[0-9]", password):
        missing.append("a number")
    return missing


def error_message(password: str | None, subject: str = "Password") -> str | None:
    """A readable error, e.g. 'Password needs a capital letter and a number.', or None if fine."""
    missing = problems(password)
    if not missing:
        return None
    joined = missing[0] if len(missing) == 1 else ", ".join(missing[:-1]) + " and " + missing[-1]
    return f"{subject} needs {joined}."
