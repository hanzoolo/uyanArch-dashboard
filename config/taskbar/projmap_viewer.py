"""UyanixFlow's picture screen: one picture over the whole window, with what it says beside it.

* Left: the picture. Scroll or − + ⊡ to zoom, drag to move, COMPARE (a slider against its mock-up or its
  "before"), PIN (a comment on a spot), CALLOUT (name a spot and explain it).
* Right, resizable: title, what you're looking at, the numbered callouts, comments, facts.
* Bottom: the other pictures as thumbnails. ‹ › or ← → move; Esc goes back to the board.

Callouts are green numbers; comment pins are plain coral (yours) or blue (Claude's) dots. Typing is never
rebuilt away: a reload leaves the notes alone while something is unsaved or a spot is being written.
"""
from __future__ import annotations

import os
import traceback

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
import cairo  # noqa: E402
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

import projmap_core as core  # noqa: E402
from gui import btn, hbox, vbox  # noqa: E402
from notegraph_view import SegToggle, label, segs  # noqa: E402
from projmap_visuals import SOURCE_NAMES, ago, counterpart, pins_of, pixbuf, texture  # noqa: E402
from stats_view import BLUE, CORAL, GREEN, RED, TEXT, _text  # noqa: E402

NOTES_W = 420
FILM_H = 96


class SideWidth(Gtk.BoxLayout):
    """A side column as wide as the user dragged it: it asks for ``width`` whatever its wrapped text would
    like, and can be squeezed down to MIN."""

    MIN = 340

    def __init__(self, width: int):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.width = width

    def do_measure(self, widget, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            need = max(self.MIN, Gtk.BoxLayout.do_measure(self, widget, orientation, -1)[0])   # big text
            return need, max(need, self.width), -1, -1
        need = Gtk.BoxLayout.do_measure(self, widget, Gtk.Orientation.HORIZONTAL, -1)[0]
        return Gtk.BoxLayout.do_measure(self, widget, orientation, max(need, self.width if for_size < 0 else for_size))


def _clear(box) -> None:
    c = box.get_first_child()
    while c:
        n = c.get_next_sibling()
        box.remove(c)
        c = n


def scroll_row(row: Gtk.Widget) -> Gtk.Widget:
    """A toolbar row that scrolls sideways in a narrow window instead of widening the whole page."""
    sc = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True)
    sc.set_child(row)
    return sc


def title_of(v: dict) -> str:
    return v.get("title") or v.get("state") or "picture"


