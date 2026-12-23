#!/usr/bin/env python3
"""Tasks -- the tasks and the Pomodoro, as the dashboard's Tasks & Pomodoro page.

A proper graphical manager (not a terminal UI): view pending + done tasks,
create Assignments / TODOs, select the Waybar task, edit, complete, delete,
change deadlines -- with the Pomodoro built in (2026-09-12, when the separate
Pomodoro window was folded in):

* a **timer strip** above the tabs, always visible (pomo_panel.PomoStrip):
  phase, time left, the task it is on and its sessions, the controls;
* **⚙** in the toolbar: durations, long-break rhythm, daily goal, bar
  countdown (pomo_panel.SettingsDialog);
* (the STATS tab was retired 2026-11-25: focus statistics live on the dashboard's Routine &
  stats page, stats_page.FocusTab, with streak, goal line and the 12-week calendar);
* on each row: the task's Pomodoro count, a `🍅 now` badge, and a
  `🍅 Pomodoro` button that starts one on it (or moves the running one).

The list is split by **tabs** — *TODO* and *ASSIGNMENTS* — so the two
workflows never blur into one list: a tab shows that type's pending work and,
underneath, that type's completed tasks. Every task carries an optional
structured description (text / bullets / checklist) rendered inline, with the
checklist boxes clickable straight from the row.

A separate **multi-select** mode (the tab bar's "Select" button) puts a mark
box on every visible row and deletes the marked tasks together, behind a
confirmation. It is deliberately a mode: outside it there are no mark boxes,
so no ordinary click can bulk-delete anything. Note that "marked" and
"selected" are different things here — *selected* stays what it has always
meant, the one task shown on the Waybar capsule.

All state lives in taskbar_core / pomodoro_core; this file only renders it and
calls into ``Store.locked()``. One 250 ms tick drives everything: the timer
strip, due phase changes, and a list rebuild when the store changed underneath
(capsule clicks, taskctl, the popover). There is no window of its own since 2026-11-02 (the
standalone Tasks window and SUPER+P were retired): ``Manager`` is built by dashboard.py, and the
Pomodoro capsule, the checklist popover's "Open in dashboard", ``taskctl gui`` and ``pomoctl gui``
all run ``dashboard --page tasks``.
"""
from __future__ import annotations

import json
import os
import sys
import traceback
from datetime import datetime, timedelta

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import taskbar_core as core  # noqa: E402
import pomodoro_core as pomo  # noqa: E402
from taskbar_core import (  # noqa: E402
    Store, parse_dt, fmt_dt, deadline_state, deadline_rel, humanise, now,
    STATE_COLOURS,
)

CSS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "style.css")


def _derived_css(path, surface):
    """``path``'s stylesheet reshaped for the active look (corner radii + accent overlay) by
    ~/.config/controlpanel/design.py; the file as it is on Default, or if that module is missing."""
    with open(path, encoding="utf-8") as fh:
        css = fh.read()
    try:
        cp = os.path.expanduser("~/.config/controlpanel")
        if cp not in sys.path:
            sys.path.append(cp)
        import design
        return design.derive(css, surface)
    except Exception:
        return css


# A host that styles the whole process itself (the dashboard, whose Appearance settings derive
# its own stylesheet from style.css) sets this, so a Manager built inside it does not add a
# second, unscaled copy on top. (The dashboard is the only host now; the default stays False.)
HOST_LOADS_CSS = False
IC_TOMATO = "🍅"
IC_FIRE = "🔥"
IC_GEAR = ""       # nf-fa-cog

IC_ASSIGN = ""    # nf-fa-book
IC_TODO = ""      # nf-fa-check-square-o
IC_STAR = ""      # nf-fa-star  (selected)
# checklist progress marks -- written as escapes so the glyphs survive
# every editor / pipeline that touches this file
IC_STEPS = "\uf046"      # nf-fa-check-square-o
FILL, EMPTY = "▰", "▱"

QUICK_DEADLINES = [
    ("Tonight", lambda: now().replace(hour=21, minute=0, second=0)),
    ("+1 day", lambda: now() + timedelta(days=1)),
    ("+3 days", lambda: now() + timedelta(days=3)),
    ("+1 week", lambda: now() + timedelta(weeks=1)),
]


