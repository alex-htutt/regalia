"""Smoke tests — the trust floor for unattended automation.

First tests in the repo (PRODUCT_VISION.md, Horizon 1, Theme ③). Pure stdlib
`unittest` so they add no dependency, per dashboard/CLAUDE.md's no-new-deps rule.
They pin down two things the rest of the roadmap leans on before we let agents
run unattended on a schedule:

  1. Every read-only endpoint still returns 200 with well-formed JSON.
  2. The vault-confined agent tools refuse to escape the vault (path traversal),
     and the folder browser does too.

Run from the dashboard/ folder:
    python -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import time
import unittest
import urllib.error
from unittest import mock
from pathlib import Path

# Keep the launch-time update check off during tests — importing app runs it, and
# it must never make a real network call from the smoke suite. (Set before the
# app import below so updater.startup() sees it.)
os.environ.setdefault("REGALIA_UPDATE_CHECK", "0")

# Make app.py / agent.py importable no matter where the tests run from.
DASHBOARD_DIR = Path(__file__).resolve().parent.parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))


def _module_available(name: str) -> bool:
    """Return whether an optional nested module is importable without collecting it."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ModuleNotFoundError, AttributeError, ValueError):
        return False

import agent  # noqa: E402
import app as dashboard_app  # noqa: E402
import chats  # noqa: E402
import email_sources  # noqa: E402
import mailbox  # noqa: E402
import opportunities  # noqa: E402
import router  # noqa: E402
import updater  # noqa: E402
import version  # noqa: E402


class RouteSmokeTests(unittest.TestCase):
    """Every read-only endpoint returns 200 and the expected JSON shape."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def test_index_renders(self):
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_index_includes_vault_graph_shell_and_local_d3(self):
        body = self.client.get("/").get_data(as_text=True)
        for marker in ('id="vault-graph"', 'id="vault-tree"', 'id="vault-inspector"',
                       '/static/d3.v7.9.0.min.js', '/static/icon-anthropic.svg',
                       '/static/icon-openai.svg', "fetch('/api/vault-activity')",
                       '.vault-graph-state[hidden]', 'vaultSetFolderExpanded',
                       # folder marker in the tree/graph (monochrome since the v2.0 restyle)
                       "'DIR'"):
            self.assertIn(marker, body)
        for path in ("/static/d3.v7.9.0.min.js", "/static/icon-anthropic.svg", "/static/icon-openai.svg"):
            asset = self.client.get(path)
            self.assertEqual(asset.status_code, 200)
            asset.close()

    def test_browse_inspector_opens_and_reveals_instead_of_pdf(self):
        # The print-to-PDF preview was replaced by Open (Markdown, default app)
        # and Open in Explorer (any item), also reachable by right-clicking the tree.
        body = self.client.get("/").get_data(as_text=True)
        for marker in ('class="vi-btn vi-open"', 'class="vi-btn vi-reveal"',
                       "vaultOpenExternally(node, true)", "node.extension === '.md'",
                       "row.addEventListener('contextmenu'", "vaultWireTreeDrag(row, node)"):
            self.assertIn(marker, body)
        for gone in ("vaultPdfPreview", "Download / Save as PDF", "vi-pdf"):
            self.assertNotIn(gone, body)

    def test_index_includes_manual_vault_refresh_controls(self):
        body = self.client.get("/").get_data(as_text=True)
        for marker in (
            'onclick="refreshOverview(this)"',
            'onclick="refreshBrowse(this)"',
            "vaultFetchJson('/api/tasks')",
            "vaultFetchJson('/api/recent-folders')",
            "cache: 'no-store'",
            "vaultLoadMap(true, true)",          # Refresh re-fingerprints first
            "filter(id => !vaultGraph.missing.has(id))",   # keeps expansion
            "previousSelected",
        ):
            self.assertIn(marker, body)

    def test_browse_loads_on_demand(self):
        # Browse must never pull the whole map: it asks for open folders,
        # links, search hits and the folder list separately.
        body = self.client.get("/").get_data(as_text=True)
        for marker in ("fetch('/api/vault-map/slice'", "fetch('/api/vault-links'",
                       "'/api/vault-search?q='", "fetch('/api/vault-folders'",
                       "if (!vaultGraph.loading && !vaultAllOpenLoaded()) vaultLoadMap();",
                       'id="stg-vault-ignore"', 'id="stg-vault-gitignore"'):
            self.assertIn(marker, body)
        self.assertNotIn("fetch('/api/vault-map', {", body)

    def test_index_wires_live_vault_sync(self):
        # Without these the UI is back to needing a restart (or a manual
        # Refresh) to notice a completed or edited note.
        body = self.client.get("/").get_data(as_text=True)
        for marker in (
            "fetch('/api/vault-revision', { cache: 'no-store' })",
            "vaultSyncSchedule(vaultSync.pollMs)",
            "if (notesMoved) work.push(loadOverviewData()",
            "document.addEventListener('visibilitychange'",
        ):
            self.assertIn(marker, body)

    def test_live_sync_idles_while_the_window_is_hidden(self):
        # A backgrounded tab (or a closed desktop window) must stop polling —
        # both the scheduler and the tick itself refuse to run when hidden.
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn("if (document.hidden) return;", body)
        self.assertIn("if (vaultSync.busy || document.hidden) return;", body)

    def test_live_sync_defers_the_expensive_remap_until_browse_is_visible(self):
        # /api/vault-map costs ~10x the fingerprint; rebuilding a graph nobody
        # is looking at is pure waste, so a hidden Browse is marked stale and
        # remapped on the next visit instead.
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn("if ((treeMoved || notesMoved) && loaded.browse) vaultSync.treeStale = true;", body)
        self.assertIn("if (vaultSync.treeStale && browseIsVisible()", body)
        self.assertIn("else if (vaultSync.treeStale) { vaultSync.treeStale = false; vaultLoadMap(true); }", body)

    def test_course_pills_reflect_the_active_filter(self):
        # Rebuilt on every (now automatic) data load. Hardcoding "All courses"
        # as selected made the pills contradict a live course filter.
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn("""<button class="pill ${filters.course === 'all' ? 'on' : ''}" data-k="course\"""", body)
        self.assertNotIn("""<button class="pill on" data-k="course\"""", body)

    def test_api_tasks_returns_list(self):
        r = self.client.get("/api/tasks")
        self.assertEqual(r.status_code, 200)
        self.assertIsInstance(r.get_json(), list)

    def test_api_browse_root(self):
        r = self.client.get("/api/browse")
        self.assertEqual(r.status_code, 200)
        self.assertIn("folders", r.get_json())

    def test_api_usage_returns_dict(self):
        r = self.client.get("/api/usage")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertIsInstance(data, dict)
        self.assertIn("claude", data)
        self.assertIn("chatgpt", data)

    def test_api_agents_returns_registry(self):
        r = self.client.get("/api/agents")
        self.assertEqual(r.status_code, 200)
        self.assertIsInstance(r.get_json().get("agents"), list)

    def test_api_router_status(self):
        self.assertEqual(self.client.get("/api/router/status").status_code, 200)

    def test_api_update_shape(self):
        r = self.client.get("/api/update")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        for key in ("checked", "current", "latest", "out_of_date",
                    "can_self_update", "releases_url", "apply"):
            self.assertIn(key, d)
        self.assertEqual(d["current"], version.__version__)
        self.assertIn(d["apply"].get("state"), ("idle", "running", "done", "error"))
        # No 'asset_url' must leak out of the internal state into the API shape.
        self.assertNotIn("asset_url", d)


class CodexUsageTests(unittest.TestCase):
    """ChatGPT usage reads only Codex token/limit metadata and handles deltas."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.original = dashboard_app.CODEX_SESSIONS_DIR
        dashboard_app.CODEX_SESSIONS_DIR = Path(self.tmp.name)

    def tearDown(self):
        dashboard_app.CODEX_SESSIONS_DIR = self.original
        self.tmp.cleanup()

    def test_cumulative_token_events_become_totals_and_account_windows(self):
        stamp = dashboard_app.datetime.now().astimezone().isoformat()
        session = Path(self.tmp.name) / "2026" / "07" / "28" / "rollout.jsonl"
        session.parent.mkdir(parents=True)
        rate_limits = {
            "primary": {"used_percent": 20, "window_minutes": 300, "resets_at": 2000000000},
            "secondary": {"used_percent": 30, "window_minutes": 10080, "resets_at": 2000100000},
            "plan_type": "plus",
        }
        records = [
            {"timestamp": stamp, "type": "turn_context",
             "payload": {"model": "gpt-5.6-sol"}},
            {"timestamp": stamp, "type": "event_msg", "payload": {
                "type": "token_count", "info": {"total_token_usage": {
                    "input_tokens": 10, "cached_input_tokens": 3,
                    "cache_write_input_tokens": 0, "output_tokens": 5,
                    "reasoning_output_tokens": 2, "total_tokens": 15,
                }}, "rate_limits": rate_limits}},
            {"timestamp": stamp, "type": "event_msg", "payload": {
                "type": "token_count", "info": {"total_token_usage": {
                    "input_tokens": 20, "cached_input_tokens": 4,
                    "cache_write_input_tokens": 1, "output_tokens": 6,
                    "reasoning_output_tokens": 2, "total_tokens": 26,
                }, "last_token_usage": {
                    "input_tokens": 60, "cached_input_tokens": 40,
                    "output_tokens": 4, "total_tokens": 64,
                }, "model_context_window": 128}, "rate_limits": rate_limits}},
            {"timestamp": stamp, "type": "response_item",
             "payload": {"type": "message", "content": "must not be parsed"}},
        ]
        session.write_text("\n".join(json.dumps(row) for row in records), encoding="utf-8")

        usage = dashboard_app.load_codex_usage()

        self.assertTrue(usage["available"])
        self.assertEqual(usage["sessions"], 1)
        self.assertEqual(usage["requests"], 2)
        self.assertEqual(usage["totals"]["input_tokens"], 20)
        self.assertEqual(usage["totals"]["output_tokens"], 6)
        self.assertEqual(usage["totals"]["cached_input_tokens"], 4)
        self.assertEqual(usage["totals"]["cache_write_input_tokens"], 1)
        self.assertEqual(usage["totals"]["total_tokens"], 26)
        self.assertEqual(usage["today"]["total"], 26)
        self.assertEqual(usage["by_model"][0]["model"], "gpt-5.6-sol")
        self.assertEqual(usage["session_limit"]["used_tokens"], 64)
        self.assertEqual(usage["session_limit"]["limit_tokens"], 128)
        self.assertEqual(usage["session_limit"]["remaining_tokens"], 64)
        self.assertEqual(usage["session_limit"]["used_percent"], 50.0)
        self.assertEqual(usage["session_limit"]["model"], "gpt-5.6-sol")
        self.assertEqual(usage["rate_limits"]["plan_type"], "plus")
        self.assertEqual(
            [row["label"] for row in usage["rate_limits"]["windows"]],
            ["5-hour limit", "Weekly limit"],
        )

    def test_missing_codex_session_directory_is_unavailable(self):
        dashboard_app.CODEX_SESSIONS_DIR = Path(self.tmp.name) / "missing"
        self.assertFalse(dashboard_app.load_codex_usage()["available"])


class ClaudeRollingLimitTests(unittest.TestCase):
    """The Claude limit bars are peak-relative, so used must never exceed peak."""

    def test_trailing_window_is_measured_against_the_all_time_peak(self):
        now = 1_800_000_000.0
        hour = 3600.0
        # A heavy 5h burst eight days ago, a lighter one inside the last 5h.
        events = [
            (now - 8 * 24 * hour, 900),
            (now - 8 * 24 * hour + hour, 100),
            (now - 2 * hour, 250),
            (now - hour, 50),
        ]
        session, weekly = dashboard_app._rolling_limits(events, now)

        self.assertEqual(session["key"], "session")
        self.assertEqual(session["used_tokens"], 300)   # only the last 5h
        self.assertEqual(session["peak_tokens"], 1000)  # the old burst
        self.assertEqual(session["used_percent"], 30.0)

        self.assertEqual(weekly["key"], "weekly")
        self.assertEqual(weekly["used_tokens"], 300)    # burst is 8 days old
        self.assertEqual(weekly["peak_tokens"], 1000)
        self.assertEqual(weekly["used_percent"], 30.0)

    def test_current_window_can_reach_but_not_exceed_its_own_peak(self):
        now = 1_800_000_000.0
        rows = dashboard_app._rolling_limits([(now - 60, 500)], now)
        for row in rows:
            self.assertEqual(row["used_tokens"], row["peak_tokens"])
            self.assertEqual(row["used_percent"], 100.0)

    def test_no_events_yields_zeroed_bars_not_a_division_error(self):
        for row in dashboard_app._rolling_limits([], 1_800_000_000.0):
            self.assertEqual(row["peak_tokens"], 0)
            self.assertEqual(row["used_percent"], 0.0)
            self.assertIsNone(row["peak_ended_at"])

    def test_unparseable_and_out_of_range_timestamps_degrade_quietly(self):
        self.assertEqual(dashboard_app._epoch(""), 0.0)
        self.assertEqual(dashboard_app._epoch("not-a-timestamp"), 0.0)
        # Windows raises OSError here rather than returning a date.
        self.assertIsNone(dashboard_app._iso_local(-1e18))
        self.assertIsNone(dashboard_app._iso_local(0))


class VersionCompareTests(unittest.TestCase):
    """The release comparison drives the whole 'out of date' decision."""

    def test_newer_and_older(self):
        self.assertTrue(version.is_newer("v1.30", "1.29"))
        self.assertTrue(version.is_newer("1.29.1", "1.29"))
        self.assertFalse(version.is_newer("v1.28", "1.29"))
        self.assertFalse(version.is_newer("v1.29", "1.29"))     # equal, not newer
        self.assertFalse(version.is_newer("1.29.0", "1.29"))    # zero-pads equal

    def test_garbage_never_raises(self):
        # A malformed tag must degrade to a comparison, never an exception.
        self.assertFalse(version.is_newer("", "1.29"))
        self.assertFalse(version.is_newer("not-a-version", "1.29"))


class UpdateApplyFromSourceTests(unittest.TestCase):
    """From source there is no binary to swap — apply() must be a safe no-op."""

    @classmethod
    def setUpClass(cls):
        cls.client = dashboard_app.app.test_client()

    def test_apply_from_source_is_noop(self):
        # The test process is not frozen, so this must not try to touch any file.
        self.assertFalse(updater.is_frozen())
        r = self.client.post("/api/update/apply")
        self.assertEqual(r.status_code, 409)          # nothing started
        d = r.get_json()
        self.assertFalse(d.get("started"))
        self.assertEqual(d.get("reason"), "source")
        self.assertEqual(d["update"]["apply"]["state"], "error")


class BrowseTraversalTests(unittest.TestCase):
    """The folder browser must not serve anything outside the vault."""

    @classmethod
    def setUpClass(cls):
        cls.client = dashboard_app.app.test_client()

    def test_parent_escape_rejected(self):
        self.assertEqual(self.client.get("/api/browse?path=../..").status_code, 400)

    def test_backslash_escape_rejected(self):
        # backslashes are normalized to '/', then resolved — must still be caught.
        r = self.client.get("/api/browse?path=..\\..\\..\\Windows")
        self.assertIn(r.status_code, (400, 404))


class BrowseUploadTests(unittest.TestCase):
    """Dropping/uploading a file into the vault stays inside it and refuses junk."""

    @classmethod
    def setUpClass(cls):
        cls.client = dashboard_app.app.test_client()
        cls.root = dashboard_app.VAULT_ROOT.resolve()

    def _upload(self, path, filename, data=b"hello"):
        import io
        return self.client.post(
            "/api/browse/upload",
            data={"path": path, "file": (io.BytesIO(data), filename)},
            content_type="multipart/form-data",
        )

    def test_parent_escape_rejected(self):
        r = self._upload("../..", "pwn.txt")
        self.assertEqual(r.status_code, 400)

    def test_upload_into_ignored_folder_rejected(self):
        # dashboard/ is an ignored dir — must never accept a drop.
        r = self._upload("dashboard", "pwn.txt")
        self.assertEqual(r.status_code, 400)

    def test_disallowed_extension_rejected(self):
        r = self._upload("", "malware.exe", data=b"MZ")
        self.assertEqual(r.status_code, 400)

    def test_empty_file_rejected(self):
        r = self._upload("", "empty.txt", data=b"")
        self.assertEqual(r.status_code, 400)

    def test_successful_upload_lands_in_target_and_no_clobber(self):
        import shutil
        folder = self.root / "_smoke_upload_tmp"
        folder.mkdir(exist_ok=True)
        try:
            r1 = self._upload("_smoke_upload_tmp", "note.txt", data=b"one")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.get_json()["path"], "_smoke_upload_tmp/note.txt")
            self.assertTrue((folder / "note.txt").is_file())
            # Same name again gets a -1 suffix rather than overwriting.
            r2 = self._upload("_smoke_upload_tmp", "note.txt", data=b"two")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.get_json()["path"], "_smoke_upload_tmp/note-1.txt")
            self.assertEqual((folder / "note.txt").read_bytes(), b"one")
        finally:
            shutil.rmtree(folder, ignore_errors=True)


class BrowseMoveTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patch = mock.patch.object(dashboard_app, "VAULT_ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.client = dashboard_app.app.test_client()
        (self.root / "from").mkdir()
        (self.root / "to").mkdir()
        (self.root / "from" / "note.md").write_bytes(b"---\nstatus: active\n---\n# Note\n")

    def move(self, path="from/note.md", folder="to"):
        return self.client.post("/api/browse/move", json={"path": path, "folder": folder})

    def test_move_preserves_content_and_updates_inventory(self):
        content = (self.root / "from/note.md").read_bytes()
        before = dashboard_app._scan_vault_revision()
        response = self.move()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["path"], "to/note.md")
        self.assertFalse((self.root / "from/note.md").exists())
        self.assertEqual((self.root / "to/note.md").read_bytes(), content)
        self.assertNotEqual(before, dashboard_app._scan_vault_revision())
        self.assertIn("to/note.md", [n["path"] for n in dashboard_app._vault_map()["nodes"]])
        self.assertEqual(self.move("to/note.md", "").status_code, 200)
        self.assertEqual((self.root / "note.md").read_bytes(), content)

    def test_collision_and_same_folder_leave_source_intact(self):
        (self.root / "to/note.md").write_bytes(b"existing")
        self.assertEqual(self.move().status_code, 409)
        self.assertEqual(self.move(folder="from").status_code, 409)
        self.assertEqual((self.root / "to/note.md").read_bytes(), b"existing")
        self.assertTrue((self.root / "from/note.md").exists())

    def test_invalid_or_protected_paths(self):
        (self.root / "dashboard").mkdir()
        (self.root / ".hidden").mkdir()
        (self.root / "Home.md").write_text("home")
        for path, folder in [("../outside.md", "to"), ("from/note.md", "../outside"),
                             ("from/note.md", str(self.root)), ("from/note.md", "dashboard"),
                             ("from/note.md", ".hidden"), ("Home.md", "to"),
                             ("from/note.md", "to:stream")]:
            with self.subTest(path=path, folder=folder):
                self.assertEqual(self.move(path, folder).status_code, 400)
        for payload in [[], {}, {"path": 4, "folder": "to"}, {"path": "from/note.md", "folder": None}]:
            self.assertEqual(self.client.post("/api/browse/move", json=payload).status_code, 400)
        self.assertEqual(self.move(folder="missing").status_code, 404)
        self.assertEqual(self.move(path="from/missing.md").status_code, 404)

    def test_folder_move_keeps_contents(self):
        (self.root / "from" / "sub").mkdir()
        (self.root / "from" / "sub" / "deep.md").write_bytes(b"deep")
        response = self.move(path="from/sub", folder="to")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["path"], "to/sub")
        self.assertFalse((self.root / "from/sub").exists())
        self.assertEqual((self.root / "to/sub/deep.md").read_bytes(), b"deep")
        self.assertIn("folder:to/sub", [n["id"] for n in dashboard_app._vault_map()["nodes"]])

    def test_folder_move_refuses_self_nesting_and_collisions(self):
        (self.root / "from" / "inner").mkdir()
        self.assertEqual(self.move(path="from", folder="from").status_code, 400)
        self.assertEqual(self.move(path="from", folder="from/inner").status_code, 400)
        self.assertEqual(self.move(path="from/inner", folder="from").status_code, 409)
        (self.root / "to" / "inner").mkdir()
        (self.root / "to" / "inner" / "keep.md").write_bytes(b"keep")
        self.assertEqual(self.move(path="from/inner", folder="to").status_code, 409)
        self.assertTrue((self.root / "from/inner").is_dir())
        self.assertEqual((self.root / "to/inner/keep.md").read_bytes(), b"keep")

    def test_failure_does_not_remove_source(self):
        with mock.patch.object(dashboard_app.os, "link", side_effect=PermissionError):
            self.assertEqual(self.move().status_code, 400)
        self.assertTrue((self.root / "from/note.md").exists())
        self.assertFalse((self.root / "to/note.md").exists())

    def test_symlink_paths_rejected(self):
        try:
            (self.root / "alias").symlink_to(self.root / "to", target_is_directory=True)
        except OSError:
            self.skipTest("Symlinks unavailable")
        self.assertEqual(self.move(folder="alias").status_code, 400)


class TaskCompleteTests(unittest.TestCase):
    """Marking a task finished from Overview/Calendar writes straight into the
    note's frontmatter — /api/tasks stays a read-only derived view."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patch = mock.patch.object(dashboard_app, "VAULT_ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.client = dashboard_app.app.test_client()
        (self.root / "note.md").write_text(
            "---\ndate: 2026-01-01\nstatus: active\ndeadline: 2026-02-01\n---\n# Note\n",
            encoding="utf-8")
        (self.root / "plain.md").write_text("# No frontmatter\n", encoding="utf-8")

    def complete(self, file, done=True):
        return self.client.post("/api/tasks/complete", json={"file": file, "done": done})

    def test_marks_done_and_reopens(self):
        r = self.complete("note.md", True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "complete")
        content = (self.root / "note.md").read_text(encoding="utf-8")
        self.assertIn("status: complete", content)
        self.assertIn("deadline: 2026-02-01", content)  # rest of frontmatter untouched
        self.assertEqual(self.client.get("/api/tasks").get_json()[0]["status"], "complete")

        r2 = self.complete("note.md", False)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["status"], "active")
        self.assertIn("status: active", (self.root / "note.md").read_text(encoding="utf-8"))

    def test_preserves_line_endings(self):
        """A one-line status change must not rewrite the rest of the file.

        Asserted on bytes on purpose: read_text() normalises line endings, so
        the assertIn checks above stay green even when text-mode writing has
        flipped every \\n in the note to \\r\\n (or back)."""
        for name, nl in (("lf.md", b"\n"), ("crlf.md", b"\r\n")):
            with self.subTest(endings=name):
                note = self.root / name
                body = nl.join(
                    [b"---", b"date: 2026-01-01", b"status: active",
                     b"deadline: 2026-02-01", b"---", b"# Note", b"body", b""])
                note.write_bytes(body)
                self.assertEqual(self.complete(name, True).status_code, 200)
                self.assertEqual(note.read_bytes(), body.replace(b"active", b"complete"))
                self.assertEqual(self.complete(name, False).status_code, 200)
                self.assertEqual(note.read_bytes(), body)  # full round trip, byte for byte

    def test_appended_status_matches_the_notes_line_endings(self):
        """Frontmatter with no status: line gets one appended — in the note's
        own ending, not a hardcoded \\n that would leave a CRLF file mixed."""
        note = self.root / "nostatus.md"
        note.write_bytes(b"---\r\ndate: 2026-01-01\r\n---\r\n# Note\r\n")
        self.assertEqual(self.complete("nostatus.md", True).status_code, 200)
        after = note.read_bytes()
        self.assertIn(b"status: complete\r\n", after)
        self.assertNotIn(b"\n", after.replace(b"\r\n", b""))  # no stray bare LF

    def test_rejects_notes_without_frontmatter(self):
        self.assertEqual(self.complete("plain.md").status_code, 400)

    def test_rejects_missing_and_traversal_paths(self):
        self.assertEqual(self.complete("missing.md").status_code, 404)
        self.assertEqual(self.complete("../outside.md").status_code, 400)
        self.assertEqual(self.complete("..\\outside.md").status_code, 400)
        self.assertEqual(self.complete("note.txt").status_code, 400)
        self.assertEqual(self.complete("").status_code, 400)


class VaultMapTests(unittest.TestCase):
    """The visual browser maps every relevant type without escaping the vault."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        self._orig_root = dashboard_app.VAULT_ROOT
        self._tmp = tempfile.TemporaryDirectory()
        dashboard_app.VAULT_ROOT = Path(self._tmp.name)
        root = Path(self._tmp.name)
        (root / "Projects" / "App").mkdir(parents=True)
        (root / "Notes").mkdir()
        (root / ".hidden").mkdir()
        (root / "dashboard").mkdir()
        (root / "Home.md").write_text(
            "# Home\n[[Projects/App/context|App]]\n", encoding="utf-8"
        )
        (root / "Projects" / "App" / "context.md").write_text(
            "# App\n![Diagram](diagram.png)\n[[unique]]\n", encoding="utf-8"
        )
        (root / "Projects" / "App" / "diagram.png").write_bytes(b"\x89PNG\r\n")
        (root / "Projects" / "App" / "data.json").write_text('{"ok": true}', encoding="utf-8")
        (root / "Projects" / "App" / "manual.pdf").write_bytes(b"%PDF-1.4")
        (root / "Notes" / "unique.md").write_text("# Unique", encoding="utf-8")
        (root / "Notes" / "CLAUDE.md").write_text("ignored", encoding="utf-8")
        (root / ".hidden" / "secret.txt").write_text("hidden", encoding="utf-8")
        (root / "dashboard" / "app.py").write_text("ignored", encoding="utf-8")

    def tearDown(self):
        dashboard_app.VAULT_ROOT = self._orig_root
        self._tmp.cleanup()

    def test_map_has_home_hierarchy_non_markdown_and_authored_links(self):
        response = self.client.get("/api/vault-map")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["root"], "file:Home.md")
        nodes = {node["path"]: node for node in data["nodes"]}
        self.assertEqual(nodes["Home.md"]["kind"], "home")
        self.assertEqual(nodes["Projects/App/diagram.png"]["preview_kind"], "image")
        self.assertEqual(nodes["Projects/App/data.json"]["preview_kind"], "text")
        self.assertIn("Projects/App/manual.pdf", nodes)
        self.assertNotIn("Notes/CLAUDE.md", nodes)
        self.assertNotIn(".hidden/secret.txt", nodes)
        self.assertNotIn("dashboard/app.py", nodes)

        edges = {(edge["source"], edge["target"], edge["kind"]) for edge in data["edges"]}
        self.assertIn(("file:Home.md", "folder:Projects", "branch"), edges)
        self.assertIn(("folder:Projects/App", "file:Projects/App/data.json", "contains"), edges)
        self.assertIn(("file:Home.md", "file:Projects/App/context.md", "link"), edges)
        self.assertIn(("file:Projects/App/context.md", "file:Projects/App/diagram.png", "link"), edges)
        self.assertIn(("file:Projects/App/context.md", "file:Notes/unique.md", "link"), edges)

    def test_dependency_trees_are_not_mapped(self):
        # A venv / node_modules in a project folder is 10k+ files; mapping them
        # made /api/vault-map too big to load.
        root = Path(self._tmp.name)
        for dep in ("venv/Lib/site-packages/pkg", "web/node_modules/lib"):
            (root / "Projects" / "App" / dep).mkdir(parents=True)
            (root / "Projects" / "App" / dep / "mod.py").write_text("x = 1", encoding="utf-8")
        paths = {n["path"] for n in self.client.get("/api/vault-map").get_json()["nodes"]}
        self.assertIn("Projects/App/web", paths)
        self.assertFalse(any("venv" in p or "node_modules" in p for p in paths))

    def test_default_ignore_patterns_hide_build_output_only(self):
        root = Path(self._tmp.name) / "Projects" / "App"
        for rel in ("build/out.js", "run_20260101T000000Z/log.txt", "main.o", "run_tests.py"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("x", encoding="utf-8")
        with mock.patch.object(dashboard_app.config, "get",
                               side_effect=lambda k, d=None: dashboard_app.config.DEFAULTS.get(k, d)):
            paths = {n["path"] for n in dashboard_app._vault_map()["nodes"]}
        self.assertIn("Projects/App/run_tests.py", paths)          # run_* is folders-only
        for gone in ("Projects/App/build", "Projects/App/run_20260101T000000Z", "Projects/App/main.o"):
            self.assertNotIn(gone, paths)

    def test_ambiguous_bare_wikilink_is_omitted(self):
        root = Path(self._tmp.name)
        (root / "Projects" / "duplicate.md").write_text("# One", encoding="utf-8")
        (root / "Notes" / "duplicate.md").write_text("# Two", encoding="utf-8")
        (root / "Home.md").write_text("[[duplicate]]", encoding="utf-8")
        links = [e for e in self.client.get("/api/vault-map").get_json()["edges"] if e["kind"] == "link"]
        self.assertFalse(any(e["source"] == "file:Home.md" for e in links))

    def test_preview_text_image_unsupported_and_traversal(self):
        text = self.client.get("/api/vault-preview?path=Projects/App/data.json")
        self.assertEqual(text.status_code, 200)
        self.assertEqual(text.get_data(as_text=True), '{"ok": true}')
        self.assertEqual(text.headers["X-Preview-Truncated"], "0")
        image = self.client.get("/api/vault-preview?path=Projects/App/diagram.png")
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.mimetype, "image/png")
        image.close()
        self.assertEqual(self.client.get("/api/vault-preview?path=Projects/App/manual.pdf").status_code, 415)
        self.assertEqual(self.client.get("/api/vault-preview?path=../../outside.txt").status_code, 400)
        self.assertEqual(self.client.get("/api/vault-preview?path=.hidden/secret.txt").status_code, 404)

    def test_open_hands_allowed_paths_to_the_os_and_refuses_the_rest(self):
        # Double-clicking a file in Browse launches it with the default app. The
        # endpoint reuses the browser's own path filter, so nothing the map hides
        # (or anything outside the vault) can be launched.
        launched = []
        original = dashboard_app._launch_default_app
        dashboard_app._launch_default_app = launched.append
        try:
            ok = self.client.post("/api/vault-open", json={"path": "Projects/App/manual.pdf"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.get_json()["opened"], "Projects/App/manual.pdf")
            self.assertEqual(launched, [Path(self._tmp.name).resolve() / "Projects" / "App" / "manual.pdf"])
            self.assertEqual(self.client.post("/api/vault-open", json={}).status_code, 400)
            self.assertEqual(
                self.client.post("/api/vault-open", json={"path": "../../outside.txt"}).status_code, 400)
            self.assertEqual(
                self.client.post("/api/vault-open", json={"path": ".hidden/secret.txt"}).status_code, 404)
            self.assertEqual(
                self.client.post("/api/vault-open", json={"path": "Notes/missing.md"}).status_code, 404)
            self.assertEqual(len(launched), 1)
            revealed = []
            with mock.patch.object(dashboard_app, "_reveal_in_file_manager", revealed.append):
                shown = self.client.post("/api/vault-open", json={"path": "Projects/App", "reveal": True})
                self.assertEqual(shown.status_code, 200)
                self.assertEqual(revealed, [Path(self._tmp.name).resolve() / "Projects" / "App"])
                self.assertEqual(
                    self.client.post("/api/vault-open", json={"path": ".hidden/secret.txt", "reveal": True}).status_code, 404)
            self.assertEqual(len(launched), 1)
        finally:
            dashboard_app._launch_default_app = original

    def test_text_preview_is_bounded(self):
        big = Path(self._tmp.name) / "Projects" / "App" / "large.txt"
        big.write_text("x" * (dashboard_app.BROWSER_PREVIEW_BYTES + 10), encoding="utf-8")
        response = self.client.get("/api/vault-preview?path=Projects/App/large.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), dashboard_app.BROWSER_PREVIEW_BYTES)
        self.assertEqual(response.headers["X-Preview-Truncated"], "1")


class VaultRevisionTests(unittest.TestCase):
    """The live-sync fingerprint moves on real edits and only on real edits.

    This is what lets an open Regalia window reflect a note being completed or
    edited without a restart: the UI polls this hash pair instead of refetching
    /api/tasks and /api/vault-map on a timer.
    """

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        self._orig_root = dashboard_app.VAULT_ROOT
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        dashboard_app.VAULT_ROOT = root
        (root / "Notes").mkdir()
        (root / ".hidden").mkdir()
        (root / "dashboard").mkdir()
        self.note = root / "Notes" / "task.md"
        self.note.write_text(
            "---\ndate: 2026-08-10\ntags: [area/projects]\nstatus: active\n---\n# Task\n",
            encoding="utf-8")

    def tearDown(self):
        dashboard_app.VAULT_ROOT = self._orig_root
        self._tmp.cleanup()

    def _revision(self) -> dict:
        # Drop the shared-walk memo so each read reflects the filesystem now.
        dashboard_app._REVISION_CACHE.update(at=0.0, value=None)
        return dashboard_app._vault_revision()

    def test_route_shape(self):
        r = self.client.get("/api/vault-revision")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        for key in ("notes", "tree", "note_files", "tree_files", "poll_ms"):
            self.assertIn(key, d)
        self.assertGreater(d["poll_ms"], 0)

    def test_unchanged_vault_keeps_the_same_revision(self):
        # A stable hash is the whole point — otherwise the client refetches
        # (and re-renders over the user) on every poll.
        self.assertEqual(self._revision()["notes"], self._revision()["notes"])

    def test_status_edit_moves_the_notes_revision(self):
        before = self._revision()
        self.note.write_text(
            "---\ndate: 2026-08-10\ntags: [area/projects]\nstatus: complete\n---\n# Task\n",
            encoding="utf-8")
        self.assertNotEqual(self._revision()["notes"], before["notes"])

    def test_added_and_deleted_notes_move_the_revision(self):
        before = self._revision()
        extra = Path(self._tmp.name) / "Notes" / "extra.md"
        extra.write_text("---\nstatus: active\n---\n# Extra\n", encoding="utf-8")
        added = self._revision()
        self.assertNotEqual(added["notes"], before["notes"])
        self.assertEqual(added["note_files"], before["note_files"] + 1)
        extra.unlink()
        self.assertEqual(self._revision()["notes"], before["notes"])

    def test_ignored_and_hidden_trees_never_move_the_revision(self):
        # Pruning these is what keeps the walk cheap enough to poll. Agent
        # scratch under dashboard/ and .git/ churn constantly; if they counted,
        # the UI would rebuild itself every few seconds for no reason.
        before = self._revision()
        (Path(self._tmp.name) / "dashboard" / "app.py").write_text("x", encoding="utf-8")
        (Path(self._tmp.name) / ".hidden" / "note.md").write_text("# Hidden", encoding="utf-8")
        self.assertEqual(self._revision(), before)

    def test_non_markdown_moves_only_the_tree_revision(self):
        # The overview reads .md only, so a dropped PNG must not make it
        # refetch tasks — but Browse lists that file and does need remapping.
        before = self._revision()
        (Path(self._tmp.name) / "Notes" / "diagram.png").write_bytes(b"\x89PNG\r\n")
        after = self._revision()
        self.assertEqual(after["notes"], before["notes"])
        self.assertNotEqual(after["tree"], before["tree"])

    def test_reads_do_not_move_the_revision(self):
        before = self._revision()
        self.note.read_text(encoding="utf-8")
        self.assertEqual(self._revision(), before)


class VaultBrowseOnDemandTests(unittest.TestCase):
    """Browse's ignore rules, structure-only fingerprint, cached inventory and
    the slice/search/links/folders routes it loads on demand."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for patch in (mock.patch.object(dashboard_app, "VAULT_ROOT", self.root),
                      mock.patch.object(dashboard_app.config, "CONFIG_PATH", self.root / ".cfg.json")):
            patch.start()
            self.addCleanup(patch.stop)
        dashboard_app._vault_changed()
        self.addCleanup(dashboard_app._vault_changed)
        self.client = dashboard_app.app.test_client()
        (self.root / "Projects" / "App" / "src").mkdir(parents=True)
        (self.root / "Notes").mkdir()
        (self.root / "Home.md").write_text("[[Projects/App/context]]\n", encoding="utf-8")
        (self.root / "Projects" / "App" / "context.md").write_text("[[unique]]\n", encoding="utf-8")
        (self.root / "Projects" / "App" / "src" / "main.ts").write_text("x", encoding="utf-8")
        (self.root / "Notes" / "unique.md").write_text("# Unique", encoding="utf-8")

    def paths(self):
        return {n["path"] for n in dashboard_app._vault_map()["nodes"]}

    def revision(self):
        dashboard_app._vault_changed()
        return dashboard_app._vault_revision()

    def test_settings_patterns_name_and_path(self):
        dashboard_app.config.update({"vault_ignore": "src/\nNotes/unique.md"})
        paths = self.paths()
        self.assertNotIn("Projects/App/src", paths)
        self.assertNotIn("Notes/unique.md", paths)
        self.assertIn("Projects/App/context.md", paths)
        self.assertFalse(dashboard_app._browser_rel_allowed(Path("Projects/App/src/main.ts")))
        self.assertEqual(self.client.get("/api/vault-preview?path=Notes/unique.md").status_code, 404)

    def test_nested_gitignore_applies_but_the_root_one_does_not(self):
        (self.root / ".gitignore").write_text("Projects/\n", encoding="utf-8")
        (self.root / "Projects" / "App" / ".gitignore").write_text("src/\n*.log\n", encoding="utf-8")
        (self.root / "Projects" / "App" / "debug.log").write_text("x", encoding="utf-8")
        paths = self.paths()
        self.assertIn("Projects/App/context.md", paths)
        self.assertNotIn("Projects/App/src", paths)
        self.assertNotIn("Projects/App/debug.log", paths)
        dashboard_app.config.update({"vault_gitignore": False})
        self.assertIn("Projects/App/src/main.ts", self.paths())

    def test_settings_validate_ignore_patterns(self):
        with self.assertRaises(ValueError):
            dashboard_app.config.update({"vault_ignore": "../outside"})
        with self.assertRaises(ValueError):
            dashboard_app.config.update({"vault_ignore": "\n".join(["x"] * 500)})

    def test_tree_revision_tracks_structure_not_content(self):
        before = self.revision()
        (self.root / "Projects" / "App" / "src" / "main.ts").write_text("edited, longer", encoding="utf-8")
        self.assertEqual(self.revision()["tree"], before["tree"])
        (self.root / "Projects" / "App" / "src" / "new.ts").write_text("x", encoding="utf-8")
        added = self.revision()
        self.assertNotEqual(added["tree"], before["tree"])
        (self.root / "Projects" / "App" / "build").mkdir()
        (self.root / "Projects" / "App" / "build" / "out.js").write_text("x", encoding="utf-8")
        self.assertEqual(self.revision()["tree"], added["tree"])   # build/ is ignored by default

    def test_unchanged_notes_are_not_reread_for_links(self):
        dashboard_app._vault_map()
        real = Path.read_text
        reads = []
        def counting(path, *a, **k):
            reads.append(path.name)
            return real(path, *a, **k)
        with mock.patch.object(Path, "read_text", counting):
            dashboard_app._vault_map()
            self.assertEqual([r for r in reads if r.endswith(".md")], [])
            (self.root / "Notes" / "unique.md").write_text("# Unique, edited", encoding="utf-8")
            dashboard_app._vault_map()
        self.assertEqual([r for r in reads if r.endswith(".md")], ["unique.md"])

    def test_slice_returns_top_level_open_folders_and_kept_nodes(self):
        top = self.client.post("/api/vault-map/slice", json={"open": []}).get_json()
        ids = {n["id"] for n in top["nodes"]}
        self.assertEqual(ids, {"file:Home.md", "folder:Projects", "folder:Notes"})
        self.assertEqual(top["total"], len(dashboard_app._vault_map()["nodes"]))
        opened = self.client.post("/api/vault-map/slice", json={
            "open": ["folder:Projects", "folder:Projects/App", "folder:Gone"],
            "keep": ["file:Notes/unique.md"]}).get_json()
        ids = {n["id"] for n in opened["nodes"]}
        self.assertIn("file:Projects/App/context.md", ids)
        self.assertIn("folder:Projects/App/src", ids)
        self.assertNotIn("file:Projects/App/src/main.ts", ids)   # src isn't open
        self.assertIn("file:Notes/unique.md", ids)
        self.assertEqual(opened["missing"], ["folder:Gone"])
        self.assertEqual(opened["loaded"], ["folder:Projects", "folder:Projects/App"])
        src = next(n for n in opened["nodes"] if n["id"] == "folder:Projects/App/src")
        self.assertEqual(src["children"], 1)    # caret without loading its children
        for bad in ({"open": "x"}, {"open": [1]}, [], {"open": ["x"] * 3000}):
            self.assertEqual(self.client.post("/api/vault-map/slice", json=bad).status_code, 400)

    def test_slice_sees_server_writes_immediately(self):
        self.client.post("/api/vault-map/slice", json={"open": ["folder:Notes"]})
        self.client.post("/api/browse/move", json={"path": "Notes/unique.md", "folder": "Projects"})
        ids = {n["id"] for n in self.client.post(
            "/api/vault-map/slice", json={"open": ["folder:Notes", "folder:Projects"]}).get_json()["nodes"]}
        self.assertIn("file:Projects/unique.md", ids)
        self.assertNotIn("file:Notes/unique.md", ids)

    def test_search_links_and_folders(self):
        found = self.client.get("/api/vault-search?q=MAIN").get_json()
        self.assertEqual(found["matches"], ["file:Projects/App/src/main.ts"])
        self.assertEqual({n["id"] for n in found["nodes"]}, {
            "file:Projects/App/src/main.ts", "folder:Projects/App/src", "folder:Projects/App",
            "folder:Projects", "file:Home.md"})
        self.assertEqual(self.client.get("/api/vault-search?q=").get_json()["total"], 0)
        links = self.client.get("/api/vault-links").get_json()["links"]
        self.assertIn(["file:Home.md", "file:Projects/App/context.md"], links)
        self.assertIn(["file:Projects/App/context.md", "file:Notes/unique.md"], links)
        folders = self.client.get("/api/vault-folders").get_json()["folders"]
        self.assertEqual(folders, ["Notes", "Projects", "Projects/App", "Projects/App/src"])


