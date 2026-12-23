"""Small cairo widgets for the dashboard: ConcentricRings, Meter, Segments, Swatch,
Sparkline, DayBars, UsageHeat, RoutineStrip, RoutineHeat, StackedBars.

No colour literals here: the palette lives in stats_view.py, which the Settings
theme engine recolours (this file is not one of its targets). Shades of a colour
are alphas, so every theme gets them for free.

Motion is Tween's job. It only exists while something is moving: the frame-clock
callback is removed as soon as the numbers arrive, so a dashboard at rest costs
nothing, and this process draws in software.
"""
from __future__ import annotations

import math

import gi

gi.require_version("Gtk", "4.0")
gi.require_foreign("cairo")
from gi.repository import GLib, Gtk  # noqa: E402
import cairo  # noqa: E402

from datetime import date, timedelta  # noqa: E402

from stats_view import (BAR_OFF, BLUE, GRID, TEXT, TEXT_DIM, _rounded,  # noqa: E402
                        _text)
import stats_view as _sv  # noqa: E402

# what used to be drawn "in white": the active look's foreground (white on Default, so unchanged
# there; dark on Daylight, where white marks vanished on the light ground)
FG = _sv.design.fg() if _sv.design else (1.0, 1.0, 1.0)

TRACK = (*BAR_OFF[:3], 0.08)            # what a ring or bar runs along
NO_READING = 0.045                      # a ring's track alpha when there is nothing to show
ZERO_DOT = 0.45                         # a ring at 0%: its start, at this share of its strength
PICKED_DOWN = 0.35                      # the other rings, while one is picked out
RING_STEPS = (1.0, 0.85, 0.72, 0.60)    # one hue, outer ring strongest: weakest is 3:1 on TRACK
SWEEP = math.radians(270)               # the open quadrant holds the ring names
SHADE = 0.12                            # alpha added along an arc, top to bottom

REVEAL_MS, STAGGER_MS = 700, 70
CHANGE_MS = 400
METER_MS = 300
PICK_MS = 140
ANIMATE = True                          # the dashboard's Animations preference (dashboard.json)
TEXT_SCALE = 1.0                        # the dashboard's Text size preference, set once at start-up


def _fs(size: float) -> float:
    """A font size in px, with the Text size preference applied."""
    return round(size * TEXT_SCALE, 1)
MIN_STEP = 0.05                         # smaller moves jump: at 1 point the CPU ring animated on
                                        # nearly every 2 s sample, five times the window's idle cost


def _draw_self(area, cr, w, h) -> None:
    """A draw func that holds no reference to its widget. ``lambda: self.draw(...)`` makes a
    widget -> callback -> widget cycle that PyGObject never frees, so widgets rebuilt on hover or
    refresh piled up (2026-11-25: 7,500 of 7,500 swatches still alive after gc)."""
    area.draw(cr, w, h)


def _tooltip_self(area, x, y, kbd, tooltip) -> bool:
    return area._tooltip(area, x, y, kbd, tooltip)


def _ease(t: float) -> float:
    return 1 - (1 - t) ** 3


class Tween:
    """Eases a widget's numbers towards new values, on the frame clock. Time-based,
    so a missed frame (or a hidden workspace) never slows it down; ``shown`` is what
    the widget draws. Without a mapped widget, or with animations off (GTK's setting or
    the dashboard's own, ``ANIMATE``), it jumps."""

    def __init__(self, widget: Gtk.Widget, count=1, start=0.0):
        self.widget = widget
        self.shown = [start] * count
        self._from, self._to = list(self.shown), list(self.shown)
        self._ms, self._delays = 0, [0] * count
        self._begin = self._tick = None

    @property
    def running(self) -> bool:
        return self._tick is not None

    def to(self, targets: list[float], ms=CHANGE_MS) -> None:
        """A new reading: joins a running move, jumps if it is too small to see."""
        if self.running:
            self._to = list(targets)
        elif max(abs(a - b) for a, b in zip(self.shown, targets)) >= MIN_STEP:
            self.go(targets, ms)
        else:
            self.jump(targets)

    def go(self, targets: list[float], ms: int, stagger=0) -> None:
        if not (ANIMATE and self.widget.get_mapped()
                and self.widget.get_settings().props.gtk_enable_animations):
            self.jump(targets)
            return
        self._from, self._to = list(self.shown), list(targets)
        self._ms, self._delays = ms, [i * stagger for i in range(len(targets))]
        self._begin = None
        if self._tick is None:
            self._tick = self.widget.add_tick_callback(self._step)

    def jump(self, targets: list[float]) -> None:
        if self._tick is not None:
            self.widget.remove_tick_callback(self._tick)
            self._tick = None
        self.shown = list(targets)
        self.widget.queue_draw()

    def _step(self, _widget, clock):
        now = clock.get_frame_time()
        self._begin = now if self._begin is None else self._begin
        elapsed = (now - self._begin) / 1000
        done = True
        for i, delay in enumerate(self._delays):
            t = max(0.0, min(1.0, (elapsed - delay) / self._ms))
            done = done and t >= 1
            self.shown[i] = self._from[i] + (self._to[i] - self._from[i]) * _ease(t)
        self.widget.queue_draw()
        if done:
            self._tick = None
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE


