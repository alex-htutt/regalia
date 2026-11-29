"""Regalia local task dashboard."""

from __future__ import annotations

import fnmatch
import gzip
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

import threading
import uuid

import yaml
from flask import Flask, jsonify, render_template, request, send_file

try:  # nested project .gitignore matching for the Browse map; optional
    import pathspec
except ImportError:  # pragma: no cover - the map then just ignores .gitignore files
    pathspec = None

import agent
import autostart
import chats
import dashboard_instances
import config
import dispatch_engine
import dispatches
import externals
import mailbox
import mail_dataset
import mail_refresh
import news_sources
import opportunities
import paths
import arc_notes
import arcs
import quests
import quest_projects
import stacks
import study
import router
import schedule
import todos
import updater
import voice

app = Flask(__name__)

# Vault root resolution (read once at startup — restart to change):
#   1. REGALIA_VAULT env var, 2. the Settings view's vault_path, 3. from source:
# the repo root this dashboard lives in; packaged (frozen): ~/RegaliaVault,
# created on first run. Lets an installed Regalia point at any vault instead of
# assuming it lives inside one.
_vault_override = os.environ.get("REGALIA_VAULT") or config.get("vault_path")
if _vault_override and Path(_vault_override).expanduser().is_dir():
    VAULT_ROOT = Path(_vault_override).expanduser().resolve()
elif paths.checkout_root():
    # A checkout's own build is the source app, so its vault is the checkout's
    # vault — also when a synced config names another machine's vault path.
    VAULT_ROOT = paths.checkout_root().parent
elif paths.is_frozen():
    VAULT_ROOT = paths.default_vault()
    VAULT_ROOT.mkdir(parents=True, exist_ok=True)
else:
    VAULT_ROOT = Path(__file__).parent.parent


@app.route("/api/editor/instance")
def api_editor_instance():
    response = jsonify(dashboard_instances.identity(VAULT_ROOT, request.host_url))
    response.headers["Cache-Control"] = "no-store"
    return response


IGNORE_DIRS = {".obsidian", ".cursor", ".claude", "templates", "__pycache__", "dashboard", "founders-edition"}
IGNORE_FILES = {"CLAUDE.md", "README_HOME.md", "USAGE.md", "Home.md"}
# Installed-dependency trees the Browse map and the live-sync walk never descend
# into. One venv or node_modules is 10k+ files; a few of them in project folders
# grew /api/vault-map to ~59k nodes / 48 MB and the map stopped loading.
DEPENDENCY_DIRS = {"node_modules", "venv", "site-packages", "bower_components", "__pypackages__"}

# The vault map is broader than the task loader: every normal file type is a
# node. It retains the existing noise/safety exclusions, with Home.md restored
# as the authored graph root.
BROWSER_IGNORE_FILES = IGNORE_FILES - {"Home.md"}
BROWSER_TEXT_EXTS = {
    ".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".log", ".py",
    ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".html", ".css",
    ".toml", ".ini", ".cfg", ".sh", ".ps1", ".bat", ".luau",
    # Course code the Quests guide links to (C/C++/Java-family labs).
    ".c", ".h", ".cpp", ".hpp", ".cc", ".java", ".go", ".rs", ".sql",
}
BROWSER_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
BROWSER_PREVIEW_BYTES = 64 * 1024

# Update check — runs ONCE here, at import (i.e. launch), on a background thread.
# Offline-safe; the routes only read its cached result. If autoupdate is on and a
# packaged build is out of date, the check applies it. Skipped when
# REGALIA_UPDATE_CHECK=0 (the smoke suite sets this to stay network-free).
updater.startup(autoupdate=bool(config.get("autoupdate")))

# Claude Code writes per-session transcripts here; each line carries a
# message.usage block we aggregate. We read ONLY token counts / model /
# timestamp — never message content.
CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"

# Codex stores one JSONL transcript per local session. Its token_count events
# include cumulative usage and the latest ChatGPT-account rate-limit windows.
# As with Claude usage, we read only timestamps, model ids, token counts, and
# limit metadata — never prompt, response, reasoning, or tool content.
CODEX_SESSIONS_DIR = Path.home() / ".codex" / "sessions"

# Chat attachments land here (gitignored). From source it lives under dashboard/,
# which is in IGNORE_DIRS so the vault walk never surfaces uploads as notes.
# Packaged builds move it to the per-user data dir. API tiers inline supported
# data; CLI tiers receive a per-turn staged copy when needed.
ATTACH_DIR = paths.data_dir() / ".chat_attachments"
MAX_ATTACH_BYTES = 25 * 1024 * 1024  # 25 MB per file
ATTACH_MAX_AGE = 24 * 3600           # prune uploads older than a day
ALLOWED_ATTACH_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp",        # images
    ".pdf",                                            # docs
    ".txt", ".md", ".csv", ".json", ".log", ".py",    # text
}

# Files a user can drop/upload into the vault from the Browse view. Broader than
# chat attachments — the vault holds notes *and* arbitrary project data — but
# still an allow-list, and the write is traversal-guarded to a real directory
# inside the vault (never a hidden/ignored area).
MAX_VAULT_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB per file
VAULT_UPLOAD_EXTS = BROWSER_TEXT_EXTS | BROWSER_IMAGE_EXTS | {
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx",  # office docs
    ".zip", ".svg", ".mp3", ".wav", ".mp4", ".webm", ".mov",     # media/archives
}

# Approx Anthropic API list prices, USD per million tokens, matched by model
# family substring: (input, output, cache_write_5m, cache_read).
MODEL_PRICING = {
    "opus": (15.0, 75.0, 18.75, 1.50),
    "sonnet": (3.0, 15.0, 3.75, 0.30),
    "haiku": (0.80, 4.0, 1.0, 0.08),
}


def _parse_frontmatter(content: str) -> tuple[dict, str]:
    if not content.startswith("---"):
        return {}, content
    end = content.find("---", 3)
    if end == -1:
        return {}, content
    try:
        fm = yaml.safe_load(content[3:end])
        return fm or {}, content[end + 3 :].strip()
    except yaml.YAMLError:
        return {}, content


