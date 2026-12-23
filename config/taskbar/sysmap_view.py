"""The System map, inside the Note graph page: SYSTEM (what has been built, as boxes on a board
joined by typed connection lines, with an app card beside it; LEVELS, the one it opens on, goes in one
level at a time: areas, modules, features, their parts (sysmap_levels.py); FLOW puts one system in the middle
with what it needs and what needs it), WORKFLOWS (routines and data flows, one level at a time: the
workflows, one workflow's steps, what is inside a step, as deep as its note goes) and RULES. The
sidebar of SYSTEM and WORKFLOWS is DETAILS | CLAUDE.

What it shows comes from sysmap_core: the map notes in the vault (what each tool is meant to do)
checked against the machine (keybinds, processes, services, last change, uncommitted files,
CHANGELOG history, review dates). Like the Note graph it never writes inside the vault; editing
stays in Obsidian. The one thing it writes is the review store (a feature marked rechecked).

Staying cheap, like the rest of the page:
* Built on the first switch to SYSTEM or WORKFLOWS; ``tick()`` runs only while it is on screen.
* Every 5 s a signature of the notes, the CHANGELOG and the review store (a few dozen stats). A
  change, or a minute on screen (processes and services move on their own), rebuilds the report
  in a worker thread (about 100 ms) and applies it on the main loop.
* The board (SystemBoard) is arranged, not simulated: columns by kind, rows ordered to keep lines
  short, and boxes stay where you drop them (sysmap-layout.json). It draws only on a change, so
  0 frames at rest.
* No colour literals: kind colours are mixed from the themed palette, tints are alpha(currentColor).
"""
from __future__ import annotations

import math
import os
import subprocess
import threading
import time
import traceback

import gi

gi.require_version("Gtk", "4.0")
import cairo  # noqa: E402
from datetime import date  # noqa: E402

from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

import notegraph_core as ngcore  # noqa: E402
import sysmap_core as core  # noqa: E402
from gui import btn, hbox, vbox  # noqa: E402
import notegraph_paint as paint  # noqa: E402
from boxboard import BoxBoard, _fit_text, place  # noqa: E402
from charts import _draw_self, _fs, _tooltip_self  # noqa: E402
from notegraph_view import (SIDE_WIDTH, CountToggle, SegToggle, Toggle, _mix, ago, caption,  # noqa: E402
                            hexrgb, label, red, segs)
from stats_view import AMBER, BLUE, CLAUDE, FONT, GREEN, RED, TEXT, TEXT_DIM, _rounded, _text  # noqa: E402

SIGNATURE_EVERY = 5               # seconds between note / store signature checks while shown
MACHINE_EVERY = 60                # seconds between rebuilds for the machine's side alone
LIST_HEIGHT = 330                 # APPS gets this much of the right column; the card the rest
HISTORY_SHOWN = 12
REVIEW_LAUNCHER = os.path.expanduser("~/.config/taskbar/sysmap-review")

KIND_COLOURS = {"app": BLUE, "panel": _mix(GREEN, BLUE), "service": GREEN,
                "tool": _mix(AMBER, TEXT), "ai": CLAUDE, "config": _mix(BLUE, RED)}
KIND_NAMES = {"app": "apps", "panel": "panels", "service": "services", "tool": "tools",
              "ai": "AI", "config": "config"}
RULE_COLOURS = {"design": BLUE, "behaviour": GREEN, "safety": RED, "build": AMBER,
                "testing": _mix(BLUE, RED), "other": TEXT_DIM}
WHO_NAMES = {"you": "you", "claude": "Claude", "": "—"}
# connection types: colour, dash (board units), and what the type means
LINK_COLOURS = {"data": BLUE, "style": _mix(BLUE, RED), "opens": GREEN, "controls": AMBER,
                "runs on": TEXT_DIM, "uses": TEXT_DIM}
LINK_DASH = {"style": (7.0, 4.0), "runs on": (2.0, 3.5)}
LINK_GLYPH = {"style": "╌╌", "runs on": "┄┄"}
LINK_MEANING = {"data": "reads or shows its data", "style": "takes its look",
                "opens": "launches or toggles it", "controls": "changes its settings",
                "runs on": "is hosted by it", "uses": "uses it (no type given in the note)"}
RULES_LIST_WIDTH = 270
DIAGRAM_HEIGHT = 210


def kind_colour(kind: str) -> tuple:
    return KIND_COLOURS.get(kind, TEXT_DIM)


def dot(colour: tuple, glyph="●") -> str:
    return f"<span foreground='{hexrgb(colour)}'>{glyph}</span>"


def esc(s: str) -> str:
    return GLib.markup_escape_text(s)


def hypr_exec(cmd: str) -> None:
    """Start something through Hyprland, so it is never the dashboard's child. A window that opens
    on `dash` is sent home with the view by the dashboard's eviction, as Obsidian is."""
    try:
        subprocess.run(["hyprctl", "dispatch", "exec", cmd], capture_output=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        traceback.print_exc()


COLUMN_ORDER = ("app", "panel", "ai", "tool", "service", "config")   # what you use → what it rests on
BOX_W, BOX_H = 230.0, 64.0        # board units (1 unit = 1 px at zoom 1)
COL_GAP, ROW_GAP = 110.0, 22.0
SNAP = 10.0
DIM = 0.22                        # what isn't picked out
FLOW_GAP, FLOW_ROW = 210.0, 30.0  # Flow: room between columns for the line labels; between rows
FLOW_DIM = 0.5                    # Flow: the second step, when nothing is hovered
LABEL_ZOOM = 0.55                 # below this zoom the line labels are left out


def default_layout(r: core.Report) -> dict:
    """Columns by kind, user-facing on the left, foundations on the right; inside a column the
    boxes are ordered to keep lines short (each box near the average row of the boxes it's linked
    to, a few sweeps), so the picture is arranged, not scattered."""
    apps = r.map.apps
    kinds = [k for k in COLUMN_ORDER if any(a.kind == k for a in apps.values())]
    kinds += sorted({a.kind for a in apps.values()} - set(kinds))
    cols = {k: sorted((i for i, a in apps.items() if a.kind == k), key=lambda i: apps[i].name.lower())
            for k in kinds}
    nbrs = {i: set(a.uses) & set(apps) | {j for j, b in apps.items() if i in b.uses} for i, a in apps.items()}
    row = {i: float(n) for k in kinds for n, i in enumerate(cols[k])}
    for _ in range(4):
        for k in kinds:
            def bary(i):
                ns = [row[j] for j in nbrs[i] if apps[j].kind != k]
                return sum(ns) / len(ns) if ns else row[i]
            cols[k].sort(key=lambda i: (bary(i), apps[i].name.lower()))
            for n, i in enumerate(cols[k]):
                row[i] = float(n)
    return {i: (c * (BOX_W + COL_GAP), n * (BOX_H + ROW_GAP))
            for c, k in enumerate(kinds) for n, i in enumerate(cols[k])}


def flow_layout(r: core.Report, fl: dict) -> dict:
    """Flow positions: the system in the middle column, what it needs to the left, what needs it
    to the right, the second step further out. Inner columns are ordered by connection type then
    name; outer ones by the rows they hang off, so the lines cross less."""
    apps = r.map.apps
    rank = {t: n for n, t in enumerate(core.LINK_TYPES)}
    first = {}
    for a, b, ln in fl["edges"]:
        for x in (a, b):
            first.setdefault(x, rank.get(ln.type, 9))
    pos, row = {}, {}
    for c in sorted(fl["cols"], key=lambda c: (abs(c), c)):
        ids = list(fl["cols"][c])
        if abs(c) <= 1:
            ids.sort(key=lambda i: (first.get(i, 9), apps[i].name.lower()))
        else:
            def hang(i):
                ys = [row[x] for a, b, _ in fl["edges"] if i in (a, b) for x in (a, b) if x != i and x in row]
                return sum(ys) / len(ys) if ys else 0.0
            ids.sort(key=lambda i: (hang(i), apps[i].name.lower()))
        for k, i in enumerate(ids):
            row[i] = k - (len(ids) - 1) / 2
            pos[i] = (c * (BOX_W + FLOW_GAP), row[i] * (BOX_H + FLOW_ROW))
    return pos


def _place(pos: dict, ids, defaults: dict) -> dict:
    """Saved positions where there are any; a new app goes to its default spot, moved down
    until it covers no other box."""
    return place(pos, ids, defaults, BOX_W, BOX_H, ROW_GAP)


class SystemBoard(BoxBoard):
    """The apps as boxes on a board, joined by lines: a line is a connection from the map notes,
    coloured and dashed by its type, the arrow showing which way things pass. Nothing moves by
    itself: drag a box to put it somewhere else (it snaps to a 10-unit grid and is remembered),
    drag empty space to pan, scroll to zoom. Click selects, double-click opens the app's note; a
    click on a line picks that connection.

    Flow (``show_flow``): one system in the middle, what it needs on the left, what needs it on
    the right, labelled lines; positions are computed, never saved, and boxes don't drag.
    The board itself (pan, zoom, drag, the lines' shape) is boxboard.BoxBoard, shared with the
    NOTES board. Drawn on demand only: no frame callback, so 0 frames at rest."""

    BOX_W, BOX_H, SNAP, DIM = BOX_W, BOX_H, SNAP, DIM

    def __init__(self, on_select, on_open, on_moved, on_link):
        super().__init__(on_select, on_open, on_moved, on_link)
        self.flow: dict | None = None    # core.flow() while in Flow, else None
        self._flow_key = None            # (focus, depth) last fitted
        self.types_off: set = set()      # connection types switched off
        self.workflows: dict = {}        # (needer, needed) -> [workflow id]
        self.report = None
        self.recent: set = set()
        self.tips: dict = {}

    # -- what to show -------------------------------------------------------- #
    def show(self, report, ids, pos) -> None:
        if self.flow is not None:        # back from Flow: the saved layout, fitted again
            self.flow, self._flow_key, self._fitted = None, None, False
            self.link_hover = None
        held = self._drag[1] if self._drag and self._drag[0] == "box" else None
        held_at = self.pos.get(held)
        self.report, self.ids, self.pos = report, list(ids), dict(pos)
        if held and held_at and held in self.ids:    # a rebuild mid-drag: the box stays in hand
            self.pos[held] = held_at
            self.ids.remove(held)
            self.ids.append(held)
        if self.hover not in self.pos:
            self.hover = None
        if not self._fitted and self.get_width() > 0:
            self.fit()
        self.queue_draw()

    def show_flow(self, report, fl, pos) -> None:
        key = (fl["cols"][0][0], max(abs(c) for c in fl["cols"]))
        self.report, self.flow, self.pos = report, fl, dict(pos)
        self.ids = [i for c in sorted(fl["cols"]) for i in fl["cols"][c]]
        if self.hover not in self.pos:
            self.hover = None
        if key != self._flow_key:        # a new centre or depth: fit it; a rebuild keeps the view
            self._flow_key = key
            self.link_hover = None
            self._fitted = False
            if self.get_width() > 0:
                self.fit()
        self.queue_draw()

    # -- BoxBoard hooks ------------------------------------------------------ #
    def fit_top(self) -> float:
        return 60.0 if self.flow is not None else 36.0   # Flow: clear of the breadcrumb

    def ready(self) -> bool:
        return self.report is not None

    def empty_text(self) -> str:
        return "Reading the map…" if not self.report else "No apps to show"

    def can_drag(self, i) -> bool:
        return self.flow is None         # Flow: computed spots, no drag

    def dim(self) -> float:
        return FLOW_DIM if self.flow is not None else DIM

    def idle_lit(self):
        return None if self.flow is not None else self.marked

    def _edges(self):
        """[(needer, needed, Link)] drawn now: the flow's lines in Flow, else every connection
        between shown boxes; switched-off types left out."""
        if not self.report:
            return []
        shown = set(self.ids)
        if self.flow is not None:
            es = self.flow["edges"]
        else:
            apps = self.report.map.apps
            es = [(i, ln.to, ln) for i in self.ids for ln in apps[i].links if ln.to != i]
        return [e for e in es if e[0] in shown and e[1] in shown and e[2].type not in self.types_off]

    def line_colour(self, e) -> tuple:
        return LINK_COLOURS.get(e[2].type, TEXT_DIM)

    def line_dash(self, e):
        return LINK_DASH.get(e[2].type)

    def line_reversed(self, e) -> bool:
        # what passes goes to the one that needs it (data/style/runs on); opens/controls point at
        # the one acted on
        return e[2].type not in core.LINK_FORWARD

    def draw_box(self, cr, i, alpha, selected, focused, z) -> None:
        self._box(cr, i, self.report.map.apps[i], self.report.apps[i], alpha, selected, focused, z)

    def box_tip(self, i) -> str | None:
        if i not in self.tips:
            return None
        how = ("click: centre the flow on it" if self.flow is not None else
               "click: select · drag: move") + " · double-click: open the note"
        return self.tips[i] + "\n" + how

    def link_tip(self, lk) -> str:
        if not self.report:
            return ""
        apps = self.report.map.apps
        a, b = lk
        ln = next((l for l in apps[a].links if l.to == b), None)
        if not ln:
            return ""
        lines = [f"{apps[a].name} needs {apps[b].name}",
                 f"{ln.type}: {ln.text}" if ln.text else f"{ln.type} ({LINK_MEANING.get(ln.type, '')})"]
        if ln.via:
            lines.append("via " + ", ".join(ln.via))
        wf = self.workflows.get(lk, [])
        if wf:
            lines.append("in workflows: " + ", ".join(self.report.map.workflows[w].name for w in wf
                                                       if w in self.report.map.workflows))
        lines.append("click: show this connection in the card")
        return "\n".join(lines)

    # -- drawing ------------------------------------------------------------- #
    def draw_over(self, cr, edges, hot, ports, z) -> None:
        """Labels over everything: in Flow the lines at the centre (or the picked-out one), on the
        whole map only the hovered or picked line."""
        if z < LABEL_ZOOM:
            return
        flow = self.flow is not None
        centre = self.flow["cols"][0][0] if flow else None
        for e in hot if not flow else edges:
            key = (e[0], e[1])
            if not (key in (self.link_hover, self.link_sel) or (flow and centre in key and not self.link_hover)):
                continue
            if key not in self._curves:
                continue
            if flow and centre in key:   # beside the outer box, where the lines are spread out
                outer = key[1] if key[0] == centre else key[0]
                px, py, d = ports[(key, 0 if outer == key[0] else 1)]
                self._label(cr, e, z, ("left" if d > 0 else "right", px + d * 16 * z, py))
            else:
                mx, my = self._curves[key][1]
                self._label(cr, e, z, ("mid", mx, my))

    def _label(self, cr, e, z, anchor):
        """A small tag on a line: the type and what passes (up to two lines), then via and the
        workflow count. Anchored at its left or right edge beside an outer box, or centred."""
        a, b, ln = e
        st = self.style
        how, ax, ay = anchor
        fs = max(_fs(9), min(_fs(11), _fs(11) * z))
        pad = 5.0
        width = max(90.0, (FLOW_GAP - 44) * z) if self.flow is not None else 240.0
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(fs)
        kw = cr.text_extents(ln.type + "  ").x_advance
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(fs)
        # what passes: wrapped into the width, the first line after the type word, at most two lines
        lines, cur, room = [], "", width - kw
        for word in ln.text.split():
            trial = (cur + " " + word).strip()
            if cur and cr.text_extents(trial).x_advance > room:
                lines.append(cur)
                cur, room = word, width
                if len(lines) == 2:
                    break
            else:
                cur = trial
        if len(lines) < 2 and cur:
            lines.append(cur)
        elif len(lines) == 2 and cur:      # more than fits: the second line ends in …
            lines[1] = _fit_text(cr, lines[1] + " " + cur + " …", width)
        lines = [_fit_text(cr, t, width - (kw if n == 0 else 0)) for n, t in enumerate(lines)] or [""]
        wf = self.workflows.get((a, b), [])
        mark = f"◆ {len(wf)}" if wf else ""      # the board font has no ⟲ (cairo: no fallback)
        mw = cr.text_extents("  " + mark).x_advance if mark else 0.0
        via = _fit_text(cr, "via " + ", ".join(ln.via), width - mw) if ln.via else ""
        widths = [kw + cr.text_extents(lines[0]).x_advance] + [cr.text_extents(t).x_advance for t in lines[1:]]
        if via or mark:
            widths.append((cr.text_extents(via).x_advance if via else 0.0) + mw)
        w = max(widths) + pad * 2
        lh = fs * 1.3
        n = len(lines) + (1 if via or mark else 0)
        h = lh * n + pad * 1.2
        x = ax if how == "left" else ax - w if how == "right" else ax - w / 2
        y = ay - h / 2
        col = LINK_COLOURS.get(ln.type, TEXT_DIM)
        _rounded(cr, x, y, w, h, 4.0)
        cr.set_source_rgb(*paint.over(st.bg, TEXT, 0.08)[:3])
        cr.fill_preserve()
        cr.set_source_rgb(*paint.over(st.bg, col, 0.6)[:3])
        cr.set_line_width(1.0)
        cr.stroke()
        ty = y + pad * 0.6 + lh * 0.8
        _text(cr, ln.type, x + pad, ty, fs, col, bold=True)
        for k, t in enumerate(lines):
            _text(cr, t, x + pad + (kw if k == 0 else 0), ty, fs, TEXT)
            ty += lh
        if via:
            _text(cr, via, x + pad, ty, fs, TEXT_DIM)
        if mark:
            _text(cr, mark, x + w - pad, ty, fs, GREEN, "right")

    def _box(self, cr, i, a, s, alpha, selected, focused, z):
        st = self.style
        x, y, w, h = self._rect(i)
        r = max(3.0, min(st.rounding, 10.0) * z)
        kc = kind_colour(a.kind)
        group = alpha < 0.999            # a dimmed box: drawn into a layer the size of the box
        if group:
            cr.save()
            cr.rectangle(x - 2, y - 2, w + 4, h + 4)
            cr.clip()
            cr.push_group()
        _rounded(cr, x, y, w, h, r)
        cr.set_source_rgb(*paint.over(st.bg, TEXT, 0.09 if focused else 0.05))
        cr.fill_preserve()
        cr.save()
        cr.clip()
        cr.rectangle(x, y, 4 * z, h)     # the kind's colour along the left edge
        cr.set_source_rgb(*kc[:3])
        cr.fill()
        cr.restore()
        _rounded(cr, x, y, w, h, r)
        if selected:
            cr.set_source_rgb(*st.fg[:3])
            cr.set_line_width(1.6)
        else:
            cr.set_source_rgb(*paint.over(st.bg, kc if focused else TEXT, 0.6 if focused else 0.18))
            cr.set_line_width(1.0)
        cr.stroke()

        pad = 14 * z
        badges = []
        if s.down:
            badges.append(("●", RED))
        if s.needs_review:
            badges.append((f"● {s.needs_review}", AMBER))
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(_fs(11) * z)
        bw = sum(cr.text_extents(t).x_advance for t, _ in badges) + 10 * z * len(badges)
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(_fs(13) * z)
        name = _fit_text(cr, a.name, w - pad * 2 - bw)
        _text(cr, name, x + pad, y + h * 0.42, _fs(13) * z, TEXT, bold=True)
        bx = x + w - pad * 0.7
        for t, c in reversed(badges):
            _text(cr, t, bx, y + h * 0.42, _fs(11) * z, c, "right")
            cr.set_font_size(_fs(11) * z)
            bx -= cr.text_extents(t).x_advance + 10 * z
        sub = a.opens[0] if a.opens else a.kind
        sx = x + pad
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(_fs(11) * z)
        if i in self.recent:             # code changed within the recent period
            _text(cr, "●", sx, y + h * 0.75, _fs(11) * z, GREEN)
            cr.set_font_size(_fs(11) * z)
            sx += cr.text_extents("● ").x_advance
        cr.set_font_size(_fs(11) * z)
        _text(cr, _fit_text(cr, sub, x + w - pad - sx), sx, y + h * 0.75, _fs(11) * z, TEXT_DIM)
        if group:
            cr.pop_group_to_source()
            cr.paint_with_alpha(alpha)
            cr.restore()


def _clear_flash(lab) -> bool:
    lab.set_text("")
    return False


def _inline_code(text: str) -> str:
    """Markup for a rule's text: `code` in monospace, the rest escaped."""
    parts = text.split("`")
    return "".join(f"<tt>{esc(p)}</tt>" if k % 2 else esc(p) for k, p in enumerate(parts))


class KindToggle(Toggle):
    """Show or hide one kind of app: its colour dot and name (a FolderToggle for kinds)."""

    def __init__(self, kind: str, on_toggle):
        super().__init__("graph-folder", "Show or hide this kind of app", on_toggle)
        d = label("")
        d.set_markup(dot(kind_colour(kind)))
        self.append(d)
        self.append(label(KIND_NAMES.get(kind, kind), "dash-label"))

    def restyle(self) -> None:
        (self.remove_css_class if self._active else self.add_css_class)("graph-off")


class LinkToggle(Toggle):
    """Show or hide one type of connection line: its line sample in the type's colour, its name."""

    def __init__(self, typ: str, on_toggle):
        super().__init__("graph-folder", f"Show or hide '{typ}' lines: {LINK_MEANING[typ]}", on_toggle)
        d = label("")
        d.set_markup(dot(LINK_COLOURS[typ], LINK_GLYPH.get(typ, "━━")))
        self.append(d)
        self.append(label(typ, "dash-label"))

    def restyle(self) -> None:
        (self.remove_css_class if self._active else self.add_css_class)("graph-off")


def _fact(value: str, name: str, markup=False) -> Gtk.Box:
    cell = vbox(1)
    v = label("", "dash-legend-value")
    (v.set_markup if markup else v.set_text)(value)
    cell.append(v)
    cell.append(label(name, "hint"))
    return cell


def _section(title: str) -> Gtk.Box:
    sec = vbox(6)
    sec.append(label(title, "dash-label"))
    return sec


def _flow() -> Gtk.FlowBox:
    return Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False,
                       min_children_per_line=1, max_children_per_line=12,
                       column_spacing=6, row_spacing=6, halign=Gtk.Align.START)


