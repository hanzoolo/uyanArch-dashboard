"""UyanixFlow: the sidebar forms for adding an app and for adding or editing a module by hand.

They are their own stack pages, so a reload of the board (Claude writing .projmap/ files) never wipes what
is being typed. The data work is projmap_edit.py's; its SystemExit messages show under the buttons.
"""
from __future__ import annotations

import os
import traceback

from gi.repository import Gio, GLib, Gtk, Pango

import projmap_core as core
import projmap_edit as edit
from gui import btn, hbox, vbox
from notegraph_view import SegToggle, label, segs

MODES = (("me", "I'll add the modules", "A form opens here: type the parts of the app yourself."),
         ("claude", "Claude Code maps it", "A terminal opens. Claude reads the code, or asks about your idea if "
                                           "there is none yet, then writes the map."),
         ("both", "Me, then Claude", "You type what you have in mind, then press Hand to Claude. It keeps your "
                                     "words, fills in the rest and shows its plan first."))


def _clear(box) -> None:
    c = box.get_first_child()
    while c:
        n = c.get_next_sibling()
        box.remove(c)
        c = n


class _Form(Gtk.ScrolledWindow):
    def __init__(self, win):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.set_overlay_scrolling(False)
        self.win = win
        self.box = vbox(12)
        self.set_child(self.box)
        self.msg = None

    def say(self, text: str, bad: bool = False) -> None:
        if self.msg is None:
            return
        self.msg.set_text(text)
        self.msg.set_visible(bool(text))
        self.msg.remove_css_class("pm-bad" if not bad else "hint")
        self.msg.add_css_class("pm-bad" if bad else "hint")

    def _head(self, crumb: str, title: str) -> None:
        h = vbox(6)
        h.append(label(crumb, "pm-crumb"))
        h.append(label(title, "graph-title", wrap=True))
        self.box.append(h)

    def _field(self, into, name: str, widget, hint: str = "") -> Gtk.Box:
        f = vbox(4)
        f.append(label(name, "pm-sec"))
        f.append(widget)
        if hint:
            f.append(label(hint, "hint", wrap=True))
        into.append(f)
        return f

    def _entry(self, value: str = "", placeholder: str = "", on_enter=None) -> Gtk.Entry:
        e = Gtk.Entry(text=value, placeholder_text=placeholder, hexpand=True)
        if on_enter:
            e.connect("activate", lambda *_: on_enter())
        return e

    def _message(self) -> None:
        self.msg = label("", "hint", wrap=True)
        self.msg.set_visible(False)
        self.box.append(self.msg)


