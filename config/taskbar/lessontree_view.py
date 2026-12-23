"""The dashboard's Lessons page: your lessons as a tree, one lane per life branch.

    LESSONS  [ALL|MONEY|HEALTH|MINDSET|WORK|RELATIONSHIPS]  12 lessons · 3 in focus   INBOX 2
    ┌──────────────────────────────────────────────────────┬──────────────────────┐
    │ (MONEY 3)──┬── ● Pay yourself first                  │ BRANCHES             │
    │ ▮▮▮▮▯▯▯▯   └── ◉ Spend on time, not things           │ ● Money  3 · 67% …   │
    │ ─────────────────────────────────────────────────    │ SELECTED             │
    │ (WORK 4)── (debugging)──● Read the error message     │ title, points,       │
    │                                                      │ details, Edit ✓ …    │
    └──────────────────────────────────────────────────────┴──────────────────────┘

The data is lessons_core's (Markdown files in <vault>/lessons/<branch>/[<group>/]). Since
2026-12-23 the page also writes them, only through the user's own form (lessons_form): + ADD,
EDIT (double-click or Enter too), ACCEPT / REJECT for an inbox item, and DELETE, which moves the file
to lessons/.trash/. The form takes the canvas's place while open. "Mark seen" writes
lessons_core's own seen store. Open in Obsidian stays for anything else.

Layout (the 2026-12-09 discussion, Gemini's spec): left-to-right lanes, branch → group →
lesson, RANK px between ranks and SIB px between siblings; pan by dragging, zoom with the
wheel, FIT to reset. A branch can be put in focus (the segments, its pill, or its row in
BRANCHES): the others dim to DIM over FADE_MS. Hovering a lesson lights its path and shows a
box with its first points (mouse only); clicking selects it into SELECTED; double-click
edits it in the form. Up/Down/Home/End move the selection from the keyboard, Enter opens it.

Progress is focus + last seen, nothing gamified: a focus lesson has a ring, a stale one (not
marked seen for the Settings period, or never and older than that) is drawn faded, and a
branch shows how much of it is fresh as a segmented bar under its name.

Cheap at rest: built on the first visit; draws only on a change; the focus fade is the only
animation and runs on the frame clock while it lasts; the folder is re-checked every
CHECK_EVERY s while the page shows (dashboard._render → tick), never on a timer of its own.
Colours: the chart palette (stats_view) and design.fg/bg, so a look recolours them; no literals.
"""
from __future__ import annotations

import math
import os
import time
import traceback
import urllib.parse
from datetime import date
from html import escape

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, Gtk, Pango, PangoCairo  # noqa: E402

import charts  # noqa: E402
import lessons_core as core  # noqa: E402
import stats_view as _sv  # noqa: E402
from gui import FocusBox, activatable, btn, hbox, vbox  # noqa: E402
from stats_view import AMBER, BLUE, FONT, GREEN, RED, TEXT, TEXT_DIM  # noqa: E402

CHECK_EVERY = 5              # seconds between folder checks while the page shows
SIDE_WIDTH = 360
FORM_WIDTH = 860                # the add / edit form, centred where the canvas was
RANK = 100                   # px between ranks (branch → group → lesson)
SIB = 48                     # px between sibling lessons
LANE_GAP = 30                # px between branch lanes (a hairline runs through the middle)
PILL_H, GROUP_H = 28, 26
NODE_R, FOCUS_R = 7.0, 9.0
LABEL_W = 320                # a lesson's name, then …
PAD = 32                     # FIT: room around the tree
BAR_SEGS, BAR_W, BAR_H = 8, 56, 3
DIM = 0.14                   # the branches not in focus
STALE_ALPHA = 0.4
EDGE, EDGE_LIT, EDGE_OFF = 0.4, 0.85, 0.15
FADE_MS = 180
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 0.4, 2.5, 1.12
BOX_W, BOX_PAD, BOX_GAP = 300, 13, 14
BOX_BULLETS, BOX_WORDS = 4, 12

BG = _sv._ink("bg", (0.08, 0.08, 0.08))
FG = _sv._ink("fg", (1.0, 1.0, 1.0))


def _mix(a, b, t: float) -> tuple:
    return tuple(a[i] * (1 - t) + b[i] * t for i in range(3))


# Branch hues from the themed chart palette (so every look recolours them), muted toward the
# text grey the way the discussion's colours were: money green, health blue, mindset violet,
# work amber, relationships rose.
_MUTE = 0.2
BRANCH_COLOURS = {b: _mix(c, TEXT_DIM, _MUTE) for b, c in (
    ("money", GREEN), ("health", BLUE), ("mindset", _mix(BLUE, RED, 0.35)),
    ("work", AMBER), ("relationships", _mix(RED, TEXT, 0.35)))}


def colour(branch: str) -> tuple:
    return BRANCH_COLOURS.get(branch, TEXT_DIM[:3])


def hexrgb(c) -> str:
    return "#" + "".join(f"{max(0, min(255, round(v * 255))):02x}" for v in c[:3])


def _ease(t: float) -> float:
    return 1 - (1 - t) ** 3


def _draw_self(area, cr, w, h) -> None:
    area.draw(cr, w, h)                  # module level: no widget -> closure -> widget cycle


def _tick_self(area, clock) -> bool:
    return area.step(clock)


# --------------------------------------------------------------------------- #
# what counts as fresh                                                         #
# --------------------------------------------------------------------------- #
def added(l: core.Lesson) -> date:
    try:
        return date.fromtimestamp(os.stat(l.path).st_mtime)
    except OSError:
        return date.today()


def fresh(l: core.Lesson, days: int, today: date | None = None) -> bool:
    """Marked seen within ``days``, or never marked and the file is newer than that (a lesson
    you just wrote is not stale)."""
    today = today or date.today()
    when = l.seen if l.seen is not None else added(l)
    return (today - when).days <= days


def ago(l: core.Lesson, today: date | None = None) -> str:
    d = l.unseen_days(today)
    if d is None:
        return "never marked seen"
    return "seen today" if d == 0 else f"seen {d} d ago"


