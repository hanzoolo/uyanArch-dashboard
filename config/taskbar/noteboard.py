"""The Note graph's BOARD layout: the vault arranged like the SYSTEM board, boxes in columns joined
by lines, instead of the floating graph.

Two levels:
* **VAULT**: one box per module (notegraph_core.module_of: ``arch-linux/docs``, ``claude/memory``,
  the ``arch-linux · map`` group …), in columns by top-level folder. A line joins two modules whose
  notes link to each other; it is wider the more links it carries, with an arrow at each end that
  links go to.
* **Inside a module**: its notes, in columns by sub-folder (a long column splits), joined by their
  links. The modules it links with sit at the sides (what links in on the left, what it links to
  on the right), with a line to each note involved; a click on one goes inside it.

Arranged, not simulated: columns are fixed, and rows are ordered to keep lines short. Boxes you
drag stay where you put them: ``notegraph-board.json`` beside the dashboard's other stores, never
inside the vault. Drawn on demand only (boxboard.BoxBoard): 0 frames at rest.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import time
from dataclasses import dataclass, field

import cairo

import notegraph_core as core
import notegraph_paint as paint
from boxboard import BoxBoard, _fit_text, place
from charts import _fs
from notegraph_view import ago, folder_colour
from stats_view import AMBER, FONT, GREEN, RED, TEXT, TEXT_DIM, _rounded, _text

MOD = "\x00"                       # a module's box id is MOD + its name; a note's is its vault path
                                   # (NUL: no path can start with it; "@inbox/" is a common folder name)
MOD_W, MOD_H = 230.0, 64.0         # board units (1 unit = 1 px at zoom 1)
NOTE_W, NOTE_H = 220.0, 50.0
COL_GAP, ROW_GAP = 110.0, 22.0     # the vault's module columns
NOTE_GAP, NOTE_ROW = 56.0, 12.0    # inside a module
SIDE_W = 180.0                     # inside a module: the boxes of the modules at the sides
COL_MIN = 8                        # a module's note columns are at least this long before they split
FOLDER_GAP = 36.0                  # the vault: extra room between two folders sharing a column
ASPECT = 1.7                       # the canvas's usual width / height: layouts aim for it
SIDE_GAP = 110.0                   # inside a module: room between its notes and the modules at the sides
SWEEPS = 4


# --------------------------------------------------------------------------- #
# the store: where you put the boxes                                          #
# --------------------------------------------------------------------------- #
def board_path() -> str:
    env = os.environ.get("NOTEGRAPH_BOARD")
    if env:
        return env
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(data, "taskbar", "notegraph-board.json")


def _spots(d) -> dict:
    if not isinstance(d, dict):
        return {}
    return {k: (float(v[0]), float(v[1])) for k, v in d.items()
            if isinstance(v, (list, tuple)) and len(v) == 2}


def load_board(path: str | None = None) -> dict:
    """{"layout": "graph" | "board", "vault": {module: (x, y)}, "modules": {module: {note: (x, y)}}}."""
    out = {"layout": "graph", "vault": {}, "modules": {}}
    try:
        with open(path or board_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("layout") in ("graph", "board"):
            out["layout"] = data["layout"]
        out["vault"] = _spots(data.get("vault"))
        mods = data.get("modules")
        if isinstance(mods, dict):
            out["modules"] = {m: s for m, s in ((m, _spots(v)) for m, v in mods.items()) if s}
    except (OSError, ValueError, AttributeError, TypeError, IndexError):
        pass
    return out


def save_board(data: dict, path: str | None = None) -> None:
    """Replace the whole store (locked, written to a temp file and renamed over)."""
    path = path or board_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)

    def r(spots):
        return {k: [round(x, 1), round(y, 1)] for k, (x, y) in spots.items()}

    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "layout": data.get("layout", "graph"),
                       "vault": r(data.get("vault", {})),
                       "modules": {m: r(s) for m, s in data.get("modules", {}).items() if s}},
                      fh, indent=1, sort_keys=True)
        os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# layout                                                                       #
# --------------------------------------------------------------------------- #
def _sweep(cols: list, nbrs: dict, key, base: list | None = None) -> None:
    """Order each column by the average row of its boxes' neighbours in other columns, a few
    times over (as sysmap_view.default_layout does): linked boxes end up level, lines short.
    ``base``: each column's first row, when several columns share one line of boxes."""
    base = base or [0] * len(cols)
    where = {i: (c, float(base[c] + n)) for c, col in enumerate(cols) for n, i in enumerate(col)}
    for _ in range(SWEEPS):
        for c, col in enumerate(cols):
            def bary(i):
                rows = [where[j][1] for j in nbrs.get(i, ()) if j in where and where[j][0] != c]
                return sum(rows) / len(rows) if rows else where[i][1]
            col.sort(key=lambda i: (bary(i), key(i)))
            for n, i in enumerate(col):
                where[i] = (c, float(base[c] + n))