class VaultActivityTests(unittest.TestCase):
    """Running agents expose only normalized active-vault folders and edits."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        self._orig_root = dashboard_app.VAULT_ROOT
        self._orig_runs = dict(dashboard_app._RUNS)
        self._tmp = tempfile.TemporaryDirectory()
        dashboard_app.VAULT_ROOT = Path(self._tmp.name)
        (dashboard_app.VAULT_ROOT / "Projects" / "App").mkdir(parents=True)
        (dashboard_app.VAULT_ROOT / "Projects" / "App" / "main.py").write_text("pass", encoding="utf-8")
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS.clear()

    def tearDown(self):
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS.clear()
            dashboard_app._RUNS.update(self._orig_runs)
        dashboard_app.VAULT_ROOT = self._orig_root
        self._tmp.cleanup()

    def test_classic_run_reports_scope_provider_and_edited_file(self):
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS["r1"] = {
                "id": "r1", "agent": "researcher", "name": "Research Agent",
                "tier": "smart", "folder": "Projects/App", "status": "running",
                "steps": [
                    {"type": "tool", "tool": "write_file", "input": {"path": "main.py"}},
                    {"type": "tool", "tool": "write_file", "input": {"path": "../../escape.py"}},
                ],
            }
        with mock.patch.object(dashboard_app.dispatches, "list_dispatches", return_value=[]):
            response = self.client.get("/api/vault-activity")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["poll_ms"], 1200)
        self.assertEqual(len(data["activities"]), 1)
        activity = data["activities"][0]
        self.assertEqual(activity["provider"], "anthropic")
        self.assertEqual(activity["scope"], "Projects/App")
        self.assertEqual(activity["editing_paths"], ["Projects/App/main.py"])

    def test_local_run_is_not_mislabeled_as_a_cloud_provider(self):
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS["r2"] = {
                "id": "r2", "agent": "summarizer", "name": "Daily Summarizer",
                "tier": "fast", "folder": "Projects", "status": "running", "steps": [],
            }
        with mock.patch.object(dashboard_app.dispatches, "list_dispatches", return_value=[]):
            activity = self.client.get("/api/vault-activity").get_json()["activities"][0]
        self.assertEqual(activity["provider"], "local")

    def test_running_dispatch_worker_reports_openai_edit(self):
        summary = [{"id": "d_test", "state": "running"}]
        dispatch = {
            "id": "d_test", "scope": "Projects/App", "workers": [{
                "id": "build", "title": "Builder", "status": "running",
                "tier": "chatgpt", "scope": "Projects/App", "capabilities": ["code_write"],
            }],
        }
        events = {"events": [{
            "type": "tool", "worker": "build", "tool": "file_change",
            "input": {"changes": [{"path": "main.py"}]},
        }]}
        with mock.patch.object(dashboard_app.dispatches, "list_dispatches", return_value=summary), \
             mock.patch.object(dashboard_app.dispatches, "get_dispatch", return_value=dispatch), \
             mock.patch.object(dashboard_app.dispatches, "events", return_value=events):
            activities = self.client.get("/api/vault-activity").get_json()["activities"]
        self.assertEqual(len(activities), 1)
        self.assertEqual(activities[0]["provider"], "openai")
        self.assertEqual(activities[0]["editing_paths"], ["Projects/App/main.py"])

    def test_external_and_non_filesystem_runs_are_omitted(self):
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS.update({
                "r3": {"id": "r3", "agent": "researcher", "name": "External",
                       "tier": "smart", "folder": "ext:client", "status": "running", "steps": []},
                "r4": {"id": "r4", "agent": "inbox_triage", "name": "Inbox",
                       "tier": "claude", "folder": "", "status": "running", "steps": []},
            })
        with mock.patch.object(dashboard_app.dispatches, "list_dispatches", return_value=[]):
            activities = self.client.get("/api/vault-activity").get_json()["activities"]
        self.assertEqual(activities, [])


class AgentToolSafetyTests(unittest.TestCase):
    """Vault tools are confined + traversal-safe (the trust floor for cron agents).

    The traversal cases must fail *before* touching the filesystem, so none of
    these create or read a file outside the vault.
    """

    def test_safe_path_allows_in_vault(self):
        p = agent._safe_path("dashboard/app.py", must_exist=True)
        self.assertTrue(str(p).replace("\\", "/").endswith("dashboard/app.py"))

    def test_safe_path_rejects_parent_traversal(self):
        with self.assertRaises(agent.AgentError):
            agent._safe_path("../../secret.md")

    def test_safe_path_rejects_backslash_traversal(self):
        with self.assertRaises(agent.AgentError):
            agent._safe_path("..\\..\\secret.md")

    def test_safe_path_rejects_empty(self):
        with self.assertRaises(agent.AgentError):
            agent._safe_path("")

    def test_read_note_blocks_escape(self):
        with self.assertRaises(agent.AgentError):
            agent._tool_read_note(path="../../../etc/passwd")

    def test_write_note_blocks_escape(self):
        with self.assertRaises(agent.AgentError):
            agent._tool_write_note(path="../../escape.md", content="should never land")

    def test_write_note_refuses_non_md(self):
        self.assertIn("Error", agent._tool_write_note(path="notes/x.txt", content="x"))

    def test_write_note_refuses_empty(self):
        self.assertIn("Error", agent._tool_write_note(path="notes/x.md", content="   "))


class AgentRegistryTests(unittest.TestCase):
    """The agent registry stays internally consistent."""

    def test_list_agents_shape(self):
        agents = agent.list_agents()
        self.assertGreaterEqual(len(agents), 1)
        for a in agents:
            self.assertEqual(
                {"id", "name", "desc", "tier", "status", "presets", "folder_capable"},
                set(a),
            )
            self.assertIsInstance(a["presets"], list)
            self.assertIsInstance(a["folder_capable"], bool)

    def test_every_agent_tool_is_registered(self):
        for spec in agent.AGENTS.values():
            for tool in spec["tools"]:
                self.assertIn(tool, agent.TOOL_SCHEMAS, f"{spec['id']}: no schema for {tool}")
                self.assertIn(tool, agent.TOOL_FNS, f"{spec['id']}: no impl for {tool}")


class AgentRunUxTests(unittest.TestCase):
    """v1.28 Agents-tab UX backend: run listing, folder assignment, presets."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def test_agent_runs_listing_shape(self):
        r = self.client.get("/api/agent/runs")
        self.assertEqual(r.status_code, 200)
        runs = r.get_json()["runs"]
        self.assertIsInstance(runs, list)
        for run in runs:
            self.assertEqual(
                {"id", "agent", "name", "task", "tier", "folder", "status", "started"},
                set(run))
            self.assertNotIn("steps", run)

    def test_run_rejects_bad_folder(self):
        for bad in ("../..", "..\\..", "no_such_folder_xyz", "dashboard/app.py"):
            r = self.client.post("/api/agent/run",
                                 json={"agent": "summarizer", "task": "x", "folder": bad})
            self.assertEqual(r.status_code, 400, f"folder {bad!r} should be rejected")

    def test_folder_scope_reaches_the_model(self):
        # Stub the CLI stream and capture the prompt run_agent builds — the
        # assigned folder must be injected as a scope line ahead of the task.
        # Runs against a temp vault so the assertion is filesystem-independent.
        import tempfile
        seen = {}
        original = router.claude_code_stream

        def fake(prompt, **kw):
            seen["prompt"] = prompt
            return iter([{"type": "result", "subtype": "success",
                          "is_error": False, "result": "ok"}])

        router.claude_code_stream = fake
        orig_root = dashboard_app.VAULT_ROOT
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "projects").mkdir()
            dashboard_app.VAULT_ROOT = Path(tmp)
            try:
                agent.run_agent("summarizer", "count notes", tier="claude",
                                folder="projects")
            finally:
                dashboard_app.VAULT_ROOT = orig_root
                router.claude_code_stream = original
        self.assertIn("only vault folder 'projects'", seen["prompt"])
        self.assertIn("count notes", seen["prompt"])

    def test_folder_traversal_rejected_in_run_agent(self):
        with self.assertRaises(agent.AgentError):
            agent.run_agent("summarizer", "x", tier="claude", folder="../../etc")

    def test_registry_presets_are_strings(self):
        for spec in agent.AGENTS.values():
            for p in spec.get("presets", []):
                self.assertIsInstance(p, str)
                self.assertTrue(p.strip())

    def test_email_only_agent_rejects_folder_scope(self):
        self.assertFalse(agent.supports_folder("inbox_triage"))
        r = self.client.post(
            "/api/agent/run",
            json={"agent": "inbox_triage", "task": "triage", "folder": "dashboard"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("no filesystem tools", r.get_json()["error"])


class AgentRunStoreTests(unittest.TestCase):
    """Run history keeps active work and supports incremental polling."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        with dashboard_app._RUNS_LOCK:
            self._original = dict(dashboard_app._RUNS)
            dashboard_app._RUNS.clear()

    def tearDown(self):
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS.clear()
            dashboard_app._RUNS.update(self._original)

    @staticmethod
    def _run(run_id, status, number, steps=None):
        return {
            "id": run_id, "agent": "summarizer", "name": "Daily Summarizer",
            "task": "x", "tier": "fast", "folder": "", "status": status,
            "steps": list(steps or []), "result": None, "error": None,
            "started": f"2026-07-17T00:00:{number:02d}-07:00",
        }

    def test_trim_retains_all_active_and_newest_finished(self):
        with dashboard_app._RUNS_LOCK:
            for i in range(55):
                run_id = f"active{i}"
                dashboard_app._RUNS[run_id] = self._run(run_id, "running", i)
            for i in range(51):
                run_id = f"done{i}"
                dashboard_app._RUNS[run_id] = self._run(run_id, "done", i)
            dashboard_app._trim_runs_locked()
            ids = set(dashboard_app._RUNS)
        self.assertTrue({f"active{i}" for i in range(55)} <= ids)
        self.assertNotIn("done0", ids)
        self.assertTrue({f"done{i}" for i in range(1, 51)} <= ids)

    def test_status_cursor_returns_only_new_steps(self):
        events = [{"type": "think", "text": str(i)} for i in range(3)]
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS["cursor"] = self._run("cursor", "running", 1, events)
        r = self.client.get("/api/agent/run/cursor?after=1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["steps"], events[1:])
        self.assertEqual(r.get_json()["cursor"], 3)
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS["cursor"]["steps"].append(
                {"type": "final", "text": "done"})
        r = self.client.get("/api/agent/run/cursor?after=3")
        self.assertEqual(len(r.get_json()["steps"]), 1)
        self.assertEqual(r.get_json()["cursor"], 4)
        self.assertEqual(self.client.get("/api/agent/run/cursor?after=4").get_json()["steps"], [])

    def test_status_cursor_rejects_invalid_values(self):
        with dashboard_app._RUNS_LOCK:
            dashboard_app._RUNS["cursor"] = self._run("cursor", "running", 1)
        for value in ("-1", "nope"):
            self.assertEqual(
                self.client.get(f"/api/agent/run/cursor?after={value}").status_code, 400)

    def test_client_has_terminal_404_and_incremental_polling(self):
        html = (Path(__file__).parents[1] / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("status === 404", html)
        self.assertIn("?after=", html)
        self.assertIn("This run expired or the app restarted.", html)


class ExternalFolderTests(unittest.TestCase):
    """v1.28 external folders: registry validation, vault-side context scaffolding,
    ext: path resolution, and the no-scaffolding-in-the-external-folder contract.
    Runs against a temp registry + temp vault + temp external dir throughout."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        import externals
        self.externals = externals
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        (base / "vault").mkdir()
        (base / "outside" / "proj").mkdir(parents=True)
        (base / "outside" / "other").mkdir()
        self._orig_store = externals.EXTERNALS_PATH
        self._orig_root = dashboard_app.VAULT_ROOT
        externals.EXTERNALS_PATH = base / ".external.json"
        dashboard_app.VAULT_ROOT = base / "vault"
        self.vault = base / "vault"
        self.outside = base / "outside" / "proj"
        self.other = base / "outside" / "other"

    def tearDown(self):
        self.externals.EXTERNALS_PATH = self._orig_store
        dashboard_app.VAULT_ROOT = self._orig_root
        self._tmp.cleanup()

    def test_add_validates(self):
        for name, path in (
            ("bad/name", str(self.outside)),
            ("ok", "relative/path"),
            ("ok", str(self.outside / "missing")),
            ("ok", str(self.vault)),          # inside the vault → pointless
            ("ok", str(self.vault.parent)),   # contains the vault → over-broad
            ("", str(self.outside)),
        ):
            with self.assertRaises(ValueError, msg=f"({name!r}, {path!r})"):
                self.externals.add(name, path, self.vault)
        self.assertEqual(self.externals.load(), {})

    def test_connect_scaffolds_vault_context_only(self):
        r = self.client.post("/api/external",
                             json={"name": "proj", "path": str(self.outside)})
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["context_created"])
        context = self.vault / "external" / "proj" / "_context_proj.md"
        self.assertTrue(context.is_file())
        text = context.read_text(encoding="utf-8")
        self.assertIn("area/external", text)
        self.assertNotIn(str(self.outside), text)
        fm, _ = dashboard_app._parse_frontmatter(text)
        self.assertEqual(fm["topic"], "Connected external workspace")
        # The contract: nothing was written into the external folder itself.
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_connect_rejects_non_object_json(self):
        for body in (["proj", str(self.outside)], "proj", 7, None):
            if body is None:
                r = self.client.post(
                    "/api/external", data="null", content_type="application/json")
            else:
                r = self.client.post("/api/external", json=body)
            self.assertEqual(r.status_code, 400)
            self.assertIn("JSON object", r.get_json()["error"])
        self.assertEqual(self.externals.load(), {})

    def test_overlapping_external_roots_rejected(self):
        self.externals.add("proj", str(self.outside), self.vault)
        nested = self.outside / "nested"
        nested.mkdir()
        for name, path in (("same", self.outside), ("nested", nested),
                           ("parent", self.outside.parent)):
            with self.assertRaises(ValueError, msg=name):
                self.externals.add(name, str(path), self.vault)
        self.assertEqual(set(self.externals.load()), {"proj"})

    def test_context_symlink_escape_is_not_written(self):
        outside_context = self.other / "redirected"
        outside_context.mkdir()
        (self.vault / "external").mkdir()
        link = self.vault / "external" / "proj"
        try:
            link.symlink_to(outside_context, target_is_directory=True)
        except OSError as e:
            self.skipTest(f"directory symlinks unavailable: {e}")
        r = self.client.post("/api/external",
                             json={"name": "proj", "path": str(self.outside)})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["context_created"])
        self.assertIn("outside the vault", r.get_json()["warning"])
        self.assertEqual(list(outside_context.iterdir()), [])

    def test_duplicate_conflicts_and_delete_keeps_context(self):
        self.client.post("/api/external", json={"name": "proj", "path": str(self.outside)})
        r = self.client.post("/api/external", json={"name": "PROJ", "path": str(self.outside)})
        self.assertEqual(r.status_code, 409)
        r = self.client.delete("/api/external/proj")
        self.assertTrue(r.get_json()["kept_context"])
        self.assertEqual(self.externals.load(), {})
        self.assertTrue((self.vault / "external" / "proj").is_dir())

    def test_resolve_and_safe_path(self):
        self.externals.add("proj", str(self.outside), self.vault)
        (self.outside / "notes.md").write_text("hi", encoding="utf-8")
        self.assertEqual(self.externals.resolve("ext:proj/notes.md"),
                         (self.outside / "notes.md").resolve())
        self.assertIsNone(self.externals.resolve("plain/vault/path.md"))
        with self.assertRaises(ValueError):
            self.externals.resolve("ext:proj/../../escape")
        with self.assertRaises(ValueError):
            self.externals.resolve("ext:nope/x")
        # Through the agent tool layer: readable, and traversal still fails.
        scope = agent.resolve_scope("ext:proj")
        self.assertEqual(agent._tool_read_note(path="ext:proj/notes.md", _scope=scope), "hi")
        with self.assertRaises(agent.AgentError):
            agent._tool_read_note(path="ext:proj/notes.md")
        with self.assertRaises(agent.AgentError):
            agent._safe_path("ext:proj/../../escape")

    def test_run_scope_and_add_dirs(self):
        self.externals.add("proj", str(self.outside), self.vault)
        self.externals.add("other", str(self.other), self.vault)
        seen = {}
        original = router.claude_code_stream
        router.claude_code_stream = lambda prompt, **kw: (
            seen.update(prompt=prompt, **kw),
            iter([{"type": "result", "subtype": "success", "is_error": False, "result": "ok"}]),
        )[1]
        try:
            agent.run_agent("summarizer", "look around", tier="claude", folder="ext:proj")
        finally:
            router.claude_code_stream = original
        self.assertIn("external folder 'proj'", seen["prompt"])
        self.assertEqual(Path(seen["cwd"]), self.outside.resolve())
        self.assertEqual(seen["builtin_tools"], ["Read", "Grep", "Glob", "Write", "Edit"])
        self.assertEqual(seen["allowed_tools"], ["Read(./**)", "Edit(./**)"])
        self.assertNotIn("extra_dirs", seen)
        self.assertNotIn("ext:other", seen["prompt"].lower())
        self.assertNotIn(str(self.other), seen["prompt"])

    def test_selected_external_is_the_only_tool_scope(self):
        self.externals.add("proj", str(self.outside), self.vault)
        self.externals.add("other", str(self.other), self.vault)
        (self.outside / "a.md").write_text("alpha-only", encoding="utf-8")
        (self.other / "b.md").write_text("beta-only", encoding="utf-8")
        (self.vault / "vault.md").write_text("vault-only", encoding="utf-8")
        scope = agent.resolve_scope("ext:proj")
        self.assertEqual(agent._tool_read_note("a.md", _scope=scope), "alpha-only")
        self.assertIn("alpha-only", agent._tool_search_vault("only", _scope=scope))
        self.assertNotIn("beta", agent._tool_search_vault("only", _scope=scope))
        for path in ("ext:other/b.md", "../other/b.md", str(self.vault / "vault.md")):
            with self.assertRaises(agent.AgentError, msg=path):
                agent._safe_path(path, must_exist=True, scope=scope)

    def test_selected_vault_folder_rejects_siblings_and_externals(self):
        (self.vault / "one").mkdir()
        (self.vault / "two").mkdir()
        (self.vault / "one" / "a.md").write_text("a", encoding="utf-8")
        (self.vault / "two" / "b.md").write_text("b", encoding="utf-8")
        self.externals.add("proj", str(self.outside), self.vault)
        scope = agent.resolve_scope("one")
        self.assertEqual(agent._tool_read_note("a.md", _scope=scope), "a")
        for path in ("../two/b.md", "two/b.md", "ext:proj/x.md"):
            with self.assertRaises(agent.AgentError, msg=path):
                agent._safe_path(path, must_exist=True, scope=scope)


class WorkflowRulesTests(unittest.TestCase):
    """v1.29 adaptive workflow rules: vault runs keep the Regalia conventions;
    external runs get the folder's OWN detected conventions (CLAUDE.md/AGENTS.md/
    cursor rules/README) or a neutral no-scaffolding fallback — never _VAULT_RULES.
    Same temp-registry/vault/external fixture as ExternalFolderTests."""

    def setUp(self):
        import tempfile
        import externals
        self.externals = externals
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        (base / "vault").mkdir()
        (base / "outside" / "proj" / "sub").mkdir(parents=True)
        self._orig_store = externals.EXTERNALS_PATH
        self._orig_root = dashboard_app.VAULT_ROOT
        externals.EXTERNALS_PATH = base / ".external.json"
        dashboard_app.VAULT_ROOT = base / "vault"
        self.vault = base / "vault"
        self.outside = base / "outside" / "proj"
        externals.add("proj", str(self.outside), self.vault)

    def tearDown(self):
        self.externals.EXTERNALS_PATH = self._orig_store
        dashboard_app.VAULT_ROOT = self._orig_root
        self._tmp.cleanup()

    def test_vault_scope_gets_vault_rules(self):
        for folder in ("", "sub"):
            if folder:
                (self.vault / folder).mkdir(exist_ok=True)
            rules = agent._workflow_rules(agent.resolve_scope(folder))
            self.assertIn(agent._VAULT_RULES, rules, msg=folder or "(root)")
            self.assertIn("[[wikilinks]]", rules)

    def test_external_scope_never_gets_vault_rules(self):
        rules = agent._workflow_rules(agent.resolve_scope("ext:proj"))
        self.assertNotIn(agent._VAULT_RULES, rules)
        self.assertNotIn("Obsidian", rules)
        # Empty folder → the neutral anti-imposition fallback.
        self.assertIn("Do NOT add YAML frontmatter", rules)

    def test_detects_folder_claude_md(self):
        (self.outside / "CLAUDE.md").write_text(
            "Use tabs. Tests live in spec/.", encoding="utf-8")
        rules = agent._workflow_rules(agent.resolve_scope("ext:proj"))
        self.assertIn("Use tabs. Tests live in spec/.", rules)
        self.assertIn("own working conventions", rules)
        self.assertIn("CLAUDE.md", rules)
        self.assertNotIn(agent._VAULT_RULES, rules)

    def test_subfolder_scope_finds_connection_root_conventions(self):
        (self.outside / "CLAUDE.md").write_text("root conventions", encoding="utf-8")
        rules = agent._workflow_rules(agent.resolve_scope("ext:proj/sub"))
        self.assertIn("root conventions", rules)

    def test_priority_and_readme_fallback(self):
        (self.outside / "README.md").write_text("just a readme", encoding="utf-8")
        rules = agent._detect_external_workflow(agent.resolve_scope("ext:proj"))
        self.assertIn("just a readme", rules)
        self.assertIn("Context about this folder", rules)   # softer wrap
        self.assertNotIn("Follow them instead", rules)
        # A CLAUDE.md outranks the README.
        (self.outside / "CLAUDE.md").write_text("the real rules", encoding="utf-8")
        rules = agent._detect_external_workflow(agent.resolve_scope("ext:proj"))
        self.assertIn("the real rules", rules)
        self.assertNotIn("just a readme", rules)

    def test_detected_content_is_capped(self):
        (self.outside / "CLAUDE.md").write_text("x" * 20000, encoding="utf-8")
        rules = agent._detect_external_workflow(agent.resolve_scope("ext:proj"))
        self.assertLess(len(rules), agent._WORKFLOW_CHAR_CAP + 200)

    def test_email_only_agents_get_no_workflow_rules(self):
        # inbox_triage has no vault tools: the run_agent gate must never append
        # vault rules to it (it had none before the v1.29 refactor either).
        self.assertFalse(agent.supports_folder("inbox_triage"))
        self.assertNotIn("Obsidian", agent.AGENTS["inbox_triage"]["system"])
        self.assertNotIn("frontmatter", agent.AGENTS["inbox_triage"]["system"])

    def test_claude_tier_external_run_system_is_adapted(self):
        (self.outside / "CLAUDE.md").write_text("house style: kebab-case",
                                                encoding="utf-8")
        seen = {}
        original = router.claude_code_stream
        router.claude_code_stream = lambda prompt, **kw: (
            seen.update(prompt=prompt, **kw),
            iter([{"type": "result", "subtype": "success",
                   "is_error": False, "result": "ok"}]),
        )[1]
        try:
            agent.run_agent("summarizer", "look around", tier="claude",
                            folder="ext:proj")
        finally:
            router.claude_code_stream = original
        self.assertIn("house style: kebab-case", seen["system"])
        self.assertNotIn(agent._VAULT_RULES, seen["system"])
        self.assertNotIn("Home.md", seen["system"])         # no vault scaffolding steps
        self.assertIn("matching the folder's existing formats", seen["system"])

    def test_claude_tier_vault_run_system_unchanged(self):
        seen = {}
        original = router.claude_code_stream
        router.claude_code_stream = lambda prompt, **kw: (
            seen.update(prompt=prompt, **kw),
            iter([{"type": "result", "subtype": "success",
                   "is_error": False, "result": "ok"}]),
        )[1]
        try:
            agent.run_agent("summarizer", "look around", tier="claude")
        finally:
            router.claude_code_stream = original
        self.assertIn(agent._VAULT_RULES, seen["system"])
        self.assertIn(agent._CLAUDE_AGENT_RULES, seen["system"])


class ClaudeAgentTierTests(unittest.TestCase):
    """The subscription `claude` tier routes the Agents view through the streamed
    CLI runner (not the in-process tool loop) and maps its events to step events.

    Offline: router.claude_code_stream is stubbed with canned CLI-shaped events, so
    nothing spawns the real CLI or hits the network.
    """

    # CLI stream-json events, in the shape claude_code_stream yields them.
    FAKE_STREAM = [
        {"type": "system", "subtype": "init", "model": "claude-test"},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "thinking"},
            {"type": "tool_use", "id": "t1", "name": "Glob", "input": {"pattern": "*.md"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "a.md\nb.md"},
        ]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "done: 2 notes"},
    ]

    def _run(self):
        original = router.claude_code_stream
        router.claude_code_stream = lambda *a, **k: iter(self.FAKE_STREAM)
        events = []
        try:
            res = agent.run_agent("summarizer", "count notes", tier="claude",
                                  emit=events.append)
        finally:
            router.claude_code_stream = original
        return res, events

    def test_claude_tier_not_coerced(self):
        res, _ = self._run()
        self.assertEqual(res["tier"], "claude")
        self.assertEqual(res["reply"], "done: 2 notes")
        self.assertEqual(res["model"], "claude-test")

    def test_model_override_reaches_claude_cli(self):
        seen = {}
        original = router.claude_code_stream

        def fake_stream(*args, **kwargs):
            seen.update(kwargs)
            return iter(self.FAKE_STREAM)

        router.claude_code_stream = fake_stream
        try:
            agent.run_agent("summarizer", "count notes", tier="claude", model="sonnet")
        finally:
            router.claude_code_stream = original
        self.assertEqual(seen["model"], "sonnet")

    def test_stream_maps_to_step_events(self):
        res, events = self._run()
        types = [e["type"] for e in events]
        self.assertEqual(types[0], "start")
        self.assertIn("tool", types)
        self.assertIn("tool_result", types)
        self.assertEqual(types[-1], "final")
        # The tool_result is labeled with the tool name from its matching tool_use.
        self.assertEqual(res["steps"], [{"tool": "Glob", "input": {}, "output": "a.md\nb.md"}])

    def test_tool_result_text_coerces_blocks(self):
        self.assertEqual(agent._tool_result_text("plain"), "plain")
        self.assertEqual(
            agent._tool_result_text([{"type": "text", "text": "x"}, {"type": "text", "text": "y"}]),
            "x\ny",
        )


class MailboxMcpBridgeTests(unittest.TestCase):
    """v1.22: the claude tier reaches the mailbox over MCP (mail_mcp.py).

    Offline: router.claude_code_stream is stubbed to capture what the runner
    passes it — nothing spawns the CLI or the MCP server. Proves the wiring:
    email agents get an mcp_config + only mcp__mailbox__* grants; vault agents
    are unchanged; the temp config is cleaned up after the run.
    """

    DONE = [{"type": "result", "subtype": "success", "is_error": False, "result": "ok"}]

    def _run_capturing(self, agent_id):
        seen = {}
        original = router.claude_code_stream

        def fake(prompt, **kw):
            seen.update(kw)
            # The temp config must exist while the CLI would be running.
            cfg = kw.get("mcp_config")
            seen["config_existed_during_run"] = bool(cfg) and Path(cfg).is_file()
            if cfg:
                seen["config_json"] = json.loads(Path(cfg).read_text(encoding="utf-8"))
            return iter(self.DONE)

        router.claude_code_stream = fake
        try:
            agent.run_agent(agent_id, "triage", tier="claude", emit=None)
        finally:
            router.claude_code_stream = original
        return seen

    def test_mailbox_mcp_config_shape(self):
        path = agent._mailbox_mcp_config()
        try:
            cfg = json.loads(Path(path).read_text(encoding="utf-8"))
            server = cfg["mcpServers"]["mailbox"]
            self.assertEqual(server["command"], sys.executable)
            self.assertTrue(server["args"][0].endswith("mail_mcp.py"))
            self.assertTrue(Path(server["args"][0]).is_file())
        finally:
            Path(path).unlink(missing_ok=True)

    def test_email_agent_gets_mcp_and_only_mailbox_tools(self):
        seen = self._run_capturing("inbox_triage")
        self.assertTrue(seen["config_existed_during_run"])
        self.assertIn("mailbox", seen["config_json"]["mcpServers"])
        allowed = seen["allowed_tools"]
        self.assertEqual(seen["builtin_tools"], [])
        self.assertEqual(Path(seen["cwd"]), dashboard_app.VAULT_ROOT.resolve())
        for t in agent.EMAIL_TOOL_NAMES:
            self.assertIn(f"mcp__mailbox__{t}", allowed)
        # Email-only agent: no filesystem tools at all.
        for t in ("Read", "Grep", "Glob", "Write", "Edit", "Bash"):
            self.assertNotIn(t, allowed)
        self.assertNotIn("CONNECTED EXTERNAL", seen.get("system", ""))
        # Temp config is deleted once the run finishes.
        self.assertFalse(Path(seen["mcp_config"]).exists())

    def test_vault_agent_unchanged_no_mcp(self):
        seen = self._run_capturing("summarizer")
        self.assertIsNone(seen.get("mcp_config"))
        self.assertIn("Read", seen["builtin_tools"])
        self.assertIn("Read(./**)", seen["allowed_tools"])
        self.assertNotIn("Read", seen["allowed_tools"])
        self.assertFalse(any(t.startswith("mcp__") for t in seen["allowed_tools"]))

    def test_inbox_triage_defaults_to_claude(self):
        self.assertEqual(agent.AGENTS["inbox_triage"]["tier"], "claude")

    @unittest.skipUnless(
        _module_available("mcp.server.fastmcp"),
        "compatible MCP v1 FastMCP SDK not installed",
    )
    def test_mail_mcp_imports_and_registers_no_send(self):
        import mail_mcp
        self.assertTrue(hasattr(mail_mcp, "stage_email_draft"))
        self.assertFalse(hasattr(mail_mcp, "send_email"))
        self.assertFalse(hasattr(mail_mcp, "send"))

    def test_requirements_keep_the_fastmcp_v1_api_bound(self):
        requirements = (Path(__file__).parents[1] / "requirements.txt").read_text(
            encoding="utf-8"
        )
        self.assertRegex(requirements, r"(?m)^mcp>=1\.27,<2$")


