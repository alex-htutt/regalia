"""Arc store — long learning goals for the Quests view.

A quest is one assignment: at most MAX_STAGES short stages, planned once. An
**arc** is a learning goal that runs over weeks or months ("understand
transformers", "AI robotics foundations"). It borrows LearnHarness's teaching
loop and keeps Quests' session loop for the actual work:

    probe     quick questions that find where the user's understanding stops
              (multiple choice + free recall, each with confidence and a
              think-out-loud box — the reasoning says more than the answer),
              with optional follow-up rounds that zoom in on that boundary
    plan      a concept map from that edge to the goal: one claim per concept,
              linked to the concepts it builds on; the user edits and accepts it
    quests    forged just in time — only the next few ready concepts become a
              quest (through the normal forge), so the plan can change with what
              actually happened instead of being guessed weeks ahead
    practice  spaced practice per concept: when a concept is due, the agent
              writes a *fresh* problem around it (new wording and setting each
              time, sometimes combining it with what it builds on), grades the
              attempt from the user's reasoning, and the grade sets the next gap.
              Each concept climbs a Bloom ladder (apply → analyze → evaluate →
              create), replayed from its graded history, so problems move from
              using an idea to comparing it, critiquing flawed work with it,
              and designing with it
    projects  a finished ``do`` concept is reviewed against its rubric: the
              learner marks each criterion, then the agent reviews the same
              evidence, and the grade (derived from the marks) counts toward
              strength. Each section ends in one *capstone*, a whole task built
              from many of its concepts

A long goal is split into **sections** in the goal's priority order (e.g. "the
math gap", then "RL in simulation"). Only the first is planned concept by
concept; later sections start as a few *outline* concepts and get their own
detailed plan when the learner reaches them (``apply_plan(section=…)``), with
everything learned so far in view — rolling-wave planning, for the same reason
quests are forged just in time. A concept is ``learn`` (a claim to understand)
or ``do`` (a hands-on project, which becomes a quest of do stages).

Concept status is derived, never stored twice: "known" is the probe's (or the
user's) call, "done" / "active" come from the linked quest's own status, and
"ready" means every premise is known or done. Archiving or deleting a linked
quest puts its concepts back in play. Each concept's *strength* is derived the
same way, from every graded attempt on it: the linked stage's recall checks,
its review cards, and its practice problems.

Probe answers, practice solutions and unrequested hints stay server-side until
the user has answered or asked (``view()`` strips them), the same rule as quest
recall prompts.

Layout: ``<data dir>/.quests/a_<id>.json``, beside the quests, so
``quests.revision()`` covers both for live sync. Model calls live in app.py;
this module is pure storage and rules.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
import uuid
from datetime import date
from pathlib import Path

import quests
from quests import QuestStoreError, _line

GOAL_MAX_CHARS = 8_000
MAX_ARCS = 60
MAX_PROBE = 24               # all rounds together
ROUND_MAX = 12               # one round
MIN_PROBE = 3
MAX_OPTIONS = 5
MAX_CONCEPTS = 80
MAX_SECTIONS = 8
QUEST_CONCEPTS = 3            # learn concepts per just-in-time quest…
QUEST_MINUTES = 60            # …or fewer, if they add up to more than this
SESSION_MIN = 25              # one sitting, for the pace estimate
PRACTICE_MAX = 4              # problems per practice run
MAX_SOURCES = 3               # course pages cited per practice problem
MAX_RUNS = 30                 # practice runs kept per arc
MAX_GAP = 60                  # longest maintenance gap, days
XP_PRACTICE = 25              # per practice attempt, right or wrong (as reviews)
PHASES = ("probe", "plan", "learn")
JOBS = ("probe", "plan", "quest", "practice", "grade", "review")
GRADES = ("got", "partly", "missed")
KINDS = ("learn", "do")
MINUTES = {"learn": (5, 25), "do": (15, 240)}   # a project may span several sittings
# Bloom levels practice climbs (remember/understand are the quests' recall
# checks). Each concept sits on a rung derived from its practice history, so
# higher-order problems arrive as soon as the level below holds, not after
# "mastery" (Agarwal 2019: fact quizzes alone don't lift higher-order tests).
LEVELS = ("apply", "analyze", "evaluate", "create")
PROBLEM_TYPES = {"apply": ("calculate", "predict", "derive", "debug"),
                 "analyze": ("compare", "which-applies", "connect"),
                 "evaluate": ("critique", "choose"),
                 "create": ("design", "pose")}
RUBRIC_MAX = 5                # checklist criteria per project
MARKS = ("met", "partly", "not")
XP_PROJECT = 25               # once per project review, like a practice attempt

_ID_RE = re.compile(r"^a_[0-9a-f]{32}$")
_PID_RE = re.compile(r"^p_[0-9a-f]{8}$")
_RID_RE = re.compile(r"^r_[0-9a-f]{8}$")
_XID_RE = re.compile(r"^x_[0-9a-f]{8}$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


# ── Persistence ──────────────────────────────────────────────────────────────

def _dir() -> Path:
    return quests.QUESTS_DIR        # read at call time: tests repoint it


def _check_id(aid) -> str:
    if not isinstance(aid, str) or not _ID_RE.match(aid):
        raise QuestStoreError(f"Invalid arc id '{aid}'.", 400)
    return aid


def _path(aid: str) -> Path:
    return _dir() / f"{_check_id(aid)}.json"


def _read(aid: str) -> dict:
    p = _path(aid)
    if not p.is_file():
        raise QuestStoreError("No such arc.", 404)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise QuestStoreError(f"Couldn't read that arc: {e}")
    if not isinstance(data, dict):
        raise QuestStoreError("That arc file is malformed.")
    return _upgrade(data)


def _upgrade(a: dict) -> dict:
    """Fill fields added after an arc was created (sections, practice, xp)."""
    a.setdefault("sections", [])
    a.setdefault("practice_runs", [])
    a.setdefault("xp", 0)
    for p in a.get("probe") or []:
        p.setdefault("round", 1)
        p.setdefault("area", "")
    for c in a.get("concepts") or []:
        c.setdefault("kind", "learn")
        c.setdefault("section", "")
        c.setdefault("outline", False)
        c.setdefault("practice", {"step": 0, "due": "", "history": []})
        c.setdefault("capstone", False)
        c.setdefault("rubric", [])
        c.setdefault("project", None)
    return a


def _write(a: dict) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    a["updated"] = time.time()
    fd, tmp = tempfile.mkstemp(dir=str(_dir()), prefix=".arc-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(a, stream, indent=1, ensure_ascii=False)
        os.replace(tmp, _path(a["id"]))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _all_ids() -> list[str]:
    d = _dir()
    if not d.is_dir():
        return []
    return [p.stem for p in d.glob("a_*.json") if _ID_RE.match(p.stem)]


def _linked(a: dict) -> dict:
    """qid → the full quest (None when deleted), for the arc's linked quests.
    Callers hold quests._lock or accept a racy-but-atomic read."""
    out = {}
    for qid in a.get("quests") or []:
        try:
            out[qid] = quests._read(qid)
        except QuestStoreError:
            out[qid] = None
    return out


def _states(linked: dict) -> dict:
    return {qid: (q.get("status") or "active") if q else "" for qid, q in linked.items()}


def _quest_states(a: dict) -> dict:
    """qid → status for the arc's linked quests ('' when deleted)."""
    return _states(_linked(a))


# ── Cleaning ─────────────────────────────────────────────────────────────────

def _slug(raw, taken: set) -> str:
    base = _SLUG_RE.sub("-", str(raw or "").lower()).strip("-")[:40] or "concept"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    taken.add(slug)
    return slug


def _norm(raw) -> str:
    return _SLUG_RE.sub("-", str(raw or "").lower()).strip("-")[:40]


