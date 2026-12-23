"""The Claude behind the Note graph page's CLAUDE sidebar (SYSTEM and WORKFLOWS › CLAUDE, ask_panel.py).

One `claude -p` process spoken to in stream-json over pipes, on the GLib main loop (the pattern of
UYANIXUS app/session.py, small and on its own: that app shows this page too, so nothing is shared).

* **It can only read.** The flags leave it Read, Glob and Grep, confine those to the folders given
  (`--restricted`), refuse anything that would ask, and deny files that hold secrets. Not a rule in
  the prompt: Claude Code itself refuses.
* **Nothing runs until a question is asked.** The process ends after IDLE_CLOSE seconds without
  one; the next question resumes the same conversation (`--resume`).
* **The chat outlives the page**, which the dashboard drops when unused: `chat()` is one object per
  process. It isn't saved: a dashboard restart starts a new one.
"""
from __future__ import annotations

import json
import os
import shutil
import traceback
import uuid

from gi.repository import Gio, GLib

import dashboard_config

IDLE_CLOSE = 300                  # seconds without a turn before the process is let go
DENIED = ("**/.env*", "**/vault.enc", "**/fish_variables", "**/*credentials*", "**/*.pem", "**/*.key")
PROMPT = """You are the explainer in the sidebar of the user's own dashboard, on the page that shows how
the tools they built on this Arch Linux + Hyprland machine work together: areas, their modules, each
module's features and the parts inside them, and workflows across modules. Each question may start with
what they have open on the page. Explain; you cannot change anything, so never offer to. If they want a
change, say in one line that they can ask Claude Code in the arch-linux project.

- Answer the question first, in one or two sentences, then the detail that helps. The column is narrow
  and they are learning: short paragraphs or short lists, no tables, usually under 200 words.
- Plain words. Explain a technical term the first time you use it.
- Check the code or the docs before you state how something works, and name the file and line. If you
  couldn't confirm something, say so.
- Times in 12-hour form (8:50 PM)."""


def claude_bin() -> str:
    """Hyprland's PATH lacks ~/.local/bin, where `claude` is. ASK_CLAUDE_BIN: a stand-in, for tests."""
    path = os.environ.get("PATH", "") + os.pathsep + os.path.expanduser("~/.local/bin")
    return os.environ.get("ASK_CLAUDE_BIN") or shutil.which("claude", path=path) or "claude"


def argv(folders: list, model: str, resume: str | None = None) -> list:
    out = [claude_bin(), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
           "--verbose", "--include-partial-messages",
           "--restricted", "--tools", "Read,Glob,Grep", "--strict-mcp-config",
           "--permission-prompts", "none", "--disable-slash-commands",
           "--disallowedTools", *[f"Read(//{g})" for g in DENIED],
           "--append-system-prompt", PROMPT, "--model", model, "--name", "Dashboard questions"]
    if folders:
        out += ["--add-dir", *folders]
    if resume:
        out += ["--resume", resume]
    return out


def tool_line(name: str, inp: dict) -> str:
    """What it is doing, in a few words."""
    what = os.path.basename(str(inp.get("file_path") or inp.get("path") or "").rstrip("/"))
    if name == "Read":
        return f"reading {what}…"
    if name == "Grep":
        return f"searching for “{str(inp.get('pattern', ''))[:30]}”…"
    return "looking for files…"