class AddAppForm(_Form):
    def build(self) -> None:
        _clear(self.box)
        self._head("UYANIXFLOW", "Add an app")
        self.new = False
        self.src = {False: SegToggle("EXISTING FOLDER", "An app you already have", lambda b: self._source(False)),
                    True: SegToggle("NEW APP", "An app you haven't started: makes its folder",
                                    lambda b: self._source(True))}
        self.box.append(segs(*self.src.values()))

        row = hbox(6)
        self.folder = self._entry(placeholder="~/AndroidStudio/PROJECT/MyApp", on_enter=self._add)
        row.append(self.folder)
        row.append(btn("Choose…", "dash-edit", on_click=self._choose, tooltip="Pick the folder"))
        self.folder_field = self._field(self.box, "FOLDER", row)
        self.name = self._entry(on_enter=self._add)
        self.name.connect("changed", lambda *_: self._preview())
        self._field(self.box, "NAME", self.name)
        self.where = label("", "hint", wrap=True)
        self.box.append(self.where)

        modes = vbox(8, "pm-group")
        modes.append(label("WHO BUILDS THE MAP", "pm-sec"))
        self.modes = {}
        first = None
        for key, title, hint in MODES:
            c = Gtk.CheckButton(label=title)
            if first:
                c.set_group(first)
            first = first or c
            self.modes[key] = c
            modes.append(c)
            h = label(hint, "hint", wrap=True)
            h.set_margin_start(28)
            modes.append(h)
        self.modes["both"].set_active(True)
        self.box.append(modes)

        self.claude_md = Gtk.CheckButton(label="Tell Claude Code about the board", active=True)
        self.box.append(self.claude_md)
        self.box.append(label("Adds a short section to the app's CLAUDE.md, so Claude keeps the board up to date.",
                              "hint", wrap=True))
        acts = hbox(8)
        acts.set_halign(Gtk.Align.END)
        acts.append(btn("Cancel", "graph-chip", on_click=self.win.close_form))
        go = btn("Add app", "dash-edit", on_click=self._add)
        go.add_css_class("primary")
        acts.append(go)
        self.box.append(acts)
        self._message()
        self._source(False)

    def _source(self, new: bool) -> None:
        self.new = new
        for k, s in self.src.items():
            s.set_active(k == new)
        self.folder_field.set_visible(not new)
        self.name.set_placeholder_text("Name of the new app" if new else "Optional: the folder's name is used")
        self.say("")
        self._preview()
        if new:
            self.name.grab_focus()
        else:
            self.folder.grab_focus()

    def _preview(self) -> None:
        name = self.name.get_text().strip()
        self.where.set_visible(self.new)
        where = edit.new_app_path(name) if name else os.path.join(edit.NEW_ROOT, "…")
        self.where.set_text(f"Makes {where.replace(os.path.expanduser('~'), '~')} (a local git repo, nothing on "
                            "GitHub)")

    def _choose(self) -> None:
        dialog = Gtk.FileDialog(title="The app's folder")

        def done(d, res):
            try:
                f = d.select_folder_finish(res)
            except GLib.Error:
                return                              # closed without choosing
            if f and f.get_path():
                self.folder.set_text(f.get_path())
        dialog.select_folder(self.win, None, done)

    def _add(self) -> None:
        mode = next(k for k, c in self.modes.items() if c.get_active())
        try:
            p = edit.add_app(self.name.get_text(), self.folder.get_text(), self.new, self.claude_md.get_active())
        except SystemExit as e:
            self.say(str(e), True)
            return
        except Exception as e:
            traceback.print_exc()
            self.say(f"Couldn't add it: {e}", True)
            return
        self.win.app_added(p, mode)


