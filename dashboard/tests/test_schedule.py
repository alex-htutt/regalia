"""Daily schedule tests: fixed commitments, placement rules, reflow, and routes."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

os.environ.setdefault("REGALIA_UPDATE_CHECK", "0")
DASHBOARD_DIR = Path(__file__).resolve().parent.parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

import schedule  # noqa: E402

MON = date(2031, 3, 3)  # A Monday well away from any real data.


def make_store(**extra):
    store = schedule._empty_store()
    store["settings"].update(gym_rest_anchor=MON.isoformat(), research_days=[0])
    store["recurring"] = [
        {"title": "History", "kind": "class", "days": [0, 3], "start": "14:00", "end": "15:50"},
        {"title": "Lab meeting", "kind": "meeting", "days": [0], "start": "11:00", "end": "12:00"},
        {"title": "Exam slot", "kind": "class", "only": ["2031-03-12"], "start": "07:50", "end": "08:50"},
        {"title": "Tue class", "kind": "class", "days": [1], "start": "10:00", "end": "16:00",
         "skip": ["2031-03-11"]},
    ]
    store.update(extra)
    return store


def by_kind(plan, kind):
    return [b for b in plan["blocks"] if b["kind"] == kind]


class FixedCommitments(unittest.TestCase):
    def test_recurring_respects_weekday_skip_and_only(self):
        store = make_store()
        self.assertEqual(len(by_kind(schedule.plan_day(MON + timedelta(days=1), store), "class")), 1)
        self.assertEqual(by_kind(schedule.plan_day(MON + timedelta(days=8), store), "class"), [])
        self.assertEqual(by_kind(schedule.plan_day(MON + timedelta(days=2), store), "class"), [])
        self.assertEqual(len(by_kind(schedule.plan_day(MON + timedelta(days=9), store), "class")), 1)

    def test_google_all_day_end_is_exclusive_and_trip_pauses_planning(self):
        store = make_store()
        store["google"]["events"] = [{"title": "Board trip", "all_day": True,
                                      "start": "2031-03-05", "end": "2031-03-07"}]
        away = schedule.plan_day(date(2031, 3, 6), store)
        self.assertEqual(away["gym"], "away")
        self.assertEqual(by_kind(away, "coursework"), [])
        after = schedule.plan_day(date(2031, 3, 7), store)
        self.assertEqual(after["all_day"], [])
        self.assertTrue(by_kind(after, "meal"))

    def test_google_reminder_all_day_does_not_block(self):
        store = make_store()
        plain = schedule.plan_day(MON, store)
        store["google"]["events"] = [{"title": "Reminder: exam", "all_day": True,
                                      "start": MON.isoformat(),
                                      "end": (MON + timedelta(days=1)).isoformat()}]
        self.assertEqual(schedule.plan_day(MON, store)["totals"], plain["totals"])

    def test_normalize_drops_cancelled_declined_and_pictographs(self):
        self.assertIsNone(schedule.normalize_google_event({"status": "cancelled"}))
        self.assertIsNone(schedule.normalize_google_event(
            {"attendees": [{"self": True, "responseStatus": "declined"}],
             "start": {"date": "2031-03-03"}, "end": {"date": "2031-03-04"}}))
        event = schedule.normalize_google_event(
            {"summary": "⏰ Reminder", "description": "private",
             "start": {"date": "2031-03-03"}, "end": {"date": "2031-03-04"}})
        self.assertEqual(event["title"], "Reminder")
        self.assertNotIn("description", event)


class GymCycle(unittest.TestCase):
    def test_three_on_one_off(self):
        settings = {"gym_rest_anchor": MON.isoformat()}
        got = [schedule.is_gym_day(MON + timedelta(days=i), settings) for i in range(9)]
        self.assertEqual(got, [False, True, True, True, False, True, True, True, False])

    def test_no_anchor_means_gym_is_off(self):
        self.assertFalse(schedule.is_gym_day(MON, {}))


class Placement(unittest.TestCase):
    def assert_no_overlap(self, plan):
        planned = sorted((b for b in plan["blocks"]), key=lambda b: b["start"])
        for a, b in zip(planned, planned[1:]):
            self.assertLessEqual(a["end"], b["start"], f"{a['title']} overlaps {b['title']}")

    def test_every_day_of_a_month_is_clean(self):
        store = make_store()
        deadlines = [{"deadline": "2031-03-14", "tags": ["type/exam"], "topic": "Midterm"},
                     {"deadline": "2031-03-20", "tags": ["type/project"], "topic": "Paper"}]
        for i in range(30):
            day = MON + timedelta(days=i)
            plan = schedule.plan_day(day, store, deadlines)
            self.assert_no_overlap(plan)
            deep = sum(b["end"] - b["start"] for b in plan["blocks"]
                       if b["kind"] in ("exam", "project", "research", "coursework"))
            self.assertLessEqual(deep, schedule.DEEP_CAP_MIN, day)
            for block in plan["blocks"]:
                self.assertGreaterEqual(block["start"], 7 * 60)
                self.assertLessEqual(block["end"], 23 * 60)
            self.assertTrue(by_kind(plan, "leisure"), day)
            self.assertEqual(bool(by_kind(plan, "gym")), plan["gym"] == "workout", day)

    def test_gym_is_an_hour(self):
        plan = schedule.plan_day(MON + timedelta(days=1), make_store())
        gym = by_kind(plan, "gym")[0]
        self.assertEqual(gym["end"] - gym["start"], 60)

    def test_a_new_event_shifts_flexible_blocks(self):
        store = make_store()
        before = schedule.plan_day(MON, store)
        moved = by_kind(before, "research")[0]
        store["events"] = [{"id": "e_x", "title": "Dentist", "date": MON.isoformat(),
                            "start": f"{moved['start'] // 60:02d}:{moved['start'] % 60:02d}",
                            "end": f"{moved['end'] // 60:02d}:{moved['end'] % 60:02d}"}]
        after = schedule.plan_day(MON, store)
        self.assert_no_overlap(after)
        self.assertTrue(by_kind(after, "research"))
        self.assertNotEqual(by_kind(after, "research")[0]["start"], moved["start"])

    def test_exam_study_ramps_up_and_takes_the_first_slot(self):
        exam = [{"deadline": (MON + timedelta(days=2)).isoformat(),
                 "tags": ["type/exam"], "topic": "Midterm"}]
        close = schedule.plan_day(MON, make_store(), exam)
        far = schedule.plan_day(MON - timedelta(days=6), make_store(), exam)
        self.assertEqual(len(by_kind(close, "exam")), 2)
        self.assertEqual(len(by_kind(far, "exam")), 1)
        work = [b for b in close["blocks"]
                if b["kind"] in ("exam", "research", "coursework", "project")]
        self.assertEqual(min(work, key=lambda b: b["start"])["kind"], "exam")

    def test_completed_exam_stops_generating_study(self):
        exam = [{"deadline": (MON + timedelta(days=2)).isoformat(), "status": "complete",
                 "tags": ["type/exam"], "topic": "Midterm"}]
        self.assertEqual(by_kind(schedule.plan_day(MON, make_store(), exam), "exam"), [])

    def test_research_holds_its_day_alongside_exam_study(self):
        exam = [{"deadline": (MON + timedelta(days=5)).isoformat(),
                 "tags": ["type/exam"], "topic": "Midterm"}]
        plan = schedule.plan_day(MON, make_store(), exam)
        self.assertTrue(by_kind(plan, "exam"))
        self.assertTrue(by_kind(plan, "research"))
        self.assertTrue(by_kind(plan, "coursework"))

    def test_no_study_after_a_marked_morning_exam(self):
        store = make_store()
        store["recurring"].append({"title": "Exam", "kind": "class", "exam": True,
                                   "only": [MON.isoformat()], "start": "07:50", "end": "08:50"})
        exam = [{"deadline": MON.isoformat(), "tags": ["type/exam"], "topic": "Midterm"}]
        self.assertEqual(by_kind(schedule.plan_day(MON, store, exam), "exam"), [])

    def test_today_plans_nothing_in_the_past(self):
        plan = schedule.plan_day(MON, make_store(), [], now_min=13 * 60)
        self.assert_no_overlap(plan)
        for block in plan["blocks"]:
            if block["source"] == "plan":
                self.assertGreaterEqual(block["start"], 13 * 60, block["title"])
        self.assertTrue(by_kind(plan, "research"))
        self.assertFalse(any("breakfast" in n for n in plan["notes"]))

    def test_overlapping_commitments_get_lanes_and_a_note(self):
        store = make_store()
        store["events"] = [{"id": "e_a", "title": "Clash", "date": MON.isoformat(),
                            "start": "11:30", "end": "12:30"}]
        plan = schedule.plan_day(MON, store)
        clash = [b for b in plan["blocks"] if b["title"] == "Clash"][0]
        self.assertEqual(clash["lanes"], 2)
        self.assertTrue(any("overlap" in n for n in plan["notes"]))


class Routes(unittest.TestCase):
    def setUp(self):
        import app as dashboard_app
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(schedule, "STORE_FILE", Path(self.tmp.name) / ".schedule.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = dashboard_app
        self.client = dashboard_app.app.test_client()

    def test_day_defaults_to_empty_plan_without_personal_data(self):
        with mock.patch.object(self.app, "load_tasks", return_value=[]):
            d = self.client.get("/api/schedule/day?date=2031-03-03").get_json()
        self.assertEqual(d["date"], "2031-03-03")
        self.assertFalse(d["gym_enabled"])
        self.assertEqual(by_kind(d, "class"), [])

    def test_bad_date_is_rejected(self):
        self.assertEqual(self.client.get("/api/schedule/day?date=nope").status_code, 400)

    def test_add_then_delete_event_moves_revision(self):
        before = schedule.revision()
        r = self.client.post("/api/schedule/events", json={
            "title": "Dentist", "date": "2031-03-03", "start": "09:00", "end": "10:00"})
        self.assertEqual(r.status_code, 200)
        self.assertNotEqual(before, schedule.revision())
        with mock.patch.object(self.app, "load_tasks", return_value=[]):
            d = self.client.get("/api/schedule/day?date=2031-03-03").get_json()
        self.assertEqual([b["title"] for b in by_kind(d, "event")], ["Dentist"])
        self.assertTrue(self.client.delete(f"/api/schedule/events/{r.get_json()['id']}").get_json()["deleted"])

    def test_invalid_event_is_rejected(self):
        r = self.client.post("/api/schedule/events", json={
            "title": "Bad", "date": "2031-03-03", "start": "10:00", "end": "09:00"})
        self.assertEqual(r.status_code, 400)

    def test_settings_move_the_rest_day(self):
        r = self.client.post("/api/schedule/settings", json={"gym_rest_anchor": "2031-03-05"})
        self.assertEqual(r.status_code, 200)
        with mock.patch.object(self.app, "load_tasks", return_value=[]):
            d = self.client.get("/api/schedule/day?date=2031-03-05").get_json()
        self.assertEqual(d["gym"], "rest")

    def test_sync_without_consent_leaves_the_store_alone(self):
        with mock.patch("mailbox.list_accounts", return_value=[]):
            d = self.client.post("/api/schedule/sync", json={}).get_json()
        self.assertEqual(d["state"], "needs_consent")
        self.assertFalse(schedule.STORE_FILE.exists())

    def test_sync_reads_every_calendar_and_caches_no_descriptions(self):
        account = {"id": "gmail-a", "provider": "gmail",
                   "google": {"scopes": [schedule.CALENDAR_SCOPE]}}
        replies = [
            {"items": [{"id": "me@example.com", "summary": "Me"},
                       {"id": "club#group", "summary": "Club"}]},
            {"items": [{"id": "1", "summary": "Standup", "description": "secret",
                        "start": {"dateTime": "2031-03-03T15:00:00Z"},
                        "end": {"dateTime": "2031-03-03T16:00:00Z"}}]},
            {"items": [{"id": "2", "summary": "Retreat", "start": {"date": "2031-03-04"},
                        "end": {"date": "2031-03-05"}}]},
        ]
        with mock.patch("mailbox.list_accounts", return_value=[{"id": "gmail-a", "provider": "gmail"}]), \
                mock.patch("mailbox._load_account", return_value=account), \
                mock.patch("mailbox._gmail_token", return_value="tok"), \
                mock.patch.object(schedule, "_google_get", side_effect=replies) as get:
            d = self.client.post("/api/schedule/sync", json={"force": True}).get_json()
        self.assertEqual(d["state"], "synced")
        self.assertEqual(d["count"], 2)
        self.assertIn("club%23group", get.call_args_list[2].args[0])
        raw = schedule.STORE_FILE.read_text(encoding="utf-8")
        self.assertNotIn("secret", raw)
        self.assertNotIn("tok", raw)

    def test_failed_sync_keeps_the_last_good_events(self):
        store = schedule._empty_store()
        store["google"]["events"] = [{"title": "Kept", "all_day": True,
                                      "start": "2031-03-03", "end": "2031-03-04"}]
        schedule._save_store(store)
        before = schedule.revision()
        account = {"id": "gmail-a", "provider": "gmail",
                   "google": {"scopes": [schedule.CALENDAR_SCOPE]}}
        with mock.patch("mailbox.list_accounts", return_value=[{"id": "gmail-a", "provider": "gmail"}]), \
                mock.patch("mailbox._load_account", return_value=account), \
                mock.patch("mailbox._gmail_token", return_value="tok"), \
                mock.patch.object(schedule, "_google_get", side_effect=OSError("down")):
            d = self.client.post("/api/schedule/sync", json={"force": True}).get_json()
        self.assertEqual(d["state"], "error")
        self.assertEqual(schedule.revision(), before)

    def test_vault_revision_carries_the_schedule_fingerprint(self):
        self.assertIn("schedule", self.client.get("/api/vault-revision").get_json())


if __name__ == "__main__":
    unittest.main()
