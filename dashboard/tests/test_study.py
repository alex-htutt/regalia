"""Study queue + prep: one ordered list of what to do next, and background prep
that writes each item (probe, next quest, section plan, practice run) ahead of
time, one job per arc, with bounded retries and a focus limit on active arcs."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("REGALIA_UPDATE_CHECK", "0")
DASHBOARD_DIR = Path(__file__).resolve().parent.parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
import arcs  # noqa: E402
import quests  # noqa: E402
import study  # noqa: E402

PROBE = {"title": "Topic", "items": [
    {"concept": "a", "level": 1, "kind": "choice", "q": "Q1?", "options": ["x", "y"], "answer": 0},
    {"concept": "b", "level": 1, "kind": "choice", "q": "Q2?", "options": ["x", "y"], "answer": 1},
    {"concept": "c", "level": 2, "kind": "recall", "q": "Q3?", "answer": "z"},
]}
PLAN = {"edge": "e", "sections": [{"id": "one", "title": "One"}, {"id": "two", "title": "Two"}],
        "concepts": [
            {"id": "base", "section": "one", "title": "Base", "claim": "b", "known": True},
            {"id": "step", "section": "one", "title": "Step", "claim": "s", "premises": ["base"]},
            {"id": "later", "section": "two", "title": "Later", "claim": "l", "premises": ["step"],
             "outline": True},
        ]}


def _settings(**over):
    vals = {"study_autoprep": True, "study_tier": "", "default_tier": "fast", **over}
    return lambda key, default=None: vals.get(key, default)


class StudyBase(unittest.TestCase):
    def setUp(self):
        self._orig = quests.QUESTS_DIR
        self._tmp = tempfile.TemporaryDirectory()
        quests.QUESTS_DIR = Path(self._tmp.name) / ".quests"
        dashboard_app.app.config["TESTING"] = True
        dashboard_app._STUDY_STATE["last"] = 0.0
        self.client = dashboard_app.app.test_client()

    def tearDown(self):
        quests.QUESTS_DIR = self._orig
        self._tmp.cleanup()

    def _learning(self, title="Arc"):
        a = arcs.create_arc("Learn " + title, title=title)
        arcs.apply_probe(a["id"], PROBE)
        arcs.apply_plan(a["id"], PLAN)
        arcs.act(a["id"], "accept")
        return a["id"]

    def _forge(self, aid, status="active"):
        a, picked = arcs.start_next(aid)
        q = quests.create_quest("brief", title="Q " + aid[-4:], source="arc", arc=aid,
                                concepts=[c["id"] for c in picked])
        arcs.link_quest(aid, q["id"], [c["id"] for c in picked])
        if status != "forging":
            quests.apply_plan(q["id"], {"stages": [{"title": "S1", "minutes": 20, "kind": "learn",
                                                     "concept": picked[0]["id"],
                                                     "checkpoints": ["c1"]}]})
        if status == "complete":
            quests.update_quest(q["id"], status="complete")
        return q["id"]


class PrepCandidateTests(StudyBase):
    def test_learning_arc_without_a_quest_wants_its_next_quest(self):
        aid = self._learning()
        got = arcs.prep_candidates()
        self.assertEqual([(c["arc"], c["kind"]) for c in got], [(aid, "next")])

    def test_open_quest_blocks_the_next_one_and_running_jobs_are_left_alone(self):
        aid = self._learning()
        self._forge(aid)
        self.assertEqual(arcs.prep_candidates(), [])
        other = self._learning("Other")
        arcs.claim_job(other, "plan")
        self.assertEqual(arcs.prep_candidates(), [])

    def test_section_plan_is_prepared_once_the_detailed_part_is_done(self):
        aid = self._learning()
        self._forge(aid, status="complete")
        got = arcs.prep_candidates()
        self.assertEqual([(c["kind"], c["section"]) for c in got], [("section", "two")])

    def test_finished_probe_is_mapped_after_the_grace_period(self):
        a = arcs.create_arc("Goal")
        arcs.apply_probe(a["id"], PROBE)
        ids = [p["id"] for p in arcs.load_arc(a["id"])["probe"]]
        arcs.act(a["id"], "answer", probe=ids[0], choice=0)
        arcs.act(a["id"], "answer", probe=ids[1], choice=0)
        arcs.act(a["id"], "answer", probe=ids[2], text="z")
        later = time.time() + arcs.PLAN_GRACE + 1
        self.assertEqual(arcs.prep_candidates(later), [])                # recall not self-graded
        arcs.act(a["id"], "grade", probe=ids[2], grade="got")
        self.assertEqual(arcs.prep_candidates(), [])                     # still in the grace period
        self.assertEqual([c["kind"] for c in arcs.prep_candidates(later)], ["plan"])
        with mock.patch.object(dashboard_app, "_arc_start") as start:
            dashboard_app._study_start(arcs.prep_candidates(later)[0], "fast")
        self.assertEqual(start.call_args[0][0], dashboard_app._arc_plan_worker)
        self.assertEqual(arcs.load_arc(a["id"])["job"]["kind"], "plan")

    def test_jobs_and_forges_from_a_previous_process_are_recovered(self):
        aid = self._learning()
        arcs.claim_job(aid, "plan")
        q = quests.create_quest("brief", title="Orphan")                  # status forging
        boot = time.time() + 1
        fresh = self._learning("Fresh")
        # A new process (another pid) finds the old one gone.
        with mock.patch.object(dashboard_app, "_PROCESS_START", boot), \
                mock.patch.object(quests.os, "getpid", return_value=-7), \
                mock.patch.object(quests, "_pid_alive", return_value=False), \
                mock.patch.object(dashboard_app, "quest_forge_start") as forge, \
                mock.patch.object(dashboard_app.config, "get", side_effect=_settings()):
            dashboard_app._study_recover()
        job = arcs.load_arc(aid)["job"]
        self.assertTrue(job["interrupted"] and job["error"])
        self.assertTrue(arcs._prep_retry_ok(job, time.time()))           # no 30-min wait
        self.assertIsNone(arcs.load_arc(fresh).get("job"))
        forge.assert_called_once_with(q["id"], "fast")
        self.assertEqual(quests.interrupted_forges(time.time() - 3600), [])  # newer than that boot

    def test_a_second_live_instance_keeps_its_jobs_and_forges(self):
        aid = self._learning()
        arcs.claim_job(aid, "plan")
        q = quests.create_quest("brief", title="Theirs")
        with mock.patch.object(dashboard_app, "_PROCESS_START", time.time() + 1), \
                mock.patch.object(quests.os, "getpid", return_value=-7), \
                mock.patch.object(quests, "_pid_alive", return_value=True), \
                mock.patch.object(dashboard_app, "quest_forge_start") as forge, \
                mock.patch.object(dashboard_app.config, "get", side_effect=_settings()):
            dashboard_app._study_recover()
        self.assertFalse(arcs.load_arc(aid)["job"].get("error"))
        forge.assert_not_called()
        self.assertEqual(quests.load_quest(q["id"])["status"], "forging")

    def test_one_instance_runs_prep(self):
        self.assertTrue(quests.prep_lease())                                  # free: take it
        self.assertTrue(quests.prep_lease())                                  # ours: renew
        path = quests.QUESTS_DIR / ".prep_owner"
        path.write_text(json.dumps({"pid": -7, "ts": time.time()}), encoding="utf-8")
        with mock.patch.object(quests, "_pid_alive", return_value=True):
            self.assertFalse(quests.prep_lease())                             # live holder
            aid = self._learning()
            with mock.patch.object(dashboard_app, "_arc_start") as start, \
                    mock.patch.object(dashboard_app.config, "get", side_effect=_settings()):
                self.assertEqual(dashboard_app._study_prep(throttle=False), [])
            start.assert_not_called()
            self.assertIsNone(arcs.load_arc(aid).get("job"))
            self.assertFalse(quests.prep_lease(handoff=True))                # holder just renewed
            path.write_text(json.dumps({"pid": -7, "ts": time.time() - 120}), encoding="utf-8")
            self.assertFalse(quests.prep_lease())                             # ticker: quiet holder keeps it
            self.assertTrue(quests.prep_lease(handoff=True))                  # user pass: takes it over
            path.write_text(json.dumps({"pid": -7, "ts": time.time() - 3600}), encoding="utf-8")
            self.assertTrue(quests.prep_lease())                              # stopped renewing
        path.write_text(json.dumps({"pid": -7, "ts": time.time()}), encoding="utf-8")
        with mock.patch.object(quests, "_pid_alive", return_value=False):
            self.assertTrue(quests.prep_lease())                              # holder exited
        path.write_text("not json", encoding="utf-8")
        self.assertTrue(quests.prep_lease())                                  # corrupt file

    def test_study_next_tool_follows_the_prep_setting(self):
        import agent
        a = arcs.create_arc("Networks", status="queued")
        arcs.update_arc(a["id"], status="active")                          # active, probe not written
        for on, want in ((False, "[waiting]"), (True, "[preparing]")):
            with mock.patch.object(dashboard_app.config, "get",
                                   side_effect=lambda k, d=None, on=on: on if k == "study_autoprep" else d):
                out = agent._tool_study_next()
            self.assertIn("probe:", out)
            self.assertIn(want, out)

    def test_pid_probe_and_orphan_rule(self):
        self.assertTrue(quests._pid_alive(os.getpid()))
        self.assertFalse(quests._pid_alive(0))
        now = time.time()
        self.assertFalse(quests.orphaned(os.getpid(), now - 60, now))        # ours
        self.assertFalse(quests.orphaned(None, now + 5, now))                # claimed after boot
        self.assertTrue(quests.orphaned(None, now - 60, now))                # no owner recorded
        with mock.patch.object(quests, "_pid_alive", return_value=True):
            self.assertFalse(quests.orphaned(-7, now - 60, now))             # owner alive
            self.assertTrue(quests.orphaned(-7, now - 3 * 3600, now))        # too old: pid reused

    def test_unprobed_active_arc_wants_a_probe_and_queued_arcs_wait(self):
        a = arcs.create_arc("Goal", status="queued")
        self.assertIsNone(a["job"])
        self.assertEqual(arcs.prep_candidates(), [])
        arcs.update_arc(a["id"], status="active")
        self.assertEqual([c["kind"] for c in arcs.prep_candidates()], ["probe"])

    def test_failed_job_retries_after_a_wait_and_only_a_few_times(self):
        aid = self._learning()
        arcs.start_next(aid, tries=1)
        arcs.set_job(aid, "quest", error="model down")
        self.assertEqual(arcs.prep_candidates(), [])                       # too soon
        later = time.time() + arcs.PREP_RETRY + 1
        got = arcs.prep_candidates(now=later)
        self.assertEqual((got[0]["kind"], got[0]["tries"]), ("next", 2))
        arcs.start_next(aid, tries=arcs.PREP_TRIES)
        arcs.set_job(aid, "quest", error="still down")
        self.assertEqual(arcs.prep_candidates(now=later + arcs.PREP_RETRY + 1), [])

    def test_practice_due_and_no_open_run_wants_practice(self):
        import datetime as dt
        aid = self._learning()
        self._forge(aid, status="complete")
        tomorrow = dt.date.today() + dt.timedelta(days=1)
        # The section plan comes first (same arc, one job at a time).
        with mock.patch.object(quests, "_today", return_value=tomorrow):
            self.assertEqual(arcs.prep_candidates()[0]["kind"], "section")
            arcs.apply_plan(aid, {"concepts": [{"id": "later2", "title": "L2", "claim": "x",
                                                "premises": ["step"]}]}, section="two")
            # A ready concept and no open quest: the next quest comes before practice…
            self.assertEqual(arcs.prep_candidates()[0]["kind"], "next")
            # …and once that quest is open, the due practice is next.
            self._forge(aid)
            self.assertEqual(arcs.prep_candidates()[0]["kind"], "practice")

    def test_failed_problem_set_is_not_retried_as_scheduled_practice(self):
        import datetime as dt
        aid = self._learning()
        self._forge(aid, status="complete")
        tomorrow = dt.date.today() + dt.timedelta(days=1)
        later = time.time() + arcs.PREP_RETRY + 1
        with mock.patch.object(quests, "_today", return_value=tomorrow):
            arcs.apply_plan(aid, {"concepts": [{"id": "later2", "title": "L2", "claim": "x",
                                                "premises": ["step"]}]}, section="two")
            self._forge(aid)
            # Control: a failed scheduled run is retried by prep…
            arcs.start_practice(aid)
            arcs.set_job(aid, "practice", error="boom")
            self.assertEqual(arcs.prep_candidates(now=later)[0]["kind"], "practice")
            # …a failed problem set waits for the learner's own retry.
            arcs.clear_job(aid)
            arcs.start_problem_set(aid, "standard", "find")
            arcs.set_job(aid, "practice", error="no web")
            self.assertEqual(arcs.prep_candidates(now=later), [])


class LearnedElsewhereTests(StudyBase):
    def test_other_arcs_known_and_done_concepts_reach_the_probe_prompt(self):
        first = self._learning("First")
        self._forge(first, status="complete")                             # "step" done, "base" known
        second = arcs.create_arc("Second goal", title="Second")
        held = arcs.learned_elsewhere(second["id"])
        self.assertIn("Base: b", held)
        self.assertIn("Step: s", held)
        self.assertNotIn("Later", held)                                   # outline, not learned
        self.assertEqual(arcs.learned_elsewhere(first), "")              # only *other* arcs
        head = "\n".join(dashboard_app._arc_head(arcs.load_arc(second["id"]), elsewhere=True))
        self.assertIn("Already learned in the learner's other arcs", head)
        self.assertNotIn("other arcs", "\n".join(dashboard_app._arc_head(arcs.load_arc(second["id"]))))


class QuestBriefTests(StudyBase):
    def test_new_ground_asks_for_worked_examples_and_known_ground_for_attempts(self):
        a = arcs.create_arc("Goal", title="Fresh")
        arcs.apply_probe(a["id"], PROBE)
        arcs.apply_plan(a["id"], {"concepts": [
            {"id": "one", "title": "One", "claim": "c1"},
            {"id": "two", "title": "Two", "claim": "c2", "premises": ["one"]}]})
        arcs.act(a["id"], "accept")
        full = arcs.load_arc(a["id"])
        brief = arcs.quest_brief(full, [c for c in full["concepts"] if c["id"] == "one"])
        self.assertIn('"first": "example"', brief)
        aid = self._learning()                                            # "base" is known in its section
        full = arcs.load_arc(aid)
        brief = arcs.quest_brief(full, [c for c in full["concepts"] if c["id"] == "step"])
        self.assertIn('attempt-first ("first": "attempt")', brief)
        self.assertNotIn("other learning arcs", brief)                    # only "Fresh" is elsewhere, nothing learned

    def test_brief_offers_concepts_from_other_arcs_to_connect(self):
        self._learning("First")                                           # "base" known there
        a = arcs.create_arc("Goal", title="Second")
        arcs.apply_probe(a["id"], PROBE)
        arcs.apply_plan(a["id"], {"concepts": [{"id": "one", "title": "One", "claim": "c1"}]})
        arcs.act(a["id"], "accept")
        full = arcs.load_arc(a["id"])
        brief = arcs.quest_brief(full, full["concepts"])
        self.assertIn("other learning arcs:\n- Base: b", brief)
        self.assertIn("ONE of that concept stage", brief)


class BridgeTests(StudyBase):
    BIG = {"concepts": [{"id": f"k{i}", "title": f"K{i}", "claim": f"c{i}", "known": True}
                        for i in range(4)] + [{"id": "next", "title": "Next", "claim": "n"}]}

    def _held_arc(self, title, status="active"):
        a = arcs.create_arc("Goal " + title, title=title)
        arcs.apply_probe(a["id"], PROBE)
        arcs.apply_plan(a["id"], self.BIG)
        arcs.act(a["id"], "accept")
        if status != "active":
            arcs.update_arc(a["id"], status=status)
        return a["id"]

    def test_offered_once_two_arcs_hold_enough_then_spaced(self):
        x = self._held_arc("X")
        self.assertIsNone(arcs.bridge_pair([]))                           # one arc isn't a pair
        self._held_arc("Queued", status="queued")
        self.assertIsNone(arcs.bridge_pair([]))                           # queued arcs don't count
        y = self._held_arc("Y")
        pair = arcs.bridge_pair([])
        self.assertEqual(set(pair["arcs"]), {x, y})
        brief = arcs.bridge_brief(pair["arcs"])
        self.assertIn('From "X"', brief)
        self.assertIn("- K0: c0", brief)
        self.assertNotIn("Next", brief)                                   # not held yet
        now = time.time()
        recent = [{"bridge": [x, y], "status": "complete", "created": now - 86400}]
        self.assertIsNone(arcs.bridge_pair(recent, now))                  # too soon
        old = [{"bridge": [x, y], "status": "complete", "created": now - 8 * 86400}]
        self.assertIsNotNone(arcs.bridge_pair(old, now))
        self.assertIsNone(arcs.bridge_pair([dict(old[0], status="active")], now))  # one open

    def test_route_writes_the_bridge_quest_and_queue_lists_it(self):
        self._held_arc("X")
        self._held_arc("Y")
        with mock.patch.object(dashboard_app.config, "get", side_effect=_settings(study_autoprep=False)):
            items = self.client.get("/api/study").get_json()["items"]
            self.assertIn("bridge", [i["kind"] for i in items])
            with mock.patch.object(dashboard_app, "quest_forge_start") as forge:
                d = self.client.post("/api/study/bridge").get_json()
            forge.assert_called_once_with(d["quest"], "fast")
            q = quests.load_quest(d["quest"])
            self.assertEqual(len(q["bridge"]), 2)
            self.assertTrue(q["title"].startswith("Bridge · "))
            self.assertEqual(self.client.post("/api/study/bridge").status_code, 409)   # one at a time
            items = self.client.get("/api/study").get_json()["items"]
            self.assertNotIn("bridge", [i["kind"] for i in items])


class WeekTests(StudyBase):
    def test_counts_concepts_practice_and_reviews_since_a_time(self):
        aid = self._learning()
        before = time.time() - 1
        self._forge(aid, status="complete")                               # "step" done today
        got = arcs.week(before)
        self.assertEqual(got["concepts"], 1)
        self.assertEqual(arcs.week(time.time() + 86400 * 2)["concepts"], 0)
        self.assertEqual(quests.week_reviews(before), {"reviews": 0, "right": 0})
        old = time.time() - 30 * 86400                                    # cleared a month ago,
        self.assertEqual(arcs._done_day({"status": "complete", "updated": time.time(),   # rewritten today
                                         "stages": [{"cleared_at": old}]}).toordinal(),
                         arcs.date.fromtimestamp(old).toordinal())
        with mock.patch.object(dashboard_app.config, "get", side_effect=_settings(study_autoprep=False)):
            week = self.client.get("/api/study").get_json()["week"]
        self.assertEqual(week["concepts"], 1)
        self.assertEqual(set(week), {"concepts", "problems", "right", "reviews", "review_right"})


class SectionRecallTests(StudyBase):
    PLAN4 = {"edge": "e", "sections": [{"id": "one", "title": "One"}, {"id": "two", "title": "Two"}],
             "concepts": [
                 {"id": "base", "section": "one", "title": "Base", "claim": "b", "known": True},
                 {"id": "s1", "section": "one", "title": "S1", "claim": "c1", "premises": ["base"]},
                 {"id": "s2", "section": "one", "title": "S2", "claim": "c2", "premises": ["s1"]},
                 {"id": "s3", "section": "one", "title": "S3", "claim": "c3", "premises": ["s2"]},
                 {"id": "later", "section": "two", "title": "Later", "claim": "l", "premises": ["s3"],
                  "outline": True},
             ]}

    def _finished_section(self):
        a = arcs.create_arc("Goal", title="Recall")
        arcs.apply_probe(a["id"], PROBE)
        arcs.apply_plan(a["id"], self.PLAN4)
        arcs.act(a["id"], "accept")
        for _ in range(4):
            if not any(c["status"] != "known" and c["status"] != "done" and c["section"] == "one"
                       for c in arcs.load_view(a["id"])["concepts"]):
                break
            self._forge(a["id"], status="complete")
        return a["id"]

    def test_offered_the_day_after_a_section_is_finished_and_misses_come_due(self):
        aid = self._finished_section()
        self.assertIsNone(arcs.load_view(aid)["recall_due"])               # finished today: not yet
        tomorrow = arcs.date.fromordinal(arcs.date.today().toordinal() + 1)
        with mock.patch.object(quests, "_today", return_value=tomorrow):
            self.assertEqual(arcs.load_view(aid)["recall_due"], {"section": "one", "title": "One", "n": 4})
            ql = quests.list_quests()
            items = study.queue(ql["quests"], ql["totals"], arcs.list_arcs())["items"]
            rec = [i for i in items if i["kind"] == "recall"]
            self.assertEqual([(i["state"], i["key"]) for i in rec], [("ready", f"recall:{aid}:one")])
            with self.assertRaises(quests.QuestStoreError):
                arcs.act(aid, "section_recall", section="one", text="too short")
            with self.assertRaises(quests.QuestStoreError):
                arcs.act(aid, "section_recall", section="two", text="x" * 40)
            with quests._lock:                                              # practiced: due far ahead
                raw = arcs._read(aid)
                for c in raw["concepts"]:
                    if c["id"] in ("s2", "s3"):
                        c["practice"] = {"step": 3, "due": "2099-01-01"}
                arcs._write(raw)
            out = arcs.act(aid, "section_recall", section="one", text="Everything I remember " * 3,
                           missed=["s2", "base", "bogus", "s2"])
            self.assertEqual(out["missed"], 2)
            stored = arcs.load_arc(aid)
            self.assertEqual(stored["section_recall"]["one"]["missed"], ["s2", "base"])
            by = {c["id"]: c for c in out["arc"]["concepts"]}
            self.assertEqual(by["s2"]["practice_due"], tomorrow.isoformat())   # missed: due today (patched)
            self.assertEqual(by["s3"]["practice_due"], "2099-01-01")           # recalled: schedule kept
            self.assertIsNone(out["arc"]["recall_due"])                         # once per section


class CalibrationTests(StudyBase):
    def test_counts_sure_answers_and_how_many_were_right(self):
        a = arcs.create_arc("Goal", title="Cal")
        arcs.apply_probe(a["id"], PROBE)
        items = arcs.load_arc(a["id"])["probe"]
        choice = [p for p in items if p["kind"] == "choice"]
        arcs.act(a["id"], "answer", probe=choice[0]["id"], choice=choice[0]["answer"], confidence=90)
        arcs.act(a["id"], "answer", probe=choice[1]["id"], choice=(choice[1]["answer"] + 1) % len(choice[1]["options"]),
                 confidence=80)
        arcs.act(a["id"], "answer", probe=items[-1]["id"], dont_know=True, confidence=95)   # not a judgment
        before = time.time() - 60
        self.assertEqual(arcs.calibration(before), {"sure": 2, "sure_right": 1})
        self.assertEqual(arcs.calibration(time.time() + 60), {"sure": 0, "sure_right": 0})
        with mock.patch.object(dashboard_app.config, "get", side_effect=_settings(study_autoprep=False)):
            self.assertEqual(self.client.get("/api/study").get_json()["calibration"], {"sure": 2, "sure_right": 1})


class PromoteTests(StudyBase):
    def test_queued_arcs_start_in_rank_order_while_there_is_room(self):
        self._learning("A")
        q1 = arcs.create_arc("Second", status="queued", rank=2)
        q0 = arcs.create_arc("First", status="queued", rank=1)
        q2 = arcs.create_arc("Third", status="queued", rank=3)
        started = arcs.promote_queued(focus=3)
        self.assertEqual(started, [q0["id"], q1["id"]])
        self.assertEqual(arcs.load_arc(q2["id"])["status"], "queued")
        self.assertEqual(arcs.promote_queued(focus=3), [])


class QueueTests(StudyBase):
    def _queue(self, **kw):
        ql = quests.list_quests()
        return study.queue(ql["quests"], ql["totals"], arcs.list_arcs(), **kw)

    def test_a_failed_probe_says_it_failed(self):
        a = arcs.create_arc("Goal", title="Fails")          # an active arc claims its probe job
        arcs.set_job(a["id"], "probe", error="model down")
        probe = [i for i in self._queue()["items"] if i["kind"] == "probe"][0]
        self.assertEqual((probe["state"], probe["detail"], probe["error"]),
                         ("failed", "Couldn't write the probe", "model down"))

    def test_unwritten_probe_waits_when_prep_is_off(self):
        a = arcs.create_arc("Goal", status="queued")
        arcs.update_arc(a["id"], status="active")                         # promoted, no job
        probe = [i for i in self._queue(autoprep=False)["items"] if i["kind"] == "probe"][0]
        self.assertEqual((probe["state"], probe["detail"]), ("waiting", "Probe not written yet"))
        probe = [i for i in self._queue(autoprep=True)["items"] if i["kind"] == "probe"][0]
        self.assertEqual(probe["state"], "preparing")

    def test_ready_items_first_and_preparing_items_say_so(self):
        aid = self._learning()
        q = self._queue()
        self.assertEqual([(i["kind"], i["state"]) for i in q["items"]], [("next", "preparing")])
        self.assertEqual(self._queue(autoprep=False)["items"][0]["state"], "waiting")
        qid = self._forge(aid)
        items = self._queue()["items"]
        self.assertEqual([(i["kind"], i["quest"]) for i in items], [("quest", qid)])
        self.assertIn("Stage 1 of 1: S1", items[0]["detail"])

    def test_probe_items_and_queued_arcs(self):
        a = arcs.create_arc("Goal", title="Probe me")
        arcs.apply_probe(a["id"], PROBE)
        arcs.create_arc("Later", title="Later arc", status="queued")
        q = self._queue()
        self.assertEqual([(i["kind"], i["state"], i["minutes"]) for i in q["items"]], [("probe", "ready", 3)])
        self.assertEqual([u["title"] for u in q["upcoming"]], ["Later arc"])

    def test_a_probe_goes_before_quests_so_its_plan_is_written_meanwhile(self):
        self._forge(self._learning())
        a = arcs.create_arc("Goal", title="Probe me")
        arcs.apply_probe(a["id"], PROBE)
        self.assertEqual([i["kind"] for i in self._queue()["items"]], ["probe", "quest"])

    def test_a_quest_due_today_goes_first(self):
        aid = self._learning()
        self._forge(aid)
        loose = quests.create_quest("Essay", title="Essay", due=quests._today().isoformat())
        quests.apply_plan(loose["id"], {"stages": [{"title": "Draft", "minutes": 20, "checkpoints": ["x"]}]})
        later = quests.create_quest("Other", title="Other")
        quests.apply_plan(later["id"], {"stages": [{"title": "Go", "minutes": 20, "checkpoints": ["x"]}]})
        items = self._queue(today=quests._today().isoformat())["items"]
        self.assertEqual(items[0]["quest"], loose["id"])


class ScheduleTests(unittest.TestCase):
    def test_ready_learning_items_become_named_study_blocks(self):
        import datetime as dt
        import schedule
        day = dt.date(2031, 3, 4)                                         # a Tuesday, nothing fixed
        store = schedule._empty_store()
        items = [{"state": "ready", "title": "Arc quest", "minutes": 20},
                 {"state": "ready", "title": "Practice", "minutes": 20},
                 {"state": "preparing", "title": "Not yet", "minutes": 20}]
        plan = schedule.plan_day(day, store, [], study=items)
        blocks = [b for b in plan["blocks"] if b["kind"] == "study"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["title"], "Learning · Arc quest")
        self.assertEqual(blocks[0]["detail"], "then Practice")
        heavy = [{"state": "ready", "title": f"T{i}", "minutes": 40} for i in range(3)]
        self.assertEqual(sum(1 for b in schedule.plan_day(day, store, [], study=heavy)["blocks"]
                             if b["kind"] == "study"), 2)
        self.assertFalse([b for b in schedule.plan_day(day, store, [])["blocks"] if b["kind"] == "study"])


class RouteTests(StudyBase):
    def test_route_runs_prep_on_the_study_tier_and_lists_the_queue(self):
        aid = self._learning()
        with mock.patch.object(dashboard_app.config, "get", side_effect=_settings(study_tier="smart")), \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            d = self.client.get("/api/study").get_json()
            self.assertEqual(d["started"], 1)
            args = fake_thread.call_args.kwargs["args"]
            self.assertEqual((args[0], args[3]), (aid, "smart"))           # (aid, a, picked, tier, model)
            self.assertEqual(d["items"][0]["state"], "preparing")
            self.assertEqual(arcs.load_arc(aid)["job"]["kind"], "quest")
            again = self.client.get("/api/study").get_json()                # throttled
            self.assertEqual(again["started"], 0)

    def test_prep_off_starts_nothing(self):
        self._learning()
        with mock.patch.object(dashboard_app.config, "get", side_effect=_settings(study_autoprep=False)), \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            d = self.client.get("/api/study").get_json()
        self.assertEqual(d["started"], 0)
        fake_thread.assert_not_called()
        self.assertEqual(d["items"][0]["state"], "waiting")

    def test_concurrency_cap(self):
        for t in ("A", "B", "C"):
            self._learning(t)
        with mock.patch.object(dashboard_app.config, "get", side_effect=_settings()), \
             mock.patch.object(dashboard_app.threading, "Thread"):
            d = self.client.get("/api/study").get_json()
        self.assertEqual(d["started"], dashboard_app._STUDY_MAX_JOBS)

    def test_forging_quests_count_toward_the_cap(self):
        for t in ("A", "B"):
            self._learning(t)
        quests.create_quest("brief", title="Forging one")                  # status forging
        dashboard_app._STUDY_STATE["last"] = 0.0
        with mock.patch.object(dashboard_app.config, "get", side_effect=_settings()), \
             mock.patch.object(dashboard_app.threading, "Thread"):
            d = self.client.get("/api/study").get_json()
        self.assertEqual(d["started"], dashboard_app._STUDY_MAX_JOBS - 1)

    def test_queue_flag_on_create_skips_the_probe(self):
        with mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            d = self.client.post("/api/arcs", json={"goal": "Later", "queue": True, "rank": 4}).get_json()
        fake_thread.assert_not_called()
        self.assertEqual((d["status"], d["rank"], d["job"]), ("queued", 4, None))



class ArcNotesTests(StudyBase):
    """Learned concepts written into the vault (arc_notes.py)."""

    def _learned(self):
        import arc_notes  # noqa: F401 — imported here so the module is covered by this class
        aid = self._learning("Linear algebra · MIT")
        a, picked = arcs.start_next(aid)
        q = quests.create_quest("brief", title="Step quest", source="arc", arc=aid,
                                concepts=[c["id"] for c in picked])
        arcs.link_quest(aid, q["id"], [c["id"] for c in picked])
        quests.apply_plan(q["id"], {"stages": [{"title": "S1", "minutes": 20, "kind": "learn", "concept": "step",
                                                "checkpoints": ["c1"],
                                                "recall": [{"q": "What is a step?", "a": "One move past base."}]}]})
        k = quests.load_quest(q["id"])["stages"][0]["recall"][0]
        quests.act(q["id"], "recall_attempt", stage=0, recall=k["id"], text="It builds on base.\nOne move.")
        quests.act(q["id"], "recall_grade", stage=0, recall=k["id"], grade="partly")
        quests.update_quest(q["id"], status="complete")
        vault = Path(self._tmp.name) / "vault"
        vault.mkdir()
        return aid, vault

    def test_a_learned_concept_becomes_a_note_in_its_section(self):
        import arc_notes
        aid, vault = self._learned()
        written = arc_notes.sync(vault, "courses")
        course = "courses/linear-algebra"
        note = f"{course}/notes/01-one/step.md"
        self.assertEqual(sorted(written), sorted([note, f"{course}/notes/01-one/01-one.md",
                                                  f"{course}/_context_linear-algebra.md"]))
        text = (vault / note).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\ndate: "))
        self.assertIn("tags: [area/schoolwork, course/linear-algebra, type/reference]", text)
        self.assertIn("> It builds on base.\n> One move.", text)             # the user's own words
        self.assertIn("Answer key · I graded it partly: One move past base.", text)
        self.assertIn("- Base", text)                                        # known premise, no note
        section = (vault / course / "notes/01-one/01-one.md").read_text(encoding="utf-8")
        self.assertIn("[[courses/linear-algebra/notes/01-one/step|Step]]", section)
        self.assertIn("Base · knew it already", section)
        self.assertFalse((vault / course / "notes/02-two").exists())         # nothing learned there
        self.assertEqual(arcs.load_arc(aid)["notes"]["dir"], course)
        self.assertEqual(arc_notes.sync(vault, "courses"), [])               # unchanged: no rewrites

    def test_edited_and_deleted_notes_are_left_alone(self):
        import arc_notes
        aid, vault = self._learned()
        arc_notes.sync(vault, "courses")
        note = vault / "courses/linear-algebra/notes/01-one/step.md"
        note.write_text("my own edit", encoding="utf-8")
        section = vault / "courses/linear-algebra/notes/01-one/01-one.md"
        section.unlink()
        a = arcs.load_arc(aid)
        a["section_recall"] = {"one": {"at": time.time(), "text": "Everything I remember", "missed": []}}
        arcs._write(a)                                                       # would change both notes
        self.assertEqual(arc_notes.sync(vault, "courses"), [])
        self.assertEqual(note.read_text(encoding="utf-8"), "my own edit")
        self.assertFalse(section.exists())

    def test_an_existing_course_folder_and_bad_roots_are_never_written(self):
        import arc_notes
        aid, vault = self._learned()
        (vault / "courses/linear-algebra").mkdir(parents=True)               # the user's own course
        written = arc_notes.sync(vault, "courses")
        self.assertTrue(all(p.startswith("courses/linear-algebra-2/") for p in written))
        self.assertEqual(list((vault / "courses/linear-algebra").iterdir()), [])
        for bad in ("", "../outside", "/abs", "C:/x", "."):
            self.assertEqual(arc_notes.sync(vault, bad), [], bad)
        self.assertFalse((Path(self._tmp.name) / "outside").exists())

    def test_today_never_writes_the_vault_under_testing(self):
        with mock.patch.object(dashboard_app.arc_notes, "sync") as sync:
            self.client.get("/api/study")
        sync.assert_not_called()


if __name__ == "__main__":
    unittest.main()
