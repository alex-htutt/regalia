"""Daily schedule — fixed commitments plus a deterministic plan for the rest of the day.

Every render recomputes the plan from its inputs, so anything added (a manual event,
a synced Google event, a new vault deadline) moves the flexible blocks with no stored
plan to go stale:

    fixed     classes, recurring meetings, manual events, timed Google events
    anchors   breakfast, lunch, dinner, gym, leisure
    flexible  exam study, deadline work, research, coursework

Placement rules, each from the research noted in NEW_RELEASE_FEATURES.md:
  - One wake and bed time every day (sleep regularity).
  - Effortful work is capped at DEEP_CAP_MIN a day, in blocks of up to 90 minutes.
  - The hardest work takes the earliest slots; the afternoon trough gets what's left.
  - Exam study starts weeks out and ramps up (spacing + self-testing, not cramming).

Personal data lives only in the gitignored store (<data dir>/.schedule.json); this
public module ships with an empty default. Google tokens stay in mailbox.py's store
and only event titles, times, and locations are cached, never descriptions.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta

import paths

STORE_FILE = paths.data_dir() / ".schedule.json"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
CALENDAR_API = "https://www.googleapis.com/calendar/v3"
HTTP_TIMEOUT = 15
SYNC_DAYS_AHEAD = 60
SYNC_MIN_INTERVAL = 300   # seconds; the page asks on every poll while visible

DEEP_CAP_MIN = 240        # effortful work per day
SATURDAY_CAP_MIN = 150    # a lighter day unless something is due soon
BLOCK_MIN = 90
BREAK_MIN = 15
MIN_DEEP_MIN = 45
MIN_SLOT_MIN = 30
SHALLOW_CAP_MIN = 60
AFTER_FIXED_BUFFER = 10   # walking between a class and the next block
AFTER_GYM_BUFFER = 15     # shower and change
GYM_CYCLE_DAYS = 4        # three workout days, then one rest day

# All-day events are reminders unless the title says the person is gone all day.
AWAY_RE = re.compile(r"\b(trip|retreat|vacation|out of town|conference)\b", re.I)
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_ID_RE = re.compile(r"^e_[0-9a-f]{32}$")
_lock = threading.Lock()


class ScheduleError(Exception):
    """Store failure with an HTTP-ish status for the Flask layer."""

    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.message = message
        self.status = status


# ── Store ────────────────────────────────────────────────────────────────────

def _empty_store() -> dict:
    return {
        "settings": {"wake": "07:00", "bed": "23:00", "gym_rest_anchor": "",
                     "gym_minutes": 60, "research_days": []},
        "recurring": [],
        "events": [],
        "google": {"events": [], "synced_at": 0, "source": ""},
    }


def load_store() -> dict:
    store = _empty_store()
    if not STORE_FILE.is_file():
        return store
    try:
        data = json.loads(STORE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ScheduleError(f"Couldn't read the schedule: {e}")
    if isinstance(data, dict):
        for key, value in data.items():
            if key == "settings" and isinstance(value, dict):
                store["settings"].update(value)
            else:
                store[key] = value
    return store


def _save_store(store: dict) -> None:
    """Atomically replace the store so a reader never sees partial JSON."""
    STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(STORE_FILE.parent), prefix=".schedule-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(store, stream, indent=2, ensure_ascii=False)
        os.replace(tmp, STORE_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def revision() -> str:
    """One stat, no read: rides on the UI's live-sync poll like todos.revision()."""
    try:
        st = STORE_FILE.stat()
    except OSError:
        return "0-0"
    return f"{st.st_mtime_ns}-{st.st_size}"


# ── Small parsers ────────────────────────────────────────────────────────────

def _minutes(hhmm: str) -> int:
    match = HHMM_RE.match(str(hhmm or ""))
    if not match:
        raise ScheduleError(f"Time '{hhmm}' isn't a valid HH:MM time.", 400)
    return int(match.group(1)) * 60 + int(match.group(2))


def _parse_date(raw) -> date:
    try:
        return date.fromisoformat(str(raw or "")[:10])
    except ValueError:
        raise ScheduleError(f"Date '{raw}' isn't a valid YYYY-MM-DD date.", 400)


