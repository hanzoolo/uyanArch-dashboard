"""The Routine & stats page's statistics sections: Routine, Focus, Tasks, Claude (2026-11-25).

One scrolling page since the same evening (tabs dropped): each section is a tinted container
(``Section``: its category's themed hue, a faint fill and a 3 px inset accent) with its own range
switch in the header. Focus also carries what the retired Pomodoro STATS tab showed (streak, daily
average, the goal line, the 12-week calendar).

The detail behind Overview's small summaries. Each tab is built on its first visit and reads
only while it is on screen (the page's ``tick`` reaches only the visible tab), and only when its
source changed (file mtimes), except Claude, whose index is brought up to date at most once a
minute, in a worker thread (claude_activity: incremental, a few ms after the first build).

The numbers come from claude_activity.py and stats_core.py (no GTK); this file only lays them
out. Charts are charts.StackedBars: hover a bar to see its parts in the detail panel beside it,
click to pin it. A part's colour follows its name, never its rank (``Slots``), from a validated
colour-blind-safe set; names past the sixth fold into a grey "Other" in the bars, while the detail
panel still lists every one.
"""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
from datetime import date

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

import charts  # noqa: E402
import claude_activity as ca  # noqa: E402
import nudge  # noqa: E402
import pomodoro_core as pomo  # noqa: E402
import routine_core as routine  # noqa: E402
import stats_core as sc  # noqa: E402
import taskbar_core as core  # noqa: E402
from gui import FocusBox, activatable, hbox, vbox  # noqa: E402
from stats_view import BLUE, CLAUDE, CORAL, GREEN, HeatMap  # noqa: E402  (themed)

# Categorical series, in fixed slot order (dataviz reference palette; validated 2026-11-25 with
# validate_palette.js: dark set on #111214 passes every check, worst adjacent CVD ΔE 10.1; the
# light set passes with a contrast relief, which the legend + detail panel's text satisfy).
# Deliberately not theme colours: a series keeps its identity whatever the look.
SERIES_DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23")
SERIES_LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17")
OTHER = "Other"


def _rgb(h: str) -> tuple:
    return tuple(int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))


LIGHT_LOOK = sum(charts.FG[:3]) / 3 < 0.5          # dark text = a light look (Daylight)
SERIES = tuple(_rgb(c) for c in (SERIES_LIGHT if LIGHT_LOOK else SERIES_DARK))
KIND_SLOTS = {"commands": 0, "editing": 1, "reading": 2, "talking": 3, "planning": 4, "subagents": 5}
RANGE_DAYS = {k: n for k, _name, n in sc.RANGES}
OTHER_ALPHA = 0.45                                  # the grey "Other" key (BAR_OFF's hue, visible)


def _label(s="", css=None, ellipsize=False, xalign=0.0, wrap=False) -> Gtk.Label:
    w = Gtk.Label(label=s, xalign=xalign)
    for c in (css or "").split():
        w.add_css_class(c)
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.END)
        w.set_hexpand(True)
    if wrap:
        w.set_wrap(True)
    return w


def _clear(box: Gtk.Widget) -> None:
    while (c := box.get_first_child()) is not None:
        box.remove(c)


def _mtime(path) -> int | None:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


# -- small pieces ------------------------------------------------------------- #
class Seg(Gtk.Box):
    """The dashboard's segmented control (FOCUS | ROUTINE look): one outlined row, the chosen
    segment tinted, with a 2 px line in ``colour``."""

    def __init__(self, entries, on_select, colour=GREEN):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self.add_css_class("dash-segs")
        self.set_halign(Gtk.Align.START)
        self.colour, self.tabs, self.labels, self.marks = colour, {}, {}, {}
        for key, name in entries:
            tab = FocusBox(Gtk.Orientation.VERTICAL, 3, "dash-seg")     # Tab / arrows land on it
            label = _label(name, "dash-label")
            label.set_cursor(Gdk.Cursor.new_from_name("pointer"))
            mark = charts.Swatch(10, 2)
            mark.set_hexpand(True)
            tab.append(label)
            tab.append(mark)
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, k=key: on_select(k))
            tab.add_controller(click)
            # keyboard on the segment box (2026-11-28): the old handler sat on the label, which
            # never takes focus, so it never ran. See gui.FocusBox.
            activatable(tab, lambda k=key: on_select(k))
            self.append(tab)
            self.tabs[key], self.labels[key], self.marks[key] = tab, label, mark

    def choose(self, key: str) -> None:
        for k in self.tabs:
            on = k == key
            (self.labels[k].add_css_class if on else self.labels[k].remove_css_class)("hot")
            (self.tabs[k].add_css_class if on else self.tabs[k].remove_css_class)("on")
            self.marks[k].set(self.colour if on else None)


