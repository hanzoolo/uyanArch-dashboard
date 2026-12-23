"""The dashboard's Note graph page: the Obsidian vault as a graph, with link health beside it.

Read-only. It draws what notegraph_core.scan() finds; opening a note hands it to Obsidian
(obsidian://open, run through Hyprland so Obsidian is never this process's child).

Staying cheap, like the rest of the dashboard:

* Built on the page's first visit. ``tick()`` is only called while this page is on screen.
* Every 5 s it takes the vault's signature (about 50 stats, under 1 ms). Only when that changes
  does a worker thread read the notes and lay them out; the result is applied on the main loop.
* No running simulation: the layout is computed once per change, and the nodes ease to their new
  places (charts.Tween), so the page costs nothing at rest.
* No colour literals here or in the page's CSS: the palette is stats_view's, which the theme
  engine recolours, and list selection is GTK's own (themed) navigation-sidebar style.
"""
from __future__ import annotations

import dataclasses
import math
import os
import resource
import sys
import threading
import time
import traceback
import zlib

import gi

gi.require_version("Gtk", "4.0")
gi.require_foreign("cairo")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

import charts  # noqa: E402
import notegraph_core as core  # noqa: E402
import notegraph_paint as paint  # noqa: E402
from charts import FG, Swatch, _fs  # noqa: E402
from gui import btn, hbox, vbox  # noqa: E402
from stats_view import AMBER, BLUE, GREEN, RED, TEXT, TEXT_DIM, _text  # noqa: E402

SIGNATURE_EVERY = 5                    # seconds between vault signature checks while shown
SIDE_WIDTH = 400
LIST_HEIGHT = 380                      # NOTES gets this much of the right column; SELECTED the rest
PREVIEW_LINES = 40
FADE_MS = 150                          # hover / selection highlight fade
ZOOM_EASE = 0.25                       # share of the way to the target zoom per frame
FIT_EASE = 0.08                        # camera: share of the way to the bounds of the notes per frame
DRAG_ALPHA = 0.3                       # how warm the simulation stays while a note is held
BLOOM_ALPHA, CHANGE_ALPHA, RESCAN_ALPHA = 1.0, 0.6, 0.15
MAX_FPS = 60                           # redraw cap while moving (physics keeps to the clock); 60 =
                                       # no real cap. Each motion logs its real rate (_end_episode)
RIPPLE_US = 1_000_000                  # a change / select ripple: one ring over 1 s
RIPPLE_MAX = 8                         # rings at once (a big edit batch shows the newest 8)
def _mix(a: tuple, b: tuple) -> tuple:
    """Halfway between two palette colours: new folder colours stay derived from the look."""
    return tuple((x + y) / 2 for x, y in zip(a[:3], b[:3]))


# Pin a colour to a top-level vault folder here (e.g. "projects": AMBER); others get spares.
FOLDER_COLOURS = {"claude · plans": TEXT_DIM, "arch-linux · map": _mix(BLUE, TEXT)}
FOLDER_SPARE = (_mix(GREEN, AMBER), _mix(GREEN, RED), _mix(BLUE, TEXT), _mix(AMBER, TEXT))
DIM = 0.16                             # alpha of what is not picked out
LABEL_TOP = 6                          # names off: the most-linked notes keep a label at rest
NAME_DIM = 0.35                        # names on: an unlit note's name while another is picked out
NAME_CROWDED = 0.5                     # a name with no free slot: still drawn, but quieter
def folder_colour(folder: str) -> tuple:
    """A folder's colour: named above, else a stable spare picked by its name (vault root: TEXT)."""
    if folder in FOLDER_COLOURS:
        return FOLDER_COLOURS[folder]
    return FOLDER_SPARE[zlib.crc32(folder.encode()) % len(FOLDER_SPARE)] if folder else TEXT


def hexrgb(c: tuple) -> str:
    return "#%02x%02x%02x" % tuple(round(v * 255) for v in c[:3])


def ago(seconds: float) -> str:
    s = max(0, seconds)
    for unit, size in (("mo", 30 * 86400), ("wk", 7 * 86400), ("d", 86400), ("h", 3600), ("min", 60)):
        if s >= size:
            return f"{int(s // size)} {unit} ago"
    return "just now"


def label(s="", css=None, wrap=False, ellipsize=None, xalign=0.0, selectable=False) -> Gtk.Label:
    w = Gtk.Label(label=s, xalign=xalign, wrap=wrap, selectable=selectable)
    if wrap:
        w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if ellipsize:
        w.set_ellipsize(ellipsize)
    for c in (css or "").split():
        w.add_css_class(c)
    return w


def red(s: str) -> str:
    return f"<span foreground='{hexrgb(RED)}'>{GLib.markup_escape_text(s)}</span>"


