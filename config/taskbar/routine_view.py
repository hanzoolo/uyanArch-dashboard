"""The dashboard's Routine page ("Routine & stats"), one scroll: the Daily routine's items editor
at the top (2026-11-25), then the statistics sections (stats_page.py: Routine, Focus, Tasks,
Claude), each in a tinted container with its own range switch.

Overview's Daily routine column is for doing (tick, ▶) and shows each item's target; this page
is for deciding what the items are and what finishing each one means. Data is routine.json only,
through routine_core, with the same lock and the same "a day is written only on its own date"
rule.

Left, every item (paused ones dimmed) with its schedule and target, ↑/↓ and an add field.
Right, the selected item: name, **Done when** (its standing target), **Today** (a target for
today only, which the checklist shows instead), weekdays, a target per scheduled weekday (every
week; blank = Done when; 2026-11-26), Pomodoro minutes, pause, delete, and the last few days it
was due. Which target applies: today's own > that weekday's > Done when.

Safety, the patterns that keep the Overview list from crashing:

* Every edit runs after the click or key that asked for it (``_later``), inside ``locked()``.
* ``_building`` guards the signals GTK fires while the form is built (toggle, spin, selection).
* Text fields save on Enter or when focus leaves; before the form is rebuilt for another item,
  typed text is saved first (``_commit``), so nothing typed is lost.
* ``tick()`` (once a second, only while this page is on screen) reloads only when routine.json's
  mtime changes, and never rebuilds the form while one of its fields has the keyboard.
* No colour literals: list selection is GTK's themed navigation-sidebar, and the few classes in
  style.css set sizes only (or reuse the routine's existing themed classes).
"""
from __future__ import annotations

import traceback
from datetime import date, timedelta

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib, Pango  # noqa: E402

import routine_core as routine  # noqa: E402
from gui import hbox, vbox, btn  # noqa: E402


def _label(s="", css=None, ellipsize=False, xalign=0.0) -> Gtk.Label:
    w = Gtk.Label(label=s, xalign=xalign)
    for c in (css or "").split():
        w.add_css_class(c)
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.END)
        w.set_hexpand(True)
    return w


def _hint(s: str) -> Gtk.Label:
    """A field's hint beside it: wraps past 34 chars, so a long one doesn't set the page's
    minimum width (at Text size Large it pushed the page past the window, 2026-11-26)."""
    w = _label(s, "hint")
    w.set_wrap(True)
    w.set_width_chars(34)                   # its minimum too: measured narrower, it wrapped every
    w.set_max_width_chars(34)               # word and left an empty band under the form
    return w


def _later(fn, *args, **kw) -> None:
    GLib.idle_add(lambda: fn(*args, **kw) or False)


