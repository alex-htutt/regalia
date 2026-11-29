"""Quest project folders: where a quest's code lives in the vault, grouped by arc.

Layout (vault-relative):

    quests/<arc-slug>/README.md            arc index (regenerated while it stays generated)
    quests/<arc-slug>/NN-<quest-slug>/     one folder per arc quest, numbered in forge order
    quests/<course-slug>/<quest-slug>/     a quest outside any arc, grouped by course
    quests/standalone/<quest-slug>/        …or with no course

A quest's folder is chosen once and stored on the quest (``project.path``), so
renaming a quest or an arc never moves code. Later quests of an arc reuse the
folder their siblings already live in.

scaffold() writes a skeleton to start in right away. It never overwrites a file:

    QUEST.md                 the brief: deliverable, stages, checkpoints
    <stack template files>   copied from templates/stacks/<id>/files
    <stub files>             the plan's ``setup.files``, TODO comments only, no code
    .regalia/checks.json     the plan's checks plus the stack's (same shape as checks.js)
    .regalia/quest.json      the editor/bridge link, when the dashboard URL is known

The agent files (CLAUDE.md, .mcp.json, .claude/settings.json, the bridge) come
from Regalia Code on first open: the bridge script ships with the editor.
Pure filesystem functions over a vault root; app.py wires them to the stores.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path, PurePosixPath

AREA = "quests"
STANDALONE = "standalone"
ARC_INDEX = "README.md"
BRIEF = "QUEST.md"
_INDEX_TAG = "<!-- regalia:arc-index {aid} -->"
_INDEX_RE = re.compile(r"<!-- regalia:arc-index (a_[0-9a-f]{32}) -->")
_NUMBERED = re.compile(r"^(\d{2})-")
MAX_CHECKS = 6
_RESERVED = {".git", ".regalia", ".claude", ".vscode", "node_modules", ".venv"}
_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")

# Same table as setup.js COMMENT, so a stub reads the same whichever side wrote it.
_COMMENT = {
    "#": (".py", ".sh", ".rb", ".r", ".toml", ".yaml", ".yml", ".ps1", ".jl", ".pl"),
    "//": (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx",
           ".java", ".go", ".rs", ".cs", ".kt", ".swift", ".dart", ".scala"),
    "--": (".sql", ".hs", ".lua"),
    "%": (".m", ".tex"),
}


class ProjectError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def slug(text, limit: int = 48) -> str:
    """Lowercase kebab-case folder name ('' when nothing usable is left)."""
    out = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return out[:limit].strip("-")


FOLDER_NAME_LIMIT = 40


def folder_name(title) -> str:
    """A quest folder's name: the first part of a combined "A · B · C" title,
    slugged and capped at FOLDER_NAME_LIMIT, cut at a word boundary when it can be."""
    first = str(title or "").split("·")[0]
    name = slug(first, limit=200)
    if len(name) > FOLDER_NAME_LIMIT:
        cut = name[:FOLDER_NAME_LIMIT + 1]
        name = cut.rsplit("-", 1)[0] if "-" in cut else cut[:FOLDER_NAME_LIMIT]
    return name.strip("-")


def wants_project(q: dict) -> bool:
    """True when the plan has code in it: a real stack, stub files or checks."""
    setup = q.get("setup") or {}
    stack = setup.get("stack") or ""
    return bool((stack and stack != "none") or setup.get("files") or setup.get("checks"))


# ── Paths ────────────────────────────────────────────────────────────────────

def _root(vault_root) -> Path:
    return Path(vault_root).resolve()


def resolve(vault_root, rel: str) -> Path:
    """A stored project path → absolute folder, confined to <vault>/quests."""
    rel = str(rel or "").replace("\\", "/").strip("/")
    parts = rel.split("/")
    if len(parts) < 3 or parts[0] != AREA or any(not _PART.match(p) for p in parts):
        raise ProjectError("That isn't a quest project path.")
    root = _root(vault_root)
    area = (root / AREA).resolve()
    target = (root / Path(*parts)).resolve()
    if area not in target.parents:
        raise ProjectError("The project path resolves outside the vault's quests folder.")
    return target


def _rel(vault_root, path: Path) -> str:
    return path.resolve().relative_to(_root(vault_root)).as_posix()


def _arc_owner(group: Path) -> str:
    try:
        match = _INDEX_RE.search((group / ARC_INDEX).read_text(encoding="utf-8"))
    except OSError:
        return ""
    return match.group(1) if match else ""


def _unique(parent: Path, name: str) -> Path:
    target, n = parent / name, 2
    while target.exists():
        target, n = parent / f"{name}-{n}", n + 1
    return target


def arc_group(vault_root, arc: dict, sibling_paths=()) -> Path:
    """The arc's folder: where its other quests already are, else a new one
    named after the arc (suffixed with the id when another arc has the name)."""
    root = _root(vault_root)
    for rel in sibling_paths:
        try:
            return resolve(root, rel).parent
        except ProjectError:
            continue
    area = root / AREA
    base = slug(arc.get("title")) or "arc"
    group = area / base
    owner = _arc_owner(group)
    if group.exists() and owner != arc["id"] and (owner or any(group.iterdir())):
        group = area / f"{base}-{arc['id'][2:8]}"
    return group


def plan_location(vault_root, q: dict, arc: dict | None = None, sibling_paths=()) -> str:
    """Where a new project for `q` goes (vault-relative posix path)."""
    root = _root(vault_root)
    name = folder_name(q.get("title")) or "quest"
    if arc:
        group = arc_group(root, arc, sibling_paths)
        taken = [int(m.group(1)) for p in (group.iterdir() if group.is_dir() else ())
                 if p.is_dir() for m in [_NUMBERED.match(p.name)] if m]
        target = _unique(group, f"{max(taken, default=0) + 1:02d}-{name}")
    else:
        target = _unique(root / AREA / (slug(q.get("course")) or STANDALONE), name)
    return _rel(root, target)


# ── File contents ────────────────────────────────────────────────────────────

def stub_content(path: str, purpose: str, todos) -> str:
    """A stub with a purpose and TODOs only — never code (mirrors setup.js)."""
    ext = PurePosixPath(path).suffix.lower()
    todos = list(todos)
    lines = [f"{path}: {purpose}" if purpose else path, "", *(f"TODO: {t}" for t in todos)]
    if ext == ".md":
        items = "\n".join(f"- [ ] {t}" for t in todos)
        return f"# {PurePosixPath(path).name}\n\n{purpose or ''}\n\n{items}\n"
    if ext in (".html", ".xml", ".svg"):
        return "<!--\n" + "\n".join(lines) + "\n-->\n"
    if ext == ".css":
        return "/*\n" + "\n".join(lines) + "\n*/\n"
    if ext == ".json":
        return "{}\n"
    prefix = next((p for p, exts in _COMMENT.items() if ext in exts), None)
    if prefix:
        return "\n".join(f"{prefix} {line}" if line else prefix for line in lines) + "\n"
    return "\n".join(lines) + "\n"


def _safe_rel(raw) -> str:
    value = str(raw or "").strip().replace("\\", "/").rstrip("/")
    if not value or len(value) > 120 or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        return ""
    parts = value.split("/")
    if any(p in ("", ".", "..") or p.lower() in _RESERVED or not _PART.match(p) for p in parts):
        return ""
    return value


def checks_config(setup: dict, stages: list, stack_checks=()) -> dict:
    """.regalia/checks.json from the plan's setup and the stack (mirrors checks.js
    checksFromSetup). Both inputs are already cleaned by quests/stacks."""
    checks, seen = [], set()
    for c in [*(setup.get("checks") or []), *stack_checks]:
        if isinstance(c, dict) and c.get("id") and c["id"] not in seen:
            seen.add(c["id"])
            checks.append(c)
    checks = checks[:MAX_CHECKS]
    known = {c["id"] for c in checks}
    stack_default = [c["id"] for c in stack_checks if c.get("id") in known][:1]
    rows = setup.get("stages") or []
    return {
        "version": 1,
        "checks": checks,
        "default": stack_default or [c["id"] for c in checks[:1]],
        "stages": [{
            "index": i, "title": str(s.get("title") or ""),
            "checks": [x for x in (rows[i].get("checks") if i < len(rows) else []) or [] if x in known],
            "open": [p for p in (_safe_rel(x) for x in (rows[i].get("open") if i < len(rows) else []) or []) if p],
        } for i, s in enumerate((stages or [])[:8])],
    }


def brief(q: dict, arc: dict | None = None) -> str:
    """QUEST.md: what the folder is for. A snapshot; the live state is the dashboard's."""
    out = [f"# {q.get('title') or 'Quest'}", ""]
    if q.get("summary"):
        out += [q["summary"], ""]
    meta = [f"Arc: {arc.get('title')}" if arc else "", f"Course: {q['course']}" if q.get("course") else "",
            f"Due: {q['due']}" if q.get("due") else ""]
    if any(meta):
        out += [" · ".join(m for m in meta if m), ""]
    out += ["Linked to a Regalia quest. Progress, XP and checks live in the dashboard; "
            "this file is the plan as it was when the folder was made.", "", "## Stages", ""]
    for i, s in enumerate(q.get("stages") or []):
        done = f" — done when: {s['done_when']}" if s.get("done_when") else ""
        out.append(f"{i + 1}. **{s.get('title')}** ({s.get('kind') or 'do'}){done}")
        out += [f"   - [ ] {c.get('text')}" for c in s.get("checkpoints") or []]
    files = (q.get("setup") or {}).get("files") or []
    if files:
        out += ["", "## Files", ""] + [f"- `{f['path']}` — {f.get('purpose') or ''}" for f in files]
    return "\n".join(out) + "\n"


