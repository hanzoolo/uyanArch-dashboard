"""Boxes on a board joined by curved lines: the half the SYSTEM board (sysmap_view.SystemBoard)
and the NOTES board (noteboard.NoteBoard) share.

What it does, for any subclass:
* pan (drag empty space), zoom (scroll, zoom_step), fit the boxes to the view;
* boxes you can drag: they snap to a grid and the subclass is told where they landed
  (``on_moved``); a nudge under 3 px is a click, and the box goes back;
* lines between boxes as S-curves between the facing sides, spread along the side so lines into
  one box fan out, an arrowhead at one end; a click on a line picks it (``on_link``);
* hover or select lights a box's lines and dims the rest; a filter (``marked``) dims what it
  leaves out.

What a subclass supplies: which lines there are (``_edges``), how a box and a line look
(``draw_box``, ``line_colour`` …), tooltips (``box_tip``, ``link_tip``), and whether a box may be
dragged (``can_drag``). Drawn on demand only: no frame callback, so 0 frames at rest.
"""
from __future__ import annotations

import math
import traceback

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

import notegraph_paint as paint  # noqa: E402
from charts import _fs  # noqa: E402
from stats_view import TEXT_DIM, _text  # noqa: E402


def _bez(p0, c0, c1, p1, t):
    u = 1 - t
    return (u * u * u * p0[0] + 3 * u * u * t * c0[0] + 3 * u * t * t * c1[0] + t * t * t * p1[0],
            u * u * u * p0[1] + 3 * u * u * t * c0[1] + 3 * u * t * t * c1[1] + t * t * t * p1[1])


def _fit_text(cr, s: str, width: float) -> str:
    if cr.text_extents(s).x_advance <= width:
        return s
    while s and cr.text_extents(s + "…").x_advance > width:
        s = s[:-1]
    return s + "…"


def _no_draw(*_a) -> None:
    pass


def place(pos: dict, ids, defaults: dict, w: float, h: float, gap: float) -> dict:
    """Saved positions where there are any; a new box goes to its default spot, moved down
    until it covers no other box."""
    out = {i: pos[i] for i in ids if i in pos}
    for i in ids:
        if i in out:
            continue
        x, y = defaults.get(i, (0.0, 0.0))
        while any(abs(x - ox) < w and abs(y - oy) < h + 4 for ox, oy in out.values()):
            y += h + gap
        out[i] = (x, y)
    return out