# --------------------------------------------------------------------------- #
# the graph                                                                    #
# --------------------------------------------------------------------------- #
class NoteGraph(Gtk.DrawingArea):
    """Nodes sized by backlinks and coloured by top-level folder. A GREEN ring = edited recently,
    faded = stale, a small RED dot = has broken links. Hover or select picks a note and its
    neighbours out. A click selects, a double-click opens in Obsidian, the wheel zooms.

    Motion, like Obsidian's (notegraph_core.Sim): the graph blooms out when first shown and
    settles live after any change; dragging a note pins it under the pointer while its links pull
    the rest along; dragging empty space pans. Hover highlights fade, zoom eases towards the
    pointer. All of it runs from ONE frame callback that exists only while something moves, and
    with animations off (the dashboard's preference or GTK's) everything jumps instead."""

    def __init__(self, on_select, on_open):
        super().__init__(hexpand=True, vexpand=True)
        self.on_select, self.on_open = on_select, on_open
        self.graph: core.Graph | None = None
        self.sim: core.Sim | None = None
        self.cur: dict = {}              # path -> (x, y) in layout units: what is drawn
        self.edges: list = []
        self.box = None                  # camera: the layout-unit rectangle the view fits
        self._fitting = False            # camera follows the nodes' bounds (after a change)
        self._bloom = False              # camera holds still while a bloom spreads out
        self.hover = self.selected = None
        self.marked: set | None = None   # a filter's notes; None = no filter
        self.recent: set = set()
        self.stale: set = set()
        self.zoom = self.zoom_target = 1.0
        self.pan = [0.0, 0.0]
        self._anchor = None              # (mx, my, wx, wy): the point the zoom keeps under the pointer
        self._pointer = (0.0, 0.0)
        self._state = self._prev_state = (None, None)   # (focus, lit) now / before the fade
        self._fade = 1.0
        self._drag_node = None
        self._drag_from = None
        self._tick = None
        self._last_frame = None
        self._last_draw = 0
        self.frames = 0                  # frame callbacks run (tests count them)
        self.style = paint.Style()       # neon or soft, from the look (read once, like the CSS)
        self.sprites = paint.Sprites(self.style)
        self.labels = paint.LabelCache(self.style)
        self._backdrop = None            # ((w, h, scale), surface)
        self.ripples: dict = {}          # path -> start (frame clock, µs)
        self._ep = None                  # the motion being measured (see _end_episode)
        self.all_names = True            # every note's name (the "names" toggle); off = top + picked
        self._slots: dict = {}           # path -> the label slot it used last frame (no jumping)
        self._fit = None                 # (cx, cy, scale) from the last draw, for hit tests
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))
        self.set_has_tooltip(True)
        self._tip_id = self.connect("query-tooltip", self._tooltip)
        self._controllers = []

        click = Gtk.GestureClick()
        click.connect("pressed", self._pressed)
        click.connect("released", self._released)
        self.add_controller(click)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", self._drag_end)
        self.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self._set_hover(None))
        self.add_controller(motion)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._scroll)
        self.add_controller(scroll)
        self._controllers = [click, drag, motion, scroll]

    def detach(self) -> None:
        """Let go of everything GTK holds that points back here (controllers, the tooltip handler,
        the draw function). GTK4 frees controllers only when the widget is finalized, and these
        closures kept it from ever being finalized: the page leaked on every release."""
        self._stop()
        for c in self._controllers:
            self.remove_controller(c)
        self._controllers = []
        self.disconnect(self._tip_id)
        self.set_draw_func(_no_draw)

    # -- what to show --------------------------------------------------------- #
    def animating(self) -> bool:
        return charts.ANIMATE and self.get_settings().props.gtk_enable_animations

    def show_notes(self, graph: core.Graph, paths: list[str], target: dict | None = None,
                   alpha: float = 0.3, bloom: bool = False) -> None:
        """Show these notes. Animated: a Sim starts from what is on screen now (a bloom starts
        from a small knot in the middle) at this ``alpha`` and settles live; ``target`` (a
        computed layout, if there is one) frames the camera for a bloom. Not animated: jump to
        ``target``, or to a layout computed here."""
        self.graph = graph
        sub = graph.subgraph(paths)
        self.edges = sub.edges()
        if not self.animating() or len(paths) > core.LIVE_MAX:     # big vault: no live physics
            self._stop()
            self.sim = None
            pos = target if target is not None else core.layout(
                sub, iterations=None if len(paths) > core.LIVE_MAX else 120)
            self.cur = {p: pos[p] for p in paths if p in pos}
            self.box = _bounds(self.cur)
            self._fitting = self._bloom = False
            self.queue_draw()
            return
        self.sim = core.Sim(sub, {} if bloom else dict(self.cur), alpha=alpha,
                            spread=0.05 if bloom else 1.0)
        if self._drag_node in self.sim.index:       # a rescan mid-drag keeps the note in hand
            self.sim.pin(self._drag_node, self.cur[self._drag_node])
            self.sim.alpha_target = DRAG_ALPHA
        self.cur = self.sim.positions()
        self._bloom = bloom and target is not None
        if self._bloom:
            self.box = _bounds({p: target[p] for p in paths if p in target})
        elif self.box is None:
            self.box = _bounds(self.cur)
        self._fitting = not self._bloom
        if self.hover not in self.cur:
            self.hover = None
        self._kick()

    def fit(self) -> None:
        self.zoom = self.zoom_target = 1.0
        self.pan = [0.0, 0.0]
        self._anchor = None
        if self.cur:
            if self.animating():
                self._fitting = True
            else:
                self.box = _bounds(self.cur)
        self._kick()

    def ripple(self, paths) -> None:
        """One expanding ring on each of these notes (a change the rescan found, a selection)."""
        if not self.animating():
            return
        clock = self.get_frame_clock()
        now = clock.get_frame_time() if clock else GLib.get_monotonic_time()
        for p in list(paths)[:RIPPLE_MAX]:
            if p in self.cur:
                self.ripples[p] = now
        while len(self.ripples) > RIPPLE_MAX:
            self.ripples.pop(min(self.ripples, key=self.ripples.get))
        if self.ripples:
            self._kick()

    def freeze(self) -> None:
        """The page was left: finish any motion at once, so nothing runs unseen."""
        if self.sim and self._drag_node:
            self.sim.unpin(self._drag_node)
            self.sim.alpha_target = 0.0
            self._drag_node = self._drag_from = None
        if self.sim and not self.sim.settled:
            self.sim.run(400)
            self.cur = self.sim.positions()
        if self.cur and (self._fitting or self._bloom):
            self.box = _bounds(self.cur)
        self._fitting = self._bloom = False
        self._fade = 1.0
        self.ripples.clear()
        if self.zoom != self.zoom_target:
            self._zoom_to(self.zoom_target)
        self._stop()
        self.queue_draw()

    # -- the one frame callback ---------------------------------------------- #
    def _kick(self) -> None:
        if not self.animating():
            self.queue_draw()
        elif self._tick is None:
            self._last_frame = None
            self._ep = {"t0": time.monotonic(), "cpu0": _cpu(), "frames": 0, "draws": 0,
                        "draw_s": 0.0, "max_s": 0.0}
            self._tick = self.add_tick_callback(self._frame)

    def _stop(self) -> None:
        if self._tick is not None:
            self.remove_tick_callback(self._tick)
            self._tick = None
            self._end_episode()

    def _end_episode(self) -> None:
        """One line per motion in ~/.cache/taskbar/dashboard.log (this process's stderr): how
        it really ran on this desktop. Short ones (a hover fade) are not worth a line."""
        ep, self._ep = self._ep, None
        if not ep or ep["frames"] < 20:
            return
        dur = max(time.monotonic() - ep["t0"], 1e-3)
        draws = max(ep["draws"], 1)
        print(f"notegraph motion: {dur:.1f} s, {ep['draws'] / dur:.0f} fps "
              f"({ep['frames']} frame callbacks), draw {ep['draw_s'] / draws * 1000:.1f} ms avg / "
              f"{ep['max_s'] * 1000:.1f} max, {100 * (_cpu() - ep['cpu0']) / dur:.0f} % of a core",
              file=sys.stderr, flush=True)

    def _frame(self, _widget, clock) -> bool:
        try:
            self.frames += 1
            if self._ep:
                self._ep["frames"] += 1
            now = clock.get_frame_time()
            dt = 16.7 if self._last_frame is None else (now - self._last_frame) / 1000
            self._last_frame = now
            moving = False
            if self.sim and not self.sim.settled:
                for _ in range(max(1, min(3, round(dt / 16.7)))):   # same speed at a lower frame rate
                    self.sim.step()
                self.cur = self.sim.positions()
                moving = True
                if self._bloom and self.sim.alpha < 0.08:     # spread out: the camera may adjust
                    self._bloom, self._fitting = False, True
            if self._fitting and self.cur:
                goal = _bounds(self.cur)
                box = tuple(b + (g - b) * FIT_EASE for b, g in zip(self.box, goal))
                size = max(goal[2] - goal[0], goal[3] - goal[1], 1e-6)
                if max(abs(g - b) for b, g in zip(box, goal)) < size * 1e-3 and not moving:
                    box, self._fitting = goal, False
                self.box = box
                moving = True
            if self._fade < 1.0:
                self._fade = min(1.0, self._fade + dt / FADE_MS)
                moving = True
            if self.ripples:
                self.ripples = {p: t0 for p, t0 in self.ripples.items()
                                if now - t0 < RIPPLE_US and p in self.cur}
                moving = moving or bool(self.ripples)
            if self.zoom != self.zoom_target:
                z = self.zoom + (self.zoom_target - self.zoom) * ZOOM_EASE
                if abs(z - self.zoom_target) < self.zoom_target * 1e-3:
                    z = self.zoom_target
                self._zoom_to(z)
                moving = True
            if not moving or now - self._last_draw >= 1e6 / MAX_FPS - 2000:
                self._last_draw = now
                self.queue_draw()        # capped: each redraw repaints in software
            if moving:
                return GLib.SOURCE_CONTINUE
        except Exception:
            traceback.print_exc()
        self._tick = None
        self._end_episode()
        return GLib.SOURCE_REMOVE

    # -- geometry ------------------------------------------------------------ #
    def _transform(self, w, h):
        x0, y0, x1, y1 = self.box or (-1.0, -1.0, 1.0, 1.0)
        bw, bh = max(x1 - x0, 1e-3), max(y1 - y0, 1e-3)
        m, top, bottom = 48, 36, 64      # the bottom keeps clear of the key and the zoom buttons
        base = 1.0 if len(self.cur) == 1 else min((w - 2 * m) / bw, (h - top - bottom) / bh)
        scale = base * self.zoom
        cx = w / 2 + self.pan[0] - (x0 + x1) / 2 * scale
        cy = top + (h - top - bottom) / 2 + self.pan[1] - (y0 + y1) / 2 * scale
        return cx, cy, scale

    def _screen(self, p):
        cx, cy, s = self._fit
        x, y = self.cur[p]
        return cx + x * s, cy + y * s

    def _world(self, x, y):
        cx, cy, s = self._fit
        return (x - cx) / s, (y - cy) / s

    def _zoom_to(self, z: float) -> None:
        """Set the zoom, keeping the anchored world point under the pointer (pan follows)."""
        self.zoom = z
        if self._anchor:
            mx, my, wx, wy = self._anchor
            cx, cy, s = self._transform(self.get_width(), self.get_height())
            # cx, cy include the current pan: take it out, then choose the pan that puts
            # (wx, wy) at (mx, my) at the new scale
            self.pan = [mx - (cx - self.pan[0] + wx * s), my - (cy - self.pan[1] + wy * s)]
        if z == self.zoom_target:
            self._anchor = None

    def radius(self, p) -> float:
        k = max(0.8, min(1.6, math.sqrt(self.zoom)))
        return (3.5 + 2.2 * math.sqrt(len(self.graph.notes[p].inbound))) * k

    def node_at(self, x, y):
        if not self._fit or not self.graph:
            return None
        best, bd = None, None
        for p in self.cur:
            sx, sy = self._screen(p)
            d = math.hypot(sx - x, sy - y)
            if d <= self.radius(p) + 5 and (bd is None or d < bd):
                best, bd = p, d
        return best

    # -- input --------------------------------------------------------------- #
    def _pressed(self, gesture, n_press, x, y):
        if n_press == 2:
            p = self.node_at(x, y)
            if p:
                self.on_open(p)

    def _released(self, gesture, n_press, x, y):
        """Select on release, not press: pressing empty space to pan used to deselect the note
        first. GTK cancels the click once the pointer moves past the drag threshold, so a pan or
        a note drag never arrives here."""
        if n_press == 1:
            self.on_select(self.node_at(x, y))

    def _drag_begin(self, _g, x, y):
        p = self.node_at(x, y)
        if p and self.sim:               # pick the note up: the rest reacts while it is held
            self._drag_node, self._drag_from = p, (x, y)
            self._fitting = self._bloom = False          # the camera holds still under your hand
            self.sim.alpha_target = DRAG_ALPHA
            self.sim.reheat(DRAG_ALPHA)
            self.sim.pin(p, self.cur[p])
            self._kick()
        elif p:                          # no live physics (a big vault): the note moves on its own
            self._drag_node, self._drag_from = p, (x, y)
            self._fitting = self._bloom = False
        else:
            self._drag_node, self._drag_from = None, list(self.pan)

    def _drag_update(self, _g, dx, dy):
        if self._drag_node and self.sim and self._fit:
            x0, y0 = self._drag_from
            self.sim.pin(self._drag_node, self._world(x0 + dx, y0 + dy))
            self._kick()
        elif self._drag_node and self._fit and self._drag_node in self.cur:
            x0, y0 = self._drag_from     # still mode: just this note (its links follow)
            self.cur[self._drag_node] = self._world(x0 + dx, y0 + dy)
            self.queue_draw()
        elif self._drag_from is not None and self._drag_node is None:
            self.pan = [self._drag_from[0] + dx, self._drag_from[1] + dy]
            self.queue_draw()

    def _drag_end(self, _g, _dx, _dy):
        if self._drag_node and self.sim:
            self.sim.unpin(self._drag_node)
            self.sim.alpha_target = 0.0
            self._kick()
        self._drag_node = self._drag_from = None

    def _motion(self, _c, x, y):
        self._pointer = (x, y)
        if self._drag_node is None:
            self._set_hover(self.node_at(x, y))

    def _set_hover(self, p):
        if p != self.hover:
            self.hover = p
            self.set_cursor_from_name("pointer" if p else None)
            self.queue_draw()

    def _scroll(self, _c, _dx, dy):
        if not self._fit:
            return True
        target = max(0.3, min(6.0, self.zoom_target * (0.85 if dy > 0 else 1 / 0.85)))
        if target == self.zoom_target:
            return True
        mx, my = self._pointer
        self._anchor = (mx, my, *self._world(mx, my))
        self.zoom_target = target
        if self.animating():
            self._kick()
        else:
            self._zoom_to(target)
            self.queue_draw()
        return True

    def zoom_step(self, direction: int) -> None:
        """The canvas's − / + buttons: one wheel notch, eased, anchored at the centre."""
        if not self._fit:
            return
        w, h = self.get_width(), self.get_height()
        saved, self._pointer = self._pointer, (w / 2, h / 2)
        self._scroll(None, 0, 1 if direction < 0 else -1)
        self._pointer = saved

    def _tooltip(self, _w, x, y, _kbd, tooltip):
        p = self.node_at(x, y)
        if not p:
            return False
        n = self.graph.notes[p]
        tip = f"{p}\n{len(n.inbound)} backlinks · {len(n.out)} links out · edited {ago(time.time() - n.mtime)}"
        if n.broken:
            tip += f"\n{len(n.broken)} broken link{'s' if len(n.broken) > 1 else ''}"
        tooltip.set_text(tip + "\nclick: select · drag: move · double-click: open in Obsidian")
        return True

    # -- drawing ------------------------------------------------------------- #
    def _lit(self):
        focus = self.hover or self.selected
        focus = focus if focus in self.cur else None
        # what is picked out: the focused note's neighbourhood, else the filter's notes, else all
        return focus, (self.graph.neighbours(focus) if focus else self.marked)

    @staticmethod
    def _node_on(p, state) -> bool:
        return state[1] is None or p in state[1]

    @staticmethod
    def _edge_alpha(a, b, state) -> float:
        focus, lit = state
        on = focus in (a, b) if focus else (lit is None or (a in lit and b in lit))
        return (0.75 if focus else 0.28) if on else DIM * 0.5

    def draw(self, cr, w, h):
        t0 = time.perf_counter()
        try:
            self._draw(cr, w, h)
        finally:
            if self._ep:
                dt = time.perf_counter() - t0
                self._ep["draws"] += 1
                self._ep["draw_s"] += dt
                self._ep["max_s"] = max(self._ep["max_s"], dt)

    def _draw(self, cr, w, h):
        sf = self.get_scale_factor()
        if not self._backdrop or self._backdrop[0] != (w, h, sf):
            self._backdrop = ((w, h, sf), paint.backdrop(w, h, sf, self.style))
        paint.blit(cr, self._backdrop[1], 0, 0, w, h)
        if not self.graph or not self.cur:
            _text(cr, "No notes to show", w / 2, h / 2, _fs(13), TEXT_DIM, "center")
            return
        self._fit = self._transform(w, h)
        state = self._lit()
        if state != self._state:         # hover / selection / filter changed: fade to it
            self._prev_state, self._state = self._state, state
            if self.animating():
                self._fade = 0.0
                self._kick()
            else:
                self._fade = 1.0
        t = _ease(self._fade)
        old, new = self._prev_state, self._state
        notes = self.graph.notes
        focus = new[0]
        style = self.style

        def mix(a, b):
            return a + (b - a) * t

        # links: straight, one stroke each (one path of every line measured slower: 8 vs 5 ms).
        # Those touching the focused note glow in their two notes' colours, drawn after the rest.
        hot = []
        cr.set_line_width(1.0)
        for a, b in self.edges:
            if a not in self.cur or b not in self.cur:
                continue
            alpha = mix(self._edge_alpha(a, b, old), self._edge_alpha(a, b, new))
            pa, pb = self._screen(a), self._screen(b)
            if (new[0] in (a, b) and t >= 0.5) or (old[0] in (a, b) and t < 0.5):
                hot.append((pa, pb, folder_colour(notes[a].folder), folder_colour(notes[b].folder),
                            alpha))
                continue
            cr.set_source_rgb(*paint.over(style.bg, TEXT_DIM, alpha))     # opaque: see paint.over
            paint.line(cr, pa, pb)
            cr.stroke()
        # the neon glow under them waits for the motion to cool (see paint.glowing_link)
        glow = 1.0 if not self.sim or self.sim.settled else max(0.0, 1 - self.sim.alpha / 0.1)
        for pa, pb, ca, cb, alpha in hot:
            paint.glowing_link(cr, pa, pb, ca, cb, alpha, style, glow)

        top = set(sorted(self.cur, key=lambda p: -len(notes[p].inbound))[:LABEL_TOP])
        labels = []
        nodes = _Grid()
        clock = self.get_frame_clock()
        now = clock.get_frame_time() if clock else GLib.get_monotonic_time()
        for p in self.cur:
            n = notes[p]
            x, y = self._screen(p)
            r = self.radius(p)
            lit = mix(1.0 if self._node_on(p, old) else DIM, 1.0 if self._node_on(p, new) else DIM)
            col = folder_colour(n.folder)
            sprite, half = self.sprites.get(col, r, sf, GREEN if p in self.recent else None)
            paint.blit(cr, sprite, x - half, y - half, half * 2, half * 2,
                       lit * (0.45 if p in self.stale else 1.0))
            if n.broken:
                cr.set_source_rgba(*RED[:3], lit)
                cr.arc(x + r * 0.75, y - r * 0.75, 2.8, 0, 2 * math.pi)
                cr.fill()
            if p == self.selected:
                ring = r + (6 if p in self.recent else 3)
                if style.neon:
                    cr.set_source_rgba(*FG[:3], 0.25)
                    cr.set_line_width(4.0)
                    cr.arc(x, y, ring, 0, 2 * math.pi)
                    cr.stroke()
                cr.set_source_rgba(*FG[:3], 0.95)
                cr.set_line_width(1.6)
                cr.arc(x, y, ring, 0, 2 * math.pi)
                cr.stroke()
            t0 = self.ripples.get(p)
            if t0 is not None:
                k = min(1.0, max(0.0, (now - t0) / RIPPLE_US))
                rr, ra = r + 3 + 31 * _ease(k), (1 - k) * 0.8
                if style.neon:
                    cr.set_source_rgba(*col[:3], ra * 0.3)
                    cr.set_line_width(4.0)
                    cr.arc(x, y, rr, 0, 2 * math.pi)
                    cr.stroke()
                cr.set_source_rgba(*col[:3], ra)
                cr.set_line_width(1.6)
                cr.arc(x, y, rr, 0, 2 * math.pi)
                cr.stroke()
            nodes.add((x - r, y - r, x + r, y + r), p)
            shown = mix(self._name_alpha(p, old, top), self._name_alpha(p, new, top))
            if shown > 0.02:
                lit_now = new[1] is None or p in new[1]
                labels.append(((p != focus, not lit_now, -len(n.inbound), p), p, x, y, r,
                               p == focus, shown))
        cr.set_line_width(1.0)
        self._place_and_draw(cr, labels, nodes, sf)

    def _name_alpha(self, p, state, top) -> float:
        """How strongly a note's name shows in this (focus, lit) state."""
        lit = state[1]
        if self.all_names:
            return 1.0 if lit is None or p in lit else NAME_DIM
        return 1.0 if ((p in lit) if lit is not None else (p in top)) else 0.0

    def _place_and_draw(self, cr, labels, nodes, sf) -> None:
        """Every name gets a spot that covers no node and no other name: the focused note first,
        then lit notes, then by backlinks. Each tries below, above, right, left, keeping last
        frame's slot while it stays free so names don't jump as the graph moves. A name with no
        free slot is still drawn (the user wants every name), quieter, in its preferred slot."""
        notes = self.graph.notes
        placed = _Grid()
        slots = {}
        for _key, p, x, y, r, strong, a in sorted(labels, key=lambda t: t[0]):
            chip, cw, ch = self.labels.get(notes[p].title, strong, sf)
            spots = ((x - cw / 2, y + r + 3), (x - cw / 2, y - r - 3 - ch),
                     (x + r + 4, y - ch / 2), (x - r - 4 - cw, y - ch / 2))
            prev = self._slots.get(p, 0)
            chosen = None
            for i in (prev, 0, 1, 2, 3):
                sx, sy = spots[i]
                rect = (sx, sy, sx + cw, sy + ch)
                if not placed.hits(rect) and not nodes.hits(rect, skip=p):
                    chosen = i
                    break
            if chosen is None:
                chosen, a = prev, a * NAME_CROWDED
            sx, sy = spots[chosen]
            placed.add((sx, sy, sx + cw, sy + ch), p)
            slots[p] = chosen
            paint.blit(cr, chip, sx, sy, cw, ch, a)
        self._slots = slots