def _clean_probe_item(raw, rnd: int = 1) -> dict | None:
    if not isinstance(raw, dict):
        return None
    q = _line(raw.get("q") or raw.get("question"), 500)
    if not q:
        return None
    try:
        level = max(1, min(int(raw.get("level") or 1), 3))
    except (TypeError, ValueError):
        level = 1
    item = {"id": f"p_{uuid.uuid4().hex[:8]}", "concept": _line(raw.get("concept"), 120),
            "area": _line(raw.get("area"), 80), "round": rnd,
            "level": level, "q": q, "why": str(raw.get("why") or "").strip()[:800],
            "response": "", "thinking": "", "confidence": None, "dont_know": False,
            "correct": None, "grade": "", "answered_at": None}
    options = [_line(o, 240) for o in raw.get("options") or [] if isinstance(o, str) and o.strip()]
    if raw.get("kind") == "choice" or (options and raw.get("kind") != "recall"):
        if not 2 <= len(options) <= MAX_OPTIONS:
            return None
        ans = raw.get("answer")
        if isinstance(ans, str) and not ans.strip().lstrip("-").isdigit():
            ans = next((i for i, o in enumerate(options) if o.lower() == _line(ans, 240).lower()), None)
        try:
            ans = int(ans)
        except (TypeError, ValueError):
            return None
        if not 0 <= ans < len(options):
            return None
        item.update(kind="choice", options=options, answer=ans)
    else:
        answer = str(raw.get("answer") or "").strip()[:1200]
        if not answer:
            return None   # a recall probe with no model answer can't be checked
        item.update(kind="recall", options=[], answer=answer)
    return item


def _clean_sections(raw_list) -> list[dict]:
    taken: set = set()
    out = []
    for raw in raw_list or []:
        if not isinstance(raw, dict) or len(out) >= MAX_SECTIONS:
            continue
        title = _line(raw.get("title"), 80)
        if title:
            out.append({"id": _slug(raw.get("id") or title, taken), "title": title,
                        "why": _line(raw.get("why"), 240)})
    return out


def _concept_minutes(raw, kind: str) -> int:
    lo, hi = MINUTES[kind]
    try:
        return max(lo, min(int(raw), hi))
    except (TypeError, ValueError):
        return 10 if kind == "learn" else 60


def _clean_rubric(raw) -> list[str]:
    """A project's checklist: short, observable criteria (one per line or list item)."""
    items = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, list) else []
    out = []
    for r in items:
        line = _line(str(r).strip().lstrip("-*• ").strip(), 200) if isinstance(r, (str, int, float)) else ""
        if line and line not in out:
            out.append(line)
    return out[:RUBRIC_MAX]


def _new_concept(cid, title, claim, premises, kind="learn", known=False, minutes=None,
                 section="", outline=False, capstone=False, rubric=None) -> dict:
    return {"id": cid, "title": title, "claim": claim or title, "premises": premises,
            "known": bool(known) and kind == "learn", "kind": kind, "section": section,
            "outline": bool(outline), "minutes": _concept_minutes(minutes, kind), "quest": "",
            # A capstone is a section's whole task: a project built from many of its concepts.
            "capstone": bool(capstone) and kind == "do",
            "rubric": _clean_rubric(rubric) if kind == "do" else [],
            "project": None,          # the learner's review of a finished project
            # concept-level spacing for practice runs
            "practice": {"step": 0, "due": "", "history": []}}


def _clean_concepts(raw_list, keep: list[dict], sections: list[dict] | None = None,
                    force_section: str = "") -> list[dict]:
    """Model concepts → stored ones. `keep` (concepts that must survive: ones a
    quest covers, or the other sections during a section plan) stay untouched;
    premises must name a known concept, and any edge that would close a cycle
    is dropped so the map stays a DAG. Each concept lands in a real section
    (`force_section` when planning one section, else its own or the first)."""
    sec_ids = [s["id"] for s in sections or []]
    taken = {c["id"] for c in keep}
    out = list(keep)
    alias = {c["id"]: c["id"] for c in keep}
    kept = set(alias)
    for raw in raw_list or []:
        if not isinstance(raw, dict) or len(out) >= MAX_CONCEPTS:
            continue
        title = _line(raw.get("title"), 120)
        claim = _line(raw.get("claim"), 400)
        if not title:
            continue
        rid = _norm(raw.get("id") or title)
        if rid in kept:
            continue   # a re-plan may not overwrite a concept it was told to keep
        cid = _slug(rid or title, taken)
        alias.setdefault(rid, cid)
        kind = raw.get("kind") if raw.get("kind") in KINDS else "learn"
        sec = force_section or _norm(raw.get("section"))
        if sec_ids and sec not in sec_ids:
            sec = sec_ids[0]
        out.append(_new_concept(
            cid, title, claim, [str(p) for p in raw.get("premises") or [] if isinstance(p, str)],
            kind=kind, known=raw.get("known"), minutes=raw.get("minutes"),
            section=sec if sec_ids else "", outline=raw.get("outline") and not force_section,
            capstone=raw.get("capstone") is True, rubric=raw.get("rubric")))
    # One capstone per section: the first one the plan names.
    capped: set = set()
    for c in out:
        if c.get("capstone"):
            if c.get("section", "") in capped:
                c["capstone"] = False
            capped.add(c.get("section", ""))
    ids = {c["id"] for c in out}
    for c in out:
        # Kept concepts go through this too: a re-plan may drop one of their
        # premises, and a dangling premise would read as "never ready".
        prem = []
        for p in c["premises"]:
            p = alias.get(_norm(p), p)
            if p in ids and p != c["id"] and p not in prem:
                prem.append(p)
        c["premises"] = prem
    _break_cycles(out)
    return out


def _break_cycles(concepts: list[dict]) -> None:
    by_id = {c["id"]: c for c in concepts}
    state: dict = {}

    def visit(c):
        state[c["id"]] = 1
        for p in list(c["premises"]):
            if state.get(p) == 1:
                c["premises"].remove(p)          # back edge: closes a cycle
            elif p not in state:
                visit(by_id[p])
        state[c["id"]] = 2

    for c in concepts:
        if c["id"] not in state:
            visit(c)


def _order(concepts: list[dict]) -> list[dict]:
    """Topological order (premises first), stable on the given order."""
    by_id = {c["id"]: c for c in concepts}
    seen, out = set(), []

    def visit(c):
        if c["id"] in seen:
            return
        seen.add(c["id"])
        for p in c["premises"]:
            if p in by_id:
                visit(by_id[p])
        out.append(c)

    for c in concepts:
        visit(c)
    return out


def _sec_rank(a: dict) -> dict:
    return {s["id"]: i for i, s in enumerate(a.get("sections") or [])}


def _ordered(a: dict) -> list[dict]:
    """Premises first, and earlier sections (the goal's priorities) first."""
    rank = _sec_rank(a)
    return _order(sorted(a.get("concepts") or [], key=lambda c: rank.get(c.get("section"), 0)))


def _depths(concepts: list[dict]) -> dict:
    """Depth within a concept's own section: cross-section premises are drawn
    as links in the detail view, not as layers."""
    sec = {c["id"]: c.get("section", "") for c in concepts}
    depth: dict = {}
    for c in _order(concepts):
        same = [p for p in c["premises"] if sec.get(p) == c.get("section", "")]
        depth[c["id"]] = 1 + max((depth.get(p, 0) for p in same), default=-1)
    return depth


# ── Derived views ────────────────────────────────────────────────────────────

def _statuses(a: dict, states: dict) -> dict:
    out: dict = {}
    for c in _order(a.get("concepts") or []):
        qs = states.get(c.get("quest") or "", "")
        if c.get("known"):
            out[c["id"]] = "known"
        elif qs == "complete":
            out[c["id"]] = "done"
        elif qs and qs != "archived":
            out[c["id"]] = "active"
        elif all(out.get(p) in ("known", "done") for p in c["premises"]):
            out[c["id"]] = "ready"
        else:
            out[c["id"]] = "locked"
    return out


