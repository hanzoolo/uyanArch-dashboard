#!/usr/bin/env python3
"""Dashboard -- personal and system monitoring, full screen on its own workspace.

Built to stay open all session (workspace ``dash``, see hyprland.conf). It
monitors and owns no data: tasks and the Pomodoro live in taskbar_core /
pomodoro_core, the machine readers in controlpanel/sysmon.py. Nothing is
estimated: a reading the machine doesn't expose says "not exposed".

Pages (icon rail):

* **Overview**  everything at a glance, on one surface with no cards: Personal
  performance and Task progress on the left, System health (with Claude usage) on the
  right. Spacing, type and thin rules separate them; a dial of concentric rings
  leads each side.
* **Tasks**     the working page: gui.Manager itself, built on first visit.
* **Routine & stats**  the Daily routine's Items tab (targets, schedule, minutes; Overview only
  ticks) and the statistics tabs Claude / Focus / Routine / Tasks (routine_view + stats_page,
  built on first visit; only the visible tab reads).
* **Note graph** the Obsidian vault as a graph with its link health (notegraph_view.GraphPage),
  built on first visit; it reads the vault only while it is on screen. Editing is Obsidian's.
* **Lessons**   your lessons (the vault's lessons/ folder) as a lane tree by life branch, with
  focus, stale fading and a hover preview (lessontree_view.TreePage). Hidden: no rail button;
  double-click the date/clock in Overview's header, then lessons_gate asks for the page's own
  password; it locks again when you leave the page or the dashboard goes off screen.

Staying cheap, because it is always open:

* GTK's default renderer loads the whole NVIDIA driver into this process
  (196 MiB PSS against 57 with cairo, and it opens /dev/nvidia), so this process
  draws in software. That also means opening it does no work on the dGPU.
* GPU figures come from the file Waybar's sysinfo.sh keeps fresh: no nvidia-smi.
* When Hyprland says the window isn't on screen, only the /proc samples run, so
  the graphs have no gap when you come back. Told by Hyprland's event socket,
  because GTK's is_suspended() stays false on a hidden workspace.
* Overview's status rows are read only while Overview is showing: nbfc, the power
  profile, nmcli, AC and Wi-Fi signal have no other reader, so no other page and no
  hidden window pays for them.
* Claude usage is one read of the cache ai-usage-collect.sh keeps for Waybar: no
  network and no credentials here, so the dashboard adds no polling of its own.
* Rows are built once and updated in place. Rebuilding drawing areas on a timer
  leaked (~7 KiB each refresh): their draw closures keep them alive.

The weekly goal is calculated (7 x the daily goal), not stored. The trends use
the focus log; the machine graphs live in memory, since the window opened.

``dashboard.py [--page overview|tasks|routine|graph|lessons]`` opens the window or switches page
in the running one (GtkApplication). The ``dashboard`` launcher adds the workspace
jump that SUPER+D uses.
"""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import socket
import sys
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timedelta

os.environ.setdefault("GSK_RENDERER", "cairo")      # before GTK loads: see above

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
from gi.repository import Gtk, Gdk, GLib, Gio, Pango, Graphene, Gsk  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "controlpanel"))
import taskbar_core as core  # noqa: E402
import pomodoro_core as pomo  # noqa: E402
import routine_core as routine  # noqa: E402
import notes_core  # noqa: E402
import lessons_view  # noqa: E402  (Overview's lesson slideshow)
import sysmon  # noqa: E402
import design  # noqa: E402  (controlpanel/design.py: the active look's shape + accent)
import charts  # noqa: E402
import dashboard_config as config  # noqa: E402
import apps_view  # noqa: E402  (the APPS view; its process reader starts only when shown)
from charts import (RING_STEPS, Capped, ConcentricRings, DayBars, Meter, RoutineHeat, RoutineStrip,  # noqa: E402
                    Segments, Sparkline, Swatch, UsageHeat)
import gui  # noqa: E402
from gui import Manager, lbl, hbox, vbox, btn  # noqa: E402
gui.HOST_LOADS_CSS = True       # the Tasks page is built inside this window: one stylesheet, ours
from stats_view import (AMBER, BLUE, CLAUDE, CORAL, GREEN, RED, TEXT, TEXT_DIM, DailyChart,  # noqa: E402
                        HeatMap, WeeklyChart, goal_txt)

CSS_PATH = os.path.join(HERE, "style.css")
PAGES = (("overview", "", "Overview"), ("tasks", "", "Tasks & Pomodoro"),
         ("routine", "", "Routine & stats"), ("graph", "", "Note graph"))
# The Lessons page ("lessons") has no rail button on purpose: double-click the date/clock in
# Overview's header (lessons_gate asks for its password). Not in Ctrl+PageUp/Down either.
IC_PLAY, IC_PAUSE = "", ""
IC_SKIP = "\uf051"                    # nf-fa-step_forward: same set as play/pause
IC_TIMER, IC_LOGGED = "\U000F051B", "\U000F02DA"   # nf-md-timer_outline, nf-md-history

GRAPH_RELEASE_S = 60            # the Note graph page is dropped after this long on another page
HISTORY = config.history_len(config.DEFAULTS["monitor_interval"])   # graph samples: 5 minutes; set_history() resizes

# Appearance (Settings > Dashboard): read once, because spacing and chart sizes are fixed when
# the widgets are built. TEXT_K multiplies every font size (the CSS in derive_css, the charts via
# charts.TEXT_SCALE); COMPACT trims gaps and padding, never text (see sp() and COMPACT_CSS).
_APPEARANCE = config.load()
TEXT_K = config.text_scale(_APPEARANCE["text_size"])
COMPACT = _APPEARANCE["density"] == "compact"
# Top row size (Settings › Dashboard, restart to apply): one factor on both dials and the calendar
TOP_K = config.TOP_SCALE[_APPEARANCE["top_size"]]
DIAL = round(280 * TOP_K)       # both Overview dials: the same size keeps the sides level
charts.TEXT_SCALE = TEXT_K
CHART_LABEL = round(11 * TEXT_K, 1)   # px: STATS keeps its own, smaller, in a narrower window
# The consistency calendars draw their legend ("share of goal") to the right of a 27 px grid. At 12
# weeks the grid ends at x=400 and the legend gets the rest of the widget, so that room grows with
# the text. The width is the same for every period (8, 12 or 16 weeks): the column does not move when
# the period or the FOCUS | ROUTINE tab changes. 16 weeks get smaller cells (about 19 px); 8 weeks
# keep 27 px cells and the legend sits right after the grid.
CAL_KEY = round(92 * TEXT_K)          # room for the legend's text
CAL_KEY_GAP = 14                      # grid -> legend, the same 14 the charts use
CAL_WIDTH = round(400 * TOP_K + CAL_KEY)      # 492 at Normal
# Larger text makes every row taller, and Overview is already full height on a 1080p screen
# with the bar showing. The CLAUDE view is the tallest thing on the page (it sets the height
# of the whole right column), so its two charts take the difference: they are vexpand, their
# labels still scale with the text, and at these minimums they still read.
FIT_TRIM = 0 if COMPACT else round(max(0.0, TEXT_K - 1.0) * 80)   # 12 px at Large + Normal, else 0
RAIL_TIP_MS = 150
# Most height a stretchy chart takes (see charts.Capped); only reached when other parts are hidden
CAP_GRAPH, CAP_HISTORY, CAP_BARS, CAP_CLAUDE_CAL = 220, 280, 200, 222
FOCUS_TIPS = ("Focus time today, against the daily goal",
              "Focus time this week, against the weekly goal",
              "Days in the last 7 that reached the goal",
              "Current run of goal days, against your best")
SYSTEM_TIPS = ("CPU load right now", "Memory in use", "GPU load, from Waybar's reading",
               "Space used on /")
VIEW_MS = 200                  # crossfade between SYSTEM, CLAUDE and APPS: that area only
VIEW_COLOURS = {"system": BLUE, "claude": CLAUDE, "apps": GREEN}   # each view's 2 px tab line
USAGE_DIAL = 165                # Claude usage's one dial of two rings
CLAUDE_CACHE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                            "ai-usage", "claude.json")
CLAUDE_STALE = 900              # seconds, and WEEK_LIMITS: the same as Waybar's ai-usage.sh
WEEK_LIMITS = (60, 85)          # percent:   watch, act
WEEK_LEVELS = (CLAUDE, AMBER, RED)
DAILY_TIP = ("Tokens Claude Code used on this PC today, without cache reads. Claude has no "
             "daily limit: the ring fills against your daily budget (SUPER+I > Dashboard), "
             "or your average recorded day while the budget is Auto.")
WEEKLY_TIP = ("Your plan's weekly limit, as Claude reports it. Counts all your Claude use. "
              "The tick is how far through the week you are: fill past it = ahead of an even pace.")
SESSION_TIP = ("Your plan's 5-hour session limit, as Claude reports it: the one you hit first. "
               "It starts with your first message and resets 5 hours later.")
WEEK_SECONDS = 7 * 86400
# Health colours (Settings > Dashboard > Analytics). Rebound by apply_config, which is why every
# user reads the name at call time. The defaults in dashboard_config are 75/90 and 70/90.
TEMP_LIMITS = (_APPEARANCE["temp_warn"], _APPEARANCE["temp_critical"])   # degrees C: watch, act
USE_LIMITS = (_APPEARANCE["use_warn"], _APPEARANCE["use_critical"])      # percent:   watch, act
LEVELS = (BLUE, AMBER, RED)     # a normal machine reading is information, not an achievement
LEVEL_CSS = ("ok", "watch", "act")
HYPR_EVENTS = (b"workspace", b"focusedmon", b"moveworkspace", b"monitor",
               b"openwindow", b"movewindow", b"activespecial")
DASH_WS = "dash"                         # the dashboard's own workspace (hyprland.conf windowrule)
DASH_CLASS = "dev.taskbar.Dashboard"


def dash_actions(lines) -> list[tuple]:
    """What Hyprland events mean for `dash`, without asking Hyprland anything (pure, testable):
      ("evict", addr)                  a window opened on / moved onto `dash` (ours are skipped later)
      ("pull", addr, ws_id, ws_name)   a window moved off `dash`: if it's the dashboard, pull it back
    Event addresses come without 0x, hyprctl's with it."""
    out = []
    for line in lines:
        name, _, data = line.partition(">>")
        if name == "openwindow":                       # ADDR,WSNAME,CLASS,TITLE
            addr, ws_name, *_ = data.split(",", 2) + [""]
            if ws_name == DASH_WS:
                out.append(("evict", "0x" + addr))
        elif name == "movewindowv2":                   # ADDR,WSID,WSNAME
            addr, ws_id, ws_name = (data.split(",", 2) + ["", ""])[:3]
            if ws_name == DASH_WS:
                out.append(("evict", "0x" + addr))
            else:
                try:
                    out.append(("pull", "0x" + addr, int(ws_id), ws_name))
                except ValueError:
                    pass
    return out


def text(s="", css=None, ellipsize=False, xalign=0.0):
    """A one-line label: lbl() wraps, which makes live numbers reflow the cards."""
    w = lbl(s, css, xalign)
    w.set_wrap(False)
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.END)
        w.set_hexpand(True)
    return w


def scroll_to_end(scroll: Gtk.ScrolledWindow) -> None:
    """Show the bottom of a list that just got a row. Setting the value at once is capped at
    the old height (the new row isn't laid out yet), so follow the next height changes too."""
    adj = scroll.get_vadjustment()

    def end(a):
        a.set_value(a.get_upper() - a.get_page_size())

    hid = adj.connect("changed", end)
    GLib.timeout_add(500, lambda: adj.disconnect(hid) or False)
    end(adj)


def section(title: str, css="dash-section") -> Gtk.Box:
    """A named group on the page: a heading, then its content. No box: spacing,
    the type and rule() do the separating."""
    box = vbox(gap(14), css)
    box.set_hexpand(True)
    box.append(text(title.upper(), "dash-section-title"))
    return box


def rule() -> Gtk.Separator:
    """The one hairline between groups."""
    sep = Gtk.Separator()
    sep.add_css_class("dash-rule")
    return sep


def gap(n: int) -> int:
    """A vertical gap between rows or blocks. Compact takes 30 % off, never below 4 px:
    these are the gaps that make the page tall, and the text and controls between them stay
    the same size, so nothing gets harder to read or to hit."""
    return max(4, round(n * 0.7)) if COMPACT else n


def hgap(n: int) -> int:
    """A horizontal gap between columns. Trimmed less than a vertical one (20 %): the page has
    room across and the columns give text more width, which Large needs."""
    return round(n * 0.8) if COMPACT else n


# Compact's stylesheet half: only paddings, margins and row heights, no font size and no colour
# (themes keep working, and style.css stays the single source of both). Appended after the
# shipped rules, so each line replaces the value of the rule it names there.
COMPACT_CSS = """
.dash-page { padding: 10px 24px 12px 24px; }
.dash-head { padding-bottom: 8px; }
.dash-left  { padding: 12px 24px 0 0; }
.dash-right { padding: 12px 0 0 24px; }
separator.dash-rule { margin: 2px 0; }
.dash-subhead { padding-bottom: 4px; }
.dash-status { padding: 2px 0; }
checkbutton.routine-check { min-height: 26px; padding: 2px 0; }
"""


# Section visibility, stylesheet half: when only one side of Overview is showing it has no
# neighbour to be separated from, so its divider line and the padding that sat beside it go.
SECTIONS_CSS = """
.dash-right.dash-solo { border-left: none; padding-left: 0; }
.dash-left.dash-solo { padding-right: 0; }
"""


def derive_css(css: str) -> str:
    """The shipped stylesheet with the Appearance preferences applied. style.css stays the one
    source of sizes and colours (it is a theme target, so it is never edited for this): every
    ``font-size: Npx`` is multiplied by the text factor, and Compact appends a block of
    spacing-only overrides. Nothing here names a colour."""
    if TEXT_K != 1.0:
        css = re.sub(r"font-size:\s*(\d+(?:\.\d+)?)px",
                     lambda m: f"font-size: {max(8, round(float(m.group(1)) * TEXT_K))}px", css)
    return design.derive(css + (COMPACT_CSS if COMPACT else "") + SECTIONS_CSS, "dashboard")


