"""Voice agent + launch-shortcut tests (voice.py, autostart.py, their routes).

No model is loaded and no shortcut is written: the engines and the PowerShell
call are mocked, so this runs offline and leaves the desktop untouched.

    python -m unittest discover -s tests
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("REGALIA_UPDATE_CHECK", "0")
DASHBOARD_DIR = Path(__file__).resolve().parent.parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
import autostart  # noqa: E402
import config  # noqa: E402
import voice  # noqa: E402


class WakeSplitTests(unittest.TestCase):
    def test_wake_word_variants_are_recognized(self):
        for text, command in [
            ("Regalia, what's due this week?", "what's due this week?"),
            ("Hey Regalia what's on my calendar", "what's on my calendar"),
            ("OK so regalia. Open settings.", "Open settings."),
            ("Ragalia, open the inbox", "open the inbox"),       # Whisper misspelling
            ("Re galia show my to-dos", "show my to-dos"),       # split in two
        ]:
            with self.subTest(text=text):
                self.assertEqual(voice.wake_split(text), (True, command))

    def test_bare_wake_word_has_empty_command(self):
        self.assertEqual(voice.wake_split("Regalia."), (True, ""))

    def test_other_speech_is_ignored(self):
        for text in ["", "Thank you.", "We should really go to the gala later",
                     "I was telling my friend that Regalia is neat"]:
            with self.subTest(text=text):
                self.assertFalse(voice.wake_split(text)[0])


class TranscribeTests(unittest.TestCase):
    def test_empty_and_oversized_clips_are_rejected(self):
        with self.assertRaises(voice.VoiceError) as cm:
            voice.transcribe(b"")
        self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(voice.VoiceError) as cm:
            voice.transcribe(b"x" * (voice.MAX_AUDIO_BYTES + 1))
        self.assertEqual(cm.exception.status, 413)

    def test_no_engine_is_a_503_with_guidance(self):
        with mock.patch.object(voice, "_local_available", return_value=False), \
                mock.patch.object(voice, "_openai_key", return_value=""):
            self.assertFalse(voice.status()["ready"])
            with self.assertRaises(voice.VoiceError) as cm:
                voice.transcribe(b"RIFF....")
        self.assertEqual(cm.exception.status, 503)

    def test_local_engine_is_preferred(self):
        with mock.patch.object(voice, "_local_available", return_value=True), \
                mock.patch.object(voice, "_openai_key", return_value="sk-test"), \
                mock.patch.object(voice, "_transcribe_local", return_value="hi") as local, \
                mock.patch.object(voice, "_transcribe_openai") as remote:
            self.assertEqual(voice.transcribe(b"RIFF"), {"text": "hi", "engine": "local"})
        local.assert_called_once()
        remote.assert_not_called()


class VoiceRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = dashboard_app.app.test_client()

    def test_status_route(self):
        r = self.client.get("/api/voice/status")
        self.assertEqual(r.status_code, 200)
        self.assertIn("ready", r.get_json())

    def test_transcribe_route_reports_wake(self):
        with mock.patch.object(voice, "transcribe",
                               return_value={"text": "Regalia, open chat", "engine": "local"}):
            r = self.client.post("/api/voice/transcribe?wake=1", data=b"RIFF",
                                 content_type="audio/wav")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["wake"])
        self.assertEqual(d["command"], "open chat")

    def test_transcribe_route_maps_errors(self):
        r = self.client.post("/api/voice/transcribe", data=b"", content_type="audio/wav")
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.get_json())

    def test_voice_settings_are_booleans(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(config, "CONFIG_PATH", Path(tmp) / "c.json"):
            cfg = config.update({"voice_wake": 1, "voice_speak": 0, "whisper_model": " small.en "})
            self.assertIs(cfg["voice_wake"], True)
            self.assertIs(cfg["voice_speak"], False)
            self.assertEqual(cfg["whisper_model"], "small.en")

    def test_page_carries_the_voice_ui(self):
        body = self.client.get("/").get_data(as_text=True)
        for marker in ('id="voice-btn"', 'id="voice-panel"', "function voiceMicClick",
                       'id="stg-launch-login"', 'id="stg-launch-desktop"'):
            self.assertIn(marker, body)

    def test_page_carries_the_chat_voice_ui(self):
        body = self.client.get("/").get_data(as_text=True)
        for marker in ('id="chat-mic"', 'id="chat-voice-mode"', "function chatMicClick",
                       "function chatVoiceModeToggle", "const voiceCapture = {",
                       "function voiceStyleHint"):
            self.assertIn(marker, body)
        # The mic sits in the composer, between the attach button and the box.
        self.assertLess(body.index('id="chat-attach"'), body.index('id="chat-mic"'))
        self.assertLess(body.index('id="chat-mic"'), body.index('id="chat-text"'))

    def test_page_carries_the_voice_settings_controls(self):
        body = self.client.get("/").get_data(as_text=True)
        for marker in ('id="stg-voice-read"', 'id="stg-voice-length"', 'id="stg-voice-name"',
                       'id="stg-voice-rate"', 'id="stg-voice-pause"', 'id="stg-voice-instr"',
                       'id="stg-voice-tier"', 'id="stg-voice-model"', "function stgVoiceTest"):
            self.assertIn(marker, body)

    def test_chat_stream_accepts_the_spoken_style_hint(self):
        # Voice mode sends its short-reply hint as `system`; the worker must get it.
        with mock.patch.object(dashboard_app.threading, "Thread") as thread:
            r = self.client.post("/api/chat/stream", json={
                "messages": [{"role": "user", "content": "hi"}], "tier": "fast",
                "system": "spoken aloud"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(thread.call_args.kwargs["args"][2], "spoken aloud")


class VoiceTurnPersistenceTests(unittest.TestCase):
    def test_a_spoken_turn_keeps_its_via_tag(self):
        import chats
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(chats, "CHATS_DIR", Path(tmp)):
            cid = chats.create_chat()["id"]
            chats.save_chat({"id": cid, "messages": [
                {"role": "user", "content": "what's due this week", "via": "voice"},
                {"role": "assistant", "content": "Two things."},
            ]})
            saved = chats.load_chat(cid)["messages"]
            raw = next(Path(tmp).glob("*.json")).read_text(encoding="utf-8")
        self.assertEqual(saved[0]["via"], "voice")
        self.assertNotIn("via", saved[1])
        self.assertIn('"via": "voice"', raw)


class VoiceStyleSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(config, "CONFIG_PATH", Path(tmp.name) / "c.json")
        patch.start()
        self.addCleanup(patch.stop)

    def test_defaults_are_fully_populated(self):
        self.assertEqual(config.voice_style(), config.DEFAULT_VOICE_STYLE)
        self.assertEqual(config.load()["voice_tier"], "")

    def test_a_saved_style_round_trips_and_resets_missing_keys(self):
        config.update({"voice_style": {"voice": " Aria ", "rate": 1.3, "length": "detailed",
                                       "instructions": " Be upbeat. ", "pause": "long"}})
        config.update({"voice_style": {"rate": 0.9}})
        style = config.voice_style()
        self.assertEqual(style["rate"], 0.9)
        self.assertEqual(style["voice"], "")          # whole-object replace
        self.assertEqual(style["length"], "brief")

    def test_bad_styles_are_rejected(self):
        for bad in ("nope", {"surprise": 1}, {"rate": 3}, {"rate": 0.5}, {"rate": "fast"},
                    {"rate": True}, {"read_aloud": "sometimes"}, {"length": "huge"},
                    {"pause": "never"}, {"voice": 7},
                    {"instructions": "x" * (config.VOICE_INSTRUCTIONS_MAX + 1)}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                config.update({"voice_style": bad})
        self.assertEqual(config.voice_style(), config.DEFAULT_VOICE_STYLE)

    def test_read_aloud_migrates_from_the_old_switch(self):
        # A store written before voice_style existed: only voice_speak is there.
        config.CONFIG_PATH.write_text('{"voice_speak": false}', encoding="utf-8")
        self.assertEqual(config.voice_style()["read_aloud"], "off")
        config.CONFIG_PATH.write_text('{}', encoding="utf-8")
        self.assertEqual(config.voice_style()["read_aloud"], "voice")

    def test_read_aloud_and_voice_speak_stay_in_step(self):
        cfg = config.update({"voice_style": {"read_aloud": "off"}})
        self.assertIs(cfg["voice_speak"], False)
        cfg = config.update({"voice_style": {"read_aloud": "all"}})
        self.assertIs(cfg["voice_speak"], True)
        cfg = config.update({"voice_speak": False})
        self.assertEqual(cfg["voice_style"]["read_aloud"], "off")
        self.assertIs(config.load()["voice_speak"], False)
        cfg = config.update({"voice_speak": True})
        self.assertEqual(cfg["voice_style"]["read_aloud"], "voice")

    def test_voice_tier_is_validated(self):
        with self.assertRaises(ValueError):
            config.update({"voice_tier": "bogus"})
        for tier in ("",) + config._VALID_TIERS:
            with self.subTest(tier=tier):
                self.assertEqual(config.update({"voice_tier": tier})["voice_tier"], tier)
        self.assertEqual(config.update({"voice_model": " llama3.2:1b "})["voice_model"],
                         "llama3.2:1b")

    def test_settings_route_returns_the_effective_style(self):
        client = dashboard_app.app.test_client()
        r = client.post("/api/settings", json={"voice_style": {"length": "normal"},
                                               "voice_tier": "fast"})
        self.assertEqual(r.status_code, 200)
        s = r.get_json()["settings"]
        self.assertEqual(s["voice_style"]["length"], "normal")
        self.assertEqual(s["voice_tier"], "fast")
        self.assertEqual(client.post("/api/settings",
                                     json={"voice_style": {"rate": 9}}).status_code, 400)


class BootSplashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = dashboard_app.app.test_client()

    def test_voice_warm_never_errors_without_an_engine(self):
        with mock.patch.object(voice, "_local_available", return_value=False), \
                mock.patch.object(voice, "_openai_key", return_value=""):
            r = self.client.post("/api/voice/warm")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["warm"])

    def test_voice_warm_reports_a_failed_load(self):
        with mock.patch.object(voice, "_local_available", return_value=True), \
                mock.patch.object(voice, "warm", side_effect=OSError("offline")):
            d = self.client.post("/api/voice/warm").get_json()
        self.assertFalse(d["warm"])
        self.assertIn("offline", d["error"])

    def test_page_carries_the_loading_screen(self):
        body = self.client.get("/").get_data(as_text=True)
        # Visible from first paint (no `hidden`), removed by its own script block.
        self.assertIn('<div class="boot" id="boot" role="status"', body)
        self.assertIn("(function bootSplash()", body)
        self.assertIn("window.__boot = {", body)
        # The splash's script must be its own block, after everything it calls.
        self.assertGreater(body.index("(function bootSplash()"), body.index("function loadAgents()"))

    def test_desktop_shell_doesnt_import_the_app_up_front(self):
        src = (DASHBOARD_DIR / "desktop.py").read_text(encoding="utf-8")
        self.assertNotIn("\nfrom app import app", src)
        self.assertIn("webview.start(_boot", src)


@unittest.skipUnless(sys.platform == "win32", "launch shortcuts are Windows-only")
class AutostartTests(unittest.TestCase):
    def test_source_run_targets_the_rebuilding_launcher(self):
        with mock.patch.object(autostart.paths, "is_frozen", return_value=False), \
                mock.patch.object(autostart, "_icon_path", return_value=""):
            t = autostart.launch_target()
        self.assertIn("launch.py", t["args"])
        self.assertTrue(t["target"].lower().endswith(("pythonw.exe", "python.exe")))
        self.assertEqual(Path(t["workdir"]), DASHBOARD_DIR)

    def test_frozen_build_in_checkout_dist_still_targets_the_launcher(self):
        # Toggling Settings from dist/Regalia.exe must not pin the shortcut to
        # that (soon stale) binary.
        exe = DASHBOARD_DIR / "dist" / "Regalia.exe"
        with mock.patch.object(autostart.paths, "is_frozen", return_value=True), \
                mock.patch.object(autostart.sys, "executable", str(exe)), \
                mock.patch.object(autostart.shutil, "which", return_value=r"C:\Py\pythonw.exe"), \
                mock.patch.object(autostart, "_icon_path", return_value=""):
            t = autostart.launch_target()
        self.assertEqual(t["target"], r"C:\Py\pythonw.exe")
        self.assertIn(str(DASHBOARD_DIR / "launch.py"), t["args"])

    def test_checkout_build_shares_source_state_and_never_self_updates(self):
        import paths
        import updater
        exe = DASHBOARD_DIR / "dist" / "Regalia.exe"
        with mock.patch.object(paths, "is_frozen", return_value=True), \
                mock.patch.object(paths.sys, "executable", str(exe)):
            self.assertEqual(paths.data_dir(), DASHBOARD_DIR)
            self.assertFalse(updater.can_self_update())
            self.assertEqual(updater.apply()["reason"], "checkout")

    def test_installed_build_keeps_user_data_dir_and_self_updates(self):
        import paths
        import updater
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "dist" / "Regalia.exe"
            with mock.patch.object(paths, "is_frozen", return_value=True), \
                    mock.patch.object(paths.sys, "executable", str(exe)):
                self.assertNotEqual(paths.data_dir(), DASHBOARD_DIR)
                self.assertNotEqual(paths.data_dir(), exe.parent.parent)
                self.assertTrue(updater.can_self_update())

    def test_installed_build_targets_its_own_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "Regalia" / "Regalia.exe"
            with mock.patch.object(autostart.paths, "is_frozen", return_value=True), \
                    mock.patch.object(autostart.sys, "executable", str(exe)):
                t = autostart.launch_target()
        self.assertEqual(t["target"], str(exe))

    def test_enable_writes_through_powershell_and_disable_deletes(self):
        with tempfile.TemporaryDirectory() as tmp:
            startup = Path(tmp)
            with mock.patch.object(autostart, "startup_dir", return_value=startup), \
                    mock.patch.object(autostart, "_icon_path", return_value=""), \
                    mock.patch.object(autostart, "_ps") as ps:
                autostart.set_shortcut("login", True)
                env = ps.call_args.args[1]
                self.assertEqual(env["RG_LINK"], str(startup / "Regalia.lnk"))
                (startup / "Regalia.lnk").write_text("x")
                autostart.set_shortcut("login", False)
            self.assertFalse((startup / "Regalia.lnk").exists())

    def test_route_rejects_non_object_and_reports_state(self):
        client = dashboard_app.app.test_client()
        fake = {"supported": True, "login": False, "desktop": True}
        with mock.patch.object(autostart, "state", return_value=fake), \
                mock.patch.object(autostart, "set_shortcut") as setter:
            self.assertEqual(client.post("/api/system/launch", json=[1]).status_code, 400)
            r = client.post("/api/system/launch", json={"login": True})
        self.assertEqual(r.get_json(), fake)
        setter.assert_called_once_with("login", True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