def next_concepts(a: dict, states: dict | None = None) -> list[dict]:
    """The concepts the next quest should cover: ready ones, premises first and
    the earliest section first, up to QUEST_CONCEPTS or QUEST_MINUTES. A
    concept whose premise is in the same batch counts as ready too, so one
    quest can walk a short chain. A project (kind "do") is a quest on its own,
    a batch stays in one section, and outline concepts wait for their section
    to be planned in detail."""
    states = _quest_states(a) if states is None else states
    st = _statuses(a, states)
    picked, minutes, chosen = [], 0, set()
    for c in _ordered(a):
        if st[c["id"]] not in ("ready", "locked") or c.get("outline"):
            continue
        if not all(st.get(p) in ("known", "done") or p in chosen for p in c["premises"]):
            continue
        if picked and (c.get("kind") == "do" or picked[0].get("kind") == "do"
                       or c.get("section") != picked[0].get("section")
                       or len(picked) >= QUEST_CONCEPTS
                       or minutes + c["minutes"] > QUEST_MINUTES):
            break
        picked.append(c)
        chosen.add(c["id"])
        minutes += c["minutes"]
    return picked


def detail_needed(a: dict, states: dict) -> str:
    """The first section (in priority order) with an outline concept whose
    premises are met, once every detailed concept in the sections before it
    is known, done, or in a quest — the learner has reached it. (The route
    still plans any section on request; this is what the page offers.)"""
    st = _statuses(a, states)
    by_id = {c["id"]: c for c in a.get("concepts") or []}
    rank = _sec_rank(a)
    for c in _ordered(a):
        if not c.get("outline") or st[c["id"]] in ("known", "done", "active"):
            continue
        r = rank.get(c.get("section"), 0)
        if any(rank.get(x.get("section"), 0) < r and not x.get("outline")
               and st[x["id"]] not in ("known", "done", "active") for x in by_id.values()):
            continue
        if all(st.get(p) in ("known", "done") or
               (by_id.get(p, {}).get("outline") and by_id[p].get("section") == c.get("section"))
               for p in c["premises"]):
            return c.get("section") or ""
    return ""


def _stage_concepts(q: dict) -> dict:
    """stage index → concept id for a quest an arc forged. The forge names the
    concept per stage; an older plan without it maps learn stages in order
    when the counts match."""
    stages = q.get("stages") or []
    named = {i: s["concept"] for i, s in enumerate(stages) if s.get("concept")}
    if named:
        return named
    ids = q.get("concepts") or []
    learn = [i for i, s in enumerate(stages) if s.get("kind") == "learn"]
    if ids and len(learn) == len(ids):
        return dict(zip(learn, ids))
    if len(ids) == 1:
        return {i: ids[0] for i in range(len(stages))}
    return {}


def _evidence(a: dict, linked: dict) -> dict:
    """concept id → every grade on it: in-stage recall, review cards, practice."""
    out: dict = {c["id"]: [] for c in a.get("concepts") or []}
    for q in linked.values():
        if not q:
            continue
        smap = _stage_concepts(q)
        for i, s in enumerate(q.get("stages") or []):
            cid = smap.get(i)
            if cid in out:
                out[cid] += [k["grade"] for k in s.get("recall") or [] if k.get("grade")]
        for r in q.get("reviews") or []:
            cid = smap.get(r.get("stage"))
            if cid in out:
                out[cid] += [h["grade"] for h in r.get("history") or [] if h.get("grade")]
    for c in a.get("concepts") or []:
        out[c["id"]] += [h["grade"] for h in (c.get("practice") or {}).get("history") or []]
        if (c.get("project") or {}).get("grade"):
            out[c["id"]].append(c["project"]["grade"])
    return out


def _strength(grades: list) -> int | None:
    if not grades:
        return None
    return round(100 * sum(1 if g == "got" else 0.5 if g == "partly" else 0 for g in grades) / len(grades))


def _level_index(raw) -> int:
    return LEVELS.index(raw) if raw in LEVELS else 0


def _ladder(history: list) -> int:
    """The concept's practice rung (an index into LEVELS), replayed from its
    graded history: got climbs one level above the problem's, partly holds at
    it, missed drops one below it. Like the hint ladder, it keeps first-try
    success in the productive range instead of jumping straight to the top."""
    rung = 0
    for h in history or []:
        lvl = _level_index(h.get("level"))
        if h.get("grade") == "got":
            rung = max(rung, min(lvl + 1, len(LEVELS) - 1))
        elif h.get("grade") == "partly":
            rung = lvl
        elif h.get("grade") == "missed":
            rung = max(0, lvl - 1)
    return rung


def _reached(c: dict) -> str:
    """The highest level the learner has got right on this concept ('' = none).
    A graded project counts as create."""
    got = [_level_index(h.get("level")) for h in (c.get("practice") or {}).get("history") or []
           if h.get("grade") == "got"]
    if (c.get("project") or {}).get("grade") == "got":
        got.append(len(LEVELS) - 1)
    return LEVELS[max(got)] if got else ""


def target_level(c: dict) -> str:
    return LEVELS[_ladder((c.get("practice") or {}).get("history"))]


def _done_day(q: dict | None) -> date | None:
    if not q or q.get("status") != "complete":
        return None
    try:
        return date.fromtimestamp(q.get("updated") or time.time())
    except (OSError, OverflowError, ValueError):
        return None


def _practice_due(a: dict, linked: dict, status: dict) -> dict:
    """concept id → its next practice date ('' = not practiced yet). A concept
    becomes practicable the day after its quest completes; after that the
    stored schedule rules."""
    out = {}
    for c in a.get("concepts") or []:
        if status.get(c["id"]) != "done":
            continue
        due = (c.get("practice") or {}).get("due")
        if not due:
            day = _done_day(linked.get(c.get("quest") or ""))
            due = date.fromordinal(day.toordinal() + 1).isoformat() if day else quests._today().isoformat()
        out[c["id"]] = due
    return out


def practice_gap(step: int, due: str = "", today: date | None = None) -> int:
    """Spacing for practice: the review ladder (1 → 3 → 7), then maintenance
    gaps doubling to MAX_GAP, all capped like review gaps by the arc's date."""
    today = today or quests._today()
    if step < len(quests.BASE_GAPS):
        return quests.review_gap(step, due, today)
    gap = min(MAX_GAP, 7 * 2 ** (step - len(quests.BASE_GAPS) + 1))
    try:
        left = (date.fromisoformat(due) - today).days if due else 0
    except ValueError:
        left = 0
    if left >= 2:
        gap = max(1, min(gap, round(quests.DUE_GAP_SHARE * left), left - 1))
    return gap


def _pace(a: dict, st: dict, today: date) -> dict:
    left_min = sum(c.get("minutes", 10) for c in a.get("concepts") or []
                   if st.get(c["id"]) not in ("known", "done"))
    need = math.ceil(left_min / SESSION_MIN) if left_min else 0
    out = {"minutes_left": left_min, "sessions_needed": need, "sessions_available": None,
           "on_pace": None}
    if a.get("due"):
        try:
            days = (date.fromisoformat(a["due"]) - today).days
        except ValueError:
            days = -1
        if days >= 0:
            avail = math.floor(days / 7 * (a.get("pace") or 4))
            out.update(sessions_available=avail, on_pace=need <= avail)
    return out


def _view_problem(x: dict) -> dict:
    out = dict(x)
    graded = bool(x.get("grade"))
    if not graded:   # a source can be the original problem, solution and all
        out["solution"], out["points"], out["sources"] = "", [], []
    else:
        out["sources"] = x.get("sources") or []
    out["hints"] = (x.get("hints") or [])[:x.get("hints_shown", 0)]
    out["hints_left"] = max(0, len(x.get("hints") or []) - x.get("hints_shown", 0))
    return out