class Shares(Gtk.Widget):
    """Children side by side, each as wide as its weight's share (2026-11-24: the layout
    preferences set the weights live). Two uses:

    - ``centre_lone=True`` -- the page's two sides (was ``Sides``): shares are of *all* the
      weights, so a side that is the only one showing keeps its own share and sits in the middle
      instead of being stretched across the window (a Grid can't: it drops empty columns).
    - rows (TODOs | routine | notes, the focus charts): the *showing* children share the width,
      minus ``spacing`` between them. Equal weights are exactly a homogeneous Gtk.Box, rounding
      included (spare pixels go to the first children), so the default layout did not move.

    Minimum width is the one that gives every child at least its own minimum at its share, so
    a child with a wide minimum widens the whole row (the homogeneous-row trap, still true)."""

    def __init__(self, weights=(1, 1), spacing: int = 0, centre_lone: bool = False):
        super().__init__()
        self._kids, self._w = [], tuple(weights)
        self._sp, self._centre = spacing, centre_lone
        self.set_hexpand(True)

    def append(self, child: Gtk.Widget) -> None:
        child.set_parent(self)
        self._kids.append(child)

    add = append

    def set_weights(self, weights) -> None:
        weights = tuple(weights)
        if weights != self._w:
            self._w = weights
            self.queue_resize()

    def _showing(self):
        return [(i, k) for i, k in enumerate(self._kids) if k.get_visible()]

    def _widths(self, width: int, showing) -> list:
        """Each showing child's width at ``width``."""
        if not showing:
            return []
        if self._centre:
            unit = width / sum(self._w)
            return [round(unit * self._w[i]) for i, _k in showing]
        avail = max(0, width - self._sp * (len(showing) - 1))
        total = sum(self._w[i] for i, _k in showing)
        out = [int(avail * self._w[i] // total) for i, _k in showing]
        for j in range(avail - sum(out)):            # leftover pixels, first children first
            out[j % len(out)] += 1
        return out

    def do_get_request_mode(self):
        # the children hold wrapping labels (the focus chart footnotes): their height depends on
        # the width they get, so be asked for a height at a width, or GTK asks at -1 (natural
        # width, one line) and a wrapped second line is clipped
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation, for_size):
        showing = self._showing()
        if not showing:
            return 0, 0, -1, -1
        least = nat = 0
        if orientation == Gtk.Orientation.HORIZONTAL:
            total = sum(self._w) if self._centre else sum(self._w[i] for i, _k in showing)
            gaps = 0 if self._centre else self._sp * (len(showing) - 1)
            for i, kid in showing:
                k_min, k_nat, _a, _b = kid.measure(orientation, -1)
                frac = self._w[i] / total
                least, nat = max(least, k_min / frac), max(nat, k_nat / frac)
            up = int if self._centre else math.ceil          # Sides truncated; rows round up
            return up(least) + gaps, up(nat) + gaps, -1, -1
        widths = self._widths(for_size, showing) if for_size >= 0 else [-1] * len(showing)
        for (i, kid), w in zip(showing, widths):
            if w >= 0:                               # never below the child's own minimum (rounding)
                w = max(w, kid.measure(Gtk.Orientation.HORIZONTAL, -1)[0])
            k_min, k_nat, _a, _b = kid.measure(orientation, w)
            least, nat = max(least, k_min), max(nat, k_nat)
        return int(least), int(nat), -1, -1

    def do_size_allocate(self, width, height, baseline):
        showing = self._showing()
        widths = self._widths(width, showing)
        x = (width - widths[0]) / 2 if self._centre and len(showing) == 1 else 0
        for (_i, kid), w in zip(showing, widths):
            kid.allocate(w, height, -1, Gsk.Transform().translate(Graphene.Point().init(round(x), 0)))
            x += w + (0 if self._centre else self._sp)

    def do_dispose(self):
        for kid in self._kids:
            kid.unparent()
        self._kids = []
        Gtk.Widget.do_dispose(self)


FocusBox, activatable = gui.FocusBox, gui.activatable     # keyboard access (2026-11-28)


def clickable(widget: Gtk.Widget, on_click, tooltip: str) -> None:
    """A card that opens the page it summarises: no button, just a hand cursor. Also
    keyboard-operable (``activatable``): pass a FocusBox, not a plain Box or a label."""
    activatable(widget, on_click)
    click = Gtk.GestureClick()
    click.connect("released", lambda *_: on_click())
    widget.add_controller(click)
    widget.set_cursor_from_name("pointer")
    widget.set_tooltip_text(tooltip)


def level(value: float | None, limits: tuple[int, int]) -> int:
    """0 fine, 1 watch, 2 act. No reading is not a problem."""
    if value is None:
        return 0
    return 2 if value >= limits[1] else 1 if value >= limits[0] else 0


def tone(lv: int, ring: int) -> tuple:
    """(colour, strength) of a system ring: its step of blue, or a full warning."""
    return (LEVELS[lv], 1.0) if lv else (LEVELS[0], RING_STEPS[ring])


def rate(bytes_s: float | None) -> str:
    if bytes_s is None:
        return "—"
    for unit, size in (("GB/s", 1e9), ("MB/s", 1e6), ("KB/s", 1e3)):
        if bytes_s >= size:
            return f"{bytes_s / size:.1f} {unit}"
    return f"{bytes_s:.0f} B/s"


# --------------------------------------------------------------------------- #
# the numbers -- no GTK, so they can be checked against the log on their own   #
# --------------------------------------------------------------------------- #
def focus_figures(settings: dict, ref: datetime | None = None) -> dict:
    """Everything the Overview says about focus, from the log and the goal."""
    ref = ref or pomo.now()
    entries = pomo.load_log()
    totals = pomo.daily_totals(entries)
    goal = int(settings["goal"] or 0)
    summ = pomo.summary(settings_=settings)

    day = ref.date()
    monday = day - timedelta(days=day.weekday())
    prev_monday = monday - timedelta(weeks=1)
    cutoff = ref - timedelta(weeks=1)
    week_done = sum(v["done"] for d, v in totals.items() if d >= monday.isoformat())
    # same point last week: days are bucketed by start, like everywhere else
    prev = sum(int(e["seconds"]) for e in entries
               if prev_monday.isoformat() <= e["start"][:10]
               and datetime.fromisoformat(e["start"]) < cutoff)

    last7 = pomo.series(totals, 7, day)
    return {**summ, "totals": totals, "goal": goal, "week_goal": goal * 7,
            "week_done": week_done, "prev_week_seconds": prev,
            "avg7": sum(sec for _d, sec in last7) / 7,
            "met7": sum(1 for _d, sec in last7 if goal and sec >= goal)}


def _attention(ref):
    """Sort key for the TODOs & Assignments list: overdue, then soonest, then no deadline."""
    def key(t):
        d = core.parse_dt(t["deadline"])
        return (0, d) if d and d <= ref else (1, d) if d else (2, datetime.max)
    return key


def task_figures(store, ref: datetime | None = None) -> dict:
    """Counts come from tasks.json as it stands. Deleting a task erases it, so
    "done" can only mean completed tasks still in the list."""
    ref = ref or core.now()
    pending = store.pending()
    week_ago = ref - timedelta(days=7)
    done = [t for t in store.data["tasks"] if t["completed_at"]
            and (core.parse_dt(t["completed_at"]) or datetime.min) >= week_ago]
    dated = [t for t in pending if t["deadline"]]
    overdue = [t for t in dated if core.deadline_state(core.parse_dt(t["deadline"]), ref) == "red"]
    return {"pending": len(pending), "overdue": len(overdue), "done7": len(done),
            "work": sorted(pending, key=_attention(ref))}      # TODOs and Assignments, mixed


def tokens(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else f"{n:.0f}"


def since(seconds: float) -> str:
    return ("just now" if seconds < 90 else f"{seconds // 60:.0f} min ago" if seconds < 3600
            else f"{seconds // 3600:.0f} h ago" if seconds < 86400
            else f"{seconds // 86400:.0f} d ago")


def countdown(seconds: float) -> str:
    d, h, m = seconds // 86400, seconds % 86400 // 3600, seconds % 3600 // 60
    return ("now" if seconds <= 0 else f"{d:.0f}d {h:.0f}h" if d else f"{h:.0f}h {m:.0f}m" if h
            else f"{m:.0f}m")


def claude_reading() -> dict | None:
    try:
        with open(CLAUDE_CACHE, encoding="utf-8") as f:
            reading = json.load(f)
    except (OSError, ValueError):
        return None
    return reading if isinstance(reading, dict) else None


def _window(c: dict, name: str, ref: datetime) -> dict:
    """One metered window (session, weekly): percent, severity and reset, or Nones."""
    w = (c.get("windows") or {}).get(name) or {}
    try:
        resets = datetime.fromisoformat(w["resets_at"]).astimezone() if w.get("resets_at") else None
    except (TypeError, ValueError):
        resets = None
    pct = w.get("percent") if w.get("available") else None
    pct = float(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None
    severity, ended = w.get("severity") or "normal", False
    if pct is not None and resets and resets <= ref:   # the window ended after the last reading:
        pct, resets, severity, ended = 0.0, None, "normal", True   # its severity ended with it
    return {"pct": pct, "ended": ended,
            "severity": severity, "resets": resets,
            "reset_in": (resets - ref).total_seconds() if resets else None}


WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def claude_calendar_stats(history: dict, first: str | None, ref) -> dict:
    """The four readings beside the Claude 12-week calendar, over the calendar's own window
    (Monday eleven weeks before this week's, to ``ref``, a date), from recorded days only (on
    or after ``first``): a later day missing from the history is a recorded zero, an earlier
    one is no record. Values are None when there is nothing to say yet."""
    start = ref - timedelta(days=ref.weekday()) - timedelta(weeks=11)
    try:                                      # a malformed date in the cache reads as no record
        start = max(start, datetime.strptime(first, "%Y-%m-%d").date()) if first else start
    except (TypeError, ValueError):
        first = None
    days = [start + timedelta(days=i) for i in range((ref - start).days + 1)] if first else []
    used = [d for d in days if history.get(d.isoformat(), 0) > 0]
    # streak: today counts once used; until then the run ending yesterday still stands
    run, d = 0, ref if history.get(ref.isoformat(), 0) > 0 else ref - timedelta(days=1)
    while d >= start and history.get(d.isoformat(), 0) > 0:
        run, d = run + 1, d - timedelta(days=1)
    best = cur = 0
    for d in days:
        cur = cur + 1 if history.get(d.isoformat(), 0) > 0 else 0
        best = max(best, cur)
    weekday = None
    if len(days) >= 14:                       # two of every weekday before naming one
        totals, seen = [0] * 7, [0] * 7
        for d in days:
            totals[d.weekday()] += history.get(d.isoformat(), 0)
            seen[d.weekday()] += 1
        means = [t / n if n else 0 for t, n in zip(totals, seen)]
        if max(means) > 0:
            weekday = WEEKDAYS[means.index(max(means))]   # a tie goes to the earlier weekday
    return {"recorded": len(days), "active": len(used),
            "streak": run if days else None, "best": best if days else None,
            "avg": sum(history[d.isoformat()] for d in used) / len(used) if used else None,
            "weekday": weekday}


def claude_figures(c: dict, ref: datetime | None = None, budget: float = 0.0) -> dict:
    """The session and the week against the plan's limits, today against your daily budget
    (``budget``, millions of tokens) or, when that is 0 (Auto), your own average. Claude
    publishes no daily limit, so with neither there is no daily percentage at all. The
    tokens are local (Claude Code here); only session and week are metered."""
    ref = ref or datetime.now().astimezone()
    local = c.get("local_usage") or {}
    week, session = _window(c, "weekly", ref), _window(c, "session", ref)
    daily, today = local.get("daily"), ref.date()
    days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    first = min(daily) if daily else None
    earlier = [n for day, n in (daily or {}).items()
               if days[0].isoformat() <= day < today.isoformat() and n]
    bars = []
    for day in days:
        value = (daily.get(day.isoformat(), 0) if first and day.isoformat() >= first else None)
        bars.append(("Today" if day == today else day.strftime("%a"), value,
                     f"{day:%A %-d %b}: " + ("nothing recorded" if value is None
                                             else f"{value:,} tokens")))
    pace = (max(0.0, min(1.0, 1 - week["reset_in"] / WEEK_SECONDS))
            if week["reset_in"] is not None else None)
    average = sum(earlier) / len(earlier) if earlier else None
    budget_tokens = budget * 1e6 if budget and budget > 0 else None
    try:
        age = (ref - datetime.fromisoformat(c["updated_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        age = None
    return {"today": daily.get(today.isoformat(), 0) if daily is not None else None,
            "average": average, "budget": budget_tokens, "day_ref": budget_tokens or average,
            "bars": bars,
            "history": {d: n for d, n in (daily or {}).items() if isinstance(n, int)},
            "first": first,
            "since": first if first and first > days[0].isoformat() else None,
            "week": week["pct"], "severity": week["severity"], "week_ended": week["ended"],
            "resets": week["resets"], "reset_in": week["reset_in"], "pace": pace,
            "session": session["pct"], "session_severity": session["severity"],
            "session_ended": session["ended"],
            "session_resets": session["resets"], "session_reset_in": session["reset_in"],
            "plan": (c.get("plan") or "").title(), "age": age,
            "ok": bool(c.get("ok")), "error": c.get("error")}


class Machine:
    """The one sampler. sample() is cheap, always runs and feeds the graphs; the
    *_reading() methods are slow and return values for apply() on the main thread."""

    def __init__(self, interval: int = config.DEFAULTS["monitor_interval"],
                 minutes: int = config.DEFAULTS["history_minutes"]):
        self._cpu, self._net = sysmon.CpuLoad(), sysmon.NetRates()
        self.interval, self.minutes = interval, minutes
        self.h_cpu, self.h_temp = self._hist(), self._hist()
        self.h_down, self.h_up = self._hist(), self._hist()
        self.load = self.temp = self.ghz = self.mem = None
        self.down = self.up = None
        self.iface = self.signal = self.gpu = None
        self.gpu_asleep = False
        self.fans: list[dict] = []
        self.disks: dict[str, dict] = {}
        self.link_name = self.profile = self.ac = None
        self.claude = None
        # Which of the optional readings something on screen still shows (Overview.needs()).
        # CPU, memory, GPU, disk and network always run: the health line in the header uses them.
        self.need = {"fans": True, "claude": True, "wifi": True, "power": True}

    def _hist(self):
        return deque(maxlen=config.history_len(self.interval, self.minutes))

    def set_interval(self, interval: int) -> None:
        """A new sampling interval: the graphs still cover five minutes. Samples taken at
        the old spacing are dropped rather than redrawn on a false time axis; the graphs
        fill from the right, as they do when the window opens."""
        if interval == self.interval:
            return
        self.interval = interval
        self._reset_history()

    def set_minutes(self, minutes: int) -> None:
        """How much the graphs show (1 / 5 / 15 minutes). Same rule as a new interval: the old
        samples are dropped and the graphs start again from the right."""
        if minutes == self.minutes:
            return
        self.minutes = minutes
        self._reset_history()

    def _reset_history(self) -> None:
        self.h_cpu, self.h_temp = self._hist(), self._hist()
        self.h_down, self.h_up = self._hist(), self._hist()

    def sample(self, status=True) -> None:
        """``status``: also read what only Overview's rows show."""
        self.load = self._cpu.sample()
        self.temp, self.ghz, self.mem = (sysmon.cpu_temp_c(), sysmon.cpu_freq_ghz(),
                                         sysmon.memory())
        self.iface, self.down, self.up = self._net.sample()
        self.gpu_asleep = sysmon.gpu_asleep()
        self.gpu = None if self.gpu_asleep else sysmon.gpu_cached()
        if status:
            self.refresh_status()

        for hist, value in ((self.h_cpu, self.load), (self.h_temp, self.temp),
                            (self.h_down, self.down), (self.h_up, self.up)):
            if value is not None:
                hist.append(value)

    def refresh_status(self) -> None:
        """The two cheap rows only Overview's panels show (Wi-Fi signal, AC): skipped while
        neither the network graph nor the power list is on screen."""
        if self.need["wifi"]:
            self.signal = sysmon.wifi_signal(self.iface) if self.iface else None
        if self.need["power"]:
            self.ac = sysmon.ac_online()

    @property
    def mem_pct(self) -> float | None:
        return 100 * self.mem["used"] / self.mem["total"] if self.mem else None

    def gpu_value(self, key: str) -> float | None:
        g = self.gpu
        return g[key] if g and not g["stale"] else None

    @staticmethod
    def fans_reading() -> dict:
        return {"fans": sysmon.nbfc_fans()}

    def slow_reading(self) -> dict:
        """Disks always (the dial and the health line use them); the rest only for a panel
        that is showing, so a hidden section costs no subprocess and no file read."""
        reading = {"disks": {m: d for m in sysmon.mounts() if (d := sysmon.disk(m))}}
        if self.need["power"]:
            reading["profile"] = sysmon.power_profile()
        if self.need["claude"]:
            reading["claude"] = claude_reading()
        if self.need["wifi"]:
            reading["link_name"] = sysmon.net_name(self.iface) if self.iface else None
        return reading

    def apply(self, reading: dict) -> None:
        for key, value in reading.items():
            setattr(self, key, value)

    # -- health -------------------------------------------------------------- #
    def cpu_level(self) -> int:
        # the ring is live, but a one-sample spike isn't a warning: use the 10 s mean
        # (5 samples at 2 s; fewer at a longer interval, down to the latest one at 10 s)
        recent = list(self.h_cpu)[-max(1, round(10 / self.interval)):]
        steady = sum(recent) / len(recent) if recent else None
        return max(level(steady, USE_LIMITS), level(self.temp, TEMP_LIMITS))

    def gpu_level(self) -> int:
        return max(level(self.gpu_value("util"), USE_LIMITS),
                   level(self.gpu_value("temp"), TEMP_LIMITS))

    def disk_level(self) -> int:
        return max((level(d["pct"], USE_LIMITS) for d in self.disks.values()), default=0)

    def status(self) -> tuple[int, str]:
        """(worst level, what to say)."""
        flags = []
        if self.cpu_level():
            flags.append((self.cpu_level(), f"CPU {self.temp or 0:.0f}°C"))
        if level(self.mem_pct, USE_LIMITS):
            flags.append((level(self.mem_pct, USE_LIMITS), f"RAM {self.mem_pct:.0f}%"))
        if self.gpu_level():
            flags.append((self.gpu_level(), f"GPU {self.gpu_value('temp') or 0:.0f}°C"))
        if self.disk_level():
            flags.append((self.disk_level(), "storage nearly full"))
        if not self.iface:
            flags.append((1, "offline"))
        flags.sort(key=lambda f: -f[0])
        msg = " · ".join(f[1] for f in flags) if flags else "All readings normal"
        if not self.gpu_asleep and self.gpu_value("util") is None:
            msg += " · no GPU reading"
        return (flags[0][0] if flags else 0), msg


# --------------------------------------------------------------------------- #
# shared widgets                                                               #
# --------------------------------------------------------------------------- #
class StatusLine(Gtk.Box):
    """The health summary: a state dot and what to say. Fine stays quiet; only a
    warning colours the words."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.dot, self.msg = text("●"), text("")
        self.append(self.dot)
        self.append(self.msg)

    def set(self, lv: int, msg: str):
        self.dot.set_css_classes(["dash-dot", LEVEL_CSS[lv]])
        self.msg.set_css_classes(["dash-status-text", LEVEL_CSS[lv]])
        self.msg.set_text(msg)


class RingLegend(Gtk.Grid):
    """The readings beside a dial: key, name, value, detail. Rows follow the rings,
    outermost first; a row left without a key is a figure that has no ring. Pointing
    at a row picks out its ring, and a picked ring brightens its row."""

    def __init__(self, names: tuple[str, ...], dial: ConcentricRings, row_spacing: int):
        super().__init__(row_spacing=row_spacing, column_spacing=10)
        self.set_valign(Gtk.Align.CENTER)
        self.set_hexpand(True)
        self._rows = []
        for i, name in enumerate(names):
            key, value = Swatch(), text("", "dash-legend-value", xalign=1.0)
            title, detail = text(name, "subtle"), text("", "hint", ellipsize=True)
            for col, w in enumerate((key, title, value, detail)):
                self.attach(w, col, i, 1, 1)
            self._rows.append((key, title, value, detail))
        for i, tip in enumerate(dial.tips):
            self.set_row_tooltip(i, tip)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, _x, y: dial.pick(self._ring_row(y, dial)))
        motion.connect("leave", lambda _c: dial.pick(None))
        self.add_controller(motion)
        dial.on_hot = self._mark

    def _ring_row(self, y: float, dial: ConcentricRings) -> int | None:
        gap = self.get_row_spacing()
        row = int((y + gap / 2) / (self.get_height() + gap) * len(self._rows))
        return row if row < len(dial.names) else None

    def _mark(self, ring: int | None):
        for i, row in enumerate(self._rows):
            for w in row[1:]:
                (w.add_css_class if i == ring else w.remove_css_class)("hot")

    def set_row(self, i: int, value: str, detail="", tone: tuple | None = None):
        key, _title, val, det = self._rows[i]
        val.set_text(value)
        det.set_text(detail)
        if tone:
            key.set(*tone)

    def set_row_tooltip(self, i: int, tip: str):
        for w in self._rows[i][1:]:
            w.set_tooltip_text(tip)


class RailTip:
    """A page's name beside its rail icon. GTK's tooltip takes 500 ms and opens under
    the icon, over the page; this one opens next to it, almost at once."""

    def __init__(self, button: Gtk.Button, name: str):
        self._timer = None
        self.pop = Gtk.Popover(position=Gtk.PositionType.RIGHT, has_arrow=False, autohide=False,
                               can_focus=False)
        self.pop.add_css_class("dash-tip")
        self.pop.set_child(text(name))
        self.pop.set_parent(button)
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda *_: self._arm())
        motion.connect("leave", lambda *_: self.hide())
        button.add_controller(motion)
        button.set_cursor_from_name("pointer")
        # keyboard (2026-11-28): Tab / arrows onto the icon name the page too. Only when focus is
        # being shown, so a mouse click or returning to the workspace doesn't pop it up.
        focus = Gtk.EventControllerFocus()
        focus.connect("enter", lambda c: self._arm() if (r := c.get_widget().get_root())
                      and r.get_focus_visible() else None)
        focus.connect("leave", lambda *_: self.hide())
        button.add_controller(focus)

    def _arm(self):
        self.hide()
        self._timer = GLib.timeout_add(RAIL_TIP_MS, self._show)

    def _show(self):
        self._timer = None
        self.pop.popup()
        return False

    def hide(self):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = None
        self.pop.popdown()


class History(Gtk.Box):
    """A graph with its live value on the title line and a footnote. Two-line graphs
    name their lines in ``keys``: (name, colour) each, in the order they are drawn."""

    def __init__(self, title: str, ymax: float | None = None, height=70, keys: tuple = ()):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=gap(6))
        self.set_hexpand(True)
        self.set_vexpand(True)
        head = hbox(8)
        head.append(text(title, "dash-label", ellipsize=True))
        self.value = text("", "dash-reading")
        head.append(self.value)
        self.append(head)
        self.spark = Sparkline(HISTORY, height=height, ymax=ymax)
        self.capped = Capped(self.spark, CAP_GRAPH)
        self.append(self.capped)
        foot = hbox(12)
        self.note = text("", "hint", ellipsize=True)
        foot.append(self.note)
        self.keys = []
        for name, colour in keys:
            pair, key = hbox(6), Swatch(8, 8)
            key.set(colour)
            pair.append(key)
            pair.append(text(name, "hint"))
            foot.append(pair)
            self.keys.append(key)
        self.append(foot)


class MeterList(Gtk.Box):
    """Rows of name, value and an optional bar. Rows are made once and reused."""

    def __init__(self, sp=10):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=gap(sp))
        self._rows: list[tuple] = []

    def fill(self, items: list[tuple]) -> None:
        """(name, value, frac | None[, colour[, marker]]) per row."""
        while len(self._rows) < len(items):
            row, head = vbox(5), hbox(8)
            name, value = text("", "subtle", ellipsize=True), text("")
            head.append(name)
            head.append(value)
            bar = Meter()
            row.append(head)
            row.append(bar)
            self.append(row)
            self._rows.append((row, name, value, bar))
        for i, (row, name, value, bar) in enumerate(self._rows):
            row.set_visible(i < len(items))
            bar.set_visible(i < len(items) and items[i][2] is not None)
            if i < len(items):
                label, reading, frac, *rest = items[i]
                name.set_text(label)
                value.set_text(reading)
                if frac is not None:
                    bar.set(frac, rest[0] if rest else BLUE, rest[1] if len(rest) > 1 else None)


PLAY_TIP = "Start a Pomodoro on this"
RESUME_TIP = "Resume the Pomodoro on this"
UNSELECT_TIP = "Unselect: the Pomodoro keeps running, on no item"
ON_POMODORO_CHANGE = None           # Overview sets this: redraw at once after a play click


def run_pomodoro(kind: str, ident: str) -> None:
    """Start (or move) the Pomodoro onto an existing item, by reference: a TODO or
    Assignment (kind "task") or a routine item. Clicking the item the Pomodoro is
    already running on unselects it (like the Tasks page's ×): the timer keeps running and
    the minutes so far are credited to the item. On an item that is only selected (stopped,
    or paused / waiting after a break) the click starts or resumes it instead (2026-11-28:
    it used to unselect, so ▶ after Stop left the Pomodoro idle). The item itself is never
    changed, and a finished session never completes it; that stays its own action."""
    try:
        with core.Store().locked() as s:
            p = pomo.record(s)
            current = (("task", p["task"]) if p.get("task")
                       else ("routine", p["routine"]) if p.get("routine") else None)
            running = p["active"] and p["cd_state"] == "running"
            if running and current == (kind, ident):
                pomo.set_task(s, None)
            else:
                (pomo.start_routine if kind == "routine" else pomo.start)(s, ident)
    except (KeyError, ValueError):
        pass
    if ON_POMODORO_CHANGE:
        ON_POMODORO_CHANGE()


def play_mode(current: tuple | None, key: tuple) -> str | None:
    """"running" / "paused" if the Pomodoro is on this item, else None. ``current`` is
    (kind, id, mode) while a Pomodoro is active, None when idle."""
    return current[2] if current and current[:2] == key else None


def mark_play(b: Gtk.Button, mode: str | None) -> None:
    """Light the play button of the item the Pomodoro is running on (its click unselects);
    outline it while paused on that item (its click resumes); plain otherwise (starts)."""
    (b.add_css_class if mode == "running" else b.remove_css_class)("on")
    (b.add_css_class if mode == "paused" else b.remove_css_class)("paused")
    b.set_tooltip_text({"running": UNSELECT_TIP, "paused": RESUME_TIP}.get(mode, PLAY_TIP))


def play_button(kind: str, ident: str, tip=PLAY_TIP) -> Gtk.Button:
    b = btn(IC_PLAY, "dash-play", on_click=lambda: run_pomodoro(kind, ident), tooltip=tip)
    b.set_valign(Gtk.Align.CENTER)
    b.set_cursor_from_name("pointer")
    return b


def focus_badge(label: Gtk.Label, key: tuple, focus: dict) -> None:
    sec = focus.get(key, 0)
    label.set_text(f"{IC_LOGGED} {pomo.hm(sec)}" if sec >= 60 else "")
    label.set_tooltip_text(f"Logged: {pomo.hm(sec)} of focus on this in total, from the Pomodoro log "
                           "(not a timer)" if sec >= 60 else None)


class _ItemRows(Gtk.Box):
    """Base: rows with a play button that is lit while the Pomodoro is on that item."""

    SLOTS = 6

    def _mark(self, row_buttons: list, current: tuple | None) -> None:
        for key, b in row_buttons:
            mark_play(b, play_mode(current, key))


def short_rel(d: datetime) -> str:
    """Time left in one unit for a narrow column: "2d", "5h", "40m", or "late" once overdue.
    The full text ("2d 22h left") is the label's tooltip."""
    secs = (d - core.now()).total_seconds()
    return "late" if secs <= 0 else core.humanise(secs, short=True)


class WorkList(_ItemRows):
    """Pending TODOs and Assignments in one list, told apart by a type chip (TODO blue,
    ASGN amber: the Tasks page's own badge classes). Each row: chip, title, checklist
    progress, focus time, time left in its deadline colour, and a play button. Overdue
    first, then soonest, then no deadline. Never writes to the task store."""

    SLOTS = 7
    KINDS = {"todo": ("TODO", "type-todo", "TODO"),
             "assignment": ("ASGN", "type-assignment", "Assignment")}

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=gap(12))
        self._empty = text("Nothing pending", "hint")
        self.append(self._empty)
        self._rows = []
        for _ in range(self.SLOTS):
            row = hbox(10)
            chip = text("", "type-badge")
            chip.set_width_chars(4)
            chip.set_xalign(0.5)
            chip.set_valign(Gtk.Align.CENTER)
            title, prog = text("", "dash-item", ellipsize=True), text("", "hint")
            badge, rel = text("", "hint"), text("", "dash-dl")
            prog.set_width_chars(4)
            badge.set_width_chars(7)
            rel.set_width_chars(4)              # compact ("2d", "late"); full text in its tooltip
            for w in (prog, badge, rel):
                w.set_xalign(1.0)
            holder = Gtk.Box()
            for w in (chip, title, prog, badge, rel, holder):
                row.append(w)
            self.append(row)
            self._rows.append([row, chip, title, prog, badge, rel, holder, None])
        self._more = text("", "hint")
        self.append(self._more)

    def fill(self, tasks: list[dict], focus: dict, current: tuple | None) -> None:
        self._empty.set_visible(not tasks)
        for i, r in enumerate(self._rows):
            row, chip, title, prog, badge, rel, holder, old = r
            row.set_visible(i < len(tasks))
            if i >= len(tasks):
                continue
            t = tasks[i]
            if old != t["id"]:                  # rebuild the button only when the row's item changes
                while (c := holder.get_first_child()) is not None:
                    holder.remove(c)
                holder.append(play_button("task", t["id"]))
                r[7] = t["id"]
            word, css, tip = self.KINDS.get(t["type"], self.KINDS["todo"])
            chip.set_text(word)
            chip.set_css_classes(["type-badge", css])
            chip.set_tooltip_text(tip)
            done, total = core.checklist_stats(t.get("description"))
            title.set_text(t["title"])
            prog.set_text(f"{done}/{total}" if total else "")
            focus_badge(badge, ("task", t["id"]), focus)
            d = core.parse_dt(t["deadline"])
            rel.set_text(short_rel(d) if d else "")
            rel.set_tooltip_text(core.deadline_rel(d) if d else None)
            rel.set_css_classes(["dash-dl", f"dl-{core.deadline_state(d)}"] if d else ["dash-dl"])
            mark_play(holder.get_first_child(), play_mode(current, ("task", t["id"])))
        more = len(tasks) - self.SLOTS
        self._more.set_visible(more > 0)
        self._more.set_text(f"+ {more} more")


class RoutinePanel(Gtk.Box):
    """The Daily routine: today's scheduled checklist with progress and a 14-day strip.
    Each row says what finishing it means (today's own target, else its weekday's, else its
    "done when"); an item with none says so. Editing lives on the Routine page (routine_view, 2026-11-25): Edit, a
    target line or "set a target" opens it. Ticking and ▶ stay here. Data is routine.json only.
    Rows are rebuilt when the list, the ticks, the targets or the Pomodoro item change."""

    def __init__(self, open_page=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=gap(9))
        self.r = routine.Routine()
        self.open_page = open_page or (lambda *_a, **_k: None)
        self._sig, self._building = None, False
        self.focus, self.current = {}, None

        head = hbox(8, "dash-subhead")
        head.append(text("Daily routine", "dash-sub"))
        self.count = text("", "dash-legend-value")
        head.append(self.count)
        head.append(Gtk.Box(hexpand=True))
        self.edit = btn("Edit", "dash-edit", on_click=lambda: self._later(self.open_page, "routine"),
                        tooltip="Open the Routine page: add, rename, set targets, schedule, pause, "
                                "reorder or remove items")
        self.edit.set_valign(Gtk.Align.CENTER)
        head.append(self.edit)
        self.append(head)
        self.head = head                        # Overview levels the top-row headings with it
        self.bar = Meter()
        self.append(self.bar)

        self.rows = vbox(gap(7))
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         propagate_natural_height=True, max_content_height=208,
                                         vexpand=True)      # the strip sits at the column's bottom
        self.scroll.set_overlay_scrolling(False)   # a lane of its own: an overlay bar sat on the ▶ buttons
        self.scroll.set_child(self.rows)
        self.append(self.scroll)

        # The strip is the column's last line, level with the Notes add bar (Overview._level gives
        # it that bar's height). Its "last 14 days" summary is in the tooltip (2026-11-11).
        self.strip = RoutineStrip(height=14)
        self.append(self.strip)
        self.refresh(force=True)

    # -- reading ------------------------------------------------------------- #
    def _signature(self) -> tuple:
        return (routine.today(), self.current,
                tuple((i["id"], i["title"], tuple(i.get("days") or ()), i.get("enabled") is not False,
                       routine.Routine.minutes_for(i), self.r.target_for(i))
                      for i in self.r.items),
                tuple(sorted(self.r.done_ids())), tuple(sorted(self.focus.items())))

    def refresh(self, force=False) -> None:
        self.r.reload()
        if self.r.needs_stamp() and not self.r.damaged:   # today's record, once; never over a damaged file
            with self.r.locked():
                self.r.stamp()
        sig = self._signature()
        self._update_head()
        if sig == self._sig and not force:
            return
        self._sig = sig
        self._rebuild()

    def set_context(self, focus: dict, current: tuple | None) -> None:
        self.focus, self.current = focus, current

    def _update_head(self) -> None:
        done, total = self.r.progress()
        self.count.set_text(f"{done}/{total}" if total else "")
        self.bar.set(done / total if total else 0.0, GREEN)
        hist = self.r.history(14)
        self.strip.set(hist, GREEN)
        full = sum(1 for _d, f in hist if f and f[1] and f[0] >= f[1])
        recorded = sum(1 for _d, f in hist if f is not None)
        self.strip.summary = f"Last 14 days: {full} complete" if recorded else "Last 14 days: no record yet"

    def _rebuild(self) -> None:
        if self._building:                      # never re-entered (see the routine-edit crash)
            return
        self._building = True
        while (child := self.rows.get_first_child()) is not None:
            self.rows.remove(child)
        today_ = routine.today()
        done = self.r.done_ids()
        shown = [i for i in self.r.items if self.r.is_due(i, today_)]
        if not shown:
            self.rows.append(text("Nothing scheduled today." if self.r.items
                                  else "No routine items yet. Press Edit to add some.", "hint"))
        for item in shown:
            self.rows.append(self._row(item, item["id"] in done))
        # The list never gets less height than its rows need (up to the 208 px where it scrolls).
        # Left alone its minimum is ~0, so a tight column squeezes it and clips the last item.
        self.scroll.set_min_content_height(min(208, self.rows.measure(Gtk.Orientation.VERTICAL, -1)[1]))
        self._building = False

    def _row(self, item: dict, ticked: bool) -> Gtk.Box:
        box = vbox(0)
        row = hbox(8)
        check = Gtk.CheckButton(label=item["title"])
        check.add_css_class("routine-check")
        check.set_active(ticked)
        if ticked:
            check.add_css_class("done")
        check.connect("toggled", self._ticked, item["id"])
        row.append(check)
        # Its timer sits right beside the title, in the Pomodoro's coral; the logged focus
        # (grey, history glyph) stays at the right, so the two never read alike.
        if m := routine.Routine.minutes_for(item):           # today's: weekday's own or usual
            left = None if ticked else pomo.routine_target(item["id"])
            timed = text(f"{IC_TIMER} " + (f"{-(-left // 60)}m left" if left and left < m * 60
                                          else f"{m}m"), "routine-timer")
            timed.set_valign(Gtk.Align.CENTER)
            if ticked:
                timed.add_css_class("done")
            timed.set_tooltip_text(f"Timer: its Pomodoro runs {m} min and ticks it off when done"
                                   + ("; ▶ again for extra time at your normal length" if ticked else ""))
            row.append(timed)
        row.append(Gtk.Box(hexpand=True))
        if item.get("days"):
            row.append(text(routine.schedule_text(item), "hint"))
        badge = text("", "hint")
        focus_badge(badge, ("routine", item["id"]), self.focus)
        row.append(badge)
        b = play_button("routine", item["id"])
        mark_play(b, play_mode(self.current, ("routine", item["id"])))
        row.append(b)
        box.append(row)
        box.append(self._target_line(item, ticked))
        return box

    def _target_line(self, item: dict, ticked: bool) -> Gtk.Widget:
        """The row's second line: what done means today. Clicking it opens the Routine page on
        this item, in the Today field (or Done when, when there is no target at all)."""
        tgt = self.r.target_for(item)
        if tgt is None:
            line = text("set a target", "hint routine-target none", ellipsize=True)
            line.set_tooltip_text("Nothing says what finishing this means yet. Click to set it.")
            field = "standing"
        else:
            words, kind = tgt
            line = text(f"today · {words}" if kind == "today" else words,
                        ("hint " if kind != "today" else "") + f"routine-target {kind}",
                        ellipsize=True)
            what = {"today": "Today's target: ", "standing": "Done when: ",
                    "weekday": datetime.now().strftime("%A") + "'s target: "}[kind]
            line.set_tooltip_text(what + words + "\nClick to change today's target")
            field = "today"
        if ticked:
            line.add_css_class("done")
        line.set_cursor(Gdk.Cursor.new_from_name("pointer"))
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a, rid=item["id"], f=field:
                      self._later(self.open_page, "routine", select=rid, field=f))
        line.add_controller(click)
        # keyboard: the line is a label (can't take focus), so a box carries focus + Enter
        holder = FocusBox()
        holder.set_hexpand(line.get_hexpand())
        holder.append(line)
        activatable(holder, lambda rid=item["id"], f=field:
                    self._later(self.open_page, "routine", select=rid, field=f))
        return holder

    # -- changing ------------------------------------------------------------ #
    @staticmethod
    def _later(fn, *args, **kw) -> None:
        """Run an action once the click that asked for it has finished, so a rebuild never
        destroys the widget whose signal is still being emitted."""
        GLib.idle_add(lambda: fn(*args, **kw) or False)

    def _ticked(self, check: Gtk.CheckButton, rid: str) -> None:
        if self._building:
            return
        (check.add_css_class if check.get_active() else check.remove_css_class)("done")
        with self.r.locked():
            self.r.toggle(rid, check.get_active())
        self._update_head()
        self._sig = self._signature()


class NotesPanel(Gtk.Box):
    """Quick notes: bullets and check items, each with a one-click ✕. Data is notes.json
    only. Built like the routine panel after its crash fix: actions run after their click
    (idle), a rebuild is never re-entered, and the adder entry is never rebuilt."""

    def __init__(self, height: int):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=gap(12))   # = TODO column's
        self.n = notes_core.Notes()
        self.kind = "bullet"
        self._building = self._again = False
        self._sig = None

        head = hbox(8, "dash-subhead")           # a top-row heading, like Daily routine's
        head.append(text("Notes", "dash-sub"))
        self.count = text("", "dash-legend-value")
        head.append(self.count)
        head.append(Gtk.Box(hexpand=True))
        # Flat buttons keep the title in line. While Clear all asks, `ask` replaces `acts`.
        self.acts = hbox(2)
        self.undo = btn("Undo", "note-act", on_click=lambda: self._later(self._undo))
        self.copy_all = btn("Copy all", "note-act", on_click=self._copy_all,
                            tooltip="Copy every note as plain text, one per line")
        self.clear = btn("Clear done", "note-act", on_click=lambda: self._later(self._do, "clear_done"),
                         tooltip="Remove every ticked check note")
        self.clear_all = btn("Clear all", "note-act", on_click=self._ask_clear,
                             tooltip="Remove every note (asks first)")
        for b in (self.undo, self.copy_all, self.clear, self.clear_all):
            self.acts.append(b)
        self.ask = hbox(4)
        self.ask_text = text("", "hint")
        self.ask.append(self.ask_text)
        self.ask.append(btn("Yes", "pill small danger", on_click=self._confirm_clear))
        self.ask.append(btn("No", "note-act", on_click=self._cancel_clear))
        self.ask.set_visible(False)
        self.undo.set_visible(False)
        for box in (self.acts, self.ask):
            box.set_valign(Gtk.Align.CENTER)
            head.append(box)
        self.append(head)
        self.head = head                        # Overview levels the top-row headings with it
        self._taken = None                     # the last removal, for Undo (memory only)
        self._undo_timer = self._ask_timer = 0

        self.rows = vbox(6)
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         propagate_natural_height=True, max_content_height=height,
                                         vexpand=True)
        self.scroll.set_overlay_scrolling(False)   # a lane of its own: an overlay bar sat on the ✕ buttons
        self.scroll.set_child(self.rows)
        self.append(self.scroll)

        add = hbox(4)
        self.kinds = {}
        for kind, glyph, tip in (("bullet", "•", "New notes are bullets (or start with “- ”)"),
                                 ("check", "☐", "New notes are check items (or start with “[] ”)")):
            b = Gtk.ToggleButton(label=glyph)
            b.add_css_class("note-kind")
            b.set_tooltip_text(tip)
            b.set_valign(Gtk.Align.FILL)        # the row's full height: flush with the entry and the routine strip
            b.connect("toggled", self._kind_toggled, kind)
            self.kinds[kind] = b
            add.append(b)
        self.kinds["bullet"].set_active(True)
        self.entry = Gtk.Entry(placeholder_text="Add a note…", hexpand=True,
                               max_length=notes_core.MAX_TEXT, width_chars=6)
        self.entry.set_tooltip_text("Add a note and press Enter. Start with “[] ” for a check item")
        self.entry.add_css_class("routine-entry")
        self.entry.connect("activate", self._add)
        add.append(self.entry)
        self.append(add)
        self.add_row = add                      # Overview levels the bottom line with it
        self.refresh(force=True)

    # -- reading ------------------------------------------------------------- #
    def refresh(self, force=False) -> None:
        self.n.reload()
        sig = tuple((n["id"], n["text"], n.get("kind"), bool(n.get("done"))) for n in self.n.notes)
        if sig == self._sig and not force:
            return
        self._sig = sig
        self._rebuild()

    def _rebuild(self) -> None:
        if self._building:
            self._again = True
            return
        self._building = True
        while (child := self.rows.get_first_child()) is not None:
            self.rows.remove(child)
        notes = self.n.notes
        if not notes:
            self.rows.append(text("Nothing noted.", "hint"))
        for note in notes:
            self.rows.append(self._row(note))
        checks = [x for x in notes if x.get("kind") == "check"]
        done = sum(1 for x in checks if x.get("done"))
        self.count.set_text(f"{len(notes)}" if notes else "")
        self.clear.set_visible(done > 0)
        self.copy_all.set_visible(bool(notes))
        self.clear_all.set_visible(bool(notes))
        if not notes and self.ask.get_visible():
            self._cancel_clear()
        self._building = False
        if self._again:
            self._again = False
            GLib.idle_add(lambda: self.refresh(force=True) or False)

    def _row(self, note: dict) -> Gtk.Box:
        row = hbox(6)
        words = Gtk.Label(label=note["text"], xalign=0.0, wrap=True, hexpand=True)
        words.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        words.add_css_class("note-text")
        if note.get("kind") == "check":
            check = Gtk.CheckButton(hexpand=True)
            check.add_css_class("routine-check")
            check.add_css_class("note-check")
            check.set_child(words)
            check.set_active(bool(note.get("done")))
            if note.get("done"):
                check.add_css_class("done")
            check.connect("toggled", self._ticked, note["id"])
            row.append(check)
        else:
            dot = text("•", "note-bullet")
            dot.set_valign(Gtk.Align.START)
            row.append(dot)
            row.append(words)
        cp = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        cp.add_css_class("note-del")
        cp.add_css_class("note-copy")
        cp.set_tooltip_text("Copy this note")
        cp.connect("clicked", self._copy_one, note["text"])
        cp.set_valign(Gtk.Align.START)
        row.append(cp)
        x = btn("✕", "note-del", on_click=lambda nid=note["id"]: self._later(self._do, "delete", nid),
                tooltip="Delete this note (Undo brings it back)")
        x.set_valign(Gtk.Align.START)
        row.append(x)
        return row

    # -- copying ------------------------------------------------------------- #
    def _clip(self, txt: str) -> None:
        self.get_display().get_clipboard().set(txt)

    def _copy_one(self, button: Gtk.Button, txt: str) -> None:
        self._clip(txt)
        button.set_icon_name("object-select-symbolic")
        GLib.timeout_add(1200, lambda: button.set_icon_name("edit-copy-symbolic") or False)

    def _copy_all(self) -> None:
        self.n.reload()
        if not self.n.notes:
            return
        self._clip(notes_core.as_text(self.n.notes))
        self.copy_all.set_label("Copied")
        GLib.timeout_add(1200, lambda: self.copy_all.set_label("Copy all") or False)

    # -- Clear all asks first ------------------------------------------------ #
    def _ask_clear(self) -> None:
        self.n.reload()
        k = len(self.n.notes)
        self.ask_text.set_text(f"Clear all {k} note{'s' if k != 1 else ''}?")
        self.acts.set_visible(False)
        self.ask.set_visible(True)
        self._ask_timer = self._retime(self._ask_timer, 5, self._ask_expired)

    def _ask_expired(self) -> None:
        self._ask_timer = 0                    # this timer is the one firing: don't remove it
        self._cancel_clear()

    def _cancel_clear(self) -> None:
        self._ask_timer = self._retime(self._ask_timer, 0, None)
        self.ask.set_visible(False)
        self.acts.set_visible(True)

    def _confirm_clear(self) -> None:
        self._cancel_clear()
        self._later(self._do, "clear_all")

    # -- Undo the last removal ----------------------------------------------- #
    @staticmethod
    def _retime(source: int, seconds: int, fn) -> int:
        """Replace a pending one-shot timer; seconds=0 only cancels it."""
        if source:
            GLib.source_remove(source)
        return GLib.timeout_add_seconds(seconds, lambda: fn() or False) if seconds else 0

    def _offer_undo(self, taken: list) -> None:
        self._taken = taken
        k = len(taken)
        self.undo.set_label("Undo" if k == 1 else f"Undo {k}")
        self.undo.set_tooltip_text(f"Bring back the {k} removed note{'s' if k != 1 else ''}")
        self.undo.set_visible(True)
        self._undo_timer = self._retime(self._undo_timer, 8, self._drop_undo)

    def _drop_undo(self) -> None:
        self._undo_timer = 0
        self._taken = None
        self.undo.set_visible(False)

    def _undo(self) -> None:
        if not self._taken:
            return
        taken = self._taken
        self._undo_timer = self._retime(self._undo_timer, 0, None)
        self._drop_undo()
        with self.n.locked():
            self.n.restore(taken)
        self.refresh(force=True)

    # -- changing ------------------------------------------------------------ #
    @staticmethod
    def _later(fn, *args) -> None:
        GLib.idle_add(lambda: fn(*args) or False)

    def _do(self, action: str, *args) -> None:
        with self.n.locked():
            out = getattr(self.n, action)(*args)
        if action in ("delete", "clear_done", "clear_all") and out:
            self._offer_undo(out)
        self.refresh(force=True)

    def _add(self, entry: Gtk.Entry) -> None:
        # Take the text now (a fast next note must not overwrite it); write after the key.
        txt, kind = entry.get_text(), self.kind
        if txt.strip():
            entry.set_text("")
            self._later(self._do, "add", txt, kind)
            GLib.idle_add(lambda: scroll_to_end(self.scroll) or False)   # after the add's idle

    def _ticked(self, check: Gtk.CheckButton, nid: str) -> None:
        if self._building:
            return
        (check.add_css_class if check.get_active() else check.remove_css_class)("done")
        with self.n.locked():
            self.n.toggle(nid, check.get_active())
        self.n.reload()
        self._sig = tuple((n["id"], n["text"], n.get("kind"), bool(n.get("done"))) for n in self.n.notes)
        self.clear.set_visible(any(n.get("kind") == "check" and n.get("done") for n in self.n.notes))

    def _kind_toggled(self, button: Gtk.ToggleButton, kind: str) -> None:
        if button.get_active():
            self.kind = kind
            other = self.kinds.get("check" if kind == "bullet" else "bullet")
            if other is not None and other.get_active():
                other.set_active(False)
        elif not any(b.get_active() for b in self.kinds.values()):
            button.set_active(True)            # one is always chosen


class Tabs(Gtk.Box):
    """A quiet label row (the SYSTEM | CLAUDE look): the chosen one white over a 2 px line
    in ``colour``. ``on_select(key)`` is called on a click or Enter/Space."""

    def __init__(self, entries: tuple, colour: tuple, on_select, segmented=False):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=0 if segmented else 18)
        self.colour, self.labels, self.marks, self.tabs = colour, {}, {}, {}
        if segmented:
            self.add_css_class("dash-segs")     # one outlined control, a segment per choice
        for key, name, tip in entries:
            tab = FocusBox(Gtk.Orientation.VERTICAL, 3, "dash-seg" if segmented else None)
            label = text(name, "dash-label")
            label.set_cursor_from_name("pointer")
            label.set_tooltip_text(tip)
            mark = Swatch(10, 2)
            mark.set_hexpand(segmented)
            tab.append(label)
            tab.append(mark)
            self.tabs[key] = tab
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, k=key: on_select(k))
            tab.add_controller(click)
            activatable(tab, lambda k=key: on_select(k))
            self.append(tab)
            self.labels[key], self.marks[key] = label, mark

    def choose(self, key: str) -> None:
        for k, label in self.labels.items():
            (label.add_css_class if k == key else label.remove_css_class)("hot")
            (self.tabs[k].add_css_class if k == key else self.tabs[k].remove_css_class)("on")
            self.marks[k].set(self.colour if k == key else None)


