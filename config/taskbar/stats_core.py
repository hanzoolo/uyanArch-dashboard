#!/usr/bin/env python3
"""The numbers behind the Routine page's stats tabs (Focus, Routine, Tasks). No GTK.

Claude's are in claude_activity.py. Everything here is read-only over the stores that already
exist: the focus log (pomodoro_core.load_log), routine.json (routine_core) and tasks.json plus
task-events.jsonl (taskbar_core). Nothing is estimated: a day with no record is not a zero.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import taskbar_core as core

RANGES = (("today", "Today", 1), ("7", "7 days", 7), ("30", "30 days", 30))
NO_ITEM = "(no item)"


def days_back(n: int, end: date | None = None) -> list[str]:
    """The last n days, oldest first, ending today."""
    end = end or date.today()
    return [(end - timedelta(days=k)).isoformat() for k in range(n - 1, -1, -1)]


def hour_label(h: int) -> str:
    """12-hour, short: 12a, 3a, 12p, 3p (axis); see hour_span for prose."""
    return f"{h % 12 or 12}{'a' if h < 12 else 'p'}"


def hour_span(key: str) -> str:
    """'2026-11-25T14' -> '2 PM – 3 PM'."""
    h = int(key[-2:])
    def ap(x): return f"{x % 12 or 12} {'AM' if x % 24 < 12 else 'PM'}"
    return f"{ap(h)} – {ap(h + 1)}"


def day_label(day: str, n_days: int) -> str:
    d = date.fromisoformat(day)
    return d.strftime("%a") if n_days <= 7 else d.strftime("%-d")


# -- Focus ------------------------------------------------------------------- #
def _item(e: dict) -> str:
    return e.get("title") or NO_ITEM


def _pieces(e: dict):
    """A log segment cut at hour boundaries: (hour key, seconds)."""
    start = core.parse_dt(e.get("start"))
    left = int(e.get("seconds", 0))
    while start and left > 0:
        nxt = start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        n = min(left, int((nxt - start).total_seconds()))
        yield start.strftime("%Y-%m-%dT%H"), n
        left -= n
        start = nxt


def focus_hours(entries: list[dict]) -> dict:
    """hour key -> {item: seconds}."""
    out: dict = {}
    for e in entries:
        for key, n in _pieces(e):
            b = out.setdefault(key, {})
            b[_item(e)] = b.get(_item(e), 0) + n
    return out


def focus_series(hours: dict, days: list[str], unit: str) -> list[tuple[str, dict]]:
    if unit == "hour":
        return [(f"{days[0]}T{h:02d}", dict(hours.get(f"{days[0]}T{h:02d}", {}))) for h in range(24)]
    out = []
    for day in days:
        acc: dict = {}
        for h in range(24):
            for k, n in hours.get(f"{day}T{h:02d}", {}).items():
                acc[k] = acc.get(k, 0) + n
        out.append((day, acc))
    return out


def hour_profile(hours: dict, days: list[str]) -> list[float]:
    """Average per hour of the day over the days (idle days count as 0)."""
    acc = [0.0] * 24
    for day in days:
        for h in range(24):
            acc[h] += sum(hours.get(f"{day}T{h:02d}", {}).values())
    return [a / max(1, len(days)) for a in acc]


def focus_items(entries: list[dict], days: list[str]) -> list[dict]:
    """Per item over the days: seconds, sessions, finished (ran to the end), stopped early."""
    keep = set(days)
    acc: dict = {}
    for e in entries:
        if e.get("start", "")[:10] not in keep:
            continue
        a = acc.setdefault(_item(e), {"name": _item(e), "seconds": 0, "sessions": 0, "done": 0})
        a["seconds"] += int(e["seconds"])
        a["sessions"] += 1
        a["done"] += 1 if e.get("done") else 0
    rows = sorted(acc.values(), key=lambda r: -r["seconds"])
    for r in rows:
        r["stopped"] = r["sessions"] - r["done"]
    return rows


def goal_days(entries: list[dict], days: list[str], goal: int) -> tuple[int, int]:
    """(days that met the goal, days in range)."""
    tot: dict = {}
    for e in entries:
        tot[e["start"][:10]] = tot.get(e["start"][:10], 0) + int(e["seconds"])
    return sum(1 for d in days if goal and tot.get(d, 0) >= goal), len(days)


# -- Routine ------------------------------------------------------------------ #
def routine_items(r, days: list[str]) -> list[dict]:
    """Per current item: done/due over the days, streaks, weekday rates, a 14-day strip and
    the with/without-target split (only days that recorded it: since 2026-11-25)."""
    recs = r.data["days"]
    today = days[-1]
    all_days = sorted(d for d in recs if d <= today)
    out = []
    for item in r.items:
        rid = item["id"]
        row = {"id": rid, "title": item["title"], "paused": item.get("enabled") is False,
               "due": 0, "done": 0, "week": [[0, 0] for _ in range(7)],
               "with": [0, 0], "without": [0, 0], "strip": []}
        keep = set(days)
        for d in all_days:
            rec = recs[d]
            if not isinstance(rec, dict) or rid not in (rec.get("due") or []):
                continue
            ok = rid in (rec.get("done") or [])
            if d in keep:
                row["due"] += 1
                row["done"] += ok
                wd = date.fromisoformat(d).weekday()
                row["week"][wd][0] += 1
                row["week"][wd][1] += ok
                if "targeted" in rec:
                    side = row["with"] if rid in rec["targeted"] else row["without"]
                    side[0] += 1
                    side[1] += ok
        row["current"], row["best"] = _streaks(recs, rid, all_days, today)
        for d in days_back(14, date.fromisoformat(today)):
            rec = recs.get(d)
            if not isinstance(rec, dict):
                row["strip"].append((d, None))
            elif rid not in (rec.get("due") or []):
                row["strip"].append((d, "off"))
            else:
                row["strip"].append((d, rid in (rec.get("done") or [])))
        out.append(row)
    return out


def _streaks(recs: dict, rid: str, all_days: list[str], today: str) -> tuple[int, int]:
    """Runs of due days in a row that were done. Days it wasn't due don't break a run; a day
    with no record does. Today only adds once done (an unticked today doesn't break it yet)."""
    best = cur = 0
    prev = None
    for d in all_days:
        rec = recs[d]
        if not isinstance(rec, dict) or rid not in (rec.get("due") or []):
            continue
        ok = rid in (rec.get("done") or [])
        gap = prev and any(x not in recs for x in _between(prev, d))
        if gap:
            cur = 0
        if ok:
            cur += 1
            best = max(best, cur)
        elif d != today:
            cur = 0
        prev = d
    return cur, best


def _between(a: str, b: str) -> list[str]:
    da, db = date.fromisoformat(a), date.fromisoformat(b)
    return [(da + timedelta(days=k)).isoformat() for k in range(1, (db - da).days)]


# -- Tasks --------------------------------------------------------------------- #
def task_events(store_data: dict) -> list[dict]:
    """The event log, plus what the store itself proves (created_at / completed_at of tasks
    still in it), so history from before the log started isn't lost. Duplicates dropped."""
    out = []
    try:
        with open(core.EVENTS, encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("ts") and e.get("ev") and e.get("id"):
                    out.append(e)
    except OSError:
        pass
    logged = {(e["id"], e["ev"]) for e in out}
    for t in store_data.get("tasks", []):
        for ev, field in (("add", "created_at"), ("complete", "completed_at")):
            ts = t.get(field)
            if ts and (t["id"], ev) not in logged:
                out.append({"ts": ts, "ev": ev, "id": t["id"], "type": t.get("type"), "seeded": True})
    out.sort(key=lambda e: e["ts"])
    return out


def task_stats(store_data: dict, events: list[dict], days: list[str]) -> dict:
    keep = set(days)
    added = {d: 0 for d in days}
    done = {d: 0 for d in days}
    created: dict = {}
    finished: dict = {}         # id -> (day, seconds from added): its *current* completion only
    for e in events:
        d = e["ts"][:10]
        if e["ev"] == "add":
            created.setdefault(e["id"], e["ts"])
            if d in keep:
                added[d] += 1
        elif e["ev"] == "complete":
            a, b = core.parse_dt(created.get(e["id"])), core.parse_dt(e["ts"])
            finished[e["id"]] = (d, (b - a).total_seconds() if a and b and b >= a else None)
        elif e["ev"] == "reopen":
            finished.pop(e["id"], None)         # its earlier completion no longer counts
    spans = []
    for d, span in finished.values():
        if d in keep:
            done[d] += 1
            if span is not None:
                spans.append(span)
    now = core.now()
    pending = [t for t in store_data.get("tasks", []) if not t.get("completed_at")]
    overdue = [t for t in pending if (dl := core.parse_dt(t.get("deadline"))) and dl < now]
    by_type = {"todo": 0, "assignment": 0}
    for t in pending:
        by_type[t.get("type", "todo")] = by_type.get(t.get("type", "todo"), 0) + 1
    first = events[0]["ts"][:10] if events else None
    logged_since = next((e["ts"][:10] for e in events if not e.get("seeded")), None)
    return {"added": added, "done": done, "avg_to_done": sum(spans) / len(spans) if spans else None,
            "finished": len(spans), "pending": len(pending), "overdue": len(overdue),
            "by_type": by_type, "first": first, "logged_since": logged_since}


def task_focus(entries: list[dict], store_data: dict, days: list[str]) -> list[tuple[str, int]]:
    """Focus seconds per task (TODOs and Assignments, not routine items) over the days."""
    keep = set(days)
    names = {t["id"]: t["title"] for t in store_data.get("tasks", [])}
    acc: dict = {}
    for e in entries:
        if e.get("task") and e.get("start", "")[:10] in keep:
            name = names.get(e["task"]) or e.get("title") or "removed task"
            acc[name] = acc.get(name, 0) + int(e["seconds"])
    return sorted(acc.items(), key=lambda kv: -kv[1])


def fmt_tokens(n: float) -> str:
    n = float(n)
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}k"
    return f"{n:.0f}"


def fmt_minutes(seconds: float) -> str:
    m = int(round(seconds / 60))
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def fmt_duration(seconds: float) -> str:
    h = seconds / 3600
    return f"{h / 24:.1f} d" if h >= 48 else f"{h:.1f} h" if h >= 1 else f"{seconds / 60:.0f} min"