class Slots:
    """name -> colour, kept while the name stays in the top six (colour follows the entity)."""

    def __init__(self, fixed: dict | None = None):
        self.fixed, self.map = fixed, {}

    def colours(self, ranked: list[str]) -> dict:
        if self.fixed is not None:
            return {n: SERIES[i] for n, i in self.fixed.items() if n in ranked}
        top = ranked[:len(SERIES)]
        self.map = {n: i for n, i in self.map.items() if n in top}
        free = [i for i in range(len(SERIES)) if i not in self.map.values()]
        for n in top:
            if n not in self.map:
                self.map[n] = free.pop(0)
        return {n: SERIES[i] for n, i in self.map.items()}


def fold(bars, colours: dict) -> list[tuple[str, dict]]:
    """Names without a colour become one grey "Other" part (the detail panel keeps them all)."""
    out = []
    for label, parts in bars:
        p = {n: v for n, v in parts.items() if n in colours}
        rest = sum(v for n, v in parts.items() if n not in colours)
        if rest:
            p[OTHER] = rest
        out.append((label, p))
    return out


def ranked(bars) -> list[str]:
    tot: dict = {}
    for _l, parts in bars:
        for n, v in parts.items():
            tot[n] = tot.get(n, 0) + v
    return [n for n, _v in sorted(tot.items(), key=lambda kv: -kv[1]) if _v > 0]


def _fixed_chars(w: Gtk.Label, n: int) -> Gtk.Label:
    """A label whose natural width is n chars whatever its text (ellipsized past that)."""
    w.set_width_chars(n)
    w.set_max_width_chars(n)
    return w


class Detail(Gtk.Box):
    """Beside a chart: the hovered / pinned bar's parts, or the whole range's.

    Its size never depends on what it shows (2026-11-26). It used to rebuild its rows on every
    hover, so a bar with ten parts made it ~100 px taller than one with two: the chart beside it
    (valign fill) grew and shrank with it and everything below jumped. Now ``LIMIT`` row slots
    and the "+ N more" line are built once, unused ones go transparent, and every label has a fixed
    width in chars, so the panel is the same width and height for every bar."""
    LIMIT = 8
    NAME_CHARS = 30

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        self.add_css_class("stats-detail")
        self.set_hexpand(False)                 # its labels' hexpand must not widen it
        self.set_valign(Gtk.Align.START)
        self.title = _fixed_chars(_label("", "dash-sub", ellipsize=True), 34)
        self.total = _fixed_chars(_label("", "stats-big", ellipsize=True), 16)
        self.rows = vbox(6)
        self.slots = []
        for _i in range(self.LIMIT):
            row = hbox(10)
            sw = charts.Swatch(11, 11)
            sw.set_valign(Gtk.Align.CENTER)
            nm = _fixed_chars(_label("x", "stats-cell", ellipsize=True), self.NAME_CHARS)
            val = _fixed_chars(_label("x", "stats-cell dash-legend-value", xalign=1.0), 7)
            pct = _fixed_chars(_label("x", "hint stats-pct", xalign=1.0), 4)
            for w in (sw, nm, val, pct):
                row.append(w)
            self.rows.append(row)
            self.slots.append((row, sw, nm, val, pct))
        self.more = _fixed_chars(_label("x", "hint", ellipsize=True), 34)
        self.rows.append(self.more)
        self.hint = _fixed_chars(_label("Hover a bar for its breakdown; click to pin it.", "hint",
                                        ellipsize=True), 34)
        for w in (self.title, self.total, self.rows, self.hint):
            self.append(w)

    def show(self, title: str, parts: dict, colours: dict, fmt) -> None:
        self.title.set_text(title)
        self.title.set_tooltip_text(title)
        total = sum(parts.values())
        self.total.set_text(fmt(total) if total else "nothing recorded")
        items = sorted(((n, v) for n, v in parts.items() if v > 0), key=lambda kv: -kv[1])
        for k, (row, sw, nm, val, pct) in enumerate(self.slots):
            if k < len(items):
                name, v = items[k]
                sw.set(colours.get(name) or charts.BAR_OFF[:3], 1.0 if name in colours else OTHER_ALPHA)
                nm.set_text(name)
                nm.set_tooltip_text(name)
                val.set_text(fmt(v))
                pct.set_text(f"{v / total * 100:.0f}%")
                row.set_opacity(1.0)
            else:                               # keeps its height: the panel never resizes
                nm.set_tooltip_text(None)
                row.set_opacity(0.0)
        if len(items) > self.LIMIT:
            rest = sum(v for _n, v in items[self.LIMIT:])
            self.more.set_text(f"+ {len(items) - self.LIMIT} more · {fmt(rest)}")
            self.more.set_opacity(1.0)
        else:
            self.more.set_opacity(0.0)


class Legend(Gtk.FlowBox):
    def __init__(self):
        super().__init__(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=12,
                         column_spacing=26, row_spacing=6)
        self.set_homogeneous(False)
        self.set_halign(Gtk.Align.START)        # packed left, not spread across the width

    def show(self, names: list[str], colours: dict, other: bool) -> None:
        self.remove_all()
        for n in names + ([OTHER] if other else []):
            row = hbox(6)
            sw = charts.Swatch(10, 10)
            sw.set(colours.get(n) or charts.BAR_OFF[:3], 1.0 if n in colours else OTHER_ALPHA)
            row.append(sw)
            lab = _label(n if len(n) <= 40 else n[:39] + "…", "hint")
            lab.set_tooltip_text(n)
            row.append(lab)
            self.append(row)


