"""UyanixFlow: VISUALS (the sidebar tab) and the picture viewer over the board.

* **VisualsPanel**: pictures of the selected module, in three tabs: NOW (screenshots of the app as it is, plus
  references and bug shots), PLANNED (mock-ups of a plan) and RULES (pictures marked where a rule applies; for
  an instruction, the screens of the modules it applies to). Add an image (file, paste, drag in), capture the
  phone's screen (adb), re-run the screenshot tests (projmap-capture) or ask Claude for a mock-up. A picture
  older than its module's last code change carries an amber "may be outdated" ribbon.
* **Viewer**: one picture big, over the board: scroll to zoom, drag to move, ‹ › between pictures, COMPARE
  (now against its mock-up, or before against after) with a slider, and PIN: click a spot to pin a comment
  there. Pins show as numbered dots, coral for yours, blue for Claude's.

Images are drawn through GdkPixbuf scaled once and cached (a phone screenshot is ~10 MB unscaled).
"""
from __future__ import annotations

import os
import tempfile
import traceback
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
import cairo  # noqa: E402
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402

import projmap_core as core  # noqa: E402
from gui import btn, hbox, vbox  # noqa: E402
from notegraph_view import SegToggle, hexrgb, label, segs  # noqa: E402
from stats_view import AMBER, BLUE, CORAL, FONT, GREEN, RED, TEXT, TEXT_DIM, _rounded, _text  # noqa: E402

THUMB_W, THUMB_H = 190, 300
TABS = (("now", "NOW", "How it looks now: screenshots (tests, phone), references and bug shots"),
        ("planned", "PLANNED", "Mock-ups of what a plan or comment would change"),
        ("rules", "RULES", "Pictures marked where a rule applies; for a rule, the screens it applies to"))
SOURCE_NAMES = {"test": "screenshot test", "phone": "phone", "you": "added by you", "claude": "Claude"}
_CACHE: dict = {}                      # (path, mtime, w, h) -> Pixbuf


def pixbuf(path: str, w: int, h: int) -> GdkPixbuf.Pixbuf | None:
    """The image scaled to fit w×h (aspect kept), cached until the file changes."""
    try:
        key = (path, os.path.getmtime(path), w, h)
    except OSError:
        return None
    pb = _CACHE.get(key)
    if pb is None:
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, w, h, True)
        except GLib.Error:
            return None
        if len(_CACHE) > 120:
            _CACHE.clear()
        _CACHE[key] = pb
    return pb


def texture(path: str, w: int, h: int):
    pb = pixbuf(path, w, h)
    return Gdk.Texture.new_for_pixbuf(pb) if pb else None


def ago(iso: str) -> str:
    return core.when(iso) or ""


def counterpart(r: core.Report, v: dict) -> dict | None:
    """What a picture is compared against: its recorded 'before', else for a mock-up the newest NOW picture
    of the same module, else for a NOW picture the newest mock-up of it."""
    by_id = {x["id"]: x for x in r.visuals}
    if v.get("before") in by_id:
        return by_id[v["before"]]
    after = next((x for x in r.visuals if x.get("before") == v["id"]), None)
    if after:
        return after
    want = {"planned": "now", "now": "planned", "bug": "now"}.get(v.get("kind"))
    same = [x for x in r.visuals if x.get("module") == v.get("module") and x.get("kind") == want]
    return max(same, key=lambda x: x.get("created", "")) if same else None


def pins_of(r: core.Report, vid: str) -> list:
    return [c for c in r.comments if (c.get("pin") or {}).get("visual") == vid]