def fan_items(m: Machine) -> list[tuple]:
    """nbfc's names are the wrong model's, so the rows say Fan 1 / Fan 2."""
    items = []
    for i, f in enumerate(m.fans, 1):
        cur, target = f.get("current") or 0, f.get("target")
        items.append((f"Fan {i} · {'auto' if f.get('auto') else 'manual'}",
                      f"{cur:.0f}%" + (f" → {target:.0f}%" if target is not None else ""),
                      cur / 100, BLUE, target / 100 if target is not None else None))
    return items or [("nbfc reports no fans", "", None)]


def fan_note() -> Gtk.Label:
    note = text("Unverified · wrong nbfc profile", "hint", ellipsize=True)
    note.set_tooltip_text("nbfc's profile is for a different laptop, so treat these as "
                          "approximate. Fan RPM isn't exposed. Bar: current. Tick: target.")
    return note


def ac_text(m: Machine) -> str:
    return "—" if m.ac is None else "connected" if m.ac else "unplugged"


def link_text(m: Machine) -> str:
    if not m.iface:
        return "offline"
    sig = f" · signal {m.signal:.0f}%" if m.signal is not None else ""
    return f"{m.link_name or m.iface}{sig}"


# --------------------------------------------------------------------------- #
# Overview                                                                     #
# --------------------------------------------------------------------------- #
STRETCH_EXEMPT = ("show_task_progress", "show_lesson")   # see Overview.apply_sections


