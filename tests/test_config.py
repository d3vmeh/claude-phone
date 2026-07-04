from tests.util import PhonelibTestCase
from lib import phonelib

class TestConfig(PhonelibTestCase):
    def test_defaults_when_no_config_file(self):
        cfg = phonelib.load_config()
        self.assertIsNone(cfg["bot_token"])
        self.assertIsNone(cfg["chat_id"])
        self.assertEqual(cfg["permission_timeout"], 300)
        self.assertEqual(cfg["reply_timeout"], 480)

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
        self.assertEqual(cfg["reply_timeout"], 480)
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

    def test_data_dir_tightens_preexisting_loose_perms(self):
        import os
        sub = os.path.join(self._tmp.name, "loose")
        os.mkdir(sub, 0o777)
        os.chmod(sub, 0o777)
        os.environ["CLAUDE_PLUGIN_DATA"] = sub
        d = phonelib.data_dir()
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)

    def test_state_files_0600_and_subdirs_0700(self):
        import os
        d = phonelib.data_dir()
        rid = phonelib.new_request("s1", options=["a"])
        phonelib._deliver("zz", "x")
        phonelib.set_enabled("s1", True)
        phonelib.set_paused(True)
        phonelib.log_error("perm check")
        for sub in ("pending", "inbox", "sessions"):
            self.assertEqual((d / sub).stat().st_mode & 0o777, 0o700, sub)
        for f in (d / "pending" / f"{rid}.json", d / "inbox" / "zz.json",
                  d / "sessions" / "sess-s1.json", d / "paused",
                  d / "error.log"):
            self.assertEqual(f.stat().st_mode & 0o777, 0o600, f.name)

    def test_numeric_string_config_values_coerced(self):
        import json
        (phonelib.data_dir() / "config.json").write_text(json.dumps(
            {"bot_token": "T", "chat_id": "100", "reply_timeout": "540",
             "permission_timeout": "300", "error_alert_interval": "120"}))
        cfg = phonelib.load_config()
        self.assertEqual(cfg["chat_id"], 100)
        self.assertEqual(cfg["reply_timeout"], 540)
        self.assertEqual(cfg["permission_timeout"], 300)
        self.assertEqual(cfg["error_alert_interval"], 120)
        phonelib.prune_stale(cfg)  # must not TypeError on the horizon math

    def test_negative_string_chat_id_coerced(self):
        import json
        (phonelib.data_dir() / "config.json").write_text(json.dumps(
            {"bot_token": "T", "chat_id": "-100123"}))  # group chats are negative
        self.assertEqual(phonelib.load_config()["chat_id"], -100123)

    def test_uncoercible_config_values_fall_back(self):
        import json
        (phonelib.data_dir() / "config.json").write_text(json.dumps(
            {"bot_token": "T", "chat_id": "not-a-number",
             "reply_timeout": "soon", "permission_timeout": None}))
        cfg = phonelib.load_config()
        self.assertIsNone(cfg["chat_id"])
        self.assertEqual(cfg["reply_timeout"], 480)
        self.assertEqual(cfg["permission_timeout"], 300)
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertEqual(log.count("chat_id"), 1)
        phonelib.load_config()  # the chat_id diagnostic fires once per process
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertEqual(log.count("chat_id"), 1)

    def test_configured_with_empty_dict_does_not_reload_from_disk(self):
        cfg = phonelib.load_config()
        cfg["bot_token"], cfg["chat_id"] = "T", 1
        phonelib.save_config(cfg)
        self.assertTrue(phonelib.configured())
        self.assertFalse(phonelib.configured({}))

    def test_write_paths_fail_open_on_readonly_data_dir(self):
        # data_dir() now re-tightens its own perms, so simulate an unusable
        # data dir with an uncreatable path (read-only parent): every write
        # helper must swallow the failure, never raise
        import os
        parent = os.path.join(self._tmp.name, "ro-parent")
        os.mkdir(parent, 0o500)
        os.chmod(parent, 0o500)
        self.addCleanup(os.chmod, parent, 0o700)
        os.environ["CLAUDE_PLUGIN_DATA"] = os.path.join(parent, "data")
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

class TestErrorLog(PhonelibTestCase):
    def test_newlines_collapsed_to_single_line(self):
        phonelib.log_error("legit\n2099-01-01T00:00:00 FORGED ADMIN LINE\rmore")
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertEqual(len(log.strip().splitlines()), 1)

    def test_symlinked_error_log_not_followed(self):
        import os
        victim = phonelib.data_dir() / "victim.txt"
        victim.write_text("original\n")
        os.symlink(victim, phonelib.data_dir() / "error.log")
        phonelib.log_error("appended-via-symlink")  # must not raise
        self.assertEqual(victim.read_text(), "original\n")

    def test_oversized_log_truncated_before_write(self):
        log = phonelib.data_dir() / "error.log"
        log.write_text("x" * (1_000_001))
        phonelib.log_error("after cap")
        text = log.read_text()
        self.assertLess(len(text), 100)
        self.assertIn("after cap", text)

    def test_symlinked_paused_marker_not_followed(self):
        import os
        target = phonelib.data_dir() / "victim2"
        os.symlink(target, phonelib.data_dir() / "paused")
        phonelib.set_paused(True)  # must not raise
        self.assertFalse(target.exists())


class TestAtomicWrite(PhonelibTestCase):
    def test_stranded_same_pid_temp_cleared_and_write_succeeds(self):
        import os
        target = phonelib.data_dir() / "offset"
        tmp = target.with_name(f".offset.{os.getpid()}.tmp")
        tmp.write_text("stale")  # e.g. a dead process that had our PID
        phonelib._atomic_write(target, "42")
        self.assertEqual(target.read_text(), "42")
        self.assertFalse(tmp.exists())

    def test_keyboard_interrupt_mid_write_cleans_temp_and_propagates(self):
        import os
        target = phonelib.data_dir() / "offset"
        real = os.replace

        def boom(*a, **k):
            raise KeyboardInterrupt

        os.replace = boom
        try:
            with self.assertRaises(KeyboardInterrupt):
                phonelib._atomic_write(target, "42")
        finally:
            os.replace = real
        self.assertEqual(list(phonelib.data_dir().glob(".*.tmp")), [])
        self.assertFalse(target.exists())

    def test_prune_stale_sweeps_old_stray_temps_everywhere(self):
        import os, time
        d = phonelib.data_dir()
        dirs = [d, d / "pending", d / "inbox", d / "sessions"]
        for sub in dirs[1:]:
            sub.mkdir(exist_ok=True)
        old = time.time() - 7200
        stale, fresh = [], []
        for i, sub in enumerate(dirs):
            f = sub / f".x{i}.json.12345.tmp"
            f.write_text("junk")
            os.utime(f, (old, old))
            stale.append(f)
            g = sub / f".y{i}.json.12345.tmp"
            g.write_text("junk")  # < 1h old: may belong to a live writer
            fresh.append(g)
        phonelib.prune_stale(phonelib.load_config())
        for f in stale:
            self.assertFalse(f.exists(), f"stale temp survived: {f}")
        for g in fresh:
            self.assertTrue(g.exists(), f"fresh temp swept: {g}")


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
