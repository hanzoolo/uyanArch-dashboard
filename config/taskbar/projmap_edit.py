#!/usr/bin/env python3
"""UyanixFlow (projmap.py): adding apps and editing their maps by hand. Stdlib only, no GTK.

Every edit changes only the lines of the module concerned in ``.projmap/map.md`` (and the ``uses:`` /
``module:`` lines that name it), so the rest of the file stays as its owner or Claude wrote it. Module
ids come from names, so a rename or delete moves the comments, pictures and activity to the new ids.
"""
from __future__ import annotations

import fcntl
import os
import re
import subprocess

import projmap_core as core

NEW_ROOT = os.environ.get("PROJMAP_NEW_ROOT") or os.path.expanduser("~/development")

STARTER_MAP = """# {name}
summary: {summary}

## Features

## Structure

## Runtime

## Instructions

## Plans
"""

CLAUDE_SECTION = """## UyanixFlow (`.projmap/`)

The owner sees this project as a board on their desktop (UyanixFlow, SUPER+P), built from `.projmap/`:
`map.md` (what the project is, in layers) plus `comments.json` and `activity.json`. Never edit the two JSON
files by hand; use the commands below. `.projmap/` points at the docs and never owns a fact.

- At the end of a session that changed code, record it:
  `python3 ~/.config/taskbar/projmap_core.py activity {pid} --modules <ids> --files <files>`, adding
  `--unfinished "<what is left>"` if you stopped before finishing. Module ids: `projmap_core.py report {pid}`.
- When you carry out or check one of the owner's comments, mark it:
  `projmap_core.py resolve {pid} <comment-id> <done|not_done|partly> "<reason>" --files <files>`.
- If a change adds, removes or reshapes a feature or module, update `.projmap/map.md` in the same session.
"""


# What a new app can start with: (title, hint, [(layer, name, text, keys)]). Every text is marked
# "Example:" so it reads as a placeholder and Claude may replace it.
TEMPLATES = {
    "phone": ("Phone app", "A home screen, adding and viewing things, saved on the phone", [
        ("features", "Home", "the first screen: the list of your things", {"leads": "Add item, Details"}),
        ("features", "Add item", "a form to create one", {"learn": "Forms check input before saving it."}),
        ("features", "Details", "one item, with edit and delete", {}),
        ("structure", "Screens", "one file per screen", {"files": "lib/screens/"}),
        ("structure", "Data", "reading and writing what is saved", {"files": "lib/data/"}),
        ("runtime", "Local database", "where the items are kept on the phone", {}),
        ("plans", "First version", "home list and add form working", {"status": "pending", "module": "Home"})]),
    "web": ("Website", "Pages in the browser, a server and a database", [
        ("features", "Home page", "what a visitor sees first", {"leads": "Sign in"}),
        ("features", "Sign in", "who the visitor is", {}),
        ("structure", "Frontend", "the pages the browser shows", {"files": "web/"}),
        ("structure", "Backend", "the server that answers the pages", {"files": "server/", "uses": "Frontend"}),
        ("runtime", "Database", "what the server remembers", {}),
        ("plans", "First version", "the home page online", {"status": "pending", "module": "Home page"})]),
    "desktop": ("Desktop tool", "A window on your computer that works on your files", [
        ("features", "Main window", "what you see when it opens", {}),
        ("features", "Open a file", "choose what to work on", {}),
        ("structure", "Window code", "buttons and layout", {"files": "ui/"}),
        ("structure", "Core", "the work itself, without the window", {"files": "core/"}),
        ("runtime", "Settings file", "remembers choices between runs", {}),
        ("plans", "First version", "open one file and show it", {"status": "pending", "module": "Open a file"})]),
}


# -- projects ------------------------------------------------------------------ #
def _listed(path: str):
    real = os.path.realpath(path)
    return next((p for p in core.projects() if os.path.realpath(p.path) == real), None)


def new_app_path(name: str) -> str:
    return os.path.join(NEW_ROOT, core.slug(name))