class ClaudeCommandSafetyTests(unittest.TestCase):
    """Automated Claude runs expose an exact tool/config boundary."""

    def test_automation_flags_preserve_empty_arguments(self):
        flags = router._claude_automation_flags([], [])
        self.assertEqual(flags[flags.index("--setting-sources") + 1], "")
        self.assertEqual(flags[flags.index("--tools") + 1], "")
        self.assertEqual(flags[flags.index("--allowedTools") + 1], "")
        self.assertEqual(flags[flags.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", flags)

    def _chat_command(self, allow_write=False, attachment=False):
        import tempfile
        seen = {}
        original_path = router._claude_cli_path
        original_run = router.subprocess.run
        original_cwd = router.CLAUDE_CLI_CWD

        class FakeProc:
            returncode = 0
            stdout = json.dumps({"result": "ok", "modelUsage": {"test-model": {}}})
            stderr = ""

        def fake_run(cmd, **kwargs):
            seen.update(cmd=cmd, **kwargs)
            if attachment:
                staged = Path(next(
                    line[2:] for line in kwargs["input"].splitlines()
                    if line.startswith("- ")
                ))
                seen["staged"] = staged
                self.assertTrue(staged.is_file())
                self.assertEqual(staged.read_text(encoding="utf-8"), "attachment")
                if "--add-dir" in cmd:
                    self.assertEqual(staged.parent, Path(cmd[cmd.index("--add-dir") + 1]))
                else:
                    self.assertEqual(staged.parent, Path(kwargs["cwd"]))
            return FakeProc()

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "upload.txt"
            source.write_text("attachment", encoding="utf-8")
            router._claude_cli_path = lambda: "claude"
            router.subprocess.run = fake_run
            router.CLAUDE_CLI_CWD = tmp
            try:
                router._claude_code_chat(
                    [{"role": "user", "content": "hello"}], None, 100, None,
                    [{"path": str(source), "name": source.name, "mime": "text/plain"}]
                    if attachment else [],
                    allow_write,
                )
            finally:
                router._claude_cli_path = original_path
                router.subprocess.run = original_run
                router.CLAUDE_CLI_CWD = original_cwd
        return seen

    def test_text_chat_has_no_builtins_or_ambient_configuration(self):
        seen = self._chat_command()
        cmd = seen["cmd"]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "")
        self.assertNotIn("--add-dir", cmd)
        self.assertEqual(seen["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
        for forbidden in ("Bash", "Agent", "WebFetch", "WebSearch"):
            self.assertNotIn(forbidden, cmd)

    def test_edit_chat_exposes_file_tools_and_shell(self):
        seen = self._chat_command(allow_write=True)
        cmd = seen["cmd"]
        shells = ["Bash", "PowerShell"] if os.name == "nt" else ["Bash"]
        self.assertEqual(
            cmd[cmd.index("--tools") + 1].split(","),
            ["Read", "Edit", "Write", "Glob", "Grep"] + shells)
        self.assertEqual(
            cmd[cmd.index("--allowedTools") + 1].split(","),
            ["Read(./**)", "Edit(./**)"] + shells)
        for forbidden in ("Agent", "WebFetch", "WebSearch"):
            self.assertNotIn(forbidden, cmd[cmd.index("--tools") + 1])

    def test_edit_chat_stream_exposes_shell(self):
        seen = {}
        with mock.patch.object(router, "claude_code_stream",
                               lambda prompt, **kw: (seen.update(kw), iter([]))[1]):
            list(router.claude_code_chat_stream(
                [{"role": "user", "content": "run the tests"}], allow_write=True))
        self.assertIn("Bash", seen["builtin_tools"])
        self.assertIn("Bash", seen["allowed_tools"])
        seen.clear()
        with mock.patch.object(router, "claude_code_stream",
                               lambda prompt, **kw: (seen.update(kw), iter([]))[1]):
            list(router.claude_code_chat_stream(
                [{"role": "user", "content": "hi"}]))
        self.assertNotIn("Bash", seen["builtin_tools"])

    def test_attachment_is_staged_and_removed(self):
        seen = self._chat_command(attachment=True)
        self.assertFalse(seen["staged"].parent.exists())
        self.assertEqual(seen["cmd"][seen["cmd"].index("--tools") + 1], "Read")


class EmailDraftsOnlyTests(unittest.TestCase):
    """Write scope is drafts-only by construction — there is no send path anywhere.

    This is the email trust floor: an agent or a bug can create a draft, but
    nothing in the codebase can put a message in the outbox.
    """

    def test_no_send_function_in_mailbox(self):
        for name in ("send", "send_message", "send_email", "send_draft"):
            self.assertFalse(hasattr(mailbox, name), f"mailbox must not expose {name}()")

    def test_no_send_tool_registered(self):
        for name in ("send", "send_email", "send_message"):
            self.assertNotIn(name, agent.TOOL_FNS)
            self.assertNotIn(name, agent.TOOL_SCHEMAS)

    def test_graph_scopes_omit_mail_send(self):
        # Without Mail.Send the Outlook token literally cannot send.
        self.assertNotIn("Mail.Send", email_sources.MS_SCOPES)

    def test_gmail_scopes_omit_send_scope(self):
        self.assertFalse(any("gmail.send" in s for s in email_sources.GMAIL_SCOPES))

    def test_draft_email_tool_says_not_sent(self):
        # Stub create_draft so no network is touched; the tool must signal "not sent".
        original = mailbox.create_draft
        mailbox.create_draft = lambda *a, **k: {"ok": True, "id": "d1", "provider": "gmail",
                                                "account_id": k.get("account_id", "x"), "link": ""}
        try:
            out = agent._tool_draft_email(account_id="gmail-x", to="a@b.com", body="hi")
        finally:
            mailbox.create_draft = original
        self.assertIn("NOT sent", out)

    def test_draft_email_not_in_readonly_chat_tools(self):
        # A read-only chat turn must never be able to draft. draft_email is a write
        # tool, gated like write_note — only agents that opt in receive it.
        self.assertNotIn("draft_email", agent.CHAT_TOOLS)


class MailboxSafetyTests(unittest.TestCase):
    """Token store is traversal-safe and tokens never leak into API output."""

    def test_account_path_rejects_traversal(self):
        for bad in ("../evil", "..\\evil", "a/b", "sub/../x"):
            with self.assertRaises(mailbox.MailboxError):
                mailbox._account_path(bad)

    def test_account_path_stays_in_store(self):
        p = mailbox._account_path("gmail-ok_example_com")
        self.assertEqual(p.parent, mailbox.TOKENS_DIR.resolve())

    def test_tokens_never_leak_in_account_listing(self):
        # Plant a fake account file carrying a secret token, then confirm neither
        # list_accounts nor accounts_overview echoes the token back.
        import json as _json
        mailbox.TOKENS_DIR.mkdir(parents=True, exist_ok=True)
        path = mailbox.TOKENS_DIR / "gmail-leakcheck_example_com.json"
        path.write_text(_json.dumps({
            "id": "gmail-leakcheck_example_com", "provider": "gmail",
            "address": "leakcheck@example.com",
            "google": {"token": "SECRET_DO_NOT_LEAK", "refresh_token": "RT_SECRET"},
        }), encoding="utf-8")
        try:
            accts = mailbox.list_accounts()
            overview = mailbox.accounts_overview()  # refresh fails gracefully (no net)
        finally:
            path.unlink(missing_ok=True)
        blob = _json.dumps(accts) + _json.dumps(overview)
        self.assertNotIn("SECRET_DO_NOT_LEAK", blob)
        self.assertNotIn("RT_SECRET", blob)
        # The planted account is still surfaced (metadata only).
        self.assertTrue(any(a["id"] == "gmail-leakcheck_example_com" for a in accts))


class EmailRouteTests(unittest.TestCase):
    """The email endpoints return the right shapes; mailbox is stubbed (no network)."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        self._orig = {n: getattr(mailbox, n) for n in
                      ("accounts_overview", "fetch_inbox", "read_message", "create_draft")}

    def tearDown(self):
        for n, fn in self._orig.items():
            setattr(mailbox, n, fn)

    def test_api_inboxes_shape(self):
        mailbox.accounts_overview = lambda: {"accounts": [
            {"id": "gmail-x", "provider": "gmail", "address": "x@y.com", "unread": 3, "status": "ok"}],
            "errors": []}
        r = self.client.get("/api/inboxes")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["accounts"][0]["unread"], 3)

    def test_api_inbox_lists_messages(self):
        mailbox.fetch_inbox = lambda account_id, limit=25, query="": {
            "account": {"id": account_id}, "query": query,
            "messages": [{"id": "m1", "from": "a@b.com", "subject": "Hi", "unread": True}]}
        r = self.client.get("/api/inbox/gmail-x")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["messages"][0]["id"], "m1")

    def test_api_inbox_propagates_error_status(self):
        def boom(*a, **k):
            raise mailbox.MailboxError("reconnect needed", 401)
        mailbox.fetch_inbox = boom
        r = self.client.get("/api/inbox/gmail-x")
        self.assertEqual(r.status_code, 401)
        self.assertIn("error", r.get_json())

    def test_api_draft_requires_account(self):
        r = self.client.post("/api/email/draft", json={"to": "a@b.com"})
        self.assertEqual(r.status_code, 400)

    def test_api_draft_creates(self):
        seen = {}
        def fake(account_id, to="", subject="", body="", reply_to_msg_id=""):
            seen.update(account_id=account_id, to=to, reply=reply_to_msg_id)
            return {"ok": True, "id": "d9", "provider": "gmail", "account_id": account_id, "link": ""}
        mailbox.create_draft = fake
        r = self.client.post("/api/email/draft",
                             json={"account_id": "gmail-x", "to": "a@b.com", "body": "hi"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["id"], "d9")
        self.assertEqual(seen["account_id"], "gmail-x")


class ImportantMailTests(unittest.TestCase):
    """v1.23: the overview's Important-mail panel — deterministic scoring + route.

    Offline: list_accounts/fetch_inbox are mocked; the scorer and date parser are
    pure. Proves work/school mail scores in, marketing scores out, the date
    cutoff drops stale mail, and the route degrades with no inbox connected.
    """

    def test_scorer_boosts_school_and_work(self):
        score, why = mailbox._importance_score({
            "subject": "Assignment 3 due Friday", "snippet": "submission deadline",
            "from": "prof@example.edu", "unread": True})
        self.assertGreaterEqual(score, email_sources.IMPORTANT_MIN_SCORE)
        self.assertIn("assignment", why)
        self.assertIn(".edu", why)

    def test_scorer_penalizes_marketing(self):
        score, _ = mailbox._importance_score({
            "subject": "50% off sale — free shipping!", "snippet": "unsubscribe here",
            "from": "deals@shop.com", "unread": True})
        self.assertLess(score, email_sources.IMPORTANT_MIN_SCORE)

    def test_parse_msg_date_both_formats(self):
        rfc = mailbox._parse_msg_date("Fri, 10 Jul 2026 09:30:00 -0400")
        iso = mailbox._parse_msg_date("2026-07-10T13:30:00Z")
        self.assertEqual(rfc, iso)
        self.assertIsNone(mailbox._parse_msg_date("not a date"))

    def test_important_messages_filters_and_sorts(self):
        orig_accounts, orig_fetch = mailbox.list_accounts, mailbox.fetch_inbox
        from datetime import datetime, timedelta, timezone
        fresh = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime(
            "%a, %d %b %Y %H:%M:%S +0000")
        stale = (datetime.now(timezone.utc) - timedelta(days=10)).strftime(
            "%a, %d %b %Y %H:%M:%S +0000")
        mailbox.list_accounts = lambda: [
            {"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        mailbox.fetch_inbox = lambda aid, limit=25, query="": {"messages": [
            {"id": "m1", "subject": "Interview schedule", "snippet": "onboarding",
             "from": "HR <hr@corp.com>", "date": fresh, "unread": True},
            {"id": "m2", "subject": "Exam deadline", "snippet": "",
             "from": "prof@example.edu", "date": stale, "unread": True},   # too old
            {"id": "m3", "subject": "Weekend sale", "snippet": "unsubscribe",
             "from": "promo@shop.com", "date": fresh, "unread": False},  # junk
        ]}
        try:
            out = mailbox.important_messages()
        finally:
            mailbox.list_accounts, mailbox.fetch_inbox = orig_accounts, orig_fetch
        self.assertTrue(out["available"])
        self.assertEqual([m["subject"] for m in out["messages"]], ["Interview schedule"])
        self.assertEqual(out["messages"][0]["from"], "HR")
        self.assertEqual(out["messages"][0]["account"], "x")

    def test_route_degrades_with_no_accounts(self):
        dashboard_app.app.config["TESTING"] = True
        client = dashboard_app.app.test_client()
        orig = mailbox.list_accounts
        mailbox.list_accounts = lambda: []
        try:
            r = client.get("/api/mail/important")
        finally:
            mailbox.list_accounts = orig
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertFalse(body["available"])
        self.assertEqual(body["messages"], [])


class MailJevTests(unittest.TestCase):
    """Jev mail labeler + dataset: truth table, response parsing, idempotent
    collection, and the Important-mail panel ranking by stored Jev labels.

    Offline: the dataset points at a temp SQLite file, the mail provider and the
    TypeSafe HTTP call are mocked.
    """

    def setUp(self):
        import tempfile
        import mail_dataset
        import mail_jev
        self.ds, self.jev = mail_dataset, mail_jev
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_db = mail_dataset.DB_PATH
        mail_dataset.DB_PATH = Path(self.tmp.name) / "mail.sqlite3"

    def tearDown(self):
        self.ds.DB_PATH = self.orig_db
        self.tmp.cleanup()

    def _p(self, life=0.0, career=0.0, ship=0.0, timed=0.0, bill=0.0, net=0.0, alert=0.0):
        return {"life_altering": life, "career": career, "package_shipping": ship,
                "time_sensitive": timed, "billing": bill, "linkedin_network": net,
                "job_alert": alert}

    def test_importance_truth_table(self):
        imp = self.jev.importance
        self.assertEqual(imp(self._p(life=0.9, career=0.9))[0], 3)
        self.assertEqual(imp(self._p(bill=0.9, timed=0.95)), (0, "billing"))
        self.assertEqual(imp(self._p(net=0.8, career=0.9)), (0, "linkedin network"))
        self.assertEqual(imp(self._p(alert=0.9, career=0.9)), (1, "job alert"))
        self.assertEqual(imp(self._p(career=0.8, ship=0.9)), (2, "career"))
        self.assertEqual(imp(self._p(timed=0.85, ship=0.9)), (2, "time-sensitive"))
        self.assertEqual(imp(self._p(timed=0.5, ship=0.9)), (1, "review: time-sensitive?"))
        self.assertEqual(imp(self._p(life=0.5)), (1, "review: life-altering?"))
        self.assertEqual(imp(self._p(career=0.5, ship=0.9)), (1, "review: career?"))
        self.assertEqual(imp(self._p(ship=0.95)), (1, "shipping"))
        self.assertEqual(imp(self._p(ship=0.5)), (0, "routine"))
        self.assertEqual(imp(self._p()), (0, "routine"))

    def _fake_response(self, body: dict):
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(body).encode("utf-8")
        resp.__enter__.return_value = resp
        return resp

    def test_ask_parses_answers_and_rejects_malformed(self):
        good = {"model": "jev-1.14.0", "usage": {"input_tokens": 321},
                "answers": {k: {"type": "noul", "noul": 0.25} for k in self.jev.QUESTIONS}}
        with mock.patch("urllib.request.urlopen", return_value=self._fake_response(good)) as u:
            out = self.jev.ask(self.jev.build_request({"subject": "hi"}), "k")
        sent = json.loads(u.call_args[0][0].data)
        self.assertEqual(set(sent["questions"]), set(self.jev.QUESTIONS))
        self.assertEqual(sent["state"]["email"]["subject"], "hi")
        self.assertEqual(out["input_tokens"], 321)
        self.assertEqual(out["answers"]["career"], 0.25)
        bad = {"answers": {"career": {"type": "noul", "noul": 0.9}}}  # others missing
        with mock.patch("urllib.request.urlopen", return_value=self._fake_response(bad)):
            with self.assertRaises(self.jev.JevError):
                self.jev.ask(self.jev.build_request({}), "k")

    def test_budget_is_a_lifetime_cap(self):
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "list_message_ids", return_value=["b1", "b2"]), \
             mock.patch.object(mailbox, "read_messages",
                               side_effect=lambda aid, ids: [self._gmail_msg(i) for i in ids]):
            self.ds.collect("gmail-x", progress=lambda s: None)
        first = self.ds.unlabeled("jev", self.jev.RUBRIC_VERSION, None)[0]
        # A prior run already spent 30M tokens (~$1.26) of a $1 cap.
        self.ds.save_label(first["training_id"], "jev", self.jev.RUBRIC_VERSION,
                           "jev-1.14.0", self._p(), 30_000_000, "fp")
        with mock.patch.object(self.jev, "api_key", return_value="k"), \
             mock.patch.object(self.jev, "ask") as ask:
            out = self.jev.label(1.0, progress=lambda s: None)
        ask.assert_not_called()
        self.assertEqual(out["labeled"], 0)

    def test_clean_body_reduces_urls_and_whitespace(self):
        out = self.ds.clean_body("Track &amp; go:  https://t.ups.com/x?id=1\n\n\n​Done")
        self.assertEqual(out, "Track & go: [link: t.ups.com]\nDone")

    def _gmail_msg(self, mid, subject="Hello", body="body text"):
        return {"id": mid, "thread_id": "t" + mid, "from": "A <a@x.com>", "to": "me@x.com",
                "subject": subject, "date": "Fri, 10 Jul 2026 09:30:00 -0400",
                "message_id": f"<{mid}@x>", "snippet": "snip", "body": body}

    def test_collect_is_idempotent_and_skips_failures(self):
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        reads = []

        def read(aid, ids):
            reads.append(list(ids))
            return [mailbox.MailboxError("429") if i == "m3" else self._gmail_msg(i)
                    for i in ids]

        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "list_message_ids", return_value=["m1", "m2", "m3"]), \
             mock.patch.object(mailbox, "read_messages", side_effect=read):
            first = self.ds.collect("gmail-x", progress=lambda s: None)
            second = self.ds.collect("gmail-x", progress=lambda s: None)
        self.assertEqual(first, {"listed": 3, "added": 2, "failed": 1})
        self.assertEqual(reads[1], ["m3"])  # only the failed read is retried
        self.assertEqual(second["added"], 0)
        rows = self.ds.unlabeled("jev", "v", None)
        self.assertEqual([r["review_number"] for r in rows], ["M00001", "M00002"])

    def test_panel_ranks_by_jev_labels(self):
        from datetime import datetime, timedelta, timezone
        fresh = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime(
            "%a, %d %b %Y %H:%M:%S +0000")
        msgs = [
            {"id": "j1", "subject": "Quick question", "snippet": "", "from": "Rec <r@co.com>"},
            {"id": "j2", "subject": "Exam deadline", "snippet": "", "from": "p@example.edu"},
            {"id": "j3", "subject": "Interview offer project", "snippet": "",
             "from": "news@digest.com"},
            {"id": "j4", "subject": "Exam schedule posted", "snippet": "", "from": "p@example.edu"},
        ]
        for m in msgs:
            m.update(date=fresh, unread=False)
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        msgs.append({"id": "j5", "subject": "Invoice due: action required", "snippet": "",
                     "from": "billing@saas.com", "date": fresh, "unread": True})
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "list_message_ids",
                               return_value=["j1", "j2", "j3", "j5"]), \
             mock.patch.object(mailbox, "read_messages",
                               side_effect=lambda aid, ids: [self._gmail_msg(i) for i in ids]):
            self.ds.collect("gmail-x", progress=lambda s: None)
        answers = {"j1": self._p(career=0.95),            # no keywords, Jev says career
                   "j2": self._p(),                       # Jev routine, heuristic school
                   "j3": self._p(career=0.1),             # keyword bait, Jev routine
                   "j5": self._p(bill=0.97, timed=0.9)}   # billing: hidden despite keywords
        for row in self.ds.unlabeled("jev", self.jev.RUBRIC_VERSION, None):
            self.ds.save_label(row["training_id"], "jev", self.jev.RUBRIC_VERSION,
                               "jev-1.14.0", answers[row["provider_message_id"]], 10, "fp")
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "fetch_inbox", return_value={"messages": msgs}):
            out = mailbox.important_messages()
        got = [(m["subject"], m["importance"]) for m in out["messages"]]
        # Jev-confirmed career (no keywords) leads; unlabeled j4 keeps the old
        # heuristic rank; Jev-routine j2/j3 drop to the heuristic floor (tier 1);
        # billing j5 is hidden outright.
        self.assertEqual(got, [("Quick question", "high"), ("Exam schedule posted", "high"),
                               ("Exam deadline", "low"),             # score 9
                               ("Interview offer project", "low")])  # score 8
        self.assertEqual(out["messages"][0]["why"], ["jev: career"])

    def _store(self, ids):
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "list_message_ids", return_value=list(ids)), \
             mock.patch.object(mailbox, "read_messages",
                               side_effect=lambda aid, got: [self._gmail_msg(i) for i in got]):
            self.ds.collect("gmail-x", progress=lambda s: None)
        return {r["provider_message_id"]: r["training_id"]
                for r in self.ds.unlabeled("nobody", "v", None)}

    def test_panel_uses_local_labels_where_jev_has_none(self):
        from datetime import datetime, timedelta, timezone
        fresh = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime(
            "%a, %d %b %Y %H:%M:%S +0000")
        rubric = self.jev.RUBRIC_VERSION
        tag = f"local:enc:{rubric}"
        tid = self._store(["n1", "n2", "n3", "n4"])
        local = {"n1": self._p(career=0.9),            # no Jev label: local decides
                 "n2": self._p(bill=0.9, career=0.9),  # local billing is hidden too
                 "n3": self._p(career=0.9)}            # Jev disagrees and wins
        self.ds.save_labels([(tid[k], v, "fp") for k, v in local.items()],
                            "local", tag, "enc")
        self.ds.save_label(tid["n3"], "jev", rubric, "jev-1.14.0", self._p(ship=0.9), 1, "fp")
        # A model trained on another rubric doesn't count.
        self.ds.save_labels([(tid["n4"], self._p(career=0.9), "fp")],
                            "local", "local:enc:old-rubric", "enc")
        msgs = [{"id": i, "subject": s, "snippet": "", "from": "A <a@co.com>",
                 "date": fresh, "unread": False}
                for i, s in [("n1", "One"), ("n2", "Two"), ("n3", "Three"), ("n4", "Four")]]
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "fetch_inbox", return_value={"messages": msgs}):
            out = mailbox.important_messages()
        got = {m["subject"]: (m["importance"], m["why"]) for m in out["messages"]}
        self.assertEqual(got, {"One": ("high", ["local: career"]),
                               "Three": ("low", ["jev: shipping"])})

    def test_count_unscored_and_collect_query(self):
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "list_message_ids", return_value=[]) as listed, \
             mock.patch.object(mailbox, "read_messages", return_value=[]):
            self.ds.collect("gmail-x", progress=lambda s: None, query="newer_than:3d")
        listed.assert_called_once_with("gmail-x", "newer_than:3d")
        tid = self._store(["u1", "u2"])
        self.assertEqual(self.ds.count_unscored(), 2)
        self.ds.save_labels([(tid["u1"], self._p(), "fp")], "local", "local:enc:r", "enc")
        self.assertEqual(self.ds.count_unscored(), 1)

    def test_refresh_predicts_only_when_something_is_unscored(self):
        import mail_refresh
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"},
                    {"id": "outlook-y", "provider": "outlook", "address": "y@x.com"}]
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(self.ds, "collect") as collect, \
             mock.patch.object(mail_refresh, "available", return_value=True), \
             mock.patch.object(mail_refresh, "_predict_missing") as predict, \
             mock.patch.object(self.ds, "count_unscored", side_effect=[0, 3]):
            mail_refresh.run_once()
            predict.assert_not_called()
            mail_refresh.run_once()
            predict.assert_called_once()
        self.assertEqual({c.args[0] for c in collect.call_args_list}, {"gmail-x"})
        self.assertIn("newer_than:3d", collect.call_args.kwargs["query"])

    def test_refresh_is_throttled_and_off_without_a_model(self):
        import mail_refresh
        with mock.patch.object(mail_refresh, "_last_started", 0.0), \
             mock.patch.object(mail_refresh, "_running", False), \
             mock.patch.object(mail_refresh, "run_once") as run:
            with mock.patch.object(mail_refresh, "available", return_value=False):
                self.assertFalse(mail_refresh.start())
            run.assert_not_called()
            with mock.patch.object(mail_refresh, "available", return_value=True):
                self.assertTrue(mail_refresh.start())
                deadline = time.monotonic() + 5
                while mail_refresh._running and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(mail_refresh.start())  # finished, not due again yet
            run.assert_called_once()

    # ── Formatted reader + your verdicts ─────────────────────────────────────

    def test_sanitize_html_drops_active_content_keeps_layout(self):
        raw = ('<style>p{color:red}</style><p onclick="x()" style="color:blue">Hi</p>'
               '<script>alert(1)</script><iframe src="https://e.vil"></iframe>'
               '<meta http-equiv="refresh" content="0;url=https://e.vil"><base href="https://e.vil/">'
               '<a href="javascript:alert(1)">x</a><img src="https://cdn.x.com/a.png">')
        out = mailbox.sanitize_html(raw)
        for bad in ("<script", "onclick", "<iframe", "http-equiv", "<base", "javascript:"):
            self.assertNotIn(bad, out)
        for kept in ("<style>p{color:red}</style>", 'style="color:blue"',
                     '<img src="https://cdn.x.com/a.png">'):
            self.assertIn(kept, out)

    def test_gmail_rich_read_inlines_cid_images_only_when_asked(self):
        import base64 as b64
        enc = lambda s: b64.urlsafe_b64encode(s if isinstance(s, bytes) else s.encode()).decode()
        payload = {"mimeType": "multipart/related", "headers": [{"name": "Subject", "value": "S"}],
                   "parts": [
                       {"mimeType": "text/plain", "body": {"data": enc("plain")}},
                       {"mimeType": "text/html",
                        "headers": [{"name": "Content-Type", "value": 'text/html; charset="utf-8"'}],
                        "body": {"data": enc('<p>Hi</p><img src="cid:logo@x">')}},
                       {"mimeType": "image/png", "headers": [{"name": "Content-ID", "value": "<logo@x>"}],
                        "body": {"attachmentId": "att1", "size": 3}}]}
        calls = []

        def api(method, url, token, body=None):
            calls.append(url)
            if "/attachments/att1" in url:
                return {"data": enc(b"PNG")}
            return {"id": "m1", "payload": payload, "labelIds": []}

        acct = {"id": "gmail-x", "provider": "gmail"}
        with mock.patch.object(mailbox, "_api", side_effect=api):
            plain = mailbox._gmail_read(acct, "t", "m1")
            self.assertNotIn("html", plain)
            self.assertEqual(len(calls), 1)            # no attachment fetch on a plain read
            rich = mailbox._gmail_read(acct, "t", "m1", rich=True)
        self.assertEqual(rich["body"], "plain")
        self.assertIn('src="data:image/png;base64,UE5H"', rich["html"])
        self.assertNotIn("cid:", rich["html"])

    def _panel(self, msgs):
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "fetch_inbox", return_value={"messages": msgs}):
            return {m["subject"]: m for m in mailbox.important_messages()["messages"]}

    def _fresh_msgs(self, pairs):
        from datetime import datetime, timedelta, timezone
        fresh = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime(
            "%a, %d %b %Y %H:%M:%S +0000")
        return [{"id": i, "subject": s, "snippet": "", "from": "A <a@co.com>",
                 "date": fresh, "unread": False} for i, s in pairs]

    def test_verdicts_override_the_panel_and_snapshot_unstored_mail(self):
        tid = self._store(["v1"])
        self.ds.save_label(tid["v1"], "jev", self.jev.RUBRIC_VERSION, "jev-1.14.0",
                           self._p(career=0.95), 1, "fp")
        accounts = [{"id": "gmail-x", "provider": "gmail", "address": "x@gmail.com"}]
        with mock.patch.object(mailbox, "list_accounts", return_value=accounts), \
             mock.patch.object(mailbox, "read_messages",
                               side_effect=lambda aid, ids, workers=4: [self._gmail_msg(i) for i in ids]) as rd:
            self.ds.set_feedback("gmail-x", "v1", False, "overview")   # stored: no read
            rd.assert_not_called()
            self.ds.set_feedback("gmail-x", "v2", True, "inbox")       # unstored: snapshot it
            rd.assert_called_once()
        msgs = self._fresh_msgs([("v1", "Career mail"), ("v2", "Plain note")])
        got = self._panel(msgs)
        self.assertNotIn("Career mail", got)                   # hidden despite Jev's career
        self.assertEqual(got["Plain note"]["why"], ["you: important"])
        self.assertEqual((got["Plain note"]["id"], got["Plain note"]["marked"]), ("v2", True))
        self.assertEqual(self.ds.feedback_for("gmail-x", ["v1", "v2", "zz"]),
                         {"v1": False, "v2": True})
        self.ds.set_feedback("gmail-x", "v1", None)            # clearing restores Jev's call
        self.assertEqual(self._panel(msgs)["Career mail"]["why"], ["jev: career"])

    def test_learned_output_promotes_and_hides_past_thresholds(self):
        tid = self._store(["l1", "l2", "l3"])
        tag = f"local:enc:{self.jev.RUBRIC_VERSION}"
        rows = [(tid["l1"], {**self._p(), "important": 0.9}, "fp"),          # promoted
                (tid["l2"], {**self._p(career=0.9), "important": 0.1}, "fp"),  # hidden
                (tid["l3"], {**self._p(career=0.9), "important": 0.5}, "fp")]  # no opinion
        self.ds.save_labels(rows, "local", tag, "enc")
        got = self._panel(self._fresh_msgs([("l1", "One"), ("l2", "Two"), ("l3", "Three")]))
        self.assertEqual(got["One"]["why"], ["learned: important"])
        self.assertNotIn("Two", got)
        self.assertEqual(got["Three"]["why"], ["local: career"])

    def test_feedback_route_validates_and_skips_retrain_in_tests(self):
        import mail_refresh
        dashboard_app.app.config["TESTING"] = True
        client = dashboard_app.app.test_client()
        self.assertEqual(client.post("/api/mail/feedback", json={"account_id": "a"}).status_code, 400)
        self.assertEqual(client.post("/api/mail/feedback", json={
            "account_id": "a", "id": "m", "important": "yes"}).status_code, 400)
        with mock.patch.object(self.ds, "set_feedback") as sf, \
             mock.patch.object(mail_refresh, "schedule_retrain") as sched:
            body = client.post("/api/mail/feedback", json={
                "account_id": "gmail-x", "id": "m1", "important": False,
                "surface": "overview"}).get_json()
        sf.assert_called_once_with("gmail-x", "m1", False, "overview")
        sched.assert_not_called()
        self.assertEqual(body, {"ok": True, "important": False, "retrain": False})

    def test_inbox_route_adds_marks_and_email_route_passes_rich(self):
        dashboard_app.app.config["TESTING"] = True
        client = dashboard_app.app.test_client()
        listing = {"account": {}, "query": "", "messages": [{"id": "a"}, {"id": "b"}]}
        with mock.patch.object(mailbox, "fetch_inbox", return_value=listing), \
             mock.patch.object(self.ds, "feedback_for", return_value={"b": True}):
            got = client.get("/api/inbox/gmail-x").get_json()["messages"]
        self.assertEqual([m["marked"] for m in got], [None, True])
        with mock.patch.object(mailbox, "read_message", return_value={"id": "a"}) as rm, \
             mock.patch.object(self.ds, "feedback_for", return_value={}):
            client.get("/api/email/gmail-x/a?rich=1")
            client.get("/api/email/gmail-x/a")
        self.assertEqual([c.kwargs["rich"] for c in rm.call_args_list], [True, False])

    def test_retrain_is_debounced_and_off_without_a_model(self):
        import mail_refresh
        with mock.patch.object(mail_refresh, "available", return_value=False):
            self.assertFalse(mail_refresh.schedule_retrain())
        with mock.patch.object(mail_refresh, "available", return_value=True), \
             mock.patch.object(mail_refresh, "_classifier", return_value=True) as run:
            self.assertTrue(mail_refresh.schedule_retrain(delay=0.2))
            self.assertTrue(mail_refresh.schedule_retrain(delay=0.2))   # restarts the timer
            deadline = time.monotonic() + 5
            while run.call_count < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.3)
        self.assertEqual([c.args for c in run.call_args_list], [("train",), ("predict",)])
        self.assertEqual(mail_refresh.retrain_state["status"], "idle")

    def test_route_does_not_refresh_in_tests(self):
        import mail_refresh
        dashboard_app.app.config["TESTING"] = True
        out = {"available": True, "messages": [], "errors": []}
        with mock.patch.object(mailbox, "important_messages", return_value=out), \
             mock.patch.object(mail_refresh, "start") as start:
            body = dashboard_app.app.test_client().get("/api/mail/important").get_json()
        start.assert_not_called()
        self.assertFalse(body["refreshing"])


class ChatStoreTests(unittest.TestCase):
    """Multi-chat store (v1.20): CRUD round-trip + traversal-guarded ids.

    The store is pointed at a temp dir so tests never touch real transcripts.
    """

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        self._orig_dir = chats.CHATS_DIR
        self._tmp = tempfile.TemporaryDirectory()
        chats.CHATS_DIR = Path(self._tmp.name)

    def tearDown(self):
        chats.CHATS_DIR = self._orig_dir
        self._tmp.cleanup()

    def test_list_chats_shape(self):
        r = self.client.get("/api/chats")
        self.assertEqual(r.status_code, 200)
        self.assertIsInstance(r.get_json().get("chats"), list)

    def test_crud_round_trip(self):
        # create
        r = self.client.post("/api/chats")
        self.assertEqual(r.status_code, 200)
        obj = r.get_json()
        cid = obj["id"]
        self.assertRegex(cid, r"^c_[0-9a-f]{32}$")
        # save with messages → title derived from the first user turn
        obj["messages"] = [{"role": "user", "content": "hello store"},
                           {"role": "assistant", "content": "hi", "model": "m"}]
        r = self.client.put(f"/api/chats/{cid}", json=obj)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["title"], "hello store")
        # load
        r = self.client.get(f"/api/chats/{cid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()["messages"]), 2)
        # listed, most recent first, metadata only
        listed = self.client.get("/api/chats").get_json()["chats"]
        self.assertEqual(listed[0]["id"], cid)
        self.assertEqual(listed[0]["messages"], 2)   # count, not bodies
        # delete
        r = self.client.delete(f"/api/chats/{cid}")
        self.assertTrue(r.get_json()["deleted"])
        self.assertEqual(self.client.get(f"/api/chats/{cid}").status_code, 404)

    def test_missing_chat_404(self):
        self.assertEqual(self.client.get("/api/chats/c_" + "0" * 32).status_code, 404)

    def test_bad_id_rejected(self):
        # anything that isn't a minted c_<hex32> id is refused before touching disk
        for bad in ("..", "../../etc", "c_short", "C_" + "A" * 32, "c_" + "g" * 32):
            with self.assertRaises(chats.ChatStoreError) as ctx:
                chats._chat_path(bad)
            self.assertEqual(ctx.exception.status, 400)
        # and through the route: a bad id on PUT is a 400, never a write
        r = self.client.put("/api/chats/c_evil", json={"messages": []})
        self.assertEqual(r.status_code, 400)

    def test_put_body_id_cannot_redirect_write(self):
        cid = self.client.post("/api/chats").get_json()["id"]
        other = "c_" + "f" * 32
        self.client.put(f"/api/chats/{cid}",
                        json={"id": other, "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(self.client.get(f"/api/chats/{other}").status_code, 404)
        self.assertEqual(len(self.client.get(f"/api/chats/{cid}").get_json()["messages"]), 1)

    def test_concurrent_saves_never_leave_partial_json(self):
        import threading

        obj = chats.create_chat()
        errors = []

        def write(index):
            try:
                chats.save_chat({**obj, "messages": [
                    {"role": "user", "content": f"message {index}"}
                ]})
            except Exception as exc:  # noqa: BLE001 — collected for the assertion
                errors.append(exc)

        workers = [threading.Thread(target=write, args=(i,)) for i in range(12)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        self.assertEqual(errors, [])
        loaded = chats.load_chat(obj["id"])
        self.assertRegex(loaded["messages"][0]["content"], r"^message \d+$")
        self.assertEqual(list(chats.CHATS_DIR.glob("*.tmp")), [])


class SettingsTests(unittest.TestCase):
    """The settings store round-trips, rejects junk, and never leaks secrets."""

    @classmethod
    def setUpClass(cls):
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        # Isolate every test from the real (gitignored) store.
        import tempfile
        import config
        self._config = config
        self._orig_path = config.CONFIG_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.CONFIG_PATH = Path(self._tmp.name) / ".config.json"
        # The model catalog probes the Claude CLI; never spend real calls in tests.
        self._probe = mock.patch.object(router, "_claude_probe",
                                        return_value={"ok": True, "reason": ""})
        self._probe.start()

    def tearDown(self):
        self._probe.stop()
        self._config.CONFIG_PATH = self._orig_path
        self._tmp.cleanup()

    def test_get_returns_defaults_and_vault_root(self):
        r = self.client.get("/api/settings")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["settings"]["theme"], "dark")
        self.assertTrue(d["vault_root"])

    def test_post_round_trips(self):
        r = self.client.post("/api/settings", json={"theme": "light", "accent": "#a06a24",
                                                    "default_tier": "claude",
                                                    "landing_enabled": False})
        self.assertEqual(r.status_code, 200)
        d = self.client.get("/api/settings").get_json()["settings"]
        self.assertEqual(d["theme"], "light")
        self.assertEqual(d["accent"], "#a06a24")
        self.assertEqual(d["default_tier"], "claude")
        self.assertFalse(d["landing_enabled"])

    def test_design_round_trips_and_is_validated(self):
        d = self.client.get("/api/settings").get_json()["settings"]
        self.assertEqual(d["design"], "classic")
        r = self.client.post("/api/settings", json={"design": "terminal"})
        self.assertEqual(r.status_code, 200)
        d = self.client.get("/api/settings").get_json()["settings"]
        self.assertEqual(d["design"], "terminal")
        self.assertEqual(
            self.client.post("/api/settings", json={"design": "neon"}).status_code, 400)

    def test_unknown_key_rejected(self):
        r = self.client.post("/api/settings", json={"evil": 1})
        self.assertEqual(r.status_code, 400)

    def test_bad_values_rejected(self):
        self.assertEqual(
            self.client.post("/api/settings", json={"theme": "solarized"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/settings", json={"accent": "red"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/settings", json={"default_tier": "banana"}).status_code, 400)

    def test_secrets_are_never_returned(self):
        self.client.post("/api/settings", json={"anthropic_api_key": "sk-ant-secret123"})
        raw = self.client.get("/api/settings").get_data(as_text=True)
        self.assertNotIn("secret123", raw)
        d = json.loads(raw)["settings"]
        self.assertEqual(d["anthropic_api_key"], {"set": True})
        # ...but the store itself resolves it (env, then file)
        self.assertEqual(
            self._config.secret("anthropic_api_key", "NO_SUCH_ENV_VAR__"), "sk-ant-secret123")

    def test_secret_clears_with_empty_string(self):
        self.client.post("/api/settings", json={"openai_api_key": "sk-x"})
        self.client.post("/api/settings", json={"openai_api_key": ""})
        d = self.client.get("/api/settings").get_json()["settings"]
        self.assertEqual(d["openai_api_key"], {"set": False})

    def test_router_status_includes_openai(self):
        d = self.client.get("/api/router/status").get_json()
        self.assertIn("openai", d)
        self.assertEqual(d["openai"]["backend"], "openai")
        self.assertIn("available", d["openai"])
        self.assertIn("chatgpt", d)
        self.assertEqual(d["chatgpt"]["backend"], "codex-cli")
        self.assertIn("available", d["chatgpt"])
        self.assertIn("auth_state", d["chatgpt"])
        self.assertIn("auth_reason", d["chatgpt"])
        self.assertEqual(d["gemini"]["backend"], "gemini")
        self.assertEqual(d["google"]["backend"], "gemini-cli")
        self.assertIn("auth_state", d["google"])

    def test_agent_model_catalog_includes_current_chatgpt_family(self):
        with mock.patch.object(router, "claude_cli_models", return_value={
                "state": "checking", "models": [], "default_ok": None,
                "rejected": {}, "checked_at": None}):
            models = self.client.get("/api/agent/models").get_json()["tiers"]["chatgpt"]["models"]
        self.assertEqual(
            models[-3:],
            ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"],
        )

    def test_agent_model_catalog_offers_anthropic_models(self):
        with mock.patch.object(router, "claude_cli_models", return_value={
                "state": "checking", "models": [], "default_ok": None,
                "rejected": {}, "checked_at": None}):
            tiers = self.client.get("/api/agent/models").get_json()["tiers"]
        smart = tiers["smart"]["models"]
        self.assertEqual(smart[0], tiers["smart"]["model"])   # Settings model first
        self.assertIn("claude-opus-5-5", smart)
        self.assertEqual(len(smart), len(set(smart)))
        # Before the first probe finishes, every candidate is offered.
        self.assertIn("opus", tiers["claude"]["models"])

    def test_claude_models_keep_only_probed_valid_ones(self):
        def probe(exe, model):
            return {"ok": model in ("opus", "sonnet"), "reason": "" if model in ("opus", "sonnet")
                    else "You're out of usage credits."}
        saved = dict(router._CLAUDE_MODELS)
        try:
            with mock.patch.object(router, "_claude_cli_path", return_value="claude-test"), \
                 mock.patch.object(router, "_claude_probe", side_effect=probe):
                out = router.claude_cli_models(refresh=True, wait=True)
                tiers = self.client.get("/api/agent/models").get_json()["tiers"]
        finally:
            router._CLAUDE_MODELS.clear()
            router._CLAUDE_MODELS.update(saved)
        self.assertEqual(out["state"], "checked")
        self.assertEqual(out["models"], ["opus", "sonnet"])
        self.assertIs(out["default_ok"], False)
        self.assertIn("plan default", out["rejected"])
        self.assertEqual(tiers["claude"]["models"], ["opus", "sonnet"])
        self.assertIs(tiers["claude"]["default_ok"], False)

    def test_openai_key_from_store_flips_availability(self):
        import os
        if os.environ.get("OPENAI_API_KEY"):
            self.skipTest("environment already carries an OpenAI key")
        self.assertFalse(self.client.get("/api/router/status").get_json()["openai"]["available"])
        self.client.post("/api/settings", json={"openai_api_key": "sk-test"})
        self.assertTrue(self.client.get("/api/router/status").get_json()["openai"]["available"])

    def test_connect_email_validates_provider(self):
        r = self.client.post("/api/connect/email", json={"provider": "carrier-pigeon"})
        self.assertEqual(r.status_code, 400)
        r = self.client.get("/api/connect/status")
        self.assertEqual(r.status_code, 200)
        self.assertIn(r.get_json()["state"], ("idle", "running", "done", "error"))

    def test_openai_chat_requires_key(self):
        import os
        if os.environ.get("OPENAI_API_KEY"):
            self.skipTest("environment already carries an OpenAI key")
        with self.assertRaises(router.RouterError) as ctx:
            router.chat([{"role": "user", "content": "hi"}], tier="openai")
        self.assertEqual(ctx.exception.status, 401)

    def test_new_chat_uses_default_tier(self):
        self.client.post("/api/settings", json={"default_tier": "chatgpt"})
        cid = None
        try:
            d = self.client.post("/api/chats").get_json()
            cid = d["id"]
            self.assertEqual(d["tier"], "chatgpt")
            self.assertEqual(d["cliModel"], {})
        finally:
            if cid:
                self.client.delete(f"/api/chats/{cid}")


class UiConfigTests(unittest.TestCase):
    """v1.25 — every backend knob is settable from the UI; env still wins."""

    @classmethod
    def setUpClass(cls):
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        import config
        self._config = config
        self._orig_path = config.CONFIG_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.CONFIG_PATH = Path(self._tmp.name) / ".config.json"

    def tearDown(self):
        self._config.CONFIG_PATH = self._orig_path
        self._tmp.cleanup()

    def test_backend_knobs_round_trip(self):
        r = self.client.post("/api/settings", json={
            "ollama_model": "qwen3:8b", "claude_cli_timeout": "90",
            "ms_oauth_client_id": "0000-1111", "ms_oauth_tenant": "common",
        })
        self.assertEqual(r.status_code, 200)
        d = self.client.get("/api/settings").get_json()["settings"]
        self.assertEqual(d["ollama_model"], "qwen3:8b")
        self.assertEqual(d["claude_cli_timeout"], "90")
        self.assertEqual(d["ms_oauth_client_id"], "0000-1111")
        self.assertEqual(d["ms_oauth_tenant"], "common")

    def test_int_and_url_knobs_validated(self):
        self.assertEqual(
            self.client.post("/api/settings", json={"claude_cli_timeout": "soon"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/settings", json={"news_ttl": "-5"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/settings", json={"codex_cli_timeout": "0"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/settings", json={"news_ttl": "86401"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/settings", json={"ollama_host": "localhost:11434"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/settings", json={"openai_base": "ftp://x"}).status_code, 400)

    def test_gmail_client_json_validated_and_masked(self):
        self.assertEqual(
            self.client.post("/api/settings",
                             json={"gmail_oauth_client_json": "not json"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/settings",
                             json={"gmail_oauth_client_json": '{"web_wrong": {}}'}).status_code, 400)
        good = '{"installed": {"client_id": "abc.apps.googleusercontent.com", "client_secret": "shh42"}}'
        r = self.client.post("/api/settings", json={"gmail_oauth_client_json": good})
        self.assertEqual(r.status_code, 200)
        raw = self.client.get("/api/settings").get_data(as_text=True)
        self.assertNotIn("shh42", raw)
        self.assertEqual(json.loads(raw)["settings"]["gmail_oauth_client_json"], {"set": True})

    def test_env_wins_over_store(self):
        import os
        old = os.environ.pop("OLLAMA_MODEL", None)
        try:
            self._config.update({"ollama_model": "from-store"})
            self.assertEqual(router._ollama_model(), "from-store")
            os.environ["OLLAMA_MODEL"] = "from-env"
            self.assertEqual(router._ollama_model(), "from-env")
        finally:
            if old is None:
                os.environ.pop("OLLAMA_MODEL", None)
            else:
                os.environ["OLLAMA_MODEL"] = old
        # unset everywhere -> built-in default
        old = os.environ.pop("OLLAMA_MODEL", None)
        self._config.update({"ollama_model": ""})
        try:
            self.assertEqual(router._ollama_model(), "llama3.2")
        finally:
            if old is not None:
                os.environ["OLLAMA_MODEL"] = old

    def test_pasted_gmail_client_materializes_to_file(self):
        import os
        if os.environ.get("GMAIL_OAUTH_CLIENT"):
            self.skipTest("environment already carries a Gmail client path")
        import email_sources
        import paths
        good = '{"installed": {"client_id": "abc"}}'
        self._config.update({"gmail_oauth_client_json": good})
        orig = paths.data_dir
        paths.data_dir = lambda: Path(self._tmp.name)
        try:
            p = email_sources.gmail_client_secret_file()
            self.assertTrue(p and Path(p).exists())
            self.assertEqual(Path(p).read_text(encoding="utf-8"), good)
        finally:
            paths.data_dir = orig

    def test_ollama_pull_validates_model(self):
        self.assertEqual(self.client.post("/api/ollama/pull", json={}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/ollama/pull", json={"model": "bad name!"}).status_code, 400)
        r = self.client.get("/api/ollama/pull/status")
        self.assertEqual(r.status_code, 200)
        self.assertIn(r.get_json()["state"], ("idle", "running", "done", "error"))

    def test_claude_test_status_route(self):
        r = self.client.get("/api/claude/test/status")
        self.assertEqual(r.status_code, 200)
        self.assertIn(r.get_json()["state"], ("idle", "running", "done", "error"))

    def test_no_ui_string_points_at_cli_setup(self):
        # The UI must never tell the user to edit .env or run connect_email.py.
        html = (Path(dashboard_app.__file__).parent / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.assertNotIn("connect_email.py", html)
        self.assertNotIn("GMAIL_OAUTH_CLIENT", html)

    def test_settings_save_never_pins_the_accent_swatch(self):
        # An <input type="color"> always reports a value, so posting it raw pinned
        # the dark amber as an explicit accent on every save — which then beat the
        # light theme's own accent after a refresh. The Save payload must carry the
        # tracked choice (stgAccentValue, "" = follow the theme) instead.
        html = (Path(dashboard_app.__file__).parent / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("accent: stgAccentValue,", html)
        self.assertNotIn("getElementById('stg-accent').value,", html)

    # ── Calendar view ──
    def test_calendar_view_is_wired_up(self):
        # Nav button, view section, and the setView hook must all agree on the
        # same view name, or the tab renders a blank pane.
        html = (Path(dashboard_app.__file__).parent / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("""data-view="calendar" onclick="setView('calendar')""", html)
        self.assertIn("""<section class="view" data-view="calendar" hidden>""", html)
        self.assertIn("if (v === 'calendar') renderCalendar();", html)
        self.assertIn('id="cal-grid"', html)

    def test_calendar_dates_are_integer_ordinals_not_parsed_dates(self):
        # new Date('2026-08-10') is UTC midnight, so a local-time round trip
        # drops every deadline one cell early for west-of-UTC users. Every
        # comparison must run on Date.UTC(y, m, d) day ordinals instead, and a
        # value that isn't a plain ISO date must be rejected, not guessed at.
        html = (Path(dashboard_app.__file__).parent / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("function calOrd(y, m, d) { return Date.UTC(y, m, d) / 86400000; }", html)
        self.assertIn("const p = /^(\\d{4})-(\\d{2})-(\\d{2})/.exec(String(s || ''));", html)
        self.assertIn("return p ? calOrd(+p[1], +p[2] - 1, +p[3]) : null;", html)

    def test_browse_double_click_opens_files_in_the_default_app(self):
        # The tree is rebuilt on every selection, so a native dblclick listener
        # would never fire there; both panes route clicks through vaultClickNode,
        # which pairs them itself and only opens files.
        html = (Path(dashboard_app.__file__).parent / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("function vaultClickNode(node, reveal = false)", html)
        self.assertIn("if (isDouble) vaultOpenExternally(node);", html)
        self.assertIn("if (!node || !node.path || (node.kind === 'folder' && !reveal)) return;", html)
        self.assertIn("fetch('/api/vault-open', {", html)
        self.assertIn("vaultClickNode(d, true)", html)          # graph node
        self.assertIn("vaultClickNode(node, true)", html)       # tree row

    def test_calendar_spans_creation_date_through_deadline(self):
        # An assignment occupies every day from its `date:` to its `deadline:`,
        # so open work shows on today's column rather than only on its due day —
        # but no further back than CAL_MAX_LEAD_DAYS, so a note assigned months
        # ahead draws a two-week run into its deadline instead of an unbroken
        # band across every month. Exams collapse to their deadline day, and so
        # does a missing/backwards `date:`.
        html = (Path(dashboard_app.__file__).parent / "templates" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("const CAL_MAX_LEAD_DAYS = 14;", html)
        self.assertIn("const dated = isExam ? end : calParseOrd(t.date);", html)
        self.assertIn(
            "const start = (dated === null || dated > end) ? end "
            ": Math.max(dated, end - CAL_MAX_LEAD_DAYS);", html)
        # repeat(0, ...) is invalid CSS and would drop the whole track list; the
        # trailing 6px track pads the last lane off the day cells' bottom edge.
        self.assertIn("const tracks = rows ? `auto repeat(${rows}, auto) 6px` : 'auto';", html)

    def test_tasks_expose_both_dates_for_the_calendar(self):
        # The calendar has no endpoint of its own — it reads /api/tasks, and now
        # needs `date` (span start) as well as `deadline` (span end).
        for t in self.client.get("/api/tasks").get_json():
            self.assertIn("deadline", t)
            self.assertIn("date", t)
            self.assertIsInstance(t["deadline"], str)
            self.assertIsInstance(t["date"], str)

    # ── Personalization (v1.33) ──
    def test_personalization_defaults_and_catalog(self):
        d = self.client.get("/api/settings").get_json()
        p = d["settings"]["personalization"]
        self.assertEqual(p["job_interests"], [])
        self.assertEqual(p["career_stage"], "any")
        self.assertTrue(p["show_jobs"])
        # The catalog rides along so the UI can render the choices.
        self.assertIn("interests", d["catalog"])
        self.assertIn("AI/ML", d["catalog"]["interests"])
        self.assertEqual(list(self._config.CAREER_STAGES), d["catalog"]["career_stages"])

    def test_personalization_round_trips(self):
        payload = {"personalization": {
            "job_interests": ["Quant", "AI/ML", "bogus-bucket"],
            "career_stage": "student",
            "job_locations": ["New York", " Remote "],
            "job_boards": ["anthropic", "ramp"],
            "news_feeds": ["https://example.com/rss",
                           {"name": "Blog", "url": "https://b.com/atom"}],
            "show_jobs": True, "show_news": False,
        }}
        r = self.client.post("/api/settings", json=payload)
        self.assertEqual(r.status_code, 200)
        p = self.client.get("/api/settings").get_json()["settings"]["personalization"]
        self.assertEqual(p["job_interests"], ["Quant", "AI/ML", "bogus-bucket"])
        self.assertEqual(p["career_stage"], "student")
        self.assertEqual(p["job_locations"], ["New York", "Remote"])  # trimmed
        self.assertEqual(p["news_feeds"][0], {"name": "", "url": "https://example.com/rss"})
        self.assertEqual(p["news_feeds"][1], {"name": "Blog", "url": "https://b.com/atom"})
        self.assertFalse(p["show_news"])

    def test_personalization_rejects_bad_values(self):
        self.assertEqual(self.client.post(
            "/api/settings", json={"personalization": {"career_stage": "wizard"}}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/settings", json={"personalization": {"news_feeds": ["ftp://x"]}}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/settings", json={"personalization": {"nope": 1}}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/settings", json={"personalization": "not-an-object"}).status_code, 400)

    def test_resolve_profile_and_scoring_honor_personalization(self):
        # No personalization -> full interest catalog, "any" stage.
        prof = dashboard_app._resolve_profile()
        self.assertEqual(set(prof["interests"]), set(dashboard_app.news_sources.INTEREST_KEYWORDS))
        # Narrow to Quant + student stage; an ML internship should now MISS the
        # interest buckets (Quant only) but still ride the early-career boost.
        self._config.update({"personalization": {
            "job_interests": ["Quant"], "career_stage": "student"}})
        prof = dashboard_app._resolve_profile()
        self.assertEqual(list(prof["interests"]), ["Quant"])
        quant_score, quant_tags = dashboard_app._score_job(
            "Quantitative Trading Intern", "New York", prof)
        self.assertIn("Quant", quant_tags)
        self.assertGreater(quant_score, 0)
        # A senior role is penalized for a student profile.
        senior_score, _ = dashboard_app._score_job("Senior Staff Engineer", "Remote", prof)
        self.assertLessEqual(senior_score, 0)


class OpportunitySourcingTests(unittest.TestCase):
    """Community listing feeds + forum-buzz ranking (v1.36).

    All offline: `opportunities` takes its HTTP getter as a parameter, so every
    case here feeds it canned bytes. Nothing in this class touches the network.
    """

    def setUp(self):
        import time
        self.now = time.time()

    def _row(self, **kw):
        row = {"company_name": "Roblox", "title": "Software Engineer Intern",
               "url": "https://roblox.example/1", "active": True, "is_visible": True,
               "date_posted": self.now - 86400, "locations": ["San Mateo, CA"],
               "terms": ["Summer 2027"]}
        row.update(kw)
        return row

    def _feed(self, rows):
        payload = json.dumps(rows).encode()
        return lambda url: payload

    # ── listing feeds ──
    def test_stage_gates_which_feeds_are_fetched(self):
        # Each feed is a multi-MB download; a senior profile must pull none.
        self.assertTrue(opportunities.feeds_for_stage("student"))
        self.assertEqual(opportunities.feeds_for_stage("senior"), [])
        for label, url in opportunities.feeds_for_stage("student"):
            self.assertTrue(url.startswith("https://"))

    def test_listings_keep_only_open_visible_and_recent(self):
        rows = [
            self._row(),                                            # keep
            self._row(url="https://x/2", active=False),             # closed
            self._row(url="https://x/3", is_visible=False),         # hidden
            self._row(url="https://x/4", date_posted=self.now - 400 * 86400),  # stale
            self._row(url="https://x/5", date_posted=0),            # undated
            self._row(url="", title=""),                            # unusable
        ]
        jobs, errors = opportunities.fetch_listings(
            [("test", "https://feed")], self._feed(rows), now=self.now)
        self.assertEqual(errors, [])
        self.assertEqual([j["url"] for j in jobs], ["https://roblox.example/1"])
        j = jobs[0]
        self.assertEqual(j["company"], "Roblox")
        self.assertEqual(j["source"], "Roblox")   # byline = company, drives round-robin
        self.assertEqual(j["location"], "San Mateo, CA")
        self.assertEqual(j["terms"], ["Summer 2027"])

    def test_listings_accept_the_alternate_season_schema(self):
        # The vanshb03 fork ships `season` instead of `terms` and no category.
        rows = [{"company_name": "Citadel", "title": "Quant Intern",
                 "url": "https://c/1", "active": True, "is_visible": True,
                 "date_posted": self.now - 3600, "season": "Summer 2027",
                 "locations": ["New York, NY"]}]
        jobs, _ = opportunities.fetch_listings(
            [("alt", "https://feed")], self._feed(rows), now=self.now)
        self.assertEqual(jobs[0]["terms"], ["Summer 2027"])

    def test_a_dead_listing_feed_degrades_to_an_error_string(self):
        def boom(url):
            raise TimeoutError("nope")
        jobs, errors = opportunities.fetch_listings(
            [("dead", "https://feed")], boom, now=self.now)
        self.assertEqual(jobs, [])
        self.assertEqual(errors, ["dead: TimeoutError"])

    # ── buzz ──
    def test_buzz_parses_both_atom_and_json_shapes(self):
        atom = (b'<feed xmlns="http://www.w3.org/2005/Atom">'
                b"<entry><title>Roblox OA just dropped</title></entry></feed>")
        hn = json.dumps({"hits": [{"title": "Citadel superday"}]}).encode()
        payloads = {"https://a": atom, "https://b": hn}
        titles, errors = opportunities.fetch_buzz(
            [("reddit", "https://a"), ("hn", "https://b")], lambda u: payloads[u])
        self.assertEqual(errors, [])
        self.assertEqual(titles, ["Roblox OA just dropped", "Citadel superday"])

    def test_buzz_rate_limit_is_a_skipped_source_not_a_crash(self):
        # Reddit answers 429 to a burst from one IP — the ranking just loses the
        # bonus for this refresh.
        def boom(url):
            err = urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b""))
            err.close()  # HTTPError holds a response body; closing it keeps the suite warning-free
            raise err
        titles, errors = opportunities.fetch_buzz([("r/csMajors", "https://a")], boom)
        self.assertEqual(titles, [])
        self.assertEqual(errors, ["buzz/r/csMajors: HTTPError"])

    def test_mentions_count_companies_and_resolve_nicknames(self):
        titles = ["Roblox OA just dropped", "Anyone hear back from Roblox?",
                  "JPMC SEP return offers", "Citadel Securities superday"]
        m = opportunities.company_mentions(
            titles, ["Roblox", "JPMorgan Chase", "Citadel Securities", "Stripe"])
        self.assertEqual(m["Roblox"], 2)
        self.assertEqual(m["JPMorgan Chase"], 1)   # via the JPMC alias
        self.assertEqual(m["Citadel Securities"], 1)
        self.assertNotIn("Stripe", m)              # never mentioned -> omitted

    def test_mentions_are_word_bounded_and_skip_everyday_words(self):
        # "Block" would otherwise match every "blocked"/"block" post, and a
        # substring match would credit Stripe for "stripes".
        m = opportunities.company_mentions(
            ["I got blocked by the recruiter", "love the stripes on this",
             "my scale is off"],
            ["Block", "Stripe", "Scale AI"])
        self.assertEqual(m, {})

    def test_mentions_match_a_shortened_multiword_company(self):
        m = opportunities.company_mentions(
            ["Citadel Securities OA"], ["Citadel Securities"])
        self.assertEqual(m["Citadel Securities"], 1)

    # ── signals ──
    def test_signals_reward_freshness_and_buzz(self):
        fresh, tags = opportunities.signals(
            {"company": "Roblox", "posted": self.now - 3600}, {"Roblox": 3}, self.now)
        self.assertGreater(fresh, 0)
        self.assertIn("Just posted", tags)
        self.assertIn("Buzzing ×3", tags)
        # Buzz is capped so chatter can never outweigh a real interest match.
        capped, _ = opportunities.signals(
            {"company": "Roblox", "posted": 0}, {"Roblox": 99}, self.now)
        self.assertEqual(capped, dashboard_app.news_sources.BUZZ_BONUS_CAP)
        # A board posting has no date and no chatter -> contributes nothing.
        none, tags = opportunities.signals({"source": "stripe"}, {}, self.now)
        self.assertEqual((none, tags), (0, []))

    def test_week_old_posting_ranks_below_a_same_day_one(self):
        week, wtags = opportunities.signals(
            {"posted": self.now - 5 * 86400}, {}, self.now)
        day, _ = opportunities.signals({"posted": self.now - 3600}, {}, self.now)
        self.assertIn("New this week", wtags)
        self.assertLess(week, day)

    # ── merge into the ranking ──
    def test_dedupe_prefers_the_copy_that_carries_a_post_date(self):
        board = {"source": "roblox", "title": "Software Engineer Intern", "url": "b"}
        community = {"source": "Roblox", "company": "Roblox",
                     "title": "Software  Engineer Intern", "url": "c",
                     "posted": self.now}
        merged = dashboard_app._dedupe_jobs([board, community])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["url"], "c")

    def test_one_company_cannot_take_over_the_panel(self):
        cap = dashboard_app.news_sources.MAX_PER_COMPANY
        ranked = ([{"company": "ByteDance", "title": f"SWE Intern {i}"} for i in range(20)]
                  + [{"company": "TikTok", "title": "SWE Intern"},
                     {"company": "Roblox", "title": "SWE Intern"}])
        top = dashboard_app._spread_by_company(ranked, 6)
        self.assertEqual(len(top), 6)
        self.assertEqual(sum(1 for j in top[:cap + 2] if j["company"] == "ByteDance"), cap)
        self.assertIn("TikTok", [j["company"] for j in top])
        self.assertIn("Roblox", [j["company"] for j in top])

    def test_company_cap_still_fills_a_thin_panel(self):
        # Only one employer has anything: better to over-show it than under-fill.
        ranked = [{"company": "OnlyCo", "title": f"Role {i}"} for i in range(5)]
        self.assertEqual(len(dashboard_app._spread_by_company(ranked, 4)), 4)

    def test_fetch_jobs_ranks_a_fresh_buzzing_posting_first(self):
        listing = json.dumps([
            self._row(company_name="Roblox", title="Software Engineer Intern",
                      url="https://roblox.example/new"),
            self._row(company_name="Nobodycorp", title="Software Engineer Intern",
                      url="https://nobody.example/old",
                      date_posted=self.now - 15 * 86400),
        ]).encode()
        buzz = (b'<feed xmlns="http://www.w3.org/2005/Atom">'
                b"<entry><title>Roblox intern OA just dropped</title></entry>"
                b"<entry><title>Roblox superday timeline?</title></entry></feed>")
        empty = b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        chatty = dashboard_app.news_sources.BUZZ_FEEDS[0][1]

        def fake_get(url, accept="*/*"):
            if url.startswith("https://raw.githubusercontent.com"):
                return listing
            if url == chatty:
                return buzz
            if "reddit.com" in url or "algolia" in url:
                return empty
            raise urllib.error.URLError("no boards in this test")

        profile = {
            "interests": {"SWE": dashboard_app.news_sources.INTEREST_KEYWORDS["SWE"]},
            "locations": ["remote"], "stage": "student", "boards": ["stripe"],
            "feeds": [], "community": opportunities.feeds_for_stage("student"),
            "buzz": True, "show_jobs": True, "show_news": True,
        }
        with mock.patch.object(dashboard_app, "_http_get", fake_get):
            jobs, errors = dashboard_app._fetch_jobs(profile)
        self.assertTrue(jobs)
        self.assertEqual(jobs[0]["source"], "Roblox")
        self.assertIn("Buzzing ×2", jobs[0]["tags"])
        self.assertIn("Just posted", jobs[0]["tags"])
        # The epoch is internal; the UI gets a whole-day age instead.
        self.assertNotIn("posted", jobs[0])
        self.assertEqual(jobs[0]["age_days"], 1)
        # The dead board is reported, not raised.
        self.assertTrue(any(e.startswith("gh/stripe") for e in errors))

    def test_community_and_buzz_can_be_switched_off(self):
        called = []

        def fake_get(url, accept="*/*"):
            called.append(url)
            raise urllib.error.URLError("boards off in this test")

        profile = {
            "interests": {}, "locations": [], "stage": "student", "boards": [],
            "feeds": [], "community": [], "buzz": False,
            "show_jobs": True, "show_news": True,
        }
        with mock.patch.object(dashboard_app, "_http_get", fake_get):
            jobs, errors = dashboard_app._fetch_jobs(profile)
        self.assertEqual((jobs, errors, called), ([], [], []))


class ChatGptAccountTierTests(unittest.TestCase):
    """ChatGPT account tier is backed by Codex CLI, not the OpenAI API key path."""

    def test_chatgpt_chat_uses_codex_exec_and_account_env(self):
        import os
        import tempfile

        seen = {}
        original_path = router._codex_cli_path
        original_run = router.subprocess.run
        original_cwd = router.CODEX_CLI_CWD
        original_health = dict(router._CODEX_HEALTH)
        secret_names = (
            "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN",
            "AWS_SECRET_ACCESS_KEY", "DATABASE_PASSWORD",
        )
        original_secrets = {name: os.environ.get(name) for name in secret_names}

        class FakeProc:
            returncode = 0
            stdout = "hello from chatgpt"
            stderr = ""

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["input"] = kwargs.get("input")
            seen["env"] = kwargs.get("env") or {}
            seen["cwd"] = kwargs.get("cwd")
            seen["add_dir"] = Path(cmd[cmd.index("--add-dir") + 1])
            seen["staged"] = Path(next(
                line[2:] for line in seen["input"].splitlines()
                if line.startswith("- ")
            ))
            self.assertTrue(seen["staged"].is_file())
            self.assertEqual(seen["staged"].read_text(encoding="utf-8"), "attachment")
            return FakeProc()

        with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryDirectory() as uploads:
            source = Path(uploads) / "outside vault.txt"
            source.write_text("attachment", encoding="utf-8")
            router._codex_cli_path = lambda: "codex"
            router.subprocess.run = fake_run
            router.CODEX_CLI_CWD = cwd  # intentionally not a Git repository
            for name in secret_names:
                os.environ[name] = f"sentinel-{name.lower()}"
            try:
                res = router.chat(
                    [{"role": "user", "content": "hi"}], tier="chatgpt",
                    system="be terse",
                    model="gpt-test",
                    attachments=[{"path": str(source), "name": source.name,
                                  "mime": "text/plain"}],
                )
            finally:
                router._codex_cli_path = original_path
                router.subprocess.run = original_run
                router.CODEX_CLI_CWD = original_cwd
                router._CODEX_HEALTH.clear()
                router._CODEX_HEALTH.update(original_health)
                for name, value in original_secrets.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value

        self.assertEqual(res["tier"], "chatgpt")
        self.assertEqual(res["reply"], "hello from chatgpt")
        self.assertEqual(seen["cmd"][:6], [
            "codex", "--ask-for-approval", "never",
            "--sandbox", "read-only", "exec",
        ])
        self.assertIn("read-only", seen["cmd"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("-C") + 1], seen["cwd"])
        self.assertIn("--skip-git-repo-check", seen["cmd"])
        self.assertIn("--ignore-user-config", seen["cmd"])
        self.assertIn("--ignore-rules", seen["cmd"])
        self.assertIn('forced_login_method="chatgpt"', seen["cmd"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("-m") + 1], "gpt-test")
        self.assertEqual(
            seen["cmd"][seen["cmd"].index("--ask-for-approval") + 1], "never")
        self.assertTrue(seen["input"].startswith("System instructions:"))
        self.assertIn("Regalia Edit mode is OFF", seen["input"])
        for name in secret_names:
            self.assertNotIn(name, seen["env"])
        self.assertTrue(seen["cwd"])
        self.assertEqual(seen["staged"].parent, seen["add_dir"])
        self.assertFalse(seen["add_dir"].exists())

    def test_chatgpt_edit_mode_applies_structured_plan_inside_vault(self):
        import tempfile

        seen = {}
        original_path = router._codex_cli_path
        original_run = router.subprocess.run
        original_cwd = router.CODEX_CLI_CWD

        class FakeProc:
            returncode = 0
            stdout = json.dumps({
                "reply": "Marked complete.",
                "operations": [{
                    "action": "write", "path": "notes/today.md",
                    "content": "status: complete\n", "destination": "",
                }],
            })
            stderr = ""

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["input"] = kwargs.get("input")
            seen["cwd"] = kwargs.get("cwd")
            seen["schema"] = Path(cmd[cmd.index("--output-schema") + 1])
            self.assertTrue(seen["schema"].is_file())
            return FakeProc()

        with tempfile.TemporaryDirectory() as cwd:
            router._codex_cli_path = lambda: "codex"
            router.subprocess.run = fake_run
            router.CODEX_CLI_CWD = cwd
            try:
                result = router.chat(
                    [{"role": "user", "content": "Update notes/today.md"}],
                    tier="chatgpt",
                    allow_write=True,
                )
                seen["written"] = (Path(cwd) / "notes" / "today.md").read_text()
            finally:
                router._codex_cli_path = original_path
                router.subprocess.run = original_run
                router.CODEX_CLI_CWD = original_cwd

        cmd = seen["cmd"]
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertEqual(cmd[cmd.index("--ask-for-approval") + 1], "never")
        self.assertLess(cmd.index("--ask-for-approval"), cmd.index("exec"))
        self.assertEqual(cmd[cmd.index("-C") + 1], seen["cwd"])
        self.assertIn("Regalia Edit mode is ON", seen["input"])
        self.assertIn("Regalia validates and applies", seen["input"])
        self.assertEqual(result["reply"], "Marked complete.")
        self.assertEqual(seen["written"], "status: complete\n")
        self.assertFalse(seen["schema"].exists())

    def test_chatgpt_edit_plan_cannot_escape_vault(self):
        import tempfile

        with tempfile.TemporaryDirectory() as cwd:
            plan = json.dumps({
                "reply": "bad", "operations": [{
                    "action": "write", "path": "../outside.md",
                    "content": "no", "destination": "",
                }],
            })
            with self.assertRaises(router.RouterError) as raised:
                router.apply_codex_edit_plan(plan, cwd)
            self.assertEqual(raised.exception.status, 403)
            self.assertFalse((Path(cwd).parent / "outside.md").exists())

    def test_health_rejects_api_key_login_and_marks_tier_unavailable(self):
        import tempfile

        original_path = router._codex_cli_path
        original_run = router.subprocess.run
        original_cwd = router.CODEX_CLI_CWD
        original_health = dict(router._CODEX_HEALTH)

        class FakeProc:
            returncode = 0
            stdout = "Logged in using an API key"
            stderr = ""

        with tempfile.TemporaryDirectory() as cwd:
            router._codex_cli_path = lambda: "codex"
            router.subprocess.run = lambda *args, **kwargs: FakeProc()
            router.CODEX_CLI_CWD = cwd
            try:
                ok, reason = router.codex_cli_health()
                status = router.status_for("chatgpt")
            finally:
                router._codex_cli_path = original_path
                router.subprocess.run = original_run
                router.CODEX_CLI_CWD = original_cwd
                router._CODEX_HEALTH.clear()
                router._CODEX_HEALTH.update(original_health)

        self.assertFalse(ok)
        self.assertIn("API key", reason)
        self.assertFalse(status["authenticated"])
        self.assertEqual(status["auth_state"], "wrong_method")
        self.assertFalse(status["available"])

    def _health_result(self, stdout, returncode=0, stderr=""):
        import tempfile

        original_path = router._codex_cli_path
        original_run = router.subprocess.run
        original_cwd = router.CODEX_CLI_CWD
        original_health = dict(router._CODEX_HEALTH)

        class FakeProc:
            pass

        FakeProc.returncode = returncode
        FakeProc.stdout = stdout
        FakeProc.stderr = stderr
        with tempfile.TemporaryDirectory() as cwd:
            router._codex_cli_path = lambda: "codex"
            router.subprocess.run = lambda *args, **kwargs: FakeProc()
            router.CODEX_CLI_CWD = cwd
            try:
                ok, reason = router.codex_cli_health()
                status = router.status_for("chatgpt")
            finally:
                router._codex_cli_path = original_path
                router.subprocess.run = original_run
                router.CODEX_CLI_CWD = original_cwd
                router._CODEX_HEALTH.clear()
                router._CODEX_HEALTH.update(original_health)
        return ok, reason, status

    def test_health_confirms_explicit_chatgpt_login(self):
        ok, reason, status = self._health_result("Logged in using ChatGPT")
        self.assertTrue(ok)
        self.assertIn("ChatGPT", reason)
        self.assertTrue(status["authenticated"])
        self.assertEqual(status["auth_state"], "chatgpt")
        self.assertIsNotNone(status["auth_checked_at"])

    def test_health_recognizes_signed_out_output(self):
        ok, reason, status = self._health_result("Not logged in", returncode=1)
        self.assertFalse(ok)
        self.assertIn("not signed in", reason)
        self.assertEqual(status["auth_state"], "signed_out")

    def test_health_does_not_guess_on_unknown_success_output(self):
        ok, reason, status = self._health_result("Login status available")
        self.assertFalse(ok)
        self.assertIn("could not confirm", reason)
        self.assertEqual(status["auth_state"], "unknown")

    def test_chatgpt_tool_loop_rejected(self):
        with self.assertRaises(router.RouterError) as ctx:
            router.chat_tools([{"role": "user", "content": "hi"}], [],
                              tier="chatgpt")
        self.assertEqual(ctx.exception.status, 400)


class GeminiApiTierTests(unittest.TestCase):
    """`gemini` tier — key-billed Gemini REST, including its wire translation."""

    def test_gemini_is_a_tool_capable_tier(self):
        self.assertIn("gemini", router.TIERS)
        self.assertIn("gemini", agent.AGENT_TIERS)

    def _capture_request(self, response, tier_call):
        """Run a router call with urlopen faked; return (Request, result)."""
        seen = {}

        class FakeResponse:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False

            def read(self_inner):
                return json.dumps(response).encode("utf-8")

        def fake_urlopen(req, **kwargs):
            seen["request"] = req
            return FakeResponse()

        original = router.urllib.request.urlopen
        router.urllib.request.urlopen = fake_urlopen
        try:
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
                result = tier_call()
        finally:
            router.urllib.request.urlopen = original
        return seen["request"], result

    def test_key_travels_in_a_header_never_in_the_url(self):
        # A key in the query string leaks into proxy/server logs; a header doesn't.
        req, result = self._capture_request(
            {"candidates": [{"content": {"parts": [{"text": "hi there"}]},
                             "finishReason": "STOP"}],
             "modelVersion": "gemini-test-001"},
            lambda: router.chat([{"role": "user", "content": "hi"}], tier="gemini"),
        )
        self.assertEqual(req.headers.get("X-goog-api-key"), "test-key")
        self.assertNotIn("test-key", req.full_url)
        self.assertIn(":generateContent", req.full_url)
        self.assertEqual(result["reply"], "hi there")
        self.assertEqual(result["tier"], "gemini")
        self.assertEqual(result["model"], "gemini-test-001")

    def test_missing_key_is_a_401_not_a_crash(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            os.environ.pop("GOOGLE_API_KEY", None)
            with mock.patch.object(router._config, "load", return_value={}):
                with self.assertRaises(router.RouterError) as ctx:
                    router.chat([{"role": "user", "content": "hi"}], tier="gemini")
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("Gemini API key", ctx.exception.message)

    def test_history_translates_to_gemini_roles_and_function_parts(self):
        contents = router._to_gemini_contents([
            {"role": "user", "content": "list notes"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "Looking."},
                {"type": "tool_use", "id": "tu_1", "name": "list_notes",
                 "input": {"folder": "projects"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tu_1", "content": "a.md"},
            ]},
        ])
        self.assertEqual([c["role"] for c in contents], ["user", "model", "user"])
        self.assertEqual(contents[1]["parts"][1]["functionCall"]["name"], "list_notes")
        # Gemini pairs results to calls by NAME (there are no call ids), so the
        # tool_use_id must be resolved back to the function name.
        response = contents[2]["parts"][0]["functionResponse"]
        self.assertEqual(response["name"], "list_notes")
        self.assertEqual(response["response"], {"result": "a.md"})

    def test_tool_schemas_are_reduced_to_geminis_accepted_subset(self):
        tools = router._to_gemini_tools([
            {"name": "read_note", "description": "d", "input_schema": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "type": "object",
                "additionalProperties": False,
                "properties": {"path": {"type": "string"},
                               "tags": {"type": "array", "items": {"type": "string"}}},
                "required": ["path"],
            }},
            {"name": "ping", "description": "no args",
             "input_schema": {"type": "object", "properties": {}}},
        ])
        decls = tools[0]["functionDeclarations"]
        params = decls[0]["parameters"]
        self.assertNotIn("$schema", params)
        self.assertNotIn("additionalProperties", params)
        self.assertEqual(params["type"], "OBJECT")           # enum is upper-case
        self.assertEqual(params["properties"]["path"]["type"], "STRING")
        self.assertEqual(params["properties"]["tags"]["items"]["type"], "STRING")
        # A parameterless tool must omit `parameters` — an empty object is rejected.
        self.assertNotIn("parameters", decls[1])

    def test_function_calls_are_normalized_for_the_agent_loop(self):
        payload = {"candidates": [{"content": {"parts": [
            {"text": "Reading."},
            {"functionCall": {"name": "read_note", "args": {"path": "a.md"}}},
        ]}, "finishReason": "STOP"}]}
        with mock.patch.object(router, "_gemini_request", return_value=payload):
            out = router.chat_tools([{"role": "user", "content": "read a.md"}],
                                    [{"name": "read_note", "description": "d",
                                      "input_schema": {"type": "object", "properties": {}}}],
                                    tier="gemini")
        self.assertEqual(out["stop_reason"], "tool_use")
        self.assertEqual(out["text"], "Reading.")
        self.assertEqual(len(out["tool_calls"]), 1)
        call = out["tool_calls"][0]
        self.assertEqual(call["name"], "read_note")
        self.assertEqual(call["input"], {"path": "a.md"})
        self.assertTrue(call["id"])  # synthesized: Gemini supplies no call ids

    def test_empty_response_explains_itself(self):
        blocked = {"promptFeedback": {"blockReason": "SAFETY"}, "candidates": []}
        with mock.patch.object(router, "_gemini_request", return_value=blocked):
            out = router.chat([{"role": "user", "content": "hi"}], tier="gemini")
        self.assertIn("SAFETY", out["reply"])

    def test_rejected_key_surfaces_as_401(self):
        # Held and closed explicitly: an HTTPError left to the collector emits a
        # ResourceWarning that would pollute every later test run.
        http_error = router.urllib.error.HTTPError(
            "https://example.invalid", 403, "Forbidden", {},
            io.BytesIO(b'{"error": {"message": "bad key"}}'))

        def raise_403(req, **kwargs):
            raise http_error

        original = router.urllib.request.urlopen
        router.urllib.request.urlopen = raise_403
        try:
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "nope"}):
                with self.assertRaises(router.RouterError) as ctx:
                    router.chat([{"role": "user", "content": "hi"}], tier="gemini")
        finally:
            router.urllib.request.urlopen = original
            http_error.close()
        self.assertEqual(ctx.exception.status, 401)


class VertexTierTests(unittest.TestCase):
    """`vertex` tier — Gemini models billed to a GCP project through ADC.

    Same generateContent wire format as the `gemini` tier, so these tests cover
    what actually differs: URL construction, bearer auth, and the fact that it
    never reaches for an API key.
    """

    def setUp(self):
        # Each test drives credential resolution itself; never inherit a cached
        # ADC object (or leak one into an unrelated test).
        self._saved = dict(router._VERTEX_STATE)
        router._VERTEX_STATE.update(creds=None, project="", error="")

    def tearDown(self):
        router._VERTEX_STATE.clear()
        router._VERTEX_STATE.update(self._saved)

    def _fake_creds(self, token="tok-123", valid=True):
        class FakeCreds:
            def __init__(self):
                self.token = token
                self.valid = valid
                self.refreshed = False

            def refresh(self_inner, request):
                self_inner.refreshed = True
                self_inner.valid = True
                self_inner.token = token
        return FakeCreds()

    def _capture(self, response, call, project="proj-test", creds=None):
        """Run a vertex call with credentials and urlopen faked."""
        seen = {}

        class FakeResponse:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False

            def read(self_inner):
                return json.dumps(response).encode("utf-8")

        def fake_urlopen(req, **kwargs):
            seen["request"] = req
            return FakeResponse()

        router._VERTEX_STATE.update(creds=creds or self._fake_creds(), project=project)
        original = router.urllib.request.urlopen
        router.urllib.request.urlopen = fake_urlopen
        try:
            result = call()
        finally:
            router.urllib.request.urlopen = original
        return seen.get("request"), result

    def test_vertex_is_a_registered_tool_capable_tier(self):
        self.assertIn("vertex", router.TIERS)
        self.assertIn("vertex", agent.AGENT_TIERS)
        self.assertIn("vertex", chats.VALID_TIERS)

    def test_request_is_bearer_authorized_and_carries_no_api_key(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "must-not-be-used"}):
            req, result = self._capture(
                {"candidates": [{"content": {"parts": [{"text": "hi there"}]},
                                 "finishReason": "STOP"}],
                 "modelVersion": "gemini-test-001"},
                lambda: router.chat([{"role": "user", "content": "hi"}], tier="vertex"),
            )
        self.assertEqual(req.headers.get("Authorization"), "Bearer tok-123")
        # The key tier's header must never ride along on a project-billed call.
        self.assertIsNone(req.headers.get("X-goog-api-key"))
        self.assertNotIn("must-not-be-used", req.full_url)
        self.assertEqual(result["tier"], "vertex")
        self.assertEqual(result["reply"], "hi there")

    def test_global_location_uses_the_unprefixed_host(self):
        with mock.patch.object(router, "_vertex_location", return_value="global"):
            req, _ = self._capture(
                {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
                lambda: router.chat([{"role": "user", "content": "hi"}], tier="vertex"),
            )
        self.assertIn("https://aiplatform.googleapis.com/v1/projects/proj-test", req.full_url)
        self.assertIn("/locations/global/publishers/google/models/", req.full_url)
        self.assertTrue(req.full_url.endswith(":generateContent"))

    def test_regional_location_prefixes_the_host(self):
        with mock.patch.object(router, "_vertex_location", return_value="us-central1"):
            req, _ = self._capture(
                {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
                lambda: router.chat([{"role": "user", "content": "hi"}], tier="vertex"),
            )
        self.assertIn("https://us-central1-aiplatform.googleapis.com/", req.full_url)
        self.assertIn("/locations/us-central1/", req.full_url)

    def test_expired_credentials_are_refreshed_before_the_call(self):
        creds = self._fake_creds(valid=False)
        with mock.patch.object(router, "_vertex_location", return_value="global"):
            self._capture(
                {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
                lambda: router.chat([{"role": "user", "content": "hi"}], tier="vertex"),
                creds=creds,
            )
        self.assertTrue(creds.refreshed)

    def test_missing_project_is_a_400_not_a_malformed_url(self):
        router._VERTEX_STATE.update(creds=self._fake_creds(), project="")
        with mock.patch.object(router, "_vertex_project", return_value=""):
            with self.assertRaises(router.RouterError) as ctx:
                router.chat([{"role": "user", "content": "hi"}], tier="vertex")
        self.assertEqual(ctx.exception.status, 400)

    def test_forbidden_names_the_project_so_the_fix_is_obvious(self):
        http_error = router.urllib.error.HTTPError(
            "https://example.invalid", 403, "Forbidden", {},
            io.BytesIO(b'{"error": {"message": "permission denied"}}'))

        def raise_403(req, **kwargs):
            raise http_error

        router._VERTEX_STATE.update(creds=self._fake_creds(), project="proj-test")
        original = router.urllib.request.urlopen
        router.urllib.request.urlopen = raise_403
        try:
            with self.assertRaises(router.RouterError) as ctx:
                router.chat([{"role": "user", "content": "hi"}], tier="vertex")
        finally:
            router.urllib.request.urlopen = original
            http_error.close()
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("proj-test", str(ctx.exception))

    def test_tool_calls_are_reported_under_the_vertex_tier(self):
        payload = {"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "search_vault", "args": {"q": "x"}}}]},
            "finishReason": "STOP"}]}
        _, out = self._capture(
            payload,
            lambda: router.chat_tools(
                [{"role": "user", "content": "find x"}],
                [{"name": "search_vault", "description": "d",
                  "input_schema": {"type": "object", "properties": {}}}],
                tier="vertex"),
        )
        self.assertEqual(out["tier"], "vertex")
        self.assertEqual(out["stop_reason"], "tool_use")
        self.assertEqual(out["tool_calls"][0]["name"], "search_vault")

    def test_health_reports_the_reason_it_is_not_ready(self):
        with mock.patch.object(router, "_vertex_credentials",
                               side_effect=router.RouterError("no ADC", 401)):
            ready, reason = router._vertex_health()
        self.assertFalse(ready)
        self.assertIn("no ADC", reason)


class GoogleAccountTierTests(unittest.TestCase):
    """`google` tier — Gemini CLI on a Google sign-in, never an API key."""

    def _run_cli(self, allow_write=False, model=None, stdout="hi from gemini",
                 returncode=0, stderr=""):
        import tempfile

        seen = {}

        class FakeProc:
            pass

        FakeProc.returncode = returncode
        FakeProc.stdout = stdout
        FakeProc.stderr = stderr

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["input"] = kwargs.get("input")
            seen["env"] = kwargs.get("env") or {}
            seen["cwd"] = kwargs.get("cwd")
            return FakeProc()

        original_path = router._gemini_cli_path
        original_run = router.subprocess.run
        original_cwd = router.GEMINI_CLI_CWD
        with tempfile.TemporaryDirectory() as cwd:
            router._gemini_cli_path = lambda: "gemini"
            router.subprocess.run = fake_run
            router.GEMINI_CLI_CWD = cwd
            try:
                result = router.chat([{"role": "user", "content": "hi"}], tier="google",
                                     system="be terse", model=model,
                                     allow_write=allow_write)
            finally:
                router._gemini_cli_path = original_path
                router.subprocess.run = original_run
                router.GEMINI_CLI_CWD = original_cwd
        return seen, result

    def test_api_keys_are_kept_out_of_the_cli_environment(self):
        # Load-bearing: the Gemini CLI prefers an API key when it finds one in
        # its environment. Inheriting these would silently bill the "Google
        # account" tier to a key, which is the one thing it exists to avoid.
        secret_names = (
            "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
            "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY",
        )
        with mock.patch.dict(os.environ,
                             {name: f"sentinel-{name.lower()}" for name in secret_names}):
            seen, result = self._run_cli()
        for name in secret_names:
            self.assertNotIn(name, seen["env"])
        self.assertNotIn("sentinel", json.dumps(seen["env"]).lower())
        self.assertEqual(result["tier"], "google")
        self.assertEqual(result["reply"], "hi from gemini")

    def test_prompt_is_piped_and_states_the_edit_policy(self):
        seen, _ = self._run_cli()
        self.assertEqual(seen["cmd"], ["gemini"])       # no prompt on argv
        self.assertIn("be terse", seen["input"])
        self.assertIn("Edit mode is OFF", seen["input"])
        self.assertNotIn("--yolo", seen["cmd"])

    def test_edit_mode_auto_approves_and_says_so(self):
        seen, _ = self._run_cli(allow_write=True, model="gemini-test")
        self.assertIn("--yolo", seen["cmd"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("--model") + 1], "gemini-test")
        self.assertIn("Edit mode is ON", seen["input"])

    def test_signed_out_failure_is_reported_as_401(self):
        with self.assertRaises(router.RouterError) as ctx:
            self._run_cli(stdout="", returncode=1,
                          stderr="Error: no valid credentials, please login")
        self.assertEqual(ctx.exception.status, 401)

    def _health(self, auth_type=None, oauth=True, returncode=0, stdout="0.1.0"):
        import tempfile

        class FakeProc:
            pass

        FakeProc.returncode = returncode
        FakeProc.stdout = stdout
        FakeProc.stderr = ""

        original_path = router._gemini_cli_path
        original_run = router.subprocess.run
        original_home = router._gemini_cli_home
        original_cwd = router.GEMINI_CLI_CWD
        original_health = dict(router._GEMINI_HEALTH)
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cwd:
            if auth_type is not None:
                (Path(home) / "settings.json").write_text(
                    json.dumps({"selectedAuthType": auth_type}), encoding="utf-8")
            if oauth:
                (Path(home) / "oauth_creds.json").write_text("{}", encoding="utf-8")
            router._gemini_cli_path = lambda: "gemini"
            router.subprocess.run = lambda *a, **k: FakeProc()
            router._gemini_cli_home = lambda: Path(home)
            router.GEMINI_CLI_CWD = cwd
            try:
                ok, reason = router.gemini_cli_health()
                status = router.status_for("google")
            finally:
                router._gemini_cli_path = original_path
                router.subprocess.run = original_run
                router._gemini_cli_home = original_home
                router.GEMINI_CLI_CWD = original_cwd
                router._GEMINI_HEALTH.clear()
                router._GEMINI_HEALTH.update(original_health)
        return ok, reason, status

    def test_health_confirms_a_google_account_login(self):
        ok, reason, status = self._health(auth_type="oauth-personal")
        self.assertTrue(ok)
        self.assertIn("Google account", reason)
        self.assertEqual(status["auth_state"], "google")
        self.assertTrue(status["available"])

    def test_health_rejects_an_api_key_login(self):
        # Signed in, but on the wrong door — that's the `gemini` tier's job.
        ok, reason, status = self._health(auth_type="gemini-api-key")
        self.assertFalse(ok)
        self.assertIn("API key", reason)
        self.assertEqual(status["auth_state"], "wrong_method")
        self.assertFalse(status["available"])

    def test_health_reports_a_missing_sign_in(self):
        ok, reason, status = self._health(auth_type=None, oauth=False)
        self.assertFalse(ok)
        self.assertIn("Login with Google", reason)
        self.assertEqual(status["auth_state"], "signed_out")
        self.assertFalse(status["available"])

    def test_google_uses_cli_agents_but_not_the_in_process_tool_loop(self):
        self.assertIn("google", router.TIERS)
        self.assertIn("google", agent.AGENT_TIERS)
        with self.assertRaises(router.RouterError) as ctx:
            router.chat_tools([{"role": "user", "content": "hi"}], [], tier="google")
        self.assertEqual(ctx.exception.status, 400)

    def test_streaming_agent_uses_account_safe_jsonl_mode(self):
        import tempfile

        seen = {}

        class FakeInput:
            def write(self, value):
                seen["input"] = value

            def close(self):
                pass

        class FakeProc:
            def __init__(self):
                self.stdin = FakeInput()
                self.stdout = iter([
                    json.dumps({"type": "init", "model": "gemini-test"}) + "\n",
                    json.dumps({"type": "message", "role": "assistant",
                                "content": "Done.", "delta": True}) + "\n",
                    json.dumps({"type": "result", "status": "success"}) + "\n",
                ])
                self.stderr = iter([])
                self.returncode = 0

            def wait(self):
                return self.returncode

            def kill(self):
                self.returncode = -9

        def fake_popen(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["env"] = kwargs.get("env") or {}
            seen["cwd"] = kwargs.get("cwd")
            return FakeProc()

        with tempfile.TemporaryDirectory() as cwd, \
                mock.patch.object(router, "_gemini_cli_path", return_value="gemini"), \
                mock.patch.object(router.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.dict(os.environ, {"GEMINI_API_KEY": "must-not-leak"}):
            events = list(router.gemini_agent_stream(
                "Do the work", system="Be concise", model="gemini-test",
                cwd=cwd, allow_write=True,
            ))

        self.assertEqual([event["type"] for event in events], ["init", "message", "result"])
        self.assertIn("stream-json", seen["cmd"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("--approval-mode") + 1], "yolo")
        self.assertEqual(seen["cmd"][seen["cmd"].index("--model") + 1], "gemini-test")
        self.assertNotIn("GEMINI_API_KEY", seen["env"])
        self.assertIn("Be concise", seen["input"])
        self.assertIn("Do the work", seen["input"])

    def test_google_agent_maps_stream_events_to_regalia_steps(self):
        stream = [
            {"type": "init", "model": "gemini-test"},
            {"type": "tool_use", "tool_name": "read_file", "tool_id": "t1",
             "parameters": {"path": "README.md"}},
            {"type": "tool_result", "tool_id": "t1", "status": "success",
             "output": "contents"},
            {"type": "message", "role": "assistant", "content": "Finished.",
             "delta": True},
            {"type": "result", "status": "success"},
        ]
        emitted = []
        with mock.patch.object(router, "gemini_agent_stream", return_value=iter(stream)):
            result = agent.run_agent(
                "summarizer", "Summarize the vault", tier="google", emit=emitted.append,
            )

        self.assertEqual(result["tier"], "google")
        self.assertEqual(result["model"], "gemini-test")
        self.assertEqual(result["reply"], "Finished.")
        self.assertEqual(result["steps"][0]["tool"], "read_file")
        self.assertTrue(any(event.get("type") == "tool_result" for event in emitted))


class BackendRegressionTests(unittest.TestCase):
    """Cross-feature regressions around targeted checks and agent tier routing."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def test_router_check_rejects_non_object_without_probing(self):
        original_ollama = router._ollama_up
        router._ollama_up = lambda: self.fail("unrelated Ollama probe ran")
        try:
            response = self.client.post("/api/router/check", json=["chatgpt"])
        finally:
            router._ollama_up = original_ollama
        self.assertEqual(response.status_code, 400)

    def test_mutating_routes_reject_non_object_json(self):
        cases = (
            ("post", "/api/project"),
            ("post", "/api/connect/email"),
            ("post", "/api/ollama/pull"),
            ("post", "/api/email/draft"),
            ("put", "/api/chats/c_00000000000000000000000000000000"),
        )
        for method, url in cases:
            response = getattr(self.client, method)(url, json=["not", "an", "object"])
            self.assertEqual(response.status_code, 400, url)

    def test_chatgpt_check_does_not_probe_other_backends(self):
        original_health = router.codex_cli_health
        original_path = router._codex_cli_path
        original_ollama = router._ollama_up
        original_cache = dict(router._CODEX_HEALTH)

        def healthy():
            router._CODEX_HEALTH.update(exe="codex", ok=True, reason="ready")
            return True, "ready"

        router.codex_cli_health = healthy
        router._codex_cli_path = lambda: "codex"
        router._ollama_up = lambda: self.fail("unrelated Ollama probe ran")
        try:
            response = self.client.post("/api/router/check", json={"tier": "chatgpt"})
        finally:
            router.codex_cli_health = original_health
            router._codex_cli_path = original_path
            router._ollama_up = original_ollama
            router._CODEX_HEALTH.clear()
            router._CODEX_HEALTH.update(original_cache)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["status"]["available"])

    def test_openai_agent_tier_is_preserved(self):
        original_thread = dashboard_app.threading.Thread

        class FakeThread:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def start(self):
                pass

        dashboard_app.threading.Thread = FakeThread
        run_id = None
        try:
            response = self.client.post(
                "/api/agent/run",
                json={"agent": "summarizer", "task": "Summarize today", "tier": "openai"},
            )
            body = response.get_json()
            run_id = body.get("run_id")
        finally:
            dashboard_app.threading.Thread = original_thread
            if run_id:
                with dashboard_app._RUNS_LOCK:
                    dashboard_app._RUNS.pop(run_id, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["tier"], "openai")

    def test_chat_model_override_reaches_every_tier(self):
        seen = []
        original_chat = router.chat

        def fake_chat(messages, **kwargs):
            seen.append((kwargs["tier"], kwargs.get("model")))
            return {"reply": "ok", "model": kwargs.get("model") or "default",
                    "tier": kwargs["tier"]}

        router.chat = fake_chat
        try:
            chatgpt = self.client.post("/api/chat", json={
                "messages": [{"role": "user", "content": "hi"}],
                "tier": "chatgpt", "model": "gpt-account-model",
            })
            smart = self.client.post("/api/chat", json={
                "messages": [{"role": "user", "content": "hi"}],
                "tier": "smart", "model": "claude-opus-5-5",
            })
            smart_default = self.client.post("/api/chat", json={
                "messages": [{"role": "user", "content": "hi"}],
                "tier": "smart", "model": "  ",
            })
        finally:
            router.chat = original_chat

        self.assertEqual(chatgpt.status_code, 200)
        self.assertEqual(smart.status_code, 200)
        self.assertEqual(smart_default.status_code, 200)
        self.assertEqual(seen, [("chatgpt", "gpt-account-model"),
                                ("smart", "claude-opus-5-5"), ("smart", None)])

    def test_cli_model_overrides_reach_claude_workers(self):
        original_thread = dashboard_app.threading.Thread
        launched = []

        class FakeThread:
            def __init__(self, **kwargs):
                launched.append(kwargs)

            def start(self):
                pass

        dashboard_app.threading.Thread = FakeThread
        agent_run_id = chat_run_id = None
        try:
            agent_response = self.client.post("/api/agent/run", json={
                "agent": "summarizer", "task": "Summarize", "tier": "claude",
                "model": "sonnet",
            })
            agent_run_id = agent_response.get_json().get("run_id")
            chat_response = self.client.post("/api/chat/stream", json={
                "messages": [{"role": "user", "content": "hi"}],
                "model": "opus",
            })
            chat_run_id = chat_response.get_json().get("run_id")
        finally:
            dashboard_app.threading.Thread = original_thread
            if agent_run_id:
                with dashboard_app._RUNS_LOCK:
                    dashboard_app._RUNS.pop(agent_run_id, None)
            if chat_run_id:
                with dashboard_app._CHAT_STREAMS_LOCK:
                    dashboard_app._CHAT_STREAMS.pop(chat_run_id, None)

        by_target = {item["target"].__name__: item["args"] for item in launched}
        self.assertEqual(by_target["_run_worker"][5], "sonnet")
        self.assertEqual(by_target["_chat_stream_worker"][3], "opus")

    def test_chatgpt_stream_tier_and_model_reach_worker(self):
        original_thread = dashboard_app.threading.Thread
        launched = []

        class FakeThread:
            def __init__(self, **kwargs):
                launched.append(kwargs)

            def start(self):
                pass

        dashboard_app.threading.Thread = FakeThread
        run_id = None
        try:
            response = self.client.post("/api/chat/stream", json={
                "messages": [{"role": "user", "content": "hi"}],
                "tier": "chatgpt", "model": "gpt-5.6-terra",
            })
            run_id = response.get_json().get("run_id")
        finally:
            dashboard_app.threading.Thread = original_thread
            if run_id:
                with dashboard_app._CHAT_STREAMS_LOCK:
                    dashboard_app._CHAT_STREAMS.pop(run_id, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(launched[0]["target"], dashboard_app._chat_stream_worker)
        self.assertEqual(launched[0]["args"][3], "gpt-5.6-terra")
        self.assertEqual(launched[0]["args"][6], "chatgpt")

    def test_chat_panel_turns_get_markdown_and_math_rules_unless_voice(self):
        original_thread = dashboard_app.threading.Thread
        launched = []

        class FakeThread:
            def __init__(self, **kwargs):
                launched.append(kwargs)

            def start(self):
                pass

        dashboard_app.threading.Thread = FakeThread
        run_ids = []
        try:
            for body in ({}, {"system": "spoken aloud — no markdown"}):
                response = self.client.post("/api/chat/stream", json={
                    "messages": [{"role": "user", "content": "hi"}], "tier": "claude", **body})
                run_ids.append(response.get_json().get("run_id"))
        finally:
            dashboard_app.threading.Thread = original_thread
            with dashboard_app._CHAT_STREAMS_LOCK:
                for run_id in run_ids:
                    dashboard_app._CHAT_STREAMS.pop(run_id, None)

        plain, voice = launched[0]["args"][2], launched[1]["args"][2]
        self.assertIs(plain, dashboard_app.CHAT_FORMAT)
        self.assertIn("Math notation", plain)
        self.assertIn("Markdown", plain)
        self.assertNotIn("JSON", plain)             # chat replies are prose, not JSON
        self.assertEqual(voice, "spoken aloud — no markdown")

        seen = []
        with mock.patch.object(dashboard_app.router, "chat",
                               side_effect=lambda *a, **k: seen.append(k.get("system")) or
                               {"reply": "ok", "model": "m", "tier": "smart"}):
            self.client.post("/api/chat", json={
                "messages": [{"role": "user", "content": "hi"}], "tier": "smart"})
        self.assertEqual(seen, [dashboard_app.CHAT_FORMAT])

    def test_chatgpt_agent_model_override_reaches_worker(self):
        original_thread = dashboard_app.threading.Thread
        launched = []

        class FakeThread:
            def __init__(self, **kwargs):
                launched.append(kwargs)

            def start(self):
                pass

        dashboard_app.threading.Thread = FakeThread
        run_id = None
        try:
            response = self.client.post(
                "/api/agent/run",
                json={"agent": "summarizer", "task": "Summarize", "tier": "chatgpt",
                      "model": "gpt-5.6-terra"},
            )
            run_id = response.get_json().get("run_id")
        finally:
            dashboard_app.threading.Thread = original_thread
            if run_id:
                with dashboard_app._RUNS_LOCK:
                    dashboard_app._RUNS.pop(run_id, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(launched[0]["args"][3], "chatgpt")
        self.assertEqual(launched[0]["args"][5], "gpt-5.6-terra")

    def test_unsupported_agent_tier_is_explicit_error(self):
        response = self.client.post(
            "/api/agent/run",
            json={"agent": "summarizer", "task": "Summarize", "tier": "mystery"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("cannot run agents", response.get_json()["error"])

    def test_chat_and_agent_routes_reject_non_object_json(self):
        self.assertEqual(self.client.post("/api/chat", json=[]).status_code, 400)
        self.assertEqual(self.client.post("/api/agent/run", json=[]).status_code, 400)

    def test_chat_route_rejects_unknown_tier_instead_of_falling_back(self):
        response = self.client.post(
            "/api/chat",
            json={"messages": [{"role": "user", "content": "hi"}], "tier": "mystery"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Unknown tier", response.get_json()["error"])


class ProjectScaffoldTests(unittest.TestCase):
    """v1.26: project areas are dynamic — any top-level vault folder, created on
    demand, validated before any filesystem write. Runs against a temp vault so
    the real one is never touched."""

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        self._orig_root = dashboard_app.VAULT_ROOT
        self._tmp = tempfile.TemporaryDirectory()
        dashboard_app.VAULT_ROOT = Path(self._tmp.name)

    def tearDown(self):
        dashboard_app.VAULT_ROOT = self._orig_root
        self._tmp.cleanup()

    def _context_text(self, rel_context):
        return (Path(self._tmp.name) / rel_context).read_text(encoding="utf-8")

    def test_create_in_empty_vault(self):
        res = dashboard_app.create_project_core("My App", "projects")
        self.assertEqual(set(res), {"ok", "path", "context_file", "subdirs", "home_linked"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["path"], "projects/my_app")
        for sub in dashboard_app.PROJECT_SUBDIRS:
            self.assertTrue((Path(self._tmp.name) / "projects" / "my_app" / sub).is_dir())
        self.assertIn("area/projects", self._context_text(res["context_file"]))

    def test_custom_area_created_with_slug_tag(self):
        res = dashboard_app.create_project_core("Thing", "My Stuff")
        self.assertEqual(res["path"], "my stuff/thing")
        self.assertIn("area/my-stuff", self._context_text(res["context_file"]))

    def test_legacy_internship_alias(self):
        res = dashboard_app.create_project_core("Intern Work", "internship")
        self.assertEqual(res["path"], "internship-projects/intern_work")
        # Tag continuity: existing notes tag area/internship, not the folder slug.
        self.assertIn("area/internship", self._context_text(res["context_file"]))

    def test_existing_folder_reused_case_insensitively(self):
        (Path(self._tmp.name) / "Projects").mkdir()
        res = dashboard_app.create_project_core("App", "projects")
        self.assertEqual(res["path"], "Projects/app")

    def test_bad_areas_rejected_before_any_write(self):
        for bad in ("../x", "..\\x", "a/b", ".obsidian", "dashboard", "templates",
                    "external", ""):
            with self.assertRaises(ValueError, msg=f"area {bad!r} should be rejected"):
                dashboard_app.create_project_core("App", bad)
        self.assertEqual(list(Path(self._tmp.name).iterdir()), [])

    def test_duplicate_is_conflict(self):
        dashboard_app.create_project_core("App", "projects")
        with self.assertRaises(ValueError) as ctx:
            dashboard_app.create_project_core("App", "projects")
        self.assertIn("already exists", str(ctx.exception))
        r = self.client.post("/api/project", json={"name": "App", "area": "projects"})
        self.assertEqual(r.status_code, 409)

    def test_route_shapes(self):
        r = self.client.post("/api/project", json={"name": "Web App", "area": "projects"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        r = self.client.post("/api/project", json={"name": "X", "area": "../evil"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.get_json())

    def test_browse_root_lists_new_area(self):
        dashboard_app.create_project_core("App", "Side Quests")
        names = [f["name"] for f in self.client.get("/api/browse").get_json()["folders"]]
        self.assertIn("side quests", names)


class ChatStreamPresentationTests(unittest.TestCase):
    """What the Chat panel is told about streamed account-model runs.

    Two things used to come out wrong: the reply was labelled with whatever
    `modelUsage` listed first — usually the cheap model Claude Code uses for
    background work, so an opus run rendered as haiku — and tool-call markup the
    model emitted as plain *text* was passed straight through, which is what
    filled the bubble with thousands of orphan closing tags.

    Offline: router.claude_code_chat_stream is stubbed with canned CLI events.
    """

    LEAKED_TEXT = (
        'Let me look.\n'
        '<invoke name="Read">\n'
        '<parameter name="file_path">C:\\Vault\\Study_Guide.md</parameter>\n'
        '</invoke>\n'
        '</invoke>\n</parameter>\n</invoke>'
    )
    STREAM = [
        {"type": "system", "subtype": "init", "model": "claude-opus-4-5-20251101"},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": LEAKED_TEXT},
            {"type": "tool_use", "id": "t1", "name": "Read"},
        ]}},
        {"type": "result", "is_error": False,
         "result": "Here is the guide.\n</invoke>\n</parameter>",
         "modelUsage": {"claude-haiku-4-5-20251001": {"outputTokens": 30},
                        "claude-opus-4-5-20251101": {"outputTokens": 900}}},
    ]

    def _run(self, stream):
        original = router.claude_code_chat_stream
        router.claude_code_chat_stream = lambda *a, **k: iter(stream)
        run_id = "smoke-chat-stream"
        with dashboard_app._CHAT_STREAMS_LOCK:
            dashboard_app._CHAT_STREAMS[run_id] = {
                "id": run_id, "status": "running", "steps": [],
                "reply": "", "model": "", "error": None, "started": "now",
            }
        try:
            dashboard_app._chat_stream_worker(
                run_id, [{"role": "user", "content": "hi"}], None, None, [], False)
        finally:
            router.claude_code_chat_stream = original
        with dashboard_app._CHAT_STREAMS_LOCK:
            return dashboard_app._CHAT_STREAMS.pop(run_id)

    def _run_chatgpt(self, stream, model="gpt-5.6-sol", edit=False):
        original = router.codex_chat_stream
        router.codex_chat_stream = lambda *a, **k: iter(stream)
        run_id = "smoke-chatgpt-stream"
        with dashboard_app._CHAT_STREAMS_LOCK:
            dashboard_app._CHAT_STREAMS[run_id] = {
                "id": run_id, "status": "running", "steps": [],
                "reply": "", "model": "", "error": None, "started": "now",
            }
        try:
            dashboard_app._chat_stream_worker(
                run_id, [{"role": "user", "content": "hi"}],
                None, model, [], edit, "chatgpt",
            )
        finally:
            router.codex_chat_stream = original
        with dashboard_app._CHAT_STREAMS_LOCK:
            return dashboard_app._CHAT_STREAMS.pop(run_id)

    def test_reply_is_labelled_with_the_session_model(self):
        run = self._run(self.STREAM)
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["model"], "claude-opus-4-5-20251101")

    def test_leaked_tool_markup_never_reaches_the_transcript(self):
        run = self._run(self.STREAM)
        self.assertEqual(run["reply"], "Here is the guide.")
        texts = [s["text"] for s in run["steps"] if s["type"] in ("text", "think")]
        self.assertEqual(texts, ["Let me look."])
        for blob in texts + [run["reply"]]:
            self.assertNotIn("invoke", blob)
            self.assertNotIn("parameter", blob)

    def test_model_falls_back_to_the_heaviest_usage_entry(self):
        # No init event: pick the model that produced the output, not the first key.
        run = self._run([e for e in self.STREAM if e["type"] != "system"])
        self.assertEqual(run["model"], "claude-opus-4-5-20251101")

    def test_ordinary_text_with_angle_brackets_survives(self):
        keep = "use 2 < 3 and <b>bold</b> here"
        self.assertEqual(dashboard_app._strip_tool_markup(keep), keep)

    def test_primary_model_handles_junk_usage_maps(self):
        self.assertEqual(router.primary_model(None, "fallback"), "fallback")
        self.assertEqual(router.primary_model({"a": None, "b": {"outputTokens": 5}}), "b")

    def test_chatgpt_stream_shows_safe_summary_activity_and_answer(self):
        stream = [
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.started"},
            {"type": "item.started", "item": {
                "id": "i1", "type": "reasoning", "status": "in_progress",
            }},
            {"type": "item.completed", "item": {
                "id": "i1", "type": "reasoning",
                "summary": [{"text": "Checking the relevant files."}],
                "content": [{"text": "RAW REASONING MUST STAY PRIVATE"}],
            }},
            {"type": "item.started", "item": {
                "id": "i2", "type": "command_execution",
                "command": "rg -n chat app.py", "status": "in_progress",
            }},
            {"type": "item.completed", "item": {
                "id": "i3", "type": "agent_message", "text": "Done.",
            }},
            {"type": "turn.completed", "usage": {"output_tokens": 3}},
        ]

        run = self._run_chatgpt(stream)

        self.assertEqual(run["status"], "done")
        self.assertEqual(run["reply"], "Done.")
        self.assertEqual(run["model"], "gpt-5.6-sol")
        self.assertIn(
            {"type": "think", "text": "Checking the relevant files."},
            run["steps"],
        )
        # Name and arguments stay separate so the panel can render the command
        # itself as monospace detail under the tool name.
        self.assertIn(
            {"type": "tool", "tool": "Command", "input": {"command": "rg -n chat app.py"}},
            run["steps"],
        )
        serialized = json.dumps(run)
        self.assertNotIn("RAW REASONING MUST STAY PRIVATE", serialized)

    def test_tool_steps_carry_their_arguments_without_file_bodies(self):
        # The panel shows *what ran*, so arguments must survive — but a Write's
        # whole file body must not be streamed to the browser for a chip label.
        run = self._run([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Bash",
                 "input": {"command": "python -m unittest", "description": "run tests"}},
                {"type": "tool_use", "id": "t2", "name": "Write",
                 "input": {"file_path": "notes/a.md", "content": "x" * 5000}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "OK"},
                {"type": "tool_result", "tool_use_id": "t2", "is_error": True,
                 "content": "permission denied"},
            ]}},
            {"type": "result", "is_error": False, "result": "Done."},
        ])
        tools = [s for s in run["steps"] if s["type"] == "tool"]
        self.assertEqual(tools[0]["input"]["command"], "python -m unittest")
        self.assertEqual(tools[1]["input"], {"file_path": "notes/a.md"})
        self.assertNotIn("x" * 5000, json.dumps(run))

        results = [s for s in run["steps"] if s["type"] == "tool_result"]
        self.assertEqual([(r["tool"], r["ok"]) for r in results],
                         [("Bash", True), ("Write", False)])
        self.assertEqual(results[1]["output"], "permission denied")

    def test_tool_input_preview_clips_long_values(self):
        preview = dashboard_app._tool_input_preview(
            {"command": "z" * 900, "count": 3, "parts": ["a", "b"], "content": "body"})
        self.assertEqual(len(preview["command"]), dashboard_app._TOOL_INPUT_CLIP)
        self.assertEqual(preview["count"], 3)
        self.assertEqual(preview["parts"], "a b")
        self.assertNotIn("content", preview)
        self.assertEqual(dashboard_app._tool_input_preview("not a dict"), {})

    def test_chatgpt_cli_text_reasoning_is_readable_summary(self):
        run = self._run_chatgpt([
            {"type": "turn.started"},
            {"type": "item.completed", "item": {
                "type": "reasoning", "text": "Reviewing the request.",
                "content": "PRIVATE",
            }},
            {"type": "item.completed", "item": {
                "type": "agent_message", "text": "Ready.",
            }},
        ])
        self.assertIn(
            {"type": "think", "text": "Reviewing the request."},
            run["steps"],
        )
        self.assertNotIn("PRIVATE", json.dumps(run))

    def test_chatgpt_failed_turn_becomes_stream_error(self):
        run = self._run_chatgpt([
            {"type": "turn.started"},
            {"type": "turn.failed", "error": {"message": "limit reached"}},
        ])
        self.assertEqual(run["status"], "error")
        self.assertIn("limit reached", run["error"])

    def test_chatgpt_stream_applies_structured_edits_and_reports_activity(self):
        response = json.dumps({"reply": "Marked complete.", "operations": []})
        stream = [{"type": "item.completed", "item": {
            "type": "agent_message", "text": response,
        }}]
        applied = [{"action": "write", "path": "notes/handoff.md"}]
        with mock.patch.object(
                router, "apply_codex_edit_plan",
                return_value=("Marked complete.", applied)) as apply_plan:
            run = self._run_chatgpt(stream, edit=True)

        apply_plan.assert_called_once_with(response)
        self.assertEqual(run["reply"], "Marked complete.")
        self.assertIn({"type": "tool", "tool": "Files",
                       "input": {"path": "notes/handoff.md"}}, run["steps"])
        self.assertIn({"type": "tool_result", "tool": "Files", "ok": True,
                       "output": "write applied"}, run["steps"])

    def test_plain_completion_tier_uses_shared_rich_stream_shell(self):
        run_id = "smoke-openai-stream"
        with dashboard_app._CHAT_STREAMS_LOCK:
            dashboard_app._CHAT_STREAMS[run_id] = {
                "id": run_id, "status": "running", "steps": [],
                "reply": "", "model": "", "error": None, "started": "now",
            }

        def fake_turn(*args, **kwargs):
            kwargs["emit"]({"type": "tool", "tool": "read_note",
                            "input": {"path": "notes/today.md", "content": "private"}})
            kwargs["emit"]({"type": "tool_result", "tool": "read_note",
                            "ok": True, "output": "found"})
            return {"reply": "Finished.", "model": "gpt-api-test", "tier": "openai"}

        with mock.patch.object(dashboard_app, "_run_chat_turn", side_effect=fake_turn):
            dashboard_app._chat_stream_worker(
                run_id, [{"role": "user", "content": "hi"}],
                None, None, [], False, "openai",
            )
        with dashboard_app._CHAT_STREAMS_LOCK:
            run = dashboard_app._CHAT_STREAMS.pop(run_id)

        self.assertEqual(run["status"], "done")
        self.assertEqual(run["reply"], "Finished.")
        self.assertEqual(run["model"], "gpt-api-test")
        self.assertEqual(run["steps"][0]["type"], "status")
        self.assertEqual(run["steps"][1]["input"], {"path": "notes/today.md"})
        self.assertEqual(run["steps"][-1], {"type": "text", "text": "Finished."})

    def test_live_stream_endpoint_accepts_every_chat_tier(self):
        run_ids = []
        client = dashboard_app.app.test_client()
        with mock.patch.object(dashboard_app.threading, "Thread") as thread:
            for tier in router.TIERS:
                response = client.post("/api/chat/stream", json={
                    "messages": [{"role": "user", "content": "hello"}],
                    "tier": tier,
                })
                self.assertEqual(response.status_code, 200, tier)
                run_ids.append(response.get_json()["run_id"])
            self.assertEqual(thread.call_count, len(router.TIERS))
        with dashboard_app._CHAT_STREAMS_LOCK:
            for run_id in run_ids:
                dashboard_app._CHAT_STREAMS.pop(run_id, None)

    def test_chatgpt_stream_stages_attachments_for_one_invocation(self):
        import tempfile

        captured = {}

        def fake_codex_stream(prompt, **kwargs):
            captured["prompt"] = prompt
            captured.update(kwargs)
            captured["exists_during"] = Path(kwargs["extra_dirs"][0]).is_dir()
            captured["schema_during"] = Path(kwargs["output_schema"]).is_file()
            yield {"type": "turn.completed"}

        with tempfile.TemporaryDirectory() as source_dir:
            source = Path(source_dir) / "notes.txt"
            source.write_text("hello", encoding="utf-8")
            attachment = {
                "path": str(source), "name": "notes.txt", "mime": "text/plain",
            }
            with mock.patch.object(router, "codex_agent_stream", fake_codex_stream):
                events = list(router.codex_chat_stream(
                    [{"role": "user", "content": "read this"}],
                    attachments=[attachment], allow_write=True,
                ))

        staged_dir = Path(captured["extra_dirs"][0])
        self.assertEqual(events, [{"type": "turn.completed"}])
        self.assertTrue(captured["exists_during"])
        self.assertTrue(captured["schema_during"])
        self.assertFalse(staged_dir.exists())
        self.assertFalse(Path(captured["output_schema"]).exists())
        self.assertIn(str(staged_dir), captured["prompt"])
        self.assertFalse(captured["allow_write"])
        self.assertIn("Regalia validates and applies", captured["prompt"])


class TodoStoreTests(unittest.TestCase):
    """The to-do list — the one thing in Regalia the user keeps by hand.

    Unlike /api/tasks (derived from vault frontmatter, read-only), this store is
    written by the UI *and* by the chat's add_todo tool, so validation has to
    live in the store rather than in either caller.
    """

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        import todos
        self._todos = todos
        self._orig = todos.TODOS_FILE
        self._tmp = tempfile.TemporaryDirectory()
        todos.TODOS_FILE = Path(self._tmp.name) / ".todos.json"

    def tearDown(self):
        self._todos.TODOS_FILE = self._orig
        self._tmp.cleanup()

    def test_missing_store_is_an_empty_list_not_an_error(self):
        self.assertEqual(self._todos.list_todos(), [])
        r = self.client.get("/api/todos")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["todos"], [])

    def test_add_update_delete_round_trip(self):
        created = self.client.post(
            "/api/todos", json={"title": "  Email  the   advisor ", "due": "2026-09-10"})
        self.assertEqual(created.status_code, 200)
        item = created.get_json()
        # Whitespace is squashed so a pasted or model-written title stays one line.
        self.assertEqual(item["title"], "Email the advisor")
        self.assertEqual(item["due"], "2026-09-10")
        self.assertFalse(item["done"])
        self.assertEqual(item["source"], "manual")

        patched = self.client.patch(f"/api/todos/{item['id']}", json={"done": True})
        self.assertTrue(patched.get_json()["done"])
        self.assertTrue(self.client.delete(f"/api/todos/{item['id']}").get_json()["deleted"])
        self.assertEqual(self._todos.list_todos(), [])

    def test_invalid_titles_and_dates_are_refused(self):
        self.assertEqual(self.client.post("/api/todos", json={"title": "   "}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/todos", json={"title": "x", "due": "2026-13-40"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/todos", json={"title": "x", "due": "next tuesday"}).status_code, 400)
        self.assertEqual(self.client.post("/api/todos", json=[]).status_code, 400)

    def test_a_bogus_id_is_refused_rather_than_matched(self):
        # The id shape is strict so nothing path-like or wildcard-ish can be
        # passed through from a model-supplied argument. A path-shaped id never
        # even reaches the handler (Flask's <tid> matches one segment), so both
        # a routing 404 and the store's own 400 are correct — what matters is
        # that no bogus id is ever matched against a real item.
        real = self._todos.add_todo("keep me")
        for bad in ("../../etc/passwd", "t_short", "", "*", real["id"][:-1]):
            with self.subTest(bad=bad):
                r = self.client.patch(f"/api/todos/{bad}", json={"done": True})
                self.assertIn(r.status_code, (400, 404))
        self.assertFalse(self._todos.list_todos()[0]["done"])

    def test_open_items_sort_before_done_and_soonest_due_first(self):
        self._todos.add_todo("later", due="2026-12-01")
        soon = self._todos.add_todo("soon", due="2026-09-05")
        self._todos.add_todo("undated")
        done = self._todos.add_todo("finished", due="2026-09-04")
        self._todos.update_todo(done["id"], done=True)
        self.assertEqual([t["title"] for t in self._todos.list_todos()],
                         ["soon", "later", "undated", "finished"])
        self.assertEqual(self._todos.list_todos()[0]["id"], soon["id"])

    def test_clear_done_removes_only_completed_items(self):
        keep = self._todos.add_todo("keep")
        gone = self._todos.add_todo("gone")
        self._todos.update_todo(gone["id"], done=True)
        self.assertEqual(self.client.post("/api/todos/clear-done").get_json()["removed"], 1)
        self.assertEqual([t["id"] for t in self._todos.list_todos()], [keep["id"]])

    def test_the_list_is_capped(self):
        self._todos._write_all([
            {"id": f"t_{i:032x}", "title": str(i), "due": "", "note": "",
             "done": False, "source": "manual", "created": 0, "updated": 0}
            for i in range(self._todos.MAX_TODOS)
        ])
        self.assertEqual(self.client.post("/api/todos", json={"title": "one more"}).status_code, 400)

    def test_revision_moves_on_a_write_and_only_on_a_write(self):
        # This fingerprint is what makes a chat-added item appear in the open
        # window; if it didn't move, the To-do view would silently go stale.
        before = self._todos.revision()
        self.assertEqual(before, self._todos.revision())
        self._todos.add_todo("something")
        self.assertNotEqual(before, self._todos.revision())
        after = self._todos.revision()
        self._todos.list_todos()
        self.assertEqual(after, self._todos.revision())

    def test_vault_revision_carries_the_todos_fingerprint(self):
        d = self.client.get("/api/vault-revision").get_json()
        self.assertIn("todos", d)
        self.assertEqual(d["todos"], self._todos.revision())

    def test_list_response_revision_is_never_newer_than_its_data(self):
        # Read the fingerprint before the rows: a stale revision costs one extra
        # refetch, a fresh one loses the write entirely.
        self._todos.add_todo("first")
        d = self.client.get("/api/todos").get_json()
        self.assertEqual(d["rev"], self._todos.revision())
        self.assertEqual(len(d["todos"]), 1)

    def test_a_corrupt_store_reports_instead_of_returning_a_silent_empty_list(self):
        self._todos.TODOS_FILE.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.client.get("/api/todos").status_code, 500)


class TodoChatToolTests(unittest.TestCase):
    """The chat can put things on the list — the second half of the feature.

    add_todo/complete_todo are the only writing tools on a plain (non-Edit-mode)
    chat turn. That's deliberate: they touch an app-owned JSON list, never the
    vault. If this set ever grows a vault-writing tool, that exemption is gone.
    """

    def setUp(self):
        import tempfile
        import todos
        self._todos = todos
        self._orig = todos.TODOS_FILE
        self._tmp = tempfile.TemporaryDirectory()
        todos.TODOS_FILE = Path(self._tmp.name) / ".todos.json"

    def tearDown(self):
        self._todos.TODOS_FILE = self._orig
        self._tmp.cleanup()

    def test_todo_tools_are_available_on_a_plain_chat_turn(self):
        for name in ("list_todos", "add_todo", "complete_todo"):
            with self.subTest(tool=name):
                self.assertIn(name, agent.CHAT_TOOLS)
                self.assertIn(name, agent.TOOL_FNS)
                self.assertIn(name, agent.TOOL_SCHEMAS)

    def test_no_vault_writing_tool_leaked_into_the_plain_chat_set(self):
        for name in agent.CHAT_WRITE_TOOLS:
            self.assertNotIn(name, agent.CHAT_TOOLS)

    def test_add_todo_tool_writes_a_real_item_tagged_as_chat(self):
        out = agent.TOOL_FNS["add_todo"](title="Submit the form", due="2026-09-20")
        self.assertIn("Submit the form", out)
        items = self._todos.list_todos()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["due"], "2026-09-20")
        self.assertEqual(items[0]["source"], "chat")

    def test_add_todo_tool_reports_bad_input_instead_of_raising(self):
        # A tool that raises kills the whole chat turn; a model that guessed a
        # date format needs to see the error and retry.
        self.assertTrue(agent.TOOL_FNS["add_todo"](title="x", due="soon").startswith("Error:"))
        self.assertTrue(agent.TOOL_FNS["add_todo"](title="  ").startswith("Error:"))
        self.assertTrue(agent.TOOL_FNS["complete_todo"](id="nope").startswith("Error:"))
        self.assertEqual(self._todos.list_todos(), [])

    def test_list_todos_hides_completed_items_by_default(self):
        added = agent.TOOL_FNS["add_todo"](title="Ship it")
        tid = self._todos.list_todos()[0]["id"]
        # The id has to appear in the tool output, or the model has no way to
        # name the item it wants to complete.
        self.assertIn(tid, added)
        self.assertIn("Ship it", agent.TOOL_FNS["list_todos"]())
        agent.TOOL_FNS["complete_todo"](id=tid)
        self.assertEqual(agent.TOOL_FNS["list_todos"](), "No open to-dos.")
        self.assertIn("Ship it", agent.TOOL_FNS["list_todos"](include_done=True))


class TodoUiTests(unittest.TestCase):
    """The To-do view is wired into the shell and stays live on its own."""

    @classmethod
    def setUpClass(cls):
        cls.client = dashboard_app.app.test_client()

    def test_the_view_and_its_nav_entry_exist(self):
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn('data-view="todo"', body)
        self.assertIn("""onclick="setView('todo')\"""", body)
        self.assertIn('<section class="view" data-view="todo" hidden>', body)
        self.assertIn('onsubmit="todoAdd(event)"', body)

    def test_the_list_refreshes_on_the_todos_fingerprint(self):
        # The store lives outside the vault, so neither the notes nor the tree
        # hash covers it — without this hook an item the chat added would not
        # appear until the view was reopened.
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn("todoSyncCheck(rev.todos)", body)
        self.assertIn("if (todoWork) work.push(todoWork);", body)

    def test_the_filter_pills_are_resynced_from_state_not_rerendered(self):
        # Same class of bug as the course pills: the poller re-renders this list
        # under the user's hands, so a hardcoded active pill would contradict
        # the filter actually in force.
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn("b.classList.toggle('on', b.dataset.v === todoState.filter)", body)


class QuestStoreTests(unittest.TestCase):
    """Quests — assignments as small quests with XP (quests.py + /api/quests).

    The XP rules come from the task-gamification protocol and are enforced in the
    store, not the page: bonuses are once-only, nothing ever subtracts XP, a
    stage needs a stated verification to clear, and "welcome back" can't be farmed.
    """

    PLAN = {
        "title": "Lab 4", "course": "cs101", "due": "next friday",
        "summary": "Submit a working iterator.",
        "distraction": {"likely": "games", "barrier": "close the launcher"},
        "stages": [
            {"quest": "Implement erase()", "target_min": 90, "done_when": "tests pass",
             "starter": "Open iterator.cpp", "checkpoints": ["Write a failing test", "Fix erase"],
             "reward": "Walk"},
            {"quest": "Submit", "checkpoints": ["Zip and upload"]},
            {"quest": "", "checkpoints": ["dropped: no title"]},
        ],
        "backlog": ["Refactor later"],
    }

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        import quests
        self._q = quests
        self._orig = quests.QUESTS_DIR
        self._tmp = tempfile.TemporaryDirectory()
        quests.QUESTS_DIR = Path(self._tmp.name) / ".quests"

    def tearDown(self):
        self._q.QUESTS_DIR = self._orig
        self._tmp.cleanup()

    def _ready(self):
        q = self._q.create_quest("Implement the iterator erase case")
        return self._q.apply_plan(q["id"], self.PLAN)

    def test_plan_is_validated_not_trusted(self):
        q = self._ready()
        self.assertEqual(q["status"], "active")
        self.assertEqual(len(q["stages"]), 2)             # the untitled stage is dropped
        self.assertEqual(q["stages"][0]["target_min"], 45)  # clamped
        self.assertEqual(q["due"], "")                    # an unparseable date is never kept
        self.assertEqual(q["course"], "cs101")
        with self.assertRaises(self._q.QuestStoreError):
            self._q.apply_plan(q["id"], {"stages": []})

    def test_forged_stages_keep_at_most_four_checkpoints_and_bank_the_rest(self):
        q = self._q.create_quest("x")
        plan = dict(self.PLAN, stages=[{"quest": "Big stage", "checkpoints": [f"cp {i}" for i in range(6)]}])
        q = self._q.apply_plan(q["id"], plan)
        self.assertEqual([c["text"] for c in q["stages"][0]["checkpoints"]], ["cp 0", "cp 1", "cp 2", "cp 3"])
        self.assertEqual(q["backlog"][-2:], ["Stage 1: cp 4", "Stage 1: cp 5"])
        self.assertNotIn("_overflow", q["stages"][0])

    def test_user_due_date_beats_the_model(self):
        q = self._q.create_quest("x", due="2026-11-02")
        q = self._q.apply_plan(q["id"], dict(self.PLAN, due="2026-12-25"))
        self.assertEqual(q["due"], "2026-11-02")

    def test_xp_bonuses_are_awarded_once_and_never_taken_back(self):
        q = self._ready()
        qid, cp = q["id"], q["stages"][0]["checkpoints"][0]["id"]
        self.assertEqual(self._q.act(qid, "start", stage=0)["award"]["xp"], 5)
        self.assertIsNone(self._q.act(qid, "start", stage=0)["award"])
        self.assertEqual(self._q.act(qid, "check", stage=0, checkpoint=cp, done=True)["award"]["xp"], 10)
        out = self._q.act(qid, "check", stage=0, checkpoint=cp, done=False)
        self.assertEqual(out["quest"]["xp"], 15)          # unchecking keeps the XP
        self.assertIsNone(self._q.act(qid, "check", stage=0, checkpoint=cp, done=True)["award"])
        self.assertEqual(self._q.load_quest(qid)["xp"], 15)

    def test_finishing_needs_proof_and_advances_to_the_next_stage(self):
        q = self._ready()
        with self.assertRaises(self._q.QuestStoreError):
            self._q.act(q["id"], "finish", stage=0, proof="")
        out = self._q.act(q["id"], "finish", stage=0, proof="focused tests pass")
        self.assertEqual(out["award"]["xp"], 20)
        self.assertEqual(out["reward"], "Walk")
        self.assertEqual(out["quest"]["active_stage"], 1)
        self.assertIsNone(self._q.act(q["id"], "finish", stage=0, proof="again")["award"])
        done = self._q.act(q["id"], "finish", stage=1, proof="uploaded")
        self.assertEqual(done["quest"]["status"], "complete")

    def test_resume_is_a_welcome_back_not_a_farm(self):
        q = self._ready()
        first = self._q.act(q["id"], "resume")
        self.assertEqual(first["award"]["xp"], 5)
        self.assertEqual(first["next_action"], "Open iterator.cpp")
        self.assertIsNone(self._q.act(q["id"], "resume")["award"])

    def test_session_closes_out_with_its_xp(self):
        # Breaks are offered by elapsed time in the page now, not at 50 XP, so
        # the store no longer flags a celebration.
        q = self._ready()
        for i in range(6):
            out = self._q.act(q["id"], "lesson", text=f"lesson number {i}")
            self.assertNotIn("celebrate", out["award"])
        self._q.act(q["id"], "finish", stage=0, proof="tests pass")   # 30 + 20 = 50
        out = self._q.act(q["id"], "session_end")
        self.assertEqual(out["closeout"]["xp"], 50)
        self.assertIsNone(out["quest"]["session"])
        self.assertTrue(self._q.load_quest(q["id"])["session"] is None)

    def test_a_session_left_open_closes_at_its_last_activity(self):
        q = self._ready()
        t0 = 1_800_000_000.0
        with mock.patch.object(self._q.time, "time", return_value=t0):
            self._q.act(q["id"], "lesson", text="first lesson here")
        with mock.patch.object(self._q.time, "time", return_value=t0 + 1200):
            self._q.act(q["id"], "lesson", text="second lesson here")
        with mock.patch.object(self._q.time, "time", return_value=t0 + 86400):  # next day, never ended
            self._q.act(q["id"], "lesson", text="next day lesson")
        with mock.patch.object(self._q.time, "time", return_value=t0 + 86400 + 3 * 3600):
            self.assertIsNone(self._q.load_view(q["id"])["session"])            # page shows Start session
        stored = self._q.load_quest(q["id"])
        old = stored["sessions"][-1]
        self.assertEqual((old["start"], old["end"], old["xp"]), (t0, t0 + 1200, 10))
        self.assertEqual((stored["session"]["start"], stored["session"]["xp"]), (t0 + 86400, 5))
        with mock.patch.object(self._q.time, "time", return_value=t0 + 86400 + 4 * 3600):
            out = self._q.act(q["id"], "session_end")                       # ended hours late
        self.assertEqual(out["closeout"]["end"], t0 + 86400)

    def test_a_session_saved_before_stamps_closes_at_its_last_logged_activity(self):
        q = self._ready()
        t0 = 1_800_000_000.0
        with mock.patch.object(self._q.time, "time", return_value=t0 + 600):
            self._q.act(q["id"], "lesson", text="logged lesson")
        stored = self._q.load_quest(q["id"])
        stored["session"] = {"start": t0, "xp": 5, "done": []}               # the old shape
        self._q._write(stored)
        with mock.patch.object(self._q.time, "time", return_value=t0 + 86400):
            self._q.act(q["id"], "lesson", text="next day lesson")
        old = self._q.load_quest(q["id"])["sessions"][-1]
        self.assertEqual((old["start"], old["end"]), (t0, t0 + 600))

    # ── Learn stages: prediction, closed-notes recall, spaced review ──

    LEARN_PLAN = {
        "title": "Lab 6", "stages": [
            {"quest": "Understand push and pop", "kind": "learn", "first": "example",
             "predict": "What's the runtime of push?", "checkpoints": ["Trace push on paper"],
             "recall": [{"q": "What does push do to head?", "a": "New node points at old head; head = node."},
                        {"q": "Runtime of pop?", "a": "O(1)"},
                        {"q": "Third", "a": "x"}, {"q": "Fourth is over the cap", "a": "y"}]},
            {"quest": "Submit the lab", "kind": "learn", "checkpoints": ["Zip and upload"]},
            {"quest": "Email the TA", "kind": "do", "recall": [{"q": "dropped on a do stage"}],
             "checkpoints": ["Send it"]},
        ],
    }

    def _learn(self, due=""):
        q = self._q.create_quest("Stack lab", due=due)
        return self._q.apply_plan(q["id"], self.LEARN_PLAN)

    def test_stages_are_learn_or_do_and_recall_is_capped(self):
        q = self._learn()
        s0, s1, s2 = q["stages"]
        self.assertEqual((s0["kind"], s1["kind"], s2["kind"]), ("learn", "learn", "do"))
        self.assertEqual(len(s0["recall"]), 3)               # PLAN_RECALL
        self.assertEqual(s0["first"], "example")
        self.assertEqual(s2["recall"], [])                   # do stages never carry recall
        old = self._ready()                                  # a plan without kinds → do stages
        self.assertEqual([s["kind"] for s in old["stages"]], ["do", "do"])

    def test_recall_answers_never_reach_the_page_before_an_attempt(self):
        q = self._learn()
        page = self.client.get(f"/api/quests/{q['id']}").get_json()
        self.assertTrue(all(k["a"] == "" for k in page["stages"][0]["recall"]))
        self.assertNotIn("New node points", json.dumps(page))
        k = q["stages"][0]["recall"][0]["id"]
        out = self.client.post(f"/api/quests/{q['id']}/act", json={
            "action": "recall_attempt", "stage": 0, "recall": k, "text": "head moves to the new node"}).get_json()
        self.assertIn("New node points", out["recall"]["a"])                   # revealed after trying
        self.assertIn("New node points", out["quest"]["stages"][0]["recall"][0]["a"])
        self.assertEqual(out["quest"]["stages"][0]["recall"][1]["a"], "")      # the others stay hidden

    def test_learn_stage_needs_the_recall_check_before_it_clears(self):
        q = self._learn()
        with self.assertRaises(self._q.QuestStoreError) as ctx:
            self._q.act(q["id"], "finish", stage=0, proof="traced it")
        self.assertEqual(ctx.exception.status, 409)
        for k in q["stages"][0]["recall"]:
            self._q.act(q["id"], "recall_attempt", stage=0, recall=k["id"], blank=True)
        self.assertEqual(self._q.act(q["id"], "finish", stage=0, proof="traced it")["award"]["xp"], 20)
        # A do stage clears on proof alone.
        self._q.act(q["id"], "finish", stage=1, proof="uploaded")
        self.assertEqual(self._q.act(q["id"], "finish", stage=2, proof="sent")["award"]["xp"], 20)

    def test_recall_xp_rewards_the_attempt_not_the_grade(self):
        q = self._learn()
        k0, k1 = (k["id"] for k in q["stages"][0]["recall"][:2])
        a = self._q.act(q["id"], "recall_attempt", stage=0, recall=k0, text="wrong guess")
        self.assertEqual(a["award"]["xp"], 10)
        self.assertIsNone(self._q.act(q["id"], "recall_attempt", stage=0, recall=k0, text="again")["award"])
        self.assertIsNone(self._q.act(q["id"], "recall_attempt", stage=0, recall=k1, blank=True)["award"])
        with self.assertRaises(self._q.QuestStoreError):
            self._q.act(q["id"], "recall_attempt", stage=0, recall=k1, text="")   # neither typed nor blank
        before = self._q.load_quest(q["id"])["xp"]
        self._q.act(q["id"], "recall_grade", stage=0, recall=k0, grade="missed")
        self._q.act(q["id"], "recall_grade", stage=0, recall=k1, grade="got")
        self.assertEqual(self._q.load_quest(q["id"])["xp"], before)           # grading pays nothing

    def test_graded_recall_becomes_spaced_review_cards(self):
        import datetime as dt
        today = dt.date.today()
        q = self._learn(due=(today + dt.timedelta(days=21)).isoformat())
        k0, k1 = (k["id"] for k in q["stages"][0]["recall"][:2])
        for k in (k0, k1):
            self._q.act(q["id"], "recall_attempt", stage=0, recall=k, text="an attempt")
        self._q.act(q["id"], "recall_grade", stage=0, recall=k0, grade="got")
        self._q.act(q["id"], "recall_grade", stage=0, recall=k1, grade="missed")
        self._q.act(q["id"], "recall_grade", stage=0, recall=k0, grade="got")   # regrading adds no card
        cards = self._q.load_quest(q["id"])["reviews"]
        self.assertEqual(len(cards), 2)
        due = {c["recall"]: c["due"] for c in cards}
        self.assertEqual(due[k0], (today + dt.timedelta(days=1)).isoformat())  # first relearning: next day
        self.assertEqual(due[k1], (today + dt.timedelta(days=1)).isoformat())  # missed: tomorrow

    def test_review_gap_expands_and_the_due_date_only_caps_it(self):
        import datetime as dt
        today = dt.date(2026, 11, 2)
        self.assertEqual([self._q.review_gap(s, "", today) for s in range(4)], [1, 3, 7, 7])
        # A far due date no longer pushes a fresh card's first review out weeks.
        self.assertEqual([self._q.review_gap(s, "2027-01-31", today) for s in range(3)], [1, 3, 7])  # 90 days
        self.assertEqual([self._q.review_gap(s, "2026-11-23", today) for s in range(3)], [1, 3, 3])  # 21 days → cap 3
        self.assertEqual(self._q.review_gap(2, "2026-11-04", today), 1)       # never after the day before
        self.assertEqual(self._q.review_gap(1, "2026-10-01", today), 3)       # past due → base gaps

    def test_successive_relearning_retires_a_card_after_three_spaced_hits(self):
        q = self._learn()
        k = q["stages"][0]["recall"][0]["id"]
        self._q.act(q["id"], "recall_attempt", stage=0, recall=k, text="attempt")
        self._q.act(q["id"], "recall_grade", stage=0, recall=k, grade="got")
        vid = self._q.load_quest(q["id"])["reviews"][0]["id"]
        with mock.patch.object(self._q, "_today", return_value=self._q._today() + __import__("datetime").timedelta(days=30)):
            self.assertEqual(len(self._q.due_reviews()), 1)
            first = self._q.act(q["id"], "review", card=vid, text="my answer")
            self.assertEqual(first["award"]["xp"], 25)
            self.assertIn("New node points", first["review"]["answer"])
            missed = self._q.act(q["id"], "review_grade", card=vid, grade="missed")["card"]
            self.assertEqual(missed["step"], 0)                                 # still due today
            self.assertEqual(len(self._q.due_reviews()), 1)
            again = self._q.act(q["id"], "review", card=vid, text="better answer")
            self.assertIsNone(again["award"])                                   # once per card per day
            got = self._q.act(q["id"], "review_grade", card=vid, grade="got")["card"]
            self.assertEqual(got["step"], 1)
            self.assertEqual(self._q.due_reviews(), [])
        totals = self._q.list_quests()["totals"]
        self.assertEqual((totals["delayed_n"], totals["delayed_pct"]), (1, 0))   # the retry isn't counted
        stored = self._q.load_quest(q["id"])     # fast-forward: two spaced hits already in
        stored["reviews"][0]["step"] = 2
        stored["reviews"][0]["pending"] = "x"
        self._q._write(stored)
        done = self._q.act(q["id"], "review_grade", card=vid, grade="got")["card"]
        self.assertTrue(done["retired"])
        with self.assertRaises(self._q.QuestStoreError):
            self._q.act(q["id"], "review", card=vid, text="once more")

    def test_due_reviews_interleave_and_end_on_the_best_learned_card(self):
        a, b = self._learn(), self._learn()
        for q in (a, b):
            for k in q["stages"][0]["recall"][:2]:
                self._q.act(q["id"], "recall_attempt", stage=0, recall=k["id"], text="try")
                self._q.act(q["id"], "recall_grade", stage=0, recall=k["id"], grade="missed")
        stored = self._q.load_quest(a["id"])
        stored["reviews"][0]["step"] = 2
        self._q._write(stored)
        import datetime as dt
        with mock.patch.object(self._q, "_today", return_value=dt.date.today() + dt.timedelta(days=2)):
            cards = self._q.due_reviews()
        self.assertEqual(len(cards), 4)
        self.assertNotEqual(cards[0]["qid"], cards[1]["qid"])                   # interleaved
        self.assertEqual(cards[-1]["step"], 2)                                  # likely success last
        self.assertTrue(all("answer" not in c for c in cards))

    def test_a_review_backlog_is_cut_to_the_most_overdue_cards(self):
        a, b = self._learn(), self._learn()
        for q in (a, b):
            for k in q["stages"][0]["recall"][:2]:
                self._q.act(q["id"], "recall_attempt", stage=0, recall=k["id"], text="try")
                self._q.act(q["id"], "recall_grade", stage=0, recall=k["id"], grade="missed")
        import datetime as dt
        today = dt.date.today() + dt.timedelta(days=30)
        stored = self._q.load_quest(b["id"])
        for i, r in enumerate(stored["reviews"]):
            r["due"] = (today - dt.timedelta(days=40 + i)).isoformat()     # b's cards are the oldest
        self._q._write(stored)
        with mock.patch.object(self._q, "_today", return_value=today):
            run = self._q.due_reviews(2)
            self.assertEqual(len(self._q.due_reviews()), 4)
            self.assertEqual({c["qid"] for c in run}, {b["id"]})
            r = self.client.get("/api/quests/reviews").get_json()
        self.assertEqual(r["due"], 4)
        self.assertEqual(len(r["cards"]), 4)                                    # under the run size
        with mock.patch.object(dashboard_app.study, "REVIEW_RUN", 3):
            out = dashboard_app.study.queue([], {"reviews_due": 50}, [])
        item = out["items"][0]
        self.assertEqual(item["title"], "3 review cards")
        self.assertLess(item["minutes"], 10)                                    # the run's time, not the backlog's
        self.assertIn("47 more due after this run", item["detail"])

    def test_review_runs_record_calibration(self):
        r = self.client.post("/api/quests/reviews", json={"predicted": 4, "total": 5, "correct": 2})
        self.assertEqual(r.status_code, 200)
        bad = self.client.post("/api/quests/reviews", json={"predicted": 9, "total": 5, "correct": 2})
        self.assertEqual(bad.status_code, 400)
        totals = self._q.list_quests()["totals"]
        self.assertEqual((totals["predicted_pct"], totals["actual_pct"]), (80, 40))

    def test_prediction_is_kept_on_learn_stages_only(self):
        q = self._learn()
        self._q.act(q["id"], "start", stage=0, text="O(n) I think")
        self._q.act(q["id"], "start", stage=2, text="ignored on a do stage")
        q = self._q.load_quest(q["id"])
        self.assertEqual(q["stages"][0]["prediction"], "O(n) I think")
        self.assertEqual(q["stages"][2]["prediction"], "")

    def test_adding_recall_turns_a_stage_into_a_learn_stage(self):
        q = self._ready()
        out = self._q.act(q["id"], "add_recall", stage=0, text="Why does erase return an iterator?",
                          answer="So the caller can keep iterating safely.")
        self.assertEqual(out["quest"]["stages"][0]["kind"], "learn")
        self.assertEqual(out["quest"]["stages"][0]["recall"][0]["a"], "")      # hidden until tried
        self._q.act(q["id"], "set_kind", stage=1, kind="learn")
        with self.assertRaises(self._q.QuestStoreError):
            self._q.act(q["id"], "set_kind", stage=1, kind="quiz")

    # ── Guide hint ladder ──

    def test_hint_ladder_gates_the_answer_on_an_attempt(self):
        q = self._learn()
        self.assertEqual(self._q.hint(q["id"], 0, "next")["level"], 1)
        with self.assertRaises(self._q.QuestStoreError) as ctx:
            self._q.hint(q["id"], 0, "answer")
        self.assertEqual(ctx.exception.status, 409)
        self._q.hint(q["id"], 0, "attempt")
        self.assertEqual(self._q.hint(q["id"], 0, "answer")["level"], 4)
        cp = q["stages"][0]["checkpoints"][0]["id"]
        self._q.act(q["id"], "check", stage=0, checkpoint=cp, done=True)        # new problem
        h = self._q.load_quest(q["id"])["stages"][0]["hint"]
        self.assertEqual((h["level"], h["attempted"], h["max"]), (0, False, 4))

    def test_rapid_hint_requests_switch_to_a_worked_example(self):
        q = self._learn()
        levels = [self._q.hint(q["id"], 1, "next") for _ in range(3)]
        self.assertEqual([h["level"] for h in levels], [1, 2, 3])
        self.assertTrue(levels[-1]["rapid"])
        bypass = self._q.hint(q["id"], 1, "bypass")
        self.assertEqual((bypass["level"], bypass["bypass"]), (4, 1))
        self.assertEqual(self._q.list_quests()["totals"]["bypasses"], 1)

    def test_guide_system_carries_the_rung_and_hides_recall_answers(self):
        q = self._learn()
        system = dashboard_app._quest_chat_system(self._q.load_quest(q["id"]), "", {"level": 1})
        self.assertIn("Hint level 1", system)
        self.assertIn("worked example", system)                  # first: example
        self.assertIn("Runtime of pop?", system)                  # prompts are listed…
        self.assertNotIn("New node points", system)               # …answers never are
        self.assertIn("TEACH-BACK", dashboard_app._quest_chat_system(q, "teach"))
        done = self._ready()
        self.assertIn("DO stage", dashboard_app._quest_chat_system(done))

    def test_chat_route_refuses_the_answer_before_an_attempt(self):
        q = self._learn()
        r = self.client.post(f"/api/quests/{q['id']}/chat",
                             json={"message": "Just give me the answer", "tier": "smart", "hint": "answer"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self._q.load_quest(q["id"])["chat"], [])

    def test_unready_quests_refuse_actions(self):
        q = self._q.create_quest("still forging")
        with self.assertRaises(self._q.QuestStoreError) as ctx:
            self._q.act(q["id"], "start", stage=0)
        self.assertEqual(ctx.exception.status, 409)

    def test_bad_ids_never_touch_the_filesystem(self):
        for bad in ("../../etc/passwd", "q_xyz", "", "q_" + "0" * 31 + "/"):
            with self.subTest(qid=bad):
                self.assertEqual(self.client.get(f"/api/quests/{bad}").status_code in (400, 404), True)
        q = self._ready()
        self.assertIn(self.client.get(f"/api/quests/{q['id']}/files/r_..%2F..%2Fx").status_code, (400, 404))

    def test_upload_then_serve_a_lecture_screenshot(self):
        q = self._ready()
        r = self.client.post(f"/api/quests/{q['id']}/files", data={
            "files": (io.BytesIO(b"\x89PNG fake"), "slide 3.png")},
            content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200)
        rec = r.get_json()["resources"][0]
        self.assertEqual(rec["kind"], "file")
        got = self.client.get(f"/api/quests/{q['id']}/files/{rec['id']}")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.data, b"\x89PNG fake")
        got.close()
        bad = self.client.post(f"/api/quests/{q['id']}/files", data={
            "files": (io.BytesIO(b"MZ"), "run.exe")}, content_type="multipart/form-data")
        self.assertEqual(bad.status_code, 400)

    def test_create_route_forges_in_the_background(self):
        plan = json.dumps(self.PLAN)
        with mock.patch.object(dashboard_app.router, "chat",
                               return_value={"reply": "Here you go:\n" + plan}), \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            r = self.client.post("/api/quests", data={
                "assignment": "Lab 4: iterator erase", "tier": "smart"})
            self.assertEqual(r.status_code, 200)
            qid = r.get_json()["id"]
            self.assertEqual(r.get_json()["status"], "forging")
            kwargs = fake_thread.call_args.kwargs
            kwargs["target"](*kwargs["args"])               # run the forge inline
        q = self._q.load_quest(qid)
        self.assertEqual(q["status"], "active")
        self.assertEqual(q["stages"][0]["title"], "Implement erase()")

    def test_forge_failure_is_reported_not_stuck(self):
        q = self._q.create_quest("x")
        with mock.patch.object(dashboard_app.router, "chat", return_value={"reply": "no json"}):
            dashboard_app._quest_forge_worker(q["id"], "smart", None)
        q = self._q.load_quest(q["id"])
        self.assertEqual(q["status"], "error")
        self.assertTrue(q["error"])

    def test_forge_is_told_the_machine_so_install_steps_fit_it(self):
        q = self._q.create_quest("Build a Verilog ALU")
        with mock.patch.object(dashboard_app, "_MACHINE", ["Windows 11; WSL available; GPU: Test GPU"]), \
             mock.patch.object(dashboard_app.router, "chat", return_value={"reply": json.dumps(self.PLAN)}) as chat:
            dashboard_app._quest_forge_worker(q["id"], "smart", None)
        prompt = chat.call_args_list[0].args[0][-1]["content"]
        self.assertIn("The user's machine: Windows 11; WSL available; GPU: Test GPU", prompt)
        self.assertIn("exact install command for the user's machine", dashboard_app.QUEST_FORGE_SYSTEM)

    def test_forge_repairs_a_prose_plan_into_json(self):
        # The claude tier once answered with a markdown quest list despite the
        # JSON-only system prompt; one conversion turn recovers it.
        q = self._q.create_quest("x")
        replies = [{"reply": "**Quest 1: Implement erase** — open the file…"},
                   {"reply": json.dumps(self.PLAN)}]
        with mock.patch.object(dashboard_app.router, "chat", side_effect=replies) as chat:
            dashboard_app._quest_forge_worker(q["id"], "claude", None)
        self.assertEqual(chat.call_count, 2)
        self.assertIn("Quest 1: Implement erase", chat.call_args_list[1].args[0][0]["content"])
        self.assertEqual(self._q.load_quest(q["id"])["status"], "active")

    def test_claude_system_prompt_travels_as_a_file_not_an_argument(self):
        # cmd.exe (the npm claude.CMD shim) truncates an argument at its first
        # newline, which silently dropped the quest context from every turn.
        seen = {}

        def fake_run(cmd, **kwargs):
            flag = cmd.index("--system-prompt-file")
            seen["path"] = cmd[flag + 1]
            seen["text"] = Path(seen["path"]).read_text(encoding="utf-8")
            seen["argv_has_newline"] = any("\n" in str(a) for a in cmd)
            return mock.Mock(returncode=0, stdout=json.dumps({"result": "ok"}), stderr="")

        with mock.patch.object(dashboard_app.router, "_claude_cli_path", return_value="claude"), \
             mock.patch.object(dashboard_app.router.subprocess, "run", side_effect=fake_run):
            dashboard_app.router.chat([{"role": "user", "content": "hi"}], tier="claude",
                                      system="line one\nline two")
        self.assertEqual(seen["text"], "line one\nline two")
        self.assertFalse(seen["argv_has_newline"])
        self.assertFalse(Path(seen["path"]).exists())      # cleaned up after the call

    def test_guide_reply_records_only_real_sources(self):
        q = self._ready()
        reply = (
            "Look at the home note.\n```resources\n"
            '[{"type": "vault", "path": "Home.md", "title": "Vault home"},'
            ' {"type": "vault", "path": "../../outside.md"},'
            ' {"type": "vault", "path": "made/up/note.md"},'
            ' {"type": "url", "url": "javascript:alert(1)"},'
            ' {"type": "url", "url": "https://example.com/doc", "title": "Docs"}]\n```\n'
            '```quest\n{"add_checkpoints": ["Open the file"], "next_action": "Read line 1"}\n```'
        )
        steps = [{"type": "tool", "tool": "read_note", "input": {"path": "Home.md"}},
                 {"type": "tool", "tool": "fetch_url", "input": {"url": "https://example.org/a"}}]
        out = dashboard_app._quest_chat_finalize(q["id"], reply, steps, "m")
        self.assertEqual(out, "Look at the home note.")
        saved = self._q.load_quest(q["id"])
        targets = sorted(r.get("path") or r.get("url") for r in saved["resources"])
        self.assertEqual(targets, ["Home.md", "https://example.com/doc", "https://example.org/a"])
        home = next(r for r in saved["resources"] if r.get("path") == "Home.md")
        self.assertEqual(home["name"], "Vault home")       # cited title wins the dedupe
        msg = saved["chat"][-1]
        self.assertEqual(msg["role"], "assistant")
        self.assertEqual(len(msg["resources"]), 3)
        self.assertEqual(msg["proposal"]["add_checkpoints"], ["Open the file"])
        self.assertEqual(msg["proposal"]["add_recall"], [])
        dashboard_app._quest_chat_finalize(q["id"], 'ok\n```quest\n{"add_recall": [{"q": "Why O(1)?", "a": "No traversal."}, {"a": "no q"}]}\n```', [], "m")
        self.assertEqual(self._q.load_quest(q["id"])["chat"][-1]["proposal"]["add_recall"],
                         [{"q": "Why O(1)?", "a": "No traversal."}])

    def test_guide_figures_are_stored_apart_from_the_reply(self):
        q = self._ready()
        code = "// title: Parabola\nconst P = plane();\nP.fn(x => x * x);"
        reply = (f"Drag it.\n```viz\n{code}\n```\nThen this:\n```viz\nconst D = diagram();\n```\n"
                 "```viz\n// title: third is over the cap\n```\n"
                 '```quest\n{"next_action": "Sketch it"}\n```')
        out = dashboard_app._quest_chat_finalize(q["id"], reply, [], "m")
        self.assertNotIn("```", out)
        msg = self._q.load_quest(q["id"])["chat"][-1]
        self.assertEqual([f["title"] for f in msg["viz"]], ["Parabola", "Visualization"])
        self.assertEqual(msg["viz"][0]["code"], code)
        self.assertEqual(msg["proposal"]["next_action"], "Sketch it")
        self.assertIn("Drag it.", msg["content"])
        # A reply that is only a figure is stored as a figure, not as "went quiet".
        dashboard_app._quest_chat_finalize(q["id"], f"```viz\n{code}\n```", [], "m")
        msg = self._q.load_quest(q["id"])["chat"][-1]
        self.assertEqual((msg["content"], len(msg["viz"])), ("", 1))
        big = dashboard_app._quest_split_viz("```viz\n" + "x" * 50_000 + "\n```")[1][0]["code"]
        self.assertEqual(len(big), dashboard_app.QUEST_VIZ_CHARS)

    def test_guide_sees_its_recent_figure_code_again(self):
        fig = lambda n: {"title": f"F{n}", "code": f"// title: F{n}\nplane(); // {n}"}
        chat = []
        for n in range(5):
            chat += [{"role": "user", "content": f"draw {n}"},
                     {"role": "assistant", "content": f"here {n}", "viz": [fig(n)]}]
        hist = dashboard_app._quest_chat_history({"chat": chat}, "fix the last one")
        text = "\n".join(m["content"] for m in hist)
        for n in range(2, 5):                      # the last QUEST_VIZ_HISTORY figures, as code
            self.assertIn(f"```viz\n// title: F{n}\nplane(); // {n}\n```", text)
        for n in range(2):                         # older ones as a title only
            self.assertIn(f"(drew a figure: F{n})", text)
            self.assertNotIn(f"plane(); // {n}", text)
        self.assertEqual(hist[-1], {"role": "user", "content": "fix the last one"})

    def test_guide_prompt_and_page_carry_the_figure_contract(self):
        system = dashboard_app.QUEST_GUIDE_SYSTEM
        for name in ("```viz", "plane(", "diagram(", "slider(", "drag(", "draw(", "animate(", "readout("):
            self.assertIn(name, system)
        kit = (Path(dashboard_app.__file__).parent / "static" / "vizkit.js").read_text(encoding="utf-8")
        for name in ("plane", "diagram", "slider", "toggle", "choice", "button", "drag", "draw",
                     "animate", "note", "readout", "tex", "fmt"):
            self.assertRegex(kit, rf"Object\.assign\(window, \{{[^}}]*\b{name}\b")
        page = (Path(dashboard_app.__file__).parent / "templates" / "index.html").read_text(encoding="utf-8")
        # The frame stays scripts-only (opaque origin, no forms/popups/top
        # navigation) and its CSP allows no network.
        self.assertIn('class="qx-viz-frame" sandbox="allow-scripts" ', page)
        self.assertIn("connect-src 'none'", page)
        self.assertIn("default-src 'none'", page)
        client = dashboard_app.app.test_client()
        r = client.get("/static/katex/fonts/KaTeX_Main-Regular.woff2")
        self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "*")
        r.close()
        r = client.get("/static/vizkit.js")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))
        r.close()

    def test_chat_route_runs_in_research_mode_with_a_finalizer(self):
        q = self._ready()
        launched = []

        class FakeThread:
            def __init__(self, **kwargs):
                launched.append(kwargs)

            def start(self):
                pass

        with mock.patch.object(dashboard_app.threading, "Thread", FakeThread):
            r = self.client.post(f"/api/quests/{q['id']}/chat",
                                 json={"message": "What is erase?", "tier": "smart"})
        run_id = r.get_json().get("run_id")
        with dashboard_app._CHAT_STREAMS_LOCK:
            dashboard_app._CHAT_STREAMS.pop(run_id, None)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(launched[0]["target"], dashboard_app._chat_stream_worker)
        self.assertTrue(launched[0]["kwargs"]["research"])
        self.assertIn("Implement erase()", launched[0]["args"][2])   # quest state in system
        self.assertEqual(self._q.load_quest(q["id"])["chat"][-1]["content"], "What is erase?")

    def test_research_mode_puts_api_tiers_on_the_read_only_loop_with_web(self):
        with mock.patch.object(dashboard_app.agent, "chat_vault",
                               return_value={"reply": "ok", "model": "m"}) as loop:
            dashboard_app._run_chat_turn([{"role": "user", "content": "hi"}], "smart",
                                         research=True)
        self.assertFalse(loop.call_args.kwargs["allow_write"])
        self.assertIn("web_search", loop.call_args.kwargs["extra_tools"])

    def test_add_quest_chat_tool_lands_on_the_board(self):
        with mock.patch.object(dashboard_app, "quest_forge_start") as forge:
            out = agent.TOOL_FNS["add_quest"](assignment="Problem set 5", due="2026-11-03")
        self.assertIn("Quests tab", out)
        forge.assert_called_once()
        listed = self._q.list_quests()["quests"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["due"], "2026-11-03")
        self.assertIn("add_quest", agent.CHAT_TOOLS)

    def test_revision_rides_on_the_vault_poll(self):
        before = self._q.revision()
        self._ready()
        self.assertNotEqual(before, self._q.revision())
        d = self.client.get("/api/vault-revision").get_json()
        self.assertEqual(d["quests"], self._q.revision())


