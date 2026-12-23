"""Overview's APPS view: running apps, what they hold in memory, and a way to close them.

Nothing here reads /proc. The reading is done by a child process,
``controlpanel/sysadmin/procwatch.py``, which is the Applications window's own Running code
(attribution, PSS, protection, pidfd signalling). That process starts only when APPS is shown,
pauses when it is not, and is ended APPS_RELEASE_S after it was last shown. Its memory (the
catalog and the sampler, about 50 MiB) then goes back to the system, which it would not do if
it had been loaded into the dashboard itself.

Closing always asks first. It closes the windows, then sends SIGTERM. Force quit is offered,
behind a second question, only if something survives.
"""
import json
import os
import sys
import time
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from charts import Meter  # noqa: E402
from gui import FocusBox, activatable, hbox, lbl, vbox  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CONTROLPANEL = os.path.join(os.path.dirname(HERE), "controlpanel")
APPS_RELEASE_S = 60          # away from APPS this long: the reader process ends
GONE_TEXT = "The process reader stopped. Switch to another view and back to restart it."
SORTS = (("mem", "MEMORY", "Most memory first"), ("cpu", "CPU", "Busiest first"),
         ("name", "NAME", "A to Z"))


def text(s="", css=None, ellipsize=False, xalign=0.0):
    w = lbl(s, css, xalign)
    w.set_wrap(False)
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.END)
        w.set_hexpand(True)
    return w


def size(b) -> str:
    if b is None:
        return "—"
    if b >= 1 << 30:
        return f"{b / (1 << 30):.1f} GiB"
    return f"{b / (1 << 20):.0f} MiB"


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 'es' if word.endswith('ss') else 's'}"


def running_for(started: float | None, now: float | None = None) -> str:
    """'since 8:50 PM · 2 h 14 min'; another day's start names the day instead."""
    if not started:
        return ""
    now = now or time.time()
    secs = max(0, int(now - started))
    d, rem = divmod(secs, 86400)
    h, m = rem // 3600, rem % 3600 // 60
    span = f"{d} d {h} h" if d else f"{h} h {m} min" if h else f"{m} min"
    at = datetime.fromtimestamp(started)
    when = at.strftime("%-I:%M %p") if at.date() == datetime.fromtimestamp(now).date() \
        else at.strftime("%b %-d, %-I:%M %p")
    return f"running since {when} · {span}"


def set_icon(img: Gtk.Image, name: str | None) -> None:
    theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
    if name and name.startswith("/") and os.path.exists(name):
        img.set_from_gicon(Gio.FileIcon.new(Gio.File.new_for_path(name)))
    elif name and theme.has_icon(name):
        img.set_from_icon_name(name)
    else:
        img.set_from_icon_name("application-x-executable")


