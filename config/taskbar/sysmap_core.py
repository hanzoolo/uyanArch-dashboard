#!/usr/bin/env python3
"""System map: what has been built on this machine, read from notes and checked against the machine.

The notes (`arch-linux/map/` in the vault, edited in Obsidian) say what each app or tool is meant to
do. This module adds what the machine says: keybinds, running processes and services, the last
change, uncommitted files, CHANGELOG history, review state, and things built but not on the map.

Stdlib only, no GTK, so the dashboard page and the CLI share it:

    python3 sysmap_core.py              text report
    python3 sysmap_core.py --app ID     one app in full
    python3 sysmap_core.py --json       everything, as JSON
    python3 sysmap_core.py --prompt ID  what Review with Claude sends for one app
    python3 sysmap_core.py --rules ID   one app's rules, inherited rules and Claude's notes
                                        (ID 'everywhere' = the house rules in CLAUDE.md)
    python3 sysmap_core.py --rules-prompt ID   what Discuss with Claude sends
    python3 sysmap_core.py --workflow ID   one workflow with every step inside it (what Claude is given)
    python3 sysmap_core.py --flow ID    how one app connects: needs, needed by, impact, rules to check

It never writes inside the vault. Review dates live in the store `sysmap.json` (see STORE).

Overrides for tests (set them explicitly; XDG_DATA_HOME is already the real data dir):
    SYSMAP_DIR     the map folder            (default <vault>/arch-linux/map)
    SYSMAP_LOG     the CHANGELOG             (default <map>/../CHANGELOG.md)
    SYSMAP_STORE   the review store          (default $XDG_DATA_HOME/taskbar/sysmap.json)
    SYSMAP_MEMORY_DIR  Claude's auto-memory  (default ~/.claude/projects/<project>/memory, read only)
    SYSMAP_CLAUDE_MD   the house rules       (default <map>/../CLAUDE.md, read only)
"""
from __future__ import annotations

import fcntl
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
PANELS = os.path.join(HOME, ".config/hypr/panels")

OK_STATES = ("active", "activating", "ran")
REVIEW_DAYS = 30                 # a feature rechecked longer ago than this needs review again
KINDS = ("app", "panel", "service", "tool", "ai", "config")
SKIP_DIRS = {"backups", "__pycache__", ".git", "node_modules", "build", ".venv", "venv",
             ".dart_tool", ".gradle", ".idea", "dist", ".pytest_cache", ".mypy_cache"}
WALK_CAP = 6000                  # files looked at per app for "last changed"

WIKILINK = re.compile(r"!?\[\[([^\]\n]+?)\]\]")
LOG_HEAD = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*[—–-]+\s*(.+?)\s*$")
FEATURE_NAME = re.compile(r"^\*\*(.+?)\*\*\s*[:—–-]?\s*(.*)$")
STEP = re.compile(r"^(\s*)(\d+[.)]|[-*+])\s+(.*)$")
CHECKBOX = re.compile(r"^\[( |x|X)\]\s*(.*)$")
# a rule's trailer: _you · 2026-09-04 · memory slug · [[doc]]_ (italic, last on the line)
RULE_TRAILER = re.compile(r"\s*[_*]((?:you|claude|\d{4}-\d{2})(?=[\s·•|_*-])[^\n]*?)[_*]\s*$", re.I)
RULE_DAY = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")
RULE_CATS = ("design", "behaviour", "safety", "build", "testing", "other")
# a connection: **target-id** · type: what passes · via file, file
LINK_TYPES = ("data", "style", "opens", "controls", "runs on", "uses")
# data/style/runs on: what passes goes from the needed app to the one that needs it; opens/controls
# go the other way (the one that needs it acts on it)
LINK_FORWARD = ("opens", "controls")
CONFIRM_DAYS = 90                # a rule not set or confirmed for this long gets an amber ring
EVERYWHERE = "everywhere"        # the pseudo-system holding CLAUDE.md's house rules


# --------------------------------------------------------------------------- #
# paths                                                                       #
# --------------------------------------------------------------------------- #
def map_dir() -> str:
    env = os.environ.get("SYSMAP_DIR")
    if env:
        return env
    sys.path.insert(0, HERE)
    try:
        from notegraph_core import vault_root
        root = vault_root()
    except Exception:
        root = os.path.join(HOME, "Obsidian/ObsidianMain")
    return os.path.join(root, "arch-linux", "map")


def changelog_path() -> str:
    return os.environ.get("SYSMAP_LOG") or os.path.join(os.path.dirname(map_dir()), "CHANGELOG.md")


def store_path() -> str:
    env = os.environ.get("SYSMAP_STORE")
    if env:
        return env
    data = os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local/share")
    return os.path.join(data, "taskbar", "sysmap.json")


def expand(p: str) -> str:
    return os.path.normpath(os.path.expanduser(p.strip()))


# --------------------------------------------------------------------------- #
# notes                                                                       #
# --------------------------------------------------------------------------- #
@dataclass
class Feature:
    name: str                       # the bold part, or the whole line: the review key
    text: str                       # the rest of the line, links shown by their names
    links: list = field(default_factory=list)


@dataclass
class Step:
    n: int                          # its place among its siblings, from 1
    name: str                       # the bold part, or the whole line
    text: str                       # what happens, "" when the line is only a name
    app: str | None                 # id of the app the step links (else its parent's), if any
    via: list = field(default_factory=list)          # files / commands it goes through
    children: list = field(default_factory=list)     # [Step]: what happens inside it
    path: tuple = ()                # (2, 1): the first step inside the second
    ordered: bool = True            # written as `1.`; False = a `- ` bullet, in no order


@dataclass
class App:
    id: str
    name: str
    kind: str
    path: str                       # note path, relative to the map folder
    summary: str = ""
    opens: list = field(default_factory=list)
    launch: list = field(default_factory=list)
    code: list = field(default_factory=list)
    process: list = field(default_factory=list)
    service: list = field(default_factory=list)
    doc: list = field(default_factory=list)
    track: list = field(default_factory=list)
    uses: list = field(default_factory=list)
    features: list = field(default_factory=list)     # [Feature]
    ideas: list = field(default_factory=list)        # [(done, text)]
    rules: list = field(default_factory=list)        # [Rule]
    memory: list = field(default_factory=list)       # memory: slugs/globs to add, -slug to drop
    diagram: str = ""                                # path under the map folder, or ""
    links: list = field(default_factory=list)        # [Link] from ## Connections
    area: str = ""                                   # id of its area (map/areas.md)
    steps: list = field(default_factory=list)        # its features as [Step], their parts inside


@dataclass
class Area:
    id: str
    name: str
    text: str = ""


@dataclass
class Rule:
    name: str                       # the bold part: the key for "still holds"
    text: str
    category: str                   # one of RULE_CATS
    who: str = ""                   # you | claude | "" (not said)
    day: str = ""                   # YYYY-MM or YYYY-MM-DD it was set, or ""
    memory: list = field(default_factory=list)       # memory slugs it came from
    links: list = field(default_factory=list)        # wikilink targets in it


@dataclass
class Link:
    to: str                         # the id of the app this one needs
    type: str                       # one of LINK_TYPES ("uses" when not said or unknown)
    text: str = ""                  # what passes along it
    via: list = field(default_factory=list)          # files / commands it passes through
    said: str = ""                  # the type as written, when it isn't one of LINK_TYPES


@dataclass
class Workflow:
    id: str
    name: str
    kind: str                       # routine | flow
    path: str
    summary: str = ""
    steps: list = field(default_factory=list)        # [Step], each with its children (any depth)


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    return v.strip()


def _strip_link(v: str) -> str:
    """'[[dotfiles/hypr|Hypr]]' -> 'dotfiles/hypr'."""
    m = WIKILINK.fullmatch(v.strip())
    if m:
        v = m.group(1)
    return v.split("|", 1)[0].split("#", 1)[0].strip()


