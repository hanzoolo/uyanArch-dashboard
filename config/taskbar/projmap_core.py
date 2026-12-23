#!/usr/bin/env python3
"""Project workflow (UyanixFlow, projmap.py): the data half, stdlib only, no GTK.

Each app project keeps its own map and notes in a ``.projmap/`` folder in its repo, so Claude Code
working in that project sees them too:

    .projmap/map.md          what the project is, in five layers (format: FORMAT below)
    .projmap/comments.json   comments pinned to a module or the whole project (yours and Claude's)
    .projmap/activity.json   what Claude worked on last, and whether it finished
    .projmap/visuals.json    pictures of modules: now (screenshots), mock-ups, rules, references, bugs;
    .projmap/visuals/        the image files, one folder per module

The list of projects is ``~/.config/taskbar/projmap-projects.json``; where boxes sit on the board
is ``~/.local/share/taskbar/projmap-layout.json`` (screen state, not the project's).

Claude Code updates comments and activity through this file's command line (it never edits the
JSON by hand), so the store stays locked and well-formed:

    projmap_core.py list
    projmap_core.py report <project>
    projmap_core.py add-project <path> [--id ID] [--name NAME]
    projmap_core.py comment <project> <target> <type> <text> [--claude]
    projmap_core.py resolve <project> <comment-id> <done|not_done|partly|discussed|open> <reason> [--files a,b]
    projmap_core.py activity <project> --modules id,id [--files a,b] [--unfinished NOTE | --note NOTE]
    projmap_core.py prompt <project> --exec <comment-id> | --check
    projmap_core.py visual add <project> <module> <image> [--kind now|planned|rule|reference|bug] [--state S]
                    [--source test|phone|you|claude] [--note N] [--before <visual-id>] [--comment <comment-id>]
    projmap_core.py visual list <project> [module] | visual remove <project> <visual-id>
    projmap_core.py visual label <project> <visual-id> [--title T] [--about A]
    projmap_core.py visual callout <project> <visual-id> add <x> <y> <name> <text> | clear
"""
from __future__ import annotations

import fcntl
import fnmatch
import json
import os
import re
import secrets
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
SELF = os.path.join(HERE, "projmap_core.py")
PROJECTS_FILE = os.environ.get("PROJMAP_PROJECTS") or os.path.join(HERE, "projmap-projects.json")
FOLDER = ".projmap"

LAYERS = ("features", "structure", "runtime", "instructions", "plans")
LAYER_NAMES = {"features": "Features", "structure": "Structure", "runtime": "Runtime & connections",
               "instructions": "Instructions", "plans": "Plans"}
LAYER_HINT = {"features": "What the app does, and the parts inside each feature",
              "structure": "The code: folders and files, and which import which",
              "runtime": "What runs and what it talks to: processes, stores, services, other apps",
              "instructions": "The rules and docs Claude follows in this project, and where they apply",
              "plans": "Pending, in progress, future and parked work, each on the module it changes"}
PLAN_STATES = ("in-progress", "pending", "future", "parked", "idea", "done")
COMMENT_TYPES = ("plan", "suggestion", "question", "change", "bug", "note")
TYPE_NAMES = {"plan": "Plan", "suggestion": "Suggestion", "question": "Question", "change": "Change request",
              "bug": "Bug", "note": "Note"}
STATES = ("open", "discussed", "done", "not_done", "partly")
STATE_NAMES = {"open": "Open", "discussed": "Discussed", "done": "Done", "not_done": "Not done",
               "partly": "Partly done"}
PROJECT = "project"                   # a comment's target for the whole project
VISUAL_KINDS = ("now", "planned", "rule", "reference", "bug")
VISUAL_NAMES = {"now": "Now", "planned": "Mock-up", "rule": "Rule", "reference": "Reference", "bug": "Bug"}
VISUAL_TABS = {"now": ("now", "reference", "bug"), "planned": ("planned",), "rules": ("rule",)}
VISUAL_SOURCES = ("test", "phone", "you", "claude")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif")

FORMAT = """\
.projmap/map.md format (one file per project; Markdown, edited by you or Claude):

    # <Project name>
    summary: one line on what it is
    docs: CLAUDE.md, docs/SPEC.md          (the files that own the facts; the map points, never copies)

    ## Features | ## Structure | ## Runtime | ## Instructions | ## Plans
    - **Name**: what it is or does
      - files: lib/data/, lib/main.dart   (folders end in /; globs allowed)
      - uses: Other name, Another          (boxes in the same layer this one needs -> arrows)
      - kind: screen | service | store | api | process | package | rule | doc ...
      - status: pending | in-progress | future | parked | idea | done      (Plans)
      - module: Name, Name                 (Plans: what it changes; Instructions: where it applies)
      - leads: Name, Name                  (Features that are screens: which screens you can go to from it)
      - learn: what this part is, in one plain sentence
      - study: topic; topic; topic         (things worth studying here)
      - **Part**: a part inside it (same keys, nested as deep as needed)
"""
KEYS = ("files", "uses", "kind", "status", "module", "learn", "study", "doc", "leads")
REFS = ("uses", "module", "leads")        # keys whose values name other modules
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NAMED = re.compile(r"^\*\*(.+?)\*\*\s*[:—–-]?\s*(.*)$")
_KEY = re.compile(r"^([a-z]+):\s*(.*)$")


# -- projects ------------------------------------------------------------------ #
@dataclass
class Project:
    id: str
    name: str
    path: str

    @property
    def folder(self) -> str:
        return os.path.join(self.path, FOLDER)

    def file(self, name: str) -> str:
        return os.path.join(self.folder, name)


