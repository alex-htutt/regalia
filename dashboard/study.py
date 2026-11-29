"""Today's study queue — one ordered list of what to do next across every arc
and quest, so picking up work is a single click instead of a tour of the board.

Pure rules over the summaries `quests.list_quests()` and `arcs.list_arcs()`
already return; nothing is stored. app.py's `/api/study` serves it and runs
study prep (the background jobs that write each item before it's reached).

Order follows the evidence the Quests and arcs features already cite: due
retrieval first (spaced review cards, then arc practice runs, which are short
and lose value when skipped, then a section recall when a section is
finished), then the short setup steps that unblock
background prep (a probe to answer, a draft map to accept: done first, the
plan or first quest is written while the learner works on the rest), then
continuing work, project reviews and bridge projects. A quest due today or
overdue goes before all of it. Items ready to
start come before ones being prepared.

Item: {"key", "kind", "state", "title", "detail", "minutes", "arc", "quest",
       "concept", "error"}
  kind   review | practice | recall | probe | map | quest | next | project | bridge
  state  ready (start now) · preparing (prep is writing it) · failed (prep
         gave up: Retry) · waiting (needs a click to be written: prep is off)
"""

from __future__ import annotations

def _failed(job: dict | None) -> bool:
    """A prep job that gave up: its item says so instead of "Writing…"."""
    return bool((job or {}).get("error"))


KIND_ORDER = ("review", "practice", "recall", "probe", "map", "quest", "next", "project", "bridge")
RECALL_MIN = 10           # minutes for a section recall
BRIDGE_MIN = 60           # minutes a bridge project takes
STATE_ORDER = ("ready", "failed", "preparing", "waiting")
REVIEW_MIN = 1.5          # minutes per review card
REVIEW_RUN = 20           # cards per review run (~30 min): a design choice, not a finding
PROBLEM_MIN = 5           # minutes per practice problem
PROBE_MIN = 1             # minutes per probe question


def _item(kind: str, state: str, title: str, detail: str = "", minutes=None,
          arc: str = "", quest: str = "", concept: str = "", error: str = "") -> dict:
    return {"key": ":".join(x for x in (kind, arc, quest, concept) if x), "kind": kind,
            "state": state, "title": title, "detail": detail,
            "minutes": round(minutes) if minutes else None,
            "arc": arc, "quest": quest, "concept": concept, "error": error}


def _job(a: dict, *kinds) -> dict | None:
    job = a.get("job") or None
    return job if job and job.get("kind") in kinds else None


def _job_state(job: dict | None, autoprep: bool) -> str:
    if job:
        return "failed" if job.get("error") else "preparing"
    return "preparing" if autoprep else "waiting"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _quest_sort(q: dict):
    """Deadlines first (soonest first), then the most recently touched."""
    return (not q.get("due"), q.get("due") or "", -(q.get("updated") or 0))