def vault_layout(graph: core.Graph, mods: dict, links: dict, aspect: float = ASPECT) -> dict:
    """{MOD + module: (x, y)}: the modules grouped by top-level folder, a folder's modules one
    under another; folders are chained so the ones with the most links between them sit next to
    each other, and stacked into a few columns so the board keeps the canvas's shape."""
    by_folder: dict[str, list] = {}
    for m in mods:
        by_folder.setdefault(core.module_folder(m), []).append(m)
    weight: dict[tuple, int] = {}
    for (a, b), pairs in links.items():
        ca, cb = core.module_folder(a), core.module_folder(b)
        if ca != cb:
            k = (ca, cb) if ca < cb else (cb, ca)
            weight[k] = weight.get(k, 0) + len(pairs)
    left = set(by_folder)

    def tie(f):
        return (-sum(len(mods[m]) for m in by_folder[f]), f.lower())

    order = [min(left, key=lambda f: (-sum(w for k, w in weight.items() if f in k),) + tie(f))] if left else []
    left -= set(order)
    while left:
        last = order[-1]
        nxt = min(left, key=lambda f: (-weight.get((last, f) if last < f else (f, last), 0),) + tie(f))
        order.append(nxt)
        left.discard(nxt)
    # stack the folders into columns of about ``cap`` boxes (a big folder gets one to itself)
    def stack(cap):
        out: list[list[str]] = [[]]
        for f in order:
            used = sum(len(by_folder[g]) for g in out[-1])
            if out[-1] and used + len(by_folder[f]) > cap:
                out.append([])
            out[-1].append(f)
        return out

    def zoom(cap):                       # how big the board would be drawn with this stacking
        st = stack(cap)
        w = len(st) * (MOD_W + COL_GAP) - COL_GAP
        h = max(sum(len(by_folder[f]) for f in col) * (MOD_H + ROW_GAP) + (len(col) - 1) * FOLDER_GAP
                for col in st)
        return min(aspect / w, 1.0 / h)
    big = max((len(v) for v in by_folder.values()), default=1)
    cap = max(range(big, max(big, len(mods)) + 1), key=lambda c: (zoom(c), -c))
    stacks = stack(cap)
    segs, base, place_of = [], [], []
    for c, stack in enumerate(stacks):
        row = 0
        for k, f in enumerate(stack):
            segs.append(sorted(by_folder[f], key=lambda m: (-len(mods[m]), m.lower())))
            base.append(row)
            place_of.append((c, k))
            row += len(by_folder[f])
    nbrs: dict[str, set] = {}
    for a, b in links:
        nbrs.setdefault(a, set()).add(b)
        nbrs.setdefault(b, set()).add(a)
    _sweep(segs, nbrs, key=lambda m: (-len(mods[m]), m.lower()), base=base)
    out = {}
    for seg, row0, (c, k) in zip(segs, base, place_of):
        for n, m in enumerate(seg):
            out[MOD + m] = (c * (MOD_W + COL_GAP), (row0 + n) * (MOD_H + ROW_GAP) + k * FOLDER_GAP)
    return out