def frontmatter(text: str) -> tuple[dict, str]:
    """Flat `key: value` frontmatter, as Obsidian Properties write it.

    A value is a list either way: `a, b`, `[a, b]` or a block of `- item` lines."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text
    props, key = {}, None
    for i in range(1, len(lines)):
        line = lines[i]
        if line.strip() == "---":
            return props, "\n".join(lines[i + 1:])
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.match(r"^\s*-\s+(.*)$", line)
        if item and key:
            props[key].append(_unquote(item.group(1)))
            continue
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if not m:
            continue
        key, raw = m.group(1).lower(), m.group(2).strip()
        if raw.startswith("[") and raw.endswith("]") and not raw.startswith("[["):
            raw = raw[1:-1]
        props[key] = [_unquote(p) for p in _split_csv(raw)] if raw else []
    return {}, text                 # no closing ---: not frontmatter


def _split_csv(raw: str) -> list:
    """Split on commas outside [[links]] and quotes."""
    out, buf, depth, quote = [], "", 0, ""
    for i, ch in enumerate(raw):
        if quote:
            buf += ch
            if ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
        elif raw.startswith("[[", i):
            depth += 1
        elif raw.startswith("]]", i) and depth:
            depth -= 1
        if ch == "," and not depth:
            out.append(buf)
            buf = ""
        else:
            buf += ch
    out.append(buf)
    return [p.strip() for p in out if p.strip()]


def _plain(text: str) -> str:
    """Links shown as Obsidian shows them: the alias, else the last path part."""
    def name(m):
        t = m.group(1)
        if "|" in t:
            return t.split("|", 1)[1]
        return t.split("#", 1)[0].rsplit("/", 1)[-1]
    return re.sub(r"\s+", " ", WIKILINK.sub(name, text)).strip()


def sections(body: str) -> tuple[str, str, dict]:
    """(H1 title, first paragraph, {lower-case H2: [lines]})."""
    title, summary, secs, cur = "", [], {}, None
    in_fence = False
    for line in body.split("\n"):
        if re.match(r"^\s{0,3}(`{3,}|~{3,})", line):
            in_fence = not in_fence
        if not in_fence and line.startswith("# ") and not title:
            title = line[2:].strip()
            continue
        if not in_fence and line.startswith("## "):
            cur = line[3:].strip().lower()
            secs[cur] = []
            continue
        if cur is None:
            if title and (line.strip() or summary):
                summary.append(line)
        else:
            secs[cur].append(line)
    para = []
    for line in summary:
        if not line.strip():
            if para:
                break
            continue
        para.append(line.strip())
    return title, " ".join(para), secs


def _bullets(lines: list) -> list:
    """Top-level `- ` items, with indented continuation lines joined on."""
    items, fence = [], False
    for line in lines:
        if re.match(r"^\s{0,3}(`{3,}|~{3,})", line):
            fence = not fence
            continue
        if fence:
            continue
        m = re.match(r"^[-*+]\s+(.*)$", line)
        if m:
            items.append(m.group(1).strip())
        elif items and line.startswith((" ", "\t")) and line.strip():
            items[-1] += " " + re.sub(r"^[-*+]\s+", "", line.strip())
    return items


def parse_feature(item: str) -> Feature:
    links = [_strip_link("[[" + t + "]]") for t in WIKILINK.findall(item)]
    item = re.sub(r"(\s*!?\[\[[^\]\n]*\]\])+\s*$", "", item)     # trailing doc links: kept in links
    m = FEATURE_NAME.match(item)
    if m:
        return Feature(name=_plain(m.group(1)), text=_plain(m.group(2)), links=links)
    return Feature(name=_plain(item), text="", links=links)


def _split_parts(lines: list) -> list:
    """The ``## Features`` list as [(the feature's own lines, the lines of the list inside it)]."""
    out, fence = [], False
    for line in lines:
        if re.match(r"^\s*(`{3,}|~{3,})", line):
            fence = not fence
            continue
        if fence or not line.strip():
            continue
        if re.match(r"^[-*+]\s+", line):
            out.append(([line], []))
        elif out and line.startswith((" ", "\t")):
            own, inner = out[-1]
            (inner if inner or STEP.match(line) else own).append(line)
    return out


def _under(steps: list, path: tuple) -> None:
    for st in steps:
        st.path = path + st.path
        _under(st.children, path)


def parse_features(lines: list, app_id: str) -> tuple[list, list]:
    """([Feature], the same features as [Step] with their parts inside). The features' names are the
    review keys, so what is indented under one never becomes part of its name or text."""
    feats, steps = [], []
    for own, inner in _split_parts(lines):
        f = parse_feature(_bullets(own)[0])
        st = Step(n=len(steps) + 1, name=f.name, text=f.text, app=app_id, ordered=False,
                  path=(len(steps) + 1,), children=parse_steps(inner, app_id, bullets=True))
        _under(st.children, st.path)
        feats.append(f)
        steps.append(st)
    return feats, steps


def _category(heading: str) -> str:
    h = heading.strip().lower().replace("behavior", "behaviour")
    return h if h in RULE_CATS else "other"


def parse_rule(item: str, category: str) -> Rule:
    """`**Name**: text _you · 2026-09-04 · memory slug · [[doc]]_`."""
    links = [_strip_link("[[" + t + "]]") for t in WIKILINK.findall(item)]
    who, day, mem = "", "", []
    m = RULE_TRAILER.search(item)
    if m:
        item = item[:m.start()]
        for part in (p.strip() for p in re.split(r"\s+[·•|]\s+", m.group(1))):
            low = part.lower()
            if low in ("you", "claude"):
                who = low
            elif RULE_DAY.match(part):
                day = part
            elif low.startswith("memory "):
                mem += [s.strip() for s in part[7:].split(",") if s.strip()]
    item = re.sub(r"(\s*!?\[\[[^\]\n]*\]\])+\s*$", "", item)     # trailing doc links: kept in links
    f = FEATURE_NAME.match(item)
    if f:
        name, text = _plain(f.group(1)).rstrip(":.").strip(), _plain(f.group(2))
    else:                           # no bold name: a short first clause names it, else its first words
        text = _plain(item)
        parts = re.split(r"\s+[—–]\s+|:\s", text, maxsplit=1)
        if len(parts) == 2 and len(parts[0]) <= 48:
            name, text = parts[0].rstrip("."), parts[1]
        else:
            words = re.split(r"[,.;]\s", text, maxsplit=1)[0].split()
            name = " ".join(words[:6]) + ("…" if len(words) > 6 else "")
    return Rule(name=name, text=text, category=category, who=who, day=day, memory=mem, links=links)


def parse_rules(lines: list, default: str = "other") -> list:
    """A `## Rules` section: `### Category` groups of bullets. Names stay unique (a repeat gets
    ' (2)'), since the name is the key the ✓ is stored under."""
    groups, cat, fence = {default: []}, default, False
    order = [default]
    for line in lines:
        if re.match(r"^\s{0,3}(`{3,}|~{3,})", line):
            fence = not fence
        if not fence and line.startswith("### "):
            cat = _category(line[4:])
            if cat not in groups:
                groups[cat] = []
                order.append(cat)
            continue
        groups[cat].append(line)
    rules, seen = [], {}
    for c in order:
        for item in _bullets(groups[c]):
            r = parse_rule(item, c)
            if not r.name:
                continue
            n = seen.get(r.name, 0) + 1
            seen[r.name] = n
            if n > 1:
                r.name = f"{r.name} ({n})"
            rules.append(r)
    return rules


def parse_link(item: str) -> Link | None:
    """`**looks** · style: colours from the active look · via look.css, look.jsonc`."""
    f = FEATURE_NAME.match(item.strip())
    if not f:
        return None
    to = _strip_link(f.group(1)).rsplit("/", 1)[-1].strip()   # an id or a name: scan() resolves it
    rest = f.group(2).strip()
    rest = re.sub(r"^[·•|]\s*", "", rest)
    via = []
    m = re.search(r"\s+[·•|]\s+via\s+(.+)$", rest, re.I) or re.match(r"^via\s+(.+)$", rest, re.I)
    if m:
        via = [_plain(v.strip().strip("`").strip()) for v in re.split(r",\s*", m.group(1)) if v.strip()]
        rest = rest[:m.start()].strip()
    typ, said, text = "uses", "", rest
    t = re.match(r"^([a-z][a-z -]{1,14}?)\s*:\s*(.*)$", rest, re.I)
    if t:
        word = re.sub(r"\s+", " ", t.group(1).strip().lower()).replace("runs-on", "runs on")
        word = {"run on": "runs on", "runs": "runs on", "open": "opens", "control": "controls",
                "styles": "style"}.get(word, word)
        if word in LINK_TYPES:
            typ, text = word, t.group(2)
        else:
            said, text = t.group(1).strip(), t.group(2)
    elif rest.lower().replace("-", " ") in LINK_TYPES:   # a bare type word: `**looks** · data`
        typ, text = rest.lower().replace("-", " "), ""
    elif rest:
        said = "(no type)"
    return Link(to=to, type=typ, text=_plain(text), via=via, said=said)


def parse_connections(lines: list) -> list:
    """A `## Connections` section. One link per target: a repeat keeps the first."""
    out, seen = [], set()
    for item in _bullets(lines):
        ln = parse_link(item)
        if ln and ln.to and ln.to not in seen:
            seen.add(ln.to)
            out.append(ln)
    return out


def _id_from(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0]


def read_app(path: str, rel: str) -> App:
    with open(path, encoding="utf-8") as fh:
        props, body = frontmatter(fh.read())
    title, summary, secs = sections(body)
    one = lambda k, d="": (props.get(k) or [d])[0]
    app = App(
        id=one("id") or _id_from(path),
        name=one("name") or title or _id_from(path),
        kind=one("kind", "app").lower(),
        path=rel, summary=_plain(summary),
        opens=props.get("opens", []), launch=props.get("launch", []),
        code=props.get("code", []), process=props.get("process", []),
        service=props.get("service", []),
        doc=[_strip_link(d) for d in props.get("doc", [])],
        track=props.get("track", []), uses=props.get("uses", []),
        memory=props.get("memory", []), diagram=_strip_link(one("diagram")))
    app.rules = parse_rules(secs.get("rules", []))
    if "connections" in secs:       # the section replaces the uses: property
        app.links = [ln for ln in parse_connections(secs["connections"]) if ln.to != app.id]
        app.uses = [ln.to for ln in app.links]
    else:
        app.uses = [u for u in app.uses if u != app.id]
        app.links = [Link(to=u, type="uses") for u in app.uses]
    app.area = one("area").lower()
    app.features, app.steps = parse_features(secs.get("features", []), app.id)
    for item in _bullets(secs.get("ideas", [])):
        m = CHECKBOX.match(item)
        if not _plain(m.group(2) if m else item):
            continue
        app.ideas.append((bool(m and m.group(1) != " "), _plain(m.group(2) if m else item)))
    return app