def queue(quest_list: list[dict], totals: dict, arc_list: list[dict], autoprep: bool = True,
          today: str = "", bridge: dict | None = None) -> dict:
    """{"items": [...], "upcoming": [queued arcs], "minutes": ready total}.
    A quest due by `today` (ISO date) jumps ahead of everything else.
    `bridge` is arcs.bridge_pair()'s offer; Start writes it as a quest."""
    items: list[dict] = []
    n = int(totals.get("reviews_due") or 0)
    if n:
        run = min(n, REVIEW_RUN)
        items.append(_item("review", "ready", _plural(run, "review card"),
                           "Spaced recall across your quests" + (
                               f" · {n - run} more due after this run, most overdue first" if n > run else ""),
                           run * REVIEW_MIN))

    quest_by_id = {q["id"]: q for q in quest_list}
    arcs_live = [a for a in arc_list if (a.get("status") or "active") == "active" and not a.get("complete")]
    arc_ids = {a["id"] for a in arc_list}

    for a in arcs_live:
        aid, title = a["id"], a.get("title") or "Untitled arc"
        run = a.get("open_run")
        if run and run.get("left"):
            items.append(_item("practice", "ready", title,
                               _plural(run["left"], "problem") + (" · " + ", ".join(run.get("concepts") or [])
                                                                if run.get("concepts") else ""),
                               run["left"] * PROBLEM_MIN, arc=aid))
        elif a.get("practice_due"):
            job = _job(a, "practice")
            items.append(_item("practice", _job_state(job, autoprep), title,
                               _plural(a["practice_due"], "concept") + " due for practice",
                               min(a["practice_due"], 4) * PROBLEM_MIN, arc=aid,
                               error=(job or {}).get("error") or ""))

        rd = a.get("recall_due")
        if rd:
            items.append(_item("recall", "ready", title, f"Section recall: {rd['title']}",
                               RECALL_MIN, arc=aid, concept=rd["section"]))

        if a.get("phase") == "probe":
            probe = a.get("probe") or {}
            left = (probe.get("n") or 0) - (probe.get("answered") or 0)
            if not probe.get("n"):
                job = _job(a, "probe")
                items.append(_item("probe", _job_state(job, autoprep), title,
                                   "Couldn't write the probe" if _failed(job) else
                                   "Writing the probe" if job or autoprep else "Probe not written yet",
                                   10 * PROBE_MIN, arc=aid, error=(job or {}).get("error") or ""))
            elif left:
                items.append(_item("probe", "ready", title,
                                   f"Probe: {_plural(left, 'question')} left", left * PROBE_MIN, arc=aid))
            else:
                job = _job(a, "plan", "probe")
                state = _job_state(job, True) if job else "ready"
                items.append(_item("map", state, title,
                                   "Probe done: draw the concept map" if not job else
                                   "Couldn't draw the concept map" if _failed(job) else "Drawing the concept map",
                                   arc=aid, error=(job or {}).get("error") or ""))
            continue
        if a.get("phase") == "plan":
            job = _job(a, "plan")
            items.append(_item("map", _job_state(job, True) if job else "ready", title,
                               "Check the draft map and accept it", arc=aid,
                               error=(job or {}).get("error") or ""))
            continue

        for p in a.get("projects") or []:
            items.append(_item("project", "ready", p["title"],
                               f"{title}: mark the rubric for your finished project", 10,
                               arc=aid, concept=p["id"]))

        cur = a.get("current_quest")
        if cur and cur in quest_by_id:
            continue        # listed with the quests below
        job = _job(a, "quest", "plan")
        if a.get("next"):
            items.append(_item("next", _job_state(job, autoprep), title,
                               "Next quest: " + " · ".join(a["next"]), arc=aid,
                               error=(job or {}).get("error") or ""))
        elif a.get("detail_needed"):
            items.append(_item("next", _job_state(job, autoprep), title,
                               "Couldn't plan the next section" if _failed(job) else
                               "Planning the next section in detail", arc=aid,
                               error=(job or {}).get("error") or ""))

    arc_title = {a["id"]: a.get("title") or "" for a in arc_list}
    live_quests = sorted((q for q in quest_list if q.get("status") in ("active", "forging", "error")),
                         key=_quest_sort)
    for q in live_quests:
        if q.get("arc") in arc_ids and q["arc"] not in {a["id"] for a in arcs_live}:
            continue        # its arc is queued or archived
        state = {"forging": "preparing", "error": "failed"}.get(q["status"], "ready")
        p = q.get("progress") or {}
        detail = (f"Stage {min(p.get('cleared', 0) + 1, p.get('stages') or 1)} of {p.get('stages')}: "
                  f"{q.get('current')}" if q["status"] == "active" and q.get("current")
                  else "Writing the stages" if state == "preparing" else "")
        if q.get("arc") and arc_title.get(q["arc"]):
            detail = arc_title[q["arc"]] + (" · " + detail if detail else "")
        if q.get("starter"):
            detail += f" · First step: {q['starter']}"
        items.append(_item("quest", state, q.get("title") or "Untitled quest", detail,
                           q.get("current_min") or None,
                           arc=q.get("arc") or "", quest=q["id"], error=q.get("error") or ""))

    if bridge:
        items.append(_item("bridge", "ready", " × ".join(bridge["titles"]),
                           "Bridge project: one task that needs both arcs", BRIDGE_MIN))

    rank_kind = {k: i for i, k in enumerate(KIND_ORDER)}
    rank_state = {s: i for i, s in enumerate(STATE_ORDER)}
    urgent = {q["id"] for q in live_quests if today and q.get("due") and q["due"] <= today}
    items.sort(key=lambda it: (rank_state[it["state"]],
                               -1 if it["quest"] in urgent else rank_kind[it["kind"]]))
    upcoming = [{"id": a["id"], "title": a.get("title") or "", "rank": a.get("rank") or 0}
                for a in arc_list if a.get("status") == "queued"]
    return {"items": items, "upcoming": upcoming,
            "minutes": sum(it["minutes"] or 0 for it in items if it["state"] == "ready")}
