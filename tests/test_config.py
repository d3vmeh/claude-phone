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
        self.assertEqual(phonelib.load_config()["bot_token"], "ENVTOK")

    def test_corrupt_config_returns_defaults(self):
        (phonelib.data_dir() / "config.json").write_text("{nope")
        self.assertIsNone(phonelib.load_config()["bot_token"])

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
