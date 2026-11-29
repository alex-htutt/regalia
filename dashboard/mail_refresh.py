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


def _classifier(*args: str, timeout: int = PREDICT_TIMEOUT) -> bool:
    """Run one mail-classifier command; one at a time across refresh + retrain."""
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with _model_lock:
        done = subprocess.run(
            ["uv", "run", "mail-classifier", *args], cwd=CLASSIFIER_DIR,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout,
            creationflags=flags)
    if done.returncode:
        tail = done.stderr.decode("utf-8", "replace")[-500:]
        print(f"mail_refresh: {args[0]} exited {done.returncode}: {tail}", file=sys.stderr)
    return done.returncode == 0


def _predict_missing() -> None:
    _classifier("predict", "--missing")


# ── Retrain on your verdicts ──────────────────────────────────────────────────
# Marking mail important / not important schedules a retrain RETRAIN_DELAY
# seconds after the last mark, so a burst of clicks costs one training run.
# Training reuses cached embeddings, so it's the head only. A full predict
# follows, because the retrained model keeps its tag and --missing would skip
# everything it already scored.

RETRAIN_DELAY = 90
TRAIN_TIMEOUT = 1800
_model_lock = threading.Lock()
_retrain_timer: threading.Timer | None = None
retrain_state = {"status": "idle", "finished": None}   # read by the panel route


def _retrain() -> None:
    retrain_state["status"] = "training"
    try:
        ok = _classifier("train", timeout=TRAIN_TIMEOUT) and _classifier("predict")
        retrain_state["status"] = "idle" if ok else "failed"
    except Exception as e:  # noqa: BLE001 — background work never surfaces as a page error
        retrain_state["status"] = "failed"
        print(f"mail_refresh: retrain {type(e).__name__}: {e}", file=sys.stderr)
    retrain_state["finished"] = time.time()


def schedule_retrain(delay: float = RETRAIN_DELAY) -> bool:
    """(Re)start the debounce timer. False when no model can be trained here."""
    global _retrain_timer
    if not available():
        return False
    with _lock:
        if _retrain_timer is not None:
            _retrain_timer.cancel()
        _retrain_timer = threading.Timer(delay, _retrain)
        _retrain_timer.daemon = True
        _retrain_timer.start()
        retrain_state["status"] = "scheduled"
    return True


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
