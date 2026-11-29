"""Mail dataset — local snapshots of received mail plus model labels.

The training store for the local mail classifier (plans/regalia-mail-classifier.md).
One SQLite file in the gitignored per-user data dir. Message text is snapshotted
so training stays reproducible if the original mail is deleted; attachments and
OAuth tokens are never stored.

    collect(account_id, progress)        -> {"listed", "added", "failed"}
    unlabeled(source, rubric, limit)     -> [message dicts]
    save_label(training_id, source, rubric, model, answers, input_tokens, fingerprint)
    labels_for(account_id, provider_ids, source, rubric) -> {provider_id: answers}
    stats(source, rubric)                -> counts
    set_feedback(account_id, msg_id, important|None, surface)  # your verdict
    feedback_for(account_id, provider_ids) -> {provider_id: important}

Identity follows the plan: `training_id` (UUID, permanent) + `review_number`
(M00042, readable) + the unique source locator (mailbox, provider, provider id).
Labels live in their own table keyed by (training_id, label_source,
rubric_version), so Jev's labels never overwrite — or pass for — human review.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import mailbox
import paths

DB_PATH = paths.data_dir() / ".mail_dataset.sqlite3"

# Received mail only: archived mail is in, sent/drafts/chats are out. Gmail's
# list already leaves out spam and trash.
COLLECT_QUERY = "-in:sent -in:drafts -in:chats"
COLLECT_CHUNK = 200          # messages read per token refresh + DB write
BODY_CHARS = 6000            # cleaned body kept per message (≈1.5k tokens)
PREPROCESSING_VERSION = 1    # bump when clean_body() changes
LOCAL_SOURCE = "local"       # label_source of the local classifier's predictions


@contextmanager
def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(DB_PATH), timeout=15)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def _init(con) -> None:
    con.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS messages (
            training_id TEXT PRIMARY KEY,
            review_number TEXT UNIQUE,
            mailbox_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            provider_message_id TEXT NOT NULL,
            provider_id_type TEXT NOT NULL,
            thread_id TEXT,
            rfc_message_id TEXT,
            received_at TEXT,
            collected_at TEXT NOT NULL,
            sender TEXT,
            recipients TEXT,
            subject TEXT,
            snippet TEXT,
            body TEXT,
            preprocessing_version INTEGER NOT NULL,
            content_fingerprint TEXT NOT NULL,
            UNIQUE (mailbox_id, provider, provider_message_id)
        );
        CREATE TABLE IF NOT EXISTS labels (
            training_id TEXT NOT NULL REFERENCES messages(training_id),
            label_source TEXT NOT NULL,
            rubric_version TEXT NOT NULL,
            model TEXT,
            answers TEXT NOT NULL,
            input_tokens INTEGER,
            input_fingerprint TEXT,
            labeled_at TEXT NOT NULL,
            PRIMARY KEY (training_id, label_source, rubric_version)
        );
        CREATE TABLE IF NOT EXISTS feedback (
            training_id TEXT PRIMARY KEY REFERENCES messages(training_id),
            important INTEGER NOT NULL,
            surface TEXT,
            marked_at TEXT NOT NULL
        );
    """)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Preprocessing (shared by every consumer of the dataset) ──────────────────

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_SPACE_RE = re.compile(r"[ \t ​‌‍͏­]+")