class ArcStoreTests(unittest.TestCase):
    """Arcs — long learning goals (arcs.py + /api/arcs): probe → concept map →
    quests forged just in time. Answers stay hidden until answered, the map is
    always a DAG, and concept status is derived from the linked quests."""

    PROBE = {"title": "Transformers", "items": [
        {"concept": "matrix multiply", "level": 1, "kind": "choice", "q": "Shape of AB?",
         "options": ["m×p", "n×n", "m×n", "p×m"], "answer": 0, "why": "inner dims cancel"},
        {"concept": "softmax", "level": 2, "kind": "recall", "q": "What does softmax output?",
         "answer": "A probability distribution", "why": "sums to one"},
        {"concept": "chain rule", "level": 1, "q": "d/dx f(g(x))?",
         "options": ["f'(g(x))g'(x)", "f'(x)g'(x)"], "answer": "f'(g(x))g'(x)"},
        {"concept": "bad", "kind": "choice", "q": "No options"},                 # dropped
        {"concept": "bad", "kind": "recall", "q": "No answer"},                  # dropped
        {"concept": "bad", "kind": "choice", "q": "Bad index", "options": ["a", "b"], "answer": 7},
    ]}
    PLAN = {"edge": "Knows linear algebra; attention is new.", "concepts": [
        {"id": "matmul", "title": "Matrix multiply", "claim": "AB rows mix B rows", "known": True},
        {"id": "dot-sim", "title": "Dot product as similarity", "claim": "q·k is large when aligned",
         "premises": ["matmul"], "minutes": 10},
        {"id": "softmax", "title": "Softmax weights", "claim": "softmax turns scores into weights",
         "premises": ["Dot-Sim"], "minutes": 10},
        {"id": "attention", "title": "Attention", "claim": "output = weights × V",
         "premises": ["softmax", "dot-sim", "attention", "ghost"], "minutes": 20},
        {"id": "loop-a", "title": "Loop A", "premises": ["loop-b"]},
        {"id": "loop-b", "title": "Loop B", "premises": ["loop-a"]},
        {"title": ""},                                                           # dropped
    ]}

    @classmethod
    def setUpClass(cls):
        dashboard_app.app.config["TESTING"] = True
        cls.client = dashboard_app.app.test_client()

    def setUp(self):
        import tempfile
        import arcs
        import quests
        self._a, self._q = arcs, quests
        self._orig = quests.QUESTS_DIR
        self._tmp = tempfile.TemporaryDirectory()
        quests.QUESTS_DIR = Path(self._tmp.name) / ".quests"
        # These tests address options by position; the shuffle has its own test.
        self._shuffle = mock.patch.object(arcs, "_shuffle_options", side_effect=lambda o, a: (o, a))
        self._shuffle.start()

    def tearDown(self):
        self._shuffle.stop()
        self._q.QUESTS_DIR = self._orig
        self._tmp.cleanup()

    def test_probe_options_are_shuffled_with_the_answer_remapped(self):
        self._shuffle.stop()
        try:
            seen = set()
            for _ in range(40):
                opts, ans = self._a._shuffle_options(["right", "w1", "w2", "w3"], 0)
                self.assertEqual(opts[ans], "right")
                self.assertEqual(sorted(opts), ["right", "w1", "w2", "w3"])
                seen.add(ans)
            self.assertGreater(len(seen), 1)
            fixed = ["A only", "B only", "Both A and B", "None of the above"]
            self.assertEqual(self._a._shuffle_options(fixed, 2), (fixed, 2))
            # Variables named a and b are not option letters: still shuffled.
            math = ["a and b are equal", "a > b", "b > a", "it depends on c"]
            self.assertGreater(len({self._a._shuffle_options(math, 0)[1] for _ in range(40)}), 1)
        finally:
            self._shuffle.start()

    def _probed(self):
        a = self._a.create_arc("Understand the transformer architecture", pace=3)
        return self._a.apply_probe(a["id"], self.PROBE)

    def _planned(self):
        a = self._probed()
        return self._a.apply_plan(a["id"], self.PLAN)

    def _ids(self, a):
        return [c["id"] for c in a["concepts"]]

    def test_probe_is_validated_and_ordered_foundations_first(self):
        a = self._probed()
        self.assertEqual(a["title"], "Transformers")
        self.assertEqual([p["concept"] for p in a["probe"]], ["matrix multiply", "chain rule", "softmax"])
        self.assertEqual(a["probe"][1]["answer"], 0)        # option text resolved to its index
        with self.assertRaises(self._q.QuestStoreError):
            self._a.apply_probe(a["id"], {"items": self.PROBE["items"][3:]})

    def test_probe_answers_stay_hidden_until_answered(self):
        a = self._probed()
        page = self._a.load_view(a["id"])
        self.assertTrue(all(p["answer"] is None and p["why"] == "" for p in page["probe"]))
        pid = a["probe"][0]["id"]
        out = self._a.act(a["id"], "answer", probe=pid, choice=2, confidence=70,
                          thinking="rows times columns, I think n×n")
        self.assertFalse(out["probe"]["correct"])
        self.assertEqual(out["probe"]["answer"], 0)         # revealed with the result
        seen = {p["id"]: p for p in out["arc"]["probe"]}
        self.assertEqual(seen[pid]["why"], "inner dims cancel")
        self.assertIsNone(seen[a["probe"][1]["id"]]["answer"])
        with self.assertRaises(self._q.QuestStoreError):    # once only
            self._a.act(a["id"], "answer", probe=pid, choice=0)
        report = self._a.probe_report(self._a.load_arc(a["id"]))
        self.assertIn("rows times columns", report)
        self.assertIn("confidence 70%", report)
        self.assertIn("(not answered)", report)

    def test_recall_probe_is_self_graded_and_dont_know_is_data(self):
        a = self._probed()
        recall = next(p for p in a["probe"] if p["kind"] == "recall")
        with self.assertRaises(self._q.QuestStoreError):
            self._a.act(a["id"], "answer", probe=recall["id"], text="  ")
        self._a.act(a["id"], "answer", probe=recall["id"], text="weights")
        self._a.act(a["id"], "grade", probe=recall["id"], grade="partly")
        choice = a["probe"][0]
        self._a.act(a["id"], "answer", probe=choice["id"], dont_know=True)
        full = {p["id"]: p for p in self._a.load_arc(a["id"])["probe"]}
        self.assertEqual(full[recall["id"]]["grade"], "partly")
        self.assertEqual(full[choice["id"]]["grade"], "missed")
        self.assertIn("don't know", self._a.probe_report(self._a.load_arc(a["id"])))

    def test_plan_is_a_dag_with_only_real_premises(self):
        a = self._planned()
        self.assertEqual(a["phase"], "plan")
        by = {c["id"]: c for c in a["concepts"]}
        self.assertEqual(len(by), 6)
        self.assertEqual(by["softmax"]["premises"], ["dot-sim"])            # case-normalized
        self.assertEqual(by["attention"]["premises"], ["softmax", "dot-sim"])  # self + ghost gone
        self.assertEqual(len(by["loop-a"]["premises"]) + len(by["loop-b"]["premises"]), 1)
        depth = {c["id"]: c["depth"] for c in self._a.load_view(a["id"])["concepts"]}
        self.assertEqual((depth["matmul"], depth["dot-sim"], depth["attention"]), (0, 1, 3))

    def test_status_is_derived_and_next_walks_a_short_chain(self):
        a = self._planned()
        with self.assertRaises(self._q.QuestStoreError):
            self._a.start_next(a["id"])                     # plan not accepted yet
        a = self._a.act(a["id"], "accept")["arc"]
        st = {c["id"]: c["status"] for c in a["concepts"]}
        self.assertEqual(st["matmul"], "known")
        self.assertEqual(st["dot-sim"], "ready")
        self.assertEqual(st["softmax"], "locked")
        # A short chain fits one quest: 10 + 10 + 20 minutes, three concepts (the cap).
        self.assertEqual(a["next"], ["dot-sim", "softmax", "attention"])
        _, picked = self._a.start_next(a["id"])
        q = self._q.create_quest("brief", arc=a["id"], concepts=[c["id"] for c in picked])
        self._a.link_quest(a["id"], q["id"], [c["id"] for c in picked])
        page = self._a.load_view(a["id"])
        self.assertEqual(page["current_quest"], q["id"])
        self.assertEqual({c["id"]: c["status"] for c in page["concepts"]}["softmax"], "active")
        with self.assertRaises(self._q.QuestStoreError):
            self._a.start_next(a["id"])                     # the open quest comes first
        self._q.update_quest(q["id"], status="complete")
        st = {c["id"]: c["status"] for c in self._a.load_view(a["id"])["concepts"]}
        self.assertEqual(st["attention"], "done")
        self._q.delete_quest(q["id"])                       # deleted quest → back in play
        st = {c["id"]: c["status"] for c in self._a.load_view(a["id"])["concepts"]}
        self.assertEqual(st["dot-sim"], "ready")

    def test_replan_keeps_concepts_a_quest_covers(self):
        a = self._planned()
        self._a.act(a["id"], "accept")
        _, picked = self._a.start_next(a["id"])
        self._a.link_quest(a["id"], self._q.create_quest("b")["id"], ["dot-sim"])
        a = self._a.apply_plan(a["id"], {"concepts": [
            {"id": "dot-sim", "title": "Overwritten?"},
            {"id": "multihead", "title": "Multi-head", "premises": ["dot-sim"]}]})
        by = {c["id"]: c for c in a["concepts"]}
        self.assertEqual(by["dot-sim"]["title"], "Dot product as similarity")
        self.assertEqual(by["multihead"]["premises"], ["dot-sim"])
        self.assertEqual(a["phase"], "learn")

    def test_edit_remove_and_add_concepts(self):
        a = self._planned()
        self._a.act(a["id"], "edit", concept="dot-sim", known=True, title="Dot products")
        a = self._a.act(a["id"], "remove", concept="softmax")["arc"]
        by = {c["id"]: c for c in a["concepts"]}
        self.assertNotIn("softmax", by)
        self.assertIn("dot-sim", by["attention"]["premises"])  # the chain is kept
        self.assertEqual(by["dot-sim"]["status"], "known")
        a = self._a.act(a["id"], "add", title="Positional encoding", premises=["matmul", "nope"])["arc"]
        added = next(c for c in a["concepts"] if c["title"] == "Positional encoding")
        self.assertEqual(added["premises"], ["matmul"])

    def test_pace_counts_sessions_against_the_due_date(self):
        import datetime as dt
        a = self._planned()
        self._a.update_arc(a["id"], due=(dt.date.today() + dt.timedelta(days=14)).isoformat())
        pace = self._a.load_view(a["id"])["pace"]
        # 10 + 10 + 20 + 10 + 10 minutes left → 3 sessions; 2 weeks × 3/week = 6.
        self.assertEqual((pace["sessions_needed"], pace["sessions_available"], pace["on_pace"]), (3, 6, True))

    def test_quest_brief_names_the_concepts_and_the_edge(self):
        a = self._planned()
        self._a.act(a["id"], "accept")
        a, picked = self._a.start_next(a["id"])
        brief = self._a.quest_brief(a, picked)
        self.assertIn("Dot product as similarity: q·k is large when aligned", brief)
        self.assertIn("Already understood", brief)
        self.assertIn("attention is new", brief)

    def test_routes_run_probe_plan_and_next_in_the_background(self):
        with mock.patch.object(dashboard_app.router, "chat",
                               return_value={"reply": json.dumps(self.PROBE)}), \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            r = self.client.post("/api/arcs", json={"goal": "Understand transformers", "tier": "smart"})
            self.assertEqual(r.status_code, 200)
            aid = r.get_json()["id"]
            self.assertEqual(r.get_json()["job"]["kind"], "probe")
            kw = fake_thread.call_args.kwargs
            kw["target"](*kw["args"])
        a = self.client.get(f"/api/arcs/{aid}").get_json()
        self.assertIsNone(a["job"])
        self.assertEqual(len(a["probe"]), 3)
        self.assertEqual(self.client.post(f"/api/arcs/{aid}/act", json={"action": "plan"}).status_code, 409)
        pid = a["probe"][0]["id"]
        self.client.post(f"/api/arcs/{aid}/act", json={"action": "answer", "probe": pid, "choice": 0})
        with mock.patch.object(dashboard_app.router, "chat",
                               return_value={"reply": json.dumps(self.PLAN)}) as chat, \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            r = self.client.post(f"/api/arcs/{aid}/act", json={"action": "plan", "note": "math focus"})
            self.assertEqual(r.get_json()["arc"]["job"]["kind"], "plan")
            again = self.client.post(f"/api/arcs/{aid}/act", json={"action": "plan"})
            self.assertEqual(again.status_code, 409)               # double-click guard
            kw = fake_thread.call_args_list[0].kwargs
            kw["target"](*kw["args"])
        prompt = chat.call_args.args[0][0]["content"]
        self.assertIn("math focus", prompt)
        self.assertIn("(correct)", prompt)
        self.client.post(f"/api/arcs/{aid}/act", json={"action": "accept"})
        with mock.patch.object(dashboard_app, "quest_forge_start") as forge, \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            self.client.post(f"/api/arcs/{aid}/act", json={"action": "next"})
            kw = fake_thread.call_args.kwargs
            kw["target"](*kw["args"])
        a = self.client.get(f"/api/arcs/{aid}").get_json()
        qid = a["current_quest"]
        self.assertTrue(qid)
        forge.assert_called_once()
        q = self._q.load_quest(qid)
        self.assertEqual((q["arc"], q["status"]), (aid, "forging"))
        self.assertIn("Dot product as similarity", q["assignment"])
        listed = self.client.get("/api/arcs").get_json()
        self.assertEqual(listed["arcs"][0]["done"], 1)            # matmul, known
        self.assertEqual(listed["rev"], self._q.revision())

    def test_probe_failure_lands_on_the_arc(self):
        a = self._a.create_arc("x")
        with mock.patch.object(dashboard_app.router, "chat", return_value={"reply": "no json"}):
            dashboard_app._arc_probe_worker(a["id"], "smart", None)
        job = self._a.load_arc(a["id"])["job"]
        self.assertEqual(job["kind"], "probe")
        self.assertTrue(job["error"])
        with mock.patch.object(dashboard_app.threading, "Thread"):
            r = self.client.post(f"/api/arcs/{a['id']}/act", json={"action": "reprobe"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["arc"]["job"]["error"])

    # ── Long arcs: sections, projects, follow-up probes, strength, practice ──

    BIG_PLAN = {"edge": "Strong C and control; no linear algebra.", "sections": [
        {"id": "math", "title": "Math gap", "why": "frames and transforms"},
        {"id": "rl", "title": "RL in simulation", "why": "policies from reward"},
        {"title": "RL in simulation"},                                   # duplicate title → own slug
    ], "concepts": [
        {"id": "vectors", "section": "math", "title": "Vectors", "known": True},
        {"id": "rotations", "section": "math", "title": "Rotation matrices", "premises": ["vectors"]},
        {"id": "transforms", "section": "math", "title": "Homogeneous transforms",
         "premises": ["rotations"], "minutes": 20},
        {"id": "fk-project", "section": "math", "kind": "do", "title": "FK for a 2-link arm",
         "claim": "Plot reachable points of a 2-link arm", "premises": ["transforms"], "minutes": 400},
        {"id": "mdp", "section": "rl", "title": "MDPs", "outline": True, "premises": ["vectors"]},
        {"id": "ppo", "section": "rl", "title": "PPO", "outline": True, "premises": ["mdp"]},
        {"id": "stray", "section": "nope", "title": "Lands in the first section"},
    ]}

    def _big(self, accept=True):
        a = self._probed()
        a = self._a.apply_plan(a["id"], self.BIG_PLAN)
        if accept:
            a = self._a.act(a["id"], "accept")["arc"]
        return a

    def _finish(self, aid, picked, stages=None):
        """Create, link and complete a quest covering `picked`."""
        q = self._q.create_quest("brief", arc=aid, concepts=[c["id"] for c in picked])
        if stages:
            self._q.apply_plan(q["id"], {"stages": stages})
        self._a.link_quest(aid, q["id"], [c["id"] for c in picked])
        self._q.update_quest(q["id"], status="complete")
        return q["id"]

    def test_sections_outline_and_projects_shape_the_next_quest(self):
        a = self._big()
        by = {c["id"]: c for c in a["concepts"]}
        self.assertEqual([s["id"] for s in a["sections"]], ["math", "rl", "rl-in-simulation"])
        self.assertEqual(by["stray"]["section"], "math")
        self.assertEqual(by["fk-project"]["minutes"], 240)               # do minutes clamp
        self.assertTrue(by["mdp"]["outline"])
        self.assertEqual(a["detail_needed"], "")                         # math isn't reached yet
        # Outline concepts are never forged, and a project ends a learn batch.
        self.assertEqual(a["next"], ["rotations", "transforms"])
        aid = a["id"]
        _, picked = self._a.start_next(aid)
        self._finish(aid, picked)
        a = self._a.load_view(aid)
        self.assertEqual(a["next"], ["fk-project"])                      # a project is its own quest
        self.assertEqual(a["detail_needed"], "")                         # fk-project and stray remain
        a2, picked = self._a.start_next(aid)
        self.assertIn("hands-on PROJECT", self._a.quest_brief(a2, picked))
        self._finish(aid, picked)
        _, picked = self._a.start_next(aid)
        self.assertEqual([c["id"] for c in picked], ["stray"])
        qid = self._q.create_quest("brief")["id"]
        self._a.link_quest(aid, qid, ["stray"])
        self.assertEqual(self._a.load_view(aid)["detail_needed"], "rl")  # last math quest open → offer rl
        self._q.update_quest(qid, status="complete")
        with self.assertRaises(self._q.QuestStoreError) as err:          # only outline left
            self._a.start_next(aid)
        self.assertIn("RL in simulation", err.exception.message)

    def test_a_section_plan_replaces_only_its_outline(self):
        a = self._big()
        self._a.claim_job(a["id"], "plan", section="rl")
        a = self._a.apply_plan(a["id"], {"concepts": [
            {"id": "mdp", "title": "MDPs in detail", "premises": ["vectors"]},
            {"id": "returns", "title": "Discounted return", "premises": ["mdp", "transforms"]},
            {"id": "sneaky", "section": "math", "title": "Forced into rl"}]}, section="rl")
        by = {c["id"]: c for c in a["concepts"]}
        self.assertNotIn("ppo", by)                                      # outline replaced
        self.assertEqual(by["mdp"]["title"], "MDPs in detail")
        self.assertFalse(by["mdp"]["outline"])
        self.assertEqual(by["returns"]["premises"], ["mdp", "transforms"])  # cross-section premise
        self.assertEqual(by["sneaky"]["section"], "rl")
        self.assertIn("rotations", by)                                   # other sections untouched
        self.assertIsNone(a["job"])
        v = self._a.load_view(a["id"])
        self.assertEqual({c["id"]: c["depth"] for c in v["concepts"]}["returns"], 1)  # depth within rl

    def test_probe_follow_up_rounds_append(self):
        a = self._probed()
        a = self._a.apply_probe(a["id"], {"items": self.PROBE["items"][:2]}, append=True)
        self.assertEqual([p["round"] for p in a["probe"]], [1, 1, 1, 2, 2])
        self.assertIn("round 2", self._a.probe_report(a))
        with self.assertRaises(self._q.QuestStoreError):
            self._a.apply_probe(a["id"], {"items": []}, append=True)

    def test_old_arc_files_upgrade_on_read(self):
        a = self._probed()
        raw = json.loads(self._a._path(a["id"]).read_text(encoding="utf-8"))
        for k in ("sections", "practice_runs", "xp"):
            raw.pop(k, None)
        raw["concepts"] = [{"id": "x", "title": "X", "claim": "X", "premises": [], "known": False,
                            "minutes": 10, "quest": ""}]
        self._a._path(a["id"]).write_text(json.dumps(raw), encoding="utf-8")
        v = self._a.load_view(a["id"])
        self.assertEqual(v["concepts"][0]["kind"], "learn")
        self.assertEqual(v["practice_runs"], [])
        c = v["concepts"][0]
        self.assertEqual((c["capstone"], c["rubric"], c["project"], c["level"], c["reached"]),
                         (False, [], None, "apply", ""))

    def test_strength_comes_from_stage_recall_reviews_and_practice(self):
        a = self._big()
        aid = a["id"]
        _, picked = self._a.start_next(aid)
        stages = [{"quest": f"Learn {c['title']}", "kind": "learn", "concept": c["id"],
                   "checkpoints": ["work it"], "recall": [{"q": "q?", "a": "a"}]} for c in picked]
        qid = self._finish(aid, picked, stages)
        q = self._q.load_quest(qid)
        for i, s in enumerate(q["stages"]):
            k = s["recall"][0]["id"]
            self._q.act(qid, "recall_attempt", stage=i, recall=k, text="try")
            self._q.act(qid, "recall_grade", stage=i, recall=k, grade="got" if i == 0 else "missed")
        v = {c["id"]: c for c in self._a.load_view(aid)["concepts"]}
        self.assertEqual(v["rotations"]["strength"], 100)
        self.assertEqual(v["transforms"]["strength"], 0)
        self.assertFalse(v["transforms"]["weak"])                        # one grade isn't a pattern
        self.assertIn("strength 0%", self._a.concept_lines(self._a.load_arc(aid)))

    def _practice_ready(self):
        a = self._big()
        aid = a["id"]
        _, picked = self._a.start_next(aid)
        self._finish(aid, picked)
        return aid

    PROBLEMS = {"problems": [
        {"concepts": ["rotations"], "q": "Rotate (1,0) by 90°.", "solution": "(0,1)",
         "points": ["uses R(90)"], "hints": ["Which matrix?", "Columns are images of axes."]},
        {"concepts": ["transforms", "rotations"], "q": "Compose two poses.", "solution": "T1·T2"},
        {"concepts": ["ghost"], "q": "Dropped: no real target", "solution": "x"},
        {"concepts": ["stray"], "q": "Dropped: no solution"},
    ]}

    def test_practice_becomes_due_the_day_after_and_is_interleaved(self):
        import datetime as dt
        aid = self._practice_ready()
        with self.assertRaises(self._q.QuestStoreError):
            self._a.start_practice(aid)                                  # done today → due tomorrow
        _, picked = self._a.start_practice(aid, ahead=True)
        self.assertEqual({c["id"] for c in picked}, {"rotations", "transforms"})
        self._a.clear_job(aid)
        tomorrow = dt.date.today() + dt.timedelta(days=1)
        with mock.patch.object(self._q, "_today", return_value=tomorrow):
            self.assertEqual(self._a.load_view(aid)["practice_due"], 2)
            _, picked = self._a.start_practice(aid)
            self.assertEqual(len(picked), 2)

    def test_practice_run_hides_solutions_and_moves_the_schedule(self):
        import datetime as dt
        aid = self._practice_ready()
        _, picked = self._a.start_practice(aid, ahead=True)
        a = self._a.apply_practice(aid, self.PROBLEMS, [c["id"] for c in picked])
        self.assertIsNone(a["job"])
        run = self._a.load_view(aid)["practice_runs"][-1]
        self.assertEqual(len(run["problems"]), 2)                        # ghost / no-solution dropped
        x0, x1 = run["problems"]
        self.assertEqual((x0["solution"], x0["points"], x0["hints"], x0["hints_left"]), ("", [], [], 2))
        with self.assertRaises(self._q.QuestStoreError):
            self._a.start_practice(aid, ahead=True)                      # one open run at a time
        out = self._a.act(aid, "practice_hint", run=run["id"], problem=x0["id"])
        self.assertEqual(out["arc"]["practice_runs"][-1]["problems"][0]["hints"], ["Which matrix?"])
        out = self._a.act(aid, "practice_answer", run=run["id"], problem=x0["id"], text="(0,1)",
                          thinking="columns rotate", confidence=80)
        self.assertEqual(out["award"]["xp"], self._a.XP_PRACTICE)
        self.assertTrue(out["needs_grade"])
        a = self._a.apply_grade(aid, run["id"], x0["id"], {"grade": "got", "feedback": "Right."})
        rot = next(c for c in a["concepts"] if c["id"] == "rotations")
        self.assertEqual(rot["practice"]["step"], 1)
        self.assertEqual(rot["practice"]["due"], (dt.date.today() + dt.timedelta(days=1)).isoformat())
        # The user's correction replaces the agent's grade rather than stacking.
        self._a.act(aid, "practice_grade", run=run["id"], problem=x0["id"], grade="partly")
        rot = next(c for c in self._a.load_arc(aid)["concepts"] if c["id"] == "rotations")
        self.assertEqual((rot["practice"]["step"], len(rot["practice"]["history"])), (0, 1))
        shown = self._a.load_view(aid)["practice_runs"][-1]["problems"][0]
        self.assertEqual(shown["solution"], "(0,1)")                     # graded → visible
        out = self._a.act(aid, "practice_answer", run=run["id"], problem=x1["id"], blank=True)
        self.assertNotIn("award", out)                                   # stuck pays nothing
        self.assertFalse(out["needs_grade"])
        a = self._a.load_view(aid)
        self.assertEqual(a["practice_runs"][-1]["status"], "done")
        self.assertEqual(a["xp"], self._a.XP_PRACTICE)

    def test_practice_sources_must_come_from_research_and_wait_for_the_grade(self):
        aid = self._practice_ready()
        _, picked = self._a.start_practice(aid, ahead=True)
        data = {"problems": [{"concepts": ["rotations"], "q": "Rotate (0,1).", "solution": "(-1,0)",
                              "sources": [{"title": "MIT 18.06 PS3", "url": "https://ocw.mit.edu/18-06/ps3/"},
                                          {"title": "Dupe", "url": "http://www.ocw.mit.edu/18-06/ps3"},
                                          {"title": "Invented", "url": "https://made.up/course"},
                                          {"title": "Not a URL", "url": "ocw.mit.edu"}]}]}
        seen = self._a.seen_urls(['{"query": "rotation matrix problem set"}',
                                  "1. MIT 18.06\n   https://ocw.mit.edu/18-06/ps3\n   snippet"])
        self._a.apply_practice(aid, data, [c["id"] for c in picked], seen=seen)
        raw = self._a.load_arc(aid)["practice_runs"][-1]["problems"][0]
        self.assertEqual(raw["sources"], [{"url": "https://ocw.mit.edu/18-06/ps3/", "title": "MIT 18.06 PS3"}])
        run = self._a.load_view(aid)["practice_runs"][-1]
        self.assertEqual(run["problems"][0]["sources"], [])               # could give the answer away
        x = run["problems"][0]
        self._a.act(aid, "practice_answer", run=run["id"], problem=x["id"], text="(-1,0)")
        self._a.apply_grade(aid, run["id"], x["id"], {"grade": "got", "feedback": "Right."})
        shown = self._a.load_view(aid)["practice_runs"][-1]["problems"][0]
        self.assertEqual(shown["sources"][0]["title"], "MIT 18.06 PS3")
        # No research → no sources, whatever the model claims.
        aid2 = self._practice_ready()
        _, picked = self._a.start_practice(aid2, ahead=True)
        self._a.apply_practice(aid2, data, [c["id"] for c in picked])
        self.assertEqual(self._a.load_arc(aid2)["practice_runs"][-1]["problems"][0]["sources"], [])

    def test_practice_worker_researches_with_web_tools_only(self):
        aid = self._practice_ready()
        _, picked = self._a.start_practice(aid, ahead=True)
        reply = json.dumps({"problems": [{"concepts": ["rotations"], "q": "Rotate (0,1).", "solution": "(-1,0)",
                                          "sources": [{"title": "PS3", "url": "https://ocw.mit.edu/ps3"}]}]})
        steps = [
            {"text": "", "tool_calls": [{"id": "t1", "name": "fetch_url", "input": {"url": "https://ocw.mit.edu/ps3"}},
                                        {"id": "t2", "name": "write_note", "input": {"path": "x.md"}}]},
            {"text": reply, "tool_calls": []},
        ]
        fetch = mock.Mock(return_value="Source: https://ocw.mit.edu/ps3\n\nProblem 1 ...")
        write = mock.Mock()
        with mock.patch.object(dashboard_app.router, "chat_tools", side_effect=steps) as ct, \
             mock.patch.object(dashboard_app.router, "chat") as chat, \
             mock.patch.dict(dashboard_app.agent.TOOL_FNS, {"fetch_url": fetch, "write_note": write}):
            dashboard_app._arc_practice_worker(aid, picked, "smart", None)
        self.assertEqual([t["name"] for t in ct.call_args.args[1]], ["web_search", "fetch_url"])
        fetch.assert_called_once_with(url="https://ocw.mit.edu/ps3")
        write.assert_not_called()                                         # not a research tool
        chat.assert_not_called()                                          # the research reply was the JSON
        a = self._a.load_arc(aid)
        self.assertIsNone(a["job"])
        self.assertEqual(a["practice_runs"][-1]["problems"][0]["sources"][0]["url"], "https://ocw.mit.edu/ps3")

    def test_problem_set_covers_open_concepts_at_its_complexity(self):
        a = self._big()
        aid = a["id"]
        # Nothing done yet: scheduled practice refuses, a problem set doesn't.
        with self.assertRaises(self._q.QuestStoreError):
            self._a.start_practice(aid, ahead=True)
        _, picked, pset = self._a.start_problem_set(aid, "warmup", "make")
        self.assertEqual(pset, {"complexity": "warmup", "source": "make"})
        self.assertTrue(picked)
        self.assertEqual(self._a.load_arc(aid)["job"]["set"], pset)
        cid = picked[0]["id"]
        data = {"problems": [{"concepts": [cid], "level": "create", "type": "run",
                              "q": f"Run {i}", "solution": "out"} for i in range(9)]}
        self._a.apply_practice(aid, data, [c["id"] for c in picked], pset=pset)
        run = self._a.load_view(aid)["practice_runs"][-1]
        self.assertEqual(run["set"], pset)
        self.assertEqual(len(run["problems"]), self._a.SET_MAX)
        self.assertEqual({x["level"] for x in run["problems"]}, {"apply"})   # warmup's only level
        self.assertEqual(run["problems"][0]["type"], "run")
        # One open run at a time, set or not.
        with self.assertRaises(self._q.QuestStoreError):
            self._a.start_problem_set(aid, "standard", "make")

    def test_found_problem_set_keeps_only_problems_with_found_sources(self):
        aid = self._big()["id"]
        _, picked, pset = self._a.start_problem_set(aid, "challenge", "find")
        cid = picked[0]["id"]
        seen = self._a.seen_urls(["https://ocw.mit.edu/ps1"])
        data = {"problems": [
            {"concepts": [cid], "q": "Build it", "solution": "s", "level": "create",
             "sources": [{"title": "PS1", "url": "https://ocw.mit.edu/ps1"}]},
            {"concepts": [cid], "q": "Made up", "solution": "s",
             "sources": [{"title": "Fake", "url": "https://made.up/x"}]}]}
        self._a.apply_practice(aid, data, [cid], seen=seen, pset=pset)
        run = self._a.load_arc(aid)["practice_runs"][-1]
        self.assertEqual([x["q"] for x in run["problems"]], ["Build it"])
        # Nothing found at all → a clear error, no empty run.
        self._a.act(aid, "practice_answer", run=run["id"], problem=run["problems"][0]["id"], blank=True)
        _, picked, pset = self._a.start_problem_set(aid, "standard", "find")
        with self.assertRaises(self._q.QuestStoreError):
            self._a.apply_practice(aid, {"problems": [{"concepts": [cid], "q": "x", "solution": "y"}]},
                                   [cid], pset=pset)

    def test_find_problem_set_needs_a_research_tier(self):
        aid = self._big()["id"]
        _, picked, pset = self._a.start_problem_set(aid, "standard", "find")
        with mock.patch.object(dashboard_app, "_arc_research", return_value=None):
            dashboard_app._arc_set_worker(aid, picked, pset, "claude", None)
        self.assertIn("search the web", self._a.load_arc(aid)["job"]["error"])

    def test_practice_worker_researches_on_the_claude_tier(self):
        aid = self._practice_ready()
        _, picked = self._a.start_practice(aid, ahead=True)
        reply = json.dumps({"problems": [{"concepts": ["rotations"], "q": "Rotate (0,1).", "solution": "(-1,0)",
                                          "sources": [{"title": "PS3", "url": "https://ocw.mit.edu/ps3"},
                                                      {"title": "Never opened", "url": "https://web.stanford.edu/x"}]}]})
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "w1", "name": "WebFetch", "input": {"url": "https://ocw.mit.edu/ps3"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "w1", "content": "Problem 1 ..."}]}},
            {"type": "result", "result": reply},
        ]
        with mock.patch.object(dashboard_app.router, "claude_code_chat_stream",
                               return_value=iter(events)) as stream, \
             mock.patch.object(dashboard_app.router, "chat") as chat:
            dashboard_app._arc_practice_worker(aid, picked, "claude", None)
        self.assertTrue(stream.call_args.kwargs["research"])
        chat.assert_not_called()
        x = self._a.load_arc(aid)["practice_runs"][-1]["problems"][0]
        self.assertEqual([s["url"] for s in x["sources"]], ["https://ocw.mit.edu/ps3"])

    def test_practice_worker_falls_back_when_tools_fail(self):
        aid = self._practice_ready()
        _, picked = self._a.start_practice(aid, ahead=True)
        reply = json.dumps({"problems": [{"concepts": ["rotations"], "q": "Rotate (0,1).", "solution": "(-1,0)",
                                          "sources": [{"title": "PS3", "url": "https://ocw.mit.edu/ps3"}]}]})
        with mock.patch.object(dashboard_app.router, "chat_tools",
                               side_effect=dashboard_app.router.RouterError("no tool calls", 502)), \
             mock.patch.object(dashboard_app.router, "chat", return_value={"reply": reply}) as chat:
            dashboard_app._arc_practice_worker(aid, picked, "fast", None)
        chat.assert_called_once()
        x = self._a.load_arc(aid)["practice_runs"][-1]["problems"][0]
        self.assertEqual(x["sources"], [])                                # unresearched claim dropped

    def test_practice_gap_extends_past_the_review_ladder(self):
        import datetime as dt
        today = dt.date(2026, 11, 2)
        self.assertEqual([self._a.practice_gap(s, "", today) for s in range(6)], [1, 3, 7, 14, 28, 56])
        self.assertEqual(self._a.practice_gap(7, "", today), 60)
        self.assertEqual(self._a.practice_gap(5, "2026-12-02", today), 4)   # capped by the arc's date

    def test_practice_ladder_climbs_on_got_and_drops_after_a_miss(self):
        L = self._a._ladder
        self.assertEqual(L([]), 0)
        self.assertEqual(L([{"grade": "got"}]), 1)                       # old entries count as apply
        self.assertEqual(L([{"grade": "got", "level": "analyze"}, {"grade": "got", "level": "evaluate"}]), 3)
        self.assertEqual(L([{"grade": "got", "level": "create"}]), 3)    # capped at the top
        self.assertEqual(L([{"grade": "got", "level": "evaluate"}, {"grade": "missed", "level": "create"}]), 2)
        self.assertEqual(L([{"grade": "partly", "level": "analyze"}]), 1)
        aid = self._practice_ready()
        _, picked = self._a.start_practice(aid, ahead=True)
        brief = self._a.practice_brief(self._a.load_arc(aid), picked)
        self.assertIn("write it at level: apply", brief)
        self.assertIn("could be confused with", brief)                   # transforms ↔ rotations' neighbours
        a = self._a.apply_practice(aid, {"problems": [
            {"concepts": ["rotations"], "q": "Rotate (1,0).", "solution": "(0,1)"},      # no level → the rung
            {"concepts": ["transforms"], "level": "Evaluate", "type": "critique",
             "q": "Find the error.", "solution": "order of product"},
            {"concepts": ["transforms"], "level": "evaluate", "type": "pose", "q": "Bad type.", "solution": "x"}]},
            [c["id"] for c in picked])
        x0, x1, x2 = a["practice_runs"][-1]["problems"]
        self.assertEqual((x0["level"], x0["type"]), ("apply", ""))
        self.assertEqual((x1["level"], x1["type"]), ("evaluate", "critique"))
        self.assertEqual(x2["type"], "")                                 # pose isn't an evaluate type
        rid = a["practice_runs"][-1]["id"]
        self._a.act(aid, "practice_answer", run=rid, problem=x0["id"], text="(0,1)")
        self._a.apply_grade(aid, rid, x0["id"], {"grade": "got"})
        v = {c["id"]: c for c in self._a.load_view(aid)["concepts"]}
        self.assertEqual((v["rotations"]["level"], v["rotations"]["reached"]), ("analyze", "apply"))
        self.assertEqual(self._a.load_view(aid)["practice_runs"][-1]["problems"][1]["level"], "evaluate")
        self._a.act(aid, "practice_answer", run=rid, problem=x1["id"], text="looks fine")
        self._a.apply_grade(aid, rid, x1["id"], {"grade": "missed"})
        v = {c["id"]: c for c in self._a.load_view(aid)["concepts"]}
        self.assertEqual(v["transforms"]["level"], "analyze")            # missed evaluate → one below

    CAP_PLAN = {"sections": [{"id": "s1", "title": "One"}], "concepts": [
        {"id": "a", "title": "A"}, {"id": "b", "title": "B", "premises": ["a"], "rubric": ["ignored on learn"],
                                     "capstone": True},
        {"id": "p1", "kind": "do", "title": "P1", "premises": ["b"], "capstone": True,
         "rubric": ["- tests pass", "error < 1e-6", "tests pass", "", "plot shows it", "five", "six"]},
        {"id": "p2", "kind": "do", "title": "P2", "premises": ["p1"], "capstone": True},
    ]}

    def test_plan_keeps_one_capstone_per_section_and_rubrics_on_projects(self):
        a = self._probed()
        by = {c["id"]: c for c in self._a.apply_plan(a["id"], self.CAP_PLAN)["concepts"]}
        self.assertEqual((by["b"]["capstone"], by["b"]["rubric"]), (False, []))
        self.assertTrue(by["p1"]["capstone"])
        self.assertFalse(by["p2"]["capstone"])                           # one per section
        self.assertEqual(by["p1"]["rubric"], ["tests pass", "error < 1e-6", "plot shows it", "five", "six"])
        out = self._a.act(a["id"], "edit", concept="p2", capstone=True, rubric="works\nis fast")
        by = {c["id"]: c for c in out["arc"]["concepts"]}
        self.assertEqual((by["p1"]["capstone"], by["p2"]["capstone"], by["p2"]["rubric"]),
                         (False, True, ["works", "is fast"]))
        self.assertIn("capstone", self._a.concept_lines(self._a.load_arc(a["id"])))

    def _project_done(self):
        """An accepted arc whose project (fk-project) has a completed quest."""
        a = self._big()
        aid = a["id"]
        self._a.act(aid, "edit", concept="fk-project", rubric=["reach plot drawn", "FK matches by-hand case"],
                    capstone=True)
        _, picked = self._a.start_next(aid)
        self._finish(aid, picked)                                        # rotations + transforms
        _, picked = self._a.start_next(aid)
        self.assertEqual([c["id"] for c in picked], ["fk-project"])
        brief = self._a.quest_brief(self._a.load_arc(aid), picked)
        self.assertIn("CAPSTONE", brief)
        self.assertIn("FK matches by-hand case", brief)
        self._a.clear_job(aid)
        self._finish(aid, picked, [{"quest": "Plot it", "kind": "do", "concept": "fk-project",
                                    "checkpoints": ["plot"]}])
        return aid

    def test_project_review_counts_toward_strength_once_marked(self):
        aid = self._big()["id"]
        with self.assertRaises(self._q.QuestStoreError):
            self._a.act(aid, "project_submit", concept="fk-project", evidence="I built it all.", marks=["met"])
        aid = self._project_done()
        with self.assertRaises(self._q.QuestStoreError):                 # every criterion needs a mark
            self._a.act(aid, "project_submit", concept="fk-project", evidence="Plot of reach.", marks=["met"])
        with self.assertRaises(self._q.QuestStoreError):
            self._a.act(aid, "project_submit", concept="rotations", evidence="not a project", marks=[])
        out = self._a.act(aid, "project_submit", concept="fk-project", evidence="Plotted the reach annulus.",
                          marks=["met", "partly"], reflection="Would vectorize.")
        self.assertEqual(out["award"]["xp"], self._a.XP_PROJECT)
        c = next(x for x in out["arc"]["concepts"] if x["id"] == "fk-project")
        self.assertEqual((c["project"]["self_grade"], c["project"]["grade"], c["strength"]), ("partly", "", None))
        self.assertIn("learner says: partly", self._a.project_brief(self._a.load_arc(aid), c))
        with self.assertRaises(self._q.QuestStoreError):
            self._a.apply_project(aid, "fk-project", {"feedback": "no rows"})
        a = self._a.apply_project(aid, "fk-project", {"criteria": [{"mark": "met", "note": "plot named"},
                                                                    {"mark": "bogus"}], "feedback": "Add a test."})
        c = next(x for x in self._a.view(a)["concepts"] if x["id"] == "fk-project")
        self.assertEqual([r["mark"] for r in c["project"]["criteria"]], ["met", "not"])
        self.assertEqual((c["project"]["grade"], c["strength"]), ("partly", 50))   # derived from the marks
        self.assertEqual(c["reached"], "")
        self._a.act(aid, "project_grade", concept="fk-project", grade="got")
        c = next(x for x in self._a.load_view(aid)["concepts"] if x["id"] == "fk-project")
        self.assertEqual((c["strength"], c["reached"]), (100, "create"))
        out = self._a.act(aid, "project_submit", concept="fk-project", evidence="Revised: added a test.",
                          marks=["met", "met"])
        self.assertNotIn("award", out)                                   # a revision pays nothing more
        self.assertEqual(next(x for x in out["arc"]["concepts"] if x["id"] == "fk-project")["project"]["revision"], 2)

    def test_project_routes_review_and_retry(self):
        aid = self._project_done()
        verdict = {"criteria": [{"mark": "met", "note": "ok"}, {"mark": "met", "note": "ok"}], "feedback": "Solid."}
        with mock.patch.object(dashboard_app.router, "chat", return_value={"reply": json.dumps(verdict)}) as chat, \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            r = self.client.post(f"/api/arcs/{aid}/act", json={
                "action": "project_submit", "concept": "fk-project", "evidence": "Reach plot matches.",
                "marks": ["met", "partly"]})
            self.assertEqual(r.get_json()["arc"]["job"]["kind"], "review")
            again = self.client.post(f"/api/arcs/{aid}/act", json={
                "action": "project_submit", "concept": "fk-project", "evidence": "Reach plot matches.",
                "marks": ["met", "met"]})
            self.assertEqual(again.status_code, 409)                     # review in progress
            kw = fake_thread.call_args_list[0].kwargs
            kw["target"](*kw["args"])
        self.assertEqual(chat.call_args.kwargs["system"], dashboard_app.ARC_PROJECT_SYSTEM)
        self.assertIn("Reach plot matches.", chat.call_args.args[0][0]["content"])
        c = next(x for x in self.client.get(f"/api/arcs/{aid}").get_json()["concepts"] if x["id"] == "fk-project")
        self.assertEqual((c["project"]["grade"], c["project"]["graded_by"]), ("got", "agent"))
        self.assertIsNone(self._a.load_arc(aid)["job"])
        with mock.patch.object(dashboard_app.router, "chat", return_value={"reply": "nope"}):
            dashboard_app._arc_project_worker(aid, "fk-project", "smart", None)
        self.assertEqual(self._a.load_arc(aid)["job"]["kind"], "review")  # failure lands on the arc
        with mock.patch.object(dashboard_app.threading, "Thread"):
            r = self.client.post(f"/api/arcs/{aid}/act", json={"action": "project_regrade", "concept": "fk-project"})
        self.assertEqual(r.status_code, 200)
        r = self.client.post(f"/api/arcs/{aid}/act", json={"action": "project_regrade", "concept": "rotations"})
        self.assertEqual(r.status_code, 409)

    def test_practice_routes_write_grade_and_regrade(self):
        aid = self._practice_ready()
        with mock.patch.object(dashboard_app.router, "chat",
                               return_value={"reply": json.dumps(self.PROBLEMS)}) as chat, \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            # A tier with no research path, so the user's own default tier (say,
            # the Claude CLI) is never launched from a test.
            r = self.client.post(f"/api/arcs/{aid}/act", json={"action": "practice", "ahead": True,
                                                               "tier": "chatgpt"})
            self.assertEqual(r.get_json()["arc"]["job"]["kind"], "practice")
            kw = fake_thread.call_args.kwargs
            kw["target"](*kw["args"])
        self.assertIn("Concepts due for practice", chat.call_args.args[0][0]["content"])
        run = self.client.get(f"/api/arcs/{aid}").get_json()["practice_runs"][-1]
        x = run["problems"][0]
        with mock.patch.object(dashboard_app.router, "chat",
                               return_value={"reply": '{"grade": "partly", "feedback": "Sign error."}'}) as chat, \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            r = self.client.post(f"/api/arcs/{aid}/act", json={
                "action": "practice_answer", "run": run["id"], "problem": x["id"],
                "text": "(0,-1)", "thinking": "rotate clockwise?"})
            self.assertEqual(r.get_json()["arc"]["job"]["kind"], "grade")
            again = self.client.post(f"/api/arcs/{aid}/act", json={
                "action": "practice_answer", "run": run["id"], "problem": run["problems"][1]["id"], "text": "x"})
            self.assertEqual(again.status_code, 409)                     # grading in progress
            kw = fake_thread.call_args_list[0].kwargs
            kw["target"](*kw["args"])
        prompt = chat.call_args.args[0][0]["content"]
        self.assertIn("rotate clockwise?", prompt)
        self.assertIn("Reference solution", prompt)
        shown = self.client.get(f"/api/arcs/{aid}").get_json()["practice_runs"][-1]["problems"][0]
        self.assertEqual((shown["grade"], shown["feedback"], shown["graded_by"]), ("partly", "Sign error.", "agent"))
        # A failed grade leaves an error the page can retry from.
        with mock.patch.object(dashboard_app.router, "chat", return_value={"reply": "nope"}):
            dashboard_app._arc_grade_worker(aid, run["id"], x["id"], "smart", None)
        self.assertEqual(self._a.load_arc(aid)["job"]["kind"], "grade")
        with mock.patch.object(dashboard_app.threading, "Thread"):
            r = self.client.post(f"/api/arcs/{aid}/act", json={"action": "regrade", "run": run["id"], "problem": x["id"]})
        self.assertEqual(r.status_code, 200)
        totals = self.client.get("/api/quests").get_json()["totals"]
        self.assertEqual(totals["xp"], self._a.XP_PRACTICE)              # arc XP counts on the HUD

    def test_deepen_and_section_plan_routes(self):
        a = self._probed()
        aid = a["id"]
        self.assertEqual(self.client.post(f"/api/arcs/{aid}/act", json={"action": "deepen"}).status_code, 409)
        self._a.act(aid, "answer", probe=a["probe"][0]["id"], choice=1, thinking="guessing")
        with mock.patch.object(dashboard_app.router, "chat",
                               return_value={"reply": json.dumps({"items": self.PROBE["items"][:2]})}) as chat, \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            self.client.post(f"/api/arcs/{aid}/act", json={"action": "deepen"})
            kw = fake_thread.call_args.kwargs
            kw["target"](*kw["args"])
        self.assertIn("guessing", chat.call_args.args[0][0]["content"])
        self.assertEqual(len(self._a.load_arc(aid)["probe"]), 5)
        self._a.apply_plan(aid, self.BIG_PLAN)
        self._a.act(aid, "accept")
        self.assertEqual(self.client.post(f"/api/arcs/{aid}/act",
                                          json={"action": "plan", "section": "zzz"}).status_code, 404)
        detail = {"concepts": [{"id": "mdp", "title": "MDPs"}, {"id": "bellman", "title": "Bellman", "premises": ["mdp"]}]}
        with mock.patch.object(dashboard_app.router, "chat", return_value={"reply": json.dumps(detail)}) as chat, \
             mock.patch.object(dashboard_app.threading, "Thread") as fake_thread:
            self.client.post(f"/api/arcs/{aid}/act", json={"action": "plan", "section": "rl"})
            kw = fake_thread.call_args.kwargs
            kw["target"](*kw["args"])
        self.assertIn("Plan this section in detail: rl", chat.call_args.args[0][0]["content"])
        self.assertIs(chat.call_args.kwargs["system"], dashboard_app.ARC_SECTION_SYSTEM)
        ids = {c["id"] for c in self._a.load_arc(aid)["concepts"]}
        self.assertTrue({"bellman", "rotations"} <= ids and "ppo" not in ids)

    def test_linked_vault_notes_ground_prompts_and_pin_to_quests(self):
        import tempfile
        with tempfile.TemporaryDirectory() as vault:
            note = Path(vault) / "projects" / "robots" / "report.md"
            note.parent.mkdir(parents=True)
            note.write_text("# Report\nVLAs use an action expert.", encoding="utf-8")
            with mock.patch.object(dashboard_app, "VAULT_ROOT", Path(vault)):
                a = self._a.create_arc("Learn robots. Background: [[projects/robots/report]] and [[report|alias]] "
                                       "and [[missing-note]]")
                self.assertEqual(dashboard_app._arc_linked_notes(a), ["projects/robots/report.md"])
                with mock.patch.object(dashboard_app.router, "chat",
                                       return_value={"reply": json.dumps(self.PROBE)}) as chat:
                    dashboard_app._arc_probe_worker(a["id"], "smart", None)
                self.assertIn("VLAs use an action expert", chat.call_args.args[0][0]["content"])
                self._a.apply_plan(a["id"], self.PLAN)
                self._a.act(a["id"], "accept")
                a2, picked = self._a.start_next(a["id"])
                with mock.patch.object(dashboard_app, "quest_forge_start"):
                    dashboard_app._arc_quest_worker(a["id"], a2, picked, "smart", None)
                qid = self._a.load_view(a["id"])["current_quest"]
                res = self._q.load_quest(qid)["resources"]
                self.assertEqual([(r["kind"], r["path"]) for r in res], [("vault", "projects/robots/report.md")])

    def test_explain_needs_the_prediction_and_the_guide_sees_the_arc(self):
        a = self._planned()
        self._a.act(a["id"], "accept")
        a, picked = self._a.start_next(a["id"])
        q = self._q.create_quest("brief", arc=a["id"], concepts=[c["id"] for c in picked])
        self._q.apply_plan(q["id"], {"stages": [
            {"quest": "Dot products", "kind": "learn", "concept": "dot-sim", "predict": "Guess?",
             "checkpoints": ["a"], "recall": [{"q": "q", "a": "a"}]}]})
        self._a.link_quest(a["id"], q["id"], [c["id"] for c in picked])
        r = self.client.post(f"/api/quests/{q['id']}/chat", json={"message": "teach me", "mode": "explain"})
        self.assertEqual(r.status_code, 409)
        self._q.act(q["id"], "start", stage=0, text="bigger when aligned")
        system = dashboard_app._quest_chat_system(self._q.load_quest(q["id"]), "explain")
        self.assertIn("EXPLAIN MODE", system)
        self.assertIn("Active stage teaches concept dot-sim: Dot product as similarity", system)
        self.assertIn("It builds on: Matrix multiply (known)", system)
        self.assertIn("bigger when aligned", system)
        with mock.patch.object(dashboard_app.threading, "Thread"):
            r = self.client.post(f"/api/quests/{q['id']}/chat", json={"message": "teach me", "mode": "explain"})
        self.assertEqual(r.status_code, 200)

    def test_arc_files_move_the_live_sync_fingerprint(self):
        before = self._q.revision()
        self._a.create_arc("x")
        self.assertNotEqual(before, self._q.revision())
        self.assertEqual(self._q.list_quests()["quests"], [])     # arcs aren't quests


