#!/usr/bin/env python3
"""Lessons: the user's own lessons, quotes and reminders, kept as Markdown in the vault.

    <vault>/lessons/
        inbox.md                one-line captures (SUPER+SHIFT+N), filed later with Claude
        README.md / TRIAGE.md   format reference / Claude's triage + review prompt
        <branch>/[<group>/]<slug>.md   one lesson per file

A lesson file: YAML-ish frontmatter (id, title, branch, related: [], focus: true|false,
source, added) and a body: the points as "- " bullets, then optionally a "## Details"
heading and free text (long notes, pasted passages). Only the points reach the public
surfaces; the details show only on the Lessons page. Only the frontmatter keys above are
read; the parser is a tiny subset on purpose (no PyYAML, and fast enough for the lock screen).

The vault holds only what the user wrote: lesson files are written only by the user's own
form (lessons_form: SUPER+SHIFT+N or the Lessons page's ADD / EDIT, 2026-12-23) via
write_lesson(), and moved to lessons/.trash/ by trash_lesson(), never deleted. "Seen" dates
are not written into the vault: they live in this module's own store,
$XDG_DATA_HOME/taskbar/lessons-seen.json = {lesson_id: "YYYY-MM-DD"}.
Being shown does not count as seen; only Mark seen does.

Surfaces:
    Overview's slideshow        rotation(): every lesson once per round, shuffled, focus
                                lessons first
    lock screen / notifications quote.sh -> `lessons_core.py pick --random --min 5`:
                                weighted random (focus x3, longer unseen weighs more)

CLI (pick always exits 0 and prints one line, maybe empty; quote.sh relies on it):
    lessons_core.py pick [--random] [--markup] [--min N]
    lessons_core.py capture "text"      append a line to inbox.md (the form's "Not sure"
                                        adds the points and details as indented lines)
    lessons_core.py seen <id>           mark a lesson seen today
    lessons_core.py inbox               number of lines waiting in inbox.md
    lessons_core.py list                every lesson: id, branch, focus, days unseen

Overrides for tests (set them explicitly; XDG_DATA_HOME is already the real data dir):
    LESSONS_DIR    the lessons folder   (default <vault>/lessons)
    LESSONS_SEEN   the seen store       (default $XDG_DATA_HOME/taskbar/lessons-seen.json)
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

HOME = Path.home()
DEFAULT_VAULT = HOME / "Obsidian" / "ObsidianMain"
OBSIDIAN_JSON = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "obsidian" / "obsidian.json"

BRANCHES = ("money", "health", "mindset", "work", "relationships")
TOP_FILES = frozenset({"inbox.md", "readme.md", "triage.md"})
SURFACE_MAX = 110            # characters on the lock screen / in a notification
FOCUS_WEIGHT = 3.0
NEVER_SEEN_DAYS = 60         # how stale a never-seen lesson counts as, for weighting

BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")
TOP_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")     # at column 0: a point
DETAILS = re.compile(r"^##\s+details\s*#*\s*$", re.IGNORECASE)
TRASH = ".trash"
WIKI = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
MDLINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
EMPH = re.compile(r"(\*\*|__|\*|_|`)(.+?)\1")


# --------------------------------------------------------------------------- #
# where things are                                                             #
# --------------------------------------------------------------------------- #
def vault_root() -> Path:
    """The vault Obsidian has open (its registry), else ~/Obsidian/ObsidianMain.
    Same rule as notegraph_core.vault_root(), without importing it (numpy: ~140 ms)."""
    try:
        vaults = json.loads(OBSIDIAN_JSON.read_text(encoding="utf-8")).get("vaults", {})
        for v in sorted(vaults.values(), key=lambda v: not v.get("open")):
            if os.path.isdir(v.get("path", "")):
                return Path(v["path"])
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return DEFAULT_VAULT


DASHBOARD_JSON = Path(__file__).resolve().parent / "dashboard.json"
# Branches whose lessons may show outside the dashboard's private Lessons page (Overview's line,
# the lock screen, notifications). Settings › Dashboard › Lessons writes lessons_show_<branch>
# into dashboard.json; read here directly (quote.sh runs this with python -I: no imports from
# the taskbar folder). Relationships is off unless switched on (the user, 2026-12-22).
SURFACE_DEFAULTS = {b: b != "relationships" for b in BRANCHES}


def surfaced_branches() -> set[str]:
    path = Path(os.environ.get("DASHBOARD_CONFIG") or DASHBOARD_JSON)
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    return {b for b, on in SURFACE_DEFAULTS.items() if _on(cfg.get(f"lessons_show_{b}"), on)}


def _on(v, default: bool) -> bool:
    """A switch as Settings writes it: true/false, or the strings "true"/"false" (controlpanel
    stores switches as text), like dashboard_config._bool; anything else = the default."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
    return default


