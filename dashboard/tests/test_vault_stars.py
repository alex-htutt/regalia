"""Folder shortcuts stay per-vault, persistent, and confined to Browse."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("REGALIA_UPDATE_CHECK", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import config


class VaultStarsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name)
        self.root = self.scratch / "vault"
        (self.root / "projects/parser/src").mkdir(parents=True)
        (self.root / "projects/note.md").write_text("note", encoding="utf-8")
        for target, name, value in [(app, "VAULT_ROOT", self.root),
                                    (config, "CONFIG_PATH", self.scratch / "settings.json")]:
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.client = app.app.test_client()

    def star(self, path="projects/parser", starred=True):
        return self.client.post("/api/vault-stars", json={"path": path, "starred": starred})

    def test_star_persists_deduplicates_and_unstars(self):
        self.assertEqual(self.client.get("/api/vault-stars").get_json()["folders"], [])
        self.assertEqual(self.star().status_code, 200)
        self.assertEqual(self.star().status_code, 200)
        expected = [{"id": "folder:projects/parser", "name": "parser", "path": "projects/parser", "available": True}]
        self.assertEqual(self.client.get("/api/vault-stars").get_json()["folders"], expected)
        self.assertEqual(config.load()["vault_starred_folders"][app._vault_star_namespace()], ["projects/parser"])
        self.assertEqual(self.star(starred=False).get_json()["folders"], [])

    def test_shortcuts_are_separate_for_each_vault(self):
        self.star()
        other = self.scratch / "other-vault"
        other.mkdir()
        with mock.patch.object(app, "VAULT_ROOT", other):
            self.assertEqual(self.client.get("/api/vault-stars").get_json()["folders"], [])
        self.assertEqual(len(self.client.get("/api/vault-stars").get_json()["folders"]), 1)

    def test_paths_and_folder_visibility_are_validated(self):
        (self.root / ".private").mkdir()
        (self.root / "dist").mkdir()
        for path in ("../outside", "/etc", "C:/Windows", "projects//parser", "projects/./parser",
                     "projects\\parser", "projects/note.md", ".private", "dist", "missing"):
            with self.subTest(path=path):
                self.assertEqual(self.star(path).status_code, 400)
        self.assertEqual(self.client.post("/api/vault-stars", json={"path": "projects", "starred": "yes"}).status_code, 400)

    def test_removed_folder_stays_removable_and_cannot_be_opened(self):
        self.star("projects/parser/src")
        (self.root / "projects/parser/src").rmdir()
        self.assertEqual(self.client.get("/api/vault-stars").get_json()["folders"][0]["available"], False)
        self.assertEqual(self.star("projects/parser/src", False).get_json()["folders"], [])

    def test_link_outside_vault_cannot_be_starred(self):
        outside = self.scratch / "outside"
        outside.mkdir()
        try:
            (self.root / "escape").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink privilege unavailable")
        self.assertEqual(self.star("escape").status_code, 400)

    def test_store_limits_and_path_validation(self):
        key = app._vault_star_namespace()
        with self.assertRaises(ValueError):
            config.update({"vault_starred_folders": {key: [f"folder-{n}" for n in range(101)]}})
        with self.assertRaises(ValueError):
            config.update({"vault_starred_folders": {key: ["../escape"]}})
        with self.assertRaises(ValueError):
            config.update({"vault_starred_folders": {"bad-key": ["projects"]}})

    def test_preference_revision_is_stat_only_and_changes_on_save(self):
        before = config.vault_stars_revision()
        self.star()
        self.assertNotEqual(config.vault_stars_revision(), before)
        with mock.patch.object(config, "load", side_effect=AssertionError("must not read settings")):
            self.assertNotEqual(config.vault_stars_revision(), "0")


if __name__ == "__main__":
    unittest.main()