class TexJsonTests(unittest.TestCase):
    """Quest/arc workers write LaTeX inside JSON; unescaped backslashes must
    neither fail the parse nor decode to control characters."""

    def parse(self, raw):
        return dashboard_app._quest_json(raw)

    def test_unescaped_tex_survives(self):
        raw = r'{"q": "Find $\frac{d}{dx}\theta$ with $\beta_1$, $\alpha \to \infty$, $\right)$, $\nabla f$, $\{x\}$"}'
        self.assertEqual(self.parse(raw)["q"],
                         r"Find $\frac{d}{dx}\theta$ with $\beta_1$, $\alpha \to \infty$, $\right)$, $\nabla f$, $\{x\}$")

    def test_matrix_rows_and_correct_escapes(self):
        unescaped = r'{"q": "$\begin{pmatrix}1 & 2 \\ 3 & 4\end{pmatrix}$"}'
        escaped = r'{"q": "$\\begin{pmatrix}1 & 2 \\\\ 3 & 4\\end{pmatrix}$"}'
        want = r"$\begin{pmatrix}1 & 2 \\ 3 & 4\end{pmatrix}$"
        self.assertEqual(self.parse(escaped)["q"], want)          # correct JSON untouched
        # Unescaped, "\\ " is a valid JSON escape for one backslash, so the row
        # break arrives as a single "\" (texToHtml in index.html restores it
        # inside \begin…\end); \begin and \end themselves survive the parse.
        self.assertEqual(self.parse(unescaped)["q"], r"$\begin{pmatrix}1 & 2 \ 3 & 4\end{pmatrix}$")

    def test_real_json_escapes_kept(self):
        got = self.parse('{"a": "line one\\nThen \\"quoted\\" \\u00e9 \\ttab", "b": "C:\\\\path"}')
        self.assertEqual(got["a"], 'line one\nThen "quoted" \u00e9 \ttab')
        self.assertEqual(got["b"], "C:\\path")

    def test_guide_fence_uses_same_repair(self):
        name = "quest"
        reply = f"Try this.\n```{name}\n" + r'{"add_recall": [{"q": "What is $\lambda$ if $Av = \lambda v$?"}]}' + "\n```"
        _, data = dashboard_app._quest_split_fence(reply, name)
        self.assertEqual(data["add_recall"][0]["q"], r"What is $\lambda$ if $Av = \lambda v$?")

    def test_workers_are_told_to_use_latex(self):
        for system in (dashboard_app.QUEST_FORGE_SYSTEM, dashboard_app.QUEST_GUIDE_SYSTEM,
                       dashboard_app.ARC_PROBE_SYSTEM, dashboard_app.ARC_PRACTICE_SYSTEM,
                       dashboard_app.ARC_GRADE_SYSTEM):
            self.assertIn("Math notation", system)


if __name__ == "__main__":
    unittest.main(verbosity=2)
