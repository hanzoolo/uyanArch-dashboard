#!/usr/bin/env python3
"""Daily routine -- a recurring checklist, kept apart from tasks and the Pomodoro.

One file, ``routine.json`` next to tasks.json, with its own lock. It never reads or
writes the task store or the focus log, and does not poke Waybar.

    {"version": 2,
     "items": [{"id": "...", "title": "...",
                "days": [0, 2],            # optional: weekdays (Mon=0); absent = every day
                "enabled": false,          # optional: absent/true = on; false = paused
                "minutes": 45,             # optional: its usual Pomodoro length; done = auto-ticked
                "weekly_minutes": {"4": 0},  # optional: a weekday's own length, 0 = none (2026-11-28)
                "target": "20 pages",      # optional: standing "done when" (2026-11-25)
                "weekly": {"0": "Upper"},  # optional: a weekday's own target, Mon="0" (2026-11-26)
                "added": "2026-11-01"}],   # optional (new items)
     "days":  {"2026-11-01": {"done": ["id", ...], "total": 5, "due": ["id", ...],
                              "targets": {"id": "today's own target"},     # optional
                              "targeted": ["id", ...]}}}   # due items that had any target (2026-11-25)

Targets (2026-11-25)
    An item's ``target`` says what finishing it means, every day it is due. A day record's
    ``targets`` overrides it for that day only, so it is written on its own date like the
    ticks: tomorrow starts back on the standing target, and a past day keeps what it was.
    An item's ``weekly`` gives a weekday its own target, every week (blank weekdays use the
    standing one). Which applies: that day's own > that weekday's > the standing target.

Version 1 files (no ``days``/``enabled``/``due``) read as they are: every item is an
every-day, enabled item, and an old day record is valid as written.

What is scheduled
    An item is *due* on a date if it is enabled and (it has no ``days`` or the date's
    weekday is in them). Today's checklist is the due items.

Reset, with no job
    "Today" comes from the clock and today's ticks are ``days[today]``, so a new date
    starts empty. A past day is never rewritten: ``done``/``total`` (and ``due``) stay as
    that day's record, whatever happens to the items later.

No invented history
    A day has a record only if it was observed: today is stamped when the dashboard looks
    at it, and ticks/edits update it. A day nobody looked at has no entry, which is
    "no record" and is never counted as missed. A recorded day with ``total == 0`` is
    "nothing scheduled", also not a miss. Nothing here is ever overdue.
"""
from __future__ import annotations

import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

from taskbar_core import read_store, refuse_damaged   # a damaged file is never saved over

DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "taskbar"
STORE = DATA_DIR / "routine.json"
LOCK = DATA_DIR / ".routine.lock"
MAX_TITLE = 80
MAX_TARGET = 120
MAX_MINUTES = 480                   # a timed item's longest Pomodoro
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def today() -> str:
    return date.today().isoformat()


def weekday(day: str) -> int:
    return date.fromisoformat(day).weekday()


def schedule_text(item: dict) -> str:
    """"every day", "weekdays", or "Mon · Wed"."""
    days = sorted(item.get("days") or [])
    if not days or len(days) == 7:
        return "every day"
    if days == [0, 1, 2, 3, 4]:
        return "weekdays"
    return " · ".join(WEEKDAYS[d] for d in days)