def _clean_title(raw) -> str:
    """Collapse whitespace and drop pictographs; the UI has a no-colour-emoji rule."""
    text = "".join(c for c in str(raw or "")
                   if unicodedata.category(c) not in ("So", "Cs", "Mn"))
    return re.sub(r"\s+", " ", text).strip()[:200]


# ── Fixed commitments ────────────────────────────────────────────────────────

def _recurring_on(item: dict, day: date) -> bool:
    iso = day.isoformat()
    if item.get("only"):
        return iso in item["only"]
    if day.weekday() not in (item.get("days") or []):
        return False
    if item.get("from") and iso < item["from"]:
        return False
    if item.get("until") and iso > item["until"]:
        return False
    return iso not in (item.get("skip") or [])


def _google_for_day(item: dict, day: date):
    """A cached event clipped to this day as (start_min, end_min), or None."""
    iso = day.isoformat()
    start, end = str(item.get("start") or ""), str(item.get("end") or "")
    if start[:10] > iso or end[:10] < iso or len(start) < 16 or len(end) < 16:
        return None
    start_min = _minutes(start[11:16]) if start[:10] == iso else 0
    end_min = _minutes(end[11:16]) if end[:10] == iso else 24 * 60
    return (start_min, end_min) if end_min > start_min else None


def _fixed_blocks(day: date, store: dict) -> list[dict]:
    blocks = []
    for item in store.get("recurring") or []:
        if _recurring_on(item, day):
            blocks.append({"start": _minutes(item["start"]), "end": _minutes(item["end"]),
                           "kind": item.get("kind") or "meeting", "title": item.get("title", ""),
                           "detail": item.get("location", ""), "source": "recurring",
                           "exam": bool(item.get("exam"))})
    for item in store.get("events") or []:
        if item.get("date") == day.isoformat():
            blocks.append({"start": _minutes(item["start"]), "end": _minutes(item["end"]),
                           "kind": "event", "title": item.get("title", ""), "detail": "",
                           "source": "manual", "id": item.get("id", "")})
    seen = set()
    for item in (store.get("google") or {}).get("events") or []:
        if item.get("all_day"):
            continue
        span = _google_for_day(item, day)
        key = (item.get("title"), item.get("start"))
        if span and key not in seen:
            seen.add(key)
            blocks.append({"start": span[0], "end": span[1], "kind": "event",
                           "title": item.get("title", ""),
                           "detail": item.get("location") or item.get("calendar", ""),
                           "source": "google"})
    return sorted(blocks, key=lambda b: (b["start"], b["end"]))


def _all_day_events(day: date, store: dict) -> list[dict]:
    """Google all-day events covering this day. Their end date is exclusive."""
    iso = day.isoformat()
    return [{"title": e.get("title", ""), "away": bool(AWAY_RE.search(e.get("title", "")))}
            for e in (store.get("google") or {}).get("events") or []
            if e.get("all_day") and str(e.get("start")) <= iso < str(e.get("end"))]


def is_gym_day(day: date, settings: dict) -> bool:
    anchor = settings.get("gym_rest_anchor")
    if not anchor:
        return False
    return (day - _parse_date(anchor)).days % GYM_CYCLE_DAYS != 0


# ── Interval placement ───────────────────────────────────────────────────────

def _free_gaps(busy: list[tuple[int, int]], lo: int, hi: int) -> list[tuple[int, int]]:
    gaps, cursor = [], lo
    for start, end in sorted(busy):
        if start > cursor:
            gaps.append((cursor, min(start, hi)))
        cursor = max(cursor, end)
    if cursor < hi:
        gaps.append((cursor, hi))
    return [g for g in gaps if g[1] > g[0]]


def _place_nearest(gaps, minutes, target, lo, hi):
    """Start time closest to `target` for a `minutes` block inside [lo, hi], or None."""
    best = None
    for gap_start, gap_end in gaps:
        first, last = max(gap_start, lo), min(gap_end, hi) - minutes
        if last < first:
            continue
        start = min(max(target, first), last)
        # Don't strand an unusable sliver beside the block.
        if start - first < MIN_DEEP_MIN:
            start = first
        elif last - start < MIN_DEEP_MIN:
            start = last
        if best is None or abs(start - target) < abs(best - target):
            best = start
    return best


