"""Quest store — assignments turned into small, winnable quests (the Quests view).

Implements the task-gamification protocol: an assignment becomes a *campaign* of
one or more stages, each stage a 15–25 minute main quest with 2–4 checkpoints, a
two-minute starter action, and a reward. XP makes progress visible and is awarded
here, server-side, so the rules hold no matter which client asks:

    start the 2-minute action      +5   once per stage
    complete a checkpoint          +10  once per checkpoint (unchecking keeps it)
    finish + verify a stage        +20  once per stage, needs a one-line proof
    resume after a distraction     +5   at most once per RESUME_COOLDOWN
    document a lesson or fix       +5   per lesson
    closed-notes recall attempt    +10  once per prompt, right or wrong
    spaced review attempt          +25  once per card per day, right or wrong

Nothing ever subtracts XP, and there are no streaks to break — the protocol is
explicit that distraction, breaks, and missed sessions cost nothing.

Stages come in two kinds, so one quest can hold both halves of an assignment.
A **do** stage is completion work (write the report, submit the form): the
checkpoints and the proof are the whole loop. A **learn** stage is material the
user has to be able to produce later: it adds a prediction question before the
work, a closed-notes recall check before it can be cleared, and review cards
that come back on a spacing schedule until they are answered correctly in
REVIEW_STEPS separate sessions (successive relearning). Recall XP rewards the
attempt, never the grade: grading is the user's own and only drives the
schedule. Rationale and sources: research/reports/Desirable difficulty and
reward design.md.

Recall answers are written by the planning model and stay server-side until the
user has attempted the prompt. ``view()`` strips them from everything the page
receives, so a closed-notes check stays closed.

Layout (gitignored, beside the code from source / the OS data dir when frozen):

    <data dir>/.quests/<qid>.json        one quest: plan, progress, XP log, chat
    <data dir>/.quests/<qid>/<stored>    files attached to it (lecture screenshots…)

One file per quest rather than one store like ``todos.py``: a quest carries its
own chat transcript and grows with use, and the list view only needs summaries.
Files live beside the JSON, not in the 24h-pruned chat attachment dir, because
lecture material has to outlive a day. Pure functions, no Flask — ``app.py``
wraps these in /api/quests and ``agent.py`` wraps ``create_quest`` as a chat tool.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from datetime import date
from pathlib import Path

import paths
import quest_projects

QUESTS_DIR = paths.data_dir() / ".quests"

ASSIGNMENT_MAX_CHARS = 20_000
MAX_QUESTS = 300
MAX_STAGES = 8
MAX_CHECKPOINTS = 8          # the plan asks for 2–4; the user may add a few more
PLAN_CHECKPOINTS = 4         # protocol cap on a forged stage; extras go to the backlog
MAX_RESOURCES = 120
MAX_CHAT = 200               # transcript cap; older turns roll off
MAX_LOG = 400
RESUME_COOLDOWN = 15 * 60    # "+5 for returning" is a welcome back, not a farm
PLAN_RECALL = 3              # recall prompts a forged learn stage may carry
MAX_RECALL = 6               # …and with the user's and guide's additions
REVIEW_STEPS = 3             # correct answers, in separate sessions, to retire a card
BASE_GAPS = (1, 3, 7)        # review gap in days by step when there's no due date
DUE_GAP_SHARE = 0.15         # with a due date: ~10–20% of the time left (Cepeda 2008)
RAPID_HINTS = (3, 120)       # this many hint requests within N seconds → worked example
HINT_ANSWER = 4              # ladder rung that allows the full answer
MAX_RUNS = 200               # review-run calibration records kept

XP = {"start": 5, "checkpoint": 10, "finish": 20, "resume": 5, "lesson": 5,
      "recall": 10, "review": 25}

STATUSES = ("forging", "active", "complete", "archived", "error")
RESOURCE_KINDS = ("file", "vault", "url")
STAGE_KINDS = ("learn", "do")
GRADES = ("got", "partly", "missed")

_ID_RE = re.compile(r"^q_[0-9a-f]{32}$")
_RID_RE = re.compile(r"^r_[0-9a-f]{12}$")
_CID_RE = re.compile(r"^c_[0-9a-f]{10}$")
_KID_RE = re.compile(r"^k_[0-9a-f]{10}$")
_VID_RE = re.compile(r"^v_[0-9a-f]{10}$")
_lock = threading.Lock()


class QuestStoreError(Exception):
    """Store failure with an HTTP-ish status for the Flask layer."""

    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.message = message
        self.status = status


# ── Cleaning ─────────────────────────────────────────────────────────────────

def _line(raw, limit: int) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:limit]


def _clean_due(raw) -> str:
    """'' or a validated YYYY-MM-DD. Kept as the ISO string (see todos._clean_due)."""
    due = str(raw or "").strip()
    if not due:
        return ""
    try:
        return date.fromisoformat(due).isoformat()
    except ValueError:
        raise QuestStoreError(f"Due date '{due}' isn't a valid YYYY-MM-DD date.", 400)


def _soft_due(raw) -> str:
    """Like _clean_due but a model's bad date is dropped, not an error."""
    try:
        return _clean_due(raw)
    except QuestStoreError:
        return ""


def _cid() -> str:
    return f"c_{uuid.uuid4().hex[:10]}"


def _checkpoint(text: str) -> dict:
    return {"id": _cid(), "text": _line(text, 200), "done": False,
            "awarded": False, "done_at": None}


def _recall(prompt: str, answer: str = "") -> dict:
    return {"id": f"k_{uuid.uuid4().hex[:10]}", "q": _line(prompt, 300),
            "a": str(answer or "").strip()[:1200], "attempt": "", "attempted_at": None,
            "grade": "", "awarded": False}


def _clean_recall(items) -> list[dict]:
    """Model recall prompts ({q, a} objects or bare strings) → stored items."""
    out = []
    for item in items or []:
        if isinstance(item, str):
            prompt, answer = item, ""
        elif isinstance(item, dict):
            prompt = item.get("q") or item.get("prompt") or item.get("question")
            answer = item.get("a") or item.get("answer") or ""
        else:
            continue
        if _line(prompt, 300):
            out.append(_recall(prompt, answer))
    return out


def _hint_state() -> dict:
    return {"level": 0, "attempted": False, "asks": [], "max": 0}


