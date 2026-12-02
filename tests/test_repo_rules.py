"""Repository-wide rules from CLAUDE.md §5.1: no secrets in the repo, env vars only in config.py."""

from __future__ import annotations

import math
import re
import subprocess
from collections import Counter
from pathlib import Path

from app.config import PROJECT_ROOT

SKIP_DIRS = {".git", "venv", ".venv", "__pycache__", ".pytest_cache", "storage", "logs", "models", "node_modules"}
SKIP_FILES = {".env.example"}
SKIP_PATHS = {Path("app/dashboard/static/vendor")}
TEXT_SUFFIXES = {".py", ".md", ".txt", ".ini", ".cfg", ".toml", ".html", ".css", ".js", ".json", ".yml", ".yaml",
                 ".service", ".timer", ".mako", ".sh", ".example", ""}

# Patterns are assembled at runtime so this file does not match itself.
PEM = re.compile("-----" + r"BEGIN [A-Z0-9 ]+-----")  # a real PEM header line
JWT = re.compile("ey" + r"J[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
ZOHO = re.compile(r"\b1000\.[0-9a-f]{16,}\.[0-9a-f]{16,}\b")
LONG_TOKEN = re.compile(r"[A-Za-z0-9+/_=-]{32,}")


def _entropy(s: str) -> float:
    counts = Counter(s)
    return -sum(c / len(s) * math.log2(c / len(s)) for c in counts.values())


def _suspicious(token: str) -> bool:
    """Random-looking token. Paths/URLs are checked piece by piece, so `/home/USER/...` is not flagged."""
    return any(len(part) >= 24 and _looks_random(part) for part in token.split("/"))


def _looks_random(token: str) -> bool:
    has_digit = any(ch.isdigit() for ch in token)
    has_alpha = any(ch.isalpha() for ch in token)
    has_mixed_case = any(ch.islower() for ch in token) and any(ch.isupper() for ch in token)
    return has_digit and has_alpha and has_mixed_case and _entropy(token) > 4.0


def repo_files() -> list[Path]:
    out = []
    for path in PROJECT_ROOT.rglob("*"):
        rel = path.relative_to(PROJECT_ROOT)
        if not path.is_file() or any(part in SKIP_DIRS for part in rel.parts):
            continue
        if any(rel.is_relative_to(p) for p in SKIP_PATHS):
            continue
        if path.name in SKIP_FILES or path.name == ".env" or path.name.startswith(".env."):
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        out.append(path)
    return out


def test_no_secrets_in_repository() -> None:
    findings = []
    for path in repo_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        rel = path.relative_to(PROJECT_ROOT)
        for name, pattern in (("private key", PEM), ("JWT", JWT), ("Zoho token", ZOHO)):
            for m in pattern.finditer(text):
                findings.append(f"{rel}: {name} at offset {m.start()}")
        for m in LONG_TOKEN.finditer(text):
            if _suspicious(m.group(0)):
                findings.append(f"{rel}: random-looking string at offset {m.start()}")
    assert not findings, "Possible secrets found:\n" + "\n".join(findings)


def test_scanner_detects_samples(tmp_path: Path) -> None:
    import secrets

    assert _looks_random(secrets.token_urlsafe(40))
    assert JWT.search("x " + "ey" + "J" + "a1" * 10 + "." + "b2" * 10)
    assert ZOHO.search("1000." + "ab12" * 8 + "." + "cd34" * 8)
    assert PEM.search("-----" + "BEGIN RSA PRIVATE KEY-----")
    assert not _looks_random("ix_calls_status_next_attempt_and_more_words")
    from cryptography.fernet import Fernet

    assert _suspicious(Fernet.generate_key().decode())
    assert _suspicious("KEY=" + secrets.token_urlsafe(40))
    assert not _suspicious("VENV=/home/USER/virtualenv/calltx/3")


def test_only_config_reads_environment() -> None:
    offenders = []
    for path in repo_files():
        if path.suffix != ".py" or path.parts[-2:] == ("app", "config.py"):
            continue
        rel = path.relative_to(PROJECT_ROOT)
        if rel.parts[0] == "tests":
            continue  # tests set fake values with monkeypatch
        text = path.read_text(encoding="utf-8")
        if re.search(r"os\.environ|os\.getenv|getenv\(|environ\.get\(", text):
            offenders.append(str(rel))
    assert not offenders, f"Only app/config.py may read environment variables: {offenders}"


def test_gitignore_protects_env() -> None:
    lines = {ln.strip() for ln in (PROJECT_ROOT / ".gitignore").read_text().splitlines()}
    assert {".env", ".env.*", "!.env.example"} <= lines


def test_env_not_tracked_by_git() -> None:
    try:
        out = subprocess.run(["git", "ls-files"], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return
    tracked = [ln for ln in out.stdout.splitlines() if Path(ln).name == ".env" or Path(ln).name.startswith(".env.")]
    assert tracked in ([], [".env.example"]), tracked


def test_env_example_lists_every_setting() -> None:
    """Every key config.py reads must be documented in .env.example."""
    source = (PROJECT_ROOT / "app" / "config.py").read_text(encoding="utf-8")
    read_keys = set(re.findall(r'(?:text|integer|boolean|path)\(\s*"([A-Z_]+)"', source))
    from app.config import REQUIRED_PLAIN_KEYS, SECRET_KEYS

    read_keys |= set(SECRET_KEYS) | set(REQUIRED_PLAIN_KEYS) | {"ENV"}
    example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    documented = set(re.findall(r"^([A-Z_]+)=", example, flags=re.M))
    assert read_keys - documented == set(), read_keys - documented


def test_env_example_has_no_real_values() -> None:
    from app.config import SECRET_KEYS

    example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for key in SECRET_KEYS:
        m = re.search(rf"^{key}=(.*)$", example, flags=re.M)
        assert m, key
        value = m.group(1).strip()
        assert value == "" or "YOUR_" in value, key
