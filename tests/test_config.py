from tests.util import PhonelibTestCase
from lib import phonelib

class TestConfig(PhonelibTestCase):
    def test_defaults_when_no_config_file(self):
        cfg = phonelib.load_config()
        self.assertIsNone(cfg["bot_token"])
        self.assertIsNone(cfg["chat_id"])
        self.assertEqual(cfg["permission_timeout"], 300)
        self.assertEqual(cfg["reply_timeout"], 540)

    def test_save_and_reload_roundtrip_with_600_perms(self):
        cfg = phonelib.load_config()
        cfg["bot_token"], cfg["chat_id"] = "T:X", 42
        phonelib.save_config(cfg)
        self.assertEqual(phonelib.load_config()["chat_id"], 42)
        mode = (phonelib.data_dir() / "config.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_env_token_overrides_file(self):
        import os
        os.environ["CLAUDE_PLUGIN_OPTION_BOT_TOKEN"] = "ENVTOK"
        self.addCleanup(os.environ.pop, "CLAUDE_PLUGIN_OPTION_BOT_TOKEN", None)
        self.assertEqual(phonelib.load_config()["bot_token"], "ENVTOK")

    def test_corrupt_config_returns_defaults(self):
        (phonelib.data_dir() / "config.json").write_text("{nope")
        self.assertIsNone(phonelib.load_config()["bot_token"])

    def test_valid_json_non_dict_config_returns_defaults(self):
        (phonelib.data_dir() / "config.json").write_text("[1,2,3]")
        cfg = phonelib.load_config()  # must not raise
        self.assertIsNone(cfg["bot_token"])
        self.assertEqual(cfg["reply_timeout"], 540)
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("config.json", log)

    def test_save_leaves_no_temp_files(self):
        phonelib.save_config(phonelib.load_config())
        known = {"config.json", "sessions", "error.log", "paused"}
        leftovers = [p.name for p in phonelib.data_dir().iterdir()
                     if p.name not in known]
        self.assertEqual(leftovers, [])

    def test_data_dir_created_with_0700_perms(self):
        import os
        sub = os.path.join(self._tmp.name, "newdata")
        os.environ["CLAUDE_PLUGIN_DATA"] = sub
        d = phonelib.data_dir()
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)

    def test_configured_with_empty_dict_does_not_reload_from_disk(self):
        cfg = phonelib.load_config()
        cfg["bot_token"], cfg["chat_id"] = "T", 1
        phonelib.save_config(cfg)
        self.assertTrue(phonelib.configured())
        self.assertFalse(phonelib.configured({}))

    def test_write_paths_fail_open_on_readonly_data_dir(self):
        import os
        d = phonelib.data_dir()
        os.chmod(d, 0o500)
        self.addCleanup(os.chmod, d, 0o700)
        try:
            phonelib.save_config({"bot_token": "T", "chat_id": 1})
            phonelib.set_enabled("s", True)
            phonelib.set_enabled(None, True)
            phonelib.set_paused(True)
            phonelib.set_paused(False)
        except OSError as e:
            self.fail(f"write path raised on read-only data dir: {e!r}")
        # read paths must also stay safe when sessions dir could not be created
        self.assertFalse(phonelib.is_enabled("s"))

class TestSessionState(PhonelibTestCase):
    def _configure(self):
        cfg = phonelib.load_config()
        cfg["bot_token"], cfg["chat_id"] = "T", 1
        phonelib.save_config(cfg)

    def test_default_off_and_toggle(self):
        self.assertFalse(phonelib.is_enabled("sess-1"))
        phonelib.set_enabled("sess-1", True)
        self.assertTrue(phonelib.is_enabled("sess-1"))
        self.assertFalse(phonelib.is_enabled("sess-2"))
        phonelib.set_enabled("sess-1", False)
        self.assertFalse(phonelib.is_enabled("sess-1"))

    def test_global_enable_covers_all_sessions(self):
        phonelib.set_enabled(None, True)
        self.assertTrue(phonelib.is_enabled("anything"))

    def test_literal_global_session_id_does_not_collide_with_global_flag(self):
        phonelib.set_enabled("_global", True)
        self.assertTrue(phonelib.is_enabled("_global"))
        self.assertFalse(phonelib.is_enabled("other"))

    def test_pause_blocks_active(self):
        self._configure()
        phonelib.set_enabled("s", True)
        self.assertTrue(phonelib.active("s"))
        phonelib.set_paused(True)
        self.assertFalse(phonelib.active("s"))
        phonelib.set_paused(False)
        self.assertTrue(phonelib.active("s"))

    def test_active_requires_configuration(self):
        phonelib.set_enabled("s", True)
        self.assertFalse(phonelib.active("s"))
        self._configure()
        self.assertTrue(phonelib.active("s"))