def readings_row() -> Gtk.Box:
    """The headline figures' row: its tiles share the section's full width equally (2026-11-26;
    they were a fixed 176 px each, which left most of a wide section empty)."""
    box = hbox(12, "stats-readings")
    box.set_homogeneous(True)
    box.set_hexpand(True)
    return box


def readings(box: Gtk.Box, items: list[tuple[str, str, str]]) -> None:
    """A row of headline figures as equal tiles: (value, caption, tooltip)."""
    _clear(box)
    for value, caption, tip in items:
        tile = vbox(4, "stats-tile")
        tile.set_hexpand(True)
        val = _label(value, "stats-big")
        val.set_ellipsize(Pango.EllipsizeMode.END)   # a fallback: the full text is in the tooltip
        val.set_width_chars(4)                  # small minimums, so the row's homogeneous
        tile.append(val)                        # minimum stays below the section's width
        cap = _label(caption, "hint")
        cap.set_ellipsize(Pango.EllipsizeMode.END)
        cap.set_width_chars(4)
        tile.append(cap)
        tile.set_tooltip_text(f"{value} · {caption}" + (f"\n{tip}" if tip else ""))
        box.append(tile)


def table(grid: Gtk.Grid, header: list[str], rows: list[list], aligns=None, first_w=240,
          expand=1, name_chars=40) -> None:
    """A table across the section's width (2026-11-26). The name column is at least ``first_w``
    and at most ``name_chars`` wide (ellipsized, full text on hover); the ``expand`` column takes
    the spare width. Every table puts a ``ShareBar`` there, right after the name: the wide space
    shows each row's size instead of being a gap between a name and its numbers (a stretched name
    column left ~800 px of nothing in the middle of Sessions). A hairline under the header."""
    _clear(grid)
    grow = {expand} if isinstance(expand, int) else set(expand)
    aligns = aligns or [0.0] + [1.0] * (len(header) - 1)
    for c, h in enumerate(header):
        th = _label(h, "hint stats-th", xalign=aligns[c])
        th.set_hexpand(c in grow)
        grid.attach(th, c, 0, 1, 1)
    rule = Gtk.Separator()
    rule.add_css_class("dash-rule")
    grid.attach(rule, 0, 1, len(header), 1)
    for r, row in enumerate(rows, 2):
        for c, cell in enumerate(row):
            if isinstance(cell, Gtk.Widget):
                grid.attach(cell, c, r, 1, 1)
            else:
                lab = _label(str(cell), "stats-cell" + (" dash-item" if c == 0 else ""),
                             ellipsize=c == 0, xalign=aligns[c])
                if c == 0:
                    lab.set_hexpand(0 in grow)
                    lab.set_size_request(first_w, -1)
                    lab.set_max_width_chars(name_chars)
                    lab.set_tooltip_text(str(cell))
                grid.attach(lab, c, r, 1, 1)


class ShareBar(Gtk.DrawingArea):
    """A row's size as a bar across a table's spare width: ``frac`` of the widest row, in the
    section's hue, on a faint track. Built per refresh, so it draws through charts._draw_self (a
    self-capturing draw callback would never be freed)."""

    def __init__(self, frac: float, colour: tuple, tip: str = ""):
        super().__init__()
        self.frac, self.colour = max(0.0, min(1.0, frac)), colour
        self.set_content_height(8)
        self.set_size_request(120, 8)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(charts._draw_self)
        if tip:
            self.set_tooltip_text(tip)

    def draw(self, cr, w, h):
        charts._rounded(cr, 0, 0, w, h, h / 2)
        cr.set_source_rgba(*charts.TRACK)
        cr.fill()
        if self.frac > 0:
            charts._rounded(cr, 0, 0, max(h, w * self.frac), h, h / 2)
            cr.set_source_rgba(*self.colour[:3], 0.85)
            cr.fill()


def share_bars(values: list[float], colour: tuple, fmt) -> list[ShareBar]:
    """One bar per value, scaled to the largest; the tooltip gives the share of the total."""
    top, total = max(values, default=0) or 1, sum(values) or 1
    return [ShareBar(v / top, colour, f"{fmt(v)} · {v / total * 100:.0f}% of the total")
            for v in values]


def _grid() -> Gtk.Grid:
    g = Gtk.Grid(column_spacing=32, row_spacing=10)
    g.add_css_class("stats-table")
    g.set_hexpand(True)                         # across the section, not packed left
    return g


# -- the tabs --------------------------------------------------------------------- #
# Sizes on this page (2026-11-26, "use the space"): chart text, the Focus hour profile and the
# 12-week calendar beside it share HEAT_H, and the Routine table's weekday cells.
CHART_LABEL = 13                # px before the Text size preference (charts._fs); Overview uses 11
HEAT_H = 225                    # 18 px month row + 7 rows of 26 px cells and 3 px gaps
WEEK_CELL, WEEK_GAP = 18, 4      # Routine's weekday cells and 14-day strip: one square size
WEEK_STRIDE = WEEK_CELL + WEEK_GAP
SECTION_HUES = {"routine": GREEN, "focus": CORAL, "tasks": BLUE, "claude": CLAUDE}


