"""The shared chart palette and focus charts (DailyChart, HeatMap, WeeklyChart).

Once the Tasks window's STATS tab (StatsView, retired 2026-11-25: its figures, goal line and
12-week calendar now live in the dashboard's Routine & stats page, stats_page.FocusTab). The
palette below is a theme-engine target; Overview, charts.py and the Note graph import it.

What the STATS tab used to show, for reference:

Everything is read from the focus log (pomodoro_core.load_log) -- the minutes a
work timer actually ran, partial sessions included, pauses excluded -- and the
settings' daily goal. Top to bottom:

  1. summary cards   today vs goal · streak (best) · this week · daily average
  2. daily focus     bars for the last 7 / 14 / 30 days, dashed goal line,
                     green when the goal was met; hover a bar for exact time
  3. last 12 weeks   calendar heatmap, shaded by share of the goal
  4. top tasks       time per task over the last 7 days

Charts are cairo on Gtk.DrawingArea, in the task manager's palette. Every
``_draw_*`` takes a plain cairo context, so it can also render to a PNG
(used to check the charts without opening a window).
"""
from __future__ import annotations

import math
import os
import sys
from datetime import date, timedelta

import gi

gi.require_version("Gtk", "4.0")
gi.require_foreign("cairo")
from gi.repository import Gtk, Pango  # noqa: E402
import cairo  # noqa: E402

import pomodoro_core as pomo  # noqa: E402
from pomodoro_core import hm, now  # noqa: E402

# controlpanel/design.py: chart neutrals follow the active look (a no-op on Default, and when the
# module cannot be loaded the recorded literals are used as they are).
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "controlpanel"))
try:
    import design  # noqa: E402
except Exception:  # pragma: no cover
    design = None


def _n(colour):
    return design.chart(colour) if design else colour


def _ink(which, fallback):
    """The look's bg / fg for marks drawn 'in black / white' (Default: the fallback)."""
    return getattr(design, which)(fallback) if design else fallback


FONT = "JetBrainsMono Nerd Font"
def _c(text: str):
    """Colour from a CSS-style literal ("#rrggbb" / "rgba(r, g, b, a)") -> cairo RGB(A)
    floats. Written as text so the Settings theme engine can see and recolour it."""
    if text.startswith("#"):
        return tuple(int(text[i:i + 2], 16) / 255 for i in (1, 3, 5))
    r, g, b, a = (float(x) for x in text[text.index("(") + 1:-1].split(","))
    return (r / 255, g / 255, b / 255, a)


GREEN = _c("#3fbf50")                # productivity: rings, calendar, goals, done,
                                     # a richer green than the old #9ece6a
AMBER = _c("#f5a623")                # goal line / streak
BLUE = _c("#7db0ff")                 # in progress, trend line
RED = _c("#ef4444")                  # needs action
CLAUDE = _c("#e8691f")               # Claude usage: the week, and the chart shades
CORAL = _c("#f79a63")                # Claude usage: today (the lighter ring)
TEXT_DIM = _c("#8b8b8b")
TEXT = _c("#cfcfcf")
GRID = _n(_c("rgba(255, 255, 255, 0.06)"))
BAR_OFF = _n(_c("rgba(255, 255, 255, 0.16)"))
CELL_EMPTY = _n(_c("rgba(255, 255, 255, 0.05)"))
RANGES = (7, 14, 30)


def _lbl(text="", css="", xalign=0.0):
    w = Gtk.Label(label=text, xalign=xalign)
    for c in css.split():
        w.add_css_class(c)
    return w


def _vbox(sp, css=""):
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=sp)
    for c in css.split():
        b.add_css_class(c)
    return b


def _hbox(sp, css=""):
    b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=sp)
    for c in css.split():
        b.add_css_class(c)
    return b


def goal_txt(sec: int) -> str:
    """2h / 1h 30m / 45m -- goals are usually whole hours; keep cards short."""
    return f"{sec // 3600}h" if sec and sec % 3600 == 0 else hm(sec)


def _rounded(cr, x, y, w, h, r):
    r = max(0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _text(cr, s, x, y, size=10, rgb=TEXT_DIM, align="left", bold=False):
    cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL,
                        cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)
    ext = cr.text_extents(s)
    if align == "center":
        x -= ext.x_advance / 2
    elif align == "right":
        x -= ext.x_advance
    cr.set_source_rgba(*rgb[:3], rgb[3] if len(rgb) > 3 else 1.0)
    cr.move_to(x, y)
    cr.show_text(s)