def read_workflow(path: str, rel: str) -> Workflow:
    with open(path, encoding="utf-8") as fh:
        props, body = frontmatter(fh.read())
    title, summary, secs = sections(body)
    one = lambda k, d="": (props.get(k) or [d])[0]
    wf = Workflow(id=one("id") or _id_from(path), name=one("name") or title or _id_from(path),
                  kind=one("kind", "routine").lower(), path=rel, summary=_plain(summary))
    wf.steps = parse_steps(secs.get("steps", []))
    return wf


def parse_steps(lines: list, app: str | None = None, bullets: bool = False) -> list:
    """The ``## Steps`` list as a tree. A step belongs to the one above it when it is indented at
    least two columns more (a tab counts as four). A step inside another may also be a `- ` bullet;
    indented text that is no list item continues the step above it. ``bullets``: the outermost
    items may be bullets too (a feature's parts); ``app``: whose steps they are unless one says."""
    top, stack, fence = [], [], False         # stack: [(indent, step)] of the open steps
    raw = {}                                  # id(step) -> its text so far, read at the end
    for line in lines:
        if re.match(r"^\s*(`{3,}|~{3,})", line):
            fence = not fence
            continue
        if fence or not line.strip():
            continue
        line = line.expandtabs(4)
        m = STEP.match(line)
        indent = len(line) - len(line.lstrip())
        if not m or (not stack and not bullets and not m.group(2)[0].isdigit()):
            if stack and indent:
                raw[id(stack[-1][1])] += " " + line.strip()
            continue
        while stack and indent < stack[-1][0] + 2:
            stack.pop()
        if not stack and not bullets and not m.group(2)[0].isdigit():
            continue                          # a top-level bullet is not a step
        into = stack[-1][1].children if stack else top
        step = Step(n=len(into) + 1, name="", text="", app=None, ordered=m.group(2)[0].isdigit())
        step.path = (stack[-1][1].path if stack else ()) + (step.n,)
        raw[id(step)] = m.group(3).strip()
        into.append(step)
        stack.append((indent, step))

    def read(steps, app):
        for st in steps:
            item, st.app = raw[id(st)], app
            for t in WIKILINK.findall(item):
                target = _strip_link("[[" + t + "]]")
                if "apps/" in target or "/" not in target:
                    st.app = _id_from(target)
            item = re.sub(r"\s*(→|->)\s*((!?\[\[[^\]]*\]\]\s*)+|$)", " ", item).strip()
            m = re.search(r"\s+·\s+via\s+(.+)$", item)
            if m:
                item = item[:m.start()]
                st.via = [v for v in (_plain(p) for p in m.group(1).split(",")) if v]
            m = FEATURE_NAME.match(item)
            st.name, st.text = (_plain(m.group(1)), _plain(m.group(2))) if m else (_plain(item), "")
            if m and m.group(2)[:1].isalpha():       # `**Name**: text`, shown under the name
                st.text = st.text[:1].upper() + st.text[1:]
            read(st.children, st.app)

    read(top, app)
    return top


def walk(steps: list):
    """Every step, each followed by what is inside it."""
    for st in steps:
        yield st
        yield from walk(st.children)


def leaves(steps: list) -> list:
    """The steps with nothing inside them, in order: what actually happens, start to end."""
    return [st for st in walk(steps) if not st.children]


def find_step(wf: "Workflow | App", path: tuple) -> Step | None:
    """The step at a path like (2, 1), or None. In an app: its features, then the parts inside."""
    steps, st = wf.steps, None
    for n in path:
        if not 1 <= n <= len(steps):
            return None
        st = steps[n - 1]
        steps = st.children
    return st


def read_ignore(root: str) -> list:
    path = os.path.join(root, "_ignore.md")
    try:
        with open(path, encoding="utf-8") as fh:
            _, body = frontmatter(fh.read())
    except OSError:
        return []
    out = []
    for item in _bullets(body.split("\n")):
        m = re.match(r"^`([^`]+)`", item)
        out.append(m.group(1) if m else item.split(" — ")[0].strip())
    return [o for o in out if o]


OTHER = Area("other", "Other", "Modules whose note has no area, or one that isn't in map/areas.md")


def read_areas(root: str) -> list:
    """[Area] from map/areas.md, in its order: `- **Name** · id: what it covers`."""
    try:
        with open(os.path.join(root, "areas.md"), encoding="utf-8") as fh:
            _, body = frontmatter(fh.read())
    except (OSError, UnicodeDecodeError):
        return []
    out = {}
    for item in _bullets(body.split("\n")):
        m = re.match(r"^\*\*(.+?)\*\*\s*·\s*([\w-]+)\s*(?::\s*(.*))?$", item)
        if m and m.group(2).lower() != OTHER.id:
            out.setdefault(m.group(2).lower(), Area(m.group(2).lower(), _plain(m.group(1)), _plain(m.group(3) or "")))
    return list(out.values())


@dataclass
class Map:
    root: str
    apps: dict                      # id -> App
    workflows: dict                 # id -> Workflow
    ignore: list
    problems: list                  # notes that failed to read: (path, error)
    areas: list = field(default_factory=list)        # [Area] that hold something, in order


def scan(root: str | None = None) -> Map:
    root = root or map_dir()
    apps, wfs, problems = {}, {}, []
    for sub, reader, into in (("apps", read_app, apps), ("workflows", read_workflow, wfs)):
        folder = os.path.join(root, sub)
        try:
            names = sorted(n for n in os.listdir(folder) if n.endswith(".md"))
        except OSError:
            continue
        for n in names:
            try:
                item = reader(os.path.join(folder, n), f"{sub}/{n}")
            except (OSError, UnicodeDecodeError) as e:
                problems.append((f"{sub}/{n}", str(e)))
                continue
            if item.id in into:
                problems.append((f"{sub}/{n}", f"id '{item.id}' already used by {into[item.id].path}"))
                continue
            into[item.id] = item
    _resolve_links(apps)
    areas = read_areas(root)
    known = {a.id for a in areas}
    for a in apps.values():              # no module can fall off the first level
        if a.area not in known:
            a.area = OTHER.id
    used = {a.area for a in apps.values()}
    return Map(root=root, apps=apps, workflows=wfs, ignore=read_ignore(root), problems=problems,
               areas=[a for a in areas + [OTHER] if a.id in used])


def _resolve_links(apps: dict) -> None:
    """A Connections target may be written as the id in any case or as the app's name: turn it into
    the id (an unknown one stays as written, for the warning). Self-links and repeats go."""
    find = {a.name.lower(): i for i, a in apps.items()}
    find.update({i.lower(): i for i in apps})
    for i, a in apps.items():
        out, seen = [], set()
        for ln in a.links:
            ln.to = find.get(ln.to.lower(), ln.to)
            if ln.to != i and ln.to not in seen:
                seen.add(ln.to)
                out.append(ln)
        a.links = out
        a.uses = [ln.to for ln in out]


# --------------------------------------------------------------------------- #
# CHANGELOG                                                                   #
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    day: str                        # YYYY-MM-DD
    title: str
    links: set                      # link targets, last path part, lower case
    text: str                       # title + body, lower case, for track words


def read_changelog(path: str | None = None) -> list:
    path = path or changelog_path()
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().split("\n")
    except OSError:
        return []
    out, cur, body = [], None, []

    def close():
        if cur:
            text = "\n".join(body)
            links = {_strip_link("[[" + t + "]]").rsplit("/", 1)[-1].lower()
                     for t in WIKILINK.findall(text)}
            out.append(Entry(day=cur[0], title=cur[1], links=links,
                             text=(cur[1] + "\n" + text).lower()))

    for line in lines:
        m = LOG_HEAD.match(line)
        if m:
            close()
            cur, body = (m.group(1), m.group(2)), []
        elif line.startswith("## "):
            close()
            cur, body = None, []
        elif cur:
            body.append(line)
    close()
    return out


def history(app: App, entries: list) -> list:
    """CHANGELOG entries about this app, newest first.

    An entry counts when it links one of the app's docs. With `track:` words, it must also
    mention one of them (several apps share panels.md, say). Older entries link nothing, so
    one of those counts when its title holds a track word."""
    docs = {d.rsplit("/", 1)[-1].lower() for d in app.doc}
    words = [w.lower() for w in app.track]
    out = []
    for e in entries:
        if not e.links:
            if any(w in e.title.lower() for w in words):
                out.append(e)
            continue
        if docs and not (docs & e.links):
            continue
        if not docs and not words:
            continue
        if words and not any(w in e.text for w in words):
            continue
        out.append(e)
    return sorted(out, key=lambda e: e.day, reverse=True)


# --------------------------------------------------------------------------- #
# the machine                                                                 #
# --------------------------------------------------------------------------- #
def _run(argv, timeout=5) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def processes() -> set:
    """Names that identify running processes: comm, and the base names of argv[0] and argv[1]
    (a python3 script shows as python3 in comm). Read from /proc, so this shell's own command
    line is never matched the way `pkill -f` would."""
    names, me = set(), os.getpid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8") as fh:
                names.add(fh.read().strip())
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = fh.read().split(b"\0")
        except OSError:
            continue
        for a in argv[:2]:
            if a:
                names.add(os.path.basename(a.decode("utf-8", "replace")))
    return names