def section_css() -> str:
    """The containers' tints, from the themed palette (so every look recolours them and style.css
    gains no colour literal). A faint fill and a 3 px left accent as an inset shadow: a one-sided
    border is cairo's slow path (60-80 ms frames, see memory)."""
    def rgba(c, a):
        return f"rgba({round(c[0] * 255)}, {round(c[1] * 255)}, {round(c[2] * 255)}, {a})"
    out = [".stats-section, .items-section { border-radius: 12px; padding: 24px 30px 28px 33px; }",
           ".items-section { background: alpha(currentColor, 0.025);"
           " box-shadow: inset 3px 0 0 alpha(currentColor, 0.22); }"]
    out.append(".stats-tile { background: alpha(currentColor, 0.045); border-radius: 10px;"
               " padding: 14px 16px; }")
    out.append(".routine-day-chip { background: alpha(currentColor, 0.045); border-radius: 8px;"
               " padding: 10px 18px; }")
    out.append(f".routine-day-chip.done {{ background: {rgba(GREEN, 0.18)}; }}")
    for key, c in SECTION_HUES.items():
        out.append(f".stats-section.sec-{key} {{ background: {rgba(c, 0.05)};"
                   f" box-shadow: inset 3px 0 0 {rgba(c, 0.85)}; }}")
    return "\n".join(out)


_css_done = False


def install_css() -> None:
    global _css_done
    if _css_done:
        return
    prov = Gtk.CssProvider()
    prov.load_from_string(section_css())
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                              Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)
    _css_done = True


class StatTab(Gtk.Box):
    """A section: header (accent dot, title, its own range switch) over its content. ``tick()``
    each second while the page is on screen; refreshes only when its sources changed."""
    KEY, TITLE = "x", "Section"
    RANGES, DEFAULT = ("today", "7", "30"), "today"

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.add_css_class("stats-section")
        self.add_css_class(f"sec-{self.KEY}")
        self.range = self.DEFAULT
        self._sig = None
        head = hbox(10, "stats-section-head")
        dot = charts.Swatch(10, 10)
        dot.set(SECTION_HUES[self.KEY])
        head.append(dot)
        head.append(_label(self.TITLE, "stats-section-title"))
        head.append(Gtk.Box(hexpand=True))
        self.range_seg = Seg([(k, n) for k, n, _d in sc.RANGES if k in self.RANGES],
                             lambda k: GLib.idle_add(lambda: self.set_range(k) or False),
                             SECTION_HUES[self.KEY])
        self.range_seg.choose(self.range)
        self.range_seg.set_hexpand(False)       # its marks' hexpand must not pull it mid-header
        head.append(self.range_seg)
        self.append(head)

    def days(self) -> list[str]:
        return sc.days_back(RANGE_DAYS[self.range])

    def unit(self) -> str:
        return "hour" if self.range == "today" else "day"

    def bar_label(self, key: str) -> str:
        return sc.hour_label(int(key[-2:])) if self.unit() == "hour" else \
            sc.day_label(key, RANGE_DAYS[self.range])

    def tick_every(self) -> int:
        return 3 if self.unit() == "hour" else (1 if RANGE_DAYS[self.range] <= 7 else 5)

    def bar_title(self, key: str) -> str:
        if self.unit() == "hour":
            return sc.hour_span(key) + (" · today" if key[:10] == date.today().isoformat() else "")
        return date.fromisoformat(key).strftime("%A %-d %B")

    def set_range(self, key: str) -> None:
        self.range = key
        self.range_seg.choose(key)
        self.tick(force=True)

    def signature(self):
        return None

    def tick(self, force=False) -> None:
        try:
            sig = (self.range, date.today().isoformat(), self.signature())
            if sig == self._sig and not force:
                return
            self._sig = sig
            self.refresh()
        except Exception:
            traceback.print_exc()

    def refresh(self) -> None:
        raise NotImplementedError

    # the shared "chart + detail + legend" block
    def chart_block(self, title: str, fmt, height=300, nice=None) -> tuple:
        box = vbox(12)
        head = _label(title, "dash-sub")
        box.append(head)
        row = hbox(36)
        chart = charts.StackedBars(height=height, label=CHART_LABEL, fmt=fmt, nice=nice)
        row.append(chart)
        detail = Detail()
        row.append(detail)
        box.append(row)
        legend = Legend()
        box.append(legend)
        return box, head, chart, detail, legend

    def wire(self, chart, detail, get_bars, get_colours, fmt, range_title) -> None:
        """Hover/click a bar -> its parts in the detail panel; nothing selected -> the range."""
        def show(i):
            bars, colours = get_bars(), get_colours()
            if i is None or i >= len(bars):
                tot: dict = {}
                for _k, parts in bars:
                    for n, v in parts.items():
                        tot[n] = tot.get(n, 0) + v
                detail.show(range_title(), tot, colours, fmt)
            else:
                key, parts = bars[i]
                detail.show(self.bar_title(key), parts, colours, fmt)
        chart.on_select = show
        self._show_detail = show


