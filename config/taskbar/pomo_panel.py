"""Pomodoro timer strip + settings dialog, for the Tasks window (gui.py).

The strip sits above the task tabs and is always visible: phase, time left,
the task the Pomodoro is on and its session history, and the controls. It is
the old standalone Pomodoro window's timer card laid out horizontally; the
window itself (pomodoro.py) was retired when the two were combined.

The strip renders a ``pomodoro_core.view()`` dict it is handed -- the Tasks
window owns the refresh loop (one 250 ms tick for everything) -- and writes
through ``Store().locked()`` like every other part of the task system.
"""
from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib, Pango  # noqa: E402

import pomodoro_core as pomo  # noqa: E402
from pomodoro_core import Store, mmss, hm  # noqa: E402

IC_PLAY = ""       # nf-fa-play
IC_PAUSE = ""      # nf-fa-pause
IC_DONE = ""       # nf-fa-check
FILL, EMPTY = "▰", "▱"


def _lbl(text="", css="", xalign=0.0):
    w = Gtk.Label(label=text, xalign=xalign)
    for c in css.split():
        w.add_css_class(c)
    return w


def _btn(text, css, on_click, tooltip=None):
    b = Gtk.Button(label=text)
    for c in css.split():
        b.add_css_class(c)
    if tooltip:
        b.set_tooltip_text(tooltip)
    b.connect("clicked", lambda _b: on_click())
    return b


def _box(orient, sp, css=""):
    b = Gtk.Box(orientation=orient, spacing=sp)
    for c in css.split():
        b.add_css_class(c)
    return b


H, V = Gtk.Orientation.HORIZONTAL, Gtk.Orientation.VERTICAL


def pbar(frac: float, n: int = 40) -> str:
    k = max(0, min(n, round(frac * n)))
    return FILL * k + EMPTY * (n - k)


# --------------------------------------------------------------------------- #
class PomoStrip(Gtk.Box):
    """The timer, compact. ``on_change`` is called (on idle) after any change
    made from the strip, so the window can redraw everything at once."""

    def __init__(self, on_change):
        super().__init__(orientation=V, spacing=6)
        self.add_css_class("pomo-timer")
        self._on_change = on_change
        self._sessions_sig = None

        top = _box(H, 8)
        self.phase = _lbl("", "phase-badge")
        top.append(self.phase)
        top.append(Gtk.Box(hexpand=True))
        self.cycle = _lbl("", "cycle")
        top.append(self.cycle)
        self.append(top)

        mid = _box(H, 14)
        self.clock = _lbl("25:00", "pomo-clock")
        self.clock.set_valign(Gtk.Align.CENTER)
        mid.append(self.clock)

        info = _box(V, 3)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)
        cur = _box(H, 6)
        self.cur_label = _lbl("", "field-label")
        cur.append(self.cur_label)
        self.cur_title = _lbl("", "pomo-task-title")
        self.cur_title.set_ellipsize(Pango.EllipsizeMode.END)
        self.cur_title.set_max_width_chars(20)
        self.cur_title.set_hexpand(True)
        cur.append(self.cur_title)
        self.clear_btn = _btn("×", "pill small quiet",
                              lambda: self._mutate(lambda s: pomo.set_task(s, None)),
                              "Run without a task")
        self.clear_btn.set_valign(Gtk.Align.CENTER)
        cur.append(self.clear_btn)
        info.append(cur)
        self.sessions = _lbl("", "focus-line")
        self.sessions.set_ellipsize(Pango.EllipsizeMode.END)
        info.append(self.sessions)
        mid.append(info)

        ctl = _box(H, 6, "pomo-controls")
        ctl.set_valign(Gtk.Align.CENTER)
        self.primary = _btn("Start", "pill accent primary",
                            lambda: self._mutate(pomo.toggle))
        ctl.append(self.primary)
        self.skip_btn = _btn("Skip", "pill", lambda: self._mutate(pomo.skip),
                             "End this session now and move to the next one "
                             "(minutes worked still count)")
        ctl.append(self.skip_btn)
        self.reset_btn = _btn("Reset", "pill", lambda: self._mutate(pomo.reset),
                              "Restart this session from its full length")
        ctl.append(self.reset_btn)
        self.stop_btn = _btn("Stop", "pill danger", lambda: self._mutate(pomo.stop),
                             "End the Pomodoro (clears the Waybar capsule)")
        ctl.append(self.stop_btn)
        mid.append(ctl)
        self.append(mid)

        self.bar = _lbl("", "progress pomo-bar", xalign=0.0)
        self.bar.set_ellipsize(Pango.EllipsizeMode.END)
        self.append(self.bar)

    # -- render --------------------------------------------------------- #
    def update(self, v: dict) -> None:
        for c in ("idle", "work", "short", "long", "running", "paused"):
            self.remove_css_class(c)
        if v["active"]:
            self.add_css_class(v["phase"])
            self.add_css_class(v["state"])
            self.phase.set_label(v["label"].upper()
                                 + ("  ·  PAUSED" if v["state"] == "paused" else ""))
        else:
            self.add_css_class("idle")
            self.phase.set_label(f"READY  ·  {v['settings']['work'] // 60} MIN")
        self.clock.set_label(mmss(v["remaining"]))
        self.bar.set_label(pbar(v["progress"] if v["active"] else 0))
        self.cycle.set_label("●" * v["set_done"] + "○" * max(0, v["set_size"] - v["set_done"]))
        self.cycle.set_tooltip_text(
            f"Work sessions in this set — a long break follows the {v['set_size']}th")

        t = v["task"]
        on_break = v["active"] and v["phase"] != "work"
        self.cur_label.set_label("Up next" if on_break else "Working on")
        if t or v["routine"]:
            self.cur_title.set_label(t["title"] if t else f"{v['routine']['title']} · routine")
            self.cur_title.remove_css_class("subtle")
        else:
            self.cur_title.set_label("no task — 🍅 on a task row picks one")
            self.cur_title.add_css_class("subtle")
        self.clear_btn.set_visible(t is not None or v["routine"] is not None)
        self._render_sessions(v)

        if v["state"] == "running":
            self.primary.set_label("Pause")
        elif v["state"] == "paused" and not v["fresh"]:
            self.primary.set_label("Resume")
        else:
            self.primary.set_label("Start")
        for b in (self.skip_btn, self.reset_btn, self.stop_btn):
            b.set_sensitive(v["active"])

    def _render_sessions(self, v: dict) -> None:
        """The selected task's Pomodoros, on one line."""
        t, n = v["task"], v["sessions"]
        working = v["active"] and v["phase"] == "work"
        sig = (t["id"] if t else None, n, working, v["active"], v["state"])
        if sig == self._sessions_sig:
            return
        self._sessions_sig = sig
        if t is None:
            self.sessions.set_label("")
            self.sessions.set_visible(False)
            return
        self.sessions.set_visible(True)
        done = (" · ".join(f"{IC_DONE} {i}" for i in range(1, n + 1)) if n <= 3
                else f"{IC_DONE} 1–{n}")
        if working:
            glyph = IC_PAUSE if v["state"] == "paused" else IC_PLAY
            now_txt = f"{glyph} Pomodoro {n + 1} {v['state']}"
            text = f"{done}  ·  {now_txt}" if n else now_txt
        elif v["active"]:
            text = (f"{done}  ·  " if n else "") + f"Pomodoro {n + 1} after this break"
        else:
            text = (f"{done}  ·  {n} Pomodoro{'s' if n != 1 else ''} on this task"
                    if n else "No Pomodoros on this task yet")
        self.sessions.set_label(text)
        self.sessions.remove_css_class("live")
        if working and v["state"] == "running":
            self.sessions.add_css_class("live")

    # -- actions ---------------------------------------------------------- #
    def _mutate(self, fn) -> None:
        try:
            with Store().locked() as s:
                fn(s)
        except (KeyError, ValueError):
            pass
        GLib.idle_add(lambda: self._on_change() and False)