def projects() -> list:
    try:
        with open(PROJECTS_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    for p in raw.get("projects", []) if isinstance(raw, dict) else []:
        try:
            out.append(Project(str(p["id"]), str(p.get("name") or p["id"]), os.path.expanduser(str(p["path"]))))
        except (KeyError, TypeError):
            continue
    return out


def project(pid: str) -> Project:
    for p in projects():
        if p.id == pid:
            return p
    raise SystemExit(f"no project '{pid}' in {PROJECTS_FILE}")


def add_project(path: str, pid: str | None = None, name: str | None = None) -> Project:
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(path):
        raise SystemExit(f"not a folder: {path}")
    pid = pid or re.sub(r"[^a-z0-9-]+", "-", os.path.basename(path).lower()).strip("-")
    with _locked(PROJECTS_FILE) as data:
        rows = data.setdefault("projects", [])
        if any(r.get("id") == pid for r in rows):
            raise SystemExit(f"'{pid}' is already a project")
        home = os.path.expanduser("~")
        rows.append({"id": pid, "name": name or os.path.basename(path),
                     "path": "~" + path[len(home):] if path.startswith(home + "/") else path})
    return Project(pid, name or os.path.basename(path), path)


# -- the map --------------------------------------------------------------------- #
@dataclass
class Module:
    id: str                            # "<layer>/<slug path>"
    layer: str
    name: str
    text: str = ""
    props: dict = field(default_factory=dict)
    children: list = field(default_factory=list)
    parent: str | None = None
    line: int = 0

    def get(self, key: str) -> str:
        return self.props.get(key, "")

    def items(self, key: str) -> list:
        sep = ";" if key == "study" else ","
        return [x.strip() for x in self.get(key).split(sep) if x.strip()]

    @property
    def files(self) -> list:
        return [f.strip("`") for f in self.items("files")]


@dataclass
class Map:
    name: str = ""
    summary: str = ""
    docs: list = field(default_factory=list)
    layers: dict = field(default_factory=lambda: {k: [] for k in LAYERS})   # top-level modules
    modules: dict = field(default_factory=dict)                            # id -> Module, every depth
    problems: list = field(default_factory=list)
    exists: bool = True


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "x"


def _layer_of(heading: str) -> str | None:
    h = heading.lower()
    for k in LAYERS:
        if h.startswith(k[:6]):
            return k
    if h.startswith("service") or h.startswith("connection"):
        return "runtime"
    return None


def parse_map(text: str) -> Map:
    m = Map()
    layer = None
    stack: list = []                   # [(indent, Module)]
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.startswith("# ") and not m.name:
            m.name = line[2:].strip()
            continue
        if line.startswith("## "):
            layer = _layer_of(line[3:].strip())
            stack = []
            if layer is None:
                m.problems.append(f"line {n}: unknown section '{line[3:].strip()}'")
            continue
        if layer is None:
            k = _KEY.match(line.strip())
            if k and k.group(1) == "summary":
                m.summary = k.group(2)
            elif k and k.group(1) == "docs":
                m.docs = [d.strip().strip("`") for d in k.group(2).split(",") if d.strip()]
            continue
        b = _BULLET.match(line)
        if not b:
            continue
        indent = len(b.group(1).replace("\t", "    "))
        body = b.group(2).strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        named = _NAMED.match(body)
        if named:
            parent = stack[-1][1] if stack else None
            base = (parent.id + "/") if parent else (layer + "/")
            mid = base + slug(named.group(1))
            while mid in m.modules:
                mid += "-2"
            mod = Module(mid, layer, named.group(1).strip(), named.group(2).strip(),
                         parent=parent.id if parent else None, line=n)
            m.modules[mid] = mod
            (parent.children if parent else m.layers[layer]).append(mod)
            stack.append((indent, mod))
            continue
        k = _KEY.match(body)
        if k and stack and k.group(1) in KEYS:
            owner, key, val = stack[-1][1], k.group(1), k.group(2).strip()
            if key in owner.props and key not in ("learn", "kind", "status"):
                val = owner.props[key] + ("; " if key == "study" else ", ") + val
            owner.props[key] = val
        elif stack:
            stack[-1][1].text = (stack[-1][1].text + " " + body).strip()
    for mod in m.modules.values():
        for want in mod.items("uses") + mod.items("module") + mod.items("leads"):
            if not find(m, want, mod.layer if want in mod.items("uses") else None):
                m.problems.append(f"line {mod.line}: '{mod.name}' names '{want}', which isn't on the map")
    return m


def find(m: Map, name: str, layer: str | None = None) -> Module | None:
    """A module by name (case ignored): in ``layer`` first, then anywhere; shallow before deep."""
    want = name.strip().strip("*").lower()
    mods = sorted(m.modules.values(), key=lambda x: (x.id.count("/"), x.line))
    for mod in mods:
        if mod.name.lower() == want and (layer is None or mod.layer == layer):
            return mod
    if layer:
        return find(m, name)
    return None


def load_map(p: Project) -> Map:
    try:
        with open(p.file("map.md"), encoding="utf-8") as fh:
            m = parse_map(fh.read())
    except OSError:
        m = Map(name=p.name, exists=False)
    m.name = m.name or p.name
    return m


def uses(m: Map, mod: Module) -> list:
    out = []
    for n in mod.items("uses"):
        t = find(m, n, mod.layer)
        if t and t.id != mod.id:
            out.append(t)
    return out


def leads(m: Map, mod: Module) -> list:
    """The screens a screen can take you to (its ``leads:``)."""
    out = []
    for n in mod.items("leads"):
        t = find(m, n, mod.layer)
        if t and t.id != mod.id:
            out.append(t)
    return out


def screens(m: Map, visuals: list) -> list:
    """Feature module ids that are screens: they have a picture of how they look now, or lead somewhere,
    or are led to. In map order."""
    shown = {v.get("module") for v in visuals if v.get("kind") == "now"}
    mods = sorted((x for x in m.modules.values() if x.layer == "features"), key=lambda x: x.line)
    linked = set()
    for x in mods:
        to = leads(m, x)
        linked |= {t.id for t in to if t.layer == "features"} | ({x.id} if to else set())
    return [x.id for x in mods if x.id in shown or x.id in linked]


def targets(m: Map, mod: Module) -> list:
    """What a plan changes, or where an instruction applies."""
    return [t for t in (find(m, n) for n in mod.items("module")) if t]


FLOW_ORDER = ("plans", "features", "structure", "runtime", "instructions")   # ALL's lanes, left to right
FLOW_KINDS = {"leads": "leads to", "uses": "needs", "built": "built in", "runs": "runs on", "plan": "changes", "rule": "applies to"}


def top(m: Map, mid: str) -> str:
    """The top-level module a module or part belongs to."""
    a = ancestors(m, mid)
    return a[0].id if a else mid


def all_files(mod: Module) -> list:
    out = list(mod.files)
    for c in mod.children:
        out += all_files(c)
    return out


def _overlap(a: str, b: str) -> bool:
    a, b = a.strip().lstrip("./"), b.strip().lstrip("./")
    if not a or not b:
        return False
    if any(ch in a for ch in "*?[") or any(ch in b for ch in "*?["):
        return fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a)
    return _match(a, b) or _match(b, a)