class ItemsView(Gtk.Box):
    """The items editor (the page's first block): the list on the left, the selected item's form
    on the right. Natural height, so the page scrolls as one."""
    LIST_WIDTH = 380
    FIELD_W = 640                       # 2026-11-26: was 460, the page had room to spare
    TIMER_W = 170                       # a weekday's timer cell (spinner + "min · usual"), taken from FIELD_W

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=48)
        self.r = routine.Routine()
        self.selected: str | None = None
        self._building = False
        self._mtime = None
        self._list_sig = self._form_sig = None
        self._fields: dict[str, tuple[Gtk.Entry, str]] = {}    # name -> (entry, text as built)
        self._confirm = None
        self._fit_after_frame = False

        # -- left: the items -------------------------------------------------- #
        left = vbox(10)
        left.set_size_request(self.LIST_WIDTH, -1)
        head = hbox(10, "stats-section-head")   # the same header look as the stats sections
        head.append(_label("Routine items", "stats-section-title"))
        self.count = _label("", "dash-legend-value")
        head.append(self.count)
        left.append(head)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("navigation-sidebar")
        self.listbox.add_css_class("routine-list")
        self.listbox.connect("row-selected", self._row_selected)
        # natural height (the page scrolls as one); its own scroll only past ~9 items (460 px)
        ls = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                max_content_height=460)
        ls.set_overlay_scrolling(False)
        ls.set_child(self.listbox)
        self._list_scroll = ls
        left.append(ls)
        self.adder = Gtk.Entry(placeholder_text="Add an item and press Enter")
        self.adder.add_css_class("routine-entry")
        self.adder.set_max_length(routine.MAX_TITLE)
        self.adder.connect("activate", lambda e: _later(self._add, e))
        left.append(self.adder)
        left.append(_label("New items are every day. Give each one a \"done when\".", "hint"))
        self.append(left)

        # -- right: the selected item ----------------------------------------- #
        self.form = vbox(14, "routine-form")
        self.form.set_hexpand(True)
        self.form.set_size_request(self.FIELD_W, -1)
        self.append(self.form)                  # natural height: no scroller inside the page's

        self.tick(force=True)

    # -- reading -------------------------------------------------------------- #
    def _typing(self) -> bool:
        root = self.get_root()
        f = root.get_focus() if root else None
        return isinstance(f, Gtk.Text) and f.is_ancestor(self.form)

    def tick(self, force=False) -> None:
        """Each second while this page is on screen (the dashboard calls it only then)."""
        try:
            if self._fit_after_frame and self.get_mapped() and self.get_width() > 0:   # laid out = styled
                # the page-scoped sizes (.routine-page in style.css) only apply once the page is in
                # the window and styled, after the build-time measurements: 2026-11-26
                self._fit_after_frame = False
                self._fit_list()
            m = routine.STORE.stat().st_mtime_ns if routine.STORE.exists() else None
            if m == self._mtime and not force:
                return
            self._mtime = m
            self.r.reload()
            self._fill_list()
            if force or not self._typing():
                self._fill_form()
        except Exception:
            traceback.print_exc()

    def select(self, rid: str | None, field: str | None = None) -> None:
        """Show an item (from Overview's target line), and put the cursor in a field."""
        self.tick(force=True)
        if rid and self.r.item(rid):
            self.selected = rid
            self._fill_list(force=True)
            self._fill_form(force=True)
        if field in self._fields:
            entry = self._fields[field][0]
            if not entry.get_sensitive():
                entry = self._fields["standing"][0]
            GLib.idle_add(lambda: entry.grab_focus() and False)

    # -- the list --------------------------------------------------------------- #
    def _list_signature(self) -> tuple:
        return (routine.today(), self.selected,
                tuple((i["id"], i["title"], tuple(i.get("days") or ()), i.get("enabled") is not False,
                       self.r.target_for(i)) for i in self.r.items))

    def _fill_list(self, force=False) -> None:
        if self.selected is None or not self.r.item(self.selected):
            self.selected = self.r.items[0]["id"] if self.r.items else None
        sig = self._list_signature()
        n = len(self.r.items)
        self.count.set_text(str(n) if n else "")
        if sig == self._list_sig and not force:
            return
        self._list_sig = sig
        self._building = True
        try:
            self.listbox.remove_all()
            today_ = routine.today()
            for item in self.r.items:
                row = Gtk.ListBoxRow()
                row.rid = item["id"]
                box = vbox(2, "routine-list-row")
                box.append(_label(item["title"], "dash-item routine-list-title", ellipsize=True))
                bits = [routine.schedule_text(item)]
                if item.get("enabled") is False:
                    bits.insert(0, "paused")
                elif not self.r.is_due(item, today_):
                    bits.append("not today")
                tgt = self.r.target_for(item)
                bits.append(tgt[0] if tgt else "no target")
                sub = _label(" · ".join(bits), "hint", ellipsize=True)
                if tgt is None:
                    sub.add_css_class("routine-missing")
                box.append(sub)
                if item.get("enabled") is False:
                    box.add_css_class("paused")
                row.set_child(box)
                self.listbox.append(row)
                if item["id"] == self.selected:
                    self.listbox.select_row(row)
            if not self.r.items:
                self.listbox.append(_label("No items yet: add one below.", "hint"))
        finally:
            self._building = False
        # show every row up to the cap (left alone, the page's scroller gave it far less); measured
        # again once styled, since the list's row padding isn't in the first measurement
        self._fit_list()
        GLib.idle_add(self._fit_list)
        self._fit_after_frame = True            # and once more after a drawn frame (see tick)

    def _fit_list(self) -> bool:
        self._list_scroll.set_min_content_height(
            min(460, self.listbox.measure(Gtk.Orientation.VERTICAL, -1)[1]))
        return False

    def _row_selected(self, _lb, row) -> None:
        if self._building or row is None or not hasattr(row, "rid") or row.rid == self.selected:
            return
        _later(self._switch, row.rid)

    def _switch(self, rid: str) -> None:
        self._commit()
        self.selected, self._confirm = rid, None
        self._fill_list(force=True)
        self._fill_form(force=True)

    # -- the form ---------------------------------------------------------------- #
    def _form_signature(self) -> tuple | None:
        item = self.r.item(self.selected)
        if item is None:
            return None
        return (routine.today(), repr(sorted(item.items())), self.r.today_target(item["id"]),
                tuple(self.r.day_log(item["id"], 7)), self._confirm == item["id"])

    def _fill_form(self, force=False) -> None:
        sig = self._form_signature()
        if sig == self._form_sig and not force:
            return
        self._form_sig = sig
        self._building = True
        try:
            self._fields = {}
            root = self.get_root()
            f = root.get_focus() if root else None
            if f is not None and f.is_ancestor(self.form):
                root.set_focus(None)            # focus leaves now, not mid-removal
            while (child := self.form.get_first_child()) is not None:
                self.form.remove(child)
            item = self.r.item(self.selected)
            if item is None:
                self.form.append(_label("Add an item on the left to start.", "hint"))
                return
            self._build_form(item)
        finally:
            self._building = False

    def _field(self, grid: Gtk.Grid, y: int, name: str, label: str, value: str, hint: str,
               placeholder: str, max_len: int, sensitive=True, extra: Gtk.Widget | None = None) -> None:
        """``extra`` (a weekday's timer, 2026-11-28) sits after the entry in the same column, which
        gives up its width, so the form is no wider."""
        grid.attach(_label(label, "routine-field"), 0, y, 1, 1)
        entry = Gtk.Entry(text=value, max_length=max_len, placeholder_text=placeholder)
        width = self.FIELD_W
        if extra is not None:
            extra.set_size_request(self.TIMER_W, -1)
            width -= self.TIMER_W + 10
        entry.set_size_request(width, -1)   # a readable field, not one stretched to the edge
        entry.add_css_class("routine-entry")
        entry.add_css_class("routine-form-entry")
        entry.set_sensitive(sensitive)
        entry.connect("activate", lambda _e: _later(self._commit))
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda _c: None if self._building else _later(self._commit))
        entry.add_controller(focus)
        self._fields[name] = (entry, value)
        if extra is not None:
            cell = hbox(10)
            cell.append(entry)
            cell.append(extra)
            grid.attach(cell, 1, y, 1, 1)
        else:
            grid.attach(entry, 1, y, 1, 1)
        grid.attach(_hint(hint), 2, y, 1, 1)

    def _build_form(self, item: dict) -> None:
        rid = item["id"]
        on = item.get("enabled") is not False
        due = self.r.is_due(item, routine.today())
        ids = [i["id"] for i in self.r.items]
        n = ids.index(rid)

        head = hbox(6)
        head.append(_label(item["title"], "routine-page-title", ellipsize=True))
        for glyph, tip, step in (("↑", "Move up", -1), ("↓", "Move down", 1)):
            b = btn(glyph, "dash-edit", on_click=lambda s_=step: _later(self._write, self.r.move, rid, s_),
                    tooltip=tip)
            b.set_sensitive(0 <= n + step < len(ids))
            head.append(b)
        head.append(btn("Pause" if on else "Resume", "dash-edit",
                        on_click=lambda: _later(self._write, self.r.set_enabled, rid, not on),
                        tooltip="Hide it from the checklist for now; its history stays"
                        if on else "Put it back on the checklist"))
        head.append(btn("Delete", "dash-edit", on_click=lambda: _later(self._ask_delete, rid),
                        tooltip="Remove it (past records are kept)"))
        self.form.append(head)

        if self._confirm == rid:
            strip = hbox(8, "routine-confirm")
            strip.append(_label(f"Delete “{item['title']}”? Past days keep their record.",
                                ellipsize=True))
            yes = btn("Delete", "dash-edit destructive-action",
                      on_click=lambda: _later(self._delete, rid))
            strip.append(yes)
            strip.append(btn("Cancel", "dash-edit", on_click=lambda: _later(self._ask_delete, None)))
            self.form.append(strip)
            GLib.idle_add(lambda: yes.grab_focus() and False)     # Enter goes ahead

        grid = Gtk.Grid(column_spacing=18, row_spacing=12)
        self._field(grid, 0, "title", "Name", item["title"], "", "", routine.MAX_TITLE)
        self._field(grid, 1, "standing", "Done when", item.get("target", ""),
                    "default for every day it's due", "e.g. 20 pages · 1 commit pushed · 30 min practice",
                    routine.MAX_TARGET)
        wk_today = due and self.r.weekday_target(item)   # an unscheduled day's is hidden
        self._field(grid, 2, "today", "Today", self.r.today_target(rid) if due else "",
                    "today only" if due else "paused" if not on else "not scheduled today",
                    "a target for today only (blank = "
                    + (f"{routine.WEEKDAYS[routine.weekday(routine.today())]}'s target)" if wk_today
                       else "done when)"), routine.MAX_TARGET, sensitive=due)

        grid.attach(_label("Days", "routine-field"), 0, 3, 1, 1)
        sched = hbox(5)
        days = set(item.get("days") or ())
        for d, name in enumerate(routine.WEEKDAYS):
            chip = Gtk.ToggleButton(label=name[0])
            chip.add_css_class("dash-day")
            chip.set_tooltip_text(name + (" · none picked = every day" if d == 0 else ""))
            chip.set_active(d in days)
            chip.connect("toggled", self._day_toggled, rid, d)
            sched.append(chip)
        grid.attach(sched, 1, 3, 1, 1)
        grid.attach(_hint(routine.schedule_text(item)), 2, 3, 1, 1)

        # a target per scheduled weekday, every week (2026-11-26); unscheduled days keep theirs, hidden
        # ... and a timer per weekday (2026-11-28): the day's effective minutes; set back to the
        # usual one and the override goes away (routine_core.set_weekly_minutes)
        weekly = item.get("weekly") if isinstance(item.get("weekly"), dict) else {}
        own_min = item.get("weekly_minutes") if isinstance(item.get("weekly_minutes"), dict) else {}
        y = 4
        for d in sorted(days) or range(7):
            text = weekly.get(str(d))
            mins = hbox(6)
            wspin = Gtk.SpinButton.new_with_range(0, routine.MAX_MINUTES, 5)
            wspin.add_css_class("dash-minutes")
            wspin.set_width_chars(3)            # up to 480: keeps the cell narrow
            wspin.set_value(routine.Routine.minutes_for(item, self._date_for(d)))
            wspin.set_tooltip_text(f"{routine.WEEKDAYS[d]}'s timer in minutes, every week; 0 = none. "
                                   "Set it to the usual minutes to follow them again")
            wspin.connect("value-changed", self._weekday_minutes_changed, rid, d)
            mins.append(wspin)
            own = str(d) in own_min
            mins.append(_label("own" if own else "usual", "hint"))   # not _hint: that reserves 34 chars
            self._field(grid, y, f"wd{d}", routine.WEEKDAYS[d], text if isinstance(text, str) else "",
                        "that weekday, every week" if y == 4 else "",
                        "blank = done when", routine.MAX_TARGET, extra=mins)
            y += 1

        grid.attach(_label("Timer", "routine-field"), 0, y, 1, 1)
        spin = Gtk.SpinButton.new_with_range(0, routine.MAX_MINUTES, 5)
        spin.add_css_class("dash-minutes")
        spin.set_value(item.get("minutes") or 0)
        spin.set_halign(Gtk.Align.START)
        spin.connect("value-changed", self._minutes_changed, rid)
        grid.attach(spin, 1, y, 1, 1)
        usual_hint = _hint("usual minutes, for days without their own · 0 = none")
        usual_hint.set_tooltip_text("Its Pomodoro length on weekdays without their own minutes; it "
                                    "ticks the item off when used up. 0 = no timer")
        grid.attach(usual_hint, 2, y, 1, 1)
        self.form.append(grid)

        self.form.append(_label("Recent · the last 7 days it was due", "dash-sub routine-recent-head"))
        log = self.r.day_log(rid, 7)
        if not log:
            self.form.append(_label("No days recorded yet.", "hint"))
        chips = hbox(12)                        # one row, oldest left; that day's target on hover
        for day, ticked, own in reversed(log):
            chip = vbox(2, "routine-day-chip" + (" done" if ticked else ""))
            when = date.fromisoformat(day)
            chip.append(_label(when.strftime("%a %-d"), "routine-recent-day", xalign=0.5))
            chip.append(_label("✓" if ticked else "·", "routine-recent-mark", xalign=0.5))
            chip.set_tooltip_text(when.strftime("%A %-d %B") + (" · done" if ticked else " · not done")
                                  + (f"\nTarget: {own}" if own else ""))
            chips.append(chip)
        self.form.append(chips)

    # -- changing ------------------------------------------------------------- #
    def _write(self, fn, *args) -> None:
        self._commit()          # typed text first: the rebuild below would drop it (a Days chip
        with self.r.locked():   # sits right above the weekday fields, 2026-11-26)
            fn(*args)
        self.tick(force=True)

    def _commit(self) -> None:
        """Save every field whose text was changed, in one locked write."""
        rid = self.selected
        changed = {k: e.get_text() for k, (e, old) in self._fields.items() if e.get_text() != old}
        if not rid or not changed or self.r.item(rid) is None:
            return
        if "title" in changed and not changed["title"].strip():
            del changed["title"]                # an emptied name is not saved
        with self.r.locked():
            if "title" in changed:
                self.r.rename(rid, changed["title"])
            if "standing" in changed:
                self.r.set_target(rid, changed["standing"])
            if "today" in changed and self.r.is_due(self.r.item(rid) or {}, routine.today()):
                self.r.set_today_target(rid, changed["today"])
            for k, text in changed.items():
                if k.startswith("wd"):
                    self.r.set_weekly_target(rid, int(k[2:]), text)
        for k in changed:                       # what is saved is now the field's baseline
            e, _old = self._fields[k]
            self._fields[k] = (e, e.get_text())
        self.r.reload()
        self._fill_list()
        if not self._typing():
            self._fill_form()
        else:
            self._form_sig = self._form_signature()

    def _day_toggled(self, chip: Gtk.ToggleButton, rid: str, day: int) -> None:
        if self._building:
            return
        days = set((self.r.item(rid) or {}).get("days") or ())
        (days.add if chip.get_active() else days.discard)(day)
        _later(self._write, self.r.set_schedule, rid, sorted(days))

    @staticmethod
    def _date_for(wd: int) -> str:
        """An ISO date with weekday ``wd`` (this week's), for minutes_for()."""
        t = date.today()
        return (t + timedelta(days=wd - t.weekday())).isoformat()

    def _weekday_minutes_changed(self, spin: Gtk.SpinButton, rid: str, wd: int) -> None:
        if self._building:                      # GTK fires this while the form is built
            return
        _later(self._write, self.r.set_weekly_minutes, rid, wd, spin.get_value_as_int())

    def _minutes_changed(self, spin: Gtk.SpinButton, rid: str) -> None:
        if self._building:                      # GTK fires this while the form is built
            return
        _later(self._write, self.r.set_minutes, rid, spin.get_value_as_int())

    def _add(self, entry: Gtk.Entry) -> None:
        title = entry.get_text()
        if not title.strip():
            return
        entry.set_text("")
        self._commit()
        with self.r.locked():
            item = self.r.add(title)
        if item:
            self.select(item["id"], "standing")  # straight to "what does done mean?"

    def _ask_delete(self, rid: str | None) -> None:
        self._commit()
        self._confirm = rid
        self._fill_form(force=True)

    def _delete(self, rid: str) -> None:
        self._confirm = None
        ids = [i["id"] for i in self.r.items]
        nxt = None
        if rid in ids and len(ids) > 1:
            k = ids.index(rid)
            nxt = ids[k + 1] if k + 1 < len(ids) else ids[k - 1]
        self._fields = {}                       # its typed text goes with it
        with self.r.locked():
            self.r.delete(rid)
        self.selected = nxt
        self.tick(force=True)


