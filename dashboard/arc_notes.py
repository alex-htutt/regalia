"""Learned arc concepts as Obsidian notes in the vault.

When a concept is learned through its quest, `sync()` writes it as a note:

    <root>/<course>/_context_<course>.md
    <root>/<course>/notes/<NN-section>/<NN-section>.md     the section's index
    <root>/<course>/notes/<NN-section>/<concept>.md        one per learned concept

`<root>` is the `arc_notes_dir` setting ("courses" by default; empty turns
this off) and `<course>` is a folder named after the arc, fixed the first time
it is written. A concept note holds its claim, the user's own recall answers
(with the answer key beside them), links to its prerequisites, and its practice
record; a section index lists the section's concepts and the section recall
written from memory.

Regalia keeps the hash of every file it writes on the arc (`a["notes"]`) and
only rewrites a file that still matches it: a note the user edited is theirs,
and one they deleted stays deleted. A file already at a path it never wrote is
left alone too.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path, PurePosixPath

import arcs
import quests
from quest_projects import folder_name, slug


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def _label(text) -> str:
    """Text safe inside a [[link|label]] and on one line."""
    return " ".join(str(text or "").replace("|", "/").replace("[", "(").replace("]", ")").split())


def _link(rel: str, label: str) -> str:
    return f"[[{rel[:-3] if rel.endswith('.md') else rel}|{_label(label)}]]"


def _root(rel_root: str) -> str:
    """The setting as a vault-relative posix folder, or '' when unusable."""
    p = PurePosixPath(str(rel_root or "").strip().replace("\\", "/").strip("/"))
    if not str(p) or str(p) == "." or p.is_absolute() or ".." in p.parts or ":" in str(p):
        return ""
    return str(p)


def _frontmatter(day: str, course: str, status: str, topic: str, related: list[str]) -> str:
    rel = ", ".join(json.dumps(r, ensure_ascii=False) for r in related)
    return (f"---\ndate: {day}\ntags: [area/schoolwork, course/{course}, type/reference]\n"
            f"status: {status}\ntopic: {json.dumps(_label(topic), ensure_ascii=False)}\n"
            f"deadline:\nrelated: [{rel}]\n---\n\n")


def _course_dir(vault: Path, root: str, a: dict, notes: dict) -> str:
    """The arc's course folder, chosen once: named after the arc, and never a
    folder that already exists (an existing course is the user's)."""
    if notes.get("dir"):
        return notes["dir"]
    base = folder_name(a.get("title")) or f"arc-{a['id'][-6:]}"
    name, n = base, 1
    while (vault / root / name).exists():
        n += 1
        name = f"{base}-{n}"
    return f"{root}/{name}"


def _put(vault: Path, rel: str, text: str, files: dict) -> bool:
    """Write `text` at `rel` under the hash rule above. True when written."""
    path = vault / rel
    prev = files.get(rel)
    try:
        cur = _sha(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, UnicodeDecodeError):
        return False
    new = _sha(text)
    if prev is None and cur is not None:
        return False            # a file Regalia didn't write
    if prev is not None and (cur is None or cur != prev):
        return False            # deleted or edited by the user
    if cur == new:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    files[rel] = new
    return True


_GRADE = {"got": "got it", "partly": "partly", "missed": "missed"}


def _recall_items(linked: dict, cid: str) -> list[dict]:
    """The user's attempted recall prompts on this concept's quest stages."""
    out = []
    for q in linked.values():
        if not q:
            continue
        smap = arcs._stage_concepts(q)
        for i, s in enumerate(q.get("stages") or []):
            if smap.get(i) != cid:
                continue
            out += [k for k in s.get("recall") or [] if k.get("attempted_at")]
    return out


def _concept_note(a, c, course, day, prereqs, linked, grades) -> str:
    rel_links = [_link(p, t) for p, t in prereqs if p]
    body = [f"# {c['title']}", "", c.get("claim") or c["title"], ""]
    items = _recall_items(linked, c["id"])
    if items:
        body += ["## In my words", ""]
        for k in items:
            grade = _GRADE.get(k.get("grade") or "", "")
            body += [f"**{k.get('q', '').strip()}**", "",
                     *[f"> {line}" for line in str(k.get("attempt") or "").splitlines() or [""]],
                     ""]
            if k.get("a"):
                body += [f"Answer key{f' · I graded it {grade}' if grade else ''}: {k['a'].strip()}", ""]
    if prereqs:
        body += ["## Builds on", "", *[f"- {_link(p, t) if p else _label(t)}" for p, t in prereqs], ""]
    strength = arcs._strength(grades)
    practice = [h for h in (c.get("practice") or {}).get("history") or [] if h]
    if strength is not None or practice:
        line = [f"strength {strength}% over {len(grades)} graded attempts" if strength is not None else ""]
        if practice:
            got = sum(1 for g in practice if g == "got")
            line.append(f"practice {got}/{len(practice)} right")
        body += ["## Record", "", "; ".join(x for x in line if x).capitalize() + ".", ""]
    q = linked.get(c.get("quest") or "")
    src = f"Learned on {day}" + (f" in the quest *{_label(q.get('title'))}*" if q else "") + f", arc *{_label(a.get('title'))}*."
    body += ["---", "", src, ""]
    return _frontmatter(day, course, "complete", c.get("claim") or c["title"], rel_links) + "\n".join(body)


def _section_note(a, sec, course, day, rows, recall) -> str:
    body = [f"# {sec['title']}", "", f"Section of *{_label(a.get('title'))}*.", "", "## Concepts", ""]
    for rel, c, state in rows:
        if rel:
            body.append(f"- {_link(rel, c['title'])}")
        else:
            body.append(f"- {_label(c['title'])} · {'knew it already' if state == 'known' else 'not learned yet'}")
    if recall and recall.get("text"):
        when = date.fromtimestamp(recall.get("at") or 0).isoformat() if recall.get("at") else ""
        body += ["", f"## Written from memory{f' on {when}' if when else ''}", "",
                 *[f"> {line}" for line in str(recall["text"]).splitlines()], ""]
    done = all(state in ("done", "known") for _, _, state in rows)
    return _frontmatter(day, course, "complete" if done else "active", sec["title"], []) + "\n".join(body) + "\n"


def _context_note(a, course, day, sections) -> str:
    body = [f"# {a.get('title')} — Context", "",
            "Notes written by Regalia from this learning arc, one per concept as it is learned.", "",
            "## Goal", "", str(a.get("goal") or "").strip(), "", "## Sections", "",
            *[f"- {_link(rel, t)}" for rel, t in sections], ""]
    return _frontmatter(day, course, "active", a.get("title") or "", []) + "\n".join(body)


def sync(vault_root, rel_root: str) -> list[str]:
    """Write notes for every learned concept not yet written (or changed).
    Returns the vault-relative paths written."""
    root = _root(rel_root)
    if not root:
        return []
    vault = Path(vault_root).resolve()
    written: list[str] = []
    with quests._lock:
        for aid in arcs._all_ids():
            try:
                a = arcs._read(aid)
            except quests.QuestStoreError:
                continue
            linked = arcs._linked(a)
            st = arcs._statuses(a, arcs._states(linked))
            concepts = [c for c in a.get("concepts") or [] if not c.get("outline")]
            if not any(st.get(c["id"]) == "done" for c in concepts):
                continue
            notes = dict(a.get("notes") or {})
            files = dict(notes.get("files") or {})
            course_rel = _course_dir(vault, root, a, notes)
            course = PurePosixPath(course_rel).name
            ev = arcs._evidence(a, linked)
            secs = a.get("sections") or [{"id": "", "title": "Concepts"}]
            sec_index = {s.get("id", ""): i for i, s in enumerate(secs)}
            folder = {s.get("id", ""): f"{course_rel}/notes/{i + 1:02d}-{slug(s.get('title')) or 'section'}"
                      for i, s in enumerate(secs)}
            # Each learned concept's note path, unique within its section.
            paths, used = {}, set()
            for c in concepts:
                if st.get(c["id"]) != "done":
                    continue
                d = folder.get(c.get("section", ""), folder[secs[0].get("id", "")])
                name = slug(c["title"]) or c["id"]
                rel = f"{d}/{name}.md"
                if rel in used:
                    rel = f"{d}/{name}-{c['id']}.md"
                used.add(rel)
                paths[c["id"]] = rel
            by_id = {c["id"]: c for c in concepts}
            # Stable dates, so an unchanged note never rewrites: a concept's
            # learned day, a section's latest one, the arc's creation day.
            days = {}
            for cid in paths:
                q = linked.get(by_id[cid].get("quest") or "")
                days[cid] = (arcs._done_day(q) or date.today()).isoformat()
            for cid, rel in paths.items():
                c = by_id[cid]
                day = days[cid]
                prereqs = [(paths.get(p, ""), by_id[p]["title"]) for p in c.get("premises") or [] if p in by_id]
                if _put(vault, rel, _concept_note(a, c, course, day, prereqs, linked, ev.get(cid) or []), files):
                    written.append(rel)
            sec_links = []
            for s in sorted(secs, key=lambda s: sec_index[s.get("id", "")]):
                sid = s.get("id", "")
                rows = [(paths.get(c["id"], ""), c, st.get(c["id"]))
                        for c in concepts if (c.get("section", "") or secs[0].get("id", "")) == sid]
                if not any(r for r, _, _ in rows):
                    continue
                d = folder[sid]
                rel = f"{d}/{PurePosixPath(d).name}.md"
                sec = {"title": s.get("title") or "Concepts"}
                recall = (a.get("section_recall") or {}).get(sid)
                sday = max(days[c["id"]] for r, c, _ in rows if r)
                if _put(vault, rel, _section_note(a, sec, course, sday, rows, recall), files):
                    written.append(rel)
                sec_links.append((rel, sec["title"]))
            ctx = f"{course_rel}/_context_{course}.md"
            made = date.fromtimestamp(a.get("created") or 0).isoformat() if a.get("created") else min(days.values())
            if _put(vault, ctx, _context_note(a, course, made, sec_links), files):
                written.append(ctx)
            if files != (a.get("notes") or {}).get("files") or not (a.get("notes") or {}).get("dir"):
                a["notes"] = {"dir": course_rel, "files": files}
                arcs._write(a)
    return written