class _Grid:
    """Rectangles bucketed in 96 px cells: a label checks only its neighbours, not every node
    and name on the page. Loops are inlined: a key generator cost 0.65 ms a frame."""

    CELL = 96

    def __init__(self):
        self.cells: dict = {}

    def add(self, rect, tag) -> None:
        c = self.CELL
        item = (rect, tag)
        cells = self.cells
        for i in range(int(rect[0] // c), int(rect[2] // c) + 1):
            for j in range(int(rect[1] // c), int(rect[3] // c) + 1):
                cell = cells.get((i, j))
                if cell is None:
                    cells[(i, j)] = [item]
                else:
                    cell.append(item)

    def hits(self, rect, skip=None) -> bool:
        x0, y0, x1, y1 = rect
        c = self.CELL
        cells = self.cells
        for i in range(int(x0 // c), int(x1 // c) + 1):
            for j in range(int(y0 // c), int(y1 // c) + 1):
                for (a0, b0, a1, b1), tag in cells.get((i, j), ()):
                    if a0 < x1 and x0 < a1 and b0 < y1 and y0 < b1 and tag != skip:
                        return True
        return False


def _no_draw(*_a) -> None:
    pass


def _cpu() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF)
    return r.ru_utime + r.ru_stime


def _bounds(pos: dict) -> tuple:
    xs = [x for x, _ in pos.values()] or [0.0]
    ys = [y for _, y in pos.values()] or [0.0]
    return (min(xs), min(ys), max(xs), max(ys))


def _ease(t: float) -> float:
    return 1 - (1 - t) ** 3


# --------------------------------------------------------------------------- #
# the page                                                                     #
# --------------------------------------------------------------------------- #
class Toggle(Gtk.Box):
    """Something you click on and off, drawn in the dashboard's tab style rather than as a button:
    no button chrome, a hand cursor, Enter/Space from the keyboard. ToggleButton's own
    get_active / set_active, and ``on_toggle(self)`` on every change, as its "toggled" signal."""

    def __init__(self, css: str, tip: str, on_toggle, vertical=False, spacing=6):
        super().__init__(orientation=Gtk.Orientation.VERTICAL if vertical else
                         Gtk.Orientation.HORIZONTAL, spacing=spacing)
        for c in css.split():
            self.add_css_class(c)
        self._active = False
        self._on_toggle = on_toggle
        self.set_tooltip_text(tip)
        self.set_cursor_from_name("pointer")
        self.set_focusable(True)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: self.is_sensitive() and self.set_active(not self._active))
        self.add_controller(click)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, kv, *_a: (self.is_sensitive() and self.set_active(
            not self._active) or True) if kv in (Gdk.KEY_Return, Gdk.KEY_space) else False)
        self.add_controller(keys)
        self._controllers = [click, keys]

    def detach(self) -> None:
        """Drop what points back here (see GraphPage.release): own controllers, the callback."""
        for c in self._controllers:
            self.remove_controller(c)
        self._controllers = []
        self._on_toggle = _no_toggle

    def get_active(self) -> bool:
        return self._active

    def set_active(self, on: bool) -> None:
        on = bool(on)
        if on == self._active:
            return
        self._active = on
        self.restyle()
        self._on_toggle(self)

    def restyle(self) -> None:
        (self.add_css_class if self._active else self.remove_css_class)("on")


class CountToggle(Toggle):
    """A health count in the Overview's style (big number, swatch + name under it) that filters
    the page when clicked; the active one gets the 2 px underline the dashboard's tabs use."""

    def __init__(self, name: str, colour: tuple, tip: str, on_toggle):
        super().__init__("graph-count", tip, on_toggle, vertical=True, spacing=2)
        self.colour = colour
        self.number = label("0", "dash-count")
        self.append(self.number)
        key = hbox(6)
        sw = Swatch(8, 8)
        sw.set(colour)
        sw.set_valign(Gtk.Align.CENTER)
        key.append(sw)
        self.name = label(name, "hint")
        key.append(self.name)
        self.append(key)
        self.mark = Swatch(10, 2)
        self.mark.set_hexpand(True)
        self.append(self.mark)

    def set_count(self, n: int, alarm=False) -> None:
        self.number.set_text(str(n))
        if alarm and n:
            self.number.add_css_class("dl-red")
        else:
            self.number.remove_css_class("dl-red")

    def restyle(self) -> None:
        super().restyle()
        self.mark.set(self.colour if self._active else None)
        (self.name.add_css_class if self._active else self.name.remove_css_class)("hot")


class SegToggle(Toggle):
    """One segment of a segmented control (the dashboard's dash-segs / dash-seg look)."""

    def __init__(self, text_: str, tip: str, on_toggle):
        super().__init__("dash-seg graph-seg", tip, on_toggle)
        self.text = label(text_, "dash-label")
        self.append(self.text)

    def restyle(self) -> None:
        super().restyle()
        (self.text.add_css_class if self._active else self.text.remove_css_class)("hot")


class FolderToggle(Toggle):
    """A folder shown (bright) or hidden (dimmed, struck through): its colour dot and its name."""

    def __init__(self, folder: str, on_toggle):
        super().__init__("graph-folder", "Show or hide this folder's notes", on_toggle)
        dot = label("")
        dot.set_markup(f"<span foreground='{hexrgb(folder_colour(folder))}'>●</span>")
        self.append(dot)
        self.append(label(folder or "(vault root)", "dash-label"))

    def restyle(self) -> None:
        (self.remove_css_class if self._active else self.add_css_class)("graph-off")


def _children(w):
    c = w.get_first_child()
    while c is not None:
        yield c
        c = c.get_next_sibling()


def _no_toggle(_t) -> None:
    pass


def segs(*items) -> Gtk.Box:
    """Segments side by side in one outlined control."""
    box = hbox(0, "dash-segs")
    for it in items:
        box.append(it)
    return box


def caption(text_: str) -> Gtk.Label:
    return label(text_, "dash-label graph-caption")


class GraphPage(Gtk.Box):
    """The Note graph page, laid out like Overview: one surface, a header with a status line, the
    health counts, a toolbar, the canvas; on the right NOTES and SELECTED, separated by hairlines
    and type rather than boxes."""

    def __init__(self, cfg: dict, open_uri):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add_css_class("dash-page")
        self.open_uri = open_uri         # the dashboard runs it through Hyprland
        self.root = core.vault_root()
        self.recent_days, self.stale_days = cfg["graph_recent_days"], cfg["graph_stale_days"]
        self.graph: core.Graph | None = None
        self.pos: dict = {}              # the whole vault's layout (free units)
        self.sig = None
        self.selected = None
        self.filter = None               # "broken" | "orphans" | "stale" | "recent" | None
        self.hidden: set = set(core.HIDDEN_BY_DEFAULT)   # folders switched off (Claude's plans start off)
        self.mode, self.depth = "all", 1
        self._n = 0
        self._busy = False
        self._again = False
        self._class_minute = None
        self._setting = False            # toggles being set from code: ignore their callbacks
        self.sets: dict = {}
        self.view_key = "notes"          # NOTES | SYSTEM | WORKFLOWS | RULES (the last three: sysmap_view)
        self.map = None                  # sysmap_view.MapPane, built on the first switch to it
        self.board = None                # noteboard.NoteBoard, built on the first switch to BOARD
        self.layout = "graph"            # NOTES' layout: GRAPH | BOARD (remembered: notegraph-board.json)
        self.level = None                # BOARD: None = every folder, else the module whose notes show
        self.sel_module = None           # BOARD: the module picked on the folders level
        self._board_store = None         # BOARD: its saved spots and the layout choice, read once

        # ---- header: title + meta, status on the right (Overview's dash-head) ----
        head = hbox(12, "dash-head")
        self.title = label("NOTE GRAPH", "dash-section-title")
        head.append(self.title)
        self.view_segs = {k: SegToggle(t, tip, lambda b, k=k: self._view_toggled(b, k))
                          for k, t, tip in (("notes", "NOTES", "The Obsidian vault's notes and links"),
                                            ("system", "SYSTEM", "What you have built on this machine: "
                                             "apps and tools, their features, what the machine says"),
                                            ("workflows", "WORKFLOWS", "Your routines across the tools, "
                                             "and how data moves between them"),
                                            ("rules", "RULES", "How each system must be built and handled: "
                                             "your decisions and Claude's lessons, from the map notes"))}
        head.append(segs(*self.view_segs.values()))
        self.totals = label("", "hint")
        head.append(self.totals)
        self.map_totals = label("", "hint")          # SYSTEM / WORKFLOWS write theirs here
        self.map_totals.set_visible(False)
        head.append(self.map_totals)
        head.append(Gtk.Box(hexpand=True))
        self.state_dot = label("●", "dash-dot ok")
        self.state_dot.set_valign(Gtk.Align.CENTER)
        head.append(self.state_dot)
        self.state_age = label("", "dash-status-text")
        head.append(self.state_age)
        self.append(head)

        self.pages = Gtk.Stack()                     # notes | map
        # each view asks for its own width: homogeneous, the map views took NOTES' minimum and
        # were cut off at the right on a 1908 px window (2026-12-12)
        self.pages.set_hhomogeneous(False)
        self.pages.set_vhomogeneous(False)
        self.pages.set_vexpand(True)
        self.append(self.pages)
        body = hbox(0)
        body.set_vexpand(True)
        self.pages.add_named(body, "notes")

        # ---- left: counts, toolbar, canvas ----
        left = vbox(14, "dash-left graph-left")
        left.set_hexpand(True)
        counts = hbox(36, "graph-counts")
        self.filters = {}
        for key, name, colour, tip in (
                ("broken", "broken links", RED, "Notes with links to files that don't exist"),
                ("orphans", "orphans", TEXT_DIM, "Notes no other note links to (CLAUDE.md and "
                                                 "MEMORY.md are entry points; hidden folders "
                                                 "aren't counted)"),
                ("stale", "stale", AMBER, "Notes not edited for the stale period "
                                          "(SUPER+I › Dashboard › Note graph)"),
                ("recent", "recent", GREEN, "Notes edited within the recent period")):
            c = CountToggle(name, colour, tip + ". Click to list only these",
                            lambda b, k=key: self._filter_toggled(b, k))
            self.filters[key] = c
            counts.append(c)
        left.append(counts)

        tools = hbox(10, "graph-tools")
        tools.append(caption("FOLDERS"))
        # folder chips wrap to a second line when the row is short of room: on one line they
        # needed 1068 px and pushed the page past the window (11 folders by 2026-12-12)
        self.chips_box = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False,
                                     min_children_per_line=1, max_children_per_line=30,
                                     column_spacing=14, row_spacing=4, hexpand=True,
                                     valign=Gtk.Align.CENTER)
        self.chips = {}
        tools.append(self.chips_box)             # it expands: no spacer, or it'd get half the room
        tools.append(caption("LAYOUT"))
        self.layouts = {"graph": SegToggle("GRAPH", "The vault as a floating graph, like Obsidian's",
                                           lambda b: self._layout_toggled(b, "graph")),
                        "board": SegToggle("BOARD", "The vault arranged: its folders as boxes joined by "
                                           "their links; open one to see its notes",
                                           lambda b: self._layout_toggled(b, "board"))}
        tools.append(segs(self.layouts["graph"], self.layouts["board"]))
        view_cap = caption("VIEW")
        tools.append(view_cap)
        self.modes = {"all": SegToggle("ALL", "The whole vault", lambda b: self._mode_toggled(b, "all")),
                      "local": SegToggle("LOCAL", "The selected note and the notes around it",
                                         lambda b: self._mode_toggled(b, "local"))}
        modes_box = segs(self.modes["all"], self.modes["local"])
        tools.append(modes_box)
        depth_cap = caption("DEPTH")
        tools.append(depth_cap)
        self.depth_segs = {1: SegToggle("1", "LOCAL: notes one link away", lambda b: self._depth_seg(b, 1)),
                           2: SegToggle("2", "LOCAL: notes up to two links away",
                                        lambda b: self._depth_seg(b, 2))}
        self.depth_btn = self.depth_segs[2]      # on = depth 2 (what the tests drive)
        self.depth_box = segs(self.depth_segs[1], self.depth_segs[2])
        tools.append(self.depth_box)
        self.names_btn = SegToggle("names", "Every note's name (on), or only the most-linked notes and "
                                   "the notes around the one picked out (off)", self._names_toggled)
        names_box = segs(self.names_btn)
        tools.append(names_box)
        self.reset_btn = btn("Reset layout", "dash-edit", on_click=self._reset_board,
                             tooltip="Put the boxes shown back where the board places them "
                                     "(forgets the ones you moved here)")
        self.reset_btn.set_visible(False)
        tools.append(self.reset_btn)
        self._graph_only = [view_cap, modes_box, depth_cap, self.depth_box, names_box]   # hidden in BOARD
        for w in (c for c in _children(tools) if c is not self.chips_box):
            w.set_valign(Gtk.Align.CENTER)       # the row may be two chip lines tall
        left.append(tools)

        self.view = NoteGraph(self.select, self.open_note)
        self.view.set_size_request(400, 300)
        self.canvas_stack = Gtk.Stack()          # GRAPH | BOARD (the board is added on first use)
        self.canvas_stack.add_named(self.view, "graph")
        canvas = Gtk.Overlay()
        canvas.set_child(self.canvas_stack)
        canvas.set_vexpand(True)
        zoom = hbox(4, "graph-zoom")
        zoom.set_halign(Gtk.Align.END)
        zoom.set_valign(Gtk.Align.END)
        for glyph, tip, fn in (
                ("?", "", None),
                ("−", "Zoom out", lambda: self._canvas().zoom_step(-1)),
                ("+", "Zoom in", lambda: self._canvas().zoom_step(1)),
                ("⊡", "Fit the view to what is shown", lambda: self._canvas().fit())):
            b = btn(glyph, "dash-icon graph-zoom-btn", on_click=fn, tooltip=tip)
            if fn is None:
                b.set_can_target(True)
                b.set_focusable(False)
                self.help_btn = b
            zoom.append(b)
        canvas.add_overlay(zoom)
        key = label("", "hint graph-key")
        key.set_halign(Gtk.Align.START)
        key.set_valign(Gtk.Align.END)
        key.set_can_target(False)            # the key never takes clicks meant for the canvas
        self.key_label = key
        canvas.add_overlay(key)
        # BOARD, inside a module: ALL FOLDERS › module, top left (like the SYSTEM map's Flow breadcrumb)
        self.trail_box = hbox(6, "graph-trail")
        self.trail_box.set_halign(Gtk.Align.START)
        self.trail_box.set_valign(Gtk.Align.START)
        self.trail_box.set_margin_start(12)
        self.trail_box.set_margin_top(10)
        self.trail_box.set_visible(False)
        canvas.add_overlay(self.trail_box)
        left.append(canvas)
        body.append(left)

        # ---- right: NOTES over SELECTED, one hairline between (Overview's dash-right) ----
        side = vbox(0, "dash-right graph-side")
        side.set_size_request(SIDE_WIDTH, -1)
        notes = vbox(10)
        nh = hbox(8)
        nh.append(label("NOTES", "dash-section-title"))
        nh.append(Gtk.Box(hexpand=True))
        self.list_count = label("", "hint")
        nh.append(self.list_count)
        notes.append(nh)
        self.search = Gtk.SearchEntry(placeholder_text="Find a note…", hexpand=True)
        self.search.add_css_class("routine-entry")
        self.search.connect("search-changed", lambda *_: self._fill_list())
        notes.append(self.search)
        self.list_title = label("", "hint")
        notes.append(self.list_title)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("navigation-sidebar")
        self.listbox.add_css_class("graph-list")
        self.listbox.connect("row-activated", lambda _l, row: self.select(row.path, from_list=True))
        ls = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        ls.set_overlay_scrolling(False)  # rows reach the right edge (see NotesPanel)
        ls.set_child(self.listbox)
        self._list_scroll = ls
        self._list_sig = None            # what the rows show (see _fill_list)
        self._rows: dict = {}            # path -> (row, age label)
        notes.append(ls)

        details = vbox(10, "graph-details")
        details.append(label("SELECTED", "dash-section-title"))
        self.preview = vbox(12)
        ps = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        ps.set_overlay_scrolling(False)
        ps.set_child(self.preview)
        details.append(ps)

        split = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, wide_handle=False,
                          resize_start_child=True, resize_end_child=True,
                          shrink_start_child=False, shrink_end_child=False)
        split.set_start_child(notes)
        split.set_end_child(details)
        split.set_position(LIST_HEIGHT)
        split.set_vexpand(True)
        side.append(split)
        # The column is SIDE_WIDTH wide, whatever is selected: a box would grow to its content's
        # natural width (link chips on one line), and the whole page shifted on every selection.
        frame = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                   vscrollbar_policy=Gtk.PolicyType.NEVER,
                                   propagate_natural_width=False)
        frame.set_child(side)
        frame.set_size_request(SIDE_WIDTH + 28, -1)        # + dash-right's left padding
        frame.set_hexpand(False)         # explicit: the search entry's hexpand would propagate up
        body.append(frame)

        self._setting = True
        self.view_segs["notes"].set_active(True)
        self.modes["all"].set_active(True)
        self.depth_segs[1].set_active(True)
        self.depth_box.set_sensitive(False)
        self.names_btn.set_active(True)
        self.layouts["graph"].set_active(True)
        self._setting = False
        self._set_key()
        if self._store()["layout"] == "board":   # it opens on the layout last used
            self._set_layout("board", save=False)
        self._show_preview()             # the dashboard's goto() gives the first tick

    # -- config / schedule ---------------------------------------------------- #
    def apply_config(self, cfg: dict) -> None:
        days = (cfg["graph_recent_days"], cfg["graph_stale_days"])
        if days != (self.recent_days, self.stale_days):
            self.recent_days, self.stale_days = days
            self._classify(force=True)
            if self.map is not None:
                self.map.recent_days = days[0]
                if self.map.report is not None:     # recolour the board and its key now
                    self.map._classify()
                    self.map.view.queue_draw()

    def tick(self, force=False) -> None:
        """Each second while this page is on screen (the dashboard calls it only then)."""
        if self.view_key != "notes":
            if self.map is not None:
                self.map.tick(force=force)
            return
        try:
            self._n += 1
            if force or self._n % SIGNATURE_EVERY == 0:      # force = look now, not re-read
                sig = core.signature(self.root)
                if sig != self.sig:
                    self._rescan(sig)
            self._classify()             # recent / stale move with the clock: once a minute
        except Exception:
            traceback.print_exc()

    def _rescan(self, sig) -> None:
        if self._busy:
            self._again = True
            return
        self._busy = True
        root = self.root                 # the thread must not reach into a page that was dropped
        prev = dict(self.pos)
        if self.mode == "all" and self.view.cur:
            prev.update(self.view.cur)   # what is on screen now (the sim may have moved it)

        def work():
            try:
                g = core.scan(root)
                pos = core.layout(g, prev)
                result = (sig, g, pos)
            except Exception:
                traceback.print_exc()
                result = None
            GLib.idle_add(self._scanned, result)

        threading.Thread(target=work, daemon=True).start()

    def _scanned(self, result) -> bool:
        if getattr(self, "_released", False) or "view" not in self.__dict__:
            return False                                # finished after the page was dropped
        try:
            self._busy = False
            if result:
                first = self.graph is None
                before = {} if first else {p: n.mtime for p, n in self.graph.notes.items()}
                self.sig, self.graph, self.pos = result
                if self.selected not in self.graph.notes:
                    self.selected = None
                self._fill_chips()
                self._classify(force=True)
                if first:
                    n = len(self._visible_paths())
                    if n > core.NAMES_MAX:   # every name at once is a wall of text past this
                        print(f"notegraph: {n} notes shown (> {core.NAMES_MAX}): names start off"
                              + ("" if n <= core.LIVE_MAX else f"; > {core.LIVE_MAX}: no live motion"),
                              file=sys.stderr, flush=True)
                        self.names_btn.set_active(False)
                    self._apply_view(alpha=BLOOM_ALPHA, bloom=True)
                else:
                    self._apply_view(alpha=RESCAN_ALPHA)
                    # what changed since the last scan (also edits made while the page was away)
                    self.view.ripple(sorted((p for p, n in self.graph.notes.items()
                                             if before.get(p) != n.mtime),
                                            key=lambda p: -self.graph.notes[p].mtime))
                self._show_preview()
            if self._again:
                self._again = False
                self._rescan(core.signature(self.root))
        except Exception:
            traceback.print_exc()
        return False

    def _classify(self, force=False) -> None:
        minute = int(time.time() // 60)
        if not self.graph or (minute == self._class_minute and not force):
            return
        self._class_minute = minute
        g = self.graph
        # the counts and lists follow the folders switched on (hidden plans are not "52 orphans")
        vis = set(self._visible_paths())
        self.sets = {"broken": {p for p in vis if g.notes[p].broken},
                     "orphans": set(g.orphans()) & vis,
                     "stale": set(g.stale(self.stale_days)) & vis,
                     "recent": set(g.recent(self.recent_days)) & vis}
        self.view.recent, self.view.stale = self.sets["recent"], self.sets["stale"]
        nb = sum(len(g.notes[p].broken) for p in vis)
        links = sum(len(g.notes[p].out & vis) for p in vis)
        hidden = len(g.notes) - len(vis)
        self.totals.set_text(f"{len(vis)} notes · {links} links · "
                             f"{os.path.basename(g.root.rstrip('/'))}"
                             + (f" · {hidden} hidden" if hidden else ""))
        self.filters["broken"].set_count(nb, alarm=True)
        self.filters["broken"].name.set_text(f"broken links · {len(self.sets['broken'])} notes")
        self.filters["orphans"].set_count(len(self.sets["orphans"]))
        self.filters["stale"].set_count(len(self.sets["stale"]))
        self.filters["stale"].name.set_text(f"stale · {self.stale_days} d")
        self.filters["recent"].set_count(len(self.sets["recent"]))
        self.filters["recent"].name.set_text(f"recent · {self.recent_days} d")
        state = g.state_note()
        v = g.notes[state].verified if state else None
        for c in ("ok", "watch", "act"):
            self.state_dot.remove_css_class(c)
        if v:
            days = int((time.time() - time.mktime(v.timetuple())) // 86400)
            self.state_dot.add_css_class("ok" if days <= 7 else "watch" if days <= 30 else "act")
            self.state_age.set_text("current-state verified today" if days == 0 else
                                    f"current-state verified {days} d ago")
            self.state_age.set_tooltip_text(f"The newest 'verified' date in {state}: {v.isoformat()}")
            self.state_dot.set_visible(self.view_key == "notes")   # not over SYSTEM's header
        else:
            self.state_age.set_text("")
            self.state_dot.set_visible(False)
        self.view.marked = self.sets[self.filter] if self.filter else None
        self._apply_board()              # recent / stale / counts on the boxes
        self._fill_list()
        self.view.queue_draw()

    # -- folders, filters, modes ---------------------------------------------- #
    def _fill_chips(self) -> None:
        folders = self.graph.folders
        if list(self.chips) == folders:
            return
        while (c := self.chips_box.get_first_child()) is not None:
            self.chips_box.remove(c)
        self.chips = {}
        self._setting = True
        for f in folders:
            t = FolderToggle(f, lambda b, f=f: self._chip_toggled(b, f))
            t.set_active(f not in self.hidden)
            t.restyle()
            self.chips[f] = t
            self.chips_box.append(t)
            t.get_parent().set_focusable(False)      # Tab lands on the chip, not its FlowBox cell
        self._setting = False

    def _chip_toggled(self, b, folder) -> None:
        if self._setting:
            return
        (self.hidden.discard if b.get_active() else self.hidden.add)(folder)
        self._apply_view(alpha=CHANGE_ALPHA)
        self._classify(force=True)       # counts follow the folders shown; it refills the list

    def _filter_toggled(self, b, key) -> None:
        if self._setting:
            return
        self._setting = True
        for k, other in self.filters.items():
            if k != key:
                other.set_active(False)
        self._setting = False
        self.filter = key if b.get_active() else None
        self.view.marked = self.sets[key] if self.filter and self.graph else None
        if self.board is not None:
            self.board.set_marked(self.view.marked)
        self._fill_list()
        self.view.queue_draw()

    def _mode_toggled(self, b, key) -> None:
        if self._setting:
            return
        if not b.get_active():           # the pair acts as one switch: one stays on
            self._setting = True
            b.set_active(True)
            self._setting = False
            return
        self._set_mode(key)

    def _set_mode(self, key) -> None:
        self.mode = key
        self._setting = True
        for k, other in self.modes.items():
            other.set_active(k == key)
        self._setting = False
        self.depth_box.set_sensitive(key == "local")
        self.view.fit()
        self._apply_view(alpha=CHANGE_ALPHA)
        self._show_preview()             # its Local graph / Whole vault button follows the mode

    def _names_toggled(self, b) -> None:
        if self._setting:
            return
        self.view.all_names = b.get_active()
        self.view.queue_draw()

    def _depth_seg(self, b, depth) -> None:
        if self._setting:
            return
        if not b.get_active():           # clicking the active one keeps it
            if self.depth == depth:
                self._setting = True
                b.set_active(True)
                self._setting = False
            return
        self.depth = depth
        self._setting = True
        self.depth_segs[3 - depth].set_active(False)
        self._setting = False
        self._apply_view(alpha=CHANGE_ALPHA)

    def _visible_paths(self) -> list[str]:
        return [p for p, n in self.graph.notes.items() if n.folder not in self.hidden]

    def _apply_view(self, alpha: float = CHANGE_ALPHA, bloom: bool = False) -> None:
        """Hand the notes to show to the graph: the whole vault (its computed layout frames a
        bloom and is where it jumps with animations off), or LOCAL, the selected note's
        neighbourhood, which the graph lays out on its own."""
        if not self.graph:
            return
        if self.mode == "local" and self.selected:
            # the neighbourhood minus hidden folders (the picked note always stays), laid out
            # round the centre: folder anchors would pull it apart into distant lumps
            notes = self.graph.notes
            around = {p for p in self.graph.neighbours(self.selected, self.depth)
                      if notes[p].folder not in self.hidden} | {self.selected}
            self.view.show_notes(dataclasses.replace(self.graph, anchors={}), sorted(around),
                                 alpha=alpha)
        else:
            self.view.show_notes(self.graph, self._visible_paths(), target=self.pos, alpha=alpha,
                                 bloom=bloom)
        self.view.selected = self.selected
        self._apply_board()

    def pause(self) -> None:
        """The page left the screen (another page, another workspace): stop all motion."""
        self.view.freeze()
        if self.map is not None:
            self.map.pause()

    # -- NOTES | SYSTEM | WORKFLOWS | RULES ----------------------------------- #
    def _view_toggled(self, b, key) -> None:
        if self._setting:
            return
        if not b.get_active():           # one stays on
            self._setting = True
            b.set_active(True)
            self._setting = False
            return
        self.set_view(key)

    def set_view(self, key: str) -> None:
        """Show the vault's notes, or the System map in one of its two views."""
        if key not in self.view_segs:
            return
        self._setting = True
        for k, other in self.view_segs.items():
            other.set_active(k == key)
        self._setting = False
        self.view_key = key
        notes = key == "notes"
        for w in (self.totals, self.state_dot, self.state_age):
            w.set_visible(notes and (w is not self.state_dot or bool(self.state_age.get_text())))
        self.map_totals.set_visible(not notes)
        self.title.set_text({"notes": "NOTE GRAPH", "system": "SYSTEM MAP",
                             "workflows": "WORKFLOWS", "rules": "RULES"}[key])
        if notes:
            if self.map is not None:
                self.map.pause()
            self.pages.set_visible_child_name("notes")
            self.tick(force=True)
            return
        self.view.freeze()               # nothing moves unseen
        if self.map is None:
            import sysmap_view           # only when first wanted
            self.map = sysmap_view.MapPane(self.map_totals, self.open_uri, self.recent_days)
            self.map.on_view = self.set_view
            self.pages.add_named(self.map, "map")
        self.pages.set_visible_child_name("map")
        self.map.show(key)

    def _open_on_map(self, path: str) -> None:
        """A map note picked in NOTES: the same app on the SYSTEM map."""
        self.set_view("system")
        self.map.select_note(os.path.join(self.root, path))

    # -- NOTES layout: GRAPH | BOARD ------------------------------------------ #
    def _on_board(self) -> bool:
        return self.layout == "board" and self.board is not None

    def _canvas(self):
        """What the zoom buttons act on: the graph or the board."""
        return self.board if self._on_board() else self.view

    def _store(self) -> dict:
        if self._board_store is None:
            import noteboard
            self._board_store = noteboard.load_board()
        return self._board_store

    def _save_store(self) -> None:
        import noteboard
        try:
            noteboard.save_board(self._store())
        except OSError:
            traceback.print_exc()

    def _layout_toggled(self, b, key) -> None:
        if self._setting:
            return
        if not b.get_active():           # one stays on
            self._setting = True
            b.set_active(True)
            self._setting = False
            return
        self._set_layout(key)

    def _set_layout(self, key: str, save: bool = True) -> None:
        self.layout = key
        self._setting = True
        for k, other in self.layouts.items():
            other.set_active(k == key)
        self._setting = False
        board = key == "board"
        for w in self._graph_only:
            w.set_visible(not board)
        self.reset_btn.set_visible(board)
        if board:
            self.view.freeze()           # nothing moves unseen
            if self.board is None:
                import noteboard         # only when first wanted
                self.board = noteboard.NoteBoard(self._board_select, self._board_open, self._board_moved,
                                                 self._board_link)
                self.board.set_size_request(400, 300)
                self.board.on_resize = self._apply_board
                self.canvas_stack.add_named(self.board, "board")
            self.canvas_stack.set_visible_child_name("board")
            self._apply_board()
        else:
            self.canvas_stack.set_visible_child_name("graph")
            if self.mode == "local":     # the note may have changed on the board
                self._apply_view()
        self._fill_trail()
        self._set_key()
        self._show_preview()
        if save:
            self._store()["layout"] = key
            self._save_store()

    def _set_key(self) -> None:
        if self.layout == "board":
            self.help_btn.set_tooltip_text(
                "Drag a box to move it (it stays there) · drag empty space to pan · scroll to zoom · "
                "click to select · double-click a folder to open it, a note to open it in Obsidian · "
                "click a line to pick it")
            self.key_label.set_markup(
                "box = a folder; open it for its notes   "
                f"<span foreground='{hexrgb(RED)}'>●</span> broken   "
                f"<span foreground='{hexrgb(AMBER)}'>●</span> stale   "
                f"<span foreground='{hexrgb(GREEN)}'>●</span> recent      "
                "line = links: wider = more, the arrow = the way they point")
        else:
            self.help_btn.set_tooltip_text(
                "Drag a note to move it · drag empty space to pan · scroll to zoom · click to "
                "select · double-click to open in Obsidian")
            self.key_label.set_markup(
                "colour = folder   "
                f"<span foreground='{hexrgb(GREEN)}'>◯</span> recently edited   "
                f"<span alpha='45%'>●</span> stale   "
                f"<span foreground='{hexrgb(RED)}'>•</span> broken links   "
                "size = backlinks")

    def _apply_board(self) -> None:
        """Hand the board what to show: the folders, or the open module's notes."""
        if not self._on_board() or not self.graph:
            return
        import noteboard
        vis = self._visible_paths()
        mods = {core.module_of(self.graph.notes[p]) for p in vis}
        if self.level is not None and self.level not in mods:
            self.level = None            # its notes are gone, or its folder was switched off
        if self.sel_module not in mods:
            self.sel_module = None
        st = self._store()
        saved = st["vault"] if self.level is None else st["modules"].get(self.level, {})
        bd = self.board
        bd.recent, bd.stale = self.sets.get("recent", set()), self.sets.get("stale", set())
        bd.marked_notes = self.sets[self.filter] if self.filter and self.sets else None
        bd.selected = (noteboard.MOD + self.sel_module if self.sel_module and self.level is None
                       else self.selected)
        bd.show(self.graph, vis, self.level, saved)
        self._fill_trail()

    def _enter(self, module) -> None:
        """BOARD: into a module (its notes), or back out to every folder (None)."""
        if not self._on_board():
            return
        came_from = self.level
        self.level = module
        self.board.link_sel = None
        if module is None:
            self.sel_module = came_from  # back out: the module you were in stays picked
            self.selected = self.view.selected = None
        else:
            self.sel_module = None
            if self.selected and core.module_of(self.graph.notes[self.selected]) != module:
                self.selected = self.view.selected = None
        self._apply_board()
        self._sync_list()
        self._show_preview()

    def _board_select(self, i) -> None:
        import noteboard
        if i is None or not i.startswith(noteboard.MOD):
            self.select(i)
            return
        m = i[len(noteboard.MOD):]
        if self.level is not None:       # a module at the side: go inside it
            self._enter(m)
            return
        self.sel_module, self.selected, self.view.selected = m, None, None
        self.board.selected = i
        self.board.queue_draw()
        self._sync_list()
        self._show_preview()

    def _board_open(self, i) -> None:
        import noteboard
        if i.startswith(noteboard.MOD):
            self._enter(i[len(noteboard.MOD):])
        else:
            self.open_note(i)

    def _board_moved(self, i, xy) -> None:
        """A box was dropped: remember every box's spot at this level (so the arrangement stays
        as you see it even if the computed layout changes later)."""
        import noteboard
        M, st = noteboard.MOD, self._store()
        if self.level is None:
            # merged: folders switched off right now keep the spots you gave them
            st["vault"] = {**st["vault"],
                           **{k[len(M):]: v for k, v in self.board.pos.items() if k.startswith(M)}}
        else:
            st["modules"][self.level] = {k: v for k, v in self.board.pos.items() if not k.startswith(M)}
        self._save_store()

    def _board_link(self, lk) -> None:
        self.board.link_sel = None if self.board.link_sel == lk else lk
        self.board.queue_draw()

    def _reset_board(self) -> None:
        if not self._on_board():
            return
        st = self._store()
        if self.level is None:
            st["vault"] = {}
        else:
            st["modules"].pop(self.level, None)
        self._save_store()
        self._apply_board()
        self.board.fit()

    def _local_graph(self) -> None:
        """SELECTED's Local graph: the floating graph, around this note."""
        if self.layout == "board":
            self._set_layout("graph")
        self._set_mode("local")

    def _fill_trail(self) -> None:
        on = self._on_board() and self.level is not None
        self.trail_box.set_visible(on)
        key = (self.level, self.board.colour.get(self.level)) if on else None
        if key == getattr(self, "_trail_key", None):
            return                       # the minute's refresh: keep the button (and any focus on it)
        self._trail_key = key
        while (c := self.trail_box.get_first_child()) is not None:
            self.trail_box.remove(c)
        if not on:
            return
        self.trail_box.append(btn("ALL FOLDERS", "dash-edit", tooltip="Back to every folder",
                                  on_click=lambda: self._enter(None)))
        self.trail_box.append(label("›", "hint"))
        t = label("", "dash-reading")
        t.set_markup(f"<span foreground='{hexrgb(self.board.colour.get(self.level, TEXT))}'>●</span> "
                     f"<b>{GLib.markup_escape_text(self.level)}</b>")
        self.trail_box.append(t)

    def _module_card(self, box, m: str) -> None:
        """SELECTED for a module: its counts, Open (or back out), its most-linked notes, and the
        modules it links with."""
        import noteboard
        bd, notes = self.board, self.graph.notes
        ps = bd.mods[m]
        title = vbox(2)
        title.append(label(m, "dash-sub graph-title", wrap=True))
        title.append(label(f"{len(ps)} notes · in {core.module_folder(m) or 'the vault root'}", "hint",
                           wrap=True))
        box.append(title)
        actions = hbox(8)
        if self.level is None:
            actions.append(btn("Open", "dash-edit", on_click=lambda: self._enter(m),
                               tooltip="Show this folder's notes and their links"))
        else:
            actions.append(btn("All folders", "dash-edit", on_click=lambda: self._enter(None),
                               tooltip="Back to every folder"))
        box.append(actions)
        out = {b: len(v) for (a, b), v in bd.links.items() if a == m}
        inn = {a: len(v) for (a, b), v in bd.links.items() if b == m}
        facts = Gtk.Grid(column_spacing=22, row_spacing=8, column_homogeneous=True)
        facts.add_css_class("graph-facts")
        for k, (v, name) in enumerate(((len(ps), "notes"), (bd.inside.get(m, 0), "links inside"),
                                       (sum(out.values()), "links out"), (sum(inn.values()), "links in"))):
            facts.attach(self._fact(str(v), name), k, 0, 1, 1)
        box.append(facts)
        tags = []
        nb = sum(1 for p in ps if notes[p].broken)
        if nb:
            tags.append(red(f"{nb} note{'s' if nb > 1 else ''} with broken links"))
        for key, colour, word in (("stale", AMBER, "stale"), ("recent", GREEN, "recently edited")):
            n = len(set(ps) & self.sets.get(key, set()))
            if n:
                tags.append(f"<span foreground='{hexrgb(colour)}'>{n} {word}</span>")
        if tags:
            t = label("", "hint", wrap=True)
            t.set_markup("   ·   ".join(tags))
            box.append(t)
        top = sorted(ps, key=lambda p: (-len(notes[p].inbound), notes[p].title.lower()))[:8]
        if top:
            sec = vbox(6)
            sec.append(label("MOST LINKED", "dash-label"))
            sec.append(self._chips(top))
            box.append(sec)
        for name, items in (("LINKS TO", out), ("LINKED FROM", inn)):
            if not items:
                continue
            sec = vbox(6)
            sec.append(label(f"{name} · {len(items)} folder{'s' if len(items) != 1 else ''}", "dash-label"))
            flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False,
                               min_children_per_line=1, max_children_per_line=12,
                               column_spacing=6, row_spacing=6, halign=Gtk.Align.START)
            for other in sorted(items, key=lambda o: (-items[o], o.lower())):
                b = Gtk.Button()
                b.add_css_class("graph-chip")
                t = label("", "dash-reading")
                t.set_markup(f"<span foreground='{hexrgb(bd.colour.get(other, TEXT))}'>●</span> "
                             f"{GLib.markup_escape_text(other)}  <span alpha='60%'>{items[other]}</span>")
                b.set_child(t)
                b.set_tooltip_text(f"{items[other]} links · click: "
                                   + ("pick it" if self.level is None else "go inside it"))
                b.set_halign(Gtk.Align.START)
                b.connect("clicked", lambda _b, o=other: self._board_select(noteboard.MOD + o))
                flow.append(b)
            sec.append(flow)
            box.append(sec)

    def release(self) -> None:
        """The dashboard is dropping this page (unused for a while): stop everything and let go
        of the big pieces now, so they are freed even if a late scan still holds a reference."""
        self._released = True
        self.view.freeze()
        self.view.detach()
        bd = self.board
        if bd is not None:               # its controllers point at it, its callbacks at the page
            bd.detach()
            bd.graph, bd._backdrop = None, None
            bd.pos, bd.ids, bd.wires, bd.mods, bd.links = {}, [], [], {}, {}
        m = self.map
        if m is not None:
            m.release()                  # its graph's controllers, caches, the report
        self._strip(self)
        v = self.view
        v.sprites.cache.clear()
        v.labels.cache.clear()
        v._backdrop = None
        v.sim = v.graph = None
        v.cur, v.edges, v.ripples = {}, [], {}
        self.graph, self.pos, self.sets = None, {}, {}
        if m is not None:
            # The pane's buttons hold closures that point at the pane, which holds the buttons: a
            # cycle through GObject. The page's own dispose wouldn't reach it (the pane is still
            # the parent of those buttons), so take it out and dispose it here, then clear.
            mv = m.view
            self.pages.remove(m)
            try:
                m.run_dispose()          # unparents its children; the canvas goes with them
                if mv.get_parent() is None:
                    mv.run_dispose()     # never while parented (GTK critical, then a hang)
            except Exception:
                traceback.print_exc()
            mv.__dict__.clear()
            m.__dict__.clear()
            self.map = None

    def _strip(self, w) -> None:
        """Every Python-subclassed widget in the page (the toggles, the count swatches) is kept
        alive by closures that point back at it, and the toggles' callbacks point at the page:
        cut those so dropping the page really frees it (checked: 0 objects left after a release)."""
        child = w.get_first_child()
        while child is not None:
            self._strip(child)
            child = child.get_next_sibling()
        if isinstance(w, Toggle):
            w.detach()
        elif isinstance(w, Gtk.DrawingArea) and w is not self.view:
            w.set_draw_func(_no_draw)

    # -- list ---------------------------------------------------------------- #
    def _fill_list(self) -> None:
        """The NOTES list. Rebuilt only when what it shows changed (which notes, their order, their
        broken / backlink counts); ages are updated in place. A rebuild on every graph click and
        every minute used to throw the list back to the top while you were scrolling it."""
        if not self.graph:
            return
        q = self.search.get_text().strip().lower()
        paths = [p for p in self._visible_paths() if (not q or q in p.lower())]
        if self.filter:
            paths = [p for p in paths if p in self.sets[self.filter]]
        notes = self.graph.notes
        if self.filter in (None, "recent"):
            paths.sort(key=lambda p: -notes[p].mtime)
        elif self.filter == "stale":
            paths.sort(key=lambda p: notes[p].mtime)
        elif self.filter == "broken":
            paths.sort(key=lambda p: (-len(notes[p].broken), p.lower()))
        else:
            paths.sort(key=lambda p: p.lower())
        title = {None: "All notes · newest first", "broken": "Broken links · most first",
                 "orphans": "Nothing links to these", "stale": "Stale · oldest first",
                 "recent": "Recently edited · newest first"}[self.filter]
        self.list_title.set_text(title + (f" · matching “{q}”" if q else ""))
        self.list_count.set_text(str(len(paths)))
        now = time.time()
        sig = (self.filter, q, tuple((p, notes[p].title, len(notes[p].broken), len(notes[p].inbound))
                                     for p in paths))
        if sig == self._list_sig:
            for p, (_row, age) in self._rows.items():
                age.set_text(ago(now - notes[p].mtime).replace(" ago", ""))
            self._sync_list()
            return
        same_view = self._list_sig is not None and self._list_sig[:2] == sig[:2]
        adj = self._list_scroll.get_vadjustment()
        keep = adj.get_value() if same_view else 0.0
        self._list_sig = sig
        while (row := self.listbox.get_first_child()) is not None:
            self.listbox.remove(row)
        self._rows = {}
        for p in paths:
            n = notes[p]
            row = Gtk.ListBoxRow()
            row.path = p
            box = hbox(10, "graph-row")
            dot = label("")
            dot.set_markup(f"<span foreground='{hexrgb(folder_colour(n.folder))}'>●</span>")
            dot.set_valign(Gtk.Align.START)
            box.append(dot)
            texts = vbox(1)
            texts.set_hexpand(True)
            texts.append(label(n.title, "dash-item", ellipsize=Pango.EllipsizeMode.END))
            texts.append(label(os.path.dirname(p) or "(vault root)", "hint",
                               ellipsize=Pango.EllipsizeMode.MIDDLE))
            box.append(texts)
            # fixed-width columns on the right, so the numbers line up row to row
            warn = label("", "hint", xalign=1.0)
            warn.set_width_chars(4)
            if n.broken:
                warn.set_markup(red(f"⚠ {len(n.broken)}"))
                warn.set_tooltip_text("broken links")
            box.append(warn)
            back = label(f"↩ {len(n.inbound)}", "hint", xalign=1.0)
            back.set_width_chars(5)
            back.set_tooltip_text("backlinks")
            box.append(back)
            age = label(ago(now - n.mtime).replace(" ago", ""), "hint", xalign=1.0)
            age.set_width_chars(7)
            age.set_tooltip_text("last edited")
            box.append(age)
            row.set_child(box)
            row.set_tooltip_text(p)
            self.listbox.append(row)
            self._rows[p] = (row, age)
        self._sync_list()
        if keep:                         # the same list refreshed: stay where you were
            GLib.idle_add(lambda: adj.set_value(min(keep, adj.get_upper() - adj.get_page_size()))
                          or False)

    def _sync_list(self, scroll=False) -> None:
        """Show the selected note as the list's selected row; ``scroll``: bring it into view (a
        note picked in the graph may be far down the list)."""
        hit = self._rows.get(self.selected)
        if not hit:
            self.listbox.unselect_all()
            return
        row = hit[0]
        self.listbox.select_row(row)
        if scroll:
            GLib.idle_add(self._scroll_to_row, row)

    def _scroll_to_row(self, row) -> bool:
        if "listbox" not in self.__dict__ or row.get_parent() is not self.listbox:
            return False                 # the list was rebuilt or the page dropped meanwhile
        ok, rect = row.compute_bounds(self.listbox)
        if not ok:
            return False
        adj = self._list_scroll.get_vadjustment()
        top, h = rect.get_y(), rect.get_height()
        if top < adj.get_value() or top + h > adj.get_value() + adj.get_page_size():
            adj.set_value(max(0.0, min(top - adj.get_page_size() / 3,
                                       adj.get_upper() - adj.get_page_size())))
        return False

    # -- selection, preview, opening ------------------------------------------ #
    def select(self, path, from_list=False) -> None:
        board = self._on_board()
        if path is None and self.mode == "local" and not board:
            return                       # a click on empty space keeps the local graph
        if path is not None and (not self.graph or path not in self.graph.notes):
            return                       # a chip or row from before a rescan removed the note
        self.selected = path
        self.view.selected = path
        self.sel_module = None
        if board:
            # a note from the list or a chip: into its module, wherever the board is
            mod = core.module_of(self.graph.notes[path]) if path else self.level
            if mod != self.level:
                self.level = mod
                self.board.link_sel = None
            self._apply_board()
        elif self.mode == "local":
            self._apply_view()
        if path and not board:
            self.view.ripple([path])
        if not from_list:
            self._sync_list(scroll=True)
        self._show_preview()
        self.view.queue_draw()

    def open_note(self, path) -> None:
        self.open_uri(core.obsidian_uri(self.root, path))

    def _copy_path(self, path, button) -> None:
        display = Gdk.Display.get_default()
        if display:
            display.get_clipboard().set(os.path.join(self.root, path))
            button.set_label("Copied")
            GLib.timeout_add(1200, lambda: button.set_label("Copy path") or False)

    def _chips(self, paths) -> Gtk.FlowBox:
        """Notes as small chips (folder dot + title), left-aligned and wrapping; a click selects."""
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False,
                           min_children_per_line=1, max_children_per_line=12,
                           column_spacing=6, row_spacing=6, halign=Gtk.Align.START)
        notes = self.graph.notes
        for q in paths:
            n = notes[q]
            b = Gtk.Button()
            b.add_css_class("graph-chip")
            t = label("", "dash-reading")
            t.set_markup(f"<span foreground='{hexrgb(folder_colour(n.folder))}'>●</span> "
                         f"{GLib.markup_escape_text(n.title)}")
            b.set_child(t)
            b.set_tooltip_text(q)
            b.set_halign(Gtk.Align.START)
            b.connect("clicked", lambda _b, q=q: self.select(q))
            flow.append(b)
        return flow

    @staticmethod
    def _fact(value: str, name: str, markup=False) -> Gtk.Box:
        cell = vbox(1)
        v = label("", "dash-legend-value")
        if markup:
            v.set_markup(value)
        else:
            v.set_text(value)
        cell.append(v)
        cell.append(label(name, "hint"))
        return cell

    def _show_preview(self) -> None:
        box = self.preview
        while (c := box.get_first_child()) is not None:
            box.remove(c)
        g, p = self.graph, self.selected
        if not g:
            box.append(label("Reading the vault…", "hint"))
            return
        if not p and self._on_board():   # the module picked on the board, or the one open
            m = self.sel_module if self.level is None else self.level
            if m and m in self.board.mods:
                self._module_card(box, m)
                return
        if not p:
            box.append(label("Click a note in the graph or the list to see its links, health and "
                             "text here.", "hint", wrap=True))
            worst = sorted((q for q, n in g.notes.items() if n.broken),
                           key=lambda q: -len(g.notes[q].broken))[:3]
            if worst:
                box.append(label("MOST BROKEN LINKS", "dash-label"))
                box.append(self._chips(worst))
            return
        n = g.notes[p]
        now = time.time()
        title = vbox(2)
        title.append(label(n.title, "dash-sub graph-title", wrap=True))
        title.append(label(p, "hint", wrap=True, selectable=True))
        box.append(title)

        actions = hbox(8)
        actions.append(btn("Edit in Obsidian", "dash-edit", on_click=lambda: self.open_note(p),
                           tooltip="Open this note in Obsidian"))
        if self.mode != "local" or self.layout == "board":
            actions.append(btn("Local graph", "dash-edit", on_click=self._local_graph,
                               tooltip="Show only this note and the notes around it"))
        else:
            actions.append(btn("Whole vault", "dash-edit", on_click=lambda: self._set_mode("all"),
                               tooltip="Back to the whole vault"))
        copy = btn("Copy path", "dash-edit", tooltip="Copy the note's full path")
        copy.connect("clicked", lambda b: self._copy_path(p, b))
        actions.append(copy)
        box.append(actions)
        if "/map/apps/" in "/" + p:      # its own row: a fourth button doesn't fit the column
            onmap = hbox(8)
            onmap.append(btn("On the system map", "dash-edit", on_click=lambda: self._open_on_map(p),
                             tooltip="This app on the SYSTEM map, with what the machine says"))
            box.append(onmap)

        facts = Gtk.Grid(column_spacing=22, row_spacing=8, column_homogeneous=True)
        facts.add_css_class("graph-facts")
        facts.attach(self._fact(str(len(n.inbound)), "backlinks"), 0, 0, 1, 1)
        facts.attach(self._fact(str(len(n.out)), "links out"), 1, 0, 1, 1)
        # short names: four equal columns are as wide as the longest one, and "since verified"
        # pushed the fixed-width column wider (499 instead of 428 px) whenever a note was selected
        facts.attach(self._fact(ago(now - n.mtime), "edited"), 2, 0, 1, 1)
        if n.verified:
            vd = int((now - time.mktime(n.verified.timetuple())) // 86400)
            facts.attach(self._fact("today" if vd == 0 else f"{vd} d ago", "verified"), 3, 0, 1, 1)
        else:
            facts.attach(self._fact("—", "verified"), 3, 0, 1, 1)
        box.append(facts)
        tags = []
        if n.broken:
            tags.append(red(f"{len(n.broken)} broken link{'s' if len(n.broken) > 1 else ''}"))
        if p in self.sets.get("stale", ()):
            tags.append(f"<span foreground='{hexrgb(AMBER)}'>stale</span>")
        if p in self.sets.get("orphans", ()):
            tags.append("orphan: nothing links here")
        if p in self.sets.get("recent", ()):
            tags.append(f"<span foreground='{hexrgb(GREEN)}'>recently edited</span>")
        if tags:
            t = label("", "hint", wrap=True)
            t.set_markup("   ·   ".join(tags))
            box.append(t)

        if n.broken:
            sec = vbox(4)
            sec.append(label(f"BROKEN LINKS · {len(n.broken)}", "dash-label"))
            for target, line in n.broken:
                row = label("", "dash-reading", wrap=True, selectable=True)
                row.set_markup(red(f"line {line}   [[{GLib.markup_escape_text(target)}]]"))
                sec.append(row)
            box.append(sec)
        for name, items in (("BACKLINKS", n.inbound), ("LINKS OUT", n.out)):
            if not items:
                continue
            sec = vbox(6)
            sec.append(label(f"{name} · {len(items)}", "dash-label"))
            sec.append(self._chips(sorted(items, key=lambda q: g.notes[q].title.lower())))
            box.append(sec)
        sec = vbox(6)
        sec.append(label("PREVIEW", "dash-label"))
        quote = vbox(0, "graph-preview-box")
        quote.append(label(core.preview(g.root, p, PREVIEW_LINES), "graph-preview", wrap=True,
                           selectable=True))
        sec.append(quote)
        box.append(sec)
