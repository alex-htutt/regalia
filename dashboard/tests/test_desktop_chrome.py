"""Desktop caption actions never expose arbitrary native-window operations."""
import unittest
from unittest import mock
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop


class DesktopChromeTests(unittest.TestCase):
    def setUp(self):
        self.window = mock.Mock()
        for name, value in (("_frame_window", [self.window]), ("_frame_state", {"maximized": False})):
            patch = mock.patch.object(desktop, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.api = desktop._Api()

    def test_minimize_maximize_restore_and_close(self):
        with mock.patch.object(desktop, "_prepare_maximize") as prepare:
            self.assertTrue(self.api.window_action("toggle_maximize")["maximized"])
            self.window.maximize.assert_called_once()
            prepare.assert_called_once_with(self.window)
            self.assertFalse(self.api.window_action("toggle_maximize")["maximized"])
            self.window.restore.assert_called_once()
        self.api.window_action("minimize")
        self.window.minimize.assert_called_once()
        self.api.window_action("close")
        self.window.destroy.assert_called_once()

    def test_only_supported_caption_and_resize_actions_are_exposed(self):
        with self.assertRaises(ValueError):
            self.api.window_action("run")
        with self.assertRaises(ValueError):
            self.api.begin_window_resize("arbitrary")
        with mock.patch.object(desktop, "_begin_native_window_action") as begin:
            self.api.begin_window_drag()
            self.api.begin_window_resize("se")
            self.assertEqual(begin.call_args_list, [mock.call(self.window, 2), mock.call(self.window, 17)])
            desktop._frame_state["maximized"] = True
            self.api.begin_window_resize("w")
            self.assertEqual(begin.call_count, 2)

    def test_splash_and_asset_have_the_same_theme_contract(self):
        html = desktop._splash_html()
        self.assertIn("--bg:", html)
        self.assertIn("--elevated:", html)
        script = desktop._desktop_chrome_js()
        self.assertIn("regalia-window-bar", script)
        self.assertIn("pywebviewready", script)
        self.assertIn("begin_window_drag", script)
        self.assertNotIn("frameless", html)