# -- the sidebar tab ----------------------------------------------------------------------- #
class VisualsPanel(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.win = win
        self.tab = "now"
        self.shown: list = []            # the pictures in the gallery, in order
        self._setting = False
        self.tab_segs = {k: SegToggle(t, tip, lambda b, k=k: self._tab_toggled(b, k)) for k, t, tip in TABS}
        top = hbox(8)
        top.append(segs(*self.tab_segs.values()))
        self.about = label("", "hint", ellipsize=Pango.EllipsizeMode.END)
        self.about.set_hexpand(True)
        top.append(self.about)
        self.append(top)

        self.tools = vbox(8, "pm-group")    # add pictures (one row), and the tab's own action (another)
        self.append(self.tools)
        self.status = label("", "hint", wrap=True)
        self.status.set_visible(False)
        self.append(self.status)

        self.gallery = vbox(14)          # sections: current, before & references, bug shots
        sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sc.set_overlay_scrolling(False)
        sc.set_child(self.gallery)
        self.append(sc)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._dropped)
        self.add_controller(drop)
        self._set_tab("now")

    # -- what is shown ------------------------------------------------------------------ #
    def _set_tab(self, k: str) -> None:
        self._setting = True
        for key, sg in self.tab_segs.items():
            sg.set_active(key == k)
        self._setting = False
        self.tab = k

    def _tab_toggled(self, b, k) -> None:
        if self._setting:
            return
        self._set_tab(k)
        self.fill()

    def target(self) -> str:
        return self.win._target()

    def fill(self) -> None:
        r = self.win.report
        for box in (self.gallery, self.tools):
            c = box.get_first_child()
            while c:
                n = c.get_next_sibling()
                box.remove(c)
                c = n
        if not r:
            return
        t = self.target()
        mod = r.map.modules.get(t)
        self.about.set_text("the whole project" if not mod else mod.name)
        self.shown, captions = [], {}
        if t == core.PROJECT:
            self.shown = sorted([v for v in r.visuals if v.get("kind") in core.VISUAL_TABS[self.tab]],
                                key=lambda v: v.get("created", ""), reverse=True)
        elif self.tab == "rules" and mod and mod.layer == "instructions":
            for tm in core.targets(r.map, mod):          # the screens this rule applies to
                for v in r.visuals_for(tm.id, "now"):
                    self.shown.append(v)
                    captions[v["id"]] = f"{mod.name} applies here"
            self.shown += r.visuals_for(t, "rules")
        else:
            self.shown = r.visuals_for(t, self.tab)
        for key, sg in self.tab_segs.items():         # how many pictures each tab holds
            n = len(r.visuals_for(t, key)) if t != core.PROJECT else \
                sum(1 for v in r.visuals if v.get("kind") in core.VISUAL_TABS[key])
            sg.text.set_text(f"{dict((k, tt) for k, tt, _ in TABS)[key]}  {n}" if n else
                             dict((k, tt) for k, tt, _ in TABS)[key])
        self._tools(t, mod)
        groups = [("Current", [v for v in self.shown if v.get("kind") not in ("reference", "bug")]),
                  ("Before & references", [v for v in self.shown if v.get("kind") == "reference"]),
                  ("Bug shots", [v for v in self.shown if v.get("kind") == "bug"])]
        self.shown = [v for _n, vs in groups for v in vs]          # the viewer's ‹ › follow this order
        n = 0
        for name, vs in groups:
            if not vs:
                continue
            sec = vbox(8)
            if len([g for g in groups if g[1]]) > 1:
                sec.append(label(f"{name.upper()}  ({len(vs)})", "pm-sec"))
            fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, min_children_per_line=2,
                             max_children_per_line=2, column_spacing=10, row_spacing=12, valign=Gtk.Align.START)
            for v in vs:
                fb.append(self._card(r, v, n, captions.get(v["id"])))
                n += 1
            c = fb.get_first_child()
            while c:
                c.set_focusable(False)
                c = c.get_next_sibling()
            sec.append(fb)
            self.gallery.append(sec)
        if not self.shown:
            hint = {"now": "No pictures of this yet. Add a screenshot, paste one, drag an image here, capture your "
                           "phone's screen, or re-run the screenshot tests.",
                    "planned": "No mock-ups yet. “Mock-up with Claude” draws one from this module's plans and "
                               "comments; or add your own sketch.",
                    "rules": "No rule pictures. Select a rule (INSTRUCTIONS) to see the screens it applies to, or add "
                             "a screenshot marked where a rule matters."}[self.tab]
            self.gallery.append(label(hint, "hint", wrap=True))

    def _tools(self, t: str, mod) -> None:
        def b(text, tip, fn, css="graph-chip"):
            return btn(text, css, on_click=fn, tooltip=tip)

        if t == core.PROJECT:
            row = hbox(8)
            lb = label("Every picture in the project. Select a module to add one.", "hint", wrap=True)
            lb.set_hexpand(True)
            row.append(lb)
            row.append(b("↻  Re-capture all", "Run this project's screenshot tests (.projmap/capture/) and update "
                         "every NOW picture", lambda: self.win.capture(None), "dash-edit"))
            self.tools.append(row)
            return
        add = hbox(6)
        add.append(label("ADD", "pm-sec"))
        add.append(b("Image…", "Pick an image file (PNG, JPG, WebP, SVG); or drag files onto this tab", self._pick))
        add.append(b("Paste", "Paste an image from the clipboard (e.g. a screenshot you just took)", self._paste))
        if self.tab != "planned":
            add.append(b("From phone", "Capture the phone's screen now (USB debugging on, the app open on the "
                         "right screen)", self._phone))
        if self.tab == "now":
            sp = Gtk.Box(hexpand=True)
            add.append(sp)
            add.append(label("as", "hint"))
            self.kind_dd = Gtk.DropDown.new_from_strings(["Now", "Reference", "Bug"])
            self.kind_dd.set_tooltip_text("What an added picture is: how it looks now, a reference (a design you "
                                          "like), or a bug shot")
            add.append(self.kind_dd)
        self.tools.append(add)
        act = hbox(8)
        tip = {"now": "Screenshots come from the project's screenshot tests, your phone, or files.",
               "planned": "Mock-ups show a plan or comment before it is built.",
               "rules": "Select a rule (INSTRUCTIONS) to see the screens it applies to."}[self.tab]
        lb = label(tip, "hint", wrap=True)
        lb.set_hexpand(True)
        act.append(lb)
        if self.tab == "now":
            act.append(b("↻  Re-capture", "Re-run this module's screenshot tests", lambda: self.win.capture(t),
                         "dash-edit"))
        elif self.tab == "planned":
            act.append(b("Mock-up with Claude", "Claude Code (in a terminal) draws a mock-up of this module's plans "
                         "and open comments as an SVG, next to the NOW picture", lambda: self.win.mockup(t),
                         "dash-edit"))
        self.tools.append(act)

    def _card(self, r, v: dict, n: int, caption: str | None) -> Gtk.Widget:
        card = vbox(4, "pm-shot")
        over = Gtk.Overlay()
        pic = Gtk.Picture()
        pic.set_content_fit(Gtk.ContentFit.CONTAIN)
        pic.set_size_request(-1, 260)
        tex = texture(v["path"], THUMB_W * 2, THUMB_H * 2)
        if tex:
            pic.set_paintable(tex)
        over.set_child(pic)
        tags = []
        if core.is_stale(r.project, r.map, v):
            tags.append(("may be outdated", AMBER))
        if v.get("kind") == "planned":
            tags.append(("MOCK-UP", BLUE))
        if v.get("kind") == "bug":
            tags.append(("BUG", RED))
        if v.get("kind") == "reference" and v.get("comment"):
            tags.append(("BEFORE", TEXT_DIM))
        if tags:
            t = label("", "pm-ribbon")
            t.set_markup("  ".join(f"<span foreground='{hexrgb(c)}'><b>{GLib.markup_escape_text(s)}</b></span>"
                                   for s, c in tags))
            t.set_halign(Gtk.Align.START)
            t.set_valign(Gtk.Align.START)
            over.add_overlay(t)
        pins = pins_of(r, v["id"])
        if pins:
            p = label(f"● {len(pins)}", "pm-ribbon")
            p.set_halign(Gtk.Align.END)
            p.set_valign(Gtk.Align.START)
            p.set_tooltip_text(f"{len(pins)} comment(s) pinned on this picture")
            over.add_overlay(p)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a, n=n: self.win.view(self.shown, n))
        over.add_controller(click)
        over.set_cursor_from_name("pointer")
        over.set_tooltip_text("Open big: zoom, compare, pin comments")
        card.append(over)
        mod = r.map.modules.get(v.get("module", ""))
        name = v.get("state") or ""
        if mod and v.get("module") != self.target():
            name = f"{mod.name} · {name}"
        cap = label(caption or name, "dash-reading", wrap=True)
        cap.set_lines(2)
        cap.set_ellipsize(Pango.EllipsizeMode.END)
        cap.set_tooltip_text(caption or name)
        card.append(cap)
        card.append(label(f"{SOURCE_NAMES.get(v.get('source'), v.get('source', ''))} · {ago(v.get('created', ''))}",
                          "hint", ellipsize=Pango.EllipsizeMode.END))
        return card

    def kind(self) -> str:
        if self.tab == "planned":
            return "planned"
        if self.tab == "rules":
            return "rule"
        dd = getattr(self, "kind_dd", None)
        return ("now", "reference", "bug")[dd.get_selected()] if dd else "now"

    def say(self, text: str, error: bool = False) -> None:
        self.status.set_visible(bool(text))
        self.status.set_markup(f"<span foreground='{hexrgb(RED if error else TEXT_DIM)}'>"
                               f"{GLib.markup_escape_text(text)}</span>")

    # -- adding ---------------------------------------------------------------------- #
    def add_file(self, path: str, source: str = "you", state: str = "") -> None:
        r = self.win.report
        t = self.target()
        if t == core.PROJECT:
            self.say("Select a module first: a picture belongs to a module.", True)
            return
        try:
            core.add_visual(r.project, t, path, self.kind(), state or os.path.splitext(os.path.basename(path))[0],
                            source, replace=source != "you")
            self.say("")
        except SystemExit as e:
            self.say(str(e), True)
            return
        self.win.load()

    def _pick(self) -> None:
        dlg = Gtk.FileDialog(title="Add a picture")
        f = Gtk.FileFilter()
        f.set_name("Images")
        for ext in core.IMAGE_EXT:
            f.add_suffix(ext.lstrip("."))
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(f)
        dlg.set_filters(store)

        def done(d, res):
            try:
                fl = d.open_finish(res)
            except GLib.Error:
                return                   # cancelled
            if fl and fl.get_path():
                self.add_file(fl.get_path())
        dlg.open(self.win, None, done)

    def _paste(self) -> None:
        cb = self.get_clipboard()

        def done(c, res):
            try:
                tex = c.read_texture_finish(res)
            except GLib.Error:
                tex = None
            if not tex:
                self.say("There is no image on the clipboard.", True)
                return
            path = os.path.join(tempfile.gettempdir(), f"projmap-paste-{os.getpid()}.png")
            tex.save_to_png(path)
            self.add_file(path, state="pasted " + datetime.now().strftime("%-I:%M %p"))
            try:
                os.unlink(path)
            except OSError:
                pass
        cb.read_texture_async(None, done)

    def _dropped(self, _t, value, _x, _y) -> bool:
        files = value.get_files() if value else []
        added = False
        for f in files:
            p = f.get_path()
            if p and os.path.splitext(p)[1].lower() in core.IMAGE_EXT:
                self.add_file(p)
                added = True
        if not added:
            self.say("Drop image files (PNG, JPG, WebP, SVG).", True)
        return added

    def _phone(self) -> None:
        """adb exec-out screencap -p: the phone's screen as a PNG, straight over USB."""
        self.say("Capturing the phone's screen…")
        path = os.path.join(tempfile.gettempdir(), f"projmap-phone-{os.getpid()}.png")
        try:
            proc = Gio.Subprocess.new(["sh", "-c", 'adb get-state >/dev/null 2>&1 || exit 3; '
                                                    'adb exec-out screencap -p > "$1"', "sh", path],
                                      Gio.SubprocessFlags.STDERR_PIPE)
        except GLib.Error as e:
            self.say(f"Couldn't run adb: {e.message}", True)
            return

        def done(p, res):
            try:
                p.wait_finish(res)
            except GLib.Error:
                pass
            if p.get_exit_status() == 3:
                self.say("No phone found. Plug it in with USB debugging on (adb devices should list it).", True)
            elif p.get_exit_status() != 0 or not os.path.exists(path) or os.path.getsize(path) == 0:
                self.say("The capture failed. Is the phone unlocked?", True)
            else:
                self.add_file(path, "phone", "phone " + datetime.now().strftime("%b %-d %-I:%M %p"))
            try:
                os.unlink(path)
            except OSError:
                pass
        proc.wait_async(None, done)


