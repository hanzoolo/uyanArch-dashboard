"""UyanixFlow: the form for adding or editing a module by hand (in the sidebar, and in step 3 of Add app).

It is its own page, so a reload of the board (Claude writing .projmap/ files) never wipes what
is being typed. The data work is projmap_edit.py's; its SystemExit messages show under the buttons.
"""
from __future__ import annotations

import traceback

from gi.repository import Gtk

import projmap_core as core
import projmap_edit as edit
from gui import btn, hbox, vbox
from notegraph_view import label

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


class ModuleForm(_Form):
    """``mid`` edits that module; else adds one (a part of ``parent``, or to a layer picked here).
    Who holds the form says what follows: ``on_saved(mid, moved, editing)``, ``on_close()``, and
    ``on_delete(mid)`` to offer Delete while editing."""

    def __init__(self, win, on_saved, on_close, on_delete=None):
        super().__init__(win)
        self.on_saved, self.on_close, self.on_delete = on_saved, on_close, on_delete
        self.mid = self.parent = None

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
        key("leads", "LEADS TO", "Screens you can go to from here, with commas", "Draws the arrows in SCREENS.")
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
        if mod and self.on_delete:
            self._delete_button(acts)
        acts.append(btn("Cancel" if mod else "Close" if not self.on_delete else "Clear", "graph-chip",
                        on_click=self.on_close))
        go = btn("Save" if mod else "Add", "dash-edit", on_click=self._save)
        go.add_css_class("primary")
        acts.append(go)
        self.box.append(acts)
        self._message()

        if not mod and not self.on_delete and self.win.waiting_for_claude():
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

    def _delete_button(self, row) -> None:
        def ask(b):
            if b.get_label() == "Delete":
                parts = sum(1 for i in self.win.report.map.modules if i.startswith(self.mid + "/"))
                b.set_label(f"Really delete it{f' and {parts} parts' if parts else ''}?")
            else:
                self.on_delete(self.mid)
        b = Gtk.Button(label="Delete", tooltip_text="Take it off the map (asks once)")
        b.add_css_class("graph-chip")
        b.connect("clicked", ask)
        row.append(b)

    def _layer_picked(self, dd, _p) -> None:
        self.layer = core.LAYERS[dd.get_selected()]
        self._show_for_layer()

    def _show_for_layer(self) -> None:
        if self.layer_hint:
            self.layer_hint.set_text(core.LAYER_HINT[self.layer])
        self.rows["status"].set_visible(self.layer == "plans")
        self.rows["module"].set_visible(self.layer in ("plans", "instructions"))
        self.rows["leads"].set_visible(self.layer == "features")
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
        if self.layer != "features":
            keys.pop("leads")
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
        editing = bool(self.mid)
        self.on_saved(new, moved, editing)
        if not editing:                         # stays open for the next one
            self.name.set_text("")
            self.text.get_buffer().set_text("")
            for e in self.keys.values():
                e.set_text("")
            self.say(f"Added “{name}”. Type the next one, or Close.")
            self.name.grab_focus()

    def dirty(self) -> bool:
        return bool(self.name.get_text().strip())