def skeleton(q: dict, stack: dict | None = None, marker: dict | None = None,
             arc: dict | None = None) -> list[tuple[str, str]]:
    """Every (relative path, content) the skeleton holds, first writer wins."""
    setup = q.get("setup") or {}
    stages = q.get("stages") or []
    files: dict[str, str] = {}

    def add(path, content):
        files.setdefault(path, content)

    for path, content in ((stack or {}).get("files") or {}).items():
        if path != ".vscode/extensions.json":
            add(path, content)
    if (stack or {}).get("extensions"):
        add(".vscode/extensions.json", json.dumps({"recommendations": stack["extensions"]}, indent=2) + "\n")
    for item in setup.get("files") or []:
        path = _safe_rel(item.get("path"))
        if not path:
            continue
        rows = setup.get("stages") or []
        todos = [c.get("text") for i, s in enumerate(stages)
                 if i < len(rows) and path in (rows[i].get("open") or [])
                 for c in s.get("checkpoints") or []][:8]
        add(path, stub_content(path, item.get("purpose") or "", todos))
    add(BRIEF, brief(q, arc))
    config = checks_config(setup, stages, (stack or {}).get("checks") or [])
    if config["checks"]:
        add(".regalia/checks.json", json.dumps(config, indent=2) + "\n")
    if marker:
        add(".regalia/quest.json", json.dumps(marker, indent=2) + "\n")
    return list(files.items())