class ConcentricRings(Gtk.DrawingArea):
    """Related progress on one dial, outermost first. Each ring runs from 12 o'clock
    towards ``SWEEP`` and is named in the open quadrant, so identity is never colour
    alone. ``frac=None`` = no reading: a fainter bare track; 0 = a dim dot at its start,
    so the two never look alike.

    Pointing at a ring or its name picks it out: the others dim and the centre shows
    its percent. It sweeps in once, the first time it comes on screen. After that a
    ring moves only when its value does. ``hover_percent=False`` keeps the centre as
    set, for a ring whose fill is not a share of any limit."""

    def __init__(self, names: tuple[str, ...], tips: tuple[str, ...], size=280, stroke=14, gap=7,
                 hover_percent=True):
        super().__init__()
        self.names, self.tips, self.stroke, self.gap = names, tips, stroke, gap
        self.hover_percent = hover_percent
        self.hover_centres = None       # per ring (value, caption) shown on hover instead of a percent
        self.marks: dict[int, float] = {}   # ring -> fraction: a short tick across it (a pace marker)
        self.rings = [(None, BLUE, 1.0) for _ in names]
        self.centre, self.caption = "—", ""
        self.hot, self.on_hot = None, None
        self.tween = Tween(self, len(names))
        self.weights = Tween(self, len(names), 1.0)
        self._swept = False
        self.set_content_width(size)
        self.set_content_height(size)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.connect("map", lambda _w: self._sweep())
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, y: self.pick(self._ring_at(x, y)))
        motion.connect("leave", lambda _c: self.pick(None))
        self.add_controller(motion)
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)

    def _targets(self) -> list[float]:
        return [max(0.0, min(1.0, frac or 0.0)) for frac, _c, _a in self.rings]

    def set(self, rings: list[tuple], centre: str, caption="") -> None:
        """(frac | None, colour, alpha) per ring."""
        self.rings, self.centre, self.caption = rings, centre, caption
        self.tween.to(self._targets())
        self.queue_draw()

    def _sweep(self) -> None:
        if not self._swept:
            self._swept = True
            self.tween.shown = [0.0] * len(self.names)
            self.tween.go(self._targets(), REVEAL_MS, STAGGER_MS)

    def pick(self, ring: int | None) -> None:
        if ring == self.hot:
            return
        self.hot = ring
        self.weights.go([1.0 if ring in (None, i) else PICKED_DOWN
                         for i in range(len(self.names))], PICK_MS)
        self.queue_draw()
        if self.on_hot:
            self.on_hot(ring)

    def _outer(self, w, h) -> float:
        return min(w, h) / 2 - self.stroke / 2 - 1

    def _ring_at(self, x, y) -> int | None:
        """The ring under a point: by its name in the open quadrant, by radius elsewhere."""
        w, h = self.get_width(), self.get_height()
        pitch, outer = self.stroke + self.gap, self._outer(w, h)
        if x < w / 2 and y < h / 2:
            ring = round((y - (h / 2 - outer)) / pitch)
        else:
            ring = round((outer - math.hypot(x - w / 2, y - h / 2)) / pitch)
        return ring if 0 <= ring < len(self.names) else None

    def _tooltip(self, _area, x, y, _kbd, tooltip):
        ring = self._ring_at(x, y)
        if ring is None:
            return False
        tooltip.set_text(self.tips[ring])
        return True

    def draw(self, cr, w, h):
        cx, cy = w / 2, h / 2
        outer = self._outer(w, h)
        start = -math.pi / 2
        cr.set_line_width(self.stroke)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        for i, name in enumerate(self.names):
            frac, colour, alpha = self.rings[i]
            weight = self.weights.shown[i]
            r = outer - i * (self.stroke + self.gap)
            cr.new_path()                # the labels leave a current point behind
            cr.set_source_rgba(*TRACK[:3], (NO_READING if frac is None else TRACK[3]) * weight)
            cr.arc(cx, cy, r, start, start + SWEEP)
            cr.stroke()
            shown = self.tween.shown[i]
            if frac is not None and shown <= 0.001:
                cr.set_source_rgba(*colour, alpha * ZERO_DOT * weight)
                cr.arc(cx, cy, r, start, start + 0.001)
                cr.stroke()
            elif frac:
                top = min(1.0, alpha + SHADE)
                arc = cairo.LinearGradient(cx, cy - r, cx, cy + r)
                arc.add_color_stop_rgba(0, *colour, (top - SHADE) * weight)
                arc.add_color_stop_rgba(1, *colour, top * weight)
                cr.set_source(arc)
                cr.arc(cx, cy, r, start, start + SWEEP * max(0.01, shown))
                cr.stroke()
            mark = self.marks.get(i)
            if mark is not None and frac is not None:
                a = start + SWEEP * max(0.0, min(1.0, mark))
                reach = self.stroke / 2 + 2
                cr.new_path()
                cr.set_line_width(2)
                cr.set_line_cap(cairo.LINE_CAP_BUTT)
                cr.set_source_rgba(*TEXT, 0.85 * weight)
                cr.move_to(cx + (r - reach) * math.cos(a), cy + (r - reach) * math.sin(a))
                cr.line_to(cx + (r + reach) * math.cos(a), cy + (r + reach) * math.sin(a))
                cr.stroke()
                cr.set_line_width(self.stroke)
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
            _text(cr, name, cx - self.stroke / 2 - 9, cy - r + 4, _fs(11), align="right",
                  rgb=(*(TEXT_DIM if frac is None else TEXT), weight))
        value, caption = self.centre, self.caption
        if self.hot is not None and self.hover_centres and self.hover_centres[self.hot]:
            value, caption = self.hover_centres[self.hot]
        elif self.hot is not None and self.hover_percent:
            frac = self.rings[self.hot][0]
            value, caption = (f"{frac * 100:.0f}%" if frac is not None else "—",
                              self.names[self.hot].lower())
        _text(cr, value, cx, cy + (6 if caption else 8), _fs(24), rgb=TEXT, align="center", bold=True)
        if caption:
            _text(cr, caption, cx, cy + 23, _fs(11), rgb=TEXT_DIM, align="center")