def module_layout(graph: core.Graph, paths: list, aspect: float = ASPECT, sides: int = 0) -> dict:
    """{note: (x, y)} for one module's notes: a column per folder; inside it, linked notes
    next to each other (breadth-first from the most-linked note), split into columns of the
    length that fits the canvas (``aspect`` = width / height) at the largest zoom, counting the
    ``sides`` columns of other modules beside them."""
    notes = graph.notes
    inside = set(paths)
    adj = {p: (notes[p].out | notes[p].inbound) & inside - {p} for p in paths}
    by_dir: dict[str, list] = {}
    for p in paths:
        by_dir.setdefault(os.path.dirname(p), []).append(p)
    sizes = [len(v) for v in by_dir.values()]

    def zoom(rows):                      # how big the module would be drawn, at this column length
        ncols = sum(math.ceil(n / math.ceil(n / max(1, math.ceil(n / rows)))) for n in sizes)
        w = ncols * (NOTE_W + NOTE_GAP) - NOTE_GAP + sides * (SIDE_W + SIDE_GAP)
        h = rows * (NOTE_H + NOTE_ROW) - NOTE_ROW
        return min(aspect / w, 1.0 / h)
    top = max(sizes, default=1)
    rows = max(range(min(COL_MIN, top), top + 1), key=lambda r: (zoom(r), -r))
    cols = []
    for d in sorted(by_dir, key=str.lower):
        group = set(by_dir[d])
        order, seen = [], set()
        rank = sorted(group, key=lambda p: (-len(adj[p] & group), notes[p].title.lower()))
        for start in rank:
            if start in seen:
                continue
            queue, seen = [start], seen | {start}
            while queue:
                p = queue.pop(0)
                order.append(p)
                for q in sorted(adj[p] & group - seen, key=lambda q: (-len(adj[q]), notes[q].title.lower())):
                    seen.add(q)
                    queue.append(q)
        n = max(1, math.ceil(len(order) / rows))
        per = math.ceil(len(order) / n)
        cols += [order[k:k + per] for k in range(0, len(order), per)]
    if len(cols) > 1:
        _sweep(cols, adj, key=lambda p: notes[p].title.lower())
    return {p: (c * (NOTE_W + NOTE_GAP), n * (NOTE_H + NOTE_ROW))
            for c, col in enumerate(cols) for n, p in enumerate(col)}


@dataclass
class Wire:
    """A line: the links from its first box to its second (``fwd``) and back (``back``), as
    (note, note it links to) pairs."""
    fwd: list = field(default_factory=list)
    back: list = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.fwd) + len(self.back)