def _place_gym(gaps, minutes, bed):
    """First opening after classes; otherwise the earliest opening of the day."""
    latest_end = min(21 * 60, bed - 60)
    for gap_start, gap_end in gaps:
        start = max(gap_start, 16 * 60)
        if start + minutes <= min(gap_end, latest_end):
            return start
    for gap_start, gap_end in gaps:
        if gap_end - gap_start >= minutes:
            return gap_start
    return None


def _place_leisure(gaps, target):
    """(start, end) of the latest opening, ending the day when possible."""
    for gap_start, gap_end in reversed(gaps):
        if gap_end <= 12 * 60 or gap_end - gap_start < MIN_SLOT_MIN:
            continue
        return (max(gap_start, gap_end - target), gap_end)
    return None


# ── Demand: what the flexible blocks should be spent on ──────────────────────

def _deadline_demand(day: date, deadlines: list[dict]) -> list[dict]:
    """Priority-ordered work from open deadlines. Lower priority number goes first."""
    out = []
    for item in deadlines:
        if item.get("status") in ("complete", "archived"):
            continue
        try:
            due = date.fromisoformat(str(item.get("deadline") or "")[:10])
        except ValueError:
            continue
        days = (due - day).days
        label = item.get("topic") or item.get("title") or "Deadline"
        if days < 0 or days > 21:
            continue
        if "type/exam" in (item.get("tags") or []):
            if days <= 3:
                count, priority = (1 if days == 0 else 2), (0 if days == 0 else 1)
                detail = "Practice test, then fix misses"
            elif days <= 7:
                count, priority, detail = 1, 3, "Self-test on weak topics"
            elif days % 2 == 0:
                count, priority, detail = 1, 5, "Spaced review with self-testing"
            else:
                continue
            out += [{"priority": priority, "kind": "exam", "days": days,
                     "title": f"Exam study · {label}", "detail": detail}] * count
        else:
            if days <= 2:
                count, priority = 2, 2
            elif days <= 7:
                count, priority = 1, 4
            elif days % 3 == 0:
                count, priority = 1, 6
            else:
                continue
            out += [{"priority": priority, "kind": "project", "days": days,
                     "title": f"Deadline work · {label}", "detail": f"Due {due.isoformat()}"}] * count
    return sorted(out, key=lambda d: (d["priority"], d["days"]))


STUDY_PRIORITY = 5           # beside spaced exam review: after urgent deadlines and research
STUDY_BLOCK_MIN = 60         # ready learning work per study block (at most two a day)


def _study_demand(items: list[dict] | None) -> list[dict]:
    """Today's learning queue (study.py's ready items) → one or two named study
    blocks, so the plan says what to learn, not just that there's time for it."""
    ready = [i for i in items or [] if i.get("state") == "ready"]
    if not ready:
        return []
    minutes = sum(i.get("minutes") or 20 for i in ready)
    count = 1 if minutes <= STUDY_BLOCK_MIN else 2
    names = [i.get("title") or "" for i in ready]
    return [{"priority": STUDY_PRIORITY, "kind": "study", "days": 50,
             "title": "Learning · " + names[n] if n < len(names) else "Learning",
             "detail": ("then " + ", ".join(names[n + 1:n + 3])) if len(names) > n + 1 else "From Today"}
            for n in range(count)]


def _next_classes(day: date, store: dict) -> list[str]:
    """Titles of the next class day's classes within a week, for coursework labels."""
    for offset in range(1, 8):
        probe = day + timedelta(days=offset)
        titles = []
        for item in store.get("recurring") or []:
            if item.get("kind") == "class" and _recurring_on(item, probe) \
                    and item.get("title") not in titles:
                titles.append(item.get("title"))
        if titles:
            return titles
    return []


def _slots(gaps, fixed_ends: set, gym_end) -> list[tuple[int, int]]:
    slots = []
    for gap_start, gap_end in gaps:
        pos = gap_start
        if pos == gym_end:
            pos += AFTER_GYM_BUFFER
        elif pos in fixed_ends:
            pos += AFTER_FIXED_BUFFER
        while gap_end - pos >= MIN_SLOT_MIN:
            length = min(BLOCK_MIN, gap_end - pos)
            slots.append((pos, pos + length))
            pos += length + BREAK_MIN
    return slots


