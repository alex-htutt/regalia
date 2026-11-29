"""Quest project setup, check evidence and notes (Regalia Code integration).

Covers stacks.py (vault templates), quests.clean_setup / finish evidence /
note / set_setup, and the /api/stacks + /act routes. No model calls.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import quests  # noqa: E402
import stacks  # noqa: E402

VAULT = Path(__file__).resolve().parents[2]

PLAN = {
    "title": "Tokenizer",
    "stages": [
        {"quest": "Write the tokenizer", "kind": "do", "checkpoints": ["Split words", "Run tests"]},
        {"quest": "Handle quotes", "kind": "do", "checkpoints": ["Quoted strings"]},
    ],
    "setup": {
        "stack": "python",
        "checks": [
            {"id": "tests", "name": "pytest", "cmd": "python -m pytest -q", "timeout": 9999},
            {"id": "tests", "cmd": "duplicate is dropped"},
            {"id": "Bad Id!", "cmd": "x"},
            {"id": "multi", "cmd": "echo a\necho b"},
            {"id": "plat", "cmd": {"win32": "dir", "default": "ls"}, "pass": "("},
        ],
        "stages": [{"checks": ["tests", "ghost"], "open": ["src/tok.py", "../etc/passwd", ".git/config"]}],
        "files": [
            {"path": "src/tok.py", "purpose": "tokenizer"},
            {"path": "/abs/path.py", "purpose": "absolute"},
            {"path": ".claude/settings.json", "purpose": "reserved"},
            {"path": "src\\win.py", "purpose": "backslashes normalise"},
        ],
    },
}


class StackTemplates(unittest.TestCase):
    def test_vault_templates_load(self):
        ids = stacks.stack_ids(VAULT)
        for expected in ("python", "cpp", "node", "none"):
            self.assertIn(expected, ids)
        py = stacks.load_stack(VAULT, "python")
        self.assertIn(".vscode/settings.json", py["files"])
        self.assertEqual(json.loads(py["files"][".vscode/settings.json"])["files.autoSave"], "afterDelay")
        self.assertIn("Anthropic.claude-code", py["extensions"])
        self.assertEqual(py["checks"][0]["cmd"]["win32"], ".venv\\Scripts\\python -m pytest -q")
        cpp = stacks.load_stack(VAULT, "cpp")
        self.assertIn("-static-libstdc++ -static-libgcc", cpp["checks"][0]["cmd"])
        self.assertNotIn("TODO", "".join(v for k, v in cpp["files"].items() if not k.endswith(".cpp")))

    def test_stack_ids_are_traversal_safe(self):
        for bad in ("../templates", "PYTHON", "a/b", ""):
            with self.assertRaises(stacks.StackError):
                stacks.load_stack(VAULT, bad)
        with self.assertRaises(stacks.StackError) as e:
            stacks.load_stack(VAULT, "missing-stack")
        self.assertEqual(e.exception.status, 404)

    def test_symlinked_and_large_files_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "templates" / "stacks" / "tiny"
            (base / "files").mkdir(parents=True)
            (base / "stack.json").write_text(json.dumps({"name": "Tiny", "checks": [{"id": "ok", "cmd": "true"}]}))
            (base / "files" / "keep.txt").write_text("hi")
            (base / "files" / "big.txt").write_text("x" * (stacks.MAX_FILE_BYTES + 1))
            loaded = stacks.load_stack(tmp, "tiny")
            self.assertEqual(sorted(loaded["files"]), ["keep.txt"])


class QuestSetupAndEvidence(unittest.TestCase):
    def setUp(self):
        self._orig = quests.QUESTS_DIR
        self._tmp = tempfile.TemporaryDirectory()
        quests.QUESTS_DIR = Path(self._tmp.name) / ".quests"

    def tearDown(self):
        quests.QUESTS_DIR = self._orig
        self._tmp.cleanup()

    def _ready(self, stack_ids=("python",)):
        q = quests.create_quest("Build a tokenizer")
        return quests.apply_plan(q["id"], PLAN, stack_ids=stack_ids)

    def test_setup_is_validated_not_trusted(self):
        setup = self._ready()["setup"]
        self.assertEqual(setup["stack"], "python")
        self.assertEqual([c["id"] for c in setup["checks"]], ["tests", "plat"])
        self.assertEqual(setup["checks"][0]["timeout"], 900)          # clamped
        self.assertEqual(setup["checks"][1]["pass"], "")               # bad regex dropped
        self.assertEqual(setup["checks"][1]["cmd"], {"win32": "dir", "default": "ls"})
        self.assertEqual(setup["stages"], [
            {"checks": ["tests"], "open": ["src/tok.py"]},             # unknown id, traversal, .git dropped
            {"checks": [], "open": []},                                # one row per stage
        ])
        self.assertEqual([f["path"] for f in setup["files"]], ["src/tok.py", "src/win.py"])

    def test_unknown_stack_is_cleared(self):
        self.assertEqual(self._ready(stack_ids=())["setup"]["stack"], "")

    def test_set_setup_uses_server_stack_list(self):
        q = self._ready()
        out = quests.act(q["id"], "set_setup", setup={"stack": "cpp", "checks": [{"id": "build", "cmd": "make"}],
                                                       "stages": [{"checks": ["build"]}]}, stack_ids=["cpp"])
        self.assertEqual(out["quest"]["setup"]["stack"], "cpp")
        self.assertEqual(out["quest"]["setup"]["stages"][0]["checks"], ["build"])

    def test_finish_with_failing_checks_is_unverified(self):
        q = self._ready()
        log = quests.store_file(q["id"], "checks.log", b"1 failed", "text/plain")
        out = quests.act(q["id"], "finish", stage=0, proof="pytest: 1 failed", evidence={
            "summary": "pytest: 1 failed", "passed": True,   # a client claim the rows contradict
            "commit": "abc1234", "dirty": True, "log": log["id"],
            "checks": [{"id": "tests", "name": "pytest", "exit": 1, "passed": False, "ms": 1200}],
        })
        s = out["quest"]["stages"][0]
        self.assertTrue(s["cleared"])
        self.assertIs(s["verified"], False)
        self.assertEqual(s["evidence"]["commit"], "abc1234")
        self.assertEqual(s["evidence"]["log"], log["id"])
        self.assertTrue(out["quest"]["outputs"][-1]["text"].endswith("(unverified)"))
        self.assertEqual(out["award"]["xp"], quests.XP["finish"])     # finishing still pays

    def test_finish_with_passing_checks_is_verified(self):
        q = self._ready()
        out = quests.act(q["id"], "finish", stage=0, proof="pytest: 3 passed", evidence={
            "passed": True, "commit": "not-a-sha", "checks": [{"id": "tests", "exit": 0, "passed": True}]})
        s = out["quest"]["stages"][0]
        self.assertIs(s["verified"], True)
        self.assertEqual(s["evidence"]["commit"], "")
        self.assertFalse(out["quest"]["outputs"][-1]["text"].endswith("(unverified)"))

    def test_finish_without_evidence_leaves_verified_unset(self):
        q = self._ready()
        s = quests.act(q["id"], "finish", stage=0, proof="Looked right")["quest"]["stages"][0]
        self.assertNotIn("verified", s)

    def test_evidence_log_must_belong_to_the_quest(self):
        q = self._ready()
        with self.assertRaises(quests.QuestStoreError):
            quests.act(q["id"], "finish", stage=0, proof="ok tests", evidence={"log": "r_000000000000", "checks": []})
        self.assertFalse(quests.load_quest(q["id"])["stages"][0]["cleared"])

    def test_note_records_output_without_xp(self):
        q = self._ready()
        out = quests.act(q["id"], "note", text="Claude session: 2 files changed", source="Claude Code!")
        self.assertIsNone(out["award"])
        self.assertEqual(out["quest"]["xp"], 0)
        self.assertEqual(out["quest"]["outputs"][-1]["source"], "claudecode")
        with self.assertRaises(quests.QuestStoreError):
            quests.act(q["id"], "note", text="")


class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app
        cls.app = app
        cls.client = app.app.test_client()

    def setUp(self):
        self._orig = quests.QUESTS_DIR
        self._tmp = tempfile.TemporaryDirectory()
        quests.QUESTS_DIR = Path(self._tmp.name) / ".quests"

    def tearDown(self):
        quests.QUESTS_DIR = self._orig
        self._tmp.cleanup()

    def test_stack_routes(self):
        listed = self.client.get("/api/stacks").get_json()["stacks"]
        self.assertTrue(any(s["id"] == "python" for s in listed))
        self.assertEqual(self.client.get("/api/stacks/PYTHON").status_code, 400)
        self.assertEqual(self.client.get("/api/stacks/..%2Fx").status_code, 404)   # never routed
        self.assertEqual(self.client.get("/api/stacks/node").get_json()["checks"][0]["cmd"], "node --test")

    def test_act_route_passes_evidence_and_server_stack_ids(self):
        q = quests.create_quest("Build a tokenizer")
        quests.apply_plan(q["id"], PLAN, stack_ids=["python"])
        r = self.client.post(f"/api/quests/{q['id']}/act", json={
            "action": "set_setup", "setup": {"stack": "evil"}, "stack_ids": ["evil"]})
        self.assertEqual(r.get_json()["quest"]["setup"]["stack"], "")
        r = self.client.post(f"/api/quests/{q['id']}/act", json={
            "action": "finish", "stage": 0, "proof": "tests fail",
            "evidence": {"passed": False, "checks": [{"id": "t", "exit": 1, "passed": False}]}})
        self.assertIs(r.get_json()["quest"]["stages"][0]["verified"], False)

    def test_forge_prompt_mentions_setup(self):
        self.assertIn('"setup"', self.app.QUEST_FORGE_SYSTEM)
        self.assertIn("never put code", self.app.QUEST_FORGE_SYSTEM)


class QuestProjects(unittest.TestCase):
    """quest_projects.py + POST /api/quests/<qid>/project: arc-grouped skeletons."""

    @classmethod
    def setUpClass(cls):
        import app
        import arcs
        cls.app, cls.arcs = app, arcs
        cls.client = app.app.test_client()

    def setUp(self):
        import shutil
        from unittest import mock
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self._tmp.name) / "vault"
        shutil.copytree(VAULT / "templates" / "stacks", self.vault / "templates" / "stacks")
        self._orig = quests.QUESTS_DIR
        quests.QUESTS_DIR = Path(self._tmp.name) / ".quests"
        self._patches = [mock.patch.object(self.app, "VAULT_ROOT", self.vault),
                         mock.patch.object(self.app.dashboard_instances, "_url", "http://127.0.0.1:5999")]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        quests.QUESTS_DIR = self._orig
        self._tmp.cleanup()

    def _quest(self, plan=PLAN, **kw):
        q = quests.create_quest("Build a tokenizer", **kw)
        return quests.apply_plan(q["id"], plan, stack_ids=stacks.stack_ids(self.vault))

    def _project(self, q):
        return self.client.post(f"/api/quests/{q['id']}/project").get_json()

    def test_standalone_skeleton(self):
        q = self._quest(course="CS 101")
        out = self._project(q)
        self.assertEqual(out["path"], "quests/cs-101/tokenizer")
        base = self.vault / out["path"]
        for rel in ("QUEST.md", "src/tok.py", "requirements.txt", ".vscode/extensions.json",
                    ".regalia/checks.json", ".regalia/quest.json"):
            self.assertTrue((base / rel).is_file(), rel)
        stub = (base / "src/tok.py").read_text(encoding="utf-8")
        self.assertTrue(all(line.startswith("#") for line in stub.splitlines()))   # TODOs, no code
        checks = json.loads((base / ".regalia/checks.json").read_text(encoding="utf-8"))
        self.assertEqual(checks["stages"][0], {"index": 0, "title": "Write the tokenizer",
                                               "checks": ["tests"], "open": ["src/tok.py"]})
        marker = json.loads((base / ".regalia/quest.json").read_text(encoding="utf-8"))
        self.assertEqual((marker["questId"], marker["dashboardUrl"]), (q["id"], "http://127.0.0.1:5999"))
        self.assertEqual(quests.list_quests()["quests"][0]["project"], out["path"])

    def test_folder_name_uses_first_title_part_and_caps_length(self):
        import quest_projects
        name = quest_projects.folder_name(
            "Text becomes subword token IDs · BPE merges · Vocabulary size trade-offs")
        self.assertEqual(name, "text-becomes-subword-token-ids")
        long = quest_projects.folder_name("Implement a streaming byte pair encoding tokenizer in pure Python")
        self.assertLessEqual(len(long), quest_projects.FOLDER_NAME_LIMIT)
        self.assertEqual(long, "implement-a-streaming-byte-pair-encoding")   # cut at a word boundary
        self.assertEqual(quest_projects.folder_name("A" * 60), "a" * 40)    # no boundary: hard cap

    def test_idempotent_and_never_overwrites(self):
        q = self._quest()
        base = self.vault / self._project(q)["path"]
        (base / "src/tok.py").write_text("my work\n", encoding="utf-8")
        (base / "QUEST.md").unlink()
        again = self._project(q)
        self.assertEqual((again["created"], again["written"]), (False, ["QUEST.md"]))
        self.assertEqual((base / "src/tok.py").read_text(encoding="utf-8"), "my work\n")
        self.assertEqual(self._project(self._quest())["path"], "quests/standalone/tokenizer-2")

    def test_arc_quests_share_a_numbered_folder_and_index(self):
        a = self.arcs.create_arc("Learn to build a compiler", title="Compilers from scratch")
        p1 = self._project(self._quest(arc=a["id"]))["path"]
        self.arcs.update_arc(a["id"], title="Renamed")       # siblings keep the folder
        p2 = self._project(self._quest(arc=a["id"]))["path"]
        self.assertEqual((p1, p2), ("quests/compilers-from-scratch/01-tokenizer",
                                    "quests/compilers-from-scratch/02-tokenizer"))
        index = self.vault / "quests/compilers-from-scratch/README.md"
        self.assertIn("[02-tokenizer](02-tokenizer/QUEST.md)", index.read_text(encoding="utf-8"))
        index.write_text("# mine\n", encoding="utf-8")         # user edits stop regeneration
        self._project(self._quest(arc=a["id"]))
        self.assertEqual(index.read_text(encoding="utf-8"), "# mine\n")
        b = self.arcs.create_arc("Another", title="Compilers from scratch")
        self.assertEqual(self._project(self._quest(arc=b["id"]))["path"],
                         f"quests/compilers-from-scratch-{b['id'][2:8]}/01-tokenizer")

    def test_refusals(self):
        import quest_projects as qp
        f = quests.create_quest("still forging")
        self.assertEqual(self.client.post(f"/api/quests/{f['id']}/project").status_code, 409)
        for bad in ("projects/x/y", "quests/x", "quests/../../etc", "quests/a/.."):
            with self.assertRaises(qp.ProjectError):
                qp.resolve(self.vault, bad)

    def test_forge_worker_scaffolds_code_quests_only(self):
        from unittest import mock
        code, essay = quests.create_quest("Build a tokenizer"), quests.create_quest("Write an essay")
        prose = {"title": "Essay", "stages": [{"quest": "Write it", "checkpoints": ["Draft"]}],
                 "setup": {"stack": "none"}}
        for q, plan in ((code, PLAN), (essay, prose)):
            with mock.patch.object(self.app.router, "chat", return_value={"reply": json.dumps(plan)}):
                self.app._quest_forge_worker(q["id"], "fast", None)
        self.assertEqual(quests.load_quest(code["id"])["project"]["path"], "quests/standalone/tokenizer")
        self.assertNotIn("project", quests.load_quest(essay["id"]))


if __name__ == "__main__":
    unittest.main()