# -- the viewer ---------------------------------------------------------------------------- #
class Viewer(Gtk.Box):
    """Over the board while open. ``open(list, index)``; Esc or × closes it."""

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("pm-viewer")
        self.win = win
        self.items: list = []
        self.index = 0
        self.compare = False
        self.pin_mode = False
        self.split = 0.5
        self.zoom, self.pan = 1.0, [0.0, 0.0]
        self._img_rect = (0, 0, 1, 1)
        self._pending = None             # (x, y) of a pin being written
        self._drag = None

        bar = hbox(8)
        self.title = label("", "dash-reading", ellipsize=Pango.EllipsizeMode.END)
        self.title.set_hexpand(True)
        bar.append(btn("‹", "dash-icon graph-zoom-btn", on_click=lambda: self.step(-1), tooltip="Previous picture (←)"))
        bar.append(btn("›", "dash-icon graph-zoom-btn", on_click=lambda: self.step(1), tooltip="Next picture (→)"))
        bar.append(self.title)
        self.cmp_seg = SegToggle("COMPARE", "Side by side with a slider: now against its mock-up, or before against "
                                 "after", lambda b: self._toggle_compare(b))
        self.pin_seg = SegToggle("PIN", "Click a spot on the picture to pin a comment there",
                                 lambda b: self._toggle_pin(b))
        bar.append(segs(self.cmp_seg, self.pin_seg))
        bar.append(btn("Remove", "graph-chip", on_click=self._remove_ask, tooltip="Delete this picture"))
        bar.append(btn("×", "dash-icon graph-zoom-btn", on_click=self.close, tooltip="Close (Esc)"))
        self.append(bar)

        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self.area.set_draw_func(lambda _a, cr, w, h: self._draw(cr, w, h))
        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", lambda *_: setattr(self, "_drag", None))
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._scroll)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        for c in (click, drag, scroll, motion):
            self.area.add_controller(c)
        self.area.set_has_tooltip(True)
        self.area.connect("query-tooltip", self._tooltip)
        self.append(self.area)

        self.foot = hbox(8)              # the picture's facts, or the pin form
        self.append(self.foot)
        self.set_visible(False)

    # -- showing ------------------------------------------------------------------------ #
    @property
    def v(self) -> dict | None:
        return self.items[self.index] if self.items else None

    def open(self, items: list, index: int) -> None:
        self.items, self.index = list(items), max(0, min(index, len(items) - 1))
        self._reset()
        self.set_visible(True)
        self.area.grab_focus()

    def refresh(self) -> None:
        """After a reload: keep the same picture if it still exists."""
        if not self.get_visible() or not self.v:
            return
        by_id = {x["id"]: x for x in self.win.report.visuals}
        self.items = [by_id[x["id"]] for x in self.items if x["id"] in by_id]
        if not self.items:
            self.close()
            return
        self.index = min(self.index, len(self.items) - 1)
        self._fill_foot()
        self.area.queue_draw()

    def close(self) -> None:
        self.set_visible(False)
        self._pending = None

    def step(self, d: int) -> None:
        if self.items:
            self.index = (self.index + d) % len(self.items)
            self._reset()

    def _reset(self) -> None:
        self.zoom, self.pan, self.split = 1.0, [0.0, 0.0], 0.5
        self._pending = None
        other = counterpart(self.win.report, self.v) if self.v else None
        self.cmp_seg.set_sensitive(bool(other))
        if not other and self.compare:
            self.compare = False
            self.cmp_seg.set_active(False)
        v = self.v
        if v:
            r = self.win.report
            mod = r.map.modules.get(v.get("module", ""))
            self.title.set_text(f"{mod.name if mod else v.get('module')} · {v.get('state', '')}"
                                f"   ({self.index + 1} of {len(self.items)})")
        self._fill_foot()
        self.area.queue_draw()

    def _clear_foot(self) -> None:
        c = self.foot.get_first_child()
        while c:
            n = c.get_next_sibling()
            self.foot.remove(c)
            c = n

    def _fill_foot(self) -> None:
        self._clear_foot()
        v = self.v
        if not v:
            return
        r = self.win.report
        if self._pending:
            self._pin_form()
            return
        facts = [core.VISUAL_NAMES.get(v.get("kind"), v.get("kind", "")),
                 SOURCE_NAMES.get(v.get("source"), v.get("source", "")), ago(v.get("created", ""))]
        if v.get("commit"):
            facts.append(f"commit {v['commit']}")
        if core.is_stale(r.project, r.map, v):
            facts.append("may be outdated: its code changed after this was taken")
        if self.compare:
            o = counterpart(r, v)
            if o:
                facts.append(f"left: this · right: {core.VISUAL_NAMES.get(o.get('kind'), '')} {o.get('state', '')}")
        lb = label("  ·  ".join(x for x in facts if x), "hint", ellipsize=Pango.EllipsizeMode.END)
        lb.set_hexpand(True)
        self.foot.append(lb)
        if v.get("note"):
            self.foot.append(label(v["note"], "hint", ellipsize=Pango.EllipsizeMode.END))
        if self.pin_mode:
            self.foot.append(label("Click a spot to pin a comment there", "hint"))

    def _pin_form(self) -> None:
        dd = Gtk.DropDown.new_from_strings([core.TYPE_NAMES[t] for t in core.COMMENT_TYPES])
        dd.set_selected(core.COMMENT_TYPES.index("change"))
        self.foot.append(dd)
        entry = Gtk.Entry(hexpand=True, placeholder_text="What about this spot? Enter pins it")
        self.foot.append(entry)

        def save(*_a):
            text = entry.get_text().strip()
            if not text:
                return
            x, y = self._pending
            v = self.v
            try:
                c = core.add_comment(self.win.report.project, v["module"], core.COMMENT_TYPES[dd.get_selected()],
                                     text, "you", pin={"visual": v["id"], "x": x, "y": y})
            except SystemExit as e:
                print(e)
                return
            self._pending = None
            self.win.load()
            self.win.show_comment(c["id"], switch=False)
            self._fill_foot()

        entry.connect("activate", save)
        b = btn("Pin it", "dash-edit", on_click=save)
        b.add_css_class("primary")
        self.foot.append(b)
        self.foot.append(btn("Cancel", "graph-chip", on_click=self._cancel_pin))
        entry.grab_focus()

    def _cancel_pin(self) -> None:
        self._pending = None
        self._fill_foot()
        self.area.queue_draw()

    def _toggle_compare(self, b) -> None:
        self.compare = b.get_active()
        self._fill_foot()
        self.area.queue_draw()

    def _toggle_pin(self, b) -> None:
        self.pin_mode = b.get_active()
        self._pending = None
        self._fill_foot()
        self.area.set_cursor_from_name("crosshair" if self.pin_mode else None)

    def _remove_ask(self) -> None:
        self._clear_foot()
        self.foot.append(label("Delete this picture from the project?", "dash-reading"))
        yes = btn("Delete", "dash-edit", on_click=self._remove)
        yes.add_css_class("primary")
        self.foot.append(yes)
        self.foot.append(btn("Keep", "graph-chip", on_click=self._fill_foot))
        yes.grab_focus()

    def _remove(self) -> None:
        v = self.v
        if v:
            core.remove_visual(self.win.report.project, v["id"])
            self.items.pop(self.index)
            self.win.load()
            if not self.items:
                self.close()
            else:
                self.index %= len(self.items)
                self._reset()

    # -- drawing -------------------------------------------------------------------------- #
    def _fit(self, pb, w, h):
        k = min(w / pb.get_width(), h / pb.get_height()) * self.zoom
        iw, ih = pb.get_width() * k, pb.get_height() * k
        return (w - iw) / 2 + self.pan[0], (h - ih) / 2 + self.pan[1], iw, ih

    def _draw(self, cr, w, h) -> None:
        try:
            self._paint(cr, w, h)
        except Exception:
            traceback.print_exc()

    def _paint(self, cr, w, h) -> None:
        cr.set_source_rgba(0, 0, 0, 0.35)
        cr.paint()
        v = self.v
        if not v:
            return
        sf = self.get_scale_factor()
        big = int(max(w, h) * sf * max(1.0, self.zoom))
        pb = pixbuf(v["path"], min(big, 3000), min(big, 3000))
        if not pb:
            _text(cr, "Can't open this image", w / 2, h / 2, 14, RED, "center")
            return
        x, y, iw, ih = self._fit(pb, w, h)
        self._img_rect = (x, y, iw, ih)
        other = counterpart(self.win.report, v) if self.compare else None
        self._blit(cr, pb, x, y, iw, ih, None)
        if other:
            opb = pixbuf(other["path"], min(big, 3000), min(big, 3000))
            if opb:
                sx = x + iw * self.split
                self._blit(cr, opb, x, y, iw, ih, (sx, y, x + iw - sx, ih))
                cr.set_source_rgb(*TEXT[:3])
                cr.set_line_width(2)
                cr.move_to(sx, y)
                cr.line_to(sx, y + ih)
                cr.stroke()
                cr.arc(sx, y + ih / 2, 9, 0, 6.2832)
                cr.fill()
                _text(cr, "THIS", x + 8, y + 18, 11, TEXT, bold=True)
                _text(cr, core.VISUAL_NAMES.get(other.get("kind"), "").upper(), x + iw - 8, y + 18, 11, BLUE,
                      "right", bold=True)
        # pins
        for n, c in enumerate(pins_of(self.win.report, v["id"]), 1):
            px, py = x + c["pin"]["x"] * iw, y + c["pin"]["y"] * ih
            col = CORAL if c.get("author") == "you" else BLUE
            done = c.get("status") in ("done", "not_done")
            cr.arc(px, py, 11, 0, 6.2832)
            cr.set_source_rgba(*col[:3], 0.45 if done else 0.95)
            cr.fill_preserve()
            cr.set_source_rgb(0.08, 0.08, 0.08)
            cr.set_line_width(1.5)
            cr.stroke()
            _text(cr, str(n), px, py + 4, 11, (0.08, 0.08, 0.08), "center", bold=True)
        if self._pending:
            px, py = x + self._pending[0] * iw, y + self._pending[1] * ih
            cr.set_source_rgba(*CORAL[:3], 0.95)
            cr.set_line_width(2)
            cr.set_dash([4, 3])
            cr.arc(px, py, 12, 0, 6.2832)
            cr.stroke()
            cr.set_dash([])

    @staticmethod
    def _blit(cr, pb, x, y, iw, ih, clip) -> None:
        cr.save()
        if clip:
            cr.rectangle(*clip)
            cr.clip()
        cr.translate(x, y)
        cr.scale(iw / pb.get_width(), ih / pb.get_height())
        Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_GOOD)
        cr.paint()
        cr.restore()

    # -- input ----------------------------------------------------------------------------- #
    def _frac(self, ex, ey):
        x, y, iw, ih = self._img_rect
        if iw <= 0 or ih <= 0 or not (x <= ex <= x + iw and y <= ey <= y + ih):
            return None
        return (ex - x) / iw, (ey - y) / ih

    def _pin_at(self, ex, ey):
        x, y, iw, ih = self._img_rect
        for c in pins_of(self.win.report, self.v["id"]) if self.v else []:
            if (x + c["pin"]["x"] * iw - ex) ** 2 + (y + c["pin"]["y"] * ih - ey) ** 2 < 14 ** 2:
                return c
        return None

    def _clicked(self, _g, n, ex, ey) -> None:
        if self._moved:
            return
        c = self._pin_at(ex, ey)
        if c:                            # a pin: its comment, in DETAILS
            self.win.show_comment(c["id"])
            return
        if self.pin_mode:
            f = self._frac(ex, ey)
            if f:
                self._pending = f
                self._fill_foot()
                self.area.queue_draw()

    def _drag_begin(self, _g, x, y) -> None:
        self._moved = False
        sx = self._img_rect[0] + self._img_rect[2] * self.split
        if self.compare and abs(x - sx) < 18:
            self._drag = ("split",)
        else:
            self._drag = ("pan", *self.pan)

    def _drag_update(self, _g, dx, dy) -> None:
        if not self._drag:
            return
        if abs(dx) + abs(dy) > 3:
            self._moved = True
        if self._drag[0] == "split":
            ok, sx, _sy = _g.get_start_point()
            x, _y, iw, _ih = self._img_rect
            self.split = max(0.0, min(1.0, (sx + dx - x) / max(iw, 1)))
        elif self.zoom > 1.0:
            self.pan = [self._drag[1] + dx, self._drag[2] + dy]
        self.area.queue_draw()

    _moved = False

    def _scroll(self, _c, _dx, dy) -> bool:
        self.zoom = max(1.0, min(6.0, self.zoom * (1 / 1.15 if dy > 0 else 1.15)))
        if self.zoom == 1.0:
            self.pan = [0.0, 0.0]
        self.area.queue_draw()
        return True

    def _motion(self, _c, x, y) -> None:
        self.area.set_cursor_from_name("pointer" if self._pin_at(x, y) else
                                       "crosshair" if self.pin_mode else "grab" if self.zoom > 1 else None)

    def _tooltip(self, _w, x, y, _kbd, tip) -> bool:
        c = self._pin_at(x, y)
        if not c:
            return False
        who = "You" if c.get("author") == "you" else "Claude"
        tip.set_text(f"{who} · {core.TYPE_NAMES.get(c['type'], c['type'])} · "
                     f"{core.STATE_NAMES.get(c.get('status'), '')}\n{c['text']}")
        return True

    def key(self, kv) -> bool:
        if not self.get_visible():
            return False
        if kv == Gdk.KEY_Escape:
            if self._pending:
                self._cancel_pin()
            else:
                self.close()
            return True
        if kv in (Gdk.KEY_Left, Gdk.KEY_Right) and not self._pending:
            self.step(-1 if kv == Gdk.KEY_Left else 1)
            return True
        return False
