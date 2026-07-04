import json, os, time, unittest

from tests.hook_util import REPO, HookSubprocessTestCase
from tests.util import PhonelibTestCase
from lib import phonelib


def payload(sid="sess1", tool="Bash", **extra):
    data = {"session_id": sid, "cwd": "/home/user/myproj",
            "hook_event_name": "PostToolUseFailure", "tool_name": tool}
    data.update(extra)
    return json.dumps(data).encode()


class HookFailureTestCase(HookSubprocessTestCase):
    HOOK = REPO / "hooks" / "post_tool_failure.py"

    def default_stdin(self):
        return payload(error="boom: exit 1")

    def notifies(self):
        f = phonelib.data_dir() / "fake_notifies.jsonl"
        if not f.exists():
            return []
        return [json.loads(l) for l in f.read_text().splitlines() if l]

    def alert_file(self, sid="sess1"):
        return phonelib.data_dir() / "alerts" / f"last_{sid}"

    def backdate_alert(self, sid="sess1", by=200):
        past = time.time() - by
        os.utime(self.alert_file(sid), (past, past))


class TestFastPaths(HookFailureTestCase):
    def test_mode_off_no_notify(self):
        # configured but never enabled
        phonelib.save_config({"bot_token": "TOK", "chat_id": 42})
        self.assert_silent(self.run_hook())
        self.assertFalse(
            (phonelib.data_dir() / "fake_notifies.jsonl").exists())

    def test_paused_no_notify(self):
        self.enable()
        phonelib.set_paused(True)
        self.assert_silent(self.run_hook())
        self.assertEqual(self.notifies(), [])

    def test_garbage_stdin_silent_no_notify(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b"{not json"))
        self.assertEqual(self.notifies(), [])

    def test_empty_stdin_silent(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b""))
        self.assertEqual(self.notifies(), [])

    def test_non_object_json_stdin_silent(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b"[1, 2, 3]"))
        self.assertEqual(self.notifies(), [])


class TestAlerts(HookFailureTestCase):
    def test_active_error_string_notifies(self):
        self.enable()
        self.assert_silent(self.run_hook())
        notes = self.notifies()
        self.assertEqual(len(notes), 1)
        self.assertIn("Bash", notes[0]["text"])
        self.assertIn("boom: exit 1", notes[0]["text"])
        self.assertIn("[myproj]", notes[0]["text"])

    def test_second_failure_rate_limited(self):
        self.enable()
        self.assert_silent(self.run_hook())
        self.assert_silent(self.run_hook())
        self.assertEqual(len(self.notifies()), 1)

    def test_old_alert_stamp_lets_next_alert_through(self):
        self.enable()
        self.assert_silent(self.run_hook())
        self.backdate_alert(by=200)  # > default interval of 120s
        self.assert_silent(self.run_hook())
        self.assertEqual(len(self.notifies()), 2)

    def test_gate_is_per_session(self):
        self.enable("sessA")
        self.enable("sessB")
        self.assert_silent(self.run_hook(
            stdin=payload(sid="sessA", error="boom A")))
        self.assert_silent(self.run_hook(
            stdin=payload(sid="sessB", error="boom B")))
        notes = self.notifies()
        self.assertEqual(len(notes), 2)

    def test_tool_response_object_stringified(self):
        self.enable()
        self.assert_silent(self.run_hook(
            stdin=payload(tool_response={"stderr": "permission denied"})))
        notes = self.notifies()
        self.assertEqual(len(notes), 1)
        self.assertIn("permission denied", notes[0]["text"])

    def test_no_error_detail_placeholder(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=payload()))
        notes = self.notifies()
        self.assertEqual(len(notes), 1)
        self.assertIn("(no error detail)", notes[0]["text"])

    def test_missing_tool_name_placeholder(self):
        self.enable()
        stdin = json.dumps({"session_id": "sess1", "cwd": "/home/user/myproj",
                            "error": "boom"}).encode()
        self.assert_silent(self.run_hook(stdin=stdin))
        notes = self.notifies()
        self.assertEqual(len(notes), 1)
        self.assertIn("? failed", notes[0]["text"])

    def test_long_error_truncated_to_400(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=payload(error="x" * 5000)))
        notes = self.notifies()
        self.assertEqual(len(notes), 1)
        self.assertLessEqual(len(notes[0]["text"]), 500)

    def test_utf8_error_survives_c_locale(self):
        self.enable()
        self.assert_silent(self.run_hook(
            stdin=payload(error="héllo \U0001f680 crash"),
            extra_env={"LANG": "C", "LC_ALL": "C"}))
        notes = self.notifies()
        self.assertEqual(len(notes), 1)
        self.assertIn("héllo", notes[0]["text"])


class TestAlertHttpTimeoutWiring(unittest.TestCase):
    """Drift guard: the hook must keep passing the short HTTP timeout.
    hooks.json marks the hook async, but "async" is not a documented hook
    field — if ignored, notify() runs synchronously in the turn and must
    not hang for the default 40s."""

    def test_hook_source_passes_short_http_timeout(self):
        src = (REPO / "hooks" / "post_tool_failure.py").read_text()
        self.assertIn("_http_timeout=10", src)