def services(units: list) -> dict:
    """{unit: state}. A `system:` prefix asks the system manager (no root needed to read).

    A oneshot unit that finished successfully is 'ran', not 'inactive'."""
    user = [u for u in units if not u.startswith("system:")]
    system = [u[7:] for u in units if u.startswith("system:")]
    out = {}
    for prefix, args, names in (("", ["--user"], user), ("system:", [], system)):
        if not names:
            continue
        text = _run(["systemctl", *args, "show", "-p", "Id,ActiveState,Type,Result,LoadState", *names])
        blocks = [dict(l.split("=", 1) for l in b.split("\n") if "=" in l) for b in text.split("\n\n")]
        for n, b in zip(names, blocks):
            state = b.get("ActiveState", "unknown")
            if b.get("LoadState") == "not-found":
                state = "not found"
            elif state == "inactive" and b.get("Type") == "oneshot" and b.get("Result") == "success":
                state = "ran"
            out[prefix + n] = state
        for n in names[len(blocks):]:
            out[prefix + n] = "unknown"
    return out


def binds() -> list:
    """[(combo, command, description)] from keybinds.conf, via the cheatsheet's parser."""
    if PANELS not in sys.path:
        sys.path.append(PANELS)
    try:
        import hyprkeys
        out = []
        for b in hyprkeys.parse_binds():
            combo = "+".join(b.mods + [b.key])
            out.append((combo, b.arg if b.dispatcher == "exec" else f"{b.dispatcher} {b.arg}",
                        hyprkeys.describe(b)))
        return out
    except Exception:
        return []


def exec_once() -> list:
    """Uncommented `exec-once` commands in hyprland.conf."""
    out = []
    try:
        with open(os.path.join(HOME, ".config/hypr/hyprland.conf"), encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"^\s*exec-once\s*=\s*(.+)$", line)
                if m:
                    out.append(m.group(1).strip())
    except OSError:
        pass
    return out


def _norm_combo(text: str) -> tuple:
    parts = [p.strip() for p in text.replace(" ", "").split("+") if p.strip()]
    if not parts:
        return (), ""
    key = parts[-1].lower()
    key = {"/": "slash", "enter": "return", "esc": "escape"}.get(key, key)
    return tuple(sorted(p.upper() for p in parts[:-1])), key


def is_combo(text: str) -> bool:
    """A bare key combo ('SUPER+SHIFT+W'), not a description ('SUPER+D › Note graph')."""
    return bool(re.match(r"^((SUPER|ALT|CTRL|SHIFT)\+)+[^\s+]+$", text.strip(), re.I))


def _git_root(path: str) -> str | None:
    p = path if os.path.isdir(path) else os.path.dirname(path)
    while p and p != "/":
        if os.path.exists(os.path.join(p, ".git")):
            return p
        p = os.path.dirname(p)
    return None


class Machine:
    """One snapshot of the machine's side, shared by every app (one systemctl and one git
    call per repo, not one per app)."""

    def __init__(self, m: Map):
        self.procs = processes()
        units = sorted({u for a in m.apps.values() for u in a.service})
        self.units = services(units)
        self.binds = binds()
        self.exec_once = exec_once()
        self._git = {}

    def dirty(self, path: str) -> int:
        """Uncommitted files under path, in whatever repo holds it (0 outside a repo)."""
        root = _git_root(path)
        if not root:
            return 0
        if root not in self._git:
            out = _run(["git", "-C", root, "status", "--porcelain", "--untracked-files=normal"])
            self._git[root] = [os.path.join(root, l[3:].strip().strip('"').split(" -> ")[-1])
                               for l in out.split("\n") if len(l) > 3]
        p = path.rstrip("/")
        return sum(1 for f in self._git[root] if f == p or f.startswith(p + "/"))


def last_change(paths: list) -> tuple[float, str]:
    """(mtime, path) of the newest file under the given paths, skipping backups and caches."""
    best, best_path, seen = 0.0, "", 0
    for p in paths:
        if os.path.isfile(p):
            t = os.path.getmtime(p)
            if t > best:
                best, best_path = t, p
            continue
        for dirpath, dirnames, files in os.walk(p):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for f in files:
                seen += 1
                if seen > WALK_CAP:
                    return best, best_path
                fp = os.path.join(dirpath, f)
                try:
                    t = os.path.getmtime(fp)
                except OSError:
                    continue
                if t > best:
                    best, best_path = t, fp
    return best, best_path


# --------------------------------------------------------------------------- #
# review store                                                                #
# --------------------------------------------------------------------------- #
def load_reviews(path: str | None = None) -> dict:
    """{app id: {feature name: 'YYYY-MM-DD'}}."""
    path = path or store_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        r = data.get("reviews", {})
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def mark_reviewed(app_id: str, names: list, day: str | None = None, path: str | None = None) -> None:
    """Record features as rechecked today, under the store's lock (read-modify-write)."""
    path = path or store_path()
    day = day or date.today().isoformat()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):   # valid JSON, but not ours (a hand edit): start over
            data = {}
        if not isinstance(data.get("reviews"), dict):
            data = {"version": 1, "reviews": {}}
        app = data["reviews"].setdefault(app_id, {})
        for n in names:
            app[n] = day
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)


def layout_path() -> str:
    """Where the SYSTEM board keeps the boxes you moved: beside the review store, in its own file
    so a drag never looks like a review change (the store is in the rebuild signature)."""
    return os.path.join(os.path.dirname(store_path()), "sysmap-layout.json")


def load_layout(path: str | None = None) -> dict:
    """{app id: (x, y)} in board units, for boxes moved by hand."""
    try:
        with open(path or layout_path(), encoding="utf-8") as fh:
            data = json.load(fh).get("boxes", {})
        return {k: (float(v[0]), float(v[1])) for k, v in data.items()
                if isinstance(v, (list, tuple)) and len(v) == 2}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def save_layout(boxes: dict, path: str | None = None) -> None:
    """Replace the saved positions (an empty dict = the default layout again)."""
    path = path or layout_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "boxes": {k: [round(x, 1), round(y, 1)] for k, (x, y) in boxes.items()}},
                      fh, indent=1, sort_keys=True)
        os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# rules from outside the vault: Claude's memory, CLAUDE.md's house rules       #
# --------------------------------------------------------------------------- #
def project_dir() -> str:
    return os.path.dirname(map_dir())


def memory_dir() -> str:
    """Claude Code's auto-memory for the arch-linux project (its folder name is the project path
    with / turned into -). Only ever read."""
    env = os.environ.get("SYSMAP_MEMORY_DIR")
    if env:
        return env
    return os.path.join(HOME, ".claude", "projects", project_dir().replace("/", "-"), "memory")


def claude_md_path() -> str:
    return os.environ.get("SYSMAP_CLAUDE_MD") or os.path.join(project_dir(), "CLAUDE.md")


@dataclass
class Memory:
    slug: str
    name: str
    description: str
    type: str                       # user | feedback | project | reference
    path: str
    day: str                        # YYYY-MM-DD last modified (its own field, else the file's mtime)


def read_memories(folder: str | None = None) -> list:
    folder = folder or memory_dir()
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".md") and n != "MEMORY.md")
    except OSError:
        return []
    out = []
    for n in names:
        path = os.path.join(folder, n)
        try:
            with open(path, encoding="utf-8") as fh:
                head = fh.read(4096)
            mtime = os.stat(path).st_mtime
        except (OSError, UnicodeDecodeError):
            continue
        # the frontmatter nests type/modified under metadata:, which frontmatter() (flat) skips
        get = lambda k: (re.search(rf"^\s*{k}:\s*(.+?)\s*$", head, re.M) or [None, ""])[1]
        mod = get("modified")[:10]
        unq = lambda v: _unquote(v).replace('\\"', '"')
        out.append(Memory(slug=n[:-3], name=unq(get("name")) or n[:-3],
                          description=unq(get("description")), type=_unquote(get("type")).lower(),
                          path=path, day=mod if RULE_DAY.match(mod) else
                          date.fromtimestamp(mtime).isoformat()))
    return out


def app_memories(app: App, memories: list) -> list:
    """Which of Claude's memories are about this app: its id in a memory's slug (waybar-*,
    never-sigusr2-waybar), plus the note's `memory:` slugs or globs (gtk-*), minus `-slug`s.
    A memory a rule already cites is left out (the rule shows it)."""
    add = [m for m in app.memory if not m.startswith("-")]
    drop = [m[1:] for m in app.memory if m.startswith("-")]
    cited = {s for r in app.rules for s in r.memory}
    key = app.id.lower()
    out = []
    for m in memories:
        slug = m.slug.lower()
        hit = re.search(rf"(^|-){re.escape(key)}(-|$)", slug) or any(fnmatch.fnmatch(slug, g) for g in add)
        if hit and not any(fnmatch.fnmatch(slug, g) for g in drop) and m.slug not in cited:
            out.append(m)
    return out


def _house_category(name: str) -> str:
    n = name.lower()
    if "test" in n:
        return "testing"
    if any(w in n for w in ("sudo", "delet", "never", "kill", "select", "data", "overlap", "revert")):
        return "safety"
    return "build"


