"""Overview's lesson slideshow: in the header row, between the timer and the status.

    Sunday, 20 December · 9:49 PM      ▶ Work 25:00        WORK  Read the error message  INBOX 3   ● status

It lives in the header, not a row of its own: Overview is tuned to fit the window
(1027 of 1028 px at 1908x1028), and a row would make it scroll (2026-12-20). So only the
title shows; hovering shows its place in the round (2 of 5) and focus.

Only the line is public (2026-12-22): the bullets, the source and the inbox are behind the
Lessons page's password. A click on the line or INBOX n does nothing (open_private is
unset): the page's only door is a double-click on the date/clock, so nothing here hints at it. Branches switched off in Settings › Dashboard › Lessons (Relationships by
default) never show here: lessons_core.surfaced().

A slideshow (the user, 2026-12-23; before, one lesson a day with a ✓ to mark it seen): every
SLIDE_S seconds the next lesson fades in, each once per round (lessons_core.rotation: shuffled,
focus lessons first). It waits while the pointer is on it. Showing a lesson never marks it seen,
and there is no button here; Mark seen is on the Lessons page. One lesson = it just stays.
INBOX n appears while items wait for review (accepted or rejected on the Lessons page). With no
lesson to show, INBOX n is all there is (2026-12-23). Writes nothing.

Cheap at rest: the folder is re-read once a minute from Overview.tick, which also calls step()
each second; no timer of its own, so nothing moves while the dashboard is off screen. Nothing
here may raise into tick (a GLib callback that raises is dropped).
"""
from __future__ import annotations

import time
import traceback
import urllib.parse

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango  # noqa: E402

import lessons_core as core  # noqa: E402
from gui import FocusBox, activatable  # noqa: E402

SLIDE_S = 20                 # seconds each lesson stays
FADE_MS = 400                # crossfade to the next (none with Animations off)
TITLE_CHARS = 44             # the header's spare width; longer titles end in …
# No branch colour here (2026-12-20): a coloured "● WORK" beside the status line's
# "● storage nearly full" read as a second alert (Work's amber was the warning amber, pixel
# for pixel). The branch is written out instead; the colours live on the Lessons page
# (lessontree_view).


def _label(css: str, ellipsize=False) -> Gtk.Label:
    w = Gtk.Label(xalign=0.0)
    w.set_single_line_mode(True)
    for c in css.split():
        w.add_css_class(c)
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.END)
        w.set_hexpand(True)
    return w


class _Slide(Gtk.Box):
    """One face of the slideshow: BRANCH  title. Two of them take turns, so one can fade
    into the other."""

    def __init__(self):
        super().__init__(spacing=12)
        self.set_halign(Gtk.Align.END)             # beside INBOX / the status, also mid-fade
        self.branch = _label("dash-label")
        self.title = _label("dash-reading", ellipsize=True)
        self.title.set_hexpand(False)
        self.title.set_max_width_chars(TITLE_CHARS)
        self.append(self.branch)
        self.append(self.title)

    def show_lesson(self, l: core.Lesson) -> None:
        self.branch.set_label(l.branch.upper())
        self.title.set_label(core.plain(l.title))


