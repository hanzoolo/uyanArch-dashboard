"""Pomodoro -- the model: THE timer, its settings, its focus log and stats.

Part of the task system (same directory, same store): the Tasks window
(gui.py) shows the timer strip above the task list and a STATS tab, and the
Waybar `custom/pomodoro` capsule streams from `pomoctl`. The Pomodoro only
*selects* tasks; creating, editing, completing and deleting stay with the rest
of the task system.

One timer
---------
The Pomodoro is the only timer (the old per-assignment focus countdown was
retired 2026-09-11). A task keeps its Pomodoro history: ``pomodoros`` =
completed work sessions on it.

The record (``tasks.json`` -> ``"pomodoro"``) is timer state, not tasks::

    active, phase (work|short|long), task (TODO id), cd_* (the clock),
    seg_base / seg_task / seg_title (the current work segment, see below),
    done_in_set, settings {work, short, long, long_every, goal, show_countdown}

It is written only inside ``Store.locked()``; every task-system writer reloads
under the same flock before saving, so it passes through untouched.

Settings
--------
Durations (seconds) for work / short break / long break, how many completed
work sessions earn a long break, the daily focus goal, and whether the bar
shows the work countdown. A change applies from the next phase -- the running
one keeps the length it started with.

Focus log -- "time actually worked"
-----------------------------------
``pomodoro-log.jsonl`` next to tasks.json, append-only, one line per ended
*work segment*::

    {"start": ISO, "seconds": int, "task": id|null, "title": str|null,
     "done": bool}

A segment starts when a work phase starts (``seg_base`` = the remaining time
then) and ends when the phase completes (``done: true``), or is skipped,
stopped, reset or switched to another task (``done: false``). Its length is
``seg_base - remaining``: the clock only runs down while it is running, so
pauses never count. The task is the one selected when the segment began
(``seg_task`` / ``seg_title``), so completing or deleting it mid-session still
credits it. Days are bucketed by ``start``. The log is analytics history, not
a task store, and keeps the frequently rewritten tasks.json small.

Streak: consecutive days whose focus time reached the goal. Today counts once
it is reached; until then the streak runs through yesterday and is still
alive.

Cycle: work -> short -> ... -> long after every ``long_every`` completed work
sessions. A finished phase rolls straight on (with a notification); a skipped
work session is not counted. Phase changes are applied lazily by whoever reads
the timer once it ran out (``sync``) -- the Waybar stream within ~1 s, or the
window -- re-checked under the lock. After a suspend it advances ONE phase,
starting now.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dashboard_config  # noqa: E402  (stdlib only: the routine auto-tick threshold)
import routine_core  # noqa: E402
import taskbar_core as core  # noqa: E402
from taskbar_core import Store, now, parse_dt, fmt_dt  # noqa: E402,F401  (Store re-exported)

LOG = core.DATA_DIR / "pomodoro-log.jsonl"
MIN_SEGMENT = 10            # seconds; shorter segments (start + instant skip) are noise

DEFAULT_SETTINGS = {
    "work": 25 * 60,
    "short": 5 * 60,
    "long": 15 * 60,
    "long_every": 4,        # completed work sessions per long break
    "goal": 2 * 3600,       # daily focus goal, seconds
    "show_countdown": False,  # bar: "24:32" instead of "WORK"
    # "No Pomodoro running" reminder (nudge.py, 2026-11-28)
    "remind": True,
    "remind_after": 10 * 60,    # at the keyboard this long without a Pomodoro -> first nudge
    "remind_every": 30 * 60,    # then again this often
    "remind_from": 8 * 60,      # quiet outside these hours: minutes of the day, 8 AM ...
    "remind_until": 22 * 60,    # ... to 10 PM
}
BOOL_SETTINGS = ("show_countdown", "remind")
LIMITS = {                  # (min, max) accepted by set_settings
    "work": (60, 500 * 60), "short": (60, 60 * 60), "long": (60, 90 * 60),
    "long_every": (1, 12), "goal": (0, 16 * 3600),
    "remind_after": (5 * 60, 60 * 60), "remind_every": (10 * 60, 120 * 60),
    "remind_from": (0, 24 * 60), "remind_until": (0, 24 * 60),
}
PHASE_LABEL = {"work": "Work", "short": "Short break", "long": "Long break"}


def _default() -> dict:
    return {
        "active": False,        # False = no Pomodoro, capsule hidden
        "phase": "work",        # work | short | long
        "task": None,           # id of the task (TODO or Assignment) the Pomodoro is for
        "routine": None,        # ... or of the Daily Routine item (never both)
        "cd_state": "idle",     # the clock: idle | running | paused
        "cd_duration": DEFAULT_SETTINGS["work"],
        "cd_remaining": DEFAULT_SETTINGS["work"],
        "cd_ends_at": None,     # ISO local while running
        "seg_base": None,       # remaining when the current work segment began
        "seg_task": None,       # ... and the task it began on
        "seg_title": None,
        "seg_routine": None,
        "done_in_set": 0,       # completed work sessions toward the long break
        "timed": None,          # routine id whose own length this work clock is running
        "autoticked": None,     # "YYYY-MM-DD:<routine id>": auto-ticked once today, never again
    }


def mmss(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60:02d}:{s % 60:02d}"


def hm(seconds: float) -> str:
    """1h 05m / 45m / 0m -- for analytics."""
    m = int(round(max(0, seconds) / 60))
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def today() -> str:
    return now().date().isoformat()


def notify(summary: str, body: str = "") -> None:
    try:
        subprocess.run(
            ["notify-send", "-a", "Pomodoro",
             "-h", "string:x-canonical-private-synchronous:pomodoro",
             summary, body],
            check=False, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


# --------------------------------------------------------------------------- #
# reading                                                                      #
# --------------------------------------------------------------------------- #
def record(s: Store) -> dict:
    """The Pomodoro record in the store (defaults in memory if absent)."""
    p = s.data.get("pomodoro")
    if not isinstance(p, dict):
        p = s.data["pomodoro"] = _default()
    for k, v in _default().items():
        p.setdefault(k, v)
    st = p.setdefault("settings", {})
    if "show_countdown" in p:               # pre-settings records kept it at top level
        st.setdefault("show_countdown", bool(p.pop("show_countdown")))
    for k, v in DEFAULT_SETTINGS.items():
        st.setdefault(k, v)
    for stale in ("bound", "today", "today_count"):   # earlier designs
        p.pop(stale, None)
    return p


def settings(s: Store) -> dict:
    return record(s)["settings"]


def tasks(s: Store) -> list[dict]:
    """The tasks the Pomodoro can run for: the task system's pending ones."""
    return s.pending()


