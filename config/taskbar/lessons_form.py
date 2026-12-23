"""The lesson form: branch, title, points, details (paste anything), source, focus.

Used in two places (2026-12-23, the user's ask: "add titles for each lesson then add bullet
points for main points and more deeper long text details"):
    lesson_add.py           SUPER+SHIFT+N: a small window of its own. Adds only; it never
                            shows the lessons you already have, so it needs no password.
    lessontree_view.py      the Lessons page (behind its password): ADD, EDIT, and ACCEPT
                            for an inbox line. It takes the canvas's place while open.

    [MONEY][HEALTH][MINDSET][WORK][RELATIONSHIPS][NOT SURE]     Alt+1…5, Alt+0
    Title        ____________________________________________
    Points       one per line: these show on hover, Overview, the lock screen
    Details      optional: long notes, pasted text (only on the Lessons page)
    Source       optional            [ ] In focus
                                         Cancel   Save  (Ctrl+Enter)

The writing is lessons_core's (write_lesson / merge_into / capture). "Not sure" (adding only)
puts it in the inbox with its points and details, for Claude to file later.
A title that already exists in the branch asks: add these points to it, or save as new.
Styling: the dashboard's own classes (dash-*, graph-*, ask-box); no colour literals.
"""
from __future__ import annotations

import re
import traceback
from html import escape

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

import lessons_core as core  # noqa: E402
from gui import btn, hbox, vbox  # noqa: E402
from lessontree_view import Seg, _label, colour, hexrgb  # noqa: E402

UNSURE = "unsure"
# The Lessons page locks (and drops its widgets) whenever the dashboard leaves the screen, e.g.
# to copy text from a browser. An unsaved form is kept here, in this process's memory only
# (never on disk), and comes back the next time the page is unlocked.
DRAFT: dict | None = None
POINT_MARK = re.compile(r"^\s*(?:[-*+•·▪◦]|\d+[.)])\s+")
POINTS_H = 120                 # px: about five lines
DETAILS_H = 200                # px at least; grows with the space it has


def _text(view: Gtk.TextView) -> str:
    buf = view.get_buffer()
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)


def _area(css_hint: str, min_h: int, expand: bool) -> tuple[Gtk.Widget, Gtk.TextView]:
    """A bordered, scrolling multi-line box (ask_panel's look)."""
    view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False,
                        top_margin=6, bottom_margin=6, left_margin=8, right_margin=8)
    view.add_css_class("ask-entry")
    view.update_property([Gtk.AccessibleProperty.LABEL], [css_hint])
    sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=expand)
    sc.set_min_content_height(min_h)           # inside a scrolling page it would collapse
    sc.set_overlay_scrolling(False)
    sc.set_child(view)
    box = vbox(0, "ask-box")
    box.set_vexpand(expand)
    box.append(sc)
    return box, view


def points_of(text: str) -> list[str]:
    return [POINT_MARK.sub("", ln).strip() for ln in text.split("\n") if ln.strip()]