def short(text: str, words: int = BOX_WORDS) -> str:
    w = core.plain(text).split()
    return " ".join(w) if len(w) <= words else " ".join(w[:words]) + " …"


def signature(root) -> tuple:
    """What the page shows depends on: every lesson file (path, mtime) and the seen store."""
    items = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith((".", "_"))]
            for fn in filenames:
                if fn.endswith(".md"):
                    p = os.path.join(dirpath, fn)
                    try:
                        items.append((p, os.stat(p).st_mtime_ns))
                    except OSError:
                        pass
    except OSError:
        pass
    try:
        seen = os.stat(core.seen_store()).st_mtime_ns
    except OSError:
        seen = 0
    return tuple(sorted(items)), seen, date.today()


# --------------------------------------------------------------------------- #
# the canvas                                                                   #
# --------------------------------------------------------------------------- #
class Row:
    """One placed thing, in world px: a branch pill, a group pill or a lesson node."""
    __slots__ = ("kind", "key", "branch", "x", "y", "w", "h", "lesson", "parent", "text")

    def __init__(self, kind, key, branch, x, y, w, h, lesson=None, parent=None, text=""):
        self.kind, self.key, self.branch = kind, key, branch
        self.x, self.y, self.w, self.h = x, y, w, h        # x = left edge, y = centre
        self.lesson, self.parent, self.text = lesson, parent, text