class Viewer(Gtk.Box):
    """``open(list, index)`` shows it (through ``win.show_page``); Esc or ‹ Board leaves."""

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("pm-viewer")
        self.win = win
        self.items: list = []
        self.index = 0
        self.active = False
        self.compare = False
        self.mode = ""                   # "" | "pin" | "callout": what a click on the picture makes
        self.split = 0.5
        self.zoom, self.pan = 1.0, [0.0, 0.0]
        self._img_rect = (0, 0, 1, 1)
        self._pending = None             # (x, y) of a new pin or callout being written
        self._editing = ""               # id of the callout being changed
        self._confirm = False
        self._hot = ""                   # the callout under the pointer (picture or list)
        self._drag = None
        self._moved = False
        self._saved = ("", "")           # title and text as loaded, to know what is unsaved
        self._rows: dict = {}            # callout id -> its row in the list
        self._form = None

        bar = hbox(8)
        bar.append(btn("‹ Board", "dash-edit", on_click=self.close, tooltip="Back to the board (Esc)"))
        bar.append(btn("‹", "dash-icon graph-zoom-btn", on_click=lambda: self.step(-1), tooltip="Previous (←)"))
        bar.append(btn("›", "dash-icon graph-zoom-btn", on_click=lambda: self.step(1), tooltip="Next (→)"))
        self.head = label("", "graph-title", ellipsize=Pango.EllipsizeMode.END)
        self.head.set_hexpand(True)
        bar.append(self.head)
        for glyph, tip, k in (("−", "Smaller", 1 / 1.25), ("+", "Bigger", 1.25), ("⊡", "Fit the window", 0)):
            bar.append(btn(glyph, "dash-icon graph-zoom-btn", on_click=lambda k=k: self.zoom_by(k), tooltip=tip))
        self.cmp_seg = SegToggle("COMPARE", "A slider between this and its mock-up, or before and after",
                                 lambda b: self._toggle_compare(b))
        self.pin_seg = SegToggle("PIN", "Click a spot to pin a comment there", lambda b: self._toggle_mode(b, "pin"))
        self.call_seg = SegToggle("CALLOUT", "Click a spot to name and explain it",
                                  lambda b: self._toggle_mode(b, "callout"))
        bar.append(segs(self.cmp_seg, self.pin_seg, self.call_seg))
        self.append(scroll_row(bar))

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, vexpand=True)
        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self.area.set_draw_func(lambda _a, cr, w, h: self._draw(cr, w, h))
        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", lambda *_: setattr(self, "_drag", None))
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", lambda _c, _dx, dy: self.zoom_by(1 / 1.15 if dy > 0 else 1.15) or True)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        for c in (click, drag, scroll, motion):
            self.area.add_controller(c)
        self.area.set_has_tooltip(True)
        self.area.connect("query-tooltip", self._tooltip)
        paned.set_start_child(self.area)

        side = vbox(0, "pm-notes")
        self.side_width = SideWidth(win.layout.get("_notes", NOTES_W))
        side.set_layout_manager(self.side_width)
        side.set_hexpand(False)
        sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sc.set_overlay_scrolling(False)
        self.notes = vbox(12)
        self.notes.set_margin_start(10)
        sc.set_child(self.notes)
        side.append(sc)
        paned.set_end_child(side)
        paned.set_resize_end_child(False)
        paned.set_shrink_end_child(False)
        paned.connect("notify::position", lambda *_: self.win.width_dragged(paned, side, "_notes",
                                                                            self.side_width))
        self.append(paned)

        self.film = hbox(8)
        fs = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=FILM_H + 30)
        fs.set_child(self.film)
        self.append(fs)

    # -- showing ------------------------------------------------------------------------ #
    @property
    def v(self) -> dict | None:
        return self.items[self.index] if self.items else None

    def open(self, items: list, index: int) -> None:
        if not items:
            return
        self.items, self.index = list(items), max(0, min(index, len(items) - 1))
        self.active = True
        self.win.show_page("picture")
        self._reset()

    def close(self) -> None:
        if not self.active:
            return
        self.flush()
        self.active = False
        self._pending, self._editing = None, ""
        self.win.show_page("board")

    def drop(self) -> None:
        """Leave without saving (the app it belongs to is going away)."""
        if self.active:
            self.active = False
            self.items = []
            self.win.show_page("board")

    def step(self, d: int) -> None:
        if self.items:
            self.go((self.index + d) % len(self.items))

    def go(self, index: int) -> None:
        self.flush()
        self.index = index
        self._reset()

    def refresh(self) -> None:
        """After a reload: the same picture, if it still exists; unsaved typing stays."""
        if not self.active or not self.v:
            return
        vid = self.v["id"]
        by_id = {x["id"]: x for x in self.win.report.visuals}
        self.items = [by_id[x["id"]] for x in self.items if x["id"] in by_id]
        if not self.items:
            self.close()
            return
        ids = [x["id"] for x in self.items]
        if vid not in ids:
            self.index = min(self.index, len(ids) - 1)
            self._reset()
            return
        self.index = ids.index(vid)
        self._fill_film()
        if not self.busy():
            self._fill_notes()
        self.area.queue_draw()

    def _reset(self) -> None:
        self.zoom, self.pan, self.split = 1.0, [0.0, 0.0], 0.5
        self._pending, self._editing, self._confirm, self._hot = None, "", False, ""
        other = counterpart(self.win.report, self.v) if self.v else None
        self.cmp_seg.set_sensitive(bool(other))
        if not other and self.compare:
            self.compare = False
            self.cmp_seg.set_active(False)
        self._fill_film()
        self._fill_notes()
        self.area.queue_draw()

    def _headline(self) -> None:
        v = self.v
        mod = self.win.report.map.modules.get(v.get("module", ""))
        self.head.set_text(f"{mod.name if mod else v.get('module')} · {title_of(v)}"
                           f"   ({self.index + 1} of {len(self.items)})")

    def _fill_film(self) -> None:
        _clear(self.film)
        current = None
        for n, v in enumerate(self.items):
            col = vbox(3)
            pic = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
            tex = texture(v["path"], 180, FILM_H)
            if tex:
                pic.set_paintable(tex)
            pic.set_size_request(-1, FILM_H)
            col.append(pic)
            name = label(title_of(v), "hint", ellipsize=Pango.EllipsizeMode.END)
            name.set_max_width_chars(16)
            col.append(name)
            b = Gtk.Button(child=col, tooltip_text=title_of(v))
            b.add_css_class("pm-thumb")
            if n == self.index:
                b.add_css_class("pm-on")
                current = b
            b.connect("clicked", lambda _b, n=n: self.go(n))
            b.set_focusable(False)
            self.film.append(b)
        if current:
            GLib.idle_add(self._show_thumb, current)

    def _show_thumb(self, b) -> bool:
        vp = self.film.get_parent()
        if b.get_parent() is self.film and isinstance(vp, Gtk.Viewport):
            vp.scroll_to(b, None)
        return False

    # -- the notes beside it ----------------------------------------------------------- #
    def busy(self) -> bool:
        """Something typed and not saved, or a spot being written."""
        return self._pending is not None or bool(self._editing) or self._confirm or self._text_now() != self._saved

    def _text_now(self) -> tuple:
        if not getattr(self, "title_entry", None):
            return self._saved
        buf = self.about_view.get_buffer()
        return (self.title_entry.get_text().strip(),
                buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip())

    def flush(self) -> None:
        """Save the title and text if they changed."""
        v, now = self.v, self._text_now()
        if not v or not self.win.report or now == self._saved:
            return
        title, about = (n if n != old else None for n, old in zip(now, self._saved))
        try:
            core.label_visual(self.win.report.project, v["id"], title, about, by="you")
        except SystemExit as e:
            print(e)
            return
        self._saved = now
        for k, val in (("title", title), ("about", about)):
            if val is not None:
                v[k], v[k + "_by"] = val, "you"

    def _sec(self, box, text: str) -> None:
        box.append(label(text, "pm-sec"))

    def _textview(self, text: str, height: int) -> tuple:
        tv = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False, top_margin=6, bottom_margin=6,
                          left_margin=8, right_margin=8)
        tv.add_css_class("ask-entry")
        tv.get_buffer().set_text(text)
        es = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                min_content_height=height, max_content_height=height * 3)
        es.add_css_class("ask-box")
        es.set_child(tv)
        return tv, es

    def _fill_notes(self) -> None:
        keep = self._text_now() if self.busy() and self.title_entry else None
        _clear(self.notes)
        v, r = self.v, self.win.report
        self.title_entry, self._rows, self._form = None, {}, None
        if not v:
            return
        self._headline()
        if self._pending and self.mode == "pin":
            self._form = self._pin_form()
            self.notes.append(self._form)

        head = vbox(6)
        self._sec(head, "TITLE")
        self.title_entry = Gtk.Entry(text=v.get("title", ""), placeholder_text=v.get("state", "Name this screen"))
        self.title_entry.connect("activate", lambda *_: self._save_notes())
        head.append(self.title_entry)
        self._sec(head, "WHAT YOU'RE LOOKING AT")
        self.about_view, es = self._textview(v.get("about", ""), 110)
        head.append(es)
        self._saved = (v.get("title", "").strip(), v.get("about", "").strip())
        if keep:                             # rebuilt while unsaved (a callout added): keep the typing
            self.title_entry.set_text(keep[0])
            self.about_view.get_buffer().set_text(keep[1])
        row = hbox(6)
        by = {v.get("title_by"), v.get("about_by")} - {None}
        hint = label("Written by Claude: change anything" if by == {"claude"} else
                     "Saved when you move on" if by else "Not explained yet", "hint",
                     ellipsize=Pango.EllipsizeMode.END)
        hint.set_hexpand(True)
        row.append(hint)
        row.append(btn("Save", "dash-edit", on_click=self._save_notes))
        head.append(row)
        head.append(btn("Explain with Claude", "dash-edit", on_click=lambda: self.win.label_pictures(v["id"]),
                        tooltip="Claude Code (in a terminal) writes the title, text and callouts; yours stay"))
        self.notes.append(head)
        self._callout_section(v)
        self._comment_section(v)

        facts = [core.VISUAL_NAMES.get(v.get("kind"), v.get("kind", "")),
                 SOURCE_NAMES.get(v.get("source"), v.get("source", "")), ago(v.get("created", ""))]
        if v.get("commit"):
            facts.append(f"commit {v['commit']}")
        foot = vbox(6, "pm-group")
        foot.append(label("  ·  ".join(x for x in facts if x), "hint", wrap=True))
        if v.get("note"):
            foot.append(label(v["note"], "hint", wrap=True))
        if core.is_stale(r.project, r.map, v):
            foot.append(label("May be outdated: its code changed after this was taken.", "pm-warn", wrap=True))
        rm = hbox(6)
        if self._confirm:
            rm.append(label("Delete this picture?", "hint"))
            rm.append(btn("Delete", "graph-chip", on_click=self._remove))
            rm.append(btn("Keep", "graph-chip", on_click=lambda: self._ask_remove(False)))
        else:
            rm.append(btn("Remove picture", "graph-chip", on_click=lambda: self._ask_remove(True)))
        foot.append(rm)
        self.notes.append(foot)

    def _save_notes(self) -> None:
        self.flush()
        self._headline()
        self._fill_film()

    def _callout_section(self, v: dict) -> None:
        rows = v.get("callouts", [])
        g = vbox(8)
        self._sec(g, f"CALLOUTS ({len(rows)})" if rows else "CALLOUTS")
        if v.get("check_callouts"):
            g.append(label("The picture was re-captured: check the numbers still sit on the right spots.",
                           "pm-warn", wrap=True))
            ok = btn("They're right", "graph-chip", on_click=self._spots_ok)
            ok.set_halign(Gtk.Align.START)
            g.append(ok)
        if self._pending and self.mode == "callout":
            self._form = self._callout_form(None)
            g.append(self._form)
        for n, c in enumerate(rows, 1):
            if c["id"] == self._editing:
                self._form = self._callout_form(c)
                g.append(self._form)
                continue
            row = hbox(8, "pm-callout")
            if c["id"] == self._hot:
                row.add_css_class("pm-on")
            num = label(str(n), "pm-num")
            num.set_valign(Gtk.Align.START)
            row.append(num)
            text = vbox(2)
            text.set_hexpand(True)
            text.append(label(c.get("name", ""), "dash-reading", wrap=True))
            if c.get("text"):
                text.append(label(c["text"], "hint", wrap=True))
            row.append(text)
            for glyph, tip, fn in (("Edit", "Change it", self._edit_callout), ("✕", "Remove it", self._drop_callout)):
                b = btn(glyph, "graph-chip", on_click=lambda fn=fn, i=c["id"]: fn(i), tooltip=tip)
                b.set_valign(Gtk.Align.START)
                row.append(b)
            hover = Gtk.EventControllerMotion()
            hover.connect("enter", lambda *_a, i=c["id"]: self._light(i))
            hover.connect("leave", lambda *_a: self._light(""))
            row.add_controller(hover)
            self._rows[c["id"]] = row
            g.append(row)
        if not rows and not self._pending:
            g.append(label("Press CALLOUT, then click a part of the picture to explain it.", "hint", wrap=True))
        self.notes.append(g)

    def _callout_form(self, c: dict | None) -> Gtk.Widget:
        box = vbox(6, "pm-group")
        self._sec(box, "CHANGE CALLOUT" if c else "NEW CALLOUT")
        name = Gtk.Entry(text=(c or {}).get("name", ""), placeholder_text="What is this part called?")
        box.append(name)
        tv, es = self._textview((c or {}).get("text", ""), 60)
        box.append(es)

        def save(*_a):
            if not name.get_text().strip():
                name.grab_focus()
                return
            buf = tv.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            x, y = (None, None) if c else self._pending
            try:
                core.set_callout(self.win.report.project, self.v["id"], name.get_text(), text, x, y,
                                 cid=c["id"] if c else "")
            except SystemExit as e:
                print(e)
                return
            self._pending, self._editing = None, ""
            self.win.load()

        name.connect("activate", save)
        row = hbox(6)
        row.set_halign(Gtk.Align.END)
        row.append(btn("Cancel", "graph-chip", on_click=self._cancel))
        b = btn("Save callout", "dash-edit", on_click=save)
        b.add_css_class("primary")
        row.append(b)
        box.append(row)
        GLib.idle_add(lambda: name.grab_focus() and False)
        return box

    def _pin_form(self) -> Gtk.Widget:
        box = vbox(6, "pm-group")
        self._sec(box, "NEW COMMENT ON THIS SPOT")
        dd = Gtk.DropDown.new_from_strings([core.TYPE_NAMES[t] for t in core.COMMENT_TYPES])
        dd.set_selected(core.COMMENT_TYPES.index("change"))
        box.append(dd)
        entry = Gtk.Entry(placeholder_text="What about this spot? Enter pins it")
        box.append(entry)

        def save(*_a):
            text = entry.get_text().strip()
            if not text:
                return
            x, y = self._pending
            try:
                core.add_comment(self.win.report.project, self.v["module"], core.COMMENT_TYPES[dd.get_selected()],
                                 text, "you", pin={"visual": self.v["id"], "x": x, "y": y})
            except SystemExit as e:
                print(e)
                return
            self._pending = None
            self.win.load()

        entry.connect("activate", save)
        row = hbox(6)
        row.set_halign(Gtk.Align.END)
        row.append(btn("Cancel", "graph-chip", on_click=self._cancel))
        b = btn("Pin it", "dash-edit", on_click=save)
        b.add_css_class("primary")
        row.append(b)
        box.append(row)
        GLib.idle_add(lambda: entry.grab_focus() and False)
        return box

    def _comment_section(self, v: dict) -> None:
        pins = pins_of(self.win.report, v["id"])
        if not pins:
            return
        g = vbox(8)
        self._sec(g, f"COMMENTS ON IT ({len(pins)})")
        for c in pins:
            card = vbox(4, "pm-card")
            card.add_css_class("pm-you" if c.get("author") == "you" else "pm-claude")
            card.append(label(f"{'You' if c.get('author') == 'you' else 'Claude'} · "
                              f"{core.TYPE_NAMES.get(c['type'], c['type'])} · "
                              f"{core.STATE_NAMES.get(c.get('status'), '')}", "hint"))
            card.append(label(c.get("text", ""), "dash-reading", wrap=True))
            b = btn("Open in the board", "graph-chip", on_click=lambda i=c["id"]: self._to_board(i),
                    tooltip="Discuss it, or have Claude carry it out")
            b.set_halign(Gtk.Align.START)
            card.append(b)
            g.append(card)
        self.notes.append(g)

    def _to_board(self, cid: str) -> None:
        self.close()
        self.win.show_comment(cid)

    def _light(self, cid: str) -> None:
        if cid == self._hot:
            return
        if self._hot in self._rows:
            self._rows[self._hot].remove_css_class("pm-on")
        self._hot = cid
        if cid in self._rows:
            self._rows[cid].add_css_class("pm-on")
        self.area.queue_draw()

    def _edit_callout(self, cid: str) -> None:
        self._editing, self._pending = cid, None
        self._fill_notes()
        self.area.queue_draw()

    def _drop_callout(self, cid: str) -> None:
        core.remove_callout(self.win.report.project, self.v["id"], cid)
        self.win.load()

    def _spots_ok(self) -> None:
        core.update_visual(self.win.report.project, self.v["id"], check_callouts=False)
        self.win.load()

    def _cancel(self) -> None:
        self._pending, self._editing = None, ""
        self._fill_notes()
        self.area.queue_draw()

    def _ask_remove(self, on: bool) -> None:
        self._confirm = on
        self._fill_notes()

    def _remove(self) -> None:
        v = self.v
        if not v:
            return
        self.title_entry = None
        self._confirm = False
        core.remove_visual(self.win.report.project, v["id"])
        self.items.pop(self.index)
        if not self.items:
            self.win.load()
            self.close()
            return
        self.index %= len(self.items)
        self._reset()
        self.win.load()

    # -- modes ----------------------------------------------------------------------------- #
    def zoom_by(self, k: float) -> None:
        self.zoom = 1.0 if not k else max(1.0, min(6.0, self.zoom * k))
        if self.zoom == 1.0:
            self.pan = [0.0, 0.0]
        self.area.queue_draw()

    def _toggle_compare(self, b) -> None:
        self.compare = b.get_active()
        self.area.queue_draw()

    def _toggle_mode(self, b, mode: str) -> None:
        if getattr(self, "_setting", False):
            return
        self.mode = mode if b.get_active() else ""
        self._setting = True
        self.pin_seg.set_active(self.mode == "pin")
        self.call_seg.set_active(self.mode == "callout")
        self._setting = False
        self._pending = None
        self._fill_notes()
        self.area.set_cursor_from_name("crosshair" if self.mode else None)

    # -- drawing -------------------------------------------------------------------------- #
    def _fit(self, pb, w, h):
        k = min(w / pb.get_width(), h / pb.get_height()) * self.zoom
        iw, ih = pb.get_width() * k, pb.get_height() * k
        return (w - iw) / 2 + self.pan[0], (h - ih) / 2 + self.pan[1], iw, ih

    def _draw(self, cr, w, h) -> None:
        try:
            self._paint(cr, w, h)
        except Exception:
            traceback.print_exc()

    def _paint(self, cr, w, h) -> None:
        cr.set_source_rgba(0, 0, 0, 0.35)
        cr.paint()
        v = self.v
        if not v:
            return
        big = int(max(w, h) * self.get_scale_factor() * max(1.0, self.zoom))
        pb = pixbuf(v["path"], min(big, 3000), min(big, 3000))
        if not pb:
            _text(cr, "Can't open this image", w / 2, h / 2, 14, RED, "center")
            return
        x, y, iw, ih = self._fit(pb, w, h)
        self._img_rect = (x, y, iw, ih)
        other = counterpart(self.win.report, v) if self.compare else None
        self._blit(cr, pb, x, y, iw, ih, None)
        if other:
            opb = pixbuf(other["path"], min(big, 3000), min(big, 3000))
            if opb:
                sx = x + iw * self.split
                self._blit(cr, opb, x, y, iw, ih, (sx, y, x + iw - sx, ih))
                cr.set_source_rgb(*TEXT[:3])
                cr.set_line_width(2)
                cr.move_to(sx, y)
                cr.line_to(sx, y + ih)
                cr.stroke()
                cr.arc(sx, y + ih / 2, 9, 0, 6.2832)
                cr.fill()
                _text(cr, "THIS", x + 8, y + 18, 11, TEXT, bold=True)
                _text(cr, core.VISUAL_NAMES.get(other.get("kind"), "").upper(), x + iw - 8, y + 18, 11, BLUE,
                      "right", bold=True)
        for c in pins_of(self.win.report, v["id"]):
            done = c.get("status") in ("done", "not_done")
            col = CORAL if c.get("author") == "you" else BLUE
            self._dot(cr, x + c["pin"]["x"] * iw, y + c["pin"]["y"] * ih, 9, col, 0.45 if done else 0.95)
        for n, c in enumerate(v.get("callouts", []), 1):
            px, py = x + c["x"] * iw, y + c["y"] * ih
            r = 15 if c["id"] == self._hot else 12
            self._dot(cr, px, py, r, GREEN, 0.97)
            _text(cr, str(n), px, py + 4.5, 12, (0.05, 0.05, 0.05), "center", bold=True)
        if self._pending:
            px, py = x + self._pending[0] * iw, y + self._pending[1] * ih
            cr.set_source_rgba(*(GREEN if self.mode == "callout" else CORAL)[:3], 0.95)
            cr.set_line_width(2)
            cr.set_dash([4, 3])
            cr.arc(px, py, 13, 0, 6.2832)
            cr.stroke()
            cr.set_dash([])

    @staticmethod
    def _dot(cr, px, py, r, col, alpha) -> None:
        cr.new_sub_path()
        cr.arc(px, py, r, 0, 6.2832)
        cr.set_source_rgba(*col[:3], alpha)
        cr.fill_preserve()
        cr.set_source_rgb(0.05, 0.05, 0.05)
        cr.set_line_width(2)
        cr.stroke()

    @staticmethod
    def _blit(cr, pb, x, y, iw, ih, clip) -> None:
        cr.save()
        if clip:
            cr.rectangle(*clip)
            cr.clip()
        cr.translate(x, y)
        cr.scale(iw / pb.get_width(), ih / pb.get_height())
        Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_GOOD)
        cr.paint()
        cr.restore()

    # -- input ----------------------------------------------------------------------------- #
    def _frac(self, ex, ey):
        x, y, iw, ih = self._img_rect
        if iw <= 0 or ih <= 0 or not (x <= ex <= x + iw and y <= ey <= y + ih):
            return None
        return (ex - x) / iw, (ey - y) / ih

    def _spot(self, ex, ey):
        """(the comment under the pointer, the callout under it)."""
        if not self.v:
            return None, None
        x, y, iw, ih = self._img_rect

        def near(fx, fy):
            return (x + fx * iw - ex) ** 2 + (y + fy * ih - ey) ** 2 < 15 ** 2
        call = next((c for c in self.v.get("callouts", []) if near(c["x"], c["y"])), None)
        pin = next((c for c in pins_of(self.win.report, self.v["id"]) if near(c["pin"]["x"], c["pin"]["y"])), None)
        return pin, call

    def _clicked(self, _g, _n, ex, ey) -> None:
        if self._moved:
            return
        pin, call = self._spot(ex, ey)
        if not self.mode:
            if pin and not call:
                self._to_board(pin["id"])
            return
        f = self._frac(ex, ey)
        if f:
            self._pending, self._editing = f, ""
            self._fill_notes()
            self.area.queue_draw()

    def _drag_begin(self, _g, x, _y) -> None:
        self._moved = False
        sx = self._img_rect[0] + self._img_rect[2] * self.split
        self._drag = ("split",) if self.compare and abs(x - sx) < 18 else ("pan", *self.pan)

    def _drag_update(self, g, dx, dy) -> None:
        if not self._drag:
            return
        if abs(dx) + abs(dy) > 3:
            self._moved = True
        if self._drag[0] == "split":
            _ok, sx, _sy = g.get_start_point()
            x, _y, iw, _ih = self._img_rect
            self.split = max(0.0, min(1.0, (sx + dx - x) / max(iw, 1)))
        elif self.zoom > 1.0:
            self.pan = [self._drag[1] + dx, self._drag[2] + dy]
        self.area.queue_draw()

    def _motion(self, _c, x, y) -> None:
        pin, call = self._spot(x, y)
        self._light(call["id"] if call else "")
        self.area.set_cursor_from_name("crosshair" if self.mode else "pointer" if pin else
                                       "grab" if self.zoom > 1 else None)

    def _tooltip(self, _w, x, y, _kbd, tip) -> bool:
        pin, call = self._spot(x, y)
        if call:
            tip.set_text(f"{call['name']}\n{call.get('text', '')}".strip())
        elif pin:
            tip.set_text(f"{'You' if pin.get('author') == 'you' else 'Claude'} · {pin['text']}")
        return bool(call or pin)

    def key(self, kv, typing: bool) -> bool:
        if not self.active:
            return False
        if kv == Gdk.KEY_Escape:
            if self._pending or self._editing:
                self._cancel()
            else:
                self.close()
            return True
        if not typing and kv in (Gdk.KEY_Left, Gdk.KEY_Right):
            self.step(-1 if kv == Gdk.KEY_Left else 1)
            return True
        return False