class TestAlertGateUnit(PhonelibTestCase):
    """Direct in-process tests of phonelib.alert_gate."""

    def test_fresh_session_opens_gate_and_stamps(self):
        self.assertTrue(phonelib.alert_gate("s1", 120))
        self.assertTrue((phonelib.data_dir() / "alerts" / "last_s1").exists())

    def test_young_stamp_closes_gate(self):
        self.assertTrue(phonelib.alert_gate("s1", 120))
        self.assertFalse(phonelib.alert_gate("s1", 120))

    def test_old_stamp_reopens_gate_and_restamps(self):
        self.assertTrue(phonelib.alert_gate("s1", 120))
        f = phonelib.data_dir() / "alerts" / "last_s1"
        past = time.time() - 200
        os.utime(f, (past, past))
        self.assertTrue(phonelib.alert_gate("s1", 120))
        # the stamp was refreshed, so the gate is closed again
        self.assertFalse(phonelib.alert_gate("s1", 120))

    def test_unwritable_alerts_dir_returns_false_no_raise(self):
        d = phonelib.data_dir() / "alerts"
        d.mkdir(mode=0o700, exist_ok=True)
        os.chmod(d, 0o500)
        self.addCleanup(os.chmod, d, 0o700)
        self.assertFalse(phonelib.alert_gate("s1", 120))

    def test_session_id_sanitized_into_alerts_dir(self):
        self.assertTrue(phonelib.alert_gate("../../evil", 120))
        alerts = phonelib.data_dir() / "alerts"
        self.assertEqual([p.name for p in alerts.iterdir()], ["last_evil"])

    def test_symlinked_stamp_neither_followed_nor_restamped(self):
        # a planted symlink at the stamp path must never get a victim's
        # mtime pushed through it (O_NOFOLLOW on the restamp open)
        victim = phonelib.data_dir() / "victim"
        victim.write_text("x")
        past = time.time() - 1000
        os.utime(victim, (past, past))
        alerts = phonelib.data_dir() / "alerts"
        alerts.mkdir(mode=0o700, exist_ok=True)
        os.symlink(victim, alerts / "last_sym1")
        self.assertFalse(phonelib.alert_gate("sym1", 120))
        self.assertLess(victim.stat().st_mtime, past + 500)  # untouched

    def test_concurrent_fresh_create_has_exactly_one_winner(self):
        # O_EXCL create + flock-serialized restamp: N racers, 1 True
        import subprocess, sys, tempfile
        child = (
            "import os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "os.environ['CLAUDE_PLUGIN_DATA'] = sys.argv[2]\n"
            "from lib import phonelib\n"
            "while not os.path.exists(sys.argv[3]):\n"
            "    pass\n"
            "print(int(phonelib.alert_gate('race', 120)))\n")
        from tests.hook_util import REPO
        go = os.path.join(self._tmp.name, "go")
        procs = [subprocess.Popen(
            [sys.executable, "-c", child, str(REPO), self._tmp.name, go],
            stdout=subprocess.PIPE) for _ in range(6)]
        time.sleep(0.4)  # let every child reach the spin barrier
        open(go, "w").close()
        wins = sum(int(p.communicate(timeout=30)[0].strip() or 0)
                   for p in procs)
        self.assertEqual(wins, 1)


class TestNotifySeamUnit(PhonelibTestCase):
    """Direct in-process tests of the CLAUDE_PHONE_FAKE seam in notify()."""

    def set_fake(self, val="1"):
        os.environ["CLAUDE_PHONE_FAKE"] = val
        self.addCleanup(os.environ.pop, "CLAUDE_PHONE_FAKE", None)

    def read_notifies(self):
        f = phonelib.data_dir() / "fake_notifies.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines() if l]

    def test_notify_recorded_no_network(self):
        self.set_fake()
        phonelib.notify("hello phone")  # would raise on real network use
        self.assertEqual(self.read_notifies(), [{"text": "hello phone"}])

    def test_seam_diagnostic_shared_with_ask(self):
        self.set_fake()
        phonelib.notify("a")
        phonelib.ask("s1", "q")
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertEqual(log.count("CLAUDE_PHONE_FAKE active"), 1)

    def test_falsey_fake_values_do_not_engage_seam(self):
        from tests.util import FakeUrlopen
        cfg = phonelib.load_config()
        cfg.update({"bot_token": "TOK", "chat_id": 42})
        for val in ("0", "false", "no", "", "FALSE", " No "):
            self.set_fake(val)
            tg = phonelib.Telegram("TOK", urlopen=FakeUrlopen())
            phonelib.notify("real path", cfg=cfg, tg=tg)  # never raises
            self.assertFalse(
                (phonelib.data_dir() / "fake_notifies.jsonl").exists(), val)