def _clean_stage(raw) -> dict | None:
    """One model-proposed stage → the stored shape, or None if unusable."""
    if not isinstance(raw, dict):
        return None
    title = _line(raw.get("quest") or raw.get("title"), 160)
    cps = [c for c in (raw.get("checkpoints") or []) if isinstance(c, str) and c.strip()]
    if not title or not cps:
        return None
    try:
        target = int(raw.get("target_min") or 20)
    except (TypeError, ValueError):
        target = 20
    recall = _clean_recall(raw.get("recall"))
    kind = raw.get("kind") if raw.get("kind") in STAGE_KINDS else ("learn" if recall else "do")
    if kind == "do":
        recall = []
    return {
        "title": title,
        "kind": kind,
        # "example": a new procedure, so the guide opens with a worked example
        # instead of making the user struggle first (worked-example effect).
        "first": "example" if raw.get("first") == "example" and kind == "learn" else "attempt",
        "target_min": max(5, min(target, 45)),
        "done_when": _line(raw.get("done_when"), 240),
        "starter": _line(raw.get("starter"), 200),
        "predict": _line(raw.get("predict"), 240) if kind == "learn" else "",
        "prediction": "",
        "reward": _line(raw.get("reward"), 140),
        # Set when an arc forged the quest: the concept this stage teaches, so
        # its recall and review grades count toward that concept's strength.
        "concept": re.sub(r"[^a-z0-9-]", "", str(raw.get("concept") or "").lower())[:40],
        "checkpoints": [_checkpoint(c) for c in cps[:PLAN_CHECKPOINTS]],
        "_overflow": [_line(c, 160) for c in cps[PLAN_CHECKPOINTS:]],
        "recall": recall[:PLAN_RECALL],
        "hint": _hint_state(),
        "started": False, "started_at": None,
        "cleared": False, "cleared_at": None, "proof": "",
    }


# ── Project setup (Regalia Code) ─────────────────────────────────────────────
# The planner picks a stack template and names checks/stubs; the editor applies
# them locally after a preview. Commands never run here, so this only validates
# shape: one-line commands, relative paths that stay out of tool folders.

MAX_SETUP_CHECKS = 6
MAX_SETUP_FILES = 12
MAX_SETUP_OPEN = 6
_SETUP_PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")
_RESERVED_DIRS = {".git", ".regalia", ".claude", ".vscode", "node_modules", ".venv"}


def _setup_path(raw) -> str:
    p = str(raw or "").strip().replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        return ""      # absolute: a stub may only land inside the project
    p = p.rstrip("/")
    if not p or len(p) > 120 or not _SETUP_PATH_RE.match(p):
        return ""
    parts = p.split("/")
    if any(part in ("..", ".") or part.lower() in _RESERVED_DIRS for part in parts):
        return ""
    return p


def clean_setup(raw, n_stages: int, stack_ids=()) -> dict:
    """The plan's `setup` block → the stored shape (empty fields when unusable)."""
    import stacks  # local: keeps this store importable without the stack module
    raw = raw if isinstance(raw, dict) else {}
    stack = str(raw.get("stack") or "").strip().lower()
    if stack not in set(stack_ids):
        stack = ""
    checks, seen = [], set()
    for c in raw.get("checks") or []:
        c = stacks.clean_check(c)
        if c and c["id"] not in seen:
            seen.add(c["id"])
            checks.append(c)
        if len(checks) >= MAX_SETUP_CHECKS:
            break
    stage_rows = []
    for i in range(max(0, n_stages)):
        row = (raw.get("stages") or [])[i] if i < len(raw.get("stages") or []) else {}
        row = row if isinstance(row, dict) else {}
        ids = [str(x).strip().lower() for x in row.get("checks") or [] if isinstance(x, str)]
        opened = [p for p in (_setup_path(x) for x in row.get("open") or []) if p]
        stage_rows.append({"checks": [x for x in dict.fromkeys(ids) if x in seen][:MAX_SETUP_CHECKS],
                           "open": list(dict.fromkeys(opened))[:MAX_SETUP_OPEN]})
    files, paths_seen = [], set()
    for f in raw.get("files") or []:
        if not isinstance(f, dict):
            continue
        p = _setup_path(f.get("path"))
        if p and p not in paths_seen:
            paths_seen.add(p)
            files.append({"path": p, "purpose": _line(f.get("purpose"), 160)})
        if len(files) >= MAX_SETUP_FILES:
            break
    return {"stack": stack, "checks": checks, "stages": stage_rows, "files": files}


def _clean_evidence(q: dict, raw) -> dict | None:
    """A client's check-run record for `finish`. Self-reported: the editor ran
    the commands, so this is the user's own record with a log, not proof."""
    if not isinstance(raw, dict):
        return None
    log = raw.get("log")
    if log is not None and not any(r.get("id") == log for r in q.get("resources") or []):
        raise QuestStoreError("The evidence log isn't attached to this quest.", 400)
    commit = str(raw.get("commit") or "")
    rows = []
    for c in (raw.get("checks") or [])[:MAX_SETUP_CHECKS]:
        if not isinstance(c, dict):
            continue
        try:
            code = int(c["exit"]) if c.get("exit") is not None else None
            ms = max(0, int(c.get("ms") or 0))
        except (TypeError, ValueError):
            code, ms = None, 0
        rows.append({"id": _line(c.get("id"), 32), "name": _line(c.get("name"), 60),
                     "exit": code, "passed": c.get("passed") is True, "ms": ms,
                     "timed_out": c.get("timed_out") is True})
    return {
        "summary": _line(raw.get("summary"), 240),
        "passed": raw.get("passed") is True and bool(rows) and all(r["passed"] for r in rows),
        "commit": commit if re.match(r"^[0-9a-f]{7,40}$", commit) else "",
        "dirty": raw.get("dirty") is True,
        "log": log,
        "checks": rows,
        "ts": time.time(),
    }


# ── Persistence ──────────────────────────────────────────────────────────────

def _check_id(qid) -> str:
    if not isinstance(qid, str) or not _ID_RE.match(qid):
        raise QuestStoreError(f"Invalid quest id '{qid}'.", 400)
    return qid


def _path(qid: str) -> Path:
    return QUESTS_DIR / f"{_check_id(qid)}.json"


def files_dir(qid: str) -> Path:
    return QUESTS_DIR / _check_id(qid)


def _read(qid: str) -> dict:
    p = _path(qid)
    if not p.is_file():
        raise QuestStoreError("No such quest.", 404)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise QuestStoreError(f"Couldn't read that quest: {e}")
    if not isinstance(data, dict):
        raise QuestStoreError("That quest file is malformed.")
    return data


