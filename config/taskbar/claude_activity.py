#!/usr/bin/env python3
"""Claude Code activity by hour: what used the tokens, read from the local transcripts.

The Waybar collector (ai-usage-collect.sh) keeps daily totals only. This builds the detail behind
them for the dashboard's stats tabs (stats_page.py): per local hour, tokens by **session** (Claude's
own title for the conversation), **kind of work** (from the reply's tool calls) and **model**;
**project** is derived from the session (the folder it was started in). No GTK, no network.

Incremental index
    ``~/.cache/taskbar/claude-activity.json`` (rebuildable). Per transcript file: the byte offset read
    so far and that file's own hourly buckets, so each run reads only new bytes (milliseconds after
    the first build). A file that shrank is re-read from 0. A file Claude Code deleted (its old-log
    cleanup) keeps its buckets, as the collector keeps pruned days. Hours older than KEEP_DAYS go.

Counting
    "New tokens" = input + output + cache writes, the collector's definition; cache reads are kept
    as their own figure. **Each message is counted once.** Claude Code writes one transcript line
    per content block (text, thinking, each tool call), every one carrying the same message id and
    the same usage; summing lines counts a message once per block (2026-11-25: 9,314 of 15,807
    assistant lines were such repeats). Lines of one message are consecutive, so the message being
    read is held as ``pending`` (also across runs) and counted when the next one starts.
    Kind of work: the message's distinct tool kinds share its tokens equally; no tool = talking.
    Subagent transcripts (``<session>/subagents/*.jsonl``) count toward the parent session, as kind
    "subagents" -- the collector does not read them.
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import time
from datetime import datetime, timedelta

VERSION = 1
KEEP_DAYS = 90
TOK_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens")
RECENT_IDS = 64                     # message ids remembered per file (repeats are adjacent)

KINDS = ("editing", "reading", "commands", "web", "subagents", "connectors", "planning", "talking",
         "other")
_KIND = {"Edit": "editing", "Write": "editing", "NotebookEdit": "editing", "MultiEdit": "editing",
         "Read": "reading", "Grep": "reading", "Glob": "reading", "ToolSearch": "reading",
         "LS": "reading", "ListMcpResourcesTool": "reading", "ReadMcpResourceTool": "reading",
         "Bash": "commands", "bash": "commands", "BashOutput": "commands", "KillShell": "commands",
         "Monitor": "commands", "TaskStop": "commands",
         "WebFetch": "web", "WebSearch": "web",
         "Agent": "subagents", "Task": "subagents", "SendMessage": "subagents", "ListAgents": "subagents",
         "AskUserQuestion": "planning", "ExitPlanMode": "planning", "EnterPlanMode": "planning",
         "TaskCreate": "planning", "TaskUpdate": "planning", "TaskGet": "planning",
         "TaskList": "planning", "TodoWrite": "planning", "Skill": "planning"}


# -- where (read per call: a test's environment must win, see env-snapshot trap) -- #
def root() -> str:
    return os.environ.get("CLAUDE_ACTIVITY_ROOT") or os.path.expanduser("~/.claude/projects")


def cache_path() -> str:
    if p := os.environ.get("CLAUDE_ACTIVITY_CACHE"):
        return p
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "taskbar", "claude-activity.json")


def kind_of(tool: str) -> str:
    if tool.startswith("mcp__"):
        return "connectors"
    return _KIND.get(tool, "other")


def hour_key(ts: str) -> str | None:
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return t.astimezone().strftime("%Y-%m-%dT%H")


def project_of(cwd: str) -> str:
    home = os.path.expanduser("~")
    if cwd.startswith("/tmp/"):
        return "sandbox tests"
    if "/lo-claude/sessions" in cwd:
        return "lo-claude"
    if cwd.rstrip("/") == home:
        return "home"
    return os.path.basename(cwd.rstrip("/")) or cwd


# -- the index ------------------------------------------------------------- #
def empty() -> dict:
    return {"version": VERSION, "files": {}, "sessions": {}}


def load() -> dict:
    try:
        with open(cache_path(), encoding="utf-8") as fh:
            idx = json.load(fh)
        if idx.get("version") == VERSION and isinstance(idx.get("files"), dict):
            idx.setdefault("sessions", {})
            return idx
    except (OSError, ValueError):
        pass
    return empty()


def _save(idx: dict) -> None:
    path = cache_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(idx, fh, separators=(",", ":"))
    os.replace(tmp, path)


def _add(bucket: dict, dim: str, key: str, n: float) -> None:
    d = bucket.setdefault(dim, {})
    d[key] = d.get(key, 0) + n


def _flush(entry: dict, _sessions: dict | None = None) -> None:
    """Count the pending message into its file's hour bucket. (Sessions hold only names and
    the folder; their tokens are always summed from the buckets, so a re-read can't skew them.)"""
    p = entry.pop("pending", None)
    if not p or not p.get("hour"):
        return
    n, cr = p["n"], p["cr"]
    b = entry["hours"].setdefault(p["hour"], {"t": 0, "cr": 0})
    b["t"] += n
    b["cr"] += cr
    _add(b, "s", p["sid"], n)
    _add(b, "m", p["model"], n)
    kinds = p["kinds"] or ["talking"]
    for k in kinds:
        _add(b, "k", k, n / len(kinds))


