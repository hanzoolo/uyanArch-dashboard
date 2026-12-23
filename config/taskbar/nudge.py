"""nudge -- the "No Pomodoro running" reminder (2026-11-28).

You sometimes work on a task without starting the Pomodoro. This module sends a gentle reminder,
and it is built so that it doesn't nag and doesn't become a crutch:

* **Only time at the keyboard counts.** You count as present unless the screen is locked
  (`pidof hyprlock`) or hypridle's 5-minute listener has marked you away (``$XDG_RUNTIME_DIR/taskbar-away``,
  touched on timeout, removed on resume). Stepping away starts a new stretch.
* **Never during a Pomodoro or a break**, and only within the set hours (``remind_from`` ..
  ``remind_until``, minutes of the day). Do Not Disturb skips the nudge without counting it.
* **Capped:** the first nudge comes after ``remind_after``, then every ``remind_every``, at most
  ``MAX_PER_DAY`` a day. Right-clicking the notification snoozes it for an hour (``snooze``).
* **Reliance shows up in the stats.** Every start of work from a not-running timer is logged
  (``record_start``) as prompted (a reminder came in the last ``PROMPT_WINDOW``) or self-started, in
  ``nudge-log.jsonl``. The Focus stats show the two counts, so you can tell whether you still need it.

``check()`` runs once a minute from ``taskbar-tick.service`` (``pomoctl nudge``). State that only
matters for this login is kept in ``$XDG_RUNTIME_DIR/taskbar-nudge.json``, under its own flock. This
module never takes the task-store lock: ``record_start`` is called with that lock already held, so
taking it again here could deadlock.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import taskbar_core as core  # noqa: E402

MAX_PER_DAY = 6
PROMPT_WINDOW = timedelta(minutes=30)   # a start this soon after a nudge counts as prompted
APP = "Pomodoro reminder"               # mako section [app-name="Pomodoro reminder"] binds the clicks
TAG = "pomodoro-nudge"                  # a repeat replaces the previous one instead of stacking


def _runtime() -> Path:
    rt = os.environ.get("XDG_RUNTIME_DIR")
    return Path(rt) if rt else core.DATA_DIR


def state_path() -> Path:
    return _runtime() / "taskbar-nudge.json"


def away_flag() -> Path:
    return _runtime() / "taskbar-away"


def log_path() -> Path:
    return core.DATA_DIR / "nudge-log.jsonl"


# --------------------------------------------------------------------------- #
# state                                                                        #
# --------------------------------------------------------------------------- #
def _blank(day: str) -> dict:
    return {"day": day, "count": 0, "since": None, "last": None, "snooze_until": None, "pending": None}


@contextmanager
def _locked():
    """The state under an exclusive flock; saved atomically on exit."""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            st = json.loads(path.read_text())
            if not isinstance(st, dict):
                raise ValueError
        except (OSError, ValueError):
            st = _blank(core.now().date().isoformat())
        yield st
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        os.replace(tmp, path)


def _t(s: str | None) -> datetime | None:
    return core.parse_dt(s) if s else None


# --------------------------------------------------------------------------- #
# conditions                                                                   #
# --------------------------------------------------------------------------- #
def in_hours(st: dict, t: datetime) -> bool:
    """Within remind_from .. remind_until (minutes of the day). from > until wraps past
    midnight; from == until means all day."""
    lo, hi, m = int(st["remind_from"]), int(st["remind_until"]), t.hour * 60 + t.minute
    if lo == hi:
        return True
    return lo <= m < hi if lo < hi else (m >= lo or m < hi)


def _run(cmd: list[str]) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def present() -> bool:
    """At the keyboard: not locked, and hypridle hasn't marked us away."""
    if away_flag().exists():
        return False
    r = _run(["pidof", "hyprlock"])
    return not (r and r.returncode == 0)


def dnd() -> bool:
    r = _run(["makoctl", "mode"])
    return bool(r and r.returncode == 0 and "do-not-disturb" in r.stdout)


def hm12(minutes: int) -> str:
    h, m = divmod(int(minutes) % (24 * 60), 60)
    return f"{h % 12 or 12}{f':{m:02d}' if m else ''} {'AM' if h < 12 else 'PM'}"


# --------------------------------------------------------------------------- #
# the check                                                                    #
# --------------------------------------------------------------------------- #
def check() -> str:
    """Once a minute. Returns what happened (for `pomoctl nudge -v` and the tests)."""
    import pomodoro_core as pomo            # lazy: pomodoro_core imports this module too
    s = core.Store()
    p, st = pomo.record(s), pomo.settings(s)
    t = core.now()
    with _locked() as n:
        if n.get("day") != t.date().isoformat():
            n.update(_blank(t.date().isoformat()), pending=n.get("pending"))
        focusing = p["active"] and (p["cd_state"] == "running" or p["phase"] != "work")
        if not st.get("remind", True):
            n["since"] = None
            return "off"
        if focusing:
            n["since"] = None
            return "running" if p["cd_state"] == "running" else "break"
        if not in_hours(st, t):
            n["since"] = None
            return "outside hours"
        if not present():
            n["since"] = None
            return "away"
        since = _t(n.get("since"))
        if since is None:
            n["since"] = core.fmt_dt(t)
            return "stretch started"
        snooze = _t(n.get("snooze_until"))
        if snooze and t < snooze:
            return "snoozed"
        last = _t(n.get("last"))
        nudged_this_stretch = last is not None and last >= since
        due = (t - since >= timedelta(seconds=int(st["remind_after"])) if not nudged_this_stretch
               else t - last >= timedelta(seconds=int(st["remind_every"])))
        if not due:
            return "waiting"
        if n["count"] >= MAX_PER_DAY:
            return "daily cap"
        if dnd():
            return "do not disturb"
        mins = int((t - since).total_seconds() // 60)
        _notify("No Pomodoro running",
                f"{mins} min at the keyboard without one.\n"
                "Click: pick a task  ·  Right-click: not now (1 h)")
        n["last"] = n["pending"] = core.fmt_dt(t)
        n["count"] += 1
        return "sent"


def _notify(summary: str, body: str) -> None:
    _run(["notify-send", "-a", APP, "-t", "15000",
          "-h", f"string:x-canonical-private-synchronous:{TAG}", summary, body])


def snooze(minutes: int = 60) -> None:
    with _locked() as n:
        n["snooze_until"] = core.fmt_dt(core.now() + timedelta(minutes=minutes))


# --------------------------------------------------------------------------- #
# reliance                                                                     #
# --------------------------------------------------------------------------- #
def record_start() -> None:
    """Work went from not running to running, by your hand (start / resume). Logged as
    prompted when a nudge came within PROMPT_WINDOW; that nudge is then used up."""
    t = core.now()
    with _locked() as n:
        nudged = _t(n.get("pending"))
        prompted = nudged is not None and t - nudged <= PROMPT_WINDOW
        n["pending"] = None
        n["since"] = None
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps({"at": core.fmt_dt(t), "prompted": prompted}) + "\n")


def starts(days: list[str]) -> tuple[int, int]:
    """(self-started, after a reminder) over these ISO dates."""
    want, own, prompted = set(days), 0, 0
    try:
        lines = log_path().read_text().splitlines()
    except OSError:
        return 0, 0
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if str(e.get("at", ""))[:10] in want:
            if e.get("prompted"):
                prompted += 1
            else:
                own += 1
    return own, prompted