# --------------------------------------------------------------------------- #
# RULES: small drawings (module-level draw funcs: a dropped widget must not leak) #
# --------------------------------------------------------------------------- #
def _month_label(day: str) -> str:
    try:
        return date.fromisoformat(day[:7] + "-01").strftime("%b %Y")
    except ValueError:
        return day


def _as_date(day: str) -> date | None:
    try:
        return date.fromisoformat(day if len(day) == 10 else day[:7] + "-15")
    except ValueError:
        return None


class RuleStrip(Gtk.DrawingArea):
    """A rule's category colour along its left edge (a drawing, so style.css needs no colour)."""

    def __init__(self, colour: tuple):
        super().__init__()
        self.colour = colour
        self.set_content_width(4)
        self.set_vexpand(True)
        self.set_draw_func(_draw_self)

    def draw(self, cr, w, h):
        _rounded(cr, 0, 0, w, h, w / 2)
        cr.set_source_rgb(*self.colour[:3])
        cr.fill()


class RuleRing(Gtk.DrawingArea):
    """The rule mix: a donut split by category, the total in the middle."""

    SIZE = 132

    def __init__(self, parts: list):
        super().__init__()
        self.parts = parts               # [(count, colour)]
        self.set_content_width(self.SIZE)
        self.set_content_height(self.SIZE)
        self.set_draw_func(_draw_self)

    def draw(self, cr, w, h):
        cx, cy = w / 2, h / 2
        thick = 13
        r = min(w, h) / 2 - thick / 2 - 2
        total = sum(n for n, _c in self.parts)
        cr.set_line_width(thick)
        cr.set_source_rgba(*TEXT_DIM[:3], 0.14)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        if total:
            gap = 0.05 if len([n for n, _c in self.parts if n]) > 1 else 0.0
            a = -math.pi / 2
            for n, colour in self.parts:
                if not n:
                    continue
                sweep = 2 * math.pi * n / total
                cr.set_source_rgb(*colour[:3])
                cr.new_path()
                cr.arc(cx, cy, r, a + gap / 2, a + sweep - gap / 2)
                cr.stroke()
                a += sweep
        _text(cr, str(total), cx, cy + 6, _fs(22), rgb=TEXT, align="center", bold=True)
        _text(cr, "rules" if total != 1 else "rule", cx, cy + 22, _fs(10), rgb=TEXT_DIM, align="center")


class RuleTimeline(Gtk.DrawingArea):
    """Who set each rule, and when: one dot per rule on a time axis, filled = you, hollow =
    Claude, an amber ring = not set or confirmed in core.CONFIRM_DAYS. Hover names the rule."""

    def __init__(self, items: list):
        super().__init__()
        self.items = items               # [(day, who, stale, name, colour)] dated ones only
        self.dots: list = []             # [(x, y, text)] from the last draw, for the tooltip
        self.set_content_height(78)
        self.set_hexpand(True)
        self.set_has_tooltip(True)
        self.set_draw_func(_draw_self)
        self.connect("query-tooltip", _tooltip_self)

    def draw(self, cr, w, h):
        self.dots = []
        pad, base = 10, h - 22
        cr.set_source_rgba(*TEXT_DIM[:3], 0.35)
        cr.set_line_width(1)
        cr.move_to(pad, base + 0.5)
        cr.line_to(w - pad, base + 0.5)
        cr.stroke()
        today = date.today()
        days = [d for d in (_as_date(i[0]) for i in self.items) if d]
        if not days:
            _text(cr, "no dated rules", w / 2, base - 18, _fs(10), rgb=TEXT_DIM, align="center")
            return
        first = min(min(days), today.replace(day=1))
        span = max(1, (today - first).days)
        x_of = lambda d: pad + 6 + (w - 2 * pad - 12) * (d - first).days / span
        _text(cr, _month_label(first.isoformat()), pad, h - 6, _fs(9.5), rgb=TEXT_DIM)
        _text(cr, "today", w - pad, h - 6, _fs(9.5), rgb=TEXT_DIM, align="right")
        stacks: dict = {}
        rad = 4.5
        for day, who, stale, name, colour in sorted(self.items, key=lambda i: i[0]):
            d = _as_date(day)
            if not d:
                continue
            x = x_of(d)
            col = round(x / (rad * 2.6))
            k = stacks.get(col, 0)
            stacks[col] = k + 1
            y = base - 9 - k * (rad * 2.4)
            if y < rad + 2:
                continue                 # a tall pile: the rest is in the tooltip of the top one
            if stale:
                cr.set_source_rgb(*AMBER[:3])
                cr.set_line_width(1.5)
                cr.new_path()            # text leaves a current point: an arc would join it
                cr.arc(x, y, rad + 2.5, 0, 2 * math.pi)
                cr.stroke()
            cr.new_path()
            cr.arc(x, y, rad, 0, 2 * math.pi)
            cr.set_source_rgb(*colour[:3])
            if who == "claude":
                cr.set_line_width(1.8)
                cr.stroke()
            else:
                cr.fill()
            self.dots.append((x, y, f"{name}\n{WHO_NAMES.get(who, who)} · {day}"
                              + (" · not confirmed lately" if stale else "")))

    def _tooltip(self, _w, x, y, _kbd, tooltip) -> bool:
        near = [(abs(dx - x) + abs(dy - y), t) for dx, dy, t in self.dots
                if abs(dx - x) <= 8 and abs(dy - y) <= 8]
        if not near:
            return False
        tooltip.set_text(min(near)[1])
        return True


# --------------------------------------------------------------------------- #
# the pane                                                                     #
# --------------------------------------------------------------------------- #
DOUBLE_CLICK_S = 0.3