def _slot_tier(start: int) -> int:
    """0 morning peak, 1 early evening, 2 afternoon trough, 3 late night."""
    if start < 13 * 60:
        return 0
    if start < 16 * 60 + 30:
        return 2
    return 1 if start < 21 * 60 else 3


def _assign_lanes(blocks: list[dict]) -> None:
    """Side-by-side columns for overlapping blocks; a run of overlaps shares a width."""
    blocks.sort(key=lambda b: (b["start"], b["end"]))
    group, group_end = [], -1

    def close():
        lane_ends = []
        for block in group:
            for lane, end in enumerate(lane_ends):
                if block["start"] >= end:
                    lane_ends[lane] = block["end"]
                    block["lane"] = lane
                    break
            else:
                block["lane"] = len(lane_ends)
                lane_ends.append(block["end"])
        for block in group:
            block["lanes"] = len(lane_ends)

    for block in blocks:
        if group and block["start"] >= group_end:
            close()
            group, group_end = [], -1
        group.append(block)
        group_end = max(group_end, block["end"])
    if group:
        close()


# ── The plan ─────────────────────────────────────────────────────────────────

def plan_day(day: date, store: dict, deadlines: list[dict] | None = None,
             now_min: int | None = None, study: list[dict] | None = None) -> dict:
    """Pure: the same inputs always produce the same plan.

    `now_min` (today only) keeps a reschedule from landing in time already past:
    fixed commitments still show, but nothing new is planned before it.
    `study` (today only) is the Quests → Today queue; its ready items name
    the day's learning blocks."""
    settings = store.get("settings") or {}
    wake, bed = _minutes(settings.get("wake", "07:00")), _minutes(settings.get("bed", "23:00"))
    if bed <= wake:
        raise ScheduleError("Bedtime must be after wake time.", 400)
    plan_from = max(wake, now_min) if now_min is not None else wake

    blocks = _fixed_blocks(day, store)
    conflicts = sum(1 for a, b in zip(blocks, blocks[1:]) if b["start"] < a["end"])
    all_day = _all_day_events(day, store)
    away = next((e["title"] for e in all_day if e["away"]), "")
    demand = sorted(_deadline_demand(day, deadlines or []) + _study_demand(study),
                    key=lambda d: (d["priority"], d["days"]))
    # Same-day study only makes sense before the exam; a marked slot says when it is.
    if any(b.get("exam") and b["end"] <= plan_from + 240 for b in blocks):
        demand = [d for d in demand if not (d["kind"] == "exam" and d["days"] == 0)]
    urgent = any((d["kind"] == "exam" and d["days"] <= 3)
                 or (d["kind"] == "project" and d["days"] <= 2) for d in demand)
    notes, gym_today = [], is_gym_day(day, settings)
    if conflicts:
        notes.append(f"{conflicts} overlap{'s' if conflicts != 1 else ''} to resolve")

    fixed_ends = {b["end"] for b in blocks}
    busy = [(b["start"], b["end"]) for b in blocks]
    placed: list[dict] = []
    gym_end = None

    def put(start, end, kind, title, detail=""):
        placed.append({"start": start, "end": end, "kind": kind, "title": title,
                       "detail": detail, "source": "plan"})
        busy.append((start, end))

    if away:
        notes.append(f"Away: {away}. Flexible blocks paused")
    else:
        for title, minutes, target, lo, hi in (
            ("Breakfast", 30, wake, wake, wake + 150),
            ("Lunch", 45, 12 * 60 + 30, 10 * 60 + 30, 17 * 60),
            ("Dinner", 45, 18 * 60 + 30, 17 * 60, 21 * 60),
        ):
            start = _place_nearest(_free_gaps(busy, plan_from, bed), minutes, target, lo, hi)
            if start is None:
                if plan_from < hi - minutes:   # a meal time already past isn't news
                    notes.append(f"No time for {title.lower()}")
            else:
                put(start, start + minutes, "meal", title)

        if gym_today:
            minutes = int(settings.get("gym_minutes") or 60)
            start = _place_gym(_free_gaps(busy, plan_from, bed), minutes, bed)
            if start is None:
                notes.append("No time for the gym")
            else:
                put(start, start + minutes, "gym", "Gym")
                gym_end = start + minutes

        target = 60 if urgent else (180 if day.weekday() >= 5 else 90)
        span = _place_leisure(_free_gaps(busy, plan_from, bed), target)
        if span is None:
            notes.append("No leisure time left today")
        else:
            put(span[0], span[1], "leisure", "Leisure")

        # Research holds its weekly slots except right before an exam.
        if day.weekday() in (settings.get("research_days") or []):
            exam_close = any(d["kind"] == "exam" and d["days"] <= 1 for d in demand)
            demand.append({"priority": 7 if exam_close else 3.5, "kind": "research", "days": 99,
                           "title": "Research", "detail": "Hardest open problem first"})
            demand.sort(key=lambda d: (d["priority"], d["days"]))

        cap = SATURDAY_CAP_MIN if day.weekday() == 5 and not urgent else DEEP_CAP_MIN
        classes = _next_classes(day, store)
        slots = _slots(_free_gaps(busy, plan_from, bed), fixed_ends, gym_end)
        deep = sorted((s for s in slots if s[1] - s[0] >= MIN_DEEP_MIN),
                      key=lambda s: (_slot_tier(s[0]), s[0]))
        used, course_i, queue = 0, 0, list(demand)
        taken = set()
        for slot in deep:
            remaining = cap - used
            if remaining < MIN_DEEP_MIN:
                break
            if _slot_tier(slot[0]) == 3 and not (queue and queue[0]["priority"] <= 2):
                continue
            end = min(slot[1], slot[0] + remaining)
            if queue:
                item = queue.pop(0)
            else:
                detail = f"Prep: {classes[course_i % len(classes)]}" if classes else ""
                course_i += 1
                item = {"kind": "coursework", "title": "Coursework", "detail": detail}
            put(slot[0], end, item["kind"], item["title"], item["detail"])
            used += end - slot[0]
            taken.add(slot)
        unplaced = [d for d in queue if d["priority"] <= 4]
        if unplaced:
            plural = "s" if len(unplaced) != 1 else ""
            reason = "held back by the daily work cap" if cap - used < MIN_DEEP_MIN else "didn't fit"
            notes.append(f"{len(unplaced)} priority block{plural} {reason}")

        shallow_used = 0
        for slot in slots:
            length = slot[1] - slot[0]
            if slot in taken or length >= MIN_DEEP_MIN or _slot_tier(slot[0]) == 3:
                continue
            if shallow_used + length <= SHALLOW_CAP_MIN:
                put(slot[0], slot[1], "shallow", "Admin and review")
                shallow_used += length

    blocks += placed
    _assign_lanes(blocks)
    totals: dict[str, int] = {}
    for block in blocks:
        totals[block["kind"]] = totals.get(block["kind"], 0) + block["end"] - block["start"]
    return {
        "date": day.isoformat(),
        "blocks": blocks,
        "all_day": all_day,
        "gym": "away" if away else ("workout" if gym_today else "rest"),
        "gym_enabled": bool(settings.get("gym_rest_anchor")),
        "wake": settings.get("wake", "07:00"),
        "bed": settings.get("bed", "23:00"),
        "totals": totals,
        "notes": notes,
    }