def view(a: dict, linked: dict | None = None) -> dict:
    """The arc as the page may see it: probe answers only once answered,
    practice solutions only once graded, hints only once asked for."""
    a = _upgrade(a)
    linked = _linked(a) if linked is None else linked
    states = _states(linked)
    out = dict(a)
    out["probe"] = [dict(p) if p.get("answered_at") else {**p, "answer": None, "why": ""}
                    for p in a.get("probe") or []]
    st = _statuses(a, states)
    depth = _depths(a.get("concepts") or [])
    ev = _evidence(a, linked)
    due = _practice_due(a, linked, st)
    today = quests._today().isoformat()
    out["concepts"] = [{**c, "status": st[c["id"]], "depth": depth[c["id"]],
                        "strength": _strength(ev[c["id"]]), "graded": len(ev[c["id"]]),
                        "weak": len(ev[c["id"]]) >= 2 and (_strength(ev[c["id"]]) or 0) < 60,
                        "practice_due": due.get(c["id"], ""),
                        "level": target_level(c), "reached": _reached(c)}
                       for c in a.get("concepts") or []]
    out["sections"] = [{**s, "total": n, "done": d, "outline": o}
                       for s in a.get("sections") or []
                       for sc in ([c for c in a.get("concepts") or [] if c.get("section") == s["id"]],)
                       for n, d, o in ((len(sc), sum(1 for c in sc if st[c["id"]] in ("known", "done")),
                                        sum(1 for c in sc if c.get("outline"))),)]
    out["next"] = [c["id"] for c in next_concepts(a, states)] if a.get("phase") == "learn" else []
    out["detail_needed"] = detail_needed(a, states) if a.get("phase") == "learn" else ""
    live = [qid for qid, s in states.items() if s and s not in ("complete", "archived")]
    out["current_quest"] = live[-1] if live else ""
    out["quest_states"] = states
    out["pace"] = _pace(a, st, quests._today())
    concepts = a.get("concepts") or []
    out["complete"] = bool(concepts) and all(st[c["id"]] in ("known", "done") for c in concepts)
    out["practice_due"] = sum(1 for d in due.values() if d <= today)
    runs = a.get("practice_runs") or []
    out["practice_runs"] = [{**r, "problems": [_view_problem(x) for x in r.get("problems") or []]}
                            for r in runs[-5:]]
    return out


def _summary(a: dict) -> dict:
    a = _upgrade(a)
    linked = _linked(a)
    states = _states(linked)
    st = _statuses(a, states)
    concepts = a.get("concepts") or []
    done = sum(1 for c in concepts if st[c["id"]] in ("known", "done"))
    answered = sum(1 for p in a.get("probe") or [] if p.get("answered_at"))
    today = quests._today().isoformat()
    return {
        "id": a["id"], "title": a.get("title") or "Untitled arc", "course": a.get("course") or "",
        "due": a.get("due") or "", "status": a.get("status") or "active",
        "phase": a.get("phase") or "probe", "job": a.get("job"),
        "concepts": len(concepts), "done": done, "xp": a.get("xp") or 0,
        "probe": {"n": len(a.get("probe") or []), "answered": answered},
        "complete": bool(concepts) and done == len(concepts),
        "practice_due": sum(1 for d in _practice_due(a, linked, st).values() if d <= today),
        "created": a.get("created"), "updated": a.get("updated"),
    }


def list_arcs() -> list[dict]:
    with quests._lock:
        full = []
        for aid in _all_ids():
            try:
                full.append(_read(aid))
            except QuestStoreError:
                continue
        out = [_summary(a) for a in full]
    return sorted(out, key=lambda s: (s["status"] == "archived", -(s.get("updated") or 0)))


def load_arc(aid: str) -> dict:
    """The full record, answers included — server-side callers only."""
    with quests._lock:
        return _read(aid)


def load_view(aid: str) -> dict:
    with quests._lock:
        return view(_read(aid))


# ── Lifecycle ────────────────────────────────────────────────────────────────

def create_arc(goal: str, title: str = "", course: str = "", due: str = "", pace=4) -> dict:
    """A new arc waiting for its probe (job 'probe' — app.py starts the call)."""
    text = str(goal or "").strip()[:GOAL_MAX_CHARS]
    if not text:
        raise QuestStoreError("Say what you want to learn first.", 400)
    now = time.time()
    a = {
        "id": f"a_{uuid.uuid4().hex}", "title": _line(title, 120) or _line(text, 60),
        "goal": text, "course": _line(course, 40), "due": quests._clean_due(due),
        "pace": _clean_pace(pace), "status": "active", "phase": "probe",
        "job": {"kind": "probe", "error": "", "ts": now},
        "probe": [], "edge": "", "sections": [], "concepts": [], "quests": [], "note": "",
        "practice_runs": [], "xp": 0,
        "created": now, "updated": now,
    }
    with quests._lock:
        if len(_all_ids()) >= MAX_ARCS:
            raise QuestStoreError(f"Too many arcs ({MAX_ARCS}) — delete some first.", 400)
        _write(a)
    return a


def _clean_pace(raw) -> int:
    try:
        return max(1, min(int(raw), 14))
    except (TypeError, ValueError):
        return 4


def set_job(aid: str, kind: str, error: str = "") -> dict:
    """Mark a model job as running, or (with error) as failed."""
    if kind not in JOBS:
        raise QuestStoreError(f"Unknown job '{kind}'.", 400)
    with quests._lock:
        a = _read(aid)
        job = dict(a.get("job") or {})
        job.update(kind=kind, error=_line(error, 400), ts=time.time())
        a["job"] = job
        _write(a)
    return a


def claim_job(aid: str, kind: str, **extra) -> dict:
    """Start a job unless one is already running (409) — the double-click guard."""
    with quests._lock:
        a = _read(aid)
        job = a.get("job") or {}
        if job and not job.get("error"):
            raise QuestStoreError("Already working on this arc.", 409)
        a["job"] = {"kind": kind, "error": "", "ts": time.time(), **extra}
        _write(a)
    return a


def clear_job(aid: str) -> None:
    with quests._lock:
        a = _read(aid)
        a["job"] = None
        _write(a)


def apply_probe(aid: str, data: dict, append: bool = False) -> dict:
    """A model probe → the arc's questions. `append` adds a follow-up round."""
    if not isinstance(data, dict):
        raise QuestStoreError("The probe wasn't a JSON object.", 502)
    with quests._lock:
        a = _read(aid)
        have = a.get("probe") or [] if append else []
        rnd = max((p.get("round", 1) for p in have), default=0) + 1
        room = max(0, min(ROUND_MAX, MAX_PROBE - len(have)))
        items = [i for i in (_clean_probe_item(r, rnd) for r in (data.get("items") or [])[:room]) if i]
        if len(items) < (1 if append else MIN_PROBE):
            raise QuestStoreError("The probe had too few usable questions.", 502)
        items.sort(key=lambda i: i["level"])
        a["probe"] = have + items
        if not append and a.get("title") == _line(a.get("goal"), 60):
            a["title"] = _line(data.get("title"), 120) or a["title"]
        a["phase"] = "probe"
        a["job"] = None
        _write(a)
    return a


def apply_plan(aid: str, plan: dict, section: str = "") -> dict:
    """A model concept map → the arc's plan. Whole-map plans keep every concept
    a quest already covers; a `section` plan replaces only that section's
    unlinked concepts (its outline) and keeps the rest of the map."""
    if not isinstance(plan, dict):
        raise QuestStoreError("The plan wasn't a JSON object.", 502)
    with quests._lock:
        a = _read(aid)
        old = a.get("concepts") or []
        if section:
            if section not in {s["id"] for s in a.get("sections") or []}:
                raise QuestStoreError("No such section.", 404)
            keep = [c for c in old if c.get("section") != section or c.get("quest")]
            sections = a["sections"]
            concepts = _clean_concepts(plan.get("concepts"), keep, sections, force_section=section)
        else:
            keep = [c for c in old if c.get("quest")]
            sections = _clean_sections(plan.get("sections")) or a.get("sections") or []
            ids = {s["id"] for s in sections}
            for c in keep:   # a kept concept keeps its section, even one the new plan dropped
                if c.get("section") and c["section"] not in ids:
                    sections.append(next((s for s in a.get("sections") or [] if s["id"] == c["section"]),
                                         {"id": c["section"], "title": c["section"], "why": ""}))
                    ids.add(c["section"])
            concepts = _clean_concepts(plan.get("concepts"), keep, sections)
        if len(concepts) == len(keep):
            raise QuestStoreError("The plan had no usable concepts.", 502)
        # Practice history and schedules survive a re-plan for concepts that kept their id.
        prior = {c["id"]: c.get("practice") for c in old}
        for c in concepts:
            if c["id"] in prior and prior[c["id"]] and c not in keep:
                c["practice"] = prior[c["id"]]
        a["concepts"] = concepts
        a["sections"] = sections
        if not section:
            a["edge"] = str(plan.get("edge") or "").strip()[:1200] or a.get("edge", "")
        if a.get("phase") != "learn":
            a["phase"] = "plan"
        a["job"] = None
        _write(a)
    return a