def _write(q: dict) -> None:
    """Atomically replace one quest so a reader never sees partial JSON."""
    QUESTS_DIR.mkdir(parents=True, exist_ok=True)
    q["updated"] = time.time()
    fd, tmp = tempfile.mkstemp(dir=str(QUESTS_DIR), prefix=".quest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(q, stream, indent=1, ensure_ascii=False)
        os.replace(tmp, _path(q["id"]))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _all_ids() -> list[str]:
    if not QUESTS_DIR.is_dir():
        return []
    return [p.stem for p in QUESTS_DIR.glob("q_*.json") if _ID_RE.match(p.stem)]


def _runs_path() -> Path:
    return QUESTS_DIR / "_review_runs.json"


def _read_runs() -> list[dict]:
    try:
        data = json.loads(_runs_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


# ── Spacing ──────────────────────────────────────────────────────────────────

def _today() -> date:
    return date.today()


def review_gap(step: int, due: str = "", today: date | None = None) -> int:
    """Days until a card's next review.

    Gaps expand by step, 1 → 3 → 7 days (successive relearning: the first
    relearning session comes soon after learning, and each correct answer earns
    a longer wait). A due date only caps them: at ~15% of the time left, the
    middle of the 10–20% band Cepeda et al. (2008) found best for the final
    gap, and never later than the day before it. The cap used to *be* the gap,
    which put a fresh card's first review two weeks out for a 90-day due date
    and shrank the gaps as the date approached — the reverse of expanding.
    """
    today = today or _today()
    base = BASE_GAPS[max(0, min(step, len(BASE_GAPS) - 1))]
    try:
        left = (date.fromisoformat(due) - today).days if due else 0
    except ValueError:
        left = 0
    if left < 2:
        return base
    return max(1, min(base, round(DUE_GAP_SHARE * left), left - 1))


def _schedule(card: dict, due: str, today: date) -> None:
    card["due"] = date.fromordinal(today.toordinal()
                                   + review_gap(card["step"], due, today)).isoformat()


def _card_for(q: dict, item: dict) -> dict | None:
    return next((v for v in q.get("reviews") or [] if v.get("recall") == item["id"]), None)


def _new_card(q: dict, stage_idx: int, item: dict, today: date, missed: bool = False) -> dict:
    stage = q["stages"][stage_idx]
    card = {"id": f"v_{uuid.uuid4().hex[:10]}", "recall": item["id"], "stage": stage_idx,
            "stage_title": stage.get("title", ""), "prompt": item["q"], "answer": item.get("a", ""),
            "step": 0, "due": "", "retired": False, "history": [], "pending": "",
            "xp_day": ""}
    if missed:   # not learned yet: relearn tomorrow rather than after the full gap
        card["due"] = date.fromordinal(today.toordinal() + 1).isoformat()
    else:
        _schedule(card, q.get("due") or "", today)
    q["reviews"] = (q.get("reviews") or []) + [card]
    return card


# ── Derived views ────────────────────────────────────────────────────────────

def view(q: dict) -> dict:
    """The quest as the page may see it: recall answers only after an attempt,
    review answers never (the review action returns them one at a time)."""
    out = dict(q)
    sess = q.get("session")
    if sess and time.time() - _session_last(q) > SESSION_GAP:
        out["session"] = None          # idle: over in effect; the next XP closes it
    stages = []
    for s in q.get("stages") or []:
        s = dict(s)
        s["recall"] = [dict(k) if k.get("attempted_at") else {**k, "a": ""}
                       for k in s.get("recall") or []]
        s["recall_hidden"] = sum(1 for k in s["recall"] if not k.get("attempted_at"))
        hint = dict(s.get("hint") or _hint_state())
        hint.pop("asks", None)
        s["hint"] = hint
        stages.append(s)
    out["stages"] = stages
    today = _today().isoformat()
    out["reviews"] = [{k: v for k, v in r.items() if k not in ("answer", "pending")}
                      for r in q.get("reviews") or []]
    out["reviews_due"] = sum(1 for r in q.get("reviews") or []
                             if not r.get("retired") and r.get("due", "9") <= today)
    out["progress"] = _progress(q)
    return out


def _learning(quests: list[dict]) -> dict:
    """Signals the report says to watch, because XP alone measures volume.

    delayed: share of spaced-review attempts graded "got" (the primary outcome:
    unassisted recall days later). first_try: the same for in-stage recall
    checks; under ~50% means prompts or stages are too big. calibration: the
    user's predicted vs actual review score over recent runs."""
    today = _today().isoformat()
    month_ago = time.time() - 30 * 86400
    # First attempt per card per day only: the in-run retry after a miss is
    # relearning, and counting it would flatter the number.
    delayed = []
    for q in quests:
        for r in q.get("reviews") or []:
            days = set()
            for h in r.get("history") or []:
                day = date.fromtimestamp(h.get("ts", 0)).isoformat()
                if h.get("ts", 0) >= month_ago and day not in days:
                    days.add(day)
                    delayed.append(h["grade"])
    first = [k["grade"] for q in quests for s in q.get("stages") or []
             for k in s.get("recall") or [] if k.get("grade")]
    due = sum(1 for q in quests if q.get("status") not in ("archived",)
              for r in q.get("reviews") or [] if not r.get("retired") and r.get("due", "9") <= today)
    hints = [s.get("hint") or {} for q in quests for s in q.get("stages") or []]
    runs = [r for r in _read_runs() if r.get("total")][-10:]

    def share(grades):
        return round(100 * sum(1 for g in grades if g == "got") / len(grades)) if grades else None

    return {
        "reviews_due": due,
        "delayed_pct": share(delayed), "delayed_n": len(delayed),
        "first_try_pct": share(first), "first_try_n": len(first),
        "answers_shown": sum(1 for h in hints if h.get("max", 0) >= HINT_ANSWER),
        "bypasses": sum(h.get("bypass", 0) for h in hints),
        "predicted_pct": round(sum(r["predicted"] / r["total"] for r in runs) / len(runs) * 100) if runs else None,
        "actual_pct": round(sum(r["correct"] / r["total"] for r in runs) / len(runs) * 100) if runs else None,
        "runs": len(runs),
    }


def _progress(q: dict) -> dict:
    stages = q.get("stages") or []
    cps = [c for s in stages for c in s.get("checkpoints") or []]
    return {
        "stages": len(stages),
        "cleared": sum(1 for s in stages if s.get("cleared")),
        "checkpoints": len(cps),
        "checked": sum(1 for c in cps if c.get("done")),
    }


def _summary(q: dict) -> dict:
    stages = q.get("stages") or []
    idx = q.get("active_stage") or 0
    cur = stages[idx] if 0 <= idx < len(stages) else None
    return {
        "id": q["id"], "title": q.get("title") or "Untitled quest",
        "course": q.get("course") or "", "due": q.get("due") or "",
        "status": q.get("status") or "active", "xp": q.get("xp") or 0,
        "created": q.get("created"), "updated": q.get("updated"),
        "progress": _progress(q),
        "current": cur.get("title") if cur else "",
        "current_min": (cur.get("target_min") or 0) if cur else 0,
        "starter": (cur.get("starter") or "") if cur and not cur.get("started") else "",
        "stage_marks": ["cleared" if s.get("cleared") else
                        ("active" if i == idx else "open") for i, s in enumerate(stages)],
        "kinds": [s.get("kind") or "do" for s in stages],
        "reviews_due": sum(1 for r in q.get("reviews") or [] if not r.get("retired")
                           and r.get("due", "9") <= _today().isoformat()),
        "session_xp": (q.get("session") or {}).get("xp", 0),
        "error": q.get("error") or "",
        "arc": q.get("arc") or "",
        "bridge": q.get("bridge") or [],
        # Vault-relative folder of the quest's code project (quest_projects.py).
        "project": (q.get("project") or {}).get("path") or "",
        "code": quest_projects.wants_project(q),
    }


def _sort_key(s: dict):
    """Live quests first, soonest due (undated last), newest first."""
    rank = {"active": 0, "forging": 0, "error": 1, "complete": 2, "archived": 3}
    return (rank.get(s["status"], 1), not s["due"], s["due"], -(s.get("created") or 0))


def list_quests() -> dict:
    """Summaries for the board plus account-wide totals for the HUD."""
    with _lock:
        full = []
        for qid in _all_ids():
            try:
                full.append(_read(qid))
            except QuestStoreError:
                continue
        learning = _learning(full)
    out = sorted((_summary(q) for q in full), key=_sort_key)
    totals = {
        "xp": sum(s["xp"] for s in out),
        "cleared_quests": sum(1 for s in out if s["status"] == "complete"),
        "cleared_stages": sum(s["progress"]["cleared"] for s in out),
        "checkpoints": sum(s["progress"]["checked"] for s in out),
        **learning,
    }
    return {"quests": out, "totals": totals}


def load_quest(qid: str) -> dict:
    """The full record, answers included — for server-side callers only."""
    with _lock:
        q = _read(qid)
    q["progress"] = _progress(q)
    return q


def load_view(qid: str) -> dict:
    """What the page gets (see view())."""
    with _lock:
        return view(_read(qid))


def due_reviews(limit: int | None = None) -> list[dict]:
    """Review cards due today across live quests, without answers, in an
    interleaved order: round-robin over (quest, stage) so consecutive cards come
    from different material (interleaving helps for confusable problem types),
    and the best-learned card goes last so a run ends on a likely success.
    With `limit`, a backlog (after time away) is cut to the most overdue
    cards, least-learned first on a tie; the rest stay due for the next run."""
    today = _today().isoformat()
    picked: list[tuple] = []
    with _lock:
        for qid in _all_ids():
            try:
                q = _read(qid)
            except QuestStoreError:
                continue
            if q.get("status") in ("archived", "forging", "error"):
                continue
            for r in q.get("reviews") or []:
                if r.get("retired") or r.get("due", "9") > today:
                    continue
                picked.append(((qid, r.get("stage")), r.get("due") or "", {
                    "qid": qid, "quest": q.get("title") or "", "course": q.get("course") or "",
                    "id": r["id"], "prompt": r["prompt"], "stage_title": r.get("stage_title") or "",
                    "step": r.get("step", 0),
                }))
    if limit and len(picked) > limit:
        picked = sorted(picked, key=lambda t: (t[1], t[2]["step"]))[:limit]
    groups: dict = {}
    for lane_key, _due, card in picked:
        groups.setdefault(lane_key, []).append(card)
    lanes = [g for _, g in sorted(groups.items(), key=lambda kv: str(kv[0]))]
    cards = [c for lane in lanes for c in lane]
    if not cards:
        return []
    # Set the closing card aside first, then deal the rest longest-lane-first so
    # the remainder stays interleaved instead of bunching at the end.
    last = max(cards, key=lambda c: c["step"])
    for lane in lanes:
        if last in lane:
            lane.remove(last)
    order = []
    while any(lanes):
        for lane in sorted((l for l in lanes if l), key=len, reverse=True):
            order.append(lane.pop(0))
    return order + [last]


def record_run(predicted, total, correct) -> dict:
    """Store one review run's prediction vs result (the calibration display)."""
    try:
        predicted, total, correct = int(predicted), int(total), int(correct)
    except (TypeError, ValueError):
        raise QuestStoreError("A run needs predicted/total/correct numbers.", 400)
    if total < 1 or not 0 <= predicted <= total or not 0 <= correct <= total:
        raise QuestStoreError("Those run numbers don't add up.", 400)
    run = {"ts": time.time(), "predicted": predicted, "total": total, "correct": correct}
    with _lock:
        QUESTS_DIR.mkdir(parents=True, exist_ok=True)
        runs = (_read_runs() + [run])[-MAX_RUNS:]
        fd, tmp = tempfile.mkstemp(dir=str(QUESTS_DIR), prefix=".runs-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(runs, stream)
            os.replace(tmp, _runs_path())
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return run


def revision() -> str:
    """Stat-only fingerprint of the store for the live-sync poller (no reads).
    Covers arcs (a_*.json, arcs.py) too: they live in the same folder."""
    try:
        stamps = sorted(
            f"{p.name}:{st.st_mtime_ns}:{st.st_size}"
            for pattern in ("q_*.json", "a_*.json")
            for p in QUESTS_DIR.glob(pattern)
            for st in (p.stat(),)
        )
    except OSError:
        return "0"
    return hashlib.sha1("|".join(stamps).encode()).hexdigest()[:16] if stamps else "0"


# ── Lifecycle ────────────────────────────────────────────────────────────────

def create_quest(assignment: str, title: str = "", course: str = "", due: str = "",
                 source: str = "manual", arc: str = "", concepts=(), bridge=()) -> dict:
    """Store a new quest in the 'forging' state; the plan arrives via apply_plan()."""
    text = str(assignment or "").strip()[:ASSIGNMENT_MAX_CHARS]
    if not text and not str(title or "").strip():
        raise QuestStoreError("Describe the assignment (or attach it) first.", 400)
    now = time.time()
    q = {
        "id": f"q_{uuid.uuid4().hex}",
        "title": _line(title, 120) or _line(text, 60) or "New quest",
        "assignment": text, "course": _line(course, 40), "due": _clean_due(due),
        "status": "forging", "error": "", "source": source, "forge_pid": os.getpid(),
        "summary": "", "distraction": {"likely": "", "barrier": ""},
        "stages": [], "active_stage": 0, "backlog": [],
        "xp": 0, "log": [], "lessons": [], "outputs": [],
        "session": None, "sessions": [], "last_resume": 0,
        "resources": [], "chat": [], "reviews": [],
        # Set when an arc (arcs.py) forged this quest for some of its concepts.
        "arc": arc if isinstance(arc, str) and re.match(r"^a_[0-9a-f]{32}$", arc) else "",
        "concepts": [str(c)[:40] for c in concepts][:8],
        # A bridge project (arcs.bridge_pair): the two arcs whose ideas it joins.
        "bridge": [b for b in bridge if isinstance(b, str) and re.match(r"^a_[0-9a-f]{32}$", b)][:2],
        "created": now, "updated": now,
    }
    with _lock:
        if len(_all_ids()) >= MAX_QUESTS:
            raise QuestStoreError(f"The quest board is full ({MAX_QUESTS}) — delete some first.", 400)
        _write(q)
    return q


def apply_plan(qid: str, plan: dict, stack_ids=()) -> dict:
    """Validate a model's quest plan and make the quest playable.
    `stack_ids` are the vault's project templates the plan's `setup` may name."""
    if not isinstance(plan, dict):
        raise QuestStoreError("The plan wasn't a JSON object.", 502)
    stages = [s for s in (_clean_stage(r) for r in (plan.get("stages") or [])[:MAX_STAGES]) if s]
    if not stages:
        raise QuestStoreError("The plan had no usable stages.", 502)
    with _lock:
        q = _read(qid)
        q["stages"] = stages
        q["active_stage"] = 0
        q["setup"] = clean_setup(plan.get("setup"), len(stages), stack_ids)
        q["summary"] = _line(plan.get("summary"), 300)
        dist = plan.get("distraction") if isinstance(plan.get("distraction"), dict) else {}
        q["distraction"] = {"likely": _line(dist.get("likely"), 120),
                            "barrier": _line(dist.get("barrier"), 180)}
        # Models overshoot the 2–4 checkpoint rule; the surplus is kept, not
        # dropped, as backlog items naming their stage.
        overflow = [f"Stage {i + 1}: {c}" for i, s in enumerate(stages) for c in s.pop("_overflow")]
        q["backlog"] = ([_line(b, 160) for b in (plan.get("backlog") or [])
                         if isinstance(b, str) and b.strip()][:10] + overflow)[:24]
        if not q.get("title") or q.get("title") == _line(q.get("assignment"), 60):
            q["title"] = _line(plan.get("title"), 120) or q["title"]
        if not q.get("course"):
            q["course"] = _line(plan.get("course"), 40)
        # Never fabricate a deadline: the user's date wins, and a model date is
        # only kept when it parses (the forge prompt asks for stated dates only).
        if not q.get("due"):
            q["due"] = _soft_due(plan.get("due"))
        q["status"] = "active"
        q["error"] = ""
        _write(q)
    return q


def set_project(qid: str, path: str) -> dict:
    """Record the quest's project folder (vault-relative; app.py validates it)."""
    with _lock:
        q = _read(qid)
        q["project"] = {"path": str(path)[:300], "created": time.time()}
        _write(q)
    return q


def week_reviews(since: float) -> dict:
    """Review-card attempts graded since `since`, and how many were right."""
    out = {"reviews": 0, "right": 0}
    with _lock:
        for path in QUESTS_DIR.glob("q_*.json") if QUESTS_DIR.is_dir() else []:
            try:
                q = _read(path.stem)
            except QuestStoreError:
                continue
            for card in q.get("reviews") or []:
                for h in card.get("history") or []:
                    if (h.get("ts") or 0) >= since:
                        out["reviews"] += 1
                        out["right"] += h.get("grade") == "got"
    return out


OWNER_TTL = 2 * 3600   # seconds: no model job runs this long, so older work is orphaned


def _pid_alive(pid: int) -> bool:
    """Whether a process is running. Never os.kill(pid, 0) on Windows: there
    it terminates the process instead of probing it."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5         # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def orphaned(pid, ts, before: float) -> bool:
    """Work claimed at `ts` by process `pid`, seen by a process that started
    at `before`: orphaned when it predates this process and its owner is gone.
    Another live instance sharing the store keeps its own work. Records with
    no owner (older ones) and anything past OWNER_TTL count as orphaned, which
    also covers a reused pid."""
    ts = ts or 0
    if ts >= before or pid == os.getpid():
        return False
    return not pid or time.time() - ts > OWNER_TTL or not _pid_alive(pid)


PREP_LEASE_TTL = 30 * 60   # seconds; the holder's ticker renews it every 10 min
PREP_HANDOFF = 60          # seconds a holder must be quiet before an active instance takes over


def prep_lease(handoff: bool = False) -> bool:
    """Whether this process runs background prep for the store. One instance
    does, so two dashboards on one vault don't start the same model job twice
    (the store lock is per process). The holder renews `.prep_owner` on every
    pass; another process takes it over once the holder has exited or stopped
    renewing for PREP_LEASE_TTL. With `handoff` (a pass the user caused, such
    as finishing a quest), a holder quiet for PREP_HANDOFF gives way too, so
    prep follows the window in use instead of waiting for the other's ticker.
    Takeover writes then re-reads: two processes racing for a lapsed lease
    settle on whichever wrote last."""
    path = QUESTS_DIR / ".prep_owner"
    me, now = os.getpid(), time.time()
    try:
        cur = json.loads(path.read_text(encoding="utf-8"))
        pid, ts = int(cur.get("pid") or 0), float(cur.get("ts") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        pid, ts = 0, 0.0
    fresh = now - ts < (PREP_HANDOFF if handoff else PREP_LEASE_TTL)
    if pid and pid != me and fresh and _pid_alive(pid):
        return False
    try:
        QUESTS_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(QUESTS_DIR), prefix=".prep-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"pid": me, "ts": now}, stream)
        os.replace(tmp, path)
        return int(json.loads(path.read_text(encoding="utf-8")).get("pid") or 0) == me
    except (OSError, ValueError):
        return False


def interrupted_forges(before: float) -> list[str]:
    """Quests still 'forging' since before `before` (the server process's
    start) whose forging process is gone: their forge thread died with it."""
    out = []
    with _lock:
        for path in sorted(QUESTS_DIR.glob("q_*.json")) if QUESTS_DIR.is_dir() else []:
            try:
                q = _read(path.stem)
            except QuestStoreError:
                continue
            if q.get("status") == "forging" and orphaned(q.get("forge_pid"), q.get("updated"), before):
                out.append(q["id"])
    return out


def set_forging(qid: str, error: str = "") -> dict:
    """Mark a quest as (re)forging, or as failed with a message."""
    with _lock:
        q = _read(qid)
        q["status"] = "error" if error else "forging"
        q["error"] = _line(error, 400)
        if not error:
            q["forge_pid"] = os.getpid()
        _write(q)
    return q


def update_quest(qid: str, **fields) -> dict:
    """Patch title/course/due/status/assignment. Unknown keys are ignored."""
    with _lock:
        q = _read(qid)
        if "title" in fields:
            q["title"] = _line(fields["title"], 120) or q["title"]
        if "course" in fields:
            q["course"] = _line(fields["course"], 40)
        if "due" in fields:
            q["due"] = _clean_due(fields["due"])
        if "assignment" in fields:
            q["assignment"] = str(fields["assignment"] or "").strip()[:ASSIGNMENT_MAX_CHARS]
        if isinstance(fields.get("distraction"), dict):
            # Stored as an if-then plan: "If <likely>, then I <barrier>".
            d = fields["distraction"]
            q["distraction"] = {"likely": _line(d.get("likely"), 120),
                                "barrier": _line(d.get("barrier"), 180)}
        if "status" in fields:
            st = fields["status"]
            if st not in ("active", "complete", "archived"):
                raise QuestStoreError(f"Unknown status '{st}'.", 400)
            q["status"] = st
        _write(q)
    return q


def delete_quest(qid: str) -> bool:
    with _lock:
        p = _path(qid)
        if not p.is_file():
            return False
        p.unlink()
        d = files_dir(qid)
        if d.is_dir():
            for f in d.iterdir():
                try:
                    f.unlink()
                except OSError:
                    pass
            try:
                d.rmdir()
            except OSError:
                pass
    return True


# ── XP engine ────────────────────────────────────────────────────────────────

def _stage(q: dict, idx) -> dict:
    try:
        idx = int(idx if idx is not None else q.get("active_stage") or 0)
    except (TypeError, ValueError):
        raise QuestStoreError("Bad stage index.", 400)
    stages = q.get("stages") or []
    if not 0 <= idx < len(stages):
        raise QuestStoreError("No such stage.", 404)
    return stages[idx]


SESSION_GAP = 2 * 3600   # seconds idle after which an open session counts as over


def _close_session(q: dict, end: float) -> dict:
    """Log the open session as ending at `end` and clear it; returns the closeout."""
    sess = q["session"]
    closeout = {"start": sess["start"], "end": max(end, sess["start"]), "xp": sess.get("xp", 0),
                "done": sess.get("done") or [], "next": _next_action(q)}
    q["sessions"] = ((q.get("sessions") or []) + [closeout])[-50:]
    q["session"] = None
    return closeout


def _session_last(q: dict) -> float:
    """When the open session last saw activity: its `last` stamp, or for a
    session saved before stamps existed, the quest log's latest entry."""
    sess = q["session"]
    if sess.get("last"):
        return sess["last"]
    logged = [e.get("ts") or 0 for e in q.get("log") or []]
    return max([sess["start"], *logged])


def _open_session(q: dict, now: float) -> dict:
    """The open session, starting one if there is none. A session idle for
    SESSION_GAP (the learner left without ending it) is closed at its last
    activity first, so a closeout never spans a day away."""
    sess = q.get("session")
    if sess and now - _session_last(q) > SESSION_GAP:
        _close_session(q, _session_last(q))
        sess = None
    if not sess:
        sess = q["session"] = {"start": now, "last": now, "xp": 0, "done": []}
    return sess


def _award(q: dict, kind: str, text: str, stage=None) -> dict:
    """Add XP to the quest and the open session (opening one if needed)."""
    amount = XP[kind]
    now = time.time()
    q["xp"] = (q.get("xp") or 0) + amount
    sess = _open_session(q, now)
    sess["last"] = now
    sess["xp"] += amount
    if kind in ("checkpoint", "finish", "lesson"):
        sess["done"].append(_line(text, 200))
    q["log"] = (q.get("log") or []) + [
        {"ts": now, "kind": kind, "xp": amount, "text": _line(text, 200), "stage": stage}]
    q["log"] = q["log"][-MAX_LOG:]
    # Breaks are offered by elapsed time in the page, not by XP: XP rises
    # fastest on easy events, so an XP trigger interrupts the wrong moments.
    return {"kind": kind, "xp": amount}


def _recall_item(s: dict, kid) -> dict:
    if not isinstance(kid, str) or not _KID_RE.match(kid):
        raise QuestStoreError("Bad recall id.", 400)
    item = next((k for k in s.get("recall") or [] if k.get("id") == kid), None)
    if item is None:
        raise QuestStoreError("No such recall prompt.", 404)
    return item


def _attempt_text(kw) -> str:
    """The typed attempt, or '' for "I don't remember". Blank attempts still
    reveal the answer (a failed retrieval plus feedback still teaches) but earn
    no XP, because nothing was retrieved."""
    if kw.get("blank"):
        return ""
    text = str(kw.get("text") or "").strip()[:1200]
    if len(text) < 2:
        raise QuestStoreError("Type what you remember, or choose I don't remember.", 400)
    return text


def hint(qid: str, stage, mode: str) -> dict:
    """Move the guide's hint ladder for one stage and return its state.

    Rungs: 0 a question back, 1 the principle, 2 the specific next step, 3 an
    analogous worked example, 4 the answer. "next" climbs one rung; "attempt"
    records that the user tried; "answer" is refused until they have; "bypass"
    ("just tell me") jumps to 4 and is counted, never rewarded. Three requests
    inside RAPID_HINTS seconds jump to the worked example: clicking through
    hints is a signal to show one, not to lock hints (Baker et al. 2004)."""
    now = time.time()
    with _lock:
        q = _read(qid)
        s = _stage(q, stage)
        h = s.setdefault("hint", _hint_state())
        rapid = False
        if mode == "next":
            h["asks"] = [t for t in h.get("asks") or [] if now - t < RAPID_HINTS[1]] + [now]
            rapid = len(h["asks"]) >= RAPID_HINTS[0]
            h["level"] = max(3, h.get("level", 0)) if rapid else min(h.get("level", 0) + 1, 3)
        elif mode == "attempt":
            h["attempted"] = True
        elif mode == "answer":
            if not h.get("attempted"):
                raise QuestStoreError("Send your attempt first, then ask for the answer.", 409)
            h["level"] = HINT_ANSWER
        elif mode == "bypass":
            h["level"] = HINT_ANSWER
            h["bypass"] = h.get("bypass", 0) + 1
        elif mode != "ask":
            raise QuestStoreError(f"Unknown hint mode '{mode}'.", 400)
        h["max"] = max(h.get("max", 0), h.get("level", 0))
        _write(q)
        return dict({k: v for k, v in h.items() if k != "asks"}, rapid=rapid,
                    learn=s.get("kind") == "learn")


def _next_action(q: dict) -> str:
    """The single next useful action, for 'welcome back' and progress lines."""
    stages = q.get("stages") or []
    idx = q.get("active_stage") or 0
    if not 0 <= idx < len(stages):
        return ""
    s = stages[idx]
    if not s.get("started") and s.get("starter"):
        return s["starter"]
    for c in s.get("checkpoints") or []:
        if not c.get("done"):
            return c["text"]
    if s.get("kind") == "learn" and any(not k.get("attempted_at") for k in s.get("recall") or []):
        return "Close your notes and do the recall check"
    return "Verify the result and finish the quest" if not s.get("cleared") else ""


def act(qid: str, action: str, **kw) -> dict:
    """Apply one player action. Returns {quest, award|None, ...}."""
    award = None
    extra: dict = {}
    with _lock:
        q = _read(qid)
        if q.get("status") in ("forging", "error") and action not in ("session_end",):
            raise QuestStoreError("This quest isn't ready yet.", 409)
        si = kw.get("stage")
        if action == "start":
            s = _stage(q, si)
            guess = _line(kw.get("text"), 300)
            if guess and s.get("kind") == "learn" and not s.get("prediction"):
                s["prediction"] = guess      # a guess before the material, not graded
            if not s.get("started"):
                s["started"], s["started_at"] = True, time.time()
                award = _award(q, "start", s.get("starter") or s["title"], si)
        elif action == "check":
            s = _stage(q, si)
            cid = kw.get("checkpoint")
            c = next((c for c in s.get("checkpoints") or [] if c.get("id") == cid), None)
            if c is None:
                raise QuestStoreError("No such checkpoint.", 404)
            c["done"] = bool(kw.get("done", True))
            c["done_at"] = time.time() if c["done"] else None
            if c["done"] and not s.get("started"):
                # Ticking a checkpoint means work began; the starter was implicit.
                s["started"], s["started_at"] = True, time.time()
            if c["done"] and not c.get("awarded"):
                c["awarded"] = True
                award = _award(q, "checkpoint", c["text"], si)
            if c["done"]:
                # A new problem starts the hint ladder over.
                h = s.setdefault("hint", _hint_state())
                h.update(level=0, attempted=False, asks=[])
        elif action == "finish":
            s = _stage(q, si)
            proof = _line(kw.get("proof"), 240)
            if len(proof) < 3:
                raise QuestStoreError("Say in a few words how you verified it.", 400)
            if (not s.get("cleared") and s.get("kind") == "learn"
                    and any(not k.get("attempted_at") for k in s.get("recall") or [])):
                raise QuestStoreError("Do the closed-notes recall check before clearing this stage.", 409)
            evidence = _clean_evidence(q, kw.get("evidence"))
            if not s.get("cleared"):
                s["cleared"], s["cleared_at"], s["proof"] = True, time.time(), proof
                s["started"] = True
                if evidence is not None:
                    # Checks ran: a failing run still finishes (the user's call),
                    # but the stage says so. No evidence leaves `verified` unset.
                    s["evidence"], s["verified"] = evidence, evidence["passed"]
                award = _award(q, "finish", s["title"], si)
                mark = "" if evidence is None or evidence["passed"] else " (unverified)"
                q["outputs"] = (q.get("outputs") or []) + [
                    {"ts": time.time(), "text": f"{s['title']} — {proof}{mark}"}]
                stages = q["stages"]
                nxt = next((i for i, st in enumerate(stages) if not st.get("cleared")), None)
                if nxt is None:
                    q["status"] = "complete"
                else:
                    q["active_stage"] = nxt
                extra["reward"] = s.get("reward") or ""
        elif action == "resume":
            now = time.time()
            if now - (q.get("last_resume") or 0) >= RESUME_COOLDOWN:
                q["last_resume"] = now
                award = _award(q, "resume", "Came back to the quest", si)
            extra["next_action"] = _next_action(q)
        elif action == "lesson":
            text = _line(kw.get("text"), 300)
            if len(text) < 3:
                raise QuestStoreError("Write the lesson in a few words.", 400)
            q["lessons"] = (q.get("lessons") or []) + [{"ts": time.time(), "text": text}]
            award = _award(q, "lesson", text, si)
        elif action == "activate":
            _stage(q, si)
            q["active_stage"] = int(si)
            if q.get("status") == "complete":
                q["status"] = "active"
        elif action == "add_checkpoint":
            s = _stage(q, si)
            text = _line(kw.get("text"), 200)
            if not text:
                raise QuestStoreError("A checkpoint needs some text.", 400)
            if len(s["checkpoints"]) >= MAX_CHECKPOINTS:
                raise QuestStoreError("That stage has enough checkpoints — split it instead.", 400)
            # A shrunk "stuck" step goes first so it is the next action.
            cp = _checkpoint(text)
            if kw.get("first"):
                pos = next((i for i, c in enumerate(s["checkpoints"]) if not c.get("done")),
                           len(s["checkpoints"]))
                s["checkpoints"].insert(pos, cp)
            else:
                s["checkpoints"].append(cp)
        elif action == "remove_checkpoint":
            s = _stage(q, si)
            cid = kw.get("checkpoint")
            if not isinstance(cid, str) or not _CID_RE.match(cid):
                raise QuestStoreError("Bad checkpoint id.", 400)
            s["checkpoints"] = [c for c in s["checkpoints"] if c.get("id") != cid]
        elif action == "set_starter":
            s = _stage(q, si)
            s["starter"] = _line(kw.get("text"), 200)
        elif action == "set_kind":
            s = _stage(q, si)
            kind = kw.get("kind")
            if kind not in STAGE_KINDS:
                raise QuestStoreError(f"Unknown stage kind '{kind}'.", 400)
            if s.get("cleared"):
                raise QuestStoreError("That stage is already cleared.", 409)
            s["kind"] = kind
            s.setdefault("recall", [])
            s.setdefault("hint", _hint_state())
        elif action == "add_recall":
            s = _stage(q, si)
            prompt = _line(kw.get("text"), 300)
            if len(prompt) < 3:
                raise QuestStoreError("A recall prompt needs a question.", 400)
            if len(s.setdefault("recall", [])) >= MAX_RECALL:
                raise QuestStoreError(f"A stage holds at most {MAX_RECALL} recall prompts.", 400)
            s["recall"].append(_recall(prompt, kw.get("answer") or ""))
            if s.get("kind") != "learn" and not s.get("cleared"):
                s["kind"] = "learn"
        elif action == "remove_recall":
            s = _stage(q, si)
            item = _recall_item(s, kw.get("recall"))
            if item.get("attempted_at"):
                raise QuestStoreError("That prompt has an attempt recorded; it stays.", 409)
            s["recall"] = [k for k in s["recall"] if k is not item]
        elif action == "recall_attempt":
            s = _stage(q, si)
            item = _recall_item(s, kw.get("recall"))
            text = _attempt_text(kw)
            if not item.get("attempted_at"):
                item["attempt"] = text or "(didn't remember)"
                item["attempted_at"] = time.time()
                s["started"] = True
                s.setdefault("hint", _hint_state())["attempted"] = True
                if text and not item.get("awarded"):
                    item["awarded"] = True
                    award = _award(q, "recall", item["q"], si)
            extra["recall"] = {"id": item["id"], "a": item.get("a") or "",
                               "attempt": item["attempt"]}
        elif action == "recall_grade":
            s = _stage(q, si)
            item = _recall_item(s, kw.get("recall"))
            grade = kw.get("grade")
            if grade not in GRADES:
                raise QuestStoreError("Grade it got, partly, or missed.", 400)
            if not item.get("attempted_at"):
                raise QuestStoreError("Attempt it before grading it.", 409)
            item["grade"] = grade
            # Every graded prompt becomes a spaced review card, whatever the
            # grade: today's attempt is the learning session, the reviews are
            # the relearning sessions that make it stick.
            if _card_for(q, item) is None:
                _new_card(q, next(i for i, st in enumerate(q["stages"]) if st is s), item, _today(),
                          missed=grade == "missed")
        elif action == "review":
            card = _review_card(q, kw.get("card"))
            text = _attempt_text(kw)
            card["pending"] = text or "(didn't remember)"
            today = _today().isoformat()
            if text and card.get("xp_day") != today:
                card["xp_day"] = today
                award = _award(q, "review", card["prompt"], card.get("stage"))
            extra["review"] = {"id": card["id"], "answer": card.get("answer") or "",
                               "attempt": card["pending"]}
        elif action == "review_grade":
            card = _review_card(q, kw.get("card"))
            grade = kw.get("grade")
            if grade not in GRADES:
                raise QuestStoreError("Grade it got, partly, or missed.", 400)
            if not card.get("pending"):
                raise QuestStoreError("Attempt it before grading it.", 409)
            today = _today()
            card["history"] = (card.get("history") or []) + [
                {"ts": time.time(), "grade": grade, "attempt": card["pending"][:300]}][-20:]
            card["pending"] = ""
            # Successive relearning: a miss stays due today, so the run brings
            # it back until it's right once; "partly" returns tomorrow; a hit
            # moves up a step, and REVIEW_STEPS hits retire the card.
            if grade == "got":
                card["step"] = card.get("step", 0) + 1
                if card["step"] >= REVIEW_STEPS:
                    card["retired"] = True
                else:
                    _schedule(card, q.get("due") or "", today)
            elif grade == "partly":
                card["due"] = date.fromordinal(today.toordinal() + 1).isoformat()
            else:
                card["due"] = today.isoformat()
            extra["card"] = {"id": card["id"], "step": card["step"], "due": card["due"],
                             "retired": card["retired"]}
        elif action == "note":
            # Activity from outside the page (a Claude Code session's diff stat).
            # Recorded as an output, never XP: it isn't the user's own step.
            text = _line(kw.get("text"), 300)
            if len(text) < 3:
                raise QuestStoreError("A note needs a few words.", 400)
            source = re.sub(r"[^a-z0-9-]", "", str(kw.get("source") or "editor").lower())[:20]
            q["outputs"] = ((q.get("outputs") or []) + [
                {"ts": time.time(), "text": text, "source": source or "editor"}])[-200:]
        elif action == "set_setup":
            # `stack_ids` is supplied by app.py from the vault, never the client.
            q["setup"] = clean_setup(kw.get("setup"), len(q.get("stages") or []),
                                     kw.get("stack_ids") or ())
        elif action == "session_start":
            _open_session(q, time.time())
        elif action == "session_end":
            sess = q.get("session")
            if sess:
                now, last = time.time(), _session_last(q)
                extra["closeout"] = _close_session(q, last if now - last > SESSION_GAP else now)
        else:
            raise QuestStoreError(f"Unknown action '{action}'.", 400)
        _write(q)
    return {"quest": view(q), "award": award, "next_action": _next_action(q), **extra}


def _review_card(q: dict, vid) -> dict:
    if not isinstance(vid, str) or not _VID_RE.match(vid):
        raise QuestStoreError("Bad review card id.", 400)
    card = next((r for r in q.get("reviews") or [] if r.get("id") == vid), None)
    if card is None:
        raise QuestStoreError("No such review card.", 404)
    if card.get("retired"):
        raise QuestStoreError("That card is retired.", 409)
    return card


# ── Resources ────────────────────────────────────────────────────────────────

def _resource_key(r: dict) -> str:
    return f"{r['kind']}:{r.get('path') or r.get('url') or r.get('stored')}"


def add_resources(qid: str, items: list[dict]) -> list[dict]:
    """Merge resources into a quest, deduped by target. Returns the stored records.

    Callers validate targets (vault paths exist, URLs are http(s)); this only
    normalizes, dedupes, and caps."""
    out = []
    with _lock:
        q = _read(qid)
        res = q.get("resources") or []
        seen = {_resource_key(r): r for r in res}
        for raw in items or []:
            kind = raw.get("kind")
            if kind not in RESOURCE_KINDS:
                continue
            rec = {
                "id": f"r_{uuid.uuid4().hex[:12]}", "kind": kind,
                "name": _line(raw.get("name"), 160),
                "path": str(raw.get("path") or "")[:500],
                "url": str(raw.get("url") or "")[:1000],
                "stored": str(raw.get("stored") or "")[:200],
                "mime": _line(raw.get("mime"), 100),
                "origin": raw.get("origin") if raw.get("origin") in (
                    "assignment", "user", "agent") else "user",
                "note": _line(raw.get("note"), 200),
                "added": time.time(),
            }
            key = _resource_key(rec)
            if key in seen:
                out.append(seen[key])
                continue
            if len(res) >= MAX_RESOURCES:
                break
            res.append(rec)
            seen[key] = rec
            out.append(rec)
        q["resources"] = res
        _write(q)
    return out


def store_file(qid: str, filename: str, data: bytes, mime: str = "",
               origin: str = "user") -> dict:
    """Persist one uploaded file under the quest and register it as a resource."""
    _read_check = load_quest(qid)  # 404 before writing anything
    del _read_check
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename or "") or "file"
    stored = f"{uuid.uuid4().hex[:8]}_{safe}"[:120]
    d = files_dir(qid)
    d.mkdir(parents=True, exist_ok=True)
    (d / stored).write_bytes(data)
    mime = mime or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return add_resources(qid, [{
        "kind": "file", "name": filename, "stored": stored, "mime": mime, "origin": origin,
    }])[0]


def file_path(qid: str, rid: str) -> tuple[Path, dict]:
    """Resolve a file resource to its on-disk path, traversal-safe."""
    if not isinstance(rid, str) or not _RID_RE.match(rid):
        raise QuestStoreError("Bad resource id.", 400)
    q = load_quest(qid)
    rec = next((r for r in q.get("resources") or []
                if r.get("id") == rid and r.get("kind") == "file"), None)
    if rec is None:
        raise QuestStoreError("No such file.", 404)
    base = files_dir(qid).resolve()
    p = (base / rec["stored"]).resolve()
    if base not in p.parents or not p.is_file():
        raise QuestStoreError("No such file.", 404)
    return p, rec


def remove_resource(qid: str, rid: str) -> bool:
    if not isinstance(rid, str) or not _RID_RE.match(rid):
        raise QuestStoreError("Bad resource id.", 400)
    with _lock:
        q = _read(qid)
        rec = next((r for r in q.get("resources") or [] if r.get("id") == rid), None)
        if rec is None:
            return False
        q["resources"] = [r for r in q["resources"] if r.get("id") != rid]
        _write(q)
    if rec.get("kind") == "file" and rec.get("stored"):
        base = files_dir(qid).resolve()
        p = (base / rec["stored"]).resolve()
        if base in p.parents:
            try:
                p.unlink()
            except OSError:
                pass
    return True


# ── Chat transcript ──────────────────────────────────────────────────────────

def append_chat(qid: str, message: dict) -> dict:
    """Append one transcript entry ({role, content, ...}); returns it."""
    role = message.get("role")
    if role not in ("user", "assistant", "err"):
        raise QuestStoreError("Bad chat role.", 400)
    entry = {
        "role": role, "content": str(message.get("content") or "")[:40_000],
        "ts": time.time(),
    }
    for key in ("model", "resources", "proposal", "attachments", "viz"):
        if message.get(key):
            entry[key] = message[key]
    with _lock:
        q = _read(qid)
        q["chat"] = ((q.get("chat") or []) + [entry])[-MAX_CHAT:]
        _write(q)
    return entry


def clear_chat(qid: str) -> None:
    with _lock:
        q = _read(qid)
        q["chat"] = []
        _write(q)