class Capped(Gtk.Widget):
    """One chart that takes spare height only up to ``cap`` px, top-aligned.

    A chart set to expand takes whatever its column has left. That is right while the page is
    full, but once parts are hidden the same chart would be stretched to several times its
    design height. Two modes. Default: measure is the chart's own and it expands like any chart,
    so nothing changes until there is more room than ``cap``. ``set_natural(True)`` (used while
    parts of the page are hidden): it stops competing for spare height and asks for ``cap`` as its
    natural height, so it grows to a sensible size and the rest of the column stays below it
    instead of opening a gap between charts."""

    def __init__(self, child: Gtk.Widget, cap: int):
        super().__init__()
        self._child, self.cap, self._natural, self.extra = child, cap, False, 0
        child.set_parent(self)
        self.set_hexpand(True)
        self.set_vexpand(True)

    def set_extra(self, px: int) -> None:
        """Raise the minimum height by ``px`` (default mode only). A real minimum, not a
        preference, so charts that share a SizeGroup row get exactly the same amount; the caller
        gives only what the window has room for (Overview.fit_focus)."""
        if px != self.extra:
            self.extra = px
            self.queue_resize()

    def boost(self) -> int:
        """The px ``set_extra`` currently adds (none while natural)."""
        return 0 if self._natural else self.extra

    def set_natural(self, natural: bool) -> None:
        if natural != self._natural:
            self._natural = natural
            self.set_vexpand(not natural)
            self.queue_resize()

    def do_measure(self, orientation, for_size):
        least, nat, a, b = self._child.measure(orientation, for_size)
        if orientation == Gtk.Orientation.VERTICAL:
            least += self.boost()
            nat = max(nat, self.cap if self._natural else least)
        return least, nat, a, b

    def do_size_allocate(self, width, height, baseline):
        least = self._child.measure(Gtk.Orientation.VERTICAL, width)[0]
        self._child.allocate(width, max(least, min(height, self.cap)), -1, None)

    def do_dispose(self):
        if self._child is not None:
            self._child.unparent()
            self._child = None
        Gtk.Widget.do_dispose(self)


class Meter(Gtk.DrawingArea):
    """A thin horizontal bar; ``marker`` draws a tick at a target fraction, taller
    than the bar so it still reads where the bar has passed it."""

    def __init__(self, height=10, bar=5):
        super().__init__()
        self.bar, self.colour, self.marker = bar, BLUE, None
        self.tween = Tween(self)
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))

    def set(self, frac: float, colour=BLUE, marker: float | None = None) -> None:
        self.colour, self.marker = colour, marker
        self.tween.to([max(0.0, min(1.0, frac))], METER_MS)
        self.queue_draw()

    def draw(self, cr, w, h):
        frac, bar = self.tween.shown[0], self.bar
        y = (h - bar) / 2
        _rounded(cr, 0, y, w, bar, bar / 2)
        cr.set_source_rgba(*TRACK)
        cr.fill()
        if frac > 0.001:
            _rounded(cr, 0, y, max(bar, w * frac), bar, bar / 2)
            cr.set_source_rgb(*self.colour)
            cr.fill()
        if self.marker is not None:
            cr.set_source_rgb(*TEXT)
            cr.rectangle(min(w - 2, w * self.marker), 0, 2, h)
            cr.fill()


class Segments(Gtk.DrawingArea):
    """One bar split into parts, 2 px apart. Only the proportions: the figures beside
    it carry the amounts. All zero = a bare track."""

    def __init__(self, count: int, height=6):
        super().__init__()
        self.colours = [BLUE] * count
        self.tween = Tween(self, count)
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))

    def set(self, parts: list[tuple[float, tuple]]) -> None:
        """(amount, colour) per part."""
        total = sum(amount for amount, _c in parts)
        self.colours = [colour for _a, colour in parts]
        self.tween.to([amount / total if total else 0.0 for amount, _c in parts], METER_MS)
        self.queue_draw()

    def draw(self, cr, w, h):
        _rounded(cr, 0, 0, w, h, h / 2)
        cr.set_source_rgba(*TRACK)
        cr.fill()
        x = 0.0
        for share, colour in zip(self.tween.shown, self.colours):
            seg = w * share
            if seg >= 1:
                _rounded(cr, x, 0, max(1.0, seg - 2), h, h / 2)
                cr.set_source_rgb(*colour)
                cr.fill()
            x += seg