class RoutinePage(Gtk.Box):
    """One scroll (2026-11-25, evening): the Items editor, then the statistics sections in
    stats_page.ORDER (Routine, Focus, Tasks, Claude), each a tinted container with its own range
    switch. Built on the page's first visit; the dashboard ticks it only while it is on screen."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("dash-page")
        self.add_css_class("routine-page")
        import stats_page
        stats_page.install_css()
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.scroll.set_overlay_scrolling(False)    # a lane of its own beside the right-edge controls
        col = vbox(22, "stats-column")
        self.col = col
        self.items_box = vbox(0, "items-section")
        self.items = ItemsView()
        self.items_box.append(self.items)
        col.append(self.items_box)
        self.sections = {k: stats_page.SECTIONS[k]() for k in stats_page.ORDER}
        for s in self.sections.values():
            col.append(s)
        self.scroll.set_child(col)
        self.append(self.scroll)
        self.tick(force=True)

    # the dashboard's calls
    def tick(self, force=False) -> None:
        self.items.tick(force)
        for s in self.sections.values():
            s.tick(force)

    def select(self, rid: str | None, field: str | None = None) -> None:
        self.show_tab("items")
        self.items.select(rid, field)

    def show_tab(self, key: str) -> None:
        """Scroll to a section ("items", "routine", "focus", "tasks", "claude")."""
        target = self.items_box if key == "items" else self.sections.get(key)
        if target is None:
            return

        def go(tries=[0]):
            ok, b = target.compute_bounds(self.col)
            adj = self.scroll.get_vadjustment()
            if tries[0] < 20 and (not ok or (adj.get_upper() <= adj.get_page_size() and key != "items")):
                tries[0] += 1
                return True                    # not laid out yet: try again shortly (max ~1 s)
            if not ok:
                return False
            adj.set_value(max(0.0, min(b.get_y() - 8, adj.get_upper() - adj.get_page_size())))
            return False
        GLib.timeout_add(60, go)