class Routine:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.data: dict = {}
        self._load()

    # -- persistence ------------------------------------------------------- #
    def _load(self) -> None:
        self.data, self.damaged = read_store(STORE)
        self.data.setdefault("version", 1)
        if not isinstance(self.data.get("items"), list):
            self.data["items"] = []
        if not isinstance(self.data.get("days"), dict):
            self.data["days"] = {}

    def reload(self) -> None:
        self._load()

    def _save(self) -> None:
        self.data["version"] = 2
        tmp = STORE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        os.replace(tmp, STORE)

    @contextmanager
    def locked(self):
        """Reload under a flock, yield, save: the dashboard and anything else
        that edits the file can't overwrite each other."""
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

    # -- what is scheduled ------------------------------------------------- #
    @property
    def items(self) -> list[dict]:
        return self.data["items"]

    def item(self, rid: str | None) -> dict | None:
        return next((i for i in self.items if i["id"] == rid), None)

    @staticmethod
    def is_due(item: dict, day: str) -> bool:
        if item.get("enabled") is False:
            return False
        days = item.get("days")
        return not days or weekday(day) in days

    def due_ids(self, day: str | None = None) -> list[str]:
        day = day or today()
        return [i["id"] for i in self.items if self.is_due(i, day)]

    def done_ids(self, day: str | None = None) -> set[str]:
        """Today's ticks, limited to what is due today (a tick on an item that was
        since paused, rescheduled or deleted no longer counts)."""
        day = day or today()
        return set(self.data["days"].get(day, {}).get("done", [])) & set(self.due_ids(day))

    # -- what happened ----------------------------------------------------- #
    def figures(self, day: str) -> tuple[int, int] | None:
        """(done, scheduled) for a day, or None = no record. Today is always read
        live; a past day is what was recorded on it."""
        if day == today():
            return len(self.done_ids(day)), len(self.due_ids(day))
        rec = self.data["days"].get(day)
        if not isinstance(rec, dict):
            return None
        done = rec.get("done", [])
        if isinstance(rec.get("due"), list):    # ticks are kept raw: count only what was due
            done = set(done) & set(rec["due"])
        return len(done), int(rec.get("total", 0))

    def progress(self, day: str | None = None) -> tuple[int, int]:
        return self.figures(day or today()) or (0, 0)

    def history(self, n: int = 14) -> list[tuple[str, tuple[int, int] | None]]:
        """Oldest first, ending today: (date, (done, scheduled) | None for no record)."""
        end = date.fromisoformat(today())
        return [((d := (end - timedelta(days=k)).isoformat()), self.figures(d))
                for k in range(n - 1, -1, -1)]

    def consistency(self, weeks: int = 12) -> dict:
        """Per-day figures for the calendar and the overall share. The share is
        done / scheduled over recorded days that had something scheduled: days with
        no record and days with nothing scheduled are not in it."""
        end = date.fromisoformat(today())
        start = end - timedelta(days=end.weekday()) - timedelta(weeks=weeks - 1)
        days, done, total = {}, 0, 0
        for k in range((end - start).days + 1):
            d = (start + timedelta(days=k)).isoformat()
            fig = self.figures(d)
            if fig is None:
                continue
            days[d] = fig
            if fig[1] > 0:
                done += fig[0]
                total += fig[1]
        return {"days": days, "done": done, "total": total, "recorded": len(days),
                "first": min(days) if days else None}

    # -- targets ------------------------------------------------------------- #
    def today_target(self, rid: str, day: str | None = None) -> str:
        targets = self.data["days"].get(day or today(), {}).get("targets")
        return targets.get(rid, "") if isinstance(targets, dict) else ""

    @staticmethod
    def weekday_target(item: dict, day: str | None = None) -> str:
        """The item's own target for that date's weekday, or ""."""
        weekly = item.get("weekly")
        t = weekly.get(str(weekday(day or today()))) if isinstance(weekly, dict) else None
        return t if isinstance(t, str) else ""

    @staticmethod
    def minutes_for(item: dict, day: str | None = None) -> int:
        """The item's timer on that date (minutes, 0 = none): its weekday's own length if it has
        one (2026-11-28), else its usual ``minutes``. Everything that runs or shows a routine
        timer reads this, never ``item["minutes"]`` directly."""
        weekly = item.get("weekly_minutes")
        own = weekly.get(str(weekday(day or today()))) if isinstance(weekly, dict) else None
        if isinstance(own, int) and not isinstance(own, bool):
            return max(0, min(own, MAX_MINUTES))
        try:
            return max(0, min(int(item.get("minutes") or 0), MAX_MINUTES))
        except (TypeError, ValueError):
            return 0

    def target_for(self, item: dict, day: str | None = None) -> tuple[str, str] | None:
        """What finishing the item means on that day: (text, "today") for that day's own
        target, (text, "weekday") for its weekday's, (text, "standing") for its "done when",
        or None when it has none of them."""
        if own := self.today_target(item["id"], day):
            return own, "today"
        if wk := self.weekday_target(item, day):
            return wk, "weekday"
        if item.get("target"):
            return item["target"], "standing"
        return None

    def day_log(self, rid: str, n: int = 7) -> list[tuple[str, bool, str]]:
        """The item's last n recorded days it was due, newest first: (date, ticked, that
        day's own target or ""). The standing and weekday targets aren't recorded per day."""
        out = []
        for day in sorted(self.data["days"], reverse=True):
            rec = self.data["days"][day]
            if not isinstance(rec, dict) or rid not in (rec.get("due") or []):
                continue
            out.append((day, rid in (rec.get("done") or []), self.today_target(rid, day)))
            if len(out) >= n:
                break
        return out

    # -- changing (call inside ``with r.locked():``) ----------------------- #
    def _ticks(self, day: str) -> set[str]:
        """Every id ticked on that day, due or not: pausing or unscheduling an item for a
        moment must not erase its tick (done_ids() filters for display and counts)."""
        return set(self.data["days"].get(day, {}).get("done", []))

    def stamp(self) -> None:
        """Record today from the live list. Only ever today: past days stay as written."""
        day = today()
        self._record(day, self._ticks(day))

    def _record(self, day: str, done: set[str]) -> None:
        """Write a day's done/total/due in place: other keys (today's targets) stay."""
        rec = self.data["days"].get(day)
        if not isinstance(rec, dict):
            rec = self.data["days"][day] = {}
        due = self.due_ids(day)
        rec.update(done=sorted(done), total=len(due), due=due,
                   targeted=[i for i in due if self.target_for(self.item(i) or {"id": i}, day)])

    def needs_stamp(self) -> bool:
        rec = self.data["days"].get(today())
        return (not rec or rec.get("due") != self.due_ids() or rec.get("total") != len(self.due_ids())
                or "targeted" not in rec)

    @staticmethod
    def _title(title: str) -> str:
        return " ".join(title.split())[:MAX_TITLE]

    @staticmethod
    def _weekdays(days) -> list[int] | None:
        days = sorted({int(d) for d in (days or []) if 0 <= int(d) <= 6})
        return None if len(days) in (0, 7) else days

    def add(self, title: str, days=None) -> dict | None:
        title = self._title(title)
        if not title:
            return None
        item = {"id": uuid.uuid4().hex[:12], "title": title, "added": today()}
        if self._weekdays(days):
            item["days"] = self._weekdays(days)
        self.items.append(item)
        self.stamp()
        return item

    def rename(self, rid: str, title: str) -> None:
        title = self._title(title)
        if (item := self.item(rid)) and title:
            item["title"] = title

    def set_schedule(self, rid: str, days) -> None:
        if item := self.item(rid):
            wd = self._weekdays(days)
            item.pop("days", None)
            if wd:
                item["days"] = wd
            self.stamp()

    @staticmethod
    def _target(text: str) -> str:
        return " ".join((text or "").split())[:MAX_TARGET]

    def set_target(self, rid: str, text: str) -> None:
        """The standing "done when"; blank removes it."""
        if item := self.item(rid):
            item.pop("target", None)
            if t := self._target(text):
                item["target"] = t
            if today() in self.data["days"]:
                self._record(today(), self._ticks(today()))

    def set_weekly_target(self, rid: str, wd: int, text: str) -> None:
        """A weekday's own target, every week (Mon=0); blank goes back to the standing one.
        Kept when the weekday is unscheduled, so turning the day back on brings it back."""
        if not (item := self.item(rid)) or not 0 <= int(wd) <= 6:
            return
        weekly = item.get("weekly") if isinstance(item.get("weekly"), dict) else {}
        weekly.pop(str(int(wd)), None)
        if t := self._target(text):
            weekly[str(int(wd))] = t
        item.pop("weekly", None)
        if weekly:
            item["weekly"] = dict(sorted(weekly.items()))
        if today() in self.data["days"]:
            self._record(today(), self._ticks(today()))

    def set_today_target(self, rid: str, text: str) -> None:
        """Today's own target (today only, like a tick); blank goes back to the standing one."""
        if not self.item(rid):
            return
        day = today()
        if day not in self.data["days"]:
            self.stamp()
        rec = self.data["days"][day]
        targets = rec.get("targets") if isinstance(rec.get("targets"), dict) else {}
        targets.pop(rid, None)
        if t := self._target(text):
            targets[rid] = t
        if targets:
            rec["targets"] = targets
        else:
            rec.pop("targets", None)
        self._record(day, self._ticks(day))         # keeps today's "targeted" list right

    def set_minutes(self, rid: str, minutes) -> None:
        """How long the item's Pomodoro runs; 0 / None = the normal work length."""
        if item := self.item(rid):
            try:
                m = int(minutes or 0)
            except (TypeError, ValueError):
                m = 0
            item.pop("minutes", None)
            if m > 0:
                item["minutes"] = min(m, MAX_MINUTES)

    def set_weekly_minutes(self, rid: str, wd: int, minutes) -> None:
        """A weekday's own timer, every week (Mon=0; 0 = no timer that day). Stored only where it
        differs from the usual ``minutes``, so setting a day back to the usual removes it. Kept
        when the weekday is unscheduled, like ``weekly`` targets."""
        if not (item := self.item(rid)) or not 0 <= int(wd) <= 6:
            return
        try:
            m = max(0, min(int(minutes or 0), MAX_MINUTES))
        except (TypeError, ValueError):
            m = 0
        weekly = item.get("weekly_minutes") if isinstance(item.get("weekly_minutes"), dict) else {}
        weekly.pop(str(int(wd)), None)
        if m != int(item.get("minutes") or 0):
            weekly[str(int(wd))] = m
        item.pop("weekly_minutes", None)
        if weekly:
            item["weekly_minutes"] = dict(sorted(weekly.items()))

    def set_enabled(self, rid: str, on: bool) -> None:
        if item := self.item(rid):
            if on:
                item.pop("enabled", None)
            else:
                item["enabled"] = False
            self.stamp()

    def delete(self, rid: str) -> None:
        self.data["items"] = [i for i in self.items if i["id"] != rid]
        self.stamp()                # past days keep their own snapshot

    def move(self, rid: str, step: int) -> None:
        ids = [i["id"] for i in self.items]
        if rid not in ids:
            return
        a = ids.index(rid)
        b = a + step
        if 0 <= b < len(ids):
            self.items[a], self.items[b] = self.items[b], self.items[a]

    def toggle(self, rid: str, value: bool | None = None) -> bool:
        """Tick or untick today's item (only if it is due today); returns the new state."""
        if rid not in self.due_ids():
            return False
        day = today()
        done = self._ticks(day)
        on = (rid not in done) if value is None else value
        (done.add if on else done.discard)(rid)
        self._record(day, done)
        return on
