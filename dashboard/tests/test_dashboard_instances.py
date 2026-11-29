"""Discovery records must survive dashboard port changes without mixing vaults."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("REGALIA_UPDATE_CHECK", "0")
import dashboard_instances as instances
import app


class DashboardDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        patch = mock.patch.dict(os.environ, {"REGALIA_INSTANCE_DIR": str(self.root / "instances")})
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.multiple(instances, _published=None, _url="")
        patch.start()
        self.addCleanup(patch.stop)

    def test_publish_replace_and_cleanup(self):
        self.assertTrue(instances.publish("http://127.0.0.1:43210/", self.root))
        target = instances.registry_dir() / f"{instances.INSTANCE_ID}.json"
        first = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(first["url"], "http://127.0.0.1:43210")
        self.assertEqual(first["vault_root"], str(self.root.resolve()))
        self.assertEqual(first["pid"], os.getpid())
        self.assertTrue(instances.publish("http://127.0.0.1:43211", self.root))
        second = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(first["dashboard_id"], second["dashboard_id"])
        self.assertNotEqual(first["url"], second["url"])
        self.assertEqual(list(target.parent.iterdir()), [target])
        instances.unpublish()
        instances.unpublish()
        self.assertFalse(target.exists())

    def test_vault_identity_is_independent_of_process_and_address(self):
        first = instances.identity(self.root)
        with mock.patch.object(instances, "INSTANCE_ID", "b" * 32):
            second = instances.identity(self.root, "http://localhost:1234")
        self.assertEqual(first["dashboard_id"], second["dashboard_id"])
        self.assertNotEqual(first["instance_id"], second["instance_id"])
        self.assertNotEqual(first["dashboard_id"], instances.identity(self.root / "other")["dashboard_id"])

    def test_read_only_registry_does_not_stop_dashboard_startup(self):
        with mock.patch.object(Path, "mkdir", side_effect=PermissionError("read only")):
            with self.assertLogs(instances.__name__, level="WARNING"):
                self.assertFalse(instances.publish("http://127.0.0.1:1234", self.root))
        self.assertEqual(instances.identity(self.root)["url"], "http://127.0.0.1:1234")

    def test_endpoint_is_uncached_and_has_no_settings_or_credentials(self):
        with mock.patch.object(app, "VAULT_ROOT", self.root):
            response = app.app.test_client().get("/api/editor/instance", base_url="http://localhost:43210")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json["url"], "http://localhost:43210")
        self.assertEqual(set(response.json), {"app", "protocol", "instance_id", "dashboard_id", "url", "vault_root", "pid"})


if __name__ == "__main__":
    unittest.main()