class StepCards:
    """The card screens WORKFLOWS and SYSTEM › LEVELS share: a list of steps (or features, or a
    feature's parts) as cards, and the last level, one step with its files. ``w`` is the workflow or
    the app the steps are in; ``go(w.id, path)`` opens one."""

    def __init__(self, pane, box, go):
        self.pane, self.box, self.go = pane, box, go
        self.cards: dict = {}            # what a card opens -> its button
        self._moved_at = 0.0

    def moved(self) -> None:
        """Another level is about to be shown: the second half of a double-click must not land on
        one of its cards and skip a level."""
        self._moved_at = time.monotonic()

    def _open(self, w_id, path) -> None:
        if time.monotonic() - self._moved_at > DOUBLE_CLICK_S:
            self.go(w_id, path)

    def clear(self) -> None:
        self.pane._clear(self.box)
        self.cards = {}

    def release(self) -> None:
        self.pane = self.box = self.go = None
        self.cards = {}

    def focus(self, key) -> None:
        b = self.cards.get(key) or next(iter(self.cards.values()), None)
        if b is not None:
            b.grab_focus()

    @staticmethod
    def grid(per_line: int, gap: int) -> Gtk.FlowBox:
        return Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False,
                           min_children_per_line=1, max_children_per_line=per_line,
                           column_spacing=gap, row_spacing=12, halign=Gtk.Align.START,
                           valign=Gtk.Align.START, vexpand=False)   # the cards' spacers would stretch it

    @staticmethod
    def cells_unfocusable(grid) -> None:
        child = grid.get_first_child()
        while child is not None:         # the buttons take focus, not their FlowBox cells
            child.set_focusable(False)
            child = child.get_next_sibling()

    def heading(self, name, text, note="") -> None:
        head = vbox(3)
        head.append(label(name, "dash-sub graph-title", wrap=True))
        if text:
            head.append(label(text, "dash-reading", wrap=True))
        if note:
            head.append(label(note, "hint", wrap=True))
        self.box.append(head)

    def chain(self, w, steps, problems, state=None, noun="step") -> None:
        """One level, as cards. An arrow between two only where the order counts: always between a
        workflow's steps, in a module where the note numbers them. ``state(step)``: markup for the
        card's top line."""
        order = noun == "step" or any(s.ordered for s in steps)
        chain = self.grid(30, 4 if order else 12)
        for k, s in enumerate(steps):
            chain.append(self._card(w, s, problems.get(s.path, ""), state(s) if state else "", noun))
            if order and k < len(steps) - 1:
                arrow = label("→", "map-arrow")
                arrow.set_valign(Gtk.Align.CENTER)
                chain.append(arrow)
        self.cells_unfocusable(chain)
        self.box.append(chain)

    def _card(self, w, s, problem, state, noun) -> Gtk.Button:
        r = self.pane.report
        a = r.map.apps.get(s.app) if s.app else None
        b = Gtk.Button()
        b.add_css_class("map-step")
        if problem:
            b.add_css_class("map-bad")
        inner = vbox(4)
        top = label("", "hint")
        # in a module: its number only when the order counts, an app only when it is another one
        n = f" {s.n}" if s.ordered or noun == "step" else ""
        own = a is None or s.app == w.id
        top.set_markup(f"{dot(kind_colour(a.kind) if a else TEXT_DIM)}{n}"
                       + (f"  {esc(a.name)}" if not own else "") + (f"  {state}" if state else "")
                       + ("   " + red("⚠") if problem else ""))
        inner.append(top)
        t = label(s.name, "dash-reading", wrap=True)
        t.set_width_chars(24)
        t.set_max_width_chars(28)
        inner.append(t)
        if s.text:
            d = label(s.text, "hint", wrap=True)
            d.set_max_width_chars(32)
            d.set_lines(4)
            d.set_ellipsize(Pango.EllipsizeMode.END)
            inner.append(d)
        inner.append(Gtk.Box(vexpand=True))
        if s.children:
            n = len(s.children)
            inner.append(label(f"{n} {noun}{'s' if n > 1 else ''} inside  ›", "dash-label"))
        b.set_child(inner)
        b.set_tooltip_text(problem or s.text or s.name)
        b.connect("clicked", lambda _b, p=s.path, i=w.id: self._open(i, p))
        self.cards[s.path] = b
        return b

    def via_rows(self, st) -> tuple:
        """((as written, file or None, should be a file, minutes since the epoch it changed), …)"""
        out = []
        for v in st.via:
            p, is_file = core.via_path(self.pane.report.map, st.app, v)
            try:
                when = int(os.stat(p).st_mtime // 60) if p else 0
            except OSError:
                when = 0
            out.append((v, p, is_file, when))
        return tuple(out)

    def last_step(self, w, st, files, problems, noun="step") -> None:
        """The last level: one thing that happens."""
        r = self.pane.report
        flat = core.leaves(w.steps)
        k = next(i for i, x in enumerate(flat) if x.path == st.path)
        self.heading(st.name, "", f"{noun} {k + 1} of {len(flat)} in {w.name}")
        problem = problems.get(st.path)
        if problem:
            t = label("", "dash-reading", wrap=True)
            t.set_markup(red("⚠ " + problem))
            self.box.append(t)
        if st.text:
            sec = _section("WHAT HAPPENS")
            t = label(st.text, "dash-reading", wrap=True, selectable=True)
            t.set_max_width_chars(90)
            sec.append(t)
            self.box.append(sec)
        if st.app in r.map.apps and st.app != w.id:
            sec = _section("DONE BY")
            sec.append(self.pane._app_chips([st.app]))
            self.box.append(sec)
        if files:
            sec = _section("GOES THROUGH")
            for v, p, is_file, when in files:
                row = hbox(12, "map-feature")
                name = label("", "dash-reading", wrap=True, selectable=True)
                name.set_markup(f"<tt>{esc(v)}</tt>")
                row.append(name)
                state = label("", "hint")
                if p:
                    state.set_text("changed " + ago(max(0.0, time.time() - when * 60)))
                elif is_file:
                    state.set_markup(red("not there"))
                else:
                    state.set_text("command")
                row.append(state)
                if p:
                    row.append(btn("Folder", "dash-edit map-tick", tooltip=f"Open the folder of {p}",
                                   on_click=lambda p=p: self.pane._open_folder(p)))
                sec.append(row)
            self.box.append(sec)
        nxt = flat[k + 1] if k + 1 < len(flat) else None
        # a feature's parts are a sequence only where its note numbers them, never across features
        follows = nxt and (noun == "step" or (nxt.ordered and nxt.path[:-1] == st.path[:-1]))
        ln = core.passes(r, st.app, nxt.app) if follows else None
        if ln:
            sec = _section("PASSED ON")
            t = label("", "dash-reading", wrap=True)
            t.set_markup(f"to {esc(r.map.apps[nxt.app].name)}: {esc(ln.text or LINK_MEANING.get(ln.type, ln.type))}  "
                         + dot(LINK_COLOURS.get(ln.type, TEXT_DIM), LINK_GLYPH.get(ln.type, "━━"))
                         + f" {esc(ln.type)}")
            sec.append(t)
            self.box.append(sec)
        nav = hbox(10)
        nav.set_margin_top(6)
        for x, text in ((flat[k - 1] if k else None, "‹ {}"), (nxt, "{} ›")):
            if x is not None:
                b = btn(text.format(x.name), "dash-edit", tooltip=x.text or x.name,
                        on_click=lambda p=x.path: self.go(w.id, p))
                nav.append(b)
                self.cards[x.path] = b
        self.box.append(nav)
        # the focus lands on Next, so Enter walks through the workflow
        if nxt is not None:
            self.cards = {nxt.path: self.cards[nxt.path], **self.cards}


def fill_trail(box, stops: list) -> None:
    """The way back: [(name, go there)], the last being where you are."""
    MapPane._clear(box)
    for k, (name, go) in enumerate(stops):
        short = name if len(name) <= 34 else name[:33].rstrip() + "…"
        if k:
            box.append(label("›", "hint"))
        if k < len(stops) - 1:
            box.append(btn(short, "dash-edit map-tick", tooltip=f"Back to {name}", on_click=go))
            continue
        t = label("", "dash-reading")
        t.set_markup(f"<b>{esc(short)}</b>")
        t.set_tooltip_text(name)
        box.append(t)


def zoom_buttons(view, tip: str) -> Gtk.Box:
    zoom = hbox(4, "graph-zoom")
    zoom.set_halign(Gtk.Align.END)
    zoom.set_valign(Gtk.Align.END)
    for glyph, what, fn in (("?", tip, None), ("−", "Zoom out", lambda: view.zoom_step(-1)),
                            ("+", "Zoom in", lambda: view.zoom_step(1)),
                            ("⊡", "Fit the board to the view", lambda: view.fit())):
        b = btn(glyph, "dash-icon graph-zoom-btn", on_click=fn, tooltip=what)
        if fn is None:
            b.set_focusable(False)
        zoom.append(b)
    return zoom


class MapPane(Gtk.Box):
    """SYSTEM and WORKFLOWS, one report shared by both. The Note graph page owns the header (its
    title and totals line); ``show()`` picks the view."""

    def __init__(self, totals: Gtk.Label, open_uri, recent_days: int):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.totals = totals             # the page header's meta line (a widget, not a closure)
        self.open_uri = open_uri
        self.recent_days = recent_days
        self.on_view = None              # GraphPage sets it: switch NOTES | SYSTEM | WORKFLOWS
        self.vault = ngcore.vault_root()
        self.report: core.Report | None = None
        self.saved: dict = {}            # boxes moved by hand (sysmap-layout.json)
        self.defaults: dict = {}         # the arranged layout for this report
        self.sig = None
        self.built_at = 0.0
        self.mode = "system"
        self.selected = None             # app id
        self.wf_at = None                # WORKFLOWS: None = all of them, else (workflow id, step path)
        self._wf_names: list = []        # the names along that path: a note edit may move the step
        self.wf_app = None               # an app picked in the DETAILS card (else it follows wf_at)
        self.ask = None                  # ask_panel.AskPanel, built on the first switch to CLAUDE
        self.side_key = "details"        # the sidebar of SYSTEM and WORKFLOWS: details | claude
        self.side_segs: dict = {}        # view -> {key: its tab}
        self.side_stacks: dict = {}      # view -> the sidebar's stack
        self.wire_sel = None             # LEVELS: a line picked on its board (two box ids)
        self.filter = None               # review | changed | down | ideas | unmapped | None
        self.hidden: set = set()         # kinds switched off
        self.wf_kind = None              # routine | flow | None (both)
        self.board_mode = "levels"       # SYSTEM: levels | map (the whole map) | flow (one system)
        self.flow_focus = None           # Flow: the system in the middle
        self.flow_depth = 1
        self.trail: list = []            # Flow: the systems centred on, for the breadcrumb
        self.link_sel = None             # (needer, needed): a connection picked on the board
        self.rules_sel = core.EVERYWHERE  # RULES: the system shown (an app id or 'everywhere')
        self.rules_notes_open = False    # RULES: Claude's technical notes expanded
        self._rules_sig = self._rules_list_sig = None
        self.sets: dict = {}
        self._n = 0
        self._busy = self._again = False
        self._setting = False
        self._card_sig = self._wf_card_sig = self._list_sig = None

        self.stack = Gtk.Stack()
        self.stack.set_hhomogeneous(False)   # each view its own width (see GraphPage.pages)
        self.stack.set_vexpand(True)
        self.append(self.stack)
        self.stack.add_named(self._build_system(), "system")
        self.stack.add_named(self._build_workflows(), "workflows")
        self.stack.add_named(self._build_rules(), "rules")
        self._show_card()
        self._show_wf_card()
        self._show_rules()

    # -- building ------------------------------------------------------------ #
    def _build_system(self) -> Gtk.Widget:
        body = hbox(0)
        body.set_vexpand(True)
        left = vbox(14, "dash-left graph-left")
        left.set_hexpand(True)

        counts = hbox(36, "graph-counts")
        self.filters = {}
        for key, name, colour, tip, alarm in (
                ("review", "to recheck", AMBER, "Features never rechecked, rechecked over "
                 f"{core.REVIEW_DAYS} days ago, or changed (a CHANGELOG entry) since", False),
                ("changed", "changed since review", BLUE, "Apps with a CHANGELOG entry newer than a "
                 "feature's last recheck", False),
                ("down", "down", RED, "Apps whose process isn't running, whose service isn't active "
                 "or whose code is missing", True),
                ("ideas", "open ideas", GREEN, "Unticked items in the apps' Ideas lists", False),
                ("unmapped", "unmapped", TEXT_DIM, "Built on this machine but in no map note: units, "
                 "keybind scripts, projects, config folders", False)):  # alarm = a red number
            c = CountToggle(name, colour, tip + ". Click to list only these",
                            lambda b, k=key: self._filter_toggled(b, k))
            self.filters[key] = c
            counts.append(c)
        left.append(counts)

        tools = hbox(10, "graph-tools")
        self.board_segs = {
            "levels": SegToggle("LEVELS", "One level at a time: areas, their modules, what is inside each",
                                lambda b: self._board_toggled(b, "levels")),
            "map": SegToggle("WHOLE MAP", "Every system and every connection",
                             lambda b: self._board_toggled(b, "map")),
            "flow": SegToggle("FLOW", "One system in the middle: what it needs on the left, what "
                              "needs it on the right, each line saying what passes along it",
                              lambda b: self._board_toggled(b, "flow"))}
        tools.append(segs(*self.board_segs.values()))
        self.flow_depth_segs = {
            1: SegToggle("1", "FLOW: direct connections", lambda b: self._flow_depth_seg(b, 1)),
            2: SegToggle("2", "FLOW: and the next step out (the knock-on effect)",
                         lambda b: self._flow_depth_seg(b, 2))}
        self.flow_depth_box = segs(*self.flow_depth_segs.values())
        tools.append(self.flow_depth_box)
        self._setting = True
        self.board_segs["levels"].set_active(True)
        self.flow_depth_segs[1].set_active(True)
        self._setting = False
        import sysmap_levels             # it builds on this module
        self.levels = sysmap_levels.Levels(self)
        tools.append(self.levels.trail)
        self.kinds_caption = caption("KINDS")
        tools.append(self.kinds_caption)
        self.kinds_box = hbox(14)
        self.kind_toggles: dict = {}
        tools.append(self.kinds_box)
        tools.append(Gtk.Box(hexpand=True))
        self.reset_btn = btn("Reset layout", "dash-edit", on_click=self._reset_layout,
                             tooltip="Put every box back in its column (forgets the boxes you moved)")
        tools.append(self.reset_btn)
        tools.append(self.levels.hint)
        left.append(tools)

        self.view = SystemBoard(self.select, self.open_app_note, self._box_moved, self._link_picked)
        self.view.set_size_request(400, 300)
        canvas = Gtk.Overlay()
        canvas.set_child(self.view)
        canvas.set_vexpand(True)
        zoom = zoom_buttons(self.view, "Drag a box to move it (it stays where you put it) · drag empty space to "
                            "pan · scroll to zoom · click to select · double-click to open its note in Obsidian")
        canvas.add_overlay(zoom)
        keybox = vbox(4)
        keybox.set_halign(Gtk.Align.START)
        keybox.set_valign(Gtk.Align.END)
        keyrow = hbox(12, "graph-key-row")
        keyrow.append(caption("LINES"))
        self.link_toggles = {}
        for t in core.LINK_TYPES[:-1]:
            lt = LinkToggle(t, lambda b, t=t: self._link_type_toggled(b, t))
            self._setting = True
            lt.set_active(True)
            self._setting = False
            lt.restyle()
            self.link_toggles[t] = lt
            keyrow.append(lt)
        key = label("", "hint graph-key")
        key.set_can_target(False)
        key.set_halign(Gtk.Align.START)
        self.key = key
        self._set_key()
        keybox.append(key)
        keybox.append(keyrow)
        canvas.add_overlay(keybox)
        self.trail_box = hbox(6, "graph-trail")
        self.trail_box.set_halign(Gtk.Align.START)
        self.trail_box.set_valign(Gtk.Align.START)
        self.trail_box.set_margin_start(12)
        self.trail_box.set_margin_top(10)
        self.trail_box.set_visible(False)
        canvas.add_overlay(self.trail_box)
        self.board_stack = Gtk.Stack(hhomogeneous=False, vexpand=True)
        self.board_stack.add_named(self.levels.root, "levels")
        self.board_stack.add_named(canvas, "map")    # WHOLE MAP and FLOW: the same board
        left.append(self.board_stack)
        self._board_tools()
        body.append(left)

        side = vbox(10, "dash-right graph-side graph-details")
        side.set_size_request(SIDE_WIDTH, -1)
        apps = vbox(10)
        ah = hbox(8)
        ah.append(label("APPS", "dash-section-title"))
        ah.append(Gtk.Box(hexpand=True))
        self.list_count = label("", "hint")
        ah.append(self.list_count)
        apps.append(ah)
        self.search = Gtk.SearchEntry(placeholder_text="Find an app or a feature…", hexpand=True)
        self.search.add_css_class("routine-entry")
        self.search.connect("search-changed", lambda *_: self._fill_list())
        apps.append(self.search)
        self.list_title = label("", "hint")
        apps.append(self.list_title)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("navigation-sidebar")
        self.listbox.add_css_class("graph-list")
        self.listbox.connect("row-activated", lambda _l, row: row.app and self.select(row.app, from_list=True))
        ls = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        ls.set_overlay_scrolling(False)
        ls.set_child(self.listbox)
        self._list_scroll = ls
        self._rows: dict = {}
        apps.append(ls)

        details = vbox(10)
        details.set_margin_top(14)
        details.append(label("SELECTED", "dash-section-title"))
        self.card = vbox(14)
        self.card.set_margin_end(10)     # the ✓ column clear of the scrollbar
        cs = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        cs.set_overlay_scrolling(False)  # the ✓ buttons sit at the right edge
        cs.set_child(self.card)
        self._card_scroll = cs
        details.append(cs)

        split = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, wide_handle=False,
                          resize_start_child=True, resize_end_child=True,
                          shrink_start_child=False, shrink_end_child=False)
        split.set_start_child(apps)
        split.set_end_child(details)
        split.set_position(LIST_HEIGHT)
        split.set_vexpand(True)
        self._side_tabs(side, "system", split, "The list of apps, and the card of what is open")
        body.append(self._side_frame(side))
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._level_key)
        body.add_controller(keys)
        return body

    def _level_key(self, _c, kv, _code, state) -> bool:
        mods = state & Gtk.accelerator_get_default_mod_mask()
        return (kv == Gdk.KEY_Left and mods == Gdk.ModifierType.ALT_MASK and self.board_mode == "levels"
                and self.levels.up())

    def _board_tools(self) -> None:
        """The tools row holds what the board on screen uses."""
        key = self.board_mode
        for w, on in ((self.flow_depth_box, key == "flow"), (self.kinds_caption, key == "map"),
                      (self.kinds_box, key == "map"), (self.reset_btn, key == "map"),
                      (self.levels.trail, key == "levels"), (self.levels.hint, key == "levels")):
            w.set_visible(on)
        self.board_stack.set_visible_child_name("levels" if key == "levels" else "map")

    def _set_key(self) -> None:
        """The canvas key (the recent period is a setting, so it's rewritten with the counts)."""
        self.key.set_markup(f"{dot(GREEN)} changed in {self.recent_days} d   {dot(RED)} down   "
                            f"{dot(AMBER)} n to recheck   ·   click a line: what passes along it   "
                            f"{dot(GREEN, '◆')} n: in n workflows")

    @staticmethod
    def _side_frame(side) -> Gtk.Widget:
        # a fixed-width column whatever is selected (see GraphPage: content-sized moved the page)
        frame = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                   vscrollbar_policy=Gtk.PolicyType.NEVER,
                                   propagate_natural_width=False)
        frame.set_child(side)
        frame.set_size_request(SIDE_WIDTH + 28, -1)
        frame.set_hexpand(False)
        return frame

    def _side_tabs(self, side, mode: str, details, tip: str) -> None:
        """DETAILS | CLAUDE on top of a sidebar. One choice for SYSTEM and WORKFLOWS, and one chat,
        which moves to the sidebar on screen (_place_ask)."""
        self.side_segs[mode] = {
            k: SegToggle(t, what, lambda b, k=k: self._side_toggled(b, k))
            for k, t, what in (("details", "DETAILS", tip),
                               ("claude", "CLAUDE", "Ask Claude about what you have open. It "
                                "reads the notes and the code; it can't change anything"))}
        top = hbox(0)
        top.append(segs(*self.side_segs[mode].values()))
        side.append(top)
        stack = Gtk.Stack(vexpand=True)
        stack.add_named(details, "details")
        side.append(stack)
        self.side_stacks[mode] = stack
        self._setting = True
        self.side_segs[mode]["details"].set_active(True)
        self._setting = False

    def _build_workflows(self) -> Gtk.Widget:
        body = hbox(0)
        body.set_vexpand(True)
        left = vbox(14, "dash-left graph-left")
        left.set_hexpand(True)
        tools = hbox(10, "graph-tools")
        self.wf_show = hbox(10)          # on the first level: which workflows
        self.wf_show.append(caption("SHOW"))
        self.wf_segs = {k: SegToggle(t, tip, lambda b, k=k: self._wf_kind_toggled(b, k))
                        for k, t, tip in ((None, "ALL", "Routines and data flows"),
                                          ("routine", "ROUTINES", "How you work, step by step across tools"),
                                          ("flow", "FLOWS", "How data moves between the parts"))}
        self.wf_show.append(segs(*self.wf_segs.values()))
        tools.append(self.wf_show)
        self.wf_trail = hbox(6)          # deeper: the way back
        tools.append(self.wf_trail)
        tools.append(Gtk.Box(hexpand=True))
        self.wf_hint = label("", "hint")
        tools.append(self.wf_hint)
        left.append(tools)
        self.wf_box = vbox(14)
        self.wf_box.set_margin_end(10)
        self.wf_cards = StepCards(self, self.wf_box, self._wf_go)
        ws = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        ws.set_overlay_scrolling(False)
        ws.set_child(self.wf_box)
        ws.set_focusable(True)           # holds the focus while the cards are replaced
        self._wf_scroll = ws
        left.append(ws)
        body.append(left)

        side = vbox(10, "dash-right graph-side graph-details")
        side.set_size_request(SIDE_WIDTH, -1)
        self.wf_card = vbox(14)
        self.wf_card.set_margin_end(10)
        cs = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        cs.set_overlay_scrolling(False)
        cs.set_child(self.wf_card)
        self._wf_card_scroll = cs
        self._side_tabs(side, "workflows", cs, "What you opened: its app, files, features")
        body.append(self._side_frame(side))
        self._setting = True
        self.wf_segs[None].set_active(True)
        self._setting = False
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._wf_key)
        body.add_controller(keys)
        return body

    def _build_rules(self) -> Gtk.Widget:
        body = hbox(0)
        body.set_vexpand(True)

        col = vbox(10, "dash-left rules-systems")
        col.set_size_request(RULES_LIST_WIDTH, -1)
        lh = hbox(8)
        lh.append(label("SYSTEMS", "dash-section-title"))
        lh.append(Gtk.Box(hexpand=True))
        self.rules_count = label("", "hint")
        lh.append(self.rules_count)
        col.append(lh)
        self.rules_search = Gtk.SearchEntry(placeholder_text="Find a rule…", hexpand=True)
        self.rules_search.add_css_class("routine-entry")
        self.rules_search.connect("search-changed", lambda *_: self._rules_query_changed())
        col.append(self.rules_search)
        self.rules_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.rules_list.add_css_class("navigation-sidebar")
        self.rules_list.add_css_class("graph-list")
        self.rules_list.connect("row-activated",
                                lambda _l, row: row.app and self._rules_pick(row.app, from_list=True))
        ls = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        ls.set_overlay_scrolling(False)
        ls.set_child(self.rules_list)
        col.append(ls)
        frame = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                   vscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_width=False)
        frame.set_child(col)
        frame.set_size_request(RULES_LIST_WIDTH + 28, -1)
        frame.set_hexpand(False)         # the search entry's hexpand would spread the column
        body.append(frame)

        mid = vbox(0, "dash-right rules-mid")
        mid.set_hexpand(True)
        self.rules_card = vbox(16)
        self.rules_card.set_margin_end(14)
        self.rules_card.set_margin_top(16)
        cs = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        cs.set_overlay_scrolling(False)  # the ⧉ / ✓ buttons sit at the right edge
        cs.set_child(self.rules_card)
        self._rules_scroll = cs
        mid.append(cs)
        body.append(mid)

        side = vbox(10, "dash-right graph-side graph-details")
        side.set_size_request(SIDE_WIDTH, -1)
        self.rules_vis = vbox(22)
        self.rules_vis.set_margin_end(10)
        vs = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        vs.set_overlay_scrolling(False)
        vs.set_child(self.rules_vis)
        side.append(vs)
        body.append(self._side_frame(side))
        return body

    # -- schedule ------------------------------------------------------------ #
    def show(self, mode: str) -> None:
        self.mode = mode
        self.stack.set_visible_child_name(mode)
        if mode != "system":
            self.view.freeze()
        self._set_totals()
        self._place_ask()
        self.tick(force=True)

    def tick(self, force=False) -> None:
        """Each second while SYSTEM or WORKFLOWS is on screen."""
        try:
            self._n += 1
            if force or self._n % SIGNATURE_EVERY == 0:
                sig = core.signature()
                if (sig != self.sig or self.report is None
                        or time.monotonic() - self.built_at >= MACHINE_EVERY):
                    self._rebuild(sig)
        except Exception:
            traceback.print_exc()

    def _rebuild(self, sig) -> None:
        if self._busy:
            self._again = True
            return
        self._busy = True

        def work():
            try:
                r = core.build()
                result = (sig, r, default_layout(r), core.load_layout())
            except Exception:
                traceback.print_exc()
                result = None
            GLib.idle_add(self._built, result)

        threading.Thread(target=work, daemon=True).start()

    def _built(self, result) -> bool:
        if getattr(self, "_released", False) or "view" not in self.__dict__:
            return False                 # finished after the page was dropped
        try:
            self._busy = False
            self.built_at = time.monotonic()
            if result:
                self.sig, self.report, self.defaults, self.saved = result
                if self.selected not in self.report.map.apps:
                    self.selected = None
                self._fill_kinds()
                self._classify()
                self.view.tips = {i: self._tip(i) for i in self.report.map.apps}
                self.view.workflows = core.link_workflows(self.report)
                if self.link_sel and not self._link_of(self.link_sel):
                    self.link_sel = self.view.link_sel = None
                self._apply_view()
                self._fill_list()
                self._show_card()
                self._fill_workflows()
                self._show_wf_card()
                self._fill_rules_list()
                self._show_rules()
                self._set_totals()
                pending = self.__dict__.pop("_pending", None)
                if pending:
                    self.select_note(pending)
            if self._again:
                self._again = False
                self._rebuild(core.signature())
        except Exception:
            traceback.print_exc()
        return False

    def pause(self) -> None:
        self.view.freeze()

    def release(self) -> None:
        """The page is being dropped: stop, cut what points back here, let go of the big parts."""
        self._released = True
        self.view.detach()
        v = self.view
        v._backdrop = None
        v.report, v.pos, v.ids, v.tips = None, {}, [], {}
        v.flow, v._curves, v.workflows = None, {}, {}
        self.levels.release()
        self.wf_cards.release()
        self.report = None
        self.on_view = None
        if self.ask is not None:
            ask, self.ask = self.ask, None    # the chat itself lives on in ask_core
            if ask.get_parent() is not None:
                ask.get_parent().remove(ask)
            ask.release()

    # -- counts, kinds, filters ---------------------------------------------- #
    def _set_totals(self) -> None:
        r = self.report
        if not r:
            self.totals.set_text("reading the map…")
            return
        m = r.map
        if self.mode == "system":
            feats = sum(len(a.features) for a in m.apps.values())
            text = f"{len(m.apps)} apps · {feats} features · {len(m.workflows)} workflows"
        elif self.mode == "rules":
            n = sum(len(a.rules) for a in m.apps.values())
            have = sum(1 for a in m.apps.values() if a.rules)
            text = (f"{n} rules in {have} of {len(m.apps)} apps · {len(r.house)} house rules · "
                    f"{sum(len(v) for v in r.memories.values())} Claude notes linked")
        else:
            kinds = [w.kind for w in m.workflows.values()]
            text = (f"{len(kinds)} workflows · {kinds.count('routine')} routines · "
                    f"{kinds.count('flow')} flows")
        if m.problems:
            text += f" · {len(m.problems)} notes not read"
        self.totals.set_text(text)
        self.totals.set_tooltip_text("\n".join(f"{p}: {e}" for p, e in m.problems) or
                                     f"Notes: {m.root} (edit them in Obsidian)")

    def _fill_kinds(self) -> None:
        kinds = [k for k in KIND_COLOURS if any(a.kind == k for a in self.report.map.apps.values())]
        kinds += sorted({a.kind for a in self.report.map.apps.values()} - set(KIND_COLOURS))
        if list(self.kind_toggles) == kinds:
            return
        while (c := self.kinds_box.get_first_child()) is not None:
            self.kinds_box.remove(c)
        self.kind_toggles = {}
        self._setting = True
        for k in kinds:
            t = KindToggle(k, lambda b, k=k: self._kind_toggled(b, k))
            t.set_active(k not in self.hidden)
            t.restyle()
            self.kind_toggles[k] = t
            self.kinds_box.append(t)
        self._setting = False

    def _visible(self) -> list[str]:
        if self.board_mode == "levels":  # the KINDS switches belong to the whole map
            return list(self.report.map.apps)
        return [i for i, a in self.report.map.apps.items() if a.kind not in self.hidden]

    def _classify(self) -> None:
        r = self.report
        vis = set(self._visible())
        cut = time.time() - self.recent_days * 86400
        self.sets = {
            "review": {i for i in vis if r.apps[i].needs_review},
            "changed": {i for i in vis if r.apps[i].changed_since_review},
            "down": {i for i in vis if r.apps[i].down},
            "ideas": {i for i in vis if any(not d for d, _ in r.map.apps[i].ideas)},
            "unmapped": set(),
        }
        self.filters["review"].set_count(sum(r.apps[i].needs_review for i in vis))
        self.filters["changed"].set_count(len(self.sets["changed"]))
        self.filters["down"].set_count(len(self.sets["down"]), alarm=True)
        self.filters["ideas"].set_count(sum(1 for i in vis for d, _ in r.map.apps[i].ideas if not d))
        self.filters["unmapped"].set_count(len(r.unmapped))
        self.view.recent = {i for i in vis if r.apps[i].changed >= cut}
        self._set_key()
        self._mark_boards()

    def _mark_boards(self) -> None:
        self.view.marked = self.sets[self.filter] if self.filter else None
        self.levels.board.set_marks(self.view.marked)

    def _filter_toggled(self, b, key) -> None:
        if self._setting:
            return
        self._setting = True
        for k, other in self.filters.items():
            if k != key:
                other.set_active(False)
        self._setting = False
        self.filter = key if b.get_active() else None
        if self.report:
            self._mark_boards()
            self._fill_list()
            self.view.queue_draw()

    def _kind_toggled(self, b, kind) -> None:
        if self._setting:
            return
        (self.hidden.discard if b.get_active() else self.hidden.add)(kind)
        self._classify()
        self._apply_view()
        self._fill_list()

    def _apply_view(self) -> None:
        """The boxes to show and where: saved spots for boxes you moved, the arranged layout for
        the rest (computed per report, so a new app slots into its column)."""
        if not self.report:
            return
        if self.board_mode == "levels":
            self.levels.fill()
            self.selected = self.levels.at[1]
            if self.wire_sel not in self.levels.board.wires:
                self.wire_sel = None
            return
        self.view.link_sel = self.link_sel
        if self.board_mode == "flow":
            if self.flow_focus in self.report.map.apps:
                fl = core.flow(self.report, self.flow_focus, self.flow_depth)
                self.view.selected = self.flow_focus
                self.view.show_flow(self.report, fl, flow_layout(self.report, fl))
                return
            self._set_board_mode("map")  # its note went away
            return
        ids = self._visible()
        pos = _place(self.saved, list(self.report.map.apps), self.defaults)
        self.view.selected = self.selected
        self.view.show(self.report, ids, pos)

    # -- Flow ---------------------------------------------------------------- #
    def _board_toggled(self, b, key) -> None:
        if self._setting:
            return
        if not b.get_active():           # clicking the active one keeps it
            if self.board_mode == key:
                self._setting = True
                b.set_active(True)
                self._setting = False
            return
        self._set_board_mode(key)

    def _set_board_mode(self, key, focus=None) -> None:
        if key == "flow":
            apps = self.report.map.apps if self.report else {}
            f = focus or self.selected or self.flow_focus
            if f not in apps:
                vis = sorted(self._visible(), key=lambda i: apps[i].name.lower()) if apps else []
                f = vis[0] if vis else None
            if f is None:
                key = "map"
            else:
                self._centre(f, apply=False)
        came, self.board_mode = self.board_mode, key
        if key == "levels" and came != "levels" and self.selected:
            self.levels.go(None, self.selected)      # the system you had picked, in its place
        self._board_tools()
        if self.report:
            self._classify()
        self.wire_sel = None
        self._setting = True
        for k, seg in self.board_segs.items():
            seg.set_active(k == key)
        self._setting = False
        self.link_sel = None
        self._apply_view()
        if self.view.get_width() > 0:
            self.view.fit()
        self._fill_trail()
        self._fill_list()
        self._show_card()
        self._sync_list(scroll=True)

    def _centre(self, i, apply=True) -> None:
        """Put this system in the middle of the flow (and on the breadcrumb)."""
        if i in self.trail:
            self.trail = self.trail[:self.trail.index(i) + 1]
        else:
            self.trail = (self.trail + [i])[-6:]
        self.flow_focus = self.selected = i
        self.view.selected = i
        if apply:
            self.link_sel = None
            self._apply_view()
            self._fill_trail()

    def show_flow(self, app_id) -> None:
        """From a card or RULES: to SYSTEM, in Flow, with this system in the middle."""
        if not self.report or app_id not in self.report.map.apps:
            return
        if self.on_view and self.mode != "system":
            self.on_view("system")
        self._set_board_mode("flow", app_id)

    def _flow_depth_seg(self, b, depth) -> None:
        if self._setting:
            return
        if not b.get_active():
            if self.flow_depth == depth:
                self._setting = True
                b.set_active(True)
                self._setting = False
            return
        self.flow_depth = depth
        self._setting = True
        self.flow_depth_segs[3 - depth].set_active(False)
        self._setting = False
        self._apply_view()
        self._show_card()

    def _fill_trail(self) -> None:
        self._clear(self.trail_box)
        on = self.board_mode == "flow" and bool(self.report)
        self.trail_box.set_visible(on)
        if not on:
            return
        apps = self.report.map.apps
        self.trail = [i for i in self.trail if i in apps]
        for k, i in enumerate(self.trail):
            if k:
                self.trail_box.append(label("›", "hint"))
            if i == self.flow_focus:
                t = label("", "dash-reading")
                t.set_markup(f"{dot(kind_colour(apps[i].kind))} <b>{esc(apps[i].name)}</b>")
                self.trail_box.append(t)
            else:
                self.trail_box.append(btn(apps[i].name, "dash-edit", tooltip="Centre the flow on it again",
                                          on_click=lambda i=i: self.select(i)))

    def _link_type_toggled(self, b, typ) -> None:
        if self._setting:
            return
        (self.view.types_off.discard if b.get_active() else self.view.types_off.add)(typ)
        if self.link_sel and self._link_of(self.link_sel) and self._link_of(self.link_sel).type == typ \
                and not b.get_active():
            self.link_sel = self.view.link_sel = None
            self._show_card()
        self.view.queue_draw()

    def _link_of(self, key):
        if not self.report or not key or key[0] not in self.report.map.apps:
            return None
        return next((ln for ln in self.report.map.apps[key[0]].links if ln.to == key[1]), None)

    def _link_picked(self, key) -> None:
        self.link_sel = key if self._link_of(key) else None
        self.view.link_sel = self.link_sel
        self._show_card()
        self.view.queue_draw()

    def _box_moved(self, app_id, xy) -> None:
        """A box was dropped: remember where (every box's current spot, so the arrangement around
        it stays as you see it even if the default layout changes later)."""
        self.saved = {i: self.view.pos[i] for i in self.report.map.apps if i in self.view.pos}
        self.saved[app_id] = xy
        try:
            core.save_layout(self.saved)
        except OSError:
            traceback.print_exc()

    def _reset_layout(self) -> None:
        self.saved = {}
        try:
            core.save_layout({})
        except OSError:
            traceback.print_exc()
        self._apply_view()
        self.view.fit()

    def _tip(self, i: str) -> str:
        a, st = self.report.map.apps[i], self.report.apps[i]
        lines = [f"{a.name} · {a.kind}", a.summary] if a.summary else [f"{a.name} · {a.kind}"]
        lines.append(f"{len(a.features)} features · {st.needs_review} to recheck · "
                     f"changed {ago(time.time() - st.changed) if st.changed else '—'}")
        lines += [f"⚠ {w}" for w in st.down_reasons]
        return "\n".join(lines)

    # -- the APPS list ------------------------------------------------------- #
    def _fill_list(self) -> None:
        r = self.report
        if not r:
            return
        q = self.search.get_text().strip().lower()
        if self.filter == "unmapped":
            self._fill_unmapped(q)
            return
        apps, states = r.map.apps, r.apps

        def hit(i):
            a = apps[i]
            return (not q or q in a.name.lower() or q in i
                    or any(q in f.name.lower() or q in f.text.lower() for f in a.features))
        ids = [i for i in self._visible() if hit(i)]
        if self.filter:
            ids = [i for i in ids if i in self.sets[self.filter]]
        kinds = list(KIND_COLOURS)
        if self.filter == "review":
            ids.sort(key=lambda i: (-states[i].needs_review, apps[i].name.lower()))
        elif self.filter in ("changed", None) and q:
            ids.sort(key=lambda i: -states[i].changed)
        else:
            ids.sort(key=lambda i: (kinds.index(apps[i].kind) if apps[i].kind in kinds else 99,
                                    apps[i].name.lower()))
        title = {None: "All apps · by kind", "review": "Features to recheck · most first",
                 "changed": "Changed since their last review", "down": "Down",
                 "ideas": "With open ideas"}[self.filter]
        self.list_title.set_text(title + (f" · matching “{q}”" if q else ""))
        self.list_count.set_text(str(len(ids)))
        sig = (self.filter, q, tuple((i, apps[i].name, states[i].needs_review, states[i].down,
                                      int(states[i].changed // 60)) for i in ids))
        if sig == self._list_sig:
            self._sync_list()
            return
        self._list_sig = sig
        self._clear(self.listbox)
        self._rows = {}
        now = time.time()
        for i in ids:
            a, st = apps[i], states[i]
            row = Gtk.ListBoxRow()
            row.app = i
            box = hbox(10, "graph-row")
            d = label("")
            d.set_markup(dot(kind_colour(a.kind)))
            d.set_valign(Gtk.Align.START)
            box.append(d)
            texts = vbox(1)
            texts.set_hexpand(True)
            texts.append(label(a.name, "dash-item", ellipsize=Pango.EllipsizeMode.END))
            sub = a.kind + (f" · {a.opens[0]}" if a.opens else "")
            texts.append(label(sub, "hint", ellipsize=Pango.EllipsizeMode.END))
            box.append(texts)
            warn = label("", "hint", xalign=1.0)
            warn.set_width_chars(5)
            if st.down:
                warn.set_markup(red("down"))
                warn.set_tooltip_text("; ".join(st.down_reasons))
            box.append(warn)
            rev = label(f"↻ {st.needs_review}" if st.needs_review else "", "hint", xalign=1.0)
            rev.set_width_chars(5)
            rev.set_tooltip_text("features to recheck")
            box.append(rev)
            age = label(ago(now - st.changed).replace(" ago", "") if st.changed else "—", "hint", xalign=1.0)
            age.set_width_chars(7)
            age.set_tooltip_text("last change to its code")
            box.append(age)
            row.set_child(box)
            row.set_tooltip_text(a.path)
            self.listbox.append(row)
            self._rows[i] = row
        self._sync_list()

    def _fill_unmapped(self, q: str) -> None:
        items = [u for u in self.report.unmapped if not q or q in u.key.lower() or q in u.detail.lower()]
        self.list_title.set_text("Built here, but on no map note")
        self.list_count.set_text(str(len(items)))
        sig = ("unmapped", q, tuple((u.kind, u.key) for u in items))
        if sig == self._list_sig:
            return
        self._list_sig = sig
        self._clear(self.listbox)
        self._rows = {}
        for u in items:
            row = Gtk.ListBoxRow()
            row.app = None
            row.set_activatable(False)
            box = hbox(10, "graph-row")
            box.append(label(u.kind, "hint", xalign=0.0))
            texts = vbox(1)
            texts.set_hexpand(True)
            texts.append(label(u.key, "dash-item", ellipsize=Pango.EllipsizeMode.MIDDLE))
            texts.append(label(u.detail, "hint", ellipsize=Pango.EllipsizeMode.END))
            box.append(texts)
            row.set_child(box)
            row.set_tooltip_text(f"{u.key}\nAdd it to a note in map/apps (code / service / launch), "
                                 "or list it in map/_ignore.md")
            self.listbox.append(row)
        if not items:
            row = Gtk.ListBoxRow()
            row.app = None
            row.set_activatable(False)
            row.set_child(label("Everything built here is on the map.", "hint graph-row"))
            self.listbox.append(row)

    def _sync_list(self, scroll=False) -> None:
        row = self._rows.get(self.selected)
        if not row:
            self.listbox.unselect_all()
            return
        self.listbox.select_row(row)
        if scroll:
            GLib.idle_add(self._scroll_to_row, row)

    def _scroll_to_row(self, row) -> bool:
        if "listbox" not in self.__dict__ or row.get_parent() is not self.listbox:
            return False
        ok, rect = row.compute_bounds(self.listbox)
        if ok:
            adj = self._list_scroll.get_vadjustment()
            top, h = rect.get_y(), rect.get_height()
            if top < adj.get_value() or top + h > adj.get_value() + adj.get_page_size():
                adj.set_value(max(0.0, min(top - adj.get_page_size() / 3,
                                           adj.get_upper() - adj.get_page_size())))
        return False

    @staticmethod
    def _clear(box) -> None:
        while (c := box.get_first_child()) is not None:
            box.remove(c)

    # -- selection, opening -------------------------------------------------- #
    def select(self, app_id, from_list=False) -> None:
        if app_id is not None and (not self.report or app_id not in self.report.map.apps):
            return
        if self.board_mode == "levels":
            if app_id is not None:
                self.levels.go(None, app_id)
            return
        if self.link_sel:
            self.link_sel = self.view.link_sel = None
        if self.board_mode == "flow":
            if app_id is None:           # a click on empty board in Flow keeps the centre
                self._show_card()
                self.view.queue_draw()
                return
            if app_id != self.flow_focus:
                self._centre(app_id)
        self.selected = app_id
        self.view.selected = app_id
        if not from_list:
            self._sync_list(scroll=True)
        self._show_card()
        self.view.queue_draw()

    def level_moved(self, app_id) -> None:
        """LEVELS went somewhere: ``app_id`` is the module open there, if any. It redraws the card."""
        self.link_sel = self.view.link_sel = self.wire_sel = None
        self.levels.board.link_sel = None
        self.selected = self.view.selected = app_id

    def wire_picked(self, key) -> None:
        """LEVELS: a line pressed on its board; its connections go in the card."""
        self.link_sel = None
        self.wire_sel = key
        self._show_card()

    def select_note(self, path: str) -> None:
        """Pick the app whose note is at this absolute path (now, or once the report is read)."""
        if not self.report:
            self._pending = path
            return
        for i, a in self.report.map.apps.items():
            if os.path.normpath(os.path.join(self.report.map.root, a.path)) == os.path.normpath(path):
                self.select(i)
                return

    def show_on_map(self, app_id) -> None:
        """From a workflow step: to SYSTEM, with the app picked out (its kind shown again)."""
        if self.report and app_id in self.report.map.apps:
            kind = self.report.map.apps[app_id].kind
            if kind in self.hidden and kind in self.kind_toggles:
                self.kind_toggles[kind].set_active(True)
        if self.on_view:
            self.on_view("system")
        self.select(app_id)

    def show_workflow(self, wf_id) -> None:
        if self.on_view:
            self.on_view("workflows")
        self._wf_go(wf_id)

    def _note_uri(self, rel_to_map: str) -> str:
        path = os.path.join(self.report.map.root, rel_to_map)
        return ngcore.obsidian_uri(self.vault, os.path.relpath(path, self.vault))

    def open_app_note(self, app_id) -> None:
        if self.report and app_id in self.report.map.apps:
            self.open_uri(self._note_uri(self.report.map.apps[app_id].path))

    def _doc_path(self, doc: str) -> str | None:
        project = os.path.dirname(self.report.map.root)
        for p in (os.path.join(project, doc + ".md"), os.path.join(project, "docs", doc + ".md")):
            if os.path.exists(p):
                return p
        return None

    def _open_doc(self, doc: str) -> None:
        p = self._doc_path(doc)
        if p:
            self.open_uri(ngcore.obsidian_uri(self.vault, os.path.relpath(p, self.vault)))

    @staticmethod
    def _open_folder(path: str) -> None:
        p = core.expand(path)
        folder = p if os.path.isdir(p) else os.path.dirname(p)
        if os.path.isdir(folder):
            hypr_exec("xdg-open " + GLib.shell_quote(folder))

    @staticmethod
    def _review(app_id: str) -> None:
        hypr_exec(f"{REVIEW_LAUNCHER} {GLib.shell_quote(app_id)}")

    def _mark(self, app_id: str, names: list) -> None:
        try:
            core.mark_reviewed(app_id, names)
        except OSError:
            traceback.print_exc()
            return
        self.tick(force=True)            # the store's mtime is in the signature: rebuild now

    # -- the app card -------------------------------------------------------- #
    def _card_signature(self, i):
        if not self.report or i not in self.report.map.apps:
            return (i, self.report is None)
        a, st = self.report.map.apps[i], self.report.apps[i]
        return (i, a.name, a.summary, tuple(a.opens), tuple(a.doc), tuple(a.code), tuple(a.uses),
                tuple((f.name, f.text) for f in a.features), tuple(a.ideas),
                tuple((f.name, f.reviewed, f.why) for f in st.features), tuple(st.warnings),
                st.dirty, int(st.changed // 60), st.running, tuple(st.units.items()),
                tuple((e.day, e.title) for e in st.history[:HISTORY_SHOWN]), len(st.history),
                tuple(st.bound))

    def _links_signature(self):
        r = self.report
        if not r:
            return None
        return tuple((i, ln.to, ln.type, ln.text, tuple(ln.via)) for i, a in sorted(r.map.apps.items())
                     for ln in a.links)

    def _show_card(self) -> None:
        sig = (self._card_signature(self.selected), self.filter == "unmapped", self.board_mode,
               self.flow_depth, self.link_sel, self._links_signature(),
               (self.levels.at, self.wire_sel) if self.board_mode == "levels" else None,
               self._system_text(),      # parts, areas, what is down: all that Claude is told
               tuple((i, len(a.rules)) for i, a in sorted(self.report.map.apps.items())) if self.report else None)
        if sig == self._card_sig:
            return
        adj = self._card_scroll.get_vadjustment()
        keep = adj.get_value() if self._card_sig and self._card_sig[0][:1] == sig[0][:1] else 0.0
        self._card_sig = sig
        if self.mode == "system":        # a rebuild comes here before WORKFLOWS has checked its place
            self._tell_ask()
        self._clear(self.card)
        r = self.report
        if not r:
            self.card.append(label("Reading the map…", "hint"))
            return
        if self.link_sel and self._link_of(self.link_sel):
            self._card_link(self.card, self.link_sel)
        elif self.board_mode == "levels" and self.wire_sel in self.levels.board.wires:
            self._card_wire(self.card, self.wire_sel)
        elif self.board_mode == "levels" and self.levels.at[0] and not self.selected:
            self._card_area(self.card, self.levels.at[0])
        elif not self.selected:
            self._card_overview(self.card)
        else:
            self._card_app(self.card, self.selected, from_workflows=False)
        if keep:
            GLib.idle_add(lambda: adj.set_value(min(keep, adj.get_upper() - adj.get_page_size())) or False)

    def _card_overview(self, box) -> None:
        r = self.report
        box.append(label("Open an app on the map or in the list: its features, what the machine "
                         "says about it, its history and ideas show here. CLAUDE, above, explains "
                         "whatever you have open.", "hint", wrap=True))
        todo = sorted((i for i, st in r.apps.items() if st.needs_review),
                      key=lambda i: -r.apps[i].needs_review)[:6]
        if todo:
            sec = _section("MOST TO RECHECK")
            sec.append(self._app_chips(todo, count=lambda i: r.apps[i].needs_review))
            box.append(sec)
        down = [i for i, st in r.apps.items() if st.down]
        if down:
            sec = _section("DOWN")
            sec.append(self._app_chips(down))
            box.append(sec)
        newest = sorted(r.apps, key=lambda i: -r.apps[i].changed)[:6]
        sec = _section("CHANGED MOST RECENTLY")
        sec.append(self._app_chips(newest))
        box.append(sec)
        sec = _section("THE NOTES")
        sec.append(label("map/apps/*.md and map/workflows/*.md in the arch-linux project. Edit "
                         "them in Obsidian; the format is in map/README.md.", "hint", wrap=True))
        sec.append(btn("Open map/README", "dash-edit", tooltip="Open the format notes in Obsidian",
                       on_click=lambda: self.open_uri(self._note_uri("README.md"))))
        box.append(sec)

    def _card_area(self, box, area) -> None:
        r = self.report
        a = core.find_area(r, area)
        mine = core.in_area(r, area)
        head = vbox(2)
        head.append(label(a.name, "dash-sub graph-title", wrap=True))
        head.append(label(f"area · {len(mine)} module{'s' if len(mine) != 1 else ''} · map/areas.md", "hint", wrap=True, selectable=True))
        if a.text:
            head.append(label(a.text[:1].upper() + a.text[1:], "dash-reading", wrap=True))
        box.append(head)
        sec = _section(f"MODULES · {len(mine)}")
        for i in mine:
            row = vbox(1, "map-link-row")
            row.append(self._app_chips([i]))
            row.append(label(r.map.apps[i].summary, "hint", wrap=True))
            sec.append(row)
        box.append(sec)
        down = [i for i in mine if r.apps[i].down]
        if down:
            sec = _section("DOWN")
            sec.append(self._app_chips(down))
            box.append(sec)
        links = core.area_links(r)
        for title, side in (("NEEDS", 0), ("NEEDED BY", 1)):
            rows = [(k[1 - side], v) for k, v in links.items() if k[side] == area]
            if not rows:
                continue
            sec = _section(f"{title} · {len(rows)} area{'s' if len(rows) != 1 else ''}")
            for other, ls in sorted(rows, key=lambda x: -len(x[1])):
                b = btn(f"{core.find_area(r, other).name}  {len(ls)}", "graph-chip",
                        tooltip="Go to this area", on_click=lambda o=other: self.levels.go(o))
                b.set_halign(Gtk.Align.START)
                sec.append(b)
            box.append(sec)

    def _card_wire(self, box, key) -> None:
        """LEVELS: every connection behind one line."""
        r, board = self.report, self.levels.board
        links = board.wires[key].links
        apps = r.map.apps
        head = vbox(2)
        head.append(label(f"{board.name(key[0])} and {board.name(key[1])}", "dash-sub graph-title", wrap=True))
        head.append(label(f"{len(links)} connection{'s' if len(links) != 1 else ''}", "hint"))
        box.append(head)
        for needer in dict.fromkeys(a for a, _b, _ln in links):
            sec = _section(f"{apps[needer].name.upper()} NEEDS")
            for a, b, ln in links:
                if a == needer:
                    sec.append(self._link_row(b, ln, (a, b)))
            box.append(sec)
        back = btn("Back", "dash-edit", tooltip="Close these connections", on_click=lambda: self.levels._pressed(None))
        back.set_halign(Gtk.Align.START)
        box.append(back)

    def _app_chips(self, ids, count=None) -> Gtk.FlowBox:
        flow = _flow()
        apps = self.report.map.apps
        for i in ids:
            a = apps[i]
            b = Gtk.Button()
            b.add_css_class("graph-chip")
            t = label("", "dash-reading")
            extra = f"  {count(i)}" if count else ""
            t.set_markup(f"{dot(kind_colour(a.kind))} {esc(a.name)}{esc(extra)}")
            b.set_child(t)
            b.set_tooltip_text(a.summary or a.name)
            b.set_halign(Gtk.Align.START)
            b.connect("clicked", lambda _b, i=i: self._chip_clicked(i))
            flow.append(b)
        return flow

    def _chip_clicked(self, i) -> None:
        if self.mode == "workflows":
            self.wf_app = i
            GLib.idle_add(self._show_wf_card)    # not inside the clicked chip's own handler
        else:
            self.select(i)

    def _card_app(self, box, i, from_workflows: bool) -> None:
        r = self.report
        a, st = r.map.apps[i], r.apps[i]
        now = time.time()
        head = vbox(2)
        t = label("", "dash-sub graph-title", wrap=True)
        t.set_markup(f"{dot(kind_colour(a.kind))} {esc(a.name)}")
        head.append(t)
        head.append(label(f"{a.kind} · map/{a.path}", "hint", wrap=True, selectable=True))
        if a.summary:
            head.append(label(a.summary, "dash-reading", wrap=True))
        box.append(head)

        actions = _flow()
        if from_workflows:
            if self.wf_app:              # picked from a chip: the way back to what is open
                actions.append(btn("‹ Back", "dash-edit", tooltip="Back to the details of what is open",
                                   on_click=lambda: self._chip_clicked(None)))
            actions.append(btn("Show on map", "dash-edit", tooltip="This app on the SYSTEM map",
                               on_click=lambda: self.show_on_map(i)))
        actions.append(btn("Edit note", "dash-edit", tooltip="Open its map note in Obsidian",
                           on_click=lambda: self.open_app_note(i)))
        for d in a.doc[:2]:
            if self._doc_path(d):
                actions.append(btn(os.path.basename(d), "dash-edit", tooltip=f"Open {d}.md in Obsidian",
                                   on_click=lambda d=d: self._open_doc(d)))
        code = [c for c in a.code if os.path.exists(core.expand(c))]
        if code:
            actions.append(btn("Code folder", "dash-edit", tooltip=f"Open {os.path.dirname(code[0])} "
                               "in the file manager", on_click=lambda: self._open_folder(code[0])))
        actions.append(btn("Review with Claude", "dash-edit", tooltip="Open Claude Code in a terminal "
                           "to check these features on the machine and suggest what to add next. "
                           "It changes nothing without asking.", on_click=lambda: self._review(i)))
        box.append(actions)
        in_flow = not from_workflows and self.board_mode == "flow" and i == self.flow_focus
        if in_flow:
            self._card_connections(box, i, impact=True)

        facts = Gtk.Grid(column_spacing=12, row_spacing=8, column_homogeneous=True)
        facts.add_css_class("graph-facts")
        if st.running is None and not st.units:
            run = "—"
        elif st.down:
            run = red("down")
        else:
            run = "running" if st.running else "active"
        facts.attach(_fact(run, "status", markup=True), 0, 0, 1, 1)
        facts.attach(_fact(ago(now - st.changed) if st.changed else "—", "changed"), 1, 0, 1, 1)
        facts.attach(_fact(str(st.dirty), "uncommitted"), 2, 0, 1, 1)
        facts.attach(_fact(str(len(st.history)), "history"), 3, 0, 1, 1)
        box.append(facts)

        lines = []
        if st.bound:
            lines.append("opens with " + "  ·  ".join(esc(c.replace("+", " + ")) for c, _ in st.bound))
        others = [o for o in a.opens if not core.is_combo(o)]
        if others:
            lines.append("also " + "  ·  ".join(esc(o) for o in others))
        for u, s in st.units.items():
            lines.append(f"{esc(u)}: " + (esc(s) if s in core.OK_STATES else red(s)))
        unit_lines = {f"{u} is {s}" for u, s in st.units.items()}      # already shown just above
        lines += [red("⚠ " + w) for w in st.warnings if w not in unit_lines]
        if lines:
            info = label("", "hint", wrap=True)
            info.set_markup("\n".join(lines))
            box.append(info)

        need = [f for f in st.features if f.why]
        sec = vbox(4)
        fh = hbox(8)
        fh.append(label(f"FEATURES · {len(st.features)}" + (f" · {len(need)} to recheck" if need else ""),
                        "dash-label"))
        fh.append(Gtk.Box(hexpand=True))
        if need:
            fh.append(btn("✓ all", "dash-edit map-tick", tooltip="Mark every feature rechecked today",
                          on_click=lambda: self._mark(i, [f.name for f in st.features])))
        sec.append(fh)
        for f in st.features:
            row = hbox(10, "map-feature")
            texts = vbox(1)
            texts.set_hexpand(True)
            texts.append(label(f.name, "dash-item", wrap=True))
            if f.text:
                texts.append(label(f.text, "hint", wrap=True))
            state = label("", "hint", xalign=1.0)
            state.set_valign(Gtk.Align.START)
            if f.why == "never":
                state.set_text("not checked")
            elif f.why == "changed":
                state.set_markup(dot(AMBER, f"changed since {f.reviewed}"))
                state.set_tooltip_text("A CHANGELOG entry about this app is newer than this check")
            elif f.why == "old":
                state.set_markup(dot(AMBER, f"checked {f.reviewed}"))
            else:
                state.set_markup(dot(GREEN, "✓ " + ("today" if f.reviewed == time.strftime("%Y-%m-%d")
                                                    else f.reviewed)))
            row.append(texts)
            row.append(state)
            tick = btn("✓", "dash-edit map-tick", tooltip="I rechecked this: mark it today",
                       on_click=lambda n=f.name: self._mark(i, [n]))
            tick.set_valign(Gtk.Align.START)
            row.append(tick)
            sec.append(row)
        if not st.features:
            sec.append(label("No features listed yet: add them under ## Features in the note.", "hint", wrap=True))
        box.append(sec)

        rl = hbox(8)
        rl.append(label(f"RULES · {len(a.rules)}", "dash-label"))
        if a.rules:
            rl.append(label(", ".join(x.name for x in a.rules[:3]) + ("…" if len(a.rules) > 3 else ""),
                            "hint", ellipsize=Pango.EllipsizeMode.END))
        rl.get_last_child().set_hexpand(True)
        rl.append(btn("Rules →", "dash-edit map-tick", tooltip="How this system must be built and "
                      "handled: open it on the RULES view", on_click=lambda: self.show_rules(i)))
        box.append(rl)

        open_ideas = [t for d, t in a.ideas if not d]
        if a.ideas:
            sec = _section(f"IDEAS · {len(open_ideas)} open")
            for d, t in a.ideas:
                lab = label("", "dash-reading map-idea" + (" map-done" if d else ""), wrap=True)
                lab.set_markup(("☑ " if d else "☐ ") + esc(t))
                sec.append(lab)
            box.append(sec)

        if not in_flow:
            self._card_connections(box, i, from_workflows=from_workflows)
        flows = [w for w in r.map.workflows.values() if any(s.app == i for s in core.walk(w.steps))]
        if flows:
            sec = _section(f"IN WORKFLOWS · {len(flows)}")
            flow = _flow()
            for w in flows:
                flow.append(btn(w.name, "graph-chip", tooltip=w.summary or w.name,
                                on_click=lambda w=w.id: self.show_workflow(w)))
            sec.append(flow)
            box.append(sec)

        if st.history:
            sec = _section(f"HISTORY · {len(st.history)}")
            for e in st.history[:HISTORY_SHOWN]:
                row = hbox(10)
                row.append(label(e.day, "hint"))
                t = label(e.title, "dash-reading", wrap=True)
                t.set_hexpand(True)
                row.append(t)
                sec.append(row)
            if len(st.history) > HISTORY_SHOWN:
                sec.append(label(f"… and {len(st.history) - HISTORY_SHOWN} older entries in CHANGELOG.md",
                                 "hint"))
            box.append(sec)

    # -- connections in the card ---------------------------------------------- #
    def _card_connections(self, box, i, impact=False, from_workflows=False) -> None:
        """FLOW row (counts + the way into Flow), then NEEDS and NEEDED BY in words."""
        r = self.report
        nd, nb = core.needs(r, i), core.needed_by(r, i)
        row = hbox(10)
        row.append(caption("FLOW"))
        row.append(label(f"needs {len(nd)} · needed by {len(nb)}", "hint", ellipsize=Pango.EllipsizeMode.END))
        row.get_last_child().set_hexpand(True)
        if not from_workflows and self.board_mode == "flow" and i == self.flow_focus:
            row.append(btn("Whole map", "dash-edit map-tick", tooltip="Back to every system on the board",
                           on_click=lambda: self._set_board_mode("map")))
        else:
            row.append(btn("Flow →", "dash-edit map-tick", tooltip="This system in the middle of the board: "
                           "what it needs, what needs it, what passes along each line",
                           on_click=lambda: self.show_flow(i)))
        box.append(row)
        if impact:
            self._card_impact(box, i)
        for title, rows, tip in (("NEEDS", nd, "What this system needs (its note's Connections)"),
                                 ("NEEDED BY", nb, "Systems whose Connections name this one: a change "
                                                   "here can reach them")):
            if not rows:
                continue
            sec = _section(f"{title} · {len(rows)}")
            sec.set_tooltip_text(tip)
            for j, ln in rows:
                key = (i, j) if title == "NEEDS" else (j, i)
                sec.append(self._link_row(j, ln, key, pick=not from_workflows))
            box.append(sec)

    def _link_row(self, j, ln, key, pick=True) -> Gtk.Widget:
        a = self.report.map.apps[j]
        row = vbox(1, "map-link-row")
        top = hbox(8)
        b = Gtk.Button()
        b.add_css_class("graph-chip")
        t = label("", "dash-reading")
        t.set_markup(f"{dot(kind_colour(a.kind))} {esc(a.name)}")
        b.set_child(t)
        b.set_tooltip_text(a.summary or a.name)
        b.connect("clicked", lambda _b, j=j: self._chip_clicked(j))
        top.append(b)
        typ = label("", "hint")
        typ.set_markup(dot(LINK_COLOURS.get(ln.type, TEXT_DIM), LINK_GLYPH.get(ln.type, "━━"))
                       + f" {esc(ln.type)}")
        top.append(typ)
        top.append(Gtk.Box(hexpand=True))
        if pick:
            top.append(btn("›", "dash-icon map-tick", tooltip="This connection in the card, picked out on the board",
                           on_click=lambda: self._link_picked(key)))
        row.append(top)
        if ln.text or ln.via:
            txt = esc(ln.text) + (("  <span alpha='70%'>via " + esc(", ".join(ln.via)) + "</span>")
                                  if ln.via else "")
            d = label("", "hint", wrap=True)
            d.set_markup(txt)
            row.append(d)
        return row

    def _card_impact(self, box, i) -> None:
        r = self.report
        a = r.map.apps[i]
        d1, d2, dall, dist = core.impact(r, i)
        sec = _section("IMPACT")
        if not dist:
            sec.append(label(f"Nothing on the map needs {a.name}: a change to it stays inside it.",
                             "dash-reading", wrap=True))
        else:
            sec.append(label(f"Changing {a.name} reaches {d1} directly · {d2} within 2 steps · {dall} in all.",
                             "dash-reading", wrap=True))
            ruled = [j for j, _d in sorted(dist.items(), key=lambda kv: (kv[1], r.map.apps[kv[0]].name.lower()))
                     if r.map.apps[j].rules]
            if ruled:
                sec.append(label("Rules to check there", "hint"))
                flow = _flow()
                for j in ruled:
                    b2 = r.map.apps[j]
                    b = Gtk.Button()
                    b.add_css_class("graph-chip")
                    t = label("", "dash-reading")
                    t.set_markup(f"{dot(kind_colour(b2.kind))} {esc(b2.name)}  <b>{len(b2.rules)}</b>"
                                 + (f" <span alpha='60%'>· {dist[j]} steps</span>" if dist[j] > 1 else ""))
                    b.set_child(t)
                    b.set_tooltip_text(f"{len(b2.rules)} rules. Click to read them on RULES")
                    b.connect("clicked", lambda _b, j=j: self.show_rules(j))
                    flow.append(b)
                sec.append(flow)
        acts = hbox(10)
        acts.append(btn("Copy as prompt", "dash-edit", tooltip="Copy how it connects, what a change can "
                        "reach and the rules to check, to paste into a Claude session",
                        on_click=lambda: self._copy(core.flow_text(r, i), "the flow", self.card_flash)))
        self.card_flash = label("", "hint")
        acts.append(self.card_flash)
        sec.append(acts)
        box.append(sec)

    def _card_link(self, box, key) -> None:
        """One connection picked on the board: who needs whom, what passes, through what."""
        r = self.report
        a, b = key
        A, B = r.map.apps[a], r.map.apps[b]
        ln = self._link_of(key)
        col = LINK_COLOURS.get(ln.type, TEXT_DIM)
        head = vbox(2)
        t = label("", "dash-sub graph-title", wrap=True)
        t.set_markup(f"{dot(kind_colour(A.kind))} {esc(A.name)}  <span alpha='60%'>needs</span>  "
                     f"{dot(kind_colour(B.kind))} {esc(B.name)}")
        head.append(t)
        k = label("", "dash-reading")
        k.set_markup(dot(col, LINK_GLYPH.get(ln.type, "━━")) + f" <b>{esc(ln.type)}</b>: "
                     + esc(f"{A.name} {LINK_MEANING.get(ln.type, '')}"))
        head.append(k)
        box.append(head)
        if ln.text:
            box.append(label(ln.text, "dash-reading", wrap=True, selectable=True))
        if ln.via:
            sec = _section("VIA")
            for v in ln.via:
                lv = label("", "dash-reading", wrap=True, selectable=True)
                lv.set_markup(f"<tt>{esc(v)}</tt>")
                sec.append(lv)
            box.append(sec)
        wf = [w for w in self.view.workflows.get(key, []) if w in r.map.workflows]
        if wf:
            sec = _section(f"IN WORKFLOWS · {len(wf)}")
            flow = _flow()
            for w in wf:
                flow.append(btn(r.map.workflows[w].name, "graph-chip", tooltip=r.map.workflows[w].summary
                                or "Open this workflow", on_click=lambda w=w: self.show_workflow(w)))
            sec.append(flow)
            box.append(sec)
        if ln.said:
            box.append(label(f"The note says '{ln.said}': not one of "
                             f"{', '.join(core.LINK_TYPES[:-1])}, so it's drawn as a plain line.",
                             "hint", wrap=True))
        acts = _flow()
        for j, nm in ((a, A.name), (b, B.name)):
            acts.append(btn(nm, "dash-edit", tooltip="Select it (in Flow: centre on it)",
                            on_click=lambda j=j: self.select(j)))
        acts.append(btn("Edit in Obsidian", "dash-edit", tooltip=f"Open {A.name}'s note: the line is "
                        "under its Connections", on_click=lambda: self.open_app_note(a)))
        acts.append(btn("Back", "dash-edit", tooltip="Close this connection",
                        on_click=lambda: self._link_picked(None)))
        box.append(acts)

    # -- RULES --------------------------------------------------------------- #
    def _rules_of(self, i) -> list:
        r = self.report
        if i == core.EVERYWHERE:
            return r.house
        return r.map.apps[i].rules if i in r.map.apps else []

    def _rule_matches(self, rule) -> bool:
        q = self.rules_search.get_text().strip().lower()
        return not q or q in rule.name.lower() or q in rule.text.lower() or q in rule.category

    def _rules_query_changed(self) -> None:
        self._fill_rules_list()
        self._show_rules()

    def show_rules(self, app_id) -> None:
        """From an app card: to RULES with that app picked."""
        if self.on_view:
            self.on_view("rules")
        self._rules_pick(app_id)

    def _rules_pick(self, i, from_list=False) -> None:
        r = self.report
        if r and i != core.EVERYWHERE and i not in r.map.apps:
            return
        self.rules_sel = i
        if not from_list:
            self._fill_rules_list(force=True)
        self._show_rules()

    def _fill_rules_list(self, force=False) -> None:
        r = self.report
        if not r:
            return
        q = self.rules_search.get_text().strip().lower()
        if self.rules_sel != core.EVERYWHERE and self.rules_sel not in r.map.apps:
            self.rules_sel = core.EVERYWHERE
        entries = [(core.EVERYWHERE, "Everywhere (house rules)", None, r.house)]
        apps = sorted(r.map.apps.values(), key=lambda a: (not a.rules, a.name.lower()))
        entries += [(a.id, a.name, a.kind, a.rules) for a in apps]
        rows = []
        for i, name, kind, rules in entries:
            hits = sum(1 for x in rules if self._rule_matches(x))
            if q and not hits and q not in name.lower():
                continue
            rows.append((i, name, kind, len(rules), hits if q else None))
        sig = (tuple(rows), self.rules_sel)
        if sig == self._rules_list_sig and not force:
            return
        self._rules_list_sig = sig
        self._clear(self.rules_list)
        pick = None
        for i, name, kind, n, hits in rows:
            row = Gtk.ListBoxRow()
            row.app = i
            box = hbox(8, "graph-row")
            t = label("", "dash-reading", ellipsize=Pango.EllipsizeMode.END)
            mark = "★" if kind is None else dot(kind_colour(kind))
            t.set_markup(f"{mark} {esc(name)}")
            t.set_hexpand(True)
            box.append(t)
            box.append(label(f"{hits}/{n}" if hits is not None else str(n) if n else "—", "hint"))
            if not n:
                box.add_css_class("map-done")
            row.set_child(box)
            self.rules_list.append(row)
            if i == self.rules_sel:
                pick = row
        self.rules_list.select_row(pick)
        total = sum(len(a.rules) for a in r.map.apps.values()) + len(r.house)
        self.rules_count.set_text(f"{total} rules")

    def _rules_signature(self):
        r = self.report
        if not r:
            return None
        i = self.rules_sel
        rules = self._rules_of(i)
        rev = r.reviews.get(i, {}) if isinstance(r.reviews.get(i), dict) else {}
        app = r.map.apps.get(i)
        dpath = self._diagram_path(app) if app else None
        return (i, self.rules_search.get_text().strip().lower(), self.rules_notes_open,
                app and (app.name, app.summary, app.path, tuple(app.uses)),
                tuple((x.name, x.text, x.category, x.who, x.day, tuple(x.memory), tuple(x.links),
                       rev.get("rule:" + x.name)) for x in rules),
                tuple((u, len(r.map.apps[u].rules)) for u in (app.uses if app else []) if u in r.map.apps),
                tuple((m.slug, m.description, m.day) for m in r.memories.get(i, [])),
                len(r.house), dpath, dpath and os.path.getmtime(dpath), date.today().isoformat())

    def _diagram_path(self, app) -> str | None:
        if not app or not app.diagram:
            return None
        p = os.path.normpath(os.path.join(self.report.map.root, app.diagram))
        return p if os.path.isfile(p) else None

    def _show_rules(self) -> None:
        sig = self._rules_signature()
        if sig is not None and sig == self._rules_sig:
            return
        adj = self._rules_scroll.get_vadjustment()
        keep = adj.get_value() if self._rules_sig and sig and self._rules_sig[0] == sig[0] else 0.0
        self._rules_sig = sig
        self._clear(self.rules_card)
        self._clear(self.rules_vis)
        if not self.report:
            self.rules_card.append(label("Reading the map…", "hint"))
            return
        self._rules_middle(self.rules_card, self.rules_sel)
        self._rules_visuals(self.rules_vis, self.rules_sel)
        if keep:
            GLib.idle_add(lambda: adj.set_value(min(keep, adj.get_upper() - adj.get_page_size())) or False)

    def _rules_middle(self, box, i) -> None:
        r = self.report
        rules = self._rules_of(i)
        rev = r.reviews.get(i, {}) if isinstance(r.reviews.get(i), dict) else {}
        everywhere = i == core.EVERYWHERE
        app = None if everywhere else r.map.apps[i]
        name, note, _rs, inh, mems = core.rules_for(r, i)

        head = vbox(2)
        t = label("", "dash-sub graph-title", wrap=True)
        t.set_markup(("★ " if everywhere else f"{dot(kind_colour(app.kind))} ") + esc(name))
        head.append(t)
        where = ("CLAUDE.md › House Rules: they apply to every system" if everywhere
                 else f"map/{app.path} › Rules")
        head.append(label(where, "hint", wrap=True, selectable=True))
        if app and app.summary:
            head.append(label(app.summary, "dash-reading", wrap=True))
        box.append(head)

        days = {x.name: core.rule_day(i, x, r.reviews) for x in rules}
        stale = sum(1 for x in rules if core.rule_stale(days[x.name]))
        n_inh = sum(len(rs) for _u, rs in inh)
        bits = [f"{len(rules)} rules", f"{sum(1 for x in rules if x.who == 'you')} from you",
                f"{sum(1 for x in rules if x.who == 'claude')} from Claude"]
        if stale:
            bits.append(f"{stale} to reconfirm")
        if n_inh:
            bits.append(f"{n_inh} inherited from {sum(1 for _u, rs in inh if rs)}")
        if mems:
            bits.append(f"{len(mems)} Claude notes")
        box.append(label(" · ".join(bits), "hint", wrap=True))

        actions = _flow()
        actions.append(btn("Copy all as prompt", "dash-edit",
                           tooltip="Copy these rules, the inherited ones and Claude's notes as one "
                                   "block to paste into a Claude session",
                           on_click=lambda: self._copy(core.rules_text(r, i), "all the rules, as a prompt")))
        actions.append(btn("Copy rules only", "dash-edit", tooltip="Only this system's own rules",
                           on_click=lambda: self._copy(core.rules_text(r, i, inherited=False, notes=False),
                                                       f"{len(rules)} rules")))
        actions.append(btn("Edit in Obsidian", "dash-edit",
                           tooltip="Open " + ("CLAUDE.md" if everywhere else "the map note") + " in Obsidian",
                           on_click=lambda: self._rules_edit(i)))
        actions.append(btn("Discuss with Claude", "dash-edit",
                           tooltip="Open Claude Code in a terminal to check these rules against the "
                                   "code and history, and propose new or changed ones. It changes "
                                   "nothing without asking.",
                           on_click=lambda: hypr_exec(f"{REVIEW_LAUNCHER} --rules {GLib.shell_quote(i)}")))
        box.append(actions)
        self.rules_flash = label("", "hint")
        box.append(self.rules_flash)

        shown = [x for x in rules if self._rule_matches(x)]
        if self.rules_search.get_text().strip() and len(shown) != len(rules):
            box.append(label(f"{len(shown)} of {len(rules)} match the search", "hint"))
        for cat in core.RULE_CATS:
            group = [x for x in shown if x.category == cat]
            if not group:
                continue
            sec = vbox(6)
            hd = label("", "dash-label")
            hd.set_markup(f"{dot(RULE_COLOURS[cat])} {cat.upper()} · {len(group)}")
            sec.append(hd)
            for x in group:
                sec.append(self._rule_row(i, x, days[x.name]))
            box.append(sec)
        if not rules:
            box.append(label("No rules yet. Write them under ## Rules in the note (the format is in "
                             "map/README.md), or Discuss with Claude to draft them from the docs, the "
                             "history and Claude's notes.", "hint", wrap=True))

        if mems:
            notes = vbox(6, "rules-notes")
            tog = Gtk.Button()
            tog.add_css_class("map-wf-title")
            tl = label(("▾ " if self.rules_notes_open else "▸ ")
                       + f"CLAUDE'S TECHNICAL NOTES · {len(mems)}", "dash-label")
            tog.set_child(tl)
            tog.set_halign(Gtk.Align.START)
            tog.set_tooltip_text("What Claude has learned about this system (its memory, outside the "
                                 "vault). Read only: promote one to a rule with Discuss with Claude.")
            tog.connect("clicked", lambda _b: self._toggle_notes())
            notes.append(tog)
            rev_ = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
                                transition_duration=150, reveal_child=self.rules_notes_open)
            inner = vbox(8)
            for m in mems:
                row = hbox(10, "map-feature")
                texts = vbox(1)
                texts.set_hexpand(True)
                texts.append(label(m.name, "dash-item", wrap=True))
                texts.append(label(m.description, "hint", wrap=True, selectable=True))
                texts.append(label(f"{m.type or 'note'} · {m.day} · {m.path.replace(core.HOME, '~')}",
                                   "hint rules-meta", wrap=True))
                row.append(texts)
                c = btn("⧉", "dash-edit map-tick", tooltip="Copy this note",
                        on_click=lambda m=m: self._copy(f"- {m.name}: {m.description}", "the note"))
                c.set_valign(Gtk.Align.START)
                row.append(c)
                inner.append(row)
            rev_.set_child(inner)
            notes.append(rev_)
            box.append(notes)

    def _rule_row(self, i, x, day) -> Gtk.Widget:
        row = hbox(10, "map-feature rules-row")
        row.append(RuleStrip(RULE_COLOURS.get(x.category, TEXT_DIM)))
        texts = vbox(2)
        texts.set_hexpand(True)
        nm = label("", "dash-item", wrap=True)
        nm.set_markup(_inline_code(x.name))
        texts.append(nm)
        if x.text:
            body = label("", "dash-reading", wrap=True, selectable=True)
            body.set_markup(_inline_code(x.text))
            texts.append(body)
        meta = []
        if x.who:
            meta.append("you decided" if x.who == "you" else "Claude learned")
        if day:
            meta.append(("confirmed " if day != x.day else "") + day)
        src = [f"memory {m}" for m in x.memory] + list(x.links)
        if src:
            meta.append("from " + ", ".join(src))
        m = label("", "hint rules-meta", wrap=True)
        markup = esc(" · ".join(meta)) if meta else ""
        if core.rule_stale(day):
            markup += ("  " if markup else "") + dot(AMBER, "reconfirm" if day else "undated")
        m.set_markup(markup)
        texts.append(m)
        row.append(texts)
        tools = vbox(2)
        tools.set_valign(Gtk.Align.START)
        tools.append(btn("⧉", "dash-edit map-tick", tooltip="Copy this rule",
                         on_click=lambda: self._copy(core._rule_line(x), "the rule")))
        tools.append(btn("✓", "dash-edit map-tick", tooltip="Still holds: mark it confirmed today",
                         on_click=lambda: self._confirm_rule(i, x.name)))
        row.append(tools)
        return row

    def _rules_visuals(self, box, i) -> None:
        r = self.report
        rules = self._rules_of(i)
        app = r.map.apps.get(i)

        dpath = self._diagram_path(app)
        if dpath:
            sec = _section("DIAGRAM")
            pic = Gtk.Picture.new_for_filename(dpath)
            pic.set_can_shrink(True)
            pic.set_content_fit(Gtk.ContentFit.CONTAIN)
            pic.set_size_request(-1, DIAGRAM_HEIGHT)
            pic.set_tooltip_text(f"map/{app.diagram} (click to open it)")
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, p=dpath: hypr_exec("xdg-open " + GLib.shell_quote(p)))
            pic.add_controller(click)
            sec.append(pic)
            box.append(sec)

        sec = _section("RULE MIX")
        mix = hbox(18)
        counts = [(sum(1 for x in rules if x.category == c), c) for c in core.RULE_CATS]
        mix.append(RuleRing([(n, RULE_COLOURS[c]) for n, c in counts]))
        legend = vbox(5)
        legend.set_valign(Gtk.Align.CENTER)
        for n, c in counts:
            if n or c != "other":
                lab = label("", "dash-reading" + ("" if n else " map-done"))
                lab.set_markup(f"{dot(RULE_COLOURS[c])} {c.capitalize()}  <b>{n}</b>")
                legend.append(lab)
        mix.append(legend)
        sec.append(mix)
        box.append(sec)

        sec = _section("WHO SET THEM · WHEN")
        items, undated = [], 0
        for x in rules:
            d = core.rule_day(i, x, r.reviews)
            if d:
                items.append((d, x.who, core.rule_stale(d), x.name, RULE_COLOURS.get(x.category, TEXT_DIM)))
            else:
                undated += 1
        sec.append(RuleTimeline(items))
        key = label("", "hint", wrap=True)
        you = sum(1 for x in rules if x.who == "you")
        cl = sum(1 for x in rules if x.who == "claude")
        key.set_markup(f"● you {you}   ○ Claude {cl}   {dot(AMBER, '◯')} not confirmed in "
                       f"{core.CONFIRM_DAYS} d" + (f"   · {undated} undated" if undated else ""))
        sec.append(key)
        box.append(sec)

        sec = _section("ALSO APPLIES")
        if i == core.EVERYWHERE:
            sec.append(label("These apply to every system: the Rules of each app add to them.",
                             "hint", wrap=True))
        else:
            tree = vbox(2)
            top = label("", "dash-reading")
            top.set_markup(f"{dot(kind_colour(app.kind))} <b>{esc(app.name)}</b>  needs")
            tree.append(top)
            used = [u for u in app.uses if u in r.map.apps]
            branches = [(u, r.map.apps[u].name, r.map.apps[u].kind, len(r.map.apps[u].rules)) for u in used]
            branches.append((core.EVERYWHERE, "House rules", None, len(r.house)))
            for k, (u, nm, kind, n) in enumerate(branches):
                b = Gtk.Button()
                b.add_css_class("map-wf-title")
                t = label("", "dash-reading" + ("" if n else " map-done"))
                glyph = "└─" if k == len(branches) - 1 else "├─"
                mark = "★" if kind is None else dot(kind_colour(kind))
                t.set_markup(f"<tt>{glyph}</tt> {mark} {esc(nm)}  <b>{n}</b>")
                b.set_child(t)
                b.set_halign(Gtk.Align.START)
                b.set_tooltip_text(f"{n} rules: they apply here too. Click to read them")
                b.connect("clicked", lambda _b, u=u: self._rules_pick(u))
                tree.append(b)
            sec.append(tree)
            users = sorted((a.name for a in r.map.apps.values() if i in a.uses), key=str.lower)
            if users:
                sec.append(label(f"Its rules reach {len(users)} that need it: " + ", ".join(users),
                                 "hint", wrap=True))
            sec.append(btn("Flow →", "dash-edit", tooltip="How it connects: on the SYSTEM board in Flow",
                           on_click=lambda: self.show_flow(i)))
        box.append(sec)

    def _copy(self, text: str, what: str, flash=None) -> None:
        try:
            self.get_display().get_clipboard().set(text)
        except Exception:
            traceback.print_exc()
            return
        flash = flash if flash is not None else getattr(self, "rules_flash", None)
        if flash is not None:
            flash.set_text(f"Copied {what}.")
            GLib.timeout_add(2500, _clear_flash, flash)

    def _rules_edit(self, i) -> None:
        if i == core.EVERYWHERE:
            p = core.claude_md_path()
            if os.path.exists(p):
                self.open_uri(ngcore.obsidian_uri(self.vault, os.path.relpath(p, self.vault)))
        else:
            self.open_app_note(i)

    def _confirm_rule(self, i, name) -> None:
        self._mark(i, ["rule:" + name])

    def _toggle_notes(self) -> None:
        self.rules_notes_open = not self.rules_notes_open
        self._show_rules()

    # -- WORKFLOWS ----------------------------------------------------------- #
    def _wf_kind_toggled(self, b, kind) -> None:
        if self._setting:
            return
        if not b.get_active():           # one stays on
            self._setting = True
            b.set_active(True)
            self._setting = False
            return
        self._setting = True
        for k, other in self.wf_segs.items():
            other.set_active(k == kind)
        self._setting = False
        self.wf_kind = kind
        self._fill_workflows()

    def _side_toggled(self, b, key) -> None:
        if self._setting:
            return
        self.side_key = key
        self._place_ask()
        if key == "claude":
            self.ask.focus_entry()

    def _place_ask(self) -> None:
        """Show DETAILS or CLAUDE beside the view on screen; the chat panel moves there with it."""
        self._setting = True
        for toggles in self.side_segs.values():
            for k, t in toggles.items():             # one stays on
                t.set_active(k == self.side_key)
        self._setting = False
        stack = self.side_stacks.get(self.mode)
        if stack is None:                            # RULES has no chat
            return
        if self.side_key == "claude":
            if self.ask is None:
                import ask_panel                     # only when first wanted
                self.ask = ask_panel.AskPanel()
            old = self.ask.get_parent()
            if old is not stack:
                if old is not None:
                    old.set_visible_child_name("details")
                    old.remove(self.ask)
                stack.add_named(self.ask, "claude")
            self._tell_ask()
        stack.set_visible_child_name(self.side_key)

    def _system_text(self) -> str:
        """What is open on SYSTEM, as Claude gets it."""
        r = self.report
        if not r:
            return ""
        if self.board_mode == "levels":
            return core.level_text(r, *self.levels.at)
        i = self.selected
        return core.level_text(r, None, i) + ("\n" + core.flow_text(r, i) if i and self.board_mode == "flow" else "")

    def _tell_ask(self) -> None:
        """What is open now, for the chat: a short name, and the text Claude is given with it."""
        r = self.report
        if self.ask is None or not r:
            return
        more = (core.code_folders(r), os.path.dirname(r.map.root))
        if self.mode == "system":
            i = self.selected
            about = self.levels.about() if self.board_mode == "levels" else \
                r.map.apps[i].name if i else "the whole system"
            self.ask.set_context(about, self._system_text(), *more)
        elif self.mode == "workflows" and self.wf_at is None:
            names = [f"- {w.name} ({w.kind}): {w.summary}" for w in r.map.workflows.values()]
            self.ask.set_context("all the workflows", "The list of all my workflows:\n" + "\n".join(names)
                                 + f"\nTheir notes: {os.path.join(r.map.root, 'workflows')}", *more)
        elif self.mode == "workflows":
            wid, path = self.wf_at
            self.ask.set_context(" › ".join([r.map.workflows[wid].name, *self._wf_names]),
                                 core.workflow_text(r, wid, path), *more)

    # going in and out
    def _wf_go(self, wid, path=(), back_from=None) -> None:
        """Open a workflow, or the step at ``path`` in it; ``wid`` None = all of them. ``back_from``:
        the step or workflow just left, which gets the focus. Drawn when idle: this runs in the
        handler of a button the redraw removes."""
        self.wf_cards.moved()
        self.wf_at = (wid, tuple(path)) if wid else None
        self._wf_names = []
        self.wf_app = None
        if self.report and self.wf_at and wid in self.report.map.workflows:
            w = self.report.map.workflows[wid]
            self._wf_names = [core.find_step(w, path[:k]).name for k in range(1, len(path) + 1)]
        GLib.idle_add(self._wf_draw, back_from)

    def _wf_draw(self, back_from=None) -> bool:
        if getattr(self, "_released", False) or "wf_box" not in self.__dict__:
            return False
        try:
            self._wf_focus = back_from or "first"
            self._fill_workflows()
            self._show_wf_card()
        except Exception:
            traceback.print_exc()
        return False

    def _wf_up(self) -> bool:
        if self.wf_at is None:
            return False
        wid, path = self.wf_at
        if path:
            self._wf_go(wid, path[:-1], back_from=path)
        else:
            self._wf_go(None, back_from=wid)
        return True

    def _wf_key(self, _c, kv, _code, state) -> bool:
        mods = state & Gtk.accelerator_get_default_mod_mask()
        return kv == Gdk.KEY_Left and mods == Gdk.ModifierType.ALT_MASK and self._wf_up()

    def _wf_check(self) -> None:
        """After a rebuild: the same step, found by its name when an edit moved it, or the nearest
        level above it that is still there."""
        if self.wf_at is None:
            return
        wid, path = self.wf_at
        w = self.report.map.workflows.get(wid)
        if w is None:
            self.wf_at, self._wf_names = None, []
            return
        steps, out = w.steps, []
        for n, name in zip(path, self._wf_names):
            st = next((x for x in steps if x.n == n and x.name == name), None) \
                or next((x for x in steps if x.name == name), None)
            if st is None:
                break
            out.append(st.n)
            steps = st.children
        self.wf_at, self._wf_names = (wid, tuple(out)), self._wf_names[:len(out)]

    def _fill_wf_trail(self, w, at) -> None:
        self.wf_trail.set_visible(at is not None)
        if at is None:
            self._clear(self.wf_trail)
            return
        wid, path = at
        stops = [("Workflows", lambda: self._wf_go(None, back_from=wid)),
                 (w.name, lambda: self._wf_go(wid, back_from=path[:1]))]
        stops += [(n, lambda k=k: self._wf_go(wid, path[:k], back_from=path[:k + 1]))
                  for k, n in enumerate(self._wf_names, 1)]
        fill_trail(self.wf_trail, stops)

    # the three screens
    def _fill_workflows(self) -> None:
        r = self.report
        if not r:
            return
        self._wf_check()
        at = self.wf_at
        w = r.map.workflows[at[0]] if at else None
        st = core.find_step(w, at[1]) if at else None
        files = self.wf_cards.via_rows(st) if st and not st.children else ()
        sig = (at, self.wf_kind, files,
               tuple((x.id, x.name, x.kind, x.summary, repr(x.steps), tuple(r.workflows[x.id].items()))
                     for x in ([w] if w else r.map.workflows.values())),
               tuple((i, a.name, a.kind) for i, a in r.map.apps.items()), self._links_signature() if st else None)
        focus = self.__dict__.pop("_wf_focus", None)
        if sig == getattr(self, "_wf_sig", None):
            return
        same_place = getattr(self, "_wf_drawn", 0) == at
        self._wf_sig, self._wf_drawn = sig, at
        adj = self._wf_scroll.get_vadjustment()
        keep = adj.get_value() if same_place else 0.0
        # never remove the widget that has the focus: park it on the scroller first
        root = self.get_root()
        held = root.get_focus() if root else None
        inside = held is not None and any(held.is_ancestor(x) for x in (self.wf_box, self.wf_trail))
        if inside:
            self._wf_scroll.grab_focus()
        self.wf_cards.clear()
        self._fill_wf_trail(w, at)
        self.wf_show.set_visible(at is None)
        if at is None:
            self.wf_hint.set_text("Open a workflow to go into it")
            self._wf_tiles()
        elif st is None or st.children:
            self.wf_hint.set_text("Open a step to go into it · Alt+← back")
            self.wf_cards.heading(st.name if st else w.name, st.text if st else w.summary,
                                  "goes through " + ", ".join(st.via) if st and st.via else "")
            self.wf_cards.chain(w, st.children if st else w.steps, r.workflows[w.id])
        else:
            self.wf_hint.set_text("Alt+← back")
            self.wf_cards.last_step(w, st, files, r.workflows[w.id])
        if inside or focus:
            self.wf_cards.focus(focus)
        GLib.idle_add(lambda: adj.set_value(min(keep, max(0.0, adj.get_upper() - adj.get_page_size())))
                      or False)

    def _apps_in(self, steps) -> list:
        """The apps the steps go through, each once, in order."""
        return list(dict.fromkeys(s.app for s in core.leaves(steps) if s.app in self.report.map.apps))

    def _wf_tiles(self) -> None:
        r = self.report
        any_shown = False
        for kind, title, what in (("routine", "ROUTINES", "how you work, across tools"),
                                  ("flow", "FLOWS", "how data moves between the parts")):
            wfs = sorted((w for w in r.map.workflows.values() if (w.kind == "flow") == (kind == "flow")),
                         key=lambda w: w.name.lower())
            if not wfs or self.wf_kind not in (None, kind):
                continue
            any_shown = True
            head = hbox(10)
            head.append(label(title, "dash-label"))
            head.append(label(what, "hint"))
            self.wf_box.append(head)
            grid = self.wf_cards.grid(6, 12)
            grid.set_homogeneous(True)
            for w in wfs:
                b = Gtk.Button()
                b.add_css_class("map-step")
                b.add_css_class("map-tile")
                inner = vbox(6)
                for text, css in ((w.name, "dash-sub"), (w.summary, "hint")):
                    t = label(text, css, wrap=True)
                    t.set_max_width_chars(34)
                    inner.append(t)
                inner.append(Gtk.Box(vexpand=True))
                apps = label("", "hint")
                apps.set_markup(" ".join(dot(kind_colour(r.map.apps[i].kind)) for i in self._apps_in(w.steps)))
                inner.append(apps)
                n, deep = len(w.steps), len(core.leaves(w.steps))
                foot = label("", "hint")
                bad = sum(1 for x in core.leaves(w.steps) if x.path in r.workflows[w.id])
                foot.set_markup((f"{n} parts · {deep} steps" if deep > n else f"{n} steps") + "  ›"
                                + ("   " + red(f"⚠ {bad}") if bad else ""))
                inner.append(foot)
                b.set_child(inner)
                b.set_size_request(290, 130)
                b.set_tooltip_text("Goes through " + ", ".join(r.map.apps[i].name for i in self._apps_in(w.steps)))
                b.connect("clicked", lambda _b, i=w.id: self._wf_go(i))
                self.wf_cards.cards[w.id] = b
                grid.append(b)
            self.wf_cards.cells_unfocusable(grid)
            self.wf_box.append(grid)
        if not any_shown:
            self.wf_box.append(label("No workflows yet: add notes in map/workflows.", "hint"))

    def _show_wf_card(self) -> bool:
        if getattr(self, "_released", False) or "wf_card" not in self.__dict__:
            return False                 # an idle call after the page was dropped
        r = self.report
        w = r.map.workflows.get(self.wf_at[0]) if r and self.wf_at else None
        st = core.find_step(w, self.wf_at[1]) if w else None
        if r and self.wf_app not in r.map.apps:
            self.wf_app = None
        app = self.wf_app or (st.app if st and not st.children and r and st.app in r.map.apps else None)
        sig = (bool(r), self.wf_at, self.wf_app, app and self._card_signature(app), self._links_signature(),
               w and (w.name, w.summary, repr(w.steps), tuple(r.workflows[w.id].items())))
        if sig == self._wf_card_sig:
            return False
        moved = not self._wf_card_sig or sig[1:3] != self._wf_card_sig[1:3]
        self._wf_card_sig = sig
        if self.mode == "workflows":
            self._tell_ask()
        adj = self._wf_card_scroll.get_vadjustment()
        keep = 0.0 if moved else adj.get_value()
        root = self.get_root()
        held = root.get_focus() if root else None
        if held is not None and held.is_ancestor(self.wf_card):
            self._wf_scroll.grab_focus()     # never remove the widget that has the focus
        box = self.wf_card
        self._clear(box)
        GLib.idle_add(lambda: adj.set_value(min(keep, max(0.0, adj.get_upper() - adj.get_page_size())))
                      or False)
        if not r:
            box.append(label("Reading the map…", "hint"))
        elif app:
            self._card_app(box, app, from_workflows=True)
        elif not w:
            box.append(label("Open a workflow to see its parts, and a part to see what happens inside it. "
                             "Routines are how you work; flows are how data moves.", "hint", wrap=True))
            box.append(label("CLAUDE, above, explains whatever you have open.", "hint", wrap=True))
            sec = _section("THE NOTES")
            sec.append(label("map/workflows/*.md: a numbered ## Steps list. Indent steps under a step to put "
                             "them inside it, as deep as you like. The format is in map/README.md.",
                             "hint", wrap=True))
            sec.append(btn("Open map/README", "dash-edit", tooltip="Open the format notes in Obsidian",
                           on_click=lambda: self.open_uri(self._note_uri("README.md"))))
            box.append(sec)
        else:
            self._card_part(box, w, st)
        return False

    def _card_part(self, box, w, st) -> None:
        """DETAILS for a workflow, or for a step with others inside it (or with no app)."""
        r = self.report
        steps = (st.children or [st]) if st else w.steps
        head = vbox(2)
        head.append(label(st.name if st else w.name, "dash-sub graph-title", wrap=True))
        head.append(label(f"{w.kind} · map/{w.path}", "hint", wrap=True, selectable=True))
        text = st.text if st else w.summary
        if text:
            head.append(label(text, "dash-reading", wrap=True))
        box.append(head)
        edit = btn("Edit note", "dash-edit", tooltip="Open this workflow's note in Obsidian",
                   on_click=lambda: self.open_uri(self._note_uri(w.path)))
        edit.set_halign(Gtk.Align.START)
        box.append(edit)
        used = self._apps_in(steps)
        if used:
            sec = _section(f"APPS IT GOES THROUGH · {len(used)}")
            sec.append(self._app_chips(used))
            box.append(sec)
        bad = [(x, r.workflows[w.id][x.path]) for x in core.leaves(steps) if x.path in r.workflows[w.id]]
        if bad:
            sec = _section(f"PROBLEMS · {len(bad)}")
            for x, why in bad:
                sec.append(btn(x.name, "graph-chip", tooltip="Go to this step",
                               on_click=lambda p=x.path: self._wf_go(w.id, p)))
                t = label("", "hint", wrap=True)
                t.set_markup(red("⚠ " + why))
                sec.append(t)
            box.append(sec)
