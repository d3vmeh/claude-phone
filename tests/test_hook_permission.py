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

    def run_hook(self, stdin=None, reply=None, fake=True):
        env = dict(os.environ)
        env.pop("CLAUDE_PLUGIN_OPTION_BOT_TOKEN", None)
        env["CLAUDE_PLUGIN_DATA"] = self._tmp.name
        env.pop("CLAUDE_PHONE_FAKE", None)
        env.pop("CLAUDE_PHONE_FAKE_REPLY", None)
        if fake:
            env["CLAUDE_PHONE_FAKE"] = "1"
        if reply is not None:
            env["CLAUDE_PHONE_FAKE_REPLY"] = reply
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=stdin if stdin is not None else payload(),
            capture_output=True, timeout=30, cwd=str(REPO), env=env)

    def enable(self, sid="sess1"):
        phonelib.save_config({"bot_token": "TOK", "chat_id": 42})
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

    def test_deny_reply(self):
        self.enable()
        self.assertEqual(self.decision(self.run_hook(reply="Deny")), "deny")

    def test_no_reply_means_deny(self):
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
        r = phonelib.ask("s1", "question?", options=["A", "B"])
        self.assertEqual(r, "sure")
        self.assertEqual(self.read_asks(),
                         [{"session": "s1", "text": "question?",
                           "options": ["A", "B"]}])

    def test_timeout_sentinel_returns_none_but_still_records(self):
        self.set_fake("__timeout__")
        self.assertIsNone(phonelib.ask("s2", "hello"))
        self.assertEqual(self.read_asks(),
                         [{"session": "s2", "text": "hello", "options": None}])

    def test_reply_env_absent_defaults_to_timeout(self):
        self.set_fake()
        os.environ.pop("CLAUDE_PHONE_FAKE_REPLY", None)
        self.assertIsNone(phonelib.ask("s3", "hi"))
        self.assertEqual(len(self.read_asks()), 1)