def task(s: Store, p: dict | None = None) -> dict | None:
    """The selected task -- None if unset, deleted or completed."""
    p = p or record(s)
    t = s.get(p["task"]) if p["task"] else None
    return t if t and not t["completed_at"] else None


def routine_item(p: dict | None = None, s: Store | None = None) -> dict | None:
    """The selected Daily Routine item -- None if unset, deleted or paused. It is
    only looked up in routine.json; nothing about it is copied into the task store."""
    p = p or record(s)
    if not p.get("routine"):
        return None
    it = routine_core.Routine().item(p["routine"])
    return it if it and it.get("enabled") is not False else None


def remaining(p: dict) -> int:
    if p["cd_state"] == "running":
        end = parse_dt(p["cd_ends_at"])
        return max(0, int((end - now()).total_seconds())) if end else 0
    return int(p["cd_remaining"])


def view(s: Store) -> dict:
    """Everything the capsule, the timer strip and the TODO views display."""
    p = record(s)
    st = p["settings"]
    rem = remaining(p)
    dur = int(p["cd_duration"] or st[p["phase"]])
    state = p["cd_state"] if p["active"] else "idle"
    if p["active"] and state == "idle":
        state = "paused"
    t = task(s, p)
    r = routine_item(p) if t is None else None
    if not p["active"]:                     # idle: show what Start would run
        rem = dur = (routine_target(r["id"]) if r else None) or st["work"]
    return {
        "timed": p.get("timed") if p["active"] else None,
        "routine": {"id": r["id"], "title": r["title"]} if r else None,
        "active": p["active"],
        "state": state,
        "phase": p["phase"],
        "label": PHASE_LABEL[p["phase"]],
        "remaining": rem,
        "duration": dur,
        "progress": min(1.0, max(0.0, 1 - rem / dur)) if dur else 0.0,
        "due": (p["active"] and state == "running" and rem <= 0) or rebooted(p) or _autotick_due(p),
        "phase_due": (p["active"] and state == "running" and rem <= 0) or rebooted(p),
        "fresh": state != "running" and rem >= dur,     # nothing elapsed
        "task": t,
        "sessions": int(t.get("pomodoros") or 0) if t else 0,
        "set_done": p["done_in_set"],
        "set_size": st["long_every"],
        "show_countdown": bool(st["show_countdown"]),
        "settings": dict(st),
    }


