#!/usr/bin/env python3
"""The Lessons page's own password (2026-12-22): the user sets it the first time they open
the page; after that every visit asks for it. No GTK here.

Stored as a salted PBKDF2-HMAC-SHA256 hash (600,000 iterations, like controlpanel/vault.py),
never the password itself: $XDG_DATA_HOME/taskbar/lessons-lock.json, mode 0600.

What it is: a screen lock for the dashboard page, so nobody at your desk opens your lessons
there. What it is not: encryption. The lesson files stay plain Markdown in the vault (Obsidian
and the Note graph show them), and anyone logged in as you can delete this file to reset the
password. Forgot it? Delete the file and set a new one:
    rm ~/.local/share/taskbar/lessons-lock.json

Test override: LESSONS_LOCK = the store's path (XDG_DATA_HOME is already the real data dir).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import tempfile
from pathlib import Path

ITERATIONS = 600_000
MIN_LENGTH = 4


def store() -> Path:
    env = os.environ.get("LESSONS_LOCK")
    if env:
        return Path(env)
    data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    return Path(data) / "taskbar" / "lessons-lock.json"


def is_set() -> bool:
    return _read() is not None


def _read() -> dict | None:
    try:
        d = json.loads(store().read_text(encoding="utf-8"))
        if isinstance(d, dict) and {"salt", "hash", "iterations"} <= d.keys():
            return d
    except (OSError, ValueError):
        pass
    return None


def _derive(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def set_password(password: str) -> None:
    """Set (or replace) the password. Slow on purpose (~0.5 s): call it off the GTK thread."""
    if len(password) < MIN_LENGTH:
        raise ValueError(f"at least {MIN_LENGTH} characters")
    salt = secrets.token_bytes(16)
    data = {"salt": base64.b64encode(salt).decode(), "iterations": ITERATIONS,
            "hash": base64.b64encode(_derive(password, salt, ITERATIONS)).decode()}
    path = store()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".lessons-lock.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def check(password: str) -> bool:
    """True if it matches. Slow on purpose (~0.5 s): call it off the GTK thread."""
    d = _read()
    if d is None:
        return False
    try:
        salt = base64.b64decode(d["salt"])
        want = base64.b64decode(d["hash"])
        got = _derive(password, salt, int(d["iterations"]))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)