def surfaced(lessons: list) -> list:
    """The lessons allowed on the public surfaces. A lesson is hidden when its branch OR its
    branch folder is switched off, so a frontmatter typo (`branch: relationship`) in
    relationships/ stays private. A branch not in BRANCHES, in no known folder, is shown."""
    shown = surfaced_branches()
    hidden = set(SURFACE_DEFAULTS) - shown
    return [l for l in lessons if l.branch not in hidden and l.folder not in hidden]


def lessons_dir() -> Path:
    env = os.environ.get("LESSONS_DIR")
    return Path(env) if env else vault_root() / "lessons"


def seen_store() -> Path:
    env = os.environ.get("LESSONS_SEEN")
    if env:
        return Path(env)
    data = os.environ.get("XDG_DATA_HOME") or str(HOME / ".local/share")
    return Path(data) / "taskbar" / "lessons-seen.json"


def inbox_path() -> Path:
    return lessons_dir() / "inbox.md"


# --------------------------------------------------------------------------- #
# reading lessons                                                              #
# --------------------------------------------------------------------------- #
@dataclass
class Lesson:
    id: str
    title: str
    branch: str
    path: Path                     # absolute
    group: str = ""
    focus: bool = False
    related: list[str] = field(default_factory=list)
    source: str = ""
    bullets: list[str] = field(default_factory=list)
    seen: date | None = None
    folder: str = ""               # the top folder under lessons/ (the branch by location)
    details: str = ""              # the text under "## Details" (Lessons page only)

    def unseen_days(self, today: date | None = None) -> int | None:
        if self.seen is None:
            return None
        return max(0, ((today or date.today()) - self.seen).days)

    def line(self) -> str:
        """One plain line for a surface: title — first bullet."""
        first = plain(self.bullets[0]) if self.bullets else ""
        title = plain(self.title)
        if first and first.lower() != title.lower():
            return f"{title} — {first}"
        return title


def plain(text: str) -> str:
    """Markdown inline -> plain text (links, emphasis, a leading quote mark)."""
    text = WIKI.sub(lambda m: m.group(2) or m.group(1).split("#")[0].split("/")[-1], text)
    text = MDLINK.sub(r"\1", text)
    text = EMPH.sub(r"\2", text)
    return text.lstrip("> ").strip()


def _scalar(v: str):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")              # YAML single quotes: '' is a quote
    if len(v) >= 2 and v[0] == v[-1] == '"':
        return v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    low = v.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off", ""):
        return False if low else ""
    return v