# ── Writes ───────────────────────────────────────────────────────────────────

def add_event(title, day, start, end) -> dict:
    clean = _clean_title(title)
    if not clean:
        raise ScheduleError("An event needs a title.", 400)
    iso = _parse_date(day).isoformat()
    if _minutes(end) <= _minutes(start):
        raise ScheduleError("An event must end after it starts.", 400)
    item = {"id": f"e_{uuid.uuid4().hex}", "title": clean, "date": iso,
            "start": start, "end": end}
    with _lock:
        store = load_store()
        store["events"].append(item)
        _save_store(store)
    return item


def delete_event(event_id: str) -> bool:
    if not isinstance(event_id, str) or not _ID_RE.match(event_id):
        raise ScheduleError(f"Invalid event id '{event_id}'.", 400)
    with _lock:
        store = load_store()
        kept = [e for e in store["events"] if e.get("id") != event_id]
        if len(kept) == len(store["events"]):
            return False
        store["events"] = kept
        _save_store(store)
    return True


def update_settings(fields: dict) -> dict:
    with _lock:
        store = load_store()
        settings = store["settings"]
        for key in ("wake", "bed"):
            if key in fields:
                _minutes(fields[key])
                settings[key] = fields[key]
        if _minutes(settings["bed"]) <= _minutes(settings["wake"]):
            raise ScheduleError("Bedtime must be after wake time.", 400)
        if "gym_rest_anchor" in fields:
            settings["gym_rest_anchor"] = _parse_date(fields["gym_rest_anchor"]).isoformat()
        _save_store(store)
    return settings