class TreeCanvas(Gtk.DrawingArea):
    def __init__(self, on_select, on_focus, on_open):
        super().__init__(hexpand=True, vexpand=True, focusable=True)
        self.add_css_class("dash-focusable")
        self.set_cursor_from_name("default")
        self.on_select, self.on_focus, self.on_open = on_select, on_focus, on_open
        self.lessons: list[core.Lesson] = []
        self.stale_days = 30
        self.rows: list[Row] = []
        self.by_key: dict[str, Row] = {}
        self.order: list[str] = []           # lesson ids, top to bottom (keyboard order)
        self.lanes: list[tuple[float, float]] = []
        self.bounds = (0.0, 0.0)
        self.focus = None                    # branch in focus, or None
        self.alpha = {b: 1.0 for b in core.BRANCHES}
        self._from, self._to, self._t0, self._tick = {}, {}, 0, None
        self.hover = None                    # lesson id under the pointer
        self.selected = None
        self.z, self.ox, self.oy = 1.0, PAD, PAD
        self._auto = True                    # FIT follows the size until the user pans or zooms
        self._size = (0, 0)
        self._mx = self._my = 0.0
        self._drag0 = None
        self._dragged = False
        self.set_draw_func(_draw_self)

        click = Gtk.GestureClick()
        click.connect("released", self._released)
        self.add_controller(click)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        self.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self._set_hover(None))
        self.add_controller(motion)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._scroll)
        self.add_controller(scroll)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)
        self._controllers = [click, drag, motion, scroll, keys]

    # -- data -------------------------------------------------------------- #
    def set_lessons(self, lessons, stale_days: int) -> None:
        self.lessons, self.stale_days = lessons, stale_days
        ids = {l.id for l in lessons}
        if self.hover not in ids:
            self.hover = None
        if self.selected not in ids:
            self.selected = None
        self._layout()
        self.queue_draw()

    def _text_w(self, text: str, size: float, bold=False) -> float:
        lay = self._pango(text, size, bold)
        return lay.get_pixel_size()[0]

    def _pango(self, text: str, size: float, bold=False, width=None, markup=False):
        lay = self.create_pango_layout(None)
        fd = Pango.FontDescription.from_string(FONT)
        fd.set_absolute_size(charts._fs(size) * Pango.SCALE)
        if bold:
            fd.set_weight(Pango.Weight.BOLD)
        lay.set_font_description(fd)
        if width:
            lay.set_width(int(width * Pango.SCALE))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
        (lay.set_markup if markup else lay.set_text)(text, -1)
        return lay

    def _layout(self) -> None:
        rows, by_key, order, lanes = [], {}, [], []
        by_branch: dict[str, list] = {b: [] for b in core.BRANCHES}
        for l in self.lessons:
            by_branch.setdefault(l.branch, []).append(l)
        counts = {b: len(v) for b, v in by_branch.items()}
        pill_w = {b: self._text_w(f"{b.upper()}  {counts[b]}", 12, True) + 28 for b in by_branch}
        groups = {(l.branch, l.group) for l in self.lessons if l.group}
        group_w = {g: self._text_w(g[1], 12) + 24 for g in groups}
        bw = max(pill_w.values(), default=120)
        gw = max(group_w.values(), default=0)
        gx = bw + RANK
        lx = (gx + gw + RANK if groups else bw + RANK) + FOCUS_R
        y = 0.0
        for b, ls in by_branch.items():
            top = y
            grouped = sorted({l.group for l in ls if l.group})
            seq = [(g, [l for l in ls if l.group == g]) for g in grouped]
            seq.append(("", [l for l in ls if not l.group]))
            placed = []
            for g, members in seq:
                ys = []
                for l in members:
                    cy = y + SIB / 2
                    r = Row("lesson", l.id, b, lx, cy,
                            min(LABEL_W, self._text_w(core.plain(l.title), 13)), SIB, lesson=l)
                    rows.append(r)
                    by_key[l.id] = r
                    order.append(l.id)
                    ys.append(cy)
                    y += SIB
                if g and ys:
                    gr = Row("group", f"{b}/{g}", b, gx, sum(ys) / len(ys), group_w[(b, g)], GROUP_H,
                             text=g)
                    rows.append(gr)
                    placed.append((gr, members))
            if not ls:
                y += SIB                    # an empty lane still shows its branch
            br = Row("branch", b, b, 0.0, (top + y) / 2, pill_w[b], PILL_H,
                     text=f"{b.upper()}  {counts[b]}")
            rows.append(br)
            by_key["branch:" + b] = br
            for gr, members in placed:
                gr.parent = br
                for l in members:
                    by_key[l.id].parent = gr
            for l in ls:
                if by_key[l.id].parent is None:
                    by_key[l.id].parent = br
            lanes.append((top, y))
            y += LANE_GAP
        self.rows, self.by_key, self.order, self.lanes = rows, by_key, order, lanes
        self.bounds = (lx + FOCUS_R + 10 + LABEL_W, y - LANE_GAP)
        if self._auto:
            self.fit()

    # -- camera ------------------------------------------------------------- #
    def fit(self) -> None:
        self._auto = True
        w, h = self.get_width(), self.get_height()
        if w <= 0 or h <= 0:
            return
        bw, bh = self.bounds
        z = min((w - 2 * PAD) / max(bw, 1), (h - 2 * PAD) / max(bh, 1), 1.0)
        self.z = max(ZOOM_MIN, z)
        self.ox = max(PAD, (w - bw * self.z) / 2)
        self.oy = (h - bh * self.z) / 2 if bh * self.z < h - 2 * PAD else PAD
        self.queue_draw()

    def zoom_by(self, k: float, mx=None, my=None) -> None:
        if mx is None:
            mx, my = self.get_width() / 2, self.get_height() / 2
        wx, wy = (mx - self.ox) / self.z, (my - self.oy) / self.z
        self.z = max(ZOOM_MIN, min(ZOOM_MAX, self.z * k))
        self.ox, self.oy = mx - wx * self.z, my - wy * self.z
        self._auto = False
        self.queue_draw()

    def _world(self, x, y):
        return (x - self.ox) / self.z, (y - self.oy) / self.z

    def _screen(self, x, y):
        return x * self.z + self.ox, y * self.z + self.oy

    def hit(self, x, y):
        wx, wy = self._world(x, y)
        for r in self.rows:
            if r.kind == "lesson":
                if r.x - FOCUS_R - 4 <= wx <= r.x + FOCUS_R + 10 + r.w and abs(wy - r.y) <= SIB / 2 - 4:
                    return r
            elif r.kind == "branch" and r.x <= wx <= r.x + r.w and abs(wy - r.y) <= r.h / 2 + 10:
                return r
        return None

    # -- input ---------------------------------------------------------------- #
    def _drag_begin(self, _g, _x, _y):
        self._drag0 = (self.ox, self.oy)
        self._dragged = False

    def _drag_update(self, _g, dx, dy):
        if self._drag0 is None:
            return
        if not self._dragged and math.hypot(dx, dy) < 4:
            return
        self._dragged = True
        self._auto = False
        self.ox, self.oy = self._drag0[0] + dx, self._drag0[1] + dy
        self.set_cursor_from_name("grabbing")
        self.queue_draw()

    def _released(self, gesture, n_press, x, y):
        self.set_cursor_from_name("default")
        if self._dragged:
            self._dragged = False
            return
        self.grab_focus()
        r = self.hit(x, y)
        if r is None:
            self.on_select(None)
        elif r.kind == "branch":
            self.on_focus(None if self.focus == r.branch else r.branch)
        elif n_press >= 2:
            self.on_open(r.lesson)
        else:
            self.on_select(r.key)

    def _motion(self, _c, x, y):
        self._mx, self._my = x, y
        if self._dragged:
            return
        r = self.hit(x, y)
        self.set_cursor_from_name("pointer" if r is not None else "default")
        self._set_hover(r.key if r is not None and r.kind == "lesson" else None)

    def _set_hover(self, key):
        if key != self.hover:
            self.hover = key
            self.queue_draw()

    def _scroll(self, _c, _dx, dy):
        self.zoom_by(ZOOM_STEP if dy < 0 else 1 / ZOOM_STEP, self._mx, self._my)
        return True

    def _key(self, _c, kv, _kc, state):
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False                     # Ctrl+PageUp/Down etc. belong to the dashboard
        ids = [i for i in self.order if self.focus is None or self.by_key[i].branch == self.focus]
        if not ids:
            return False
        cur = ids.index(self.selected) if self.selected in ids else -1
        step = {Gdk.KEY_Down: 1, Gdk.KEY_Up: -1}.get(kv)
        if step is not None:
            nxt = ids[0] if cur < 0 else ids[max(0, min(len(ids) - 1, cur + step))]
        elif kv == Gdk.KEY_Home:
            nxt = ids[0]
        elif kv == Gdk.KEY_End:
            nxt = ids[-1]
        elif kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and cur >= 0:
            self.on_open(self.by_key[ids[cur]].lesson)
            return True
        else:
            return False
        self.on_select(nxt)
        self.reveal(nxt)
        return True

    def reveal(self, key) -> None:
        """Pan just enough that a lesson is on screen (keyboard selection)."""
        r = self.by_key.get(key)
        h = self.get_height()
        if r is None or h <= 0:
            return
        _sx, sy = self._screen(r.x, r.y)
        if sy < PAD:
            self.oy += PAD - sy
        elif sy > h - PAD:
            self.oy -= sy - (h - PAD)
        else:
            return
        self._auto = False
        self.queue_draw()

    def select(self, key) -> None:
        self.selected = key
        self.queue_draw()

    # -- focus fade ------------------------------------------------------------ #
    def set_focus(self, branch) -> None:
        self.focus = branch
        names = set(self.alpha) | {l.branch for l in self.lessons}     # a typo'd branch dims too
        target = {b: 1.0 if branch is None or b == branch else DIM for b in names}
        self.alpha = {b: self.alpha.get(b, 1.0) for b in names}
        if not charts.ANIMATE or not self.get_mapped():
            self.alpha = target
            self.queue_draw()
            return
        self._from, self._to = dict(self.alpha), target
        self._t0 = 0
        if self._tick is None:
            self._tick = self.add_tick_callback(_tick_self)

    def step(self, clock) -> bool:
        now = clock.get_frame_time()
        if not self._t0:
            self._t0 = now
        t = min(1.0, (now - self._t0) / (FADE_MS * 1000))
        k = _ease(t)
        self.alpha = {b: self._from[b] + (self._to[b] - self._from[b]) * k for b in self._to}
        self.queue_draw()
        if t >= 1.0:
            self._tick = None
            return False
        return True

    def detach(self) -> None:
        if self._tick is not None:
            self.remove_tick_callback(self._tick)
            self._tick = None
        for c in self._controllers:
            self.remove_controller(c)
        self._controllers = []
        self.on_select = self.on_focus = self.on_open = lambda *_: None

    # -- drawing --------------------------------------------------------------- #
    def _path(self, key) -> set:
        """The rows on a lesson's path to its branch."""
        out, r = set(), self.by_key.get(key)
        while r is not None:
            out.add(id(r))
            r = r.parent
        return out

    def draw(self, cr, w, h) -> None:
        try:
            self._draw(cr, w, h)
        except Exception:
            traceback.print_exc()

    def _draw(self, cr, w, h) -> None:
        if (w, h) != self._size:
            self._size = (w, h)
            if self._auto:
                self.fit()
        lit_key = self.hover or self.selected
        lit = self._path(lit_key) if lit_key else set()
        today = date.today()
        cr.save()
        cr.translate(self.ox, self.oy)
        cr.scale(self.z, self.z)
        # lane hairlines
        bw = self.bounds[0]
        cr.set_line_width(1 / self.z)
        for (_top, bottom) in self.lanes[:-1]:
            yl = bottom + LANE_GAP / 2
            cr.set_source_rgba(*FG[:3], 0.07)
            cr.move_to(0, yl)
            cr.line_to(bw, yl)
            cr.stroke()
        # edges
        for r in self.rows:
            p = r.parent
            if p is None:
                continue
            a = self.alpha.get(r.branch, 1.0)
            if lit:
                a *= EDGE_LIT if id(r) in lit else EDGE_OFF
            else:
                a *= EDGE
            if r.kind == "lesson" and not fresh(r.lesson, self.stale_days, today):
                a *= STALE_ALPHA if not lit or id(r) not in lit else 1.0
            x0, y0 = p.x + p.w, p.y
            x1 = r.x - (FOCUS_R if r.kind == "lesson" else 0)
            y1 = r.y
            mx = (x0 + x1) / 2
            cr.set_source_rgba(*colour(r.branch), a)
            cr.set_line_width(1.5 if id(r) in lit else 1.2)
            cr.move_to(x0, y0)
            cr.curve_to(mx, y0, mx, y1, x1, y1)
            cr.stroke()
        # related branches of the lit lesson: dashed, back to the other branch's pill
        lr = self.by_key.get(lit_key) if lit_key else None
        if lr is not None:
            cr.set_dash([4, 4])
            cr.set_line_width(1.2)
            for b in lr.lesson.related:
                br = self.by_key.get("branch:" + b)
                if br is None or b == lr.branch:
                    continue
                x0, y0, x1, y1 = lr.x - FOCUS_R, lr.y, br.x + br.w, br.y
                mx = (x0 + x1) / 2
                cr.set_source_rgba(*colour(b), 0.6 * max(self.alpha.get(b, 1.0), 0.5))
                cr.move_to(x0, y0)
                cr.curve_to(mx, y0, mx, y1, x1, y1)
                cr.stroke()
            cr.set_dash([])
        # nodes
        for r in self.rows:
            a = self.alpha.get(r.branch, 1.0)
            c = colour(r.branch)
            if r.kind == "branch":
                self._pill(cr, r, c, a, filled=True)
                self._fresh_bar(cr, r, c, a, today)
            elif r.kind == "group":
                self._pill(cr, r, c, a * (1.0 if not lit or id(r) in lit else 0.6), filled=False)
            else:
                self._lesson(cr, r, c, a, today, lit)
        # an empty lane says so
        filled = {x.branch for x in self.rows if x.kind == "lesson"}
        for r in self.rows:
            if r.kind == "branch" and r.branch not in filled:
                lay = self._pango("nothing filed yet", 12)
                cr.set_source_rgba(*TEXT_DIM[:3], 0.6 * self.alpha.get(r.branch, 1.0))
                cr.move_to(r.x + r.w + RANK * 0.4, r.y - lay.get_pixel_size()[1] / 2)
                PangoCairo.show_layout(cr, lay)
        cr.restore()
        if self.hover:
            self._box(cr, w, h, self.by_key.get(self.hover), today)

    def _pill(self, cr, r: Row, c, a, filled: bool) -> None:
        x, y, w, h = r.x, r.y - r.h / 2, r.w, r.h
        rad = h / 2
        cr.new_sub_path()
        cr.arc(x + w - rad, y + rad, rad, -math.pi / 2, math.pi / 2)
        cr.arc(x + rad, y + rad, rad, math.pi / 2, 3 * math.pi / 2)
        cr.close_path()
        if filled:
            cr.set_source_rgba(*c, 0.16 * a)
            cr.fill_preserve()
        cr.set_source_rgba(*c, (0.6 if filled else 0.28) * a)
        cr.set_line_width(1.0)
        cr.stroke()
        lay = self._pango(r.text, 12, bold=filled)
        tw, th = lay.get_pixel_size()
        cr.set_source_rgba(*(c if filled else TEXT_DIM[:3]), a)
        cr.move_to(x + (w - tw) / 2, r.y - th / 2)
        PangoCairo.show_layout(cr, lay)

    def _fresh_bar(self, cr, r: Row, c, a, today) -> None:
        mine = [l for l in self.lessons if l.branch == r.branch]
        if not mine:
            return
        share = sum(fresh(l, self.stale_days, today) for l in mine) / len(mine)
        on = round(share * BAR_SEGS)
        gap = 2
        sw = (BAR_W - gap * (BAR_SEGS - 1)) / BAR_SEGS
        x, y = r.x + (r.w - BAR_W) / 2, r.y + r.h / 2 + 7
        for i in range(BAR_SEGS):
            if i < on:
                cr.set_source_rgba(*c, 0.9 * a)
            else:
                cr.set_source_rgba(*FG[:3], 0.12 * a)
            cr.rectangle(x + i * (sw + gap), y, sw, BAR_H)
            cr.fill()

    def _lesson(self, cr, r: Row, c, a, today, lit) -> None:
        l = r.lesson
        if not fresh(l, self.stale_days, today) and id(r) not in lit:
            a *= STALE_ALPHA
        rad = FOCUS_R if l.focus else NODE_R
        cr.arc(r.x, r.y, rad - (2.5 if l.focus else 0), 0, 2 * math.pi)
        cr.set_source_rgba(*c, a)
        cr.fill()
        if l.focus:                          # a ring: in focus now
            cr.arc(r.x, r.y, rad, 0, 2 * math.pi)
            cr.set_line_width(1.5)
            cr.stroke()
        if r.key == self.selected:
            cr.arc(r.x, r.y, rad + 4, 0, 2 * math.pi)
            cr.set_source_rgba(*FG[:3], 0.9 * a)
            cr.set_line_width(1.5)
            cr.stroke()
        lay = self._pango(core.plain(l.title), 13, bold=r.key == self.selected, width=LABEL_W)
        th = lay.get_pixel_size()[1]
        hot = id(r) in lit
        cr.set_source_rgba(*(FG[:3] if hot else TEXT[:3]), a)
        cr.move_to(r.x + FOCUS_R + 10, r.y - th / 2)
        PangoCairo.show_layout(cr, lay)

    def _box(self, cr, w, h, r: Row | None, today) -> None:
        """The hover box: hairline border, near-opaque fill, no shadow; right of the lesson's
        name, or left of its node near the edge (Gemini's spec, moved past the name: placed
        beside the node it hid the name it describes)."""
        if r is None:
            return
        l = r.lesson
        tag = f"{l.branch.upper()} · {ago(l, today)}" + (" · FOCUS" if l.focus else "")
        parts = [f"<b>{escape(core.plain(l.title))}</b>",
                 f"<span size='smaller' foreground='{hexrgb(TEXT_DIM)}'>{escape(tag)}</span>"]
        for b in l.bullets[:BOX_BULLETS]:
            parts.append("• " + escape(short(b)))
        if not l.bullets:
            parts.append(f"<span foreground='{hexrgb(TEXT_DIM)}'>no points yet</span>")
        lay = self._pango("\n".join(parts), 12, markup=True)
        lay.set_width(int((BOX_W - 2 * BOX_PAD) * Pango.SCALE))
        lay.set_wrap(Pango.WrapMode.WORD_CHAR)
        lay.set_ellipsize(Pango.EllipsizeMode.NONE)
        lay.set_spacing(int(3 * Pango.SCALE))
        tw, th = lay.get_pixel_size()
        bw, bh = tw + 2 * BOX_PAD, th + 2 * BOX_PAD
        sx, sy = self._screen(r.x, r.y)
        end, _ = self._screen(r.x + FOCUS_R + 10 + r.w, r.y)
        x = end + BOX_GAP                    # after the name, so it never covers it
        if x + bw > w - 8:
            x = sx - FOCUS_R * self.z - BOX_GAP - bw
        x = max(8, x)
        y = max(8, min(h - bh - 8, sy - bh / 2))
        cr.new_sub_path()
        rr = 6
        cr.arc(x + bw - rr, y + rr, rr, -math.pi / 2, 0)
        cr.arc(x + bw - rr, y + bh - rr, rr, 0, math.pi / 2)
        cr.arc(x + rr, y + bh - rr, rr, math.pi / 2, math.pi)
        cr.arc(x + rr, y + rr, rr, math.pi, 3 * math.pi / 2)
        cr.close_path()
        cr.set_source_rgba(*BG[:3], 0.94)
        cr.fill_preserve()
        cr.set_source_rgba(*FG[:3], 0.28)
        cr.set_line_width(1.0)
        cr.stroke()
        cr.set_source_rgba(*TEXT[:3], 1.0)
        cr.move_to(x + BOX_PAD, y + BOX_PAD)
        PangoCairo.show_layout(cr, lay)


