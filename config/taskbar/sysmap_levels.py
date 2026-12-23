"""SYSTEM › LEVELS: the system map one level at a time (sysmap_view.MapPane shows it).

1. the areas (map/areas.md) as boxes, joined by what their modules pass to each other;
2. an area: its modules and their connections, the areas they connect to at the sides (what it needs
   on the left, what needs it on the right, as in FLOW);
3. a module: its features as cards;
4. a feature: the parts inside it, as deep as the note goes;
5. a part: what it does and its files, checked (the last level, sysmap_view.StepCards, which draws
   levels 3-5 and WORKFLOWS alike).

``Levels.at`` is where you are: (area id | None, app id | None, path in the app's features). The
boards are computed, never saved, and draw only on a change: 0 frames at rest. Arrow keys move
between the boxes, Enter opens one, Alt+← goes up (MapPane's key handler).
"""
from __future__ import annotations

import math
import traceback
from dataclasses import dataclass, field

import cairo
from gi.repository import Gdk, GLib, Gtk

import notegraph_paint as paint
import sysmap_core as core
from boxboard import _fit_text
from charts import _fs
from gui import btn, hbox, vbox
from notegraph_view import label
from stats_view import AMBER, FONT, GREEN, RED, TEXT, TEXT_DIM, _rounded, _text
from sysmap_view import (BOX_H, BOX_W, LINK_COLOURS, LINK_GLYPH, StepCards, SystemBoard, dot, esc, fill_trail,
                         kind_colour, zoom_buttons)

AREA = "@"                         # an area's box id is AREA + its id (no app id starts with it)
AREA_W, AREA_H = 290.0, 96.0       # board units
SIDE_W, SIDE_H = 210.0, 56.0       # level 2: the areas at the sides
COL_GAP, ROW_GAP = 130.0, 64.0
MOD_GAP, MOD_ROW = 120.0, 26.0
SIDE_GAP = 150.0
MOD_ROWS = 5                       # a column of modules is at most this long


@dataclass
class Wire:
    """One line on a level board: every connection between its two boxes."""
    links: list = field(default_factory=list)        # [(needer, needed, Link)]
    fwd: bool = False                                # something passes from the first box to the second
    back: bool = False

    def add(self, link: tuple, needer_first: bool) -> None:
        self.links.append(link)
        if (link[2].type in core.LINK_FORWARD) == needer_first:
            self.fwd = True
        else:
            self.back = True

    # what SystemBoard's line and label drawing reads
    @property
    def type(self) -> str:
        kinds = {ln.type for _a, _b, ln in self.links}
        return kinds.pop() if len(kinds) == 1 else f"{len(self.links)} connections"

    @property
    def text(self) -> str:
        if len(self.links) == 1:
            return self.links[0][2].text
        return f"{len(self.links)} connections" if self.type in LINK_COLOURS else ""

    @property
    def via(self) -> list:
        return self.links[0][2].via if len(self.links) == 1 else []