class Swatch(Gtk.DrawingArea):
    """A legend's colour key. ``colour=None`` draws nothing, for a row with no ring."""

    def __init__(self, width=4, height=14):
        super().__init__()
        self.colour, self.alpha = None, 1.0
        self.set_content_width(width)
        self.set_content_height(height)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(_draw_self)

    def set(self, colour: tuple | None, alpha=1.0) -> None:
        if (colour, alpha) != (self.colour, self.alpha):
            self.colour, self.alpha = colour, alpha
            self.queue_draw()

    def draw(self, cr, w, h):
        if self.colour:
            _rounded(cr, 0, 0, w, h, min(w, h) / 2)
            cr.set_source_rgba(*self.colour, self.alpha)
            cr.fill()


class Sparkline(Gtk.DrawingArea):
    """Recent history, newest at the right edge, so a short history fills in from
    the right instead of stretching. ``ymax=None`` scales to the visible peak."""

    def __init__(self, capacity: int, height=70, ymax: float | None = None):
        super().__init__()
        self.capacity, self.ymax, self.lines = capacity, ymax, []
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))

    def set(self, *lines) -> None:
        """Each line is (values, colour); the first is also filled underneath."""
        self.lines = lines
        self.queue_draw()

    def draw(self, cr, w, h):
        cr.set_line_width(1)
        cr.set_source_rgba(*GRID)
        for gy in (round(h / 2) + 0.5, h - 0.5):
            cr.move_to(0, gy)
            cr.line_to(w, gy)
            cr.stroke()
        peak = self.ymax or max([v for vals, _c in self.lines for v in vals[-self.capacity:]] + [1])
        step = w / max(1, self.capacity - 1)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for n, (vals, colour) in enumerate(self.lines):
            vals = vals[-self.capacity:]
            if len(vals) < 2:
                continue
            pts = [(w - (len(vals) - 1 - i) * step, h - 1 - (h - 2) * min(1.0, v / peak))
                   for i, v in enumerate(vals)]
            cr.move_to(*pts[0])
            for p in pts[1:]:
                cr.line_to(*p)
            if n == 0:
                path = cr.copy_path()
                cr.line_to(pts[-1][0], h)
                cr.line_to(pts[0][0], h)
                cr.close_path()
                fade = cairo.LinearGradient(0, 0, 0, h)
                fade.add_color_stop_rgba(0, *colour, 0.20)
                fade.add_color_stop_rgba(1, *colour, 0.0)
                cr.set_source(fade)
                cr.fill()
                cr.append_path(path)
            cr.set_source_rgb(*colour)
            cr.set_line_width(1.5)
            cr.stroke()


class DayBars(Gtk.DrawingArea):
    """Seven days of an amount, oldest first, today at the right in ``colour``. Each
    day is (label, value, tip); ``value=None`` = nothing recorded, so no bar and no
    claim of zero. ``line`` is a dashed reference across the bars."""

    def __init__(self, height=96, label=11, muted=None, fmt=None, shaded=False):
        super().__init__()
        self.muted, self.fmt, self.shaded = muted, fmt, shaded     # earlier days in the colour at this alpha; value labels
        self.days, self.line, self.colour, self.soft, self.fs = [], None, BLUE, BLUE, label
        self.tween = Tween(self)                # the first grow, 0 to 1
        self.heights = Tween(self, 7)           # each day's share of the peak, easing on new data
        self.hot = None
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)
        self.connect("map", lambda _w: self.tween.shown[0] or self.tween.go([1.0], REVEAL_MS))
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, _y: self._point(x))
        motion.connect("leave", lambda _c: self._point(None))
        self.add_controller(motion)

    def _point(self, x) -> None:
        day = None if x is None or not self.days else min(len(self.days) - 1,
                                                          max(0, int(x / (self.get_width() / len(self.days)))))
        if day != self.hot:
            self.hot = day
            self.queue_draw()

    def _peak(self, days, line) -> float:
        return max([v or 0 for _l, v, _t in days] + [line or 0, 1])

    def set(self, days: list[tuple], line: float | None, colour: tuple, soft: tuple | None = None) -> None:
        peak = self._peak(days, line)
        targets = [(v or 0) / peak for _l, v, _t in days] + [0.0] * (7 - len(days))
        self.days, self.line, self.colour, self.soft = days, line, colour, soft or colour
        if len(days) <= 7:
            self.heights.to(targets[:7], 350)
        self.queue_draw()

    def _tooltip(self, _area, x, _y, _kbd, tooltip):
        if not self.days:
            return False
        slot = self.get_width() / len(self.days)
        tooltip.set_text(self.days[min(len(self.days) - 1, int(x / slot))][2])
        return True

    def draw(self, cr, w, h):
        top, bottom = (16 if self.fmt else 4), 20
        ph = h - top - bottom
        peak = self._peak(self.days, self.line)
        slot = w / max(1, len(self.days))
        bw = max(2.0, slot * 0.62)
        cr.set_line_width(1)
        cr.set_source_rgba(*GRID)
        cr.move_to(0, top + ph + 0.5)
        cr.line_to(w, top + ph + 0.5)
        cr.stroke()
        for i, (name, value, _tip) in enumerate(self.days):
            today = i == len(self.days) - 1
            x = i * slot + (slot - bw) / 2
            if value:
                bh = max(2.0, ph * min(1.0, self.heights.shown[i]) * self.tween.shown[0])
                cr.save()                    # top corners only: see DailyChart
                cr.rectangle(x - 1, top, bw + 2, ph)
                cr.clip()
                _rounded(cr, x, top + ph - bh, bw, bh + 6, min(4, bw / 2))
                if today:
                    cr.set_source_rgb(*(self.soft if self.shaded else self.colour))
                elif self.shaded:       # earlier days: the burnt orange, graduated by size
                    cr.set_source_rgba(*self.colour, min(1.0, 0.72 + 0.28 * value / peak
                                                         + (0.12 if i == self.hot else 0)))
                elif self.muted:
                    cr.set_source_rgba(*self.colour, min(1.0, self.muted + (0.22 if i == self.hot else 0)))
                elif i == self.hot:
                    cr.set_source_rgba(*BAR_OFF[:3], min(1.0, BAR_OFF[3] + 0.25) if len(BAR_OFF) > 3 else 1.0)
                else:
                    cr.set_source_rgba(*BAR_OFF)
                cr.fill()
                cr.restore()
                if self.fmt:
                    _text(cr, self.fmt(value), x + bw / 2, top + ph - bh - 4, self.fs - 1,
                          rgb=TEXT if today or i == self.hot else TEXT_DIM, align="center", bold=today)
            _text(cr, name, x + bw / 2, h - 5, self.fs, rgb=TEXT if today else TEXT_DIM,
                  align="center", bold=today)
        if self.line:
            y = round(top + ph * (1 - self.line / peak)) + 0.5
            cr.set_source_rgba(*TEXT_DIM, 0.85)
            cr.set_dash([4, 3])
            cr.move_to(0, y)
            cr.line_to(w, y)
            cr.stroke()
            cr.set_dash([])