def flow_links(m: Map) -> list:
    """How the top-level modules of all five layers connect, for the ALL board: [(from id, to id, kind)].

    * uses   a module needs another in its own layer (`uses:`)
    * built  a feature's files lie in a structure module's files (the code it is built in)
    * runs   a structure module's files touch a runtime module's (a feature's too, when no code module covers it)
    * plan   a plan changes a module (`module:`), drawn to that module's top level
    * rule   an instruction applies to a module (`module:`)
    """
    out, seen = [], set()

    def add(a, b, kind):
        if a != b and (a, b) not in seen:
            seen.add((a, b))
            out.append((a, b, kind))

    files = {x.id: all_files(x) for k in LAYERS for x in m.layers[k]}

    def touch(a, b):
        return any(_overlap(f, g) for f in files[a] for g in files[b])

    for k in LAYERS:
        for x in m.layers[k]:
            for t in uses(m, x):
                add(x.id, top(m, t.id), "uses")
    for f in m.layers["features"]:
        built = [s.id for s in m.layers["structure"] if touch(f.id, s.id)]
        for s in built:
            add(f.id, s, "built")
        if not built:
            for r in m.layers["runtime"]:
                if touch(f.id, r.id):
                    add(f.id, r.id, "runs")
    for s in m.layers["structure"]:
        for r in m.layers["runtime"]:
            if touch(s.id, r.id):
                add(s.id, r.id, "runs")
    for k, kind in (("plans", "plan"), ("instructions", "rule")):
        for x in m.layers[k]:
            for t in targets(m, x):
                add(x.id, top(m, t.id), kind)
    return out


def ancestors(m: Map, mid: str) -> list:
    out = []
    while mid:
        mod = m.modules.get(mid)
        if not mod:
            break
        out.append(mod)
        mid = mod.parent
    return out[::-1]


# -- files and git ------------------------------------------------------------------ #
def _match(path: str, pattern: str) -> bool:
    pattern = pattern.strip().lstrip("./")
    if not pattern:
        return False
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatch(path, pattern)
    return path == pattern or path.startswith(pattern.rstrip("/") + "/")


def modules_for_file(m: Map, rel: str) -> list:
    """The deepest modules whose files cover ``rel`` (a part beats its feature)."""
    hits = [mod for mod in m.modules.values() if any(_match(rel, f) for f in mod.files)]
    return [h for h in hits if not any(o.id.startswith(h.id + "/") for o in hits)]


def file_state(p: Project, pattern: str) -> str:
    """'' (there), 'missing' or 'glob'."""
    pattern = pattern.strip()
    if any(c in pattern for c in "*?["):
        return "glob"
    return "" if os.path.exists(os.path.join(p.path, pattern)) else "missing"


def git(p: Project, *args, timeout: float = 4.0) -> str:
    try:
        r = subprocess.run(["git", "-C", p.path, *args], capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def changed_files(p: Project) -> list:
    out = []
    for line in git(p, "status", "--porcelain", "--untracked-files=normal").splitlines():
        if len(line) > 3:
            path = line[3:].split(" -> ")[-1].strip('"')
            if not path.startswith(FOLDER + "/"):
                out.append(path)
    return out


def last_commit(p: Project) -> tuple:
    """(unix time, subject) of HEAD, or (0, '')."""
    raw = git(p, "log", "-1", "--format=%ct%x09%s")
    if "\t" not in raw:
        return 0, ""
    t, s = raw.strip().split("\t", 1)
    return int(t), s


# -- Claude's sessions in this project ---------------------------------------------- #
def transcript_dir(p: Project) -> str:
    return os.path.expanduser("~/.claude/projects/" + re.sub(r"[^A-Za-z0-9]", "-", p.path))


def last_session(p: Project) -> dict:
    """The newest Claude Code session run in the project folder: when, and which files it wrote.
    {} if there is none. Read from its transcript; only tool calls that write files count."""
    d = transcript_dir(p)
    try:
        files = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".jsonl")]
    except OSError:
        return {}
    files = [f for f in files if os.path.getsize(f) > 0]
    if not files:
        return {}
    newest = max(files, key=os.path.getmtime)
    wrote, last_ts, ended = [], "", ""
    try:
        with open(newest, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"tool_use"' not in line and '"timestamp"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                last_ts = e.get("timestamp") or last_ts
                msg = e.get("message") or {}
                if e.get("type") == "assistant":
                    for b in msg.get("content") or []:
                        if isinstance(b, dict) and b.get("type") == "tool_use" and \
                                b.get("name") in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                            fp = str((b.get("input") or {}).get("file_path") or (b.get("input") or {}).get("notebook_path") or "")
                            if fp.startswith(p.path + "/"):
                                rel = fp[len(p.path) + 1:]
                                if rel in wrote:
                                    wrote.remove(rel)
                                wrote.append(rel)
                    stop = msg.get("stop_reason")
                    if stop:
                        ended = stop
    except OSError:
        return {}
    return {"session": os.path.basename(newest)[:-6], "time": last_ts or
            datetime.fromtimestamp(os.path.getmtime(newest)).isoformat(), "files": wrote,
            "ended": ended, "mtime": os.path.getmtime(newest)}


# -- the stores in .projmap/ --------------------------------------------------------- #
class _locked:
    """``with _locked(path) as data:`` read a JSON object under a lock, written back atomically."""

    def __init__(self, path: str, write: bool = True):
        self.path, self.write = path, write

    def __enter__(self) -> dict:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = open(self.path + ".lock", "w")
        fcntl.flock(self._lock, fcntl.LOCK_EX)
        try:
            with open(self.path, encoding="utf-8") as fh:
                self.data = json.load(fh)
            if not isinstance(self.data, dict):
                raise ValueError
        except FileNotFoundError:
            self.data = {}
        except ValueError:
            fcntl.flock(self._lock, fcntl.LOCK_UN)
            self._lock.close()
            raise SystemExit(f"{self.path} isn't valid JSON; fix it by hand (nothing was changed)")
        return self.data

    def __exit__(self, exc, *_):
        try:
            if exc is None and self.write:
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, indent=1, ensure_ascii=False)
                    fh.write("\n")
                os.replace(tmp, self.path)
        finally:
            fcntl.flock(self._lock, fcntl.LOCK_UN)
            self._lock.close()
            try:
                os.unlink(self.path + ".lock")
            except OSError:
                pass
        return False


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def comments(p: Project) -> list:
    return [c for c in _read(p.file("comments.json")).get("comments", []) if isinstance(c, dict) and c.get("id")]