def pbar(frac: float, n: int = 12) -> str:
    k = max(0, min(n, round(frac * n)))
    return FILL * k + EMPTY * (n - k)


# --------------------------------------------------------------------------- #
# widget helpers                                                               #
# --------------------------------------------------------------------------- #
def lbl(text, css=None, xalign=0.0):
    w = Gtk.Label(label=text, xalign=xalign)
    w.set_wrap(True)
    for c in (css or "").split():
        w.add_css_class(c)
    return w


def btn(text, css="pill", on_click=None, tooltip=None):
    b = Gtk.Button(label=text)
    for c in css.split():
        b.add_css_class(c)
    if tooltip:
        b.set_tooltip_text(tooltip)
    if on_click:
        b.connect("clicked", lambda _b: on_click())
    return b


def hbox(sp=8, css=None):
    b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=sp)
    for c in (css or "").split():
        b.add_css_class(c)
    return b


def vbox(sp=6, css=None):
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=sp)
    for c in (css or "").split():
        b.add_css_class(c)
    return b


# --------------------------------------------------------------------------- #
# keyboard access for things clicked with the mouse (2026-11-28)               #
# --------------------------------------------------------------------------- #
ACTIVATE_KEYS = (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_ISO_Enter, Gdk.KEY_space, Gdk.KEY_KP_Space)


class FocusBox(Gtk.Box):
    """A Box that Tab and the arrow keys can land on. GtkBox's focus handler only visits its
    children, so ``set_focusable(True)`` on a plain Box lets grab_focus() work but keyboard
    navigation skip it; and a Gtk.Label takes focus only when its text is selectable. Use this
    for a clickable row/tab/heading made of labels. Its own children are not visited (keep
    buttons out of it)."""

    def __init__(self, orientation=Gtk.Orientation.HORIZONTAL, spacing=0, css=None):
        super().__init__(orientation=orientation, spacing=spacing)
        self.set_focusable(True)
        for c in (css or "").split():
            self.add_css_class(c)

    def do_focus(self, direction):
        if self.has_focus():
            return False                    # already here: let focus move on
        return self.grab_focus()


def activatable(widget: Gtk.Widget, on_activate) -> None:
    """Enter or Space on ``widget`` (a FocusBox) does what its click does."""
    if not isinstance(widget, FocusBox):
        raise TypeError("activatable() needs a FocusBox: Tab skips a plain Box or Label")
    widget.add_css_class("dash-focusable")
    keys = Gtk.EventControllerKey()
    keys.connect("key-pressed", lambda _c, kv, *_a: (on_activate() or True) if kv in ACTIVATE_KEYS
                 else False)
    widget.add_controller(keys)