def _session_of(path: str) -> tuple[str, bool]:
    """(session id, is a subagent file)."""
    parts = path.split(os.sep)
    if len(parts) >= 3 and parts[-2] == "subagents":
        return parts[-3], True
    return os.path.splitext(parts[-1])[0], False


def _user_prompt(o: dict) -> str | None:
    if o.get("isMeta"):
        return None
    c = (o.get("message") or {}).get("content")
    if isinstance(c, list):
        c = next((b.get("text") for b in c if isinstance(b, dict) and b.get("type") == "text"), None)
    if not isinstance(c, str):
        return None
    c = " ".join(c.split())
    if c.startswith("[") and "]" in c:          # a tool's preamble ("[Project: … Brief: …]")
        c = c[c.index("]") + 1:].strip()
    return c if c and not c.startswith("<") else None


def _read_file(path: str, entry: dict, sessions: dict) -> None:
    sid, sub = _session_of(path)
    sess = sessions.setdefault(sid, {})
    recent = entry.setdefault("recent", [])
    with open(path, "rb") as fh:
        fh.seek(entry["offset"])
        for raw in fh:                          # streamed: a 70 MiB transcript is never held whole
            if not raw.endswith(b"\n"):        # still being written: read it next time
                break
            entry["offset"] += len(raw)
            _read_line(raw, entry, sessions, sess, sid, sub, recent)