class Overview(Gtk.Box):
    def __init__(self, open_page):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("dash-page")
        self.open_page = open_page
        self._sig = self._claude_sig = None
        self.claude_budget = 0.0                # millions of tokens a day, 0 = Auto (your average)
        self._on = {k: True for k in config.SECTION_KEYS}      # Overview.apply_sections()
        self._claude_on = True
        self._view_choice = "system"
        self.on_view = None                     # Dashboard: the SYSTEM | CLAUDE view changed
        self.focus_items, self.current_item = {}, None
        self.focus_extra = _APPEARANCE["focus_extra"]          # Overview.apply_layout
        self._v = self._chip_state = None

        # -- status line ------------------------------------------------------ #
        head = Gtk.CenterBox()
        head.add_css_class("dash-head")
        self.date = text("", "dash-date")
        self.clock = text("", "dash-date")         # 12-hour, like Waybar's clock
        self._clock_min = None
        when = hbox(0)
        when.append(self.date)
        when.append(self.clock)
        # The hidden way into the private Lessons page: double-click the date/clock (2026-12-22).
        # No cursor change, no tooltip: nothing says it is there.
        secret = Gtk.GestureClick()
        secret.connect("pressed", lambda _g, n, _x, _y: n == 2 and self.open_page("lessons"))
        when.add_controller(secret)
        head.set_start_widget(when)
        timer = hbox(6)
        self.play = btn(IC_PLAY, "dash-icon", on_click=self._toggle_timer)
        self.chip = text("", "dash-chip")
        self.play.set_cursor_from_name("pointer")
        timer.append(self.play)
        timer.append(self.chip)
        self.skip = btn(IC_SKIP, "dash-icon", on_click=self._skip_break,
                        tooltip="Skip this break and start working")
        self.skip.set_cursor_from_name("pointer")
        self.skip.set_visible(False)            # shown only during a break (_show_chip)
        timer.append(self.skip)
        head.set_center_widget(timer)
        self.status = StatusLine()
        self.status.add_css_class("dash-status")
        # the lesson slideshow (vault lessons/), before the status: in the header so it costs no height
        self.lesson = lessons_view.LessonLine()
        end = hbox(22)
        end.append(self.lesson)
        end.append(self.status)
        head.set_end_widget(end)
        self.append(head)

        zones = Shares(config.SIDE_WEIGHTS[_APPEARANCE["split_sides"]], centre_lone=True)
        zones.set_vexpand(True)
        self.append(zones)
        left, right = vbox(gap(14), "dash-left"), vbox(gap(14), "dash-right")
        zones.add(left)
        zones.add(right)
        self.zones, self.left, self.right = zones, left, right
        self.nothing = text("Every dashboard section is hidden. Turn some back on in "
                            "Settings (SUPER+I) > Dashboard.", "hint")
        self.nothing.set_vexpand(True)
        self.nothing.set_valign(Gtk.Align.START)
        self.nothing.set_margin_top(24)
        self.nothing.set_visible(False)
        self.append(self.nothing)

        # -- personal performance ----------------------------------------------- #
        you = section("Personal performance")
        you.set_vexpand(True)
        left.append(you)
        self.you, self.you_title = you, you.get_first_child()

        row = hbox(18)
        self.row_a = row
        self.focus = ConcentricRings(("TODAY", "WEEK", "GOALS", "STREAK"), FOCUS_TIPS, size=DIAL)
        row.append(self.focus)
        self.focus_legend = RingLegend(("Today", "Week", "Goals met", "Streak", "Sessions"),
                                       self.focus, 14)
        row.append(self.focus_legend)
        col = vbox(8)
        self.cal_col = col
        col.set_valign(Gtk.Align.CENTER)
        col.set_hexpand(False)           # the header's spacer must not widen the calendar column
        # FOCUS | ROUTINE: two different measures, one calendar area, never both at once
        top = hbox(14)
        top.set_margin_start(26)         # lines up with the first column of cells
        top.append(text("CONSISTENCY", "dash-sub"))
        self.consist_tabs = Tabs((("focus", "FOCUS", "Pomodoro focus time against the daily goal"),
                                  ("routine", "ROUTINE", "Share of the scheduled daily routine done")),
                                 GREEN, self._select_consistency, segmented=True)
        top.append(self.consist_tabs)
        top.append(Gtk.Box(hexpand=True))
        cal = _APPEARANCE["calendar_weeks"]
        self.period = text(f"{cal} WEEKS", "dash-tag")
        self.period.set_tooltip_text(f"The calendar covers the last {cal} weeks, Monday first")
        top.append(self.period)
        col.append(top)
        self.consist = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                                 transition_duration=VIEW_MS)
        self.heat = HeatMap(height=round(226 * TOP_K), max_cell=27.0 * TOP_K, label=CHART_LABEL, weeks=cal)
        self.heat.key = CAL_KEY + CAL_KEY_GAP
        self.heat.set_hexpand(False)
        self.heat.set_size_request(CAL_WIDTH, -1)
        self.routine_heat = RoutineHeat(height=round(226 * TOP_K), max_cell=27.0 * TOP_K, label=CHART_LABEL, weeks=cal)
        self.routine_heat.KEY = CAL_KEY + CAL_KEY_GAP
        self.routine_heat.set_hexpand(False)
        self.routine_heat.set_size_request(CAL_WIDTH, -1)
        self.consist.add_named(self.heat, "focus")
        self.consist.add_named(self.routine_heat, "routine")
        col.append(self.consist)
        self.consist_note = text("", "hint")
        self.consist_note.set_margin_start(26)
        self.consist_note.set_max_width_chars(58)
        self.consist_note.set_ellipsize(Pango.EllipsizeMode.END)
        self.consist_note.set_hexpand(False)
        col.append(self.consist_note)
        self._select_consistency("focus")
        row.append(col)
        you.append(row)
        self.rule_a = rule()
        you.append(self.rule_a)

        # -- centre: what needs attention (tasks) and the daily routine ---------- #
        centre = vbox(gap(16), "dash-tasks")
        centre.set_vexpand(not COMPACT)      # Compact: the lists don't grow, so the charts take the spare height
        you.append(centre)
        self.centre = centre
        open_tasks = "Open Tasks & Pomodoro"
        head = FocusBox(Gtk.Orientation.HORIZONTAL, hgap(28))      # clickable + keyboard
        self.counts = {}
        for key, name, colour in (("pending", "pending", TEXT_DIM), ("overdue", "overdue", RED),
                                  ("done7", "done · 7 days", GREEN)):
            count, label = vbox(2), hbox(6)
            self.counts[key] = text("0", "dash-count")
            count.append(self.counts[key])
            keyed = Swatch(8, 8)
            keyed.set(colour)
            label.append(keyed)
            label.append(text(name, "hint"))
            count.append(label)
            head.append(count)
        split = vbox(6)                  # what the bar is: how the tracked tasks divide
        split.set_hexpand(True)
        split.set_valign(Gtk.Align.CENTER)
        cap = hbox(8)
        cap.append(text("Task split · 7 days", "hint"))
        cap.append(Gtk.Box(hexpand=True))
        self.split_value = text("", "hint")
        cap.append(self.split_value)
        split.append(cap)
        self.task_split = Segments(3, height=8)
        split.append(self.task_split)
        head.append(split)
        clickable(head, lambda: open_page("tasks"), open_tasks)
        centre.append(head)
        self.progress = head

        # three columns, equal unless Settings › Dashboard › Column widths says otherwise. Shares
        # sizes by the columns that are showing, so when one is hidden the others share its
        # width (a Grid would keep an empty column).
        cols = Shares(config.TASK_WEIGHTS[_APPEARANCE["split_tasks"]], spacing=hgap(32))
        cols.set_vexpand(not COMPACT)
        centre.append(cols)
        self.cols = cols

        def link(title: str) -> Gtk.Box:
            """A group heading: bold, over a hairline; clicking it opens Tasks."""
            bar = FocusBox(Gtk.Orientation.HORIZONTAL, 0, "dash-subhead")
            lab = text(title + "  ›", "dash-sub")
            bar.append(lab)
            clickable(bar, lambda: open_page("tasks"), open_tasks)
            return bar

        # TODOs & Assignments | Daily routine | Notes (deadlines moved to the focus row, 2026-11-10)
        col = vbox(gap(12))
        self.work_head = link("TODOs & Assignments")
        col.append(self.work_head)
        self.work = WorkList()
        col.append(self.work)
        cols.append(col)
        self.work_col = col

        self.routine = RoutinePanel(open_page)  # has its own controls; no click-through
        cols.append(self.routine)

        self.notes = NotesPanel(height=208)     # the routine scroller's cap; fills the row
        cols.append(self.notes)

        # -- secondary: the focus history ---------------------------------------- #
        # Compact's spare height lands here, above the line, not in the focus row below it: the
        # block under rule_b must stay as tall as Fans | Power under rule_g (see _level).
        self.spare_b = Gtk.Box(vexpand=True, visible=False)
        you.append(self.spare_b)
        self.rule_b = rule()
        you.append(self.rule_b)
        # Daily focus | Focus per week: equal halves unless Settings › Focus charts says otherwise
        # (Upcoming deadlines, the third column, was removed 2026-11-24 so the charts get the
        # width). Same spacing as the top row. No child may carry a wide minimum (Shares widens
        # the row to give every child its minimum at its share), or the page outgrows the window.
        grid = Shares(config.FOCUS_WEIGHTS[_APPEARANCE["split_focus"]], spacing=hgap(32))
        grid.set_vexpand(False)                 # spare height goes above rule_b (see _stretch)
        self.charts_grid = grid
        col = vbox(8)
        self.daily_title = text(f"Daily focus · {_APPEARANCE['focus_days']} days", "dash-label")
        daily_link = FocusBox()                 # a box takes the click and the keyboard focus
        daily_link.append(self.daily_title)
        clickable(daily_link, lambda: self.open_page("routine", tab="focus"),
                  "Open Routine & stats › Focus: by hour and by item")
        col.append(daily_link)
        self.daily = DailyChart(height=124, days=_APPEARANCE["focus_days"], trend=True,
                                label=CHART_LABEL, goal_colour=TEXT_DIM, trend_colour=TEXT)
        self.daily.set_vexpand(True)
        self.daily_cap = Capped(self.daily, CAP_HISTORY)
        col.append(self.daily_cap)
        self.daily_note = text("", "hint")
        self.daily_note.set_wrap(True)              # one long line used to set the row's width
        self.daily_note.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        col.append(self.daily_note)
        grid.append(col)
        self.daily_col = col
        col = vbox(8)
        self.weekly_title = text(f"Focus per week · {_APPEARANCE['focus_weeks']} weeks", "dash-label")
        col.append(self.weekly_title)
        # weeks outlined, days solid: both green (= goal met); the shape tells the two charts apart
        self.weekly = WeeklyChart(height=124, label=CHART_LABEL, goal_colour=TEXT_DIM, outline=True)
        self.weekly.WEEKS = _APPEARANCE["focus_weeks"]        # this chart only; STATS keeps 8
        self.weekly.set_vexpand(True)
        self.weekly_cap = Capped(self.weekly, CAP_HISTORY)
        col.append(self.weekly_cap)
        self.weekly_note = text("", "hint")         # matches daily_note, so both charts get the same height
        self.weekly_note.set_wrap(True)
        self.weekly_note.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        col.append(self.weekly_note)
        grid.append(col)
        self.weekly_col = col
        you.append(grid)

        # -- system health ------------------------------------------------------ #
        machine = section("System health")
        machine.set_vexpand(True)
        right.append(machine)
        self.machine, self.machine_title = machine, machine.get_first_child()

        row = hbox(20)
        self.row_s = row
        self.dial = ConcentricRings(("CPU", "RAM", "GPU", "DISK"), SYSTEM_TIPS, size=DIAL)
        row.append(self.dial)
        self.dial_legend = RingLegend(("CPU", "Memory", "GPU", "Disk /"), self.dial, 25)
        row.append(self.dial_legend)
        machine.append(row)
        self.rule_s = rule()
        machine.append(self.rule_s)

        self.analytics = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                                   transition_duration=VIEW_MS, vexpand=True, hexpand=True)
        self.h_cpu = History("CPU load · temperature", ymax=100,
                             keys=(("load %", BLUE), ("°C", TEXT_DIM)))
        self.h_cpu.note.set_text(f"last {_APPEARANCE['history_minutes']} min")
        self.h_net = History("Network", keys=(("down", BLUE), ("up", TEXT_DIM)))
        graphs = vbox(gap(16))
        graphs.set_vexpand(True)
        graphs.append(self.h_cpu)
        graphs.append(self.h_net)
        system = vbox(gap(14))                       # SYSTEM: graphs, then fans and power
        system.append(graphs)
        self.graphs = graphs
        self.rule_g = rule()
        system.append(self.rule_g)
        row = hbox(hgap(28))
        row.set_homogeneous(True)
        self.fp_row = row
        col = vbox(8)
        col.append(text("Fans · now → target", "dash-label"))
        self.fans = MeterList()
        col.append(self.fans)
        col.append(fan_note())
        row.append(col)
        self.fans_col = col
        col = vbox(8)
        col.append(text("Power", "dash-label"))
        self.power = MeterList(sp=8)
        col.append(self.power)
        row.append(col)
        self.power_col = col
        system.append(row)
        self.system_page = system
        self.analytics.add_named(system, "system")
        self.claude_page = self._claude_block()
        self.analytics.add_named(self.claude_page, "claude")
        self.apps_page = apps_view.AppsView(gap, Tabs, GREEN)
        self.analytics.add_named(self.apps_page, "apps")
        self.selector = self._view_selector()
        machine.append(self.selector)
        machine.append(self.analytics)

        self._level()

    def _level(self) -> None:
        """Make lines that read as one line sit at one height (2026-11-10). A vertical
        SizeGroup gives its widgets the tallest one's height, so this follows text size and
        density by itself (no pixel values):
        - the three top-row headings (text only / Edit button / small buttons): one hairline,
          one text line;
        - the rings row and the CPU dial row: the rule under each at the same y;
        - the focus row and Fans | Power: both halves end at the same bottom, so equal blocks
          under the rules put rule_b and rule_g at the same y;
        - the routine's 14-day strip and the Notes add row: both are their column's last line, so
          one height makes the strip's cells flush with the toggles and the entry (2026-11-11)."""
        self._groups = []
        for widgets in ((self.work_head, self.routine.head, self.notes.head),
                        (self.row_a, self.row_s),
                        (self.charts_grid, self.fp_row),
                        (self.routine.strip, self.notes.add_row)):
            g = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.VERTICAL)
            for w in widgets:
                g.add_widget(w)
            self._groups.append(g)

    def fit_focus(self, page_h: float) -> bool:
        """Give the focus charts up to ``focus_extra`` px more height, as much as the window has
        spare (2026-11-24, user: the focus row's line sat a bit low). It is added to their
        *minimum*: Fans | Power shares that through the _level size group, so rule_b and rule_g
        rise together and stay level, and the page never outgrows the window for it. Called
        when the viewport's height changes and each tick (content can change the minimum).
        Returns False (one-shot when used as an idle)."""
        caps = (self.daily_cap, self.weekly_cap)
        have = caps[0].boost()
        if page_h <= 0 or self.get_width() <= 0:
            return False
        base = self.measure(Gtk.Orientation.VERTICAL, self.get_width())[0] - have
        want = int(max(0, min(self.focus_extra, page_h - base)))
        if want != caps[0].extra:
            for c in caps:
                c.set_extra(want)
        return False

    def apply_layout(self, cfg: dict) -> None:
        """The live layout preferences (Settings › Dashboard, 2026-11-24): how the sides, the
        task row and the focus row share their width, and the focus charts' extra height.
        ``top_size`` is not here: the dials and calendars are built at that size (restart)."""
        self.zones.set_weights(config.SIDE_WEIGHTS[cfg["split_sides"]])
        self.cols.set_weights(config.TASK_WEIGHTS[cfg["split_tasks"]])
        self.charts_grid.set_weights(config.FOCUS_WEIGHTS[cfg["split_focus"]])
        self.focus_extra = cfg["focus_extra"]

    # -- which parts are showing ---------------------------------------------- #
    @staticmethod
    def _hairlines(groups: list, rules: list) -> None:
        """``rules[i]`` sits between ``groups[i]`` and ``groups[i + 1]`` (each ``(widget, shown)``).
        A hairline is drawn before every showing group except the first one that shows, so
        hiding a group never leaves two lines side by side or a line against nothing."""
        seen = False
        for i, (_w, shown) in enumerate(groups):
            if i:
                rules[i - 1].set_visible(shown and seen)
            seen = seen or shown

    def _stretch(self, everything_shown: bool) -> None:
        """Who takes the page's spare height. With every part showing, the page is full and these
        expand exactly as they always did. Once something is hidden there is more room than the
        design has a use for, and sharing it out would open gaps (a list block padded with empty
        space, a graph stretched to several times its height). So nothing expands: each part
        takes its natural size, charts up to their cap, and the spare height ends up at the bottom
        of the column, not between parts."""
        grow = everything_shown
        for w, default in ((self.centre, not COMPACT), (self.cols, not COMPACT),
                           (self.charts_grid, False), (self.graphs, True), (self.h_cpu, True),
                           (self.h_net, True), (self.bars_col, True), (self.heat_col, True)):
            w.set_vexpand(default and grow)
        # the focus row never takes spare height (it would drop rule_b below rule_g): Normal
        # gives it to the task columns above, Compact (whose lists stay tight) to a spacer
        self.spare_b.set_visible(COMPACT and grow)
        for cap in (self.h_cpu.capped, self.h_net.capped, self.daily_cap, self.weekly_cap,
                    self.bars_cap, self.heat_cap):
            cap.set_natural(not grow)

    def needs(self) -> dict:
        """What the Machine must still read for what is on screen (see Machine.need)."""
        on = self._on
        claude = on["show_claude_rings"] or on["show_claude_week"] or on["show_claude_calendar"]
        if not hasattr(self, "analytics"):
            return {"fans": on["show_fans"], "power": on["show_power"],
                    "wifi": on["show_network"], "claude": claude}
        # SYSTEM | CLAUDE: only the view on screen is read. The other one's readings
        # (fans run nbfc every 10 s) wait until it is picked, then are taken at once.
        view = self.analytics.get_visible_child_name()
        system = view == "system"
        return {"fans": on["show_fans"] and system, "power": on["show_power"] and system,
                "wifi": on["show_network"] and system, "claude": claude and view == "claude"}

    def system_shown(self) -> bool:
        return self.analytics.get_visible_child_name() == "system"

    def apps_shown(self) -> bool:
        """APPS is the view in the stack (the window and page are the Dashboard's to judge)."""
        return (self._on["show_apps"] and self.machine.get_visible()
                and self.analytics.get_visible_child_name() == "apps")

    def apply_sections(self, cfg: dict) -> None:
        """Show or hide the parts of Overview named by the ``show_*`` preferences.

        Hiding is ``set_visible(False)``, and GTK gives a hidden child no space and no box spacing,
        so the rest closes up by itself. What it cannot do for us is handled here: the hairlines
        between groups, the wider share a lone side or column takes, the SYSTEM | CLAUDE selector
        (only while both views have something to show) and the section titles. Nothing is
        removed or rebuilt, so the data, the charts and the FOCUS | ROUTINE / SYSTEM | CLAUDE
        choices all survive a hide and a show."""
        on = self._on = {k: bool(cfg[k]) for k in config.SECTION_KEYS}
        claude_was = getattr(self, "_claude_on", False)
        # Hiding the counts row frees only a strip of height the task columns already take in a
        # full page, so the page still counts as full: the columns grow, rule_b stays level with
        # rule_g (2026-11-24; hiding it otherwise left the focus row 33 px too tall).
        self._stretch(all(v for k, v in on.items() if k not in STRETCH_EXEMPT))
        lesson_was = self.lesson.get_visible()
        self.lesson.set_visible(on["show_lesson"])
        if on["show_lesson"] and not lesson_was:
            self.lesson.refresh()

        # -- personal performance
        rings, cal = on["show_focus_rings"], on["show_consistency"]
        for w, v in ((self.focus, rings), (self.focus_legend, rings), (self.cal_col, cal),
                     (self.progress, on["show_task_progress"]), (self.work_col, on["show_tasks"]),
                     (self.routine, on["show_routine"]),
                     (self.daily_col, on["show_focus_charts"]),
                     (self.weekly_col, on["show_focus_charts"]), (self.notes, on["show_notes"])):
            w.set_visible(v)
        row_a = rings or cal
        self.row_a.set_visible(row_a)
        # a calendar with nothing beside it sits in the middle of the row rather than at its left
        alone = cal and not rings
        self.cal_col.set_hexpand(alone)
        self.cal_col.set_halign(Gtk.Align.CENTER if alone else Gtk.Align.FILL)
        cols = on["show_tasks"] or on["show_routine"] or on["show_notes"]
        self.cols.set_visible(cols)
        centre = on["show_task_progress"] or cols
        self.centre.set_visible(centre)
        charts = on["show_focus_charts"]
        self.charts_grid.set_visible(charts)
        self._hairlines([(self.row_a, row_a), (self.centre, centre), (self.charts_grid, charts)],
                        [self.rule_a, self.rule_b])
        personal = row_a or centre or charts
        self.you.set_visible(personal)

        # -- system health, then the Claude view that shares its column
        hw = on["show_hw_rings"]
        self.row_s.set_visible(hw)
        for w, v in ((self.h_cpu, on["show_cpu"]), (self.h_net, on["show_network"]),
                     (self.fans_col, on["show_fans"]), (self.power_col, on["show_power"]),
                     (self.claude_row, on["show_claude_rings"]),
                     (self.bars_col, on["show_claude_week"]),
                     (self.heat_col, on["show_claude_calendar"])):
            w.set_visible(v)
        graphs = on["show_cpu"] or on["show_network"]
        fp = on["show_fans"] or on["show_power"]
        self.graphs.set_visible(graphs)
        self.fp_row.set_visible(fp)
        self._hairlines([(self.graphs, graphs), (self.fp_row, fp)], [self.rule_g])
        sys_view = graphs or fp
        claude_view = (on["show_claude_rings"] or on["show_claude_week"]
                       or on["show_claude_calendar"])
        apps_view_on = on["show_apps"]
        self.system_page.set_visible(sys_view)
        self.claude_page.set_visible(claude_view)
        self.apps_page.set_visible(apps_view_on)
        views = [k for k, shown in (("system", sys_view), ("claude", claude_view),
                                    ("apps", apps_view_on)) if shown]
        self.analytics.set_visible(bool(views))
        self.selector.set_visible(len(views) > 1)   # one view needs no switch
        for k, tab in self._view_tabs.items():
            tab.set_visible(k in views)
        if views:                                   # the user's own choice while it is shown
            self._select_view(self._view_choice if self._view_choice in views else views[0],
                              chosen=False)
        self.rule_s.set_visible(hw and bool(views))
        self.machine_title.set_visible(hw or sys_view or apps_view_on)
        machine = hw or bool(views)
        self.machine.set_visible(machine)
        if claude_view and not claude_was:
            self._claude_sig = None                  # shown again: draw it from the latest reading
        self._claude_on = claude_view

        # -- the two sides of the page
        self.left.set_visible(personal)
        self.right.set_visible(machine)
        for side, shown, other in ((self.left, personal, machine), (self.right, machine, personal)):
            if shown and not other:
                side.add_css_class("dash-solo")
            else:
                side.remove_css_class("dash-solo")
        self.nothing.set_visible(not (personal or machine))

    def set_animations(self, on: bool) -> None:
        """The crossfades in this page (SYSTEM|CLAUDE, FOCUS|ROUTINE, the lesson slideshow)."""
        kind = Gtk.StackTransitionType.CROSSFADE if on else Gtk.StackTransitionType.NONE
        self.consist.set_transition_type(kind)
        self.analytics.set_transition_type(kind)
        self.lesson.set_animations(on)

    def set_history(self, samples: int, minutes: int) -> None:
        for graph in (self.h_cpu, self.h_net):
            graph.spark.capacity = samples
            graph.spark.queue_draw()
        self.h_cpu.note.set_text(f"last {minutes} min")

    def apply_analytics(self, cfg: dict) -> None:
        """How much history the charts show, live. Only what is drawn changes: the figures, the
        goal and the records behind them are the same, so nothing is recalculated except the
        routine calendar's window."""
        if cfg["focus_days"] != self.daily.range:
            self.daily.range = cfg["focus_days"]
            self.daily_title.set_text(f"Daily focus · {cfg['focus_days']} days")
            self.daily.queue_draw()
        if cfg["focus_weeks"] != self.weekly.WEEKS:
            self.weekly.WEEKS = cfg["focus_weeks"]
            self.weekly_title.set_text(f"Focus per week · {cfg['focus_weeks']} weeks")
            self.weekly.queue_draw()
        weeks = cfg["calendar_weeks"]
        if weeks != self.heat.weeks:
            for cal in (self.heat, self.routine_heat):
                cal.set_weeks(weeks)
            self.period.set_text(f"{weeks} WEEKS")
            self.period.set_tooltip_text(f"The calendar covers the last {weeks} weeks, Monday first")
            self._show_routine_consistency()
        if cfg["claude_daily_budget"] != self.claude_budget:
            self.claude_budget = cfg["claude_daily_budget"]
            self._claude_sig = None             # redrawn from the latest reading on the next tick

    def _claude_block(self) -> Gtk.Box:
        """The CLAUDE view: one dial of three rings (outer: the plan's 5-hour session, then
        its weekly limit with a pace tick, inner: today against your budget or average) with
        their readings, then the 7-day bars and
        the 12-week calendar, each the full width. Built once and kept in the stack, so
        switching away and back rebuilds nothing; the charts take the spare height."""
        block = vbox(gap(14))
        head = hbox(8)
        self.claude_head = head
        title = text("Claude usage", "dash-label")
        title.set_hexpand(True)
        head.append(title)
        self.claude_note = text("", "hint", ellipsize=True, xalign=1.0)
        head.append(self.claude_note)
        block.append(head)

        row = hbox(22)
        self.claude_dial = ConcentricRings(("SESSION", "WEEK", "DAY"), (SESSION_TIP, WEEKLY_TIP, DAILY_TIP),
                                           size=USAGE_DIAL,
                                           stroke=10, gap=5, hover_percent=False)
        row.append(self.claude_dial)
        side = vbox(gap(18))
        side.set_hexpand(True)
        side.set_valign(Gtk.Align.CENTER)
        self.claude_rows, self.claude_keys, self.claude_items = [], [], []
        for tip in (SESSION_TIP, WEEKLY_TIP, DAILY_TIP):   # outer ring first, as on the dial
            item = hbox(10)
            key = Swatch(4, 34)
            item.append(key)
            lines = vbox(3)
            head = hbox(10)
            name, value = text("", "subtle"), text("", "dash-legend-value")
            head.append(name)
            head.append(value)
            detail = text("", "hint", ellipsize=True)
            lines.append(head)
            lines.append(detail)
            item.append(lines)
            item.set_tooltip_text(tip)
            side.append(item)
            self.claude_rows.append((name, value, detail))
            self.claude_keys.append(key)
            self.claude_items.append(item)
        row.append(side)
        block.append(row)
        self.claude_row = row

        col = vbox(6)
        col.set_vexpand(True)
        self.bars_col = col
        head = hbox(8)
        self.bars_title = text("Daily tokens · 7 days", "dash-label")
        bars_link = FocusBox()                  # a box takes the click and the keyboard focus
        bars_link.set_hexpand(True)
        bars_link.append(self.bars_title)
        clickable(bars_link, lambda: self.open_page("routine", tab="claude"),
                  "Open Routine & stats › Claude: by hour, session, kind of work")
        head.append(bars_link)
        self.bars_note = text("", "hint", ellipsize=True, xalign=1.0)
        head.append(self.bars_note)
        col.append(head)
        self.bars = DayBars(height=96 - FIT_TRIM // 2, label=CHART_LABEL + 1, shaded=True, fmt=tokens)
        self.bars.set_vexpand(True)
        self.bars_cap = Capped(self.bars, CAP_BARS)
        col.append(self.bars_cap)
        block.append(col)

        col = vbox(6)
        col.set_vexpand(True)
        self.heat_col = col
        head = hbox(8)
        title = text("Consistency · 12 weeks", "dash-label")
        title.set_hexpand(True)
        head.append(title)
        self.heat_note = text("", "hint", ellipsize=True, xalign=1.0)
        head.append(self.heat_note)
        col.append(head)
        self.claude_heat = UsageHeat(height=178 - FIT_TRIM // 2, label=CHART_LABEL, max_cell=26.0)
        self.claude_heat.set_vexpand(True)
        self.heat_cap = Capped(self.claude_heat, CAP_CLAUDE_CAL)
        # the calendar's cells are sized by its height, so it never used the column's full
        # width; four readings from the same history fill the strip beside its key
        body = hbox(gap(18))
        body.append(self.heat_cap)
        self.heat_stats = vbox(gap(8))
        self.heat_stats.set_valign(Gtk.Align.CENTER)
        self.heat_stats.set_hexpand(False)      # its ellipsizing labels would claim half the spare width
        self.heat_stat = {}
        for key, name, tip in (
                ("active", "Active days", "Days with any use, of the days recorded in these 12 weeks"),
                ("streak", "Streak", "Days in a row with use, up to today (today counts once used; "
                                     "until then the run to yesterday stands) · the longest run, in days"),
                ("avg", "Daily avg", "Tokens on an average day you used it (unused days left out)"),
                ("weekday", "Top weekday", "The weekday with the highest average use")):
            item = vbox(1)
            label, value = text(name, "subtle"), text("—", "dash-legend-value", ellipsize=True)
            label.set_xalign(0.0)
            value.set_xalign(0.0)
            item.append(label)
            item.append(value)
            item.set_tooltip_text(tip)
            self.heat_stats.append(item)
            self.heat_stat[key] = value
        body.append(self.heat_stats)
        col.append(body)
        block.append(col)
        return block

    def _view_selector(self) -> Gtk.Box:
        """SYSTEM | CLAUDE | APPS: quiet labels, the chosen one white over a 2 px line in
        its own palette (System blue, Claude orange, Apps green). Only the stack below changes;
        the dial above and the rows under it do not move."""
        bar = hbox(18)
        self._views, self._marks, self._view_tabs = {}, {}, {}
        for key, name, tip in (("system", "SYSTEM", "CPU, temperature and network history"),
                               ("claude", "CLAUDE", "Claude usage: week, day, 7 days, 12 weeks"),
                               ("apps", "APPS", "Running apps: memory, CPU, and Close. "
                                "Read only while this view is open")):
            tab = FocusBox(Gtk.Orientation.VERTICAL, 3)
            self._view_tabs[key] = tab
            label = text(name, "dash-label")
            label.set_cursor_from_name("pointer")
            label.set_tooltip_text(tip)
            mark = Swatch(10, 2)
            tab.append(label)
            tab.append(mark)
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, k=key: self._select_view(k))
            tab.add_controller(click)
            activatable(tab, lambda k=key: self._select_view(k))
            bar.append(tab)
            self._views[key], self._marks[key] = label, mark
        self._select_view("system")
        return bar

    def _select_view(self, key: str, chosen=True) -> None:
        """``chosen``: the user picked it (a click or key). Hiding sections can force a view that
        is not the one they picked; that is not remembered, so showing the sections again brings
        back the view they had."""
        if chosen:
            self._view_choice = key
        if self.analytics.get_visible_child_name() != key:
            self.analytics.set_visible_child_name(key)
            if self.on_view:
                self.on_view()
        for k, label in self._views.items():
            (label.add_css_class if k == key else label.remove_css_class)("hot")
            self._marks[k].set(VIEW_COLOURS[k] if k == key else None)

    # -- you ---------------------------------------------------------------- #
    def tick(self, force=False):
        """Each second: the timer chip. Everything else only when the store or
        the log changed, or the minute did (deadlines count down)."""
        try:
            sig = (core.STORE.stat().st_mtime_ns,
                   pomo.LOG.stat().st_mtime_ns if pomo.LOG.exists() else None,
                   routine.STORE.stat().st_mtime_ns if routine.STORE.exists() else None,
                   notes_core.STORE.stat().st_mtime_ns if notes_core.STORE.exists() else None,
                   pomo.now().strftime("%F %H:%M"))
        except OSError:
            sig = None
        t = pomo.now()
        if (minute := t.strftime("%F %H:%M")) != self._clock_min:   # one label change a minute
            self._clock_min = minute
            self.clock.set_text(" · " + t.strftime("%I:%M %p"))
            if self.lesson.get_visible():
                self.lesson.refresh()            # never raises: lessons_view catches its own
        if self.lesson.get_visible():
            self.lesson.step()                   # the slideshow; never raises either
        changed = force or sig != self._sig
        # The store is parsed only when a file changed, or while a timer counts down (the
        # chip shows the seconds and a finished phase must be noticed); idle, it is the stat.
        if changed or self._v is None or (self._v["active"] and self._v["state"] == "running"):
            s = core.Store()
            self._v = v = pomo.view(s)
        else:
            v = self._v
        self._show_chip(v)
        if changed:
            self._show_focus(focus_figures(v["settings"]))
            self.focus_items = pomo.focus_by_item()
            # Marked only while a Pomodoro is active: a stopped one keeps its item selected
            # (Start runs on it), but its row must read as "start", not "unselect".
            mode = ("running" if v["state"] == "running" else "paused") if v["active"] else None
            self.current_item = (("task", v["task"]["id"], mode) if v["task"] and mode
                                 else ("routine", v["routine"]["id"], mode) if v["routine"] and mode
                                 else None)
            self.routine.set_context(self.focus_items, self.current_item)
            self.routine.refresh()
            self.notes.refresh()
            self._show_tasks(task_figures(core.Store()))
            self._show_routine_consistency()
            self._sig = sig             # only now: a redraw that raised is retried next second

    def _toggle_timer(self):
        try:
            with core.Store().locked() as s:
                pomo.toggle(s)
        except (KeyError, ValueError):
            pass
        self.tick(force=True)

    def _skip_break(self):
        """The Pomodoro panel's Skip, for breaks only: re-checked under the lock, so a click
        landing just as the break runs out never skips the new work session."""
        try:
            with core.Store().locked() as s:
                p = pomo.record(s)
                if p["active"] and p["phase"] in ("short", "long"):
                    pomo.skip(s)
        except (KeyError, ValueError):
            pass
        self.tick(force=True)

    def _show_chip(self, v: dict):
        running = v["active"] and v["state"] != "paused"
        on_break = bool(v["active"]) and v["phase"] in ("short", "long")
        if v["active"]:
            title = v["task"]["title"] if v["task"] else v["routine"]["title"] if v["routine"] else None
            state = "" if running else " paused"
            words = (f"{v['label']}{state} {pomo.mmss(v['remaining'])}"
                     + (f" · {title}" if title else ""))
            css = ["dash-chip", v["phase"] if running else "paused"]
        else:
            words, css = "Pomodoro idle", ["dash-chip"]
        item = v["task"]["title"] if v["task"] else v["routine"]["title"] if v["routine"] else None
        shown = (running, v["active"], on_break, words, tuple(css), item)
        if shown == self._chip_state:           # unchanged: no restyle, no relayout
            return
        self._chip_state = shown
        self.chip.set_css_classes(css)
        self.chip.set_text(words)
        self.skip.set_visible(on_break)
        self.play.set_label(IC_PAUSE if running else IC_PLAY)
        self.play.set_tooltip_text("Pause" if running else "Resume" if v["active"]
                                   else f"Start a Pomodoro on {item}" if item else "Start a Pomodoro")


    def _show_focus(self, f: dict):
        self.date.set_text(pomo.now().strftime("%A, %d %B"))
        goal, wgoal = f["goal"], f["week_goal"]
        sec, wsec = f["today_seconds"], f["week_seconds"]
        n, best = f["streak"], f["best"]

        fracs = (sec / goal if goal else None, wsec / wgoal if wgoal else None,
                 f["met7"] / 7 if goal else None, n / best if best else None)
        tones = [(GREEN, step) for step in RING_STEPS]
        self.focus.set([(frac, *tone) for frac, tone in zip(fracs, tones)],
                       f"{fracs[0] * 100:.0f}%" if goal else pomo.hm(sec), "today")

        legend = self.focus_legend
        legend.set_row(0, pomo.hm(sec),
                       (f"of {goal_txt(goal)} · " + (f"{pomo.hm(goal - sec)} to go" if sec < goal
                                                     else "goal met"))
                       if goal else "no daily goal set", tones[0])
        diff = wsec - f["prev_week_seconds"]
        legend.set_row(1, pomo.hm(wsec),
                       (f"of {goal_txt(wgoal)} · " if wgoal else "no goal set · ")
                       + f"{'+' if diff >= 0 else '−'}{pomo.hm(abs(diff))} vs last wk", tones[1])
        legend.set_row_tooltip(1, (f"Goal: {goal_txt(wgoal)} = 7 × {goal_txt(goal)}. " if wgoal else "")
                               + "Compared with last week at this same point: "
                               f"{pomo.hm(f['prev_week_seconds'])} by now")
        legend.set_row(2, f"{f['met7']} of 7" if goal else "—",
                       "days the goal was met" if goal else "no daily goal set", tones[2])
        legend.set_row(3, f"{n} day{'s' if n != 1 else ''}", f"best {best}", tones[3])
        legend.set_row(4, str(f["today_done"]), f"today · {f['week_done']} this week")

        totals = f["totals"]
        self.daily.set_data(totals, goal)
        self.heat.set_data(totals, goal)
        self.weekly.set_data(totals, wgoal)
        self.daily_note.set_text(f"Line: 7-day avg {pomo.hm(f['avg7'])}.  Green: goal met.")
        self.weekly_note.set_text(f"This week: {pomo.hm(wsec)}.  "
                                  + ("Outlined: goal met." if wgoal else "No weekly goal set."))

    def _show_tasks(self, t: dict):
        self.work.fill(t["work"], self.focus_items, self.current_item)
        self.counts["pending"].set_text(str(t["pending"]))
        self.counts["done7"].set_text(str(t["done7"]))
        self.counts["overdue"].set_text(str(t["overdue"]))
        (self.counts["overdue"].add_css_class if t["overdue"]
         else self.counts["overdue"].remove_css_class)("dl-red")
        # overdue tasks are also pending: the bar shows them once
        self.task_split.set([(t["overdue"], RED), (t["pending"] - t["overdue"], TEXT_DIM),
                             (t["done7"], GREEN)])
        total = t["pending"] + t["done7"]
        self.split_value.set_text(f"{t['done7']} of {total} done" if total else "no tasks")
        self.task_split.set_tooltip_text(
            f"Red: overdue ({t['overdue']}) · grey: pending, not overdue ({t['pending'] - t['overdue']}) · "
            f"green: completed in the last 7 days ({t['done7']})")

    def _select_consistency(self, key: str) -> None:
        if self.consist.get_visible_child_name() != key:
            self.consist.set_visible_child_name(key)
        self.consist_tabs.choose(key)
        self._set_consist_note()

    def _show_routine_consistency(self) -> None:
        cons = self.routine.r.consistency(self.heat.weeks)
        self.routine_heat.set(cons, GREEN)
        self._routine_note = (
            f"share of scheduled items done · {cons['done'] * 100 // cons['total']}% "
            f"({cons['recorded']} recorded day{'s' if cons['recorded'] != 1 else ''})"
            if cons["total"] else "share of scheduled items done · none recorded yet")
        self._set_consist_note()

    def _set_consist_note(self) -> None:
        if self.consist.get_visible_child_name() == "routine":
            self.consist_note.set_text(getattr(self, "_routine_note", ""))
        else:
            self.consist_note.set_text("Pomodoro focus time against the daily goal")

    # -- machine ------------------------------------------------------------- #
    def show_machine(self, m: Machine):
        self.status.set(*m.status())

        util, temp = m.gpu_value("util"), m.gpu_value("temp")
        d = m.disks.get("/")
        levels = (m.cpu_level(), level(m.mem_pct, USE_LIMITS), m.gpu_level(),
                  level(d["pct"], USE_LIMITS) if d else 0)
        tones = [tone(lv, i) for i, lv in enumerate(levels)]
        fracs = (m.load / 100 if m.load is not None else None,
                 m.mem_pct / 100 if m.mem else None,
                 util / 100 if util is not None else None,
                 d["pct"] / 100 if d else None)
        self.dial.set([(frac, *t) for frac, t in zip(fracs, tones)],
                      f"{m.temp:.0f}°C" if m.temp is not None else "—", "CPU")

        legend = self.dial_legend
        legend.set_row(0, f"{m.load:.0f}%" if m.load is not None else "—",
                       " · ".join(s for s in (f"{m.temp:.0f}°C" if m.temp is not None else "",
                                              f"{m.ghz:.1f} GHz" if m.ghz else "") if s), tones[0])
        if m.mem:
            legend.set_row(1, f"{m.mem_pct:.0f}%",
                           f"{m.mem['used']:.1f} of {m.mem['total']:.1f} GiB", tones[1])
        if m.gpu_asleep:
            legend.set_row(2, "off", "not read while asleep", tones[2])
        elif util is None and temp is None:
            legend.set_row(2, "—", "no reading from Waybar", tones[2])
        else:
            g = m.gpu
            legend.set_row(2, f"{util:.0f}%" if util is not None else "—",
                           " · ".join(s for s in (
                               f"{temp:.0f}°C" if temp is not None else "",
                               f"{g['vram_used']:.1f}/{g['vram_total']:.1f} GiB"
                               if g["vram_used"] is not None and g["vram_total"] else "") if s),
                           tones[2])
        if d:
            legend.set_row(3, f"{d['pct']:.0f}%", f"{d['used']:.0f} of {d['total']:.0f} GiB", tones[3])

        # The SYSTEM view's graphs and lists are drawn only while it is the view on screen;
        # the samples keep going into the history, so they are complete when it comes back.
        if self.system_shown():
            self.h_cpu.value.set_text(f"{m.load or 0:.0f}%  {m.temp or 0:.0f}°C")
            self.h_cpu.spark.set((list(m.h_cpu), BLUE), (list(m.h_temp), TEXT_DIM))
            self.h_net.value.set_text(f"↓ {rate(m.down)}  ↑ {rate(m.up)}")
            self.h_net.spark.set((list(m.h_down), BLUE), (list(m.h_up), TEXT_DIM))
            self.h_net.note.set_text(link_text(m))

            self.fans.fill(fan_items(m))
            self.power.fill([("AC adapter", ac_text(m), None), ("Profile", m.profile or "—", None),
                             ("Battery", "not exposed", None)])

        sig = (m.claude and m.claude.get("updated_at"), datetime.now().strftime("%F %H:%M"))
        if m.need["claude"] and sig != self._claude_sig:          # a new reading, or a minute on the countdowns
            self._claude_sig = sig
            try:
                self.show_claude(claude_figures(m.claude, budget=self.claude_budget)
                                 if m.claude else None)
            except (AttributeError, TypeError, ValueError):   # must not stop the schedule
                self.show_claude(None)

    def show_claude(self, c: dict | None):
        ss, wk, dy = self.claude_rows
        today, ref, week, sess = (c and c["today"], c and c["day_ref"], c and c["week"],
                                  c and c["session"])

        def lv(pct, severity):                  # the same levels and colours as the Waybar pill
            if pct is None:
                return 0
            return max(level(pct, WEEK_LIMITS),
                       2 if severity == "critical" else 1 if "warn" in severity else 0)
        wlv = lv(week, c["severity"]) if c else 0
        slv = lv(sess, c["session_severity"]) if c else 0
        pct = lambda v: f"{v:.0f}%" if v is not None else "—"   # noqa: E731
        dial = self.claude_dial
        dial.hover_centres = ((pct(sess), "session"), (pct(week), "week"),
                              (tokens(today) if today is not None else "—", "today"))
        dial.marks = {1: c["pace"]} if c and c["pace"] is not None and week is not None else {}
        dial.set([(sess / 100 if sess is not None else None, WEEK_LEVELS[slv], 1.0),
                  (week / 100 if week is not None else None, WEEK_LEVELS[wlv], 1.0),
                  (today / ref if today is not None and ref else None, CORAL, 1.0)],
                 pct(sess), "session")

        self.claude_keys[0].set(WEEK_LEVELS[slv])
        self.claude_keys[1].set(WEEK_LEVELS[wlv])
        self.claude_keys[2].set(CORAL)

        ss[0].set_text("SESSION")
        ss[1].set_text(pct(sess) if sess is not None else "No reading yet")
        if sess is None:
            ss[2].set_text("")
        elif c["session_resets"] is None:
            ss[2].set_text("idle · your next message starts it"
                           if c["session_ended"] or sess == 0
                           else "5-hour · reset time not reported")
        elif sess >= 100:
            ss[2].set_text(f"limited · back at {c['session_resets']:%-I:%M %p} · "
                           f"{countdown(c['session_reset_in'])}")
        else:
            ss[2].set_text(f"5-hour · resets {c['session_resets']:%-I:%M %p} · "
                           f"{countdown(c['session_reset_in'])}")

        wk[0].set_text("WEEK")
        wk[1].set_text(pct(week) if week is not None else "No reading yet")
        week_tip = WEEKLY_TIP
        if week is None:
            wk[2].set_text("")
        elif c["week_ended"]:
            wk[2].set_text("of plan · new week · next reading within 5 min")
        elif c["resets"] is None:
            wk[2].set_text("of plan · reset time not reported")
        elif week >= 100:
            wk[2].set_text(f"limited · back at {c['resets']:%a %-I:%M %p}")
            week_tip += (f"\n\nThe weekly limit is used up. It resets {c['resets']:%A %-d %b %-I:%M %p}, "
                         f"in {countdown(c['reset_in'])}.")
        else:
            gone = c["pace"] * 100
            # 5 points either side of an even pace still counts as on it
            pace = ("ahead of pace" if week > gone + 5 else "under pace" if week < gone - 5
                    else "on pace")
            wk[2].set_text(f"{pace} · resets {c['resets']:%a %-I:%M %p}")
            week_tip += (f"\n\n{week:.0f}% of the plan used with {gone:.0f}% of the week gone: "
                         f"{pace}. Resets {c['resets']:%A %-d %b %-I:%M %p}, in "
                         f"{countdown(c['reset_in'])}.")
        self.claude_items[1].set_tooltip_text(week_tip)

        dy[0].set_text("DAY")
        dy[1].set_text(f"{tokens(today)}" if today is not None else "No reading yet")
        if today is None:
            dy[2].set_text("")
        elif c["budget"]:
            dy[2].set_text(f"tokens today · {100 * today / c['budget']:.0f}% of "
                           f"{tokens(c['budget'])} budget")
        elif ref:
            dy[2].set_text(f"tokens today · {100 * today / ref:.0f}% of {tokens(ref)} average")
        else:
            dy[2].set_text("tokens today · no earlier day to average")

        avg = ref
        self.bars.set(c["bars"] if c else [], avg, CLAUDE, CORAL)
        recorded = [v for _l, v, _t in (c["bars"] if c else []) if v is not None]
        parts = []
        if recorded:
            parts.append(f"week {tokens(sum(recorded))}" if len(recorded) == 7
                         else f"{len(recorded)} day{'s' if len(recorded) != 1 else ''} · "
                         f"{tokens(sum(recorded))}")
        if avg:
            parts.append(f"dashed: {'budget' if c['budget'] else 'avg'} {tokens(avg)}")
        self.bars_note.set_text(" · ".join(parts))
        self.bars_note.set_tooltip_text(
            "Dashed line: your daily budget (SUPER+I > Dashboard), or the average of earlier "
            "recorded days while it is Auto. Tokens are Claude Code on this PC, without cache reads.")

        hist = c["history"] if c else {}
        self.claude_heat.set(hist, c["first"] if c else None, CLAUDE, CORAL)
        self.heat_note.set_text(f"since {datetime.fromisoformat(c['first']):%-d %b} · busiest "
                                f"{tokens(max(hist.values(), default=0))}" if hist else "")
        st = claude_calendar_stats(hist, c["first"] if c else None, datetime.now().date())
        dash = "—"
        self.heat_stat["active"].set_text(f"{st['active']} of {st['recorded']}" if st["recorded"] else dash)
        self.heat_stat["streak"].set_text(
            f"{st['streak']}d · best {st['best']}d"
            if st["streak"] is not None else dash)
        self.heat_stat["avg"].set_text(tokens(st["avg"]) if st["avg"] else dash)
        self.heat_stat["weekday"].set_text(st["weekday"] or dash)
        self.heat_stat["weekday"].set_tooltip_text(
            None if st["weekday"] else "Needs two weeks of records to compare weekdays")

        late = c and c["age"] is not None and c["age"] > CLAUDE_STALE
        when = since(c["age"]) if c and c["age"] is not None else "unknown"
        self.claude_note.set_css_classes(["hint"] if c and c["ok"] and not late
                                         else ["hint", "dash-status-text", "watch"])
        self.claude_note.set_tooltip_text(c["error"] if c and not c["ok"] else None)
        self.claude_note.set_text("No usage data yet" if not c
                                  else f"Not updating · last reading {when}" if not c["ok"]
                                  else f"Stale · updated {when}" if late
                                  else f"{c['plan']} · updated {when}")


# --------------------------------------------------------------------------- #
# Hyprland                                                                     #
# --------------------------------------------------------------------------- #
class Hypr:
    """Hyprland's two sockets directly, so nothing here spawns hyprctl: requests on
    .socket.sock, workspace changes pushed on .socket2.sock. Any failure leaves the
    dashboard behaving as if it were on screen."""

    def __init__(self, on_change):
        base = os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), "hypr",
                            os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", ""))
        self._cmd = os.path.join(base, ".socket.sock")
        self._on_change = on_change
        self._buf = b""
        try:
            self._events = socket.socket(socket.AF_UNIX)
            self._events.connect(os.path.join(base, ".socket2.sock"))
            self._events.setblocking(False)
            GLib.io_add_watch(self._events.fileno(), GLib.PRIORITY_DEFAULT,
                              GLib.IOCondition.IN | GLib.IOCondition.HUP, self._on_events)
        except OSError:
            self._events = None

    def ask(self, request: str) -> str:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(1)
            s.connect(self._cmd)
            s.sendall(request.encode())
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        return out.decode(errors="replace")

    def _on_events(self, _fd, _cond):
        try:
            data = self._events.recv(65536)
        except BlockingIOError:
            return True
        except OSError:
            return False
        if not data:
            return False
        lines = data.split(b"\n")
        if any(line.startswith(HYPR_EVENTS) for line in lines):
            self._on_change()
        # Complete lines only for the `dash` guard: a recv can end mid-line.
        self._buf += data
        *done, self._buf = self._buf.split(b"\n")
        actions = dash_actions(line.decode(errors="replace") for line in done)
        if actions:
            GLib.idle_add(self._run_dash_actions, actions)
        return True

    def on_screen(self) -> bool:
        """Is one of this process's windows on a workspace some monitor is showing?"""
        try:
            clients = json.loads(self.ask("j/clients"))
            showing = set()
            for mon in json.loads(self.ask("j/monitors")):
                showing |= {mon["activeWorkspace"]["id"], mon["specialWorkspace"]["id"]}
        except (OSError, ValueError, KeyError):
            return True
        mine = [c["workspace"]["id"] for c in clients if c.get("pid") == os.getpid()]
        return not mine or any(w in showing for w in mine)

    def go_back(self) -> None:
        """Leave the dashboard's workspace; never quit, it stays open all session."""
        try:
            mine = {c["workspace"]["id"] for c in json.loads(self.ask("j/clients"))
                    if c.get("pid") == os.getpid()}
            if json.loads(self.ask("j/activeworkspace")).get("id") in mine:
                self.ask("/dispatch workspace previous")
        except (OSError, ValueError, KeyError):
            pass

    # -- `dash` belongs to the dashboard ------------------------------------- #
    # The window and its workspace are one unit: moving the dashboard to a screen moves `dash`
    # there, any other window landing on `dash` goes to the lowest-numbered workspace on that
    # screen, and closing the dashboard takes `dash` away. Hyprland never deletes a workspace a
    # monitor is showing, even an empty one, which is why closing has to switch the screen away.

    def _j(self, what: str):
        return json.loads(self.ask(f"j/{what}"))

    @staticmethod
    def _ours(c: dict) -> bool:
        """The dashboard and its own dialogs (class python3, same process)."""
        return c.get("pid") == os.getpid() or c.get("class") == DASH_CLASS

    def _client(self, addr: str) -> dict | None:
        return next((c for c in self._j("clients") if c.get("address") == addr), None)

    def _focused_monitor(self) -> str | None:
        return next((m["name"] for m in self._j("monitors") if m.get("focused")), None)

    def _dash_monitor(self) -> str | None:
        return next((w["monitor"] for w in self._j("workspaces") if w["name"] == DASH_WS), None)

    def _home_ws(self, mon: str) -> int | None:
        ids = [w["id"] for w in self._j("workspaces") if w["monitor"] == mon and w["id"] > 0]
        return min(ids) if ids else None

    def _free_ws(self) -> int:
        used = {w["id"] for w in self._j("workspaces")}
        return next(i for i in range(1, 100) if i not in used)

    def _show_home(self, mon: str) -> None:
        """Make `mon` show its lowest-numbered workspace (a new one if it has none)."""
        self.ask(f"/dispatch focusmonitor {mon}")
        self.ask(f"/dispatch workspace {self._home_ws(mon) or self._free_ws()}")

    def _send_home(self, addr: str, mon: str, follow: bool) -> None:
        home = self._home_ws(mon)
        new = home is None
        if new:                                # nothing numbered on that screen: a new number
            home = self._free_ws()
        verb = "movetoworkspace" if follow else "movetoworkspacesilent"
        self.ask(f"/dispatch {verb} {home},address:{addr}")
        if new:                                # created on the focused screen: make sure it's `mon`
            ws = next((w for w in self._j("workspaces") if w["id"] == home), None)
            if ws and ws["monitor"] != mon:
                self.ask(f"/dispatch moveworkspacetomonitor {home} {mon}")

    def _evict(self, addr: str, follow: bool) -> None:
        c = self._client(addr)
        if not c or self._ours(c) or c["workspace"]["name"] != DASH_WS:
            return
        mon = self._dash_monitor() or self._focused_monitor()
        if mon:
            self._send_home(addr, mon, follow)

    def _pull_back(self, addr: str, ws_id: int, ws_name: str) -> None:
        """The dashboard was moved off `dash`: take `dash` to that screen and the window back in."""
        c = self._client(addr)
        if not c or c.get("class") != DASH_CLASS or c["workspace"]["name"] == DASH_WS:
            return
        if ws_name.startswith("special"):
            mon = self._focused_monitor()
        else:
            mon = next((w["monitor"] for w in self._j("workspaces") if w["id"] == ws_id), None)
        if mon and self._dash_monitor() not in (None, mon):
            self.ask(f"/dispatch moveworkspacetomonitor name:{DASH_WS} {mon}")
        self.ask(f"/dispatch movetoworkspace name:{DASH_WS},address:{addr}")

    def _run_dash_actions(self, actions) -> bool:
        for kind, *args in actions:
            try:
                if kind == "evict":
                    self._evict(args[0], follow=True)
                else:
                    self._pull_back(*args)
            except (OSError, ValueError, KeyError, TypeError):
                traceback.print_exc()
        return False                            # one-shot idle callback

    def sweep_dash(self) -> bool:
        """At start: windows left on `dash` from before go home without moving your view."""
        try:
            for c in self._j("clients"):
                if c["workspace"]["name"] == DASH_WS and not self._ours(c):
                    self._evict(c["address"], follow=False)
        except (OSError, ValueError, KeyError, TypeError):
            traceback.print_exc()
        return False

    def release_dash(self) -> None:
        """Closing the dashboard: strays go home, and any screen showing `dash` moves to its
        lowest-numbered workspace, so Hyprland deletes the now empty, unshown `dash`."""
        try:
            focused = self._focused_monitor()
            self.sweep_dash()
            stuck = [m["name"] for m in self._j("monitors")
                     if m["activeWorkspace"]["name"] == DASH_WS]
            for mon in stuck:
                self._show_home(mon)
            if focused and focused not in stuck:
                self.ask(f"/dispatch focusmonitor {focused}")
        except (OSError, ValueError, KeyError, TypeError):
            traceback.print_exc()