# --------------------------------------------------------------------------- #
# editor window                                                                #
# --------------------------------------------------------------------------- #
class Editor(Gtk.Window):
    def __init__(self, parent: "Manager", ttype: str, task: dict | None):
        super().__init__(title="Task", transient_for=parent.get_root(), modal=True)
        self.parent = parent
        self.ttype = task["type"] if task else ttype
        self.task = task
        self.set_default_size(420, 760)

        root = vbox(14, "card editor")
        for fn in (root.set_margin_top, root.set_margin_bottom,
                   root.set_margin_start, root.set_margin_end):
            fn(20)
        # description + calendar make the form taller than some screens: the
        # fields scroll, the Cancel/Save row stays pinned to the bottom
        outer = vbox(0)
        shell = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                   vexpand=True)
        shell.set_child(root)
        outer.append(shell)
        self.set_child(outer)
        self._outer = outer

        verb = "Edit" if task else "New"
        kind = "Assignment" if self.ttype == "assignment" else "TODO"
        root.append(lbl(f"{verb} {kind}", "title"))

        title_group = vbox(4)
        title_group.append(lbl("Title", "field-label"))
        self.title_entry = Gtk.Entry(text=task["title"] if task else "")
        self.title_entry.set_activates_default(True)
        title_group.append(self.title_entry)
        root.append(title_group)

        # -- description ------------------------------------------------ #
        desc_group = vbox(6)
        dhead = hbox(6)
        dhead.append(lbl("Description", "field-label"))
        dhead.append(Gtk.Box(hexpand=True))
        for label, lkind, tip in (("Text", "text", "Plain paragraph line"),
                                  ("• Bullet", "bullet", "Bullet point"),
                                  (f"{IC_STEPS} Step", "check", "Checklist step")):
            dhead.append(btn(label, "pill small",
                             on_click=lambda k=lkind: self._set_line_kind(k),
                             tooltip=f"{tip} — applies to the current line "
                                     f"or the selection"))
        desc_group.append(dhead)

        self.desc_view = Gtk.TextView()
        self.desc_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.desc_view.add_css_class("desc-edit")
        self.desc_view.get_buffer().set_text(
            (task.get("description") or "") if task else "")
        dscroll = Gtk.ScrolledWindow()
        dscroll.set_min_content_height(120)
        dscroll.set_child(self.desc_view)
        dscroll.add_css_class("desc-scroll")
        desc_group.append(dscroll)
        desc_group.append(lbl("What the task is actually about. The buttons "
                              "convert the current line; typing “- ” or “- [ ] ” "
                              "works too, and Enter continues the list.", "hint"))
        root.append(desc_group)

        dkey = Gtk.EventControllerKey()
        dkey.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        dkey.connect("key-pressed", self._desc_key)
        self.desc_view.add_controller(dkey)

        # -- deadline --------------------------------------------------- #
        root.append(lbl("Deadline", "field-label"))
        self.no_dl = Gtk.CheckButton(label="No deadline")
        root.append(self.no_dl)

        self.dl_box = vbox(8, "deadline-box")
        root.append(self.dl_box)

        dl = parse_dt(task["deadline"]) if task else None
        base = dl or now().replace(minute=0, second=0) + timedelta(hours=1)
        self.cal = Gtk.Calendar()
        self.cal.select_day(GLib.DateTime.new_local(base.year, base.month,
                                                    base.day, 0, 0, 0))
        self.dl_box.append(self.cal)

        trow = hbox(6)
        trow.append(lbl("Time", "field-label"))
        self.hh = Gtk.SpinButton.new_with_range(1, 12, 1)
        self.mm = Gtk.SpinButton.new_with_range(0, 59, 5)
        self.hh.set_wrap(True)
        self.mm.set_wrap(True)
        self.ampm = Gtk.DropDown.new_from_strings(["AM", "PM"])
        self._set_time(base.hour, base.minute)
        trow.append(self.hh)
        trow.append(lbl(":"))
        trow.append(self.mm)
        trow.append(self.ampm)
        self.dl_box.append(trow)

        quick = hbox(6)
        for name, fn in QUICK_DEADLINES:
            quick.append(btn(name, "pill small", on_click=lambda fn=fn: self._quick(fn())))
        self.dl_box.append(quick)

        if task and task["deadline"] is None:
            self.no_dl.set_active(True)
        self.no_dl.connect("toggled", lambda _c: self._sync_deadline_fields())
        self._sync_deadline_fields()

        # -- actions ------------------------------------------------- #
        act = hbox(8, "editor-actions")
        act.set_halign(Gtk.Align.END)
        for fn in (act.set_margin_top, act.set_margin_bottom):
            fn(12)
        for fn in (act.set_margin_start, act.set_margin_end):
            fn(20)
        act.append(btn("Cancel", "pill", on_click=self.close))
        save = btn("Save", "pill accent", on_click=self._save)
        save.add_css_class("suggested-action")
        self.set_default_widget(save)
        act.append(save)
        self._outer.append(act)

        key = Gtk.EventControllerKey()
        key.connect("key-pressed", lambda _c, k, *_: self.close() if k == Gdk.KEY_Escape else False)
        self.add_controller(key)

    # -- description editing ------------------------------------------ #
    # The line grammar itself (convert / continue) lives in taskbar_core, so
    # this editor and the popover's inline editor cannot drift apart.

    @staticmethod
    def _iter_at_line(buf, n):
        r = buf.get_iter_at_line(n)
        return r[1] if isinstance(r, tuple) else r

    def _desc_text(self) -> str:
        buf = self.desc_view.get_buffer()
        start, end = buf.get_bounds()
        return buf.get_text(start, end, False)

    def _set_line_kind(self, kind: str):
        """Convert the current line (or every line of the selection)."""
        buf = self.desc_view.get_buffer()
        ins = buf.get_iter_at_mark(buf.get_insert())
        sel = buf.get_iter_at_mark(buf.get_selection_bound())
        first, last = sorted((ins.get_line(), sel.get_line()))
        text = core.set_line_kind(self._desc_text(), first, last, kind)
        last = min(last, len(text.split("\n")) - 1)
        buf.set_text(text)
        it = self._iter_at_line(buf, last)
        if not it.ends_line():
            it.forward_to_line_end()
        buf.place_cursor(it)
        self.desc_view.grab_focus()

    def _desc_key(self, _c, keyval, _kc, state):
        """Enter continues the current bullet / checklist item; Enter on an
        empty item ends the list. Shift+Enter always inserts a plain newline."""
        if keyval not in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False
        if state & Gdk.ModifierType.SHIFT_MASK:
            return False
        buf = self.desc_view.get_buffer()
        cur = buf.get_iter_at_mark(buf.get_insert())
        start = self._iter_at_line(buf, cur.get_line())
        line = buf.get_text(start, cur, False)
        cont = core.list_continuation(line)
        if cont is None:
            return False                      # plain text -> default newline
        prefix, body = cont
        if not body:                          # empty item -> drop the prefix
            buf.delete(start, cur)
            buf.insert_at_cursor("\n")
            return True
        buf.insert_at_cursor("\n" + prefix)
        return True

    def _set_time(self, hour24: int, minute: int):
        self.hh.set_value(hour24 % 12 or 12)
        self.mm.set_value(minute)
        self.ampm.set_selected(1 if hour24 >= 12 else 0)

    def _sync_deadline_fields(self):
        """No deadline -> the date/time controls are disabled and hold no data."""
        self.dl_box.set_sensitive(not self.no_dl.get_active())

    def _quick(self, dt: datetime):
        self.no_dl.set_active(False)
        self.cal.select_day(GLib.DateTime.new_local(dt.year, dt.month, dt.day, 0, 0, 0))
        self._set_time(dt.hour, dt.minute)

    def _deadline(self) -> datetime | None:
        if self.no_dl.get_active():
            return None
        g = self.cal.get_date()
        hour = int(self.hh.get_value()) % 12 + (12 if self.ampm.get_selected() == 1 else 0)
        return datetime(g.get_year(), g.get_month(), g.get_day_of_month(),
                        hour, int(self.mm.get_value()))

    def _save(self):
        title = self.title_entry.get_text().strip()
        if not title:
            self.title_entry.add_css_class("error")
            return
        dl = self._deadline()
        desc = self._desc_text()
        with Store().locked() as s:
            if self.task:
                s.edit(self.task["id"], title=title, deadline=dl, description=desc)
            else:
                s.add(self.ttype, title, dl, desc)
        self.parent.reload()
        self.close()