class LevelBoard(SystemBoard):
    """Levels 1 and 2. ``on_select`` gets a pressed box's id, ``on_link`` a pressed line's two ends."""

    def __init__(self, on_select, on_link):
        super().__init__(on_select, lambda _i: None, lambda *_a: None, on_link)
        self.area = None                 # the area open, or None for all of them
        self.wires: dict = {}            # (box, box) -> Wire
        self.marks: set | None = None    # a filter's apps
        self._key = None                 # what was last fitted
        self.set_focusable(True)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._keyed)
        self.add_controller(keys)
        self._controllers.append(keys)

    # -- what to show -------------------------------------------------------- #
    def show_level(self, report, area) -> None:
        self.report, self.area = report, area
        self.wires = {}
        apps = report.map.apps
        if area is None:
            self._areas()
        else:
            self._modules(area)
        box = {i: AREA + a.area if area is None or a.area != area else i for i, a in apps.items()}
        order = {i: n for n, i in enumerate(self.ids)}
        for i, a in apps.items():
            for ln in a.links:
                x, y = box[i], box.get(ln.to)
                if y is None or x == y or (x[0] == AREA and y[0] == AREA and area is not None):
                    continue             # inside one area, or between two of the side areas
                first = order[x] < order[y]
                self.wires.setdefault((x, y) if first else (y, x), Wire()).add((i, ln.to, ln), first)
        self.ids = [i for i in self.ids if i in self.pos]
        if self.selected not in self.pos:
            self.selected = None
        if self.hover not in self.pos:
            self.hover = None
        if self.link_hover not in self.wires:
            self.link_hover = None
        if self.link_sel not in self.wires:
            self.link_sel = None
        self.set_marks(self.marks)
        key = (area, len(self.ids))
        if key != self._key:             # another level: fit it; a rebuild keeps the view
            self._key = key
            self._fitted = False
            if self.get_width() > 0:
                self.fit()
        self.queue_draw()

    def _areas(self) -> None:
        self.ids = [AREA + a.id for a in self.report.map.areas]
        cols = 2 if len(self.ids) <= 4 else 3
        self.pos = {i: ((n % cols) * (AREA_W + COL_GAP), (n // cols) * (AREA_H + ROW_GAP))
                    for n, i in enumerate(self.ids)}

    def _modules(self, area) -> None:
        """Its modules in columns, what the others rest on to the left; the areas they connect to at
        the sides, level with the modules they are joined to."""
        apps = self.report.map.apps
        mine = core.in_area(self.report, area)
        inside = {i: [ln.to for ln in apps[i].links if ln.to in mine] for i in mine}
        depth = {i: 0 for i in mine}
        for _ in mine:                   # settles in len(mine) rounds; a loop just stops there
            for i in mine:
                depth[i] = min(len(mine), max([depth[j] + 1 for j in inside[i]], default=0))
        rank = sorted(mine, key=lambda i: depth[i])      # few columns, so the boxes stay readable
        per = math.ceil(len(rank) / (1 if len(rank) <= 2 else max(2, math.ceil(len(rank) / MOD_ROWS))))
        cols = [rank[k:k + per] for k in range(0, len(rank), per)]
        self.pos = {}
        for c, col in enumerate(cols):
            for n, i in enumerate(col):
                self.pos[i] = (c * (BOX_W + MOD_GAP), (n - (len(col) - 1) / 2) * (BOX_H + MOD_ROW))
        needs, needed, joined = {}, {}, {}
        for i, a in apps.items():
            for ln in a.links:
                if ln.to not in apps or a.area == apps[ln.to].area or area not in (a.area, apps[ln.to].area):
                    continue
                here, other, count = (i, apps[ln.to].area, needs) if a.area == area else (ln.to, a.area, needed)
                count[other] = count.get(other, 0) + 1
                joined.setdefault(other, []).append(here)
        right = len(cols) * (BOX_W + MOD_GAP) - MOD_GAP + SIDE_GAP
        for x, side in ((-SIDE_GAP - SIDE_W, [o for o in joined if needs.get(o, 0) >= needed.get(o, 0)]),
                        (right, [o for o in joined if needs.get(o, 0) < needed.get(o, 0)])):
            side.sort(key=lambda o: sum(self.pos[i][1] for i in joined[o]) / len(joined[o]))
            top = (BOX_H - SIDE_H) / 2
            for n, o in enumerate(side):
                self.pos[AREA + o] = (x, top + (n - (len(side) - 1) / 2) * (SIDE_H + MOD_ROW + 10))
        self.counts = (needs, needed)
        self.ids = [i for i in self.pos if i[0] == AREA] + mine

    def set_marks(self, apps: set | None) -> None:
        self.marks = apps
        self.marked = None
        if apps is not None and self.report:
            owner = self.report.map.apps
            self.marked = set(apps) | {AREA + owner[i].area for i in apps if i in owner}
        self.queue_draw()

    # -- keyboard ------------------------------------------------------------ #
    def _keyed(self, _c, kv, _code, state) -> bool:
        if state & Gtk.accelerator_get_default_mod_mask():
            return False
        if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space) and self.selected:
            self.on_select(self.selected)
            return True
        way = {Gdk.KEY_Left: (-1, 0), Gdk.KEY_Right: (1, 0), Gdk.KEY_Up: (0, -1), Gdk.KEY_Down: (0, 1)}.get(kv)
        if not way or not self.ids:
            return False
        self.pick(self._next(way))
        return True

    def _next(self, way):
        """The nearest box that way; the first of the main boxes when none is picked."""
        if self.selected not in self.pos:
            return next((i for i in self.ids if self.area is None or i[0] != AREA), self.ids[0])
        mid = lambda i: (self.pos[i][0] + self.size(i)[0] / 2, self.pos[i][1] + self.size(i)[1] / 2)
        x, y = mid(self.selected)
        best, cost = self.selected, math.inf
        for i in self.ids:
            dx, dy = mid(i)[0] - x, mid(i)[1] - y
            ahead, off = dx * way[0] + dy * way[1], abs(dx * way[1]) + abs(dy * way[0])
            if i != self.selected and ahead > 1 and ahead + 2 * off < cost:
                best, cost = i, ahead + 2 * off
        return best

    def pick(self, i) -> None:
        self.selected = i if i in self.pos else None
        self.link_sel = None
        self.queue_draw()

    # -- BoxBoard / SystemBoard hooks ----------------------------------------- #
    def size(self, i) -> tuple:
        if i[0] != AREA:
            return BOX_W, BOX_H
        return (AREA_W, AREA_H) if self.area is None else (SIDE_W, SIDE_H)

    def can_drag(self, i) -> bool:
        return False

    def dim(self) -> float:
        return 0.4

    def _edges(self):
        return [(a, b, w) for (a, b), w in self.wires.items()] if self.report else []

    def line_width(self, e, hot: bool) -> float:
        return (1.8 if hot else 1.0) + 0.4 * min(len(e[2].links), 8)

    def line_reversed(self, e) -> bool:
        return e[2].back and not e[2].fwd

    def line_two_way(self, e) -> bool:
        return e[2].back and e[2].fwd

    def name(self, i) -> str:
        return core.find_area(self.report, i[1:]).name if i[0] == AREA else self.report.map.apps[i].name

    def box_tip(self, i) -> str | None:
        r = self.report
        if i[0] != AREA:
            a = r.map.apps[i]
            return f"{a.name}\n{a.summary}\npress: go into it"
        a = core.find_area(r, i[1:])
        return "\n".join([a.name, a.text, "", *(r.map.apps[x].name for x in core.in_area(r, a.id)),
                          "", "press: go into it"])

    def link_tip(self, lk) -> str:
        w = self.wires.get(lk)
        if not w:
            return ""
        apps = self.report.map.apps
        lines = [f"{apps[a].name} needs {apps[b].name} · {ln.type}" + (f": {ln.text}" if ln.text else "")
                 for a, b, ln in w.links[:8]]
        if len(w.links) > 8:
            lines.append(f"… and {len(w.links) - 8} more")
        return "\n".join(lines + ["press: show in the sidebar"])

    # -- drawing ------------------------------------------------------------- #
    def draw_box(self, cr, i, alpha, selected, focused, z) -> None:
        if i[0] != AREA:
            super().draw_box(cr, i, alpha, selected, focused, z)
            return
        r, st = self.report, self.style
        a, mine = core.find_area(r, i[1:]), core.in_area(r, i[1:])
        big = self.area is None
        x, y, w, h = self._rect(i)
        rad = max(3.0, min(st.rounding, 10.0) * z)
        if alpha < 0.999:
            cr.save()
            cr.rectangle(x - 2, y - 2, w + 4, h + 4)
            cr.clip()
            cr.push_group()
        _rounded(cr, x, y, w, h, rad)
        cr.set_source_rgb(*paint.over(st.bg, TEXT, 0.09 if focused else 0.05 if big else 0.02)[:3])
        cr.fill_preserve()
        cr.save()
        cr.clip()
        for n, k in enumerate(mine):     # the left edge: a stretch per module, in its kind's colour
            cr.rectangle(x, y + h * n / len(mine), 4 * z, h / len(mine) + 0.5)
            cr.set_source_rgb(*kind_colour(r.map.apps[k].kind)[:3])
            cr.fill()
        cr.restore()
        _rounded(cr, x, y, w, h, rad)
        cr.set_source_rgb(*(st.fg[:3] if selected else paint.over(st.bg, TEXT, 0.6 if focused else 0.18)[:3]))
        cr.set_line_width(1.6 if selected else 1.0)
        cr.stroke()

        pad = 14 * z
        small = _fs(11) * z
        down = sum(1 for k in mine if r.apps[k].down)
        todo = sum(r.apps[k].needs_review for k in mine)
        plain = lambda: (cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL),
                         cr.set_font_size(small))
        right, top = x + w - pad * 0.7, y + h * (0.30 if big else 0.42)
        for t, c in ((f"● {todo}", AMBER), (f"● {down}", RED)) if big else ():
            if t == "● 0":
                continue
            _text(cr, t, right, top, small, c, "right")
            plain()
            right -= cr.text_extents(t).x_advance + 10 * z
        size = _fs(15 if big else 13) * z
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(size)
        _text(cr, _fit_text(cr, a.name, right - x - pad), x + pad, top, size, TEXT, bold=True)
        if big:
            fresh = any(k in self.recent for k in mine)
            sub = f"{len(mine)} module{'s' if len(mine) != 1 else ''}  ›"
            sx = x + pad
            if fresh:
                _text(cr, "●", sx, y + h * 0.56, small, GREEN)
                plain()
                sx += cr.text_extents("● ").x_advance
            _text(cr, sub, sx, y + h * 0.56, small, TEXT)
            plain()
            names = _fit_text(cr, ", ".join(r.map.apps[k].name for k in mine), w - pad * 2)
            _text(cr, names, x + pad, y + h * 0.82, small, TEXT_DIM)
        else:
            needs, needed = self.counts
            n, m = needs.get(a.id, 0), needed.get(a.id, 0)
            sub = " · ".join(t for t in (f"{n} needed here" if n else "", f"needs {m}" if m else "") if t)
            plain()
            _text(cr, _fit_text(cr, sub + "  ›", w - pad * 2), x + pad, y + h * 0.76, small, TEXT_DIM)
        if alpha < 0.999:
            cr.pop_group_to_source()
            cr.paint_with_alpha(alpha)
            cr.restore()


