#!/usr/bin/env python3
"""Dashboard preferences -- one small JSON file, read by the dashboard, written by the
Settings app (SUPER+I > Dashboard).

    ~/.config/taskbar/dashboard.json
    {"default_page": "overview", "animations": "true", "monitor_interval": "2",
     "text_size": "normal", "density": "normal", "show_tasks": "false",
     "focus_days": "14", "calendar_weeks": "12", "temp_warn": "75"}

Kept apart from tasks.json, routine.json and the Pomodoro record: nothing here is data.
Stdlib only, no GTK, so both the dashboard and the Settings app can import it.

``load()`` never raises and always returns every key. A missing, unreadable, empty or
malformed file gives the defaults, and so does any single bad value (it falls back to its
own default, not to a neighbouring choice). Unknown keys are ignored. The Settings app
writes switches and choices as strings ("true", "2"), so those are accepted as well as the
native JSON types.

The ``show_*`` keys (SECTIONS below) say which parts of the dashboard are visible. Hiding a part
only hides it: no data is removed and the shared readers keep running. They apply live.

The analytics keys (ANALYTICS below) choose how much history the charts show and where the
health colours change. They apply live and change what is drawn, never what is recorded or how a
figure is calculated. A pair of thresholds (warn, critical) is only valid with warn < critical:
an inverted pair in the file is rejected, both values return to their defaults.

``autostart`` is read by the ``dashboard --autostart`` launcher that Hyprland runs at login (exec-once): off
means it does nothing. It never closes a dashboard that is already open.

``text_size``, ``density`` and ``top_size`` (RESTART_KEYS) are read once, when the dashboard process
starts: spacing and chart geometry are fixed at construction, so changing them needs a restart of
the dashboard.

The layout keys (LAYOUT below, 2026-11-24) balance Overview's sizes: how the two sides, the
TODOs / routine / notes row and the two focus charts share their width, and how much taller the
focus charts are while the window has room. They apply live. Only choices measured to fit a
1080p screen at every text size and density are offered.

``DASHBOARD_CONFIG`` overrides the path. It exists for tests, so they never touch the real file.
"""
from __future__ import annotations

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.environ.get("DASHBOARD_CONFIG") or os.path.join(HERE, "dashboard.json")

PAGES = ("overview", "tasks", "routine", "graph")   # not "lessons": hidden, never a start page
INTERVALS = (2, 5, 10)                  # seconds between hardware history samples
HISTORY_MINUTES = (1, 5, 15)            # how much the hardware graphs show
HISTORY_SECONDS = 300                   # ... five minutes unless the preference says otherwise
FOCUS_DAYS = (7, 14, 30)                # daily focus chart
FOCUS_WEEKS = (4, 8, 12)                # focus per week chart
CALENDAR_WEEKS = (8, 12, 16)            # the Focus and Routine consistency calendars
GRAPH_RECENT_DAYS = (1, 3, 7)           # Note graph: "recent" = edited within this many days
GRAPH_STALE_DAYS = (30, 60, 90)         # Note graph: "stale" = not edited for this many days
ASK_MODELS = ("sonnet", "opus", "haiku")    # Note graph > WORKFLOWS > CLAUDE: who answers (ask_core.py)
LESSONS_STALE_DAYS = (14, 30, 60)       # Lessons: "stale" = not marked seen for this many days
# Health thresholds: (key, lowest allowed, highest allowed). Each pair is (warn, critical).
# Dashboard-only colours for the rings and the header line; Waybar keeps its own.
TEMP_RANGE, USE_RANGE = (40, 110), (10, 100)
PAIRS = (("temp_warn", "temp_critical"), ("use_warn", "use_critical"))
# Your own daily Claude token budget, in millions of tokens (0 = Auto: your average day). Claude
# has no daily limit; this is only what the DAY ring and the 7-day bars' dashed line measure against.
CLAUDE_BUDGET_RANGE = (0, 50)
# The parts of Overview that can be shown or hidden: (key, group, label, what it is). One list for
# the dashboard, the Settings page and the tests. Order is the order on the Settings page.
GROUPS = (("personal", "Personal performance"), ("system", "System health"),
          ("claude", "Claude analytics"), ("apps", "Running apps"))