def update_arc(aid: str, **fields) -> dict:
    with quests._lock:
        a = _read(aid)
        if "title" in fields:
            a["title"] = _line(fields["title"], 120) or a["title"]
        if "course" in fields:
            a["course"] = _line(fields["course"], 40)
        if "due" in fields:
            a["due"] = quests._clean_due(fields["due"])
        if "pace" in fields:
            a["pace"] = _clean_pace(fields["pace"])
        if "goal" in fields:
            goal = str(fields["goal"] or "").strip()[:GOAL_MAX_CHARS]
            if goal:
                a["goal"] = goal
        if "status" in fields:
            if fields["status"] not in ("active", "archived"):
                raise QuestStoreError(f"Unknown status '{fields['status']}'.", 400)
            a["status"] = fields["status"]
        _write(a)
    return a


def delete_arc(aid: str) -> bool:
    """Deletes the arc only; its quests stay on the board as ordinary quests."""
    with quests._lock:
        p = _path(aid)
        if not p.is_file():
            return False
        p.unlink()
    return True


# ── Player actions ───────────────────────────────────────────────────────────

def _probe_item(a: dict, pid) -> dict:
    if not isinstance(pid, str) or not _PID_RE.match(pid):
        raise QuestStoreError("Bad probe id.", 400)
    for p in a.get("probe") or []:
        if p["id"] == pid:
            return p
    raise QuestStoreError("No such probe question.", 404)


def _concept(a: dict, cid) -> dict:
    for c in a.get("concepts") or []:
        if c["id"] == cid:
            return c
    raise QuestStoreError("No such concept.", 404)


def _run(a: dict, rid) -> dict:
    if not isinstance(rid, str) or not _RID_RE.match(rid):
        raise QuestStoreError("Bad practice run id.", 400)
    for r in a.get("practice_runs") or []:
        if r["id"] == rid:
            return r
    raise QuestStoreError("No such practice run.", 404)


def _problem(r: dict, xid) -> dict:
    if not isinstance(xid, str) or not _XID_RE.match(xid):
        raise QuestStoreError("Bad problem id.", 400)
    for x in r.get("problems") or []:
        if x["id"] == xid:
            return x
    raise QuestStoreError("No such problem.", 404)


def _confidence(raw):
    try:
        return None if raw is None or raw == "" else max(0, min(int(raw), 100))
    except (TypeError, ValueError):
        return None


def act(aid: str, action: str, **kw) -> dict:
    """answer / grade (probe) · accept · edit / remove / add (concepts) ·
    practice_hint / practice_answer / practice_grade (practice runs).
    Returns {"arc": view, ...extra}."""
    extra: dict = {}
    with quests._lock:
        a = _read(aid)
        if action == "answer":
            if a.get("phase") != "probe":
                raise QuestStoreError("The probe is over for this arc.", 409)
            p = _probe_item(a, kw.get("probe"))
            if p.get("answered_at"):
                raise QuestStoreError("Already answered.", 409)
            p["thinking"] = str(kw.get("thinking") or "").strip()[:2000]
            p["confidence"] = _confidence(kw.get("confidence"))
            if kw.get("dont_know"):
                p.update(dont_know=True, response="", correct=False, grade="missed")
            elif p["kind"] == "choice":
                try:
                    choice = int(kw.get("choice"))
                except (TypeError, ValueError):
                    raise QuestStoreError("Pick an option (or say you don't know).", 400)
                if not 0 <= choice < len(p["options"]):
                    raise QuestStoreError("No such option.", 400)
                p.update(response=str(choice), correct=choice == p["answer"])
                p["grade"] = "got" if p["correct"] else "missed"
            else:
                text = str(kw.get("text") or "").strip()[:2000]
                if not text:
                    raise QuestStoreError("Write an answer (or say you don't know).", 400)
                p["response"] = text       # graded by the user once the answer shows
            p["answered_at"] = time.time()
            extra["probe"] = dict(p)
        elif action == "grade":
            p = _probe_item(a, kw.get("probe"))
            if p["kind"] != "recall" or not p.get("answered_at") or p.get("dont_know"):
                raise QuestStoreError("Only an answered recall question takes a grade.", 409)
            if kw.get("grade") not in GRADES:
                raise QuestStoreError("Grade is got, partly, or missed.", 400)
            p["grade"] = kw["grade"]
            p["correct"] = kw["grade"] == "got"
        elif action == "accept":
            if a.get("phase") != "plan" or not a.get("concepts"):
                raise QuestStoreError("There's no draft plan to accept.", 409)
            a["phase"] = "learn"
        elif action == "edit":
            c = _concept(a, kw.get("concept"))
            if "title" in kw:
                c["title"] = _line(kw["title"], 120) or c["title"]
            if "claim" in kw:
                c["claim"] = _line(kw["claim"], 400) or c["claim"]
            if "kind" in kw and kw["kind"] in KINDS and not c.get("quest"):
                c["kind"] = kw["kind"]
                c["minutes"] = _concept_minutes(c.get("minutes"), c["kind"])
                if c["kind"] == "do":
                    c["known"] = False
            if "known" in kw and c.get("kind") == "learn":
                c["known"] = bool(kw["known"])
            if c.get("kind") == "do":
                if "rubric" in kw:
                    c["rubric"] = _clean_rubric(kw["rubric"])
                if "capstone" in kw:
                    c["capstone"] = bool(kw["capstone"])
                    if c["capstone"]:   # one per section
                        for x in a.get("concepts") or []:
                            if x is not c and x.get("section") == c.get("section"):
                                x["capstone"] = False
            else:
                c["rubric"], c["capstone"] = [], False
        elif action == "remove":
            c = _concept(a, kw.get("concept"))
            if c.get("quest") and _quest_states(a).get(c["quest"]) not in ("", "archived"):
                raise QuestStoreError("A quest covers this concept; archive the quest first.", 409)
            a["concepts"] = [x for x in a["concepts"] if x["id"] != c["id"]]
            for x in a["concepts"]:
                # Keep the chain: whatever built on the removed concept now
                # builds on its premises instead.
                if c["id"] in x["premises"]:
                    x["premises"] = [p for p in x["premises"] if p != c["id"]] + \
                                    [p for p in c["premises"] if p not in x["premises"]]
        elif action == "add":
            if len(a.get("concepts") or []) >= MAX_CONCEPTS:
                raise QuestStoreError(f"An arc holds at most {MAX_CONCEPTS} concepts.", 400)
            title = _line(kw.get("title"), 120)
            if not title:
                raise QuestStoreError("Name the concept.", 400)
            by_id = {c["id"]: c for c in a.get("concepts") or []}
            prem = [p for p in kw.get("premises") or [] if p in by_id]
            kind = kw.get("kind") if kw.get("kind") in KINDS else "learn"
            section = by_id[prem[0]].get("section", "") if prem else \
                (a["sections"][0]["id"] if a.get("sections") else "")
            a["concepts"] = (a.get("concepts") or []) + [_new_concept(
                _slug(title, set(by_id)), title, _line(kw.get("claim"), 400), prem,
                kind=kind, section=section, minutes=kw.get("minutes"), rubric=kw.get("rubric"))]
        elif action == "practice_hint":
            x = _problem(_run(a, kw.get("run")), kw.get("problem"))
            if x.get("grade"):
                raise QuestStoreError("That problem is already graded.", 409)
            if x.get("hints_shown", 0) >= len(x.get("hints") or []):
                raise QuestStoreError("No more hints for this one.", 409)
            x["hints_shown"] = x.get("hints_shown", 0) + 1
        elif action == "practice_answer":
            r = _run(a, kw.get("run"))
            x = _problem(r, kw.get("problem"))
            if x.get("attempted_at"):
                raise QuestStoreError("Already answered.", 409)
            text = str(kw.get("text") or "").strip()[:4000]
            if not text and not kw.get("blank"):
                raise QuestStoreError("Write your attempt (or say you're stuck).", 400)
            x.update(attempt=text, thinking=str(kw.get("thinking") or "").strip()[:3000],
                     confidence=_confidence(kw.get("confidence")), attempted_at=time.time(),
                     blank=bool(kw.get("blank")) and not text)
            if x["blank"]:
                _grade_problem(a, r, x, "missed", "", "none")
            else:
                extra["award"] = _practice_xp(a, x)
            extra["needs_grade"] = not x["blank"]
        elif action == "practice_grade":
            # The self-grade fallback when the agent's grading failed, or the
            # user's correction of it (the schedule follows the last grade).
            r = _run(a, kw.get("run"))
            x = _problem(r, kw.get("problem"))
            if not x.get("attempted_at"):
                raise QuestStoreError("Answer it first.", 409)
            if kw.get("grade") not in GRADES:
                raise QuestStoreError("Grade is got, partly, or missed.", 400)
            _grade_problem(a, r, x, kw["grade"], x.get("feedback") or "", "self")
        elif action == "project_submit":
            # A finished project, reviewed against its rubric: the learner marks
            # each criterion first (self-assessment), then the agent reviews the
            # same evidence. Resubmitting after a revision replaces the review.
            c = _concept(a, kw.get("concept"))
            if c.get("kind") != "do":
                raise QuestStoreError("Only a project takes a review.", 409)
            if _statuses(a, _quest_states(a)).get(c["id"]) != "done":
                raise QuestStoreError("Finish the project's quest first.", 409)
            evidence = str(kw.get("evidence") or "").strip()[:4000]
            if len(evidence) < 10:
                raise QuestStoreError("Describe what you built and what showed it worked.", 400)
            rubric = c.get("rubric") or [_line(c.get("claim"), 200)]
            c["rubric"] = rubric
            marks = kw.get("marks") if isinstance(kw.get("marks"), list) else []
            marks = [m if m in MARKS else "" for m in marks[:len(rubric)]]
            marks += [""] * (len(rubric) - len(marks))
            if not all(marks):
                raise QuestStoreError("Mark every criterion first: met, partly, or not.", 400)
            prior = c.get("project") or {}
            c["project"] = {"evidence": evidence, "marks": marks,
                            "reflection": str(kw.get("reflection") or "").strip()[:2000],
                            "submitted_at": time.time(), "grade": "", "criteria": [], "feedback": "",
                            "graded_by": "", "self_grade": _marks_grade(marks),
                            "xp": bool(prior.get("xp")), "revision": (prior.get("revision") or 0) + 1}
            if not c["project"]["xp"]:
                c["project"]["xp"] = True
                a["xp"] = (a.get("xp") or 0) + XP_PROJECT
                extra["award"] = {"kind": "project", "xp": XP_PROJECT}
        elif action == "project_grade":
            # The self-grade fallback when the review failed, or a correction.
            c = _concept(a, kw.get("concept"))
            pr = c.get("project") or {}
            if not pr.get("submitted_at"):
                raise QuestStoreError("Submit the project first.", 409)
            if kw.get("grade") not in GRADES:
                raise QuestStoreError("Grade is got, partly, or missed.", 400)
            pr.update(grade=kw["grade"], graded_by="self", graded_at=time.time())
        else:
            raise QuestStoreError(f"Unknown action '{action}'.", 400)
        _write(a)
        return {"arc": view(a), **extra}