def add_comment(p: Project, target: str, ctype: str, text: str, author: str = "you", context: str = "",
                pin: dict | None = None) -> dict:
    if ctype not in COMMENT_TYPES:
        raise SystemExit(f"type must be one of {', '.join(COMMENT_TYPES)}")
    if not text.strip():
        raise SystemExit("empty comment")
    c = {"id": "c" + secrets.token_hex(3), "target": target, "type": ctype, "author": author,
         "text": text.strip(), "created": now(), "status": "open", "reason": "", "files": [], "updated": ""}
    if context:
        c["discussion"] = context
    if pin:                              # a spot on a picture: {"visual": id, "x": 0-1, "y": 0-1}
        c["pin"] = {"visual": str(pin["visual"]), "x": round(float(pin["x"]), 4), "y": round(float(pin["y"]), 4)}
    with _locked(p.file("comments.json")) as d:
        d.setdefault("comments", []).append(c)
    return c


def update_comment(p: Project, cid: str, **changes) -> dict:
    with _locked(p.file("comments.json")) as d:
        for c in d.get("comments", []):
            if c.get("id") == cid:
                if "status" in changes and changes["status"] not in STATES:
                    raise SystemExit(f"status must be one of {', '.join(STATES)}")
                c.update({k: v for k, v in changes.items() if v is not None})
                c["updated"] = now()
                return c
    raise SystemExit(f"no comment {cid} in {p.id}")


def remove_comment(p: Project, cid: str) -> None:
    with _locked(p.file("comments.json")) as d:
        d["comments"] = [c for c in d.get("comments", []) if c.get("id") != cid]


def activity(p: Project) -> list:
    """Newest first: [{time, modules, files, finished, note, comments}]."""
    rows = _read(p.file("activity.json")).get("sessions", [])
    return sorted([r for r in rows if isinstance(r, dict)], key=lambda r: r.get("time", ""), reverse=True)


def record_activity(p: Project, modules: list, files: list, finished: bool, note: str, cids: list) -> dict:
    row = {"time": now(), "modules": modules, "files": files, "finished": finished, "note": note,
           "comments": cids}
    with _locked(p.file("activity.json")) as d:
        d["sessions"] = ([row] + [r for r in d.get("sessions", []) if isinstance(r, dict)])[:30]
    return row


# -- visuals: pictures of a module (.projmap/visuals/ + visuals.json) ------------------------ #
def visuals(p: Project) -> list:
    out = []
    for v in _read(p.file("visuals.json")).get("visuals", []):
        if isinstance(v, dict) and v.get("id") and v.get("file"):
            v["path"] = p.file(v["file"])
            out.append(v)
    return out


def _vis_dir(module: str) -> str:
    return "visuals/" + module.replace("/", "__")


def add_visual(p: Project, module: str, src: str, kind: str = "now", state: str = "", source: str = "you",
               note: str = "", before: str = "", comment: str = "", replace: bool = True) -> dict:
    """Copy an image into .projmap/visuals/<module>/ and list it. With ``replace``, a picture of the same
    module, kind, state and source is updated in place (a re-capture keeps its id, so pins stay)."""
    import shutil
    if kind not in VISUAL_KINDS:
        raise SystemExit(f"kind must be one of {', '.join(VISUAL_KINDS)}")
    ext = os.path.splitext(src)[1].lower()
    if ext not in IMAGE_EXT or not os.path.isfile(src):
        raise SystemExit(f"not an image file: {src}")
    state = state.strip() or os.path.splitext(os.path.basename(src))[0]
    with _locked(p.file("visuals.json")) as d:
        rows = d.setdefault("visuals", [])
        v = next((x for x in rows if replace and x.get("module") == module and x.get("kind") == kind
                  and x.get("state") == state and x.get("source") == source), None)
        if v is None:
            v = {"id": "v" + secrets.token_hex(3), "module": module, "kind": kind, "state": state, "source": source}
            rows.append(v)
        rel = f"{_vis_dir(module)}/{slug(kind + '-' + state)}-{v['id']}{ext}"
        if v.get("file") and v["file"] != rel:
            try:
                os.unlink(p.file(v["file"]))
            except OSError:
                pass
        os.makedirs(os.path.dirname(p.file(rel)), exist_ok=True)
        if os.path.abspath(src) != os.path.abspath(p.file(rel)):
            if v.get("callouts") and not _same_bytes(src, p.file(v.get("file") or rel)):
                v["check_callouts"] = True          # a new picture: the spots may have moved
            shutil.copyfile(src, p.file(rel))
        v.update({"file": rel, "created": now(), "commit": git(p, "rev-parse", "--short", "HEAD").strip(),
                  "note": note or v.get("note", "")})
        if before:
            v["before"] = before
        if comment:
            v["comment"] = comment
    v = dict(v)
    v["path"] = p.file(v["file"])
    return v


def _same_bytes(a: str, b: str) -> bool:
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            return fa.read() == fb.read()
    except OSError:
        return False


# -- what a picture says: title, explanation, numbered callouts ----------------------------- #
# ``by`` records who wrote each piece; Claude (the command line) never replaces or removes yours.
def _row(d: dict, vid: str, pid: str) -> dict:
    v = next((x for x in d.get("visuals", []) if x.get("id") == vid), None)
    if v is None:
        raise SystemExit(f"no picture {vid} in {pid}")
    return v


def label_visual(p: Project, vid: str, title: str | None = None, about: str | None = None,
                 by: str = "you") -> list:
    """Set a picture's title and/or explanation. Returns the fields kept because you wrote them."""
    kept = []
    with _locked(p.file("visuals.json")) as d:
        v = _row(d, vid, p.id)
        for key, val in (("title", title), ("about", about)):
            if val is None or val.strip() == v.get(key, ""):
                continue
            if by != "you" and v.get(key) and v.get(key + "_by") == "you":
                kept.append(key)
                continue
            v[key], v[key + "_by"] = val.strip(), by
    return kept