def frontmatter(text: str) -> tuple[dict, str]:
    """(keys, body). Subset: `key: value`, `key: [a, b]`, and `key:` + `- item` lines."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), None)
    if end is None:
        return {}, text
    meta: dict = {}
    key = None
    for raw in lines[1:end]:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", raw)
        if m and not raw[0].isspace():
            key, val = m.group(1).lower(), m.group(2).strip()
            if val.startswith("[") and val.endswith("]"):
                meta[key] = [str(_scalar(x)) for x in val[1:-1].split(",") if x.strip()]
            elif val == "":
                meta[key] = []           # may be filled by "- item" lines below
            else:
                meta[key] = _scalar(val)
        elif key and raw.lstrip().startswith("- ") and isinstance(meta.get(key), list):
            meta[key].append(str(_scalar(raw.lstrip()[2:])))
    return meta, "\n".join(lines[end + 1:])


def split_details(body: str) -> tuple[str, str]:
    """(the part with the points, the text under "## Details" or "")."""
    lines = body.split("\n")
    fence = False
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith(("```", "~~~")):
            fence = not fence
        elif not fence and DETAILS.match(ln.strip()):
            return "\n".join(lines[:i]), "\n".join(lines[i + 1:]).strip("\n")
    return body, ""


def _bullets(body: str) -> list[str]:
    out, fence = [], False
    for ln in body.split("\n"):
        if ln.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence:
            continue
        m = BULLET.match(ln)
        if m and not re.match(r"^\[[ xX]\]\s", m.group(1)):
            out.append(m.group(1))
        elif m:                                          # "- [ ] item": keep the text
            out.append(m.group(1)[4:])
    return out


def _title_from(body: str, stem: str) -> str:
    for ln in body.split("\n"):
        m = re.match(r"^#\s+(.+?)\s*#*\s*$", ln)
        if m:
            return m.group(1)
    return stem.replace("-", " ").replace("_", " ").strip().capitalize()


def load_seen() -> dict[str, str]:
    try:
        data = json.loads(seen_store().read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_date(s: str) -> date | None:
    try:
        return date.fromisoformat(s[:10])
    except (TypeError, ValueError):
        return None


def scan(root: Path | None = None) -> list[Lesson]:
    """Every lesson file under the branch folders, sorted by branch then id."""
    root = Path(root) if root else lessons_dir()
    seen = load_seen()
    out: list[Lesson] = []
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "_")))
        rel_dir = Path(dirpath).relative_to(root)
        for fn in sorted(filenames):
            if not fn.endswith(".md"):
                continue
            if rel_dir == Path(".") and fn.lower() in TOP_FILES:
                continue
            path = Path(dirpath) / fn
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = frontmatter(text)
            body, details = split_details(body)
            parts = rel_dir.parts
            folder_branch = parts[0].lower() if parts else ""
            lid = str(meta.get("id") or (rel_dir / fn[:-3]).as_posix())
            related = meta.get("related")
            out.append(Lesson(
                id=lid,
                title=str(meta.get("title") or _title_from(body, fn[:-3])),
                branch=str(meta.get("branch") or folder_branch or "other").lower(),
                path=path,
                group=parts[1] if len(parts) > 1 else "",
                focus=meta.get("focus") is True,
                related=[str(r).lower() for r in related] if isinstance(related, list) else [],
                source=str(meta.get("source") or ""),
                bullets=_bullets(body),
                seen=_parse_date(seen.get(lid, "")),
                folder=folder_branch,
                details=details,
            ))
    order = {b: i for i, b in enumerate(BRANCHES)}
    out.sort(key=lambda l: (order.get(l.branch, len(order)), l.branch, l.id))
    return out


# --------------------------------------------------------------------------- #
# choosing one                                                                 #
# --------------------------------------------------------------------------- #
def today(lessons: list[Lesson], day: date | None = None) -> Lesson | None:
    """The lesson of the day (CLI `pick` without --random). Focus lessons take turns by date; with none, the
    longest unseen (never seen first). Ties resolve the same way all day."""
    if not lessons:
        return None
    day = day or date.today()
    focus = sorted((l for l in lessons if l.focus), key=lambda l: l.id)
    if focus:
        return focus[day.toordinal() % len(focus)]

    def staleness(l: Lesson):
        d = l.unseen_days(day)
        salt = zlib.crc32(f"{l.id}|{day.isoformat()}".encode())
        return (0 if d is None else 1, -(d or 0), salt)
    return min(lessons, key=staleness)


def rotation(lessons: list[Lesson], after: str | None = None,
             rng: random.Random | None = None) -> list[Lesson]:
    """One round of Overview's slideshow: every lesson once, shuffled, focus lessons first.
    ``after``: the id shown last; it doesn't open the new round (unless it is the only one)."""
    order = list(lessons)
    (rng or random).shuffle(order)
    order.sort(key=lambda l: not l.focus)              # stable: shuffled within each half
    if len(order) > 1 and order[0].id == after:
        order[0], order[1] = order[1], order[0]
    return order


def weight(l: Lesson, day: date | None = None) -> float:
    d = l.unseen_days(day)
    w = 1.0 + (NEVER_SEEN_DAYS if d is None else min(d, NEVER_SEEN_DAYS)) / 15.0
    return w * (FOCUS_WEIGHT if l.focus else 1.0)


def pick_random(lessons: list[Lesson], rng: random.Random | None = None) -> Lesson | None:
    if not lessons:
        return None
    rng = rng or random.Random()
    return rng.choices(lessons, weights=[weight(l) for l in lessons], k=1)[0]


def surface_text(l: Lesson, markup: bool = False, limit: int = SURFACE_MAX) -> str:
    s = " ".join(l.line().split())                 # one line, no stray whitespace
    if len(s) > limit:
        s = s[:limit - 1].rstrip() + "…"
    if markup:
        s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return s


# --------------------------------------------------------------------------- #
# writing: the inbox and the own seen store                        #
# --------------------------------------------------------------------------- #
INBOX_HEADER = ("# Lessons inbox\n\n"
                "Lessons saved as NOT SURE (SUPER+SHIFT+N), with their points and details as "
                "indented lines.\nFile them from the dashboard's Lessons page (INBOX › Accept), "
                "or ask Claude Code: see [[lessons/TRIAGE|TRIAGE]].\n\n")


