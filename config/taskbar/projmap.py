#!/usr/bin/env python3
"""UyanixFlow (SUPER+P): one app project at a time, as a board in five layers, with your comments and
Claude's pinned to its modules. Data: projmap_core.py (and each project's .projmap/ folder).

* **Screens of its own**: "+ Add app" runs steps over the whole window (projmap_wizard.py); a picture opens
  over the whole window with its explanation beside it (projmap_viewer.py). "+ Module" is a sidebar form
  (projmap_forms.py). Edits to map.md are projmap_edit.py's. SCREENS draws the pictures as a flow.
* **Sizes**: the sidebar is dragged by its edge; A− / A+ (Ctrl+−, Ctrl+=, Ctrl+0) scale the text.
* **Board**: the modules of one layer (FEATURES | STRUCTURE | RUNTIME | INSTRUCTIONS | PLANS) as boxes,
  arrows for `uses:`. Double-click a box with parts to go in; Alt+← or the trail to come back.
  Boxes can be dragged; where they sit is kept in ~/.local/share/taskbar/projmap-layout.json.
* **Comments** are phantom cards: dashed outline and a dashed line to their module, warm for yours,
  cool for Claude's, with a status mark (○ open, ◐ discussed, ✓ done, ✗ not done, ◑ partly).
* **Claude was here**: a blue glow on the modules Claude last worked on; amber "unfinished" where it
  stopped partway. Amber ●: uncommitted files in the module; coral \uf075 n: open comments.
* **LEARN** adds what each module is and what to study, under its box.
* **Sidebar, DETAILS | CLAUDE**: the selected module (or the whole project) and its comments; the chat is
  read-only Claude (ask_core flags). Under each answer: Keep discussing · Evaluate · Save as comment ·
  Execute now. Executing opens Claude Code in a terminal in the project (projmap-exec); this window never
  changes the project's code.
"""
from __future__ import annotations

import math
import os
import re
import sys
import traceback

os.environ.setdefault("GSK_RENDERER", "cairo")       # long-running GTK4 window: keep NVIDIA out of it

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
import cairo  # noqa: E402
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "controlpanel"))
import design  # noqa: E402
import gui  # noqa: E402
gui.HOST_LOADS_CSS = True
import projmap_core as core  # noqa: E402
import projmap_edit as edit  # noqa: E402
from boxboard import BoxBoard, _bez, _fit_text  # noqa: E402
from charts import _fs  # noqa: E402
from gui import btn, hbox, vbox  # noqa: E402
import notegraph_paint as paint  # noqa: E402
from notegraph_view import SegToggle, caption, hexrgb, label, segs  # noqa: E402
from stats_view import AMBER, BLUE, CORAL, FONT, GREEN, RED, TEXT, TEXT_DIM, _rounded, _text  # noqa: E402
import ask_core  # noqa: E402
import projmap_visuals as vis  # noqa: E402
import projmap_forms as forms  # noqa: E402
import projmap_viewer as viewer  # noqa: E402
import projmap_wizard as wizard  # noqa: E402

APP_ID = os.environ.get("PROJMAP_APP_ID", "dev.taskbar.Projects")
CSS_PATH = os.path.join(HERE, "style.css")
EXEC = os.path.join(HERE, "projmap-exec")
LAYOUT = os.environ.get("PROJMAP_LAYOUT") or os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "taskbar", "projmap-layout.json")

YOU, CLAUDE_C = CORAL, BLUE              # comment authors: warm = you, cool = Claude
STATE_GLYPH = {"open": "○", "discussed": "◐", "done": "✓", "not_done": "✗", "partly": "◑"}
STATE_COL = {"open": TEXT_DIM, "discussed": BLUE, "done": GREEN, "not_done": RED, "partly": AMBER}
PLAN_COL = {"in-progress": BLUE, "pending": AMBER, "future": TEXT_DIM, "parked": TEXT_DIM, "idea": CORAL,
            "done": GREEN}
LAYER_COL = {"features": GREEN, "structure": BLUE, "runtime": AMBER, "instructions": CORAL, "plans": TEXT}
BOX_W, BOX_H, LEARN_H = 250.0, 70.0, 62.0
NOTE_W, NOTE_H = 226.0, 62.0
NOTE_IN, NOTE_GAP = 24.0, 14.0            # a comment hangs under its module, indented
COL_GAP, ROW_GAP = 90.0, 34.0
ALL = "all"                               # the combined board: every layer as one flow
SCREENS = "screens"                       # the screen flow: pictures joined by leads: arrows
SCREENS_HINT = "Each screen's newest picture, and which screen leads to which. Double-click one to open it"
SCREEN_W, SCREEN_H = 200.0, 390.0
ALL_HINT = "Every layer as one flow: plans → features → code → what runs, rules at the side. Drag to arrange"
LANE_GAP = 140.0                          # between ALL's lanes
LINE_KINDS = (("code", "CODE", "Which code each feature is built in, and what that code runs on", ("built", "runs")),
              ("needs", "NEEDS", "What a module needs in its own layer", ("uses",)),
              ("plans", "PLANS", "What each plan changes", ("plan",)),
              ("rules", "RULES", "Where each rule applies", ("rule",)))
MAX_COLS = 4                              # columns before a chain folds into the next band
CMT = "!"                                # a comment's box id is CMT + its id
SIDE_W = 440                             # the sidebar, px

PROMPT = """You are the explainer in the sidebar of the user's UyanixFlow window: a board of one of their app
projects in layers (features, code structure, runtime and connections, instructions, plans), with
comments pinned to modules. Each question may start with what they have selected on the board.

- You can only read. Never claim you changed something. When they want a change, discuss it with them
  first; under your answer the window offers Evaluate, Save as comment and Execute now (Execute opens a
  separate Claude Code session in the project that can make the change). Mention that when it fits.
- Answer first in one or two sentences, then the detail that helps. The column is narrow and they are a
  student learning software engineering: short paragraphs or short lists, no tables, usually under 200 words.
- Plain words; explain a technical term the first time. When something is worth studying, end with one
  line: "Worth studying: …".
- Check the code or the project's docs before you state how something works, and name the file. Respect
  the project's own CLAUDE.md rules when you suggest things, and say when a suggestion would break one.
- Times in 12-hour form (8:50 PM)."""

STARTERS = (("Explain this simply", "Explain what this is and how it works, simply."),
            ("Suggest improvements", "What would you improve here, and why? Keep to this project's rules and scope."),
            ("What should I learn here?", "What concepts does this part use that I should study, in what order, and why?"),
            ("Remake it better", "If you rebuilt this part, how would you do it differently? Discuss only, don't change anything."))
EVALUATE = ("Evaluate what we just discussed as a change to this project: what exactly would change (files), "
            "the effort, the risks, which of the project's rules or decisions it touches, and your verdict: do "
            "it now, later, or not. Keep it short.")


# -- the chat (ask_core's process, with this window's prompt) ------------------------ #
class ProjChat(ask_core.Chat):
    def _start(self, folders: list, model: str, cwd: str | None) -> bool:
        flags = Gio.SubprocessFlags
        launcher = Gio.SubprocessLauncher.new(flags.STDIN_PIPE | flags.STDOUT_PIPE | flags.STDERR_PIPE)
        launcher.set_cwd(cwd if cwd and os.path.isdir(cwd) else HERE)
        for var in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
            launcher.unsetenv(var)
        argv = ask_core.argv(folders, model, self.session_id)
        i = argv.index("--append-system-prompt")
        argv[i + 1] = PROMPT
        argv[argv.index("--name") + 1] = "Projects questions"
        self._gen += 1
        gen, self._err = self._gen, []
        try:
            self._proc = launcher.spawnv(argv)
        except GLib.Error as e:
            self._proc = None
            self._fail(f"Couldn't start Claude Code: {e.message}")
            return False
        self._model, self._folders = model, folders
        self._cancel = Gio.Cancellable()
        self._stdin = self._proc.get_stdin_pipe()
        for pipe, handler in ((self._proc.get_stdout_pipe(), self._line),
                              (self._proc.get_stderr_pipe(), self._err_line)):
            self._read(Gio.DataInputStream.new(pipe), handler, gen)
        self._proc.wait_async(self._cancel, self._exited, gen)
        return True


ask_core._CHAT = ProjChat()               # ask_panel.AskPanel picks it up through ask_core.chat()
import ask_panel  # noqa: E402

CHAT_INTRO = ("Ask about what you have selected: a module, a comment, or the whole project. Claude reads this "
              "project's code and docs to answer; it can't change anything.\n\nAfter each answer you choose: "
              "Keep discussing · Evaluate (effort, risks, rules it touches) · Save as comment · Execute now (Claude "
              "Code in a terminal, which plans first). Questions use your Claude plan.")


class ProjAsk(ask_panel.AskPanel):
    """The dashboard's chat panel with this window's words when the chat is empty."""

    def _rebuild(self) -> None:
        super()._rebuild()
        if not self.chat.messages:
            first = self.list.get_first_child()
            if isinstance(first, Gtk.Label):
                first.set_text(CHAT_INTRO)


def layered(ids: list, needs: dict) -> dict:
    """Column per box: whoever needs something sits left of it (longest path), cycles broken where a
    depth-first walk meets a box it is still inside."""
    dag = {i: [] for i in ids}
    state: dict = {}

    def walk(i):
        state[i] = 1
        for t in needs.get(i, []):
            if state.get(t) == 1:
                continue                 # a back edge: part of a cycle, left out of the layering
            dag[i].append(t)
            if t not in state:
                walk(t)
        state[i] = 2

    for i in ids:
        if i not in state:
            walk(i)
    col = {i: 0 for i in ids}
    indeg = {i: 0 for i in ids}
    for i in ids:
        for t in dag[i]:
            indeg[t] += 1
    queue = [i for i in ids if indeg[i] == 0]
    while queue:
        i = queue.pop(0)
        for t in dag[i]:
            col[t] = max(col[t], col[i] + 1)
            indeg[t] -= 1
            if indeg[t] == 0:
                queue.append(t)
    return col


def state_mark(cr, state: str, cx: float, cy: float, r: float) -> None:
    """A comment's status drawn as a shape (the board font lacks ◐ ◑): open = ring, discussed = half (left),
    partly = half (bottom), done = filled with a tick, not done = filled with a cross."""
    col = STATE_COL.get(state, TEXT_DIM)
    cr.save()
    cr.set_line_width(max(1.0, r * 0.32))
    cr.set_source_rgb(*col[:3])
    cr.new_sub_path()
    cr.arc(cx, cy, r, 0, 2 * math.pi)
    cr.stroke()
    if state == "discussed":
        cr.move_to(cx, cy - r)
        cr.arc_negative(cx, cy, r, -math.pi / 2, math.pi / 2)
        cr.close_path()
        cr.fill()
    elif state == "partly":
        cr.move_to(cx - r, cy)
        cr.arc_negative(cx, cy, r, math.pi, 0)
        cr.close_path()
        cr.fill()
    elif state in ("done", "not_done"):
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgb(0.08, 0.08, 0.08)
        cr.set_line_width(max(1.0, r * 0.34))
        if state == "done":
            cr.move_to(cx - r * 0.5, cy)
            cr.line_to(cx - r * 0.1, cy + r * 0.4)
            cr.line_to(cx + r * 0.55, cy - r * 0.4)
        else:
            cr.move_to(cx - r * 0.42, cy - r * 0.42)
            cr.line_to(cx + r * 0.42, cy + r * 0.42)
            cr.move_to(cx + r * 0.42, cy - r * 0.42)
            cr.line_to(cx - r * 0.42, cy + r * 0.42)
        cr.stroke()
    cr.restore()


def esc(s: str) -> str:
    return GLib.markup_escape_text(str(s))


def coloured(s: str, col) -> str:
    return f"<span foreground='{hexrgb(col)}'>{esc(s)}</span>"


def launch(*args: str) -> None:
    """Open a terminal through Hyprland (so it lands on this workspace, with a clean environment)."""
    cmd = " ".join([EXEC, *args])
    try:
        Gio.Subprocess.new(["hyprctl", "dispatch", "exec", cmd], Gio.SubprocessFlags.STDOUT_SILENCE)
    except GLib.Error:
        traceback.print_exc()


def _load_json(path: str) -> dict:
    import json
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json(path: str, data: dict) -> None:
    import json
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
        os.replace(tmp, path)
    except OSError:
        traceback.print_exc()


