#!/usr/bin/env python3
"""SUPER+SHIFT+N: add a lesson (lessons_form in a small window of its own).

Adds only: it never lists the lessons you have, so it needs no password (the Lessons page
behind the dashboard's clock is where they are read and edited). Saving closes it and a
notification says where the lesson went. A second SUPER+SHIFT+N while it is open brings it
back to the front instead of opening another.

Floats centred (hyprland.conf: dev.taskbar.LessonAdd). GSK_RENDERER=cairo like every
long-lived GTK4 window here. Tests: LESSON_ADD_APP_ID overrides the app id (a real id would
reach the live window), LESSONS_DIR the folder.
"""
import os
import subprocess
import sys

os.environ.setdefault("GSK_RENDERER", "cairo")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import gi  # noqa: E402
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

import gui  # noqa: E402
from lessons_form import LessonForm  # noqa: E402

APP_ID = os.environ.get("LESSON_ADD_APP_ID", "dev.taskbar.LessonAdd")


def notify(text: str) -> None:
    try:
        subprocess.Popen(["notify-send", "-a", "Lessons", "-u", "low", "-i", "document-save",
                          text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None

    def do_activate(self):
        if self.win is not None:
            self.win.present()
            self.form.focus_first()
            return
        prov = Gtk.CssProvider()
        try:
            prov.load_from_string(gui._derived_css(gui.CSS_PATH, "dashboard"))
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_USER)
        except (GLib.Error, OSError):
            pass
        self.win = Gtk.ApplicationWindow(application=self, title="New lesson")
        self.win.set_default_size(760, 760)
        self.form = LessonForm(on_done=self._done, on_cancel=self._quit)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        page.add_css_class("dash-page")
        page.append(self.form)
        self.form.set_vexpand(True)
        self.win.set_child(page)
        self.win.connect("close-request", self._closing)
        self.win.present()
        self.form.focus_first()

    def _closing(self, _w):
        # the window's own close (SUPER+Q, the titlebar) goes through the form's dirty check
        if self.form.dirty() and not self.form._armed_discard:
            self.form.cancel()
            return True
        return False

    def _done(self, msg: str, _path=None):
        notify(msg)
        self._quit()

    def _quit(self):
        self.win.destroy()          # not close(): that would ask about unsaved text again
        self.quit()


if __name__ == "__main__":
    sys.exit(App().run(sys.argv[:1]))