SECTIONS = (
    ("show_lesson", "personal", "Lesson slideshow",
     "one of your lessons (the vault's lessons/ folder) in the header, beside the timer, taking turns"),
    ("show_focus_rings", "personal", "Performance indicators and goal rings",
     "the four-ring dial (today, week, goals met, streak) and the readings beside it"),
    ("show_consistency", "personal", "Consistency calendar",
     "the focus / routine calendar with its FOCUS | ROUTINE switch"),
    ("show_task_progress", "personal", "Task progress statistics",
     "pending / overdue / done counts and the task-split bar"),
    ("show_tasks", "personal", "Central task overview",
     "TODOs & Assignments (one list)"),
    ("show_routine", "personal", "Daily routine",
     "the daily checklist, its editor and its progress strip"),
    ("show_focus_charts", "personal", "Focus analytics charts",
     "the daily focus and focus per week charts"),
    ("show_notes", "personal", "Notes",
     "quick bullet and check notes beside the daily routine"),
    ("show_hw_rings", "system", "Hardware overview",
     "the CPU, RAM, GPU and disk dial and its readings"),
    ("show_cpu", "system", "CPU load and temperature",
     "the CPU load and temperature graph"),
    ("show_network", "system", "Network analytics",
     "the download / upload graph"),
    ("show_fans", "system", "Fan information", "fan speed against target"),
    ("show_power", "system", "Power information", "AC adapter, power profile and battery"),
    ("show_claude_rings", "claude", "Session, weekly and daily usage rings",
     "the three-ring dial and its SESSION / WEEK / DAY readings"),
    ("show_claude_week", "claude", "Seven-day usage history", "daily tokens for the last 7 days"),
    ("show_claude_calendar", "claude", "Twelve-week consistency calendar",
     "Claude use per day for the last 12 weeks"),
    ("show_apps", "apps", "Running apps (APPS view)",
     "apps and windows with their memory and CPU, and Close; read only while the view is open"),
)
SECTION_KEYS = tuple(k for k, *_ in SECTIONS)

# Layout (2026-11-24). Weights are relative widths of the parts that are showing.
SIDE_WEIGHTS = {"60": (3, 2), "67": (4, 2), "70": (7, 3)}       # Personal performance : System health
# TODOs & Assignments : routine : notes. The named column gets 1.4x (7:5), in whole numbers so
# Shares divides exactly and never hands a column one pixel under its minimum
TASK_WEIGHTS = {"equal": (1, 1, 1), "todos": (7, 5, 5), "routine": (5, 7, 5), "notes": (5, 5, 7)}
FOCUS_WEIGHTS = {"equal": (1, 1), "daily": (3, 2), "daily2": (2, 1)}   # Daily focus : Focus per week
TOP_SCALE = {"smaller": 0.85, "small": 0.92, "normal": 1.0}     # the two dials and the calendar
ROUTINE_AUTOTICK_RANGE = (0, 120)        # minutes of focus before an untimed routine item ticks itself; 0 = off
FOCUS_EXTRA_RANGE = (0, 60)             # px the focus charts grow while the window has room
LAYOUT = ("focus_extra", "split_sides", "split_tasks", "split_focus", "top_size")
RESTART_KEYS = ("text_size", "density", "top_size")

TEXT_SIZES = ("small", "normal", "large")
DENSITIES = ("normal", "compact")
DEFAULTS = {"default_page": "overview", "animations": True, "monitor_interval": 2, "autostart": True,
            "text_size": "normal", "density": "normal",
            **{key: True for key in SECTION_KEYS},
            "focus_days": 14, "focus_weeks": 8, "calendar_weeks": 12, "history_minutes": 5,
            "temp_warn": 75, "temp_critical": 90, "use_warn": 70, "use_critical": 90,
            "claude_daily_budget": 0.0, "graph_recent_days": 3, "graph_stale_days": 60, "ask_model": "sonnet",
            "lessons_stale_days": 30,
            **{f"lessons_show_{b}": b != "relationships"
               for b in ("money", "health", "mindset", "work", "relationships")},
            "focus_extra": 30, "split_sides": "67", "split_tasks": "equal", "split_focus": "equal",
            "top_size": "normal", "routine_autotick": 10}
ANALYTICS = ("focus_days", "focus_weeks", "calendar_weeks", "history_minutes", "graph_recent_days",
             "graph_stale_days", "lessons_stale_days",
             "temp_warn", "temp_critical", "use_warn", "use_critical", "claude_daily_budget")

