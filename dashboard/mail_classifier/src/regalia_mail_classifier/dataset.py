"""Training data from Regalia's local mail dataset (dashboard/.mail_dataset.sqlite3).

The dashboard modules are imported directly so the model sees exactly the input
Jev saw (mail_jev.build_state) and the label names/order and truth table stay in
one place. dashboard/ goes first on sys.path because its mailbox.py shadows the
stdlib module of the same name.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[3]
if str(DASHBOARD) not in sys.path:
    sys.path.insert(0, str(DASHBOARD))

import mail_dataset  # noqa: E402
import mail_jev  # noqa: E402

LABELS = list(mail_jev.QUESTIONS)  # output order of every model
SPLITS = {"train": 0.8, "val": 0.1, "test": 0.1}
ARTIFACTS = Path(__file__).resolve().parents[2] / "artifacts"


@dataclass
class Example:
    training_id: str
    review_number: str
    text: str
    group: str            # thread/duplicate group; never crosses a split
    split: str
    target: list[float]   # Jev probabilities, in LABELS order (soft labels)


def text_of(msg: dict) -> str:
    """The model input: the same fields Jev's state carries, as plain text."""
    e = mail_jev.build_state(msg)["email"]
    return f"From: {e['from']}\nTo: {e['to']}\nSubject: {e['subject']}\n\n{e['body']}"


def _groups(rows: list[dict]) -> dict[str, str]:
    """Union threads that share a duplicate (same content fingerprint), so a
    copy of a message can't sit in train while its twin sits in test."""
    parent: dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r in rows:
        thread = f"t:{r['mailbox_id']}:{r['thread_id'] or r['training_id']}"
        a, b = find(thread), find(f"f:{r['content_fingerprint']}")
        if a != b:
            parent[b] = a
    return {r["training_id"]: find(f"t:{r['mailbox_id']}:{r['thread_id'] or r['training_id']}")
            for r in rows}


def _split_of(group: str) -> str:
    h = int(hashlib.sha256(group.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    edge = 0.0
    for name, frac in SPLITS.items():
        edge += frac
        if h <= edge:
            return name
    return "test"


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(str(mail_dataset.DB_PATH), timeout=15)
    con.row_factory = sqlite3.Row
    return con


def load_labeled(rubric: str = mail_jev.RUBRIC_VERSION) -> list[Example]:
    """Every message with a Jev label under `rubric`, split by thread group."""
    with connect() as con:
        rows = [dict(r) for r in con.execute(
            """SELECT m.*, l.answers FROM messages m JOIN labels l
               ON l.training_id = m.training_id
               WHERE l.label_source = 'jev' AND l.rubric_version = ?
               ORDER BY m.rowid""", (rubric,))]
    groups = _groups(rows)
    out = []
    for r in rows:
        answers = json.loads(r["answers"])
        g = groups[r["training_id"]]
        out.append(Example(r["training_id"], r["review_number"], text_of(r), g,
                           _split_of(g), [float(answers[k]) for k in LABELS]))
    return out


def load_messages() -> list[dict]:
    """Every stored message (labeled or not) — the population predict() scores."""
    with connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM messages ORDER BY rowid")]
