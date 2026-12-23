"""UyanixFlow: VISUALS (the sidebar tab). A picture clicked here opens on its own screen (projmap_viewer.py).

* **VisualsPanel**: pictures of the selected module, in three tabs: NOW (screenshots of the app as it is, plus
  references and bug shots), PLANNED (mock-ups of a plan) and RULES (pictures marked where a rule applies; for
  an instruction, the screens of the modules it applies to). Add an image (file, paste, drag in), capture the
  phone's screen (adb), re-run the screenshot tests (projmap-capture) or ask Claude for a mock-up. A picture
  older than its module's last code change carries an amber "may be outdated" ribbon.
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
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402

import projmap_core as core  # noqa: E402
from gui import btn, hbox, vbox  # noqa: E402
from notegraph_view import SegToggle, hexrgb, label, segs  # noqa: E402
from stats_view import AMBER, BLUE, RED, TEXT_DIM  # noqa: E402

THUMB = 180                              # default picture width in the gallery, px (the SIZE slider)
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
        sizes = hbox(8)
        sizes.append(label("SIZE", "pm-sec"))
        self.size = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 110, 460, 10)
        self.size.set_draw_value(False)
        self.size.set_hexpand(True)
        self.size.set_value(win.layout.get("_thumb", THUMB))
        self.size.set_tooltip_text("How big the pictures are here")
        self.size.connect("value-changed", self._resized)
        sizes.append(self.size)
        self.append(sizes)
        self._size_id = 0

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

    def _resized(self, scale) -> None:
        self.win.layout["_thumb"] = int(scale.get_value())
        if not self._size_id:                # one rebuild per burst of drag events
            self._size_id = GLib.timeout_add(120, self._apply_size)

    def _apply_size(self) -> bool:
        self._size_id = 0
        self.win.save_layout()
        self.fill()
        return False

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
            fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, min_children_per_line=1,
                             max_children_per_line=8, column_spacing=10, row_spacing=12, valign=Gtk.Align.START)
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
            if self.win.report.visuals:
                more = b("Explain all with Claude", "Claude Code (in a terminal) writes a title, text and callouts "
                         "for every picture; yours stay", lambda: self.win.label_pictures(""), "dash-edit")
                more.set_halign(Gtk.Align.START)
                self.tools.append(more)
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
        if any(v.get("module", "") == t or str(v.get("module", "")).startswith(t + "/")
               for v in self.win.report.visuals):
            more = b("Explain these with Claude", "Claude Code (in a terminal) writes a title, text and callouts "
                     "for this module's pictures; yours stay", lambda: self.win.label_pictures(t), "dash-edit")
            more.set_halign(Gtk.Align.START)
            self.tools.append(more)

    def _card(self, r, v: dict, n: int, caption: str | None) -> Gtk.Widget:
        card = vbox(4, "pm-shot")
        over = Gtk.Overlay()
        pic = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
        w = int(self.size.get_value())
        pic.set_size_request(w, int(w * 1.45))
        tex = texture(v["path"], w, int(w * 1.45))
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
        over.set_tooltip_text("Open: see it large, with its explanation")
        card.append(over)
        mod = r.map.modules.get(v.get("module", ""))
        name = v.get("title") or v.get("state") or ""
        if mod and v.get("module") != self.target():
            name = f"{mod.name} · {name}"
        cap = label(caption or name, "dash-reading", wrap=True)
        cap.set_lines(2)
        cap.set_ellipsize(Pango.EllipsizeMode.END)
        cap.set_max_width_chars(18)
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