# Text size is one factor on every font size the dashboard draws (CSS and charts). Large is
# 1.15, not more: Overview already fills a 1080p screen with the bar showing.
TEXT_SCALE = {"small": 0.9, "normal": 1.0, "large": 1.15}


def text_scale(size: str) -> float:
    return TEXT_SCALE.get(size, 1.0)

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


def _page(v):
    return v if isinstance(v, str) and v in PAGES else None


def _bool(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _TRUE:
            return True
        if s in _FALSE:
            return False
    return None


def _interval(v):
    if isinstance(v, bool):                         # True would pass as 1
        return None
    try:
        n = int(float(v)) if not isinstance(v, str) else int(v.strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n in INTERVALS else None


def _choice(allowed):
    def check(v):
        if isinstance(v, str) and v.strip().lower() in allowed:
            return v.strip().lower()
        return None
    return check


def _int(v):
    if isinstance(v, bool):
        return None
    try:
        f = float(v.strip()) if isinstance(v, str) else float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return int(f) if f == f and abs(f) < 1e9 and f == int(f) else None


def _one_of(allowed):
    """An integer that must be one of ``allowed`` (the choices the Settings page offers)."""
    def check(v):
        n = _int(v)
        return n if n in allowed else None
    return check


def _within_float(lo, hi):
    """A number in [lo, hi], fractions allowed (the budget steps by 0.5 M)."""
    def check(v):
        if isinstance(v, bool):
            return None
        try:
            f = float(v.strip()) if isinstance(v, str) else float(v)
        except (TypeError, ValueError, OverflowError):
            return None
        return f if f == f and lo <= f <= hi else None
    return check


def _within(lo, hi):
    def check(v):
        n = _int(v)
        return n if n is not None and lo <= n <= hi else None
    return check


_CHECKS = {"default_page": _page, "animations": _bool, "monitor_interval": _interval, "autostart": _bool,
           "text_size": _choice(TEXT_SIZES), "density": _choice(DENSITIES),
           **{key: _bool for key in SECTION_KEYS},
           "focus_days": _one_of(FOCUS_DAYS), "focus_weeks": _one_of(FOCUS_WEEKS),
           "calendar_weeks": _one_of(CALENDAR_WEEKS), "history_minutes": _one_of(HISTORY_MINUTES),
           "temp_warn": _within(*TEMP_RANGE), "temp_critical": _within(*TEMP_RANGE),
           "use_warn": _within(*USE_RANGE), "use_critical": _within(*USE_RANGE),
           "claude_daily_budget": _within_float(*CLAUDE_BUDGET_RANGE),
           "graph_recent_days": _one_of(GRAPH_RECENT_DAYS), "graph_stale_days": _one_of(GRAPH_STALE_DAYS),
           "ask_model": _choice(ASK_MODELS),
           "lessons_stale_days": _one_of(LESSONS_STALE_DAYS),
           **{f"lessons_show_{b}": _bool
              for b in ("money", "health", "mindset", "work", "relationships")},
           "focus_extra": _within(*FOCUS_EXTRA_RANGE), "split_sides": _choice(SIDE_WEIGHTS),
           "split_tasks": _choice(TASK_WEIGHTS), "split_focus": _choice(FOCUS_WEIGHTS),
           "top_size": _choice(TOP_SCALE),
           "routine_autotick": _within(*ROUTINE_AUTOTICK_RANGE)}


def valid_pair(warn, critical) -> bool:
    """A warning level has to come before the critical one."""
    return warn < critical


def load(path: str | None = None) -> dict:
    """The validated preferences: every key present, never an exception."""
    cfg = dict(DEFAULTS)
    try:
        with open(path or PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError, RecursionError, UnicodeDecodeError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for key, check in _CHECKS.items():
        value = check(raw.get(key)) if key in raw else None
        if value is not None:
            cfg[key] = value
    for warn, critical in PAIRS:                    # an inverted pair is rejected as a pair
        if not valid_pair(cfg[warn], cfg[critical]):
            cfg[warn], cfg[critical] = DEFAULTS[warn], DEFAULTS[critical]
    return cfg


def stamp(path: str | None = None):
    """Changes whenever the file is replaced, created or removed (None = no file)."""
    try:
        return os.stat(path or PATH).st_mtime_ns
    except OSError:
        return None


def history_len(interval: int, minutes: int = HISTORY_SECONDS // 60) -> int:
    """Samples that make ``minutes`` (default five) at this interval: 150, 60, 30 for five."""
    return minutes * 60 // interval