# -- the board ------------------------------------------------------------------------ #
class ProjBoard(BoxBoard):
    BOX_W, BOX_H = BOX_W, BOX_H

    def __init__(self, win):
        super().__init__(lambda i: win.picked(i), lambda i: win.opened(i), lambda i, p: win.moved(i, p),
                         lambda lk: None)
        self.win = win
        self.report: core.Report | None = None
        self.mods: list = []             # module ids on this level
        self.notes: dict = {}            # box id -> comment dict
        self.learn = False
        self.flow = False                # ALL's top level: lanes and links between layers
        self.thumbs = False              # PICTURES: the newest screenshot inside each box
        self.screens = False             # SCREENS: tall boxes with the picture, leads: arrows
        self.kinds: set = set()          # which ALL lines show (LINES)
        self.lanes: list = []            # [(layer, x, y)] lane captions, board units
        self.flow_cache: list = []       # core.flow_links of the shown report

    # what is on the board
    def show(self, report, mods: list, notes: list, pos: dict) -> None:
        if report is not self.report:
            self.flow_cache = core.flow_links(report.map)
        self.report = report
        self.mods = mods
        self.notes = {CMT + c["id"]: c for c in notes}
        self.ids = list(mods) + list(self.notes)
        self.pos = pos
        if self.selected not in self.pos:
            self.selected = None
        self._fitted = False
        self.queue_draw()

    def size(self, i) -> tuple:
        if i in self.notes:
            return NOTE_W, NOTE_H
        if self.screens:
            return SCREEN_W, SCREEN_H
        return BOX_W, BOX_H + (LEARN_H if self.learn and self._learn_of(i) else 0)

    def _learn_of(self, i) -> bool:
        m = self.report.map.modules.get(i) if self.report else None
        return bool(m and (m.get("learn") or m.get("study")))

    def ready(self) -> bool:
        return self.report is not None

    def fit(self) -> None:
        """BoxBoard.fit, with the bottom kept clear of the KEY card while it shows."""
        key = getattr(self.win, "key", None)
        bottom = (key.get_height() + 24) if key is not None and key.get_visible() and key.get_height() > 0 else 64
        w, h = self.get_width(), self.get_height()
        if not self.ids or w <= 0:
            return
        x0 = min(self.pos[i][0] for i in self.ids)
        y0 = min(self.pos[i][1] for i in self.ids)
        x1 = max(self.pos[i][0] + self.size(i)[0] for i in self.ids)
        y1 = max(self.pos[i][1] + self.size(i)[1] for i in self.ids)
        m, top = 36, self.fit_top()
        z = min((w - 2 * m) / max(x1 - x0, 1), (h - top - bottom) / max(y1 - y0, 1), 1.25)
        self.zoom = max(0.3, z)
        self.pan = [(w - (x1 - x0) * self.zoom) / 2 - x0 * self.zoom,
                    top + (h - top - bottom - (y1 - y0) * self.zoom) / 2 - y0 * self.zoom]
        self._fitted = True
        self.queue_draw()

    def fit_top(self) -> float:
        return 104.0 if self.flow or self.screens else 56.0   # room for the corner (layer, LINES) and the lane titles

    def empty_text(self) -> str:
        if not self.report:
            return "Loading…"
        if self.screens:
            return "No screens yet. Add pictures in VISUALS, or press “Draw the flow with Claude”."
        if not self.report.map.modules:
            return "No modules yet. Add one with “+ Module”, or press “Draft map with Claude”."
        return "Nothing in this layer yet."

    def can_drag(self, i) -> bool:
        return True

    def _edges(self) -> list:
        out = []
        r = self.report
        if not r:
            return out
        on = set(self.mods)
        if self.screens:
            return [(i, t.id, "leads") for i in self.mods for t in core.leads(r.map, r.map.modules[i])
                    if t.id in on]
        if self.flow:                    # ALL: the links between layers, filtered by LINES; a hovered or
            focus = {self.hover, self.selected}   # selected box always shows all of its own
            for a, b, kind in self.flow_cache:
                if a in on and b in on and (kind in self.kinds or a in focus or b in focus):
                    out.append((a, b, kind))
            for b, c in self.notes.items():
                if c["target"] in on:
                    out.append((b, c["target"], "note"))
            return out
        for i in self.mods:
            m = r.map.modules[i]
            for t in core.uses(r.map, m):
                if t.id in on:
                    out.append((i, t.id, "uses"))
            if m.layer == "plans":
                for t in core.targets(r.map, m):
                    if t.id in on:
                        out.append((i, t.id, "plan"))
        for b, c in self.notes.items():
            if c["target"] in on:
                out.append((b, c["target"], "note"))
        return out

    def _ports(self, edges):
        return super()._ports([e for e in edges if e[2] != "note"])   # comments draw their own tether

    def line_colour(self, e) -> tuple:
        if e[2] == "note":
            return YOU if self.notes[e[0]].get("author") == "you" else CLAUDE_C
        return {"leads": BLUE, "uses": TEXT_DIM, "plan": AMBER, "built": GREEN, "runs": BLUE, "rule": CORAL}.get(e[2], TEXT_DIM)

    def line_dash(self, e):
        return (5, 4) if e[2] in ("note", "plan") else (2, 4) if e[2] == "rule" else None

    def link_tip(self, lk) -> str:
        r = self.report
        kind = next((k for a, b, k in self._edges() if (a, b) == tuple(lk)), "")
        if not r or kind in ("", "note"):
            return ""
        a, b = (r.map.modules.get(x) for x in lk)
        return f"{a.name}  {core.FLOW_KINDS.get(kind, kind)}  {b.name}" if a and b else ""

    def draw_over(self, cr, edges, hot, ports, z) -> None:
        """ALL: each lane's name over its column."""
        if not self.flow or not self.lanes:
            return
        size = max(_fs(10.5), _fs(13) * z)   # readable even zoomed far out
        for layer, x, y in self.lanes:
            sx, sy = x * z + self.pan[0], y * z + self.pan[1]
            _text(cr, core.LAYER_NAMES[layer].upper(), sx, sy, size, LAYER_COL[layer], bold=True)

    def line_width(self, e, hot: bool) -> float:
        return (1.8 if hot else 1.1) if e[2] == "note" else (2.2 if hot else 1.2)

    def _link(self, cr, e, ports, col, width, z):
        if e[2] != "note":
            return super()._link(cr, e, ports, col, width, z)
        # a phantom tether: dashed, no arrowhead, from the comment up to its module, a hollow dot there
        a, b, _ = e
        if a not in self.pos or b not in self.pos:
            return
        nx, ny, nw, nh = self._rect(a)
        mx, my, mw, mh = self._rect(b)
        # from the comment's left side, through the gutter left of the comments, up to the module:
        # comments under one module read as a small tree hanging from it
        x0, y0 = nx, ny + nh / 2
        x1, y1 = mx + 10 * z, my + mh
        if not (mx - 4 <= nx <= mx + mw) or ny < my:     # dragged elsewhere: a plain bend to the nearest side
            x1 = mx + mw if nx > mx + mw else mx
            y1 = my + mh / 2
            c0, c1 = ((x0 + x1) / 2, y0), ((x0 + x1) / 2, y1)
        else:
            c0, c1 = (x1, y0), (x1, y0)
        self._curves[(a, b)] = ([_bez((x0, y0), c0, c1, (x1, y1), k / 24) for k in range(25)],
                                _bez((x0, y0), c0, c1, (x1, y1), 0.5))
        cr.set_source_rgba(*col[:3], 0.85)
        cr.set_line_width(width)
        cr.set_dash([4 * max(z, 0.5), 4 * max(z, 0.5)])
        cr.move_to(x0, y0)
        cr.curve_to(*c0, *c1, x1, y1)
        cr.stroke()
        cr.set_dash([])
        cr.arc(x1, y1, max(2.5, 3.2 * z), 0, 6.2832)
        cr.stroke()

    def box_tip(self, i) -> str | None:
        r = self.report
        if i in self.notes:
            c = self.notes[i]
            who = "You" if c.get("author") == "you" else "Claude"
            tip = f"{who} · {core.TYPE_NAMES.get(c['type'], c['type'])} · {core.STATE_NAMES.get(c['status'], c['status'])}\n{c['text']}"
            if c.get("reason"):
                tip += f"\n\nWhy: {c['reason']}"
            return tip
        m = r.map.modules.get(i) if r else None
        if not m:
            return None
        tip = m.name + (f"\n{m.text}" if m.text else "")
        if m.children:
            tip += f"\n\nDouble-click to see its {len(m.children)} parts"
        return tip

    # drawing
    def draw_box(self, cr, i, alpha, selected, focused, z) -> None:
        try:
            if i in self.notes:
                self._draw_note(cr, i, alpha, selected, focused, z)
            elif self.screens:
                self._draw_screen(cr, i, alpha, selected, focused, z)
            else:
                self._draw_module(cr, i, alpha, selected, focused, z)
        except Exception:
            traceback.print_exc()

    def _group(self, cr, x, y, w, h, alpha):
        if alpha < 0.999:
            cr.save()
            cr.rectangle(x - 14, y - 14, w + 28, h + 28)
            cr.clip()
            cr.push_group()
            return True
        return False

    def _ungroup(self, cr, alpha, grouped):
        if grouped:
            cr.pop_group_to_source()
            cr.paint_with_alpha(alpha)
            cr.restore()

    def _draw_module(self, cr, i, alpha, selected, focused, z) -> None:
        r, st = self.report, self.style
        m = r.map.modules[i]
        x, y, w, h = self._rect(i)
        rad = max(3.0, min(st.rounding, 10.0) * z)
        g = self._group(cr, x, y, w, h, alpha)
        here = i in r.last
        if here:                         # Claude was here: a soft blue glow around the box
            for k, a in ((9, 0.06), (6, 0.10), (3, 0.18)):
                _rounded(cr, x - k * z, y - k * z, w + 2 * k * z, h + 2 * k * z, rad + k * z)
                cr.set_source_rgba(*CLAUDE_C[:3], a)
                cr.fill()
        _rounded(cr, x, y, w, h, rad)
        cr.set_source_rgb(*paint.over(st.bg, TEXT, 0.09 if focused else 0.045)[:3])
        cr.fill_preserve()
        cr.save()
        cr.clip()
        strip = PLAN_COL.get(m.get("status"), TEXT_DIM) if m.layer == "plans" else LAYER_COL[m.layer]
        cr.rectangle(x, y, 4 * z, h)
        cr.set_source_rgb(*strip[:3])
        cr.fill()
        cr.restore()
        _rounded(cr, x, y, w, h, rad)
        edge = CLAUDE_C if here else (st.fg if selected else paint.over(st.bg, TEXT, 0.6 if focused else 0.2))
        cr.set_source_rgb(*edge[:3])
        cr.set_line_width(1.8 if selected or here else 1.0)
        cr.stroke()

        pad = 14 * z
        small = _fs(11) * z
        size = _fs(13.5) * z
        top = y + 24 * z
        # PICTURES: the newest NOW picture, phone-shaped, at the right end of the box
        tw = 0.0
        shots = r.visuals_for(i, "now") if self.thumbs else []
        if shots:
            th = BOX_H * z - 10 * z
            pb = vis.pixbuf(shots[0]["path"], 120, 260)
            if pb:
                tw = th * pb.get_width() / pb.get_height()
                tx, ty = x + w - tw - 5 * z, y + 5 * z
                cr.save()
                _rounded(cr, tx, ty, tw, th, 3 * z)
                cr.clip()
                cr.translate(tx, ty)
                cr.scale(tw / pb.get_width(), th / pb.get_height())
                Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
                cr.paint()
                cr.restore()
                tw += 8 * z
        # the right-hand marks: comments, uncommitted, parts
        right = x + w - pad * 0.7 - tw
        marks = []
        n_open = len(r.comments_on(i, False))
        if n_open:
            marks.append((f"\uf075 {n_open}", CORAL))   # nf-fa-comment (the board font has no ✎)
        if i in r.dirty or any(k.startswith(i + "/") for k in r.dirty):
            marks.append(("● git", AMBER))
        n_pics = len(r.visuals_for(i, "now")) + len(r.visuals_for(i, "planned"))
        if n_pics:
            marks.append((f"\uf03e {n_pics}", TEXT_DIM))   # nf-fa-image
        for t, c in marks:
            _text(cr, t, right, top, small, c, "right")
            cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(small)
            right -= cr.text_extents(t).x_advance + 8 * z
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(size)
        _text(cr, _fit_text(cr, m.name, right - x - pad), x + pad, top, size, TEXT, bold=True)
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(small)
        sub = m.text or m.get("kind")
        _text(cr, _fit_text(cr, sub, w - pad * 2 - tw), x + pad, y + 44 * z, small, TEXT_DIM)
        foot = []
        if m.layer == "plans" and m.get("status"):
            foot.append((m.get("status"), PLAN_COL.get(m.get("status"), TEXT_DIM)))
        if m.children:
            foot.append((f"{len(m.children)} part{'s' if len(m.children) != 1 else ''} ›", TEXT))
        if i in r.unfinished:
            foot.append(("◇ unfinished", AMBER))
        elif here:
            foot.append(("◆ Claude last", CLAUDE_C))
        fx = x + pad
        for t, c in foot:
            _text(cr, t, fx, y + 61 * z, small, c)
            cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(small)
            fx += cr.text_extents(t).x_advance + 12 * z
        if self.learn and (m.get("learn") or m.get("study")):
            ly = y + BOX_H * z
            cr.set_source_rgba(*TEXT_DIM[:3], 0.35)
            cr.set_line_width(1)
            cr.set_dash([3, 3])
            cr.move_to(x + pad, ly)
            cr.line_to(x + w - pad, ly)
            cr.stroke()
            cr.set_dash([])
            tiny = _fs(10.5) * z
            cr.select_font_face(FONT, cairo.FONT_SLANT_ITALIC, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(tiny)
            lines = self._wrap(cr, m.get("learn"), w - pad * 2, 2)
            yy = ly + 17 * z
            for ln in lines:
                cr.move_to(x + pad, yy)
                cr.set_source_rgb(*paint.over(st.bg, GREEN, 0.85)[:3])
                cr.show_text(ln)
                yy += 14 * z
            study = m.items("study")
            if study:
                cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                cr.set_font_size(tiny)
                s = _fit_text(cr, "study: " + " · ".join(study), w - pad * 2)
                cr.move_to(x + pad, yy)
                cr.set_source_rgb(*TEXT_DIM[:3])
                cr.show_text(s)
        self._ungroup(cr, alpha, g)

    def _draw_screen(self, cr, i, alpha, selected, focused, z) -> None:
        r, st = self.report, self.style
        m = r.map.modules[i]
        x, y, w, h = self._rect(i)
        rad = max(3.0, min(st.rounding, 10.0) * z)
        g = self._group(cr, x, y, w, h, alpha)
        _rounded(cr, x, y, w, h, rad)
        cr.set_source_rgb(*paint.over(st.bg, TEXT, 0.09 if focused else 0.045)[:3])
        cr.fill_preserve()
        edge = st.fg if selected else paint.over(st.bg, TEXT, 0.6 if focused else 0.2)
        cr.set_source_rgb(*edge[:3])
        cr.set_line_width(1.8 if selected else 1.0)
        cr.stroke()
        shots = r.visuals_for(i, "now", deep=False)
        shot = next((v for v in shots if v.get("kind") == "now"), None)
        pad, foot = 8 * z, 30 * z
        aw, ah = w - 2 * pad, h - pad - foot
        pb = vis.pixbuf(shot["path"], 420, 780) if shot else None
        if pb:
            k = min(aw / pb.get_width(), ah / pb.get_height())
            pw, ph = pb.get_width() * k, pb.get_height() * k
            cr.save()
            cr.translate(x + (w - pw) / 2, y + pad + (ah - ph) / 2)
            cr.scale(k, k)
            Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
            cr.paint()
            cr.restore()
        else:
            _text(cr, "no picture yet", x + w / 2, y + h / 2, _fs(11) * z, TEXT_DIM, "center")
        size = _fs(12.5) * z
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(size)
        _text(cr, _fit_text(cr, m.name, w - 2 * pad), x + w / 2, y + h - 11 * z, size, TEXT, "center", bold=True)
        self._ungroup(cr, alpha, g)

    @staticmethod
    def _wrap(cr, s: str, width: float, n: int) -> list:
        words, lines, cur = (s or "").split(), [], ""
        for wd in words:
            t = (cur + " " + wd).strip()
            if cr.text_extents(t).x_advance <= width:
                cur = t
                continue
            lines.append(cur)
            cur = wd
            if len(lines) == n:
                break
        if len(lines) < n and cur:
            lines.append(cur)
        if len(lines) == n and " ".join(lines) != " ".join(words):
            lines[-1] = _fit_text(cr, lines[-1] + " …", width)
        return lines

    def _draw_note(self, cr, i, alpha, selected, focused, z) -> None:
        c = self.notes[i]
        st = self.style
        x, y, w, h = self._rect(i)
        col = YOU if c.get("author") == "you" else CLAUDE_C
        closed = c.get("status") in ("done", "not_done")
        g = self._group(cr, x, y, w, h, alpha * (0.6 if closed else 1.0))
        rad = 8 * z
        _rounded(cr, x, y, w, h, rad)
        cr.set_source_rgba(*col[:3], 0.10 if focused or selected else 0.05)
        cr.fill_preserve()
        cr.set_source_rgba(*col[:3], 0.95 if selected else 0.7)
        cr.set_line_width(1.6 if selected else 1.1)
        cr.set_dash([5 * max(z, 0.5), 3 * max(z, 0.5)])
        cr.stroke()
        cr.set_dash([])
        pad = 10 * z
        small = _fs(10.5) * z
        who = "you" if c.get("author") == "you" else "Claude"
        head = f"{core.TYPE_NAMES.get(c['type'], c['type']).upper()} · {who}"
        cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(small)
        _text(cr, _fit_text(cr, head, w - pad * 2 - 18 * z), x + pad, y + 17 * z, small, col, bold=True)
        s = c.get("status", "open")
        state_mark(cr, s, x + w - pad - 5 * z, y + 13 * z, 4.5 * z)
        cr.select_font_face(FONT, cairo.FONT_SLANT_ITALIC, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(small)
        yy = y + 34 * z
        plain = re.sub(r"[*`#_]+", "", c.get("text", "")).replace("\n", " ")
        for ln in self._wrap(cr, plain, w - pad * 2, 2):
            cr.move_to(x + pad, yy)
            cr.set_source_rgb(*paint.over(st.bg, TEXT, 0.85)[:3])
            cr.show_text(ln)
            yy += 14 * z
        self._ungroup(cr, alpha, g)


# -- the window ------------------------------------------------------------------------ #
class Projects(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="UyanixFlow")
        self.set_default_size(1500, 900)
        self.layout = _load_json(LAYOUT)     # before the CSS: it holds the text size
        self._load_css()
        self.projects = core.projects()
        self.pid = self.layout.get("_last") if any(p.id == self.layout.get("_last") for p in self.projects) \
            else (self.projects[0].id if self.projects else None)
        self.report: core.Report | None = None
        self.layer = self.layout.get("_layer") if self.layout.get("_layer") in (ALL, SCREENS, *core.LAYERS) else ALL
        self.lines = set(self.layout.get("_lines") or ("code", "plans"))
        self.parent: str | None = None   # the module whose parts are shown (None = the layer's top)
        self.selected: str | None = None
        self.show_notes = "open"         # open | all | off
        self.discussing: str | None = None   # the comment the chat is about, if any
        self._monitor = None
        self._lanes: list = []
        self._reload_id = 0
        self._confirm: str | None = None

        self.pages = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)   # board, picture, or Add app's steps
        self.set_child(self.pages)
        root = vbox(0, "dash-page")
        self.pages.add_named(root, "board")
        # header: project, summary, actions
        head = hbox(12, "dash-head")
        self.proj_dd = Gtk.DropDown.new_from_strings([p.name for p in self.projects] or ["(no projects)"])
        self.proj_dd.set_tooltip_text("Which app")
        if self.pid:
            self.proj_dd.set_selected(next(n for n, p in enumerate(self.projects) if p.id == self.pid))
        self.proj_dd.connect("notify::selected", self._project_picked)
        self.proj_dd.add_css_class("pm-project")
        self.proj_dd.set_valign(Gtk.Align.CENTER)
        head.append(self.proj_dd)
        self.add_btn = btn("+ Add app", "dash-edit", on_click=self._add_app,
                           tooltip="Add an app you have, or start a new one")
        self.add_btn.set_valign(Gtk.Align.CENTER)
        head.append(self.add_btn)
        titles = vbox(3)
        titles.set_hexpand(True)
        titles.set_valign(Gtk.Align.CENTER)
        self.title = label("", "dash-reading", ellipsize=Pango.EllipsizeMode.END)   # the summary
        self.meta = label("", "hint", ellipsize=Pango.EllipsizeMode.END)           # status, coloured
        titles.append(self.title)
        titles.append(self.meta)
        head.append(titles)
        self.check_btn = btn("Check comments", "dash-edit", on_click=self._check,
                             tooltip="Claude Code (in a terminal) checks each open comment against the code and "
                                     "marks it done, not done or partly, with a reason")
        self.map_btn = btn("Draft map with Claude", "dash-edit", on_click=self._draft_map,
                           tooltip="Claude Code reads the project and writes or refreshes .projmap/map.md")
        self.edit_btn = btn("Edit map", "dash-edit", on_click=self._edit_map,
                            tooltip="Open .projmap/map.md in your editor")
        for b in (self.edit_btn, self.map_btn):
            b.set_valign(Gtk.Align.CENTER)
            head.append(b)
        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep.set_margin_top(8)
        sep.set_margin_bottom(8)
        head.append(sep)
        self.check_btn.set_valign(Gtk.Align.CENTER)
        head.append(self.check_btn)
        for glyph, k, tip in (("A−", -1, "Smaller text (Ctrl+−)"), ("A+", 1, "Bigger text (Ctrl+=)")):
            b = btn(glyph, "dash-edit", on_click=lambda k=k: self.zoom_text(k), tooltip=tip)
            b.set_valign(Gtk.Align.CENTER)
            head.append(b)
        root.append(viewer.scroll_row(head))

        # tools: layer switch, trail, comment and learn toggles
        tools = hbox(12, "graph-tools")
        self.layer_segs = {ALL: SegToggle("ALL", ALL_HINT, lambda b: self._layer_toggled(b, ALL))}
        self.layer_segs.update({k: SegToggle(core.LAYER_NAMES[k].split(" ")[0].upper(), core.LAYER_HINT[k],
                                             lambda b, k=k: self._layer_toggled(b, k)) for k in core.LAYERS})
        self.layer_segs[SCREENS] = SegToggle("SCREENS", SCREENS_HINT, lambda b: self._layer_toggled(b, SCREENS))
        tools.append(segs(*self.layer_segs.values()))
        self.trail = hbox(6)
        self.trail.set_hexpand(True)
        tools.append(self.trail)
        self.module_btn = btn("+ Module", "dash-edit", on_click=self._add_module,
                              tooltip="Type a module yourself; inside a box, this adds a part of it")
        tools.append(self.module_btn)
        self.lines_box = hbox(8)         # ALL only: which links show
        self.lines_box.append(caption("LINES"))
        self.line_segs = {k: SegToggle(t, tip, lambda b, k=k: self._lines_toggled(b, k)) for k, t, tip, _ in LINE_KINDS}
        self.lines_box.append(segs(*self.line_segs.values()))
        tools.append(caption("COMMENTS"))
        self.note_segs = {k: SegToggle(t, tip, lambda b, k=k: self._notes_toggled(b, k))
                          for k, t, tip in (("open", "OPEN", "Show the comments still open, discussed or partly done"),
                                            ("all", "ALL", "Show every comment, done ones faded"),
                                            ("off", "OFF", "Hide comments on the board"))}
        tools.append(segs(*self.note_segs.values()))
        self.learn_seg = SegToggle("LEARN", "Show under each box what it is and what is worth studying",
                                   lambda b: self._learn_toggled(b))
        self.thumb_seg = SegToggle("PICTURES", "Show each box's newest screenshot inside it",
                                   lambda b: self._thumbs_toggled(b))
        tools.append(caption("SHOW"))
        tools.append(segs(self.learn_seg, self.thumb_seg))
        root.append(viewer.scroll_row(tools))

        body = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)   # drag the divider to resize the sidebar
        body.set_vexpand(True)
        root.append(body)
        over = Gtk.Overlay(hexpand=True, vexpand=True)
        over.set_overflow(Gtk.Overflow.HIDDEN)     # the KEY card never spills over the sidebar
        self.board = ProjBoard(self)
        over.set_child(self.board)
        zoom = hbox(4, "graph-zoom")
        zoom.set_halign(Gtk.Align.END)
        zoom.set_valign(Gtk.Align.END)
        for glyph, what, fn in (("−", "Zoom out", lambda: self.board.zoom_step(-1)),
                                ("+", "Zoom in", lambda: self.board.zoom_step(1)),
                                ("⊡", "Fit the board to the view", lambda: self.board.fit()),
                                ("↺", "Arrange this level again (forget where you dragged its boxes)", self._rearrange),
                                ("?", "Show or hide the key (what the colours and marks mean)", self._toggle_key)):
            zoom.append(btn(glyph, "dash-icon graph-zoom-btn", on_click=fn, tooltip=what))
        over.add_overlay(zoom)
        corner = vbox(8)                 # top left of the board: which layer this is, and ALL's LINES
        corner.set_halign(Gtk.Align.START)
        corner.set_valign(Gtk.Align.START)
        corner.set_margin_start(10)
        corner.set_margin_top(8)
        self.where = label("", "hint", ellipsize=Pango.EllipsizeMode.END)
        corner.append(self.where)
        corner.append(self.lines_box)
        self.flow_btn = btn("Draw the flow with Claude", "dash-edit", on_click=self._draw_flow,
                            tooltip="Claude Code (in a terminal) reads how the app moves between screens and adds "
                                    "the arrows, after showing you the list")
        self.flow_btn.set_halign(Gtk.Align.START)
        corner.append(self.flow_btn)
        over.add_overlay(corner)
        self.key = self._key_card()
        over.add_overlay(self.key)
        self.wizard = wizard.Wizard(self)
        self.pages.add_named(self.wizard, "wizard")
        body.set_start_child(over)
        body.set_shrink_start_child(False)
        self.viewer = viewer.Viewer(self)
        self.pages.add_named(self.viewer, "picture")

        side = vbox(10, "dash-right")
        lay = viewer.SideWidth(self.layout.get("_side", SIDE_W))
        lay.set_spacing(10)
        side.set_layout_manager(lay)
        side.set_hexpand(False)          # its text boxes expand; that must not spread to the sidebar
        self.side_segs = {k: SegToggle(t, tip, lambda b, k=k: self._side_toggled(b, k))
                          for k, t, tip in (("details", "DETAILS", "What is selected, its comments, and what to learn"),
                                            ("visuals", "VISUALS", "Pictures of what is selected: how it looks now, "
                                                                   "mock-ups of plans, where rules apply"),
                                            ("claude", "CLAUDE", "Discuss what is selected with Claude. It reads the "
                                                                 "project; it can't change it"))}
        side.append(segs(*self.side_segs.values()))
        self.side_stack = Gtk.Stack(vexpand=True)
        self.details = vbox(12)
        ds = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        ds.set_overlay_scrolling(False)
        ds.set_child(self.details)
        self.details_scroll = ds
        self.side_stack.add_named(ds, "details")
        self.visuals = vis.VisualsPanel(self)
        self.side_stack.add_named(self.visuals, "visuals")
        chat_box = vbox(8)
        self.ask = ProjAsk()
        self._project_starters()
        chat_box.append(self.ask)
        self.actions = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False,
                                   min_children_per_line=1, max_children_per_line=4, column_spacing=6,
                                   row_spacing=6, halign=Gtk.Align.START)
        self.actions.set_visible(False)
        chat_box.append(self.actions)
        self.save_row = hbox(6)
        self.save_row.set_visible(False)
        chat_box.append(self.save_row)
        self.side_stack.add_named(chat_box, "claude")
        self.module_form = forms.ModuleForm(self, on_saved=self.module_saved, on_close=self.close_form)
        self.side_stack.add_named(self.module_form, "module")
        side.append(self.side_stack)
        body.set_end_child(side)
        body.set_resize_end_child(False)
        body.set_shrink_end_child(False)
        body.connect("notify::position", lambda *_: self.width_dragged(body, side, "_side", lay))
        self._orig_changed = self.ask._changed
        self.ask.chat.on_change = self._chat_changed

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)
        self.connect("notify::is-active", lambda *_: self.is_active() and self._schedule_reload(300))

        self._set_seg(self.layer_segs, self.layer)
        self._setting = True
        self.thumb_seg.set_active(bool(self.layout.get("_thumbs")))
        self.board.thumbs = self.thumb_seg.get_active()
        for k, sg in self.line_segs.items():
            sg.set_active(k in self.lines)
        self._setting = False
        self._set_seg(self.note_segs, self.show_notes)
        self._set_seg(self.side_segs, "details")
        self.load()

    # -- css ---------------------------------------------------------------------------- #
    def _load_css(self):
        prov = Gtk.CssProvider()
        try:
            with open(CSS_PATH, encoding="utf-8") as fh:
                css = design.derive(fh.read(), "dashboard")
            css += """
.pm-card { padding: 9px 12px 8px 14px; border-radius: 8px; background: alpha(currentColor, 0.035);
           border: 1px dashed alpha(currentColor, 0.22); }
.pm-card.pm-you { box-shadow: inset 3px 0 0 rgba(247, 154, 99, 0.85); }
.pm-card.pm-claude { box-shadow: inset 3px 0 0 rgba(125, 176, 255, 0.85); }
.pm-card.pm-closed { opacity: 0.6; }
.pm-state { font-size: 12px; }
.pm-learn { padding: 10px 12px; border-radius: 8px; background: alpha(currentColor, 0.045);
            box-shadow: inset 3px 0 0 rgba(63, 191, 80, 0.7); }
.pm-group { padding: 10px 12px; border-radius: 8px; background: alpha(currentColor, 0.03); }
.pm-sec { font-size: 11px; letter-spacing: 1px; opacity: 0.65; }
.pm-crumb { font-size: 11px; letter-spacing: 1px; opacity: 0.75; }
.pm-expander > title { padding: 2px 0; }
.pm-expander > title label { font-size: 11px; letter-spacing: 1px; opacity: 0.75; }
.pm-legend { padding: 8px 12px 10px 12px; border-radius: 8px; background: alpha(black, 0.72);
             border: 1px solid alpha(currentColor, 0.10); }
dropdown.pm-project > button { font-size: 15px; font-weight: bold; padding: 6px 12px; }
.dash-page flowboxchild button.graph-chip { color: inherit; }
.pm-viewer { padding: 10px; background: #0b0b0b; }
.pm-ribbon { margin: 6px; padding: 2px 7px; border-radius: 6px; font-size: 11px; background: alpha(black, 0.65); }
.pm-shot { padding: 6px; border-radius: 8px; background: alpha(currentColor, 0.03); }
.pm-shot picture { border-radius: 6px; background: alpha(currentColor, 0.04); }
.pm-bad { color: #ff7b72; }
.pm-warn { color: #e3b341; font-size: 12px; }
.pm-notes { border-left: 1px solid alpha(currentColor, 0.12); }
.pm-callout { padding: 7px 9px; border-radius: 8px; background: alpha(currentColor, 0.035); }
.pm-callout.pm-on { background: alpha(#3fbf50, 0.18); }
.pm-num { min-width: 22px; min-height: 22px; border-radius: 11px; background: #3fbf50; color: #0b0b0b;
          font-size: 12px; font-weight: bold; }
button.pm-thumb { padding: 4px; min-width: 110px; }
button.pm-thumb.pm-on { box-shadow: inset 0 0 0 2px #3fbf50; }
.pm-wizard { padding: 14px 18px; }
.pm-big { font-size: 16px; font-weight: bold; }
.pm-step { font-size: 12px; opacity: 0.45; }
.pm-step.pm-on { opacity: 1; font-weight: bold; }
button.pm-choice { padding: 12px 14px; border-radius: 10px; background: alpha(currentColor, 0.04);
                   border: 1px solid alpha(currentColor, 0.12); }
button.pm-choice:hover { background: alpha(currentColor, 0.09); }
button.pm-choice.pm-on { border-color: #3fbf50; box-shadow: inset 0 0 0 1px #3fbf50; }
.pm-col { font-size: 11px; letter-spacing: 1px; font-weight: bold; }
.pm-col-features { color: #3fbf50; }
.pm-col-structure { color: #7db0ff; }
.pm-col-runtime { color: #e3b341; }
.pm-col-instructions { color: #f79a63; }
"""
            self._css, self._css_provider = css, prov
            self._css_fixed = ".pm-legend label { font-size: 11px; }\n"   # it sits over the board's buttons
            self._apply_text_size()
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_USER)
        except (GLib.Error, OSError):
            traceback.print_exc()

    def _apply_text_size(self) -> None:
        k = self.layout.get("_text", 1.0)
        self._css_provider.load_from_string(re.sub(
            r"font-size:\s*([\d.]+)px", lambda m: f"font-size: {float(m[1]) * k:.1f}px", self._css)
            + self._css_fixed)

    def zoom_text(self, step: int) -> None:
        """Bigger or smaller text in the panels and screens (0 = back to normal)."""
        now = self.layout.get("_text", 1.0)
        self.layout["_text"] = 1.0 if not step else round(min(1.6, max(0.8, now + 0.1 * step)), 1)
        self.save_layout()
        self._apply_text_size()

    # -- pages and sizes ------------------------------------------------------------------ #
    def show_page(self, name: str) -> None:
        self.pages.set_visible_child_name(name)

    def save_layout(self) -> None:
        _save_json(LAYOUT, self.layout)

    def width_dragged(self, paned, side, key: str, lay) -> None:
        """Remember a column's width once the divider has been dragged."""
        if not paned.get_property("position-set"):
            return
        ids = self.__dict__.setdefault("_width_ids", {})
        if key in ids:
            GLib.source_remove(ids[key])

        def keep():
            ids.pop(key, None)
            w = side.get_width()
            if w > 0:
                lay.width = self.layout[key] = w
                self.save_layout()
            return False
        ids[key] = GLib.timeout_add(300, keep)

    def label_pictures(self, what: str) -> None:
        """Claude Code explains one picture, a module's, or ('') all of them."""
        self.viewer.flush()
        launch(self.pid, "--label", *([what] if what else []))

    # -- loading ------------------------------------------------------------------------- #
    @property
    def project(self) -> core.Project | None:
        return next((p for p in self.projects if p.id == self.pid), None)

    def load(self) -> None:
        p = self.project
        for b in (self.module_btn, self.edit_btn, self.map_btn):
            b.set_sensitive(bool(p))
        if not p:
            self.title.set_text("No apps yet")
            self.meta.set_text("Press “+ Add app”.")
            self.check_btn.set_sensitive(False)
            self.report = None
            self.board.report = None
            self.board.ids, self.board.mods, self.board.notes = [], [], {}
            self.board.queue_draw()
            forms._clear(self.details)
            return
        try:
            self.report = core.report(p)
        except Exception:
            traceback.print_exc()
            return
        self._watch(p)
        r = self.report
        if self.parent and self.parent not in r.map.modules:
            self.parent = None
        if self.selected and self.selected != core.PROJECT and self.selected not in r.map.modules \
                and not (self.selected.startswith(CMT) and any(CMT + c["id"] == self.selected for c in r.comments)):
            self.selected = None
        self.title.set_text(r.map.summary or r.map.name)
        self.title.set_tooltip_text(r.map.summary or None)
        bits, plain = [], []

        def bit(text, col=None):
            bits.append(coloured(text, col) if col else esc(text))
            plain.append(text)

        if r.commit[0]:
            bit(f"last commit {core.when(r.commit[0])}")
        if r.changed:
            bit(f"● {len(r.changed)} not committed", AMBER)
        if r.unfinished:
            bit("◇ Claude left work unfinished", AMBER)
        elif r.session:
            bit(f"◆ Claude here {core.when(r.session['time'])}", CLAUDE_C)
        n_open = sum(1 for c in r.comments if c.get("status") in ("open", "discussed", "partly"))
        if n_open:
            bit(f"\uf075 {n_open} open comment{'s' if n_open != 1 else ''}", CORAL)
        if r.visuals:
            bit(f"{len(r.visuals)} pictures")
        self.meta.set_markup("    ".join(bits))
        self.meta.set_tooltip_text("\n".join(plain) + f"\n{p.path}")
        self.map_btn.set_label("Redraft map with Claude" if r.map.modules else "Draft map with Claude")
        n_open = sum(1 for c in r.comments if c.get("status") in ("open", "discussed", "partly"))
        self.check_btn.set_label(f"Check comments ({n_open})" if n_open else "Check comments")
        self.check_btn.set_sensitive(bool(n_open))
        self.draw_level()
        self.fill_details()
        self.viewer.refresh()
        self.wizard.refresh()

    def _watch(self, p: core.Project) -> None:
        """Reload when Claude (or you) changes the map, comments or activity."""
        if self._monitor and getattr(self, "_watched", None) == p.folder:
            return
        if self._monitor:
            self._monitor.cancel()
            self._monitor = None
        try:
            os.makedirs(p.folder, exist_ok=True)
            self._monitor = Gio.File.new_for_path(p.folder).monitor_directory(Gio.FileMonitorFlags.NONE, None)
            self._monitor.connect("changed", lambda *_: self._schedule_reload(400))
            self._watched = p.folder
        except GLib.Error:
            traceback.print_exc()

    def _schedule_reload(self, ms: int) -> None:
        if self._reload_id:
            GLib.source_remove(self._reload_id)
        self._reload_id = GLib.timeout_add(ms, self._reload)

    def _reload(self) -> bool:
        self._reload_id = 0
        try:
            self.load()
        except Exception:
            traceback.print_exc()
        return False

    # -- the board's level --------------------------------------------------------------- #
    def _level_key(self) -> str:
        return f"{self.layer}|{self.parent or ''}"

    def draw_level(self) -> None:
        r = self.report
        if not r:
            return
        m = r.map
        flow = self.layer == ALL and not self.parent
        screens = self.layer == SCREENS
        self.flow_btn.set_visible(screens)
        if screens:
            mods = core.screens(m, r.visuals)
        elif self.parent:
            mods = [x.id for x in m.modules[self.parent].children]
        elif flow:
            mods = [x.id for k in core.FLOW_ORDER for x in m.layers[k]]
        else:
            mods = [x.id for x in m.layers[self.layer]]
        on = set(mods)
        notes = []
        if self.show_notes != "off" and not screens:
            for c in r.comments:
                if c.get("target") in on and (self.show_notes == "all" or
                                              c.get("status") in ("open", "discussed", "partly")):
                    notes.append(c)
        saved = (self.layout.get(self.pid) or {}).get(self._level_key(), {})
        defaults = self._arrange(mods, notes)
        pos = {}
        for i in mods + [CMT + c["id"] for c in notes]:
            pos[i] = tuple(saved[i]) if i in saved else defaults[i]
        self.board.learn = self.learn_seg._active
        self.board.flow = flow
        self.board.screens = screens
        self.board.kinds = {k for key, _t, _tip, ks in LINE_KINDS if key in self.lines for k in ks}
        self.board.lanes = self._lanes if flow else []
        self.lines_box.set_visible(flow)
        self.key_lines.set_visible(flow)
        name, hint = {ALL: ("ALL LAYERS", ALL_HINT), SCREENS: ("SCREENS", SCREENS_HINT)}.get(
            self.layer) or (core.LAYER_NAMES[self.layer].upper(), core.LAYER_HINT[self.layer])
        if self.parent:
            name, hint = m.modules[self.parent].name.upper(), f"the parts inside {m.modules[self.parent].name}"
        self.where.set_markup(f"<b>{esc(name)}</b>   {esc(hint)}")
        self.board.selected = self.selected if self.selected in pos else None
        self.board.show(r, mods, notes, pos)
        self._fill_trail()

    def _arrange(self, mods: list, notes: list) -> dict:
        """Columns by what needs what (needers left), or by status for plans; comments to the right of
        their module, one under another."""
        r = self.report
        m = r.map
        if self.layer == ALL and not self.parent:
            return self._arrange_flow(mods, notes)
        if self.layer == SCREENS:
            return self._arrange_screens(mods)
        col: dict = {}
        if self.layer == "plans" and not self.parent:
            order = {s: n for n, s in enumerate(core.PLAN_STATES)}
            for i in mods:
                col[i] = order.get(m.modules[i].get("status"), 1)
            used = sorted(set(col.values()))
            col = {i: used.index(c) for i, c in col.items()}
        else:
            on = set(mods)
            needs = {i: [t.id for t in core.uses(m, m.modules[i]) if t.id in on] for i in mods}
            col = layered(mods, needs)
            if max(col.values(), default=0) == 0 and len(mods) > 5:   # no links: a grid of 3 columns
                col = {i: n % 3 for n, i in enumerate(mods)}
        notes_by = {}
        for c in notes:
            notes_by.setdefault(c["target"], []).append(c)
        out = {}
        x_step = BOX_W + COL_GAP
        rows = {}
        # a long chain folds into bands of MAX_COLS columns, one band under the other, so the board stays
        # readable instead of shrinking to fit one very wide row
        band_of = {i: col[i] // MAX_COLS for i in mods}
        col = {i: col[i] % MAX_COLS for i in mods}
        band_top = {0: 0.0}
        for band in sorted(set(band_of.values())):
            if band:
                band_top[band] = max(rows.values(), default=0.0) + ROW_GAP
                rows = {}
            for i in [x for x in mods if band_of[x] == band]:
                k = col[i]
                y = rows.get(k, band_top[band])
                out[i] = (k * x_step, y)
                h = BOX_H + (LEARN_H if self.learn_seg._active and (m.modules[i].get("learn") or
                                                                     m.modules[i].get("study")) else 0)
                rows[k] = y + h + len(notes_by.get(i, [])) * (NOTE_H + NOTE_GAP) + ROW_GAP
        for target, cs in notes_by.items():
            if target not in out:
                continue
            tx, ty = out[target]
            h = BOX_H + (LEARN_H if self.learn_seg._active and (m.modules[target].get("learn") or
                                                                 m.modules[target].get("study")) else 0)
            for n, c in enumerate(cs):
                out[CMT + c["id"]] = (tx + NOTE_IN, ty + h + NOTE_GAP + n * (NOTE_H + NOTE_GAP))
        return out

    def _arrange_screens(self, mods: list) -> dict:
        """Linked screens left to right in the order you reach them; the unlinked ones in rows below."""
        m = self.report.map
        on = set(mods)
        to = {i: [t.id for t in core.leads(m, m.modules[i]) if t.id in on] for i in mods}
        linked = [i for i in mods if to[i] or any(i in v for v in to.values())]
        col = layered(linked, to)
        out, rows = {}, {}
        sx, sy = SCREEN_W + COL_GAP, SCREEN_H + ROW_GAP
        for i in linked:
            out[i] = (col[i] * sx, rows.get(col[i], 0) * sy)
            rows[col[i]] = rows.get(col[i], 0) + 1
        top = max(rows.values(), default=0) * sy
        for n, i in enumerate(x for x in mods if x not in out):
            out[i] = ((n % 6) * (SCREEN_W + ROW_GAP), top + (n // 6) * sy)
        return out

    def _box_h(self, mid: str) -> float:
        mod = self.report.map.modules[mid]
        return BOX_H + (LEARN_H if self.learn_seg._active and (mod.get("learn") or mod.get("study")) else 0)

    def _arrange_flow(self, mods: list, notes: list) -> dict:
        """ALL: one lane per layer (FLOW_ORDER), left to right. Inside a lane, boxes sit near what they
        connect to in the lane before (mean position of those links), so lines cross less."""
        m = self.report.map
        links = core.flow_links(m)
        nbrs: dict = {}
        for a, b, _k in links:
            nbrs.setdefault(a, []).append(b)
            nbrs.setdefault(b, []).append(a)
        notes_by: dict = {}
        for c in notes:
            notes_by.setdefault(c["target"], []).append(c)
        rank: dict = {}
        out: dict = {}
        self._lanes = []
        lane_x = 0.0
        order = [k for k in core.FLOW_ORDER if m.layers[k]]
        # features first (they anchor the rest), then the lanes either side of them by their links
        sweep = ["features"] + [k for k in order if k != "features"]
        lanes: dict = {}
        for k in sweep:
            ids = [x.id for x in m.layers[k]]
            if k != "features":
                def key(i, ids=ids):
                    near = [rank[j] for j in nbrs.get(i, []) if j in rank]
                    return (sum(near) / len(near)) if near else len(rank) + ids.index(i)
                ids = sorted(ids, key=key)
            for n, i in enumerate(ids):
                rank[i] = n
            lanes[k] = ids
        for k in order:
            y = 0.0
            self._lanes.append((k, lane_x, -22.0))
            for i in lanes[k]:
                out[i] = (lane_x, y)
                h = self._box_h(i)
                for n, c in enumerate(notes_by.get(i, [])):
                    out[CMT + c["id"]] = (lane_x + NOTE_IN, y + h + NOTE_GAP + n * (NOTE_H + NOTE_GAP))
                y += h + len(notes_by.get(i, [])) * (NOTE_H + NOTE_GAP) + ROW_GAP
            lane_x += BOX_W + LANE_GAP
        return out

    def moved(self, i, p) -> None:
        lay = self.layout.setdefault(self.pid, {}).setdefault(self._level_key(), {})
        lay[i] = [p[0], p[1]]
        _save_json(LAYOUT, self.layout)

    def _rearrange(self) -> None:
        (self.layout.get(self.pid) or {}).pop(self._level_key(), None)
        _save_json(LAYOUT, self.layout)
        self.draw_level()

    def _fill_trail(self) -> None:
        c = self.trail.get_first_child()
        while c:
            n = c.get_next_sibling()
            self.trail.remove(c)
            c = n
        if not self.parent:
            return                       # what this layer is shows on the board (self.where)
        self.trail.append(btn("All layers" if self.layer == ALL else core.LAYER_NAMES[self.layer], "graph-chip",
                              on_click=lambda: self.go(None), tooltip="Back to the top (Alt+←)"))
        for a in core.ancestors(self.report.map, self.parent):
            self.trail.append(label("›", "hint"))
            if a.id == self.parent:
                self.trail.append(label(a.name, "dash-reading"))
            else:
                self.trail.append(btn(a.name, "graph-chip", on_click=lambda a=a: self.go(a.id)))

    def go(self, parent: str | None) -> None:
        self.parent = parent
        self.board._fitted = False
        self.draw_level()

    def up(self) -> bool:
        if not self.parent:
            return False
        self.go(self.report.map.modules[self.parent].parent)
        return True

    # -- picking ------------------------------------------------------------------------- #
    def picked(self, i) -> None:
        self.selected = i
        self.board.selected = i
        self.board.queue_draw()
        self._confirm = None
        self.fill_details()
        if i and self.side_stack.get_visible_child_name() == "module" and not self.module_form.dirty():
            self.close_form()

    def opened(self, i) -> None:
        r = self.report
        if self.layer == SCREENS:
            shots = r.visuals_for(i, "now", deep=False) if i else []
            if shots:
                self.view(shots, 0)
            return
        if i and i in r.map.modules and r.map.modules[i].children:
            self.selected = i
            self.go(i)
            self.fill_details()

    def select_module(self, mid: str) -> None:
        """From a chip in DETAILS: show the module's level and select it."""
        m = self.report.map.modules.get(mid)
        if not m:
            return
        if self.layer == SCREENS and mid in core.screens(self.report.map, self.report.visuals):
            self.selected = mid
            self.draw_level()
            self.fill_details()
            return
        if m.layer != self.layer and self.layer != ALL:
            self.layer = m.layer
            self._set_seg(self.layer_segs, m.layer)
        self.parent = m.parent
        self.selected = mid
        self.board._fitted = False
        self.draw_level()
        self.fill_details()

    def _target(self) -> str:
        """What the sidebar is about: a module, or the project."""
        s = self.selected
        if s and s.startswith(CMT):
            c = self._comment(s[1:])
            return c["target"] if c else core.PROJECT
        return s if s and s in self.report.map.modules else core.PROJECT

    def _comment(self, cid: str) -> dict | None:
        return next((c for c in self.report.comments if c["id"] == cid), None) if self.report else None

    # -- details --------------------------------------------------------------------------- #
    def fill_details(self) -> None:
        box = self.details
        c = box.get_first_child()
        while c:
            n = c.get_next_sibling()
            box.remove(c)
            c = n
        r = self.report
        if not r:
            return
        target = self._target()
        try:
            if target == core.PROJECT:
                self._project_details(box)
            else:
                self._module_details(box, r.map.modules[target])
            self._comments_section(box, target)
        except Exception:
            traceback.print_exc()
        self._update_context()
        if self.side_stack.get_visible_child_name() == "visuals":
            self.visuals.fill()

    def _sec(self, box, text: str) -> None:
        box.append(label(text.upper(), "pm-sec"))

    def _markup(self, markup: str, css: str = "dash-reading") -> Gtk.Label:
        w = label("", css, wrap=True)
        w.set_markup(markup)
        return w

    def _flow(self, mods) -> Gtk.Widget:
        fl = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False, min_children_per_line=1,
                         max_children_per_line=12, column_spacing=6, row_spacing=6, halign=Gtk.Align.START)
        for m in mods:
            b = btn(m.name, "graph-chip", on_click=lambda m=m: self.select_module(m.id),
                    tooltip=f"{core.LAYER_NAMES[m.layer]}: {m.text or m.name}")
            b.set_halign(Gtk.Align.START)
            fl.append(b)
        c = fl.get_first_child()
        while c:
            c.set_focusable(False)
            c = c.get_next_sibling()
        return fl

    def _chips(self, box, mods) -> None:
        box.append(self._flow(mods))

    def _group(self, box, title: str) -> Gtk.Box:
        """A titled block of the sidebar (a soft card), so sections don't run into each other."""
        g = vbox(8, "pm-group")
        g.append(label(title.upper(), "pm-sec"))
        box.append(g)
        return g

    def _rows(self, g, rows) -> None:
        """Label | value rows, labels in one column."""
        grid = Gtk.Grid(column_spacing=12, row_spacing=7)
        for n, (name, widget) in enumerate(rows):
            lb = label(name, "hint")
            lb.set_size_request(104, -1)
            lb.set_valign(Gtk.Align.START)
            lb.set_margin_top(4 if isinstance(widget, Gtk.FlowBox) else 0)
            grid.attach(lb, 0, n, 1, 1)
            widget.set_hexpand(True)
            grid.attach(widget, 1, n, 1, 1)
        g.append(grid)

    def _actions_row(self, box, target: str, n_pics: int) -> None:
        """Right under the title: the three things you do most with what is selected."""
        row = hbox(6)
        row.append(btn("Discuss with Claude", "dash-edit", on_click=lambda: self._show_chat(None),
                       tooltip="Open the CLAUDE side about this: discuss first, then decide"))
        pics = btn(f"\uf03e  Pictures ({n_pics})" if n_pics else "\uf03e  Pictures", "dash-edit",
                   on_click=lambda: self._open_side("visuals"), tooltip="How it looks: screenshots, mock-ups")
        row.append(pics)
        row.append(btn("\uf075  Comment", "dash-edit", on_click=self._focus_comment,
                       tooltip="Write a comment pinned here (the form at the end)"))
        box.append(row)

    def _open_side(self, k: str) -> None:
        self._set_seg(self.side_segs, k)
        self._side_toggled(None, k)

    def _focus_comment(self) -> None:
        tv = getattr(self, "_comment_tv", None)
        if tv is not None:
            tv.grab_focus()

    def _project_details(self, box) -> None:
        r = self.report
        p = r.project
        head = vbox(6)
        head.append(label("PROJECT", "pm-crumb"))
        head.append(label(r.map.name, "graph-title", wrap=True))
        if r.map.summary:
            head.append(label(r.map.summary, "dash-reading", wrap=True))
        prow = hbox(6)
        pl = label(p.path, "hint", ellipsize=Pango.EllipsizeMode.MIDDLE)
        pl.set_hexpand(True)
        pl.set_tooltip_text(p.path)
        prow.append(pl)
        prow.append(btn("Copy path", "graph-chip", on_click=lambda: self.get_clipboard().set(p.path),
                        tooltip="Copy the project folder's path"))
        head.append(prow)
        box.append(head)
        self._actions_row(box, core.PROJECT, len(r.visuals))
        if self.waiting_for_claude():
            g = self._group(box, "Then Claude")
            g.append(label("Add your modules, then hand the map to Claude.", "hint", wrap=True))
            hand = btn("Hand to Claude", "dash-edit", on_click=self.hand_to_claude)
            hand.set_halign(Gtk.Align.START)
            g.append(hand)
        if not r.map.exists or r.map.problems:
            g = self._group(box, "Map problems")
            if not r.map.exists:
                g.append(self._markup(coloured("No .projmap/map.md yet. “Draft map with Claude” writes one; you "
                                               "can correct it in “Edit map”.", AMBER)))
            for prob in r.map.problems[:6]:
                g.append(self._markup(coloured(prob, AMBER), "hint"))
        g = self._group(box, "Status")
        rows = []
        if r.commit[0]:
            rows.append(("Last commit", self._markup(f"{esc(core.when(r.commit[0]))} · {esc(r.commit[1])}")))
        rows.append(("Not committed", self._markup(coloured(f"● {len(r.changed)} files", AMBER) if r.changed
                                                   else coloured("nothing", GREEN))))
        if r.activity:
            a = r.activity[0]
            mods = ", ".join(r.map.modules[i].name for i in a.get("modules", []) if i in r.map.modules) or "—"
            state = coloured("◇ unfinished: " + (a.get("note") or ""), AMBER) if not a.get("finished", True) \
                else coloured("✓ finished", GREEN)
            rows.append(("Claude's last run", self._markup(f"{esc(core.when(a['time']))} · {esc(mods)}\n{state}")))
        if r.session:
            rows.append(("Last session", self._markup(f"{esc(core.when(r.session['time']))} · "
                                                      f"{len(r.session.get('files', []))} files written")))
        self._rows(g, rows)
        if r.last:
            g = self._group(box, "Claude last worked on")
            g.append(self._flow([r.map.modules[i] for i in sorted(r.last)]))
        counts = {}
        for c in r.comments:
            counts[c.get("status", "open")] = counts.get(c.get("status", "open"), 0) + 1
        if counts:
            g = self._group(box, f"All comments ({len(r.comments)})")
            g.append(self._markup("    ".join(coloured(f"{STATE_GLYPH[s]} {n} {core.STATE_NAMES[s].lower()}",
                                                       STATE_COL[s]) for s, n in counts.items() if s in STATE_GLYPH)))
        if r.map.docs:
            g = self._group(box, "Docs that own the facts")
            g.append(label("   ".join(r.map.docs), "hint", wrap=True))
        row = hbox(6)
        if self._confirm == "project":
            row.append(label(f"Take {p.name} off the list? Its folder stays.", "hint", wrap=True))
            row.append(btn("Remove", "graph-chip", on_click=self._remove_project))
            row.append(btn("Keep", "graph-chip", on_click=lambda: self._ask_remove(None)))
        else:
            row.append(btn("Remove from list", "graph-chip", on_click=lambda: self._ask_remove("project"),
                           tooltip="UyanixFlow forgets this app (asks once). No file is deleted"))
        box.append(row)

    def _module_details(self, box, m: core.Module) -> None:
        r = self.report
        path = core.ancestors(r.map, m.id)
        head = vbox(6)
        crumb = label("", "pm-crumb", wrap=True)
        crumb.set_markup(coloured("● ", LAYER_COL[m.layer]) + esc("  ›  ".join(
            [core.LAYER_NAMES[m.layer].upper()] + [a.name for a in path[:-1]])))
        head.append(crumb)
        head.append(label(m.name, "graph-title", wrap=True))
        if m.text:
            head.append(label(m.text, "dash-reading", wrap=True))
        tags = []
        for k in ("kind", "status"):
            if m.get(k):
                col = PLAN_COL.get(m.get(k), TEXT_DIM) if k == "status" else TEXT_DIM
                tags.append(coloured(m.get(k), col))
        if m.id in r.unfinished:
            tags.append(coloured("◇ Claude stopped here unfinished: " + r.unfinished[m.id], AMBER))
        elif m.id in r.last:
            tags.append(coloured("◆ Claude worked here last", CLAUDE_C))
        if r.dirty.get(m.id):
            tags.append(coloured(f"● {len(r.dirty[m.id])} not committed", AMBER))
        if tags:
            head.append(self._markup("    ".join(tags), "hint"))
        box.append(head)
        pics = r.visuals_for(m.id, "now") + r.visuals_for(m.id, "planned") + r.visuals_for(m.id, "rules")
        self._actions_row(box, m.id, len(pics))
        self._edit_row(box, m)
        stale = sum(1 for v in pics if core.is_stale(r.project, r.map, v))
        if stale:
            box.append(self._markup(coloured(f"{stale} picture{'s' if stale != 1 else ''} may be outdated: the code "
                                             f"changed after {'they were' if stale != 1 else 'it was'} taken "
                                             f"(Re-capture in VISUALS)", AMBER), "hint"))
        if m.get("learn") or m.get("study"):
            lb = vbox(6, "pm-learn")
            lb.append(label("LEARN", "pm-sec"))
            if m.get("learn"):
                lb.append(label(m.get("learn"), "dash-reading", wrap=True))
            if m.items("study"):
                lb.append(label("Worth studying", "hint"))
                for t in m.items("study"):
                    lb.append(label("•  " + t, "dash-reading", wrap=True))
            box.append(lb)
        # how it connects, one row per kind
        rows = []
        if m.children:
            rows.append((f"Parts ({len(m.children)})", self._flow(m.children)))
        if m.parent is None:
            links = core.flow_links(r.map)
            for kind, out, title in (("built", True, "Built in"), ("runs", True, "Runs on"),
                                     ("built", False, "Features here"), ("runs", False, "Used by")):
                ids = [b if out else a for a, b, k in links if k == kind and (a if out else b) == m.id]
                if ids:
                    rows.append((title, self._flow([r.map.modules[i] for i in ids])))
        uses = core.uses(r.map, m)
        used_by = [x for x in r.map.modules.values() if m in core.uses(r.map, x)]
        if uses:
            rows.append(("Needs", self._flow(uses)))
        if used_by:
            rows.append(("Needed by", self._flow(used_by)))
        if m.layer in ("plans", "instructions"):
            ts = core.targets(r.map, m)
            if ts:
                rows.append(("Changes" if m.layer == "plans" else "Applies to", self._flow(ts)))
        if rows:
            self._rows(self._group(box, "Connections"), rows)
        if m.files or m.get("doc"):
            g = self._group(box, "Files")
            for f in m.files:
                state = core.file_state(r.project, f)
                dirty = [x for x in r.changed if core._match(x, f)]
                bits = f"<tt>{esc(f)}</tt>"
                if state == "missing":
                    bits += "   " + coloured("not there", RED)
                if dirty:
                    bits += "   " + coloured(f"● {len(dirty)} not committed", AMBER)
                w = self._markup(bits, "hint")
                w.set_tooltip_text("\n".join(dirty) if dirty else f)
                g.append(w)
            if m.get("doc"):
                g.append(self._markup(f"Doc: <tt>{esc(m.get('doc'))}</tt>", "hint"))
        plans = r.plans_for(m.id)
        if plans:
            g = self._group(box, f"Plans for it ({len(plans)})")
            for pl in plans:
                st = pl.get("status") or "pending"
                g.append(self._markup(f"{coloured(st.upper(), PLAN_COL.get(st, AMBER))}   {esc(pl.name)}"))
        rules = r.rules_for(m.id)
        if rules:
            ex = Gtk.Expander(label=f"RULES THAT APPLY ({len(rules)})")
            ex.add_css_class("pm-expander")
            inner = vbox(8)
            inner.set_margin_top(8)
            for ins in rules:
                rb = vbox(2)
                rb.append(self._markup(f"<b>{esc(ins.name)}</b>" + (f"   <span size='small'><i>{esc(ins.get('doc'))}"
                                                                     f"</i></span>" if ins.get("doc") else "")))
                if ins.text:
                    rb.append(label(ins.text, "hint", wrap=True))
                inner.append(rb)
            ex.set_child(inner)
            g = vbox(0, "pm-group")
            g.append(ex)
            box.append(g)

    def _comments_section(self, box, target: str) -> None:
        r = self.report
        cs = r.comments_on(target)
        where = "the whole project" if target == core.PROJECT else r.map.modules[target].name
        g = vbox(10)
        g.append(label(f"COMMENTS ON {where.upper()}" + (f" ({len(cs)})" if cs else ""), "pm-sec"))
        newest = sorted(cs, key=lambda c: c.get("created", ""), reverse=True)
        for c in sorted(newest, key=lambda c: c.get("status") in ("done", "not_done")):   # open ones first
            g.append(self._comment_card(c))
        if not cs:
            g.append(label("No comments here yet.", "hint"))
        box.append(g)
        # a new one
        form = vbox(8, "pm-group")
        top = hbox(8)
        top.append(label("NEW COMMENT", "pm-sec"))
        dd = Gtk.DropDown.new_from_strings([core.TYPE_NAMES[t] for t in core.COMMENT_TYPES])
        dd.set_selected(core.COMMENT_TYPES.index("suggestion"))
        dd.set_tooltip_text("What kind of comment: a plan, a suggestion, a question, a change you want, a bug, a note")
        dd.set_hexpand(True)
        dd.set_halign(Gtk.Align.END)
        top.append(dd)
        form.append(top)
        tv = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False, top_margin=6, bottom_margin=6,
                          left_margin=8, right_margin=8)
        tv.add_css_class("ask-entry")
        self._comment_tv = tv
        es = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                min_content_height=52, max_content_height=140)
        es.add_css_class("ask-box")
        es.set_child(tv)
        form.append(es)

        def add():
            buf = tv.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip()
            if not text:
                tv.grab_focus()
                return
            try:
                c = core.add_comment(r.project, target, core.COMMENT_TYPES[dd.get_selected()], text, "you")
            except SystemExit as e:
                print(e, file=sys.stderr)
                return
            self.selected = CMT + c["id"] if target != core.PROJECT else self.selected
            self.load()

        acts = hbox(8)
        hint = label(f"Pinned to {where}", "hint", ellipsize=Pango.EllipsizeMode.END)
        hint.set_hexpand(True)
        acts.append(hint)
        b = btn("Add comment", "dash-edit", on_click=add, tooltip="Save it (in the project's .projmap/comments.json)")
        b.add_css_class("primary")
        acts.append(b)
        form.append(acts)
        box.append(form)

    def _comment_card(self, c: dict) -> Gtk.Widget:
        mine = c.get("author") == "you"
        col = YOU if mine else CLAUDE_C
        s = c.get("status", "open")
        card = vbox(6, "pm-card")
        card.add_css_class("pm-you" if mine else "pm-claude")
        if s in ("done", "not_done"):
            card.add_css_class("pm-closed")
        top = hbox(8)
        t = label("", "hint")
        t.set_markup(f"<b>{coloured(core.TYPE_NAMES.get(c['type'], c['type']).upper(), col)}</b>   "
                     f"{esc('you' if mine else 'Claude')} · {esc(core.when(c.get('created', '')))}")
        t.set_hexpand(True)
        top.append(t)
        st = label("", "pm-state")
        st.set_markup(coloured(STATE_GLYPH.get(s, "○") + " " + core.STATE_NAMES.get(s, s), STATE_COL.get(s, TEXT_DIM)))
        top.append(st)
        card.append(top)
        if mine:
            card.append(label(c.get("text", ""), "dash-reading", wrap=True, selectable=True))
        else:                            # Claude writes Markdown: shown the way the chat shows it
            body = vbox(6)
            ask_panel.fill_answer(body, c.get("text", ""))
            card.append(body)
        if c.get("reason"):
            card.append(self._markup(f"<b>Why:</b> {esc(c['reason'])}", "hint"))
        if c.get("files"):
            card.append(self._markup("<tt>" + esc(", ".join(c["files"])) + "</tt>", "hint"))
        row = hbox(6)
        cid = c["id"]
        if c.get("pin"):
            vid = c["pin"].get("visual")
            row.append(btn("● On picture", "graph-chip", on_click=lambda: self.show_picture(vid),
                           tooltip="Open the picture this comment is pinned on"))
        row.append(btn("Discuss", "graph-chip", on_click=lambda: self._discuss(cid),
                       tooltip="Talk it through with Claude first (CLAUDE side, read-only)"))
        if s not in ("done",):
            row.append(btn("Execute now", "graph-chip", on_click=lambda: self._execute(cid),
                           tooltip="Open Claude Code in a terminal in this project to carry it out; it plans "
                                   "first, and marks the comment done / not done with a reason"))
        if s in ("done", "not_done"):
            row.append(btn("Reopen", "graph-chip", on_click=lambda: self._set_status(cid, "open")))
        spacer = Gtk.Box(hexpand=True)
        row.append(spacer)
        if self._confirm == cid:
            row.append(label("Delete it?", "hint"))
            yes = btn("Delete", "graph-chip", on_click=lambda: self._remove(cid))
            row.append(yes)
            row.append(btn("Keep", "graph-chip", on_click=lambda: self._ask_remove(None)))
        else:
            row.append(btn("✕", "dash-icon graph-zoom-btn", on_click=lambda: self._ask_remove(cid),
                           tooltip="Delete this comment (asks once)"))
        card.append(row)
        return card

    def _ask_remove(self, cid) -> None:
        self._confirm = cid
        self.fill_details()

    def _remove(self, cid) -> None:
        core.remove_comment(self.report.project, cid)
        self._confirm = None
        if self.selected == CMT + cid:
            self.selected = self._target()
        self.load()

    def _set_status(self, cid, status) -> None:
        core.update_comment(self.report.project, cid, status=status)
        self.load()

    # -- adding apps and modules -------------------------------------------------------- #
    def _show_form(self, name: str) -> None:
        self._set_seg(self.side_segs, None)
        self.side_stack.set_visible_child_name(name)

    def close_form(self) -> None:
        self._open_side("details")

    def _add_app(self) -> None:
        self.viewer.close()
        if self.side_stack.get_visible_child_name() == "module":
            self.close_form()
        self.wizard.start()

    def _add_module(self, parent: str | None = None) -> None:
        if not self.report:
            return
        self._show_form("module")
        self.module_form.build(parent=parent or self.parent,
                               layer=None if self.layer in (ALL, SCREENS) else self.layer)

    def _edit_module(self, mid: str) -> None:
        self._show_form("module")
        self.module_form.build(mid=mid)

    def _edit_row(self, box, m) -> None:
        row = hbox(6)
        if self._confirm == "mod:" + m.id:
            parts = sum(1 for i in self.report.map.modules if i.startswith(m.id + "/"))
            text = f"Delete it{f' and its {parts} parts' if parts else ''}? Comments and pictures move to the project."
            if edit.captured(self.report.project, m.id):
                text += " The screenshot tests use it."
            col = vbox(6)
            col.append(label(text, "pm-warn", wrap=True))
            row.append(btn("Delete", "graph-chip", on_click=lambda: self.delete_module(m.id)))
            row.append(btn("Keep", "graph-chip", on_click=lambda: self._ask_remove(None)))
            col.append(row)
            box.append(col)
            return
        row.append(btn("+ Add part", "graph-chip", on_click=lambda: self._add_module(m.id),
                       tooltip="A module inside this one"))
        row.append(btn("Edit", "graph-chip", on_click=lambda: self._edit_module(m.id)))
        row.append(btn("Delete", "graph-chip", on_click=lambda: self._ask_remove("mod:" + m.id),
                       tooltip="Take it off the map (asks once)"))
        box.append(row)

    def _move_layout(self, moved: dict) -> None:
        """Boxes keep their places when ids change (a rename or delete)."""
        levels = self.layout.get(self.pid)
        if not moved or not levels:
            return
        out = {}
        for key, pos in levels.items():
            layer, _, parent = key.partition("|")
            parent = moved.get(parent, parent)
            if parent != core.PROJECT:
                out[f"{layer}|{parent}"] = {moved.get(i, i): xy for i, xy in pos.items()
                                            if moved.get(i, i) != core.PROJECT}
        self.layout[self.pid] = out
        _save_json(LAYOUT, self.layout)

    def module_saved(self, mid: str, moved: dict, editing: bool) -> None:
        self.after_edit(mid, moved)
        if editing:
            self.close_form()

    def after_edit(self, mid: str, moved: dict) -> None:
        self._move_layout(moved)
        if self.parent:
            self.parent = moved.get(self.parent, self.parent)
        self.selected = mid
        self.load()
        self.select_module(mid)

    def delete_module(self, mid: str) -> None:
        up = self.report.map.modules[mid].parent
        try:
            moved = edit.delete_module(self.report.project, mid)
        except SystemExit as e:
            print(e, file=sys.stderr)
            moved = {}
        self._confirm = self.selected = None
        self.parent = moved.get(self.parent, self.parent) if self.parent else None
        if self.parent == core.PROJECT:
            self.parent = up
        self._move_layout(moved)
        self.load()

    def _switch(self, pid: str | None) -> None:
        self.pid = pid
        self.layout["_last"] = pid
        _save_json(LAYOUT, self.layout)
        self.parent = self.selected = self.discussing = self._confirm = None
        self.report = None
        self.ask.chat.new()
        self.board._fitted = False
        self.load()

    def _refresh_projects(self, pid: str | None) -> None:
        self.projects = core.projects()
        if not any(p.id == pid for p in self.projects):
            pid = self.projects[0].id if self.projects else None
        self._listing = True                 # setting the model fires notify::selected
        self.proj_dd.set_model(Gtk.StringList.new([p.name for p in self.projects] or ["(no apps)"]))
        if pid:
            self.proj_dd.set_selected(next(n for n, p in enumerate(self.projects) if p.id == pid))
        self._listing = False
        self._switch(pid)

    def app_added(self, p, mode: str) -> None:
        if mode == "both":
            self.layout["_hand"] = sorted({*self.layout.get("_hand", []), p.id})
        self._refresh_projects(p.id)
        if mode == "claude":
            launch(p.id, "--map")

    def waiting_for_claude(self) -> bool:
        return self.pid in self.layout.get("_hand", [])

    def hand_to_claude(self) -> None:
        self.layout["_hand"] = [x for x in self.layout.get("_hand", []) if x != self.pid]
        _save_json(LAYOUT, self.layout)
        launch(self.pid, "--map")
        self.close_form()

    def _remove_project(self) -> None:
        pid = self.pid
        try:
            edit.remove_project(pid)
        except SystemExit as e:
            print(e, file=sys.stderr)
            return
        self.layout.pop(pid, None)
        self.layout["_hand"] = [x for x in self.layout.get("_hand", []) if x != pid]
        if self._monitor:
            self._monitor.cancel()
            self._monitor = None
        self._refresh_projects(None)

    # -- Claude ------------------------------------------------------------------------- #
    def _project_starters(self) -> None:
        fb = self.ask.starters
        c = fb.get_first_child()
        while c:
            n = c.get_next_sibling()
            fb.remove(c)
            c = n
        for name, question in STARTERS:
            b = btn(name, "graph-chip", tooltip=question, on_click=lambda q=question: self.ask._send(q))
            b.set_halign(Gtk.Align.START)
            fb.append(b)
        c = fb.get_first_child()
        while c:
            c.set_focusable(False)
            c = c.get_next_sibling()

    def _update_context(self) -> None:
        r = self.report
        if not r:
            return
        target = self._target()
        about = r.map.name if target == core.PROJECT else \
            f"{r.map.name} › " + " › ".join(a.name for a in core.ancestors(r.map, target))
        context = core.module_text(r, target)
        if self.discussing:
            c = self._comment(self.discussing)
            if c:
                about += f" (comment: {c['text'][:40]}…)"
                context += f"\n\nWe are discussing this comment ({c['id']}): {c['text']}"
        self.ask.set_context(about, context, [r.project.path], r.project.path)

    def _show_chat(self, cid) -> None:
        self.discussing = cid
        self._update_context()
        self._set_seg(self.side_segs, "claude")
        self.side_stack.set_visible_child_name("claude")
        self.ask.focus_entry()

    def _discuss(self, cid: str) -> None:
        c = self._comment(cid)
        if not c:
            return
        if c.get("status") == "open":
            core.update_comment(self.report.project, cid, status="discussed")
        self.selected = CMT + cid
        self._show_chat(cid)
        q = {"question": "Answer this question of mine: ", "bug": "Help me understand this bug and where it comes from: ",
             "change": "Discuss this change I want before anything is done: ",
             "plan": "Discuss this plan with me, what it involves and in what order: "}.get(c["type"], "Discuss this with me: ")
        self.ask._send(q + c["text"])

    def _chat_changed(self, kind: str) -> None:
        self._orig_changed(kind)
        ch = self.ask.chat
        done = not ch.busy and ch.messages and ch.messages[-1]["who"] == "claude" and ch.messages[-1].get("text")
        self.actions.set_visible(bool(done))
        if kind == "messages":
            self._fill_actions()

    def _fill_actions(self) -> None:
        for box in (self.actions, self.save_row):
            c = box.get_first_child()
            while c:
                n = c.get_next_sibling()
                box.remove(c)
                c = n
        self.save_row.set_visible(False)
        self.actions.append(btn("Keep discussing", "graph-chip", on_click=self.ask.focus_entry,
                                tooltip="Ask a follow-up"))
        self.actions.append(btn("Evaluate", "graph-chip", on_click=lambda: self.ask._send(EVALUATE),
                                tooltip="Claude judges it as a change: files, effort, risks, rules it touches, verdict"))
        self.actions.append(btn("Save as comment", "graph-chip", on_click=self._save_open,
                                tooltip="Pin Claude's last answer to the selected module as Claude's comment"))
        ex = btn("Execute now", "graph-chip", on_click=self._execute_discussion,
                 tooltip="Open Claude Code in a terminal in this project, with this discussion as its brief. "
                         "It plans first, then works, then marks the comment done / not done with a reason")
        self.actions.append(ex)
        c = self.actions.get_first_child()
        while c:
            c.set_focusable(False)
            c = c.get_next_sibling()

    def _save_open(self) -> None:
        row = self.save_row
        c = row.get_first_child()
        while c:
            n = c.get_next_sibling()
            row.remove(c)
            c = n
        dd = Gtk.DropDown.new_from_strings([core.TYPE_NAMES[t] for t in core.COMMENT_TYPES])
        dd.set_selected(core.COMMENT_TYPES.index("suggestion"))
        row.append(label("Save as", "hint"))
        row.append(dd)

        def save():
            msgs = self.ask.chat.messages
            text = next((m["text"] for m in reversed(msgs) if m["who"] == "claude" and m.get("text")), "")
            if not text:
                return
            core.add_comment(self.report.project, self._target(), core.COMMENT_TYPES[dd.get_selected()],
                             text[:2000], "claude", self._transcript())
            row.set_visible(False)
            self.load()

        b = btn("Save", "dash-edit", on_click=save)
        b.add_css_class("primary")
        row.append(b)
        row.append(btn("Cancel", "graph-chip", on_click=lambda: row.set_visible(False)))
        row.set_visible(True)
        b.grab_focus()

    def _transcript(self, limit: int = 6000) -> str:
        out = []
        for m in self.ask.chat.messages:
            if m["who"] in ("you", "claude") and m.get("text"):
                out.append(("Me: " if m["who"] == "you" else "Claude: ") + m["text"].strip())
        s = "\n\n".join(out)
        return s[-limit:]

    def _execute_discussion(self) -> None:
        r = self.report
        disc = self._transcript()
        cid = self.discussing
        c = self._comment(cid) if cid else None
        if c:
            core.update_comment(r.project, cid, discussion=disc)
        else:
            first = next((m["text"] for m in self.ask.chat.messages if m["who"] == "you"), "the discussion below")
            c = core.add_comment(r.project, self._target(), "change", f"From a discussion: {first[:300]}", "you", disc)
            cid = c["id"]
        self._execute(cid)

    def _execute(self, cid: str) -> None:
        launch(self.pid, "--exec", cid)
        self.load()

    # -- pictures ---------------------------------------------------------------------- #
    def view(self, items: list, index: int) -> None:
        self.viewer.open(items, index)

    def show_comment(self, cid: str, switch: bool = True) -> None:
        """A pin was clicked (or just made): select its comment and show it in DETAILS."""
        self.selected = CMT + cid
        self.board.selected = self.selected if self.selected in self.board.pos else None
        self.board.queue_draw()
        self.fill_details()
        if switch:
            self._set_seg(self.side_segs, "details")
            self.side_stack.set_visible_child_name("details")

    def show_picture(self, vid: str) -> None:
        v = next((x for x in self.report.visuals if x["id"] == vid), None)
        if v:
            self.view([v], 0)

    def capture(self, module: str | None) -> None:
        """Re-run the project's screenshot tests (projmap-capture), in the background."""
        if getattr(self, "_capturing", None):
            return
        args = [os.path.join(HERE, "projmap-capture"), self.pid] + ([module] if module else [])
        self.visuals.say("Running the screenshot tests… (the first run builds the test app: a minute or two)")
        try:
            proc = Gio.Subprocess.new(args, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
        except GLib.Error as e:
            self.visuals.say(f"Couldn't start the capture: {e.message}", True)
            return
        self._capturing = proc

        def done(p, res):
            self._capturing = None
            try:
                _ok, out, _err = p.communicate_utf8_finish(res)
            except GLib.Error as e:
                out = e.message
            lines = [x for x in (out or "").strip().splitlines() if x.strip()]
            if p.get_exit_status() == 0:
                self.visuals.say(lines[-1] if lines else "Captured.")
            else:
                self.visuals.say("Capture failed: " + (" ".join(lines[-3:]) if lines else "no output"), True)
            self.load()
        proc.communicate_utf8_async(None, None, done)

    def mockup(self, module: str) -> None:
        launch(self.pid, "--mockup", module)
        self.visuals.say("Claude Code is drawing the mock-up in a terminal; it appears here when saved.")

    def _check(self) -> None:
        launch(self.pid, "--check")

    def _draw_flow(self) -> None:
        launch(self.pid, "--screens")

    def _draft_map(self) -> None:
        launch(self.pid, "--map")

    def _edit_map(self) -> None:
        p = self.project
        if not p:
            return
        path = p.file("map.md")
        if not os.path.exists(path):
            os.makedirs(p.folder, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"# {p.name}\nsummary: \n\n## Features\n\n## Structure\n\n## Runtime\n\n"
                         f"## Instructions\n\n## Plans\n")
        try:
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(path).get_uri(), None)
        except GLib.Error:
            traceback.print_exc()

    # -- switches ------------------------------------------------------------------------- #
    def _set_seg(self, group: dict, key) -> None:
        self._setting = True
        for k, s in group.items():
            s.set_active(k == key)
        self._setting = False

    def _layer_toggled(self, b, k) -> None:
        if getattr(self, "_setting", False):
            return
        self._set_seg(self.layer_segs, k)
        self.layer, self.parent = k, None
        self.layout["_layer"] = k
        _save_json(LAYOUT, self.layout)
        if k not in (ALL, SCREENS) and self.selected and self.selected in self.report.map.modules and \
                self.report.map.modules[self.selected].layer != k:
            self.selected = None
            self.fill_details()
        self.board._fitted = False
        self.draw_level()

    def _lines_toggled(self, b, k) -> None:
        if getattr(self, "_setting", False):
            return
        (self.lines.add if b.get_active() else self.lines.discard)(k)
        self.layout["_lines"] = sorted(self.lines)
        _save_json(LAYOUT, self.layout)
        self.draw_level()

    def _notes_toggled(self, b, k) -> None:
        if getattr(self, "_setting", False):
            return
        self._set_seg(self.note_segs, k)
        self.show_notes = k
        self.draw_level()

    def _key_card(self) -> Gtk.Widget:
        """What the colours, lines and marks mean: a small card, bottom left of the board."""
        card = vbox(5, "pm-legend")
        card.set_halign(Gtk.Align.START)
        card.set_valign(Gtk.Align.END)
        card.set_margin_start(10)
        card.set_margin_bottom(10)
        top = hbox(8)
        t = label("KEY", "pm-sec")
        t.set_hexpand(True)
        top.append(t)
        top.append(btn("×", "dash-icon graph-zoom-btn", on_click=self._toggle_key, tooltip="Hide the key (? shows it)"))
        card.append(top)

        def row(name, items):
            r = hbox(14)
            n = label(name, "hint")
            n.set_size_request(86, -1)
            r.append(n)
            for text, col in items:
                lb = label("", "hint")
                lb.set_markup(coloured(text, col) if col else esc(text))
                r.append(lb)
            card.append(r)

        row("Comments", (("┄ yours", YOU), ("┄ Claude’s", CLAUDE_C), ("○ open", None), ("◐ discussed", BLUE),
                         ("✓ done", GREEN), ("✗ not done", RED), ("◑ partly", AMBER)))
        row("On a box", (("◆ Claude worked here last", CLAUDE_C), ("◇ unfinished", AMBER),
                         ("● git: not committed", AMBER), ("\uf075 open comments", CORAL), ("\uf03e pictures", None)))
        self.key_lines = hbox(14)
        n = label("Lines (ALL)", "hint")
        n.set_size_request(86, -1)
        self.key_lines.append(n)
        for text, col in (("━ built in", GREEN), ("━ runs on", BLUE), ("┅ changes", AMBER), ("┈ applies to", CORAL),
                          ("─ needs", TEXT_DIM)):
            lb = label("", "hint")
            lb.set_markup(coloured(text, col))
            self.key_lines.append(lb)
        card.append(self.key_lines)
        card.set_visible(self.layout.get("_key", True))
        return card

    def _toggle_key(self) -> None:
        on = not self.key.get_visible()
        self.key.set_visible(on)
        GLib.timeout_add(60, lambda: self.board.fit() and False)
        self.layout["_key"] = on
        _save_json(LAYOUT, self.layout)

    def _thumbs_toggled(self, b) -> None:
        self.layout["_thumbs"] = b.get_active()
        _save_json(LAYOUT, self.layout)
        self.board.thumbs = b.get_active()
        self.board.queue_draw()

    def _learn_toggled(self, b) -> None:
        if getattr(self, "_setting", False):
            return
        self.board._fitted = False
        self.draw_level()

    def _side_toggled(self, b, k) -> None:
        if getattr(self, "_setting", False):
            return
        self._set_seg(self.side_segs, k)
        self.side_stack.set_visible_child_name(k)
        if k == "visuals":
            self.visuals.fill()
        if k == "details":
            self.discussing = None
            self._update_context()
        else:
            self.ask.focus_entry()

    def _project_picked(self, dd, _p) -> None:
        n = dd.get_selected()
        if getattr(self, "_listing", False) or n >= len(self.projects) or self.projects[n].id == self.pid:
            return
        self._switch(self.projects[n].id)
        if self.side_stack.get_visible_child_name() == "module":
            self.close_form()

    def _key(self, _c, kv, _code, state) -> bool:
        if state & Gdk.ModifierType.CONTROL_MASK:
            step = {Gdk.KEY_minus: -1, Gdk.KEY_KP_Subtract: -1, Gdk.KEY_equal: 1, Gdk.KEY_plus: 1,
                    Gdk.KEY_KP_Add: 1, Gdk.KEY_0: 0, Gdk.KEY_KP_0: 0}.get(kv)
            if step is not None:
                self.zoom_text(step)
                return True
        if self.viewer.key(kv, isinstance(self.get_focus(), (Gtk.Text, Gtk.TextView))):
            return True
        page = self.pages.get_visible_child_name()
        if page == "wizard":
            return self.wizard.key(kv == Gdk.KEY_Escape)
        if page != "board":
            return False
        alt = state & Gdk.ModifierType.ALT_MASK
        if alt and kv == Gdk.KEY_Left:
            return self.up()
        if kv == Gdk.KEY_Escape and self.side_stack.get_visible_child_name() == "module":
            self.close_form()
            return True
        if kv == Gdk.KEY_Escape and self.selected:
            self.picked(None)
            return True
        return False


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.win = None

    def do_command_line(self, cmdline):
        args = cmdline.get_arguments()[1:]
        if self.win is None:
            self.win = Projects(self)
            self.win.present()
        elif "--toggle" in args and self.win.is_active():
            self.win.close()
            self.win = None
        else:
            self.win.present()
        return 0


if __name__ == "__main__":
    App().run(sys.argv)
