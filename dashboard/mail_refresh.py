"""Keep recent mail scored by the local classifier, in the background.

The Important-mail panel only reads stored labels, so new mail has to reach the
dataset and the model first. A panel load calls start(), which at most every
MIN_INTERVAL seconds snapshots recent mail and, only if something is unscored,
runs `mail-classifier predict --missing` in its own process. torch stays in that
uv project, out of the dashboard and Regalia.exe. Nothing here calls Jev: mail
goes no further than the local dataset.

Runs from a source checkout only. With no trained model or no `uv`, start() does
nothing and the panel keeps its keyword ranking.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import email_sources as cfg
import mail_dataset
import mailbox

CLASSIFIER_DIR = Path(__file__).resolve().parent / "mail_classifier"
MODEL_PATH = CLASSIFIER_DIR / "artifacts" / "model.pt"
MIN_INTERVAL = 600        # seconds between refreshes
PREDICT_TIMEOUT = 600     # seconds; a first run downloads and loads the encoder

_lock = threading.Lock()
_running = False
_last_started = 0.0


def available() -> bool:
    return (not getattr(sys, "frozen", False) and MODEL_PATH.is_file()
            and shutil.which("uv") is not None)


def _collect_recent() -> None:
    """Snapshot the panel's window, plus a day so mail isn't lost across restarts."""
    query = f"{mail_dataset.COLLECT_QUERY} newer_than:{cfg.IMPORTANT_DAYS + 1}d"
    for account in mailbox.list_accounts():
        if account["provider"] != "gmail":    # listing is Gmail-only so far
            continue
        try:
            mail_dataset.collect(account["id"], progress=lambda _: None, query=query)
        except mailbox.MailboxError as e:     # one bad inbox never stops the other
            print(f"mail_refresh: {account['id']}: {e.message}", file=sys.stderr)


def _predict_missing() -> None:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    done = subprocess.run(
        ["uv", "run", "mail-classifier", "predict", "--missing"], cwd=CLASSIFIER_DIR,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=PREDICT_TIMEOUT,
        creationflags=flags)
    if done.returncode:
        tail = done.stderr.decode("utf-8", "replace")[-500:]
        print(f"mail_refresh: predict exited {done.returncode}: {tail}", file=sys.stderr)


def run_once() -> None:
    _collect_recent()
    if mail_dataset.count_unscored() and available():
        _predict_missing()


def _worker() -> None:
    global _running
    try:
        run_once()
    except Exception as e:  # noqa: BLE001 — a background refresh never surfaces as a page error
        print(f"mail_refresh: {type(e).__name__}: {e}", file=sys.stderr)
    finally:
        with _lock:
            _running = False


def start() -> bool:
    """Begin a refresh if one is due. True while one is running."""
    global _running, _last_started
    if not available():
        return False
    with _lock:
        if _running:
            return True
        if time.monotonic() - _last_started < MIN_INTERVAL and _last_started:
            return False
        _running, _last_started = True, time.monotonic()
    threading.Thread(target=_worker, daemon=True).start()
    return True
