import json, tempfile, time, unittest

from pathlib import Path

from tests.hook_util import REPO, HookSubprocessTestCase
from hooks import pre_ask_user_question
from lib import phonelib

MCP_SERVER = REPO / "mcp" / "server.py"


def payload(sid="sess1", **extra):
    data = {"session_id": sid, "cwd": "/home/user/myproj",
            "hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{"question": "Pick one?"}]}}
    data.update(extra)
    return json.dumps(data).encode()


class HookPreAskTestCase(HookSubprocessTestCase):
    HOOK = REPO / "hooks" / "pre_ask_user_question.py"

    def default_stdin(self):
        return payload()

    def assert_no_telegram(self):
        # This hook must never talk to Telegram, not even via the fake seam.
        self.assertFalse((phonelib.data_dir() / "fake_asks.jsonl").exists())
        self.assertFalse((phonelib.data_dir() / "fake_notifies.jsonl").exists())


class TestSilentPaths(HookPreAskTestCase):
    def test_mode_off_silent(self):
        # configured but never enabled
        phonelib.save_config({"bot_token": "TOK", "chat_id": 42})
        self.assert_silent(self.run_hook())
        self.assert_no_telegram()

    def test_unconfigured_silent(self):
        self.assert_silent(self.run_hook())
        self.assert_no_telegram()

    def test_paused_silent(self):
        # paused = phone unavailable, so a terminal AskUserQuestion is correct
        self.enable()
        phonelib.set_paused(True)
        self.assert_silent(self.run_hook())
        self.assert_no_telegram()

    def test_garbage_stdin_silent(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b"{not json"))
        self.assert_no_telegram()

    def test_empty_stdin_silent(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b""))
        self.assert_no_telegram()

    def test_non_object_json_stdin_silent(self):
        self.enable()
        self.assert_silent(self.run_hook(stdin=b"[1, 2, 3]"))
        self.assert_no_telegram()


class TestMcpGate(HookPreAskTestCase):
    """The deny points Claude at mcp__phone__ask_on_phone; it must only fire
    when the MCP server script actually exists (Task 11 lands mcp/server.py,
    and a user could delete it)."""

    def test_mcp_available_false_on_empty_root(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(pre_ask_user_question._mcp_available(Path(root)))

    def test_mcp_available_true_when_server_script_exists(self):
        with tempfile.TemporaryDirectory() as root:
            mcp = Path(root) / "mcp"
            mcp.mkdir()
            (mcp / "server.py").write_text("# stub\n")
            self.assertTrue(pre_ask_user_question._mcp_available(Path(root)))

    @unittest.skipIf(MCP_SERVER.exists(),
                     "mcp/server.py present; the deny path is live instead")
    def test_mcp_absent_stays_silent_even_when_active(self):
        # without the MCP server, denying would leave Claude with NO way to
        # ask the user anything; the terminal question must proceed
        self.enable()
        self.assert_silent(self.run_hook())
        self.assert_no_telegram()


class TestBrokenPipe(HookPreAskTestCase):
    def test_closed_stdout_still_exits_zero(self):
        # meaningful once the deny prints (mcp/server.py present); already
        # locks the exit-0 contract for the silent path today
        self.enable()
        rc, stderr = self.run_hook_closed_stdout()
        self.assertEqual(rc, 0, stderr.decode())
        self.assertNotIn(b"BrokenPipeError", stderr)


class TestDeny(HookPreAskTestCase):
    @unittest.skipUnless(MCP_SERVER.exists(), "mcp/server.py lands in Task 11")
    def test_active_denies_with_redirect_reason(self):
        self.enable()
        proc = self.run_hook()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        out = json.loads(proc.stdout.decode())
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertIn("mcp__phone__ask_on_phone",
                      hso["permissionDecisionReason"])
        self.assert_no_telegram()

    @unittest.skipUnless(MCP_SERVER.exists(), "mcp/server.py lands in Task 11")
    def test_deny_is_fast_no_network_waits(self):
        self.enable()
        start = time.monotonic()
        proc = self.run_hook()
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertIn(b"deny", proc.stdout)
        # pure file I/O: sanity bound, far below any Telegram poll interval
        self.assertLess(elapsed, 5)
