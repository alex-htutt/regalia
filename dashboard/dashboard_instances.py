"""Per-user discovery records for running browser and desktop dashboards."""
from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
import uuid

INSTANCE_ID = uuid.uuid4().hex
_published: Path | None = None
_url = ""


def registry_dir() -> Path:
    if os.environ.get("REGALIA_INSTANCE_DIR"):
        return Path(os.environ["REGALIA_INSTANCE_DIR"])
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "Regalia/instances"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Regalia/instances"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "regalia/instances"


def identity(vault: Path, url: str = "") -> dict:
    root = str(vault.resolve())
    return {"app": "regalia", "protocol": 1, "instance_id": INSTANCE_ID,
            "dashboard_id": hashlib.sha256(os.path.normcase(root).encode()).hexdigest()[:24],
            "url": _url or url.rstrip("/"), "vault_root": root, "pid": os.getpid()}


def publish(url: str, vault: Path) -> bool:
    global _published, _url
    _url = url.rstrip("/")
    directory = registry_dir()
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
        target = directory / f"{INSTANCE_ID}.json"
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({**identity(vault), "started": time.time()}, stream)
        os.replace(temporary, target)
        _published = target
        return True
    except OSError as exc:
        logging.getLogger(__name__).warning("Editor discovery unavailable: %s", exc)
        return False
    finally:
        if temporary:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def unpublish() -> None:
    global _published
    if _published:
        try:
            _published.unlink(missing_ok=True)
        except OSError:
            pass
        _published = None


atexit.register(unpublish)