# --------------------------------------------------------------------------- #
# the board                                                                    #
# --------------------------------------------------------------------------- #
class NoteBoard(BoxBoard):
    """See the module docstring. The page (notegraph_view.GraphPage) decides what is shown
    (``show``) and handles clicks: on_select(id | None), on_open(id), on_moved(id, (x, y)),
    on_link((a, b))."""

    BOX_W, BOX_H = MOD_W, MOD_H
    DIM = 0.18

    def __init__(self, on_select, on_open, on_moved, on_link):
        super().__init__(on_select, on_open, on_moved, on_link)
        self.graph: core.Graph | None = None
        self.level: str | None = None    # None = the whole vault; else the module shown
        self.mods: dict = {}             # module -> [notes shown]
        self.links: dict = {}            # (module, module) -> [(note, note)], across modules
        self.wires: list = []            # [(a, b, Wire)]
        self.colour: dict = {}           # module -> its folder's colour
        self.inside: dict = {}           # module -> links between its own notes
        self.recent: set = set()         # notes edited recently / not for a long while
        self.stale: set = set()
        self.marked_notes: set | None = None
        self.side: set = set()           # inside a module: the module boxes at the sides
        self._sides: tuple = ({}, {})    # inside a module: {module: links in}, {module: links out}
        self._key = None                 # what was last fitted: (level, canvas shape)
        self.on_resize = None            # the page's re-show: the layout follows the canvas's shape
        self._resize_id = self.connect("resize", self._resized)

    # -- what to show -------------------------------------------------------- #
    def show(self, graph: core.Graph, paths: list, level: str | None, saved: dict) -> None:
        """The vault (``level`` None) or one module, from the notes shown (folders switched off
        are left out); ``saved`` is this level's dragged spots ({module} or {note}: (x, y))."""
        held = self._drag[1] if self._drag and self._drag[0] == "box" else None
        held_at = self.pos.get(held)
        self.graph = graph
        self.mods = core.modules(graph, paths)
        self.links = core.module_links(graph, paths)
        if level is not None and level not in self.mods:
            level = None                 # its notes are gone or its folder was switched off
        self.colour = {m: folder_colour(graph.notes[ps[0]].folder) for m, ps in self.mods.items()}
        self.inside = {m: sum(len(graph.notes[p].out & set(ps)) for p in ps) for m, ps in self.mods.items()}
        self.level = level
        if level is None:
            self._show_vault(saved)
        else:
            self._show_module(level, saved)
        if held and held_at and held in self.pos and self.can_drag(held):   # a rescan mid-drag
            self.pos[held] = held_at
            self.ids.remove(held)
            self.ids.append(held)
        if self.hover not in self.pos:
            self.hover = None
        if self.link_sel and not any((a, b) == self.link_sel for a, b, _ in self.wires):
            self.link_sel = None
        self._mark()
        key = (level, round(self._aspect(), 1))
        if self._key != key:             # another level (or the canvas first sized): fit it;
            self._key = key              # a rescan keeps the view
            self._fitted = False
            self.link_hover = None
            if self.get_width() > 0:
                self.fit()
        self.queue_draw()

    def _show_vault(self, saved: dict) -> None:
        ids = [MOD + m for m in sorted(self.mods, key=str.lower)]
        defaults = vault_layout(self.graph, self.mods, self.links, self._aspect())
        self.pos = place({MOD + m: xy for m, xy in saved.items()}, ids, defaults, MOD_W, MOD_H, ROW_GAP)
        self.ids = ids
        self.side = set()
        wires: dict = {}
        for (a, b), pairs in self.links.items():
            if a < b:
                wires.setdefault((a, b), Wire()).fwd += pairs
            else:
                wires.setdefault((b, a), Wire()).back += pairs
        self.wires = [(MOD + a, MOD + b, w) for (a, b), w in sorted(wires.items())]

    def _show_module(self, module: str, saved: dict) -> None:
        notes = self.graph.notes
        paths = self.mods[module]
        inside = set(paths)
        wires: dict = {}
        for a in paths:                  # links between its own notes, one line per pair
            for b in sorted(notes[a].out & inside - {a}):
                if a < b:
                    wires.setdefault((a, b), Wire()).fwd.append((a, b))
                else:
                    wires.setdefault((b, a), Wire()).back.append((a, b))
        # the other modules at the sides: one line per (module, note of this one)
        ins: dict[str, int] = {}
        outs: dict[str, int] = {}
        for (ma, mb), pairs in self.links.items():
            if mb == module:
                for a, b in pairs:       # a note there links to b here
                    wires.setdefault((MOD + ma, b), Wire()).fwd.append((a, b))
                ins[ma] = ins.get(ma, 0) + len(pairs)
            elif ma == module:
                for a, b in pairs:       # a here links to a note over there
                    wires.setdefault((MOD + mb, a), Wire()).back.append((a, b))
                outs[mb] = outs.get(mb, 0) + len(pairs)
        sides = (any(ins.get(m, 0) >= outs.get(m, 0) for m in set(ins) | set(outs))
                 + any(ins.get(m, 0) < outs.get(m, 0) for m in set(ins) | set(outs)))
        defaults = module_layout(self.graph, paths, self._aspect(), sides)
        pos = place(saved, paths, defaults, NOTE_W, NOTE_H, NOTE_ROW)
        self.pos = pos
        if pos:
            x0 = min(x for x, _ in pos.values())
            x1 = max(x for x, _ in pos.values()) + NOTE_W
        else:
            x0 = x1 = 0.0
        for side, x in (("left", x0 - SIDE_GAP - SIDE_W), ("right", x1 + SIDE_GAP)):
            mods = [m for m in set(ins) | set(outs)
                    if (ins.get(m, 0) >= outs.get(m, 0)) == (side == "left")]

            def want(m):                 # level with the notes it is joined to
                ys = [pos[n][1] + NOTE_H / 2 for (a, n), _w in wires.items() if a == MOD + m and n in pos]
                return sum(ys) / len(ys) - MOD_H / 2 if ys else 0.0
            y = -math.inf
            for m in sorted(mods, key=lambda m: (want(m), m.lower())):
                y = max(want(m), y + MOD_H + ROW_GAP)
                self.pos[MOD + m] = (x, y)
        self.side = {i for i in self.pos if i.startswith(MOD)}
        self.ids = sorted(self.side) + list(paths)
        self.wires = [(a, b, w) for (a, b), w in sorted(wires.items())]
        self._sides = (ins, outs)

    def _resized(self, _w, _width, _height) -> None:
        """The first show comes before the board has a size, so it was laid out for ASPECT: once
        the shape is known (or changes), lay it out again. Never mid-drag."""
        if self.graph is None or self.on_resize is None or self._drag is not None:
            return
        if self._key is not None and self._key[1] != round(self._aspect(), 1):
            self.on_resize()

    def detach(self) -> None:
        if self._resize_id:
            self.disconnect(self._resize_id)
            self._resize_id = 0
        self.on_resize = None
        super().detach()

    def set_marked(self, notes: set | None) -> None:
        """A health filter's notes (None = no filter): modules without any are dimmed."""
        self.marked_notes = notes
        self._mark()
        self.queue_draw()

    def _mark(self) -> None:
        ms = self.marked_notes
        if ms is None:
            self.marked = None
        elif self.level is None:
            self.marked = {MOD + m for m, ps in self.mods.items() if ms & set(ps)}
        else:
            self.marked = {i for i in self.ids if i in ms}

    def _aspect(self) -> float:
        """The canvas's width / height, less what fit() keeps clear (ASPECT before it is shown)."""
        w, h = self.get_width(), self.get_height()
        if w <= 0 or h <= 0:
            return ASPECT
        return max(0.5, (w - 72) / max(1.0, h - self.fit_top() - 64))

    # -- BoxBoard hooks ------------------------------------------------------ #
    def size(self, i) -> tuple:
        if i in self.side:
            return SIDE_W, MOD_H
        return (MOD_W, MOD_H) if i.startswith(MOD) else (NOTE_W, NOTE_H)

    def fit_top(self) -> float:
        return 60.0 if self.level is not None else 36.0   # inside a module: clear of the breadcrumb

    def ready(self) -> bool:
        return self.graph is not None

    def empty_text(self) -> str:
        return "Reading the vault…" if self.graph is None else "No notes to show"

    def can_drag(self, i) -> bool:
        return i not in self.side       # the side modules are placed by the notes they join

    def _edges(self) -> list:
        shown = set(self.ids)
        return [e for e in self.wires if e[0] in shown and e[1] in shown]

    def line_colour(self, e) -> tuple:
        a, b, _w = e
        if self.level is None:
            return self.colour.get(a[1:], TEXT_DIM)
        side = a if a.startswith(MOD) else b if b.startswith(MOD) else None
        return self.colour.get(side[1:], TEXT_DIM) if side else TEXT_DIM

    def line_width(self, e, hot: bool) -> float:
        n = e[2].count
        w = min(1.0 + math.log2(n) * 0.8, 5.0) if n > 1 else 1.0
        return w + (1.0 if hot else 0.0)

    def line_reversed(self, e) -> bool:
        return not e[2].fwd              # only back links: the arrow points at the first box

    def line_two_way(self, e) -> bool:
        return bool(e[2].fwd and e[2].back)

    def _name(self, i) -> str:
        if i.startswith(MOD):
            return i[1:]
        n = self.graph.notes.get(i)
        return n.title if n else i

    def box_tip(self, i) -> str | None:
        if not self.graph:
            return None
        if i.startswith(MOD):
            m = i[1:]
            ps = self.mods.get(m, [])
            lines = [m, f"{len(ps)} notes · {self.inside.get(m, 0)} links between them"]
            if i in self.side:
                ins, outs = self._sides
                lines.append(f"{ins.get(m, 0)} links in · {outs.get(m, 0)} links out")
                lines.append("click: go inside it")
            else:
                lines.append("click: select · drag: move · double-click: go inside")
            return "\n".join(lines)
        n = self.graph.notes.get(i)
        if not n:
            return None
        return (f"{n.title}\n{i}\n↩ {len(n.inbound)} backlinks · {len(n.out)} links out"
                + (f" · {len(n.broken)} broken" if n.broken else "")
                + "\nclick: select · drag: move · double-click: open in Obsidian")

    def link_tip(self, lk) -> str:
        w = next((w for a, b, w in self.wires if (a, b) == lk), None)
        if not w or not self.graph:
            return ""
        a, b = lk
        out = []
        for name, pairs, src, dst in (("fwd", w.fwd, a, b), ("back", w.back, b, a)):
            if not pairs:
                continue
            out.append(f"{self._name(src)} → {self._name(dst)}: {len(pairs)} link{'s' if len(pairs) > 1 else ''}")
            if self.level is None or src.startswith(MOD) or dst.startswith(MOD):
                # the notes most linked to along this line
                tally: dict[str, int] = {}
                for _x, y in pairs:
                    tally[y] = tally.get(y, 0) + 1
                top = sorted(tally, key=lambda y: (-tally[y], self._name(y).lower()))[:3]
                out.append("   most: " + ", ".join(f"{self._name(y)} ({tally[y]})" for y in top))
        out.append("click: pick this line")
        return "\n".join(out)

    # -- drawing ------------------------------------------------------------- #
    def draw_over(self, cr, edges, hot, ports, z) -> None:
        """On the vault, a small count tag on the hovered or picked line."""
        if self.level is not None or z < 0.5:
            return
        for e in hot:
            key = (e[0], e[1])
            if key not in (self.link_hover, self.link_sel) or key not in self._curves:
                continue
            w = e[2]
            t = (f"{len(w.fwd)} →  ·  ← {len(w.back)}" if w.fwd and w.back
                 else f"{w.count} link{'s' if w.count > 1 else ''}")
            mx, my = self._curves[key][1]
            fs = max(_fs(9), min(_fs(11), _fs(11) * z))
            cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(fs)
            tw = cr.text_extents(t).x_advance
            pad = 5.0
            _rounded(cr, mx - tw / 2 - pad, my - fs * 0.9, tw + 2 * pad, fs * 1.8, 4.0)
            cr.set_source_rgb(*paint.over(self.style.bg, TEXT, 0.08)[:3])
            cr.fill_preserve()
            cr.set_source_rgb(*paint.over(self.style.bg, self.line_colour(e), 0.6)[:3])
            cr.set_line_width(1.0)
            cr.stroke()
            _text(cr, t, mx, my + fs * 0.35, fs, TEXT, "center", bold=True)

    def draw_box(self, cr, i, alpha, selected, focused, z) -> None:
        if i.startswith(MOD):
            self._module_box(cr, i, alpha, selected, focused, z)
        else:
            self._note_box(cr, i, alpha * (0.55 if i in self.stale else 1.0), selected, focused, z)

    def _frame(self, cr, i, colour, alpha, selected, focused, z):
        """The box: a faint fill, the colour along its left edge, a hairline (the foreground
        colour when selected). Returns (group, x, y, w, h); a dimmed box is drawn into a layer."""
        st = self.style
        x, y, w, h = self._rect(i)
        r = max(3.0, min(st.rounding, 10.0) * z)
        group = alpha < 0.999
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
        cr.rectangle(x, y, 4 * z, h)
        cr.set_source_rgb(*colour[:3])
        cr.fill()
        cr.restore()
        _rounded(cr, x, y, w, h, r)
        if selected:
            cr.set_source_rgb(*st.fg[:3])
            cr.set_line_width(1.6)
        else:
            cr.set_source_rgb(*paint.over(st.bg, colour if focused else TEXT, 0.6 if focused else 0.18))
            cr.set_line_width(1.0)
        cr.stroke()
        return group, x, y, w, h

    @staticmethod
    def _end(cr, group, alpha) -> None:
        if group:
            cr.pop_group_to_source()
            cr.paint_with_alpha(alpha)
            cr.restore()

    def _badges(self, cr, badges, right, y, z) -> float:
        """Right-aligned coloured counts; returns their total width."""
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(_fs(11) * z)
        total = 0.0
        for t, c in reversed(badges):
            _text(cr, t, right - total, y, _fs(11) * z, c, "right")
            cr.set_font_size(_fs(11) * z)
            total += cr.text_extents(t).x_advance + 10 * z
        return total

    def _module_box(self, cr, i, alpha, selected, focused, z) -> None:
        m = i[1:]
        ps = self.mods.get(m, [])
        colour = self.colour.get(m, TEXT_DIM)
        group, x, y, w, h = self._frame(cr, i, colour, alpha, selected, focused, z)
        pad = 14 * z
        broken = sum(1 for p in ps if self.graph.notes[p].broken)
        stale = sum(1 for p in ps if p in self.stale)
        recent = sum(1 for p in ps if p in self.recent)
        badges = [(f"● {n}", c) for n, c in ((broken, RED), (stale, AMBER), (recent, GREEN)) if n]
        bw = self._badges(cr, badges, x + w - pad * 0.7, y + h * 0.42, z)
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(_fs(13) * z)
        _text(cr, _fit_text(cr, m, w - pad * 1.7 - bw), x + pad, y + h * 0.42, _fs(13) * z, TEXT, bold=True)
        if i in self.side:
            ins, outs = self._sides
            sub = f"{ins.get(m, 0)} in · {outs.get(m, 0)} out  ›"
        else:
            k = self.inside.get(m, 0)
            sub = f"{len(ps)} note{'s' if len(ps) != 1 else ''} · {k} link{'s' if k != 1 else ''} inside"
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(_fs(11) * z)
        _text(cr, _fit_text(cr, sub, w - pad * 2), x + pad, y + h * 0.75, _fs(11) * z, TEXT_DIM)
        self._end(cr, group, alpha)

    def _note_box(self, cr, i, alpha, selected, focused, z) -> None:
        n = self.graph.notes[i]
        group, x, y, w, h = self._frame(cr, i, folder_colour(n.folder), alpha, selected, focused, z)
        pad = 12 * z
        badges = [(f"● {len(n.broken)}", RED)] if n.broken else []
        bw = self._badges(cr, badges, x + w - pad * 0.7, y + h * 0.42, z)
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(_fs(12) * z)
        _text(cr, _fit_text(cr, n.title, w - pad * 1.7 - bw), x + pad, y + h * 0.42, _fs(12) * z, TEXT,
              bold=True)
        sx = x + pad
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(_fs(10) * z)
        if i in self.recent:
            _text(cr, "●", sx, y + h * 0.78, _fs(10) * z, GREEN)
            cr.set_font_size(_fs(10) * z)
            sx += cr.text_extents("● ").x_advance
        sub = f"↩ {len(n.inbound)} · edited {ago(time.time() - n.mtime)}"
        cr.set_font_size(_fs(10) * z)
        _text(cr, _fit_text(cr, sub, x + w - pad - sx), sx, y + h * 0.78, _fs(10) * z, TEXT_DIM)
        self._end(cr, group, alpha)