class ClaudeTab(StatTab):
    KEY, TITLE = "claude", "Claude"
    SPLITS = (("session", "Session"), ("project", "Project"), ("kind", "Kind of work"), ("model", "Model"))
    EVERY_S = 60

    def __init__(self):
        super().__init__()
        self.by = "session"
        self.idx, self._busy, self._ran = None, False, 0.0
        self.slots = {k: Slots(KIND_SLOTS if k == "kind" else None) for k, _n in self.SPLITS}
        self.bars, self.colours = [], {}

        self.top = readings_row()
        self.append(self.top)
        ctl = hbox(12)
        ctl.append(_label("Split by", "hint"))
        self.split_seg = Seg(self.SPLITS, self._split, CLAUDE)
        self.split_seg.choose(self.by)
        ctl.append(self.split_seg)
        self.status = _label("", "hint")
        ctl.append(self.status)
        self.append(ctl)
        block, self.head, self.chart, self.detail, self.legend = self.chart_block("", sc.fmt_tokens)
        self.append(block)
        self.wire(self.chart, self.detail, lambda: self.bars, lambda: self.colours, sc.fmt_tokens,
                  lambda: f"{self._range_name()} · by {dict(self.SPLITS)[self.by].lower()}")

        pbox = vbox(10)
        self.phead = _label("", "dash-sub")
        pbox.append(self.phead)
        self.profile = charts.StackedBars(height=170, label=CHART_LABEL, fmt=sc.fmt_tokens)
        pbox.append(self.profile)
        self.append(pbox)

        self.append(_label("Sessions", "dash-sub"))
        self.sessions = _grid()
        self.append(self.sessions)
        self.append(_label("Tokens are new tokens (input + output + cache writes), each reply counted "
                           "once; subagents count toward the session that started them. Kind of work "
                           "splits a reply's tokens evenly across the tools it used, so it's approximate.",
                           "hint", wrap=True))

    def _range_name(self) -> str:
        return dict((k, n) for k, n, _d in sc.RANGES)[self.range]

    def _split(self, key: str) -> None:
        self.by = key
        self.split_seg.choose(key)
        self.refresh()

    def signature(self):
        # new data only: the index's "updated" time changes on every run and rebuilt the tables
        return tuple(self.idx.get("data") or ()) if self.idx else None

    def tick(self, force=False) -> None:
        # once a minute, also after a failure (it used to retry every second while idx was None)
        if not self._busy and (self._ran == 0.0 or time.monotonic() - self._ran >= self.EVERY_S):
            self._update()
        super().tick(force)

    def _update(self) -> None:
        self._busy, self._ran = True, time.monotonic()
        if self.idx is None:
            self.status.set_text("reading Claude history…")

        def work():
            try:
                idx = ca.update()
            except Exception:
                traceback.print_exc()
                idx = None
            GLib.idle_add(self._updated, idx)

        threading.Thread(target=work, daemon=True).start()

    def _updated(self, idx):
        self._busy = False
        if idx is not None:
            self.idx = idx
            self._merged = ca.hours(idx)
        self.status.set_text("" if self.idx else "Claude history could not be read · retrying in a minute")
        self.tick(force=True)
        return False

    def refresh(self) -> None:
        if self.idx is None:
            return
        idx, merged, days = self.idx, self._merged, self.days()
        self.bars = ca.series(idx, merged, days, self.by, self.unit())
        self.colours = self.slots[self.by].colours(ranked(self.bars))
        folded = fold(self.bars, self.colours)
        order = [n for n in ranked(self.bars) if n in self.colours]
        self.chart.set([(self.bar_label(k), p) for k, p in folded], order + [OTHER], self.colours,
                       self.tick_every())
        self.legend.show(order, self.colours, any(OTHER in p for _k, p in folded))
        self.head.set_text(("Today by hour" if self.unit() == "hour" else f"{self._range_name()} by day")
                           + f" · by {dict(self.SPLITS)[self.by].lower()}")
        self._show_detail(self.chart.selected())

        tot, cr = ca.totals(merged, days)
        pdays = sc.days_back(max(7, RANGE_DAYS[self.range]))
        prof = ca.hour_profile(merged, pdays)
        peak_h = max(range(24), key=lambda h: prof[h]) if any(prof) else None
        limits = self._limits()
        readings(self.top, [
            (sc.fmt_tokens(tot), "tokens", f"New tokens over {self._range_name().lower()}, each reply once"),
            (sc.hour_span(f"x{peak_h:02d}") if peak_h is not None else "—", "usual busiest hour",
             f"Highest average over the last {len(pdays)} days"),
            (limits[0], "session limit used", "From Anthropic's usage endpoint (the Waybar collector)"),
            (limits[1], "weekly limit used", "From Anthropic's usage endpoint (the Waybar collector)"),
            (sc.fmt_tokens(cr), "cache reads", "Context re-read from cache: cheap, so kept apart"),
        ])
        self.phead.set_text(f"When you use Claude · average per hour over {len(pdays)} days")
        self.profile.set([(sc.hour_label(h), {"tokens": v}) for h, v in enumerate(prof)], ["tokens"],
                         {"tokens": CLAUDE}, 3)
        top = ca.top_sessions(idx, merged, days, 12)
        bars = share_bars([r["tokens"] for r in top], CLAUDE, sc.fmt_tokens)
        rows = [[r["title"], b, sc.fmt_tokens(r["tokens"]), r["project"], self._span(r["first"], r["last"])]
                for r, b in zip(top, bars)]
        table(self.sessions, ["Session", "", "Tokens", "Project", "Active"],
              rows or [["No Claude activity in this range", "", "", "", ""]],
              [0.0, 0.0, 1.0, 0.0, 1.0], first_w=380, name_chars=46)

    @staticmethod
    def _span(a: str, b: str) -> str:
        def ap(key, end=False):
            h = int(key[-2:]) + (1 if end else 0)
            return f"{h % 12 or 12} {'AM' if h % 24 < 12 else 'PM'}"
        if a[:10] == b[:10]:
            return f"{ap(a)} – {ap(b, True)}"
        return f"{date.fromisoformat(a[:10]).strftime('%b %-d')} {ap(a)} – " \
               f"{date.fromisoformat(b[:10]).strftime('%b %-d')} {ap(b, True)}"

    @staticmethod
    def _limits() -> tuple[str, str]:
        base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        try:
            with open(os.path.join(base, "ai-usage", "claude.json"), encoding="utf-8") as fh:
                w = json.load(fh).get("windows", {})
        except (OSError, ValueError):
            return "—", "—"
        def pct(k):
            x = w.get(k) or {}
            return f"{x['percent']:.0f}%" if x.get("available") and x.get("percent") is not None else "—"
        return pct("session"), pct("weekly")