def _read_line(raw: bytes, entry: dict, sessions: dict, sess: dict, sid: str, sub: bool,
               recent: list) -> None:
    """One transcript line: a reply (counted once per message), a title, or the first prompt."""
    if b'"type":"assistant"' in raw:
        try:
            o = json.loads(raw)
        except ValueError:
            return
        if o.get("type") != "assistant":
            return
        msg = o.get("message") or {}
        mid = msg.get("id") or o.get("uuid")
        if not sub and o.get("cwd") and "cwd" not in sess:
            sess["cwd"] = o["cwd"]
        kinds = []
        if sub:
            kinds.append("subagents")
        for b in msg.get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                k = kind_of(str(b.get("name", "")))
                if k not in kinds:
                    kinds.append(k)
        pend = entry.get("pending")
        if pend and pend["id"] == mid:          # another block of the same message
            for k in kinds:
                if k not in pend["kinds"]:
                    pend["kinds"].append(k)
            return
        if mid in recent:                       # already counted (a repeat after a flush)
            return
        _flush(entry, sessions)
        u = msg.get("usage") or {}
        n = sum(int(u.get(k, 0) or 0) for k in TOK_KEYS)
        cr = int(u.get("cache_read_input_tokens", 0) or 0)
        recent.append(mid)
        del recent[:-RECENT_IDS]
        if not n and not cr:
            return
        entry["pending"] = {"id": mid, "hour": hour_key(o.get("timestamp", "")), "sid": sid,
                            "ts": o.get("timestamp", ""), "n": n, "cr": cr,
                            "model": msg.get("model") or "unknown", "kinds": kinds}
    elif not sub and (b'"type":"ai-title"' in raw or b'"type":"custom-title"' in raw):
        try:
            o = json.loads(raw)
        except ValueError:
            return
        if o.get("type") == "custom-title" and o.get("customTitle"):
            sess["custom"] = o["customTitle"]
        elif t := o.get("aiTitle"):
            # The first titles are prose; later ones become the session's hyphenated slug.
            sess["title" if " " in t.strip() else "slug"] = t
    elif not sub and "prompt" not in sess and b'"type":"user"' in raw:
        try:
            o = json.loads(raw)
        except ValueError:
            return
        if o.get("type") == "user" and (p := _user_prompt(o)):
            sess["prompt"] = p[:80]


def update(idx: dict | None = None) -> dict:
    """Read what is new in every transcript, save, and return the index. One run at a time
    (flock); a second caller just gets the saved index."""
    lock = cache_path() + ".lock"
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "w") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return load()
        idx = load() if idx is None else idx    # read under the lock: never a stale copy
        files, sessions = idx["files"], idx["sessions"]
        base = root()
        paths = glob.glob(os.path.join(base, "*", "*.jsonl")) + \
            glob.glob(os.path.join(base, "*", "*", "subagents", "*.jsonl"))
        for path in paths:
            try:
                st = os.stat(path)
            except OSError:
                continue
            e = files.get(path)
            if e is None or st.st_size < e["offset"]:      # new, or rewritten shorter: from the start
                e = files[path] = {"offset": 0, "hours": {}}
            e.pop("gone", None)
            if st.st_size > e["offset"]:
                try:
                    _read_file(path, e, sessions)
                except OSError:
                    continue
        for path, e in files.items():
            if not os.path.exists(path):
                e["gone"] = True
                _flush(e, sessions)
        _prune(idx)
        idx["updated"] = time.time()
        # what the page compares: changes only when there is new data, not on every run
        idx["data"] = [sum(e["offset"] for e in files.values()), len(files)]
        _save(idx)
    return idx