def _marks_grade(marks: list) -> str:
    """Rubric marks → a grade: every criterion met is got, at least half the
    credit is partly, less is missed (met 1, partly 0.5)."""
    if not marks:
        return ""
    score = sum(1 if m == "met" else 0.5 if m == "partly" else 0 for m in marks) / len(marks)
    return "got" if score == 1 else "partly" if score >= 0.5 else "missed"


def apply_project(aid: str, cid: str, verdict: dict) -> dict:
    """The agent's review of a submitted project → per-criterion marks, a grade
    derived from them (not taken from the model), and feedback."""
    rows = verdict.get("criteria") if isinstance(verdict, dict) else None
    if not isinstance(rows, list) or not rows:
        raise QuestStoreError("The review had no per-criterion marks.", 502)
    with quests._lock:
        a = _read(aid)
        c = _concept(a, cid)
        pr = c.get("project") or {}
        if not pr.get("submitted_at"):
            raise QuestStoreError("Submit the project first.", 409)
        crit = []
        for i, _ in enumerate(c.get("rubric") or []):
            row = rows[i] if i < len(rows) and isinstance(rows[i], dict) else {}
            mark = row.get("mark") if row.get("mark") in MARKS else "not"
            crit.append({"mark": mark, "note": _line(row.get("note"), 400)})
        pr.update(criteria=crit, grade=_marks_grade([r["mark"] for r in crit]),
                  feedback=str(verdict.get("feedback") or "").strip()[:2000],
                  graded_by="agent", graded_at=time.time())
        c["project"] = pr
        a["job"] = None
        _write(a)
    return a


def project_brief(a: dict, c: dict) -> str:
    """What the project reviewer sees: the project, its rubric, the learner's
    evidence and self-marks, and the proofs logged on its quest's stages."""
    by_id = {x["id"]: x for x in a.get("concepts") or []}
    pr = c.get("project") or {}
    rubric = c.get("rubric") or []
    lines = [f"Project: {c['title']} — {c['claim']}"]
    built = [by_id[p] for p in c.get("premises") or [] if p in by_id]
    if built:
        lines.append("It applies: " + "; ".join(f"{p['title']} — {p['claim']}" for p in built))
    if c.get("capstone"):
        lines.append("It is the section's capstone: a whole task that should pull the section's ideas together.")
    lines.append("Rubric (with the learner's own mark for each):\n" + "\n".join(
        f"{i + 1}. {r} — learner says: {(pr.get('marks') or [''] * len(rubric))[i] or '?'}"
        for i, r in enumerate(rubric)))
    lines.append("Learner's evidence:\n" + (pr.get("evidence") or "(none)"))
    if pr.get("reflection"):
        lines.append("Learner's reflection (what they'd change):\n" + pr["reflection"])
    try:
        q = quests._read(c["quest"]) if c.get("quest") else None
    except QuestStoreError:
        q = None
    proofs = [f"- {s.get('title')}: {s.get('proof')}" for s in (q or {}).get("stages") or [] if s.get("proof")]
    if proofs:
        lines.append("Proofs logged when its quest's stages were finished:\n" + "\n".join(proofs))
    return "\n\n".join(lines)


def _practice_xp(a: dict, x: dict) -> dict | None:
    if x.get("xp"):
        return None
    x["xp"] = True
    a["xp"] = (a.get("xp") or 0) + XP_PRACTICE
    return {"kind": "practice", "xp": XP_PRACTICE}


def _grade_problem(a: dict, r: dict, x: dict, grade: str, feedback: str, by: str) -> None:
    """Record a grade and move each targeted concept's practice schedule: got
    steps the gap up; partly or missed comes back tomorrow at the same step."""
    today = quests._today()
    by_id = {c["id"]: c for c in a.get("concepts") or []}
    if not x.get("grade"):
        # Remember each concept's step before this problem, so a correction
        # (agent grade → self grade) replaces the grade instead of stacking.
        x["steps_before"] = {cid: (by_id[cid].get("practice") or {}).get("step", 0)
                             for cid in x.get("concepts") or [] if cid in by_id}
    x.update(grade=grade, feedback=str(feedback or "").strip()[:2000], graded_by=by,
             graded_at=time.time())
    for cid in x.get("concepts") or []:
        c = by_id.get(cid)
        if not c:
            continue
        pr = c.setdefault("practice", {"step": 0, "due": "", "history": []})
        pr["history"] = [h for h in pr.get("history") or [] if h.get("problem") != x["id"]]
        pr["step"] = (x.get("steps_before") or {}).get(cid, pr.get("step", 0))
        pr["history"] = (pr["history"] + [{"ts": time.time(), "grade": grade, "problem": x["id"],
                                           "level": x.get("level") or "apply"}])[-40:]
        if grade == "got":
            pr["step"] = pr.get("step", 0) + 1
            gap = practice_gap(pr["step"] - 1, a.get("due") or "", today)
        else:
            gap = 1
        pr["due"] = date.fromordinal(today.toordinal() + gap).isoformat()
    if all(p.get("grade") for p in r.get("problems") or []):
        r["status"] = "done"