def set_callout(p: Project, vid: str, name: str, text: str, x: float | None = None, y: float | None = None,
                cid: str = "", by: str = "you") -> str:
    """Add a callout at (x, y), fractions of the picture, or (``cid``) change one. Returns its id."""
    if not name.strip():
        raise SystemExit("Give the spot a short name.")
    with _locked(p.file("visuals.json")) as d:
        v = _row(d, vid, p.id)
        rows = v.setdefault("callouts", [])
        c = next((c for c in rows if c.get("id") == cid), None)
        if c is None:
            if cid or x is None or y is None:
                raise SystemExit("that callout is gone")
            if not (0 <= x <= 1 and 0 <= y <= 1):
                raise SystemExit("x and y are fractions of the picture, 0 to 1")
            c = {"id": "k" + secrets.token_hex(3), "x": round(x, 4), "y": round(y, 4)}
            rows.append(c)
        c.update({"name": name.strip(), "text": text.strip(), "by": by})
        return c["id"]


def remove_callout(p: Project, vid: str, cid: str = "", by: str = "you") -> None:
    """Remove one callout, or (no ``cid``) all of them; anyone but you removes only their own."""
    with _locked(p.file("visuals.json")) as d:
        v = _row(d, vid, p.id)
        v["callouts"] = [c for c in v.get("callouts", [])
                         if (cid and c.get("id") != cid) or (by != "you" and c.get("by") == "you")]
        if not v["callouts"]:
            v.pop("check_callouts", None)


def keep_before(p: Project, module: str, state: str, cid: str) -> str:
    """Before a re-capture made for comment ``cid``: copy the current NOW picture of module+state into a
    reference picture ("before cid"), so the new one can be compared with it. Returns its id, or ''."""
    import shutil
    cur = next((v for v in visuals(p) if v.get("module") == module and v.get("kind") == "now"
                and v.get("state") == state), None)
    if not cur or not os.path.exists(cur["path"]):
        return ""
    tmp = cur["path"] + ".before" + os.path.splitext(cur["path"])[1]   # keeps an image extension
    shutil.copyfile(cur["path"], tmp)
    try:
        old = add_visual(p, module, tmp, "reference", f"{state} · before {cid}", cur.get("source", "test"),
                         f"how it looked before comment {cid}", comment=cid, replace=True)
    finally:
        os.unlink(tmp)
    return old["id"]


def update_visual(p: Project, vid: str, **changes) -> dict:
    with _locked(p.file("visuals.json")) as d:
        for v in d.get("visuals", []):
            if v.get("id") == vid:
                v.update({k: val for k, val in changes.items() if val is not None})
                return dict(v)
    raise SystemExit(f"no picture {vid} in {p.id}")


def remove_visual(p: Project, vid: str) -> None:
    with _locked(p.file("visuals.json")) as d:
        keep = []
        for v in d.get("visuals", []):
            if v.get("id") == vid:
                try:
                    os.unlink(p.file(v["file"]))
                except OSError:
                    pass
            else:
                keep.append(v)
        d["visuals"] = keep


def newest_change(p: Project, mod: Module) -> float:
    """When the module's files last changed on disk (its parts' too); 0 if none are there."""
    best = 0.0
    for f in all_files(mod):
        path = os.path.join(p.path, f.strip().rstrip("/"))
        if any(c in f for c in "*?["):
            continue
        if os.path.isfile(path):
            best = max(best, os.path.getmtime(path))
        elif os.path.isdir(path):
            for root, dirs, names in os.walk(path):
                dirs[:] = [x for x in dirs if not x.startswith(".") and x != "build"]
                for n in names:
                    try:
                        best = max(best, os.path.getmtime(os.path.join(root, n)))
                    except OSError:
                        pass
    return best


def is_stale(p: Project, m: Map, v: dict) -> bool:
    """A picture of the app as it is now, older than the last change to its module's files."""
    mod = m.modules.get(v.get("module", ""))
    if v.get("kind") not in ("now", "rule") or not mod:
        return False
    try:
        shot = os.path.getmtime(v["path"])
    except (OSError, KeyError):
        return False
    return newest_change(p, mod) > shot + 2


# -- one report for the window ---------------------------------------------------------- #
@dataclass
class Report:
    project: Project
    map: Map
    comments: list
    activity: list
    session: dict
    changed: list
    commit: tuple
    visuals: list = field(default_factory=list)   # pictures of modules (visuals.json)
    last: set = field(default_factory=set)        # module ids Claude last worked on
    unfinished: dict = field(default_factory=dict)  # module id -> note
    dirty: dict = field(default_factory=dict)       # module id -> [uncommitted files]

    def comments_on(self, target: str, all_states: bool = True) -> list:
        return [c for c in self.comments if c.get("target") == target and
                (all_states or c.get("status") in ("open", "discussed", "partly"))]

    def visuals_for(self, mid: str, tab: str = "now", deep: bool = True) -> list:
        """Pictures of a module (and, with ``deep``, of its parts) for one VISUALS tab, newest first."""
        kinds = VISUAL_TABS.get(tab, VISUAL_KINDS)
        hit = [v for v in self.visuals if v.get("kind") in kinds and
               (v.get("module") == mid or (deep and str(v.get("module", "")).startswith(mid + "/")))]
        return sorted(hit, key=lambda v: v.get("created", ""), reverse=True)

    def plans_for(self, mid: str) -> list:
        return [pl for pl in self.map.layers["plans"] for t in targets(self.map, pl) if t.id == mid]

    def rules_for(self, mid: str) -> list:
        out = []
        for ins in self.map.modules.values():
            if ins.layer == "instructions":
                ts = targets(self.map, ins)
                if any(t.id == mid or mid.startswith(t.id + "/") for t in ts):
                    out.append(ins)
        return out


def report(p: Project) -> Report:
    m = load_map(p)
    acts = activity(p)
    sess = last_session(p)
    r = Report(p, m, comments(p), acts, sess, changed_files(p), last_commit(p), visuals(p))
    # "Claude was here": the newest of the recorded activity and the last transcript
    rec_t = _ts(acts[0]["time"]) if acts else 0
    if acts and rec_t >= sess.get("mtime", 0) - 120:
        r.last = {i for i in acts[0].get("modules", []) if i in m.modules}
        for f in acts[0].get("files", []):
            r.last |= {x.id for x in modules_for_file(m, f)}
        if not acts[0].get("finished", True):
            for i in r.last:
                r.unfinished[i] = acts[0].get("note") or "not finished"
    elif sess:
        for f in sess.get("files", []):
            r.last |= {x.id for x in modules_for_file(m, f)}
    for f in r.changed:
        for x in modules_for_file(m, f):
            r.dirty.setdefault(x.id, []).append(f)
    return r