# --------------------------------------------------------------------------- #
# main window                                                                  #
# --------------------------------------------------------------------------- #
class Manager(Gtk.Box):
    """The task list + Pomodoro strip as a plain widget, so it can live in
    a page of the dashboard (its only host since the standalone window was retired). It never
    assumes it is the window: dialogs and "close" go through ``self.get_root()``."""
    # (tab key, tab label, colour class) -- the tab bar and the list filter
    TABS = (("todo", "TODO", "sec-todo"),
            ("assignment", "ASSIGNMENTS", "sec-assignment"))
    EMPTY = {
        "todo": "No TODOs. “+ TODO” adds one.",
        "assignment": "No assignments. “+ Assignment” adds one "
                      "(title, deadline, checklist).",
    }

    def __init__(self):
        from pomo_panel import PomoStrip

        super().__init__(orientation=Gtk.Orientation.VERTICAL)

        self.tab = "todo"         # which task type the list shows
        self.multi = False         # multi-select (bulk delete) mode
        self.marked: set[str] = set()   # ids marked in that mode -- NOT the
        self._visible: list[dict] = []  # bar selection, see the docstring
        self._mtimes = None        # (store, log) mtimes seen by the tick
        self._brief = None         # pomo.summary() for the header chip
        self._pstore = Store()     # freshest store, for the timer strip

        root = vbox(0, "app-root")
        root.set_vexpand(True)
        self.append(root)

        head = hbox(8, "toolbar")
        head.append(lbl("Tasks", "title"))
        head.append(Gtk.Box(hexpand=True))
        self.chip = lbl("", "chip today")
        self.chip.set_wrap(False)
        self.chip.set_tooltip_text("Completed Pomodoros today · day streak")
        head.append(self.chip)
        head.append(btn("+ Assignment", "pill accent",
                        on_click=lambda: self._edit("assignment", None)))
        head.append(btn("+ TODO", "pill",
                        on_click=lambda: self._edit("todo", None)))
        head.append(btn(IC_GEAR, "pill", on_click=self._settings,
                        tooltip="Pomodoro settings — durations, daily goal"))
        root.append(head)

        self.strip = PomoStrip(on_change=self._tick)
        root.append(self.strip)

        self.tabbar = hbox(6, "tabbar")
        root.append(self.tabbar)

        self.listbox = vbox(12, "list")
        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.set_child(self.listbox)
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(scroller, "list")
        root.append(self.stack)

        # bulk-delete action bar -- only shown while multi-select is on
        self.footer = hbox(8, "multi-bar")
        root.append(self.footer)

        self._load_css()
        self.reload()
        self._tick()
        GLib.timeout_add(250, self._tick)

    def handle_escape(self) -> bool:
        """Esc while multi-select is on leaves the mode and is consumed; the
        host window gets Esc (and closes) only when this returns False."""
        if self.multi:
            self._exit_multi()
            return True
        return False

    # -- tabs ---------------------------------------------------------- #
    def _switch_tab(self, ttype: str):
        if ttype == self.tab:
            return
        self.tab = ttype
        self.marked.clear()           # never carry marks across a tab
        self.reload()

    def _build_tabbar(self, pending: list[dict]):
        for c in list(self.tabbar):
            self.tabbar.remove(c)
        for ttype, name, css in self.TABS:
            text = f"{name} · {sum(1 for t in pending if t['type'] == ttype)}"
            b = btn(text, f"tab {css}", on_click=lambda k=ttype: self._switch_tab(k))
            if ttype == self.tab:
                b.add_css_class("active")
            self.tabbar.append(b)
        self.tabbar.append(Gtk.Box(hexpand=True))
        if not self.multi:
            self.tabbar.append(btn(
                "Select", "pill small", on_click=self._enter_multi,
                tooltip="Mark several tasks and delete them together"))

    # -- multi-select -------------------------------------------------- #
    def _enter_multi(self):
        self.multi = True
        self.marked.clear()
        self.reload()

    def _exit_multi(self):
        self.multi = False
        self.marked.clear()
        self.reload()

    def _toggle_mark(self, tid: str, on: bool):
        # only the footer changes -- rebuilding the rows here would destroy the
        # check box that is still emitting this signal
        self.marked.add(tid) if on else self.marked.discard(tid)
        self._build_footer()

    def _mark_all(self):
        self.marked = {t["id"] for t in self._visible}
        self.reload()

    def _build_footer(self):
        for c in list(self.footer):
            self.footer.remove(c)
        self.footer.set_visible(self.multi)
        if not self.multi:
            return
        n = len(self.marked)
        count = lbl(f"{n} marked", "multi-count")
        count.set_wrap(False)          # one line, never "2" / "marked"
        self.footer.append(count)
        self.footer.append(Gtk.Box(hexpand=True))
        self.footer.append(btn("Select all", "pill small", on_click=self._mark_all))
        rm = btn(f"Delete {n}" if n else "Delete", "pill small danger",
                 on_click=self._confirm_delete_marked)
        rm.set_sensitive(n > 0)
        self.footer.append(rm)
        self.footer.append(btn("Cancel", "pill small", on_click=self._exit_multi))

    def _confirm_delete_marked(self):
        """Bulk delete always names what it is about to destroy."""
        doomed = [t for t in self._visible if t["id"] in self.marked]
        if not doomed:
            return
        n = len(doomed)
        detail = "\n".join(f"•  {t['title']}" for t in doomed[:5])
        if n > 5:
            detail += f"\n…  and {n - 5} more"
        d = Gtk.AlertDialog()
        d.set_message(f"Delete {n} task{'s' if n != 1 else ''}?")
        d.set_detail(f"{detail}\n\nThis cannot be undone.")
        d.set_buttons(["Cancel", f"Delete {n}"])
        d.set_cancel_button(0)
        d.set_default_button(0)

        ids = [t["id"] for t in doomed]

        def done(dlg, res):
            try:
                if dlg.choose_finish(res) == 1:
                    self._delete_many(ids)
            except GLib.Error:
                pass
        d.choose(self.get_root(), None, done)

    def _delete_many(self, ids: list[str]):
        with Store().locked() as s:       # one transaction, one Waybar refresh
            for tid in ids:
                try:
                    s.remove(tid)
                except KeyError:          # gone from under us -- nothing to do
                    pass
        self.multi = False
        self.marked.clear()
        self.reload()

    # -- data ---------------------------------------------------------- #
    def reload(self, *_):
        """One task type at a time: the active tab decides what is listed, so
        the two workflows are never mixed. A tab shows its own pending work
        and, underneath, its own completed tasks (the badge still tells the
        types apart if a row is looked at on its own)."""
        self.store = Store()
        for c in list(self.listbox):
            self.listbox.remove(c)
        tasks = self.store.all_sorted()
        pending = [t for t in tasks if not t["completed_at"]]
        completed = [t for t in tasks if t["completed_at"]]
        self._build_tabbar(pending)

        self.stack.set_visible_child_name("list")

        shown = [t for t in pending if t["type"] == self.tab]
        done = [t for t in completed if t["type"] == self.tab]
        # A mark must never survive out of sight: deleting what you cannot see
        # is exactly the accident this mode has to rule out.
        self._visible = shown + done
        self.marked &= {t["id"] for t in self._visible}

        if shown:
            for t in shown:
                self.listbox.append(self._row(t))
        else:
            self.listbox.append(lbl(self.EMPTY[self.tab], "subtle section-empty"))

        if done:
            self._section("COMPLETED", len(done), "sec-done")
            for t in done:
                self.listbox.append(self._row(t))

        self._build_footer()

    def _section(self, name: str, n: int, css: str) -> None:
        self.listbox.append(lbl(f"{name} · {n}", f"section {css}"))

    @staticmethod
    def _live_sig(s) -> str:
        """What the rows show that can change from outside the window: the
        tasks, and which task the Pomodoro is on (its `🍅 now` badge)."""
        p = s.data.get("pomodoro") or {}
        return json.dumps([s.data["tasks"], s.data.get("selected"),
                           p.get("active"), p.get("task"), p.get("routine"), p.get("phase"),
                           p.get("cd_state")])

    def _tick(self):
        """The one refresh loop (250 ms): redraw the timer strip, roll on a
        finished phase, keep the header chip current, and rebuild the list
        only when the store or the focus log changed underneath us --
        never while marking, where a rebuild would fight the check boxes.
        Skipped while not on screen (a hidden dashboard page): the Waybar
        stream rolls finished phases on regardless."""
        if not self.get_mapped():
            return True
        # A GLib timeout that raises is removed for good (the strip would freeze): log, go on.
        try:
            self._tick_now()
        except Exception:
            traceback.print_exc()
        return True

    def _tick_now(self):
        try:
            mt = (core.STORE.stat().st_mtime_ns,
                  pomo.LOG.stat().st_mtime_ns if pomo.LOG.exists() else None,
                  pomo.today())
        except OSError:
            mt = None
        if mt != self._mtimes:
            self._mtimes = mt
            fresh = Store()
            self._pstore = fresh             # the strip always follows the store
            if not self.multi and self._live_sig(fresh) != self._live_sig(self.store):
                self.reload()
            self._brief = pomo.summary(fresh)
        v = pomo.view(self._pstore)
        if v["due"]:
            with Store().locked() as s:          # re-checked under the lock
                pomo.sync(s)
            self._mtimes = None                  # pick the change up next tick
            v = pomo.view(Store())
        self.strip.update(v)
        if self._brief is not None:
            b = self._brief
            self.chip.set_label(f"{IC_TOMATO} {b['today_done']} today  ·  "
                                f"{IC_FIRE} {b['streak']}")

    def _settings(self):
        from pomo_panel import SettingsDialog
        SettingsDialog(self.get_root(), on_saved=lambda: setattr(self, "_mtimes", None)).present()

    # -- one row ----------------------------------------------------- #
    def _row(self, t: dict):
        ref = now()
        s = self.store
        dl = parse_dt(t["deadline"])
        state = deadline_state(dl, ref)
        selected = s.data["selected"] == t["id"]
        done = bool(t["completed_at"])

        is_assignment = t["type"] == "assignment"
        marked = t["id"] in self.marked
        row = vbox(8, "task-row")
        row.add_css_class("assignment" if is_assignment else "todo")
        if selected:
            row.add_css_class("selected")
        if marked:
            row.add_css_class("marked")
        if done:
            row.add_css_class("done")
        elif (s.data.get("pomodoro") or {}).get("task") == t["id"]:
            row.add_css_class("current")        # the Pomodoro's task: coral tint

        top = hbox(8)
        if self.multi:
            mark = Gtk.CheckButton()
            mark.add_css_class("mark-check")
            mark.set_tooltip_text("Mark for deletion")
            mark.set_active(marked)                 # set before connecting
            mark.connect("toggled", lambda w, tid=t["id"]:
                         self._toggle_mark(tid, w.get_active()))
            top.append(mark)
        badge = lbl("ASSIGNMENT" if is_assignment else "TODO", "type-badge")
        badge.add_css_class("type-assignment" if is_assignment else "type-todo")
        top.append(badge)
        title = lbl(t["title"], "row-title")
        title.set_hexpand(True)
        top.append(title)
        if selected:
            top.append(lbl("★ on bar", "badge"))
        here = self._pomo_here(t)
        if here:
            top.append(lbl(f"{IC_TOMATO} {here}", "badge now"))
        row.append(top)

        meta = hbox(8)
        if dl:
            chip = lbl(f"{dl:%a %d %b  %I:%M %p}  ·  {deadline_rel(dl, ref)}", "chip")
            chip.add_css_class(f"dl-{state}")
            meta.append(chip)
        else:
            meta.append(lbl("no deadline", "chip dl-none"))
        cdone, ctotal = core.checklist_stats(t.get("description"))
        if ctotal:
            steps = lbl(f"{IC_STEPS} {cdone}/{ctotal}", "chip steps")
            if cdone == ctotal:
                steps.add_css_class("steps-done")
            meta.append(steps)
        if t.get("pomodoros"):
            tom = lbl(f"{IC_TOMATO} {t['pomodoros']}", "chip tomatoes")
            tom.set_tooltip_text("Pomodoros completed on this task")
            meta.append(tom)
        row.append(meta)

        if (t.get("description") or "").strip():
            row.append(self._desc_block(t))

        if not done and dl:
            frac = self._dl_progress(t, ref)
            pb = lbl(pbar(frac), "progress")
            pb.add_css_class(f"dl-{state}")
            row.append(pb)

        # -- action buttons ---------------------------------------- #
        # none while marking: the row's only job then is to be marked or not,
        # and a stray Delete click is exactly what the mode exists to prevent
        if self.multi:
            return row

        acts = hbox(6, "row-actions")
        if done:
            acts.append(btn("Reopen", "pill small", on_click=lambda: self._do("reopen", t)))
        else:
            if selected:
                acts.append(btn("Deselect", "pill small",
                                on_click=lambda: self._do("select_none", t)))
            else:
                acts.append(btn("Select", "pill small",
                                on_click=lambda: self._do("select", t)))
            acts.append(btn("Edit", "pill small", on_click=lambda: self._edit(t["type"], t)))
            acts.append(btn("Complete", "pill small",
                            on_click=lambda: self._do("complete", t)))
            if not self._pomo_here(t):
                acts.append(btn(f"{IC_TOMATO} Pomodoro", "pill small",
                                on_click=lambda: self._do("pomodoro", t),
                                tooltip="Start a Pomodoro on this task (or move "
                                        "the running one to it)"))
        acts.append(Gtk.Box(hexpand=True))
        acts.append(btn("Delete", "pill small danger", on_click=lambda: self._confirm_delete(t)))
        row.append(acts)
        return row

    def _desc_block(self, t: dict):
        """Render the stored description: paragraphs, bullets, and checklist
        items as real check boxes that write straight back to the store."""
        box = vbox(3, "desc-block")
        n = 0
        for b in core.parse_description(t.get("description")):
            if b["kind"] == "blank":
                spacer = Gtk.Box()
                spacer.set_size_request(-1, 5)
                box.append(spacer)
            elif b["kind"] == "check":
                box.append(self._check_row(t, n, b))
                n += 1
            elif b["kind"] == "bullet":
                r = hbox(6)
                r.append(lbl("•", "desc-bullet"))
                body = lbl(b["text"], "desc-text")
                body.set_hexpand(True)
                r.append(body)
                box.append(r)
            else:
                box.append(lbl(b["text"], "desc-text"))
        return box

    def _check_row(self, t: dict, idx: int, b: dict):
        if self.multi:
            # two kinds of check box in one row would be unreadable -- while
            # marking, a step is drawn, not ticked
            r = hbox(6)
            mark = lbl(core.CHECK_MARKS[b["done"]], "desc-bullet")
            r.append(mark)
            body = lbl(b["text"], "desc-text")
            body.set_hexpand(True)
            if b["done"]:
                body.add_css_class("desc-done")
            r.append(body)
            return r
        cb = Gtk.CheckButton()
        cb.add_css_class("desc-check")
        body = lbl(b["text"], "desc-text")
        if b["done"]:
            body.add_css_class("desc-done")
        if hasattr(cb, "set_child"):
            cb.set_child(body)
        else:                                   # very old GTK4 -- plain label
            cb.set_label(b["text"])
        cb.set_active(b["done"])                # set before connecting
        cb.connect("toggled", lambda _w, tid=t["id"], i=idx: self._toggle_check(tid, i))
        return cb

    def _toggle_check(self, tid: str, idx: int):
        with Store().locked() as s:
            s.toggle_check(tid, idx)
        # rebuild after the signal has finished -- the widget emitting it is
        # about to be destroyed by reload()
        GLib.idle_add(self.reload)

    def _pomo_here(self, t: dict) -> str | None:
        """If the Pomodoro is on this task right now: "now" / "paused" /
        "break" (for the row badge). Read from the shared store only."""
        p = self.store.data.get("pomodoro") or {}
        if not (p.get("active") and p.get("task") == t["id"]) or t["completed_at"]:
            return None
        if p.get("phase") != "work":
            return "break"
        return "now" if p.get("cd_state") == "running" else "paused"

    def _dl_progress(self, t, ref) -> float:
        dl = parse_dt(t["deadline"])
        start = parse_dt(t["created_at"])
        if not dl or not start or dl <= start:
            return 0.0
        return min(1.0, max(0.0, (ref - start).total_seconds()
                            / (dl - start).total_seconds()))

    # -- actions --------------------------------------------------- #
    def _do(self, op: str, t: dict):
        tid = t["id"]
        with Store().locked() as s:
            if op == "pomodoro":
                pomo.start(s, tid)            # start on it, or move the running one
            elif op == "select":
                s.select(tid)
            elif op == "select_none":
                s.select(None)
            elif op == "complete":
                s.complete(tid)
            elif op == "reopen":
                s.reopen(tid)
            elif op == "delete":
                s.remove(tid)
        self.reload()

    def _edit(self, ttype: str, task: dict | None):
        Editor(self, ttype, task).present()   # Editor takes its transient parent from self.get_root()

    def _confirm_delete(self, t: dict):
        d = Gtk.AlertDialog()
        d.set_message(f"Delete “{t['title']}”?")
        d.set_detail("This cannot be undone.")
        d.set_buttons(["Cancel", "Delete"])
        d.set_cancel_button(0)
        d.set_default_button(0)

        def done(dlg, res):
            try:
                if dlg.choose_finish(res) == 1:
                    self._do("delete", t)
            except GLib.Error:
                pass
        d.choose(self.get_root(), None, done)

    def _load_css(self):
        if HOST_LOADS_CSS:
            return
        prov = Gtk.CssProvider()
        try:
            prov.load_from_string(_derived_css(CSS_PATH, "dashboard"))
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), prov,
                Gtk.STYLE_PROVIDER_PRIORITY_USER)
        except (GLib.Error, OSError):
            pass