def start_next(aid: str) -> tuple[dict, list[dict]]:
    """Claim the 'quest' job and pick the next concepts (409 if a quest from
    this arc is still open, or nothing is ready)."""
    with quests._lock:
        a = _read(aid)
        if a.get("phase") != "learn":
            raise QuestStoreError("Accept the plan first.", 409)
        job = a.get("job") or {}
        if job and not job.get("error"):
            raise QuestStoreError("Already working on this arc.", 409)
        states = _quest_states(a)
        live = [q for q, s in states.items() if s and s not in ("complete", "archived")]
        if live:
            raise QuestStoreError("Finish (or archive) this arc's open quest first.", 409)
        picked = next_concepts(a, states)
        if not picked:
            sec = detail_needed(a, states)
            if sec:
                title = next((s["title"] for s in a["sections"] if s["id"] == sec), sec)
                raise QuestStoreError(f"Plan “{title}” in detail first.", 409)
            raise QuestStoreError("Nothing is ready to learn: every concept is known, done, "
                                  "or waiting on another.", 409)
        a["job"] = {"kind": "quest", "error": "", "ts": time.time()}
        _write(a)
    return a, picked


def link_quest(aid: str, qid: str, concept_ids: list[str]) -> dict:
    with quests._lock:
        a = _read(aid)
        for c in a.get("concepts") or []:
            if c["id"] in concept_ids:
                c["quest"] = qid
        a["quests"] = [x for x in a.get("quests") or [] if x != qid] + [qid]
        a["job"] = None
        _write(a)
    return a


def start_practice(aid: str, ahead: bool = False) -> tuple[dict, list[dict]]:
    """Claim the 'practice' job and pick what to practice: concepts due today,
    interleaved across sections (round-robin), weakest first within a section.
    `ahead` practices the least recently practiced done concepts when none are due."""
    with quests._lock:
        a = _read(aid)
        job = a.get("job") or {}
        if job and not job.get("error"):
            raise QuestStoreError("Already working on this arc.", 409)
        if any(r.get("status") == "open" for r in a.get("practice_runs") or []):
            raise QuestStoreError("Finish the open practice run first.", 409)
        linked = _linked(a)
        st = _statuses(a, _states(linked))
        due = _practice_due(a, linked, st)
        today = quests._today().isoformat()
        ev = _evidence(a, linked)
        pool = [c for c in a.get("concepts") or [] if c["id"] in due and (ahead or due[c["id"]] <= today)]
        if not pool:
            raise QuestStoreError("Nothing is due for practice yet." if due else
                                  "Finish a quest first: practice draws on concepts you've learned.", 409)
        pool.sort(key=lambda c: (due[c["id"]], _strength(ev[c["id"]]) or 0))
        lanes: dict = {}
        for c in pool:
            lanes.setdefault(c.get("section") or "", []).append(c)
        picked = []
        while len(picked) < PRACTICE_MAX and any(lanes.values()):
            for lane in list(lanes.values()):
                if lane and len(picked) < PRACTICE_MAX:
                    picked.append(lane.pop(0))
        a["job"] = {"kind": "practice", "error": "", "ts": time.time(), "ahead": bool(ahead)}
        _write(a)
    return a, picked


_URL_RE = re.compile(r"https?://[^\s<>\"'`\])]+")


def _url_key(url) -> str:
    """A URL compared loosely: no scheme, fragment, trailing slash or punctuation."""
    u = str(url or "").strip().rstrip(".,;:!?").split("#", 1)[0].rstrip("/")
    return re.sub(r"^https?://(www\.)?", "", u, flags=re.I).lower()


def seen_urls(texts) -> set:
    """Every URL in the research tools' inputs and outputs, as `_url_key`s."""
    return {_url_key(m) for t in texts for m in _URL_RE.findall(str(t or ""))}


def _clean_sources(raw, seen: set) -> list[dict]:
    """A problem's sources, kept only if the research actually turned the URL
    up, so a citation can't be invented. Without research, `seen` is empty."""
    out = []
    for s in raw if isinstance(raw, list) else []:
        url = s.get("url") if isinstance(s, dict) else s
        url = str(url or "").strip()
        if not re.match(r"^https?://", url, re.I) or _url_key(url) not in seen:
            continue
        if any(_url_key(o["url"]) == _url_key(url) for o in out):
            continue
        title = _line(s.get("title") if isinstance(s, dict) else "", 160) or url
        out.append({"url": url[:500], "title": title})
    return out[:MAX_SOURCES]


def apply_practice(aid: str, data: dict, concept_ids: list[str], seen: set | None = None) -> dict:
    """A model problem set → an open practice run. Each problem must target at
    least one picked concept and carry a solution (kept server-side). `seen` is
    the URLs the research turned up; a problem's sources must be among them."""
    if not isinstance(data, dict):
        raise QuestStoreError("The problems weren't a JSON object.", 502)
    with quests._lock:
        a = _read(aid)
        by_id = {c["id"]: c for c in a.get("concepts") or []}
        known = set(by_id)
        wanted = set(concept_ids)
        problems = []
        for raw in (data.get("problems") or [])[:PRACTICE_MAX + 2]:
            if not isinstance(raw, dict):
                continue
            q = str(raw.get("q") or raw.get("problem") or "").strip()[:3000]
            sol = str(raw.get("solution") or "").strip()[:4000]
            targets = [_norm(c) for c in raw.get("concepts") or [] if isinstance(c, str)]
            targets = [c for c in dict.fromkeys(targets) if c in known]
            if not q or not sol or not wanted & set(targets):
                continue
            # The level the writer says it wrote at, else the rung the brief asked for.
            first = next(t for t in targets if t in wanted)
            level = _norm(raw.get("level"))
            level = level if level in LEVELS else target_level(by_id[first])
            ptype = _norm(raw.get("type"))
            problems.append({
                "id": f"x_{uuid.uuid4().hex[:8]}", "concepts": targets, "q": q, "solution": sol,
                "level": level, "type": ptype if ptype in PROBLEM_TYPES[level] else "",
                "points": [_line(p, 300) for p in raw.get("points") or [] if isinstance(p, str) and p.strip()][:6],
                "hints": [_line(h, 400) for h in raw.get("hints") or [] if isinstance(h, str) and h.strip()][:3],
                "sources": _clean_sources(raw.get("sources"), seen or set()),
                "hints_shown": 0, "attempt": "", "thinking": "", "confidence": None,
                "attempted_at": None, "blank": False, "grade": "", "feedback": "", "graded_by": "",
                "xp": False})
        if not problems:
            raise QuestStoreError("The model wrote no usable problems.", 502)
        a["practice_runs"] = ((a.get("practice_runs") or []) + [{
            "id": f"r_{uuid.uuid4().hex[:8]}", "created": time.time(), "status": "open",
            "concepts": list(concept_ids), "problems": problems}])[-MAX_RUNS:]
        a["job"] = None
        _write(a)
    return a


def apply_grade(aid: str, rid: str, xid: str, verdict: dict) -> dict:
    """The agent's judgment of one attempt → the problem's grade + feedback."""
    grade = verdict.get("grade") if isinstance(verdict, dict) else None
    if grade not in GRADES:
        raise QuestStoreError("The grader didn't return got, partly, or missed.", 502)
    with quests._lock:
        a = _read(aid)
        r = _run(a, rid)
        x = _problem(r, xid)
        _grade_problem(a, r, x, grade, verdict.get("feedback") or "", "agent")
        a["job"] = None
        _write(a)
    return a


def practice_problem(a: dict, rid: str, xid: str) -> dict:
    return _problem(_run(a, rid), xid)


# ── Prompt material (app.py sends these to the model) ────────────────────────