def _ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0.0


def when(iso_or_ts) -> str:
    """'Today 8:50 PM', 'Dec 20, 4:45 PM' (12-hour, as the user reads times)."""
    t = iso_or_ts if isinstance(iso_or_ts, (int, float)) else _ts(str(iso_or_ts))
    if not t:
        return ""
    d = datetime.fromtimestamp(t)
    clock = d.strftime("%-I:%M %p")
    days = (datetime.now().date() - d.date()).days
    return f"Today {clock}" if days == 0 else f"Yesterday {clock}" if days == 1 else d.strftime("%b %-d, ") + clock


# -- what goes to Claude ----------------------------------------------------------------- #
def module_text(r: Report, mid: str | None) -> str:
    """What is selected, as plain text for the sidebar chat and the prompts."""
    m = r.map
    if not mid or mid == PROJECT or mid not in m.modules:
        lines = [f"Project: {m.name} ({r.project.path})", f"Summary: {m.summary}" if m.summary else ""]
        for k in LAYERS:
            names = ", ".join(x.name for x in m.layers[k])
            if names:
                lines.append(f"{LAYER_NAMES[k]}: {names}")
        open_c = r.comments_on(PROJECT, False)
        lines += [f"Comment ({c['author']}, {TYPE_NAMES.get(c['type'], c['type'])}, {c['status']}): {c['text']}"
                  for c in open_c]
        return "\n".join(x for x in lines if x)
    mod = m.modules[mid]
    path = " › ".join(a.name for a in ancestors(m, mid))
    lines = [f"Project: {m.name} ({r.project.path})", f"Module: {path} [{LAYER_NAMES[mod.layer]}]"]
    if mod.text:
        lines.append(f"What it is: {mod.text}")
    for k in ("kind", "status", "files", "uses", "module"):
        if mod.get(k):
            lines.append(f"{k}: {mod.get(k)}")
    if mod.children:
        lines.append("Parts: " + ", ".join(c.name for c in mod.children))
    for pl in r.plans_for(mid):
        lines.append(f"Plan ({pl.get('status') or 'pending'}): {pl.name}: {pl.text}")
    for ins in r.rules_for(mid):
        lines.append(f"Rule: {ins.name}: {ins.text}")
    for c in r.comments_on(mid):
        lines.append(f"Comment {c['id']} ({c['author']}, {TYPE_NAMES.get(c['type'], c['type'])}, {c['status']}): {c['text']}"
                     + (f" | reason: {c['reason']}" if c.get("reason") else ""))
    if r.dirty.get(mid):
        lines.append("Uncommitted files here: " + ", ".join(r.dirty[mid]))
    return "\n".join(lines)


def exec_prompt(r: Report, cid: str) -> str:
    c = next((x for x in r.comments if x["id"] == cid), None)
    if not c:
        raise SystemExit(f"no comment {cid}")
    target = c["target"]
    where = "the whole project" if target == PROJECT else \
        " › ".join(a.name for a in ancestors(r.map, target)) or target
    disc = c.get("discussion", "").strip()
    pid = r.project.id
    return f"""You were started from UyanixFlow (the project workflow board) to act on one comment.

Project: {r.map.name} — this folder. Follow this project's CLAUDE.md and the docs it points to; they win
over anything below.

The comment ({c['id']}, a {TYPE_NAMES.get(c['type'], c['type'])} by {'the user' if c['author'] == 'you' else 'Claude'}),
on {where}:
{c['text']}

What the board knows about that module:
{module_text(r, target)}
{('''
The discussion that led to it (sidebar, read-only Claude):
''' + disc) if disc else ''}

{_pictures_text(r, target)}
How to work:
1. Read what you need first, then state your plan in a few lines and wait for my go-ahead before
   changing anything, unless the change is tiny and clearly what the comment asks.
2. Do the work, test it as this project's CLAUDE.md says, and report honestly.
3. When you finish, or stop, record the result for the board (it reads these):
   python3 {SELF} resolve {pid} {c['id']} <done|not_done|partly> "<one-line reason>" --files <changed,files>
   python3 {SELF} activity {pid} --modules {target if target != PROJECT else '<module ids you touched>'} --files <changed,files> [--unfinished "<what is left>"]
   "not_done" needs a reason (for example: it conflicts with a rule, or I said no). Module ids are in
   {FOLDER}/map.md's ids as `projmap_core.py report {pid}` prints them.
4. If what you built changes what a module is or does, update {FOLDER}/map.md to match.
   If it changes how a screen looks, re-capture it after testing, keeping the old picture as "before":
   ~/.config/taskbar/projmap-capture {pid} {target if target != PROJECT else '<module id>'} --comment {c['id']}
5. Don't commit or push unless this project's rules or I say so."""


def _pictures_text(r: Report, target: str) -> str:
    """The module's pictures, for a prompt: Claude can open them with Read (it sees images)."""
    if target == PROJECT:
        return ""
    vs = r.visuals_for(target, "now") + r.visuals_for(target, "planned")
    pins = [c for c in r.comments if c.get("pin") and any(v["id"] == c["pin"]["visual"] for v in vs)]
    if not vs:
        return ""
    lines = ["Pictures of it (open them with Read to see them):"]
    for v in vs[:8]:
        lines.append(f"- {VISUAL_NAMES.get(v['kind'], v['kind'])} · {v.get('state', '')}: {v['path']}")
    for c in pins:
        lines.append(f"- comment {c['id']} is pinned on {c['pin']['visual']} at {int(c['pin']['x'] * 100)}% across, "
                     f"{int(c['pin']['y'] * 100)}% down: {c['text']}")
    return "\n".join(lines) + "\n"


