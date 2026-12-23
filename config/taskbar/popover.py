#!/usr/bin/env python3
"""Quick checklist popover for the Waybar `custom/todo` capsule.

A small layer-shell card under the bar for the SELECTED task: tick its
checklist items, write or change its description, take it off the bar, and
complete it. Everything heavier -- creating, deleting, deadlines, focus
durations -- stays in the dashboard's Tasks page, one button away at the bottom
of the card.

The description is edited *in place*: the card swaps its body for a text area
with the same Text / Bullet / Step line grammar the manager uses (shared, in
taskbar_core), because on a layer-shell surface a second window would be a
separate toplevel -- the same reason the "complete anyway" confirmation is
inline. It writes back to the one `description` string, so the checklist the
card ticks and the description it edits are the same data.

It reuses the Hyprland control-panel scaffolding (~/.config/hypr/panels/
_panel.py): layer-shell anchoring under Waybar, click-outside / Escape to
dismiss, fade-out on SIGTERM, and a bare GLib main loop (no GApplication, whose
D-Bus registration would cost ~1 s of cold start). Only the alignment differs --
this card follows the pointer, since the todo capsule sits on the left.

State model (see taskbar_core):

    checklist ticks  --  a step of the task
    completion       --  the task itself

They are independent. Ticking every step does not complete the task, and
completing the task does not require a finished checklist (it only asks first).
Timing is the Pomodoro's (pomodoro_core.py); the card only shows the task's
Pomodoro count and whether the Pomodoro is on it, read from the shared store.
"""
from __future__ import annotations

import json
import os
import sys

PANELS = os.path.expanduser("~/.config/hypr/panels")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PANELS)
sys.path.insert(0, HERE)

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib  # noqa: E402

import _panel  # noqa: E402
from _panel import Panel, label, hbox, vbox, clickable_row, spawn, out  # noqa: E402

import taskbar_core as core  # noqa: E402
from taskbar_core import (  # noqa: E402
    Store, parse_dt, deadline_state, deadline_rel, now, STATE_COLOURS,
)

POPOVER_CSS = os.path.join(HERE, "popover.css")
DASHBOARD = os.path.join(HERE, "dashboard")      # the launcher; --page tasks opens Tasks & Pomodoro
CARD_WIDTH = 300

IC_STEPS = "\uf046"      # nf-fa-check-square-o, as an escape (see taskbar_core)