class Chat:
    """``messages``: [{"who": "you" | "claude" | "error", "text", "about"}]. The view sets
    ``on_change(kind)``: "messages" (one was added, or all went), "text" (the last one grew), "state"."""

    def __init__(self):
        self.messages: list = []
        self.on_change = None
        self.busy = False
        self.doing = ""                  # "thinking…", "reading x…" while busy
        self.session_id = None
        self._sent_context = None        # what it was last told is open
        self._proc = self._stdin = self._cancel = None
        self._model = self._folders = None
        self._gen = 0                    # output of an older process is ignored
        self._err: list = []
        self._idle = 0
        self._stopping = False
        self._blocks = 0                 # finished text blocks in this turn's answer
        self._partial = ""

    def _tell(self, kind: str) -> None:
        if self.on_change:
            try:
                self.on_change(kind)
            except Exception:
                traceback.print_exc()

    # -- talking ------------------------------------------------------------- #
    def ask(self, question: str, about: str = "", context: str = "", folders=(), cwd: str | None = None) -> bool:
        question = question.strip()
        if not question or self.busy:
            return False
        model = str(dashboard_config.load()["ask_model"])
        folders = list(folders)
        if self._proc and (model, folders) != (self._model, self._folders):
            self._close()                # both are start flags
        self.messages.append({"who": "you", "text": question, "about": about})
        self._stop_idle()
        self._partial, self._blocks, self._stopping = "", 0, False
        self.busy, self.doing = True, "thinking…"
        self._tell("messages")
        if not self._proc and not self._start(folders, model, cwd):
            return False
        text = question
        if context and context != self._sent_context:
            text = f"[What I have open on the page now]\n{context.strip()}\n\n[My question]\n{question}"
        if not self._write({"type": "user", "message": {"role": "user", "content": text}}):
            self._fail("Claude Code stopped before it got the question. Ask again.")
            self._close()
            return False
        self._sent_context = context
        return True

    def stop(self) -> None:
        if self.busy and self._proc:
            self._stopping = True
            self.doing = "stopping…"
            self._tell("state")
            self._write({"type": "control_request", "request_id": uuid.uuid4().hex,
                         "request": {"subtype": "interrupt"}})
            GLib.timeout_add_seconds(5, self._force_stop, self._gen)

    def _force_stop(self, gen: int) -> bool:
        if gen == self._gen and self.busy and self._stopping:
            self._close()
            self._end()
        return False

    def new(self) -> None:
        self._close()
        self.messages, self.session_id, self._sent_context = [], None, None
        self.busy, self.doing = False, ""
        self._tell("messages")

    # -- the process --------------------------------------------------------- #
    def _start(self, folders: list, model: str, cwd: str | None) -> bool:
        flags = Gio.SubprocessFlags
        launcher = Gio.SubprocessLauncher.new(flags.STDIN_PIPE | flags.STDOUT_PIPE | flags.STDERR_PIPE)
        launcher.set_cwd(cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~/.config/taskbar"))
        for var in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
            launcher.unsetenv(var)
        self._gen += 1
        gen, self._err = self._gen, []
        try:
            self._proc = launcher.spawnv(argv(folders, model, self.session_id))
        except GLib.Error as e:
            self._proc = None
            self._fail(f"Couldn't start Claude Code: {e.message}")
            return False
        self._model, self._folders = model, folders
        self._cancel = Gio.Cancellable()
        self._stdin = self._proc.get_stdin_pipe()
        for pipe, handler in ((self._proc.get_stdout_pipe(), self._line),
                              (self._proc.get_stderr_pipe(), self._err_line)):
            self._read(Gio.DataInputStream.new(pipe), handler, gen)
        self._proc.wait_async(self._cancel, self._exited, gen)
        return True

    def _read(self, stream, handler, gen) -> None:
        stream.read_line_async(GLib.PRIORITY_DEFAULT, self._cancel,
                               lambda s, res: self._got(s, res, handler, gen))

    def _got(self, stream, res, handler, gen) -> None:
        try:
            line, _n = stream.read_line_finish_utf8(res)
        except GLib.Error:
            return                       # cancelled, or the pipe closed
        if line is None or gen != self._gen:
            return
        try:
            handler(line)
        except Exception:                # a line in a new shape must not stop the reading
            traceback.print_exc()
        if gen == self._gen:
            self._read(stream, handler, gen)

    def _err_line(self, line: str) -> None:
        self._err = (self._err + [line])[-10:]

    def _write(self, obj) -> bool:
        try:
            self._stdin.write_all((json.dumps(obj) + "\n").encode(), None)
            self._stdin.flush(None)
            return True
        except (GLib.Error, AttributeError):
            return False

    def _exited(self, proc, res, gen) -> None:
        try:
            proc.wait_finish(res)
        except GLib.Error:
            pass
        if gen != self._gen:
            return
        self._proc = self._stdin = None
        self._stop_idle()
        if self.busy:
            why = next((x.strip() for x in reversed(self._err) if x.strip()), "")
            if self.session_id and "No conversation found" in why:
                self.session_id = self._sent_context = None
                why = "the earlier conversation is gone; the next question starts a new one"
            self._fail("Claude Code ended without an answer" + (f": {why}" if why else "."))

    def _close(self) -> None:
        self._stop_idle()
        proc, self._proc = self._proc, None
        self._gen += 1
        if self._cancel:
            self._cancel.cancel()
        self._stdin = None
        if proc:
            proc.force_exit()

    def _stop_idle(self) -> None:
        if self._idle:
            GLib.source_remove(self._idle)
            self._idle = 0

    def _idle_out(self) -> bool:
        self._idle = 0
        if not self.busy:
            self._close()
        return False

    # -- its output ---------------------------------------------------------- #
    def _answer(self) -> dict:
        m = self.messages[-1] if self.messages else None
        if m is None or m["who"] != "claude":
            m = {"who": "claude", "text": "", "about": "", "done": []}
            self.messages.append(m)
            self._tell("messages")
        return m

    def _show(self) -> None:
        m = self._answer()
        m["text"] = "\n\n".join(m["done"] + ([self._partial] if self._partial else []))
        self._tell("text")

    def _line(self, line: str) -> None:
        try:
            e = json.loads(line)
        except ValueError:
            return
        if not isinstance(e, dict) or e.get("parent_tool_use_id"):
            return
        t = e.get("type")
        if t == "system" and e.get("subtype") == "init":
            self.session_id = e.get("session_id") or self.session_id
        elif not self.busy:
            return
        elif t == "stream_event":
            d = (e.get("event") or {}).get("delta") or {}
            if d.get("type") == "text_delta" and d.get("text"):
                self.doing = "writing…"
                self._partial += d["text"]
                self._show()
        elif t == "assistant":
            for b in (e.get("message") or {}).get("content") or []:
                if b.get("type") == "text" and b.get("text"):
                    self._partial = ""
                    self._answer()["done"].append(b["text"].strip())
                    self._show()
                elif b.get("type") == "tool_use":
                    self.doing = tool_line(b.get("name") or "", b.get("input") or {})
                    self._tell("state")
        elif t == "user":
            self.doing = "thinking…"
            self._tell("state")
        elif t == "result":
            ok = not e.get("is_error") and e.get("subtype") == "success"
            if ok or self._stopping:
                if ok and self.messages[-1]["who"] != "claude" and e.get("result"):
                    self._answer()["done"].append(str(e["result"]))
                    self._show()
                self._end()
            else:
                why = str(e.get("result") or "; ".join(map(str, e.get("errors") or [])) or e.get("subtype") or "error")
                if "login" in why.lower() or "authenticat" in why.lower():
                    why += "\nOpen Claude Code in a terminal once to sign in."
                self._fail(why)

    def _end(self) -> None:
        if self._stopping:
            m = self.messages[-1]
            if m["who"] == "claude":
                m["stopped"] = True
            else:
                self.messages.append({"who": "claude", "text": "", "about": "", "done": [], "stopped": True})
        self.busy, self.doing, self._partial, self._stopping = False, "", "", False
        self._stop_idle()
        if self._proc:
            self._idle = GLib.timeout_add_seconds(IDLE_CLOSE, self._idle_out)
        self._tell("messages")

    def _fail(self, why: str) -> None:
        self.messages.append({"who": "error", "text": why, "about": ""})
        self._stopping = False
        self._end()


_CHAT: Chat | None = None


def chat() -> Chat:
    global _CHAT
    if _CHAT is None:
        _CHAT = Chat()
    return _CHAT