def mockup_prompt(r: Report, module: str) -> str:
    m = r.map.modules.get(module)
    if not m:
        raise SystemExit(f"no module {module}")
    pid = r.project.id
    plans = [f"- plan ({pl.get('status') or 'pending'}): {pl.name}: {pl.text}" for pl in r.plans_for(module)]
    cs = [f"- comment {c['id']} ({TYPE_NAMES.get(c['type'], c['type'])}): {c['text']}"
          for c in r.comments_on(module, False)]
    return f"""You were started from UyanixFlow to draw a MOCK-UP for one module of this project
({r.map.name}): {' › '.join(a.name for a in ancestors(r.map, module))}. A mock-up shows the owner what a planned
change would look like, before anything is built. Change no project code.

What the board knows about it:
{module_text(r, module)}

What is planned or asked for:
{chr(10).join(plans + cs) or '(nothing recorded; ask me what to draw)'}

{_pictures_text(r, module)}
1. Look at the NOW pictures (Read them) and the screen's code, so the mock-up matches the real look: same
   size (a 360×780 phone screen), colours, spacing and fonts as close as you can.
2. Tell me in a few lines which change you will draw, and wait for my OK.
3. Draw it as one SVG (width="360" height="780"), changed parts clearly visible; a small "MOCK-UP" label
   in a corner. Save it in /tmp, then register it:
   python3 {SELF} visual add {pid} {module} /tmp/<name>.svg --kind planned --state "<short name>" --source claude --note "<which plan or comment>"
   The window shows it next to the NOW picture (COMPARE)."""


def check_prompt(r: Report) -> str:
    pid = r.project.id
    open_c = [c for c in r.comments if c.get("status") in ("open", "discussed", "partly")]
    listing = "\n".join(
        f"- {c['id']} on {c['target']} ({TYPE_NAMES.get(c['type'], c['type'])}, {c['author']}, {c['status']}): {c['text']}"
        for c in open_c) or "(none)"
    return f"""You were started from UyanixFlow to check the open comments of this project
({r.map.name}) against the code: has each one been carried out, partly, or not?

Open comments:
{listing}

Comments pinned on a picture name the picture's file and the spot; open the newest NOW picture of that
module (projmap_core.py visual list {pid} <module>) to see whether it shows the change.
For each one: look at the code, git log and git diff, then record your verdict with a one-line reason
and the files that show it:
   python3 {SELF} resolve {pid} <comment-id> <done|not_done|partly|open> "<reason>" --files <files>
Keep "open" for questions and plans that aren't work yet. Change no project files. At the end, list the
verdicts for me in a few lines."""


def label_prompt(r: Report, what: str) -> str:
    """``what``: a picture id, a module id, or '' for every picture of the app."""
    vs = [v for v in r.visuals if not what or v["id"] == what or v.get("module") == what
          or str(v.get("module", "")).startswith(what + "/")]
    if not vs:
        raise SystemExit("no pictures to label")
    pid = r.project.id
    lines = []
    for v in vs:
        mod = r.map.modules.get(v.get("module", ""))
        have = [f"{k} by {v.get(k + '_by')}: {v[k]!r}" for k in ("title", "about") if v.get(k)]
        have += [f"callout by {c.get('by')}: {c.get('name')!r}" for c in v.get("callouts", [])]
        lines.append(f"- {v['id']} · {mod.name if mod else v.get('module')} · {v.get('state', '')}: {v['path']}"
                     + (f"\n  already there: {'; '.join(have)}" if have else "")
                     + ("\n  the picture changed since its callouts were placed: redo yours" if
                        v.get("check_callouts") else ""))
    return f"""You were started from UyanixFlow to explain pictures of this app ({r.map.name}) to its owner, a
student learning software engineering who wants to understand each screen. Change no project code.

The pictures:
{chr(10).join(lines)}

For each one, Read the image and the code behind it, then record:
- a short title in plain words (what screen this is, at most 6 words):
  python3 {SELF} visual label {pid} <picture-id> --title "<title>" --about "<explanation>"
  The explanation is 2 to 5 short sentences: what the user does here, what happens behind it (name the file),
  and one thing worth learning from it.
- 3 to 6 numbered callouts on the parts worth knowing. x and y are where the spot is, as fractions of the
  picture's width and height from its top left (0.5 0.5 is the middle):
  python3 {SELF} visual callout {pid} <picture-id> add <x> <y> "<short name>" "<what it does, one or two sentences>"
  To redo your own earlier callouts first: python3 {SELF} visual callout {pid} <picture-id> clear
What the owner wrote is theirs: the commands keep it. Say only what the code shows."""


def screens_prompt(r: Report) -> str:
    shown = sorted({v.get("module") for v in r.visuals if v.get("kind") == "now"})
    names = [f"- {r.map.modules[i].name}" + (f" (leads: {r.map.modules[i].get('leads')})"
             if r.map.modules[i].get("leads") else "") for i in shown if i in r.map.modules]
    return f"""You were started from UyanixFlow to draw this app's screen flow ({r.map.name}): which screen
you can get to from which. It is stored in {FOLDER}/map.md as a `leads:` line under a Features module:

      - leads: Other screen, Another screen

Screens that have a picture now:
{chr(10).join(names) or '(none yet)'}

Read the navigation code. Use the module names exactly as map.md has them; a screen that isn't a module yet can
be added under Features. Tell the owner the list of "from → to" first and wait for their go-ahead, then add or
correct only the `leads:` lines (and any missing screen). Change nothing else."""


def _has_code(p: Project) -> bool:
    """Anything in the folder besides UyanixFlow's own files and git's?"""
    try:
        return any(n not in (".git", FOLDER, "CLAUDE.md", ".gitignore") for n in os.listdir(p.path))
    except OSError:
        return False


def map_prompt(p: Project) -> str:
    mine = any(not x.text.startswith("Example:") for x in load_map(p).modules.values())
    if mine:
        start = f"""The owner has already put modules in {FOLDER}/map.md. Those are theirs: keep every name and
sentence as written (names are ids that comments hang on). Add what is missing around them: the other modules
and parts, files, uses, and the learn and study lines. Before writing anything, tell them in a short list what
you would add or question, and wait for their go-ahead. (Modules whose text starts with "Example:" are
placeholders from a template: replace them freely.)"""
    elif _has_code(p):
        start = "Read this project's CLAUDE.md and the docs it points to, and look at the code."
    else:
        start = """This is a new app with no code yet. First ask the owner what they want to build, a few short
questions at a time (what it is for, who uses it, the main things it does, what it should be built with, what
they want to learn). Then propose the map in a few lines and wait for their go-ahead before writing it. Put
unbuilt work under Plans with a status. Don't create any code. Modules already there whose text starts with
"Example:" are placeholders from a template: replace them with what the owner actually wants."""
    return f"""You were started from UyanixFlow to draft (or refresh) this project's map:
{FOLDER}/map.md in this folder. The window shows it as a board in five layers, and it's how the owner
(a student learning software engineering) sees what this project is.

{start}

Write {FOLDER}/map.md in exactly this format:

{FORMAT}
Rules: point at the docs that own each fact (docs: line, kind: doc) rather than copying them; give every
top-level module a `learn:` line and a `study:` line (2-4 topics worth studying, even basic ones); keep
names short (they are box titles) and without commas; Plans come from the project's own plan/spec files, with
status. If the file exists, keep the owner's wording and add what's missing. Change nothing else in the
project."""


