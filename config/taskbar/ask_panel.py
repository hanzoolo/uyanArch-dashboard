"""The CLAUDE side of the SYSTEM and WORKFLOWS sidebar: ask about what is open on the page (sysmap_view).

Only the view: the conversation and the process are ask_core.chat(), which outlives this widget.
``set_context()`` says what is open; it goes along with the next question. Text sizes and colours
are the page's own classes; tints are alpha(currentColor) (style.css, ask-*).
"""
from __future__ import annotations

import re
from html import escape

from gi.repository import Gdk, GLib, Gtk, Pango

import ask_core
from gui import btn, hbox, vbox
from notegraph_view import label, red

STARTERS = (("Explain this simply", "Explain what this is and what happens here, simply."),
            ("How does this connect?", "What does this need, what needs it, and what passes between them?"),
            ("What if this fails?", "What would I notice if this stopped working, and where would I look first?"),
            ("Show me where in the code", "Show me where in the code this happens: the files, the functions and "
                                          "what each does."))
REDRAW_MS = 90                    # while an answer streams in

_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC = re.compile(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])")
_LINK = re.compile(r"\[([^\]\n]+)\]\([^)\s]+\)")
_ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_HEAD = re.compile(r"^#{1,6}\s+(.*?)\s*#*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


def inline(text: str) -> str:
    """One line of Markdown as Pango markup. Escaped first, so no answer can break it."""
    kept = []

    def keep(m):
        kept.append(f"<tt>{escape(m.group(1), quote=False)}</tt>")
        return f"\x00{len(kept) - 1}\x00"

    text = _CODE.sub(keep, text.replace("\x00", ""))
    text = escape(_LINK.sub(r"\1", text), quote=False)
    text = _BOLD.sub(r"<b>\1</b>", text)
    text = _ITALIC.sub(r"<i>\1</i>", text)
    return re.sub("\x00(\\d+)\x00", lambda m: kept[int(m.group(1))], text)


def blocks(md: str) -> list:
    """[("para" | "head", markup) | ("item", depth, marker, markup) | ("code", text)]"""
    out, para, code = [], [], None

    def flush():
        if para:
            out.append(("para", inline(" ".join(para))))
            para.clear()

    for line in (md or "").split("\n"):
        if _FENCE.match(line):
            if code is None:
                flush()
                code = []
            else:
                out.append(("code", "\n".join(code)))
                code = None
        elif code is not None:
            code.append(line)
        elif not line.strip():
            flush()
        elif m := _HEAD.match(line):
            flush()
            out.append(("head", inline(m.group(1))))
        elif m := _ITEM.match(line):
            flush()
            mark = "•" if m.group(2) in "-*+" else m.group(2)
            out.append(("item", min(3, len(m.group(1).expandtabs(4)) // 2), mark, inline(m.group(3))))
        elif line.startswith(" ") and out and out[-1][0] == "item" and not para:
            out[-1] = out[-1][:3] + (out[-1][3] + " " + inline(line.strip()),)
        else:
            para.append(line.strip())
    flush()
    if code:                             # still being written
        out.append(("code", "\n".join(code)))
    return out


def _markup(css: str, markup: str) -> Gtk.Label:
    t = label("", css, wrap=True, selectable=True)
    t.set_wrap_mode(Pango.WrapMode.WORD_CHAR)    # a long path must not widen the column
    t.set_markup(markup)
    return t


def _clear(box) -> None:
    while (c := box.get_first_child()) is not None:
        box.remove(c)


def fill_answer(box, md: str) -> None:
    _clear(box)
    for b in blocks(md):
        if b[0] == "para":
            box.append(_markup("dash-reading", b[1]))
        elif b[0] == "head":
            box.append(_markup("dash-reading", f"<b>{b[1]}</b>"))
        elif b[0] == "code":
            box.append(_markup("ask-code", f"<tt>{escape(b[1], quote=False)}</tt>"))
        else:
            row = hbox(8)
            row.set_margin_start(4 + 14 * b[1])
            mark = label(b[2], "dash-reading")
            mark.set_valign(Gtk.Align.START)
            row.append(mark)
            t = _markup("dash-reading", b[3])
            t.set_hexpand(True)
            row.append(t)
            box.append(row)


class AskPanel(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.chat = ask_core.chat()
        self.about, self.context, self.folders, self.cwd = "", "", [], None
        self._last = None                # the box of the answer being written
        self._redraw = 0
        self._stick = True               # stay at the newest line unless scrolled up

        top = hbox(8)
        self.about_label = label("", "hint", ellipsize=Pango.EllipsizeMode.START)
        self.about_label.set_hexpand(True)
        top.append(self.about_label)
        self.new_btn = btn("New chat", "dash-edit map-tick", tooltip="Clear this chat and start over",
                           on_click=self._new)
        top.append(self.new_btn)
        self.append(top)

        self.list = vbox(12)
        self.list.set_margin_end(10)
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.scroll.set_overlay_scrolling(False)
        self.scroll.set_child(self.list)
        self.adj = self.scroll.get_vadjustment()
        self._adj_ids = [self.adj.connect("value-changed", self._scrolled),
                         self.adj.connect("changed", self._grew)]
        self.append(self.scroll)

        self.starters = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=3,
                                    column_spacing=6, row_spacing=6)
        for name, question in STARTERS:
            b = btn(name, "graph-chip", tooltip=question, on_click=lambda q=question: self._send(q))
            b.set_halign(Gtk.Align.START)
            self.starters.append(b)
        c = self.starters.get_first_child()
        while c is not None:             # the buttons take focus, not their cells
            c.set_focusable(False)
            c = c.get_next_sibling()
        self.append(self.starters)

        self.doing = label("", "hint", ellipsize=Pango.EllipsizeMode.END)
        self.append(self.doing)
        row = hbox(8)
        self.entry = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False,
                                  top_margin=6, bottom_margin=6, left_margin=8, right_margin=8)
        self.entry.add_css_class("ask-entry")
        self.entry.set_tooltip_text("Your question. Enter sends it, Shift+Enter starts a new line")
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.entry.add_controller(keys)
        es = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                min_content_height=34, max_content_height=130, hexpand=True)
        es.add_css_class("ask-box")
        es.set_child(self.entry)
        row.append(es)
        self.send_btn = btn("Ask", "dash-edit", on_click=self._send_or_stop)
        self.send_btn.set_valign(Gtk.Align.END)
        row.append(self.send_btn)
        self.append(row)

        self.chat.on_change = self._changed
        self._rebuild()

    # -- from the page ------------------------------------------------------- #
    def set_context(self, about: str, context: str, folders: list, cwd: str) -> None:
        self.about, self.context, self.folders, self.cwd = about, context, folders, cwd
        self.about_label.set_text(f"About: {about}")
        self.about_label.set_tooltip_text(f"Your next question is about: {about}")

    def focus_entry(self) -> None:
        self.entry.grab_focus()

    def release(self) -> None:
        """The page is being dropped; the chat goes on without a view."""
        if self.chat.on_change == self._changed:
            self.chat.on_change = None
        if self._redraw:
            GLib.source_remove(self._redraw)
            self._redraw = 0
        for i in self._adj_ids:
            self.adj.disconnect(i)
        self._adj_ids = []
        # its buttons and key handler hold it, and it holds them: a cycle through GObject that only a
        # dispose breaks (see GraphPage.release). Only once it has no parent.
        if self.get_parent() is None:
            self.run_dispose()
            self.__dict__.clear()

    # -- asking -------------------------------------------------------------- #
    def _key(self, _c, kv, _code, state) -> bool:
        if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not state & Gdk.ModifierType.SHIFT_MASK:
            if not self.chat.busy:
                self._send_entry()
            return True
        return False

    def _send_or_stop(self) -> None:
        if self.chat.busy:
            self.chat.stop()
        else:
            self._send_entry()

    def _send_entry(self) -> None:
        buf = self.entry.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip()
        if text:
            buf.set_text("")
            self._send(text)

    def _send(self, text: str) -> None:
        self._stick = True
        self.entry.grab_focus()          # the starter buttons are about to go
        self.chat.ask(text, self.about, self.context, self.folders, self.cwd)

    def _new(self) -> None:
        self.entry.grab_focus()
        self.chat.new()

    # -- showing ------------------------------------------------------------- #
    def _changed(self, kind: str) -> None:
        if kind == "messages":
            self._rebuild()
        elif kind == "text" and not self._redraw:
            self._redraw = GLib.timeout_add(REDRAW_MS, self._draw_last)
        self._state()

    def _draw_last(self) -> bool:
        self._redraw = 0
        msgs = self.chat.messages
        if self._last is not None and msgs and msgs[-1]["who"] == "claude":
            fill_answer(self._last, msgs[-1]["text"])
        return False

    def _state(self) -> None:
        busy = self.chat.busy
        self.doing.set_text(f"Claude is {self.chat.doing}" if busy and self.chat.doing else "")
        self.doing.set_visible(busy)
        self.send_btn.set_label("Stop" if busy else "Ask")
        self.send_btn.set_tooltip_text("Stop this answer" if busy else "Send your question (Enter)")
        self.starters.set_visible(not busy)
        self.new_btn.set_visible(bool(self.chat.messages))

    def _rebuild(self) -> None:
        _clear(self.list)
        self._last = None
        about = None
        for m in self.chat.messages:
            box = vbox(6, "ask-you" if m["who"] == "you" else None)
            if m["who"] == "you":
                if m["about"] and m["about"] != about:
                    about = m["about"]
                    box.append(label(about, "hint", wrap=True))
                box.append(_markup("dash-reading", escape(m["text"], quote=False)))
            elif m["who"] == "error":
                box.append(_markup("dash-reading", red("⚠ " + m["text"])))
            else:
                self._last = vbox(8)
                fill_answer(self._last, m["text"])
                box.append(self._last)
                if m.get("stopped"):
                    box.append(label("stopped", "hint"))
            self.list.append(box)
        if not self.chat.messages:
            self.list.append(label("Ask about what you have open. Claude reads your notes and code to answer. "
                                   "It can't change anything. Questions use your Claude plan.", "hint", wrap=True))
        self._state()

    def _scrolled(self, adj) -> None:
        self._stick = adj.get_value() >= adj.get_upper() - adj.get_page_size() - 40

    def _grew(self, adj) -> None:
        if self._stick:
            adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