def _prune(idx: dict) -> None:
    cut = (datetime.now() - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%dT%H")
    for e in idx["files"].values():
        for h in [h for h in e["hours"] if h < cut]:
            del e["hours"][h]
    live = {sid for e in idx["files"].values() for b in e["hours"].values() for sid in b.get("s", {})}
    live |= {e["pending"]["sid"] for e in idx["files"].values() if e.get("pending")}
    # a session whose transcript is still there keeps its name even before its first counted
    # reply (its prompt / title lines are read only once)
    live |= {_session_of(p)[0] for p, e in idx["files"].items() if not e.get("gone")}
    for sid in [s for s in idx["sessions"] if s not in live]:
        del idx["sessions"][sid]


# -- reading it ------------------------------------------------------------- #
def hours(idx: dict) -> dict:
    """Every file's buckets (and pending messages) merged: hour -> {t, cr, s, k, m}."""
    out: dict = {}
    for e in idx["files"].values():
        items = list(e["hours"].items())
        if p := e.get("pending"):
            if p.get("hour"):
                kinds = p["kinds"] or ["talking"]
                items.append((p["hour"], {"t": p["n"], "cr": p["cr"], "s": {p["sid"]: p["n"]},
                                          "m": {p["model"]: p["n"]},
                                          "k": {k: p["n"] / len(kinds) for k in kinds}}))
        for h, b in items:
            o = out.setdefault(h, {"t": 0, "cr": 0, "s": {}, "k": {}, "m": {}})
            o["t"] += b.get("t", 0)
            o["cr"] += b.get("cr", 0)
            for dim in ("s", "k", "m"):
                for key, n in b.get(dim, {}).items():
                    o[dim][key] = o[dim].get(key, 0) + n
    return out


def session_name(idx: dict, sid: str) -> str:
    s = idx["sessions"].get(sid, {})
    slug = s.get("slug", "").replace("-", " ").strip()
    return (s.get("custom") or s.get("title") or (slug[:1].upper() + slug[1:] if slug else "")
            or s.get("prompt") or f"session {sid[:8]}")


def session_project(idx: dict, sid: str) -> str:
    s = idx["sessions"].get(sid, {})
    return project_of(s["cwd"]) if s.get("cwd") else "unknown"


def split(idx: dict, bucket: dict, by: str) -> dict:
    """One merged bucket's tokens by "session" (titles), "project", "kind" or "model"."""
    if by == "kind":
        return dict(bucket.get("k", {}))
    if by == "model":
        return {m.replace("claude-", ""): n for m, n in bucket.get("m", {}).items()}
    out: dict = {}
    for sid, n in bucket.get("s", {}).items():
        key = session_name(idx, sid) if by == "session" else session_project(idx, sid)
        out[key] = out.get(key, 0) + n
    return out


def series(idx: dict, merged: dict, days: list[str], by: str, unit: str) -> list[tuple[str, dict]]:
    """[(label key, {name: tokens})] per hour of days[0] (unit "hour") or per day (unit "day")."""
    if unit == "hour":
        day = days[0]
        return [(f"{day}T{h:02d}", split(idx, merged.get(f"{day}T{h:02d}", {}), by)) for h in range(24)]
    out = []
    for day in days:
        acc: dict = {}
        for h in range(24):
            for k, n in split(idx, merged.get(f"{day}T{h:02d}", {}), by).items():
                acc[k] = acc.get(k, 0) + n
        out.append((day, acc))
    return out


def totals(merged: dict, days: list[str]) -> tuple[float, float]:
    """(new tokens, cache reads) over the days."""
    t = cr = 0
    for day in days:
        for h in range(24):
            b = merged.get(f"{day}T{h:02d}")
            if b:
                t += b["t"]
                cr += b["cr"]
    return t, cr


def hour_profile(merged: dict, days: list[str]) -> list[float]:
    """Average tokens per hour of the day over the days (all days count, idle ones as 0)."""
    acc = [0.0] * 24
    for day in days:
        for h in range(24):
            b = merged.get(f"{day}T{h:02d}")
            if b:
                acc[h] += b["t"]
    return [a / max(1, len(days)) for a in acc]


def top_sessions(idx: dict, merged: dict, days: list[str], n: int = 12) -> list[dict]:
    """Sessions active in the days: title, project, tokens in the range, first/last hour seen."""
    acc: dict = {}
    for day in days:
        for h in range(24):
            key = f"{day}T{h:02d}"
            for sid, t in merged.get(key, {}).get("s", {}).items():
                a = acc.setdefault(sid, {"tokens": 0, "first": key, "last": key})
                a["tokens"] += t
                a["first"] = min(a["first"], key)
                a["last"] = max(a["last"], key)
    rows = [{"sid": sid, "title": session_name(idx, sid), "project": session_project(idx, sid), **a}
            for sid, a in acc.items()]
    rows.sort(key=lambda r: -r["tokens"])
    return rows[:n]


if __name__ == "__main__":
    t0 = time.monotonic()
    ix = update()
    m = hours(ix)
    print(f"{len(ix['files'])} files, {len(ix['sessions'])} sessions, {len(m)} hours, "
          f"{time.monotonic() - t0:.2f} s")
