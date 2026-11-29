"""Conversations keep their work area; live map attribution follows real paths."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("REGALIA_UPDATE_CHECK", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import chats


class ChatAreaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name)
        self.root = self.scratch / "vault"
        for folder in ("projects/parser/src", "projects/parser-other", "research", ".private", "dist"):
            (self.root / folder).mkdir(parents=True)
        (self.root / "note.md").write_text("# Note", encoding="utf-8")
        for target, name, value in [(app, "VAULT_ROOT", self.root),
                                    (chats, "CHATS_DIR", self.scratch / "chats"),
                                    (app, "_CHAT_STREAMS", {}), (app, "_RUNS", {})]:
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.client = app.app.test_client()

    def create(self, area=""):
        response = self.client.post("/api/chats", json={"area": area})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def test_area_persists_and_parent_includes_descendants_only(self):
        parent = self.create("projects/parser")
        child = self.create("projects/parser/src")
        self.create("projects/parser-other")
        self.create()
        parent["messages"] = [{"role": "user", "content": "Parser work"}]
        self.client.put("/api/chats/" + parent["id"], json=parent)
        loaded = self.client.get("/api/chats/" + parent["id"]).get_json()
        self.assertEqual(loaded["area"], "projects/parser")
        listed = self.client.get("/api/chats?area=projects/parser").get_json()["chats"]
        self.assertEqual({item["id"] for item in listed}, {parent["id"], child["id"]})
        self.assertEqual(len(self.client.get("/api/chats?area=").get_json()["chats"]), 1)
        self.assertIsInstance(listed[0]["messages"], int)

    def test_move_chat_and_older_client_preserves_assignment(self):
        obj = self.create("projects/parser")
        obj["area"] = "research"
        self.assertEqual(self.client.put("/api/chats/" + obj["id"], json=obj).status_code, 200)
        del obj["area"]
        saved = self.client.put("/api/chats/" + obj["id"], json=obj).get_json()
        self.assertEqual(saved["area"], "research")
        obj["area"] = ""
        self.assertEqual(self.client.put("/api/chats/" + obj["id"], json=obj).get_json()["area"], "")

    def test_legacy_chats_remain_general_without_rewriting_history(self):
        obj = self.create()
        del obj["area"], obj["vault"]
        chats._chat_path(obj["id"]).write_text(json.dumps(obj), encoding="utf-8")
        meta = self.client.get("/api/chats").get_json()["chats"][0]
        self.assertEqual(meta["area"], "")
        self.assertNotIn("area", chats.load_chat(obj["id"]))

    def test_assignments_refuse_outside_hidden_missing_and_non_folders(self):
        for value in ("../escape", "/projects", "C:/Windows", "projects/../research",
                      "projects//parser", ".private", "dist", "note.md", "missing", [], None):
            with self.subTest(value=value):
                self.assertEqual(self.client.post("/api/chats", json={"area": value}).status_code, 400)
        obj = self.create()
        obj["area"] = "../escape"
        self.assertEqual(self.client.put("/api/chats/" + obj["id"], json=obj).status_code, 400)

    def test_removed_area_keeps_transcript_and_can_be_reassigned(self):
        obj = self.create("projects/parser/src")
        (self.root / obj["area"]).rmdir()
        obj["messages"] = [{"role": "user", "content": "Continue"}]
        self.assertEqual(self.client.put("/api/chats/" + obj["id"], json=obj).status_code, 200)
        obj["area"] = "research"
        self.assertEqual(self.client.put("/api/chats/" + obj["id"], json=obj).status_code, 200)

    def test_vault_switch_does_not_attach_existing_chats_to_another_vault(self):
        obj = self.create("projects/parser")
        with mock.patch.object(app, "VAULT_ROOT", self.scratch / "other-vault"):
            self.assertEqual(self.client.get("/api/chats").get_json()["chats"], [])
            self.assertEqual(self.client.get("/api/chats/" + obj["id"]).status_code, 404)
            response = self.client.post("/api/chat/stream", json={
                "messages": [{"role": "user", "content": "Hello"}], "chat_id": obj["id"]})
            self.assertEqual(response.status_code, 404)

    def test_stream_uses_persisted_area_and_supplies_folder_context(self):
        obj = self.create("projects/parser")
        with mock.patch.object(app.threading, "Thread") as thread:
            response = self.client.post("/api/chat/stream", json={
                "messages": [{"role": "user", "content": "Hello"}], "tier": "fast",
                "chat_id": obj["id"], "area": "research", "edit": False})
        self.assertEqual(response.status_code, 200)
        run = app._CHAT_STREAMS[response.get_json()["run_id"]]
        self.assertEqual(run["area"], "projects/parser")
        self.assertEqual(run["chat_id"], obj["id"])
        args = thread.call_args.kwargs["args"]
        self.assertIn("projects/parser", args[2])
        self.assertTrue(args[5])  # every chat can edit the vault, even if a client sends edit: false

    def test_activity_tracks_edits_outside_chat_home_and_clears_when_done(self):
        obj = self.create("projects/parser")
        run = {"id": "live", "status": "running", "chat_id": obj["id"], "area": obj["area"],
               "tier": "chatgpt", "title": "Parser", "steps": [
                   {"type": "tool", "tool": "Read", "input": {"file_path": "note.md"}},
                   {"type": "tool", "tool": "Files", "input": {"paths": ["research/a.md", "research/b.md"]}},
                   {"type": "tool", "tool": "Write", "input": {"file_path": "../outside.md"}}]}
        app._CHAT_STREAMS["live"] = run
        with mock.patch.object(app.dispatches, "list_dispatches", return_value=[]):
            activity = self.client.get("/api/vault-activity").get_json()["activities"][0]
            self.assertEqual(activity["scope"], obj["area"])
            self.assertEqual(activity["editing_paths"], ["research/a.md", "research/b.md"])
            self.assertEqual(activity["chat_id"], obj["id"])
            run["status"] = "done"
            self.assertEqual(self.client.get("/api/vault-activity").get_json()["activities"], [])

    def test_reading_and_thinking_never_report_edits(self):
        events = [{"type": "think", "text": "I will edit research/a.md"},
                  {"type": "tool", "tool": "Read", "input": {"file_path": "research/a.md"}}]
        self.assertEqual(app._activity_edit_paths(events, ""), [])

    def test_codex_completion_keeps_each_changed_file(self):
        app._CHAT_STREAMS["codex"] = {"id": "codex", "status": "running", "steps": [], "started": "now"}
        events = [{"type": "item.completed", "item": {"type": "file_change", "changes": [
            {"path": "research/a.md"}, {"path": "projects/parser/src/main.py"}]}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}}]
        with mock.patch.object(app.router, "codex_chat_stream", return_value=iter(events)):
            app._chat_stream_worker("codex", [{"role": "user", "content": "Build"}],
                                    None, None, [], False, "chatgpt")
        self.assertEqual(app._activity_edit_paths(app._CHAT_STREAMS["codex"]["steps"], ""),
                         ["projects/parser/src/main.py", "research/a.md"])


if __name__ == "__main__":
    unittest.main()