class TaskPopover(Panel):
    def __init__(self) -> None:
        super().__init__()
        # Read the store once up front (a ~1 ms JSON read) so the card can be
        # built with the real title already in its header.
        t = Store().selected()
        self.title = t["title"] if t else "No task selected"
        self._ttype = t["type"] if t else None
        self._confirming = False
        self._editing = False        # description editor open in place of the body
        self._selecting = False      # task picker open in place of the body
        self._placement = None       # (output, pointer x on it, its width)

    # -- header: the type badge ---------------------------------------- #
    def header_extra(self):
        if self._ttype is None:
            return None
        badge = label("ASSIGNMENT" if self._ttype == "assignment" else "TODO",
                      "type-badge")
        badge.add_css_class("type-assignment" if self._ttype == "assignment"
                            else "type-todo")
        badge.set_valign(Gtk.Align.CENTER)
        return badge

    # -- data (worker thread: no GTK in here) -------------------------- #
    def load_data(self):
        s = Store()
        t = s.selected()
        if t is None:
            return {"task": None}
        desc = t.get("description") or ""
        dl = parse_dt(t["deadline"])
        items = [b for b in core.parse_description(desc) if b["kind"] == "check"]
        p = s.data.get("pomodoro") or {}
        here = None
        if p.get("active") and p.get("task") == t["id"]:
            here = ("on a break" if p.get("phase") != "work"
                    else "running now" if p.get("cd_state") == "running" else "paused")
        return {
            "task": t,
            "description": desc,
            "items": items,
            "done": sum(1 for b in items if b["done"]),
            "total": len(items),
            "deadline": dl,
            "deadline_state": deadline_state(dl),
            "deadline_rel": deadline_rel(dl),
            "pomodoros": int(t.get("pomodoros") or 0),
            "pomo_here": here,
        }

    # -- body ---------------------------------------------------------- #
    def render(self, data):
        if data["task"] is None:
            self._render_picker(data)
            return

        t = data["task"]
        if self._selecting:
            self._render_picker(data)
            return
        if self._editing:
            self._render_editor(data)
            return

        self.body.append(self._subtitle(data))

        gist = self._desc_lines(data["description"])
        if gist:
            block = vbox(2, "desc-block")
            for line in gist:
                block.append(self._wrapped(label(line, "desc-text"), 34))
            self.body.append(block)

        if data["total"]:
            lst = vbox(0, "list")
            for i, b in enumerate(data["items"]):
                lst.append(self._check_row(t["id"], i, b))
            self.body.append(lst)
            self.body.append(self._progress(data))
        else:
            self.body.append(label("No checklist items.", "subtle"))
            self.body.append(self._wrapped(label(
                "“Edit description” below adds steps — the Step button, or "
                "type “- [ ] ”.", "hint-dim")))

        self.body.append(Gtk.Separator())
        self._actions = vbox(8)
        self.body.append(self._actions)
        self._build_actions(data)

    def _render_picker(self, data):
        """The pending-task list, shown when nothing is selected and, via
        "Switch task", when the user wants to pick a different one without
        first deselecting. Same list either way -- just an extra Cancel button
        when there's a task to go back to."""
        cur_id = data["task"]["id"] if data["task"] else None
        pend = [t for t in Store().pending() if t["id"] != cur_id]

        if data["task"] is None:
            self.body.append(self._wrapped(
                label("Nothing is selected on the bar.", "subtle")))

        if pend:
            box = vbox(2, "list")
            for t in pend:
                box.append(self._task_row(t))
            sc = Gtk.ScrolledWindow(propagate_natural_height=True,
                                    max_content_height=230)
            sc.add_css_class("list-scroll")
            sc.set_child(box)
            self.body.append(sc)
        else:
            self.body.append(self._wrapped(label(
                "No other pending tasks — add one in the manager.",
                "hint-dim")))

        self.body.append(Gtk.Separator())
        row = hbox(8)
        if data["task"] is not None:
            cancel = Gtk.Button(label="Cancel")
            cancel.add_css_class("pill")
            cancel.set_hexpand(True)
            cancel.connect("clicked", lambda _b: self._cancel_select())
            row.append(cancel)
        manager = Gtk.Button(label="Open in dashboard")
        manager.add_css_class("pill")
        manager.add_css_class("quiet")
        manager.set_hexpand(True)
        manager.connect("clicked", lambda _b: self._open_manager())
        row.append(manager)
        self.body.append(row)

    def _task_row(self, t: dict):
        line = hbox(8)
        badge = label("A" if t["type"] == "assignment" else "T", "type-badge")
        badge.add_css_class("type-assignment" if t["type"] == "assignment"
                            else "type-todo")
        line.append(badge)
        text = self._wrapped(label(t["title"], "name"), 20)
        text.set_hexpand(True)
        line.append(text)
        dl = parse_dt(t["deadline"])
        if dl:
            line.append(label(deadline_rel(dl), "meta"))
        return clickable_row(line, lambda: self._select_task(t["id"]))

    # -- pieces -------------------------------------------------------- #
    def _subtitle(self, data):
        """Context lines: the deadline, and the task's Pomodoros.

        Stacked, not side by side — one long line would stretch the whole
        card."""
        box = vbox(2)
        if data["deadline"]:
            txt = f"{data['deadline']:%a %d %b %I:%M %p}  ·  {data['deadline_rel']}"
        else:
            txt = "no deadline"
        dl = self._wrapped(label(txt, "meta"))
        dl.add_css_class(f"dl-{data['deadline_state']}")
        box.append(dl)
        if data["pomodoros"] or data["pomo_here"]:
            # read-only: the Pomodoro is driven from its window / capsule,
            # or the TODO capsule's right-click
            txt = f"🍅 {data['pomodoros']} Pomodoro{'s' if data['pomodoros'] != 1 else ''}"
            if data["pomo_here"]:
                txt += f"  ·  {data['pomo_here']}"
            box.append(label(txt, "meta pomo"))
        return box

    def _check_row(self, tid: str, idx: int, b: dict):
        line = hbox(8)
        mark = label(core.CHECK_MARKS[b["done"]], "check-mark")
        mark.add_css_class("checked" if b["done"] else "unchecked")
        line.append(mark)
        text = self._wrapped(label(b["text"], "name"), 26)
        text.set_hexpand(True)
        if b["done"]:
            text.add_css_class("step-done")
        line.append(text)
        return clickable_row(line, lambda: self._toggle(tid, idx))

    def _progress(self, data):
        return label(f"{data['done']} / {data['total']} completed", "progress")

    def _build_actions(self, data):
        for c in list(self._actions):
            self._actions.remove(c)
        t, remaining = data["task"], data["total"] - data["done"]

        if self._confirming:
            n = remaining
            self._actions.append(self._wrapped(label(
                f"{n} checklist item{'s' if n != 1 else ''} remain"
                f"{'' if n != 1 else 's'} unfinished. Complete task anyway?",
                "warn")))
            row = hbox(8)
            cancel = Gtk.Button(label="Cancel")
            cancel.add_css_class("pill")
            cancel.set_hexpand(True)
            cancel.connect("clicked", lambda _b: self._cancel_confirm())
            row.append(cancel)
            go = Gtk.Button(label="Complete anyway")
            go.add_css_class("pill")
            go.add_css_class("danger")
            go.set_hexpand(True)
            go.connect("clicked", lambda _b: self._complete(t["id"]))
            row.append(go)
            self._actions.append(row)
            return

        done_btn = Gtk.Button(label="Complete task")
        done_btn.add_css_class("pill")
        done_btn.add_css_class("accent")
        done_btn.connect("clicked", lambda _b: self._ask_complete(t["id"], remaining))
        self._actions.append(done_btn)

        has_desc = bool((data["description"] or "").strip())
        edit = Gtk.Button(label="Edit description" if has_desc
                          else "Add description")
        edit.add_css_class("pill")
        edit.add_css_class("quiet")
        edit.set_tooltip_text("Write what the task is about, and its steps — "
                              "saved straight to the task")
        edit.connect("clicked", lambda _b: self._start_edit())
        self._actions.append(edit)

        switch = Gtk.Button(label="Switch task")
        switch.add_css_class("pill")
        switch.add_css_class("quiet")
        switch.set_tooltip_text("Pick a different pending task without "
                                "leaving the bar")
        switch.connect("clicked", lambda _b: self._start_select())
        self._actions.append(switch)

        # Deselect: clears the bar selection only. The task itself is untouched
        # — not completed, not deleted — and the capsule goes back to showing
        # the pending count.
        drop = Gtk.Button(label="Deselect")
        drop.add_css_class("pill")
        drop.add_css_class("quiet")
        drop.set_tooltip_text("Take this task off the bar. The capsule returns "
                              "to the pending list; the task is kept.")
        drop.connect("clicked", lambda _b: self._deselect())
        self._actions.append(drop)

        self._actions.append(self._manager_button())

    def _manager_button(self):
        b = Gtk.Button(label="Open in dashboard")
        b.add_css_class("pill")
        b.add_css_class("quiet")
        b.connect("clicked", lambda _b: self._open_manager())
        return b

    # -- description, in place ----------------------------------------- #
    @staticmethod
    def _desc_lines(desc: str, limit: int = 3) -> list[str]:
        """The description minus its checklist — the steps have their own rows
        below, and repeating them here would just make the card twice as long."""
        out = []
        for b in core.parse_description(desc):
            if b["kind"] == "check" or b["kind"] == "blank" or not b["text"]:
                continue
            out.append(f"• {b['text']}" if b["kind"] == "bullet" else b["text"])
            if len(out) >= limit:
                break
        return out

    def _render_editor(self, data):
        """The card becomes the editor: no second window on a layer surface."""
        head = hbox(6)
        head.append(label("Description", "meta"))
        head.append(Gtk.Box(hexpand=True))
        for text, kind, tip in (("Text", "text", "Plain line"),
                                ("•", "bullet", "Bullet point"),
                                (IC_STEPS, "check", "Checklist step")):
            b = Gtk.Button(label=text)
            b.add_css_class("pill")
            b.add_css_class("tiny")
            b.set_tooltip_text(f"{tip} — converts the current line")
            b.connect("clicked", lambda _b, k=kind: self._set_line_kind(k))
            head.append(b)
        self.body.append(head)

        self._view = Gtk.TextView()
        self._view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._view.add_css_class("desc-edit")
        self._view.get_buffer().set_text(data["description"] or "")
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._desc_key)
        self._view.add_controller(keys)

        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.set_min_content_height(120)
        scroll.set_child(self._view)
        scroll.add_css_class("desc-scroll")
        self.body.append(scroll)
        self.body.append(self._wrapped(label(
            "Enter continues a list; Escape cancels.", "hint-dim")))

        row = hbox(8)
        cancel = Gtk.Button(label="Cancel")
        cancel.add_css_class("pill")
        cancel.set_hexpand(True)
        cancel.connect("clicked", lambda _b: self._cancel_edit())
        row.append(cancel)
        save = Gtk.Button(label="Save")
        save.add_css_class("pill")
        save.add_css_class("accent")
        save.set_hexpand(True)
        save.connect("clicked", lambda _b, tid=data["task"]["id"]: self._save_desc(tid))
        row.append(save)
        self.body.append(row)
        self._view.grab_focus()

    def _buf_text(self) -> str:
        buf = self._view.get_buffer()
        start, end = buf.get_bounds()
        return buf.get_text(start, end, False)

    def _set_line_kind(self, kind: str):
        """Same line grammar as the manager's editor — one implementation, in
        taskbar_core, so the two can never disagree about what a step is."""
        buf = self._view.get_buffer()
        ins = buf.get_iter_at_mark(buf.get_insert())
        sel = buf.get_iter_at_mark(buf.get_selection_bound())
        first, last = sorted((ins.get_line(), sel.get_line()))
        text = core.set_line_kind(self._buf_text(), first, last, kind)
        last = min(last, len(text.split("\n")) - 1)
        buf.set_text(text)
        it = buf.get_iter_at_line(last)
        it = it[1] if isinstance(it, tuple) else it
        if not it.ends_line():
            it.forward_to_line_end()
        buf.place_cursor(it)
        self._view.grab_focus()

    def _desc_key(self, _c, keyval, _kc, state):
        if keyval not in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False
        if state & Gdk.ModifierType.SHIFT_MASK:
            return False
        buf = self._view.get_buffer()
        cur = buf.get_iter_at_mark(buf.get_insert())
        start = buf.get_iter_at_line(cur.get_line())
        start = start[1] if isinstance(start, tuple) else start
        cont = core.list_continuation(buf.get_text(start, cur, False))
        if cont is None:
            return False
        prefix, body = cont
        if not body:                      # empty item -> end the list
            buf.delete(start, cur)
            buf.insert_at_cursor("\n")
            return True
        buf.insert_at_cursor("\n" + prefix)
        return True

    def _start_edit(self):
        self._editing = True
        self.refresh()

    def _cancel_edit(self):
        self._editing = False
        self.refresh()

    def _save_desc(self, tid: str):
        text = self._buf_text()
        with Store().locked() as s:        # locked() also refreshes Waybar
            s.edit(tid, description=text)
        self._editing = False
        self.refresh()

    def _deselect(self):
        with Store().locked() as s:
            s.select(None)
        self.dismiss()

    def _start_select(self):
        self._selecting = True
        self.refresh()

    def _cancel_select(self):
        self._selecting = False
        self.refresh()

    def _select_task(self, tid: str):
        with Store().locked() as s:          # locked() also refreshes Waybar
            s.select(tid)
        self._selecting = False
        self.refresh()

    # Escape belongs to the editor while it is open -- dismissing the card
    # there would throw away whatever was typed.
    def _on_key(self, controller, keyval, code, state):
        if self._editing and keyval == Gdk.KEY_Escape:
            self._cancel_edit()
            return True
        return super()._on_key(controller, keyval, code, state)

    # -- actions ------------------------------------------------------- #
    def _toggle(self, tid: str, idx: int):
        with Store().locked() as s:          # locked() also refreshes Waybar
            s.toggle_check(tid, idx)
        self.refresh()

    def _ask_complete(self, tid: str, remaining: int):
        if remaining > 0:
            self._confirming = True          # warn inline, inside the card
            self.refresh()
            return
        self._complete(tid)

    def _cancel_confirm(self):
        self._confirming = False
        self.refresh()

    def _complete(self, tid: str):
        # Completion is its own state: it does not need a finished checklist.
        # A Pomodoro on this task keeps running, just without a task.
        with Store().locked() as s:
            s.complete(tid)
        self.dismiss()

    def _open_manager(self):
        spawn([DASHBOARD, "--page", "tasks"])
        self.dismiss()

    @staticmethod
    def _wrapped(lb, chars: int = 32):
        """A label wraps only if something caps its width — otherwise GTK just
        makes the card as wide as the longest line."""
        lb.set_max_width_chars(chars)
        lb.set_wrap(True)
        return lb

    # -- placement: under the pointer, i.e. under the todo capsule ------ #
    #
    # Two coordinate spaces meet here and they are NOT the same one:
    #
    #   `hyprctl cursorpos`   LAYOUT coordinates -- one plane spanning every
    #                         monitor, so the second screen starts at its own
    #                         x origin (1920 in the usual side-by-side setup)
    #   a layer-shell margin  coordinates of the OUTPUT the surface sits on,
    #                         where every monitor starts again at 0
    #
    # Treating the first as the second is what used to throw the card to the
    # far right of the second monitor: the pointer x was ~2100, the clamp
    # pinned it to (screen width - card), and the capsule it belongs to was
    # a screen away. `_place()` resolves the pointer to the monitor that
    # contains it and returns an x relative to that monitor, which is also the
    # monitor the surface is pinned to (target_monitor below) -- so the card
    # follows the capsule that was actually clicked instead of whichever
    # output the compositor currently calls focused.
    def _build(self):
        super()._build()
        rev = self._revealer
        rev.set_halign(Gtk.Align.START)
        rev.set_margin_start(self._card_x())
        rev.set_margin_end(6)
        self.card.set_size_request(CARD_WIDTH, -1)
        try:                                    # cap the header title too
            head = list(self.card)[0]
            self._wrapped(list(head)[0], 22)
        except (IndexError, AttributeError, TypeError):
            pass

    def _place(self) -> tuple[str | None, int, int]:
        """(output name, pointer x on that output, that output's logical width).

        Read once and cached: `_build()` and `target_monitor()` both need it,
        and the pointer must not be re-read between them or the two halves of
        the placement could disagree.
        """
        if getattr(self, "_placement", None) is None:
            self._placement = self._probe_place()
        return self._placement

    @staticmethod
    def _probe_place() -> tuple[str | None, int, int]:
        # hyprctl reports a monitor's pixel mode; its box in the layout is that
        # divided by the scale, which is the space cursorpos is expressed in.
        boxes = []
        try:
            mons = json.loads(out(["hyprctl", "-j", "monitors"], timeout=2) or "[]")
        except ValueError:
            mons = []
        for m in mons:
            try:
                sc = float(m.get("scale") or 1) or 1.0
                boxes.append((m["name"], int(m["x"]), int(m["y"]),
                              round(m["width"] / sc), round(m["height"] / sc),
                              bool(m.get("focused"))))
            except (KeyError, TypeError, ValueError):
                continue

        try:
            cx, cy = (int(v.strip()) for v in
                      out(["hyprctl", "cursorpos"], timeout=2).split(",")[:2])
        except ValueError:
            cx = cy = None

        if not boxes:                        # no hyprctl: centre on a 1080p guess
            return None, 1920 // 2, 1920

        if cx is not None:
            for name, mx, my, mw, mh, _f in boxes:
                if mx <= cx < mx + mw and my <= cy < my + mh:
                    return name, cx - mx, mw

        # No pointer, or it landed outside every box (a racy read, or a monitor
        # unplugged between the two calls): fall back to the focused monitor,
        # and to the middle of it if there is no usable x.
        name, mx, _my, mw, _mh, _f = next((b for b in boxes if b[5]), boxes[0])
        x = mw // 2 if cx is None else max(0, min(cx - mx, mw))
        return name, x, mw

    def target_monitor(self):
        """Pin the surface to the output whose todo capsule was clicked.

        Without this the compositor picks the output itself, which is only
        right as long as focus happens to be where the pointer is."""
        name, _x, _w = self._place()
        if not name:
            return None
        display = Gdk.Display.get_default()
        mons = display.get_monitors() if display else None
        for i in range(mons.get_n_items() if mons else 0):
            m = mons.get_item(i)
            if m.get_connector() == name:
                return m
        return None

    def _card_x(self) -> int:
        """Left margin that centres the card under the pointer on ITS monitor,
        clamped so the card always stays fully on that screen."""
        _name, x, width = self._place()
        return max(8, min(x - CARD_WIDTH // 2, width - CARD_WIDTH - 8))

    # -- panel CSS + the checklist bits on top -------------------------- #
    def _load_css(self, display):
        super()._load_css(display)           # ~/.config/hypr/panels/style.css
        prov = Gtk.CssProvider()
        try:
            prov.load_from_string(_panel.derived_css(POPOVER_CSS, "radii"))
            Gtk.StyleContext.add_provider_for_display(
                display, prov, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)
        except (GLib.Error, OSError):
            pass


if __name__ == "__main__":
    TaskPopover().run()
