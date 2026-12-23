#!/usr/bin/env python3
"""Dashboard notes -- quick reminders, bullets or check items, kept on their own.

One file, ``notes.json`` next to tasks.json, with its own lock. Nothing else reads or
writes it; it never touches tasks, the routine or the Pomodoro.

    {"version": 1,
     "notes": [{"id": "...", "text": "...", "kind": "bullet" | "check",
                "done": false, "added": "2026-11-08"}]}     # oldest first
"""
from __future__ import annotations

import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from taskbar_core import read_store, refuse_damaged   # a damaged file is never saved over

DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "taskbar"
STORE = DATA_DIR / "notes.json"
LOCK = DATA_DIR / ".notes.lock"
MAX_TEXT = 200
KINDS = ("bullet", "check")


def parse(text: str, kind: str) -> tuple[str, str]:
    """A typed ``[] `` / ``[ ] `` / ``- `` prefix picks the kind; the rest is the text."""
    t = " ".join(text.split())
    for prefix, k in (("[] ", "check"), ("[ ] ", "check"), ("- ", "bullet"), ("* ", "bullet")):
        if t.startswith(prefix):
            return t[len(prefix):].strip(), k
    return t, kind if kind in KINDS else "bullet"


class Notes:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.data: dict = {}
        self._load()

    def _load(self) -> None:
        self.data, self.damaged = read_store(STORE)
        self.data.setdefault("version", 1)
        if not isinstance(self.data.get("notes"), list):
            self.data["notes"] = []

    def reload(self) -> None:
        self._load()

    def _save(self) -> None:
        tmp = STORE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        os.replace(tmp, STORE)

    @contextmanager
    def locked(self):
        """Reload under a flock, yield, save."""
        LOCK.touch(exist_ok=True)
        with open(LOCK, "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self._load()
            try:
                if self.damaged:
                    refuse_damaged(STORE)
                yield self
                self._save()
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    @property
    def notes(self) -> list[dict]:
        return self.data["notes"]

    # -- changing (call inside ``with n.locked():``) ----------------------- #
    def add(self, text: str, kind: str = "bullet") -> dict | None:
        text, kind = parse(text, kind)
        text = text[:MAX_TEXT]
        if not text:
            return None
        note = {"id": uuid.uuid4().hex[:12], "text": text, "kind": kind, "done": False,
                "added": date.today().isoformat()}
        self.notes.append(note)
        return note

    def toggle(self, nid: str, value: bool | None = None) -> None:
        for n in self.notes:
            if n["id"] == nid and n.get("kind") == "check":
                n["done"] = (not n.get("done")) if value is None else bool(value)

    # Removals return what they took as [(index, note)], so the caller can undo them.
    def _remove(self, gone) -> list[tuple[int, dict]]:
        taken = [(i, n) for i, n in enumerate(self.notes) if gone(n)]
        self.data["notes"] = [n for n in self.notes if not gone(n)]
        return taken

    def delete(self, nid: str) -> list[tuple[int, dict]]:
        return self._remove(lambda n: n["id"] == nid)

    def clear_done(self) -> list[tuple[int, dict]]:
        return self._remove(lambda n: n.get("kind") == "check" and n.get("done"))

    def clear_all(self) -> list[tuple[int, dict]]:
        return self._remove(lambda n: True)

    def restore(self, taken: list[tuple[int, dict]]) -> None:
        """Undo a removal: each note back at its old index (ascending, so earlier ones land
        first). Notes added since stay; an id already present is skipped."""
        have = {n["id"] for n in self.notes}
        for i, note in sorted(taken, key=lambda t: t[0]):
            if note.get("id") not in have:
                self.notes.insert(min(i, len(self.notes)), note)
                have.add(note["id"])


def as_text(notes: list[dict]) -> str:
    """Plain text for the clipboard: one note per line, no bullet or check markers."""
    return "\n".join(n["text"] for n in notes)