class FocusTab(StatTab):
    KEY, TITLE = "focus", "Focus"

    def __init__(self):
        super().__init__()
        self.slots = Slots()
        self.bars, self.colours = [], {}
        self.top = readings_row()
        self.append(self.top)
        block, self.head, self.chart, self.detail, self.legend = self.chart_block(
            "", sc.fmt_minutes, nice=charts.nice_seconds)
        self.append(block)
        self.wire(self.chart, self.detail, lambda: self.bars, lambda: self.colours,
                  lambda s: sc.fmt_minutes(s), lambda: "Focus · by item")
        lower = hbox(44)
        pbox = vbox(10)
        pbox.set_hexpand(True)
        self.phead = _label("", "dash-sub")
        pbox.append(self.phead)
        self.profile = charts.StackedBars(height=HEAT_H, label=CHART_LABEL, fmt=sc.fmt_minutes,
                                          nice=charts.nice_seconds)
        pbox.append(self.profile)
        lower.append(pbox)
        cbox = vbox(10)                         # the 12-week calendar (from the retired STATS tab)
        cbox.append(_label("Last 12 weeks · share of the daily goal", "dash-sub"))
        self.heat = HeatMap(height=HEAT_H, max_cell=26.0, label=11, weeks=12)
        self.heat.key = 116                     # room for its legend at the larger label size
        self.heat.set_hexpand(False)
        self.heat.set_size_request(26 + 12 * 29 + 116, -1)    # 12 full 26 px cells + the legend
        cbox.append(self.heat)
        lower.append(cbox)
        self.append(lower)
        self.append(_label("By item", "dash-sub"))
        self.items = _grid()
        self.append(self.items)
        self.append(_label("From the Pomodoro log: the minutes a work timer actually ran, pauses "
                           "excluded. A session that crosses the hour is split between the hours.",
                           "hint", wrap=True))

    def signature(self):
        return _mtime(pomo.LOG), _mtime(nudge.log_path())

    def refresh(self) -> None:
        log = pomo.load_log()
        hours = sc.focus_hours(log)
        days = self.days()
        self.bars = sc.focus_series(hours, days, self.unit())
        self.colours = self.slots.colours(ranked(self.bars))
        folded = fold(self.bars, self.colours)
        order = [n for n in ranked(self.bars) if n in self.colours]
        self.chart.set([(self.bar_label(k), p) for k, p in folded], order + [OTHER], self.colours,
                       self.tick_every())
        self.legend.show(order, self.colours, any(OTHER in p for _k, p in folded))
        self.head.set_text("Today by hour · by item" if self.unit() == "hour"
                           else f"Last {len(days)} days · by item")
        self._show_detail(self.chart.selected())
        try:
            goal = pomo.settings(core.Store())["goal"]
        except Exception:
            goal = 0
        met, n = sc.goal_days(log, days, goal)
        totals = pomo.daily_totals(log)
        cur, best = pomo.streak(totals, goal)
        self.heat.set_data(totals, goal)
        self.chart.line = goal if self.unit() == "day" and goal else None
        self.chart.queue_draw()
        items = sc.focus_items(log, days)
        secs = sum(r["seconds"] for r in items)
        done = sum(r["done"] for r in items)
        stopped = sum(r["stopped"] for r in items)
        pdays = sc.days_back(max(7, len(days)))
        prof = sc.hour_profile(hours, pdays)
        peak_h = max(range(24), key=lambda h: prof[h]) if any(prof) else None
        own, prompted = nudge.starts(days)
        readings(self.top, [
            (sc.fmt_minutes(secs), "focus", "Work-timer minutes in this range"),
            (f"{met} / {n}", "days goal met", f"Daily goal {pomo.hm(goal)}" if goal else "No daily goal set"),
            (f"{cur} (best {best})", "day streak", "Days in a row that met the goal; today counts once met"),
            (sc.fmt_minutes(secs / max(1, len(days))), "daily average", f"Over {len(days)} days, idle ones included"),
            (str(done), "sessions finished", "Work sessions that ran to the end"),
            (str(stopped), "stopped early", "Segments ended before the timer did (pauses not counted)"),
            (sc.hour_span(f"x{peak_h:02d}") if peak_h is not None else "—", "best focus hour",
             f"Highest average over the last {len(pdays)} days"),
            (f"{own} · {prompted}", "on your own · after reminder",
             "Pomodoros you started without / within 30 min after a “No Pomodoro running” "
             "reminder in this range (counted since 28 Nov 2026)"),
        ])
        self.phead.set_text(f"When you focus · average per hour over {len(pdays)} days")
        self.profile.set([(sc.hour_label(h), {"focus": v}) for h, v in enumerate(prof)], ["focus"],
                         {"focus": GREEN}, 3)
        bars = share_bars([r["seconds"] for r in items[:14]], CORAL, sc.fmt_minutes)
        rows = [[r["name"], b, sc.fmt_minutes(r["seconds"]), r["sessions"], r["done"], r["stopped"]]
                for r, b in zip(items[:14], bars)]
        table(self.items, ["Item", "", "Time", "Sessions", "Finished", "Stopped early"],
              rows or [["No focus recorded in this range", "", "", "", "", ""]], first_w=260)