# --------------------------------------------------------------------------- #
# window                                                                       #
# --------------------------------------------------------------------------- #
PAGE_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "taskbar-dashboard.page")


def _remember_page(page: str) -> None:
    """The page on screen, for themes.restart_dashboard(): a theme switch restarts the dashboard
    (its stylesheet and chart colours are read once) and it reopens where it was."""
    try:
        with open(PAGE_FILE, "w", encoding="utf-8") as fh:
            fh.write(page)
    except OSError:
        pass


class Dashboard(Gtk.ApplicationWindow):
    def __init__(self, app, page: str, cfg: dict | None = None):
        super().__init__(application=app, title="Dashboard")
        # SUPER+Q takes `dash` away with the dashboard (a theme restart signals the process
        # instead, so it never gets here and you stay on `dash`).
        self.connect("close-request", lambda _w: self.hypr.release_dash() or False)
        cfg = cfg or config.load()
        self.set_default_size(1600, 900)
        self._navs: dict[str, Gtk.Button] = {}
        self._tips: list[RailTip] = []
        self._n = 0
        self._fans_busy = self._slow_busy = False
        self.page = None
        self.visible_now = True
        self.tasks = None                # built on first visit
        self.graph = None                # built on first visit; dropped when unused (_release_graph)
        self.routine_page = None         # built on first visit (routine_view)
        self.lessons_page = None         # lessons_gate.GatePage: the password, then the tree
        self._left_graph_at = None       # when another page replaced the graph (monotonic s)
        self._cfg = cfg
        self.interval = cfg["monitor_interval"]
        self.machine = Machine(self.interval, cfg["history_minutes"])

        root = hbox(0, "app-root dash-root")
        self.set_child(root)

        rail = vbox(6, "dash-rail")
        for key, icon, name in PAGES:
            b = btn(icon, "dash-nav", on_click=lambda k=key: self.goto(k))
            self._navs[key] = b
            self._tips.append(RailTip(b, name))
            rail.append(b)
        root.append(rail)

        self.stack = Gtk.Stack(hexpand=True, vexpand=True, transition_duration=180,
                               transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.overview = Overview(self.goto)
        self.overview.lesson.open_uri = self.open_uri
        self._cfg_stamp = config.stamp()
        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.set_child(self.overview)
        self._vadj = scroll.get_vadjustment()
        self._vadj.connect("notify::page-size", lambda a, _p: GLib.idle_add(
            self.overview.fit_focus, a.get_page_size()))
        self.stack.add_named(scroll, "overview")
        root.append(self.stack)

        key = Gtk.EventControllerKey()
        key.connect("key-pressed", self._on_key)
        self.add_controller(key)
        # Ctrl+PageDown / PageUp: next / previous page (2026-11-28). Capture phase, so a focused
        # entry or list never swallows it.
        pages = Gtk.EventControllerKey()
        pages.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        pages.connect("key-pressed", self._on_page_key)
        self.add_controller(pages)

        self._load_css()
        self.apply_config(cfg)
        self.machine.sample(status=page == "overview")     # primes the rate counters
        self.hypr = Hypr(self._check_visible)
        GLib.timeout_add(800, self.hypr.sweep_dash)      # strays already on `dash` go home
        self.overview.on_view = self._view_changed
        global ON_POMODORO_CHANGE
        ON_POMODORO_CHANGE = lambda: self._render(machine=False, force=True)
        self.goto(page)
        GLib.timeout_add(1000, self._tick)
        GLib.timeout_add(600, lambda: self._check_visible() or False)
        # Claude usage: the collector replaces claude.json by rename (Waybar is signalled, UYANIXUS
        # watches it too), so a new reading shows here at once, not at the next minute's poll.
        os.makedirs(os.path.dirname(CLAUDE_CACHE), exist_ok=True)
        self._claude_mon = Gio.File.new_for_path(os.path.dirname(CLAUDE_CACHE)).monitor_directory(
            Gio.FileMonitorFlags.WATCH_MOVES)
        self._claude_mon.connect("changed", self._claude_changed)

    # -- navigation -------------------------------------------------------- #
    def goto(self, page: str, select: str | None = None, field: str | None = None,
             tab: str | None = None):
        if page not in self._navs and page != "lessons":
            page = "overview"
        if page == "routine" and self.routine_page is None:
            import routine_view          # only when first wanted
            self.routine_page = routine_view.RoutinePage()
            self.stack.add_named(self.routine_page, "routine")
        if page != "lessons" and self.lessons_page is not None:
            self.lessons_page.lock()     # private: leaving the page locks it
        if page == "lessons" and self.lessons_page is None:
            import lessons_gate          # only when first wanted
            self.lessons_page = lessons_gate.GatePage(
                self._cfg, self.open_uri, on_seen=self.overview.lesson.refresh)
            self.stack.add_named(self.lessons_page, "lessons")
        if page == "tasks" and self.tasks is None:
            self.tasks = Manager()
            self.stack.add_named(self.tasks, "tasks")
        if self.graph is not None and page != "graph":
            self.graph.pause()           # its motion finishes at once: nothing moves unseen
            if self._left_graph_at is None:
                self._left_graph_at = time.monotonic()
        if page == "graph":
            self._left_graph_at = None
        if page == "graph" and self.graph is None:
            import notegraph_view        # only when first wanted: Overview starts without it
            self.graph = notegraph_view.GraphPage(self._cfg, self.open_uri)
            self.stack.add_named(self.graph, "graph")
        self.page = page
        _remember_page(page if page != "lessons" else "overview")   # a restart never reopens it
        self.stack.set_visible_child_name(page)
        for k, b in self._navs.items():
            (b.add_css_class if k == page else b.remove_css_class)("active")
        self._render(force=True)
        if page == "routine" and (select or field):
            self.routine_page.select(select, field)
        elif page == "routine" and tab:
            self.routine_page.show_tab(tab)
        if page == "lessons":
            GLib.idle_add(self.lessons_page.focus_entry)
        self._poll_fans()                # this page's slow readings: others may have paused them
        self._poll_slow()
        self._apps_sync()

    PAGE_KEYS = {Gdk.KEY_Page_Down: 1, Gdk.KEY_KP_Page_Down: 1, Gdk.KEY_Page_Up: -1, Gdk.KEY_KP_Page_Up: -1}

    def _on_page_key(self, _c, keyval, _kc, state):
        step = self.PAGE_KEYS.get(keyval)
        mods = state & Gtk.accelerator_get_default_mod_mask()
        if step is None or mods != Gdk.ModifierType.CONTROL_MASK:
            return False
        keys = [k for k, *_ in PAGES]
        cur = keys.index(self.page) if self.page in keys else 0
        self.goto(keys[(cur + step) % len(keys)])
        # focus into the page now showing, not left on a widget of the hidden one
        GLib.idle_add(self._focus_page)
        return True

    def _focus_page(self):
        if self.page == "lessons" and self.lessons_page is not None and not self.lessons_page.unlocked:
            self.lessons_page.focus_entry()      # straight into the password box
            return False
        child = self.stack.get_visible_child()
        if child is not None:
            child.child_focus(Gtk.DirectionType.TAB_FORWARD)
        return False

    def _on_key(self, _c, keyval, _kc, _state):
        if keyval == Gdk.KEY_Escape:
            if not (self.page == "tasks" and self.tasks.handle_escape()):
                self.hypr.go_back()
            return True
        return False

    # -- the one schedule: 1 s; only /proc samples run while off screen ------ #
    def _check_visible(self):
        # Called from Hyprland's event watch: GLib removes a callback that raises, and the
        # dashboard would never notice a workspace change again. Log and carry on, like _tick.
        try:
            self._check_visible_now()
        except Exception:
            traceback.print_exc()

    def _check_visible_now(self):
        now = self.hypr.on_screen()
        if now and not self.visible_now:
            self.visible_now = True
            self._render(force=True)
            self._poll_fans()
            self._poll_slow()
        if not now:
            for tip in self._tips:
                tip.hide()
            if self.visible_now and self.graph is not None:
                self.graph.pause()
            if self.lessons_page is not None:
                self.lessons_page.lock()     # off screen: the private page locks
        self.visible_now = now
        self._apps_sync()

    def _reload_config(self):
        """Settings (SUPER+I) replaces dashboard.json: one stat a second, no timer of its own."""
        stamp = config.stamp()
        if stamp != self._cfg_stamp:
            self._cfg_stamp = stamp
            self.apply_config(config.load())
            self._render()          # cleared graphs redraw now, not at the next sample

    def apply_config(self, cfg: dict) -> None:
        """Preferences that take effect on a running window. (default_page only matters
        when the process starts, see App.do_command_line.)"""
        on = cfg["animations"]
        charts.ANIMATE = on
        kind = Gtk.StackTransitionType.CROSSFADE if on else Gtk.StackTransitionType.NONE
        self.stack.set_transition_type(kind)
        self.overview.set_animations(on)
        if on:
            self.remove_css_class("dash-noanim")
        else:
            self.add_css_class("dash-noanim")
        global TEMP_LIMITS, USE_LIMITS
        TEMP_LIMITS = (cfg["temp_warn"], cfg["temp_critical"])
        USE_LIMITS = (cfg["use_warn"], cfg["use_critical"])
        if cfg["monitor_interval"] != self.interval:
            self.interval = cfg["monitor_interval"]
            self.machine.set_interval(self.interval)
        self.machine.set_minutes(cfg["history_minutes"])
        self.overview.set_history(config.history_len(self.interval, self.machine.minutes),
                                  self.machine.minutes)
        self.overview.apply_analytics(cfg)
        self.overview.apply_layout(cfg)
        self._apply_sections(cfg)
        self._cfg = cfg
        if self.graph is not None:
            self.graph.apply_config(cfg)
        if self.lessons_page is not None:
            self.lessons_page.apply_config(cfg)

    def _release_graph(self) -> None:
        """Another page has shown for GRAPH_RELEASE_S: drop the Note graph page (its widgets, the
        parsed vault, the simulation and the cached images, about 16 MiB) and hand the memory back.
        The next visit builds it again, as the first one did (a scan in a thread, then the bloom).
        Not done while `dash` is merely hidden with the graph showing: that costs no CPU."""
        page, self.graph, self._left_graph_at = self.graph, None, None
        if page is None:
            return
        view = page.view
        page.release()
        self.stack.remove(page)
        # GTK signal closures point at the page's methods while the page owns those widgets: a
        # cycle through GObject that Python's gc cannot see, so the page leaked on every release.
        # Disposing drops the widgets' children and controllers (and their closures); clearing the
        # Python side drops the rest.
        for w in (page, view):           # the page first: it lets go of the view (its child)
            try:
                w.run_dispose()
            except Exception:
                traceback.print_exc()
            w.__dict__.clear()
        del page, view
        import gc
        gc.collect()
        try:                             # glibc keeps freed heap otherwise: PSS would not drop
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError):
            pass

    def open_uri(self, uri: str) -> None:
        """Hand a link to its app through Hyprland, so the app is never this process's child.
        A new Obsidian window that opens on `dash` is sent home with the view (dash_actions);
        one already open elsewhere is focused, which takes you to its workspace."""
        try:
            running = any(c.get("class", "").lower() == "obsidian" for c in self.hypr._j("clients"))
            self.hypr.ask(f"/dispatch exec xdg-open {shlex.quote(uri)}")
            if running:
                GLib.timeout_add(300, lambda: bool(
                    self.hypr.ask("/dispatch focuswindow class:^(obsidian)$")) and False)
        except (OSError, ValueError):
            traceback.print_exc()

    def _apply_sections(self, cfg: dict) -> None:
        """Section visibility, live. Hiding only hides: the Machine's always-on samples, the task
        and Pomodoro readers and the history all keep running. Only readings that nothing
        showing uses any more are paused (fans, Claude's cache, Wi-Fi/AC, the power profile) and
        are taken straight away when their panel comes back."""
        self.overview.apply_sections(cfg)
        self._update_needs()

    def _update_needs(self) -> bool:
        """Re-read what is on screen; take any reading that just became needed at once."""
        was, self.machine.need = self.machine.need, self.overview.needs()
        fresh = any(v and not was[k] for k, v in self.machine.need.items())
        if fresh:
            self.machine.refresh_status()
            self._poll_fans()
            self._poll_slow()
        self._apps_sync()
        return fresh

    def _apps_sync(self) -> None:
        """The APPS reader runs only while APPS is actually on screen: Overview is the page,
        the dashboard's workspace is showing, and APPS is the chosen view. Anything else pauses
        it at once; _tick ends it after apps_view.APPS_RELEASE_S."""
        if not hasattr(self, "overview"):
            return
        self.overview.apps_page.set_active(self.page == "overview" and self.visible_now
                                           and self.overview.apps_shown())

    def _view_changed(self) -> None:
        """SYSTEM | CLAUDE switched: start/stop the readings, and draw the view now from the
        history that kept being sampled."""
        self._update_needs()
        if self.page == "overview":
            self.overview._claude_sig = None
            self.overview.show_machine(self.machine)

    def _tick(self):
        # A GLib timeout that raises is removed for good: the dashboard would freeze. So any
        # error is logged (stderr -> ~/.cache/taskbar/dashboard.log) and the schedule goes on.
        try:
            self._n += 1
            n = self._n
            self._reload_config()
            sampled = n % self.interval == 0
            if sampled:
                self.machine.sample(status=self.visible_now and self.page == "overview")
            if (self._left_graph_at is not None and self.page != "graph"
                    and time.monotonic() - self._left_graph_at >= GRAPH_RELEASE_S):
                self._release_graph()
            if n % 5 == 0:
                self.overview.apps_page.release_if_idle()
            if self.visible_now:
                self._render(machine=sampled)
                if self.page == "overview":          # content or sections can move the minimum
                    self.overview.fit_focus(self._vadj.get_page_size())
                if n % 10 == 0:
                    self._poll_fans()
                if n % 60 == 0:
                    self._poll_slow()
        except Exception:
            traceback.print_exc()
        return True

    def _render(self, machine=True, force=False):
        if self.page == "overview":
            self.overview.tick(force=force)
            if machine:
                self.overview.show_machine(self.machine)
        elif self.page == "graph" and self.graph is not None:
            self.graph.tick(force=force)
        elif self.page == "routine" and self.routine_page is not None:
            self.routine_page.tick(force=force)
        elif self.page == "lessons" and self.lessons_page is not None:
            self.lessons_page.tick(force=force)

    def _poll_fans(self):
        if self._fans_busy or self.page != "overview" or not self.machine.need["fans"]:
            return                                          # only Overview shows fans
        self._fans_busy = True

        def work():
            try:
                reading = Machine.fans_reading()
            except Exception:
                traceback.print_exc()
                reading = {}
            GLib.idle_add(self._applied, "_fans_busy", reading)

        threading.Thread(target=work, daemon=True).start()

    def _poll_slow(self):
        if self._slow_busy or self.page != "overview":     # only Overview shows any of it
            return
        self._slow_busy = True

        def work():
            try:
                reading = self.machine.slow_reading()
            except Exception:
                traceback.print_exc()
                reading = {}
            GLib.idle_add(self._applied, "_slow_busy", reading)

        threading.Thread(target=work, daemon=True).start()

    def _claude_changed(self, _mon, f, other, ev):
        """A new reading in the usage cache: one small JSON read, so on this thread."""
        try:
            if (os.path.basename(CLAUDE_CACHE) not in {g.get_basename() for g in (f, other) if g}
                    or ev not in (Gio.FileMonitorEvent.CHANGES_DONE_HINT, Gio.FileMonitorEvent.CREATED,
                                  Gio.FileMonitorEvent.MOVED_IN, Gio.FileMonitorEvent.RENAMED)
                    or not self.machine.need["claude"]):
                return
            self.machine.apply({"claude": claude_reading()})
            if self.visible_now:              # hidden: shown from this reading when it comes back
                self._render()
        except Exception:                     # a monitor callback must never take the window down
            traceback.print_exc()

    def _applied(self, flag: str, reading: dict):
        setattr(self, flag, False)
        try:
            self.machine.apply(reading)
            self._render()
        except Exception:
            traceback.print_exc()
        return False

    def _load_css(self):
        prov = Gtk.CssProvider()
        try:
            with open(CSS_PATH, encoding="utf-8") as fh:
                prov.load_from_string(derive_css(fh.read()))
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), prov, Gtk.STYLE_PROVIDER_PRIORITY_USER)
        except (GLib.Error, OSError):
            pass


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="dev.taskbar.Dashboard",
                         flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.dash = None

    def do_command_line(self, cmdline):
        args = cmdline.get_arguments()[1:]
        page = args[args.index("--page") + 1] if "--page" in args and \
            args.index("--page") + 1 < len(args) else None
        if self.dash is None:
            cfg = config.load()
            self.dash = Dashboard(self, page or cfg["default_page"], cfg)
            self.dash.present()
        else:
            if page:
                self.dash.goto(page)
            self.dash.present()
        return 0


if __name__ == "__main__":
    App().run(sys.argv)
