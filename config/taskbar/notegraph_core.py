#!/usr/bin/env python3
"""Note graph data -- the Obsidian vault's notes and the links between them. No GTK, stdlib only.

Read-only: nothing here writes inside the vault. The dashboard's Note graph page draws what
``scan()`` returns; editing happens in Obsidian (``obsidian_uri()``).

Links are found the way Obsidian finds them, so the counts match its graph and backlinks:

* ``[[target]]``, ``[[target|alias]]``, ``[[target#heading]]``, ``[[target^block]]``, ``![[embed]]``
  and relative Markdown links to notes, ``[text](other.md)``. URLs and ``#anchor`` links are not links
  between notes.
* Nothing inside fenced code, inline code, ``<!-- -->`` or ``%% %%`` comments counts (CLAUDE.md shows
  ``[[desktop]]`` as an example in backticks; Obsidian ignores that, and so does this).
* A target resolves to, in order: the exact vault path (``.md`` optional), a path relative to the
  linking note's folder, then any note whose path ends with the target. Among several, the one
  nearest the linking note wins (longest shared folder), then the shortest path. Case-insensitive.
  A target that names an existing non-note file (an image) is fine but is not a node.

Signals (all derived, nothing stored):

* broken   a link whose target exists nowhere in the vault, with its line number
* orphans  notes no other note links to (CLAUDE.md files are entry points, so they don't count)
* recent   edited within N days (file mtime)
* stale    not edited for N days (file mtime)
* verified the newest date on a line that says "verified", shown, never used for staleness: one
           "(verified 2026-09-04)" on a single fact doesn't date the whole note. current-state.md's
           (``state_note()``) is the vault's one note-wide claim, so the page shows its age

``NOTEGRAPH_VAULT`` overrides the vault path; it exists for tests.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field
from datetime import date

try:                                    # optional: the all-pairs repulsion as array maths (~20x)
    import numpy as _np
except ImportError:                     # without it, the stdlib loop below does the same sums
    _np = None

ENTRY_NAMES = ("claude.md", "memory.md")  # read by Claude Code, never linked to: not orphans
STATE_NAME = "current-state.md"
SKIP_DIRS = (".obsidian", ".trash", ".git")
TOP_SKIP = ("lessons",)          # the vault's lessons/: private, shown only behind the Lessons
                                 # page's password (lessons_gate), never as graph notes (2026-12-22)
# A path prefix that is its own group (FOLDERS toggle, colour, layout area) instead of its
# top-level folder. Claude's plans are many, auto-named and unlinked, so they start hidden and
# are labelled by their first heading instead of the random filename. The System map's notes
# (one per app or workflow) get their own area beside the docs they link to.
GROUPS = (("claude/plans/", "claude · plans"), ("arch-linux/map/", "arch-linux · map"))
HIDDEN_BY_DEFAULT = frozenset({"claude · plans"})
TITLE_FROM_HEADING = frozenset({"claude · plans"})
TITLE_MAX = 40
HEADING = re.compile(r"^#\s+(.+?)\s*#*\s*$")
ANCHOR_R = 0.5                  # folder areas: each folder's pull point sits this far from the centre
DEFAULT_VAULT = os.path.expanduser("~/Obsidian/ObsidianMain")
OBSIDIAN_JSON = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                             "obsidian", "obsidian.json")

WIKI = re.compile(r"(!?)\[\[([^\[\]\n]+?)\]\]")
MDLINK = re.compile(r"(?<!!)\[[^\]\n]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
VERIFIED = re.compile(r"verified", re.I)
FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")


def vault_root() -> str:
    """The vault Obsidian has open (its own registry), else ~/Obsidian/ObsidianMain."""
    env = os.environ.get("NOTEGRAPH_VAULT")
    if env:
        return env
    try:
        with open(OBSIDIAN_JSON, encoding="utf-8") as fh:
            vaults = json.load(fh).get("vaults", {})
        for v in sorted(vaults.values(), key=lambda v: not v.get("open")):
            if os.path.isdir(v.get("path", "")):
                return v["path"]
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return DEFAULT_VAULT


@dataclass
class Note:
    path: str                              # vault-relative, with .md
    title: str                             # shown name: the file name without .md, as Obsidian labels
                                           # it; a plan's first heading; " · tag" on repeated names
    folder: str                            # group: top-level folder ("" at the vault root) or GROUPS
    mtime: float
    out: set = field(default_factory=set)  # paths this note links to (other notes only)
    inbound: set = field(default_factory=set)
    broken: list = field(default_factory=list)   # (target as written, line number)
    verified: date | None = None


@dataclass
class Graph:
    root: str
    notes: dict                            # path -> Note
    scanned: float = 0.0
    anchors: dict = field(default_factory=dict)   # folder -> (x, y) its notes are pulled towards

    @property
    def folders(self) -> list[str]:
        return sorted({n.folder for n in self.notes.values()}, key=lambda f: (f == "", f.lower()))

    @property
    def link_count(self) -> int:
        return sum(len(n.out) for n in self.notes.values())

    def broken(self) -> list[tuple[str, str, int]]:
        return [(p, t, line) for p, n in sorted(self.notes.items()) for t, line in n.broken]

    def orphans(self) -> list[str]:
        return sorted(p for p, n in self.notes.items()
                      if not (n.inbound - {p}) and os.path.basename(p).lower() not in ENTRY_NAMES)

    def recent(self, days: int, now: float | None = None) -> list[str]:
        cut = (now or time.time()) - days * 86400
        return sorted((p for p, n in self.notes.items() if n.mtime >= cut),
                      key=lambda p: -self.notes[p].mtime)

    def stale(self, days: int, now: float | None = None) -> list[str]:
        cut = (now or time.time()) - days * 86400
        return sorted((p for p, n in self.notes.items() if n.mtime < cut),
                      key=lambda p: self.notes[p].mtime)

    def state_note(self) -> str | None:
        """The note that states what is true now (current-state.md), if the vault has one."""
        hits = sorted(p for p in self.notes if os.path.basename(p).lower() == STATE_NAME)
        return min(hits, key=len) if hits else None

    def neighbours(self, path: str, depth: int = 1) -> set[str]:
        """The note and everything within ``depth`` links of it, either direction."""
        seen, edge = {path}, {path}
        for _ in range(depth):
            nxt = set()
            for p in edge:
                n = self.notes.get(p)
                if n:
                    nxt |= n.out | n.inbound
            edge = nxt - seen
            seen |= edge
        return seen & set(self.notes)

    def subgraph(self, paths) -> "Graph":
        """Only these notes and the links among them (the LOCAL view lays this out on its own)."""
        keep = set(paths) & set(self.notes)
        notes = {p: Note(n.path, n.title, n.folder, n.mtime, n.out & keep, n.inbound & keep,
                         list(n.broken), n.verified)
                 for p, n in self.notes.items() if p in keep}
        return Graph(self.root, notes, self.scanned, dict(self.anchors))

    def edges(self) -> list[tuple[str, str]]:
        """Each linked pair once, either direction (what the graph draws)."""
        pairs = set()
        for p, n in self.notes.items():
            for q in n.out:
                if q != p:
                    pairs.add((p, q) if p < q else (q, p))
        return sorted(pairs)


# --------------------------------------------------------------------------- #
# reading                                                                      #
# --------------------------------------------------------------------------- #
def _walk(root: str):
    """(relative path, absolute path, mtime) for every file, skipping hidden and Obsidian dirs.
    Symlinked folders are followed (a project's docs/ linked into the vault), each real folder
    once: the (device, inode) guard stops link loops and a target linked twice."""
    seen = set()
    top = True
    for dirpath, dirs, files in os.walk(root, followlinks=True):
        try:
            st = os.stat(dirpath)
        except OSError:
            dirs[:] = []
            continue
        if (st.st_dev, st.st_ino) in seen:
            dirs[:] = []
            continue
        seen.add((st.st_dev, st.st_ino))
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS
                         and not (top and d in TOP_SKIP))
        top = False                      # TOP_SKIP applies to the vault's own top level only
        for f in sorted(files):
            if f.startswith("."):
                continue
            full = os.path.join(dirpath, f)
            try:
                mtime = os.stat(full).st_mtime
            except OSError:
                continue
            yield os.path.relpath(full, root), full, mtime


def signature(root: str | None = None) -> tuple:
    """Cheap change detector: every note's path and mtime (stat only, nothing is read)."""
    root = root or vault_root()
    return tuple((rel, mtime) for rel, _full, mtime in _walk(root) if rel.lower().endswith(".md"))


def visible_lines(text: str):
    """(line number, line) with code and comments blanked, so links in them are not links."""
    fence = None
    comment = None                       # "<!--" or "%%" while inside a multi-line comment
    for i, line in enumerate(text.splitlines(), 1):
        if fence:
            m = FENCE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            continue
        m = FENCE.match(line)
        if m and not comment:
            fence = m.group(1)
            continue
        out = []
        rest = line
        while rest:
            if comment:
                end = rest.find("-->" if comment == "<!--" else "%%")
                if end < 0:
                    rest = ""
                    break
                rest = rest[end + (3 if comment == "<!--" else 2):]
                comment = None
                continue
            a, b = rest.find("<!--"), rest.find("%%")
            starts = [(x, tok) for x, tok in ((a, "<!--"), (b, "%%")) if x >= 0]
            if not starts:
                out.append(rest)
                break
            x, tok = min(starts)
            out.append(rest[:x])
            rest = rest[x + len(tok):]
            comment = tok
        yield i, INLINE_CODE.sub("", "".join(out))


def links_in(text: str) -> list[tuple[str, int]]:
    """Every link target in a note as written (heading, alias and extension stripped for wiki
    links; decoded for Markdown links), with its line number."""
    found = []
    for i, line in visible_lines(text):
        for m in WIKI.finditer(line):
            target = m.group(2).split("|", 1)[0].rstrip("\\")
            target = re.split(r"[#^]", target, maxsplit=1)[0].strip()
            if target:
                found.append((target, i))
        for m in MDLINK.finditer(line):
            href = m.group(1).strip("<>")
            if re.match(r"^[a-z][a-z0-9+.-]*:", href, re.I) or href.startswith("#"):
                continue
            href = urllib.parse.unquote(href.split("#", 1)[0])
            if href.lower().endswith(".md"):
                found.append((href, i))
    return found


def verified_date(text: str) -> date | None:
    best = None
    for line in text.splitlines():
        if VERIFIED.search(line):
            for y, m, d in ISO_DATE.findall(line):
                try:
                    day = date(int(y), int(m), int(d))
                except ValueError:
                    continue
                best = day if best is None or day > best else best
    return best


class _Resolver:
    def __init__(self, notes: list[str], files: list[str]):
        self.notes = {p[:-3].lower(): p for p in notes}          # "a/b" -> "a/b.md"
        self.files = {f.lower() for f in files}
        self._by_tail: dict[str, list[str]] = {}
        for key, p in self.notes.items():
            parts = key.split("/")
            for k in range(len(parts)):
                self._by_tail.setdefault("/".join(parts[k:]), []).append(p)

    def resolve(self, target: str, source: str) -> tuple[str | None, bool]:
        """(note path or None, exists). exists is True for a note or an existing attachment."""
        t = target.replace("\\", "/").strip().lstrip("/")
        low = t.lower()
        stem = low[:-3] if low.endswith(".md") else low
        has_ext = bool(os.path.splitext(low)[1]) and not low.endswith(".md")
        src_dir = os.path.dirname(source).lower()
        if not has_ext:
            if stem in self.notes:
                return self.notes[stem], True
            rel = os.path.normpath(os.path.join(src_dir, stem)).replace("\\", "/")
            if rel in self.notes:
                return self.notes[rel], True
            cands = self._by_tail.get(stem, [])
            if cands:
                return min(cands, key=lambda p: (-_shared(p.lower(), src_dir), len(p), p)), True
            return None, False
        # an attachment: anywhere in the vault with that name or path tail
        rel = os.path.normpath(os.path.join(src_dir, low)).replace("\\", "/")
        ok = low in self.files or rel in self.files or any(
            f == low or f.endswith("/" + low) for f in self.files)
        return None, ok


def _shared(path: str, folder: str) -> int:
    a, b = os.path.dirname(path).split("/"), folder.split("/") if folder else []
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _group(rel: str) -> str:
    """The note's group: a GROUPS prefix if one matches, else its top-level folder."""
    for prefix, name in GROUPS:
        if rel.startswith(prefix):
            return name
    return rel.split(os.sep, 1)[0] if os.sep in rel else ""


def heading(text: str) -> str | None:
    """The first ``# `` heading outside code and comments, as plain text cut to TITLE_MAX.
    visible_lines() finds it (fenced code skipped); the text comes from the raw line, because
    visible_lines() blanks inline code, which a heading's words often are."""
    raw = text.splitlines()
    for i, line in visible_lines(text):
        m = HEADING.match(line) and HEADING.match(raw[i - 1])
        if m:
            t = re.sub(r"\*\*|__|`", "", m.group(1)).strip()
            if t:
                return t if len(t) <= TITLE_MAX else t[:TITLE_MAX - 1].rstrip() + "…"
    return None


def _tag_repeats(notes: dict) -> None:
    """Notes whose names repeat (CLAUDE ×3, MEMORY ×2) get " · <tag>": the first folder in their
    paths that tells them apart (shelms / eventhub, arch-linux / home)."""
    by: dict[str, list] = {}
    for n in notes.values():
        by.setdefault(n.title.casefold(), []).append(n)
    for group in by.values():
        if len(group) < 2:
            continue
        parts = [n.path.split(os.sep)[:-1] for n in group]
        i = 0
        while all(len(p) > i for p in parts) and len({p[i] for p in parts}) == 1:
            i += 1
        if all(len(p) <= i for p in parts):
            continue                     # same folder: no folder tells them apart, so no tag
        for n, p in zip(group, parts):
            n.title = f"{n.title} · {p[i] if len(p) > i else 'vault'}"


def _anchors(folders) -> dict:
    """Each folder's pull point, evenly round a circle in sorted order (stable while a folder is
    hidden: it is computed from every folder). Vault-root notes, or a single folder: the centre."""
    folders = set(folders)                         # may be a generator: read it once
    named = sorted((f for f in folders if f), key=str.lower)
    if len(named) < 2:
        return {f: (0.0, 0.0) for f in folders}
    out = {"": (0.0, 0.0)}
    for i, f in enumerate(named):
        a = 2 * math.pi * i / len(named) - math.pi / 2
        out[f] = (ANCHOR_R * math.cos(a), ANCHOR_R * math.sin(a))
    return out


def scan(root: str | None = None) -> Graph:
    root = root or vault_root()
    files = list(_walk(root))
    note_files = [(rel, full, mt) for rel, full, mt in files if rel.lower().endswith(".md")]
    res = _Resolver([rel for rel, *_ in note_files], [rel for rel, *_ in files])
    notes: dict[str, Note] = {}
    texts = {}
    for rel, full, mtime in note_files:
        try:
            with open(full, encoding="utf-8", errors="replace") as fh:
                texts[rel] = fh.read()
        except OSError:
            texts[rel] = ""
        group = _group(rel)
        title = (heading(texts[rel]) if group in TITLE_FROM_HEADING else None) \
            or os.path.basename(rel)[:-3]
        notes[rel] = Note(rel, title, group, mtime)
    _tag_repeats(notes)
    for rel, text in texts.items():
        n = notes[rel]
        n.verified = verified_date(text)
        for target, line in links_in(text):
            dest, ok = res.resolve(target, rel)
            if dest:
                if dest != rel:
                    n.out.add(dest)
                    notes[dest].inbound.add(rel)
            elif not ok:
                n.broken.append((target, line))
    return Graph(root, notes, time.time(), _anchors(n.folder for n in notes.values()))


def preview(root: str, path: str, lines: int = 40) -> str:
    """The start of a note as plain text, front matter left out."""
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as fh:
            text = fh.read(64 * 1024)
    except OSError:
        return ""
    body = text.splitlines()
    if body and body[0].strip() == "---":
        for i in range(1, min(len(body), 60)):
            if body[i].strip() in ("---", "..."):
                body = body[i + 1:]
                break
    while body and not body[0].strip():
        body.pop(0)
    return "\n".join(body[:lines])


def obsidian_uri(root: str, path: str) -> str:
    """obsidian://open by absolute path: works whatever the vault is called."""
    return "obsidian://open?path=" + urllib.parse.quote(os.path.join(root, path), safe="")


# --------------------------------------------------------------------------- #
# modules: the boxes of the BOARD layout (noteboard.py)                        #
# --------------------------------------------------------------------------- #
ROOT_MODULE = "(vault root)"


def module_of(note: Note) -> str:
    """The note's module on the BOARD: its GROUPS name if it has one (``arch-linux · map``), else
    the first two levels of its path (``arch-linux/docs``, ``claude/memory``). A file at a
    folder's top level belongs to the folder itself (``arch-linux``), one at the vault root to
    ROOT_MODULE."""
    if any(name == note.folder for _prefix, name in GROUPS):
        return note.folder
    parts = note.path.split("/")
    if len(parts) == 1:
        return ROOT_MODULE
    if len(parts) == 2:
        return parts[0]
    return parts[0] + "/" + parts[1]


def module_folder(module: str) -> str:
    """The top-level folder a module sits in: its column on the BOARD."""
    for prefix, name in GROUPS:
        if module == name:
            return prefix.split("/")[0]
    return "" if module == ROOT_MODULE else module.split("/")[0]


def modules(graph: Graph, paths) -> dict[str, list[str]]:
    """{module: [its notes among ``paths``, sorted]}."""
    out: dict[str, list[str]] = {}
    for p in sorted(paths):
        out.setdefault(module_of(graph.notes[p]), []).append(p)
    return out


def module_links(graph: Graph, paths) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """{(from module, to module): [(note, the note it links to)]}: the links that cross from one
    module to another, among ``paths`` only (hidden folders are left out)."""
    shown = set(paths)
    mod = {p: module_of(graph.notes[p]) for p in shown}
    out: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for a in sorted(shown):
        for b in sorted(graph.notes[a].out & shown):
            if mod[a] != mod[b]:
                out.setdefault((mod[a], mod[b]), []).append((a, b))
    return out


# --------------------------------------------------------------------------- #
# layout                                                                       #
# --------------------------------------------------------------------------- #
def _seed(path: str) -> tuple[float, float]:
    h = zlib.crc32(path.encode())
    return ((h & 0xFFFF) / 0xFFFF - 0.5, ((h >> 16) & 0xFFFF) / 0xFFFF - 0.5)


GRAVITY = 1.5
# Above this many notes the page stops simulating live (see layout). The all-pairs repulsion is
# O(n^2): in pure Python a step cost 9.5 ms at 200 notes, so the limit was 150; with numpy it is
# about 1.5 ms at 200 and 5 ms at 300-400 (8 at 500), so the vault (206 visible on 2026-12-12)
# floats again, with room to grow.
LIVE_MAX = 350 if _np is not None else 150
NAMES_MAX = 150                 # above this many notes shown, names start off (still a toggle)
NP_MIN = 24                     # below this the loop is as quick as building the arrays


def _model(graph: Graph, paths: list[str]):
    """The force model's fixed parts for these notes: k, k^2, per-note repulsion weight, and each
    link (i, j, pull damping). Shared by layout() and Sim, so both settle on the same picture."""
    n = len(paths)
    k = 1.0 / math.sqrt(max(n, 1))
    idx = {p: i for i, p in enumerate(paths)}
    edges = [(idx[a], idx[b]) for a, b in graph.edges() if a in idx and b in idx]
    deg = [0] * n
    for i, j in edges:
        deg[i] += 1
        deg[j] += 1
    weight = [math.sqrt(d + 1) for d in deg]
    pull = [(i, j, 1.0 / max(deg[i], deg[j])) for i, j in edges]
    anchor = [graph.anchors.get(graph.notes[p].folder, (0.0, 0.0)) for p in paths]
    return k, k * k, weight, pull, anchor


# (the weight list the arrays were built for, the arrays). Replaced as ONE tuple and read once
# per call: a rescan's layout() in the worker thread and the live Sim on the main thread both use
# it, and a two-slot list could hand one of them the other's arrays between the check and the read.
_NP_CACHE: tuple = (None, None)


def _forces_np(pos: list, k: float, kk: float, weight: list, pull: list,
               anchor: list) -> tuple[list, list]:
    """_forces with numpy: the same sums, as array maths. The model's fixed parts (weights, links,
    anchors) become arrays once per model (a Sim keeps the same lists for its life)."""
    global _NP_CACHE
    key, arrays = _NP_CACHE
    if key is not weight:
        w = _np.asarray(weight, dtype=float)
        arrays = (_np.outer(w, w) * kk, _np.asarray([e[0] for e in pull], dtype=int),
                  _np.asarray([e[1] for e in pull], dtype=int),
                  _np.asarray([e[2] for e in pull], dtype=float), _np.asarray(anchor, dtype=float))
        _NP_CACHE = (weight, arrays)
    ww, pi, pj, pd, anc = arrays
    p = _np.asarray(pos, dtype=float)
    d = p[:, None, :] - p[None, :, :]                       # (n, n, 2): pos[i] - pos[j]
    d2 = _np.einsum("ijk,ijk->ij", d, d)
    d2[d2 == 0] = 1e-6
    f = ww / d2
    _np.fill_diagonal(f, 0.0)
    g = _np.einsum("ij,ijk->ik", f, d)                      # repulsion: sum over j
    if len(pi):
        e = p[pi] - p[pj]
        dist = _np.hypot(e[:, 0], e[:, 1])
        dist[dist == 0] = 1e-6
        fe = e * (dist / k * pd)[:, None]
        _np.subtract.at(g, pi, fe)
        _np.add.at(g, pj, fe)
    g -= (p - anc) * GRAVITY
    return g[:, 0].tolist(), g[:, 1].tolist()


def _forces(pos: list, k: float, kk: float, weight: list, pull: list,
            anchor: list) -> tuple[list, list]:
    """Net force on each note: repulsion k^2*sqrt(deg+1)*sqrt(deg+1)/d between every pair, a link's
    pull d^2/k divided by the busier end's degree, and gravity to its folder's anchor (the centre
    when there is one folder), which keeps folders in their own areas."""
    if _np is not None and len(pos) >= NP_MIN:
        return _forces_np(pos, k, kk, weight, pull, anchor)
    n = len(pos)
    dx = [0.0] * n
    dy = [0.0] * n
    for i in range(n):
        xi, yi = pos[i]
        wi = weight[i]
        for j in range(i + 1, n):
            ex, ey = xi - pos[j][0], yi - pos[j][1]
            d2 = ex * ex + ey * ey or 1e-6
            f = kk * wi * weight[j] / d2          # repulsion k^2/d, along (ex, ey)/d
            dx[i] += ex * f
            dy[i] += ey * f
            dx[j] -= ex * f
            dy[j] -= ey * f
    for i, j, damp in pull:
        ex, ey = pos[i][0] - pos[j][0], pos[i][1] - pos[j][1]
        d = math.hypot(ex, ey) or 1e-6
        f = d / k * damp                          # attraction d^2/k, along (ex, ey)/d
        dx[i] -= ex * f
        dy[i] -= ey * f
        dx[j] += ex * f
        dy[j] += ey * f
    for i in range(n):
        dx[i] -= (pos[i][0] - anchor[i][0]) * GRAVITY
        dy[i] -= (pos[i][1] - anchor[i][1]) * GRAVITY
    return dx, dy


def _start(graph: Graph, paths: list[str], prev: dict, spread: float = 1.0) -> list:
    """Starting places: where a note was, else beside a placed neighbour, else its seeded spot."""
    k = 1.0 / math.sqrt(max(len(paths), 1))
    pos = []
    for p in paths:
        if p in prev:
            pos.append(list(prev[p]))
            continue
        n = graph.notes[p]
        near = next((prev[q] for q in sorted(n.out | n.inbound) if q in prev), None)
        sx, sy = _seed(p)
        pos.append([near[0] + sx * k, near[1] + sy * k] if near else [sx * spread, sy * spread])
    return pos


def layout(graph: Graph, prev: dict | None = None, iterations: int | None = None) -> dict:
    """Force-directed positions (Fruchterman-Reingold with a pull to the centre), in free units
    around (0, 0): the view fits them to its size. Deterministic. With ``prev``, known notes start
    where they were and the run is short and cool, so an edit nudges the picture instead of
    reshuffling it; a new note starts beside a neighbour. Used with animations off, and for the
    frame a bloom is expected to fill; with animations on, Sim moves the nodes live.

    Two changes from the textbook version, because a hub (current-state: 35 links) pulled its
    whole cluster into a knot: a link's pull is divided by the busier end's degree, and repulsion
    grows with sqrt(degree + 1). Measured on the vault: median spacing in the arch-linux cluster
    36 -> 96 px at 1300 x 900, with the three folders as separate regions."""
    paths = sorted(graph.notes)
    n = len(paths)
    if not n:
        return {}
    prev = prev or {}
    k, kk, weight, pull, anchor = _model(graph, paths)
    pos = _start(graph, paths, prev)
    warm = sum(p in prev for p in paths) > n // 2
    steps = iterations or (40 if warm else 160)
    # Each step is O(n^2): measured 0.4 s at 100 notes, 1.6 at 200, 6.5 at 400, 25 at 800 for 160
    # steps. Past LIVE_MAX the steps shrink with (LIVE_MAX/n)^2, so the worker thread stays near a
    # second; the picture is rougher but the page stays responsive.
    if n > LIVE_MAX:
        steps = max(15 if warm else 30, int(steps * (LIVE_MAX / n) ** 2))
    temp = (0.02 if warm else 0.12)
    for step in range(steps):
        gx, gy = _forces(pos, k, kk, weight, pull, anchor)
        t = temp * (1 - step / steps) + 1e-4
        for i in range(n):
            d = math.hypot(gx[i], gy[i])
            if d:
                s = min(d, t) / d
                pos[i][0] += gx[i] * s
                pos[i][1] += gy[i] * s
    return {p: (pos[i][0], pos[i][1]) for i, p in enumerate(paths)}


class Sim:
    """The same forces as layout(), moved a frame at a time: what makes the graph move like
    Obsidian's. Velocity integration with friction, scaled by ``alpha``, which cools towards
    ``alpha_target`` (0 at rest), as d3-force does. Once ``settled`` nothing needs to run: the
    view stops its frame callback and the page costs nothing again.

    A dragged note is pinned (``pin``): it stays under the pointer while the rest reacts, and
    ``alpha_target`` stays warm until it is let go."""

    FRICTION = 0.4              # share of velocity lost each step
    COOL = 0.02                 # alpha moves this share of the way to its target each step (a
                                # bloom lasts ~260 steps, 4.4 s at 60 fps; 0.03 stopped short of balance)
    REST = 0.005                # alpha below this (and no motion) = settled
    STEP = 0.4                  # force -> velocity per step (tuned: spacing matches layout())
    VMAX = 0.05                 # top speed per step, in layout units: no explosive starts

    def __init__(self, graph: Graph, start: dict | None = None, alpha: float = 1.0,
                 spread: float = 1.0):
        self.graph = graph
        self.paths = sorted(graph.notes)
        self.k, self.kk, self.weight, self.pull, self.anchor = _model(graph, self.paths)
        self.pos = _start(graph, self.paths, start or {}, spread)
        self.vel = [[0.0, 0.0] for _ in self.paths]
        self.index = {p: i for i, p in enumerate(self.paths)}
        self.pinned: dict[int, tuple[float, float]] = {}
        self.alpha, self.alpha_target = alpha, 0.0
        self.steps = 0

    @property
    def settled(self) -> bool:
        return (self.alpha < self.REST and self.alpha_target < self.REST and not self.pinned)

    def reheat(self, alpha: float) -> None:
        self.alpha = max(self.alpha, alpha)

    def pin(self, path: str, xy: tuple[float, float]) -> None:
        i = self.index.get(path)
        if i is not None:
            self.pinned[i] = xy
            self.pos[i] = list(xy)
            self.vel[i] = [0.0, 0.0]

    def unpin(self, path: str) -> None:
        self.pinned.pop(self.index.get(path), None)

    def step(self) -> None:
        if not self.paths:
            self.alpha = 0.0
            return
        gx, gy = _forces(self.pos, self.k, self.kk, self.weight, self.pull, self.anchor)
        a = self.alpha * self.STEP
        keep = 1 - self.FRICTION
        vmax = self.VMAX
        for i, (v, p) in enumerate(zip(self.vel, self.pos)):
            if i in self.pinned:
                p[0], p[1] = self.pinned[i]
                continue
            vx, vy = (v[0] + gx[i] * a) * keep, (v[1] + gy[i] * a) * keep
            sp = math.hypot(vx, vy)
            if sp > vmax:
                vx, vy = vx * vmax / sp, vy * vmax / sp
            v[0], v[1] = vx, vy
            p[0] += vx
            p[1] += vy
        self.alpha += (self.alpha_target - self.alpha) * self.COOL
        self.steps += 1

    def run(self, limit: int = 300) -> None:
        """Finish settling at once (the page was left mid-motion: nothing should run unseen)."""
        for _ in range(limit):
            if self.settled:
                break
            self.step()

    def positions(self) -> dict:
        return {p: (self.pos[i][0], self.pos[i][1]) for i, p in enumerate(self.paths)}


if __name__ == "__main__":                     # a quick report: python3 notegraph_core.py
    t0 = time.perf_counter()
    g = scan()
    t1 = time.perf_counter()
    pos = layout(g)
    t2 = time.perf_counter()
    print(f"{g.root}: {len(g.notes)} notes, {g.link_count} links, {len(g.edges())} pairs "
          f"(scan {1000 * (t1 - t0):.1f} ms, layout {1000 * (t2 - t1):.1f} ms)")
    for p, t, line in g.broken():
        print(f"  broken  {p}:{line}  [[{t}]]")
    for p in g.orphans():
        print(f"  orphan  {p}")
    for p in g.recent(3):
        print(f"  recent  {p}")
    for p in g.stale(60):
        print(f"  stale   {p}")