# --------------------------------------------------------------------------- #
class SettingsDialog(Gtk.Window):
    """Durations, long-break rhythm, daily goal, bar countdown, the reminder. Styled like the
    task editor (`card editor`); Cancel / Save pinned at the bottom."""

    def __init__(self, parent, on_saved):
        super().__init__(title="Pomodoro settings", transient_for=parent, modal=True)
        self.set_default_size(420, 640)
        self._on_saved = on_saved
        st = pomo.settings(Store())

        root = _box(V, 14, "card editor")
        for fn in (root.set_margin_top, root.set_margin_bottom,
                   root.set_margin_start, root.set_margin_end):
            fn(20)
        outer = _box(V, 0)
        shell = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        shell.set_child(root)
        outer.append(shell)
        self.set_child(outer)

        root.append(_lbl("Pomodoro settings", "title"))

        root.append(_lbl("Durations — minutes", "field-label"))
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.spins = {}
        rows = (("work", "Work", 1, 500), ("short", "Short break", 1, 60),
                ("long", "Long break", 1, 90))
        for i, (key, name, lo, hi) in enumerate(rows):
            grid.attach(_lbl(name, "setting-name"), 0, i, 1, 1)
            sp = Gtk.SpinButton.new_with_range(lo, hi, 1)
            sp.set_value(st[key] // 60)
            grid.attach(sp, 1, i, 1, 1)
            self.spins[key] = sp
        grid.attach(_lbl("Long break after", "setting-name"), 0, 3, 1, 1)
        self.spins["long_every"] = Gtk.SpinButton.new_with_range(1, 12, 1)
        self.spins["long_every"].set_value(st["long_every"])
        grid.attach(self.spins["long_every"], 1, 3, 1, 1)
        grid.attach(_lbl("work sessions", "hint"), 2, 3, 1, 1)
        root.append(grid)

        root.append(_lbl("Daily focus goal", "field-label"))
        goal = _box(H, 6)
        self.goal_h = Gtk.SpinButton.new_with_range(0, 16, 1)
        self.goal_h.set_value(st["goal"] // 3600)
        self.goal_m = Gtk.SpinButton.new_with_range(0, 55, 5)
        self.goal_m.set_value((st["goal"] % 3600) // 60)
        goal.append(self.goal_h)
        goal.append(_lbl("h", "setting-name"))
        goal.append(self.goal_m)
        goal.append(_lbl("min per day", "setting-name"))
        root.append(goal)
        root.append(_lbl("Days that reach the goal build your streak. 0 h 0 min "
                         "turns the streak off.", "hint"))

        self.countdown = Gtk.CheckButton(label="Show the work countdown on the bar")
        self.countdown.set_active(bool(st["show_countdown"]))
        root.append(self.countdown)
        root.append(_lbl("Off: the capsule shows WORK while you work. Breaks "
                         "always show the time left, alternating with the streak.",
                         "hint"))

        # "No Pomodoro running" reminder (nudge.py, 2026-11-28)
        root.append(_lbl("Reminder", "field-label"))
        self.remind = Gtk.CheckButton(label="Remind me when no Pomodoro is running")
        self.remind.set_active(bool(st["remind"]))
        root.append(self.remind)
        rg = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.remind_spins = {}
        for i, (key, name, lo, hi, step) in enumerate((
                ("remind_after", "First after", 5, 60, 5),
                ("remind_every", "Then every", 10, 120, 5))):
            rg.attach(_lbl(name, "setting-name"), 0, i, 1, 1)
            sp = Gtk.SpinButton.new_with_range(lo, hi, step)
            sp.set_value(st[key] // 60)
            rg.attach(sp, 1, i, 1, 1)
            rg.attach(_lbl("min at the keyboard" if i == 0 else "min, at most 6 a day", "hint"), 2, i, 1, 1)
            self.remind_spins[key] = sp
        hours = [f"{h % 12 or 12} {'AM' if h < 12 else 'PM'}" for h in range(24)]
        self.remind_hours = {}
        for i, (key, name) in enumerate((("remind_from", "From"), ("remind_until", "Until")), start=2):
            rg.attach(_lbl(name, "setting-name"), 0, i, 1, 1)
            dd = Gtk.DropDown.new_from_strings(hours)
            dd.set_selected(int(st[key]) // 60 % 24)
            rg.attach(dd, 1, i, 1, 1)
            self.remind_hours[key] = dd
        root.append(rg)
        root.append(_lbl("Only time at the keyboard counts: never during a Pomodoro or a break, "
                         "on the lock screen, after 5 idle minutes, outside these hours or in Do "
                         "Not Disturb. Click the notification to pick a task; right-click it for "
                         "an hour of quiet. The Focus stats show how many Pomodoros you started "
                         "on your own and how many after a reminder.", "hint"))
        for w in root:
            if isinstance(w, Gtk.Label) and "hint" in w.get_css_classes():
                w.set_wrap(True)

        self.error = _lbl("", "error-text")
        self.error.set_wrap(True)
        root.append(self.error)
        root.append(_lbl("New durations apply from the next phase; the running "
                         "one keeps its length.", "hint"))
        list(root)[-1].set_wrap(True)

        act = _box(H, 8, "editor-actions")
        act.set_halign(Gtk.Align.END)
        for fn in (act.set_margin_top, act.set_margin_bottom):
            fn(12)
        for fn in (act.set_margin_start, act.set_margin_end):
            fn(20)
        act.append(_btn("Cancel", "pill", self.close))
        save = _btn("Save", "pill accent", self._save)
        save.add_css_class("suggested-action")
        act.append(save)
        self.set_default_widget(save)
        outer.append(act)

        key = Gtk.EventControllerKey()
        key.connect("key-pressed",
                    lambda _c, k, *_: self.close() if k == Gdk.KEY_Escape else False)
        self.add_controller(key)

    def _save(self):
        kw = {k: int(sp.get_value()) * 60 for k, sp in self.spins.items() if k != "long_every"}
        kw["long_every"] = int(self.spins["long_every"].get_value())
        kw["goal"] = int(self.goal_h.get_value()) * 3600 + int(self.goal_m.get_value()) * 60
        kw["show_countdown"] = self.countdown.get_active()
        kw["remind"] = self.remind.get_active()
        st = pomo.settings(Store())
        for k, sp in self.remind_spins.items():
            kw[k] = int(sp.get_value()) * 60
        for k, dd in self.remind_hours.items():
            h = int(dd.get_selected())
            kw[k] = st[k] if h == int(st[k]) // 60 % 24 else h * 60   # untouched keeps its minutes
        try:
            with Store().locked() as s:
                pomo.set_settings(s, **kw)
        except ValueError as exc:
            self.error.set_label(str(exc))
            return
        self._on_saved()
        self.close()