def _time12(now: datetime) -> str:
    return now.strftime("%-I:%M %p")


def capture(text: str, now: datetime | None = None, points: list[str] | None = None,
            details: str = "") -> str:
    """Append one item to inbox.md (created with a header if missing). Returns its first line.
    Points become indented "- " lines under it, details indented "> " lines, so a "Not sure"
    lesson from the form keeps everything until it is filed (inbox_items reads them back)."""
    text = " ".join(text.split())
    if not text:
        raise ValueError("empty lesson")
    now = now or datetime.now()
    line = f"- {now.date().isoformat()} {_time12(now)} · {text}\n"
    sub = "".join(f"    - {_one_line(p)}\n" for p in (points or []) if _one_line(p))
    for d in (details or "").replace("\r\n", "\n").strip("\n").split("\n") if details.strip() else []:
        sub += f"    > {d.rstrip()}\n" if d.strip() else "    >\n"
    path = inbox_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    with open(path, "a", encoding="utf-8") as fh:
        if not existing:
            fh.write(INBOX_HEADER)
        elif not existing.endswith("\n"):
            fh.write("\n")
        fh.write(line + sub)
    return line.rstrip("\n")


@dataclass
class InboxItem:
    stamp: str                     # "2026-12-23 12:16 AM", or "" for a hand-written line
    text: str
    points: list[str]
    details: str
    raw: list[str]                 # its lines exactly as in the file (for remove_inbox_item)


def inbox_items() -> list[InboxItem]:
    try:
        lines = inbox_path().read_text(encoding="utf-8").split("\n")
    except OSError:
        return []
    items: list[InboxItem] = []
    cur = None
    for ln in lines:
        m = TOP_BULLET.match(ln)
        if m:
            head = m.group(1)
            stamp, text = "", head
            sm = re.match(r"^(\d{4}-\d{2}-\d{2}(?: \d{1,2}:\d{2} ?[AP]M)?) · (.*)$", head)
            if sm:
                stamp, text = sm.group(1), sm.group(2)
            cur = InboxItem(stamp, text, [], "", [ln])
            items.append(cur)
        elif cur is not None and ln[:1].isspace() and ln.strip():
            cur.raw.append(ln)
            t = ln.strip()
            if t.startswith(">"):
                cur.details += (t[1:][1:] if t[1:2] == " " else t[1:]) + "\n"
            else:
                bm = BULLET.match(ln)
                cur.points.append(bm.group(1) if bm else t)
        else:
            cur = None
    for it in items:
        it.details = it.details.strip("\n")
    return items


def remove_inbox_item(item: InboxItem) -> bool:
    """Drop a filed item (its exact lines, first match). False if it is no longer there."""
    path = inbox_path()
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except OSError:
        return False
    n = len(item.raw)
    for i in range(len(lines) - n + 1):
        if lines[i:i + n] == item.raw:
            del lines[i:i + n]
            _atomic_write(path, "\n".join(lines))
            return True
    return False


def reject_inbox_item(item: InboxItem) -> bool:
    """Take an item out of the inbox without filing it. Its lines are appended to
    lessons/.trash/inbox-rejected.md first (never lost; scan and the Note graph skip .trash)."""
    keep = lessons_dir() / TRASH / "inbox-rejected.md"
    keep.parent.mkdir(parents=True, exist_ok=True)
    with open(keep, "a", encoding="utf-8") as fh:
        fh.write("\n".join(item.raw) + "\n")
    return remove_inbox_item(item)


def inbox_count() -> int:
    try:
        text = inbox_path().read_text(encoding="utf-8")
    except OSError:
        return 0
    return sum(1 for ln in text.split("\n") if TOP_BULLET.match(ln))


def mark_seen(lesson_id: str, day: date | None = None) -> None:
    store = seen_store()
    data = load_seen()
    data[lesson_id] = (day or date.today()).isoformat()
    store.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=store.parent, prefix=".lessons-seen.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, store)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# writing lesson files (the user's own form only: lessons_form, 2026-12-23)    #
# --------------------------------------------------------------------------- #
MANAGED = ("title", "branch", "focus", "source")     # keys the form owns; the rest are kept
SLUG_MAX = 60


def slugify(title: str) -> str:
    s = re.sub(r"[^\w]+", "-", plain(title).lower(), flags=re.UNICODE).strip("-_")
    return s[:SLUG_MAX].rstrip("-_") or "lesson"