class Levels:
    """The LEVELS half of MapPane's SYSTEM view: ``root`` (the board or the cards), ``trail`` and
    ``hint`` (for the tools row). Its state is ``at``; everything else is read from the pane."""

    def __init__(self, pane):
        self.pane = pane
        self.at = (None, None, ())
        self.names: list = []            # the names along the path: a note edit may move them
        self._sig = self._drawn = self._focus = None
        self.trail = hbox(6)
        self.hint = label("", "hint")
        self.root = Gtk.Stack(hhomogeneous=False, vexpand=True)

        self.board = LevelBoard(self._pressed, self._wire_pressed)
        self.board.set_size_request(400, 300)
        canvas = Gtk.Overlay()
        canvas.set_child(self.board)
        canvas.add_overlay(zoom_buttons(self.board, "Press a box to go into it · arrow keys move, Enter opens · "
                                        "Alt+← goes back · drag to pan · scroll to zoom"))
        self.key = label("", "hint graph-key")
        self.key.set_can_target(False)
        self.key.set_halign(Gtk.Align.START)
        self.key.set_valign(Gtk.Align.END)
        canvas.add_overlay(self.key)
        self.root.add_named(canvas, "board")

        self.box = vbox(14)
        self.box.set_margin_end(10)
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.scroll.set_overlay_scrolling(False)
        self.scroll.set_child(self.box)
        self.scroll.set_focusable(True)  # holds the focus while the cards are replaced
        self.root.add_named(self.scroll, "cards")
        self.cards = StepCards(pane, self.box, lambda app, path: self.go(None, app, path))

    # -- going in and out ------------------------------------------------------ #
    def go(self, area, app=None, path=(), back_from=None) -> None:
        """Open an area, a module, or what is at ``path`` in its features; nothing = all the areas.
        ``back_from``: what was just left, which gets the focus. Drawn when idle: this runs in the
        handler of a button the redraw removes."""
        r = self.pane.report
        if not r or (app and app not in r.map.apps):
            return
        if app:
            area = r.map.apps[app].area
        self.at = (area, app, tuple(path))
        self.names = [core.find_step(r.map.apps[app], path[:k]).name for k in range(1, len(path) + 1)] if app else []
        self.cards.moved()
        self.pane.level_moved(app)
        GLib.idle_add(self._draw, back_from)

    def _draw(self, back_from) -> bool:
        if not self.pane or getattr(self.pane, "_released", False):
            return False
        try:
            self._focus = back_from or "first"
            self.fill()
            self.pane._sync_list(scroll=True)
            self.pane._show_card()
        except Exception:
            traceback.print_exc()
        return False

    def up(self) -> bool:
        area, app, path = self.at
        if path:
            self.go(area, app, path[:-1], back_from=path)
        elif app:
            self.go(area, back_from=app)
        elif area:
            self.go(None, back_from=AREA + area)
        else:
            return False
        return True

    def _pressed(self, i) -> None:
        self.board.grab_focus()          # so the keys work after a mouse press, on the next level too
        if i is None:
            if self.board.selected or self.board.link_sel:
                self.board.pick(None)
                self.pane.wire_picked(None)
        elif i[0] == AREA:
            self.go(i[1:])
        else:
            self.go(None, i)

    def _wire_pressed(self, key) -> None:
        self.board.selected = None
        self.board.link_sel = key
        self.board.queue_draw()
        self.pane.wire_picked(key)

    def about(self) -> str:
        """Where you are, in words."""
        area, app, _path = self.at
        r = self.pane.report
        out = [core.find_area(r, area).name] if area else []
        return " › ".join(["System", *out, *([r.map.apps[app].name] if app else []), *self.names])

    def _check(self) -> None:
        """After a rebuild: the same place, found by name when an edit moved it, or the nearest level
        above it that is still there."""
        r = self.pane.report
        area, app, path = self.at
        if app and app not in r.map.apps:
            app, path, self.names = None, (), []
        if app:
            area = r.map.apps[app].area
            at, out = r.map.apps[app].steps, []
            for n, name in zip(path, self.names):
                st = next((x for x in at if x.n == n and x.name == name), None) \
                    or next((x for x in at if x.name == name), None)
                if st is None:
                    break
                out.append(st.n)
                at = st.children
            path, self.names = tuple(out), self.names[:len(out)]
        elif area and not core.find_area(r, area):
            area = None
        self.at = (area, app, path)

    # -- the screens ----------------------------------------------------------- #
    def fill(self) -> None:
        r = self.pane.report
        if not r:
            return
        self._check()
        area, app, path = self.at
        focus, self._focus = self._focus, None
        root = self.root.get_root()
        held = root.get_focus() if root else None
        inside = held is not None and any(held.is_ancestor(x) or held is x for x in
                                          (self.root, self.trail, self.pane.card))
        if not app:
            self._sig = None
            self.board.recent = self.pane.view.recent
            self.board.selected = None if focus else self.board.selected
            self.board.show_level(r, area)
            self._set_key()
            if inside and self.root.get_mapped():
                self.root.set_visible_child_name("board")
                self.board.grab_focus()
                if focus and focus != "first" and root.get_focus_visible():
                    self.board.pick(focus)
            self.root.set_visible_child_name("board")
            self._fill_trail()
            self.hint.set_text("Press a box to go into it" + (" · Alt+← back" if area else ""))
            return
        a, state = r.map.apps[app], r.apps[app]
        st = core.find_step(a, path) if path else None
        files = self.cards.via_rows(st) if st and not st.children else ()
        sig = (self.at, core.find_area(r, area).name, files, a.name, a.summary, repr(a.steps), tuple(r.parts[app].items()),
               tuple((f.why, f.reviewed) for f in state.features), tuple((i, x.name, x.kind) for i, x in r.map.apps.items()))
        if sig == self._sig and not focus:
            return
        adj = self.scroll.get_vadjustment()
        keep = adj.get_value() if self._drawn == self.at else 0.0
        self._sig, self._drawn = sig, self.at
        self.root.set_visible_child_name("cards")
        if inside:
            self.scroll.grab_focus()     # never remove the widget that has the focus
        self.cards.clear()
        self._fill_trail()
        self.hint.set_text("Press a card to go into it · Alt+← back" if st is None or st.children else "Alt+← back")
        if st is None:
            self.cards.heading(a.name, a.summary)
            if a.steps:
                self.cards.chain(a, a.steps, r.parts[app], state=self._state_line(state), noun="part")
            else:
                self.box.append(label("No features listed yet: add them under ## Features in its note.", "hint"))
        elif st.children:
            self.cards.heading(st.name, st.text, "goes through " + ", ".join(st.via) if st.via else "")
            self.cards.chain(a, st.children, r.parts[app], noun="part")
        else:
            self.cards.last_step(a, st, files, r.parts[app], noun="part")
        if inside and focus:
            self.cards.focus(focus)
        GLib.idle_add(lambda: adj.set_value(min(keep, max(0.0, adj.get_upper() - adj.get_page_size()))) or False)

    @staticmethod
    def _state_line(state):
        """For a feature's card: its review state."""
        def line(s):
            f = state.features[s.n - 1]
            if f.why in ("old", "changed"):
                return dot(AMBER, "recheck")
            return "not checked" if f.why else dot(GREEN, "✓")
        return line

    def _fill_trail(self) -> None:
        r = self.pane.report
        area, app, path = self.at
        stops = [("System", lambda: self.go(None, back_from=AREA + area if area else None))]
        if area:
            stops.append((core.find_area(r, area).name, lambda: self.go(area, back_from=app)))
        if app:
            stops.append((r.map.apps[app].name, lambda: self.go(area, app, back_from=path[:1])))
        for k, n in enumerate(self.names, 1):
            stops.append((n, lambda k=k: self.go(area, app, path[:k], back_from=path[:k + 1])))
        fill_trail(self.trail, stops)

    def _set_key(self) -> None:
        text = "   ".join(dot(LINK_COLOURS[t], LINK_GLYPH.get(t, "━━")) + f" {esc(t)}" for t in core.LINK_TYPES[:-1])
        self.key.set_markup(f"{dot(RED)} n down   {dot(AMBER)} n to recheck   {dot(GREEN)} changed in "
                            f"{self.pane.recent_days} d   ·   {text}   ·   thicker = more connections")

    def release(self) -> None:
        self.board.detach()
        self.board.report, self.board._backdrop = None, None
        self.board.wires, self.board.pos, self.board.ids, self.board._curves = {}, {}, [], {}
        self.board.workflows = {}
        self.cards.release()
        self.pane = None