def _goal_tag(cr, s, x, gy, size, colour):
    """A goal line's label, on a small dark backing so a tall bar under it can't eat it."""
    cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)
    tw = cr.text_extents(s).x_advance
    _rounded(cr, x - tw - 8, gy - size - 6, tw + 8, size + 4, 4)
    cr.set_source_rgba(*_ink("bg", (0.08, 0.08, 0.08)), 0.92)
    cr.fill()
    _text(cr, s, x - 4, gy - 5, size, rgb=colour, align="right")


class DailyChart(Gtk.DrawingArea):
    """Daily focus bars with the goal line. Shared by STATS and the dashboard;
    ``trend=True`` adds the rolling 7-day average."""

    def __init__(self, height=200, days=14, trend=False, label=9, goal_colour=AMBER,
                 trend_colour=BLUE):
        super().__init__()
        self.range, self.trend = days, trend
        self.fs, self.goal_colour, self.trend_colour = label, goal_colour, trend_colour
        self.totals, self.goal = {}, 0
        self.add_css_class("chart")
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)

    def set_data(self, totals: dict, goal: int) -> None:
        self.totals, self.goal = totals, goal
        self.queue_draw()

    def _rolling(self) -> list[float]:
        """Average of each shown day and the six before it."""
        if not self.trend:
            return []
        days = pomo.series(self.totals, self.range + 6)
        return [sum(sec for _d, sec in days[i:i + 7]) / 7 for i in range(self.range)]

    def _geom(self, w, h):
        left, right, top, bottom = 34, 10, 12, 22
        n = self.range
        slot = (w - left - right) / n
        return left, right, top, bottom, n, slot

    def draw(self, cr, w, h):
        totals, goal = self.totals, self.goal
        left, right, top, bottom, n, slot = self._geom(w, h)
        days = pomo.series(totals, n)
        ph = h - top - bottom
        trend = self._rolling()
        peak = max([sec for _d, sec in days] + trend + [goal * 1.15, 1800])
        step = 1800 if peak <= 2 * 3600 else 3600 if peak <= 8 * 3600 else 7200
        ymax = math.ceil(peak / step) * step

        def y(sec):
            return top + ph * (1 - sec / ymax)

        # grid + y labels
        cr.set_line_width(1)
        v = 0
        while v <= ymax:
            cr.set_source_rgba(*GRID)
            cr.move_to(left, round(y(v)) + 0.5)
            cr.line_to(w - right, round(y(v)) + 0.5)
            cr.stroke()
            label = "0" if v == 0 else (f"{v // 3600}h" if v % 3600 == 0 else f"{v / 3600:.1f}h")
            _text(cr, label, left - 6, y(v) + 3.5 + (self.fs - 9) / 2, self.fs, align="right")
            v += step

        # bars
        today_d = now().date()
        bw = max(2.0, slot * 0.62)
        for i, (d, sec) in enumerate(days):
            x = left + i * slot + (slot - bw) / 2
            if sec > 0:
                bh = max(2.0, ph * sec / ymax)
                # clip FIRST (clip() consumes the current path), then draw a
                # bar rounded at both ends that runs past the baseline, so only
                # its top corners show
                cr.save()
                cr.rectangle(x - 1, top, bw + 2, ph)
                cr.clip()
                _rounded(cr, x, top + ph - bh, bw, bh + 6, min(4, bw / 2))
                if goal and sec >= goal:
                    cr.set_source_rgb(*GREEN)
                else:
                    cr.set_source_rgba(*BAR_OFF)
                cr.fill()
                cr.restore()
            # x labels: weekday names for a week, day numbers beyond that --
            # every day up to 14, every 3rd (counted back from today) for 30
            if n <= 14 or (n - 1 - i) % 3 == 0:
                lab = (("Today" if d == today_d else d.strftime("%a")) if n == 7
                       else str(d.day))
                _text(cr, lab, x + bw / 2, h - 6, self.fs, rgb=TEXT if d == today_d else TEXT_DIM,
                      align="center", bold=d == today_d)

        # 7-day average, drawn over the bars
        if any(trend):
            cr.new_path()                # the labels leave a current point behind
            cr.set_source_rgb(*self.trend_colour)
            cr.set_line_width(2)
            for i, sec in enumerate(trend):
                px = left + i * slot + slot / 2
                cr.line_to(px, y(sec))
            cr.stroke()
            cr.set_line_width(1)

        # goal line
        if goal:
            gy = round(y(goal)) + 0.5
            cr.set_source_rgba(*self.goal_colour, 0.85)
            cr.set_dash([4, 3])
            cr.move_to(left, gy)
            cr.line_to(w - right, gy)
            cr.stroke()
            cr.set_dash([])
            _goal_tag(cr, f"goal {goal_txt(goal)}", w - right, gy, self.fs, self.goal_colour)

    def _tooltip(self, _area, x, y, _kbd, tooltip):
        w = self.get_width()
        left, right, _t, _b, n, slot = self._geom(w, self.get_height())
        i = int((x - left) // slot) if slot else -1
        if not 0 <= i < n:
            return False
        d, sec = pomo.series(self.totals, n)[i]
        day = self.totals.get(d.isoformat(), {})
        g = self.goal
        txt = f"{d:%a %d %b}\n{hm(sec)} focused"
        if day.get("done"):
            txt += f"  ·  {day['done']} Pomodoro{'s' if day['done'] != 1 else ''}"
        if g:
            txt += "\n✓ goal met" if sec >= g else f"\n{hm(g - sec)} short of the goal"
        trend = self._rolling()
        if trend:
            txt += f"\n7-day average {hm(trend[i])}"
        tooltip.set_text(txt)
        return True


class HeatMap(Gtk.DrawingArea):
    """``weeks`` (12 unless told otherwise) of focus, shaded by share of the goal."""

    def __init__(self, height=150, max_cell=16.0, label=9, weeks=12):
        super().__init__()
        self.totals, self.goal, self.max_cell, self.fs = {}, 0, max_cell, label
        self.weeks, self.key = weeks, 90        # key: px kept at the right for the legend
        self.add_css_class("chart")
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)

    def set_data(self, totals: dict, goal: int) -> None:
        self.totals, self.goal = totals, goal
        self.queue_draw()

    def set_weeks(self, weeks: int) -> None:
        if weeks != self.weeks:
            self.weeks = weeks
            self.queue_draw()

    def _geom(self, w, h):
        left, top, gap = 26, 18, 3
        cell = max(8.0, min(self.max_cell, (w - left - self.key) / self.weeks - gap))
        ref = now().date()
        start = ref - timedelta(days=ref.weekday()) - timedelta(weeks=self.weeks - 1)   # a Monday
        return left, top, gap, cell, ref, start

    def draw(self, cr, w, h):
        totals, goal = self.totals, self.goal
        left, top, gap, cell, ref, start = self._geom(w, h)
        peak = max([v["seconds"] for v in totals.values()] + [1])
        for r, name in ((0, "Mon"), (2, "Wed"), (4, "Fri")):
            _text(cr, name[0], left - 12, top + r * (cell + gap) + cell - 3, self.fs)
        last_month = None
        for col in range(self.weeks):
            for row in range(7):
                d = start + timedelta(weeks=col, days=row)
                if d > ref:
                    continue
                x = left + col * (cell + gap)
                yy = top + row * (cell + gap)
                sec = totals.get(d.isoformat(), {}).get("seconds", 0)
                frac = sec / goal if goal else sec / peak
                _rounded(cr, x, yy, cell, cell, 3)
                if sec <= 0:
                    cr.set_source_rgba(*CELL_EMPTY)
                else:
                    a = 0.28 if frac < 0.25 else 0.48 if frac < 0.5 else 0.72 if frac < 1 else 1.0
                    cr.set_source_rgba(*GREEN, a)
                cr.fill()
                if d == ref:
                    _rounded(cr, x - 1, yy - 1, cell + 2, cell + 2, 4)
                    cr.set_source_rgba(*_ink("fg", (1.0, 1.0, 1.0)), 0.7)   # today's outline
                    cr.set_line_width(1)
                    cr.stroke()
            month = (start + timedelta(weeks=col)).month
            if month != last_month:
                _text(cr, (start + timedelta(weeks=col)).strftime("%b"),
                      left + col * (cell + gap), top - 6, self.fs)
                last_month = month
        # legend
        lx = left + self.weeks * (cell + gap) + 14
        _text(cr, "share of goal" if goal else "focus time", lx, top + 10, self.fs)
        for i, (a, lab) in enumerate(((0.28, "<25%"), (0.48, "<50%"), (0.72, "<100%"),
                                      (1.0, "goal ✓" if goal else "most"))):
            yy = top + 18 + i * 16
            _rounded(cr, lx, yy, 10, 10, 2)
            cr.set_source_rgba(*GREEN, a)
            cr.fill()
            _text(cr, lab, lx + 16, yy + 9, self.fs)

    def _tooltip(self, _area, x, y, _kbd, tooltip):
        left, top, gap, cell, ref, start = self._geom(self.get_width(), 0)
        col = int((x - left) // (cell + gap))
        row = int((y - top) // (cell + gap))
        if not (0 <= col < self.weeks and 0 <= row < 7):
            return False
        d = start + timedelta(weeks=col, days=row)
        if d > ref:
            return False
        sec = self.totals.get(d.isoformat(), {}).get("seconds", 0)
        tooltip.set_text(f"{d:%a %d %b}: {hm(sec)}")
        return True


class WeeklyChart(Gtk.DrawingArea):
    """Focus per Monday-to-Sunday week, oldest first; the last bar is this week so
    far. ``goal`` is the weekly target."""

    WEEKS = 8

    def __init__(self, height=150, label=9, goal_colour=AMBER, outline=False):
        super().__init__()
        self.totals, self.goal, self.fs, self.goal_colour = {}, 0, label, goal_colour
        self.outline = outline               # a week that reached the goal: outlined green, not solid
        self.add_css_class("chart")
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)

    def set_data(self, totals: dict, goal: int) -> None:
        self.totals, self.goal = totals, goal
        self.queue_draw()

    def weeks(self) -> list[tuple[date, int]]:
        ref = now().date()
        first = ref - timedelta(days=ref.weekday(), weeks=self.WEEKS - 1)
        out = []
        for i in range(self.WEEKS):
            mon = first + timedelta(weeks=i)
            out.append((mon, sum(self.totals.get((mon + timedelta(days=k)).isoformat(), {})
                                 .get("seconds", 0) for k in range(7))))
        return out

    def draw(self, cr, w, h):
        top, bottom = 14, 18
        weeks = self.weeks()
        ph = h - top - bottom
        ymax = max([sec for _m, sec in weeks] + [self.goal * 1.1, 3600])
        slot = w / len(weeks)
        bw = slot * 0.62
        for i, (mon, sec) in enumerate(weeks):
            x = i * slot + (slot - bw) / 2
            if sec > 0:
                bh = max(2.0, ph * sec / ymax)
                met = self.goal and sec >= self.goal
                if met and self.outline:
                    # inset by half the line, so the stroke stays inside the bar's box
                    lw = 1.5
                    _rounded(cr, x + lw / 2, top + ph - bh + lw / 2, bw - lw, bh - lw,
                             min(4, bw / 2) - lw / 2)
                    cr.set_source_rgba(*GREEN, 0.18)
                    cr.fill_preserve()
                    cr.set_source_rgb(*GREEN)
                    cr.set_line_width(lw)
                    cr.stroke()
                    cr.set_line_width(1)
                else:
                    _rounded(cr, x, top + ph - bh, bw, bh, min(4, bw / 2))
                    if met:
                        cr.set_source_rgb(*GREEN)
                    else:
                        cr.set_source_rgba(*BAR_OFF)
                    cr.fill()
            current = i == len(weeks) - 1
            _text(cr, f"{mon.day}", x + bw / 2, h - 5, self.fs, rgb=TEXT if current else TEXT_DIM,
                  align="center", bold=current)
        if self.goal:
            gy = round(top + ph * (1 - self.goal / ymax)) + 0.5
            cr.set_source_rgba(*self.goal_colour, 0.85)
            cr.set_line_width(1)
            cr.set_dash([4, 3])
            cr.move_to(0, gy)
            cr.line_to(w, gy)
            cr.stroke()
            cr.set_dash([])
            _goal_tag(cr, f"goal {goal_txt(self.goal)}", w, gy, self.fs, self.goal_colour)

    def _tooltip(self, _area, x, _y, _kbd, tooltip):
        weeks = self.weeks()
        i = int(x // (self.get_width() / len(weeks)))
        if not 0 <= i < len(weeks):
            return False
        mon, sec = weeks[i]
        txt = f"Week of {mon:%d %b}\n{hm(sec)} focused"
        if self.goal:
            txt += "\n✓ goal met" if sec >= self.goal else f"\n{hm(self.goal - sec)} short of the goal"
        tooltip.set_text(txt)
        return True