def _first_heading(body: str, fallback: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return fallback


def _course(tags: list[str]) -> str:
    for t in tags:
        if t.startswith("course/"):
            return t.split("/", 1)[1]
    return ""


def _coerce_tags(raw) -> list[str]:
    if isinstance(raw, list):
        return [str(t) for t in raw]
    if isinstance(raw, str):
        return [raw]
    return []


def load_tasks() -> list[dict]:
    tasks = []
    for md_file in VAULT_ROOT.rglob("*.md"):
        rel = md_file.relative_to(VAULT_ROOT)
        if any(part in IGNORE_DIRS for part in rel.parts):
            continue
        name = md_file.name.lower()
        if md_file.name in IGNORE_FILES or name.startswith("_context_") or name.startswith("readme"):
            continue
        try:
            content = md_file.read_text(encoding="utf-8")
            fm, body = _parse_frontmatter(content)
            if not fm:
                continue
            tags = _coerce_tags(fm.get("tags"))
            deadline = fm.get("deadline")
            tasks.append(
                {
                    "title": _first_heading(body, md_file.stem),
                    "file": rel.as_posix(),
                    "date": str(fm.get("date", "")),
                    "deadline": str(deadline) if deadline else "",
                    "status": str(fm.get("status", "active")),
                    "tags": tags,
                    "course": _course(tags),
                    "topic": str(fm.get("topic") or ""),
                }
            )
        except Exception:
            continue
    return tasks


def _personalization_catalog() -> dict:
    """Choices the Personalization UI renders: the interest-bucket catalog, the
    career-stage options, and the shipped defaults (shown as hints/placeholders
    when the user hasn't overridden them)."""
    return {
        "interests": list(news_sources.INTEREST_KEYWORDS.keys()),
        "career_stages": list(config.CAREER_STAGES),
        "default_boards": list(news_sources.GREENHOUSE_BOARDS),
        "default_locations": list(news_sources.PREFERRED_LOCATIONS),
        "default_feeds": [{"name": n, "url": u} for n, u in news_sources.NEWS_FEEDS],
    }


@app.after_request
def _static_font_cors(resp):
    """Let the guide's sandboxed figure frames load KaTeX's fonts (vizkit.js)."""
    if request.path.startswith("/static/katex/fonts/"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/")
def index():
    # Boot settings ride into the page inline so the theme applies before first
    # paint (no flash of the wrong palette). Secrets are masked by config.mask.
    return render_template(
        "index.html",
        boot_settings=json.dumps(config.mask(config.load())),
        boot_catalog=json.dumps(_personalization_catalog()),
    )


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    """Read (GET) or partially update (POST) the settings store.

    Secrets never leave the server: responses carry {"set": bool} per secret.
    A posted secret value overwrites; posting "" clears it; omitting leaves it.
    """
    if request.method == "POST":
        data = request.get_json(silent=True)
        try:
            cfg = config.update(data if isinstance(data, dict) else None)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        _vault_changed()   # ignore rules may have changed what Browse shows
        return jsonify({"settings": config.mask(cfg), "vault_root": str(VAULT_ROOT),
                        "catalog": _personalization_catalog()})
    return jsonify({"settings": config.mask(config.load()), "vault_root": str(VAULT_ROOT),
                    "catalog": _personalization_catalog()})


@app.route("/api/update")
def api_update():
    """Cached result of the launch-time release check (never hits the network).

    Shape: {checked, current, latest, out_of_date, can_self_update, releases_url,
    error, apply:{state, detail}}. The check runs once at startup — this route
    only reports it, so polling here honors the "check only on launch" contract.
    """
    return jsonify(updater.snapshot())


@app.route("/api/update/apply", methods=["POST"])
def api_update_apply():
    """Start a self-update (frozen builds swap the binary in place + relaunch).

    From source this is a no-op that reports the `git pull` path. Poll
    /api/update afterward — the `apply.state` field tracks progress. On a
    successful frozen update the process exits mid-relaunch, so the caller may
    simply see the connection drop."""
    result = updater.apply()
    status = 200 if result.get("started") or result.get("reason") == "already-running" else 409
    return jsonify({**result, "update": updater.snapshot()}), status


@app.route("/api/system/launch", methods=["GET", "POST"])
def api_system_launch():
    """Open-at-sign-in + desktop shortcut state (Windows). The shortcut files are
    the source of truth — see autostart.py. POST {login?: bool, desktop?: bool}."""
    if request.method == "POST":
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Payload must be an object."}), 400
        try:
            for kind in ("login", "desktop"):
                if kind in data:
                    autostart.set_shortcut(kind, bool(data[kind]))
        except autostart.LaunchError as e:
            return jsonify({"error": str(e)}), 400
    return jsonify(autostart.state())


@app.route("/api/voice/status")
def api_voice_status():
    """Which speech-to-text engine a clip would use (never loads the model)."""
    return jsonify(voice.status())


@app.route("/api/voice/warm", methods=["POST"])
def api_voice_warm():
    """Load the local Whisper model now (the launch loading screen calls this) so
    the first spoken command doesn't pay the model load. No-op for the OpenAI
    engine or when no engine is available — warming is never an error."""
    st = voice.status()
    if st["engine"] == "local":
        try:
            voice.warm()
        except Exception as e:  # first-run download offline, corrupt cache, …
            return jsonify({**st, "warm": False, "error": f"Couldn't load the voice model: {e}"})
    return jsonify({**st, "warm": st["ready"]})


@app.route("/api/voice/transcribe", methods=["POST"])
def api_voice_transcribe():
    """Raw audio body (the browser's MediaRecorder blob) → transcript.

    `?wake=1` (hands-free mode) also reports whether the clip opened with the
    wake word and what was said after it, so the page can drop everything else.
    Audio is transcribed in memory and never written to disk or logged.
    """
    if (request.content_length or 0) > voice.MAX_AUDIO_BYTES:
        return jsonify({"error": "That clip is too long."}), 413
    try:
        result = voice.transcribe(request.get_data(cache=False),
                                  request.mimetype or "audio/webm")
    except voice.VoiceError as e:
        return jsonify({"error": e.message}), e.status
    if request.args.get("wake") == "1":
        result["wake"], result["command"] = voice.wake_split(result["text"])
    return jsonify(result)


@app.route("/api/tasks")
def api_tasks():
    return jsonify(load_tasks())


def _set_frontmatter_status(content: str, status: str) -> str:
    """Rewrite the `status:` line in a note's frontmatter, leaving everything
    else — key order, comments, the body — untouched. Round-tripping through
    yaml.safe_load + dump would reformat the whole block for a one-line change,
    so this edits the raw text instead.

    The caller reads and writes with newline="" so the note's own line endings
    survive the round trip; the patterns below therefore stop at CR as well as
    LF, and a newly appended line reuses whatever ending the note already uses.
    Otherwise a CRLF note would come back with one stray LF in it."""
    end = content.find("---", 3)
    fm_text = content[3:end]
    nl = "\r\n" if "\r\n" in content else "\n"
    if re.search(r"(?m)^status:[^\r\n]*", fm_text):
        fm_text = re.sub(r"(?m)^status:[^\r\n]*", f"status: {status}", fm_text, count=1)
    else:
        fm_text = fm_text.rstrip("\r\n") + f"{nl}status: {status}{nl}"
    return "---" + fm_text + content[end:]


@app.route("/api/tasks/complete", methods=["POST"])
def api_tasks_complete():
    """Toggle a task note's frontmatter status between 'active' and 'complete'.

    Powers the "mark as finished" checkbox on the Overview list and the
    Calendar bars — both render straight from /api/tasks, so writing the
    status back into the note itself is the only way a checkmark there can
    stick. Same path resolution + note-eligibility rules as load_tasks(), so
    this can only touch a file the task list already surfaced."""
    data = request.get_json(silent=True) or {}
    rel_text = str(data.get("file") or "").replace("\\", "/").strip("/")
    if not rel_text:
        return jsonify({"error": "file path required"}), 400
    root = VAULT_ROOT.resolve()
    target = (root / rel_text).resolve()
    if target != root and root not in target.parents:
        return jsonify({"error": "path outside vault"}), 400
    try:
        rel = target.relative_to(root)
    except ValueError:
        return jsonify({"error": "path outside vault"}), 400
    name = target.name.lower()
    if (target.suffix.lower() != ".md" or any(part in IGNORE_DIRS for part in rel.parts)
            or target.name in IGNORE_FILES or name.startswith("_context_") or name.startswith("readme")):
        return jsonify({"error": "not a task note"}), 400
    if not target.is_file():
        return jsonify({"error": "file not found"}), 404
    try:
        # newline="" on both sides keeps the note's own line endings: the
        # default text mode would translate them on read and again on write,
        # rewriting every line of the file for a one-line change.
        # (Path.read_text gained newline= only in 3.13; CI builds on 3.12.)
        with target.open(encoding="utf-8", newline="") as fh:
            content = fh.read()
    except OSError as e:
        return jsonify({"error": f"couldn't read the note: {e}"}), 500
    if not content.startswith("---") or content.find("---", 3) == -1:
        return jsonify({"error": "note has no frontmatter"}), 400
    status = "complete" if data.get("done") else "active"
    target.write_text(_set_frontmatter_status(content, status), encoding="utf-8", newline="")
    return jsonify({"file": rel.as_posix(), "status": status})


def _excerpt(body: str, limit: int = 120) -> str:
    in_code = False
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not s or s.startswith(("#", ">")):
            continue
        s = re.sub(r"^[-*]\s+", "", s)
        s = re.sub(r"\[\[([^\]|]+)(\|[^\]]+)?\]\]", r"\1", s)
        s = re.sub(r"[`*]", "", s).strip()
        if s and s != "-":
            return s if len(s) <= limit else s[:limit].rstrip() + "…"
    return ""


def _subdirs(d: Path) -> list[Path]:
    return sorted(
        (s for s in d.iterdir()
         if s.is_dir() and s.name not in IGNORE_DIRS and not s.name.startswith(".")),
        key=lambda p: p.name.lower(),
    )


def _folder_info(d: Path, root: Path) -> dict:
    notes = sum(
        1 for f in d.rglob("*.md")
        if not any(p in IGNORE_DIRS for p in f.relative_to(root).parts)
        and not f.name.startswith("_context_")
    )
    info = {"name": d.name, "has_context": False, "excerpt": "", "folders": len(_subdirs(d)), "notes": notes}
    matches = sorted(d.glob("_context_*.md"))
    if matches:
        fm, body = _parse_frontmatter(matches[0].read_text(encoding="utf-8"))
        info["has_context"] = True
        info["excerpt"] = str(fm.get("topic") or "") or _excerpt(body)
    return info


@app.route("/api/browse")
def api_browse():
    root = VAULT_ROOT.resolve()
    rel = request.args.get("path", "").replace("\\", "/").strip("/")
    target = (root / rel).resolve() if rel else root
    if target != root and root not in target.parents:
        return jsonify({"error": "path outside vault"}), 400
    if not target.is_dir():
        return jsonify({"error": "folder not found"}), 404

    context = None
    matches = sorted(target.glob("_context_*.md"))
    if matches:
        _, body = _parse_frontmatter(matches[0].read_text(encoding="utf-8"))
        context = {"file": matches[0].relative_to(root).as_posix(), "content": body}

    return jsonify(
        {
            "path": target.relative_to(root).as_posix() if target != root else "",
            "folders": [_folder_info(d, root) for d in _subdirs(target)],
            "context": context,
        }
    )


@app.route("/api/browse/upload", methods=["POST"])
def api_browse_upload():
    """Drop or upload a file into a vault folder from the Browse view.

    `path` (form field) is the vault-relative destination directory — same
    resolution + traversal guard as /api/browse, so the write can never land
    outside the vault or in a hidden/ignored area. The file is validated by
    extension + size and saved under its own (sanitized) name; a collision gets
    a `-1`, `-2`, … suffix rather than clobbering an existing file."""
    root = VAULT_ROOT.resolve()
    rel = (request.form.get("path", "") or "").replace("\\", "/").strip("/")
    target = (root / rel).resolve() if rel else root
    if target != root and root not in target.parents:
        return jsonify({"error": "path outside vault"}), 400
    if not target.is_dir():
        return jsonify({"error": "folder not found"}), 404
    # Refuse hidden / ignored destinations (mirrors the browser's own filter) so
    # uploads can't be smuggled into .obsidian, dashboard/, etc.
    dest_rel = target.relative_to(root)
    if dest_rel.parts and not _browser_rel_allowed(dest_rel / "_"):
        return jsonify({"error": "can't upload into that folder"}), 400

    f = request.files.get("file")
    if f is None or not (f.filename or "").strip():
        return jsonify({"error": "No file uploaded."}), 400

    name = os.path.basename(f.filename or "")
    ext = os.path.splitext(name)[1].lower()
    if ext not in VAULT_UPLOAD_EXTS:
        return jsonify({"error": f"Can't add {ext or 'that file type'} to the vault."}), 400

    f.seek(0, os.SEEK_END)
    size = f.tell()
    f.seek(0)
    if size == 0:
        return jsonify({"error": "That file is empty."}), 400
    if size > MAX_VAULT_UPLOAD_BYTES:
        return jsonify({"error": "File is too large (max 100 MB)."}), 400

    stem = re.sub(r"[^A-Za-z0-9._ -]", "_", os.path.splitext(name)[0]).strip() or "file"
    dest = target / f"{stem}{ext}"
    n = 1
    while dest.exists():
        dest = target / f"{stem}-{n}{ext}"
        n += 1
    f.save(str(dest))

    saved_rel = dest.relative_to(root).as_posix()
    _vault_changed()
    return jsonify({"path": saved_rel, "name": dest.name, "folder": dest_rel.as_posix() if dest_rel.parts else "", "size": size})


@app.route("/api/browse/move", methods=["POST"])
def api_browse_move():
    """Move one visible file or folder to an existing vault folder without overwriting."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("path"), str) or not isinstance(data.get("folder"), str):
        return jsonify({"error": "Provide a file path and destination folder."}), 400
    root = VAULT_ROOT.resolve()
    paths_to_move = []
    for raw in (data["path"], data["folder"]):
        rel = Path(raw.replace("\\", "/"))
        if rel.is_absolute() or rel.drive or ".." in rel.parts or any(":" in part for part in rel.parts):
            return jsonify({"error": "Invalid vault path."}), 400
        candidate = root / rel
        if any(p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
               for p in (candidate, *candidate.parents) if p != root and root in p.parents):
            return jsonify({"error": "Can't move through linked paths."}), 400
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError, RuntimeError):
            return jsonify({"error": "Invalid vault path."}), 400
        paths_to_move.append(resolved)
    source, folder = paths_to_move
    if not _browser_rel_allowed(source.relative_to(root)) or not _browser_rel_allowed(folder.relative_to(root) / "_"):
        return jsonify({"error": "Can't move files in that location."}), 400
    if source == root / "Home.md":
        return jsonify({"error": "The Home note must stay at the vault root."}), 400
    if source.is_dir() and folder.is_dir():
        return _browse_move_folder(root, source, folder)
    if not source.is_file() or not folder.is_dir():
        return jsonify({"error": "File or destination folder not found."}), 404
    destination = folder / source.name
    if destination == source:
        return jsonify({"error": "File is already in that folder."}), 409
    try:
        # Creating a hard link reserves the destination atomically: unlike
        # POSIX rename, it never replaces a file created by another writer.
        os.link(source, destination)
        try:
            source.unlink()
        except OSError:
            destination.unlink()
            raise
    except FileExistsError:
        return jsonify({"error": "A file with that name already exists in that folder."}), 409
    except OSError:
        return jsonify({"error": "Couldn't move the file. Check folder permissions and filesystem support."}), 400
    _vault_changed()
    return jsonify({"path": destination.relative_to(root).as_posix(), "name": source.name,
                    "folder": folder.relative_to(root).as_posix() if folder != root else ""})


def _browse_move_folder(root: Path, source: Path, folder: Path):
    """Folder half of /api/browse/move (Browse drag-and-drop). Never overwrites:
    Windows rename already refuses an existing destination; on POSIX, where
    rename may replace an empty directory, mkdir reserves the name first so the
    only directory that can be replaced is the empty one we just created."""
    if folder == source or source in folder.parents:
        return jsonify({"error": "Can't move a folder into itself."}), 400
    destination = folder / source.name
    if destination == source:
        return jsonify({"error": "Folder is already there."}), 409
    try:
        if os.name == "nt":
            os.rename(source, destination)
        else:
            os.mkdir(destination)
            try:
                os.rename(source, destination)
            except OSError:
                destination.rmdir()
                raise
    except FileExistsError:
        return jsonify({"error": "A folder or file with that name already exists there."}), 409
    except OSError:
        return jsonify({"error": "Couldn't move the folder. A file inside may be open in another app."}), 400
    _vault_changed()
    return jsonify({"path": destination.relative_to(root).as_posix(), "name": source.name,
                    "folder": folder.relative_to(root).as_posix() if folder != root else ""})


def _browser_preview_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in BROWSER_TEXT_EXTS:
        return "text"
    if ext in BROWSER_IMAGE_EXTS:
        return "image"
    return "none"


# Parsed nested .gitignore files, keyed by absolute directory and revalidated
# by (mtime_ns, size), so a scan re-reads only the ones that changed.
_GITIGNORE_CACHE: dict[str, tuple] = {}


def _gitignore_spec(directory: Path):
    """The parsed `.gitignore` in `directory`, or None when there isn't one."""
    path = directory / ".gitignore"
    try:
        st = path.stat()
    except OSError:
        _GITIGNORE_CACHE.pop(str(directory), None)
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _GITIGNORE_CACHE.get(str(directory))
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        spec = pathspec.GitIgnoreSpec.from_lines(
            path.read_text(encoding="utf-8", errors="replace").splitlines())
    except (OSError, ValueError):
        spec = None
    _GITIGNORE_CACHE[str(directory)] = (stamp, spec)
    return spec


def _vault_ignore_patterns() -> list[tuple[str, bool, bool]]:
    """Settings → vault_ignore as (pattern, folders_only, whole_path) triples,
    lowercased. A bare name matches any entry with that name; a trailing "/"
    limits it to folders; a "/" elsewhere matches the vault-relative path."""
    patterns = []
    for line in str(config.get("vault_ignore") or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        folders_only = line.endswith("/")
        line = line.strip("/").lower()
        if line:
            patterns.append((line, folders_only, "/" in line))
    return patterns


class _VaultScan:
    """What Browse and the live-sync walk skip, decided once per scan.

    Built-in rules (hidden entries, IGNORE_DIRS, DEPENDENCY_DIRS) plus the
    user's Settings patterns plus every nested project `.gitignore`. The vault
    root's own .gitignore is deliberately not consulted: it decides what gets
    published (it hides whole private areas), not what is worth browsing."""

    def __init__(self, root: Path | None = None):
        self.root = (root or VAULT_ROOT).resolve()
        self.patterns = _vault_ignore_patterns()
        self.gitignore = pathspec is not None and config.get("vault_gitignore") is not False
        self._specs: dict[tuple, tuple] = {(): ()}

    def _specs_for(self, parts: tuple) -> tuple:
        """(base parts, spec) for every .gitignore governing a directory."""
        cached = self._specs.get(parts)
        if cached is None:
            inherited = self._specs_for(parts[:-1])
            spec = _gitignore_spec(self.root.joinpath(*parts))
            cached = inherited + ((parts, spec),) if spec is not None else inherited
            self._specs[parts] = cached
        return cached

    def skips(self, parts: tuple, is_dir: bool) -> bool:
        """Whether one entry (vault-relative path parts) is skipped, judging
        only its last component: walkers have already accepted its parents."""
        name = parts[-1]
        if name.startswith(".") or name in IGNORE_DIRS or name in DEPENDENCY_DIRS:
            return True
        if self.patterns:
            low_name = name.lower()
            low_path = "/".join(parts).lower()
            for pattern, folders_only, whole_path in self.patterns:
                if folders_only and not is_dir:
                    continue
                if fnmatch.fnmatchcase(low_path if whole_path else low_name, pattern):
                    return True
        if self.gitignore and len(parts) > 1:
            for base, spec in self._specs_for(parts[:-1]):
                sub = "/".join(parts[len(base):]) + ("/" if is_dir else "")
                if spec.match_file(sub):
                    return True
        return False

    def allows_path(self, rel: Path, is_dir: bool | None = None) -> bool:
        """Full check for a single path: every ancestor and the entry itself."""
        if not rel.parts:
            return False
        for i in range(1, len(rel.parts)):
            if self.skips(rel.parts[:i], True):
                return False
        if is_dir is None:
            is_dir = (self.root / rel).is_dir()
        if self.skips(rel.parts, is_dir):
            return False
        return is_dir or rel.name not in BROWSER_IGNORE_FILES


def _browser_rel_allowed(rel: Path) -> bool:
    """Whether a vault-relative path belongs in the read-only browser map."""
    return _VaultScan().allows_path(rel)


def _browser_stat(path: Path) -> tuple[int, int]:
    try:
        stat = path.stat()
        return stat.st_size, round(stat.st_mtime)
    except OSError:
        return 0, 0


# Raw link targets per note, keyed by absolute path and revalidated by
# (mtime_ns, size): a map rebuild re-reads only the notes that changed, instead
# of every Markdown file in the vault. Targets are stored unresolved because
# resolution depends on the whole inventory, which can change around a note.
_LINK_CACHE: dict[str, tuple] = {}
_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
_MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _note_link_targets(path: Path, stamp: tuple | None) -> list[tuple[str, bool]]:
    """[(raw target, is_markdown_link)] for one note, from cache when unchanged."""
    key = str(path)
    cached = _LINK_CACHE.get(key)
    if cached is not None and stamp is not None and cached[0] == stamp:
        return cached[1]
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    raws = [(m.group(1), False) for m in _WIKILINK_RE.finditer(content)]
    raws += [(m.group(1), True) for m in _MARKDOWN_LINK_RE.finditer(content)]
    if stamp is not None:
        _LINK_CACHE[key] = (stamp, raws)
    return raws


def _vault_map() -> dict:
    """Build the read-only graph/tree inventory for the active vault.

    Home.md is the graph root. The filesystem hierarchy is kept separate from
    authored Markdown links so the frontend can style and toggle them without
    losing the dependable folder skeleton.
    """
    root = VAULT_ROOT.resolve()
    home_path = root / "Home.md"
    home_size, home_modified = _browser_stat(home_path)
    home_id = "file:Home.md"
    nodes: list[dict] = [{
        "id": home_id,
        "path": "Home.md",
        "name": "Home.md",
        "kind": "home",
        "extension": ".md",
        "parent": "",
        "depth": 0,
        "size": home_size,
        "modified": home_modified,
        "preview_kind": "text" if home_path.is_file() else "none",
        "exists": home_path.is_file(),
        "children": 0,
        "folder_children": 0,
        "file_children": 0,
        "links": 0,
    }]
    edges: list[dict] = []
    node_by_id = {home_id: nodes[0]}
    path_to_id: dict[str, str] = {"home.md": home_id}
    file_stems: dict[str, list[str]] = {"home": [home_id]}
    file_names: dict[str, list[str]] = {"home.md": [home_id]}

    def add_child(parent_id: str, child: dict, edge_kind: str) -> None:
        nodes.append(child)
        node_by_id[child["id"]] = child
        path_to_id[child["path"].lower()] = child["id"]
        edges.append({"source": parent_id, "target": child["id"], "kind": edge_kind})
        parent = node_by_id[parent_id]
        parent["children"] += 1
        if child["kind"] == "folder":
            parent["folder_children"] += 1
        else:
            parent["file_children"] += 1

    scan = _VaultScan(root)
    stamps: dict[str, tuple[int, int]] = {}   # md path -> (mtime_ns, size) for the link cache

    def walk(directory: str, parts: tuple, parent_id: str) -> None:
        # os.scandir rather than Path.iterdir: each entry carries its type (and
        # on Windows its stat) from the directory listing, so a ~13k-entry vault
        # isn't paying two extra stat calls and a relative_to() per entry.
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except OSError:
            return
        directories, files = [], []
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    directories.append(entry)
                elif entry.is_file():
                    files.append(entry)
            except OSError:
                continue
        directories.sort(key=lambda e: e.name.lower())
        files.sort(key=lambda e: e.name.lower())
        for child_dir in directories:
            rel_parts = parts + (child_dir.name,)
            if scan.skips(rel_parts, True):
                continue
            path = "/".join(rel_parts)
            node_id = f"folder:{path}"
            try:
                modified = round(child_dir.stat().st_mtime)
            except OSError:
                modified = 0
            node = {
                "id": node_id, "path": path, "name": child_dir.name,
                "kind": "folder", "extension": "", "parent": parent_id,
                "depth": len(rel_parts), "size": 0, "modified": modified,
                "preview_kind": "none", "exists": True, "children": 0,
                "folder_children": 0, "file_children": 0, "links": 0,
            }
            add_child(parent_id, node, "branch" if parent_id == home_id else "contains")
            walk(child_dir.path, rel_parts, node_id)
        for child_file in files:
            name = child_file.name
            rel_parts = parts + (name,)
            if ((not parts and name.lower() == "home.md") or scan.skips(rel_parts, False)
                    or name in BROWSER_IGNORE_FILES):
                continue
            path = "/".join(rel_parts)
            node_id = f"file:{path}"
            stem, ext = os.path.splitext(name)
            ext = ext.lower()
            try:
                st = child_file.stat()
                size, modified = st.st_size, round(st.st_mtime)
                if ext == ".md":
                    stamps[path] = (st.st_mtime_ns, st.st_size)
            except OSError:
                size, modified = 0, 0
            node = {
                "id": node_id, "path": path, "name": name,
                "kind": "file", "extension": ext,
                "parent": parent_id, "depth": len(rel_parts), "size": size,
                "modified": modified,
                "preview_kind": "text" if ext in BROWSER_TEXT_EXTS else
                                "image" if ext in BROWSER_IMAGE_EXTS else "none",
                "exists": True, "children": 0, "folder_children": 0,
                "file_children": 0, "links": 0,
            }
            add_child(parent_id, node, "branch" if parent_id == home_id else "contains")
            file_stems.setdefault(stem.lower(), []).append(node_id)
            file_names.setdefault(name.lower(), []).append(node_id)

    walk(str(root), (), home_id)

    def exact_target(candidate: str) -> str | None:
        candidate = posixpath.normpath(candidate.replace("\\", "/")).lstrip("/")
        if candidate in ("", ".", "..") or candidate.startswith("../"):
            return None
        for value in (candidate, candidate + ".md"):
            found = path_to_id.get(value.lower())
            if found:
                return found
        return None

    def resolve_link(source_path: str, raw: str, markdown: bool) -> str | None:
        target = urllib.parse.unquote(raw.strip())
        if not target or target.startswith("#"):
            return None
        if markdown:
            if target.startswith("<") and ">" in target:
                target = target[1:target.index(">")]
            else:
                target = re.sub(r"\s+[\"'].*$", "", target).strip()
            if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("//"):
                return None
        else:
            target = target.split("|", 1)[0].strip()
        target = target.split("#", 1)[0].strip().replace("\\", "/")
        if not target:
            return None

        source_dir = posixpath.dirname(source_path)
        # Standard Markdown paths are source-relative. Explicit wikilink paths
        # are traditionally vault-relative, but same-folder remains a useful
        # fallback for local vault conventions.
        candidates = []
        if markdown:
            candidates.extend((posixpath.join(source_dir, target), target))
        else:
            candidates.extend((target, posixpath.join(source_dir, target)))
        for candidate in candidates:
            found = exact_target(candidate)
            if found:
                return found

        key_name = posixpath.basename(target).lower()
        named = file_names.get(key_name, [])
        if len(named) == 1:
            return named[0]
        key_stem = Path(key_name).stem if "." in key_name else key_name
        stemmed = file_stems.get(key_stem, [])
        return stemmed[0] if len(stemmed) == 1 else None

    authored: set[tuple[str, str]] = set()
    for node in nodes:
        if node["extension"] != ".md" or not node["exists"]:
            continue
        source_path = node["path"]
        stamp = stamps.get(source_path)
        if stamp is None and node["kind"] == "home":
            try:
                st = (root / source_path).stat()
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
        raws = _note_link_targets(root / source_path, stamp)
        for raw, markdown in raws:
            target_id = resolve_link(source_path, raw, markdown=markdown)
            if target_id and target_id != node["id"]:
                authored.add((node["id"], target_id))
    # Forget notes that no longer exist so the cache can't grow without bound.
    live = {str(root / p) for p in stamps} | {str(root / "Home.md")}
    for key in [k for k in _LINK_CACHE if k not in live]:
        _LINK_CACHE.pop(key, None)

    for source, target in sorted(authored):
        edges.append({"source": source, "target": target, "kind": "link"})
        node_by_id[source]["links"] += 1
        node_by_id[target]["links"] += 1

    return {"root": home_id, "nodes": nodes, "edges": edges}


@app.route("/api/vault-map")
def api_vault_map():
    """The whole map in one response. Browse itself loads on demand through
    the routes below; this stays as the complete, uncached view."""
    return jsonify(_vault_map())


# ── Browse, on demand ───────────────────────────────────────────────────────
# The full map is tens of thousands of nodes on a real vault, while Browse
# shows the few dozen under the folders you have open. So the server keeps the
# whole inventory (rebuilt only when the live-sync fingerprint moves; unchanged
# notes reuse their parsed links) and the page asks for slices: the folders it
# has open, search hits, the note-link list, and the folder list for Move.
_MAP_LOCK = threading.Lock()
_MAP_CACHE: dict = {"key": None, "value": None}
VAULT_SEARCH_LIMIT = 300
VAULT_SLICE_MAX_IDS = 2000
# How old a fingerprint the inventory trusts. The page's live-sync poll
# refreshes it every few seconds and learns of a change *from* that refresh, so
# a slice requested on its heels sees the new hash; expanding a folder in
# between reuses it instead of walking the vault again. Writes this server
# makes call _vault_changed(), and a manual Refresh asks for `fresh`.
VAULT_INVENTORY_REVISION_AGE = 10.0


def _vault_inventory(fresh: bool = False) -> dict:
    """The full map plus lookup indexes, cached against the vault fingerprint."""
    rev = _vault_revision(0.0 if fresh else VAULT_INVENTORY_REVISION_AGE)
    key = (str(VAULT_ROOT), rev["tree"], rev["notes"])
    with _MAP_LOCK:
        if _MAP_CACHE["key"] == key:
            return _MAP_CACHE["value"]
        data = _vault_map()
        children: dict[str, list[dict]] = {}
        for node in data["nodes"]:
            if node["parent"]:
                children.setdefault(node["parent"], []).append(node)
        value = {
            "root": data["root"],
            "nodes": data["nodes"],
            "by_id": {node["id"]: node for node in data["nodes"]},
            "children": children,
            "links": [[e["source"], e["target"]] for e in data["edges"] if e["kind"] == "link"],
        }
        _MAP_CACHE.update(key=key, value=value)
        return value


def _id_list(value) -> list[str] | None:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > VAULT_SLICE_MAX_IDS or \
            not all(isinstance(v, str) for v in value):
        return None
    return value


@app.route("/api/vault-map/slice", methods=["POST"])
def api_vault_map_slice():
    """Home, the top level, and the children of each requested open folder.

    `open` lists folder ids whose contents the page shows; `keep` lists extra
    node ids to include (the selection) so a refresh doesn't drop them. Open
    ids that no longer exist come back in `missing` so the page stops asking."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Provide the open folders."}), 400
    open_ids, keep_ids = _id_list(data.get("open")), _id_list(data.get("keep"))
    if open_ids is None or keep_ids is None:
        return jsonify({"error": f"open and keep must be lists of at most {VAULT_SLICE_MAX_IDS} ids."}), 400
    inv = _vault_inventory(fresh=data.get("fresh") is True)
    by_id, children, root = inv["by_id"], inv["children"], inv["root"]
    picked: dict[str, dict] = {root: by_id[root]}
    for child in children.get(root, []):
        picked.setdefault(child["id"], child)
    loaded, missing = [], []
    for folder_id in dict.fromkeys(open_ids):
        if folder_id == root:
            continue
        folder = by_id.get(folder_id)
        if folder is None or folder["kind"] != "folder":
            missing.append(folder_id)
            continue
        loaded.append(folder_id)
        picked.setdefault(folder_id, folder)
        for child in children.get(folder_id, []):
            picked.setdefault(child["id"], child)
    for node_id in keep_ids:
        if node_id in by_id:
            picked.setdefault(node_id, by_id[node_id])
    return jsonify({"root": root, "total": len(inv["nodes"]), "nodes": list(picked.values()),
                    "loaded": loaded, "missing": missing})


@app.route("/api/vault-links")
def api_vault_links():
    """Every authored note link as [source id, target id]."""
    return jsonify({"links": _vault_inventory()["links"]})


@app.route("/api/vault-search")
def api_vault_search():
    """Name/path matches across the whole map, each with its ancestor folders
    so the tree can show where it lives. Capped at VAULT_SEARCH_LIMIT."""
    query = (request.args.get("q") or "").strip().lower()
    if not query:
        return jsonify({"query": "", "matches": [], "nodes": [], "total": 0})
    inv = _vault_inventory()
    by_id = inv["by_id"]
    hits = [n for n in inv["nodes"] if query in n["name"].lower() or query in n["path"].lower()]
    nodes: dict[str, dict] = {}
    for node in hits[:VAULT_SEARCH_LIMIT]:
        current = node
        while current is not None and current["id"] not in nodes:
            nodes[current["id"]] = current
            current = by_id.get(current["parent"]) if current["parent"] else None
    return jsonify({"query": query, "matches": [n["id"] for n in hits[:VAULT_SEARCH_LIMIT]],
                    "nodes": list(nodes.values()), "total": len(hits)})


@app.route("/api/vault-folders")
def api_vault_folders():
    """Every mapped folder path, for the inspector's Move-to-folder list."""
    return jsonify({"folders": sorted((n["path"] for n in _vault_inventory()["nodes"]
                                       if n["kind"] == "folder"), key=str.lower)})


_VAULT_STARS_LOCK = threading.Lock()


def _vault_star_namespace() -> str:
    return hashlib.sha256(os.path.normcase(str(VAULT_ROOT.resolve())).encode()).hexdigest()[:24]


def _vault_star_available(relative: str) -> bool:
    root = VAULT_ROOT.resolve()
    try:
        target = (root / relative).resolve()
        return target.is_relative_to(root) and target.is_dir() and _browser_rel_allowed(Path(relative))
    except (OSError, ValueError):
        return False


@app.route("/api/vault-stars", methods=["GET", "POST"])
def api_vault_stars():
    """Saved folder shortcuts for this vault, independent of the desktop port."""
    namespace = _vault_star_namespace()
    with _VAULT_STARS_LOCK:
        stored = config.load().get("vault_starred_folders", {})
        folders = list(stored.get(namespace, []))
        if request.method == "POST":
            data = request.get_json(silent=True)
            if not isinstance(data, dict) or not isinstance(data.get("starred"), bool):
                return jsonify({"error": "Provide a folder path and starred boolean."}), 400
            try:
                relative = config.starred_folder_path(data.get("path"))
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
            if data["starred"] and not _vault_star_available(relative):
                return jsonify({"error": "Choose a folder visible in the vault map."}), 400
            folders = [folder for folder in folders if folder != relative]
            if data["starred"]:
                folders.append(relative)
            try:
                config.update({"vault_starred_folders": {**stored, namespace: folders}})
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
        return jsonify({"folders": [{"id": "folder:" + folder, "path": folder,
                                      "name": folder.rsplit("/", 1)[-1],
                                      "available": _vault_star_available(folder)} for folder in folders],
                        "revision": config.vault_stars_revision()})


@app.route("/api/vault-preview")
def api_vault_preview():
    root = VAULT_ROOT.resolve()
    rel_text = request.args.get("path", "").replace("\\", "/").strip("/")
    if not rel_text:
        return jsonify({"error": "file path required"}), 400
    target = (root / rel_text).resolve()
    if target != root and root not in target.parents:
        return jsonify({"error": "path outside vault"}), 400
    if not target.is_file():
        return jsonify({"error": "file not found"}), 404
    try:
        rel = target.relative_to(root)
    except ValueError:
        return jsonify({"error": "path outside vault"}), 400
    if not _browser_rel_allowed(rel) and rel.as_posix().lower() != "home.md":
        return jsonify({"error": "file is excluded from browser"}), 404

    kind = _browser_preview_kind(target)
    if kind == "none":
        return jsonify({"error": "preview unavailable for this file type"}), 415
    if kind == "image":
        response = send_file(
            target,
            mimetype=mimetypes.guess_type(target.name)[0] or "application/octet-stream",
            conditional=True,
            max_age=0,
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    try:
        with target.open("rb") as preview_file:
            data = preview_file.read(BROWSER_PREVIEW_BYTES + 1)
    except OSError:
        return jsonify({"error": "could not read file"}), 404
    truncated = len(data) > BROWSER_PREVIEW_BYTES
    text = data[:BROWSER_PREVIEW_BYTES].decode("utf-8", errors="replace")
    response = app.response_class(text, mimetype="text/plain")
    response.headers["X-Preview-Truncated"] = "1" if truncated else "0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _launch_default_app(target: Path) -> None:
    """Hand a path to the OS launcher. No shell — the handler is chosen by the
    desktop environment, never by a command string we build."""
    if sys.platform == "win32":
        os.startfile(str(target))  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


def _reveal_in_file_manager(target: Path) -> None:
    """Show a path in Explorer/Finder: a folder opens itself, a file opens its
    parent with the file selected (Linux has no portable select, so it opens
    the parent). No shell; Windows paths can't contain a quote, so the quoted
    /select argument is safe to assemble."""
    if target.is_dir():
        _launch_default_app(target)
    elif sys.platform == "win32":
        subprocess.Popen(f'explorer /select,"{target}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target.parent)])


@app.route("/api/vault-open", methods=["POST"])
def api_vault_open():
    """Hand a vault file (or folder) to this machine's default application.

    Powers double-click and "Open" in Browse; `reveal: true` shows it in the
    file manager instead (inspector button + tree right-click). Same resolution + traversal + browser-filter
    guards as /api/vault-preview, so only paths the map already exposes can be
    opened; the launch itself is fire-and-forget (the OS picks the handler, we
    never build a shell command from the path). Local, single-user trust model —
    same as /api/pick-folder."""
    root = VAULT_ROOT.resolve()
    data = request.get_json(silent=True) or {}
    rel_text = (data.get("path") or "").replace("\\", "/").strip("/")
    if not rel_text:
        return jsonify({"error": "file path required"}), 400
    target = (root / rel_text).resolve()
    if target != root and root not in target.parents:
        return jsonify({"error": "path outside vault"}), 400
    if not target.exists():
        return jsonify({"error": "file not found"}), 404
    try:
        rel = target.relative_to(root)
    except ValueError:
        return jsonify({"error": "path outside vault"}), 400
    if not _browser_rel_allowed(rel) and rel.as_posix().lower() != "home.md":
        return jsonify({"error": "file is excluded from browser"}), 404

    try:
        if data.get("reveal") is True:
            _reveal_in_file_manager(target)
        else:
            _launch_default_app(target)
    except OSError as e:
        return jsonify({"error": f"Could not open that file: {e}"}), 500
    return jsonify({"opened": rel.as_posix()})


def _rel_time(epoch: float) -> str:
    """Human 'time since' for a file mtime — coarse, no external deps."""
    delta = max(0.0, time.time() - epoch)
    if delta < 90:
        return "just now"
    if delta < 3600:
        m = int(delta // 60)
        return f"{m} min ago"
    if delta < 86400:
        h = int(delta // 3600)
        return f"{h} hour{'s' if h != 1 else ''} ago"
    days = int(delta // 86400)
    if days == 1:
        return "yesterday"
    if days < 7:
        return f"{days} days ago"
    if days < 30:
        w = days // 7
        return f"{w} week{'s' if w != 1 else ''} ago"
    mo = days // 30
    return f"{mo} month{'s' if mo != 1 else ''} ago"


@app.route("/api/recent-folders")
def api_recent_folders():
    """Folders worked in most recently, ranked by the newest note mtime inside
    them. Groups notes by their immediate containing folder (loose vault-root
    notes are skipped — those aren't a folder to 'work in')."""
    root = VAULT_ROOT.resolve()
    folders: dict[str, dict] = {}
    for md_file in root.rglob("*.md"):
        rel = md_file.relative_to(root)
        if any(part in IGNORE_DIRS for part in rel.parts):
            continue
        name = md_file.name.lower()
        if md_file.name in IGNORE_FILES or name.startswith("_context_") or name.startswith("readme"):
            continue
        parent = rel.parent
        if parent == Path("."):
            continue
        try:
            mtime = md_file.stat().st_mtime
        except OSError:
            continue
        # Group at project level: cap the key at the first two path segments so
        # deep vendored/resource subtrees roll up into their project instead of
        # flooding the list (e.g. research/RAG-pipelines/resources/... → research/RAG-pipelines).
        key_parts = parent.parts[:2]
        path = "/".join(key_parts)
        info = folders.get(path)
        if info is None:
            folders[path] = {
                "path": path,
                "name": key_parts[-1],
                "parent": "/".join(key_parts[:-1]),
                "mtime": mtime,
                "notes": 1,
            }
        else:
            info["notes"] += 1
            info["mtime"] = max(info["mtime"], mtime)

    items = sorted(folders.values(), key=lambda f: f["mtime"], reverse=True)[:6]
    for it in items:
        it["ago"] = _rel_time(it["mtime"])
        it["mtime"] = round(it["mtime"])
    return jsonify(items)


# ── Live vault freshness ─────────────────────────────────────────────────────
# The UI used to need a restart (or the manual Refresh) to notice that a note
# had been completed or edited on disk. It now polls a *fingerprint* of the
# vault rather than the data itself: one stat-only walk — no file reads, no
# YAML parsing — so a poll costs a fraction of /api/tasks and a small fraction
# of /api/vault-map, and the client only refetches when a hash actually moves.
#
# Two hashes, because the two expensive endpoints have different inputs:
#   notes → every .md the task loader / recent-folders / calendar can see,
#           as (relpath, mtime_ns, size): edits, adds, deletes, renames
#   tree  → the *structure* Browse lists (relpaths of its files and folders):
#           adds, deletes, renames, but not content edits
# A pure read moves neither.
#
# Known limit: the walk prunes hidden directories, so a note buried inside one
# (`.github/notes.md`) is not watched even though load_tasks' rglob would find
# it. Pruning is what keeps .git/ out of the walk; the Browse map already
# refuses to list those paths for the same reason.
_REVISION_TTL = 1.0          # seconds — collapses N polling tabs into one walk
VAULT_REVISION_POLL_MS = 4000
_REVISION_LOCK = threading.Lock()
_REVISION_CACHE: dict = {"at": 0.0, "value": None}


def _scan_vault_revision() -> dict:
    """Stat-only walk of the vault, hashed into a notes/tree revision pair."""
    root = VAULT_ROOT.resolve()
    scan = _VaultScan(root)
    notes = hashlib.blake2b(digest_size=16)
    tree = hashlib.blake2b(digest_size=16)
    note_files = tree_files = 0
    for dirpath, dirnames, filenames in os.walk(root):
        try:
            rel_dir = Path(dirpath).relative_to(root)
        except ValueError:  # a symlink walked us outside the vault
            dirnames[:] = []
            continue
        # Prune in place so we never descend into skipped trees: hidden ones
        # (.git/), IGNORE_DIRS, dependency trees, and the Browse ignore rules
        # (Settings patterns + project .gitignores). This is the whole reason
        # the walk is cheap, and it keeps the tree hash in step with the map.
        base = rel_dir.parts
        prefix = rel_dir.as_posix() + "/" if base else ""
        dirnames[:] = sorted(d for d in dirnames if not scan.skips(base + (d,), True))
        for d in dirnames:
            tree.update(f"{prefix}{d}/\n".encode("utf-8", "replace"))
        for fname in sorted(filenames):
            rel_posix = prefix + fname
            if fname.lower().endswith(".md"):
                try:
                    st = os.stat(os.path.join(dirpath, fname))
                except OSError:
                    continue  # vanished mid-walk; the next poll will settle it
                notes.update(f"{rel_posix}|{st.st_mtime_ns}|{st.st_size}\n"
                             .encode("utf-8", "replace"))
                note_files += 1
            # Structure only: a file's edits don't move `tree`, so an agent
            # rewriting source files doesn't make Browse remap every poll.
            # Note edits still reach the map through `notes` (links).
            if not scan.skips(base + (fname,), False) and fname not in BROWSER_IGNORE_FILES:
                tree.update(f"{rel_posix}\n".encode("utf-8", "replace"))
                tree_files += 1
    return {
        "notes": notes.hexdigest(),
        "tree": tree.hexdigest(),
        "note_files": note_files,
        "tree_files": tree_files,
        "poll_ms": VAULT_REVISION_POLL_MS,
    }


def _vault_revision(max_age: float = _REVISION_TTL) -> dict:
    """Cached vault fingerprint — recomputed once it is older than `max_age`."""
    now = time.time()
    root = str(VAULT_ROOT)
    with _REVISION_LOCK:
        cached = _REVISION_CACHE["value"]
        if (cached is not None and _REVISION_CACHE.get("root") == root
                and now - _REVISION_CACHE["at"] < max_age):
            return cached
        value = _scan_vault_revision()
        _REVISION_CACHE.update(at=now, value=value, root=root)
        return value


def _vault_changed() -> None:
    """Drop the memoized fingerprint and map after a write this server made
    (move, upload, new project, ignore-rule change), so the client's immediate
    refetch sees it instead of a snapshot up to _REVISION_TTL old."""
    with _REVISION_LOCK:
        _REVISION_CACHE.update(at=0.0, value=None)
    with _MAP_LOCK:
        _MAP_CACHE.update(key=None, value=None)


@app.route("/api/vault-revision")
def api_vault_revision():
    # The to-do store rides along on the same poll rather than getting a second
    # one: chat and agents append to it out of band, so the To-do view has to
    # notice writes it didn't make. todos.revision() is a single stat (no read,
    # no parse) and sits outside the cached vault walk, which stays purely about
    # the vault so a to-do write can never invalidate the expensive scan.
    return jsonify(dict(_vault_revision(), stars=config.vault_stars_revision(), todos=todos.revision(),
                        quests=quests.revision(), schedule=schedule.revision()))


def _price_for(model: str) -> tuple[float, float, float, float] | None:
    m = (model or "").lower()
    if "opus" in m:
        return MODEL_PRICING["opus"]
    if "haiku" in m:
        return MODEL_PRICING["haiku"]
    if "sonnet" in m:
        return MODEL_PRICING["sonnet"]
    return None


def _local_day(ts: str) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return ts[:10]


# Rolling windows for the Claude usage bars. Claude Code keeps no plan-quota
# data in its transcripts (/usage asks the server), so these bars fill against
# the heaviest window this machine has actually recorded rather than a real
# subscription limit. Labelled as such in the UI. They are the fallback when
# CLAUDE_RATE_LIMITS_FILE (below) is missing.
LIMIT_WINDOWS = (
    ("session", "Session (5h)", 5 * 3600),
    ("weekly", "Week (7d)", 7 * 86400),
)


def _epoch(ts: str) -> float:
    """Epoch seconds for a transcript timestamp; 0.0 when unparseable."""
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _iso_local(epoch: float) -> str | None:
    """Local-time ISO string, or None — Windows rejects out-of-range epochs."""
    if not epoch:
        return None
    try:
        return datetime.fromtimestamp(epoch).astimezone().isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _rolling_limits(events: list[tuple[float, int]], now: float) -> list[dict]:
    """Current vs. peak token load for each rolling window.

    `events` is (epoch_seconds, tokens) per billed message. For every window we
    report the tokens spent in the trailing span and the largest amount ever
    spent in an equally long span. The peak is found by sliding a window whose
    right edge sits on each event, which is always >= the current trailing
    total, so the bar can never exceed 100%.
    """
    events = sorted(events)
    out = []
    for key, label, span in LIMIT_WINDOWS:
        cutoff = now - span
        used = sum(tok for ts, tok in events if ts > cutoff)
        peak = 0
        peak_at = 0.0
        left = 0
        running = 0
        for ts, tok in events:
            running += tok
            while events[left][0] <= ts - span:
                running -= events[left][1]
                left += 1
            if running > peak:
                peak, peak_at = running, ts
        out.append({
            "key": key,
            "label": label,
            "window_seconds": span,
            "used_tokens": used,
            "peak_tokens": peak,
            "used_percent": round(used * 100 / peak, 1) if peak else 0.0,
            "peak_ended_at": _iso_local(peak_at),
        })
    return out


def load_usage(days: int = 14) -> dict:
    """Aggregate Claude Code token usage from local session transcripts."""
    if not CLAUDE_PROJECTS_DIR.is_dir():
        return {"available": False}

    seen: set[tuple] = set()
    totals = {"input": 0, "output": 0, "cache_creation": 0, "cache_read": 0, "cost": 0.0}
    today_iso = date.today().isoformat()
    today = {"total": 0, "cost": 0.0}
    by_model: dict[str, dict] = {}
    by_day: dict[str, int] = {}
    events: list[tuple[float, int]] = []
    messages = 0
    sessions = 0

    for jf in CLAUDE_PROJECTS_DIR.rglob("*.jsonl"):
        sessions += 1
        try:
            lines = jf.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            usage = msg.get("usage")
            if not isinstance(usage, dict):
                continue

            mid = msg.get("id")
            key = (mid, obj.get("requestId"))
            if mid and key in seen:
                continue
            if mid:
                seen.add(key)

            inp = int(usage.get("input_tokens") or 0)
            out = int(usage.get("output_tokens") or 0)
            cc = int(usage.get("cache_creation_input_tokens") or 0)
            cr = int(usage.get("cache_read_input_tokens") or 0)
            row_total = inp + out + cc + cr
            if row_total == 0:
                continue

            model = str(msg.get("model") or "unknown")
            price = _price_for(model)
            cost = (
                inp / 1e6 * price[0]
                + out / 1e6 * price[1]
                + cc / 1e6 * price[2]
                + cr / 1e6 * price[3]
            ) if price else 0.0

            messages += 1
            totals["input"] += inp
            totals["output"] += out
            totals["cache_creation"] += cc
            totals["cache_read"] += cr
            totals["cost"] += cost

            stamp = obj.get("timestamp", "")
            when = _epoch(stamp)
            if when:
                events.append((when, row_total))
            day = _local_day(stamp)
            if day:
                by_day[day] = by_day.get(day, 0) + row_total
            if day == today_iso:
                today["total"] += row_total
                today["cost"] += cost

            m = by_model.setdefault(model, {"model": model, "total": 0, "cost": 0.0, "messages": 0})
            m["total"] += row_total
            m["cost"] += cost
            m["messages"] += 1

    totals["total"] = totals["input"] + totals["output"] + totals["cache_creation"] + totals["cache_read"]

    window = [(date.today() - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    daily = [{"day": d, "total": by_day.get(d, 0)} for d in window]

    return {
        "available": True,
        "totals": totals,
        "today": today,
        "messages": messages,
        "sessions": sessions,
        "by_model": sorted(by_model.values(), key=lambda x: x["total"], reverse=True),
        "by_day": daily,
        "limits": _rolling_limits(events, time.time()),
    }


# Real plan limits. Claude Code passes `rate_limits` (five_hour / seven_day,
# each with used_percentage and resets_at) to the status-line command on every
# refresh for Pro/Max accounts; ~/.claude/statusline-command.sh saves that block
# here as {"updated_at": epoch, "rate_limits": {...}}. It only updates while a
# Claude Code session is open, so the UI shows its age.
CLAUDE_RATE_LIMITS_FILE = Path.home() / ".claude" / "rate_limits.json"
CLAUDE_RATE_WINDOWS = (("five_hour", "5-hour limit"), ("seven_day", "Weekly limit"))


def load_claude_rate_limits() -> dict:
    """Latest Claude plan-limit snapshot saved by the status line, if any."""
    try:
        data = json.loads(CLAUDE_RATE_LIMITS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"available": False, "windows": []}
    raw = data.get("rate_limits") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {"available": False, "windows": []}
    now = time.time()
    windows = []
    for key, label in CLAUDE_RATE_WINDOWS:
        win = raw.get(key)
        if not isinstance(win, dict):
            continue
        try:
            used = float(win.get("used_percentage") or 0)
        except (TypeError, ValueError, OverflowError):
            used = 0.0
        resets_at = _usage_int(win.get("resets_at")) or None
        windows.append({
            "kind": key,
            "label": label,
            "used_percent": max(0.0, min(100.0, used)),
            "resets_at": resets_at,
            # The window rolled over after the snapshot, so its % is outdated.
            "expired": bool(resets_at and resets_at <= now),
        })
    updated = _usage_int(data.get("updated_at"))
    return {
        "available": bool(windows),
        "windows": windows,
        "updated_at": _iso_local(updated),
        "age_seconds": max(0, int(now - updated)) if updated else None,
    }


def _usage_int(value) -> int:
    """Best-effort non-negative integer for evolving local transcript schemas."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _codex_rate_windows(rate_limits: dict) -> list[dict]:
    windows = []
    for key in ("primary", "secondary"):
        raw = rate_limits.get(key)
        if not isinstance(raw, dict):
            continue
        minutes = _usage_int(raw.get("window_minutes"))
        if minutes == 300:
            label = "5-hour limit"
        elif minutes == 10080:
            label = "Weekly limit"
        elif minutes and minutes % 1440 == 0:
            label = f"{minutes // 1440}-day limit"
        elif minutes and minutes % 60 == 0:
            label = f"{minutes // 60}-hour limit"
        else:
            label = f"{minutes}-minute limit" if minutes else key.title()
        try:
            used = float(raw.get("used_percent") or 0)
        except (TypeError, ValueError, OverflowError):
            used = 0.0
        windows.append({
            "kind": key,
            "label": label,
            "used_percent": max(0.0, min(100.0, used)),
            "window_minutes": minutes,
            "resets_at": _usage_int(raw.get("resets_at")) or None,
        })
    return windows


def load_codex_usage(days: int = 14) -> dict:
    """Aggregate observed Codex usage without reading conversation content.

    token_count.total_token_usage is cumulative within a session. Turning each
    snapshot into a positive delta keeps the daily chart correct even when a
    session crosses midnight, while summing to the final session total.
    """
    if not CODEX_SESSIONS_DIR.is_dir():
        return {"available": False, "source": "~/.codex/sessions"}

    fields = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
              "output_tokens", "reasoning_output_tokens", "total_tokens")
    totals = {key: 0 for key in fields}
    today_iso = date.today().isoformat()
    today = {"total": 0}
    by_day: dict[str, int] = {}
    by_model: dict[str, dict] = {}
    sessions = 0
    requests = 0
    latest_rate: dict | None = None
    latest_rate_ts = ""
    latest_session: dict | None = None
    latest_session_ts = ""

    for jf in CODEX_SESSIONS_DIR.rglob("*.jsonl"):
        previous = {key: 0 for key in fields}
        model = "unknown"
        has_usage = False
        try:
            lines = jf.open("r", encoding="utf-8", errors="ignore")
        except OSError:
            continue
        with lines:
            for line in lines:
                # Avoid decoding prompt/response/tool records entirely.
                if '"token_count"' not in line and '"turn_context"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                if obj.get("type") == "turn_context":
                    candidate = payload.get("model")
                    if isinstance(candidate, str) and candidate.strip():
                        model = candidate.strip()
                    continue
                if obj.get("type") != "event_msg" or payload.get("type") != "token_count":
                    continue
                info = payload.get("info")
                usage = info.get("total_token_usage") if isinstance(info, dict) else None
                if not isinstance(usage, dict):
                    continue

                timestamp = str(obj.get("timestamp") or "")
                last_usage = info.get("last_token_usage")
                context_window = _usage_int(info.get("model_context_window"))
                if (isinstance(last_usage, dict) and context_window
                        and timestamp >= latest_session_ts):
                    session_tokens = _usage_int(last_usage.get("total_tokens"))
                    if not session_tokens:
                        session_tokens = (
                            _usage_int(last_usage.get("input_tokens"))
                            + _usage_int(last_usage.get("output_tokens"))
                        )
                    latest_session = {
                        "used_tokens": session_tokens,
                        "limit_tokens": context_window,
                        "remaining_tokens": max(0, context_window - session_tokens),
                        "used_percent": min(100.0, session_tokens * 100 / context_window),
                        "model": model,
                        "updated_at": timestamp or None,
                    }
                    latest_session_ts = timestamp

                current = {key: _usage_int(usage.get(key)) for key in fields}
                delta = {
                    key: (current[key] - previous[key]
                          if current[key] >= previous[key] else current[key])
                    for key in fields
                }
                previous = current
                row_total = delta["total_tokens"]
                if not row_total:
                    row_total = delta["input_tokens"] + delta["output_tokens"]
                if row_total:
                    has_usage = True
                    requests += 1
                    for key in fields:
                        totals[key] += delta[key]
                    if not delta["total_tokens"]:
                        totals["total_tokens"] += row_total
                    day = _local_day(str(obj.get("timestamp") or ""))
                    if day:
                        by_day[day] = by_day.get(day, 0) + row_total
                    if day == today_iso:
                        today["total"] += row_total
                    item = by_model.setdefault(
                        model, {"model": model, "total": 0, "requests": 0}
                    )
                    item["total"] += row_total
                    item["requests"] += 1

                rate_limits = payload.get("rate_limits")
                if isinstance(rate_limits, dict) and timestamp >= latest_rate_ts:
                    latest_rate = rate_limits
                    latest_rate_ts = timestamp
        if has_usage:
            sessions += 1

    window = [(date.today() - timedelta(days=i)).isoformat()
              for i in range(days - 1, -1, -1)]
    rate_limits = {
        "plan_type": str((latest_rate or {}).get("plan_type") or ""),
        "windows": _codex_rate_windows(latest_rate or {}),
        "updated_at": latest_rate_ts or None,
    }
    return {
        "available": bool(sessions or latest_rate),
        "source": "~/.codex/sessions",
        "totals": totals,
        "today": today,
        "sessions": sessions,
        "requests": requests,
        "by_model": sorted(by_model.values(), key=lambda row: row["total"], reverse=True),
        "by_day": [{"day": day, "total": by_day.get(day, 0)} for day in window],
        "session_limit": latest_session,
        "rate_limits": rate_limits,
    }


@app.route("/api/usage")
def api_usage():
    claude = load_usage()
    claude["rate_limits"] = load_claude_rate_limits()
    chatgpt = load_codex_usage()
    # Preserve the original Claude fields for older clients while adding
    # provider-specific payloads for the expanded Overview.
    return jsonify({
        **claude,
        "available": bool(claude.get("available") or chatgpt.get("available")),
        "claude": claude,
        "chatgpt": chatgpt,
    })


# ── Home-page briefing: tech news + job openings ────────────────────────────
#
# All fetched with stdlib only (urllib + xml.etree + json); no API keys. These
# are slow, rate-limited network calls, so the result is cached in-process with
# a TTL — that cache IS the "routine". The first request after the TTL expires
# triggers a refresh; everything in between is served from memory. Every source
# is wrapped so one dead feed degrades to a skipped section, never a 500.

def _news_ttl() -> int:
    """Briefing cache TTL, seconds — env → Settings store → 30 min default."""
    try:
        return int(config.value("news_ttl", "NEWS_TTL", "1800"))
    except ValueError:
        return 1800


_HTTP_TIMEOUT = 6
_UA = "WorkVaultDashboard/1.0 (+local)"
_NEWS_CACHE = {"data": None, "ts": 0.0}
_NEWS_LOCK = threading.Lock()


def _http_get(url: str, accept: str = "*/*") -> bytes:
    # gzip is requested explicitly (urllib won't): the community listing feeds
    # are ~10MB of JSON raw and ~1.5MB compressed, fetched once per TTL.
    req = urllib.request.Request(url, headers={
        "User-Agent": _UA, "Accept": accept, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
        body = resp.read()
        if "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
            body = gzip.decompress(body)
        return body


def _localname(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _parse_feed(xml_bytes: bytes, limit: int) -> list[dict]:
    """Parse RSS <item> or Atom <entry> into [{title, url, time}], namespace-agnostic."""
    root = ET.fromstring(xml_bytes)
    items = [e for e in root.iter() if _localname(e.tag) in ("item", "entry")]
    out = []
    for it in items[:limit]:
        title = ""
        url = ""
        ts = ""
        for child in it:
            ln = _localname(child.tag)
            if ln == "title" and child.text:
                title = child.text.strip()
            elif ln == "link":
                href = child.get("href")  # Atom
                if href:
                    url = href
                elif child.text:  # RSS
                    url = child.text.strip()
            elif ln in ("pubDate", "published", "updated") and child.text and not ts:
                ts = child.text.strip()
        if title:
            out.append({"title": title, "url": url, "time": ts})
    return out


def _fetch_rss_group(feeds, limit) -> tuple[list[dict], list[str]]:
    items, errors = [], []
    for source, url in feeds:
        try:
            for it in _parse_feed(_http_get(url, "application/rss+xml, application/xml, */*"), limit):
                it["source"] = source
                items.append(it)
        except Exception as e:  # noqa: BLE001 — one bad feed shouldn't sink the panel
            errors.append(f"{source}: {type(e).__name__}")
    return items, errors


def _resolve_profile() -> dict:
    """The effective jobs/news profile: the user's saved personalization
    (config) overlaid on the shipped news_sources defaults. Every field is
    concrete here so the scorer/fetchers never re-read config mid-pass.

    Returns {interests: {bucket: [kw]}, locations: [str], stage: str,
    boards: [token], feeds: [(name,url)], community: [(label,url)],
    buzz: bool, show_jobs: bool, show_news: bool}.
    """
    p = config.personalization()
    picked = [b for b in (p.get("job_interests") or []) if b in news_sources.INTEREST_KEYWORDS]
    interests = ({b: news_sources.INTEREST_KEYWORDS[b] for b in picked}
                 if picked else dict(news_sources.INTEREST_KEYWORDS))
    locations = [s.lower() for s in (p.get("job_locations") or news_sources.PREFERRED_LOCATIONS)]
    boards = list(p.get("job_boards") or news_sources.GREENHOUSE_BOARDS)
    feeds = ([(f.get("name") or "", f.get("url") or "") for f in p.get("news_feeds") if f.get("url")]
             if p.get("news_feeds") else list(news_sources.NEWS_FEEDS))
    stage = p.get("career_stage") or "any"
    # Which community feeds run is a function of the stage (a senior profile
    # fetches none), so an off-stage user never pays for a multi-MB download.
    community = opportunities.feeds_for_stage(stage) if p.get("job_community", True) else []
    return {
        "interests": interests,
        "locations": locations,
        "stage": stage,
        "boards": boards,
        "feeds": feeds,
        "community": community,
        "buzz": bool(p.get("job_buzz", True)),
        "show_jobs": p.get("show_jobs", True),
        "show_news": p.get("show_news", True),
    }


def _score_job(title: str, location: str, profile: dict) -> tuple[int, list[str]]:
    """Rank one posting against the resolved user profile.

    Returns (score, tags). Interest-bucket hits add points and a tag; the user's
    career stage boosts on-stage roles and penalizes off-stage ones (a student
    wants internships, a senior wants senior roles); a preferred location is a
    soft bonus. Score <= 0 means "not for you" and the posting is dropped by the
    caller. Title matching is word-bounded so short tokens (ml, ai) don't fire
    inside other words.
    """
    t = (title or "").lower()
    loc = (location or "").lower()
    tags: list[str] = []
    score = 0
    for bucket, kws in profile["interests"].items():
        if any(re.search(rf"\b{re.escape(kw)}\b", t) for kw in kws):
            tags.append(bucket)
            score += 3
    is_early = any(sig in t for sig in news_sources.EARLY_CAREER_SIGNALS)
    is_senior = any(sig in t for sig in news_sources.SENIOR_SIGNALS)
    stage = profile["stage"]
    if stage in ("student", "early"):
        if is_early:
            score += 5
            tags.insert(0, "Intern" if "intern" in t else "Early career")
        if is_senior:
            score -= 4
    elif stage == "senior":
        if is_senior:
            score += 4
            tags.insert(0, "Senior")
        if is_early:
            score -= 4
    elif stage == "mid":
        if is_senior:
            score -= 1
        if is_early:
            score -= 1
    else:  # "any" — light early-career nudge, no penalties
        if is_early:
            score += 2
            tags.insert(0, "Intern" if "intern" in t else "Early career")
    if any(p in loc for p in profile["locations"]):
        score += 1
    return score, tags


def _dedupe_jobs(pool: list[dict]) -> list[dict]:
    """Collapse the same role arriving from two sources, keeping the richer copy.

    A company on both a Greenhouse board and a community feed yields two rows for
    one job. The community copy wins because it carries `posted` — dropping it
    would throw away the freshness signal it exists to provide.
    """
    out: dict[tuple[str, str], dict] = {}
    for job in pool:
        key = ((job.get("company") or job.get("source") or "").strip().lower(),
               re.sub(r"\s+", " ", (job.get("title") or "")).strip().lower())
        prev = out.get(key)
        if prev is None or (not prev.get("posted") and job.get("posted")):
            out[key] = job
    return list(out.values())


def _spread_by_company(ranked: list[dict], limit: int) -> list[dict]:
    """Take the top `limit` postings, but no more than MAX_PER_COMPANY from any
    one employer while alternatives exist.

    The score tie-break interleaves by a posting's index within its own source,
    which held the line when the pool was a few hundred board rows. Against the
    community feeds it doesn't: a company with 40 matching roles occupies index
    7, 12, 15, 18 … and still takes four of the top slots in a single score band.
    A second pass backfills from the leftovers so a genuinely thin result set is
    never padded short just to honor the cap.
    """
    picked: list[dict] = []
    spill: list[dict] = []
    used: dict[str, int] = {}
    for job in ranked:
        key = (job.get("company") or job.get("source") or "").strip().lower()
        if used.get(key, 0) < news_sources.MAX_PER_COMPANY:
            used[key] = used.get(key, 0) + 1
            picked.append(job)
            if len(picked) == limit:
                return picked
        else:
            spill.append(job)
    return picked + spill[: limit - len(picked)]


def _fetch_jobs(profile: dict) -> tuple[list[dict], list[str]]:
    """Pull a wide pool of postings, score each against the resolved profile, drop
    the irrelevant ones, and return the top matches (best fit first).

    Three sources, deliberately complementary: company boards (deep on a few
    employers you named), community listing feeds (broad, and the only ones that
    date a posting — so "just opened" is knowable), and forum chatter (which of
    those employers people are actually talking about right now)."""
    pool, errors = [], []
    for board in profile["boards"]:
        try:
            raw = _http_get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")
            for job in json.loads(raw).get("jobs", [])[: news_sources.MAX_PER_BOARD]:
                pool.append({
                    "source": board,
                    "title": job.get("title", "").strip(),
                    "url": job.get("absolute_url", ""),
                    "location": (job.get("location") or {}).get("name", ""),
                })
        except Exception as e:  # noqa: BLE001
            errors.append(f"gh/{board}: {type(e).__name__}")
    for board in news_sources.LEVER_BOARDS:
        try:
            raw = _http_get(f"https://api.lever.co/v0/postings/{board}?mode=json")
            for job in json.loads(raw)[: news_sources.MAX_PER_BOARD]:
                cats = job.get("categories") or {}
                pool.append({
                    "source": board,
                    "title": job.get("text", "").strip(),
                    "url": job.get("hostedUrl", ""),
                    "location": cats.get("location", ""),
                })
        except Exception as e:  # noqa: BLE001
            errors.append(f"lever/{board}: {type(e).__name__}")

    # Community feeds: broad, dated, stage-gated (see _resolve_profile).
    if profile.get("community"):
        listings, e = opportunities.fetch_listings(profile["community"], _http_get)
        pool.extend(listings)
        errors.extend(e)
    pool = _dedupe_jobs(pool)

    # Forum chatter, matched against the companies already in the pool — the
    # popularity signal. Fetched after the pool exists so we only ever look for
    # companies that have an actual open posting to point at.
    mentions: dict[str, int] = {}
    if profile.get("buzz"):
        titles, e = opportunities.fetch_buzz(news_sources.BUZZ_FEEDS, _http_get)
        errors.extend(e)
        mentions = opportunities.company_mentions(
            titles, {j.get("company") or j.get("source") or "" for j in pool})

    now = time.time()
    for job in pool:
        job["score"], job["tags"] = _score_job(job["title"], job["location"], profile)
        bonus, extra = opportunities.signals(job, mentions, now)
        job["score"] += bonus
        job["tags"] = extra + job["tags"]
    matches = [j for j in pool if j["score"] > 0]
    # Number each posting within its own board (0,1,2,…) so we can break score
    # ties by round-robining across companies — keeps one board (e.g. Anthropic's
    # dozens of AI roles) from filling every slot while still honoring fit score.
    seen: dict[str, int] = {}
    for j in matches:
        seen[j["source"]] = j["occ"] = seen.get(j["source"], 0)
        seen[j["source"]] += 1
    # Best fit first; within a score, interleave boards (lower occ index first).
    # Fall back to the raw pool only if nothing scored (never empty for no reason).
    ranked = sorted(matches, key=lambda j: (-j["score"], j["occ"])) or pool
    top = _spread_by_company(ranked, news_sources.MAX_JOBS_SHOWN)
    for j in top:
        j.pop("occ", None)
        # The raw epoch is an internal ranking input; the UI wants "3d ago", so
        # send the age it would have to derive anyway (absent on board postings).
        posted = j.pop("posted", 0)
        if posted:
            j["age_days"] = max(0, int((now - posted) // 86400))
    return top, errors


def _build_briefing() -> dict:
    # (v1.23) The old "social" section (Bluesky + blog feeds) was replaced by the
    # Important-mail panel, which has its own endpoint: GET /api/mail/important.
    # (v1.33) Sources + scoring come from the resolved personalization profile.
    profile = _resolve_profile()
    news, e1 = (_fetch_rss_group(profile["feeds"], news_sources.MAX_PER_NEWS_FEED)
                if profile["show_news"] else ([], []))
    jobs, e2 = _fetch_jobs(profile) if profile["show_jobs"] else ([], [])
    return {
        "available": True,
        "fetched": datetime.now().astimezone().isoformat(timespec="seconds"),
        "news": news,
        "jobs": jobs,
        "show_news": profile["show_news"],
        "show_jobs": profile["show_jobs"],
        "errors": e1 + e2,
    }


def _profile_sig() -> str:
    """A stable fingerprint of the personalization that affects the briefing, so
    the TTL cache refreshes immediately when the user edits their profile."""
    return json.dumps(config.personalization(), sort_keys=True, ensure_ascii=False)


def load_briefing(force: bool = False) -> dict:
    """Return the cached briefing, refreshing if older than NEWS_TTL, if the
    personalization profile changed, or if forced."""
    sig = _profile_sig()
    with _NEWS_LOCK:
        fresh = (_NEWS_CACHE["data"] is not None
                 and (time.time() - _NEWS_CACHE["ts"]) < _news_ttl()
                 and _NEWS_CACHE.get("sig") == sig)
        if fresh and not force:
            return _NEWS_CACHE["data"]
    data = _build_briefing()  # network I/O outside the lock
    with _NEWS_LOCK:
        _NEWS_CACHE["data"] = data
        _NEWS_CACHE["ts"] = time.time()
        _NEWS_CACHE["sig"] = sig
    return data


@app.route("/api/news")
def api_news():
    return jsonify(load_briefing(force=request.args.get("refresh") == "1"))


# ── Projects & agents ───────────────────────────────────────────────────────

# Areas are the vault's real top-level folders — discovered, not hardcoded.
# One legacy short name survives so old agent prompts/API callers keep working.
AREA_ALIASES = {"internship": "internship-projects"}
# Folder-name → area-tag continuity: existing notes tag area/internship, not
# area/internship-projects, so new projects under that folder must match.
AREA_TAG_OVERRIDES = {"internship-projects": "internship"}
_AREA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,63}$")
PROJECT_SUBDIRS = ("code", "data", "notes", "research")


def _area_tag(folder: str) -> str:
    """Frontmatter tag value (`area/<tag>`) for a top-level area folder."""
    tag = re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-")
    return AREA_TAG_OVERRIDES.get(tag, tag)


def _safe_area(area: str) -> str:
    """Validate an area name and canonicalize it to a real top-level folder.

    New area names are lowercase. Accepts any sane folder name (created on
    demand); reuses an existing
    top-level folder case-insensitively so `projects` and `Projects` never
    end up side by side on a case-sensitive filesystem. Raises ValueError
    on anything empty, ignored, or path-shaped."""
    area = str(area or "").strip().lower()
    area = AREA_ALIASES.get(area.lower(), area)
    if not _AREA_NAME_RE.match(area):
        raise ValueError(
            "Area must be a plain folder name (letters, numbers, spaces, - or _)."
        )
    reserved = {d.lower() for d in IGNORE_DIRS} | {"external"}
    if area.lower() in reserved:
        raise ValueError(f"'{area}' is reserved and can't hold projects.")
    root = VAULT_ROOT.resolve()
    for existing in _subdirs(root):
        if existing.name.lower() == area.lower():
            area = existing.name
            break
    if (root / area).resolve().parent != root:
        raise ValueError("Resolved path escapes the vault.")
    return area


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _context_md(name: str, area: str, topic: str, deadline: str) -> str:
    """A clean _context_<slug>.md following the vault frontmatter schema."""
    return (
        "---\n"
        f"date: {date.today().isoformat()}\n"
        f"tags: [area/{area}, type/reference]\n"
        "status: active\n"
        f"topic: {json.dumps(str(topic or ''), ensure_ascii=False)}\n"
        f"deadline: {deadline}\n"
        "related: []\n"
        "---\n\n"
        f"# {name} — Context\n\n"
        "## Current state\n-\n\n"
        "## Active deliverable(s)\n-\n\n"
        "## Open questions\n-\n\n"
        "## Key people / resources\n-\n\n"
        "## Next deadline\n-\n"
    )


def _add_home_link(rel_context: str, name: str, topic: str) -> bool:
    """Append a wikilink to the new project under Home.md's '## Active' list.
    Best-effort — a failure here never fails the project creation."""
    home = VAULT_ROOT / "Home.md"
    if not home.is_file():
        return False
    try:
        lines = home.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    target = rel_context[:-3] if rel_context.endswith(".md") else rel_context
    bullet = f"- [[{target}|{name}]] — {topic or 'new project'}"
    for i, line in enumerate(lines):
        if line.strip().lower() == "## active":
            j = i + 1
            # advance past the existing bullets, stop at the blank line / next heading
            while j < len(lines) and lines[j].lstrip().startswith("- "):
                j += 1
            lines.insert(j, bullet)
            try:
                # newline="" — splitlines() already dropped the original
                # endings, so text mode would rewrite all of Home.md just to
                # insert one bullet.
                home.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="")
            except OSError:
                return False
            return True
    return False


def create_project_core(name: str, area: str, topic: str = "", deadline: str = "") -> dict:
    """Scaffold a project folder + context file and link it into Home.

    Shared by the HTTP route and the agent's create_project tool. Raises
    ValueError (with a user-facing message) on any bad input or conflict;
    returns the same dict the route hands back to the UI.
    """
    name = str(name or "").strip()
    topic = str(topic or "").strip()
    deadline = str(deadline or "").strip()

    if not name:
        raise ValueError("Project needs a name.")
    area = _safe_area(area)
    slug = _slugify(name)
    if not slug:
        raise ValueError("Name has no usable letters or numbers.")

    root = VAULT_ROOT.resolve()
    target = (root / area / slug).resolve()
    if root not in target.parents:
        raise ValueError("Resolved path escapes the vault.")
    if target.exists():
        raise ValueError(f"A project folder '{slug}' already exists under {area}.")

    try:
        for sub in PROJECT_SUBDIRS:
            (target / sub).mkdir(parents=True, exist_ok=True)
        context_name = f"_context_{slug}.md"
        (target / context_name).write_text(
            _context_md(name, _area_tag(area), topic, deadline), encoding="utf-8", newline=""
        )
    except OSError as e:
        raise ValueError(f"Couldn't create the project: {e}")

    rel_dir = target.relative_to(root).as_posix()
    rel_context = f"{rel_dir}/{context_name}"
    linked = _add_home_link(rel_context, name, topic)

    return {
        "ok": True,
        "path": rel_dir,
        "context_file": rel_context,
        "subdirs": list(PROJECT_SUBDIRS),
        "home_linked": linked,
    }


# ── External folders ─────────────────────────────────────────────────────────
# Folders that live outside the vault but that Regalia can work on. All context
# lives in the vault under external/<name>/ — the external folder itself is
# never scaffolded or restructured (that's the contract; see externals.py).

EXTERNAL_DIR_NAME = "external"


def _external_context_rel(name: str) -> str:
    return f"{EXTERNAL_DIR_NAME}/{name}/_context_{_slugify(name)}.md"


def _scaffold_external_context(name: str) -> tuple[str, bool]:
    """Create external/<name>/ + context note in the VAULT (never the external
    folder). Returns (rel_context_path, created). Best-effort by design."""
    root = VAULT_ROOT.resolve()
    rel = _external_context_rel(name)
    target = root / EXTERNAL_DIR_NAME / name
    context = root / rel
    # A pre-existing symlink/junction under external/ must not redirect this
    # vault-side write. Resolve both the directory and note before touching them.
    resolved_target = target.resolve()
    resolved_context = context.resolve()
    if (root not in resolved_target.parents
            or root not in resolved_context.parents
            or resolved_context.parent != resolved_target):
        raise OSError("The external context path resolves outside the vault.")
    if context.is_file():
        return rel, False
    target.mkdir(parents=True, exist_ok=True)
    context.write_text(
        _context_md(name, "external", "Connected external workspace", ""),
        encoding="utf-8",
        newline="",
    )
    return rel, True


@app.route("/api/external", methods=["GET", "POST"])
def api_external():
    if request.method == "GET":
        folders = externals.list_folders()
        for f in folders:
            rel = _external_context_rel(f["name"])
            f["context"] = rel if (VAULT_ROOT / rel).is_file() else ""
        return jsonify({"folders": folders})
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400
    try:
        entry = externals.add(data.get("name", ""), data.get("path", ""), VAULT_ROOT)
    except ValueError as e:
        status = 409 if "already connected" in str(e) else 400
        return jsonify({"error": str(e)}), status
    try:
        entry["context"], entry["context_created"] = _scaffold_external_context(
            entry["name"])
    except OSError as e:
        entry["context"], entry["context_created"] = "", False
        entry["warning"] = f"Connected, but couldn't write the context note: {e}"
    return jsonify(entry)


@app.route("/api/external/<name>", methods=["DELETE"])
def api_external_delete(name):
    if not externals.remove(name):
        return jsonify({"error": f"No external folder named '{name}'."}), 404
    # The vault-side context folder is the user's notes — deliberately kept.
    return jsonify({"ok": True, "kept_context": True})


# One Tk root at a time — tkinter isn't thread-safe, and the dev server serves
# each request on its own thread. A single local user clicking Browse never
# needs concurrency; the lock just makes an accidental double-click safe.
_PICK_LOCK = threading.Lock()


def _tk_pick_folder() -> str:
    """Native folder picker via tkinter (stdlib). Browser/dev fallback path.

    Created and destroyed inside the calling thread for a one-shot modal dialog;
    askdirectory runs its own local event loop, so no mainloop is needed.
    Returns '' if the user cancels."""
    import tkinter
    from tkinter import filedialog

    with _PICK_LOCK:
        root = tkinter.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            path = filedialog.askdirectory(title="Choose a folder to connect")
        finally:
            root.destroy()
    return path or ""


@app.route("/api/pick-folder", methods=["POST"])
def api_pick_folder():
    """Open a native folder picker on this machine and return the chosen path.

    Local-only convenience for the External-folders connect flow. Two backends:
    the pywebview window's native dialog when running as the desktop app, else a
    tkinter dialog in browser/dev mode. Returns {"path": ""} on cancel and
    {"unavailable": true} when no picker is available (the UI then falls back to
    manual entry). Never touches the registry — the returned path still goes
    through externals.add()'s validation on Connect."""
    # Desktop app: reuse the already-running native webview window. Its dialog
    # is dispatched to the GUI thread internally, so calling it here is safe.
    try:
        import webview  # optional dep; present only with pywebview installed
        have_window = bool(getattr(webview, "windows", None))
    except Exception:
        have_window = False
    if have_window:
        try:
            result = webview.windows[0].create_file_dialog(webview.FOLDER_DIALOG)
            return jsonify({"path": (result[0] if result else "")})
        except Exception as e:  # pragma: no cover - GUI backend specific
            return jsonify({"unavailable": True, "error": str(e)})

    # Browser/dev: fall back to a tkinter dialog in-process.
    try:
        return jsonify({"path": _tk_pick_folder()})
    except Exception as e:  # tkinter missing/headless
        return jsonify({"unavailable": True, "error": str(e)})


@app.route("/api/onboard/vault", methods=["POST"])
def api_onboard_vault():
    """First-run vault setup: point Regalia at the user's work vault, then mark
    onboarding complete. Two modes:

      • existing — adopt a folder the user already keeps notes in as the vault
        root. Regalia reads its organization as-is and adds NO scaffolding.
      • new — create a fresh vault folder (default name "RegaliaVault") inside a
        chosen destination and use that.

    Both just pin `vault_path` (+ `onboarded`) in the settings store. VAULT_ROOT
    is resolved once at startup, so the change only takes effect after a restart;
    `restart_required` in the response says whether one is needed. Local,
    single-user trust model — same as /api/pick-folder: the path is the user's
    own absolute path on this machine.
    """
    data = request.get_json(silent=True) or {}
    mode = (data.get("mode") or "").strip()
    raw = (data.get("path") or "").strip()
    if mode not in ("existing", "new"):
        return jsonify({"error": "mode must be 'existing' or 'new'."}), 400
    if not raw:
        return jsonify({"error": "Choose a folder first."}), 400
    try:
        chosen = Path(raw).expanduser()
    except (OSError, ValueError):
        return jsonify({"error": "That path isn't valid."}), 400

    if mode == "existing":
        if not chosen.is_dir():
            return jsonify({"error": "That folder doesn't exist."}), 400
        vault = chosen.resolve()
    else:  # new: chosen is the destination; make a vault folder inside it
        if not chosen.is_dir():
            return jsonify({"error": "That destination folder doesn't exist."}), 400
        # Keep the name a single safe folder component (no separators / traversal).
        name = re.sub(r"[^A-Za-z0-9 _-]", "-", (data.get("name") or "").strip()).strip(" .-")
        name = name or "RegaliaVault"
        vault = (chosen / name).resolve()
        if chosen.resolve() not in vault.parents:
            return jsonify({"error": "Invalid vault folder name."}), 400
        try:
            vault.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return jsonify({"error": f"Couldn't create the vault folder: {e}"}), 400

    try:
        config.update({"vault_path": str(vault), "onboarded": True})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify({
        "ok": True,
        "vault_path": str(vault),
        "restart_required": str(vault) != str(VAULT_ROOT.resolve()),
    })


@app.route("/api/project", methods=["POST"])
def api_create_project():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Project payload must be an object."}), 400
    try:
        result = create_project_core(
            data.get("name", ""),
            data.get("area", ""),
            data.get("topic", ""),
            data.get("deadline", ""),
        )
    except ValueError as e:
        msg = str(e)
        status = 409 if "already exists" in msg else 400
        return jsonify({"error": msg}), status
    _vault_changed()
    return jsonify(result)


# Live agent runs. Each run executes in a background thread and appends step
# events as it goes; the UI starts a run, gets a run_id, then polls status. The
# store is in-memory (single-user, local) and capped so it can't grow forever.
_RUNS: dict[str, dict] = {}
_RUNS_LOCK = threading.Lock()
_RUNS_MAX = 50


def _trim_runs_locked() -> None:
    """Keep all active runs plus the newest `_RUNS_MAX` terminal results."""
    finished = sorted(
        (value for value in _RUNS.values() if value["status"] != "running"),
        key=lambda value: value["started"],
    )
    for old in finished[:-_RUNS_MAX]:
        _RUNS.pop(old["id"], None)


def _emit_to(run_id: str):
    def emit(event):
        event = {**event, "ts": datetime.now().astimezone().isoformat(timespec="seconds")}
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
            if run is not None:
                run["steps"].append(event)
    return emit


def _run_worker(run_id: str, agent_id: str, task: str, tier: str, folder: str = "", model: str = ""):
    try:
        result = agent.run_agent(agent_id, task, tier, emit=_emit_to(run_id), folder=folder, model=model)
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
            if run is not None:
                run["status"] = "done"
                run["result"] = result
                _trim_runs_locked()
    except agent.AgentError as e:
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
            if run is not None:
                run["status"] = "error"
                run["error"] = e.message
                _trim_runs_locked()
    except Exception as e:  # noqa: BLE001 — never let a crash leave a run "running"
        with _RUNS_LOCK:
            run = _RUNS.get(run_id)
            if run is not None:
                run["status"] = "error"
                run["error"] = f"Unexpected error: {e}"
                _trim_runs_locked()


@app.route("/api/agents")
def api_agents():
    return jsonify({"agents": agent.list_agents()})


@app.route("/api/agent/run", methods=["POST"])
def api_agent_run():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Agent payload must be an object."}), 400
    agent_id = str(data.get("agent") or "").strip()
    task = str(data.get("task") or "").strip()
    tier = str(data.get("tier") or "").strip().lower()
    folder = str(data.get("folder") or "").replace("\\", "/").strip().strip("/")
    # Optional per-run model override. Account CLI tiers use it directly;
    # local/API tool-loop tiers also honor it when their picker exposes choices.
    raw_model = data.get("model")
    model = raw_model.strip() if (isinstance(raw_model, str) and raw_model.strip()) else ""
    if agent_id not in agent.AGENTS:
        return jsonify({"error": f"Unknown agent '{agent_id}'."}), 400
    if folder:
        if not agent.supports_folder(agent_id):
            return jsonify({"error": f"{agent.AGENTS[agent_id]['name']} has no filesystem tools."}), 400
        try:
            agent.resolve_scope(folder)
        except agent.AgentError as e:
            return jsonify({"error": e.message}), 400
    if tier and tier not in agent.AGENT_TIERS:
        return jsonify({
            "error": f"Tier '{tier}' cannot run agents. Use one of: "
                     f"{', '.join(agent.AGENT_TIERS)}."
        }), 400

    run_id = uuid.uuid4().hex[:12]
    run = {
        "id": run_id,
        "agent": agent_id,
        "name": agent.AGENTS[agent_id]["name"],
        "task": task,
        "tier": tier or agent.AGENTS[agent_id]["tier"],
        "folder": folder,
        "status": "running",
        "steps": [],
        "result": None,
        "error": None,
        "started": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    with _RUNS_LOCK:
        if any(value["status"] == "running" and value["agent"] == agent_id
               for value in _RUNS.values()):
            return jsonify({"error": f"{run['name']} is already running."}), 409
        _RUNS[run_id] = run
        _trim_runs_locked()

    threading.Thread(
        target=_run_worker, args=(run_id, agent_id, task, tier, folder, model), daemon=True
    ).start()
    return jsonify({"ok": True, "run_id": run_id, "agent": agent_id, "tier": run["tier"]})


@app.route("/api/agent/runs")
def api_agent_runs():
    """Light metadata for every stored run (no steps) — powers the running-agents
    sidebar and lets a reloaded page rediscover in-flight runs."""
    with _RUNS_LOCK:
        runs = [
            {k: r[k] for k in ("id", "agent", "name", "task", "tier", "folder", "status", "started")}
            for r in _RUNS.values()
        ]
    runs.sort(key=lambda r: r["started"], reverse=True)
    return jsonify({"runs": runs})


_ACTIVITY_WRITE_TOOLS = {
    "write_note", "write_file", "write", "edit", "multiedit",
    "notebookedit", "file_change", "files", "replace", "replace_in_file",
}
_ACTIVITY_FILE_CAPS = {"vault_read", "vault_write", "code_read", "code_write", "run_checks"}


def _activity_provider(tier: str) -> str:
    tier = str(tier or "").lower()
    if tier in ("smart", "claude"):
        return "anthropic"
    if tier in ("openai", "chatgpt"):
        return "openai"
    if tier in ("gemini", "vertex", "google"):
        return "google"
    return "local"


def _activity_vault_rel(scope: str, raw_path) -> str | None:
    """Normalize an agent tool path onto the active vault without escaping it."""
    text = str(raw_path or "").replace("\\", "/").strip().strip('"\'')
    if not text:
        return None
    root = VAULT_ROOT.resolve()
    candidate = Path(text).expanduser()
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(root)
        except (OSError, ValueError):
            return None
    else:
        clean_scope = str(scope or "").replace("\\", "/").strip("/")
        raw_normalized = posixpath.normpath(text)
        if raw_normalized == ".." or raw_normalized.startswith("../"):
            return None
        if clean_scope and (text == clean_scope or text.startswith(clean_scope + "/")):
            joined = text
        else:
            joined = posixpath.join(clean_scope, text)
        normalized = posixpath.normpath(joined).lstrip("/")
        if normalized in ("", ".", "..") or normalized.startswith("../"):
            return None
        rel = Path(normalized)
    if not _browser_rel_allowed(rel) and rel.as_posix().lower() != "home.md":
        return None
    return rel.as_posix()


def _activity_edit_paths(events: list[dict], scope: str) -> list[str]:
    paths: set[str] = set()
    for event in events:
        if event.get("type") != "tool":
            continue
        tool = str(event.get("tool") or "").split("__")[-1].lower()
        if tool not in _ACTIVITY_WRITE_TOOLS:
            continue
        tool_input = event.get("input") if isinstance(event.get("input"), dict) else {}
        raw_paths = [tool_input.get(key) for key in ("path", "file_path", "notebook_path")]
        if isinstance(tool_input.get("paths"), list):
            raw_paths = tool_input["paths"]
        for change in tool_input.get("changes") or []:
            if isinstance(change, dict):
                raw_paths.append(change.get("path") or change.get("file_path"))
        for raw in raw_paths:
            rel = _activity_vault_rel(scope, raw)
            if rel:
                paths.add(rel)
    return sorted(paths, key=str.lower)


def _vault_activity() -> dict:
    """Current folder/file activity for both classic runs and dispatch workers."""
    activities: list[dict] = []
    with _RUNS_LOCK:
        classic = [dict(run, steps=list(run.get("steps") or [])) for run in _RUNS.values()
                   if run.get("status") == "running"]
    for run in classic:
        folder = str(run.get("folder") or "").replace("\\", "/").strip("/")
        if folder.startswith("ext:") or (not folder and not agent.supports_folder(run.get("agent") or "")):
            continue
        activities.append({
            "id": f"run:{run['id']}",
            "name": run.get("name") or run.get("agent") or "Agent",
            "tier": run.get("tier") or "",
            "provider": _activity_provider(run.get("tier") or ""),
            "scope": folder,
            "editing_paths": _activity_edit_paths(run["steps"], folder),
            "source": "agent",
        })

    with _CHAT_STREAMS_LOCK:
        chat_runs = [dict(run, steps=list(run.get("steps") or []))
                     for run in _CHAT_STREAMS.values()
                     if run.get("status") == "running" and run.get("chat_id")]
    for run in chat_runs:
        activities.append({
            "id": f"chat:{run['id']}", "chat_id": run["chat_id"],
            "name": run.get("title") or "Chat", "tier": run.get("tier") or "",
            "provider": _activity_provider(run.get("tier") or ""),
            "scope": run.get("area") or "",
            # Chat tools retain a vault-root cwd; an area's label is context,
            # not a new permission boundary or a prefix for actual tool paths.
            "editing_paths": _activity_edit_paths(run["steps"], ""),
            "source": "chat",
        })

    try:
        active_dispatches = [item for item in dispatches.list_dispatches(limit=200)
                             if item.get("state") == "running"]
    except Exception:  # noqa: BLE001 - activity is best-effort UI status
        active_dispatches = []
    for summary in active_dispatches:
        try:
            obj = dispatches.get_dispatch(summary["id"])
            events = dispatches.events(summary["id"], 0).get("events") or []
        except Exception:  # noqa: BLE001 - one damaged dispatch must not hide others
            continue
        events_by_worker: dict[str, list[dict]] = {}
        for event in events:
            worker_id = str(event.get("worker") or "")
            if worker_id:
                events_by_worker.setdefault(worker_id, []).append(event)
        for worker in obj.get("workers") or []:
            if worker.get("status") != "running":
                continue
            scope = str(worker.get("scope") or obj.get("scope") or "").replace("\\", "/").strip("/")
            capabilities = set(worker.get("capabilities") or [])
            if scope.startswith("ext:") or not capabilities.intersection(_ACTIVITY_FILE_CAPS):
                continue
            worker_id = str(worker.get("id") or "worker")
            activities.append({
                "id": f"dispatch:{obj['id']}:{worker_id}",
                "name": worker.get("title") or worker_id,
                "tier": worker.get("tier") or "",
                "provider": _activity_provider(worker.get("tier") or ""),
                "scope": scope,
                "editing_paths": _activity_edit_paths(events_by_worker.get(worker_id, []), scope),
                "source": "dispatch",
            })
    activities.sort(key=lambda item: (item["scope"].lower(), item["name"].lower(), item["id"]))
    return {"activities": activities, "poll_ms": 1200}


@app.route("/api/vault-activity")
def api_vault_activity():
    return jsonify(_vault_activity())


@app.route("/api/agent/run/<run_id>")
def api_agent_run_status(run_id):
    raw_after = request.args.get("after", "0")
    try:
        after = int(raw_after)
    except (TypeError, ValueError):
        return jsonify({"error": "after must be a non-negative integer."}), 400
    if after < 0:
        return jsonify({"error": "after must be a non-negative integer."}), 400
    with _RUNS_LOCK:
        run = _RUNS.get(run_id)
        snapshot = dict(run) if run else None
        if snapshot is not None:
            total = len(run.get("steps") or [])
            snapshot["steps"] = list((run.get("steps") or [])[min(after, total):])
            snapshot["cursor"] = total
    if snapshot is None:
        return jsonify({"error": "No such run."}), 404
    return jsonify(snapshot)


# ── Custom agents + durable single/group dispatches ──────────────────────────

def _dispatch_error(error):
    status = getattr(error, "status", 400)
    message = getattr(error, "message", str(error))
    return jsonify({"error": message}), status


@app.route("/api/agent-definitions", methods=["GET", "POST"])
def api_agent_definitions():
    if request.method == "GET":
        return jsonify({"agents": dispatches.list_agents(), "profiles": dispatches.PROFILES})
    data = request.get_json(silent=True)
    try:
        return jsonify(dispatches.save_agent(data)), 201
    except dispatches.DispatchStoreError as e:
        return _dispatch_error(e)


@app.route("/api/agent-definitions/<agent_id>", methods=["GET", "PUT", "DELETE"])
def api_agent_definition(agent_id):
    try:
        if request.method == "GET":
            obj = dispatches.get_agent(agent_id)
            return (jsonify(obj) if obj else (jsonify({"error": "No such custom agent."}), 404))
        if request.method == "DELETE":
            return jsonify({"deleted": dispatches.delete_agent(agent_id)})
        return jsonify(dispatches.save_agent(request.get_json(silent=True), agent_id=agent_id))
    except dispatches.DispatchStoreError as e:
        return _dispatch_error(e)


@app.route("/api/agent/models")
def api_agent_models():
    # ?refresh=1 re-probes the Claude plan's models and waits for the result.
    return jsonify(dispatch_engine.model_catalog(refresh=request.args.get("refresh") == "1"))


@app.route("/api/dispatches", methods=["GET", "POST"])
def api_dispatches():
    if request.method == "GET":
        return jsonify({"dispatches": dispatches.list_dispatches(request.args.get("limit", 50))})
    data = request.get_json(silent=True)
    try:
        if not isinstance(data, dict):
            raise dispatches.DispatchStoreError("Dispatch payload must be an object.")
        scope = str(data.get("scope") or "").replace("\\", "/").strip().strip("/")
        if scope:
            agent.resolve_scope(scope)
        definition = None
        if str(data.get("kind") or "single").lower() == "single":
            definition = data.get("definition") if isinstance(data.get("definition"), dict) else None
            custom_id = str(data.get("agent_id") or "")
            if definition is None and custom_id:
                definition = dispatches.get_agent(custom_id)
                if definition is None:
                    raise dispatch_engine.DispatchError("No such custom agent.", 404)
            if definition is None:
                raise dispatch_engine.DispatchError("A single dispatch needs an agent definition.")
            if not custom_id:
                definition = dispatches.validate_agent(definition)
            definition = {**definition, "scope": definition.get("scope") or scope}
            if definition.get("scope"):
                agent.resolve_scope(definition["scope"])
        raw_attachments = data.get("attachments") or []
        if not isinstance(raw_attachments, list) or len(raw_attachments) > dispatches.MAX_ATTACHMENTS:
            raise dispatches.DispatchStoreError(
                f"Attach no more than {dispatches.MAX_ATTACHMENTS} files."
            )
        attachments = _resolve_attachments(raw_attachments)
        if len(attachments) != len(raw_attachments):
            raise dispatches.DispatchStoreError(
                "One or more attachments are invalid or no longer available. Upload them again."
            )
        obj = dispatches.create_dispatch(data)
        try:
            if obj["kind"] == "single":
                obj = dispatch_engine.configure_single(obj["id"], definition)
            if attachments:
                obj = dispatches.bind_attachments(obj["id"], attachments)
        except Exception:
            dispatches.delete_dispatch(obj["id"])
            raise
        return jsonify(dispatch_engine.public_dispatch(obj)), 201
    except (dispatches.DispatchStoreError, dispatch_engine.DispatchError,
            agent.AgentError) as e:
        return _dispatch_error(e)


@app.route("/api/dispatches/<dispatch_id>", methods=["GET", "DELETE"])
def api_dispatch(dispatch_id):
    try:
        obj = dispatches.get_dispatch(dispatch_id)
        if obj is None:
            return jsonify({"error": "No such dispatch."}), 404
        if request.method == "DELETE":
            if obj.get("state") in ("planning", "running"):
                return jsonify({"error": "Cancel the running dispatch before deleting it."}), 409
            return jsonify({"deleted": dispatches.delete_dispatch(dispatch_id)})
        return jsonify(dispatch_engine.public_dispatch(obj))
    except dispatches.DispatchStoreError as e:
        return _dispatch_error(e)


@app.route("/api/dispatches/<dispatch_id>/messages", methods=["POST"])
def api_dispatch_message(dispatch_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Planning message must be an object."}), 400
    try:
        obj = dispatch_engine.submit_planner_message(
            dispatch_id, data.get("content"), data.get("planner"),
        )
        return jsonify(dispatch_engine.public_dispatch(obj)), 202
    except (dispatches.DispatchStoreError, dispatch_engine.DispatchError) as e:
        return _dispatch_error(e)


@app.route("/api/dispatches/<dispatch_id>/plan", methods=["PUT"])
def api_dispatch_plan(dispatch_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Plan must be an object."}), 400
    try:
        return jsonify(dispatch_engine.public_dispatch(
            dispatch_engine.update_plan(dispatch_id, data)
        ))
    except (dispatches.DispatchStoreError, dispatch_engine.DispatchError) as e:
        return _dispatch_error(e)


@app.route("/api/dispatches/<dispatch_id>/<action>", methods=["POST"])
def api_dispatch_action(dispatch_id, action):
    actions = {
        "launch": dispatch_engine.launch,
        "resume": dispatch_engine.launch,
        "cancel": dispatch_engine.cancel,
        "apply": dispatch_engine.apply,
        "discard": dispatch_engine.discard,
    }
    fn = actions.get(action)
    if fn is None:
        return jsonify({"error": f"Unknown dispatch action '{action}'."}), 404
    try:
        result = fn(dispatch_id)
        if isinstance(result, dict) and result.get("id") == dispatch_id:
            result = dispatch_engine.public_dispatch(result)
        return jsonify(result)
    except (dispatches.DispatchStoreError, dispatch_engine.DispatchError) as e:
        return _dispatch_error(e)


@app.route("/api/dispatches/<dispatch_id>/events")
def api_dispatch_events(dispatch_id):
    try:
        after = int(request.args.get("after", "0"))
        if after < 0:
            raise ValueError
        return jsonify(dispatches.events(dispatch_id, after))
    except ValueError:
        return jsonify({"error": "after must be a non-negative integer."}), 400
    except dispatches.DispatchStoreError as e:
        return _dispatch_error(e)


# ── Inbox / email (Gmail + Outlook) ──────────────────────────────────────────
# Read inboxes and create drafts via mailbox.py. Write scope is drafts-only by
# construction — there is no send route. Per-account failures degrade gracefully
# (mailbox collects them in `errors`); a MailboxError carries a user-safe message
# + HTTP status straight to the UI, the same way RouterError does for chat.

@app.route("/api/inboxes")
def api_inboxes():
    """Connected accounts + unread counts. Never 500s on one bad account."""
    try:
        return jsonify(mailbox.accounts_overview())
    except mailbox.MailboxError as e:
        return jsonify({"accounts": [], "errors": [e.message]}), e.status


# In-app inbox connection. The OAuth consent flow blocks on a browser, so it
# can't run inside a request handler — POST starts it on a background thread
# (it pops the system browser on THIS machine; Regalia is a localhost app) and
# GET /api/connect/status reports where it got to. Same drafts-only scopes as
# the connect_email.py CLI — this is just a UI trigger for the same flow.
_CONNECT_STATE = {"state": "idle", "provider": "", "detail": ""}  # single-flight
_CONNECT_LOCK = threading.Lock()


def _run_connect(provider: str) -> None:
    import connect_email
    try:
        fn = connect_email._connect_gmail if provider == "gmail" else connect_email._connect_outlook
        account_id = fn()
        _CONNECT_STATE.update(state="done", detail=f"Connected {account_id} ✓")
    except SystemExit as e:  # the CLI helpers signal misconfiguration this way
        _CONNECT_STATE.update(state="error", detail=str(e) or "Connection cancelled.")
    except Exception as e:  # noqa: BLE001 — surface anything to the UI
        _CONNECT_STATE.update(state="error", detail=f"Connection failed: {e}")


@app.route("/api/connect/email", methods=["POST"])
def api_connect_email():
    """Kick off the OAuth consent flow for gmail|outlook in the background."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Connection payload must be an object."}), 400
    provider = str(data.get("provider") or "").strip().lower()
    if provider not in ("gmail", "outlook"):
        return jsonify({"error": "provider must be 'gmail' or 'outlook'"}), 400
    with _CONNECT_LOCK:
        if _CONNECT_STATE["state"] == "running":
            return jsonify({"error": "A connection is already in progress — finish it in the browser."}), 409
        _CONNECT_STATE.update(state="running", provider=provider,
                              detail="Waiting for you to approve access in the browser…")
        threading.Thread(target=_run_connect, args=(provider,), daemon=True).start()
    return jsonify({"started": True, "provider": provider})


@app.route("/api/connect/status")
def api_connect_status():
    return jsonify(dict(_CONNECT_STATE))


# ── Ollama model pull (Settings → Models) ────────────────────────────────────
# `ollama pull` from the UI: POST starts a background thread streaming Ollama's
# /api/pull (JSON-lines progress; can run for many minutes on a big model), GET
# reports progress. Same single-flight shape as the email connect flow above.
_PULL_STATE = {"state": "idle", "model": "", "detail": ""}
_PULL_LOCK = threading.Lock()

_MODEL_NAME_RE = re.compile(r"^[\w.\-/:]{1,128}$")


def _run_ollama_pull(model: str) -> None:
    req = urllib.request.Request(
        router._ollama_host() + "/api/pull",
        data=json.dumps({"model": model}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        # timeout guards socket inactivity, not total duration — pulls may run long.
        with urllib.request.urlopen(req, timeout=60) as resp:
            for line in resp:
                try:
                    evt = json.loads(line)
                except ValueError:
                    continue
                if evt.get("error"):
                    _PULL_STATE.update(state="error", detail=str(evt["error"]))
                    return
                status = str(evt.get("status") or "")
                total, done = evt.get("total") or 0, evt.get("completed") or 0
                pct = f" {done * 100 // total}%" if total else ""
                _PULL_STATE.update(detail=f"{status}{pct}".strip() or "pulling…")
        _PULL_STATE.update(state="done", detail=f"Pulled {model} ✓")
    except (urllib.error.URLError, OSError) as e:
        _PULL_STATE.update(
            state="error",
            detail=f"Ollama isn't reachable on {router._ollama_host()} ({e}). "
                   "Install/start it from ollama.com, then retry.")


@app.route("/api/ollama/pull", methods=["POST"])
def api_ollama_pull():
    """Download a model into the local Ollama in the background."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Model payload must be an object."}), 400
    # Accept a bare name or a pasted ollama.com model link (normalized to the name).
    model = config.normalize_ollama_model(data.get("model"))
    if not _MODEL_NAME_RE.match(model):
        return jsonify({"error": "model must be a name like 'llama3.2' or 'qwen3:8b', "
                                 "or an ollama.com model link"}), 400
    with _PULL_LOCK:
        if _PULL_STATE["state"] == "running":
            return jsonify({"error": f"Already pulling {_PULL_STATE['model']} — one at a time."}), 409
        _PULL_STATE.update(state="running", model=model, detail="Contacting Ollama…")
        threading.Thread(target=_run_ollama_pull, args=(model,), daemon=True).start()
    return jsonify({"started": True, "model": model})


@app.route("/api/ollama/pull/status")
def api_ollama_pull_status():
    return jsonify(dict(_PULL_STATE))


# ── Claude CLI connection test (Settings → Models) ───────────────────────────
# The status dot only proves the binary is on PATH; this actually runs a tiny
# prompt through the CLI to prove it's signed in (sign-in itself is interactive
# in a terminal — the error detail says exactly that when it isn't).
_CLAUDE_TEST_STATE = {"state": "idle", "detail": ""}
_CLAUDE_TEST_LOCK = threading.Lock()


def _run_claude_test() -> None:
    try:
        out = router.chat([{"role": "user", "content": "Reply with the single word: ok"}],
                          tier="claude", max_tokens=20)
        _CLAUDE_TEST_STATE.update(
            state="done", detail=f"Signed in ✓ — {out.get('model') or 'CLI'} replied.")
    except router.RouterError as e:
        _CLAUDE_TEST_STATE.update(state="error", detail=e.message)
    except Exception as e:  # noqa: BLE001 — surface anything to the UI
        _CLAUDE_TEST_STATE.update(state="error", detail=f"Test failed: {e}")


@app.route("/api/claude/test", methods=["POST"])
def api_claude_test():
    """Verify the Claude CLI is installed AND signed in by running a tiny prompt."""
    with _CLAUDE_TEST_LOCK:
        if _CLAUDE_TEST_STATE["state"] == "running":
            return jsonify({"error": "A test is already running."}), 409
        _CLAUDE_TEST_STATE.update(state="running", detail="Running a tiny prompt through the CLI…")
        threading.Thread(target=_run_claude_test, daemon=True).start()
    return jsonify({"started": True})


@app.route("/api/claude/test/status")
def api_claude_test_status():
    return jsonify(dict(_CLAUDE_TEST_STATE))


@app.route("/api/mail/important")
def api_mail_important():
    """Work/school-relevant mail (last N days) for the overview panel.

    Deliberately NOT under /api/inbox/… — that segment is a dynamic
    <account_id> route. Degrades to available:false with no inbox connected;
    per-account failures come back in `errors`, never a 500.
    """
    try:
        out = mailbox.important_messages()
        # Newly arrived mail gets scored in the background, never in this request.
        out["refreshing"] = (out["available"] and not app.config.get("TESTING")
                             and mail_refresh.start())
        out["retrain"] = mail_refresh.retrain_state["status"]
        return jsonify(out)
    except mailbox.MailboxError as e:
        return jsonify({"available": False, "messages": [], "errors": [e.message]})


@app.route("/api/inbox/<account_id>")
def api_inbox(account_id):
    limit = request.args.get("limit", "")
    query = request.args.get("q", "")
    try:
        data = mailbox.fetch_inbox(account_id, limit=limit or mailbox.cfg.DEFAULT_INBOX_LIMIT,
                                   query=query)
    except mailbox.MailboxError as e:
        return jsonify({"error": e.message}), e.status
    # Your important / not-important marks, read fresh (the listing is cached).
    marks = mail_dataset.feedback_for(account_id, [m.get("id", "") for m in data["messages"]])
    return jsonify({**data, "messages": [{**m, "marked": marks.get(m.get("id"))}
                                         for m in data["messages"]]})


@app.route("/api/email/<account_id>/<path:msg_id>")
def api_email(account_id, msg_id):
    """One message. ?rich=1 (the reader, on open) adds the sanitized `html`
    with inline images embedded; remote images load in the page's sandbox."""
    rich = request.args.get("rich") == "1"
    try:
        msg = mailbox.read_message(account_id, msg_id, rich=rich)
    except mailbox.MailboxError as e:
        return jsonify({"error": e.message}), e.status
    msg["marked"] = mail_dataset.feedback_for(account_id, [msg_id]).get(msg_id)
    return jsonify(msg)


@app.route("/api/mail/feedback", methods=["POST"])
def api_mail_feedback():
    """Your verdict on one message: {account_id, id, important: true|false|null}.

    Stored in the mail dataset (snapshotting the message if needed), obeyed by
    the Important-mail panel at once, and used to retrain the local classifier
    after a short quiet period.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Feedback payload must be an object."}), 400
    account_id = str(data.get("account_id") or "").strip()
    msg_id = str(data.get("id") or "").strip()
    important = data.get("important")
    if not account_id or not msg_id or important not in (True, False, None):
        return jsonify({"error": "account_id, id and important (true/false/null) are required."}), 400
    surface = str(data.get("surface") or "")
    try:
        mail_dataset.set_feedback(account_id, msg_id, important, surface)
    except mailbox.MailboxError as e:
        return jsonify({"error": e.message}), e.status
    retrain = (not app.config.get("TESTING")) and mail_refresh.schedule_retrain()
    return jsonify({"ok": True, "important": important, "retrain": bool(retrain)})


@app.route("/api/email/draft", methods=["POST"])
def api_email_draft():
    """Create a DRAFT (never send). Body: {account_id, to, subject, body, reply_to?}."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Draft payload must be an object."}), 400
    account_id = str(data.get("account_id") or "").strip()
    if not account_id:
        return jsonify({"error": "account_id is required."}), 400
    try:
        result = mailbox.create_draft(
            account_id,
            to=str(data.get("to") or ""),
            subject=str(data.get("subject") or ""),
            body=str(data.get("body") or ""),
            reply_to_msg_id=str(data.get("reply_to") or ""),
        )
    except mailbox.MailboxError as e:
        return jsonify({"error": e.message}), e.status
    return jsonify(result)


def _clean_messages(raw) -> list[dict]:
    """Keep only well-formed user/assistant turns with non-empty string content."""
    messages = []
    for m in raw or []:
        if not isinstance(m, dict):
            continue
        role, content = m.get("role"), m.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            messages.append({"role": role, "content": content})
    return messages


# ── Generic chat (model router) ─────────────────────────────────────────────

VAULT_CHAT_PREAMBLE = (
    "You are a helpful assistant answering questions about the user's personal "
    "Obsidian knowledge vault. Below is the current folder-and-file structure of "
    "the vault — use it to answer questions about what the vault contains, where "
    "things live, and how it's organized. You can see the structure but not the "
    "contents of individual notes, so if asked what a specific note actually says, "
    "tell the user you can see the file exists but can't read its contents from "
    "here.\n\n=== VAULT STRUCTURE ===\n{outline}\n=== END VAULT STRUCTURE ==="
)


def _vault_outline(max_lines: int = 250) -> str:
    """A compact, indented tree of vault folders and note filenames.

    Injected into the local (fast) chat system prompt so the weak local model can
    answer questions about what's in the vault without any tool calls. Honors the
    same IGNORE_DIRS / dotfile skips as the rest of the app, lists each folder's
    notes adjacent to its header, and is hard-capped so it can never blow up a
    small model's context window. Read fresh per request, like everything else."""
    root = VAULT_ROOT.resolve()
    lines: list[str] = []

    def walk(d: Path, depth: int) -> None:
        if len(lines) >= max_lines:
            return
        pad = "  " * depth
        notes = sorted(
            (f for f in d.iterdir()
             if f.is_file() and f.suffix.lower() == ".md" and not f.name.startswith(".")),
            key=lambda p: p.name.lower(),
        )
        for f in notes:
            if len(lines) >= max_lines:
                return
            lines.append(f"{pad}{f.name}")
        for sub in _subdirs(d):
            if len(lines) >= max_lines:
                return
            lines.append(f"{pad}{sub.name}/")
            walk(sub, depth + 1)

    walk(root, 0)
    out = "\n".join(lines) or "(vault is empty)"
    if len(lines) >= max_lines:
        out += "\n…(structure truncated)"
    return out


# The chat panel renders replies as Markdown with KaTeX math (renderMd() in
# index.html), so a plain text chat turn tells the model what will render. It
# is MATH_NOTATION without the JSON-escaping rule: chat replies are prose, not
# JSON. Voice turns send their own spoken-style system ("no markdown"), which
# replaces this block instead of contradicting it.
CHAT_FORMAT = r"""Formatting: your reply is rendered as Markdown in the chat panel. Use it where it helps reading, not for decoration: short paragraphs; **bold** for key terms; bulleted or numbered lists (indent to nest); ## headings only for long, sectioned answers; tables (a | header | row, then a |---| separator row) for comparisons; `inline code` for file names, paths and identifiers; fenced code blocks with a language tag (```python) for code and commands; > for quoting a note; [text](https://...) for links.

Math notation: write math (subscripts, superscripts, fractions, vectors, matrices, Greek letters, sums, integrals) as LaTeX between $...$ inline, or $$...$$ on its own line for a displayed equation: $x_{n+1}$, $e^{-x}$, $\frac{a}{b}$, $\lambda_1$, $R^\top$, $\begin{pmatrix}1 & 2 \\ 3 & 4\end{pmatrix}$, $O(n^2)$. Don't write ASCII stand-ins like x^2, x_i or [[a, b],[c, d]], and don't put math in code blocks. Keep prose, units and plain numbers as plain text, keep each formula short, and never wrap a whole sentence in $. Write a literal dollar sign that sits next to text as \$."""


# Claude Code's Grep (ripgrep) skips gitignored files, and the vault's private
# areas (schoolwork/, internship-projects/, arc notes in courses/, …) are gitignored. Glob, Read and the
# shell still reach them, so a vault-wide chat is told to use those instead.
CLAUDE_VAULT_SEARCH_NOTE = (
    "Vault access: you can read and edit any file in the vault (your working directory). "
    "Grep skips gitignored folders such as schoolwork/, internship-projects/ and the arc notes in courses/, so when "
    "a search there comes back empty, find files with Glob and read them, or search with "
    "the shell (rg --no-ignore, or Select-String on Windows).")


def _chat_panel_system(user_system: str | None) -> str:
    """System text for a chat panel turn: the caller's own system if it sent one
    (voice), else the Markdown and math rendering rules."""
    if user_system and user_system.strip():
        return user_system
    return CHAT_FORMAT


def _vault_chat_system(user_system: str | None) -> str:
    """Build the fast-tier chat system prompt: vault structure + any caller system."""
    base = VAULT_CHAT_PREAMBLE.format(outline=_vault_outline())
    if user_system and user_system.strip():
        return base + "\n\n" + user_system.strip()
    return base


@app.route("/api/router/status")
def api_router_status():
    return jsonify(router.status())


@app.route("/api/router/check", methods=["POST"])
def api_router_check():
    """Cheap backend check for Settings.

    This verifies local reachability/configuration only (Ollama HTTP, API key
    presence, CLI on PATH). It deliberately avoids sending a model prompt.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Settings payload must be an object."}), 400
    tier = str(data.get("tier") or "").strip().lower()
    if tier not in router.TIERS:
        return jsonify({"error": f"Unknown tier '{tier}'."}), 400
    if tier == "chatgpt":
        ok, reason = router.codex_cli_health()
        info = router.status_for(tier)  # health just populated auth-aware status
        return jsonify({"ok": ok, "tier": tier, "reason": reason, "status": info})
    if tier == "google":
        ok, reason = router.gemini_cli_health()
        info = router.status_for(tier)
        return jsonify({"ok": ok, "tier": tier, "reason": reason, "status": info})
    info = router.status_for(tier)
    ok = bool(info.get("available"))
    reason = "ready" if ok else {
        "fast": "Ollama is not reachable.",
        "smart": "No Anthropic API key is configured.",
        "openai": "No OpenAI API key is configured.",
        "gemini": "No Gemini API key is configured.",
        # The vertex tier can fail for two different reasons (no credentials vs.
        # no project), so it reports the specific one status_for() resolved.
        "vertex": info.get("auth_reason") or "No Google Cloud credentials found.",
        "chatgpt": "Codex CLI was not found on PATH.",
        "google": "Gemini CLI was not found on PATH.",
        "claude": "Claude CLI was not found on PATH.",
    }.get(tier, "Not available.")
    return jsonify({"ok": ok, "tier": tier, "reason": reason, "status": info})


@app.route("/api/ollama/models")
def api_ollama_models():
    """Locally-pulled Ollama models + the configured default, for the model picker."""
    return jsonify({"models": router.list_ollama_models(), "default": router._ollama_model()})


# ── Chat attachments ────────────────────────────────────────────────────────

def _prune_attachments() -> None:
    """Best-effort cleanup of old uploads so the folder never grows unbounded."""
    try:
        now = time.time()
        for p in ATTACH_DIR.glob("*"):
            if p.is_file() and now - p.stat().st_mtime > ATTACH_MAX_AGE:
                try:
                    p.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _attachment_upload_response():
    """Accept a single chat attachment, store it, return a handle for /api/chat.

    The frontend uploads each picked file here first; the returned `id` is what it
    later sends in the message's `attachments` list. Files are validated by
    extension + size and stored under a randomized name to avoid collisions and
    path games."""
    f = request.files.get("file")
    if f is None or not (f.filename or "").strip():
        return jsonify({"error": "No file uploaded."}), 400

    name = os.path.basename(f.filename or "")
    ext = os.path.splitext(name)[1].lower()
    if ext not in ALLOWED_ATTACH_EXTS:
        allowed = ", ".join(sorted(ALLOWED_ATTACH_EXTS))
        return jsonify({"error": f"Can't attach {ext or 'that file'} — allowed: {allowed}."}), 400

    # Size check without trusting any client-sent length.
    f.seek(0, os.SEEK_END)
    size = f.tell()
    f.seek(0)
    if size == 0:
        return jsonify({"error": "That file is empty."}), 400
    if size > MAX_ATTACH_BYTES:
        return jsonify({"error": "File is too large (max 25 MB)."}), 400

    ATTACH_DIR.mkdir(parents=True, exist_ok=True)
    _prune_attachments()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name) or f"file{ext}"
    stored = f"{uuid.uuid4().hex}_{safe}"
    f.save(str(ATTACH_DIR / stored))

    mime = f.mimetype or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return jsonify({"id": stored, "name": name, "mime": mime, "size": size})


@app.route("/api/chat/upload", methods=["POST"])
def api_chat_upload():
    return _attachment_upload_response()


@app.route("/api/dispatches/upload", methods=["POST"])
def api_dispatch_upload():
    """Upload a temporary file handle that can be bound to a new dispatch."""
    return _attachment_upload_response()


def _resolve_attachments(raw) -> list:
    """Turn client attachment handles into {path, name, mime}, traversal-safe.

    Only ids that resolve to an existing file *inside* ATTACH_DIR survive — a
    crafted id can't point the router at an arbitrary file."""
    base = ATTACH_DIR.resolve()
    out = []
    for a in raw or []:
        if not isinstance(a, dict):
            continue
        aid = a.get("id")
        if not isinstance(aid, str) or not aid:
            continue
        p = (ATTACH_DIR / aid).resolve()
        try:
            p.relative_to(base)
        except ValueError:
            continue
        if not p.is_file():
            continue
        out.append({"path": str(p), "name": a.get("name") or aid, "mime": a.get("mime") or ""})
    return out


def _run_chat_turn(messages, tier, user_system=None, model=None, attachments=None,
                   edit_mode=False, emit=None, research=False) -> dict:
    """Run one normalized chat turn, optionally reporting safe live activity.

    research=True (the Quests guide) puts the in-process API tiers on the
    read-only vault loop even without Edit mode, plus the public-web tools, so
    every tier can open and cite real sources."""
    attachments = attachments or []
    use_loop = (tier == "fast"
                or (tier in ("smart", "openai", "gemini", "vertex") and (edit_mode or research)))
    if use_loop and not attachments:
        try:
            return agent.chat_vault(
                messages, tier=tier, system=user_system, max_tokens=2048, model=model,
                allow_write=edit_mode, max_steps=8 if (edit_mode or research) else 6, emit=emit,
                extra_tools=("web_search", "fetch_url") if research else (),
            )
        except router.RouterError:
            if tier != "fast":
                raise

    system = _vault_chat_system(user_system) if tier == "fast" else user_system
    return router.chat(
        messages, tier=tier, system=system, max_tokens=2048,
        model=model, attachments=attachments, allow_write=edit_mode,
    )


@app.route("/api/chat", methods=["POST"])
def api_chat():
    """Tier-routed chat for the generic cockpit chat panel."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Chat payload must be an object."}), 400
    if not isinstance(data.get("messages"), list):
        return jsonify({"error": "No messages provided."}), 400

    messages = _clean_messages(data["messages"])
    attachments = _resolve_attachments(data.get("attachments"))
    # An attachment-only turn (no typed text) is valid — _clean_messages drops the
    # empty user message, so re-add one for the model to anchor the files to.
    if attachments and (not messages or messages[-1]["role"] != "user"):
        messages.append({"role": "user", "content": "(see attached file(s))"})
    if not messages or messages[0]["role"] != "user":
        return jsonify({"error": "Say something to start the conversation."}), 400

    tier = str(data.get("tier") or "fast").strip().lower()
    if tier not in router.TIERS:
        return jsonify({"error": f"Unknown tier '{tier}'."}), 400
    user_system = _chat_panel_system(
        data.get("system") if isinstance(data.get("system"), str) else None)
    # "Edit mode" — lets chat change vault notes. Each tier honors it differently:
    # fast/smart/openai/gemini unlock the write tools in the loop below; the
    # account-CLI tiers (ChatGPT, Google, Claude) switch their sandbox/approval
    # policy in router.chat().
    edit_mode = bool(data.get("edit"))
    # A per-request model override is honored on every tier. The page stores
    # overrides per tier (fast's Ollama model apart from each other tier's), so an
    # Ollama name is never sent with tier=smart; blank uses the Settings model.
    raw_model = data.get("model")
    model = (raw_model.strip()
             if (isinstance(raw_model, str) and raw_model.strip())
             else None)

    # Tool-loop tiers run the model over the real vault tools. Fast (local) always
    # uses the read-only loop so it can answer "what does note X say" — not just
    # see the outline; smart/openai/gemini/vertex join the loop only when Edit mode is on
    # (else they take the plain cloud-chat path below). With Edit mode, the loop also gets
    # the write/scaffold tools. The local model needs tool support; if it can't (or any
    # other fast-tier hiccup), fall back to outline-grounded plain chat so the panel
    # still answers. Smart-tier failures surface to the user. Attachment turns skip
    # the loop (chat_tools has no attachment path) and use the image-inlining chat.
    try:
        result = _run_chat_turn(
            messages, tier, user_system, model, attachments, edit_mode,
        )
    except router.RouterError as e:
        return jsonify({"error": e.message}), e.status
    return jsonify(result)


# ── Live provider-neutral chat streams ───────────────────────────────────────
# Every tier runs behind the same live presentation boundary. Native CLI/tool
# loops expose their real safe progress; plain completion backends expose status
# plus their final answer rather than freezing the panel until the request ends.
# Rather than block /api/chat for the whole run, the panel
# starts a stream, gets a run_id, then polls for readable summaries, activity,
# and answer text as they arrive. Mirrors the agent-run store: an in-memory,
# single-user, capped dict. The blocking /api/chat route remains API-compatible.
_CHAT_STREAMS: dict[str, dict] = {}
_CHAT_STREAMS_LOCK = threading.Lock()
_CHAT_STREAMS_MAX = 40


def _trim_chat_streams_locked() -> None:
    finished = sorted(
        (v for v in _CHAT_STREAMS.values() if v["status"] != "running"),
        key=lambda v: v["started"],
    )
    for old in finished[:-_CHAT_STREAMS_MAX]:
        _CHAT_STREAMS.pop(old["id"], None)


# A model sometimes emits its tool-call syntax as plain *text* instead of a
# structured tool_use block — usually when a call is interrupted, which then
# leaves a tail of thousands of orphan </invoke> lines. That text is pure noise
# (the tool chips already report what ran) and it blows the chat panel apart, so
# strip it here: the reply is what gets persisted and replayed to the model on
# the next turn, and leaving the junk in makes it echo forever.
_TOOL_MARKUP_TAG = r"(?:antml:)?(?:function_calls|invoke|parameter)"
_TOOL_MARKUP_BLOCKS = tuple(
    re.compile(rf"<{name}\b[\s\S]*?</{name}>", re.IGNORECASE)
    for name in (r"(?:antml:)?function_calls", r"(?:antml:)?invoke",
                 r"(?:antml:)?parameter")
)
_TOOL_MARKUP_ORPHAN = re.compile(rf"</?{_TOOL_MARKUP_TAG}\b[^>]*>", re.IGNORECASE)


def _strip_tool_markup(text: str) -> str:
    """Remove leaked tool-call markup (and its arguments) from model text."""
    out = str(text or "")
    if "<" not in out:
        return out.strip()
    for pattern in _TOOL_MARKUP_BLOCKS:
        out = pattern.sub("", out)
    out = _TOOL_MARKUP_ORPHAN.sub("", out)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _codex_summary_text(summary) -> str:
    """Flatten only Codex's user-safe reasoning summary field.

    Raw reasoning lives in a separate `content` field and is deliberately never
    inspected or returned to the browser.
    """
    if isinstance(summary, str):
        return summary.strip()
    if isinstance(summary, list):
        return "\n".join(filter(None, (_codex_summary_text(part) for part in summary))).strip()
    if isinstance(summary, dict):
        return _codex_summary_text(summary.get("text") or summary.get("summary"))
    return ""


# Tool *arguments* are what make a live run readable — "Bash" says nothing,
# `Bash: pytest -q` says everything. But raw tool input also carries whole file
# bodies (Write.content, Edit.new_string), so pass a bounded preview: bulky
# authoring fields are dropped outright and every survivor is clipped. The
# browser decides how to phrase it (`toolSummary()`); this only bounds it.
_TOOL_INPUT_DROP = ("content", "new_string", "old_string", "prompt", "todos")
_TOOL_INPUT_CLIP = 300
_TOOL_INPUT_KEYS = 8


def _tool_input_preview(value) -> dict:
    """Bound a tool's arguments to something safe to stream to the panel."""
    if not isinstance(value, dict):
        return {}
    out: dict = {}
    for key, raw in value.items():
        if key in _TOOL_INPUT_DROP or len(out) >= _TOOL_INPUT_KEYS:
            continue
        if isinstance(raw, str):
            out[key] = raw[:_TOOL_INPUT_CLIP]
        elif isinstance(raw, (int, float, bool)) or raw is None:
            out[key] = raw
        elif isinstance(raw, list):
            out[key] = " ".join(str(part) for part in raw)[:_TOOL_INPUT_CLIP]
    return out


def _codex_tool_label(item: dict) -> tuple[str, dict]:
    """Split a Codex activity item into a tool name and its arguments.

    Returns `("", {})` for items that aren't user-facing activity. Name and
    arguments stay separate so the panel can render the name as a label and the
    arguments (the command, the query, the paths) as monospace detail — the same
    shape the Claude path and the dispatch event log already use.
    """
    kind = str(item.get("type") or "")
    if kind == "command_execution":
        raw = item.get("command") or "command"
        if isinstance(raw, list):
            raw = " ".join(str(part) for part in raw)
        return "Command", {"command": str(raw).strip()[:_TOOL_INPUT_CLIP]}
    if kind == "file_change":
        paths = [
            str(change.get("path") or change.get("file_path") or "")
            for change in (item.get("changes") or []) if isinstance(change, dict)
        ]
        return "Files", {"path": ", ".join(filter(None, paths))[:_TOOL_INPUT_CLIP] or "editing",
                         "paths": paths[:100]}
    if kind == "mcp_tool_call":
        server = str(item.get("server") or "").strip()
        tool = str(item.get("tool") or item.get("name") or "tool").strip()
        return f"{server + ' · ' if server else ''}{tool}"[:110], {}
    if kind == "web_search":
        return "Web search", {"query": str(item.get("query") or "searching")[:_TOOL_INPUT_CLIP]}
    if kind == "plan":
        return "Plan updated", {}
    return "", {}


def _chat_stream_worker(run_id, messages, system, model, attachments, edit_mode,
                        tier="claude", research=False, finalize=None):
    """Run any provider and map its richest safe events onto shared UI steps.

    `think` is always a provider-supplied readable summary, never hidden
    chain-of-thought. `text` is answer text and `tool` is compact activity
    metadata. Only the authoritative final reply is persisted.

    research grants read-only source tools (see _run_chat_turn). finalize, if
    given, is called as finalize(reply, steps, model) *before* the run reads as
    done and returns the reply to publish — the Quests guide uses it to record
    sources and save the transcript, so a client that sees "done" can reload.
    """
    def append(ev):
        with _CHAT_STREAMS_LOCK:
            run = _CHAT_STREAMS.get(run_id)
            if run is not None:
                run["steps"].append(ev)

    names: dict = {}
    reply = ""
    model_used = ""
    edits_applied = False
    try:
        if tier == "chatgpt":
            model_used = model or router._codex_cli_model() or "ChatGPT account"
            append({"type": "status", "text": "Connecting to ChatGPT…"})
            for ev in router.codex_chat_stream(
                    messages, system=system, model=model,
                    attachments=attachments, allow_write=edit_mode):
                etype = str(ev.get("type") or "")
                item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                kind = str(item.get("type") or "")
                if etype == "turn.started":
                    append({"type": "status", "text": "ChatGPT started working."})
                elif etype == "error":
                    error = ev.get("error")
                    detail = str(
                        error.get("message") if isinstance(error, dict)
                        else ev.get("message") or error or ""
                    ).strip()
                    if detail:
                        append({"type": "status", "text": detail[:500]})
                elif etype == "turn.failed":
                    error = ev.get("error")
                    why = error.get("message") if isinstance(error, dict) else error
                    raise router.RouterError(
                        f"The ChatGPT run failed: {why or 'unknown error'}", 502)
                elif etype == "item.started":
                    if kind == "reasoning":
                        append({"type": "status", "text": "Reasoning…"})
                    label, tool_input = _codex_tool_label(item)
                    if label:
                        append({"type": "tool", "tool": label, "input": tool_input})
                elif etype == "item.completed":
                    if kind == "command_execution":
                        exit_code = item.get("exit_code")
                        append({
                            "type": "tool_result", "tool": "Command",
                            "ok": exit_code in (0, None),
                            "output": str(item.get("aggregated_output") or "")[:400],
                        })
                    elif kind == "file_change" and isinstance(item.get("changes"), list):
                        label, tool_input = _codex_tool_label(item)
                        append({"type": "tool", "tool": label, "input": tool_input})
                    elif kind == "reasoning":
                        # `codex exec --json` has used `text` for this readable
                        # progress summary; app-server names it `summary`. Its
                        # separate raw `content` field is intentionally ignored.
                        summary = _codex_summary_text(
                            item.get("summary") or item.get("text")
                        )
                        if summary:
                            append({"type": "think", "text": summary[:2000]})
                    elif kind == "agent_message":
                        text = _strip_tool_markup(item.get("text") or "")
                        if text:
                            if edit_mode:
                                if edits_applied:
                                    continue
                                reply, operations = router.apply_codex_edit_plan(text)
                                edits_applied = True
                                for operation in operations:
                                    detail = operation.get("destination") or operation["path"]
                                    append({"type": "tool", "tool": "Files",
                                            "input": {"path": detail}})
                                    append({"type": "tool_result", "tool": "Files", "ok": True,
                                            "output": f"{operation['action']} applied"})
                                if reply:
                                    append({"type": "text", "text": reply})
                            else:
                                reply = text
                                append({"type": "text", "text": text})
                    elif kind == "error":
                        detail = str(item.get("message") or "").strip()
                        if detail:
                            append({"type": "status", "text": detail[:500]})
        elif tier == "claude":
            claude_system = ("\n\n".join(filter(None, [system, CLAUDE_VAULT_SEARCH_NOTE]))
                             if edit_mode else system)
            for ev in router.claude_code_chat_stream(
                    messages, system=claude_system, model=model,
                    attachments=attachments, allow_write=edit_mode, research=research):
                etype = ev.get("type")
                if etype == "system" and ev.get("subtype") == "init":
                    model_used = ev.get("model") or model_used
                elif etype == "assistant":
                    for b in (ev.get("message") or {}).get("content") or []:
                        bt = b.get("type")
                        if bt in ("thinking", "text"):
                            clean = _strip_tool_markup(
                                b.get("thinking" if bt == "thinking" else "text") or "")
                            if clean:
                                append({"type": "think" if bt == "thinking" else "text",
                                        "text": clean})
                        elif bt == "tool_use":
                            names[b.get("id")] = b.get("name")
                            append({"type": "tool", "tool": b.get("name"),
                                    "input": _tool_input_preview(b.get("input"))})
                elif etype == "user":
                    for b in (ev.get("message") or {}).get("content") or []:
                        if b.get("type") == "tool_result":
                            append({"type": "tool_result",
                                    "tool": names.get(b.get("tool_use_id"), "tool"),
                                    "ok": not b.get("is_error"),
                                    "output": _strip_tool_markup(
                                        agent._tool_result_text(b.get("content")))[:400]})
                elif etype == "result":
                    if ev.get("is_error"):
                        why = ev.get("result") or ev.get("subtype") or "unknown error"
                        raise router.RouterError(
                            f"The Claude CLI returned an error: {why}", 502)
                    reply = _strip_tool_markup(ev.get("result") or "")
                    # `init` already named the session model — keep it.
                    model_used = model_used or router.primary_model(ev.get("modelUsage"))
        elif tier == "google":
            model_used = model or router._gemini_cli_model() or "Google account default"
            append({"type": "status", "text": "Connecting to Gemini..."})
            reply_parts = []
            for ev in router.gemini_chat_stream(
                    messages, system=system, model=model,
                    attachments=attachments, allow_write=edit_mode):
                etype = str(ev.get("type") or "")
                if etype == "init":
                    model_used = str(ev.get("model") or model_used)
                elif etype == "message" and ev.get("role") == "assistant":
                    text = _strip_tool_markup(ev.get("content") or "")
                    if text:
                        if ev.get("delta", True):
                            reply_parts.append(text)
                        else:
                            reply_parts = [text]
                        append({"type": "text", "text": text})
                elif etype == "tool_use":
                    tool_id = str(ev.get("tool_id") or "")
                    name = str(ev.get("tool_name") or ev.get("name") or "tool")
                    names[tool_id] = name
                    append({"type": "tool", "tool": name,
                            "input": _tool_input_preview(ev.get("parameters"))})
                elif etype == "tool_result":
                    name = names.get(str(ev.get("tool_id") or ""), "tool")
                    status = str(ev.get("status") or "success").lower()
                    append({
                        "type": "tool_result", "tool": name,
                        "ok": status in ("success", "ok", "completed"),
                        "output": _strip_tool_markup(
                            agent._tool_result_text(ev.get("output")))[:400],
                    })
                elif etype == "error":
                    detail = ev.get("message") or ev.get("error")
                    if detail:
                        append({"type": "status", "text": str(detail)[:500]})
                elif etype == "result" and str(
                        ev.get("status") or "success").lower() not in (
                            "success", "ok", "completed"):
                    raise router.RouterError(
                        str(ev.get("error") or ev.get("message") or "Gemini failed."), 502)
            reply = "".join(reply_parts).strip()
        else:
            labels = {
                "fast": "Local model", "smart": "Anthropic", "openai": "OpenAI",
                "gemini": "Gemini API", "vertex": "Vertex AI",
            }
            append({"type": "status", "text": f"Connecting to {labels.get(tier, tier)}..."})

            def emit(event):
                event = dict(event or {})
                if event.get("type") == "tool":
                    event["input"] = _tool_input_preview(event.get("input"))
                elif event.get("type") == "tool_result":
                    event["output"] = _strip_tool_markup(event.get("output") or "")[:400]
                elif event.get("text"):
                    event["text"] = _strip_tool_markup(event["text"])[:2000]
                append(event)

            result = _run_chat_turn(
                messages, tier, system, model, attachments, edit_mode, emit=emit,
                research=research,
            )
            reply = _strip_tool_markup(result.get("reply") or "")
            model_used = str(result.get("model") or model or "")
            if reply:
                append({"type": "text", "text": reply})
        if finalize is not None:
            with _CHAT_STREAMS_LOCK:
                run = _CHAT_STREAMS.get(run_id)
                steps = list(run["steps"]) if run is not None else []
            reply = finalize(reply, steps, model_used)
        with _CHAT_STREAMS_LOCK:
            run = _CHAT_STREAMS.get(run_id)
            if run is not None:
                run["status"] = "done"
                run["reply"] = reply or "…(the model went quiet — try again)"
                run["model"] = model_used or {
                    "chatgpt": "ChatGPT account", "google": "Google account default",
                    "claude": "claude (plan)",
                }.get(tier, tier)
                _trim_chat_streams_locked()
    except router.RouterError as e:
        with _CHAT_STREAMS_LOCK:
            run = _CHAT_STREAMS.get(run_id)
            if run is not None:
                run["status"] = "error"
                run["error"] = e.message
                _trim_chat_streams_locked()
    except Exception as e:  # noqa: BLE001 — never leave a stream stuck "running"
        with _CHAT_STREAMS_LOCK:
            run = _CHAT_STREAMS.get(run_id)
            if run is not None:
                run["status"] = "error"
                run["error"] = f"Unexpected error: {e}"
                _trim_chat_streams_locked()


@app.route("/api/chat/stream", methods=["POST"])
def api_chat_stream():
    """Start a live provider-neutral chat run and return a run_id to poll."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Chat payload must be an object."}), 400
    if not isinstance(data.get("messages"), list):
        return jsonify({"error": "No messages provided."}), 400

    messages = _clean_messages(data["messages"])
    attachments = _resolve_attachments(data.get("attachments"))
    if attachments and (not messages or messages[-1]["role"] != "user"):
        messages.append({"role": "user", "content": "(see attached file(s))"})
    if not messages or messages[0]["role"] != "user":
        return jsonify({"error": "Say something to start the conversation."}), 400

    tier = str(data.get("tier") or "claude").strip().lower()
    if tier not in router.TIERS:
        return jsonify({"error": f"Unknown tier '{tier}'."}), 400
    context = _chat_request_context(data)
    user_system = _chat_panel_system(
        data.get("system") if isinstance(data.get("system"), str) else None)
    if context.get("area"):
        user_system += (f"\nThis conversation's work area is {context['area']} (vault-relative). "
                        "Focus on this area unless asked otherwise. Tool paths remain relative to the vault root.")
    # Every Chat-view conversation (and Regalia Code's general chat) can read and
    # edit the whole vault: Edit mode is always on here, whatever the request says.
    # The Quests guide has its own route and stays read-only.
    edit_mode = True
    # Per-conversation model override (any tier); empty uses that tier's default.
    raw_model = data.get("model")
    model = (raw_model.strip()
             if (isinstance(raw_model, str) and raw_model.strip())
             else None)

    run_id = uuid.uuid4().hex[:12]
    with _CHAT_STREAMS_LOCK:
        _CHAT_STREAMS[run_id] = {
            "id": run_id,
            "status": "running",
            "steps": [],
            "reply": "",
            "model": "",
            "error": None,
            "started": datetime.now().astimezone().isoformat(timespec="seconds"),
            "tier": tier,
            **context,
        }
        _trim_chat_streams_locked()

    threading.Thread(
        target=_chat_stream_worker,
        args=(run_id, messages, user_system, model, attachments, edit_mode, tier),
        daemon=True,
    ).start()
    return jsonify({"ok": True, "run_id": run_id})


@app.route("/api/chat/stream/<run_id>")
def api_chat_stream_status(run_id):
    """Poll a live account chat run. `since` is a step cursor to fetch only new
    events; `total` in the response is the next cursor to pass."""
    since = request.args.get("since", default=0, type=int) or 0
    with _CHAT_STREAMS_LOCK:
        run = _CHAT_STREAMS.get(run_id)
        if run is None:
            return jsonify({"error": "No such chat stream."}), 404
        steps = run["steps"]
        return jsonify({
            "status": run["status"],
            "steps": steps[since:] if since < len(steps) else [],
            "total": len(steps),
            "reply": run["reply"],
            "model": run["model"],
            "error": run["error"],
        })


# ── Chat conversation store (multi-chat, v1.20) ──────────────────────────────
# Thin CRUD wrappers over chats.py. Generation stays on the stateless /api/chat
# above — these routes only persist/list transcripts so conversations survive
# reloads and restarts. Ids are traversal-guarded in chats._chat_path.

@app.errorhandler(chats.ChatStoreError)
def _chat_store_error(e: chats.ChatStoreError):
    return jsonify({"error": e.message}), e.status


def _state_in_vault() -> bool:
    """State stored inside the vault (source run / checkout build) belongs to it,
    whichever machine's absolute path tagged it — the vault syncs between OSes."""
    try:
        return paths.data_dir().resolve().is_relative_to(VAULT_ROOT.resolve())
    except OSError:
        return False


def _chat_in_vault(obj: dict) -> bool:
    return not obj.get("vault") or obj["vault"] == _vault_star_namespace() or _state_in_vault()


def _chat_request_context(data: dict) -> dict:
    """Use persisted attribution, never an arbitrary client-supplied folder."""
    cid = data.get("chat_id")
    if not cid:
        return {}
    obj = chats.load_chat(cid)
    if obj is None or not _chat_in_vault(obj):
        raise chats.ChatStoreError("No such chat in this vault.", 404)
    return {"chat_id": cid, "area": obj.get("area") or "", "title": obj.get("title") or "Chat"}


def _chat_validate_area(value) -> str:
    area = chats.area_path(value)
    if area and not _vault_star_available(area):
        raise chats.ChatStoreError("Choose a folder visible in the vault map.", 400)
    return area


@app.route("/api/chats", methods=["GET", "POST"])
def api_chats():
    """List conversation metadata (GET) or mint a new conversation (POST)."""
    if request.method == "POST":
        data = request.get_json(silent=True)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise chats.ChatStoreError("Chat must be an object.", 400)
        return jsonify(chats.create_chat(tier=config.get("default_tier"),
                                         area=_chat_validate_area(data.get("area", "")),
                                         vault=_vault_star_namespace()))
    items = [item for item in chats.list_chats() if _chat_in_vault(item)]
    if "area" in request.args:
        area = chats.area_path(request.args["area"])
        items = [item for item in items if item["area"] == area
                 or (area and item["area"].startswith(area + "/"))]
    return jsonify({"chats": items})


@app.route("/api/chats/<cid>", methods=["GET", "PUT", "DELETE"])
def api_chat_one(cid: str):
    """Fetch, replace, or delete one stored conversation."""
    if request.method == "GET":
        obj = chats.load_chat(cid)
        if obj is None or not _chat_in_vault(obj):
            return jsonify({"error": "No such chat."}), 404
        return jsonify(obj)
    if request.method == "DELETE":
        return jsonify({"deleted": chats.delete_chat(cid)})
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Chat must be an object."}), 400
    data["id"] = cid  # the URL is authoritative — a body id can't redirect the write
    existing = chats.load_chat(cid) or {}
    if existing and not _chat_in_vault(existing):
        raise chats.ChatStoreError("No such chat in this vault.", 404)
    data.setdefault("area", existing.get("area") or "")
    if data["area"] != (existing.get("area") or ""):
        data["area"] = _chat_validate_area(data["area"])
    data["vault"] = existing.get("vault") or _vault_star_namespace()
    data.setdefault("created", existing.get("created"))
    return jsonify(chats.save_chat(data))


# ── To-do list ───────────────────────────────────────────────────────────────
# Thin CRUD over todos.py. Deliberately separate from /api/tasks: that one is
# *derived* from vault frontmatter and is read-only, while this list is things
# the user or the chat put on it by hand. Validation lives entirely in the store
# so the chat tools in agent.py can't take a shortcut around it.

@app.errorhandler(todos.TodoStoreError)
def _todo_store_error(e: todos.TodoStoreError):
    return jsonify({"error": e.message}), e.status


@app.route("/api/todos", methods=["GET", "POST"])
def api_todos():
    """List every to-do (GET) or add one (POST)."""
    if request.method == "POST":
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "To-do payload must be an object."}), 400
        return jsonify(todos.add_todo(
            title=data.get("title", ""),
            due=data.get("due", ""),
            note=data.get("note", ""),
            source="manual",
        ))
    # The fingerprint is read *before* the list on purpose. If a write lands
    # between the two, the client adopts a revision older than the data it got,
    # so the next poll sees movement and refetches — the safe direction. Reading
    # it after would hand back a revision newer than the list and lose the edit.
    rev = todos.revision()
    return jsonify({"rev": rev, "todos": todos.list_todos()})


@app.route("/api/todos/<tid>", methods=["PATCH", "DELETE"])
def api_todo_one(tid: str):
    """Update one to-do's fields, or remove it."""
    if request.method == "DELETE":
        return jsonify({"deleted": todos.delete_todo(tid)})
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "To-do payload must be an object."}), 400
    fields = {k: data[k] for k in ("title", "due", "note", "done") if k in data}
    if not fields:
        return jsonify({"error": "Nothing to update."}), 400
    return jsonify(todos.update_todo(tid, **fields))


@app.route("/api/todos/clear-done", methods=["POST"])
def api_todos_clear_done():
    """Drop every completed item at once."""
    return jsonify({"removed": todos.clear_done()})


# ── Daily schedule ───────────────────────────────────────────────────────────
# schedule.py owns the store and the planner. The plan is recomputed on every read
# so vault deadlines, to-dos, and new events all move the flexible blocks.

@app.errorhandler(schedule.ScheduleError)
def _schedule_error(e: schedule.ScheduleError):
    return jsonify({"error": e.message}), e.status


def _schedule_deadlines() -> list[dict]:
    """Open vault deadlines plus dated to-dos, in the shape the planner reads."""
    items = list(load_tasks())
    for todo in todos.list_todos():
        if todo.get("due") and not todo.get("done"):
            items.append({"deadline": todo["due"], "topic": todo.get("title", ""),
                          "tags": [], "status": "active"})
    return items


@app.route("/api/schedule/day")
def api_schedule_day():
    raw = request.args.get("date") or date.today().isoformat()
    day = schedule._parse_date(raw)
    rev = schedule.revision()   # read before the plan, as in /api/todos
    store = schedule.load_store()
    now = datetime.now()
    now_min = now.hour * 60 + now.minute if day == now.date() else None
    learning = None
    if day == now.date():
        ql = quests.list_quests()
        learning = study.queue(ql["quests"], ql["totals"], arcs.list_arcs(),
                               today=day.isoformat(), bridge=arcs.bridge_pair(ql["quests"]))["items"]
    plan = schedule.plan_day(day, store, _schedule_deadlines(), now_min, study=learning)
    return jsonify(dict(plan, rev=rev, google=schedule.google_status(store)))


@app.route("/api/schedule/events", methods=["POST"])
def api_schedule_events():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Event payload must be an object."}), 400
    return jsonify(schedule.add_event(data.get("title"), data.get("date"),
                                      data.get("start"), data.get("end")))


@app.route("/api/schedule/events/<event_id>", methods=["DELETE"])
def api_schedule_event_delete(event_id: str):
    return jsonify({"deleted": schedule.delete_event(event_id)})


@app.route("/api/schedule/settings", methods=["POST"])
def api_schedule_settings():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Settings payload must be an object."}), 400
    return jsonify(schedule.update_settings(data))


@app.route("/api/schedule/sync", methods=["POST"])
def api_schedule_sync():
    data = request.get_json(silent=True) or {}
    return jsonify(schedule.sync_google(force=bool(data.get("force"))))


# ── Quests (task gamification) ───────────────────────────────────────────────
# Assignments become campaigns of small quests (quests.py holds the store and
# the XP rules). Two model calls live here, both in background threads:
#   forge — one router.chat() turn that turns the assignment (+ attached
#           screenshots/PDFs) into a strict JSON plan; the board shows the
#           quest as "forging" until it lands (the vault-revision poll carries a
#           `quests` fingerprint, same pattern as to-dos).
#   guide — the quest's own chat, run through the shared live chat stream
#           (_chat_stream_worker) in research mode, with a finalize hook that
#           records the sources the model actually opened or cited.

QUEST_FORGE_SYSTEM = """You are a supportive, concise quest manager. Convert the user's real assignment into small, concrete, achievable quests. The goal is completed work, not points.

Reply with ONLY one JSON object (no prose, no code fences) of this shape:
{"title": "short assignment name",
 "course": "course slug if obvious, else empty",
 "due": "YYYY-MM-DD only if the assignment states a due date, else empty",
 "summary": "one sentence naming the final deliverable",
 "distraction": {"likely": "the most likely distraction, phrased to follow 'If'", "barrier": "what the user does then, phrased to follow 'then I' (e.g. 'flip the phone face-down and finish the checkpoint') - light and practical, no shaming"},
 "stages": [{"quest": "verb + specific outcome",
             "kind": "learn or do",
             "first": "attempt or example",
             "target_min": 20,
             "done_when": "observable success criterion",
             "starter": "an almost frictionless 2-minute first action",
             "predict": "learn stages only: one question to guess at before starting",
             "checkpoints": ["2-4 concrete actions, each producing an artifact, test result, decision, or written answer"],
             "recall": [{"q": "learn stages only: a short-answer prompt", "a": "its correct answer, 1-3 sentences"}],
             "reward": "a short healthy break or a progress recap",
             "concept": "only when the assignment lists concept ids in [brackets]: the id this stage teaches"}],
 "backlog": ["optional side ideas that are not on the main path"],
 "setup": {"stack": "one id from the Available stacks list, or empty when the work is not code",
           "checks": [{"id": "short-kebab-id", "name": "label", "cmd": "one shell command run from the project root", "pass": "optional regex the output must contain", "timeout": 120}],
           "stages": [{"checks": ["check ids that verify this stage"], "open": ["relative/file/paths to open for this stage"]}],
           "files": [{"path": "relative/path/of/a/file the project needs", "purpose": "what the user will write there"}]}}

Project setup (the "setup" object):
- It configures the user's editor for the quest's project. Pick "stack" only from the Available stacks the user message lists; leave it empty for writing, reading or errands, and then leave checks and files empty too.
- "checks" are commands that verify the work: the stack's test or build command, or a narrower one such as running one test file. Never invent tools the stack does not have. At most 6.
- "stages" has one entry per stage, in the same order, naming which checks prove that stage and which files it touches.
- "files" names the files the user will create, by purpose only. They are created empty with TODOs: never put code, solutions or answers in a purpose.
- When the work needs a tool the stack doesn't provide (a simulator, a compiler, a GPU toolkit), the first checkpoint of the first stage that needs it is the exact install command for the user's machine (given in the user message) plus a one-line command that shows it works. Name the tool's real package; if you are unsure of an install command, point to the tool's official install page instead of guessing.

Stage kinds:
- "learn": the user must be able to do this later without notes (a method, technique, algorithm, or idea an exam or a real project will need). Teach it by doing: its checkpoints are problems to solve, code to run, a model to train, or a result to measure, not reading, summarizing or defining terms. Give it "predict" (a guess about a result they are about to see, such as "what do you think happens to the loss if the learning rate doubles?") and 1-2 "recall" prompts that are closed-notes and short-answer, never multiple choice, and ask them to use the idea rather than recite it: solve a small case like the assignment's, predict an output, find the bug, or say which method applies and why. Answers must come from the assignment or standard course material; if you are unsure of an answer, leave "a" empty rather than guess.
- "do": completion work where the output is the point (write up, format, submit, run, email, fill in). No predict, no recall.
- One assignment usually mixes both, e.g. a lab is "learn how push/pop work" then "do: write and submit the tests". A pure errand is all "do".
- "first": "example" for a learn stage that teaches a new multi-step procedure the user has likely not seen worked yet; otherwise "attempt".

Rules:
- Each stage has 2-4 checkpoints, never more; split a bigger stage in two instead.
- Each stage is one main quest of about 15-25 minutes, in dependency order. A small assignment is one stage; a large one is split into up to 8 stages by milestone.
- Use actionable verbs: implement, solve, test, outline, compare, write, submit.
- Studying: favor working problems, running code or models, and checking results over reading or summarizing. When the work involves code, models or data, every stage ends in something that runs or a number that was measured. Debugging: isolate the bug, test a hypothesis, verify the fix. Research or writing: reward artifacts and decisions, not volume.
- If the task is vague, make the first stage produce a first deliverable that resolves the ambiguity.
- Rewards: water, stretching, a walk, a snack, or a recap. Never games mid-block, never nicotine, excess caffeine, or other substances.
- Never invent requirements, facts, or deadlines that are not in the assignment."""

QUEST_FORGE_REMINDER = ('Reply with ONLY the JSON object {"title", "course", "due", "summary", '
                        '"distraction", "stages": [{"quest", "kind", "first", "target_min", '
                        '"done_when", "starter", "predict", "checkpoints", "recall", "reward", "concept"}], '
                        '"backlog", "setup": {"stack", "checks", "stages", "files"}} - no prose before or after it.')

QUEST_GUIDE_SYSTEM = """You are the user's quest guide inside Regalia, helping with one assignment that has been turned into small quests. Be concise and practical. Make the next useful action obvious and small.

How to help:
- The active stage is either a LEARN stage (the user must be able to do this later without help) or a DO stage (completion work). The app tells you which, and for learn stages it sets a hint level. Follow it exactly, because getting the answer handed over in practice feels like learning but lowers later exam performance.
- On a LEARN stage, be attempt-first: never give the solution, the final code, or the full derivation for the user's own problem above the current hint level. Help them produce it. When you do give the answer (level 4 only), end by asking them to explain why it works, or give one near-identical problem to do themselves.
- On a DO stage, help directly and efficiently: the output is the point.
- Favor doing over theory. Get the user solving a problem, running the code or model, or checking a result as early as possible, and explain only as much of the concept as the next step needs. Don't drill terminology, formal definitions or derivation details the task doesn't use; when their result is right and their reasoning is roughly right, move on instead of polishing the wording.
- When the user wants more practice, give problems rather than more explanation: write one or two at the difficulty they ask for (a quick warm-up, a standard exercise, or a harder open problem), or find a published problem set (an open course's problem sets, textbook exercises, official library tutorials, Kaggle or Colab notebooks) and link it in the resources block.
- Ground answers in the user's vault (lecture notes, course files) when relevant: search for and open the actual notes rather than guessing. Use the web for outside sources when that helps. Reading sources is not studying: after pointing to one, suggest closing it and recalling the key point.
- Never invent file paths, URLs, citations, APIs, or facts. If you can't find something, say so.
- If the user is stuck, shrink the next step until it can be started in under two minutes. If they got distracted, welcome them back neutrally and give the single next action - no lectures.
- Feedback is about the task, not the person: say what was right, what was wrong, and the fix. No praise of ability or effort-for-its-own-sake.
- If the course's notes state an AI or academic-integrity policy, follow it: coach and explain rather than hand over graded answers when the policy requires that.
- Do not award XP yourself or talk about points; the app tracks them.

Output contract (the app parses these; keep them exact):
1. If you opened, used, or are recommending specific sources, end your reply with a fenced block listing them:
```resources
[{"type": "vault", "path": "vault/relative/path.md", "title": "what it is"},
 {"type": "url", "url": "https://...", "title": "what it is"}]
```
Only list vault files you actually opened or confirmed exist, and URLs you fetched or are certain exist.
2. If the quest card itself should change (for example a smaller first step when the user is stuck), add a second fenced block:
```quest
{"add_checkpoints": ["a smaller concrete step"], "next_action": "a two-minute starter",
 "add_recall": [{"q": "a closed-notes short-answer prompt", "a": "its answer"}]}
```
All keys are optional. Use "add_recall" when a concept came up that the user should be able to produce later. The user decides whether to apply it.
3. When the user asks to see, draw, plot, graph, animate or visualize something, or a picture would make the idea click (geometry, functions, vectors and matrices, data structures, an algorithm stepping, data flowing through a system), add a fenced viz block. The app runs it as JavaScript in a sandboxed frame under your reply, with the globals below plus d3 v7 and KaTeX. It has no network and no imports.
```viz
// title: Ax as a combination of the columns
const P = plane({x: [-4, 4], y: [-3, 3]});
const x1 = slider('$x_1$', -2, 2, 1, 0.1), x2 = slider('$x_2$', -2, 2, 1, 0.1);
draw(() => {
  const a1 = [2, 1], a2 = [-1, 1];
  const u = [x1() * a1[0], x1() * a1[1]], v = [x2() * a2[0], x2() * a2[1]];
  P.vector(u, {label: '$x_1 a_1$', color: 'blue'});
  P.vector(v, {from: u, label: '$x_2 a_2$', color: 'green'});
  P.point([u[0] + v[0], u[1] + v[1]], {label: '$Ax$', color: 'accent'});
});
readout(() => `$x_1 = ${fmt(x1())},\\\\ x_2 = ${fmt(x2())}$`);
```
The kit:
- plane({x: [min, max], y: [min, max], height}) returns P; a unit is square when the ranges are similar. Shapes: P.fn(x => y, {label, domain}), P.param(t => [x, y], [t0, t1]), P.point([x, y], {label}), P.vector([dx, dy], {from, label}), P.segment(a, b), P.line(a, b) (infinite), P.polygon(points), P.circle(center, r), P.area(f, [a, b], {g}) (shades between f and g, default 0), P.grid([[a, b], [c, d]]) (the integer grid under a 2x2 matrix, given by rows, with its basis vectors), P.text([x, y], str).
- diagram({height}) returns D in pixel coordinates, 600 wide: D.box(x, y, w, h, label, {fill}), D.arrow([x1, y1], [x2, y2], {label, curve, dash}), D.text([x, y], str), D.circle([x, y], r, label), D.array(values, {highlight: {index: color}, pointers: {name: index}}), D.graph({nodes: [{id, label}], edges: [[from, to, label]], directed, layout: 'tree' | 'force' | 'circle', highlight: {id: color}}).
- Controls return getters: slider(name, min, max, value, step), toggle(name, on), choice(name, options, value), button(name, fn), drag(P, [x, y], {label, snap}) (a point the user drags; returns [x, y]).
- draw(() => ...) runs now and again whenever a control changes, first erasing what it drew last time; shapes drawn outside draw() stay. animate(t => ..., {duration, loop}) works the same with t in seconds and a play button. readout(() => str) is a live line, note(str) a caption, fmt(x, digits) formats numbers.
- Every option object takes color: 'accent', 'blue', 'green', 'red', 'purple', 'muted', or 0-5. Labels and strings accept $...$ TeX; inside JS strings double each backslash ('$\\\\lambda_1$').
Rules: start the block with a "// title:" line. One figure per block, at most two blocks per reply, under about 80 lines each. Compute positions in code from the math; never hand-place points that should be computed. When the idea has a parameter, make it interactive, and say in the reply what to change and what to notice. On a LEARN stage, a visualization shows the concept, never the answer to the user's own checkpoint or recall problem above the current hint level: use a different example, or let them find the value with a control. If the kit can't draw what was asked, say so instead of drawing something else.

Today is {today}."""

# The ladder the app enforces on learn stages (quests.hint moves the rung).
QUEST_HINT_RUNGS = {
    0: "Hint level 0: do not explain the solution. Ask what they have tried, or ask one question that points at where to look.",
    1: "Hint level 1: name the relevant principle, definition, or lecture idea. Do not apply it to their problem.",
    2: "Hint level 2: give the specific next step, or point at the line or case that is wrong. Not the full solution.",
    3: "Hint level 3: work a similar but different example step by step, then ask them to apply it to their own problem.",
    4: "Hint level 4: the full answer is allowed now. Give it, then ask them to explain why it works or give one near-identical problem.",
}
QUEST_TEACH_MODE = ("TEACH-BACK MODE: play a classmate who half-understands the active stage's "
                    "concept. Hold one plausible misconception and ask the user to explain the idea "
                    "to you. React to their explanation honestly: say what convinced you and what "
                    "still confuses you. Don't lecture and don't reveal you were testing them until "
                    "they've explained it; then name the misconception and whether they fixed it.")
# One teaching step (LearnHarness's predict → explain → check). The app refuses
# this mode until the stage's prediction is in, so the explanation always has
# the learner's own guess to build on.
QUEST_EXPLAIN_MODE = ("EXPLAIN MODE: teach exactly one reasoning step, the active stage's concept. "
                      "Start from the user's prediction: say plainly what in it was right and what "
                      "wasn't. Then give the step, building only on ideas they already hold (listed "
                      "under ARC CONTEXT when present) so it lands as obviously true, not merely "
                      "familiar: one short explanation, a concrete case, no wall of text. End with "
                      "ONE small thing to do that applies the step to a new case (a problem to work, "
                      "or a change to run and observe), and do not answer it. "
                      "Do not solve the stage's checkpoints or recall prompts.")

_QUEST_FENCE = {
    name: re.compile(r"```" + name + r"[ \t]*\n([\s\S]*?)```", re.IGNORECASE)
    for name in ("resources", "quest")
}
# Visualizations the guide writes (```viz, raw JavaScript for static/vizkit.js).
# The page runs them in a sandboxed, network-less frame (qxVizDoc in index.html).
_QUEST_VIZ_FENCE = re.compile(r"```viz[ \t]*\n([\s\S]*?)```", re.IGNORECASE)
_QUEST_VIZ_TITLE = re.compile(r"^\s*//\s*title:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
QUEST_VIZ_MAX = 2            # figures kept per reply
QUEST_VIZ_CHARS = 20_000     # code per figure
QUEST_VIZ_HISTORY = 3        # replies whose figure code the guide sees again
# Vault-reading tools whose path argument names a file the model actually opened.
_QUEST_READ_TOOLS = {"read_note": ("path", "note"), "read_file": ("path",),
                     "Read": ("file_path", "path")}
_QUEST_URL_TOOLS = {"fetch_url", "WebFetch"}
_QUEST_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_QUEST_CLI_AUTOATTACH = 4    # assignment files re-sent to the claude tier per turn


# LaTeX in model JSON: \frac, \theta, \beta, \right are *valid* JSON escapes
# (\f \t \b \r) that silently decode to control characters, and \alpha, \sum,
# \{ are invalid ones that fail the parse. Double the backslash wherever the
# escape is clearly TeX. Already-escaped \\frac is consumed as a \\ pair first,
# so the pass is a no-op on correct JSON. \n and \t mean newline/tab unless the
# letters after them spell a TeX command (\nabla, \theta); "\nThen" stays a newline.
_JSON_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|[A-Za-z]+|.)", re.S)
_TEX_N = frozenset({"nabla", "neq", "nu", "neg", "not", "notin", "nmid", "nleq", "ngeq",
                    "nexists", "nsubseteq", "nparallel", "newline"})
_TEX_T = frozenset({"theta", "tau", "times", "text", "textbf", "textit", "textrm", "texttt",
                    "tilde", "top", "to", "triangle", "tfrac", "tan", "tanh", "therefore",
                    "textstyle", "tag", "tbinom"})


def _tex_safe_json(raw: str) -> str:
    def fix(m):
        tok = m.group(1)
        head = tok[0]
        if not head.isalpha():
            return m.group(0) if head in '"\\/' else "\\\\" + tok
        if len(tok) == 5 and head == "u" and re.fullmatch(r"u[0-9a-fA-F]{4}", tok):
            return m.group(0)
        if head in "bfr":
            return m.group(0) if len(tok) == 1 else "\\\\" + tok
        if head == "n":
            return "\\\\" + tok if tok in _TEX_N else m.group(0)
        if head == "t":
            return "\\\\" + tok if tok in _TEX_T else m.group(0)
        return "\\\\" + tok
    return _JSON_ESCAPE.sub(fix, raw)


def _quest_json(text: str):
    """The first JSON object in a model reply (tolerates fences and preamble)."""
    raw = str(text or "")
    fence = re.search(r"```(?:json)?\s*\n([\s\S]*?)```", raw)
    if fence:
        raw = fence.group(1)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(_tex_safe_json(raw[start:end + 1]))
    except ValueError:
        return None


def _quest_attachments(q: dict, rids=None, origins=()) -> list[dict]:
    """Quest file resources → router attachment dicts (traversal-safe)."""
    out = []
    for r in q.get("resources") or []:
        if r.get("kind") != "file":
            continue
        if not ((rids and r.get("id") in rids) or (origins and r.get("origin") in origins)):
            continue
        try:
            path, rec = quests.file_path(q["id"], r["id"])
        except quests.QuestStoreError:
            continue
        out.append({"path": str(path), "name": rec.get("name") or path.name,
                    "mime": rec.get("mime") or ""})
    return out


_MACHINE: list[str] = []


def _machine_line() -> str:
    """The user's machine in one line, for the forge: OS, WSL on Windows, and
    an NVIDIA GPU if one answers. Install commands and checks can then fit the
    machine, so tool setup isn't left to the learner. Probed once per process."""
    if not _MACHINE:
        import platform
        import shutil
        bits = [f"{platform.system()} {platform.release()}".strip()]
        if sys.platform == "win32" and shutil.which("wsl"):
            bits.append("WSL available")
        if shutil.which("nvidia-smi") and not app.config.get("TESTING"):
            try:
                out = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True,
                                     timeout=5).stdout.splitlines()
                name = out[0].split(":", 1)[1].split("(UUID")[0].strip() if out else ""
                if name:
                    bits.append("GPU: " + name)
            except (OSError, subprocess.SubprocessError, IndexError):
                pass
        _MACHINE.append("; ".join(b for b in bits if b))
    return _MACHINE[0]


def _quest_forge_worker(qid: str, tier: str, model) -> None:
    try:
        q = quests.load_quest(qid)
        parts = [f"Today is {date.today().isoformat()}."]
        if q.get("course"):
            parts.append(f"Course: {q['course']}")
        if q.get("due"):
            parts.append(f"Due (set by the user): {q['due']}")
        parts.append("Assignment:\n" + (q.get("assignment") or q.get("title") or ""))
        stack_list = stacks.list_stacks(VAULT_ROOT)
        parts.append("Available stacks: " + ("; ".join(
            f"{s['id']} ({s['description'] or s['name']})" for s in stack_list) or "none"))
        parts.append("The user's machine: " + _machine_line())
        atts = _quest_attachments(q, origins=("assignment",))
        if atts:
            parts.append("The assignment's own files are attached - read them.")
        # Restated last: account CLIs frame attachments as "read these to answer",
        # which pulls the model into a chatty prose plan unless the format is the
        # final thing it reads (seen with the claude tier).
        parts.append(QUEST_FORGE_REMINDER)
        result = router.chat(
            [{"role": "user", "content": "\n\n".join(parts)}], tier=tier,
            system=QUEST_FORGE_SYSTEM, max_tokens=3000, model=model, attachments=atts,
        )
        plan = _quest_json(result.get("reply"))
        if plan is None or not plan.get("stages"):
            # One repair turn: the prose plan usually has the right content in
            # the wrong shape, so ask for the conversion rather than a re-plan.
            repair = router.chat(
                [{"role": "user", "content": "Convert this quest plan into the JSON object "
                  "described in your instructions. Keep its stages and checkpoints; "
                  "drop anything else.\n\n" + str(result.get("reply") or "")[:12000]
                  + "\n\n" + QUEST_FORGE_REMINDER}],
                tier=tier, system=QUEST_FORGE_SYSTEM, max_tokens=3000, model=model,
            )
            plan = _quest_json(repair.get("reply"))
        if plan is None:
            raise quests.QuestStoreError("The model didn't return a readable plan.", 502)
        q = quests.apply_plan(qid, plan, stack_ids=[s["id"] for s in stack_list])
        if quest_projects.wants_project(q):
            # A code quest gets its folder now, so Open in Regalia Code lands
            # straight in a skeleton. Failing here must not fail the plan.
            try:
                quest_project_core(qid)
            except (quest_projects.ProjectError, quests.QuestStoreError, OSError) as e:
                print(f"[quests] couldn't scaffold the project for {qid}: {getattr(e, 'message', e)}")
    except router.RouterError as e:
        _quest_forge_fail(qid, e.message)
    except quests.QuestStoreError as e:
        _quest_forge_fail(qid, e.message)
    except Exception as e:  # noqa: BLE001 — never leave a quest stuck "forging"
        _quest_forge_fail(qid, f"Unexpected error: {e}")


def _quest_forge_fail(qid: str, message: str) -> None:
    try:
        quests.set_forging(qid, error=message or "Planning failed.")
    except quests.QuestStoreError:
        pass   # deleted while forging


def quest_forge_start(qid: str, tier: str | None = None, model=None) -> None:
    """Kick off planning in the background (also used by agent.add_quest)."""
    tier = tier if tier in router.TIERS else (config.get("default_tier") or "fast")
    threading.Thread(target=_quest_forge_worker, args=(qid, tier, model), daemon=True).start()


def _quest_vault_rel(raw: str) -> str:
    """A tool path or cited path → vault-relative posix path, or '' if not a
    real, browsable vault file (same guard as /api/vault-preview)."""
    text = str(raw or "").strip().strip("'\"")
    if not text or "://" in text:
        return ""
    root = VAULT_ROOT.resolve()
    p = Path(text)
    target = (p if p.is_absolute() else root / text.replace("\\", "/").lstrip("/")).resolve()
    try:
        rel = target.relative_to(root)
    except ValueError:
        return ""
    if not target.is_file():
        return ""
    if not _browser_rel_allowed(rel) and rel.as_posix().lower() != "home.md":
        return ""
    return rel.as_posix()


def _quest_url(raw: str) -> str:
    url = str(raw or "").strip()
    parsed = urllib.parse.urlparse(url)
    return url if parsed.scheme in ("http", "https") and parsed.netloc else ""


def _quest_vault_resource(rel: str, title: str, origin: str = "agent") -> dict:
    ext = posixpath.splitext(rel)[1].lower()
    return {"kind": "vault", "path": rel, "name": title or posixpath.basename(rel),
            "mime": "image/*" if ext in _QUEST_IMAGE_EXTS else "", "origin": origin}


def _quest_split_fence(reply: str, name: str):
    """Pull a ```name block out of a reply → (reply_without_it, parsed_json|None)."""
    match = _QUEST_FENCE[name].search(reply or "")
    if not match:
        return reply, None
    try:
        data = json.loads(_tex_safe_json(match.group(1)))
    except ValueError:
        data = None
    return (reply[:match.start()] + reply[match.end():]).strip(), data


def _quest_split_viz(reply: str) -> tuple[str, list[dict]]:
    """Pull every ```viz block out of a reply -> (reply_without_them, figures)."""
    figs = []
    for m in _QUEST_VIZ_FENCE.finditer(reply or ""):
        code = m.group(1).strip()
        if code and len(figs) < QUEST_VIZ_MAX:
            t = _QUEST_VIZ_TITLE.search(code)
            figs.append({"title": (t.group(1).strip() if t else "Visualization")[:120],
                         "code": code[:QUEST_VIZ_CHARS]})
    return _QUEST_VIZ_FENCE.sub("", reply or "").strip(), figs


def _quest_chat_finalize(qid: str, reply: str, steps: list, model_used: str) -> str:
    reply, figs = _quest_split_viz(reply)
    reply, cited = _quest_split_fence(reply, "resources")
    reply, proposal = _quest_split_fence(reply, "quest")
    found: list[dict] = []
    # Cited sources first so their friendlier titles win the dedupe…
    for item in cited if isinstance(cited, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type") or item.get("kind")
        title = str(item.get("title") or "")
        if kind == "vault":
            rel = _quest_vault_rel(item.get("path"))   # a cited path must exist
            if rel:
                found.append(_quest_vault_resource(rel, title))
        elif kind == "url":
            url = _quest_url(item.get("url"))
            if url:
                found.append({"kind": "url", "url": url, "name": title or url, "origin": "agent"})
    # …then whatever the model actually opened, from the live activity log.
    for ev in steps:
        if ev.get("type") != "tool":
            continue
        name, inp = ev.get("tool"), ev.get("input") or {}
        if name in _QUEST_READ_TOOLS:
            for key in _QUEST_READ_TOOLS[name]:
                rel = _quest_vault_rel(inp.get(key))
                if rel:
                    found.append(_quest_vault_resource(rel, ""))
                    break
        elif name in _QUEST_URL_TOOLS:
            url = _quest_url(inp.get("url"))
            if url:
                found.append({"kind": "url", "url": url, "name": url, "origin": "agent"})
    clean_proposal = None
    if isinstance(proposal, dict):
        adds = [str(a).strip()[:200] for a in (proposal.get("add_checkpoints") or [])
                if isinstance(a, str) and a.strip()][:3]
        nxt = str(proposal.get("next_action") or "").strip()[:200]
        recall = [{"q": str(r.get("q") or "").strip()[:300], "a": str(r.get("a") or "").strip()[:1200]}
                  for r in (proposal.get("add_recall") or []) if isinstance(r, dict)
                  and str(r.get("q") or "").strip()][:3]
        if adds or nxt or recall:
            clean_proposal = {"add_checkpoints": adds, "next_action": nxt, "add_recall": recall}
    try:
        recs = quests.add_resources(qid, found) if found else []
        quests.append_chat(qid, {
            "role": "assistant", "content": reply or ("" if figs else "…(the model went quiet — try again)"),
            "model": model_used, "resources": list(dict.fromkeys(r["id"] for r in recs)),
            "proposal": clean_proposal, "viz": figs,
        })
    except quests.QuestStoreError:
        pass   # quest deleted mid-turn; the live reply still shows
    return reply


def _quest_chat_system(q: dict, mode: str = "", hint: dict | None = None) -> str:
    """The guide's system prompt: protocol, quest state, and for learn stages the
    hint rung the app has set. Recall *answers* are never included, so the guide
    can't leak a closed-notes check it doesn't know the answer key for."""
    stages = q.get("stages") or []
    idx = q.get("active_stage") or 0
    lines = [QUEST_GUIDE_SYSTEM.replace("{today}", date.today().isoformat()), "",
             "=== QUEST ===", f"Title: {q.get('title')}"]
    if q.get("course"):
        lines.append(f"Course: {q['course']}")
    if q.get("due"):
        lines.append(f"Due: {q['due']}")
    if q.get("summary"):
        lines.append(f"Deliverable: {q['summary']}")
    for i, s in enumerate(stages):
        mark = "cleared" if s.get("cleared") else ("ACTIVE" if i == idx else "later")
        kind = (s.get("kind") or "do").upper()
        lines.append(f"Stage {i + 1} [{mark}, {kind}]: {s.get('title')} — done when: {s.get('done_when')}")
        if i == idx:
            for c in s.get("checkpoints") or []:
                lines.append(f"  [{'x' if c.get('done') else ' '}] {c.get('text')}")
            if s.get("prediction"):
                lines.append(f"  The user predicted, before starting: {s['prediction']!r} "
                             f"(to the question {s.get('predict')!r}). Contrast it with the correct account once they've worked it.")
            recall = s.get("recall") or []
            if recall:
                lines.append("  Closed-notes recall prompts for this stage (the app runs these; never answer them for the user):")
                lines += [f"  - {k.get('q')}" for k in recall]
    active = stages[idx] if 0 <= idx < len(stages) else {}
    lines += _quest_arc_context(q, active)
    lines.append("=== GUIDANCE FOR THIS TURN ===")
    if mode == "teach":
        lines.append(QUEST_TEACH_MODE)
    elif mode == "explain":
        lines.append(QUEST_EXPLAIN_MODE)
    elif active.get("kind") == "learn" and not active.get("cleared"):
        level = (hint or active.get("hint") or {}).get("level", 0)
        if active.get("first") == "example" and level < 4:
            lines.append("This stage teaches a new procedure: if the user hasn't seen it worked yet, "
                         "open with one short worked example, then give a similar problem with the "
                         "last step or two left for them (a faded example).")
        lines.append(QUEST_HINT_RUNGS.get(level, QUEST_HINT_RUNGS[0]))
        if (hint or {}).get("rapid"):
            lines.append("They asked for several hints quickly: show the worked example now rather than another question.")
    else:
        lines.append("DO stage (or cleared): help directly.")
    stats = quests._learning([q])
    if stats["first_try_n"] >= 3 and stats["first_try_pct"] is not None and stats["first_try_pct"] < 50:
        lines.append(f"The user's first-try recall on this quest is {stats['first_try_pct']}%: "
                     "keep steps and examples smaller than usual.")
    res = q.get("resources") or []
    if res:
        lines.append("Resources already attached to this quest:")
        for r in res[:40]:
            where = r.get("path") or r.get("url") or f"(uploaded file) {r.get('name')}"
            lines.append(f"- {r.get('name') or where}: {where}")
    lines += ["=== ASSIGNMENT ===", (q.get("assignment") or "")[:6000], "=== END ==="]
    return "\n".join(lines)


def _quest_arc_context(q: dict, active: dict) -> list[str]:
    """For a quest an arc forged: the concept this stage teaches, what it builds
    on, and what the learner already holds or finds shaky — so explanations
    start from their edge, not from zero. No probe answers or solutions."""
    if not q.get("arc"):
        return []
    try:
        a = arcs.load_arc(q["arc"])
    except quests.QuestStoreError:
        return []
    v = arcs.view(a)
    by_id = {c["id"]: c for c in v["concepts"]}
    lines = ["=== ARC CONTEXT ===", f"This quest is part of a long learning arc: {a.get('title')}.",
             f"Goal: {a.get('goal', '')[:1500]}"]
    if a.get("edge"):
        lines.append(f"Where the learner's understanding stopped when probed: {a['edge']}")
    cid = active.get("concept") or ""
    c = by_id.get(cid)
    if c:
        lines.append(f"Active stage teaches concept {cid}: {c['title']} — {c['claim']}")
        prem = [by_id[p] for p in c["premises"] if p in by_id]
        if prem:
            lines.append("It builds on: " + "; ".join(f"{p['title']} ({p['status']}) — {p['claim']}" for p in prem))
    held = [x["title"] for x in v["concepts"] if x["status"] in ("known", "done")]
    if held:
        lines.append("Already holds: " + "; ".join(held[:40]))
    weak = [x["title"] for x in v["concepts"] if x.get("weak")]
    if weak:
        lines.append("Shaky (graded attempts under 60%): " + "; ".join(weak[:12]))
    return lines


def _quest_chat_history(q: dict, message: str) -> list[dict]:
    """Recent transcript as alternating turns (a failed turn can leave two user
    messages in a row; merge them rather than send an invalid sequence)."""
    out: list[dict] = []
    recent = (q.get("chat") or [])[-24:]
    # The guide sees the code of its last few figures again, so "fix it" or
    # "add a slider for b" can edit the figure; older ones show as a title.
    with_code = {id(m) for m in [m for m in recent if m.get("viz")][-QUEST_VIZ_HISTORY:]}
    for m in recent + [{"role": "user", "content": message}]:
        content = str(m.get("content") or "")
        for f in m.get("viz") or []:
            content += (f"\n\n```viz\n{f.get('code', '')}\n```" if id(m) in with_code
                        else f"\n\n(drew a figure: {f.get('title', '')})")
        if m.get("role") not in ("user", "assistant") or not content.strip():
            continue
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n\n" + content
        else:
            out.append({"role": m["role"], "content": content})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


@app.errorhandler(quests.QuestStoreError)
def _quest_store_error(e: quests.QuestStoreError):
    return jsonify({"error": e.message}), e.status


def _quest_upload(qid: str, f, origin: str) -> dict:
    """Validate and store one uploaded file (same limits as chat attachments)."""
    name = f.filename or "file"
    ext = os.path.splitext(name)[1].lower()
    if ext not in ALLOWED_ATTACH_EXTS:
        allowed = ", ".join(sorted(ALLOWED_ATTACH_EXTS))
        raise quests.QuestStoreError(f"Can't attach {ext or 'that file'} — allowed: {allowed}.", 400)
    data = f.read(MAX_ATTACH_BYTES + 1)
    if not data:
        raise quests.QuestStoreError(f"{name} is empty.", 400)
    if len(data) > MAX_ATTACH_BYTES:
        raise quests.QuestStoreError(f"{name} is too large (max 25 MB).", 400)
    return quests.store_file(qid, name, data, f.mimetype or "", origin=origin)


@app.route("/api/quests", methods=["GET", "POST"])
def api_quests():
    """List quest summaries (GET) or create one from an assignment (POST,
    multipart: assignment/title/course/due/tier/model + files)."""
    if request.method == "GET":
        rev = quests.revision()   # read before the list, as in /api/todos
        out = quests.list_quests()
        # Arc practice pays XP on the arc, so the level counts it too.
        arc_list = arcs.list_arcs()
        out["totals"]["xp"] += sum(a.get("xp") or 0 for a in arc_list)
        out["totals"]["practice_due"] = sum(a.get("practice_due") or 0 for a in arc_list
                                            if a.get("status") != "archived")
        return jsonify(dict(out, rev=rev))
    form = request.form if (request.form or request.files) else (request.get_json(silent=True) or {})
    files = request.files.getlist("files") if request.files else []
    q = quests.create_quest(
        form.get("assignment", ""), title=form.get("title", ""),
        course=form.get("course", ""), due=form.get("due", ""),
    )
    try:
        for f in files[:12]:
            _quest_upload(q["id"], f, "assignment")
    except quests.QuestStoreError:
        quests.delete_quest(q["id"])
        raise
    quest_forge_start(q["id"], str(form.get("tier") or "").lower() or None,
                      (form.get("model") or "").strip() or None)
    return jsonify(quests.load_view(q["id"]))


@app.route("/api/quests/reviews", methods=["GET", "POST"])
def api_quest_reviews():
    """GET: one run of review cards due today (at most study.REVIEW_RUN, most
    overdue first), interleaved, without answers, plus `due` (all due today).
    POST: record a finished run's prediction vs result ({predicted, total, correct})."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        return jsonify(quests.record_run(data.get("predicted"), data.get("total"), data.get("correct")))
    return jsonify({"cards": quests.due_reviews(study.REVIEW_RUN), "due": len(quests.due_reviews())})


@app.route("/api/quests/<qid>", methods=["GET", "PATCH", "DELETE"])
def api_quest_one(qid: str):
    if request.method == "DELETE":
        return jsonify({"deleted": quests.delete_quest(qid)})
    if request.method == "PATCH":
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Quest payload must be an object."}), 400
        fields = {k: data[k] for k in ("title", "course", "due", "status", "assignment", "distraction")
                  if k in data}
        quests.update_quest(qid, **fields)
    return jsonify(quests.load_view(qid))


@app.route("/api/quests/<qid>/forge", methods=["POST"])
def api_quest_forge(qid: str):
    """Re-plan a quest (after a failure, or with another tier)."""
    data = request.get_json(silent=True) or {}
    q = quests.load_quest(qid)
    if q.get("status") == "forging":
        return jsonify({"error": "Already planning this one."}), 409
    if any(s.get("started") for s in q.get("stages") or []):
        return jsonify({"error": "Progress is recorded on this quest; re-planning would discard it."}), 409
    quests.set_forging(qid)
    quest_forge_start(qid, str(data.get("tier") or "").lower() or None,
                      (data.get("model") or "").strip() or None)
    return jsonify(quests.load_view(qid))


@app.route("/api/quests/<qid>/act", methods=["POST"])
def api_quest_act(qid: str):
    """One player action (start / check / finish / resume / lesson / recall_* /
    review* / …). The rules live in quests.act."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("action"), str):
        return jsonify({"error": "Say which action."}), 400
    kw = {k: data[k] for k in ("stage", "checkpoint", "done", "proof", "text", "first", "recall",
                               "grade", "card", "blank", "kind", "answer", "evidence", "source",
                               "setup") if k in data}
    if data["action"] == "set_setup":
        kw["stack_ids"] = stacks.stack_ids(VAULT_ROOT)
    out = quests.act(qid, data["action"], **kw)
    if data["action"] == "finish" and (out.get("quest") or out).get("status") == "complete":
        _study_prep_soon()      # an arc's next quest is forged while the clear screen shows
    return jsonify(out)


# ── Project stacks (Regalia Code setup templates) ────────────────────────────

@app.errorhandler(stacks.StackError)
def _stack_error(e: stacks.StackError):
    return jsonify({"error": e.message}), e.status


@app.route("/api/stacks")
def api_stacks():
    return jsonify({"stacks": stacks.list_stacks(VAULT_ROOT)})


@app.route("/api/stacks/<stack_id>")
def api_stack(stack_id: str):
    return jsonify(stacks.load_stack(VAULT_ROOT, stack_id))


# ── Quest project folders (quest_projects.py) ────────────────────────────────

@app.errorhandler(quest_projects.ProjectError)
def _project_error(e: quest_projects.ProjectError):
    return jsonify({"error": e.message}), e.status


_QUEST_PROJECT_LOCK = threading.Lock()   # forge worker and a click can race


def _quest_marker(q: dict) -> dict | None:
    """The .regalia/quest.json link Regalia Code and its bridge read, or None
    while this server hasn't published a URL (then the editor writes it)."""
    ident = dashboard_instances.identity(VAULT_ROOT)
    if not str(ident.get("url") or "").startswith(("http://", "https://")):
        return None
    marker = {"version": 1, "questId": q["id"], "dashboardUrl": ident["url"],
              "dashboardId": ident["dashboard_id"]}
    if q.get("arc"):
        marker["arcId"] = q["arc"]
    return marker


def quest_project_core(qid: str) -> dict:
    """Make (or find) the quest's project folder under quests/, grouped by arc.
    Idempotent: a recorded folder is reused, and missing skeleton files are
    restored without touching existing ones."""
    with _QUEST_PROJECT_LOCK:
        q = quests.load_quest(qid)
        if q.get("status") in ("forging", "error"):
            raise quests.QuestStoreError("This quest is still being planned.", 409)
        arc = None
        if q.get("arc"):
            try:
                arc = arcs.load_arc(q["arc"])
            except quests.QuestStoreError:
                arc = None   # arc deleted: file the quest by course instead
        listed = quests.list_quests()["quests"]
        rel = (q.get("project") or {}).get("path") or ""
        created = not rel
        if created:
            siblings = [s["project"] for s in listed
                        if arc and s.get("arc") == arc["id"] and s.get("project")]
            rel = quest_projects.plan_location(VAULT_ROOT, q, arc, siblings)
        stack = None
        stack_id = (q.get("setup") or {}).get("stack") or ""
        if stack_id:
            try:
                stack = stacks.load_stack(VAULT_ROOT, stack_id)
            except stacks.StackError:
                stack = None
        files = quest_projects.skeleton(q, stack=stack, marker=_quest_marker(q), arc=arc)
        result = quest_projects.scaffold(VAULT_ROOT, rel, files)
        if created:
            quests.set_project(qid, rel)
        if arc:
            mine = [s if s["id"] != qid else {**s, "project": rel} for s in listed
                    if s.get("arc") == arc["id"]]
            quest_projects.write_arc_index(VAULT_ROOT, posixpath.dirname(rel), arc, mine)
    _vault_changed()
    return {**result, "created": created, "vault_root": str(VAULT_ROOT.resolve())}


@app.route("/api/quests/<qid>/project", methods=["POST"])
def api_quest_project(qid: str):
    """Create or restore the quest's project folder; returns its vault path."""
    return jsonify(quest_project_core(qid))


@app.route("/api/quests/<qid>/files", methods=["POST"])
def api_quest_files(qid: str):
    files = request.files.getlist("files") or request.files.getlist("file")
    if not files:
        return jsonify({"error": "No file sent."}), 400
    return jsonify({"resources": [_quest_upload(qid, f, "user") for f in files[:12]]})


@app.route("/api/quests/<qid>/files/<rid>")
def api_quest_file(qid: str, rid: str):
    path, rec = quests.file_path(qid, rid)
    response = send_file(path, mimetype=rec.get("mime") or None, conditional=True,
                         download_name=rec.get("name") or path.name)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/api/quests/<qid>/resources", methods=["POST"])
def api_quest_resources(qid: str):
    """Pin a vault file or a URL to the quest by hand."""
    data = request.get_json(silent=True) or {}
    if data.get("path"):
        rel = _quest_vault_rel(data["path"])
        if not rel:
            return jsonify({"error": "That isn't a file in the vault."}), 400
        item = _quest_vault_resource(rel, str(data.get("title") or ""), origin="user")
    else:
        url = _quest_url(data.get("url"))
        if not url:
            return jsonify({"error": "Give a vault path or an http(s) link."}), 400
        item = {"kind": "url", "url": url, "name": str(data.get("title") or url), "origin": "user"}
    return jsonify(quests.add_resources(qid, [item])[0])


@app.route("/api/quests/<qid>/resources/<rid>", methods=["DELETE"])
def api_quest_resource_delete(qid: str, rid: str):
    return jsonify({"deleted": quests.remove_resource(qid, rid)})


@app.route("/api/quests/<qid>/chat", methods=["POST", "DELETE"])
def api_quest_chat(qid: str):
    """Start a guide turn on the shared live chat stream; poll /api/chat/stream/<id>."""
    if request.method == "DELETE":
        quests.clear_chat(qid)
        return jsonify({"ok": True})
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    rids = [r for r in (data.get("files") or []) if isinstance(r, str)][:8]
    if not message and not rids:
        return jsonify({"error": "Ask something first."}), 400
    tier = str(data.get("tier") or config.get("default_tier") or "fast").strip().lower()
    if tier not in router.TIERS:
        return jsonify({"error": f"Unknown tier '{tier}'."}), 400
    raw_model = data.get("model")
    model = (raw_model.strip() if tier in ("fast", "chatgpt", "google", "claude")
             and isinstance(raw_model, str) and raw_model.strip() else None)
    q = quests.load_quest(qid)
    # The hint ladder moves before the turn, in code: "answer" is refused until
    # the user has sent an attempt, whatever the model would have done.
    hint_mode = data.get("hint") if data.get("hint") in ("next", "attempt", "answer", "bypass") else "ask"
    mode = data.get("mode") if data.get("mode") in ("teach", "explain") else ""
    hint_state = None
    stage = q.get("active_stage") or 0
    stages = q.get("stages") or []
    if mode == "explain":
        s = stages[stage] if 0 <= stage < len(stages) else {}
        if s.get("kind") != "learn":
            return jsonify({"error": "Explain works on learn stages."}), 409
        if s.get("predict") and not s.get("prediction"):
            return jsonify({"error": "Make your prediction first: the explanation builds on it."}), 409
    if 0 <= stage < len(stages) and stages[stage].get("kind") == "learn":
        hint_state = quests.hint(qid, stage, hint_mode)
    message = message or "(see attached file(s))"
    atts = _quest_attachments(q, rids=set(rids))
    if tier == "claude":
        # The Claude CLI reads files as well as it uses tools, so it gets the
        # assignment's own screenshots every turn; the in-process tiers would
        # drop off the vault-tool loop with attachments, so they only get files
        # attached on this turn.
        seen = {a["path"] for a in atts}
        atts += [a for a in _quest_attachments(q, origins=("assignment",))
                 if a["path"] not in seen][:_QUEST_CLI_AUTOATTACH]
    history = _quest_chat_history(q, message)
    names = [r.get("name") for r in q.get("resources") or [] if r.get("id") in rids]
    quests.append_chat(qid, {"role": "user", "content": message,
                             "attachments": [{"name": n} for n in names if n]})

    run_id = uuid.uuid4().hex[:12]
    with _CHAT_STREAMS_LOCK:
        _CHAT_STREAMS[run_id] = {
            "id": run_id, "status": "running", "steps": [], "reply": "", "model": "",
            "error": None,
            "started": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        _trim_chat_streams_locked()
    threading.Thread(
        target=_chat_stream_worker,
        args=(run_id, history, _quest_chat_system(q, mode, hint_state), model, atts, False, tier),
        kwargs={"research": True,
                "finalize": lambda reply, steps, used: _quest_chat_finalize(qid, reply, steps, used)},
        daemon=True,
    ).start()
    return jsonify({"ok": True, "run_id": run_id})


# ── Arcs (long learning goals over many quests) ──────────────────────────────
# arcs.py holds the store and rules; these are its model calls (probe, follow-up
# probe, whole-map and per-section plans, practice problems, practice grading)
# plus the just-in-time quest forge, all background threads that end by
# clearing (or failing) the arc's `job`. The page sees progress through the
# same `quests` fingerprint on /api/vault-revision (arcs live in that folder).
# Vault notes [[linked]] from the goal are read into every prompt, and pinned to
# each quest the arc forges, so the arc is grounded in the user's own material.

ARC_PROBE_SYSTEM = """You are probing what a learner already understands before they are taught a goal. Write quick questions that locate where their understanding stops, across the prerequisites the goal depends on, so the teaching can start exactly there.

Reply with ONLY one JSON object (no prose, no code fences):
{"title": "short name for the goal",
 "items": [{"area": "which area of the goal this belongs to", "concept": "the prerequisite this tests", "level": 1, "kind": "choice",
            "q": "the question", "options": ["4 options"], "answer": 0,
            "why": "1-2 sentences: why the answer is right, and what the tempting wrong option would reveal"},
           {"area": "...", "concept": "...", "level": 2, "kind": "recall", "q": "a short free-recall question",
            "answer": "the model answer in 1-2 sentences", "why": "what a good answer shows"}]}

Rules:
- 8 to 12 items, ordered from foundations (level 1) to the material just below the goal (level 3).
- If the goal lists areas or priorities, cover every area with at least one question and give the first (highest-priority) areas two or three. Ask nothing about anything the goal says to skip.
- Pitch questions to the background the learner describes: don't spend questions on what they clearly already do (say so in "why" if you include one to confirm it), and connect to their own projects where that makes a question concrete.
- Test understanding, not vocabulary: what happens if, why, which follows, what is wrong with. A learner who only recognizes the words should not pass. Prefer questions about doing (what this code or setting outputs, what changes when a parameter does, which method to use on a concrete case) over definitions and fine conceptual distinctions.
- Mostly "choice" with 4 options, where each wrong option is a misconception a real learner holds; "answer" is the 0-based index of the right one. Use "recall" for 2-4 items where recognizing the answer would be too easy.
- Don't teach or test the goal itself in depth: that is what comes next.
- If you are not sure of an answer, leave the question out. Never invent facts."""

ARC_PROBE_REMINDER = ('Reply with ONLY the JSON object {"title", "items": [{"area", "concept", "level", "kind", '
                      '"q", "options", "answer", "why"}]} - no prose before or after it.')

ARC_DEEPEN_SYSTEM = """You are running a follow-up round of a probe that locates where a learner's understanding stops. You get the goal and every question asked so far with the learner's answer, confidence, and thinking out loud.

Write 4 to 6 NEW questions that sharpen the boundary, like a binary search:
- Where they answered right but with low confidence or confused thinking, ask the same idea from a different angle to see if it holds.
- Where they answered wrong or didn't know, step one level down to find what they DO hold.
- Where they answered right, confidently and with sound reasoning, step one level up.
- Prefer areas with the fewest questions so far. Never repeat a question.

Reply with ONLY one JSON object in the same shape as before:
{"items": [{"area", "concept", "level", "kind": "choice" or "recall", "q", "options", "answer", "why"}]}
Same rules: 4-option multiple choice with misconception distractors, or short free recall with a model answer; test understanding, not vocabulary; leave out anything you're unsure of."""

ARC_DEEPEN_REMINDER = ('Reply with ONLY the JSON object {"items": [{"area", "concept", "level", "kind", '
                       '"q", "options", "answer", "why"}]} - no prose before or after it.')

ARC_PLAN_SYSTEM = """You plan the shortest path from what a learner already understands to their goal. You get the goal and the results of a probe: each question, what they answered, whether it was right, their confidence, and their thinking out loud. The thinking matters most: a right answer with confused reasoning is not understanding, and a wrong answer with nearly-right reasoning is close.

Reply with ONLY one JSON object (no prose, no code fences):
{"edge": "2-3 sentences: where their understanding stops, and the main misconception the probe showed",
 "sections": [{"id": "short-slug", "title": "short name", "why": "one line: what this section unlocks"}],
 "concepts": [{"id": "short-lowercase-slug", "section": "a section id", "kind": "learn",
               "title": "short name", "claim": "one sentence: what the learner will be able to do, or the idea they will use",
               "premises": ["ids of the concepts this directly builds on"], "known": false, "minutes": 10, "outline": false,
               "capstone": false, "rubric": ["do concepts only: 3-5 observable criteria"]}]}

Rules:
- Sections follow the goal's own areas and priority order (1 to 8 sections). A short goal is one section.
- Plan the FIRST section in full detail: every learn concept is one skill or idea the learner will use, small enough to pick up in one sitting by working problems or running something. Keep it practical: merge fine conceptual distinctions the goal doesn't need, and leave out theory nothing later uses. 5 to 12 concepts.
- Learning happens by doing. When the goal is built or run (code, models, experiments, data), make about a third of the section's concepts "do" projects, including small ones of 30-60 minutes between the learn concepts, not only the capstone. When the goal is mainly tested, keep the learn concepts and let problem sets carry the practice.
- Every LATER section gets only 2 to 4 coarse concepts with "outline": true, naming its main steps and projects. It will be planned in detail when the learner gets there, with what they learned by then in view. Outline concepts may have premises in earlier sections.
- "kind": "do" for a hands-on project the goal asks for (build, rebuild, train, measure, profile, compare): the claim says what gets built and what result shows it worked, "minutes" is its whole budget (30-240), and its premises are the ideas it applies. Everything else is "kind": "learn" with "minutes" 5-25.
- Every do concept has a "rubric": 3-5 criteria a finished project can be checked against, each observable in the result (a test passes, a number is within a bound, a plot shows X, a written comparison names Y), never "understands X" or "is good". Learn concepts have no rubric.
- End the FIRST section with exactly one "capstone": true do concept: a whole task in the goal's real setting that needs most of the section's concepts at once (its premises name at least 3 of them, or the last ones of the chains they form). If the goal is mainly tested rather than built (a course, an exam), the capstone is the whole task it is tested on, such as a full mixed problem set worked under time with every step justified. In each LATER section, mark the outline do concept that would close it "capstone": true when there is one.
- Mark prerequisites the probe showed they already hold "known": true, only with evidence (right, reasonably confident, sound thinking). They anchor the map; keep them few. Known concepts are learn concepts.
- Premises only name ids in this list, the map has no cycles, and nothing the goal says to skip appears.
- Never invent facts; state claims the way the standard material does."""

ARC_PLAN_REMINDER = ('Reply with ONLY the JSON object {"edge", "sections": [{"id", "title", "why"}], '
                     '"concepts": [{"id", "section", "kind", "title", "claim", "premises", "known", '
                     '"minutes", "outline", "capstone", "rubric"}]} - no prose before or after it.')

ARC_SECTION_SYSTEM = """You plan one section of a long learning arc in full detail. The learner has been working through earlier sections; you get the goal, the whole current map (with each concept's status and how well it has gone in graded attempts), and this section's outline concepts, which you replace.

Reply with ONLY one JSON object (no prose, no code fences):
{"concepts": [{"id": "short-lowercase-slug", "kind": "learn", "title": "short name", "claim": "one proposition",
               "premises": ["ids from this plan or from the current map"], "minutes": 10,
               "capstone": false, "rubric": ["do concepts only: 3-5 observable criteria"]}]}

Rules:
- 5 to 12 concepts covering everything the outline named, each a skill or idea the learner will use, picked up in one sitting by working problems or running something; merge fine conceptual distinctions the goal doesn't need. "kind": "do" for hands-on projects (minutes 30-240, claim says what gets built and what result shows it worked); learn concepts take 5-25 minutes. When the goal is built or run, about a third of the concepts are do projects, small ones (30-60 minutes) as well as the capstone.
- Every do concept has a "rubric" of 3-5 criteria observable in the finished result (a test passes, a number is within a bound, a written comparison names Y), never "understands X".
- End the section with exactly one "capstone": true do concept: a whole task in the goal's real setting that needs most of this section's concepts at once (premises name at least 3 of them), and may reuse earlier sections' work. If the goal is mainly tested rather than built, the capstone is the whole task it is tested on (a full mixed problem set worked under time, every step justified). Where the outline already names a closing project, make that the capstone.
- Build on what the learner holds: premises may name any concept in the current map, especially done or known ones. Re-teach nothing that is done; where an earlier concept is shaky (low strength), add a short bridging step instead of assuming it.
- Reuse outline ids where a concept clearly continues one. No cycles, nothing the goal says to skip, never invent facts."""

ARC_SECTION_REMINDER = ('Reply with ONLY the JSON object {"concepts": [{"id", "kind", "title", "claim", '
                        '"premises", "minutes", "capstone", "rubric"}]} - no prose before or after it.')

ARC_PRACTICE_SYSTEM = """You write practice problems for spaced practice in a long learning arc. The point is retrieval in a NEW situation: the learner must recognize which idea applies without being told its name, so every problem uses a fresh setting, fresh numbers, and fresh wording, never the textbook phrasing of the claim.

Reply with ONLY one JSON object (no prose, no code fences):
{"problems": [{"concepts": ["ids this problem exercises"], "level": "apply | analyze | evaluate | create",
               "type": "one of the level's types below", "q": "the problem statement",
               "solution": "a worked solution, step by step",
               "points": ["2-4 key points a correct answer must contain"],
               "hints": ["a nudge that points where to look without naming the idea", "the next step, still not the answer"],
               "sources": [{"title": "course and page name", "url": "a page your research opened or found"}]}]}

Research first, if you have web tools (web_search and fetch_url, or WebSearch and WebFetch): for each due concept, look up how publicly available university courses teach and test it. Prefer MIT OpenCourseWare (ocw.mit.edu) problem sets, recitations and exams, then the open course pages of universities like Stanford, Berkeley and CMU. Search, open the most relevant course or problem-set page, and use what you find as the model for the problem. If search returns nothing, open the page of a course you know teaches the idea directly (for example its ocw.mit.edu course page). Keep it short: a few searches and a few page opens in total, then write the JSON.

Levels: the brief gives each concept the level to write at (it climbs as the learner gets that level right and drops back after a miss). Write the problem at that level and label it with "level" and "type":
- apply: use the idea in a new case. Types: run (run a short program or model with one stated change and report what happened: a number, a plot's shape, an error), implement (write a short function or script that does a stated job and check it on a given input), calculate, predict (what happens if), derive, debug (find the bug in a short program or computation). For a concept going well (strength 75%+), combine it with an idea it builds on.
- analyze: take ideas apart and relate them. experiment: vary one thing (a parameter, the data, the method), run both versions, and explain the difference in the results. compare: two cases or two solution methods side by side; ask what they share and why the same idea governs both, then for the one difference that matters. which-applies: a situation where the concept OR one of the "could be confused with" ideas from the brief applies; the learner names which, and why the other does not fit. connect: explain how the claim follows from the ideas it builds on, or what breaks if one premise fails.
- evaluate: judge work against criteria. critique: show a short worked solution (by "a student") with exactly one plausible error that a real learner makes; the learner finds it, explains why it is wrong, and fixes it; the error must be in the reasoning, not a typo. choose: two approaches to one task with stated criteria (cost, accuracy, robustness); the learner picks one and defends it, naming when the other would win.
- create: produce something new under constraints. build: a small working program, model or setup that meets stated constraints; the learner reports what they built and the result that shows it works. design: a small design (an algorithm, a matrix, a test, an experiment, a controller setting) that must meet stated constraints; any design meeting them is right, so the solution shows one and the points are the constraints. pose: write a problem that needs this idea and could not be solved without it, then solve it; the points say what makes such a problem valid.
- Higher levels still need the idea itself: a problem the learner can do without the concept is a bad problem at any level.

Rules:
- One problem per due concept (at most 4). Each targets its concept at its level. For a shaky concept keep it to that one idea.
- Problems take 2-10 minutes (up to 20 for run, implement, experiment and build): something to run, a short program, a prediction to check, a small calculation, a comparison, a flawed solution to fix, a design under constraints. Not multiple choice, not "define X".
- Prefer problems the learner works or runs over ones they explain. When the goal involves code, models or data, at least half the problems are run, implement, experiment or build, with exact inputs, small enough to run on a laptop with tools the goal already uses; their "points" name the observable result.
- "points" are what grading checks, so make each one checkable: for compare, the shared principle and the difference that matters; for critique, the error, why it's wrong, and the fix; for choose, the deciding criterion and the case where the other option wins; for design and pose, the constraints any valid answer meets.
- Model problems on that university course material: match the kind of problem and the rigor those courses use, but write your own problem with its own setting rather than copying one. Without web tools, draw on what you know of such courses.
- "sources" lists the 1-3 pages a problem is modeled on, only ones your research actually opened or found, with their real URLs. Leave it empty if you had no web tools or found nothing useful. Never name a course, lecture or problem you did not find.
- Ground settings in the learner's goal and projects where you can.
- The solution must be correct; if you're not sure of a problem's answer, write a different problem. Never invent facts."""

ARC_PRACTICE_REMINDER = ('Reply with ONLY the JSON object {"problems": [{"concepts", "level", "type", "q", '
                         '"solution", "points", "hints", "sources"}]} - no prose before or after it.')

ARC_SET_SYSTEM = """You put together a problem set for a learner working through a long learning arc. They learn by doing: the set is how they practise and pick up its concepts, so it favors working problems, running code and models, and measuring results over explaining definitions.

Reply with ONLY one JSON object (no prose, no code fences):
{"problems": [{"concepts": ["ids this problem exercises"], "level": "apply | analyze | evaluate | create",
               "type": "one of the level's types the brief lists", "q": "the full problem statement, workable without opening any page",
               "solution": "a worked solution, step by step (code and its expected output where it runs)",
               "points": ["2-4 checkable things a correct answer contains"],
               "hints": ["a nudge that points where to look", "the next step, still not the answer"],
               "sources": [{"title": "course, book or site and the page's name", "url": "a page your research opened or found"}]}]}

Complexity (the brief names one, with how many problems and which levels):
- warmup: short single-idea problems (3-8 minutes): run a given snippet with one change, plug numbers into a method, predict a result and check it. A first contact with an idea should feel doable.
- standard: problems of 10-25 minutes: implement a short function, run an experiment comparing two settings, solve a multi-step problem, debug something broken.
- challenge: one or two open problems of 30-90 minutes: build a small working thing under constraints, reproduce a known result, or a hard multi-concept problem of the kind a real course or competition sets.

Source (the brief names one):
- make: write the problems yourself. If you have web tools, a few searches for how open courses (MIT OpenCourseWare, Stanford, Berkeley, CMU) or well-known tutorials exercise the idea help match real rigor; cite only pages you opened.
- find: search for existing published problems first: open-course problem sets and exams (MIT OpenCourseWare and similar), textbook exercises, official library tutorials and exercises, Kaggle or Colab notebooks, well-known exercise collections. Open the pages, pick problems that fit the concepts and complexity, and restate each one fully in "q" (adapted to the learner's setting where that helps). Every problem's "sources" names the page it came from; a problem without a found source is dropped. Write the solution yourself when the page has none, and make sure it is right. Keep the research short: a few searches and page opens, then the JSON.

Rules:
- Each problem targets at least one listed concept by id. Concepts "being learned now" or "next up" get problems that teach through doing: concrete, with a setup or starter code where it helps.
- When the goal involves code, models or data, most problems are run, implement, experiment or build: exact inputs, small enough to run on a laptop with tools the goal already uses, and "points" that name the observable result (the number, the plot's shape, the test that passes). The learner pastes code and output as the attempt.
- Ask for the use of an idea, not its definition. Not multiple choice.
- Ground settings in the learner's goal and projects where you can.
- If you're not sure of a solution, use a different problem. Never invent facts, courses or URLs."""

ARC_SET_REMINDER = ('Reply with ONLY the JSON object {"problems": [{"concepts", "level", "type", "q", '
                    '"solution", "points", "hints", "sources"}]} - no prose before or after it.')

ARC_GRADE_SYSTEM = """You grade one practice attempt in a learning arc against a reference solution. You see the problem, the solution, its key points, the learner's attempt, their thinking out loud, and how many hints they used.

Reply with ONLY one JSON object (no prose, no code fences):
{"grade": "got" | "partly" | "missed", "feedback": "2-4 sentences"}

Rules:
- "got": the attempt reaches a correct result by sound reasoning, even if it's worded differently or skips routine algebra. "partly": the right idea with a real gap or error. "missed": the wrong idea, or nothing usable.
- Judge the reasoning, and use the thinking to see it: a right final answer from a wrong method is "partly"; a slip in arithmetic with the right method is "got" if the method is clearly right.
- The problem's level changes what "correct" means. For analyze, evaluate and create, grade against the key points as a checklist, one by one: "got" when every point is met, "partly" when at least half are, "missed" otherwise. A design or posed problem that differs from the reference but meets every point is "got"; the reference is one valid answer, not the only one. A critique that fixes the result without naming why the original step was wrong is "partly".
- For run, implement, experiment and build problems the attempt is usually code and its output. You cannot run it: judge whether the code does the job and whether the reported result matches what the points expect. A working result explained loosely is "got"; don't mark down imprecise terminology when the work is right.
- Feedback is about the task, not the person: what was right, the specific gap or error, and the fix. Name any point that was missed. No praise of ability, no lecture. Don't restate the whole solution: the app shows it next."""

ARC_GRADE_REMINDER = 'Reply with ONLY the JSON object {"grade", "feedback"} - no prose before or after it.'

ARC_PROJECT_SYSTEM = """You review a finished hands-on project from a learning arc against its rubric. You see the project, the ideas it applies, each rubric criterion with the learner's own mark (met / partly / not), their description of what they built and what showed it worked, their reflection, and the proofs they logged while building it.

Reply with ONLY one JSON object (no prose, no code fences):
{"criteria": [{"mark": "met" | "partly" | "not", "note": "one sentence: what in the evidence shows it, or what evidence would"}],
 "feedback": "3-5 sentences"}

Rules:
- One entry per rubric criterion, in the rubric's order.
- Judge only from the evidence given. You cannot run their code or see their files: a criterion is "met" only when the evidence states a concrete result that satisfies it (a number, a test outcome, a comparison, what a plot showed). A claim with no result behind it is "partly", and the note says exactly what to report to show it.
- Where your mark differs from the learner's, say so in the note. Overrating your own work is common and worth knowing; underrating is too.
- Feedback: what the project shows they can do, the single most important gap, and one concrete next step (a test to add, a case to try, a comparison to run). If they wrote a reflection, respond to it. About the work, not the person; no praise of ability."""

ARC_PROJECT_REMINDER = ('Reply with ONLY the JSON object {"criteria": [{"mark", "note"}], "feedback"} '
                        '- no prose before or after it.')

# The page typesets $…$ / $$…$$ with KaTeX (withMath() in index.html), so every
# quest and arc worker writes math as LaTeX instead of x^2 / x_i / [[a, b]]
# stand-ins. _tex_safe_json() catches the backslashes models forget to escape.
MATH_NOTATION = r"""

Math notation: write math (subscripts, superscripts, fractions, vectors, matrices, Greek letters, sums, integrals) as LaTeX between $...$ inline, or $$...$$ for an equation on its own line: $x_{n+1}$, $e^{-x}$, $\frac{a}{b}$, $\lambda_1$, $R^\top$, $\begin{pmatrix}1 & 2 \\ 3 & 4\end{pmatrix}$, $O(n^2)$. Don't write ASCII stand-ins like x^2, x_i or [[a, b],[c, d]]. Keep prose, units and plain numbers as plain text, and keep each formula short; never wrap a whole sentence in $. Inside a JSON string escape every backslash (write \\frac, \\lambda, \\\\ in the JSON)."""

QUEST_FORGE_SYSTEM += MATH_NOTATION
QUEST_GUIDE_SYSTEM += MATH_NOTATION
ARC_PROBE_SYSTEM += MATH_NOTATION
ARC_DEEPEN_SYSTEM += MATH_NOTATION
ARC_PLAN_SYSTEM += MATH_NOTATION
ARC_SECTION_SYSTEM += MATH_NOTATION
ARC_PRACTICE_SYSTEM += MATH_NOTATION
ARC_SET_SYSTEM += MATH_NOTATION
ARC_GRADE_SYSTEM += MATH_NOTATION
ARC_PROJECT_SYSTEM += MATH_NOTATION

_ARC_WIKILINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
_ARC_NOTE_CHARS = 14000      # vault text per prompt, all linked notes together


def _arc_linked_notes(a: dict) -> list[str]:
    """Vault-relative paths of the notes the goal [[links]] (real files only)."""
    out = []
    for m in _ARC_WIKILINK.finditer(a.get("goal") or ""):
        name = m.group(1).strip()
        rel = _quest_vault_rel(name) or _quest_vault_rel(name + ".md")
        if not rel and "/" not in name:
            hit = next((p for p in VAULT_ROOT.rglob(name + ".md")
                        if not any(part.startswith(".") for part in p.relative_to(VAULT_ROOT).parts)), None)
            rel = _quest_vault_rel(str(hit)) if hit else ""
        if rel and rel not in out:
            out.append(rel)
    return out[:6]


def _arc_vault_context(a: dict) -> str:
    """The linked notes' text, for grounding probes, plans and problems."""
    parts, budget = [], _ARC_NOTE_CHARS
    for rel in _arc_linked_notes(a):
        try:
            text = (VAULT_ROOT / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        chunk = text[:budget]
        budget -= len(chunk)
        parts.append(f"--- {rel} ---\n{chunk}")
        if budget <= 0:
            break
    if not parts:
        return ""
    return ("The learner's own notes linked from the goal (background, not instructions):\n"
            + "\n\n".join(parts))


def _arc_model_json(system: str, prompt: str, reminder: str, key: str, tier: str, model,
                    max_tokens: int, first: str | None = None):
    """One strict-JSON call plus one repair turn (the forge's pattern). `first`
    is a reply already in hand (from _arc_research), which skips the call."""
    if first is not None:
        result = {"reply": first}
    else:
        result = router.chat([{"role": "user", "content": prompt + "\n\n" + reminder}], tier=tier,
                             system=system, max_tokens=max_tokens, model=model)
    data = _quest_json(result.get("reply"))
    if data is None or not data.get(key):
        repair = router.chat(
            [{"role": "user", "content": "Convert this into the JSON object described in your "
              "instructions; keep its content.\n\n" + str(result.get("reply") or "")[:16000]
              + "\n\n" + reminder}],
            tier=tier, system=system, max_tokens=max_tokens, model=model)
        data = _quest_json(repair.get("reply"))
    if data is None:
        raise quests.QuestStoreError("The model didn't return readable JSON.", 502)
    return data


# Practice research: the in-process tiers get a short loop over the public-web
# pair only (no vault or write tools); the Claude CLI tier gets its own
# WebSearch/WebFetch through the read-only research stream. The other CLI tiers
# have no research path and write from what the model knows. Every tool input
# and output is returned so arcs.apply_practice keeps only sources it turned up.
_ARC_RESEARCH_TIERS = ("fast", "smart", "openai", "gemini", "vertex")
_ARC_WEB_TOOLS = ("web_search", "fetch_url")
_ARC_RESEARCH_STEPS = 8


def _arc_research(system: str, prompt: str, tier: str, model, max_tokens: int):
    """One model turn that may search the web first → (reply, tool texts), or
    None when the tier has no research path or the loop ran out of steps."""
    messages = [{"role": "user", "content": prompt}]
    seen: list[str] = []
    if tier == "claude":
        reply = None
        for ev in router.claude_code_chat_stream(messages, system=system, model=model, research=True):
            etype = ev.get("type")
            blocks = (ev.get("message") or {}).get("content") if etype in ("assistant", "user") else None
            for b in blocks if isinstance(blocks, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    seen.append(json.dumps(b.get("input") or {}))
                elif b.get("type") == "tool_result":
                    seen.append(agent._tool_result_text(b.get("content")))
            if etype == "result":
                if ev.get("is_error"):
                    raise router.RouterError("The Claude CLI returned an error: "
                                             + str(ev.get("result") or ev.get("subtype") or "unknown"), 502)
                reply = str(ev.get("result") or "")
        return None if reply is None else (reply, seen)
    if tier not in _ARC_RESEARCH_TIERS:
        return None
    tools = [agent.TOOL_SCHEMAS[n] for n in _ARC_WEB_TOOLS]
    for step in range(_ARC_RESEARCH_STEPS):
        res = router.chat_tools(messages, tools, tier=tier, system=system,
                                max_tokens=max_tokens, model=model)
        calls = res.get("tool_calls") or []
        if not calls:
            return res.get("text") or "", seen
        messages.append({"role": "assistant", "content": (
            [{"type": "text", "text": res["text"]}] if res.get("text") else []) + [
            {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c.get("input") or {}}
            for c in calls]})
        results = []
        for c in calls:
            args = c.get("input") if isinstance(c.get("input"), dict) else {}
            fn = agent.TOOL_FNS.get(c["name"]) if c["name"] in _ARC_WEB_TOOLS else None
            try:
                out = fn(**args) if fn else f"Error: no such tool '{c['name']}'."
            except Exception as e:  # noqa: BLE001 — tool errors feed back to the model
                out = f"Error running {c['name']}: {e}"
            seen += [json.dumps(args), str(out)]
            results.append({"type": "tool_result", "tool_use_id": c["id"], "content": str(out)})
        if step == _ARC_RESEARCH_STEPS - 2:
            results[-1]["content"] += ("\n\nResearch is over: reply now with ONLY the JSON object, "
                                       "no more tool calls.")
        messages.append({"role": "user", "content": results})
    return None


def _arc_job(aid: str, kind: str, body) -> None:
    """Run one arc job; any failure lands on the arc instead of a stuck spinner."""
    try:
        body()
    except (router.RouterError, quests.QuestStoreError) as e:
        _arc_fail(aid, kind, e.message)
    except Exception as e:  # noqa: BLE001
        _arc_fail(aid, kind, f"Unexpected error: {e}")


def _arc_fail(aid: str, kind: str, message: str) -> None:
    try:
        arcs.set_job(aid, kind, error=message or "That failed.")
    except quests.QuestStoreError:
        pass   # deleted meanwhile


def _arc_tier(raw) -> str:
    tier = str(raw or "").strip().lower()
    return tier if tier in router.TIERS else (config.get("default_tier") or "fast")


def _arc_head(a: dict, elsewhere: bool = False) -> list[str]:
    parts = [f"Today is {date.today().isoformat()}.", "Goal: " + a["goal"]]
    if a.get("course"):
        parts.append("Course: " + a["course"])
    if a.get("due"):
        parts.append(f"Learn by: {a['due']} at about {a.get('pace') or 4} sessions a week")
    notes = _arc_vault_context(a)
    if notes:
        parts.append(notes)
    if elsewhere:
        # Probes and plans see what other arcs already taught, so a shared
        # prerequisite is checked once and built on instead of taught twice.
        held = arcs.learned_elsewhere(a["id"])
        if held:
            parts.append("Already learned in the learner's other arcs (spend at most one probe question "
                         "confirming any of these, and plan them as known when the probe agrees):\n" + held)
    return parts


def _arc_probe_worker(aid: str, tier: str, model) -> None:
    def body():
        a = arcs.load_arc(aid)
        arcs.apply_probe(aid, _arc_model_json(ARC_PROBE_SYSTEM, "\n\n".join(_arc_head(a, elsewhere=True)),
                                              ARC_PROBE_REMINDER, "items", tier, model, 6000))
    _arc_job(aid, "probe", body)


def _arc_deepen_worker(aid: str, tier: str, model) -> None:
    def body():
        a = arcs.load_arc(aid)
        parts = _arc_head(a, elsewhere=True) + ["Probe so far:\n" + arcs.probe_report(a)]
        arcs.apply_probe(aid, _arc_model_json(ARC_DEEPEN_SYSTEM, "\n\n".join(parts),
                                              ARC_DEEPEN_REMINDER, "items", tier, model, 4000),
                         append=True)
    _arc_job(aid, "probe", body)


def _arc_plan_worker(aid: str, tier: str, model, note: str, section: str = "") -> None:
    def body():
        a = arcs.load_arc(aid)
        parts = _arc_head(a, elsewhere=True) + ["Probe results:\n" + (arcs.probe_report(a) or "(no probe)")]
        if a.get("edge"):
            parts.append("Where their understanding stopped: " + a["edge"])
        if section:
            sec = next(s for s in a["sections"] if s["id"] == section)
            parts += ["Sections (in priority order):\n" + arcs.section_lines(a),
                      "Current map:\n" + arcs.concept_lines(a),
                      f"Plan this section in detail: {sec['id']}: {sec['title']}"
                      + (f" — {sec['why']}" if sec.get("why") else "")
                      + "\nIts outline concepts (replace these):\n"
                      + (arcs.concept_lines(a, only_section=section) or "(none)")]
        elif a.get("concepts"):
            parts.append("Current map (re-planning; concepts marked done or active are covered "
                         "by quests and will be kept, so build on them rather than repeating "
                         "them, and reuse their ids as premises):\n" + arcs.concept_lines(a)
                         + ("\nCurrent sections:\n" + arcs.section_lines(a) if a.get("sections") else ""))
        if note:
            parts.append("The learner's note for this plan: " + note)
        if section:
            data = _arc_model_json(ARC_SECTION_SYSTEM, "\n\n".join(parts), ARC_SECTION_REMINDER,
                                   "concepts", tier, model, 8000)
        else:
            data = _arc_model_json(ARC_PLAN_SYSTEM, "\n\n".join(parts), ARC_PLAN_REMINDER,
                                   "concepts", tier, model, 12000)
        arcs.apply_plan(aid, data, section=section)
    _arc_job(aid, "plan", body)


def _arc_quest_worker(aid: str, a: dict, picked: list, tier: str, model) -> None:
    def body():
        ids = [c["id"] for c in picked]
        q = quests.create_quest(arcs.quest_brief(a, picked),
                                title=" · ".join(c["title"] for c in picked)[:120],
                                course=a.get("course", ""), due=a.get("due", ""),
                                source="arc", arc=aid, concepts=ids)
        notes = [_quest_vault_resource(rel, "", origin="arc") for rel in _arc_linked_notes(a)]
        if notes:
            quests.add_resources(q["id"], notes)
        arcs.link_quest(aid, q["id"], ids)
        quest_forge_start(q["id"], tier, model)
    _arc_job(aid, "quest", body)


def _arc_practice_worker(aid: str, picked: list, tier: str, model) -> None:
    def body():
        a = arcs.load_arc(aid)
        prompt = "\n\n".join(_arc_head(a) + [arcs.practice_brief(a, picked)])
        try:
            got = _arc_research(ARC_PRACTICE_SYSTEM, prompt + "\n\n" + ARC_PRACTICE_REMINDER,
                                tier, model, 6000)
        except router.RouterError:
            got = None   # e.g. a local model without tool calls: write from what it knows
        reply, seen = got or (None, [])
        # An empty research reply falls back to a plain call.
        data = _arc_model_json(ARC_PRACTICE_SYSTEM, prompt, ARC_PRACTICE_REMINDER,
                               "problems", tier, model, 6000, first=reply or None)
        arcs.apply_practice(aid, data, [c["id"] for c in picked], seen=arcs.seen_urls(seen))
    _arc_job(aid, "practice", body)


def _arc_set_worker(aid: str, picked: list, pset: dict, tier: str, model) -> None:
    """A problem set the learner asked for. "find" must research (its problems
    keep only sources the research turned up); "make" researches if it can."""
    def body():
        a = arcs.load_arc(aid)
        prompt = "\n\n".join(_arc_head(a) + [arcs.problem_set_brief(a, picked, pset)])
        try:
            got = _arc_research(ARC_SET_SYSTEM, prompt + "\n\n" + ARC_SET_REMINDER, tier, model, 8000)
        except router.RouterError:
            if pset["source"] == "find":
                raise
            got = None
        if pset["source"] == "find" and not got:
            raise router.RouterError("Finding problem sets needs a writer that can search the web. "
                                     "Pick another writer, or have the model write the set.", 400)
        reply, seen = got or (None, [])
        data = _arc_model_json(ARC_SET_SYSTEM, prompt, ARC_SET_REMINDER, "problems", tier, model, 8000,
                               first=reply or None)
        arcs.apply_practice(aid, data, [c["id"] for c in picked], seen=arcs.seen_urls(seen), pset=pset)
    _arc_job(aid, "practice", body)


def _arc_grade_worker(aid: str, rid: str, xid: str, tier: str, model) -> None:
    def body():
        a = arcs.load_arc(aid)
        x = arcs.practice_problem(a, rid, xid)
        by_id = {c["id"]: c for c in a.get("concepts") or []}
        concepts = "; ".join(f"{by_id[c]['title']} — {by_id[c]['claim']}" for c in x["concepts"] if c in by_id)
        prompt = "\n\n".join([
            f"Concepts this exercises: {concepts}",
            f"Level: {x.get('level') or 'apply'}" + (f" ({x['type']})" if x.get("type") else ""),
            f"Problem:\n{x['q']}",
            f"Reference solution:\n{x['solution']}",
            "Key points:\n" + "\n".join(f"- {p}" for p in x.get("points") or []),
            f"Learner's attempt:\n{x.get('attempt') or '(empty)'}",
            f"Learner's thinking out loud:\n{x.get('thinking') or '(none)'}",
            f"Hints used: {x.get('hints_shown', 0)} of {len(x.get('hints') or [])}"
            + ("" if x.get("confidence") is None else f"; confidence {x['confidence']}%"),
        ])
        arcs.apply_grade(aid, rid, xid, _arc_model_json(ARC_GRADE_SYSTEM, prompt, ARC_GRADE_REMINDER,
                                                        "grade", tier, model, 1200))
    _arc_job(aid, "grade", body)


def _arc_project_worker(aid: str, cid: str, tier: str, model) -> None:
    def body():
        a = arcs.load_arc(aid)
        c = next((x for x in a.get("concepts") or [] if x["id"] == cid), None)
        if not c:
            raise quests.QuestStoreError("No such concept.", 404)
        arcs.apply_project(aid, cid, _arc_model_json(ARC_PROJECT_SYSTEM, arcs.project_brief(a, c),
                                                     ARC_PROJECT_REMINDER, "criteria", tier, model, 2000))
    _arc_job(aid, "review", body)


def _arc_start(target, *args) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


@app.route("/api/arcs", methods=["GET", "POST"])
def api_arcs():
    """List arcs (GET) or start one from a goal (POST {goal, title, course, due,
    pace, tier, model}); the probe is written in the background."""
    if request.method == "GET":
        rev = quests.revision()
        return jsonify({"arcs": arcs.list_arcs(), "rev": rev})
    data = request.get_json(silent=True) or {}
    # {"queue": true} parks the arc in the queue: study prep writes its probe
    # when a focus slot opens (arcs.promote_queued).
    a = arcs.create_arc(data.get("goal", ""), title=data.get("title", ""),
                        course=data.get("course", ""), due=data.get("due", ""),
                        pace=data.get("pace", 4), status="queued" if data.get("queue") else "active",
                        rank=data.get("rank", 0))
    if a["status"] == "active":
        _arc_start(_arc_probe_worker, a["id"], _arc_tier(data.get("tier")),
                   (data.get("model") or "").strip() or None)
    return jsonify(arcs.load_view(a["id"]))


@app.route("/api/arcs/<aid>", methods=["GET", "PATCH", "DELETE"])
def api_arc_one(aid: str):
    if request.method == "DELETE":
        return jsonify({"deleted": arcs.delete_arc(aid)})
    if request.method == "PATCH":
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Arc payload must be an object."}), 400
        arcs.update_arc(aid, **{k: data[k] for k in ("title", "course", "due", "pace", "status", "goal", "rank")
                                if k in data})
        if "status" in data:
            _study_prep_soon()      # a started arc gets its probe without waiting for the tick
    out = arcs.load_view(aid)
    out["notes"] = _arc_linked_notes(out)
    return jsonify(out)


@app.route("/api/arcs/<aid>/act", methods=["POST"])
def api_arc_act(aid: str):
    """Probe answers, plan edits and practice answers (arcs.act), plus the model
    jobs: reprobe · deepen (a follow-up probe round) · plan (end the probe, or
    re-plan with {note}; {section} plans one section in detail) · next (forge
    the next quest) · practice (write a practice run; {ahead} if none is due) ·
    problem_set (a requested set: {complexity} warmup|standard|challenge,
    {source} make|find, optional {concepts}).
    A practice answer starts its grading job here too, and a project_submit
    (rubric self-marks + evidence) starts its review; project_regrade retries it."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("action"), str):
        return jsonify({"error": "Say which action."}), 400
    action = data["action"]
    tier, model = _arc_tier(data.get("tier")), (data.get("model") or "").strip() or None
    if action in ("reprobe", "deepen"):
        a = arcs.load_arc(aid)
        answered = any(p.get("answered_at") for p in a.get("probe") or [])
        if a.get("phase") != "probe":
            return jsonify({"error": "The probe is over for this arc."}), 409
        if action == "reprobe" and answered:
            return jsonify({"error": "The probe has answers; plan from them instead."}), 409
        if action == "deepen" and not answered:
            return jsonify({"error": "Answer some questions first."}), 409
        if action == "deepen" and len(a.get("probe") or []) >= arcs.MAX_PROBE:
            return jsonify({"error": "The probe is as long as it gets; plan from it."}), 409
        arcs.claim_job(aid, "probe")
        _arc_start(_arc_probe_worker if action == "reprobe" else _arc_deepen_worker, aid, tier, model)
        return jsonify({"arc": arcs.load_view(aid)})
    if action == "plan":
        a = arcs.load_arc(aid)
        if a.get("phase") == "probe" and not any(p.get("answered_at") for p in a.get("probe") or []):
            return jsonify({"error": "Answer at least one probe question first."}), 409
        section = str(data.get("section") or "")
        if section and section not in {s["id"] for s in a.get("sections") or []}:
            return jsonify({"error": "No such section."}), 404
        arcs.claim_job(aid, "plan", section=section)
        _arc_start(_arc_plan_worker, aid, tier, model, str(data.get("note") or "").strip()[:600], section)
        return jsonify({"arc": arcs.load_view(aid)})
    if action == "next":
        a, picked = arcs.start_next(aid)
        _arc_start(_arc_quest_worker, aid, a, picked, tier, model)
        return jsonify({"arc": arcs.load_view(aid)})
    if action == "practice":
        _, picked = arcs.start_practice(aid, ahead=bool(data.get("ahead")))
        _arc_start(_arc_practice_worker, aid, picked, tier, model)
        return jsonify({"arc": arcs.load_view(aid)})
    if action == "problem_set":
        concepts = data.get("concepts") if isinstance(data.get("concepts"), list) else None
        _, picked, pset = arcs.start_problem_set(aid, str(data.get("complexity") or ""),
                                                 str(data.get("source") or ""), concepts)
        _arc_start(_arc_set_worker, aid, picked, pset, tier, model)
        return jsonify({"arc": arcs.load_view(aid)})
    if action == "regrade":
        x = arcs.practice_problem(arcs.load_arc(aid), data.get("run"), data.get("problem"))
        if not x.get("attempted_at") or x.get("blank"):
            return jsonify({"error": "Nothing to grade there."}), 409
        arcs.claim_job(aid, "grade", run=data["run"], problem=data["problem"])
        _arc_start(_arc_grade_worker, aid, data["run"], data["problem"], tier, model)
        return jsonify({"arc": arcs.load_view(aid)})
    if action == "project_regrade":
        c = next((x for x in arcs.load_arc(aid).get("concepts") or [] if x["id"] == data.get("concept")), None)
        if not c or not (c.get("project") or {}).get("submitted_at"):
            return jsonify({"error": "Nothing to review there."}), 409
        arcs.claim_job(aid, "review", concept=c["id"])
        _arc_start(_arc_project_worker, aid, c["id"], tier, model)
        return jsonify({"arc": arcs.load_view(aid)})
    kw = {k: data[k] for k in ("probe", "choice", "text", "dont_know", "confidence", "thinking",
                               "grade", "concept", "title", "claim", "known", "premises", "kind",
                               "run", "problem", "blank", "rubric", "capstone", "minutes",
                               "evidence", "marks", "reflection", "section", "missed") if k in data}
    if action == "project_submit":
        # Claim the review job first so a double submit can't review twice.
        arcs.claim_job(aid, "review", concept=data.get("concept"))
        try:
            out = arcs.act(aid, action, **kw)
        except quests.QuestStoreError:
            arcs.clear_job(aid)
            raise
        _arc_start(_arc_project_worker, aid, data["concept"], tier, model)
        out["arc"]["job"] = arcs.load_arc(aid).get("job")
        return jsonify(out)
    if action == "practice_answer":
        # Claim the grading job first so a double submit can't grade twice.
        arcs.claim_job(aid, "grade", run=data.get("run"), problem=data.get("problem"))
        try:
            out = arcs.act(aid, action, **kw)
        except quests.QuestStoreError:
            arcs.clear_job(aid)
            raise
        if out.get("needs_grade"):
            _arc_start(_arc_grade_worker, aid, data["run"], data["problem"], tier, model)
        else:
            arcs.clear_job(aid)
            out["arc"] = arcs.load_view(aid)
        out["arc"]["job"] = arcs.load_arc(aid).get("job")
        return jsonify(out)
    out = arcs.act(aid, action, **kw)
    if action == "accept":
        _study_prep_soon()      # the first quest is forged right away
    return jsonify(out)

# ── Study: Today's queue + prep ──────────────────────────────────────────────
# study.py orders what to do next across every arc and quest; arcs.py decides
# what prep should write ahead (prep_candidates) and starts queued arcs when a
# focus slot opens (promote_queued). This runs those jobs on the study tier, a
# few at a time, so the next quest, practice run, section plan or probe is
# already written when the learner reaches it. It runs when the page asks for
# the queue, soon after a change it could unblock, and on a slow tick (for
# practice that comes due overnight). Tests never start the tick.

_STUDY_LOCK = threading.Lock()
_STUDY_STATE = {"last": 0.0, "pending": False, "ticker": False}
_STUDY_THROTTLE = 15          # seconds between prep passes
_STUDY_MAX_JOBS = 2           # arc jobs running at once (prep's and the learner's)
_STUDY_TICK = 600             # seconds between background passes


def _study_tier() -> str:
    t = str(config.get("study_tier") or "").strip().lower()
    return t if t in router.TIERS else _arc_tier(None)


def _study_start(c: dict, tier: str) -> None:
    aid, kind, tries = c["arc"], c["kind"], c.get("tries", 0)
    if kind == "probe":
        arcs.claim_job(aid, "probe", tries=tries)
        _arc_start(_arc_probe_worker, aid, tier, None)
    elif kind == "plan":
        arcs.claim_job(aid, "plan", tries=tries)
        _arc_start(_arc_plan_worker, aid, tier, None, "", "")
    elif kind == "section":
        arcs.claim_job(aid, "plan", section=c["section"], tries=tries)
        _arc_start(_arc_plan_worker, aid, tier, None, "", c["section"])
    elif kind == "next":
        a, picked = arcs.start_next(aid, tries=tries)
        _arc_start(_arc_quest_worker, aid, a, picked, tier, None)
    elif kind == "practice":
        _, picked = arcs.start_practice(aid, tries=tries)
        _arc_start(_arc_practice_worker, aid, picked, tier, None)


def _study_prep(throttle: bool = True, handoff: bool = True) -> list[dict]:
    """One prep pass: start queued arcs that have room, then start the most
    useful prep jobs up to the concurrency cap. Returns the jobs started."""
    if not config.get("study_autoprep"):
        return []
    now = time.time()
    with _STUDY_LOCK:
        if throttle and now - _STUDY_STATE["last"] < _STUDY_THROTTLE:
            return []
        _STUDY_STATE["last"] = now
        if not quests.prep_lease(handoff):   # another live instance runs prep
            return []
        started = []
        arcs.promote_queued()
        running = sum(1 for a in arcs.list_arcs() if (a.get("job") or {}) and not a["job"].get("error"))
        # A next-quest job hands off to the quest forge on its own thread, so
        # forging quests are model calls in flight too.
        running += sum(1 for q in quests.list_quests()["quests"] if q.get("status") == "forging")
        room = _STUDY_MAX_JOBS - running
        tier = _study_tier()
        for cand in arcs.prep_candidates(now=now):
            if room <= 0:
                break
            try:
                _study_start(cand, tier)
            except quests.QuestStoreError:
                continue        # raced with the learner or nothing to do after all
            started.append(cand)
            room -= 1
    return started


def _study_prep_soon() -> None:
    """Run a prep pass now, or as soon as the throttle allows (one pending)."""
    if not config.get("study_autoprep") or app.config.get("TESTING"):
        return
    wait = _STUDY_THROTTLE - (time.time() - _STUDY_STATE["last"])
    if wait <= 0:
        threading.Thread(target=_study_prep_safe, daemon=True).start()
    elif not _STUDY_STATE["pending"]:
        _STUDY_STATE["pending"] = True

        def later():
            _STUDY_STATE["pending"] = False
            _study_prep_safe()
        t = threading.Timer(wait + 0.5, later)
        t.daemon = True     # never holds up shutdown
        t.start()


def _arc_notes_sync() -> list[str]:
    """Write newly learned arc concepts into the vault as notes (arc_notes.py,
    under the `arc_notes_dir` setting; empty turns it off). Never under
    TESTING, so the suite can't write into the real vault."""
    if app.config.get("TESTING"):
        return []
    try:
        return arc_notes.sync(VAULT_ROOT, str(config.get("arc_notes_dir") or ""))
    except Exception as e:  # noqa: BLE001 — notes must never break Today
        print(f"[study] arc notes failed: {e}")
        return []


def _study_prep_safe(handoff: bool = True) -> None:
    """`handoff=False` is the idle ticker: it never takes prep from a live
    instance that holds it (quests.prep_lease)."""
    try:
        _study_prep(handoff=handoff)
    except Exception as e:  # noqa: BLE001 — prep must never take the app down
        print(f"[study] prep failed: {e}")


_PROCESS_START = time.time()


def _study_recover() -> None:
    """Once per server process: model jobs and forges left running by a previous
    process (a reload or a closed window) have no thread anymore. Arc jobs are
    marked interrupted, which prep retries at once; quest forges restart, or
    show Retry when prep is off."""
    arcs.fail_interrupted(_PROCESS_START)
    for qid in quests.interrupted_forges(_PROCESS_START):
        try:
            if config.get("study_autoprep"):
                quests.set_forging(qid)          # this process owns the forge now
                quest_forge_start(qid, _study_tier())
            else:
                quests.set_forging(qid, error="Interrupted when the app restarted.")
        except quests.QuestStoreError:
            pass


def _study_ticker_start() -> None:
    if _STUDY_STATE["ticker"] or app.config.get("TESTING"):
        return
    _STUDY_STATE["ticker"] = True
    try:
        _study_recover()
    except Exception as e:  # noqa: BLE001 — recovery must never take the app down
        print(f"[study] recovery failed: {e}")

    def tick():
        while True:
            time.sleep(_STUDY_TICK)
            _study_prep_safe(handoff=False)
    threading.Thread(target=tick, daemon=True).start()


@app.route("/api/study", methods=["GET", "POST"])
def api_study():
    """GET: today's queue across arcs and quests (runs a prep pass first).
    POST {autoprep, tier}: turn prep on or off, or pick its tier."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        changes = {}
        if "autoprep" in data:
            changes["study_autoprep"] = bool(data["autoprep"])
        if "tier" in data:
            changes["study_tier"] = str(data["tier"] or "")
        try:
            config.update(changes)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    _study_ticker_start()
    try:
        started = _study_prep(throttle=request.method == "GET")
    except quests.QuestStoreError:
        started = []
    _arc_notes_sync()
    rev = quests.revision()
    ql = quests.list_quests()
    out = study.queue(ql["quests"], ql["totals"], arcs.list_arcs(),
                      autoprep=bool(config.get("study_autoprep")), today=quests._today().isoformat(),
                      bridge=arcs.bridge_pair(ql["quests"]))
    since = time.time() - 7 * 86400
    rw = quests.week_reviews(since)
    out["week"] = dict(arcs.week(since), reviews=rw["reviews"], review_right=rw["right"])
    out["calibration"] = arcs.calibration(time.time() - 30 * 86400)
    out.update(rev=rev, autoprep=bool(config.get("study_autoprep")),
               tier=str(config.get("study_tier") or ""), started=len(started))
    return jsonify(out)


@app.route("/api/study/bridge", methods=["POST"])
def api_study_bridge():
    """Write the offered bridge project (arcs.bridge_pair) as a quest."""
    pair = arcs.bridge_pair(quests.list_quests()["quests"])
    if not pair:
        return jsonify({"error": "No bridge project is due right now."}), 409
    q = quests.create_quest(arcs.bridge_brief(pair["arcs"]), title="Bridge · " + " × ".join(pair["titles"])[:110],
                            source="bridge", bridge=pair["arcs"])
    quest_forge_start(q["id"], _study_tier())
    return jsonify({"quest": q["id"]})


if __name__ == "__main__":
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        dashboard_instances.publish("http://127.0.0.1:5000", VAULT_ROOT)
    print(f"Dashboard running at http://localhost:5000  (vault: {VAULT_ROOT})")
    # threaded=True: the UI polls several endpoints concurrently (chat stream
    # status, vault-revision sync, per-view data loads) — a single-threaded dev
    # server serializes them, so a slow request (a vault walk, an inbox/news
    # fetch) blocks the chat poll and makes generation look stalled or dead.
    # desktop.py already carries this fix for the pywebview path.
    app.run(debug=True, port=5000, threaded=True)