def check_app(name: str, folder: str = "", new: bool = False) -> str:
    """The folder an app would use, or SystemExit saying why not. Makes nothing."""
    name = " ".join(name.split())
    if new:
        if not re.search(r"[A-Za-z0-9]", name):
            raise SystemExit("Give the new app a name.")
        folder = new_app_path(name)
        if os.path.exists(folder) and (not os.path.isdir(folder) or os.listdir(folder)):
            raise SystemExit(f"{folder} already exists. Add it as an existing folder, or pick another name.")
    else:
        if not folder.strip():
            raise SystemExit("Choose the app's folder.")
        folder = os.path.abspath(os.path.expanduser(folder.strip()))
        if not os.path.isdir(folder):
            raise SystemExit(f"Not a folder: {folder}")
        if folder in (os.path.expanduser("~"), "/"):
            raise SystemExit("Pick the app's own folder, not your whole home.")
    have = _listed(folder)
    if have:
        raise SystemExit(f"That folder is already in the list, as {have.name}.")
    return folder


def add_app(name: str, folder: str = "", new: bool = False, claude_md: bool = True,
            template: str = "") -> core.Project:
    """List an app in UyanixFlow. ``new`` makes its folder (with git init) under NEW_ROOT; otherwise
    ``folder`` must exist. Writes a starter map if there is none; a new app can start from a ``template``."""
    folder = check_app(name, folder, new)
    name = " ".join(name.split())
    pid = core.slug(os.path.basename(folder))
    taken, n = {p.id for p in core.projects()}, 2
    base = pid
    while pid in taken:
        pid, n = f"{base}-{n}", n + 1
    try:
        if new:
            os.makedirs(folder, exist_ok=True)
            subprocess.run(["git", "init", "-q", folder], check=False, capture_output=True, timeout=20)
        p = core.add_project(folder, pid, name or os.path.basename(folder))
        os.makedirs(p.folder, exist_ok=True)
        if not os.path.exists(p.file("map.md")):
            _write(p.file("map.md"), STARTER_MAP.format(name=p.name, summary=""))
        if claude_md:
            tell_claude(p)
        if new and template in TEMPLATES:
            for layer, mod, text, keys in TEMPLATES[template][2]:
                add_module(p, layer, mod, "Example: " + text, keys)
    except (OSError, subprocess.SubprocessError) as e:
        raise SystemExit(f"Couldn't set it up: {e}")
    return p


def tell_claude(p: core.Project) -> bool:
    """Append the UyanixFlow section to the project's CLAUDE.md (made if missing), once."""
    path = os.path.join(p.path, "CLAUDE.md")
    try:
        with open(path, encoding="utf-8") as fh:
            old = fh.read()
    except FileNotFoundError:
        old = ""
    if ".projmap" in old:
        return False
    head = old.rstrip("\n") + "\n\n" if old.strip() else f"# {p.name}\n\n"
    with open(path, "w", encoding="utf-8") as fh:        # in place: a CLAUDE.md may be a symlink
        fh.write(head + CLAUDE_SECTION.format(pid=p.id))
    return True


def remove_project(pid: str) -> None:
    """Take a project off the list. Nothing in its folder is touched."""
    with core._locked(core.PROJECTS_FILE) as data:
        data["projects"] = [r for r in data.get("projects", []) if r.get("id") != pid]