class LessonLine(Gtk.Box):
    def __init__(self, open_uri=None):
        super().__init__(spacing=12)
        self.add_css_class("dash-lesson")
        self.open_uri = open_uri               # Dashboard.open_uri, set after construction
        self.open_private = None               # Dashboard: goto("lessons"), the password page
        self._lessons: list[core.Lesson] = []  # what may show here, as of the last refresh
        self._round: list[str] = []            # this round's lesson ids, in order
        self._lesson: core.Lesson | None = None
        self._since = 0.0                      # when the current one came up (monotonic)

        self.body = FocusBox(spacing=0)
        self.slides = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                                transition_duration=FADE_MS, hhomogeneous=False)
        self._faces = (_Slide(), _Slide())
        for face in self._faces:
            self.slides.add_child(face)
        self.body.append(self.slides)
        self.hover = Gtk.EventControllerMotion()
        self.body.add_controller(self.hover)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a: self._open_lesson())
        self.body.add_controller(click)
        activatable(self.body, self._open_lesson)
        self.append(self.body)

        self.inbox = FocusBox(spacing=0)
        self.inbox_lbl = _label("dash-label")
        self.inbox.append(self.inbox_lbl)
        iclick = Gtk.GestureClick()
        iclick.connect("released", lambda *_a: self._open_inbox())
        self.inbox.add_controller(iclick)
        activatable(self.inbox, self._open_inbox)
        self.append(self.inbox)

    # -- reading ------------------------------------------------------------------------ #
    def refresh(self) -> None:
        try:
            self._refresh()
        except Exception:                                   # noqa: BLE001 - see module doc
            traceback.print_exc()

    def _refresh(self) -> None:
        self._lessons = core.surfaced(core.scan())    # e.g. Relationships stays on the private page
        by_id = {l.id: l for l in self._lessons}
        same = by_id.get(self._lesson.id) if self._lesson else None
        if same is not None:                   # still there: keep it, with any edit to it
            self._lesson = same
            self._face().show_lesson(same)
            self._tip()
        else:
            self._next(fade=False)
        n = core.inbox_count()
        self.inbox_lbl.set_label(f"INBOX {n}")
        self.inbox.set_tooltip_text(f"{n} waiting for review")
        self.inbox.set_visible(n > 0)

    # -- the slideshow ------------------------------------------------------------------ #
    def step(self) -> None:
        """Each second from Overview.tick: the next lesson once this one has had its time."""
        try:
            if (len(self._lessons) > 1 and not self.hover.contains_pointer()
                    and time.monotonic() - self._since >= SLIDE_S):
                self._next()
        except Exception:                                   # noqa: BLE001 - see module doc
            traceback.print_exc()

    def set_animations(self, on: bool) -> None:
        self.slides.set_transition_type(Gtk.StackTransitionType.CROSSFADE if on
                                        else Gtk.StackTransitionType.NONE)

    def _face(self) -> _Slide:
        return self.slides.get_visible_child() or self._faces[0]

    def _next(self, fade=True) -> None:
        by_id = {l.id: l for l in self._lessons}
        was = self._lesson.id if self._lesson else None
        at = self._round.index(was) + 1 if was in self._round else 0
        lid = next((i for i in self._round[at:] if i in by_id), None)
        if lid is None:                        # round over (or the first one): a new order
            self._round = [l.id for l in core.rotation(self._lessons, after=was)]
            lid = self._round[0] if self._round else None
        self._lesson = by_id.get(lid)
        self._since = time.monotonic()
        # No lesson to show: nothing but INBOX n (the user's ask, 2026-12-23: no "LESSONS",
        # no shortcut hint); the line is empty when the inbox is too.
        self.body.set_visible(self._lesson is not None)
        if self._lesson is None:
            return
        face = self._face()
        if fade:
            face = self._faces[1] if face is self._faces[0] else self._faces[0]
        face.show_lesson(self._lesson)
        self.slides.set_visible_child(face)
        self._tip()

    def _tip(self) -> None:
        """Only the line is public: no bullets or source here (2026-12-22); they are behind the
        Lessons page's password."""
        ids = {l.id for l in self._lessons}
        order = [i for i in self._round if i in ids]
        bits = []
        if len(order) > 1 and self._lesson.id in order:
            bits.append(f"{order.index(self._lesson.id) + 1} of {len(order)}")
        if self._lesson.focus:
            bits.append("focus")
        self.body.set_tooltip_text(" · ".join(bits) or None)

    # -- actions ------------------------------------------------------------------------ #
    def _uri(self, path) -> None:
        """obsidian://open by absolute path (as notegraph_core.obsidian_uri, without its numpy)."""
        if self.open_uri:
            self.open_uri("obsidian://open?path=" + urllib.parse.quote(str(path), safe=""))

    def _open_lesson(self) -> None:
        """The details are private: a click goes to the Lessons page (its password), never
        straight to the file in Obsidian (2026-12-22)."""
        if self.open_private:
            self.open_private()

    def _open_inbox(self) -> None:
        if self.open_private:            # raw captures are private too
            self.open_private()