class WeekCells(Gtk.DrawingArea):
    """Seven cells, Mon..Sun: how often the item was done on that weekday. Painted like the
    14-day strip beside it (charts._paint_day, the same cell size): a dot = never due that
    weekday, an empty cell = due but not done, green by the share done."""

    def __init__(self, cells: list):
        super().__init__()
        self.cells = cells
        self.set_content_width(7 * WEEK_STRIDE - WEEK_GAP)
        self.set_content_height(WEEK_CELL)
        self.set_valign(Gtk.Align.CENTER)
        self.set_halign(Gtk.Align.START)
        self.set_draw_func(charts._draw_self)  # no self-capturing closure: rebuilt rows must free
        tip = "  ".join(f"{routine.WEEKDAYS[i]} {d}/{n}" if n else f"{routine.WEEKDAYS[i]} —"
                        for i, (n, d) in enumerate(cells))
        self.set_tooltip_text(tip)

    def draw(self, cr, w, h):
        for i, (n, d) in enumerate(self.cells):
            charts._paint_day(cr, i * WEEK_STRIDE, 0, WEEK_CELL, WEEK_CELL, (d, n), GREEN, 4)


def _done_of(pair) -> str:
    """[due, done] -> "done/due", or a dash when it was never due."""
    return f"{pair[1]}/{pair[0]}" if pair[0] else "—"


