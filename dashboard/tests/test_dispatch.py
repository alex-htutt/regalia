"""Focused tests for custom agents, group planning, and review-gated dispatches."""

from __future__ import annotations

import os
import shutil
import subprocess
import io
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("REGALIA_UPDATE_CHECK", "0")
DASHBOARD_DIR = Path(__file__).resolve().parent.parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

import agent  # noqa: E402
import app as dashboard_app  # noqa: E402
import dispatch_engine  # noqa: E402
import dispatch_workspace  # noqa: E402
import dispatches  # noqa: E402


def _definition(**overrides):
    value = {
        "name": "Test researcher",
        "instructions": "Research the assigned question and cite evidence.",
        "profile": "research",
        "capabilities": ["vault_read", "web"],
        "tier": "fast",
    }
    value.update(overrides)
    return value


class DispatchDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = dispatches.DB_PATH
        self.old_attach_root = dispatches.ATTACH_ROOT
        self.old_upload_root = dashboard_app.ATTACH_DIR
        dispatches.DB_PATH = Path(self.tmp.name) / "dispatch.sqlite3"
        dispatches.ATTACH_ROOT = Path(self.tmp.name) / "dispatch-attachments"
        dashboard_app.ATTACH_DIR = Path(self.tmp.name) / "uploads"
        dispatches._init()
        dashboard_app.app.config["TESTING"] = True
        self.client = dashboard_app.app.test_client()

    def tearDown(self):
        dispatches.DB_PATH = self.old_db
        dispatches.ATTACH_ROOT = self.old_attach_root
        dashboard_app.ATTACH_DIR = self.old_upload_root
        self.tmp.cleanup()

    def test_custom_agent_round_trip(self):
        created = self.client.post("/api/agent-definitions", json=_definition())
        self.assertEqual(created.status_code, 201)
        agent_id = created.get_json()["id"]
        listed = self.client.get("/api/agent-definitions").get_json()["agents"]
        self.assertEqual([item["id"] for item in listed], [agent_id])
        updated = self.client.put(
            f"/api/agent-definitions/{agent_id}",
            json=_definition(name="Updated researcher"),
        )
        self.assertEqual(updated.get_json()["name"], "Updated researcher")

    def test_priority_is_required(self):
        response = self.client.post(
            "/api/dispatches", json={"kind": "group", "goal": "Large task"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Fast, Balanced, or Best", response.get_json()["error"])

    def test_group_starts_with_clarification(self):
        response = self.client.post(
            "/api/dispatches",
            json={"kind": "group", "goal": "Build and research a feature", "priority": "balanced"},
        )
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(data["state"], "clarifying")
        self.assertEqual(data["messages"][-1]["role"], "assistant")

    def test_invalid_single_does_not_leave_orphan_dispatch(self):
        response = self.client.post(
            "/api/dispatches",
            json={"kind": "single", "goal": "Do work", "priority": "fast"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(dispatches.list_dispatches(), [])

    def test_uploaded_attachment_is_bound_to_dispatch_without_leaking_path(self):
        upload = self.client.post(
            "/api/dispatches/upload",
            data={"file": (io.BytesIO(b"source material"), "brief.md")},
            content_type="multipart/form-data",
        )
        self.assertEqual(upload.status_code, 200)
        handle = upload.get_json()

        response = self.client.post("/api/dispatches", json={
            "kind": "group", "goal": "Use the brief", "priority": "balanced",
            "attachments": [handle],
        })

        self.assertEqual(response.status_code, 201)
        public = response.get_json()
        self.assertEqual(public["attachments"][0]["name"], "brief.md")
        self.assertNotIn("path", public["attachments"][0])
        internal = dispatches.get_dispatch(public["id"])["attachments"][0]
        stored = Path(internal["path"])
        self.assertEqual(stored.read_bytes(), b"source material")
        self.client.delete(f"/api/dispatches/{public['id']}")
        self.assertFalse(stored.exists())

    def test_invalid_attachment_handle_does_not_create_dispatch(self):
        response = self.client.post("/api/dispatches", json={
            "kind": "group", "goal": "Use a file", "priority": "fast",
            "attachments": [{"id": "../../outside.md", "name": "outside.md"}],
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("invalid", response.get_json()["error"])
        self.assertEqual(dispatches.list_dispatches(), [])


class PlanValidationTests(unittest.TestCase):
    def setUp(self):
        self.group = {"kind": "group", "priority": "balanced", "scope": "", "goal": "goal"}

    @mock.patch("dispatch_engine._tier_available", return_value=True)
    def test_group_requires_two_workers(self, _available):
        with self.assertRaisesRegex(dispatch_engine.DispatchError, "2-8"):
            dispatch_engine.normalize_plan(self.group, {
                "workers": [{"id": "only", "objective": "Do everything", "tier": "fast"}],
            })

    @mock.patch("dispatch_engine._tier_available", return_value=True)
    def test_dependency_cycles_are_rejected(self, _available):
        with self.assertRaisesRegex(dispatch_engine.DispatchError, "cycle"):
            dispatch_engine.normalize_plan(self.group, {"workers": [
                {"id": "a", "objective": "A", "depends_on": ["b"], "tier": "fast"},
                {"id": "b", "objective": "B", "depends_on": ["a"], "tier": "fast"},
            ]})

    @mock.patch("dispatch_engine._tier_available", return_value=True)
    def test_mixed_file_and_mail_writes_are_rejected(self, _available):
        with self.assertRaisesRegex(dispatch_engine.DispatchError, "separate workers"):
            dispatch_engine.normalize_plan(self.group, {"workers": [
                {"id": "mixed", "objective": "Write and draft", "tier": "fast",
                 "capabilities": ["code_write", "inbox_draft"]},
                {"id": "review", "objective": "Review", "tier": "fast"},
            ]})

    @mock.patch("dispatch_engine._tier_available", return_value=True)
    def test_file_and_mail_writers_need_separate_dispatches(self, _available):
        with self.assertRaisesRegex(dispatch_engine.DispatchError, "separate dispatches"):
            dispatch_engine.normalize_plan(self.group, {"workers": [
                {"id": "code", "objective": "Edit code", "tier": "fast",
                 "capabilities": ["code_write"]},
                {"id": "mail", "objective": "Draft update", "tier": "fast",
                 "capabilities": ["inbox_draft"]},
            ]})


class ReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = dispatches.DB_PATH
        self.old_work = dispatch_workspace.WORK_ROOT
        dispatches.DB_PATH = Path(self.tmp.name) / "dispatch.sqlite3"
        dispatch_workspace.WORK_ROOT = Path(self.tmp.name) / "work"
        dispatches._init()

    def tearDown(self):
        dispatches.DB_PATH = self.old_db
        dispatch_workspace.WORK_ROOT = self.old_work
        self.tmp.cleanup()

    def test_copy_workspace_changes_only_on_apply(self):
        source = Path(self.tmp.name) / "source"
        source.mkdir()
        (source / "note.txt").write_text("before", encoding="utf-8")
        ws = dispatch_workspace.prepare_worker("d_" + "1" * 32, "worker", source)
        (ws.root / "note.txt").write_text("after", encoding="utf-8")
        artifact = dispatch_workspace.collect_artifact(ws)
        self.assertEqual((source / "note.txt").read_text(encoding="utf-8"), "before")
        dispatch_workspace.apply_artifact(artifact)
        self.assertEqual((source / "note.txt").read_text(encoding="utf-8"), "after")

    def test_copy_workspace_detects_source_conflict(self):
        source = Path(self.tmp.name) / "source"
        source.mkdir()
        target = source / "note.txt"
        target.write_text("before", encoding="utf-8")
        ws = dispatch_workspace.prepare_worker("d_" + "2" * 32, "worker", source)
        (ws.root / "note.txt").write_text("worker", encoding="utf-8")
        artifact = dispatch_workspace.collect_artifact(ws)
        target.write_text("user edit", encoding="utf-8")
        with self.assertRaisesRegex(dispatch_workspace.WorkspaceError, "changed after dispatch"):
            dispatch_workspace.apply_artifact(artifact)

    def _git_repo(self, name):
        repo = Path(self.tmp.name) / name
        repo.mkdir()
        run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
        run("init", "-q")
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "t")
        return repo, run

    def test_git_worker_handles_scope_unignored_only_in_working_tree(self):
        # HEAD's .gitignore ignores the scope; the uncommitted one tracks it.
        repo, run = self._git_repo("repo-ignored")
        (repo / ".gitignore").write_text("game/\n", encoding="utf-8")
        run("add", ".gitignore")
        run("commit", "-q", "-m", "init")
        (repo / ".gitignore").write_text("game/big/\n", encoding="utf-8")
        (repo / "game" / "big").mkdir(parents=True)
        (repo / "game" / "note.md").write_text("before", encoding="utf-8")
        (repo / "game" / "big" / "video.bin").write_text("skip", encoding="utf-8")

        ws = dispatch_workspace.prepare_worker("d_" + "4" * 32, "writer", repo / "game")
        self.assertEqual(ws.kind, "git")
        self.assertFalse((ws.root / "big" / "video.bin").exists())
        (ws.root / "note.md").write_text("after", encoding="utf-8")
        (ws.root / "new.md").write_text("fresh", encoding="utf-8")
        artifact = dispatch_workspace.collect_artifact(ws)
        self.assertEqual(sorted(artifact["files"]), ["game/new.md", "game/note.md"])
        dispatch_workspace.cleanup_dispatch("d_" + "4" * 32, repo)

    def test_git_worker_retries_over_stale_worktree_registration(self):
        repo, run = self._git_repo("repo-stale")
        (repo / "note.md").write_text("x", encoding="utf-8")
        run("add", "note.md")
        run("commit", "-q", "-m", "init")
        dispatch_id = "d_" + "5" * 32
        dispatch_workspace.prepare_worker(dispatch_id, "writer", repo)
        # A crashed attempt: folder deleted, registration left behind.
        shutil.rmtree(dispatch_workspace.WORK_ROOT / dispatch_id / "writer")
        ws = dispatch_workspace.prepare_worker(dispatch_id, "writer", repo)
        self.assertTrue((ws.root / "note.md").is_file())
        dispatch_workspace.cleanup_dispatch(dispatch_id, repo)

    def test_staged_attachment_is_removed_before_artifact_collection(self):
        source = Path(self.tmp.name) / "source-with-input"
        source.mkdir()
        (source / "note.txt").write_text("before", encoding="utf-8")
        attached = Path(self.tmp.name) / "brief.txt"
        attached.write_text("read me", encoding="utf-8")
        ws = dispatch_workspace.prepare_worker("d_" + "3" * 32, "worker", source)

        staged = dispatch_workspace.stage_attachments(ws, [{
            "path": str(attached), "name": "brief.txt", "mime": "text/plain",
        }])
        self.assertEqual(staged[0].read_text(encoding="utf-8"), "read me")
        (ws.root / "note.txt").write_text("after", encoding="utf-8")
        dispatch_workspace.remove_staged_attachments(ws)
        artifact = dispatch_workspace.collect_artifact(ws)

        self.assertEqual(artifact["files"], ["note.txt"])
        self.assertNotIn("regalia_dispatch_inputs", artifact["preview"])

    def test_read_worker_receives_attachment_inside_isolated_scope(self):
        source = Path(self.tmp.name) / "worker-source"
        source.mkdir()
        (source / "existing.txt").write_text("original", encoding="utf-8")
        attached = Path(self.tmp.name) / "requirements.md"
        attached.write_text("must be offline", encoding="utf-8")
        obj = dispatches.create_dispatch({
            "kind": "single", "goal": "Review requirements", "priority": "fast",
        })
        worker = {
            "id": "reader", "title": "Reader", "objective": "Review the input",
            "instructions": "Read carefully.", "complexity": "simple",
            "capabilities": ["code_read"], "scope": "", "tier": "fast",
            "model": "", "depends_on": [], "approved_checks": [],
            "status": "pending", "result": None, "error": None, "artifact": None,
        }
        dispatches.mutate_dispatch(obj["id"], lambda current: {
            **current, "workers": [worker],
        })
        seen = {}

        def fake_run(_agent_id, task, **kwargs):
            seen["task"] = task
            seen["root"] = kwargs["scope_override"].root
            inputs = list(seen["root"].glob(".regalia_dispatch_inputs/*"))
            seen["content"] = inputs[0].read_text(encoding="utf-8")
            return {"reply": "reviewed", "steps": []}

        scope = agent.AccessScope("vault", source, "vault root", False, ())
        with mock.patch("dispatch_engine.agent.resolve_scope", return_value=scope), \
             mock.patch("dispatch_engine.agent.run_agent", side_effect=fake_run):
            result, artifact = dispatch_engine._run_worker(
                obj["id"], worker, threading.Event(), [],
                [{"path": str(attached), "name": "requirements.md", "mime": "text/markdown"}],
            )

        self.assertEqual(result["reply"], "reviewed")
        self.assertIsNone(artifact)
        self.assertEqual(seen["content"], "must be offline")
        self.assertIn("read-only input files", seen["task"])
        self.assertFalse(seen["root"].exists())
        self.assertFalse((source / ".regalia_dispatch_inputs").exists())

    @mock.patch("dispatch_engine.dispatch_workspace.cleanup_dispatch")
    @mock.patch("dispatch_engine.mailbox.create_draft", return_value={"id": "draft-1"})
    def test_email_draft_is_created_only_when_applied(self, create_draft, _cleanup):
        obj = dispatches.create_dispatch({"kind": "single", "goal": "Draft reply", "priority": "fast"})
        draft = {"account_id": "gmail_x", "to": "person@example.com", "subject": "Hello", "body": "Draft body"}
        dispatches.mutate_dispatch(obj["id"], lambda current: {
            **current, "state": "awaiting_apply",
            "artifacts": [{"kind": "email_drafts", "drafts": [draft], "has_changes": True}],
        })
        self.assertEqual(create_draft.call_count, 0)
        result = dispatch_engine.apply(obj["id"])
        self.assertTrue(result["applied"])
        create_draft.assert_called_once()

    @mock.patch("dispatch_engine._tier_available", return_value=False)
    def test_launch_rejects_unavailable_assignment(self, _available):
        obj = dispatches.create_dispatch({"kind": "single", "goal": "Research", "priority": "fast"})
        with mock.patch("dispatch_engine._choose_worker_tier", return_value="fast"):
            dispatch_engine.configure_single(obj["id"], _definition())
        with self.assertRaisesRegex(dispatch_engine.DispatchError, "unavailable tier"):
            dispatch_engine.launch(obj["id"])


class StagedDraftToolTests(unittest.TestCase):
    @mock.patch("agent.mailbox.create_draft")
    def test_stage_tool_has_no_mailbox_side_effect(self, create_draft):
        result = agent._tool_stage_email_draft(
            account_id="gmail_x", to="person@example.com", subject="Hi", body="Review me",
        )
        self.assertIn("NOT been saved", result)
        create_draft.assert_not_called()

    def test_dispatch_definition_uses_staged_tool(self):
        spec = agent.spec_from_definition({
            "name": "Draft assistant", "instructions": "Prepare drafts.",
            "capabilities": ["inbox_read", "inbox_draft"], "tier": "fast",
        })
        self.assertIn("stage_email_draft", spec["tools"])
        self.assertNotIn("draft_email", spec["tools"])


if __name__ == "__main__":
    unittest.main()
