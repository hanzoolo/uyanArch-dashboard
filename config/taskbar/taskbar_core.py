"""Core task store for the Waybar TODO / task system.

One JSON file at ``$XDG_DATA_HOME/taskbar/tasks.json`` (user-owned, trivially
backed up). All writes are atomic (tmp file + ``os.replace``) under an flock, so
the CLI, the GUI and the Waybar exec never corrupt each other. Stdlib only.

Task model
----------
Two types under one system:

* ``assignment`` -- title, deadline
* ``todo``       -- title, deadline

Both types carry an optional *description*: free-form detail explaining what the
task actually is, stored as one plain-text string with a markdown-lite line
syntax (see ``parse_description``) so it stays hand-editable and diff-friendly
while still rendering as paragraphs, bullets and a real checklist.

Two independent state axes:

* **pending**  -- any task that is not completed
* **selected** -- the single task represented on Waybar (``store.data["selected"]``)

Timing is not this module's job
-------------------------------
The Pomodoro (pomodoro_core.py) is the one timer, and it runs on THESE tasks:
it keeps its state in ``data["pomodoro"]`` and counts completed sessions on a
task in ``task["pomodoros"]``. The per-assignment "focus session" countdown
this module used to own was retired (2026-09-11): two timers for one job.
Stores written before then still carry ``focus_seconds`` / ``cd_*`` fields on
each task; they are left in place and nothing reads them.

Deadline colour states (thresholds, documented once, here):

======  ===========================  =============================
state   meaning                      condition on time-to-deadline
======  ===========================  =============================
green   far from deadline            >= 3 days
blue    current / upcoming deadline  1-3 days
orange  deadline is close            < 24 hours
red     overdue                      <= 0
======  ===========================  =============================
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------- #
# damaged files: read as empty, never overwritten                              #
# --------------------------------------------------------------------------- #
class DamagedStore(RuntimeError):
    """A store file exists but can't be read as a JSON object. Writing would replace the
    user's data with an empty store, so every locked() save refuses instead."""


