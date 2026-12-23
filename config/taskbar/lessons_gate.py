"""The lock in front of the dashboard's Lessons page (2026-12-22).

The rail shows a lock ("Private"), not the page's name. Opening it shows a password form; the
tree (lessontree_view.TreePage) is built only after the right password and is dropped again
when the page locks, so nothing of it stays on screen or in the widget tree:

    * leaving the page (another rail page, Ctrl+PageUp/Down)
    * the dashboard going off screen (another workspace)
    * LOCK in the page's header
    * the dashboard restarting (the unlocked state lives only in this process)

The first visit asks you to set the password (twice). "Change password" asks for the current
one first. Five wrong tries in a row wait 30 s before the next. Hashing runs in a thread
(~0.5 s, PBKDF2), never on the GTK thread. Store and caveats: lessons_lock.py (it is a screen
lock, not encryption; forgot it = delete ~/.local/share/taskbar/lessons-lock.json).
"""
from __future__ import annotations

import threading
import time
import traceback

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

import lessons_lock as lock_core  # noqa: E402
from gui import vbox  # noqa: E402

MAX_TRIES, WAIT_S = 5, 30
ICON_LOCKED, ICON_OPEN = "\U000F033E", "\U000F033F"     # nf-md-lock, nf-md-lock_open


def _label(text="", css="", wrap=False) -> Gtk.Label:
    w = Gtk.Label(label=text, xalign=0.5, justify=Gtk.Justification.CENTER)
    for c in css.split():
        w.add_css_class(c)
    if wrap:
        w.set_wrap(True)
        w.set_max_width_chars(42)      # the form stays a narrow column, not the hint's width
    return w


def _in_thread(work, done) -> None:
    """work() in a thread, then done(result) on the GTK thread; errors print, done gets None."""
    def run():
        try:
            res = work()
        except Exception:
            traceback.print_exc()
            res = None
        GLib.idle_add(lambda: done(res) and False)
    threading.Thread(target=run, daemon=True).start()