# --------------------------------------------------------------------------- #
# the reader process                                                           #
# --------------------------------------------------------------------------- #
class AppsWatch:
    """Owns procwatch: start, pause, resume, end. Everything runs on the main loop (async line
    reads, small blocking writes into a pipe), so the dashboard gains no thread."""

    def __init__(self, on_message):
        self.on_message = on_message
        self.proc = None
        self.paused = False
        self.paused_at = None
        self.failed = False          # it died: no respawn until the view is really left and reopened
        self._cancel = None
        self._replies = {}
        self._next_id = 0

    @property
    def alive(self) -> bool:
        return self.proc is not None

    def activate(self) -> None:
        if self.proc is None:
            if not self.failed:      # Hyprland events call this often; a crash must not loop
                self._spawn()
        elif self.paused:
            self.paused, self.paused_at = False, None
            self._send({"op": "resume"})

    def pause(self) -> None:
        self.failed = False          # leaving the view is the "try again" after a crash
        if self.proc is not None and not self.paused:
            self.paused, self.paused_at = True, time.monotonic()
            self._send({"op": "pause"})

    def release_if_idle(self, after: float = APPS_RELEASE_S) -> bool:
        if self.proc is not None and self.paused and time.monotonic() - self.paused_at >= after:
            self.stop()
            return True
        return False

    def stop(self) -> None:
        """Close its stdin: it ends by itself. Killed if it has not within 3 s."""
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if self._cancel:
            self._cancel.cancel()
        self._abandon("the process reader was stopped")
        try:
            proc.get_stdin_pipe().close(None)
        except GLib.Error:
            pass
        # force_exit does nothing once it has exited (get_if_exited would warn while it runs)
        GLib.timeout_add_seconds(3, lambda: proc.force_exit() or False)

    def request(self, op: str, key: str, done) -> None:
        """Ask the reader to act; ``done(reply)`` is always called, once."""
        if self.proc is None:
            done(self._refusal(key, "the process reader had stopped; open APPS and try again"))
            return
        self._next_id += 1
        self._replies[self._next_id] = done
        self._send({"op": op, "key": key, "id": self._next_id})

    @staticmethod
    def _refusal(key, why) -> dict:
        return {"t": "reply", "key": key, "alive": 0, "refused": [why], "gone": False}

    def _abandon(self, why: str) -> None:
        """Answer every request still waiting: the reader will not."""
        waiting, self._replies = self._replies, {}
        for done in waiting.values():
            done(self._refusal(None, why))

    def _spawn(self) -> None:
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE)
        launcher.set_cwd(CONTROLPANEL)
        launcher.setenv("PYTHONDONTWRITEBYTECODE", "1", True)
        try:
            self.proc = launcher.spawnv([sys.executable, "-m", "sysadmin.procwatch",
                                         "--protect-pid", str(os.getpid())])
        except GLib.Error as e:
            self.proc = None
            self.on_message({"t": "error", "text": f"could not start the process reader: {e.message}"})
            return
        self.paused, self.paused_at = False, None
        self._cancel = Gio.Cancellable()
        stream = Gio.DataInputStream.new(self.proc.get_stdout_pipe())
        self._read(stream, self.proc, self._cancel)

    def _read(self, stream, proc, cancel) -> None:
        stream.read_line_async(GLib.PRIORITY_DEFAULT, cancel, self._line, (stream, proc, cancel))

    def _line(self, stream, res, ctx) -> None:
        _s, proc, cancel = ctx
        try:
            line, _n = stream.read_line_finish_utf8(res)
        except GLib.Error:
            return                                   # cancelled: stop() already let it go
        if proc is not self.proc:
            return
        if line is None:                             # it exited without being asked
            self.proc, self.failed = None, True
            self._abandon("the process reader stopped")
            self.on_message({"t": "gone"})
            return
        try:
            msg = json.loads(line)
        except ValueError:
            msg = None
        if msg:
            if msg.get("t") == "reply":
                done = self._replies.pop(msg.get("id"), None)
                if done:
                    done(msg)
            else:
                self.on_message(msg)
        self._read(stream, proc, cancel)

    def _send(self, obj) -> None:
        if self.proc is None:
            return
        try:
            self.proc.get_stdin_pipe().write_all((json.dumps(obj) + "\n").encode(), None)
        except GLib.Error:
            pass