# --------------------------------------------------------------------------- #
# the page                                                                     #
# --------------------------------------------------------------------------- #
def _label(text="", css="", wrap=False, xalign=0.0) -> Gtk.Label:
    w = Gtk.Label(label=text, xalign=xalign)
    for c in css.split():
        w.add_css_class(c)
    if wrap:
        w.set_wrap(True)
        w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    return w


class Seg(FocusBox):
    """A segment in the dashboard's dash-segs look: click, Enter or Space."""

    def __init__(self, text: str, tip: str, on_click):
        super().__init__(css="dash-seg graph-seg")
        self.text = _label(text, "dash-label")
        self.append(self.text)
        self.set_tooltip_text(tip)
        self.set_cursor_from_name("pointer")
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: on_click())
        self.add_controller(click)
        activatable(self, on_click)

    def set_on(self, on: bool) -> None:
        for w, css in ((self, "on"), (self.text, "hot")):
            (w.add_css_class if on else w.remove_css_class)(css)


def _link(text: str, tip: str, on_click) -> FocusBox:
    box = FocusBox(css="dash-link")
    box.append(_label(text, "dash-label"))
    box.set_tooltip_text(tip)
    box.set_cursor_from_name("pointer")
    click = Gtk.GestureClick()
    click.connect("released", lambda *_: on_click())
    box.add_controller(click)
    activatable(box, on_click)
    return box