class UsageHeat(Gtk.DrawingArea):
    """Twelve weeks of an amount per day, Monday first, today last, shaded by share of
    the busiest recorded day, with its key at the right. ``first`` is the earliest day
    anything was recorded: a day before it is an outline, "no record", not a claim of
    zero; a later day with no entry is a plain empty cell."""

    # (below this share, which colour, alpha): three steps of the main colour, then the lighter
    STEPS = ((0.25, 0, 0.55, "<25%"), (0.5, 0, 0.72, "<50%"), (0.75, 0, 0.88, "<75%"),
             (1.01, 1, 1.0, "busiest"))
    EMPTY = (*FG, 0.075)        # a recorded day with nothing used
    KEY = 104                       # px kept at the right for the key (at least; see _key)
    KEY_TITLE = "share of busiest"

    def __init__(self, height=120, label=10, max_cell=16.0):
        super().__init__()
        self.history, self.first, self.colour, self.soft = {}, None, BLUE, BLUE
        self.fs, self.max_cell, self.hot = label, max_cell, None
        self._key_w = None
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, y: self._point(self._day_at(x, y)))
        motion.connect("leave", lambda _c: self._point(None))
        self.add_controller(motion)

    def set(self, history: dict, first: str | None, colour: tuple, soft: tuple | None = None) -> None:
        self.history, self.first, self.colour, self.soft = history or {}, first, colour, soft or colour
        self.queue_draw()

    def _geom(self, w, h):
        left, top, gap = 16, 18, 3
        cell = max(6.0, min(self.max_cell, (w - left - self._key()) / 12 - gap, (h - top) / 7 - gap))
        ref = date.today()
        return left, top, gap, cell, ref, ref - timedelta(days=ref.weekday()) - timedelta(weeks=11)

    def _key(self) -> float:
        """Room the key needs at the right: its 14 px indent + its title at this label size.
        A fixed 104 px clipped the title at Large text once the calendar had no spare width."""
        if self._key_w is None:
            cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_A8, 1, 1))
            cr.select_font_face(_sv.FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(self.fs)
            self._key_w = max(self.KEY, 14 + cr.text_extents(self.KEY_TITLE).x_advance + 4)
        return self._key_w

    def _day_at(self, x, y):
        left, top, gap, cell, ref, start = self._geom(self.get_width(), self.get_height())
        col, row = int((x - left) // (cell + gap)), int((y - top) // (cell + gap))
        if not (0 <= col < 12 and 0 <= row < 7):
            return None
        day = start + timedelta(weeks=col, days=row)
        return day if day <= ref else None

    def _point(self, day) -> None:
        if day != self.hot:
            self.hot = day
            self.queue_draw()

    def _tooltip(self, _area, x, y, _kbd, tooltip):
        day = self._day_at(x, y)
        if day is None:
            return False
        iso = day.isoformat()
        value = self.history.get(iso)
        recorded = bool(self.first) and iso >= self.first
        tooltip.set_text(f"{day:%A %-d %b}: " + (f"{value:,} tokens" if value
                                                else "none used" if recorded else "no record"))
        return True

    def _shade(self, share: float) -> tuple:
        _limit, which, alpha, _name = next(st for st in self.STEPS if share < st[0])
        return (*(self.soft if which else self.colour), alpha)

    def draw(self, cr, w, h):
        left, top, gap, cell, ref, start = self._geom(w, h)
        peak = max([v for v in self.history.values() if v] + [1])
        for r, name in ((0, "M"), (2, "W"), (4, "F")):
            _text(cr, name, 0, top + r * (cell + gap) + cell - 3, self.fs)
        last_month = None
        for col in range(12):
            for row in range(7):
                day = start + timedelta(weeks=col, days=row)
                if day > ref:
                    continue
                x, y = left + col * (cell + gap), top + row * (cell + gap)
                iso = day.isoformat()
                value = self.history.get(iso, 0)
                recorded = bool(self.first) and iso >= self.first
                _rounded(cr, x, y, cell, cell, 3)
                if value > 0:
                    cr.set_source_rgba(*self._shade(value / peak))
                    cr.fill()
                elif recorded:
                    cr.set_source_rgba(*self.EMPTY)
                    cr.fill()
                else:                       # before the first record: an outline, never a filled zero
                    _rounded(cr, x + 0.5, y + 0.5, cell - 1, cell - 1, 3)
                    cr.set_source_rgba(*FG, 0.10)
                    cr.set_line_width(1)
                    cr.stroke()
                if day == ref or day == self.hot:
                    _rounded(cr, x - 1, y - 1, cell + 2, cell + 2, 4)
                    cr.set_source_rgba(*FG, 0.7 if day == ref else 0.45)
                    cr.set_line_width(1)
                    cr.stroke()
            month = (start + timedelta(weeks=col)).month
            if month != last_month:
                _text(cr, (start + timedelta(weeks=col)).strftime("%b"),
                      left + col * (cell + gap), top - 6, self.fs)
                last_month = month
        # key, at the right: the same four steps as the cells
        lx = left + 12 * (cell + gap) + 14
        _text(cr, self.KEY_TITLE, lx, top + 10, self.fs)
        for i, (_limit, which, alpha, name) in enumerate(self.STEPS):
            yy = top + 20 + i * 17
            _rounded(cr, lx, yy, 11, 11, 2)
            cr.set_source_rgba(*(self.soft if which else self.colour), alpha)
            cr.fill()
            _text(cr, name, lx + 18, yy + 10, self.fs)


SHARE_STEPS = ((0.25, 0.28, "<25%"), (0.5, 0.48, "<50%"), (1.0, 0.72, "<100%"), (9.0, 1.0, "all done"))


def share_alpha(share: float) -> float:
    """Strength of the green for a share of the routine done (0 < share <= 1)."""
    return next(a for lim, a, _l in SHARE_STEPS if share < lim)


def day_text(day: str, fig: tuple[int, int] | None) -> str:
    """Tooltip for a routine day: the three kinds of day, said apart."""
    when = date.fromisoformat(day).strftime("%a %d %b")
    if fig is None:
        return f"{when}: no record"
    done, total = fig
    return (f"{when}: nothing scheduled" if total == 0
            else f"{when}: {done} of {total} done ({done * 100 // total}%)")


def _paint_day(cr, x, y, w, h, fig, colour, radius=3):
    """One routine day. No record = outline; nothing scheduled = a faint dot (not a
    miss); scheduled = shaded by share done, an empty cell at 0%."""
    if fig is None:
        _rounded(cr, x + 0.5, y + 0.5, w - 1, h - 1, radius)
        cr.set_source_rgba(*FG, 0.22)
        cr.set_line_width(1)
        cr.stroke()
        return
    done, total = fig
    if total == 0:
        cr.arc(x + w / 2, y + h / 2, min(w, h) * 0.09 + 0.8, 0, 2 * math.pi)
        cr.set_source_rgba(*FG, 0.22)
        cr.fill()
        return
    _rounded(cr, x, y, w, h, radius)
    if done <= 0:
        cr.set_source_rgba(*FG, 0.075)
    else:
        cr.set_source_rgba(*colour, share_alpha(done / total))
    cr.fill()


class RoutineStrip(Gtk.DrawingArea):
    """A row of days, oldest first and today last, each shaded by the share of what was
    scheduled that day that got done (see _paint_day for the three kinds of day)."""

    def __init__(self, height=14, gap=3):
        super().__init__()
        self.days, self.colour, self.gap = [], BLUE, gap
        self.summary = ""                       # an extra tooltip line under the day's own text
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(_draw_self)
        self.set_has_tooltip(True)
        self.connect("query-tooltip", _tooltip_self)

    def set(self, days: list, colour: tuple) -> None:
        """(iso date, (done, scheduled) | None) oldest first."""
        if (days, colour) != (self.days, self.colour):
            self.days, self.colour = days, colour
            self.queue_draw()

    def _cell(self, w):
        n = max(1, len(self.days))
        return (w - (n - 1) * self.gap) / n

    def draw(self, cr, w, h):
        cell = self._cell(w)
        for i, (_d, fig) in enumerate(self.days):
            _paint_day(cr, i * (cell + self.gap), 0, cell, h, fig, self.colour)

    def _tooltip(self, _area, x, _y, _kbd, tooltip):
        i = int(x // (self._cell(self.get_width()) + self.gap))
        if not 0 <= i < len(self.days):
            return False
        text = day_text(*self.days[i])
        tooltip.set_text(f"{text}\n{self.summary}" if self.summary else text)
        return True


class RoutineHeat(Gtk.DrawingArea):
    """``weeks`` (12 unless told otherwise) of the Daily Routine, Monday first, today last, with its key at the
    right: the same grid as the Focus calendar, but the shade is the share of the routine
    scheduled that day that was done. Unscheduled days are not misses."""

    KEY = 90

    def __init__(self, height=226, max_cell=27.0, label=11, weeks=12):
        super().__init__()
        self.cons, self.colour, self.fs, self.max_cell = {"days": {}}, BLUE, label, max_cell
        self.weeks = weeks
        self.add_css_class("chart")
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._tooltip)

    def set(self, cons: dict, colour: tuple) -> None:
        if (cons, colour) != (self.cons, self.colour):
            self.cons, self.colour = cons, colour
            self.queue_draw()

    def set_weeks(self, weeks: int) -> None:
        if weeks != self.weeks:
            self.weeks = weeks
            self.queue_draw()

    def _geom(self, w):
        left, top, gap = 26, 18, 3
        cell = max(8.0, min(self.max_cell, (w - left - self.KEY) / self.weeks - gap))
        ref = date.today()
        return left, top, gap, cell, ref, ref - timedelta(days=ref.weekday()) - timedelta(weeks=self.weeks - 1)

    def draw(self, cr, w, h):
        left, top, gap, cell, ref, start = self._geom(w)
        days = self.cons["days"]
        for r, name in ((0, "M"), (2, "W"), (4, "F")):
            _text(cr, name, left - 12, top + r * (cell + gap) + cell - 3, self.fs)
        last_month = None
        for col in range(self.weeks):
            for row in range(7):
                d = start + timedelta(weeks=col, days=row)
                if d > ref:
                    continue
                x, y = left + col * (cell + gap), top + row * (cell + gap)
                _paint_day(cr, x, y, cell, cell, days.get(d.isoformat()), self.colour)
                if d == ref:
                    _rounded(cr, x - 1, y - 1, cell + 2, cell + 2, 4)
                    cr.set_source_rgba(*FG, 0.7)
                    cr.set_line_width(1)
                    cr.stroke()
            month = (start + timedelta(weeks=col)).month
            if month != last_month:
                _text(cr, (start + timedelta(weeks=col)).strftime("%b"),
                      left + col * (cell + gap), top - 6, self.fs)
                last_month = month
        lx = left + self.weeks * (cell + gap) + 14
        _text(cr, "share done", lx, top + 10, self.fs)
        for i, (_lim, a, lab) in enumerate(SHARE_STEPS):
            yy = top + 18 + i * 16
            _rounded(cr, lx, yy, 10, 10, 2)
            cr.set_source_rgba(*self.colour, a)
            cr.fill()
            _text(cr, lab, lx + 16, yy + 9, self.fs)
        yy = top + 18 + len(SHARE_STEPS) * 16 + 6
        cr.arc(lx + 5, yy + 5, 1.8, 0, 2 * math.pi)
        cr.set_source_rgba(*FG, 0.3)
        cr.fill()
        _text(cr, "none due", lx + 16, yy + 9, self.fs)
        _rounded(cr, lx + 0.5, yy + 21.5, 9, 9, 2)
        cr.set_source_rgba(*FG, 0.22)
        cr.set_line_width(1)
        cr.stroke()
        _text(cr, "no record", lx + 16, yy + 30, self.fs)

    def _tooltip(self, _area, x, y, _kbd, tooltip):
        left, top, gap, cell, ref, start = self._geom(self.get_width())
        col, row = int((x - left) // (cell + gap)), int((y - top) // (cell + gap))
        if not (0 <= col < self.weeks and 0 <= row < 7):
            return False
        d = start + timedelta(weeks=col, days=row)
        if d > ref:
            return False
        tooltip.set_text(day_text(d.isoformat(), self.cons["days"].get(d.isoformat())))
        return True


def nice_seconds(v: float) -> float:
    """A round time axis top (seconds): 10/20/30 min, then whole hours that halve evenly."""
    steps = (600, 1200, 1800, 3600, 7200, 4 * 3600, 6 * 3600, 8 * 3600, 12 * 3600, 16 * 3600, 24 * 3600)
    return next((s for s in steps if s >= v), nice_max(v / 3600) * 3600)


def nice_count(v: float) -> float:
    """A whole-number axis top whose half is whole too (no "0" label at the midline)."""
    return max(2.0, 2 * math.ceil(nice_max(v) / 2))


def nice_max(v: float) -> float:
    """A round axis top at or above v: 1, 2, 2.5 or 5 x 10^n."""
    if v <= 0:
        return 1.0
    e = 10 ** math.floor(math.log10(v))
    return next(m * e for m in (1, 2, 2.5, 5, 10) if m * e >= v)


class StackedBars(Gtk.DrawingArea):
    """Bars split into named parts (stats tabs, 2026-11-25). ``set()`` takes
    [(label, {name: value})], ``order`` (bottom first) and ``colours`` {name: rgb}; a name
    with no colour is drawn in the neutral "other" grey. Colours come from the caller (no
    literals here) and follow the name, never its rank.

    Hover lights a bar (the others dim); a click pins it, a second click unpins. Both call
    ``on_select(index | None)``, which the page uses to list the bar's parts beside it.
    ``point(x)`` / ``pick(x)`` are the handlers, so a test can drive them without a pointer.
    Parts are separated by a 2 px gap; only the top part has rounded corners."""

    GAP = 2.0

    def __init__(self, height=220, label=11, fmt=None, nice=None):
        super().__init__()
        self.fs, self.fmt, self.nice = label, fmt or (lambda v: f"{v:.0f}"), nice or nice_max
        self.bars: list[tuple[str, dict]] = []
        self.order: list[str] = []
        self.colours: dict = {}
        self.tick_every = 1
        self.hot = self.pinned = None
        self.on_select = None
        self.line = None                        # a dashed reference (e.g. the daily goal)
        self.tween = Tween(self)
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.connect("map", lambda _w: self.tween.shown[0] or self.tween.go([1.0], REVEAL_MS))
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, _y: self.point(x))
        motion.connect("leave", lambda _c: self.point(None))
        self.add_controller(motion)
        click = Gtk.GestureClick()
        click.connect("released", lambda _g, _n, x, _y: self.pick(x))
        self.add_controller(click)

    # -- data ------------------------------------------------------------------ #
    def set(self, bars, order, colours, tick_every=1) -> None:
        self.bars, self.order, self.colours, self.tick_every = list(bars), list(order), colours, tick_every
        if self.pinned is not None and self.pinned >= len(self.bars):
            self.pinned = None
        self.queue_draw()

    def selected(self) -> int | None:
        return self.pinned if self.pinned is not None else self.hot

    # -- pointer --------------------------------------------------------------- #
    def _left(self) -> float:
        return 46.0

    def _index(self, x) -> int | None:
        if x is None or not self.bars:
            return None
        w = max(1.0, self.get_width() - self._left())
        i = int((x - self._left()) / (w / len(self.bars)))
        return i if 0 <= i < len(self.bars) else None

    def point(self, x) -> None:
        i = self._index(x)
        if i != self.hot:
            self.hot = i
            self.queue_draw()
            if self.pinned is None and self.on_select:
                self.on_select(i)

    def pick(self, x) -> None:
        i = self._index(x)
        self.pinned = None if i is None or i == self.pinned else i
        self.queue_draw()
        if self.on_select:
            self.on_select(self.selected())

    # -- drawing --------------------------------------------------------------- #
    def draw(self, cr, w, h):
        top, bottom, left = 10, 22, self._left()
        ph = h - top - bottom
        pw = w - left
        totals = [sum(parts.values()) for _l, parts in self.bars]
        peak = self.nice(max(totals + [self.line or 0, 0]))
        cr.set_line_width(1)
        for f in (0.5, 1.0):                         # recessive grid, labelled on the left
            y = round(top + ph * (1 - f)) + 0.5
            cr.set_source_rgba(*GRID)
            cr.move_to(left, y)
            cr.line_to(w, y)
            cr.stroke()
            _text(cr, self.fmt(peak * f), left - 6, y + 4, _fs(self.fs - 1), rgb=TEXT_DIM, align="right")
        cr.set_source_rgba(*GRID)
        cr.move_to(left, top + ph + 0.5)
        cr.line_to(w, top + ph + 0.5)
        cr.stroke()
        if not self.bars:
            return
        if not any(totals):                     # say so, rather than bare axes
            _text(cr, "nothing recorded in this range", left + pw / 2, top + ph / 2 + 4,
                  _fs(self.fs), rgb=TEXT_DIM, align="center")
        slot = pw / len(self.bars)
        bw = max(2.0, min(slot * 0.66, 42.0))
        sel = self.selected()
        grow = self.tween.shown[0]
        for i, (label, parts) in enumerate(self.bars):
            x = left + i * slot + (slot - bw) / 2
            dim = sel is not None and i != sel
            names = [n for n in self.order if parts.get(n)] + \
                    [n for n in parts if n not in self.order and parts.get(n)]
            y = top + ph
            shown = [(n, parts[n] / peak * ph * grow) for n in names]
            shown = [(n, hh) for n, hh in shown if hh >= 0.5]
            for k, (name, hh) in enumerate(shown):
                last = k == len(shown) - 1
                seg = max(1.0, hh - (0 if last else self.GAP))
                y -= hh
                colour = self.colours.get(name)
                if colour is None:
                    cr.set_source_rgba(*BAR_OFF[:3], (BAR_OFF[3] if len(BAR_OFF) > 3 else 1.0)
                                       * (0.5 if dim else 1.0))
                else:
                    cr.set_source_rgba(*colour[:3], 0.38 if dim else 1.0)
                if last:
                    cr.save()
                    cr.rectangle(x - 1, y, bw + 2, seg)
                    cr.clip()
                    _rounded(cr, x, y, bw, seg + 6, min(4, bw / 2))
                    cr.fill()
                    cr.restore()
                else:
                    cr.rectangle(x, y + (hh - seg), bw, seg)
                    cr.fill()
            if i == sel and totals[i]:
                _text(cr, self.fmt(totals[i]), x + bw / 2, max(top + 9, y - 5), _fs(self.fs - 1),
                      rgb=TEXT, align="center", bold=True)
            near = sel is not None and i != sel and abs(i - sel) * slot < _fs(self.fs) * 2.8
            if (i % max(1, self.tick_every) == 0 and not near) or i == sel:   # no overlap with the bold one
                _text(cr, label, x + bw / 2, h - 6, _fs(self.fs), rgb=TEXT if i == sel else TEXT_DIM,
                      align="center", bold=i == sel)
        if self.line:
            y = round(top + ph * (1 - self.line / peak)) + 0.5
            cr.set_source_rgba(*TEXT_DIM, 0.85)
            cr.set_dash([4, 3])
            cr.move_to(left, y)
            cr.line_to(w, y)
            cr.stroke()
            cr.set_dash([])
            _text(cr, f"goal {self.fmt(self.line)}", w - 2, y - 4, _fs(self.fs - 1), rgb=TEXT_DIM,
                  align="right")