# ── Writing ──────────────────────────────────────────────────────────────────

def _write_new(base: Path, rel: str, content: str) -> bool:
    """Create one file inside base; False when it already exists."""
    target = (base / Path(*rel.split("/"))).resolve()
    if base not in target.parents:
        raise ProjectError(f"Skeleton path escapes the project: {rel}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if base not in target.parent.resolve().parents and target.parent.resolve() != base:
        raise ProjectError(f"Skeleton folder escapes the project: {rel}")
    try:
        with open(target, "x", encoding="utf-8", newline="") as stream:
            stream.write(content)
    except FileExistsError:
        return False
    return True


def scaffold(vault_root, rel: str, files: list[tuple[str, str]]) -> dict:
    """Create the project folder and every skeleton file that isn't there yet."""
    base = resolve(vault_root, rel)
    try:
        base.mkdir(parents=True, exist_ok=True)
        base = base.resolve()
        written = [path for path, content in files if _write_new(base, path, content)]
    except OSError as e:
        raise ProjectError(f"Couldn't create the quest project: {e}", 500)
    return {"path": rel, "written": written,
            "kept": [path for path, _ in files if path not in written]}


def write_arc_index(vault_root, group_rel: str, arc: dict, quests: list[dict]) -> bool:
    """quests/<arc>/README.md: the arc's goal and its quest folders in order.
    Rewritten only while it still carries the generated tag (the user's edits
    stop the regeneration). Returns whether it was written."""
    root = _root(vault_root)
    group = (root / Path(*group_rel.split("/"))).resolve()
    if (root / AREA).resolve() not in group.parents:
        return False
    index = group / ARC_INDEX
    tag = _INDEX_TAG.format(aid=arc["id"])
    if index.exists():
        try:
            if tag not in index.read_text(encoding="utf-8"):
                return False
        except OSError:
            return False
    rows = []
    for q in sorted(quests, key=lambda x: x.get("project") or ""):
        folder = PurePosixPath(q.get("project") or "")
        if str(folder.parent) != group_rel:
            continue
        status = "" if q.get("status") == "active" else f" · {q.get('status')}"
        rows.append(f"- [{folder.name}]({folder.name}/{BRIEF}) — {q.get('title')}{status}")
    text = "\n".join([
        tag, f"# {arc.get('title') or 'Learning arc'}", "",
        str(arc.get("goal") or "").strip()[:1500], "",
        "One folder per quest, numbered in the order the arc forged them. "
        "Open one from its quest in the dashboard (Open in Regalia Code).", "",
        "## Quests", "", *(rows or ["- (none yet)"]), "",
        "Delete the first line of this file to stop Regalia rewriting it.", "",
    ])
    try:
        group.mkdir(parents=True, exist_ok=True)
        tmp = index.with_suffix(".md.tmp")
        tmp.write_text(text, encoding="utf-8", newline="")
        os.replace(tmp, index)
    except OSError:
        return False
    return True