class BoxBoard(Gtk.DrawingArea):
    """See the module docstring. Box ids are strings; ``pos`` holds each box's top-left corner
    in board units (1 unit = 1 px at zoom 1); ``ids`` is the drawing order (the last on top)."""

    BOX_W, BOX_H = 230.0, 64.0
    SNAP = 10.0
    DIM = 0.22                           # what isn't picked out

    def __init__(self, on_select, on_open, on_moved, on_link):
        super().__init__(hexpand=True, vexpand=True)
        self.on_select, self.on_open, self.on_moved, self.on_link = on_select, on_open, on_moved, on_link
        self.link_hover = self.link_sel = None   # (from, to)
        self._curves: dict = {}          # (from, to) -> ([sample points], label point)
        self.pos: dict = {}              # id -> (x, y) top-left, board units
        self.ids: list = []              # boxes shown
        self.selected = self.hover = None
        self.marked: set | None = None   # a filter's boxes; None = no filter
        self.zoom, self.pan = 1.0, [40.0, 40.0]
        self._fitted = False
        self._drag = None                # ("box", id, start x, y) | ("pan", pan x, y)
        self._moved = False
        self.style = paint.Style()
        self._backdrop = None
        self.set_draw_func(lambda _a, cr, w, h: self._draw(cr, w, h))
        self.set_has_tooltip(True)
        self._tip_id = self.connect("query-tooltip", self._tooltip)
        click = Gtk.GestureClick()
        click.connect("pressed", self._pressed)
        click.connect("released", self._released)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", self._drag_end)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self._set_hover(None))
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._scroll)
        self._pointer = (0.0, 0.0)
        self._controllers = [click, drag, motion, scroll]
        for c in self._controllers:
            self.add_controller(c)

    def detach(self) -> None:
        """Drop what GTK holds that points back here (see GraphPage.release)."""
        for c in self._controllers:
            self.remove_controller(c)
        self._controllers = []
        self.disconnect(self._tip_id)
        self.set_draw_func(_no_draw)
        self.on_select = self.on_open = self.on_moved = self.on_link = _no_draw

    def freeze(self) -> None:
        """Nothing runs on its own here; kept for the page's pause()."""

    # -- for subclasses -------------------------------------------------------- #
    def size(self, i) -> tuple:
        """A box's width and height in board units."""
        return self.BOX_W, self.BOX_H

    def fit_top(self) -> float:
        """Room kept clear at the top when fitting (a breadcrumb sits there in some views)."""
        return 36.0

    def ready(self) -> bool:
        """False while there is nothing to draw yet (the empty text shows instead)."""
        return True

    def empty_text(self) -> str:
        return ""

    def can_drag(self, i) -> bool:
        return True

    def dim(self) -> float:
        return self.DIM

    def idle_lit(self):
        """What is lit when nothing is hovered or selected: None = everything."""
        return self.marked

    def _edges(self) -> list:
        """[(from id, to id, line object)] to draw now."""
        return []

    def line_colour(self, e) -> tuple:
        return TEXT_DIM

    def line_width(self, e, hot: bool) -> float:
        return 2.2 if hot else 1.2

    def line_dash(self, e):
        return None

    def line_reversed(self, e) -> bool:
        """True: the arrow points at the line's first box instead of its second."""
        return False

    def line_two_way(self, e) -> bool:
        """True: an arrowhead at both ends (things pass both ways)."""
        return False

    def draw_box(self, cr, i, alpha, selected, focused, z) -> None:
        pass

    def draw_over(self, cr, edges, hot, ports, z) -> None:
        """Drawn over everything (line labels)."""

    def box_tip(self, i) -> str | None:
        return None

    def link_tip(self, lk) -> str:
        return ""

    # -- view ------------------------------------------------------------------ #
    def fit(self) -> None:
        w, h = self.get_width(), self.get_height()
        if not self.ids or w <= 0:
            return
        x0 = min(self.pos[i][0] for i in self.ids)
        y0 = min(self.pos[i][1] for i in self.ids)
        x1 = max(self.pos[i][0] + self.size(i)[0] for i in self.ids)
        y1 = max(self.pos[i][1] + self.size(i)[1] for i in self.ids)
        m, bottom = 36, 64               # the bottom keeps clear of the key and the zoom buttons
        top = self.fit_top()
        z = min((w - 2 * m) / max(x1 - x0, 1), (h - top - bottom) / max(y1 - y0, 1), 1.25)
        self.zoom = max(0.3, z)
        self.pan = [(w - (x1 - x0) * self.zoom) / 2 - x0 * self.zoom,
                    top + (h - top - bottom - (y1 - y0) * self.zoom) / 2 - y0 * self.zoom]
        self._fitted = True
        self.queue_draw()

    def zoom_step(self, direction: int) -> None:
        self._zoom_at(self.get_width() / 2, self.get_height() / 2, 1.15 if direction > 0 else 1 / 1.15)

    def _zoom_at(self, mx, my, k) -> None:
        z = max(0.3, min(3.0, self.zoom * k))
        wx, wy = (mx - self.pan[0]) / self.zoom, (my - self.pan[1]) / self.zoom
        self.zoom = z
        self.pan = [mx - wx * z, my - wy * z]
        self.queue_draw()

    # -- geometry ------------------------------------------------------------ #
    def _rect(self, i):
        x, y = self.pos[i]
        w, h = self.size(i)
        z = self.zoom
        return x * z + self.pan[0], y * z + self.pan[1], w * z, h * z

    def box_at(self, x, y):
        for i in reversed(self.ids):     # the last drawn is on top
            bx, by, bw, bh = self._rect(i)
            if bx <= x <= bx + bw and by <= y <= by + bh:
                return i
        return None

    def _ports(self, edges):
        """Where each line leaves and enters: the facing sides, spread along the side in the order
        of the other ends, so lines into one box fan out instead of meeting in a point."""
        side = {}
        for a, b, _ln in edges:
            ax, _, aw, _ = self._rect(a)
            bx, _, bw, _ = self._rect(b)
            if bx >= ax + aw:
                sa, sb = "r", "l"
            elif bx + bw <= ax:
                sa, sb = "l", "r"
            elif self._rect(b)[1] >= self._rect(a)[1]:   # same column, going down: loop out right
                sa, sb = "r", "r"
            else:                        # same column, going up: loop out left (half the tangle each side)
                sa, sb = "l", "l"
            side[(a, b)] = (sa, sb)
        slots = {}
        for (a, b), (sa, sb) in side.items():
            slots.setdefault((a, sa), []).append((self._rect(b)[1], (a, b), 0))
            slots.setdefault((b, sb), []).append((self._rect(a)[1], (a, b), 1))
        where = {}
        for (box, s), items in slots.items():
            items.sort()
            x, y, w, h = self._rect(box)
            for k, (_, e, end) in enumerate(items):
                py = y + h * (k + 1) / (len(items) + 1)
                where[(e, end)] = (x + w if s == "r" else x, py, 1 if s == "r" else -1)
        return where

    # -- input --------------------------------------------------------------- #
    def _pressed(self, _g, n_press, x, y):
        if n_press == 1:                 # remembered: the first click may change what is shown, so
            self._press_box = self.box_at(x, y)   # the box under the second one may be another
        elif n_press == 2:
            i = getattr(self, "_press_box", None) or self.box_at(x, y)
            if i:
                self.on_open(i)

    def _released(self, _g, n_press, x, y):
        if n_press == 1 and not self._moved:
            i = self.box_at(x, y)
            lk = None if i else self.link_at(x, y)
            if lk:
                self.on_link(lk)
            else:
                self.on_select(i)

    def link_at(self, x, y):
        """The line under the pointer (within 6 px), or None."""
        best, bd = None, 36.0
        for key, (pts, _mid) in self._curves.items():
            for px, py in pts:
                d = (px - x) ** 2 + (py - y) ** 2
                if d < bd:
                    best, bd = key, d
        return best

    def _drag_begin(self, _g, x, y):
        self._moved = False
        i = self.box_at(x, y)
        if i and not self.can_drag(i):
            i = None
        if i:
            self._drag = ("box", i, *self.pos[i])
            self.ids.remove(i)           # draw it last: on top while it moves
            self.ids.append(i)
        else:
            self._drag = ("pan", *self.pan)

    def _drag_update(self, _g, dx, dy):
        if not self._drag:
            return
        if abs(dx) + abs(dy) > 3:
            self._moved = True
        if self._drag[0] == "box":
            _, i, x0, y0 = self._drag
            self.pos[i] = (x0 + dx / self.zoom, y0 + dy / self.zoom)
            self.set_cursor_from_name("grabbing")
        else:
            _, px, py = self._drag
            self.pan = [px + dx, py + dy]
        self.queue_draw()

    def _drag_end(self, _g, _dx, _dy):
        d, self._drag = self._drag, None
        if d and d[0] == "box" and not self._moved and d[1] in self.pos:
            self.pos[d[1]] = (d[2], d[3])            # a nudge under 3 px is a click: put it back
            self.queue_draw()
        elif d and d[0] == "box" and self._moved:
            i = d[1]
            x, y = self.pos[i]
            self.pos[i] = (round(x / self.SNAP) * self.SNAP, round(y / self.SNAP) * self.SNAP)
            self.set_cursor_from_name("pointer")
            self.on_moved(i, self.pos[i])
            self.queue_draw()

    def _motion(self, _c, x, y):
        self._pointer = (x, y)
        if not self._drag:
            i = self.box_at(x, y)
            self._set_hover(i, None if i else self.link_at(x, y))

    def _set_hover(self, i, link=None):
        if i != self.hover or link != self.link_hover:
            self.hover, self.link_hover = i, link
            self.set_cursor_from_name("pointer" if i or link else None)
            self.queue_draw()

    def _scroll(self, _c, _dx, dy):
        mx, my = self._pointer
        self._zoom_at(mx, my, 1 / 1.12 if dy > 0 else 1.12)
        return True

    def _tooltip(self, _w, x, y, _kbd, tooltip):
        i = self.box_at(x, y)
        if i:
            t = self.box_tip(i)
            if t:
                tooltip.set_text(t)
                return True
            return False
        lk = self.link_at(x, y)
        t = self.link_tip(lk) if lk else ""
        if not t:
            return False
        tooltip.set_text(t)
        return True

    # -- drawing ------------------------------------------------------------- #
    def _lit(self, edges):
        if self.link_hover or self.link_sel:
            return None, set(self.link_hover or self.link_sel)
        focus = self.hover if self.hover in self.pos else self.selected
        focus = focus if focus in self.pos else None
        if focus:
            return focus, {focus} | {b for a, b, _ in edges if a == focus} | {a for a, b, _ in edges if b == focus}
        return None, self.idle_lit()

    def _draw(self, cr, w, h):
        try:
            self._paint(cr, w, h)
        except Exception:
            traceback.print_exc()

    def _paint(self, cr, w, h):
        sf = self.get_scale_factor()
        if not self._backdrop or self._backdrop[0] != (w, h, sf):
            self._backdrop = ((w, h, sf), paint.backdrop(w, h, sf, self.style))
        paint.blit(cr, self._backdrop[1], 0, 0, w, h)
        if not self.ready() or not self.ids:
            _text(cr, self.empty_text(), w / 2, h / 2, _fs(13), TEXT_DIM, "center")
            return
        if not self._fitted:
            self.fit()
        st = self.style
        z = self.zoom
        dim = self.dim()

        # lines first, under the boxes; the picked-out ones last, brighter and wider
        edges = self._edges()
        focus, lit = self._lit(edges)
        ports = self._ports(edges)
        self._curves = {}
        hot = []
        for e in edges:
            a, b, _ln = e
            key = (a, b)
            if key in (self.link_hover, self.link_sel) or (focus in (a, b) and not self.link_hover):
                hot.append(e)
                continue
            on = lit is None or (a in lit and b in lit)
            col = paint.over(st.bg, self.line_colour(e),
                             (0.5 if on else 0.5 * dim) if not focus and not self.link_hover else 0.5 * dim)
            self._link(cr, e, ports, col, self.line_width(e, False), z)
        for e in hot:
            self._link(cr, e, ports, self.line_colour(e), self.line_width(e, True), z)

        for i in self.ids:
            on = lit is None or i in lit
            self.draw_box(cr, i, 1.0 if on else dim, i == self.selected, i == focus, z)
        self.draw_over(cr, edges, hot, ports, z)

    def _link(self, cr, e, ports, col, width, z):
        a, b, _ln = e
        p0, p1 = ports[((a, b), 0)], ports[((a, b), 1)]
        if self.line_reversed(e):
            p0, p1 = p1, p0
        (x0, y0, d0), (x1, y1, d1) = p0, p1
        reach = max(40 * z, abs(x1 - x0) * 0.45)
        c0 = (x0 + d0 * reach, y0)
        c1 = (x1 + d1 * reach, y1)
        self._curves[(a, b)] = ([_bez((x0, y0), c0, c1, (x1, y1), k / 24) for k in range(25)],
                                _bez((x0, y0), c0, c1, (x1, y1), 0.5))
        cr.set_source_rgb(*col[:3])
        cr.set_line_width(width)
        dash = self.line_dash(e)
        if dash:
            cr.set_dash([d * max(z, 0.5) for d in dash])
        cr.move_to(x0, y0)
        cr.curve_to(*c0, *c1, x1, y1)
        cr.stroke()
        if dash:
            cr.set_dash([])
        # the arrowhead at the far end, along the curve's last tangent (and at the near end too
        # when things pass both ways)
        size = max(5.0, 7 * z)
        heads = [(x1, y1, math.atan2(y1 - c1[1], x1 - c1[0]))]
        if self.line_two_way(e):
            heads.append((x0, y0, math.atan2(y0 - c0[1], x0 - c0[0])))
        for hx, hy, ang in heads:
            cr.move_to(hx, hy)
            cr.line_to(hx - size * math.cos(ang - 0.45), hy - size * math.sin(ang - 0.45))
            cr.line_to(hx - size * math.cos(ang + 0.45), hy - size * math.sin(ang + 0.45))
            cr.close_path()
            cr.fill()
