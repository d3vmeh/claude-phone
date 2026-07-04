import json, os, subprocess, sys

from pathlib import Path

from tests.util import PhonelibTestCase
from lib import phonelib

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "permission_request.py"


def payload(command="echo hi", tool="Bash", sid="sess1", **extra):
    data = {"session_id": sid, "cwd": "/home/user/myproj",
            "hook_event_name": "PermissionRequest",
            "tool_name": tool, "tool_input": {"command": command}}
    data.update(extra)
    return json.dumps(data).encode()


class HookPermissionTestCase(PhonelibTestCase):
    """Runs the hook as a real subprocess, exactly as Claude Code does.

    CLAUDE_PHONE_FAKE makes phonelib.ask() return a scripted reply and
    record the question to data_dir()/fake_asks.jsonl instead of touching
    Telegram, so these tests are hermetic."""

    def run_hook(self, stdin=None, reply=None, fake=True, extra_env=None):
        env = dict(os.environ)
        env.pop("CLAUDE_PLUGIN_OPTION_BOT_TOKEN", None)
        env["CLAUDE_PLUGIN_DATA"] = self._tmp.name
        env.pop("CLAUDE_PHONE_FAKE", None)
        env.pop("CLAUDE_PHONE_FAKE_REPLY", None)
        if fake:
            env["CLAUDE_PHONE_FAKE"] = "1"
        if reply is not None:
            env["CLAUDE_PHONE_FAKE_REPLY"] = reply
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=stdin if stdin is not None else payload(),
            capture_output=True, timeout=30, cwd=str(REPO), env=env)

    def enable(self, sid="sess1", **cfg_extra):
        cfg = {"bot_token": "TOK", "chat_id": 42}
        cfg.update(cfg_extra)
        phonelib.save_config(cfg)
        phonelib.set_enabled(sid, True)

    def asks(self):
        f = phonelib.data_dir() / "fake_asks.jsonl"
        if not f.exists():
            return []
        return [json.loads(l) for l in f.read_text().splitlines() if l]

    def decision(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        out = json.loads(proc.stdout.decode())
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PermissionRequest")
        return hso["decision"]["behavior"]

    def assert_silent(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(proc.stdout, b"")


class TestFastPaths(HookPermissionTestCase):
    def test_mode_off_no_output_no_ask(self):
        # configured but never enabled
        phonelib.save_config({"bot_token": "TOK", "chat_id": 42})
        p = self.run_hook(reply="Allow")
        self.assert_silent(p)
        self.assertFalse((phonelib.data_dir() / "fake_asks.jsonl").exists())

    def test_unconfigured_no_output(self):
        phonelib.set_enabled("sess1", True)  # enabled but no chat_id/token
        p = self.run_hook(reply="Allow")
        self.assert_silent(p)
        self.assertEqual(self.asks(), [])

    def test_paused_no_output(self):
        self.enable()
        phonelib.set_paused(True)
        p = self.run_hook(reply="Allow")
        self.assert_silent(p)
        self.assertEqual(self.asks(), [])

    def test_garbage_stdin(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b"{not json"))

    def test_empty_stdin(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b""))

    def test_non_object_json_stdin(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b"[1, 2, 3]"))


class TestDecisions(HookPermissionTestCase):
    def test_allow_reply_allows_and_records_question(self):
        self.enable()
        p = self.run_hook(reply="Allow")
        self.assertEqual(self.decision(p), "allow")
        asks = self.asks()
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0]["session"], "sess1")
        self.assertEqual(asks[0]["options"], ["Allow", "Deny"])
        self.assertIn("Bash", asks[0]["text"])
        self.assertIn("echo hi", asks[0]["text"])
        self.assertIn("[myproj]", asks[0]["text"])
        self.assertEqual(asks[0]["timeout"], 300)  # default permission_timeout

    def test_permission_timeout_clamped_to_hook_budget(self):
        # hooks.json kills the hook at 570s; a user-set permission_timeout of
        # 900 must be clamped so the wait ends before the SIGKILL
        self.enable(permission_timeout=900)
        p = self.run_hook(reply="Allow")
        self.assertEqual(self.decision(p), "allow")
        self.assertLessEqual(self.asks()[0]["timeout"], 540)
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("clamp", log)

    def test_small_permission_timeout_not_clamped(self):
        self.enable(permission_timeout=120)
        p = self.run_hook(reply="Allow")
        self.assertEqual(self.decision(p), "allow")
        self.assertEqual(self.asks()[0]["timeout"], 120)

    def test_deny_reply(self):
        self.enable()
        self.assertEqual(self.decision(self.run_hook(reply="Deny")), "deny")

    def test_reply_text_no_means_deny(self):
        self.enable()
        self.assertEqual(self.decision(self.run_hook(reply="no")), "deny")

    def test_yes_reply_means_allow(self):
        self.enable()
        self.assertEqual(self.decision(self.run_hook(reply="yes")), "allow")

    def test_timeout_falls_back_to_ask(self):
        self.enable()
        self.assertEqual(self.decision(self.run_hook(reply="__timeout__")),
                         "ask")

    def test_reply_env_unset_defaults_to_ask(self):
        self.enable()
        self.assertEqual(self.decision(self.run_hook(reply=None)), "ask")

    def test_unrecognized_text_falls_back_to_ask(self):
        self.enable()
        self.assertEqual(self.decision(self.run_hook(reply="maybe later")),
                         "ask")