# ── Google Calendar (read-only) ──────────────────────────────────────────────

def normalize_google_event(raw: dict, calendar: str = "") -> dict | None:
    """API event -> cached shape in local time, or None if it shouldn't count."""
    if raw.get("status") == "cancelled":
        return None
    for person in raw.get("attendees") or []:
        if person.get("self") and person.get("responseStatus") == "declined":
            return None
    start, end = raw.get("start") or {}, raw.get("end") or {}
    base = {"id": str(raw.get("id") or ""), "title": _clean_title(raw.get("summary")) or "(busy)",
            "calendar": _clean_title(calendar), "location": _clean_title(raw.get("location"))}
    if start.get("date"):
        return dict(base, all_day=True, start=start["date"][:10],
                    end=str(end.get("date") or start["date"])[:10])
    if not start.get("dateTime") or not end.get("dateTime"):
        return None

    def local(stamp: str) -> str:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return parsed.astimezone().strftime("%Y-%m-%dT%H:%M")

    return dict(base, all_day=False, start=local(start["dateTime"]), end=local(end["dateTime"]))


def _google_get(url: str, token: str) -> dict:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
        return json.loads(response.read())


def _fetch_account_events(token: str, start: date, end: date) -> list[dict]:
    calendars = _google_get(f"{CALENDAR_API}/users/me/calendarList?maxResults=100", token)
    events = []
    for cal in calendars.get("items") or []:
        query = urllib.parse.urlencode({
            "singleEvents": "true", "orderBy": "startTime", "maxResults": 500,
            "timeMin": f"{start.isoformat()}T00:00:00Z",
            "timeMax": f"{end.isoformat()}T00:00:00Z",
        })
        cal_id = urllib.parse.quote(str(cal.get("id") or ""), safe="")
        data = _google_get(f"{CALENDAR_API}/calendars/{cal_id}/events?{query}", token)
        for raw in data.get("items") or []:
            event = normalize_google_event(raw, cal.get("summary", ""))
            if event:
                events.append(event)
    return events


def sync_google(force: bool = False) -> dict:
    """Refresh the event cache from every connected account with calendar consent.

    A failed or unconsented sync leaves the cache and its mtime alone, so the live
    poller doesn't re-render and the last good events keep working."""
    import mailbox  # lazy, like the mail routes: optional auth libs load on use

    store = load_store()
    google = store.get("google") or {}
    if not force and time.time() - float(google.get("synced_at") or 0) < SYNC_MIN_INTERVAL \
            and google.get("source") == "api":
        return google_status(store, "fresh")
    consented = []
    for meta in mailbox.list_accounts():
        if meta.get("provider") != "gmail":
            continue
        try:
            acct = mailbox._load_account(meta["id"])
        except mailbox.MailboxError:
            continue
        if CALENDAR_SCOPE in ((acct.get("google") or {}).get("scopes") or []):
            consented.append(acct)
    if not consented:
        return google_status(store, "needs_consent")

    today = date.today()
    events: list[dict] = []
    try:
        for acct in consented:
            events += _fetch_account_events(
                mailbox._gmail_token(acct), today - timedelta(days=1),
                today + timedelta(days=SYNC_DAYS_AHEAD))
    except (mailbox.MailboxError, urllib.error.URLError, OSError, ValueError):
        return google_status(store, "error")

    with _lock:
        store = load_store()
        store["google"] = {"events": events, "synced_at": time.time(), "source": "api"}
        _save_store(store)
    return google_status(store, "synced")


def google_status(store: dict, state: str = "") -> dict:
    google = store.get("google") or {}
    return {"state": state or ("synced" if google.get("source") == "api" else "snapshot"),
            "source": google.get("source", ""), "synced_at": google.get("synced_at", 0),
            "count": len(google.get("events") or [])}