def read_store(path: Path) -> tuple[dict, bool]:
    """(data, damaged). A missing file is a fresh, empty store; a file that exists but
    can't be read or parsed (hand edit, disk error, power cut) is empty AND damaged.
    Shared by tasks.json, routine.json and notes.json."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        return {}, True
    return (data, False) if isinstance(data, dict) else ({}, True)


def refuse_damaged(path: Path) -> None:
    """Keep a copy of the damaged file beside it (once per distinct content) and raise."""
    try:
        raw = path.read_bytes()
        if not any(Path(c).read_bytes() == raw for c in path.parent.glob(path.name + ".damaged-*")):
            (path.parent / f"{path.name}.damaged-{datetime.now():%Y%m%d-%H%M%S}").write_bytes(raw)
    except OSError:
        pass
    raise DamagedStore(f"{path} can't be read; not saving over it. Fix or restore the file "
                       f"(a copy is kept as {path.name}.damaged-*).")


# --------------------------------------------------------------------------- #
# paths                                                                        #
# --------------------------------------------------------------------------- #
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "taskbar"
STORE = DATA_DIR / "tasks.json"
LOCK = DATA_DIR / ".lock"
EVENTS = DATA_DIR / "task-events.jsonl"     # add/complete/reopen/remove history (2026-11-25)

# --------------------------------------------------------------------------- #
# deadline thresholds  (see module docstring)                                  #
# --------------------------------------------------------------------------- #
CLOSE_HOURS = 24          # < this  -> orange
FAR_DAYS = 3              # >= this -> green ; between -> blue ; <= 0 -> red

STATE_COLOURS = {
    "green": "#22c55e",
    "blue": "#3b82f6",
    "orange": "#f59e0b",
    "red": "#ef4444",
    "none": "#8b8b8b",
}

WAYBAR_SIGNAL = 14        # pkill -RTMIN+14 waybar  -> refresh custom/todo

ISO = "%Y-%m-%dT%H:%M:%S"


# --------------------------------------------------------------------------- #
# small helpers                                                                #
# --------------------------------------------------------------------------- #
def now() -> datetime:
    return datetime.now().replace(microsecond=0)


def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, ISO)
    except ValueError:
        # tolerate "YYYY-MM-DD HH:MM"
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
    return None


def fmt_dt(d: datetime | None) -> str | None:
    return d.strftime(ISO) if d else None


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"


def notify(summary: str, body: str = "", urgency: str = "normal",
           tag: str = "taskbar") -> None:
    try:
        subprocess.run(
            ["notify-send", "-a", "Tasks", "-u", urgency,
             "-h", f"string:x-canonical-private-synchronous:{tag}",
             summary, body],
            check=False, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def refresh_waybar() -> None:
    try:
        subprocess.run(["pkill", f"-RTMIN+{WAYBAR_SIGNAL}", "waybar"],
                       check=False, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def humanise(seconds: float, *, short: bool = False) -> str:
    """`seconds` -> "2d 3h" / "4h 10m" / "12m". Never negative."""
    s = max(0, int(seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    if d:
        return f"{d}d" if (short or d >= 3) else f"{d}d {h}h"
    if h:
        return f"{h}h" if (short or h >= 6) else f"{h}h {m}m"
    return f"{m}m"


def clock(seconds: float) -> str:
    """`seconds` -> "M:SS" or "H:MM:SS"."""
    s = max(0, int(round(seconds)))
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# --------------------------------------------------------------------------- #
# structured description                                                       #
# --------------------------------------------------------------------------- #
# Stored as ONE plain-text string, one block per line:
#
#   "- [ ] step" / "- [x] step"   -> checklist item (a smaller step of the task)
#   "- point"    / "* point"      -> bullet
#   empty line                    -> blank spacer
#   anything else                 -> paragraph text
#
# Rendering (GUI rows, tooltips) parses it; editing writes it back verbatim, so
# nothing the user typed is ever lost to a lossy round-trip.

# nf-fa-check-square-o / nf-fa-square-o, as escapes so the glyphs survive
# every editor and pipeline that touches this file
CHECK_MARKS = {True: "\uf046", False: "\uf096"}

CHECK_RE = re.compile(r"^(\s*)[-*]\s*\[([ xX])\]\s?(.*)$")
BULLET_RE = re.compile(r"^(\s*)[-*]\s+(.*)$")


def parse_description(text: str | None) -> list[dict]:
    """`text` -> ordered blocks ``{kind, text, done?, line}``.

    ``kind`` is one of ``text`` / ``bullet`` / ``check`` / ``blank``; ``line``
    is the 0-based source line, so a caller can edit one block in place.
    """
    blocks: list[dict] = []
    for i, raw in enumerate((text or "").splitlines()):
        m = CHECK_RE.match(raw)
        if m:
            blocks.append({"kind": "check", "text": m.group(3).strip(),
                           "done": m.group(2).lower() == "x", "line": i})
            continue
        m = BULLET_RE.match(raw)
        if m:
            blocks.append({"kind": "bullet", "text": m.group(2).strip(),
                           "line": i})
            continue
        if raw.strip():
            blocks.append({"kind": "text", "text": raw.rstrip(), "line": i})
        else:
            blocks.append({"kind": "blank", "text": "", "line": i})
    return blocks


def checklist_stats(text: str | None) -> tuple[int, int]:
    """(done, total) over the checklist items in a description."""
    items = [b for b in parse_description(text) if b["kind"] == "check"]
    return sum(1 for b in items if b["done"]), len(items)


def toggle_check_text(text: str | None, n: int, value: bool | None = None) -> str:
    """Flip (or set) the n-th checklist item, 0-based. Returns the new text."""
    lines = (text or "").splitlines()
    seen = -1
    for i, raw in enumerate(lines):
        m = CHECK_RE.match(raw)
        if not m:
            continue
        seen += 1
        if seen != n:
            continue
        done = m.group(2).lower() == "x"
        mark = "[x]" if (not done if value is None else bool(value)) else "[ ]"
        lines[i] = f"{m.group(1)}- {mark} {m.group(3).strip()}"
        break
    return "\n".join(lines)


# -- line editing (shared by the manager editor and the popover editor) ---- #
LINE_PREFIX = {"text": "", "bullet": "- ", "check": "- [ ] "}


def bare_line(line: str) -> tuple[str, bool]:
    """Strip any list prefix -> (text, was_a_ticked_item)."""
    m = CHECK_RE.match(line)
    if m:
        return m.group(3).strip(), m.group(2).lower() == "x"
    m = BULLET_RE.match(line)
    if m:
        return m.group(2).strip(), False
    return line.strip(), False


def set_line_kind(text: str, first: int, last: int, kind: str) -> str:
    """Convert source lines `first`..`last` to ``text`` / ``bullet`` / ``check``.

    Converting a line that is already ticked keeps it ticked, so re-typing a
    finished step never silently un-does it.
    """
    lines = (text or "").split("\n")
    last = min(last, len(lines) - 1)
    for i in range(max(0, first), last + 1):
        body, was_done = bare_line(lines[i])
        if kind == "check":
            lines[i] = f"- [{'x' if was_done else ' '}] {body}"
        else:
            lines[i] = LINE_PREFIX[kind] + body
    return "\n".join(lines)


def list_continuation(line: str) -> tuple[str, str] | None:
    """For Enter-at-end-of-line: ``(prefix, body)`` if `line` is a list item.

    ``prefix`` is what the next item starts with, ``body`` is the current
    item's text -- empty body means "the list ends here".  ``None`` for a plain
    paragraph, which just takes an ordinary newline.
    """
    m = CHECK_RE.match(line)
    if m:
        return "- [ ] ", m.group(3).strip()
    m = BULLET_RE.match(line)
    if m:
        return "- ", m.group(2).strip()
    return None


def description_gist(text: str | None, limit: int = 2) -> list[str]:
    """First few non-blank lines, as plain strings — for tooltips."""
    out = []
    for b in parse_description(text):
        if b["kind"] == "blank" or not b["text"]:
            continue
        if b["kind"] == "bullet":
            out.append(f"• {b['text']}")
        elif b["kind"] == "check":
            out.append(f"{CHECK_MARKS[b['done']]} {b['text']}")
        else:
            out.append(b["text"])
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- #
# deadline state                                                               #
# --------------------------------------------------------------------------- #
def deadline_state(deadline: datetime | None, ref: datetime | None = None) -> str:
    if deadline is None:
        return "none"
    ref = ref or now()
    secs = (deadline - ref).total_seconds()
    if secs <= 0:
        return "red"
    if secs < CLOSE_HOURS * 3600:
        return "orange"
    if secs < FAR_DAYS * 86400:
        return "blue"
    return "green"


def deadline_rel(deadline: datetime | None, ref: datetime | None = None) -> str:
    if deadline is None:
        return "no deadline"
    ref = ref or now()
    secs = (deadline - ref).total_seconds()
    if secs <= 0:
        return f"overdue {humanise(-secs)}"
    return f"{humanise(secs)} left"


# --------------------------------------------------------------------------- #
# store                                                                        #
# --------------------------------------------------------------------------- #
_DEFAULT = {"version": 2, "selected": None, "tasks": []}


class Store:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.data = _DEFAULT.copy()
        self.data["tasks"] = []
        self._load()

    # -- persistence ----------------------------------------------------- #
    def _load(self) -> None:
        self.__dict__.pop("_events", None)      # a reload drops events of an unsaved change
        self.data, self.damaged = read_store(STORE)
        if not isinstance(self.data.get("tasks"), list):
            self.data["tasks"] = []
        self.data.setdefault("version", 1)
        self.data.setdefault("selected", None)
        self.data.setdefault("tasks", [])
        self._migrate()

    def _migrate(self) -> None:
        """Forward-compatible field defaults (v1 stores have no description)."""
        for t in self.data["tasks"]:
            t.setdefault("description", "")
        self.data["version"] = 2

    def save(self) -> None:
        tmp = STORE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        os.replace(tmp, STORE)
        self._log_events()

    def _event(self, ev: str, t: dict) -> None:
        """Queue a line for task-events.jsonl; written once the store is saved."""
        self.__dict__.setdefault("_events", []).append(
            {"ts": fmt_dt(now()), "ev": ev, "id": t["id"], "type": t.get("type")})

    def _log_events(self) -> None:
        """Append queued events (add / complete / reopen / remove) to task-events.jsonl, the
        history the dashboard's Tasks stats read (removed tasks leave the store, 2026-11-25).
        A failure here never fails the task action that was already saved."""
        events = self.__dict__.pop("_events", None)
        if not events:
            return
        try:
            with open(EVENTS, "a", encoding="utf-8") as fh:
                for e in events:
                    fh.write(json.dumps(e, separators=(",", ":")) + "\n")
        except OSError:
            pass

    @contextmanager
    def locked(self):
        """Reload under an flock, yield, save, refresh Waybar."""
        import fcntl

        LOCK.touch(exist_ok=True)
        with open(LOCK, "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self._load()
            try:
                if self.damaged:
                    refuse_damaged(STORE)
                yield self
                self.save()
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        refresh_waybar()

    # -- lookups ------------------------------------------------------- #
    def rid(self, tid: str | None) -> str | None:
        """Resolve the alias 'selected' to the real task id."""
        return self.data["selected"] if tid == "selected" else tid

    def get(self, tid: str | None) -> dict | None:
        tid = self.rid(tid)
        if tid in (None, "", "none"):
            return None
        return next((t for t in self.data["tasks"] if t["id"] == tid), None)

    def pending(self) -> list[dict]:
        out = [t for t in self.data["tasks"] if not t["completed_at"]]
        out.sort(key=lambda t: (parse_dt(t["deadline"]) or datetime.max,
                                t["created_at"]))
        return out

    def all_sorted(self) -> list[dict]:
        done = [t for t in self.data["tasks"] if t["completed_at"]]
        done.sort(key=lambda t: t["completed_at"], reverse=True)
        return self.pending() + done

    def selected(self) -> dict | None:
        t = self.get("selected")
        if t and t["completed_at"]:            # never keep a done task selected
            self.data["selected"] = None
            return None
        return t

    # -- mutation ---------------------------------------------------- #
    def add(self, ttype: str, title: str, deadline: datetime | None,
            description: str = "") -> dict:
        if ttype not in ("assignment", "todo"):
            raise ValueError("type must be assignment or todo")
        task = {
            "id": uuid.uuid4().hex[:12],
            "type": ttype,
            "title": title.strip(),
            "description": (description or "").strip("\n"),
            "deadline": fmt_dt(deadline),
            "created_at": fmt_dt(now()),
            "completed_at": None,
            "notified": {"boot": None, "deadline": []},
        }
        self.data["tasks"].append(task)
        self._event("add", task)
        return task

    def edit(self, tid: str, *, title: str | None = None,
             deadline: datetime | None = ...,
             description: str | None = None,
             ) -> dict:
        t = self._need(tid); tid = t["id"]
        if title is not None:
            t["title"] = title.strip()
        if description is not None:
            t["description"] = description.strip("\n")
        if deadline is not ...:
            new = fmt_dt(deadline)
            if new != t["deadline"]:
                t["deadline"] = new
                t["notified"]["deadline"] = []      # re-arm escalation alerts
        return t

    def toggle_check(self, tid: str, n: int, value: bool | None = None) -> dict:
        """Flip the n-th checklist item of a task's description (0-based)."""
        t = self._need(tid)
        t["description"] = toggle_check_text(t.get("description", ""), n, value)
        return t

    def remove(self, tid: str) -> None:
        t = self._need(tid); tid = t["id"]
        self.data["tasks"].remove(t)
        self._event("remove", t)
        if self.data["selected"] == tid:
            self.data["selected"] = None

    def complete(self, tid: str) -> dict:
        t = self._need(tid); tid = t["id"]
        t["completed_at"] = fmt_dt(now())
        self._event("complete", t)
        if self.data["selected"] == tid:
            self.data["selected"] = None
        return t

    def reopen(self, tid: str) -> dict:
        t = self._need(tid); tid = t["id"]
        t["completed_at"] = None
        self._event("reopen", t)
        return t

    def select(self, tid: str | None) -> None:
        if tid in (None, "none"):
            self.data["selected"] = None
            return
        tid = self._need_id(tid)
        self.data["selected"] = tid

    def cycle_selection(self, step: int = 1) -> dict | None:
        order = self.pending()
        if not order:
            self.data["selected"] = None
            return None
        cur = self.data["selected"]
        idx = next((i for i, t in enumerate(order) if t["id"] == cur), -1)
        nxt = order[(idx + step) % len(order)]
        self.data["selected"] = nxt["id"]
        return nxt

    # -- periodic maintenance (called by the systemd timer) --------- #
    def tick(self) -> None:
        """Session-start notifications + deadline escalation.

        Idempotent: safe to run every minute. Never notifies for completed or
        deleted tasks (they are filtered / gone), and never repeats a given
        alert for a given task within a login session.
        """
        new_session = self._claim_session()
        for t in self.data["tasks"]:
            if t["completed_at"]:
                continue
            dl = parse_dt(t["deadline"])
            n = t.setdefault("notified", {"boot": None, "deadline": []})

            # -- once per login session: remind the task still exists --- #
            if new_session:
                label = "Assignment" if t["type"] == "assignment" else "TODO"
                notify(f"{label}: {t['title']}",
                       deadline_rel(dl) + (f"  ·  due {dl:%a %d %b %I:%M %p}" if dl else ""),
                       urgency="critical" if deadline_state(dl) == "red" else "normal",
                       tag=f"taskbar-boot-{t['id']}")

            # -- deadline crossed into orange / red -------------------- #
            st = deadline_state(dl)
            if st in ("orange", "red") and st not in n["deadline"]:
                n["deadline"].append(st)
                msg = ("is overdue" if st == "red"
                       else f"due in {humanise((dl - now()).total_seconds())}")
                notify(f"{t['title']} {msg}",
                       f"due {dl:%a %d %b %I:%M %p}" if dl else "",
                       urgency="critical" if st == "red" else "normal",
                       tag=f"taskbar-dl-{t['id']}")

    @staticmethod
    def _claim_session() -> bool:
        """True once per login session (marker in the runtime dir, wiped on
        logout for non-lingering users). Falls back to a per-boot marker."""
        rt = os.environ.get("XDG_RUNTIME_DIR")
        marker = Path(rt) / "taskbar.session" if rt else DATA_DIR / f".session-{boot_id()}"
        if marker.exists():
            return False
        try:
            marker.write_text(boot_id())
        except OSError:
            return False
        return True

    # -- internal ---------------------------------------------------- #
    def _need(self, tid: str) -> dict:
        t = self.get(tid)
        if t is None:
            raise KeyError(f"no such task: {tid}")
        return t

    def _need_id(self, tid: str) -> str:
        return self._need(tid)["id"]