class LessonForm(Gtk.Box):
    """``on_done(message, path)`` after a save (path: the lesson file, None for the inbox); ``on_cancel()`` on Cancel / Esc (asks first if
    something was typed). ``allow_unsure``: offer NOT SURE (inbox) when adding."""

    def __init__(self, on_done, on_cancel, allow_unsure=True):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add_css_class("lesson-form")
        self.on_done, self.on_cancel = on_done, on_cancel
        self.allow_unsure = allow_unsure
        self.path = None               # editing this file, or None (adding)
        self.inbox_item = None         # filing this inbox item: removed after the save
        self.branch = None
        self._loaded = None
        self._armed_discard = False
        self._dup = None

        head = hbox(10)
        self.heading = _label("NEW LESSON", "dash-section-title")
        head.append(self.heading)
        head.append(Gtk.Box(hexpand=True))
        head.append(_label("Ctrl+Enter saves · Esc cancels", "hint"))
        self.append(head)

        self.segs = {}
        sbox = hbox(0, "dash-segs")
        sbox.set_halign(Gtk.Align.START)
        for i, b in enumerate(core.BRANCHES, 1):
            s = Seg(b.upper(), f"{b.capitalize()} (Alt+{i})", lambda b=b: self.set_branch(b))
            s.text.set_markup(f"<span foreground='{hexrgb(colour(b))}'>●</span> {b.upper()}")
            self.segs[b] = s
            sbox.append(s)
        self.segs[UNSURE] = Seg("NOT SURE", "Not sure where it goes: it waits in the inbox, "
                                "with its points and details, until it is filed (Alt+0)",
                                lambda: self.set_branch(UNSURE))
        sbox.append(self.segs[UNSURE])
        self.append(sbox)

        self.append(_label("Title", "field-label"))
        self.title = Gtk.Entry(placeholder_text="The lesson in a few words", hexpand=True)
        self.title.update_property([Gtk.AccessibleProperty.LABEL], ["Title"])
        self.title.connect("activate", lambda *_: self.points.grab_focus())
        self.append(self.title)

        self.append(_label("Points · one per line. These show on hover, on Overview and on "
                           "the lock screen", "field-label", wrap=True))
        pbox, self.points = _area("Points, one per line", POINTS_H, False)
        self.append(pbox)

        self.append(_label("Details · optional. Longer notes, pasted text; shown only on the "
                           "Lessons page", "field-label", wrap=True))
        dbox, self.details = _area("Details", DETAILS_H, True)
        self.append(dbox)

        row = hbox(12)
        src = vbox(4)
        src.set_hexpand(True)
        src.append(_label("Source · optional (a book, a person, an event)", "field-label"))
        self.source = Gtk.Entry(placeholder_text="where it came from", hexpand=True)
        self.source.update_property([Gtk.AccessibleProperty.LABEL], ["Source"])
        self.source.connect("activate", lambda *_: self.save())
        src.append(self.source)
        row.append(src)
        self.focus = Gtk.CheckButton(label="In focus")
        self.focus.set_tooltip_text("One of the 3–5 lessons you are working on now: they take "
                                    "turns on Overview and come up more often")
        self.focus.set_valign(Gtk.Align.END)
        row.append(self.focus)
        self.append(row)

        self.msg = _label("", "hint", wrap=True)
        self.msg.set_visible(False)
        self.append(self.msg)

        # duplicate-title strip (hidden until needed)
        self.dup = hbox(8)
        self.dup_text = _label("", "dash-item", wrap=True)
        self.dup_text.set_hexpand(True)
        self.dup.append(self.dup_text)
        self.dup_back = btn("Back", "graph-chip", on_click=self._dup_back)
        self.dup_new = btn("Save as new", "graph-chip", on_click=lambda: self._commit(merge=False))
        self.dup_merge = btn("Add points to it", "graph-chip", on_click=lambda: self._commit(merge=True))
        self.dup_merge.add_css_class("primary")
        for b in (self.dup_back, self.dup_new, self.dup_merge):
            self.dup.append(b)
        self.dup.set_visible(False)
        self.append(self.dup)

        acts = hbox(8)
        acts.append(Gtk.Box(hexpand=True))
        self.cancel_btn = btn("Cancel", "graph-chip", on_click=self.cancel)
        self.save_btn = btn("Save", "graph-chip", on_click=self.save)
        self.save_btn.add_css_class("primary")
        acts.append(self.cancel_btn)
        acts.append(self.save_btn)
        self.acts = acts
        self.append(acts)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)
        self.load()

    # -- filling ------------------------------------------------------------------ #
    def load(self, fields: dict | None = None, path=None, branch=None, inbox_item=None) -> None:
        """Empty (adding), an existing lesson (``fields`` from core.edit_fields + ``path``),
        or an inbox item to file."""
        f = fields or {}
        self.path = path
        self.inbox_item = inbox_item
        if inbox_item is not None:
            f = {"title": inbox_item.text, "points": inbox_item.points,
                 "details": inbox_item.details}
        self.heading.set_text("EDIT LESSON" if path else
                              "FILE FROM THE INBOX" if inbox_item else "NEW LESSON")
        self.segs[UNSURE].set_visible(self.allow_unsure and path is None and inbox_item is None)
        self.title.set_text(f.get("title", ""))
        self.points.get_buffer().set_text("\n".join(f.get("points", [])))
        self.details.get_buffer().set_text(f.get("details", ""))
        self.source.set_text(f.get("source", ""))
        self.focus.set_active(bool(f.get("focus")))
        b = f.get("branch") or branch
        self.set_branch(b if b in core.BRANCHES else None)
        self._say("")
        self._dup_back()
        self._armed_discard = False
        self._loaded = self._snapshot()

    def set_branch(self, b) -> None:
        if b == UNSURE and not self.segs[UNSURE].get_visible():
            return
        self.branch = b
        for k, s in self.segs.items():
            s.set_on(k == b)
        self.focus.set_sensitive(b != UNSURE)
        self.source.set_sensitive(b != UNSURE)
        if b is not None:
            self._say("")

    def focus_first(self) -> None:
        self.title.grab_focus()          # the branch is a click or Alt+1…5 away

    def state(self) -> dict:
        """Everything typed, for DRAFT (restore() puts it back)."""
        return {"branch": self.branch, "title": self.title.get_text(),
                "points": _text(self.points), "details": _text(self.details),
                "source": self.source.get_text(), "focus": self.focus.get_active(),
                "path": self.path, "inbox_item": self.inbox_item, "loaded": self._loaded}

    def restore(self, st: dict) -> None:
        self.load(path=st["path"], inbox_item=st["inbox_item"])
        self.title.set_text(st["title"])
        self.points.get_buffer().set_text(st["points"])
        self.details.get_buffer().set_text(st["details"])
        self.source.set_text(st["source"])
        self.focus.set_active(st["focus"])
        self.set_branch(st["branch"])
        self._loaded = st["loaded"]              # still counts as unsaved
        self._say("Your unsaved draft, back from when the page locked.")

    # -- reading ------------------------------------------------------------------ #
    def _snapshot(self) -> tuple:
        return (self.branch, self.title.get_text(), _text(self.points), _text(self.details),
                self.source.get_text(), self.focus.get_active())

    def dirty(self) -> bool:
        return self._loaded is not None and self._snapshot() != self._loaded

    # The "press Esc again to throw it away" arm holds only while nothing changes: typing on
    # after the warning means the text is wanted, so the next Esc warns again.
    @property
    def _armed_discard(self) -> bool:
        at = getattr(self, "_armed_at", None)
        return at is not None and at == self._snapshot()

    @_armed_discard.setter
    def _armed_discard(self, on: bool) -> None:
        self._armed_at = self._snapshot() if on else None

    def _say(self, text: str, warn=False) -> None:
        self.msg.set_markup(f"<b>{escape(text)}</b>" if warn else escape(text))
        self.msg.set_visible(bool(text))

    # -- keys --------------------------------------------------------------------- #
    def _key(self, _c, kv, _kc, state) -> bool:
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        alt = state & Gdk.ModifierType.ALT_MASK
        if ctrl and kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_ISO_Enter, Gdk.KEY_s):
            if self.dup.get_visible():
                self._commit(merge=True)
            else:
                self.save()
            return True
        if alt and Gdk.KEY_1 <= kv <= Gdk.KEY_5:
            self.set_branch(core.BRANCHES[kv - Gdk.KEY_1])
            return True
        if alt and kv == Gdk.KEY_0:
            self.set_branch(UNSURE)
            return True
        if kv == Gdk.KEY_Escape:
            if self.dup.get_visible():
                self._dup_back()
            else:
                self.cancel()
            return True
        return False

    # -- actions ------------------------------------------------------------------ #
    def cancel(self) -> None:
        if self.dirty() and not self._armed_discard:
            self._armed_discard = True
            self._say("Not saved. Press Esc or Cancel again to throw it away.", warn=True)
            return
        self._armed_discard = False
        self.on_cancel()

    def _fields(self):
        return (self.title.get_text().strip(), points_of(_text(self.points)),
                _text(self.details).strip("\n"), self.source.get_text().strip(),
                self.focus.get_active())

    def save(self) -> None:
        self._armed_discard = False
        title, points, _details, _source, _focus = self._fields()
        if self.branch is None:
            self._say("Pick a branch first (Alt+1…5" + (", or Alt+0 if not sure)."
                      if self.segs[UNSURE].get_visible() else ")."), warn=True)
            self.segs[core.BRANCHES[0]].grab_focus()
            return
        if not title:
            self._say("Give it a title.", warn=True)
            self.title.grab_focus()
            return
        if self.branch != UNSURE and self.path is None:
            try:
                same = core.find_title(self.branch, title)
            except Exception:
                same = None
            if same is not None:
                self._dup = same
                self.dup_text.set_text(f"“{core.plain(same.title)}” is already in "
                                       f"{self.branch.capitalize()}.")
                self.dup.set_visible(True)
                self.acts.set_visible(False)
                self.dup_merge.grab_focus()          # Enter goes ahead (confirm-card rule)
                return
        self._commit(merge=False)

    def _dup_back(self) -> None:
        self._dup = None
        self.dup.set_visible(False)
        self.acts.set_visible(True)

    def _commit(self, merge: bool) -> None:
        title, points, details, source, focus = self._fields()
        path = None
        try:
            if self.branch == UNSURE:
                core.capture(title, points=points, details=details)
                msg = "Saved to the inbox"
            elif merge and self._dup is not None:
                path = core.merge_into(self._dup, points, details, source)
                msg = f"Added to “{core.plain(self._dup.title)}” in {self.branch.capitalize()}"
            else:
                path = core.write_lesson(self.branch, title, points, details, source, focus,
                                         path=self.path)
                msg = ("Saved" if self.path else "Added to " + self.branch.capitalize())
            if self.inbox_item is not None:
                core.remove_inbox_item(self.inbox_item)
        except Exception as e:                        # noqa: BLE001 - shown to the user
            traceback.print_exc()
            self._dup_back()
            self._say(f"Not saved: {e}", warn=True)
            return
        self._dup_back()
        self._loaded = self._snapshot()
        self.on_done(msg, path)