class TreePage(Gtk.Box):
    def __init__(self, cfg: dict, open_uri, on_seen=None, on_lock=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add_css_class("dash-page")
        self.open_uri = open_uri
        self.on_seen = on_seen or (lambda: None)
        self.stale_days = cfg.get("lessons_stale_days", 30)
        self.lessons: list[core.Lesson] = []
        self.sig = None
        self._checked = 0.0
        self.focus = None
        self.selected = None

        # ---- header ----
        head = hbox(12, "dash-head")
        head.append(_label("LESSONS", "dash-section-title"))
        self.segs = {None: Seg("ALL", "Every branch", lambda: self.set_focus(None))}
        for b in core.BRANCHES:
            self.segs[b] = Seg(b.upper(), f"Put {b.capitalize()} in focus: the other branches dim",
                               lambda b=b: self.set_focus(None if self.focus == b else b))
        sbox = hbox(0, "dash-segs")
        for s in self.segs.values():
            sbox.append(s)
        head.append(sbox)
        self.meta = _label("", "hint")
        head.append(self.meta)
        head.append(Gtk.Box(hexpand=True))
        head.append(_link("+ ADD", "Write a new lesson (SUPER+SHIFT+N does it from anywhere)",
                          lambda: self.open_add()))
        self.inbox = _link("INBOX", "Items waiting for review: accept or reject each",
                           self._open_inbox)
        head.append(self.inbox)
        head.append(_link("FIT", "Fit the whole tree in view", lambda: self.canvas.fit()))
        if on_lock is not None:          # behind lessons_gate's password
            head.append(_link("LOCK", "Lock this page now (it also locks when you leave it)",
                              on_lock))
        self.append(head)

        # ---- body: canvas | BRANCHES over SELECTED ----
        body = hbox(0)
        body.set_vexpand(True)
        left = vbox(8, "dash-left")
        left.set_hexpand(True)
        self.canvas = TreeCanvas(self.select, self.set_focus, self.open_lesson)
        left.append(self.canvas)
        left.append(_label("Hover a lesson for its points · click selects, double-click edits it · "
                           "drag to pan, scroll to zoom · ↑ ↓ Enter from the keyboard", "hint"))
        self.left = Gtk.Stack(hexpand=True, vexpand=True)
        self.left.add_named(left, "tree")
        body.append(self.left)
        self.form = None                 # lessons_form.LessonForm, built on first use
        self.show_inbox = False
        self.confirm_trash = None        # the lesson whose Delete is waiting for a yes
        self.confirm_reject = None       # the inbox item whose Reject is waiting for a yes
        self._focus_confirm = False      # focus the strip's yes once, when it is first asked

        side = vbox(10, "dash-right graph-side")
        side.set_size_request(SIDE_WIDTH, -1)
        side.append(_label("BRANCHES", "dash-section-title"))
        self.branch_rows = {}
        for b in core.BRANCHES:
            row = FocusBox(spacing=10, css="dash-link")
            dot = _label()
            dot.set_markup(f"<span foreground='{hexrgb(colour(b))}'>●</span>")
            row.append(dot)
            name = _label(b.capitalize(), "dash-label")
            name.set_hexpand(True)
            row.append(name)
            stat = _label("", "hint", xalign=1.0)
            row.append(stat)
            row.set_cursor_from_name("pointer")
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, b=b: self.set_focus(None if self.focus == b else b))
            row.add_controller(click)
            activatable(row, lambda b=b: self.set_focus(None if self.focus == b else b))
            side.append(row)
            self.branch_rows[b] = (row, name, stat)
        details = vbox(10, "graph-details")
        details.append(_label("SELECTED", "dash-section-title"))
        self.preview = vbox(10)
        ps = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        ps.set_overlay_scrolling(False)
        ps.set_child(self.preview)
        details.append(ps)
        details.set_vexpand(True)
        side.append(details)
        frame = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                   vscrollbar_policy=Gtk.PolicyType.NEVER,
                                   propagate_natural_width=False)
        frame.set_child(side)
        frame.set_size_request(SIDE_WIDTH + 28, -1)
        frame.set_hexpand(False)
        body.append(frame)
        self.append(body)
        self.segs[None].set_on(True)

    # -- schedule ---------------------------------------------------------------- #
    def apply_config(self, cfg: dict) -> None:
        days = cfg.get("lessons_stale_days", 30)
        if days != self.stale_days:
            self.stale_days = days
            self.tick(force=True)

    def tick(self, force=False) -> None:
        """From dashboard._render, once a second while the page shows: re-read the folder when
        a lesson file or the seen store changed (checked every CHECK_EVERY s)."""
        try:
            now = time.monotonic()
            if not force and now - self._checked < CHECK_EVERY:
                return
            self._checked = now
            sig = signature(core.lessons_dir())
            if sig == self.sig and not force:
                return
            self.sig = sig
            self.lessons = core.scan()
            self.canvas.set_lessons(self.lessons, self.stale_days)
            self._fill()
            import sys
            lf = sys.modules.get("lessons_form")
            if lf is not None and lf.DRAFT is not None:
                draft, lf.DRAFT = lf.DRAFT, None
                self._ensure_form().restore(draft)
                self._show_form()
        except Exception:
            traceback.print_exc()

    def _fill(self) -> None:
        today = date.today()
        n = len(self.lessons)
        focus = sum(l.focus for l in self.lessons)
        stale = sum(not fresh(l, self.stale_days, today) for l in self.lessons)
        bits = [f"{n} lesson{'s' if n != 1 else ''}"]
        if focus:
            bits.append(f"{focus} in focus")
        if stale:
            bits.append(f"{stale} stale")
        self.meta.set_text(" · ".join(bits))
        k = core.inbox_count()
        self.inbox.get_first_child().set_text(f"INBOX {k}")
        self.inbox.set_visible(k > 0)
        for b, (row, _name, stat) in self.branch_rows.items():
            mine = [l for l in self.lessons if l.branch == b]
            if mine:
                share = sum(fresh(l, self.stale_days, today) for l in mine) / len(mine)
                f = sum(l.focus for l in mine)
                stat.set_text(f"{len(mine)}" + (f" · {f} focus" if f else "") + f" · {share:.0%} fresh")
            else:
                stat.set_text("empty")
            row.set_tooltip_text(f"Fresh = marked seen within {self.stale_days} days (a lesson "
                                 "never marked counts from when its file was written). "
                                 "Click to put this branch in focus")
        self._show()

    # -- actions ------------------------------------------------------------------ #
    def set_focus(self, branch) -> None:
        self.focus = branch
        for k, s in self.segs.items():
            s.set_on(k == branch)
        for b, (row, name, _stat) in self.branch_rows.items():
            (name.add_css_class if b == branch else name.remove_css_class)("hot")
        self.canvas.set_focus(branch)
        sel = self.canvas.by_key.get(self.selected)
        if branch and sel is not None and sel.branch != branch:
            self.select(None)

    def select(self, key) -> None:
        if key is not None:
            self.show_inbox = False
        if key != self.selected:
            self.confirm_trash = None
        self.selected = key
        self.canvas.select(key)
        self._show()

    def _lesson(self, key):
        r = self.canvas.by_key.get(key)
        return r.lesson if r is not None and r.kind == "lesson" else None

    def open_lesson(self, l: core.Lesson) -> None:
        """Double-click / Enter on the canvas: edit it in the form."""
        self.open_edit(l)

    def _open_inbox(self) -> None:
        self.show_inbox = True
        self.confirm_trash = None
        self.confirm_reject = None
        self.select(None)

    # -- the form ------------------------------------------------------------------ #
    def _ensure_form(self):
        if self.form is None:
            import lessons_form
            self.form = lessons_form.LessonForm(self._form_done, self._form_close,
                                                allow_unsure=False)
            holder = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            holder.set_overlay_scrolling(False)
            self.form.set_size_request(FORM_WIDTH, -1)
            self.form.set_halign(Gtk.Align.CENTER)
            self.form.set_vexpand(True)
            self.form.set_margin_top(8)
            holder.set_child(self.form)
            self.left.add_named(holder, "form")
        return self.form

    def _show_form(self) -> None:
        self.left.set_visible_child_name("form")
        self.form.focus_first()

    def _form_busy(self) -> bool:
        """The form is open with unsaved text: loading something else into it would drop that
        text, so + ADD, Accept and Edit wait until it is saved or cancelled."""
        if (self.form is not None and self.left.get_visible_child_name() == "form"
                and self.form.dirty()):
            self.form._say("Not saved yet: save or cancel this one first.", warn=True)
            return True
        return False

    def open_add(self, inbox_item=None) -> None:
        if self._form_busy():
            return
        self._ensure_form().load(branch=self.focus, inbox_item=inbox_item)
        self._show_form()

    def open_edit(self, l: core.Lesson) -> None:
        if self._form_busy():
            return
        try:
            fields = core.edit_fields(l.path)
        except OSError:
            traceback.print_exc()
            self.tick(force=True)
            return
        self._ensure_form().load(fields, path=l.path)
        self._show_form()

    def _form_close(self) -> None:
        self.canvas.grab_focus()             # focus off the form before it hides
        self.left.set_visible_child_name("tree")

    def _form_done(self, msg: str, path) -> None:
        from_inbox = self.form.inbox_item is not None
        self._form_close()
        self.show_inbox = False
        self.tick(force=True)
        self.flash(msg)
        self.on_seen()                             # Overview's line / INBOX n follow
        if from_inbox and core.inbox_count():      # more to review: back to the list
            self._open_inbox()
            return
        if path is not None:
            key = next((k for k, r in self.canvas.by_key.items()
                        if r.lesson is not None and r.lesson.path == path), None)
            if key is not None:
                self.canvas.reveal(key)
                self.select(key)

    def flash(self, msg: str) -> None:
        """A short note in the header after a save (until the next folder change)."""
        self.meta.set_text(msg)

    def _trash(self, l: core.Lesson) -> None:
        try:
            core.trash_lesson(l.path)
        except Exception:
            traceback.print_exc()
            return
        self.confirm_trash = None
        self.canvas.grab_focus()
        self.select(None)
        self.tick(force=True)
        self.flash(f"Moved “{core.plain(l.title)}” to lessons/.trash")

    def _uri(self, path) -> None:
        try:
            self.open_uri("obsidian://open?path=" + urllib.parse.quote(str(path)))
        except Exception:
            traceback.print_exc()

    def _mark_seen(self, l: core.Lesson) -> None:
        try:
            core.mark_seen(l.id)
        except Exception:
            traceback.print_exc()
            return
        self.on_seen()
        self.tick(force=True)

    def _show(self) -> None:
        """SELECTED: the lesson in full (points, details, source), Edit, Mark seen, Open in
        Obsidian, Delete; or the inbox list while INBOX is open."""
        box = self.preview
        focus_was = self.get_root().get_focus() if self.get_root() else None
        inside = focus_was is not None and focus_was.is_ancestor(box)
        if inside:
            self.canvas.grab_focus()         # never remove a focused widget (dashboard rule)
        while (c := box.get_first_child()) is not None:
            box.remove(c)
        if self.show_inbox:
            self._show_inbox(box, inside)
            return
        l = self._lesson(self.selected)
        if l is None:
            if not self.lessons:
                text = ("No lessons yet.\n\n+ ADD (top right) writes one here: a branch, a "
                        "title, the main points, and longer details if you want them.\n\n"
                        "SUPER+SHIFT+N opens the same form from anywhere, without this page.")
            else:
                text = "Click a lesson to see it here. Hover one for a quick look."
            box.append(_label(text, "hint", wrap=True))
            return
        today = date.today()
        box.append(_label(core.plain(l.title), "graph-title hot", wrap=True))
        meta = [l.branch.capitalize()] + ([l.group] if l.group else []) + [ago(l, today)]
        if l.focus:
            meta.append("in focus")
        if not fresh(l, self.stale_days, today):
            meta.append("stale")
        box.append(_label(" · ".join(meta), "hint", wrap=True))
        bullets = vbox(6, "graph-preview-box")
        for b in l.bullets:
            bullets.append(_label("• " + core.plain(b), "dash-item", wrap=True))
        if not l.bullets:
            bullets.append(_label("No points yet: Edit adds them.", "hint", wrap=True))
        box.append(bullets)
        if l.details:
            box.append(_label("DETAILS", "field-label"))
            det = _label(l.details, "dash-item", wrap=True)
            det.set_selectable(True)               # to copy a passage
            box.append(det)
        if l.source:
            box.append(_label("Source: " + core.plain(l.source), "hint", wrap=True))
        rel = [r.capitalize() for r in l.related if r != l.branch]
        if rel:
            box.append(_label("Also belongs to: " + ", ".join(rel), "hint", wrap=True))
        if self.confirm_trash == l.path:
            strip = vbox(8)
            strip.append(_label(f"Move “{core.plain(l.title)}” to lessons/.trash? It leaves the "
                                "tree; the file is kept there.", "dash-item", wrap=True))
            row = hbox(8)
            row.append(btn("Keep it", "graph-chip", on_click=self._trash_cancel))
            yes = btn("Delete", "graph-chip", on_click=lambda: self._trash(l))
            yes.add_css_class("primary")
            row.append(yes)
            strip.append(row)
            box.append(strip)
            if self._take_confirm_focus(inside):
                yes.grab_focus()                   # Enter goes ahead (confirm-card rule)
            return
        acts = hbox(8)
        acts.append(btn("Edit", "graph-chip", on_click=lambda: self.open_edit(l),
                        tooltip="Change the title, points, details, branch or focus"))
        seen_today = l.seen == today
        mark = btn("Seen today ✓" if seen_today else "Mark seen", "graph-chip",
                   on_click=lambda: self._mark_seen(l),
                   tooltip="Mark that you looked at this lesson today (the dashboard's own "
                           "store, not the vault). Stale lessons fade until you do")
        mark.set_sensitive(not seen_today)
        acts.append(mark)
        box.append(acts)
        more = hbox(8)
        more.append(btn("Open in Obsidian", "graph-chip", on_click=lambda: self._uri(l.path)))
        more.append(btn("Delete", "graph-chip", on_click=lambda: self._trash_ask(l),
                        tooltip="Move it to lessons/.trash (asks first)"))
        box.append(more)
        if inside:
            acts.get_first_child().grab_focus()

    def _trash_ask(self, l: core.Lesson) -> None:
        self.confirm_trash = l.path
        self._focus_confirm = True
        self._show()

    def _trash_cancel(self) -> None:
        self.confirm_trash = None
        self.canvas.grab_focus()
        self._show()

    def _take_confirm_focus(self, inside: bool) -> bool:
        """Focus a confirm strip's yes only when it was just asked for, or when focus was
        already in this panel. A rebuild from tick() (a file changed) must never pull focus
        out of the open form: the next Enter typed there would press Delete / Reject."""
        want, self._focus_confirm = self._focus_confirm or inside, False
        return want

    def _show_inbox(self, box, inside: bool = False) -> None:
        items = core.inbox_items()
        head = hbox(8)
        head.append(_label("INBOX", "field-label"))
        head.append(Gtk.Box(hexpand=True))
        head.append(_link("CLOSE", "Back to the selected lesson", self._close_inbox))
        box.append(head)
        if not items:
            box.append(_label("Nothing waiting for review.", "hint", wrap=True))
        else:
            box.append(_label(f"{len(items)} waiting. Accept the ones worth keeping (you pick "
                              "the branch), reject the rest.", "hint", wrap=True))
        for it in items:
            item = vbox(4, "graph-preview-box")
            item.append(_label(core.plain(it.text), "dash-item", wrap=True))
            bits = [it.stamp] if it.stamp else []
            if it.points:
                bits.append(f"{len(it.points)} point{'s' if len(it.points) != 1 else ''}")
            if it.details:
                bits.append("details")
            if bits:
                item.append(_label(" · ".join(bits), "hint", wrap=True))
            for p in it.points:
                item.append(_label("• " + core.plain(p), "dash-item", wrap=True))
            if it.details:
                det = _label(it.details, "hint", wrap=True)
                det.set_selectable(True)
                item.append(det)
            row = hbox(8)
            if self.confirm_reject is not None and self.confirm_reject.raw == it.raw:
                item.append(_label("Reject it? It leaves the inbox (a copy is kept in "
                                   "lessons/.trash/inbox-rejected.md).", "dash-item", wrap=True))
                row.append(btn("Keep it", "graph-chip", on_click=self._reject_cancel))
                yes = btn("Reject", "graph-chip", on_click=lambda it=it: self._reject(it))
                yes.add_css_class("primary")
                row.append(yes)
                item.append(row)
                box.append(item)
                if self._take_confirm_focus(inside):
                    yes.grab_focus()               # Enter goes ahead (confirm-card rule)
                continue
            row.append(btn("Accept", "graph-chip", on_click=lambda it=it: self.open_add(it),
                           tooltip="Keep it as a lesson: the form opens to pick its branch and "
                                   "tidy it; it leaves the inbox once saved"))
            row.append(btn("Reject", "graph-chip", on_click=lambda it=it: self._reject_ask(it),
                           tooltip="Not a lesson: take it out of the inbox (asks first)"))
            item.append(row)
            box.append(item)
        box.append(_link("Open inbox.md", "The inbox file in Obsidian",
                         lambda: self._uri(core.inbox_path())))

    def _reject_ask(self, it) -> None:
        self.confirm_reject = it
        self._focus_confirm = True
        self._show()

    def _reject_cancel(self) -> None:
        self.confirm_reject = None
        self.canvas.grab_focus()
        self._show()

    def _reject(self, it) -> None:
        self.confirm_reject = None
        self.canvas.grab_focus()                   # off the strip before it is rebuilt
        try:
            core.reject_inbox_item(it)
        except Exception:
            traceback.print_exc()
        self.tick(force=True)
        self.flash(f"Rejected “{core.plain(it.text)}”")
        self.on_seen()                             # Overview's INBOX n follows
        self._show()

    def _close_inbox(self) -> None:
        self.canvas.grab_focus()
        self.show_inbox = False
        self.confirm_reject = None
        self._show()

    def release(self) -> None:
        if (self.form is not None and self.left.get_visible_child_name() == "form"
                and self.form.dirty()):
            import lessons_form
            lessons_form.DRAFT = self.form.state()     # memory only; see lessons_form.DRAFT
        self.canvas.detach()