def _quote(v: str) -> str:
    """A YAML single-quoted scalar (always valid, and _scalar reads it back)."""
    return "'" + v.replace("'", "''") + "'"


def _one_line(v: str) -> str:
    return " ".join((v or "").split())


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".lesson.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _free_path(folder: Path, slug: str, keep: Path | None = None) -> Path:
    path, n = folder / f"{slug}.md", 2
    while path.exists() and path != keep:
        path, n = folder / f"{slug}-{n}.md", n + 1
    return path


def _fm_blocks(text: str) -> tuple[list[tuple[str, list[str]]], str]:
    """Raw frontmatter as [(key, its lines)] (a key's "- item" lines stay with it), and the
    body. No frontmatter: ([], text)."""
    if not text.startswith("---"):
        return [], text
    lines = text.split("\n")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), None)
    if end is None:
        return [], text
    blocks: list[tuple[str, list[str]]] = []
    for raw in lines[1:end]:
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:", raw)
        if m and not raw[:1].isspace():
            blocks.append((m.group(1).lower(), [raw]))
        elif blocks:
            blocks[-1][1].append(raw)
        else:
            blocks.append(("", [raw]))
    return blocks, "\n".join(lines[end + 1:])


def edit_fields(path: Path) -> dict:
    """What the form shows for an existing file: branch, title, points, details, source,
    focus. Points are the same lines scan() shows (any "- " item, nested ones too, flattened:
    the form has no nesting). Lossless: other text before "## Details" (a paragraph, a
    quote, a "# Title" heading) is put at the top of details,
    so saving the form never drops anything the user wrote in Obsidian."""
    path = Path(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    meta, body = frontmatter(text)
    pre, details = split_details(body)
    title = str(meta.get("title") or "")
    points, extra, fence = [], [], False
    for ln in pre.split("\n"):
        if ln.lstrip().startswith(("```", "~~~")):
            fence = not fence
        m = None if fence else BULLET.match(ln)
        if m:
            points.append(m.group(1))
            continue
        hm = re.match(r"^#\s+(.+?)\s*#*\s*$", ln)
        if not fence and hm and not title:
            title = hm.group(1)                  # the old "# Title" form: becomes the title
            continue
        extra.append(ln)
    extra_text = "\n".join(extra).strip("\n")
    if extra_text:
        details = extra_text + ("\n\n" + details if details else "")
    try:
        rel = path.relative_to(lessons_dir()).parts
    except ValueError:
        rel = ()
    branch = str(meta.get("branch") or (rel[0] if len(rel) > 1 else "")).lower()
    return {"branch": branch, "title": title or path.stem.replace("-", " ").capitalize(),
            "points": points, "details": details, "source": str(meta.get("source") or ""),
            "focus": meta.get("focus") is True}


def write_lesson(branch: str, title: str, points: list[str], details: str = "",
                 source: str = "", focus: bool = False, path: Path | None = None,
                 today_: date | None = None) -> Path:
    """Create a lesson (path None) or rewrite one. Returns the file's path.

    New: lessons/<branch>/<slug>.md (slug from the title, -2, -3 … if taken), with
    id <branch>/<slug> so its seen date survives a later move or rename.
    Existing: keeps every frontmatter key the form does not own (id, related, added, any
    of the user's own) and the id; a branch change moves the file to the new branch's
    folder (the old file is removed only after the new one is written)."""
    branch = branch.lower()
    if branch not in BRANCHES:
        raise ValueError(f"unknown branch {branch!r}")
    title = _one_line(title)
    if not title:
        raise ValueError("a lesson needs a title")
    # only a list marker + space ("- x"), never the text's own "**bold**" / "+5%" / "-1"
    points = [re.sub(r"^[-*+]\s+", "", _one_line(p)) for p in points]
    points = [p for p in points if p]
    details = (details or "").replace("\r\n", "\n").strip("\n")
    source = _one_line(source)
    root = lessons_dir()

    blocks: list[tuple[str, list[str]]] = []
    old = Path(path) if path else None
    if old is not None:
        blocks, _body = _fm_blocks(old.read_text(encoding="utf-8", errors="replace"))
        try:
            rel = old.relative_to(root).parts
        except ValueError:
            raise ValueError(f"{old} is not inside {root}")
        same_branch = len(rel) > 1 and rel[0].lower() == branch
        target = old if same_branch else _free_path(root / branch, old.stem)
    else:
        target = _free_path(root / branch, slugify(title))
    if not any(k == "id" for k, _ in blocks):
        # the id scan() gave it so far (its old path), so a branch move keeps its seen date
        rel_id = (old or target).relative_to(root).with_suffix("").as_posix()
        blocks.insert(0, ("id", [f"id: {rel_id}"]))
    if old is None:
        blocks.append(("added", [f"added: {(today_ or date.today()).isoformat()}"]))

    values = {"title": f"title: {_quote(title)}", "branch": f"branch: {branch}",
              "focus": f"focus: {'true' if focus else 'false'}",
              "source": f"source: {_quote(source)}" if source else None}
    out_fm, done = [], set()
    for key, lines in blocks:
        if key in values:
            if values[key] is not None and key not in done:
                out_fm.append(values[key])
            done.add(key)
        else:
            out_fm.extend(lines)
    missing = [values[k] for k in MANAGED if k not in done and values[k] is not None]
    at = 1 if out_fm and out_fm[0].startswith("id:") else 0      # right after the id
    out_fm[at:at] = missing
    body = "\n".join(f"- {p}" for p in points)
    if details:
        body += ("\n\n" if body else "") + "## Details\n\n" + details
    text = "---\n" + "\n".join(out_fm) + "\n---\n" + (body + "\n" if body else "")
    _atomic_write(target, text)
    if old is not None and target != old:
        try:
            old.unlink()
        except OSError:
            pass
    return target


def find_title(branch: str, title: str, lessons: list[Lesson] | None = None) -> Lesson | None:
    """A lesson in ``branch`` with the same title (case and spacing ignored), if any."""
    want = _one_line(plain(title)).casefold()
    for l in lessons if lessons is not None else scan():
        if l.branch == branch.lower() and _one_line(plain(l.title)).casefold() == want:
            return l
    return None


def merge_into(l: Lesson, points: list[str], details: str = "", source: str = "") -> Path:
    """Add new points (ones it doesn't already have) and details below its own."""
    f = edit_fields(l.path)
    have = {_one_line(p).casefold() for p in f["points"]}
    pts = f["points"] + [p for p in points if _one_line(p) and _one_line(p).casefold() not in have]
    det = f["details"]
    if details.strip():
        det = (det + "\n\n" if det else "") + details.strip("\n")
    return write_lesson(f["branch"] or l.branch, f["title"], pts, det,
                        f["source"] or source, f["focus"], path=l.path)


def trash_lesson(path: Path) -> Path:
    """Move a lesson file to lessons/.trash/ (scan and the Note graph skip it). Never deletes."""
    path = Path(path)
    root = lessons_dir()
    rel = path.relative_to(root)
    if not rel.parts or rel.parts[0] == TRASH or rel.name.lower() in TOP_FILES:
        raise ValueError(f"not a lesson file: {path}")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = root / TRASH / f"{'-'.join(rel.with_suffix('').parts)}.{stamp}.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(path, dest)
    return dest


# --------------------------------------------------------------------------- #
# CLI                                                                          #
# --------------------------------------------------------------------------- #
def _cli_pick(args: list[str]) -> int:
    """Never fails: quote.sh (and hyprlock through it) needs exactly one line, exit 0."""
    try:
        minimum = 1
        if "--min" in args:
            i = args.index("--min")
            minimum = int(args[i + 1]) if i + 1 < len(args) else 1
        lessons = surfaced(scan())          # lock screen / notifications: public surfaces
        if len(lessons) < max(1, minimum):
            print("")
            return 0
        l = pick_random(lessons) if "--random" in args else today(lessons)
        print(surface_text(l, markup="--markup" in args) if l else "")
    except Exception:                                   # noqa: BLE001 - see docstring
        print("")
    return 0


def main(argv: list[str]) -> int:
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "pick":
        return _cli_pick(args)
    if cmd == "capture":
        try:
            print(capture(" ".join(args)))
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        return 0
    if cmd == "seen" and args:
        ids = {l.id for l in scan()}
        if args[0] not in ids:
            print(f"no lesson with id {args[0]!r}", file=sys.stderr)
            return 1
        mark_seen(args[0])
        return 0
    if cmd == "inbox":
        print(inbox_count())
        return 0
    if cmd == "list":
        for l in scan():
            d = l.unseen_days()
            print(f"{l.id}\t{l.branch}\t{'focus' if l.focus else '-'}\t"
                  f"{'never' if d is None else f'{d} d'}\t{l.title}")
        return 0
    print(__doc__.split("CLI", 1)[1].split("Overrides", 1)[0].strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