# -- command line ------------------------------------------------------------------- #
def _print_report(r: Report) -> None:
    m = r.map
    print(f"{m.name}  ({r.project.path})")
    if not m.exists:
        print(f"  no {FOLDER}/map.md yet")
    for p in m.problems:
        print("  ! " + p)
    for k in LAYERS:
        print(f"\n{LAYER_NAMES[k]}")

        def walk(mods, depth):
            for x in mods:
                flags = ("  ◆ Claude last" if x.id in r.last else "") + \
                        (f"  ◇ unfinished: {r.unfinished[x.id]}" if x.id in r.unfinished else "") + \
                        (f"  ✎ {len(r.dirty[x.id])} uncommitted" if x.id in r.dirty else "")
                print(f"{'  ' * depth}- {x.name}  [{x.id}]{flags}")
                walk(x.children, depth + 1)
        walk(m.layers[k], 1)
    if r.comments:
        print("\nComments")
        for c in r.comments:
            print(f"  {c['id']} {c['status']:<9} {c['author']:<6} {c['type']:<10} {c['target']}: {c['text'][:70]}")


def main(argv: list) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        print(FORMAT)
        return 0
    cmd, rest = argv[0], argv[1:]

    def opt(name: str, default=None):
        if name in rest:
            i = rest.index(name)
            val = rest[i + 1] if i + 1 < len(rest) else ""
            del rest[i:i + 2]
            return val
        return default

    def flag(name: str) -> bool:
        if name in rest:
            rest.remove(name)
            return True
        return False

    if cmd == "list":
        for p in projects():
            print(f"{p.id}\t{p.name}\t{p.path}\t{'map' if os.path.exists(p.file('map.md')) else 'no map'}")
    elif cmd == "report":
        _print_report(report(project(rest[0])))
    elif cmd == "add-project":
        pid, name = opt("--id"), opt("--name")
        p = add_project(rest[0], pid, name)
        print(f"added {p.id} ({p.path})")
    elif cmd == "comment":
        claude = flag("--claude")
        p, target, ctype, text = project(rest[0]), rest[1], rest[2], " ".join(rest[3:])
        m = load_map(p)
        if target != PROJECT and target not in m.modules:
            raise SystemExit(f"no module '{target}' (see `report {p.id}`)")
        print(add_comment(p, target, ctype, text, "claude" if claude else "you")["id"])
    elif cmd == "resolve":
        files = [f for f in (opt("--files") or "").split(",") if f.strip()]
        p, cid, status, reason = project(rest[0]), rest[1], rest[2], " ".join(rest[3:])
        if status in ("not_done", "partly") and not reason.strip():
            raise SystemExit("give a reason")
        c = update_comment(p, cid, status=status, reason=reason.strip(), files=files or None,
                           checked_by="claude")
        print(f"{c['id']}: {c['status']}")
    elif cmd == "activity":
        p = project(rest[0])
        mods = [x for x in (opt("--modules") or "").split(",") if x.strip()]
        files = [x for x in (opt("--files") or "").split(",") if x.strip()]
        unfinished, note = opt("--unfinished"), opt("--note", "")
        cids = [x for x in (opt("--comments") or "").split(",") if x.strip()]
        known = load_map(p).modules
        bad = [x for x in mods if x not in known]
        if bad:
            raise SystemExit(f"not on the map: {', '.join(bad)} (see `report {p.id}`)")
        record_activity(p, mods, files, unfinished is None, unfinished or note, cids)
        print("recorded")
    elif cmd == "visual":
        sub, p = rest[0], project(rest[1])
        if sub == "add":
            kind, state, source = opt("--kind", "now"), opt("--state", ""), opt("--source", "you")
            note, before, comment = opt("--note", ""), opt("--before", ""), opt("--comment", "")
            module, src = rest[2], rest[3]
            if module != PROJECT and module not in load_map(p).modules:
                raise SystemExit(f"no module '{module}' (see `report {p.id}`)")
            v = add_visual(p, module, src, kind, state, source, note, before, comment)
            print(f"{v['id']}\t{v['file']}")
        elif sub == "list":
            for v in visuals(p):
                if len(rest) < 3 or v["module"] == rest[2] or v["module"].startswith(rest[2] + "/"):
                    print(f"{v['id']}\t{v['module']}\t{v['kind']}\t{v.get('state', '')}\t{v.get('source', '')}\t{v['file']}")
        elif sub == "label":
            title, about = opt("--title"), opt("--about")
            kept = label_visual(p, rest[2], title, about, by="claude")
            print("labelled" + (f" (kept the owner's {', '.join(kept)})" if kept else ""))
        elif sub == "callout":
            vid, act = rest[2], rest[3]
            if act == "add":
                print(set_callout(p, vid, rest[6], " ".join(rest[7:]), float(rest[4]), float(rest[5]), by="claude"))
            elif act == "clear":
                remove_callout(p, vid, by="claude")
                print("cleared")
            else:
                raise SystemExit("visual callout <project> <picture-id> add <x> <y> <name> <text> | clear")
        elif sub == "remove":
            remove_visual(p, rest[2])
            print("removed")
        else:
            raise SystemExit("visual add|list|label|callout|remove")
    elif cmd == "prompt":
        p = project(rest[0])
        if "--check" in rest:
            print(check_prompt(report(p)))
        elif "--map" in rest:
            print(map_prompt(p))
        elif "--label" in rest:
            print(label_prompt(report(p), opt("--label") or ""))
        elif "--screens" in rest:
            print(screens_prompt(report(p)))
        elif "--mockup" in rest:
            print(mockup_prompt(report(p), opt("--mockup") or ""))
        else:
            print(exec_prompt(report(p), opt("--exec") or ""))
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
