"""Project stack templates for quest setup (Regalia Code).

A stack is a deterministic project skeleton in the vault at
``templates/stacks/<id>/``: a ``stack.json`` manifest plus a ``files/`` tree that
is copied verbatim into a new quest project. The quest planner only *chooses* a
stack id and fills checks and stub names; it never writes configuration itself,
so the editor never applies model-invented build settings.

stack.json: {"name", "description", "checks": [{id, name, cmd, pass, timeout}],
             "install": [{name, cmd}], "extensions": ["publisher.name"]}
A ``cmd`` is a one-line string or {"win32": ..., "default": ...}.

Pure functions over a vault root; app.py wraps them in /api/stacks routes.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

STACK_DIR = Path("templates") / "stacks"
MAX_STACKS = 40
MAX_FILES = 40
MAX_FILE_BYTES = 64 * 1024
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_EXT_RE = re.compile(r"^[A-Za-z0-9-]+\.[A-Za-z0-9-]+$")


class StackError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _line(raw, limit: int) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:limit]


def clean_command(raw):
    """A one-line command string, or {"win32", "default"} of them; None if unusable."""
    if isinstance(raw, str):
        cmd = raw.strip()
        return cmd if cmd and len(cmd) <= 300 and "\n" not in cmd and "\r" not in cmd else None
    if isinstance(raw, dict):
        out = {k: clean_command(raw.get(k)) for k in ("win32", "default") if raw.get(k) is not None}
        if not out.get("default") or any(v is None for v in out.values()):
            return None
        return out
    return None


def clean_check(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    cid = str(raw.get("id") or "").strip().lower()
    cmd = clean_command(raw.get("cmd"))
    if not _ID_RE.match(cid) or cmd is None:
        return None
    pattern = str(raw.get("pass") or "")[:200]
    try:
        re.compile(pattern)
    except re.error:
        pattern = ""
    try:
        timeout = int(raw.get("timeout") or 120)
    except (TypeError, ValueError):
        timeout = 120
    return {"id": cid, "name": _line(raw.get("name"), 60) or cid, "cmd": cmd,
            "pass": pattern, "timeout": max(5, min(timeout, 900))}


def _stacks_root(vault_root) -> Path:
    return Path(vault_root).resolve() / STACK_DIR


def _manifest(folder: Path) -> dict | None:
    try:
        data = json.loads((folder / "stack.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    checks = [c for c in (clean_check(c) for c in data.get("checks") or []) if c][:6]
    install = []
    for item in data.get("install") or []:
        if isinstance(item, dict) and clean_command(item.get("cmd")) is not None:
            install.append({"name": _line(item.get("name"), 60) or "Install",
                            "cmd": clean_command(item.get("cmd"))})
    return {
        "id": folder.name,
        "name": _line(data.get("name"), 40) or folder.name,
        "description": _line(data.get("description"), 200),
        "checks": checks,
        "install": install[:6],
        "extensions": [e for e in data.get("extensions") or []
                       if isinstance(e, str) and _EXT_RE.match(e)][:12],
    }


def list_stacks(vault_root) -> list[dict]:
    root = _stacks_root(vault_root)
    if not root.is_dir():
        return []
    out = []
    for folder in sorted(root.iterdir())[:MAX_STACKS]:
        if folder.is_dir() and _ID_RE.match(folder.name):
            manifest = _manifest(folder)
            if manifest:
                out.append({k: manifest[k] for k in ("id", "name", "description")})
    return out


def stack_ids(vault_root) -> list[str]:
    return [s["id"] for s in list_stacks(vault_root)]


def load_stack(vault_root, stack_id: str) -> dict:
    """The manifest plus its template files as {relative/posix/path: text}."""
    if not isinstance(stack_id, str) or not _ID_RE.match(stack_id):
        raise StackError("Invalid stack id.")
    root = _stacks_root(vault_root)
    folder = (root / stack_id).resolve()
    if folder.parent != root.resolve() or not folder.is_dir():
        raise StackError("No such stack.", 404)
    manifest = _manifest(folder)
    if manifest is None:
        raise StackError("That stack has no readable stack.json.", 500)
    files: dict[str, str] = {}
    base = folder / "files"
    if base.is_dir():
        real_base = base.resolve()
        for path in sorted(base.rglob("*")):
            if len(files) >= MAX_FILES:
                break
            if path.is_symlink() or not path.is_file():
                continue
            real = path.resolve()
            if real_base not in real.parents:
                continue
            if real.stat().st_size > MAX_FILE_BYTES:
                continue
            try:
                files[path.relative_to(base).as_posix()] = real.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
    return {**manifest, "files": files}