# --------------------------------------------------------------------------- #
# focus log + stats                                                            #
# --------------------------------------------------------------------------- #
_log_cache: tuple = (None, [])


def load_log() -> list[dict]:
    """All logged segments (cached by the file's mtime)."""
    global _log_cache
    try:
        m = LOG.stat().st_mtime_ns
    except OSError:
        return []
    if _log_cache[0] == m:
        return _log_cache[1]
    out = []
    with open(LOG, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
                if parse_dt(e.get("start")) and int(e.get("seconds", 0)) > 0:
                    out.append(e)
            except (ValueError, TypeError):
                continue            # a damaged line never takes the stats down
    _log_cache = (m, out)
    return out


def daily_totals(entries: list[dict] | None = None) -> dict[str, dict]:
    """{"YYYY-MM-DD": {"seconds": n, "done": completed sessions}}."""
    out: dict[str, dict] = {}
    for e in entries if entries is not None else load_log():
        d = e["start"][:10]
        day = out.setdefault(d, {"seconds": 0, "done": 0})
        day["seconds"] += int(e["seconds"])
        day["done"] += 1 if e.get("done") else 0
    return out


def series(totals: dict, days: int, end: date | None = None) -> list[tuple[date, int]]:
    """The last `days` days (oldest first) with their focus seconds."""
    end = end or now().date()
    return [(end - timedelta(days=i),
             totals.get((end - timedelta(days=i)).isoformat(), {}).get("seconds", 0))
            for i in range(days - 1, -1, -1)]


def streak(totals: dict, goal: int, ref: date | None = None) -> tuple[int, int]:
    """(current, best) runs of consecutive days with >= goal focus seconds."""
    ref = ref or now().date()
    if goal <= 0:
        return 0, 0
    met = {date.fromisoformat(d) for d, v in totals.items() if v["seconds"] >= goal}
    d = ref if ref in met else ref - timedelta(days=1)   # today may still come
    cur = 0
    while d in met:
        cur += 1
        d -= timedelta(days=1)
    best = run = 0
    prev = None
    for d in sorted(met):
        run = run + 1 if prev and d - prev == timedelta(days=1) else 1
        best = max(best, run)
        prev = d
    return cur, max(best, cur)


def by_task(entries: list[dict] | None = None, days: int = 7) -> list[tuple[str, int]]:
    """[(title, seconds)] over the last `days` days, largest first."""
    since = (now().date() - timedelta(days=days - 1)).isoformat()
    acc: dict[str, int] = {}
    for e in entries if entries is not None else load_log():
        if e["start"][:10] >= since:
            key = e.get("title") or "No task"
            acc[key] = acc.get(key, 0) + int(e["seconds"])
    return sorted(acc.items(), key=lambda kv: kv[1], reverse=True)


def summary(s: Store | None = None, settings_: dict | None = None) -> dict:
    """The headline numbers: today, goal, streak, week, 30-day average."""
    st = settings_ or (settings(s) if s is not None else dict(DEFAULT_SETTINGS))
    entries = load_log()
    totals = daily_totals(entries)
    ref = now().date()
    t = totals.get(ref.isoformat(), {"seconds": 0, "done": 0})
    cur, best = streak(totals, st["goal"], ref)
    monday = ref - timedelta(days=ref.weekday())
    week = sum(v["seconds"] for d, v in totals.items() if d >= monday.isoformat())
    first = min((date.fromisoformat(d) for d in totals), default=ref)
    span = max(1, min(30, (ref - first).days + 1))   # don't average over days before any use
    last30 = sum(sec for _d, sec in series(totals, span, ref))
    return {
        "today_seconds": t["seconds"], "today_done": t["done"], "goal": st["goal"],
        "streak": cur, "best": best, "week_seconds": week,
        "avg_seconds": last30 / span, "avg_span": span,
    }


def _log_segment(s: Store, p: dict, *, done: bool, end: datetime | None = None) -> None:
    """Close the current work segment into the log and start a new one."""
    if p["phase"] != "work" or not p["active"] or p.get("seg_base") is None:
        return
    rem = remaining(p)
    worked = int(p["seg_base"]) - rem
    p["seg_base"] = rem
    if worked < MIN_SEGMENT:
        return
    entry = {"start": fmt_dt((end or now()) - timedelta(seconds=worked)), "seconds": worked,
             "task": p.get("seg_task"), "title": p.get("seg_title"), "done": bool(done)}
    if p.get("seg_routine"):
        entry["routine"] = p["seg_routine"]       # only routine segments carry the key
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _begin_segment(s: Store, p: dict) -> None:
    t = task(s, p)
    r = routine_item(p) if t is None else None
    p["seg_base"] = remaining(p)
    p["seg_task"] = t["id"] if t else None
    p["seg_routine"] = r["id"] if r else None
    p["seg_title"] = t["title"] if t else r["title"] if r else None


# --------------------------------------------------------------------------- #
# mutation -- call inside Store().locked()                                     #
# --------------------------------------------------------------------------- #
def _select(s: Store, tid: str | None, rid: str | None) -> None:
    """Point the Pomodoro at one existing item: a task (TODO or Assignment), a routine
    item, or none. Mid-work, the time so far is credited to the previous one first."""
    p = record(s)
    if tid not in (None, "", "none") and rid:
        raise ValueError("a Pomodoro runs on one item")
    new = None
    if tid not in (None, "", "none"):
        new = s.get(tid)
        if new is None:
            raise KeyError(f"no such task: {tid}")
        if new["completed_at"]:
            raise ValueError("task is completed")
    new_id = new["id"] if new else None
    if rid:
        item = routine_core.Routine().item(rid)
        if item is None:
            raise KeyError(f"no such routine item: {rid}")
        if item.get("enabled") is False:
            raise ValueError("routine item is paused")
    if new_id == p["task"] and (rid or None) == p.get("routine"):
        return
    working = p["active"] and p["phase"] == "work"
    if working:
        _log_segment(s, p, done=False)
    was_timed = p.get("timed")
    p["task"], p["routine"] = new_id, rid or None
    if working:
        # A timed routine item runs its own (remaining) length. Switching keeps the clock's
        # state (running/paused). Unselecting a timed item gives back a normal session that
        # does NOT run: paused at full length, so nothing counts until you press play.
        target = routine_target(rid) if rid else None
        if target or was_timed:
            _retime(p, target or int(p["settings"]["work"]))
            p["timed"] = rid if target else None
            if was_timed and not new_id and not rid:
                _hold(p, p["cd_duration"])
        _begin_segment(s, p)
    elif not p["active"]:
        p["timed"] = None


def _retime(p: dict, secs: int) -> None:
    p["cd_duration"] = secs
    (_run if p["cd_state"] == "running" else _hold)(p, secs)


def set_task(s: Store, tid: str | None) -> None:
    """Associate the Pomodoro with an existing task (or none). Mid-work, the
    time so far is credited to the previous task first."""
    _select(s, tid, None)


def set_routine(s: Store, rid: str | None) -> None:
    """Associate the Pomodoro with a Daily Routine item, by reference."""
    _select(s, None, rid)


def start_routine(s: Store, rid: str) -> None:
    """Like start(), on a routine item. Never ticks the item off."""
    set_routine(s, rid)
    p = record(s)
    if not p["active"]:
        p["active"] = True
        _enter(s, p, "work")
        _note_start()
    else:
        resume(s)


def focus_by_item(entries: list[dict] | None = None) -> dict[tuple[str, str], int]:
    """Focus seconds per item, from the log alone: {("task"|"routine", id): seconds}."""
    acc: dict[tuple[str, str], int] = {}
    for e in entries if entries is not None else load_log():
        key = (("routine", e["routine"]) if e.get("routine")
               else ("task", e["task"]) if e.get("task") else None)
        if key:
            acc[key] = acc.get(key, 0) + int(e["seconds"])
    return acc


def start(s: Store, tid: str | None = None) -> None:
    """Idle -> a fresh work session. Paused -> resume. Optionally retarget."""
    if tid is not None:
        set_task(s, tid)
    p = record(s)
    if not p["active"]:
        p["active"] = True
        _enter(s, p, "work")
        _note_start()
    else:
        resume(s)


def _note_start() -> None:
    """Work started by your hand: tell the reminder (nudge.py), which logs whether it
    prompted this. Never lets a reminder problem stop the timer."""
    try:
        import nudge
        nudge.record_start()
    except Exception:                       # noqa: BLE001 -- the timer matters more
        pass


def pause(s: Store) -> None:
    p = record(s)
    if p["active"] and p["cd_state"] == "running":
        _hold(p, remaining(p))


def resume(s: Store) -> None:
    p = record(s)
    if p["active"] and p["cd_state"] in ("paused", "idle"):
        rem = remaining(p)
        _run(p, rem if rem > 0 else p["cd_duration"])
        if p["phase"] == "work":
            _note_start()


def toggle(s: Store, *, selected: bool = False) -> None:
    """Running -> pause, paused -> resume, idle -> start. With ``selected``
    (the TODO capsule's right-click) an idle start runs on the task that is
    selected on the TODO bar, if there is one."""
    p = record(s)
    if p["active"] and p["cd_state"] == "running":
        pause(s)
    elif p["active"]:
        resume(s)
    else:
        sel = s.selected() if selected else None
        start(s, sel["id"] if sel else None)


def skip(s: Store) -> None:
    """End this phase now and move on. A skipped work session is not counted
    as a Pomodoro, but the minutes worked are logged."""
    p = record(s)
    if p["active"]:
        _advance(s, p, completed=False)


def reset(s: Store) -> None:
    """This session back to its full length, paused. Phase and cycle stay;
    minutes already worked in it are logged."""
    p = record(s)
    if p["active"]:
        _log_segment(s, p, done=False)
        _hold(p, p["cd_duration"])
        if p["phase"] == "work":
            p["seg_base"] = p["cd_duration"]


def stop(s: Store) -> None:
    """End the Pomodoro: idle, cycle cleared, capsule gone. Minutes worked are
    logged; the selected task and the settings are kept."""
    p = record(s)
    _log_segment(s, p, done=False)
    keep = {k: p.get(k) for k in ("task", "routine", "settings", "autoticked")}
    p.clear()
    p.update(_default(), **keep)


def set_settings(s: Store, **kw) -> dict:
    """Validate + store settings. Durations apply from the next phase."""
    st = settings(s)
    for k, v in kw.items():
        if k not in DEFAULT_SETTINGS:
            raise ValueError(f"unknown setting: {k}")
        if k in BOOL_SETTINGS:
            st[k] = v if isinstance(v, bool) else str(v).lower() in ("1", "on", "true", "yes")
            continue
        lo, hi = LIMITS[k]
        v = int(v)
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be between {lo} and {hi}")
        st[k] = v
    if not record(s)["active"]:             # idle: the next Start uses them
        p = record(s)
        p["cd_duration"] = p["cd_remaining"] = st["work"]
    return st


def set_countdown(s: Store, on: bool) -> None:
    set_settings(s, show_countdown=on)


def sync(s: Store) -> str | None:
    """Roll on a finished phase. Returns the new phase if one began.
    Idempotent -- safe from every reader."""
    p = record(s)
    if rebooted(p):                         # left over from before a restart: end it, quietly
        _end_after_reboot(s, p)
        return None
    if _autotick_due(p):
        _autotick(p)
    if not view(s)["phase_due"]:
        return None
    finished = p["phase"]
    if finished == "work" and p.get("timed"):
        _finish_timed(s, p)
        return None
    t = task(s, p)
    r = routine_item(p) if t is None else None
    title = t["title"] if t else r["title"] if r else None
    st = p["settings"]
    cycles = finished != "work" and _keeps_cycling(p)
    nxt = _advance(s, p, completed=True, wait_for_work=not cycles)
    if finished == "work":
        brief = summary(s)
        where = f"  ·  {title}" if title else ""
        today_txt = f"  ·  {hm(brief['today_seconds'])} today"
        if nxt == "long":
            notify("Pomodoro done — long break",
                   f"{st['long_every']} sessions in a row. Take {st['long'] // 60} "
                   f"minutes.{where}{today_txt}")
        else:
            notify("Pomodoro done — take a break",
                   f"{st['short'] // 60} minutes.{where}{today_txt}")
    elif cycles:
        notify("Break over — back to work",
               f"{p['cd_duration'] // 60} minutes" + (f": {title}" if title else "."))
    else:
        notify("Break over — press ▶ to start the next session",
               f"{st['work'] // 60} minutes, waiting for you" + (f": {title}" if title else "."))
    return nxt


# --------------------------------------------------------------------------- #
# internal                                                                     #
# --------------------------------------------------------------------------- #
def _run(p: dict, seconds: float) -> None:
    secs = max(1, int(seconds))
    p["cd_remaining"] = secs
    p["cd_ends_at"] = fmt_dt(now() + timedelta(seconds=secs))
    p["cd_state"] = "running"
    p["boot"] = _boot()                     # a running clock belongs to this boot only


def _hold(p: dict, seconds: float) -> None:
    p["cd_remaining"] = int(seconds)
    p["cd_ends_at"] = None
    p["cd_state"] = "paused"


def _enter(s: Store, p: dict, phase: str) -> None:
    p["phase"] = phase
    target = routine_target(p.get("routine")) if phase == "work" else None
    p["timed"] = p.get("routine") if target else None
    secs = target or int(p["settings"][phase])
    p["cd_duration"] = secs
    _run(p, secs)
    if phase == "work":
        _begin_segment(s, p)
    else:
        p["seg_base"] = p["seg_task"] = p["seg_title"] = p["seg_routine"] = None


def _advance(s: Store, p: dict, *, completed: bool, wait_for_work: bool = False) -> str:
    """End this phase and enter the next. ``wait_for_work`` (a phase that ran out by
    itself, from sync): a break still starts on its own, but the next work session waits,
    paused at full length, until you start it -- time away is never counted as focus.
    sync() passes False after a break on an untimed routine item (``_keeps_cycling``), which
    runs on by itself; the lock screen and suspend still pause it."""
    if p["phase"] == "work":
        _log_segment(s, p, done=completed)
        if completed:
            p["done_in_set"] += 1
            t = task(s, p)
            if t is not None:
                t["pomodoros"] = int(t.get("pomodoros") or 0) + 1
        nxt = "long" if p["done_in_set"] >= p["settings"]["long_every"] else "short"
    else:
        if p["phase"] == "long":
            p["done_in_set"] = 0            # a long break closes the set
        nxt = "work"
    _enter(s, p, nxt)
    if nxt == "work" and wait_for_work:
        _hold(p, p["cd_duration"])          # seg_base is already the full length
    return nxt


# --------------------------------------------------------------------------- #
# timed routine items                                                          #
# --------------------------------------------------------------------------- #
def focus_today(rid: str) -> int:
    """Seconds logged today on a routine item (by each segment's start date)."""
    day = routine_core.today()
    return sum(int(e["seconds"]) for e in load_log()
               if e.get("routine") == rid and str(e.get("start", "")).startswith(day))


def routine_target(rid: str | None) -> int | None:
    """The seconds a timed routine item still wants today, or None for the normal work
    length: not timed, paused, already ticked today (a self-extension), or used up."""
    if not rid:
        return None
    r = routine_core.Routine()
    item = r.item(rid)
    m = routine_core.Routine.minutes_for(item) if item else 0     # today's: weekday's own or usual
    if not item or item.get("enabled") is False or not m:
        return None
    if rid in r.done_ids():
        return None
    left = m * 60 - focus_today(rid)
    return left if left > 0 else None


def _keeps_cycling(p: dict) -> bool:
    """An untimed routine item (Claude, School) cycles work -> break -> work on its own.
    Anything else waits for ▶ after a break: TODOs, Assignments, no item, and a timed item
    (it stops when used up; once ticked, the extension sessions wait too)."""
    item = routine_item(p)                  # None if unset, deleted or paused
    return bool(item and not routine_core.Routine.minutes_for(item))


_AUTOTICK: tuple = (object(), 0)


def autotick_minutes() -> int:
    """Settings > Dashboard > Daily routine: minutes of focus before an untimed routine item
    ticks itself off (0 = never). Re-read only when dashboard.json changes."""
    global _AUTOTICK
    stamp = dashboard_config.stamp()
    if stamp != _AUTOTICK[0]:
        _AUTOTICK = (stamp, int(dashboard_config.load()["routine_autotick"]))
    return _AUTOTICK[1]


def _autotick_due(p: dict) -> bool:
    """An UNTIMED routine item has had enough focus today to tick itself off (2026-11-28):
    logged segments plus the one running now reach the threshold. Timed items are left to
    _finish_timed (ticked only when their whole time is used up). Once per item per day."""
    rid = p.get("routine")
    if not (rid and p["active"] and p["phase"] == "work" and p["cd_state"] == "running"):
        return False
    if p.get("autoticked") == f"{routine_core.today()}:{rid}":
        return False
    mins = autotick_minutes()
    if mins <= 0:
        return False
    item = routine_item(p)
    if not item or routine_core.Routine.minutes_for(item):
        return False
    running = (int(p["seg_base"] or 0) - remaining(p)) if p.get("seg_routine") == rid else 0
    return focus_today(rid) + max(0, running) >= mins * 60


def _autotick(p: dict) -> None:
    """Tick the untimed routine item off for today (only if it is due today and not already
    ticked) and remember it, so a hand untick sticks. The Pomodoro carries on unchanged."""
    rid = p["routine"]
    p["autoticked"] = f"{routine_core.today()}:{rid}"
    r = routine_core.Routine()
    with r.locked():
        item = r.item(rid)
        already = rid in r.done_ids()
        ticked = False if already else r.toggle(rid, True)
    if item and ticked:
        notify(f"✓ {item['title']} ticked off",
               f"{autotick_minutes()} min of focus today · the Pomodoro keeps going")


def _finish_timed(s: Store, p: dict) -> None:
    """A timed routine item's time is used up: log it, tick it off for today, and stop the
    Pomodoro (no break). The settings are untouched."""
    rid = p["timed"]
    _log_segment(s, p, done=True)
    r = routine_core.Routine()
    with r.locked():
        item = r.item(rid)
        ticked = r.toggle(rid, True)        # only lands if it is due today
    stop(s)
    if item:
        notify(f"✓ {item['title']} done", f"{routine_core.Routine.minutes_for(item)} minutes"
               + (" · ticked off for today" if ticked else " · not scheduled today, so not ticked"))


# --------------------------------------------------------------------------- #
# restarts                                                                     #
# --------------------------------------------------------------------------- #
_BOOT: str | None = None


def _boot() -> str:
    global _BOOT
    if _BOOT is None:
        _BOOT = core.boot_id().replace("-", "")
    return _BOOT


def rebooted(p: dict) -> bool:
    """An active Pomodoro whose clock last ran in an earlier boot. A record without
    ``boot`` (from before this check existed) counts as this boot's."""
    return bool(p.get("active") and p.get("boot") and p["boot"] != _boot())


def _boot_end(boot: str) -> datetime | None:
    """When that boot's journal last wrote anything, i.e. about when it shut down."""
    try:
        out = subprocess.run(["journalctl", "--list-boots", "-n", "10", "-o", "json"],
                             capture_output=True, text=True, timeout=5).stdout
        for b in json.loads(out or "[]"):
            if b.get("boot_id", "").replace("-", "") == boot and b.get("last_entry"):
                return datetime.fromtimestamp(int(b["last_entry"]) / 1e6).replace(microsecond=0)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        pass
    return None


def _end_after_reboot(s: Store, p: dict) -> None:
    """Stop a Pomodoro the restart interrupted. Paused: what was worked is exact. Running
    work: credited up to the old boot's last journal entry (never past the phase's end);
    if that is unknown, nothing is credited for the running part."""
    end = _boot_end(p["boot"])
    if p["phase"] == "work" and p.get("seg_base") is not None and p["cd_state"] == "running":
        ends_at = parse_dt(p["cd_ends_at"])
        if end and ends_at:
            end = min(end, ends_at)
            p["cd_remaining"] = max(0, int((ends_at - end).total_seconds()))
            p["cd_state"], p["cd_ends_at"] = "paused", None
        else:
            p["seg_base"] = None            # unknown: log nothing rather than guess
    # a paused segment's minutes are exact; dated at the old boot's end when known
    _log_segment(s, p, done=False, end=end)
    stop(s)                                 # seg_base is consumed: stop logs nothing more