# -- map.md -------------------------------------------------------------------- #
def _write(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    os.replace(tmp, path)


class _map_lock:
    def __init__(self, p: core.Project):
        os.makedirs(p.folder, exist_ok=True)
        self.path = p.file("map.md") + ".lock"

    def __enter__(self):
        self.fh = open(self.path, "w")
        fcntl.flock(self.fh, fcntl.LOCK_EX)

    def __exit__(self, *_):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass
        return False


def _read_lines(p: core.Project) -> list:
    try:
        with open(p.file("map.md"), encoding="utf-8", newline="") as fh:
            return fh.read().split("\n")
    except FileNotFoundError:
        return STARTER_MAP.format(name=p.name, summary="").split("\n")


def _parse(lines: list) -> core.Map:
    return core.parse_map("\n".join(lines))


def _indent(line: str) -> int:
    lead = line[:len(line) - len(line.lstrip())]
    return len(lead.replace("\t", "    "))


def _span(lines: list, mod: core.Module) -> tuple:
    """[start, end) of a module's lines, its parts included, without trailing blank lines."""
    start = mod.line - 1
    ind, end = _indent(lines[start]), start + 1
    for j in range(start + 1, len(lines)):
        if not lines[j].strip():
            continue
        if _indent(lines[j]) <= ind:
            break
        end = j + 1
    return start, end


def _owned(lines: list, mod: core.Module) -> list:
    """[(line number, key or '')] of the bullets under a module that describe it (not its parts)."""
    start, end = _span(lines, mod)
    out, parts = [], []                                   # parts: indents of open child bullets
    for j in range(start + 1, end):
        b = core._BULLET.match(lines[j].rstrip())
        if not b:
            continue
        ind, body = len(b.group(1).replace("\t", "    ")), b.group(2).strip()
        while parts and parts[-1] >= ind:
            parts.pop()
        if core._NAMED.match(body):
            parts.append(ind)
            continue
        if not parts:
            k = core._KEY.match(body)
            out.append((j, k.group(1) if k and k.group(1) in core.KEYS else ""))
    return out


def _clean(v: str) -> str:
    return " ".join(str(v or "").split())


def _head(indent: str, name: str, text: str) -> str:
    return f"{indent}- **{name}**: {text}" if text else f"{indent}- **{name}**"


def _check_name(name: str, siblings: list) -> str:
    name = _clean(name)
    if not name:
        raise SystemExit("Give the module a name.")
    if "*" in name or "," in name:
        raise SystemExit("A name can't contain * or a comma (other modules list names with commas).")
    if any(s.name.lower() == name.lower() for s in siblings):
        raise SystemExit(f"There is already a “{name}” here.")
    return name


def add_module(p: core.Project, layer: str, name: str, text: str = "", keys: dict | None = None,
               parent: str | None = None) -> str:
    """A new module at the end of its layer (or of ``parent``'s parts). Returns its id."""
    with _map_lock(p):
        lines = _read_lines(p)
        m = _parse(lines)
        if parent:
            if parent not in m.modules:
                raise SystemExit("The module it belongs in is no longer on the map.")
            up = m.modules[parent]
            layer, siblings = up.layer, up.children
        else:
            if layer not in core.LAYERS:
                raise SystemExit("Pick a layer.")
            siblings = m.layers[layer]
        name = _check_name(name, siblings)
        if parent:
            start, at = _span(lines, up)
            ind = " " * (_indent(lines[start]) + 2)
        else:
            ind = ""
            heads = [j for j, ln in enumerate(lines) if ln.startswith("## ")]
            sec = next((j for j in heads if core._layer_of(ln_title(lines[j])) == layer), None)
            if sec is None:                              # the file has no such section yet
                while lines and not lines[-1].strip():
                    lines.pop()
                lines += ["", f"## {layer.capitalize()}", ""]
                sec, heads = len(lines) - 2, [len(lines) - 2]
            at = next((j for j in heads if j > sec), len(lines))
            while at > sec + 1 and not lines[at - 1].strip():
                at -= 1
        block = [_head(ind, name, _clean(text))]
        block += [f"{ind}  - {k}: {_clean(v)}" for k in core.KEYS for v in [(keys or {}).get(k)] if _clean(v)]
        line = at + 1
        lines[at:at] = block
        _write(p.file("map.md"), "\n".join(lines))
    return next(x.id for x in _parse(lines).modules.values() if x.line == line)


def ln_title(line: str) -> str:
    return line[3:].strip()


def _rewrite_refs(lines: list, m: core.Map, names: dict, skip: set) -> None:
    """In every ``uses:`` / ``module:`` line, rename (or, for None, drop) references to the modules in
    ``names`` {id: new name | None}. Works on line numbers of ``m``; emptied lines become None."""
    owned = [(mod, _owned(lines, mod)) for mod in m.modules.values() if mod.id not in skip]   # before blanking
    for mod, rows in owned:
        for j, key in rows:
            if key not in core.REFS or lines[j] is None:
                continue
            lead = lines[j][:lines[j].index(":") + 1]
            items = [x.strip() for x in lines[j][len(lead):].split(",") if x.strip()]
            out, changed = [], False
            for it in items:
                t = core.find(m, it, None if key == "module" else mod.layer)
                if t and t.id in names:
                    changed = True
                    if names[t.id]:
                        out.append(names[t.id])
                else:
                    out.append(it)
            if changed:
                lines[j] = f"{lead} {', '.join(out)}" if out else None


def _moved(old: core.Map, new: core.Map, gone: set) -> dict:
    """{old id: new id | PROJECT} for every id that changed: same modules, in the same file order."""
    a = sorted((x for x in old.modules.values() if x.id not in gone), key=lambda x: x.line)
    b = sorted(new.modules.values(), key=lambda x: x.line)
    out = {x.id: core.PROJECT for x in old.modules.values() if x.id in gone}
    out.update({x.id: y.id for x, y in zip(a, b) if x.id != y.id})
    return out


def update_module(p: core.Project, mid: str, name: str, text: str, keys: dict) -> tuple:
    """Change a module. ``keys``: only those given are touched ('' removes one). Returns (new id, moved)."""
    with _map_lock(p):
        lines = _read_lines(p)
        m = _parse(lines)
        mod = m.modules.get(mid)
        if not mod:
            raise SystemExit("That module is no longer on the map.")
        siblings = m.modules[mod.parent].children if mod.parent else m.layers[mod.layer]
        name, text = _clean(name), _clean(text)
        if name != mod.name:
            name = _check_name(name, [s for s in siblings if s.id != mid])
        start = mod.line - 1
        ind = lines[start][:len(lines[start]) - len(lines[start].lstrip())]
        owned = _owned(lines, mod)
        if name != mod.name:
            _rewrite_refs(lines, m, {mid: name}, set())
        if name != mod.name or text != mod.text:
            lines[start] = _head(ind, name, text)
            if text != mod.text:
                for j, key in owned:
                    if not key:                          # old free-text bullets were part of the text
                        lines[j] = None
        add = []
        for k, v in keys.items():
            if k not in core.KEYS or _clean(v) == _clean(mod.get(k)):
                continue
            at = [j for j, key in owned if key == k]
            for j in at:
                lines[j] = None
            if _clean(v):
                if at:
                    lead = ind + "  "
                    lines[at[0]] = f"{lead}- {k}: {_clean(v)}"
                else:
                    add.append(f"{ind}  - {k}: {_clean(v)}")
        if add:
            last = max([start] + [j for j, key in owned if key])
            tail = [lines[last]] if lines[last] is not None else []
            lines[last:last + 1] = [tail + add]          # a nested list, flattened below
        flat = []
        for ln in lines:
            if isinstance(ln, list):
                flat += ln
            elif ln is not None:
                flat.append(ln)
        _write(p.file("map.md"), "\n".join(flat))
        moved = _moved(m, _parse(flat), set())
    _migrate(p, moved)
    return moved.get(mid, mid), moved


def delete_module(p: core.Project, mid: str) -> dict:
    """Remove a module and its parts; its comments and pictures go to the whole project. Returns moved ids."""
    with _map_lock(p):
        lines = _read_lines(p)
        m = _parse(lines)
        mod = m.modules.get(mid)
        if not mod:
            raise SystemExit("That module is no longer on the map.")
        start, end = _span(lines, mod)
        gone = {x.id for x in m.modules.values() if x.id == mid or x.id.startswith(mid + "/")}
        _rewrite_refs(lines, m, {i: None for i in gone}, gone)
        del lines[start:end]
        lines = [ln for ln in lines if ln is not None]
        _write(p.file("map.md"), "\n".join(lines))
        moved = _moved(m, _parse(lines), gone)
    _migrate(p, moved)
    return moved


def _migrate(p: core.Project, moved: dict) -> None:
    """Point comments, pictures and activity at the modules' new ids."""
    if not moved:
        return
    if os.path.exists(p.file("comments.json")):
        with core._locked(p.file("comments.json")) as d:
            for c in d.get("comments", []):
                c["target"] = moved.get(c.get("target"), c.get("target"))
    if os.path.exists(p.file("visuals.json")):
        with core._locked(p.file("visuals.json")) as d:
            for v in d.get("visuals", []):
                v["module"] = moved.get(v.get("module"), v.get("module"))
    if os.path.exists(p.file("activity.json")):
        with core._locked(p.file("activity.json")) as d:
            for s in d.get("sessions", []):
                ids = [moved.get(i, i) for i in s.get("modules", [])]
                s["modules"] = [i for i in ids if i != core.PROJECT]


def captured(p: core.Project, mid: str) -> bool:
    """Do the project's screenshot tests name this module id (or one of its parts)?"""
    try:
        with open(p.file("capture/screens_test.dart"), encoding="utf-8") as fh:
            src = fh.read()
    except OSError:
        return False
    return bool(re.search(r"""['"]%s(/[a-z0-9/-]*)?['"]""" % re.escape(mid), src))