def house_rules(path: str | None = None) -> list:
    """CLAUDE.md § House Rules: every bullet, the bold lead (or first clause) its name."""
    try:
        with open(path or claude_md_path(), encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return []
    lines, on = [], False
    for line in text.split("\n"):
        if line.startswith("## "):
            on = "house rules" in line.lower()
            continue
        if on:
            lines.append(line)
    rules = parse_rules(lines)
    for r in rules:
        r.category, r.who = _house_category(r.name), "you"
    return rules


def rule_day(app_id: str, rule: Rule, reviews: dict) -> str:
    """When the rule was last set or confirmed (✓ still holds), YYYY-MM[-DD], or ""."""
    mine = reviews.get(app_id, {}) if isinstance(reviews.get(app_id), dict) else {}
    return max(rule.day, mine.get("rule:" + rule.name, "") or "")


def rule_stale(day: str, today: date | None = None) -> bool:
    if not day:
        return True
    today = today or date.today()
    return day < (today - timedelta(days=CONFIRM_DAYS)).isoformat()


# --------------------------------------------------------------------------- #
# putting it together                                                         #
# --------------------------------------------------------------------------- #
@dataclass
class FeatureState:
    name: str
    text: str
    reviewed: str | None            # YYYY-MM-DD
    why: str                        # "" when fine; else never / old / changed


@dataclass
class AppState:
    id: str
    running: bool | None            # None: nothing to check
    units: dict                     # unit -> state
    missing: list                   # code paths that don't exist
    bound: list                     # [(combo, description)] keybinds that launch it
    opens_bad: list                 # opens: combos with no matching bind
    changed: float                  # newest mtime under code
    changed_path: str
    dirty: int                      # uncommitted files under code
    history: list                   # [Entry], newest first
    features: list                  # [FeatureState]
    uses_bad: list                  # uses: ids that are no app
    links_bad: list = field(default_factory=list)   # [(target, type as written)] with no known type

    @property
    def down(self) -> bool:
        return bool(self.down_reasons)

    @property
    def down_reasons(self) -> list:
        r = ["missing: " + ", ".join(p.replace(HOME, "~") for p in self.missing)] if self.missing else []
        if self.running is False:
            r.append("not running")
        r += [f"{u} is {s}" for u, s in self.units.items() if s not in OK_STATES]
        return r

    @property
    def needs_review(self) -> int:
        return sum(1 for f in self.features if f.why)

    @property
    def changed_since_review(self) -> bool:
        return any(f.why == "changed" for f in self.features)

    @property
    def warnings(self) -> list:
        w = []
        if self.missing:
            w.append("missing: " + ", ".join(p.replace(HOME, "~") for p in self.missing))
        if self.running is False:
            w.append("not running")
        for u, s in self.units.items():
            if s not in OK_STATES:
                w.append(f"{u} is {s}")
        for o in self.opens_bad:
            w.append(f"opens '{o}': no such keybind launches it")
        for u in self.uses_bad:
            w.append(f"connection '{u}': no app with that id")
        for u, t in self.links_bad:
            w.append(f"connection '{u}': type '{t}' isn't one of {', '.join(LINK_TYPES[:-1])}")
        return w


def _launches(app: App, cmd: str) -> bool:
    cmd = cmd.replace("~", HOME)
    keys = app.launch or [c for c in app.code if os.path.isfile(expand(c))]
    return any(expand(k) in cmd or k in cmd for k in keys if k)


def app_state(app: App, m: Map, mach: Machine, entries: list, reviews: dict,
              today: date | None = None) -> AppState:
    today = today or date.today()
    code = [expand(c) for c in app.code]
    missing = [c for c in code if not os.path.exists(c)]
    present = [c for c in code if os.path.exists(c)]
    running = None
    if app.process:
        running = any(p in mach.procs for p in app.process)
    units = {u: mach.units.get(u, "unknown") for u in app.service}

    bound = [(c, d) for c, cmd, d in mach.binds if _launches(app, cmd)]
    have = {_norm_combo(c) for c, _ in bound}
    opens_bad = [o for o in app.opens if is_combo(o) and _norm_combo(o) not in have]

    changed, changed_path = last_change(present)
    dirty = sum(mach.dirty(c) for c in present)
    hist = history(app, entries)
    newest = hist[0].day if hist else ""
    mine = reviews.get(app.id, {}) if isinstance(reviews.get(app.id), dict) else {}
    old = (today - timedelta(days=REVIEW_DAYS)).isoformat()
    feats = []
    for f in app.features:
        r = mine.get(f.name)
        why = "never" if not r else "changed" if newest > r else "old" if r < old else ""
        feats.append(FeatureState(name=f.name, text=f.text, reviewed=r, why=why))
    return AppState(id=app.id, running=running, units=units, missing=missing, bound=bound,
                    opens_bad=opens_bad, changed=changed, changed_path=changed_path, dirty=dirty,
                    history=hist, features=feats,
                    uses_bad=[u for u in app.uses if u not in m.apps],
                    links_bad=[(ln.to, ln.said) for ln in app.links if ln.said])


@dataclass
class Unmapped:
    kind: str                       # unit | keybind | autostart | project | config
    key: str                        # what to put in _ignore.md to silence it
    detail: str


def _script(cmd: str) -> str | None:
    """The first token of a command that is a path in $HOME (the script it runs)."""
    for tok in re.split(r"[\s'\"]+", cmd.replace("~", HOME)):
        if tok.startswith(HOME + "/"):
            return os.path.normpath(tok)
    return None


def unmapped(m: Map, mach: Machine) -> list:
    """Things built on this machine that no map note claims, minus _ignore.md."""
    code = [expand(c) for a in m.apps.values() for c in a.code]
    # only path-like launch entries claim paths: a bare word ("foot") would claim any path with it
    launch = [expand(l) for a in m.apps.values() for l in a.launch if "/" in l]
    units = {u for a in m.apps.values() for u in a.service}

    def claimed(path: str) -> bool:
        return any(path == c or path.startswith(c.rstrip("/") + "/") or c.startswith(path + "/")
                   for c in code) or any(l in path or path in l for l in launch)

    def ignored(key: str) -> bool:
        return any(i == key or i in key for i in m.ignore)

    out = []
    udir = os.path.join(HOME, ".config/systemd/user")
    try:
        files = sorted(os.listdir(udir))
    except OSError:
        files = []
    for f in files:
        if not f.endswith((".service", ".timer")) or not os.path.isfile(os.path.join(udir, f)):
            continue
        twin = f.rsplit(".", 1)[0] + (".service" if f.endswith(".timer") else ".timer")
        if f in units or twin in units:
            continue
        out.append(Unmapped("unit", f, "user unit in ~/.config/systemd/user"))

    for combo, cmd, desc in mach.binds:
        s = _script(cmd)
        if s and not claimed(s):
            out.append(Unmapped("keybind", s.replace(HOME, "~"), f"{combo}: {desc}"))
    for cmd in mach.exec_once:
        s = _script(cmd)
        if s and not claimed(s):
            out.append(Unmapped("autostart", s.replace(HOME, "~"), "exec-once in hyprland.conf"))

    dev = os.path.join(HOME, "development")
    try:
        projects = sorted(os.listdir(dev))
    except OSError:
        projects = []
    for p in projects:
        full = os.path.join(dev, p)
        if os.path.isdir(full) and not os.path.islink(full) and not claimed(full):
            out.append(Unmapped("project", f"~/development/{p}", "folder in ~/development"))

    tracked = _run(["git", "-C", os.path.join(HOME, ".config"), "ls-files"]).split("\n")
    tops = sorted({t.split("/", 1)[0] for t in tracked if "/" in t})
    for t in tops:
        full = os.path.join(HOME, ".config", t.strip('"'))
        if os.path.isdir(full) and not claimed(full):
            out.append(Unmapped("config", f"~/.config/{t.strip(chr(34))}", "tracked in the dotfiles repo"))

    seen, uniq = set(), []
    for u in out:
        if u.key in seen or ignored(u.key):
            continue
        seen.add(u.key)
        uniq.append(u)
    return uniq


@dataclass
class Report:
    map: Map
    apps: dict                      # id -> AppState
    workflows: dict                 # id -> {step path: problem}, only the steps that have one
    unmapped: list
    taken: float
    reviews: dict = field(default_factory=dict)      # the store, for rule ✓ dates
    memories: dict = field(default_factory=dict)     # app id -> [Memory]
    house: list = field(default_factory=list)        # [Rule] from CLAUDE.md
    parts: dict = field(default_factory=dict)        # app id -> {path in its features: problem}


def _code_files(m: Map, app_id: str) -> dict:
    """{file name: path} of an app's code and the folders it is in (one level into a folder that is
    listed whole). Read once per scan."""
    done = m.__dict__.setdefault("_files", {})
    if app_id in done:
        return done[app_id]
    named, near = {}, {}
    for c in m.apps[app_id].code:
        p = expand(c)
        whole = os.path.isdir(p)
        if not whole and os.path.isfile(p):
            named[os.path.basename(p)] = p
        folders = [p if whole else os.path.dirname(p)]
        for f in folders:                     # grows by its subfolders when the folder is listed whole
            try:
                for e in os.scandir(f):
                    if e.is_file():
                        near.setdefault(e.name, e.path)
                    elif whole and f == p and e.name not in SKIP_DIRS and not e.name.startswith("."):
                        folders.append(e.path)
            except OSError:
                pass
    done[app_id] = {**near, **named}
    return done[app_id]


def via_path(m: Map, app_id: str | None, via: str) -> tuple[str | None, bool]:
    """(the file a step's `via` names, or None for a command; whether it should be a file). A bare
    name is looked for in the app's code, then the user units, then the other apps' code."""
    if via.startswith(("~", "/")):
        p = expand(via)
        return (p, True) if os.path.exists(p) else (None, True)
    if " " in via or "/" in via:
        return None, False                    # a command, or words
    if app_id in m.apps and via in _code_files(m, app_id):
        return _code_files(m, app_id)[via], True
    unit = os.path.join(HOME, ".config/systemd/user", via)
    if os.path.isfile(unit):
        return unit, True
    looks = bool(re.search(r"\w\.\w+$", via))  # name.ext; "pomoctl" is a file only if it is found
    if looks:
        for i in m.apps:
            if via in _code_files(m, i):
                return _code_files(m, i)[via], True
    return None, looks


def step_problems(w: "Workflow | App", m: Map, states: dict | None) -> dict:
    """What the machine says against a workflow's steps: an app that's missing or down, a file
    that isn't there. A step with others inside counts theirs. ``states`` None: an app being down
    isn't counted (a module's own parts: the module says so itself)."""
    out = {}
    for st in reversed(list(walk(w.steps))):               # innermost first
        if st.children:
            n = sum(1 for x in leaves(st.children) if x.path in out)
            if n:
                what = "step" if states is not None else "part"
                out[st.path] = f"{n} {what}{'s' if n > 1 else ''} inside with a problem"
            continue
        why = []
        if st.app is not None and st.app not in m.apps:
            why.append(f"no app '{st.app}' on the map")
        elif st.app and states is not None and states[st.app].down:
            why.append("app is down: " + "; ".join(states[st.app].down_reasons))
        for v in st.via:
            p, is_file = via_path(m, st.app, v)
            if is_file and not p:
                why.append(f"{v} isn't there")
        if why:
            out[st.path] = "; ".join(why)
    return out


def build(root: str | None = None) -> Report:
    t0 = time.monotonic()
    m = scan(root)
    mach = Machine(m)
    entries = read_changelog()
    reviews = load_reviews()
    states = {a.id: app_state(a, m, mach, entries, reviews) for a in m.apps.values()}
    flows = {}
    for w in m.workflows.values():
        flows[w.id] = step_problems(w, m, states)
    mems = read_memories()
    return Report(map=m, apps=states, workflows=flows, unmapped=unmapped(m, mach),
                  taken=time.monotonic() - t0, reviews=reviews,
                  memories={a.id: app_memories(a, mems) for a in m.apps.values()},
                  house=house_rules(),
                  parts={a.id: step_problems(a, m, None) for a in m.apps.values()})


def signature(root: str | None = None) -> tuple:
    """Cheap change check (a few dozen stats): the notes, the CHANGELOG and the review store.
    The machine's side (processes, services) is re-read on a timer instead."""
    root = root or map_dir()
    out = []
    for sub in ("", "apps", "workflows", "diagrams", memory_dir()):
        folder = os.path.join(root, sub)       # an absolute sub stays itself
        try:
            for n in sorted(os.listdir(folder)):
                if n.endswith((".md", ".svg", ".png")):
                    out.append((sub, n, os.stat(os.path.join(folder, n)).st_mtime_ns))
        except OSError:
            pass
    for p in (changelog_path(), store_path(), claude_md_path()):
        try:
            out.append((p, os.stat(p).st_mtime_ns))
        except OSError:
            out.append((p, None))
    return tuple(out)


def _doc_file(root: str, doc: str) -> str:
    """A doc link target as a file path in the project (map/ sits in its root)."""
    project = os.path.dirname(root)
    for p in (os.path.join(project, doc + ".md"), os.path.join(project, "docs", doc + ".md")):
        if os.path.exists(p):
            return p
    return doc


def review_prompt(r: "Report", app_id: str) -> str:
    """What 'Review with Claude' sends: the note to read, what the machine says, the history,
    and the ask. Claude reads the note itself, so the prompt stays short."""
    app, st = r.map.apps[app_id], r.apps[app_id]
    note = os.path.join(r.map.root, app.path)
    lines = [
        f"Review '{app.name}', a tool I built on this machine. Its map note is {note} "
        "(features and ideas); the detail is in "
        + (", ".join(_doc_file(r.map.root, d) for d in app.doc) or "its code") + ".",
        "",
        "What the system map sees right now:",
        f"- code: {', '.join(app.code) or '(none listed)'}; last changed {_ago(st.changed)}"
        + (f"; {st.dirty} uncommitted files" if st.dirty else ""),
    ]
    if st.bound:
        lines.append("- opens with: " + ", ".join(c for c, _ in st.bound))
    for w in st.warnings:
        lines.append(f"- warning: {w}")
    if app.links:
        lines.append("- its connections (map note › Connections, check they're still true): "
                     + "; ".join(f"{ln.to} ({ln.type}{': ' + ln.text if ln.text else ''})" for ln in app.links))
    if app.rules:
        lines.append(f"- its rules (map note › Rules, follow them): " + ", ".join(r.name for r in app.rules))
    stale = [f.name for f in st.features if f.why]
    if stale:
        lines.append("- features to recheck: " + ", ".join(stale))
    if st.history:
        lines.append("- recent CHANGELOG entries: " + "; ".join(f"{e.day} {e.title}" for e in st.history[:8]))
    lines += [
        "",
        "Please:",
        "1. Check each feature in the note against the actual machine (config, code, running "
        "state). Say which work, which are broken or have drifted, and which the note gets wrong.",
        "2. Suggest gaps and next features worth adding, ranked by usefulness for how I use it.",
        "3. Propose edits to the map note (Features / Ideas) but don't change anything, in the note "
        "or on the system, until I say so.",
    ]
    return "\n".join(lines)


def rules_for(r: "Report", app_id: str) -> tuple:
    """(name, note path or '', [Rule], [(used app id, [Rule])], [Memory]) for one system."""
    if app_id == EVERYWHERE:
        return "Everywhere (house rules)", claude_md_path(), r.house, [], []
    app = r.map.apps[app_id]
    inherited = [(u, r.map.apps[u].rules) for u in app.uses if u in r.map.apps]
    return app.name, os.path.join(r.map.root, app.path), app.rules, inherited, r.memories.get(app_id, [])


def _rule_line(x: Rule) -> str:
    meta = " · ".join(p for p in (x.who, x.day) if p)
    return f"- **{x.name}**: {x.text}" + (f" ({meta})" if meta else "")


def rules_text(r: "Report", app_id: str, inherited=True, notes=True) -> str:
    """The rules as a block to paste into a Claude session (Copy all as prompt, --rules)."""
    name, note, rules, inh, mems = rules_for(r, app_id)
    out = [f"When working on {name}, follow these rules"
           + (f" (from {note.replace(HOME, '~')})" if note else "") + ":", ""]
    for cat in RULE_CATS:
        group = [x for x in rules if x.category == cat]
        if group:
            out.append(f"{cat.capitalize()}:")
            out += [_rule_line(x) for x in group]
            out.append("")
    if not rules:
        out += ["(no rules written yet)", ""]
    if inherited:
        for u, rs in inh:
            if rs:
                out.append(f"Also, from {r.map.apps[u].name} (it needs that):")
                out += [_rule_line(x) for x in rs]
                out.append("")
    if notes and mems:
        out.append("Claude's technical notes on it:")
        out += [f"- {m.name}: {m.description}" for m in mems]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def rules_prompt(r: "Report", app_id: str) -> str:
    """What 'Discuss with Claude' on the RULES page sends: evaluate and grow one system's rules."""
    name, note, rules, inh, mems = rules_for(r, app_id)
    if app_id == EVERYWHERE:
        where = f"the House Rules section of {note}"
    else:
        app = r.map.apps[app_id]
        where = (f"the `## Rules` section of its map note {note}; the detail is in "
                 + (", ".join(_doc_file(r.map.root, d) for d in app.doc) or "its code"))
    lines = [f"Let's go over the standing rules for '{name}': how it must be built and handled, so a "
             f"rebuild doesn't drift from what I decided. They are in {where}.", ""]
    lines.append(f"It has {len(rules)} rules" + (": " + ", ".join(x.name for x in rules) if rules else "") + ".")
    used = [f"{r.map.apps[u].name} ({len(rs)})" for u, rs in inh]
    if used:
        lines.append("It needs (their rules apply too): " + ", ".join(used) + ".")
    if mems:
        lines.append("Your memory notes on it: " + ", ".join(m.path.replace(HOME, "~") for m in mems) + ".")
    lines += [
        "",
        "Please:",
        "1. Check each rule against the code and config as they are now: still followed, drifted, or "
        "out of date?",
        "2. Find decisions that should be rules but aren't: in the docs, the CHANGELOG, the "
        "troubleshooting records, and your memory notes (say which memory should be promoted).",
        "3. Point out conflicts with the rules of the apps it needs, or with the house rules.",
        "4. Propose the edited `## Rules` section (format in map/README.md: `### Category`, "
        "`- **Name**: text _you|claude · YYYY-MM-DD · source_`). Change nothing until I say so.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Flow: how one system connects                                               #
# --------------------------------------------------------------------------- #
def needs(r: "Report", app_id: str) -> list:
    """[(id, Link)] the system needs (its own Connections)."""
    return [(ln.to, ln) for ln in r.map.apps[app_id].links if ln.to in r.map.apps]


def needed_by(r: "Report", app_id: str) -> list:
    """[(id, Link)] of the systems whose Connections name this one."""
    return [(i, ln) for i, a in sorted(r.map.apps.items()) for ln in a.links if ln.to == app_id]


def flow(r: "Report", app_id: str, depth: int = 1) -> dict:
    """The neighbourhood as columns: {-2: [ids], -1: [...], 0: [app_id], 1: [...], 2: [...]} and the
    lines between them, [(needer, needed, Link)]. Left (-) is what it needs, right (+) what needs it.
    An app on both sides sits on the left, with both lines. Step 2 goes on outwards only."""
    cols = {0: [app_id]}
    placed = {app_id}
    edges = []
    left = [i for i, _ in needs(r, app_id)]
    right = [i for i, _ in needed_by(r, app_id) if i not in left]
    cols[-1], cols[1] = left, right
    placed |= set(left) | set(right)
    for i, ln in needs(r, app_id):
        edges.append((app_id, i, ln))
    for i, ln in needed_by(r, app_id):
        edges.append((i, app_id, ln))
    if depth >= 2:
        cols[-2], cols[2] = [], []
        for i in left:
            for j, ln in needs(r, i):
                if j not in placed:
                    placed.add(j)
                    cols[-2].append(j)
                if j in cols[-2]:
                    edges.append((i, j, ln))
        for i in right:
            for j, ln in needed_by(r, i):
                if j not in placed:
                    placed.add(j)
                    cols[2].append(j)
                if j in cols[2]:
                    edges.append((j, i, ln))
    return {"cols": cols, "edges": edges}


def impact(r: "Report", app_id: str) -> tuple:
    """(direct, within 2 steps, in all, {id: steps}) of the systems that need this one, directly
    or through others: what a change to it can reach."""
    dist, frontier = {}, [app_id]
    step = 0
    while frontier:
        step += 1
        nxt = []
        for i in frontier:
            for j, _ in needed_by(r, i):
                if j != app_id and j not in dist:
                    dist[j] = step
                    nxt.append(j)
        frontier = nxt
    return (sum(1 for d in dist.values() if d == 1), sum(1 for d in dist.values() if d <= 2),
            len(dist), dist)


def link_workflows(r: "Report") -> dict:
    """{(needer, needed): [workflow id]} for links that a workflow walks along (either direction):
    from one thing that happens to the next, or from a step to what is inside it."""
    pairs = {(i, ln.to) for i, a in r.map.apps.items() for ln in a.links}
    out = {}
    for w in r.map.workflows.values():
        apps = [s.app for s in leaves(w.steps) if s.app in r.map.apps]
        hands = [(s.app, c.app) for s in walk(w.steps) for c in s.children]   # a step and what is in it
        for a, b in [*zip(apps, apps[1:]), *hands]:
            for p in ((a, b), (b, a)):
                if a != b and p in pairs and w.id not in out.get(p, []):
                    out.setdefault(p, []).append(w.id)
    return out


def _link_line(name: str, ln: Link) -> str:
    return (f"- {name} · {ln.type}" + (f": {ln.text}" if ln.text else "")
            + (f" (via {', '.join(ln.via)})" if ln.via else ""))


def flow_text(r: "Report", app_id: str) -> str:
    """How one system connects, as a block to paste (Copy as prompt, --flow): what it needs, what
    needs it, what a change can reach, and the rules to check there."""
    apps = r.map.apps
    app = apps[app_id]
    d1, d2, dall, dist = impact(r, app_id)
    out = [f"How {app.name} ({app_id}) connects, from the system map "
           f"({os.path.join(r.map.root, app.path).replace(HOME, '~')} › Connections):", ""]
    nd = needs(r, app_id)
    out.append(f"It needs ({len(nd)}):" if nd else "It needs nothing on the map.")
    out += [_link_line(apps[i].name, ln) for i, ln in nd]
    out.append("")
    nb = needed_by(r, app_id)
    out.append(f"Needed by ({len(nb)}):" if nb else "Nothing on the map needs it.")
    out += [_link_line(apps[i].name, ln) for i, ln in nb]
    out.append("")
    if dist:
        out.append(f"A change to it can reach {d1} directly, {d2} within 2 steps, {dall} in all: "
                   + ", ".join(apps[i].name + (f" ({d})" if d > 1 else "")
                               for i, d in sorted(dist.items(), key=lambda kv: (kv[1], kv[0]))) + ".")
        ruled = [(apps[i].name, len(apps[i].rules)) for i, d in sorted(dist.items(), key=lambda kv: (kv[1], kv[0]))
                 if apps[i].rules]
        if ruled:
            out.append("Rules to check there (map/apps/<id>.md › Rules): "
                       + ", ".join(f"{n} ({k})" for n, k in ruled) + ".")
        out.append("")
    wl = link_workflows(r)
    flows = sorted({w for (a, b), ws in wl.items() if app_id in (a, b) for w in ws})
    if flows:
        out.append("Workflows through it: " + ", ".join(r.map.workflows[w].name for w in flows) + ".")
    return "\n".join(out).rstrip() + "\n"


def passes(r: "Report", a: str | None, b: str | None) -> Link | None:
    """What system ``a`` passes to ``b``, from their Connections: data and looks go to the one that
    needs them, opening and controlling start at the one that does it. None: nothing that way."""
    if a not in r.map.apps or b not in r.map.apps:
        return None
    for who, other, forward in ((b, a, False), (a, b, True)):
        for ln in r.map.apps[who].links:
            if ln.to == other and (ln.type in LINK_FORWARD) == forward and ln.type in ("data", "style", *LINK_FORWARD):
                return ln
    return None


def in_area(r: "Report", area: str) -> list:
    """The ids of an area's modules, by name."""
    return sorted((i for i, a in r.map.apps.items() if a.area == area), key=lambda i: r.map.apps[i].name.lower())


def find_area(r: "Report", area: str) -> Area | None:
    return next((a for a in r.map.areas if a.id == area), None)


def area_links(r: "Report") -> dict:
    """{(area, area): [(needer, needed, Link)]}, the first area being the needer's."""
    apps, out = r.map.apps, {}
    for i, a in apps.items():
        for ln in a.links:
            if ln.to in apps and apps[ln.to].area != a.area:
                out.setdefault((a.area, apps[ln.to].area), []).append((i, ln.to, ln))
    return out


def level_text(r: "Report", area: str | None = None, app_id: str | None = None, path: tuple = ()) -> str:
    """What is open on SYSTEM › LEVELS as a block of text, for the page's Claude and `--level`:
    all areas, one area, one module, or the feature / part at ``path`` in it."""
    apps = r.map.apps
    short = lambda p: p.replace(HOME, "~")
    if app_id is None:
        areas = [find_area(r, area)] if area else r.map.areas
        out = [f"Open now: the area {areas[0].name} on the map of my system" if area else
               "Open now: the map of my whole system, by area"]
        for a in areas:
            out += ["", f"{a.name}: {a.text}"]
            out += [f"- {apps[i].name} ({i}, {apps[i].kind}): {apps[i].summary}"
                    + (" !! down: " + "; ".join(r.apps[i].down_reasons) if r.apps[i].down else "")
                    for i in in_area(r, a.id)]
        out += ["", "Connections" + (" of this area's modules:" if area else " between areas:")]
        for i, a in apps.items():
            for ln in a.links:
                if ln.to in apps and (area in (a.area, apps[ln.to].area) if area else a.area != apps[ln.to].area):
                    out.append(f"- {a.name} needs {apps[ln.to].name}, {ln.type}" + (f": {ln.text}" if ln.text else ""))
        return "\n".join(out + ["", f"The notes: {short(os.path.join(r.map.root, 'apps'))}"]) + "\n"
    a, st, bad = apps[app_id], r.apps[app_id], r.parts.get(app_id, {})
    ar = find_area(r, a.area)
    out = [f"Module: {a.name} ({a.kind}), in the area {ar.name if ar else a.area}. {a.summary}".rstrip(),
           f"Its note: {short(os.path.join(r.map.root, a.path))}"]
    if a.opens:
        out.append("Opens with: " + ", ".join(a.opens))
    if a.doc:
        out.append("Its docs: " + ", ".join(short(_doc_file(r.map.root, d)) for d in a.doc))
    if a.code:
        out.append("Its code: " + ", ".join(a.code))
    out += ["!! " + w for w in st.warnings]
    here = find_step(a, path) if path else None
    out += ["", "Its features and the parts inside them" + (" (>> marks the one open now):" if here else ":")]
    for x in walk(a.steps):
        if len(x.path) > 1 and path and x.path[0] != path[0]:
            continue                     # the parts of the other features stay out
        out.append("  " * len(x.path) + (">> " if x is here else "") + x.name + (f": {x.text}" if x.text else "")
                   + (f" [{x.app}]" if x.app != app_id else "") + (f" (via {', '.join(x.via)})" if x.via else "")
                   + (f" !! {bad[x.path]}" if x.path in bad and not x.children else ""))
    if here:
        out += ["", f"Open now: {here.name}"]
        for v in here.via:
            p, _ = via_path(r.map, here.app, v)
            if p:
                out.append(f"- file: {short(p)}")
    nd, nb = needs(r, app_id), needed_by(r, app_id)
    if nd:
        out += ["", "It needs:"] + [_link_line(apps[i].name, ln) for i, ln in nd]
    if nb:
        out += ["", "Needed by:"] + [_link_line(apps[i].name, ln) for i, ln in nb]
    return "\n".join(out) + "\n"


def code_folders(r: "Report") -> list:
    """The folders of the apps' code, for the page's Claude to read (ask_core): only inside a folder
    of ~/.config or ~/development. Never ~/.config itself (it holds logins), nor any data folder."""
    out = set()
    for a in r.map.apps.values():
        for c in a.code:
            p = os.path.realpath(expand(c))
            d = p if os.path.isdir(p) else os.path.dirname(p)
            for base in (os.path.join(HOME, ".config"), os.path.join(HOME, "development")):
                if d.startswith(base + os.sep) and os.path.isdir(d):
                    out.add(d)
    return sorted(d for d in out if not any(d.startswith(o + os.sep) for o in out))


def workflow_text(r: "Report", wf_id: str, path: tuple = ()) -> str:
    """One workflow, or the step at ``path`` in it, as a block of text: what Claude is given about
    what's open on the page (ask_panel), and `--workflow <id>`."""
    w = r.map.workflows[wf_id]
    short = lambda p: p.replace(HOME, "~")
    bad = r.workflows.get(wf_id, {})
    st = find_step(w, path)
    out = [f"Workflow: {w.name} ({w.kind}). {w.summary}".rstrip(),
           f"Its note: {short(os.path.join(r.map.root, w.path))}", "", "All its steps"
           + (" (>> marks the one open now):" if st else ":")]
    for x in walk(w.steps):
        mark = ">> " if st is x else ""
        out.append("  " * len(x.path) + f"{mark}{'.'.join(map(str, x.path))} {x.name}"
                   + (f": {x.text}" if x.text else "") + (f" [{x.app}]" if x.app else "")
                   + (f" (via {', '.join(x.via)})" if x.via else "")
                   + (f" !! {bad[x.path]}" if x.path in bad and not x.children else ""))
    if not st:
        return "\n".join(out) + "\n"
    out += ["", f"Open now: step {'.'.join(map(str, path))}, {st.name}"]
    app = r.map.apps.get(st.app)
    for v in st.via:
        p, _ = via_path(r.map, st.app, v)
        if p:
            out.append(f"- file: {short(p)}")
    if app:
        out.append(f"- its app: {app.name}. {app.summary} Map note: {short(os.path.join(r.map.root, app.path))}")
        if app.doc:
            out.append("- its docs: " + ", ".join(short(_doc_file(r.map.root, d)) for d in app.doc))
        if app.code:
            out.append("- its code: " + ", ".join(app.code))
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- #
# CLI                                                                         #
# --------------------------------------------------------------------------- #
def _ago(t: float) -> str:
    if not t:
        return "never"
    d = (time.time() - t) / 86400
    return "today" if d < 1 else f"{int(d)} d ago"


def _report_app(app: App, st: AppState, full: bool) -> list:
    run = {None: "", True: " · running", False: " · NOT RUNNING"}[st.running]
    units = "".join(f" · {u} {s}" for u, s in st.units.items())
    lines = [f"{app.name}  [{app.kind}]  {app.path}",
             "  " + (f"changed {_ago(st.changed)}" if app.code else "no code paths") + f"{run}{units}"
             + (f" · {st.dirty} uncommitted" if st.dirty else "")
             + f" · {len(st.history)} log entries"
             + (f", last {st.history[0].day}" if st.history else ""),
             f"  features {len(st.features)}, needs review {st.needs_review} · rules {len(app.rules)}"
             + (" (changed since review)" if st.changed_since_review else "")
             + f" · ideas {sum(1 for d, _ in app.ideas if not d)} open"]
    if st.bound:
        lines.append("  opens with " + ", ".join(c for c, _ in st.bound))
    for w in st.warnings:
        lines.append("  ! " + w)
    if full:
        lines.append(f"  {app.summary}")
        for f in st.features:
            lines.append(f"  - {f.name}: {f.text}  [{f.reviewed or 'never reviewed'}"
                         + (f", {f.why}" if f.why and f.reviewed else "") + "]")
        for d, t in app.ideas:
            lines.append(f"  {'[x]' if d else '[ ]'} {t}")
        for e in st.history[:12]:
            lines.append(f"  {e.day}  {e.title}")
        if st.changed_path:
            lines.append(f"  newest file: {st.changed_path.replace(HOME, '~')}")
    return lines


def main(argv: list) -> int:
    r = build()
    m = r.map
    if "--json" in argv:
        def conv(o):
            if isinstance(o, set):
                return sorted(o)
            raise TypeError
        out = {"apps": {i: {"note": asdict(m.apps[i]), "state": asdict(s),
                            "down": s.down, "warnings": s.warnings}
                        for i, s in r.apps.items()},
               "memories": {i: [asdict(x) for x in ms] for i, ms in r.memories.items()},
               "house": [asdict(x) for x in r.house],
               "workflows": {i: {"note": asdict(m.workflows[i]),
                                 "problems": {".".join(map(str, k)): p for k, p in rows.items()}}
                             for i, rows in r.workflows.items()},
               "unmapped": [asdict(u) for u in r.unmapped], "problems": m.problems}
        print(json.dumps(out, indent=1, default=conv))
        return 0
    if "--prompt" in argv:
        i = argv[argv.index("--prompt") + 1] if argv.index("--prompt") + 1 < len(argv) else ""
        if i not in m.apps:
            print(f"no app '{i}'", file=sys.stderr)
            return 1
        print(review_prompt(r, i))
        return 0
    if "--flow" in argv:
        i = argv[argv.index("--flow") + 1] if argv.index("--flow") + 1 < len(argv) else ""
        if i not in m.apps:
            print(f"no app '{i}'. ids: {', '.join(sorted(m.apps))}", file=sys.stderr)
            return 1
        print(flow_text(r, i))
        return 0
    if "--workflow" in argv:
        i = argv[argv.index("--workflow") + 1] if argv.index("--workflow") + 1 < len(argv) else ""
        if i not in m.workflows:
            print(f"no workflow '{i}'. ids: {', '.join(sorted(m.workflows))}", file=sys.stderr)
            return 1
        print(workflow_text(r, i))
        return 0
    if "--level" in argv:
        i = argv[argv.index("--level") + 1] if argv.index("--level") + 1 < len(argv) else ""
        if i and i not in m.apps and not find_area(r, i):
            print(f"no area or app '{i}'. areas: {', '.join(a.id for a in m.areas)}", file=sys.stderr)
            return 1
        print(level_text(r, None, i) if i in m.apps else level_text(r, i or None))
        return 0
    for flag, fn in (("--rules", rules_text), ("--rules-prompt", rules_prompt)):
        if flag in argv:
            i = argv[argv.index(flag) + 1] if argv.index(flag) + 1 < len(argv) else ""
            if i != EVERYWHERE and i not in m.apps:
                print(f"no app '{i}'. ids: {EVERYWHERE}, {', '.join(sorted(m.apps))}", file=sys.stderr)
                return 1
            print(fn(r, i))
            return 0
    if "--app" in argv:
        i = argv[argv.index("--app") + 1] if argv.index("--app") + 1 < len(argv) else ""
        if i not in m.apps:
            print(f"no app '{i}'. ids: {', '.join(sorted(m.apps))}")
            return 1
        print("\n".join(_report_app(m.apps[i], r.apps[i], True)))
        return 0

    feats = sum(len(s.features) for s in r.apps.values())
    print(f"SYSTEM MAP  {m.root.replace(HOME, '~')}")
    print(f"{len(m.apps)} apps · {feats} features · "
          f"{sum(s.needs_review for s in r.apps.values())} need review · "
          f"{sum(1 for s in r.apps.values() if s.changed_since_review)} apps changed since review · "
          f"{sum(1 for s in r.apps.values() if s.down)} down · {len(r.unmapped)} unmapped · "
          f"{len(m.workflows)} workflows · built in {r.taken * 1000:.0f} ms")
    for p, e in m.problems:
        print(f"! {p}: {e}")
    for kind in KINDS + tuple(sorted({a.kind for a in m.apps.values()} - set(KINDS))):
        group = [a for a in m.apps.values() if a.kind == kind]
        if not group:
            continue
        print(f"\n── {kind.upper()} " + "─" * 60)
        for a in sorted(group, key=lambda a: a.name.lower()):
            print("\n".join(_report_app(a, r.apps[a.id], False)))
    print("\n── WORKFLOWS " + "─" * 60)
    for w in m.workflows.values():
        print(f"{w.name}  [{w.kind}]  {len(leaves(w.steps))} steps")
        for s in walk(w.steps):
            pad = "   " * (len(s.path) - 1)
            problem = r.workflows[w.id].get(s.path) if not s.children else ""
            print(f"  {pad}{s.n}. {s.name}" + (f": {s.text}" if s.text else "")
                  + (f"  → {s.app}" if s.app else "") + (f"\n     {pad}! {problem}" if problem else ""))
    for i, bad in r.parts.items():
        for st in walk(m.apps[i].steps):
            if st.path in bad and not st.children:
                print(f"! {i} › {m.apps[i].steps[st.path[0] - 1].name} › {st.name}: {bad[st.path]}")
    print("\n── UNMAPPED (built, but no note claims it; silence one in map/_ignore.md) " + "─" * 8)
    for u in r.unmapped:
        print(f"  {u.kind:9} {u.key}   {u.detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