class GatePage(Gtk.Stack):
    def __init__(self, cfg: dict, open_uri, on_seen=None, on_state=None):
        super().__init__(hexpand=True, vexpand=True)
        self.set_transition_type(Gtk.StackTransitionType.NONE)
        self._cfg, self.open_uri = cfg, open_uri
        self.on_seen = on_seen or (lambda: None)
        self.on_state = on_state or (lambda locked: None)
        self.tree = None
        self._busy = False
        self._fails = 0
        self._wait_until = 0.0
        self._gen = 0                    # bumped by lock(): a check that started earlier is void
        self.mode = None
        self.form = vbox(12, "dash-page")
        self.form.set_halign(Gtk.Align.CENTER)
        self.form.set_valign(Gtk.Align.CENTER)
        self.form.set_size_request(340, -1)
        self.add_named(self.form, "locked")
        self._show_form("unlock" if lock_core.is_set() else "setup")

    # -- the form ---------------------------------------------------------------- #
    def _show_form(self, mode: str) -> None:
        """setup: new + confirm · unlock: password · change: current + new + confirm."""
        self.mode = mode
        f = self.form
        while (c := f.get_first_child()) is not None:
            f.remove(c)
        f.append(_label(ICON_LOCKED, "dash-count"))
        f.append(_label("PRIVATE", "dash-section-title"))
        hint = {"setup": "Set a password for this page. Only you will know it: it is stored as a "
                         "salted hash, never as text.",
                "unlock": "Enter your password.",
                "change": "Enter your current password, then the new one twice."}[mode]
        f.append(_label(hint, "hint", wrap=True))
        names = {"setup": ("New password", "Confirm"), "unlock": ("Password",),
                 "change": ("Current password", "New password", "Confirm")}[mode]
        self.entries = []
        for i, name in enumerate(names):
            e = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text=name, hexpand=True)
            e.add_css_class("routine-entry")
            e.connect("activate", lambda _e, i=i: self._next(i))
            f.append(e)
            self.entries.append(e)
        go = Gtk.Button(label={"setup": "Set password", "unlock": "Unlock",
                               "change": "Change password"}[mode])
        go.add_css_class("graph-chip")
        go.set_halign(Gtk.Align.CENTER)
        go.connect("clicked", lambda _b: self._submit())
        f.append(go)
        self.go = go
        self.status = _label("", "hint", wrap=True)
        f.append(self.status)
        if mode != "setup":
            other = Gtk.Button(label="Cancel" if mode == "change" else "Change password")
            other.add_css_class("graph-chip")
            other.set_halign(Gtk.Align.CENTER)
            other.connect("clicked", lambda _b: self._show_form("unlock" if mode == "change"
                                                                  else "change"))
            f.append(other)
        self.focus_entry()

    def focus_entry(self) -> bool:
        if self.tree is None and self.entries and self.get_mapped():
            self.entries[0].grab_focus()
        return False

    def _next(self, i: int) -> None:
        if i + 1 < len(self.entries):
            self.entries[i + 1].grab_focus()
        else:
            self._submit()

    def _say(self, text: str) -> None:
        self.status.set_text(text)

    def _clear(self) -> None:
        for e in self.entries:
            e.set_text("")

    def _submit(self) -> None:
        if self._busy:
            return
        wait = self._wait_until - time.monotonic()
        if wait > 0:
            self._say(f"Too many wrong tries: wait {int(wait) + 1} s.")
            return
        vals = [e.get_text() for e in self.entries]
        mode = self.mode
        if mode == "setup" and lock_core.is_set():      # set meanwhile (another window)
            self._show_form("unlock")
            return
        if mode in ("setup", "change"):
            new, again = vals[-2], vals[-1]
            if len(new) < lock_core.MIN_LENGTH:
                self._say(f"At least {lock_core.MIN_LENGTH} characters.")
                return
            if new != again:
                self._say("The two new passwords differ.")
                self.entries[-1].set_text("")
                return
        self._busy = True
        self.go.set_sensitive(False)
        self._say("checking…" if mode != "setup" else "saving…")

        def work():
            if mode == "setup":
                lock_core.set_password(vals[0])
                return True
            if not lock_core.check(vals[0]):
                return False
            if mode == "change":
                lock_core.set_password(vals[1])
            return True
        gen = self._gen
        _in_thread(work, lambda ok: self._done(mode, ok, gen))

    def _done(self, mode: str, ok, gen: int) -> None:
        self._busy = False
        self.go.set_sensitive(True)
        if gen != self._gen:
            # The page locked (left, off screen) while this ran: never open the tree on a
            # hidden page; it would show unlocked on the next visit (review 2026-12-22).
            self._show_form("unlock" if lock_core.is_set() else "setup")
            return
        if not ok:
            self._fails += 1
            self._clear()
            if self._fails >= MAX_TRIES:
                self._fails = 0
                self._wait_until = time.monotonic() + WAIT_S
                self._say(f"Wrong password. Too many tries: wait {WAIT_S} s.")
            else:
                self._say("Wrong password." if ok is False else "Couldn't save it (see the log).")
            self.focus_entry()
            return
        self._fails = 0
        self._clear()
        if mode == "change":
            self._show_form("unlock")
            self._say("Password changed.")
            return
        self._open()

    # -- open / lock ----------------------------------------------------------------- #
    def _open(self) -> None:
        import lessontree_view           # only after the password
        self.tree = lessontree_view.TreePage(self._cfg, self.open_uri, on_seen=self.on_seen,
                                             on_lock=self.lock)
        self.add_named(self.tree, "open")
        self.set_visible_child_name("open")
        self.tree.tick(force=True)
        self.on_state(False)
        GLib.idle_add(lambda: self.tree is not None and self.tree.canvas.grab_focus() and False)

    @property
    def unlocked(self) -> bool:
        return self.tree is not None

    def lock(self) -> None:
        """Hide the tree now; take it apart on the next idle (never remove a focused widget
        from inside a handler: the dashboard's "move focus before removing" rule)."""
        self._gen += 1
        tree, self.tree = self.tree, None
        if tree is None:
            if self.entries and any(e.get_text() for e in self.entries):
                self._clear()            # a half-typed password never waits for the next visitor
            if self.mode == "change" or self._busy:
                self._show_form("unlock" if lock_core.is_set() else "setup")
            return
        root = self.get_root()
        focus = root.get_focus() if root is not None else None
        if focus is not None and focus.is_ancestor(tree):
            root.set_focus(None)
        self._show_form("unlock" if lock_core.is_set() else "setup")
        self.set_visible_child_name("locked")
        self.on_state(True)
        GLib.idle_add(self._drop, tree)

    def _drop(self, tree) -> bool:
        try:
            tree.release()
            self.remove(tree)
            tree.run_dispose()
            tree.__dict__.clear()
        except Exception:
            traceback.print_exc()
        return False

    # -- from the dashboard ---------------------------------------------------------- #
    def tick(self, force=False) -> None:
        if self.tree is not None:
            self.tree.tick(force=force)

    def apply_config(self, cfg: dict) -> None:
        self._cfg = cfg
        if self.tree is not None:
            self.tree.apply_config(cfg)