# --------------------------------------------------------------------------- #
# the view                                                                     #
# --------------------------------------------------------------------------- #
class AppRow(Gtk.Box):
    """Icon, name, counts, CPU, memory, Close; a memory-share bar; details on a click."""

    def __init__(self, view: "AppsView"):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.view, self.g = view, None
        top = hbox(10)
        info = FocusBox(Gtk.Orientation.HORIZONTAL, 10)       # Tab / arrows land on the row
        info.set_hexpand(True)
        info.set_cursor_from_name("pointer")
        info.set_tooltip_text("Show windows and details")
        self.img = Gtk.Image(pixel_size=22)
        info.append(self.img)
        names = vbox(0)
        names.set_hexpand(True)
        self.name = text("", "dash-item", ellipsize=True)
        self.sub = text("", "hint", ellipsize=True)
        names.append(self.name)
        names.append(self.sub)
        info.append(names)
        self.cpu = text("", "subtle", xalign=1.0)
        self.cpu.set_width_chars(6)
        self.mem = text("", "dash-item", xalign=1.0)
        self.mem.set_width_chars(8)
        info.append(self.cpu)
        info.append(self.mem)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a: self.view.toggle(self.g["key"]))
        info.add_controller(click)
        # keyboard (2026-11-28): Enter or Space opens the row like a click
        activatable(info, lambda: self.view.toggle(self.g["key"]))
        top.append(info)
        self.close = Gtk.Button(label="Close")
        self.close.add_css_class("dash-edit")
        self.close.set_valign(Gtk.Align.CENTER)
        self.close.connect("clicked", lambda _b: self.view.ask_close(self.g))
        top.append(self.close)
        self.append(top)
        self.bar = Meter(height=4, bar=3)
        self.append(self.bar)
        self.details = vbox(2)
        self.details.set_margin_start(32)
        self.details.set_margin_top(2)
        self.details.set_visible(False)
        self.append(self.details)
        self._details_sig = None
        self._icon = False                           # never set yet (None is a real value)

    def update(self, g: dict, total: int | None, colour, open_: bool, busy: bool) -> None:
        self.g = g
        self.name.set_text(g["name"])
        if g["icon"] != self._icon:
            self._icon = g["icon"]
            set_icon(self.img, g["icon"])
        bits = []
        if g["windows"]:
            bits.append(plural(len(g["windows"]), "window"))
        bits.append(plural(g["count"], "process"))
        self.sub.set_text(" · ".join(bits))
        self.cpu.set_text("…" if g["cpu"] is None else f"{g['cpu']:.0f}%" if g["cpu"] >= 10
                          else f"{g['cpu']:.1f}%")
        self.cpu.set_tooltip_text("CPU, percent of one core: a busy app can pass 100 %")
        m = g["memory"]
        self.mem.set_text(size(m["value"]))
        kind = {"pss": "PSS", "partial": "PSS (partial)", "rss": "RSS"}.get(m["kind"], m["kind"])
        self.mem.set_tooltip_text(f"{kind}: {m['note']}")
        share = (m["value"] or 0) / total if total else 0
        self.bar.set(share, colour)
        self.bar.set_tooltip_text(f"{share * 100:.1f} % of your RAM")
        closable = not g["protected"] and g["own"] and not busy
        self.close.set_sensitive(closable)
        self.close.set_label("Closing…" if busy else "Close")
        self.close.set_tooltip_text(
            f"Cannot be closed from here: {g['protected']}" if g["protected"]
            else "Ask it to close. Force quit is offered only if it does not.")
        self.details.set_visible(open_)
        if open_:
            self._fill_details(g)

    def _fill_details(self, g: dict) -> None:
        wins = [(w.get("workspace", ""), w.get("title") or w.get("class", ""), w.get("address", ""))
                for w in g["windows"]]
        sig = (tuple(wins), g["exe"], g["source"], int(g["started"] or 0), int(time.time() // 60))
        if sig == self._details_sig:
            return
        self._details_sig = sig
        while (child := self.details.get_first_child()) is not None:
            self.details.remove(child)
        for ws, title, address in wins:
            b = Gtk.Button()
            b.add_css_class("note-act")
            b.set_halign(Gtk.Align.START)
            b.set_child(text(f"{('ws ' + ws + ' · ') if ws else ''}{title}", ellipsize=True))
            b.set_tooltip_text("Go to this window")
            b.connect("clicked", lambda _b, a=address: self.view.focus(a))
            self.details.append(b)
        if g["started"]:
            self.details.append(text(running_for(g["started"]), "hint", ellipsize=True))
        where = " · ".join(x for x in (g["source"], g["exe"]) if x)
        if where:
            line = text(where, "hint", ellipsize=True)
            line.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            line.set_tooltip_text(where)
            self.details.append(line)


class AppsView(Gtk.Box):
    """Built empty and cheap: rows appear only from the reader's samples."""

    def __init__(self, gap, tabs_cls, colour):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=gap(10))
        self.set_vexpand(True)
        self.colour = colour
        self.watch = AppsWatch(self.on_message)
        self.rows: dict[str, AppRow] = {}
        self.open: set[str] = set()
        self.busy: set[str] = set()
        self.sort = "mem"
        self.last = None

        head = hbox(12)
        self.summary = text("Running apps", "dash-label", ellipsize=True)
        head.append(self.summary)
        self.sorts = tabs_cls(SORTS, colour, self._sort)
        self.sorts.choose(self.sort)
        head.append(self.sorts)
        self.append(head)
        self.status = text("", "hint", ellipsize=True)
        self.status.set_visible(False)
        self.append(self.status)

        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.scroll.set_overlay_scrolling(False)     # an overlay bar would cover the Close buttons
        self.scroll.set_propagate_natural_height(False)
        self.scroll.set_min_content_height(160)
        self.list = vbox(gap(10))
        self.list.set_margin_end(6)
        self.scroll.set_child(self.list)
        self.append(self.scroll)
        self.loading = text("Reading running apps…", "hint")
        self.list.append(self.loading)

        foot = hbox(8)
        self.hidden = text("", "hint", ellipsize=True)
        foot.append(self.hidden)
        more = Gtk.Button(label="Open Applications")
        more.add_css_class("note-act")
        more.set_tooltip_text("Everything running, including session and system processes")
        more.connect("clicked", lambda _b: self._open_applications())
        foot.append(more)
        self.append(foot)

    # -- lifecycle (the Dashboard decides; see Dashboard._apps_sync) ---------- #
    def set_active(self, on: bool) -> None:
        if on:
            if not self.watch.alive:
                self.loading.set_visible(True)
            self.watch.activate()
        else:
            self.watch.pause()

    def release_if_idle(self) -> None:
        if self.watch.release_if_idle():
            self._reset()

    def _reset(self) -> None:
        """No reader: show nothing rather than numbers that are no longer true."""
        self.last = None
        self.busy.clear()
        for key in list(self.rows):
            self.list.remove(self.rows.pop(key))      # drawn from scratch next time
        self.summary.set_text("Running apps")
        self.summary.set_tooltip_text(None)
        self.hidden.set_text("")
        self.loading.set_visible(True)

    # -- data ------------------------------------------------------------------ #
    def on_message(self, msg: dict) -> None:
        t = msg.get("t")
        if t == "loading" and self.status.get_text() == GONE_TEXT:
            self._say("")                            # restarted: that message no longer holds
        elif t == "sample":
            self.last = msg
            self.loading.set_visible(False)
            self._show()
        elif t == "error":
            self._say(f"✗ {msg['text']}")
        elif t == "gone":
            self._reset()
            self.loading.set_visible(False)
            self._say(GONE_TEXT, keep=True)

    def _sort(self, key: str) -> None:
        self.sort = key
        self.sorts.choose(key)
        if self.last:
            self._show()

    def _show(self) -> None:
        msg = self.last
        apps = list(msg["apps"])
        if self.sort == "cpu":
            apps.sort(key=lambda g: -(g["cpu"] or 0))
        elif self.sort == "name":
            apps.sort(key=lambda g: g["name"].lower())
        total = msg["mem"].get("total")
        used = msg["mem"].get("used")
        held = sum(g["memory"]["value"] or 0 for g in apps)
        self.summary.set_text(f"Apps {size(held)} · RAM {size(used)} / {size(total)}")
        self.summary.set_tooltip_text(
            "Apps: the memory of the apps listed below (PSS, so shared pages count once). "
            "RAM in use also includes the kernel, caches it cannot drop, and session processes.")
        self.hidden.set_text(f"{msg['hidden']} session and system groups not listed")
        self.hidden.set_hexpand(True)
        seen, prev = set(), None
        for g in apps:
            key = g["key"]
            seen.add(key)
            row = self.rows.get(key)
            if row is None:
                row = self.rows[key] = AppRow(self)
                self.list.append(row)
            row.update(g, total, self.colour, key in self.open, key in self.busy)
            self.list.reorder_child_after(row, prev)
            prev = row
        for key in [k for k in self.rows if k not in seen]:
            self.list.remove(self.rows.pop(key))
            self.open.discard(key)

    def toggle(self, key: str) -> None:
        (self.open.discard if key in self.open else self.open.add)(key)
        if self.last:
            self._show()

    def _say(self, s: str, keep: bool = False) -> None:
        """A result line; it clears itself after 10 s unless something newer replaced it."""
        self.status.set_text(s)
        self.status.set_visible(bool(s))
        if s and not keep:
            GLib.timeout_add_seconds(10, lambda: (self.status.get_text() == s
                                                  and self._say("")) and False)

    # -- actions --------------------------------------------------------------- #
    @staticmethod
    def _hyprctl(*args: str) -> None:
        """Fire and forget; Gio reaps the child, so no zombie is left behind."""
        try:
            Gio.Subprocess.new(["hyprctl", "dispatch", *args],
                               Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE)
        except GLib.Error:
            pass

    def focus(self, address: str) -> None:
        if address:
            self._hyprctl("focuswindow", f"address:{address}")

    def _open_applications(self) -> None:
        self._hyprctl("exec", f"{os.path.join(CONTROLPANEL, 'applications')} --view running")

    def _ask(self, message: str, detail: str, buttons: list[str], then) -> None:
        d = Gtk.AlertDialog()
        d.set_message(message)
        d.set_detail(detail)
        d.set_buttons(buttons)
        d.set_cancel_button(0)
        d.set_default_button(0)

        def done(dlg, res):
            try:
                if dlg.choose_finish(res) == 1:
                    then()
            except GLib.Error:
                pass                                 # dismissed: same as Cancel
        d.choose(self.get_root(), None, done)

    def ask_close(self, g: dict) -> None:
        w, n = len(g["windows"]), g["count"]
        how = (f"{plural(w, 'window')} will be asked to close, then {plural(n, 'process')} stopped "
               "normally." if w else f"{plural(n, 'process')} will be asked to stop.")
        extra = "\n\nPrograms running inside it (a terminal's shells and commands) will end too." \
            if g["terminal"] else ""
        self._ask(f"Close {g['name']}?", f"{how} The app can save its work first.{extra}",
                  ["Cancel", "Close"], lambda: self._close(g))

    def _close(self, g: dict) -> None:
        key, name = g["key"], g["name"]
        self.busy.add(key)
        self._say(f"closing {name}…", keep=True)
        if self.last:
            self._show()
        self.watch.request("close", key, lambda r: self._closed(key, name, r))

    def _closed(self, key: str, name: str, r: dict) -> None:
        self.busy.discard(key)
        if r.get("gone"):
            self._say(f"✓ {name} had already closed")
        elif r["refused"] and not r["alive"]:
            self._say(f"✗ {name} was not closed: {r['refused'][0]}")
        elif not r["alive"]:
            self._say(f"✓ {name} closed")
        else:
            n = r["alive"]
            self._say(f"{name}: {plural(n, 'process')} still running", keep=True)
            self._ask(f"{name} did not close",
                      f"{plural(n, 'process')} ignored the request. Force quit stops "
                      f"{'it' if n == 1 else 'them'} immediately: anything unsaved is lost, and the "
                      "app gets no chance to clean up.",
                      ["Keep running", "Force quit"], lambda: self._force(key, name))

    def _force(self, key: str, name: str) -> None:
        self.busy.add(key)
        self._say(f"force quitting {name}…", keep=True)
        self.watch.request("force", key, lambda r: self._forced(key, name, r))

    def _forced(self, key: str, name: str, r: dict) -> None:
        self.busy.discard(key)
        if r.get("gone"):
            self._say(f"✓ {name} had already stopped")
        elif r["alive"] or r["refused"]:
            self._say(f"✗ {name}: {r['refused'][0] if r['refused'] else 'still running'}")
        else:
            self._say(f"✓ {name} stopped")