def probe_report(a: dict) -> str:
    """The probe as the planner sees it: answers, confidence, and thinking."""
    lines = []
    for i, p in enumerate(a.get("probe") or [], 1):
        tag = ", ".join(x for x in (p.get("area"), p["concept"], f"level {p['level']}",
                                    f"round {p.get('round', 1)}") if x)
        if not p.get("answered_at"):
            lines.append(f"{i}. [{tag}] {p['q']}\n   (not answered)")
            continue
        if p.get("dont_know"):
            said = "said they don't know"
        elif p["kind"] == "choice":
            said = f"chose \"{p['options'][int(p['response'])]}\" " + \
                   ("(correct)" if p["correct"] else f"(wrong; right: \"{p['options'][p['answer']]}\")")
        else:
            said = f"wrote \"{p['response']}\" (self-graded {p.get('grade') or 'ungraded'}; " \
                   f"model answer: \"{p['answer']}\")"
        conf = "" if p.get("confidence") is None else f", confidence {p['confidence']}%"
        think = f"\n   thinking: \"{p['thinking']}\"" if p.get("thinking") else ""
        lines.append(f"{i}. [{tag}] {p['q']}\n   {said}{conf}{think}")
    return "\n".join(lines)


def concept_lines(a: dict, states: dict | None = None, only_section: str = "") -> str:
    """The map as text: id, status, kind, section, strength, claim, premises."""
    linked = _linked(a)
    states = _states(linked) if states is None else states
    st = _statuses(a, states)
    ev = _evidence(a, linked)
    titles = {s["id"]: s["title"] for s in a.get("sections") or []}
    out = []
    for c in _ordered(a):
        if only_section and c.get("section") != only_section:
            continue
        flags = [st[c["id"]]] + (["project"] if c.get("kind") == "do" else []) + \
                (["capstone"] if c.get("capstone") else []) + \
                (["outline"] if c.get("outline") else [])
        s = _strength(ev[c["id"]])
        if s is not None:
            flags.append(f"strength {s}% over {len(ev[c['id']])} graded")
        if _reached(c):
            flags.append(f"reached {_reached(c)}")
        sec = f" ({titles.get(c.get('section'), c.get('section'))})" if c.get("section") else ""
        out.append(f"- {c['id']} [{', '.join(flags)}]{sec}: {c['title']} — {c['claim']}"
                   + (f" (builds on {', '.join(c['premises'])})" if c["premises"] else ""))
    return "\n".join(out)


def section_lines(a: dict) -> str:
    return "\n".join(f"- {s['id']}: {s['title']}" + (f" — {s['why']}" if s.get("why") else "")
                     for s in a.get("sections") or [])


def quest_brief(a: dict, picked: list[dict]) -> str:
    """The 'assignment' text the normal forge turns into the next quest."""
    by_id = {c["id"]: c for c in a.get("concepts") or []}
    linked = _linked(a)
    st = _statuses(a, _states(linked))
    ev = _evidence(a, linked)
    known = [c["title"] for c in a.get("concepts") or [] if st[c["id"]] in ("known", "done")]
    weak = [c["title"] for c in a.get("concepts") or []
            if st[c["id"]] == "done" and len(ev[c["id"]]) >= 2 and (_strength(ev[c["id"]]) or 0) < 60]
    section = next((s for s in a.get("sections") or [] if s["id"] == picked[0].get("section")), None)
    parts = [f"Learning goal (a long arc, taught a few concepts at a time): {a.get('goal')}"]
    if section:
        parts.append(f"Current section: {section['title']}" + (f" — {section['why']}" if section.get("why") else ""))
    project = picked[0].get("kind") == "do"
    if project:
        c = picked[0]
        built = ", ".join(by_id[p]["title"] for p in c["premises"] if p in by_id)
        parts.append(f"This quest is a hands-on PROJECT (concept id {c['id']}): {c['title']}: {c['claim']}"
                     + (f" (applies: {built})" if built else "")
                     + f". Budget about {c['minutes']} minutes in total.")
        if c.get("rubric"):
            parts.append("It is done when every one of these holds (the user reviews it against this "
                         "checklist afterwards):\n" + "\n".join(f"- {r}" for r in c["rubric"]))
        if c.get("capstone"):
            parts.append("This is the section's CAPSTONE: one whole task that uses the section's ideas "
                         "together, not a set of separate exercises. Make the FIRST stage a short design "
                         "decision: write down two ways to approach it, pick one, and say why. Make the "
                         "LAST stage a check of the result against every criterion above, ending with a "
                         "written note on what you would change next time.")
        parts.append("Split it into DO stages of 15-25 minutes, each ending in an artifact (code that "
                     "runs, a plot, a measured result, a written comparison). Add one short LEARN "
                     "stage only if the project needs a new idea the user hasn't covered. Set "
                     f"\"concept\": \"{c['id']}\" on every stage.")
    else:
        parts.append("This quest teaches these concepts, in order. Each is one claim the user must end "
                     "up able to state, explain, and use without notes:")
        for i, c in enumerate(picked, 1):
            built = ", ".join(by_id[p]["title"] for p in c["premises"] if p in by_id)
            parts.append(f"{i}. [{c['id']}] {c['title']}: {c['claim']}" + (f" (builds on: {built})" if built else ""))
    if known:
        parts.append("Already understood (don't reteach, build on these): " + "; ".join(known[:40]))
    if weak:
        parts.append("Shaky so far (lean on these gently, and recall them where they fit): " + "; ".join(weak[:10]))
    if a.get("edge"):
        parts.append("Where the user's understanding stopped when probed: " + a["edge"])
    if not project:
        parts.append("Make one LEARN stage per concept (two only if a concept is too big for 25 "
                     "minutes) and set its \"concept\" to the concept id in brackets. Each stage's "
                     "predict question asks the user to guess the concept's next step from what they "
                     "already know; its recall prompts check the claim itself and one use of it, and "
                     "when the concept builds on another, one more contrasts the two (how they differ, "
                     "or when each one applies). No submission or busywork stages.")
    return "\n\n".join(parts)


def practice_brief(a: dict, picked: list[dict]) -> str:
    """What the practice writer sees: the due concepts, what they build on,
    how each has gone so far, and recent problems (so it varies them)."""
    by_id = {c["id"]: c for c in a.get("concepts") or []}
    linked = _linked(a)
    st = _statuses(a, _states(linked))
    ev = _evidence(a, linked)
    lines = [f"Learning goal: {a.get('goal')}", "Concepts due for practice:"]
    learned = [x for x in _ordered(a) if st.get(x["id"]) in ("known", "done") and x.get("kind") == "learn"]
    for c in picked:
        prem = [by_id[p] for p in c["premises"] if p in by_id and st.get(p) in ("known", "done")]
        s = _strength(ev[c["id"]])
        level = target_level(c)
        # Ideas a learner could confuse with this one: learned neighbours in
        # its section that it doesn't build on, for compare / which-applies.
        decoys = [x for x in learned if x["id"] != c["id"] and x["id"] not in c["premises"]
                  and x.get("section") == c.get("section")][-3:]
        lines.append(f"- {c['id']}: {c['title']} — {c['claim']}"
                     + (" (a hands-on project they finished)" if c.get("kind") == "do" else "")
                     + f"\n  write it at level: {level} (types: {', '.join(PROBLEM_TYPES[level])})"
                     + (f"\n  builds on (also learned, may be combined): "
                        + "; ".join(f"{p['id']}: {p['title']}" for p in prem) if prem else "")
                     + (f"\n  learned ideas it could be confused with: "
                        + "; ".join(f"{x['id']}: {x['title']}" for x in decoys) if decoys else "")
                     + (f"\n  so far: strength {s}% over {len(ev[c['id']])} graded attempts"
                        + (f", highest level got: {_reached(c)}" if _reached(c) else "") if s is not None
                        else "\n  so far: no practice yet"))
    recent = [x["q"] for r in (a.get("practice_runs") or [])[-3:] for x in r.get("problems") or []
              if set(x.get("concepts") or []) & {c["id"] for c in picked}]
    if recent:
        lines.append("Problems already used on these (write different ones: new setting, numbers, "
                     "and wording):\n" + "\n".join(f"- {q[:300]}" for q in recent[-8:]))
    return "\n\n".join(lines)