def clean_body(text: str) -> str:
    """Readable body text: entities decoded, raw URLs reduced to their domain
    (a reader sees link text, not tracking URLs), whitespace collapsed, capped."""
    text = html.unescape(text or "")
    text = _URL_RE.sub(
        lambda m: f"[link: {urllib.parse.urlsplit(m.group()).hostname or 'url'}]", text)
    text = _SPACE_RE.sub(" ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()[:BODY_CHARS]


def _fingerprint(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(p or "" for p in parts).encode("utf-8")).hexdigest()


# ── Collection ────────────────────────────────────────────────────────────────

def _known_ids(con, account_id: str) -> set[str]:
    rows = con.execute("SELECT provider_message_id FROM messages WHERE mailbox_id = ?",
                       (account_id,))
    return {r[0] for r in rows}


def _insert(con, account_id: str, provider: str, msg: dict) -> None:
    received = mailbox._parse_msg_date(msg.get("date", ""))
    body = clean_body(msg.get("body", ""))
    cur = con.execute(
        """INSERT OR IGNORE INTO messages (training_id, mailbox_id, provider,
               provider_message_id, provider_id_type, thread_id, rfc_message_id,
               received_at, collected_at, sender, recipients, subject, snippet, body,
               preprocessing_version, content_fingerprint)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (str(uuid.uuid4()), account_id, provider, msg["id"],
         "gmail_message_id" if provider == "gmail" else "graph_default_id",
         msg.get("thread_id", ""), msg.get("message_id", ""),
         received.isoformat() if received else None, _now(),
         msg.get("from", ""), msg.get("to", ""), msg.get("subject", ""),
         html.unescape(msg.get("snippet", "")), body, PREPROCESSING_VERSION,
         _fingerprint(msg.get("from", ""), msg.get("subject", ""), body)))
    if cur.rowcount:
        con.execute("UPDATE messages SET review_number = printf('M%05d', rowid) "
                    "WHERE rowid = ?", (cur.lastrowid,))


def collect(account_id: str, progress=print, query: str = COLLECT_QUERY) -> dict:
    """Snapshot every received message in one account not already stored.

    Idempotent: rerunning only fetches what's missing, so a failed read (rate
    limit, network) is simply picked up next time. `query` narrows the listing.
    """
    provider = next((a["provider"] for a in mailbox.list_accounts()
                     if a["id"] == account_id), "")
    ids = mailbox.list_message_ids(account_id, query)
    with _db() as con:
        _init(con)
        known = _known_ids(con, account_id)
    todo = [i for i in ids if i not in known]
    progress(f"{account_id}: {len(ids)} received, {len(todo)} new")
    added = failed = 0
    reasons: dict[str, int] = {}
    t0 = time.monotonic()
    for start in range(0, len(todo), COLLECT_CHUNK):
        chunk = todo[start:start + COLLECT_CHUNK]
        results = mailbox.read_messages(account_id, chunk)
        with _db() as con:
            for res in results:
                if isinstance(res, mailbox.MailboxError):
                    failed += 1
                    reasons[res.message[:240]] = reasons.get(res.message[:240], 0) + 1
                    continue
                _insert(con, account_id, provider, res)
                added += 1
        progress(f"{account_id}: {start + len(chunk)}/{len(todo)} read, {failed} failed, "
                 f"{(time.monotonic() - t0) / 60:.1f} min")
    if reasons:
        progress(f"{account_id}: failure reasons {reasons}")
    return {"listed": len(ids), "added": added, "failed": failed}


# ── Labels ────────────────────────────────────────────────────────────────────

def unlabeled(label_source: str, rubric_version: str, limit: int | None = None) -> list[dict]:
    """Stored messages with no label from this source + rubric, oldest id first."""
    with _db() as con:
        _init(con)
        rows = con.execute(
            """SELECT m.* FROM messages m
               LEFT JOIN labels l ON l.training_id = m.training_id
                    AND l.label_source = ? AND l.rubric_version = ?
               WHERE l.training_id IS NULL ORDER BY m.rowid"""
            + (" LIMIT ?" if limit else ""),
            (label_source, rubric_version, *((limit,) if limit else ())))
        return [dict(r) for r in rows]


def save_label(training_id: str, label_source: str, rubric_version: str, model: str,
               answers: dict, input_tokens: int, input_fingerprint: str) -> None:
    with _db() as con:
        _init(con)
        con.execute(
            """INSERT OR REPLACE INTO labels (training_id, label_source, rubric_version,
                   model, answers, input_tokens, input_fingerprint, labeled_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (training_id, label_source, rubric_version, model, json.dumps(answers),
             input_tokens, input_fingerprint, _now()))


def save_labels(rows: list[tuple[str, dict, str]], label_source: str, rubric_version: str,
                model: str) -> None:
    """Bulk save_label for model predictions: rows of (training_id, answers, fingerprint)."""
    now = _now()
    with _db() as con:
        _init(con)
        con.executemany(
            """INSERT OR REPLACE INTO labels (training_id, label_source, rubric_version,
                   model, answers, input_tokens, input_fingerprint, labeled_at)
               VALUES (?,?,?,?,?,0,?,?)""",
            [(tid, label_source, rubric_version, model, json.dumps(ans), fp, now)
             for tid, ans, fp in rows])


def labels_for(account_id: str, provider_ids: list[str], label_source: str,
               rubric_version: str) -> dict[str, dict]:
    """{provider_message_id: answers} for whichever of these ids are labeled.
    Read-only and file-safe: returns {} (without creating the DB) if none exists."""
    if not provider_ids or not DB_PATH.is_file():
        return {}
    marks = ",".join("?" * len(provider_ids))
    with _db() as con:
        _init(con)
        rows = con.execute(
            f"""SELECT m.provider_message_id, l.answers FROM messages m
                JOIN labels l ON l.training_id = m.training_id
                WHERE m.mailbox_id = ? AND m.provider_message_id IN ({marks})
                  AND l.label_source = ? AND l.rubric_version = ?""",
            (account_id, *provider_ids, label_source, rubric_version))
        return {r[0]: json.loads(r[1]) for r in rows}


def local_labels_for(account_id: str, provider_ids: list[str],
                     rubric_version: str) -> dict[str, dict]:
    """labels_for() for the local model, whose rubric_version is a per-model tag
    ("local:<encoder>:<rubric>"). Only models trained on this rubric count; if
    several scored a message, the newest wins."""
    if not provider_ids or not DB_PATH.is_file():
        return {}
    marks = ",".join("?" * len(provider_ids))
    with _db() as con:
        _init(con)
        rows = con.execute(
            f"""SELECT m.provider_message_id, l.answers FROM messages m
                JOIN labels l ON l.training_id = m.training_id
                WHERE m.mailbox_id = ? AND m.provider_message_id IN ({marks})
                  AND l.label_source = ? AND l.rubric_version LIKE ?
                ORDER BY l.labeled_at""",
            (account_id, *provider_ids, LOCAL_SOURCE, f"%:{rubric_version}"))
        return {r[0]: json.loads(r[1]) for r in rows}


def count_unscored() -> int:
    """Stored messages the local model has never scored, under any model tag."""
    if not DB_PATH.is_file():
        return 0
    with _db() as con:
        _init(con)
        return con.execute(
            """SELECT COUNT(*) FROM messages m WHERE NOT EXISTS (
                   SELECT 1 FROM labels l
                   WHERE l.training_id = m.training_id AND l.label_source = ?)""",
            (LOCAL_SOURCE,)).fetchone()[0]


# ── Your verdicts (important / not important) ────────────────────────────────
# Human feedback from the panel and the Inbox. Kept apart from model labels:
# the panel obeys it at once, and the local classifier trains on it.

def _training_id(con, account_id: str, msg_id: str) -> str | None:
    row = con.execute("SELECT training_id FROM messages WHERE mailbox_id = ? "
                      "AND provider_message_id = ?", (account_id, msg_id)).fetchone()
    return row[0] if row else None


def ensure_message(account_id: str, msg_id: str) -> str:
    """training_id of a message, snapshotting it first if it isn't stored yet."""
    with _db() as con:
        _init(con)
        tid = _training_id(con, account_id, msg_id)
    if tid:
        return tid
    provider = next((a["provider"] for a in mailbox.list_accounts()
                     if a["id"] == account_id), "")
    if not provider:
        raise mailbox.MailboxError(f"No connected account '{account_id}'.", 404)
    res = mailbox.read_messages(account_id, [msg_id], workers=1)[0]
    if isinstance(res, mailbox.MailboxError):
        raise res
    with _db() as con:
        _insert(con, account_id, provider, res)
        return _training_id(con, account_id, msg_id)


def set_feedback(account_id: str, msg_id: str, important: bool | None,
                 surface: str = "") -> None:
    """Record (True/False) or clear (None) your verdict on one message."""
    tid = ensure_message(account_id, msg_id)
    with _db() as con:
        if important is None:
            con.execute("DELETE FROM feedback WHERE training_id = ?", (tid,))
        else:
            con.execute("INSERT OR REPLACE INTO feedback VALUES (?,?,?,?)",
                        (tid, int(bool(important)), surface[:20], _now()))


def feedback_for(account_id: str, provider_ids: list[str]) -> dict[str, bool]:
    """{provider_message_id: important} for whichever of these ids you marked."""
    if not provider_ids or not DB_PATH.is_file():
        return {}
    marks = ",".join("?" * len(provider_ids))
    with _db() as con:
        _init(con)
        rows = con.execute(
            f"""SELECT m.provider_message_id, f.important FROM messages m
                JOIN feedback f ON f.training_id = m.training_id
                WHERE m.mailbox_id = ? AND m.provider_message_id IN ({marks})""",
            (account_id, *provider_ids))
        return {r[0]: bool(r[1]) for r in rows}


def spent_tokens(label_source: str) -> int:
    """Input tokens billed for every stored label from this source, all rubrics."""
    with _db() as con:
        _init(con)
        return con.execute("SELECT COALESCE(SUM(input_tokens), 0) FROM labels "
                           "WHERE label_source = ?", (label_source,)).fetchone()[0]


def stats(label_source: str, rubric_version: str) -> dict:
    with _db() as con:
        _init(con)
        per_box = {r[0]: r[1] for r in con.execute(
            "SELECT mailbox_id, COUNT(*) FROM messages GROUP BY mailbox_id")}
        labeled, tokens = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens), 0) FROM labels "
            "WHERE label_source = ? AND rubric_version = ?",
            (label_source, rubric_version)).fetchone()
        answers = [json.loads(r[0]) for r in con.execute(
            "SELECT answers FROM labels WHERE label_source = ? AND rubric_version = ?",
            (label_source, rubric_version))]
    return {"messages": per_box, "labeled": labeled, "input_tokens": tokens,
            "answers": answers}