class TestMessageShape(HookPermissionTestCase):
    def test_long_command_truncated(self):
        self.enable()
        p = self.run_hook(stdin=payload(command="x" * 5000), reply="Allow")
        self.assertEqual(self.decision(p), "allow")
        self.assertLessEqual(len(self.asks()[0]["text"]), 1100)

    def test_non_bash_tool_shows_json_dump_and_placeholder_name(self):
        self.enable()
        stdin = json.dumps({"session_id": "sess1", "cwd": "/home/user/myproj",
                            "hook_event_name": "PermissionRequest",
                            "tool_input": {"file_path": "/etc/passwd"}}).encode()
        p = self.run_hook(stdin=stdin, reply="Allow")
        self.assertEqual(self.decision(p), "allow")
        text = self.asks()[0]["text"]
        self.assertIn("?", text)               # tool_name missing -> "?"
        self.assertIn('"file_path"', text)     # JSON dump of tool_input

    def test_utf8_payload_survives_c_locale(self):
        # LANG=C must not turn a non-ASCII payload into a silent no-opinion
        self.enable()
        p = self.run_hook(stdin=payload(command="echo \U0001f680 héllo"),
                          reply="Allow",
                          extra_env={"LANG": "C", "LC_ALL": "C"})
        self.assertEqual(self.decision(p), "allow")
        self.assertIn("héllo", self.asks()[0]["text"])

    def test_edit_tool_readable_summary(self):
        self.enable()
        stdin = json.dumps({
            "session_id": "sess1", "cwd": "/home/user/myproj",
            "hook_event_name": "PermissionRequest", "tool_name": "Edit",
            "tool_input": {"file_path": "/home/user/myproj/app.py",
                           "old_string": "a = 1\n" * 100,
                           "new_string": "a = 2\n" * 100}}).encode()
        p = self.run_hook(stdin=stdin, reply="Allow")
        self.assertEqual(self.decision(p), "allow")
        text = self.asks()[0]["text"]
        self.assertIn("/home/user/myproj/app.py", text)
        self.assertIn("- old: a = 1", text)
        self.assertIn("+ new: a = 2", text)
        self.assertNotIn('{"file_path"', text)  # no raw JSON blob
        self.assertLessEqual(len(text), 1100)   # old/new prefixes capped

    def test_write_tool_shows_content_prefix(self):
        self.enable()
        stdin = json.dumps({
            "session_id": "sess1", "cwd": "/home/user/myproj",
            "hook_event_name": "PermissionRequest", "tool_name": "Write",
            "tool_input": {"file_path": "/home/user/myproj/new.py",
                           "content": "print('hello world')\n" + "z" * 3000}}
            ).encode()
        p = self.run_hook(stdin=stdin, reply="Allow")
        self.assertEqual(self.decision(p), "allow")
        text = self.asks()[0]["text"]
        self.assertIn("/home/user/myproj/new.py", text)
        self.assertIn("+ new: print('hello world')", text)
        self.assertNotIn('{"file_path"', text)


class TestFakeSeamUnit(PhonelibTestCase):
    """Direct in-process tests of the CLAUDE_PHONE_FAKE seam in ask()."""

    def set_fake(self, reply=None):
        os.environ["CLAUDE_PHONE_FAKE"] = "1"
        self.addCleanup(os.environ.pop, "CLAUDE_PHONE_FAKE", None)
        if reply is not None:
            os.environ["CLAUDE_PHONE_FAKE_REPLY"] = reply
            self.addCleanup(os.environ.pop, "CLAUDE_PHONE_FAKE_REPLY", None)

    def read_asks(self):
        f = phonelib.data_dir() / "fake_asks.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines() if l]

    def test_scripted_reply_returned_and_question_recorded(self):
        self.set_fake("sure")
        r = phonelib.ask("s1", "question?", options=["A", "B"], timeout=77)
        self.assertEqual(r, "sure")
        self.assertEqual(self.read_asks(),
                         [{"session": "s1", "text": "question?",
                           "options": ["A", "B"], "timeout": 77}])

    def test_timeout_sentinel_returns_none_but_still_records(self):
        self.set_fake("__timeout__")
        self.assertIsNone(phonelib.ask("s2", "hello"))
        self.assertEqual(self.read_asks(),
                         [{"session": "s2", "text": "hello", "options": None,
                           "timeout": None}])

    def test_reply_env_absent_defaults_to_timeout(self):
        self.set_fake()
        os.environ.pop("CLAUDE_PHONE_FAKE_REPLY", None)
        self.assertIsNone(phonelib.ask("s3", "hi"))
        self.assertEqual(len(self.read_asks()), 1)

    def test_seam_engagement_leaves_diagnostic(self):
        # a CLAUDE_PHONE_FAKE var leaked into a real session must be findable
        self.set_fake("sure")
        phonelib.ask("s1", "q")
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("CLAUDE_PHONE_FAKE active", log)
        # once per process, not per ask
        phonelib.ask("s1", "q2")
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertEqual(log.count("CLAUDE_PHONE_FAKE active"), 1)

    def test_falsey_fake_values_do_not_engage_seam(self):
        from tests.util import FakeUrlopen
        cfg = phonelib.load_config()
        cfg.update({"bot_token": "TOK", "chat_id": 42})
        for val in ("0", "false", "no", "", "FALSE", " No "):
            os.environ["CLAUDE_PHONE_FAKE"] = val
            self.addCleanup(os.environ.pop, "CLAUDE_PHONE_FAKE", None)
            tg = phonelib.Telegram("TOK", urlopen=FakeUrlopen())
            # unscripted sendMessage yields a bogus result -> ask fails soft
            # on the real (non-seam) path and returns None without recording
            self.assertIsNone(phonelib.ask("s1", "q", timeout=1, cfg=cfg,
                                           tg=tg), val)
            self.assertFalse(
                (phonelib.data_dir() / "fake_asks.jsonl").exists(), val)