class RoutineTab(StatTab):
    KEY, TITLE = "routine", "Routine"
    RANGES, DEFAULT = ("7", "30"), "7"

    def __init__(self):
        super().__init__()
        self.r = routine.Routine()
        self.top = readings_row()
        self.append(self.top)
        self.append(_label("By item", "dash-sub"))
        self.items = _grid()
        self.append(self.items)
        self.note = _label("", "hint", wrap=True)
        self.append(self.note)

    def days(self) -> list[str]:
        return sc.days_back(max(7, RANGE_DAYS[self.range]))    # a single day says little per item

    def signature(self):
        return _mtime(routine.STORE)

    def refresh(self) -> None:
        self.r.reload()
        days = self.days()
        rows = sc.routine_items(self.r, days)
        due = sum(x["due"] for x in rows)
        done = sum(x["done"] for x in rows)
        w = [sum(x["with"][i] for x in rows) for i in (0, 1)]
        wo = [sum(x["without"][i] for x in rows) for i in (0, 1)]
        best = max(rows, key=lambda x: x["best"], default=None)
        readings(self.top, [
            (f"{done / due * 100:.0f}%" if due else "—", "done",
             f"{done} of {due} scheduled item-days"),
            (f"{best['best']} · {best['title']}" if best and best["best"] else "—", "longest streak", ""),
            (f"{w[1]}/{w[0]}" if w[0] else "—", "done with a target", "Days the item had a target"),
            (f"{wo[1]}/{wo[0]}" if wo[0] else "—", "done without", "Days it had none"),
        ])
        out = []
        rates = [x["done"] / x["due"] if x["due"] else 0.0 for x in rows]
        for x, rate in zip(rows, rates):
            strip = charts.RoutineStrip(height=WEEK_CELL, gap=WEEK_GAP)
            strip.set_hexpand(False)            # square cells like the weekday ones, not stretched
            strip.set_halign(Gtk.Align.START)
            strip.set_valign(Gtk.Align.CENTER)
            strip.set_content_width(14 * WEEK_STRIDE - WEEK_GAP)
            strip.set([(d, None if s is None else (0, 0) if s == "off" else (1 if s else 0, 1))
                       for d, s in x["strip"]], GREEN)
            bar = ShareBar(rate, GREEN, f"{rate * 100:.0f}% of due days done" if x["due"] else "Not due")
            out.append([x["title"] + (" (paused)" if x["paused"] else ""), bar,
                        f"{x['done']}/{x['due']}",
                        f"{rate * 100:.0f}%" if x["due"] else "—",
                        str(x["current"]), str(x["best"]),
                        WeekCells([tuple(c) for c in x["week"]]), strip,
                        _done_of(x["with"]), _done_of(x["without"])])
        table(self.items, ["Item", "", "Done", "Rate", "Streak", "Best", "Mon → Sun",
                           "Last 14 days → today", "With target", "Without"],
              out or [["No routine items", "", "", "", "", "", "", "", "", ""]],
              [0.0, 0.0, 1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0], first_w=180, name_chars=28)
        self.note.set_text(
            "Done: due days that were done. Streak: due days in a row done up to today (days it "
            "wasn't due don't break it); Best: the longest. Cells: a dot = not due that day, an "
            "empty cell = due but not done. With target / Without: done/due on days the item had "
            "a target or had none (recorded since Nov 25, 2026).")


class TasksTab(StatTab):
    KEY, TITLE = "tasks", "Tasks"
    RANGES, DEFAULT = ("7", "30"), "7"

    def __init__(self):
        super().__init__()
        self.top = readings_row()
        self.append(self.top)
        row = hbox(40)                          # both charts and the focus table in one row
        self.charts = []
        for title, colour in (("Completed per day", GREEN), ("Added per day", BLUE)):
            col = vbox(10)
            col.set_hexpand(True)
            col.append(_label(title, "dash-sub"))
            ch = charts.StackedBars(height=210, label=CHART_LABEL, fmt=lambda v: f"{v:.0f}",
                                    nice=charts.nice_count)
            col.append(ch)
            row.append(col)
            self.charts.append((ch, colour))
        fcol = vbox(10)
        fcol.set_size_request(460, -1)          # a fixed column; its table fills it
        fcol.set_hexpand(False)
        fcol.append(_label("Focus per task", "dash-sub"))
        self.focus = _grid()
        fcol.append(self.focus)
        row.append(fcol)
        self.append(row)
        self.note = _label("", "hint", wrap=True)
        self.append(self.note)

    def days(self) -> list[str]:
        return sc.days_back(max(7, RANGE_DAYS[self.range]))

    def signature(self):
        return (_mtime(core.STORE), _mtime(core.EVENTS), _mtime(pomo.LOG))

    def refresh(self) -> None:
        store = core.Store()
        events = sc.task_events(store.data)
        days = self.days()
        st = sc.task_stats(store.data, events, days)
        readings(self.top, [
            (str(st["pending"]), "pending", f"{st['by_type'].get('todo', 0)} TODO · "
                                            f"{st['by_type'].get('assignment', 0)} assignments"),
            (str(st["overdue"]), "overdue now", ""),
            (str(sum(st["done"].values())), "completed", f"Last {len(days)} days"),
            (str(sum(st["added"].values())), "added", f"Last {len(days)} days"),
            (sc.fmt_duration(st["avg_to_done"]) if st["avg_to_done"] else "—", "average added → done",
             f"Over {st['finished']} tasks finished in this range"),
        ])
        every = 1 if len(days) <= 7 else 5
        for (ch, colour), key in zip(self.charts, ("done", "added")):
            ch.set([(sc.day_label(d, len(days)), {key: st[key][d]}) for d in days], [key], {key: colour}, every)
        tf = sc.task_focus(pomo.load_log(), store.data, days)
        bars = share_bars([s for _n, s in tf], BLUE, sc.fmt_minutes)
        rows = [[name, b, sc.fmt_minutes(s)] for (name, s), b in zip(tf, bars)]
        table(self.focus, ["Task", "", "Focus"], rows or [["No task focus in this range", "", ""]],
              first_w=160, name_chars=22)
        since = st["logged_since"]
        self.note.set_text(
            "Added/completed come from task-events.jsonl "
            + (f"(logging since {date.fromisoformat(since).strftime('%b %-d')}) " if since else "(starts with your next change) ")
            + "plus the dates stored on tasks still in your list; tasks removed before the log "
            "started can't be counted.")


ORDER = ("routine", "focus", "tasks", "claude")          # habits first, tool usage last
SECTIONS = {"routine": RoutineTab, "focus": FocusTab, "tasks": TasksTab, "claude": ClaudeTab}
