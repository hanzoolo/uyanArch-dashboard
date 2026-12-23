"""UyanixFlow: adding an app, in steps over the whole window.

1 The app (an existing folder, or a new one) · 2 How to start (who builds the map, a template for a new app)
· 3 Modules (the form beside a live five-column preview). Nothing is made until "Create" at the end of
step 2; the work itself is projmap_edit.py's.
"""
from __future__ import annotations

import os
import traceback

from gi.repository import GLib, Gtk, Pango

import projmap_core as core
import projmap_edit as edit
import projmap_forms as forms
from gui import btn, hbox, vbox
from notegraph_view import SegToggle, label, segs

MODES = (("me", "I'll add the modules", "Next you type the parts of the app yourself."),
         ("claude", "Claude Code maps it", "A terminal opens. Claude reads the code, or asks about your idea if "
                                           "there is none yet, then writes the map."),
         ("both", "Me, then Claude", "You type what you have in mind, then press Hand to Claude. It keeps your "
                                     "words, fills in the rest and shows its plan first."))
STEPS = ("1  The app", "2  How to start", "3  Modules")


class Wizard(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.add_css_class("dash-page")
        self.add_css_class("pm-wizard")
        self.win = win
        self.step = 0

    # -- the frame ---------------------------------------------------------------------- #
    def start(self) -> None:
        self.new, self.folder, self.name = False, "", ""
        self.mode, self.claude_md, self.template = "both", True, "phone"
        self._show(1)
        self.win.show_page("wizard")

    def _show(self, step: int) -> None:
        self.step = step
        forms._clear(self)
        self.msg = None
        head = hbox(16, "dash-head")
        head.append(label("Add an app", "graph-title"))
        trail = hbox(14)
        trail.set_hexpand(True)
        for n, text in enumerate(STEPS, 1):
            lb = label(text, "pm-step")
            if n == step:
                lb.add_css_class("pm-on")
            trail.append(lb)
        head.append(trail)
        if step < 3:
            head.append(btn("Cancel", "dash-edit", on_click=self.cancel, tooltip="Back to the board (Esc)"))
        self.append(head)
        (self._step_app, self._step_how, self._step_modules)[step - 1]()

    def cancel(self) -> None:
        self.win.show_page("board")

    def _column(self) -> Gtk.Box:
        """The middle of the screen, for steps 1 and 2."""
        sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        col = vbox(16)
        col.set_halign(Gtk.Align.CENTER)
        col.set_size_request(720, -1)
        col.set_margin_top(12)
        sc.set_child(col)
        self.append(sc)
        return col

    def _cards(self, into, options, current: str, picked) -> None:
        """Big choices, one of them on."""
        row = hbox(12)
        row.set_homogeneous(True)
        cards = {}

        def choose(key):
            for k, c in cards.items():
                (c.add_css_class if k == key else c.remove_css_class)("pm-on")
            picked(key)

        for key, title, hint in options:
            text = vbox(6)
            text.append(label(title, "pm-big", wrap=True))
            h = label(hint, "hint", wrap=True)
            h.set_max_width_chars(24)
            text.append(h)
            text.set_valign(Gtk.Align.START)
            b = Gtk.Button(child=text)
            b.add_css_class("pm-choice")
            if key == current:
                b.add_css_class("pm-on")
            b.connect("clicked", lambda _b, k=key: choose(k))
            cards[key] = b
            row.append(b)
        into.append(row)
        self.cards = cards

    def _foot(self, into, back, go_text: str, go) -> None:
        self.msg = label("", "pm-bad", wrap=True)
        self.msg.set_visible(False)
        into.append(self.msg)
        row = hbox(10)
        row.set_halign(Gtk.Align.END)
        if back:
            row.append(btn("Back", "dash-edit", on_click=back))
        b = btn(go_text, "dash-edit", on_click=go)
        b.add_css_class("primary")
        row.append(b)
        into.append(row)

    def say(self, text: str) -> None:
        self.msg.set_text(text)
        self.msg.set_visible(bool(text))

    # -- 1: the app ----------------------------------------------------------------------- #
    def _step_app(self) -> None:
        col = self._column()
        col.append(label("Which app?", "pm-big"))
        self._cards(col, (("old", "An app I already have", "Pick its folder. No code is changed."),
                          ("new", "A new app", "Makes a folder in ~/development with a local git repo. Nothing on "
                                               "GitHub.")),
                    "new" if self.new else "old", self._source)
        self.folder_box = vbox(4)
        self.folder_box.append(label("FOLDER", "pm-sec"))
        row = hbox(8)
        self.folder_entry = Gtk.Entry(text=self.folder, placeholder_text="~/AndroidStudio/PROJECT/MyApp",
                                      hexpand=True)
        self.folder_entry.connect("activate", lambda *_: self._to_how())
        row.append(self.folder_entry)
        row.append(btn("Choose…", "dash-edit", on_click=self._choose, tooltip="Pick the folder"))
        self.folder_box.append(row)
        col.append(self.folder_box)
        nb = vbox(4)
        nb.append(label("NAME", "pm-sec"))
        self.name_entry = Gtk.Entry(text=self.name)
        self.name_entry.connect("activate", lambda *_: self._to_how())
        self.name_entry.connect("changed", lambda *_: (self.say(""), self._preview()))
        nb.append(self.name_entry)
        col.append(nb)
        self.where = label("", "hint", wrap=True)
        col.append(self.where)
        self._foot(col, None, "Next", self._to_how)
        self._source("new" if self.new else "old")

    def _source(self, key: str) -> None:
        self.new = key == "new"
        self.folder_box.set_visible(not self.new)
        self.name_entry.set_placeholder_text("Name of the new app" if self.new else
                                             "Optional: the folder's name is used")
        if self.msg:
            self.say("")
        self._preview()
        GLib.idle_add(lambda: (self.name_entry if self.new else self.folder_entry).grab_focus() and False)

    def _preview(self) -> None:
        name = self.name_entry.get_text().strip()
        where = edit.new_app_path(name) if name else os.path.join(edit.NEW_ROOT, "…")
        self.where.set_visible(self.new)
        self.where.set_text("Makes " + where.replace(os.path.expanduser("~"), "~"))

    def _choose(self) -> None:
        dialog = Gtk.FileDialog(title="The app's folder")

        def done(d, res):
            try:
                f = d.select_folder_finish(res)
            except GLib.Error:
                return                              # closed without choosing
            if f and f.get_path():
                self.folder_entry.set_text(f.get_path())
        dialog.select_folder(self.win, None, done)

    def _to_how(self) -> None:
        self.name, self.folder = self.name_entry.get_text(), self.folder_entry.get_text()
        try:
            edit.check_app(self.name, self.folder, self.new)
        except SystemExit as e:
            self.say(str(e))
            return
        self._show(2)

    # -- 2: how to start ------------------------------------------------------------------- #
    def _step_how(self) -> None:
        col = self._column()
        col.append(label("Who builds the map?", "pm-big"))
        self._cards(col, MODES, self.mode, lambda k: setattr(self, "mode", k))
        self.mode_cards = self.cards
        self.template_dd = None
        if self.new:
            col.append(label("Start from", "pm-big"))
            options = [(k, t, h) for k, (t, h, _rows) in edit.TEMPLATES.items()]
            options.append(("", "Empty", "A blank board"))
            self._cards(col, options, self.template, lambda k: setattr(self, "template", k))
            self.template_cards = self.cards
            col.append(label("A template adds example modules marked “Example:” for you to change.", "hint",
                             wrap=True))
        check = Gtk.CheckButton(label="Tell Claude Code about the board", active=self.claude_md)
        check.connect("toggled", lambda c: setattr(self, "claude_md", c.get_active()))
        col.append(check)
        col.append(label("Adds a short section to the app's CLAUDE.md, so Claude keeps the board up to date.",
                         "hint", wrap=True))
        self._foot(col, lambda: self._show(1), "Create", self._create)

    def _create(self) -> None:
        try:
            p = edit.add_app(self.name, self.folder, self.new, self.claude_md, self.template if self.new else "")
        except SystemExit as e:
            self.say(str(e))
            return
        except Exception as e:
            traceback.print_exc()
            self.say(f"Couldn't add it: {e}")
            return
        self.win.app_added(p, self.mode)
        if self.mode == "claude":
            self.win.show_page("board")
        else:
            self._show(3)

    # -- 3: modules --------------------------------------------------------------------------- #
    def _step_modules(self) -> None:
        body = hbox(16)
        body.set_vexpand(True)
        self.form = forms.ModuleForm(self.win, on_saved=self._saved, on_close=self._form_reset,
                                     on_delete=self._delete)
        self.form.set_size_request(400, -1)
        self.form.set_hexpand(False)
        body.append(self.form)
        sc = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.preview = hbox(12)
        self.preview.set_homogeneous(True)
        sc.set_child(self.preview)
        body.append(sc)
        self.append(body)
        foot = hbox(10)
        foot.set_halign(Gtk.Align.END)
        hint = "Claude keeps your words, fills in the rest and shows its plan before writing."
        both = self.win.waiting_for_claude()
        foot.append(label(hint if both else "Click a card to change or delete it.", "hint", wrap=True))
        foot.append(btn("Finish", "dash-edit", on_click=self.cancel, tooltip="To the board"))
        if both:
            b = btn("Hand to Claude", "dash-edit", on_click=self._hand)
            b.add_css_class("primary")
            foot.append(b)
        self.append(foot)
        self._form_reset()
        self.refresh()

    def _form_reset(self) -> None:
        self.form.build()

    def _hand(self) -> None:
        self.win.hand_to_claude()
        self.cancel()

    def _saved(self, mid: str, moved: dict, editing: bool) -> None:
        self.win.after_edit(mid, moved)
        self.refresh()
        if editing:
            self.form.build(layer=self.win.report.map.modules[mid].layer)

    def _delete(self, mid: str) -> None:
        self.win.delete_module(mid)
        self.form.build()
        self.refresh()

    def _edit(self, mid: str) -> None:
        self.form.build(mid=mid)

    def refresh(self) -> None:
        """The preview: a column per layer, a card per module (parts indented under theirs)."""
        if self.step != 3 or not self.win.report:
            return
        forms._clear(self.preview)
        m = self.win.report.map
        for layer in core.LAYERS:
            col = vbox(8)
            col.set_size_request(170, -1)
            head = label(core.LAYER_NAMES[layer].upper(), f"pm-col pm-col-{layer}",
                         ellipsize=Pango.EllipsizeMode.END)
            head.set_tooltip_text(core.LAYER_HINT[layer])
            col.append(head)

            def card(mod, depth):
                text = vbox(3)
                text.append(label(mod.name, "dash-reading", wrap=True))
                if mod.text and not depth:
                    t = label(mod.text, "hint", wrap=True)
                    t.set_lines(3)
                    t.set_ellipsize(Pango.EllipsizeMode.END)
                    text.append(t)
                for w in (text.get_first_child(), text.get_last_child()):
                    w.set_max_width_chars(20)
                b = Gtk.Button(child=text, tooltip_text=mod.text or mod.name)
                b.add_css_class("pm-choice")
                b.set_margin_start(14 * depth)
                b.connect("clicked", lambda _b, i=mod.id: self._edit(i))
                col.append(b)
                for c in mod.children:
                    card(c, depth + 1)

            for mod in m.layers[layer]:
                card(mod, 0)
            if not m.layers[layer]:
                col.append(label("Nothing yet", "hint"))
            self.preview.append(col)

    def key(self, kv_is_escape: bool) -> bool:
        if not kv_is_escape:
            return False
        self.cancel()
        return True