class ModuleForm(_Form):
    """``mid`` edits that module; else adds one (a part of ``parent``, or to a layer picked here)."""

    def build(self, mid: str | None = None, parent: str | None = None, layer: str | None = None) -> None:
        _clear(self.box)
        m = self.win.report.map
        self.mid, self.parent = mid, parent
        mod = m.modules.get(mid) if mid else None
        up = m.modules.get(parent) if parent else None
        self.layer = (mod or up).layer if (mod or up) else (layer if layer in core.LAYERS else "features")
        if mod:
            self._head("EDIT MODULE", mod.name)
        elif up:
            self._head("ADD A PART OF", up.name)
        else:
            self._head("ADD A MODULE", m.name)
        if mod and edit.captured(self.win.report.project, mid):
            self.box.append(label("The screenshot tests use this module's id. If you rename it, ask Claude to "
                                  "update .projmap/capture/screens_test.dart.", "pm-warn", wrap=True))

        if not mod and not up:
            self.layer_dd = Gtk.DropDown.new_from_strings([core.LAYER_NAMES[k] for k in core.LAYERS])
            self.layer_dd.set_selected(core.LAYERS.index(self.layer))
            self.layer_dd.connect("notify::selected", self._layer_picked)
            f = self._field(self.box, "LAYER", self.layer_dd)
            self.layer_hint = label("", "hint", wrap=True)
            f.append(self.layer_hint)
        else:
            self.layer_hint = None

        self.name = self._entry(mod.name if mod else "", "A short name (the box's title)", self._save)
        self._field(self.box, "NAME", self.name)
        self.text = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False, top_margin=6,
                                 bottom_margin=6, left_margin=8, right_margin=8)
        self.text.add_css_class("ask-entry")
        self.text.get_buffer().set_text(mod.text if mod else "")
        es = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                min_content_height=52, max_content_height=140)
        es.add_css_class("ask-box")
        es.set_child(self.text)
        self._field(self.box, "WHAT IT IS", es)

        more = vbox(10)
        more.set_margin_top(8)
        self.keys, self.rows = {}, {}

        def key(k, title, placeholder, hint=""):
            e = self._entry(mod.get(k) if mod else "", placeholder, self._save)
            self.keys[k] = e
            self.rows[k] = self._field(more, title, e, hint)

        statuses = list(core.PLAN_STATES)
        now = (mod.get("status") if mod else "") or "pending"
        if now not in statuses:
            statuses.append(now)
        self.statuses = statuses
        self.status_dd = Gtk.DropDown.new_from_strings(statuses)
        self.status_dd.set_selected(statuses.index(now))
        self.rows["status"] = self._field(more, "STATUS", self.status_dd)
        key("module", "WHICH MODULE", "Names, with commas", "What a plan changes, or where a rule applies.")
        key("uses", "NEEDS", "Names, with commas")
        self.names_hint = label("", "hint", wrap=True)
        self.rows["uses"].append(self.names_hint)
        key("files", "FILES", "lib/data/, lib/main.dart", "Folders end in /. This is what links the layers.")
        key("kind", "KIND", "screen, store, package, rule…")
        key("learn", "LEARN", "What this part is, in one sentence")
        key("study", "STUDY", "topic; topic; topic")
        ex = Gtk.Expander(label="MORE (FILES, NEEDS, LEARNING)")
        ex.add_css_class("pm-expander")
        ex.set_child(more)
        ex.set_expanded(bool(mod))
        self.box.append(ex)

        acts = hbox(8)
        acts.set_halign(Gtk.Align.END)
        acts.append(btn("Close", "graph-chip", on_click=self.win.close_form))
        go = btn("Save" if mod else "Add", "dash-edit", on_click=self._save)
        go.add_css_class("primary")
        acts.append(go)
        self.box.append(acts)
        self._message()

        if not mod and self.win.waiting_for_claude():
            g = vbox(8, "pm-group")
            g.append(label("THEN CLAUDE", "pm-sec"))
            g.append(label("Add what you have in mind, then hand it over. Claude keeps your words, fills in the "
                           "rest and shows its plan before writing.", "hint", wrap=True))
            hand = btn("Hand to Claude", "dash-edit", on_click=self.win.hand_to_claude)
            hand.set_halign(Gtk.Align.START)
            g.append(hand)
            self.box.append(g)
        self._show_for_layer()
        self.name.grab_focus()

    def _layer_picked(self, dd, _p) -> None:
        self.layer = core.LAYERS[dd.get_selected()]
        self._show_for_layer()

    def _show_for_layer(self) -> None:
        if self.layer_hint:
            self.layer_hint.set_text(core.LAYER_HINT[self.layer])
        self.rows["status"].set_visible(self.layer == "plans")
        self.rows["module"].set_visible(self.layer in ("plans", "instructions"))
        m = self.win.report.map
        names = [x.name for x in m.modules.values() if x.layer == self.layer and x.id != self.mid]
        self.names_hint.set_text("In this layer: " + ", ".join(names[:14]) + ("…" if len(names) > 14 else "")
                                 if names else "Nothing else in this layer yet.")

    def _values(self) -> tuple:
        buf = self.text.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        keys = {k: e.get_text().strip() for k, e in self.keys.items()}
        if self.layer not in ("plans", "instructions"):
            keys.pop("module")                  # a hidden field leaves what is in the file alone
        if self.layer == "plans":
            keys["status"] = self.statuses[self.status_dd.get_selected()]
        return self.name.get_text().strip(), text, keys

    def _save(self) -> None:
        name, text, keys = self._values()
        p = self.win.report.project
        try:
            if self.mid:
                new, moved = edit.update_module(p, self.mid, name, text, keys)
            else:
                new, moved = edit.add_module(p, self.layer, name, text, keys, self.parent), {}
        except SystemExit as e:
            self.say(str(e), True)
            return
        except Exception as e:
            traceback.print_exc()
            self.say(f"Couldn't save: {e}", True)
            return
        self.win.module_saved(new, moved, editing=bool(self.mid))
        if not self.mid:                        # stays open for the next one
            self.name.set_text("")
            self.text.get_buffer().set_text("")
            for e in self.keys.values():
                e.set_text("")
            self.say(f"Added “{name}”. Type the next one, or Close.")
            self.name.grab_focus()

    def dirty(self) -> bool:
        return bool(self.name.get_text().strip())
