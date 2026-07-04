import json

from pathlib import Path

from tests.hook_util import REPO, HookSubprocessTestCase
from lib import phonelib


class HookStopTestCase(HookSubprocessTestCase):
    HOOK = REPO / "hooks" / "stop.py"

    LAST_TEXT = "All 3 flaky tests are fixed and the suite is green."

    def transcript(self, last_text=None):
        """Realistic Claude Code transcript JSONL: user entry, an assistant
        entry that is tool_use only, an assistant text entry, then a final
        assistant entry mixing an empty text block with the real last text."""
        path = Path(self._tmp.name) / "transcript.jsonl"
        entries = [
            {"type": "user",
             "message": {"role": "user", "content": "fix the tests"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash",
                 "input": {"command": "pytest"}}]}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Looking at the failures now."}]}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": ""},
                {"type": "text", "text": last_text or self.LAST_TEXT}]}},
        ]
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        return path

    def payload(self, sid="sess1", stop_hook_active=False,
                transcript_path=None, **extra):
        data = {"session_id": sid, "cwd": "/home/user/myproj",
                "hook_event_name": "Stop",
                "stop_hook_active": stop_hook_active,
                "transcript_path": (str(self.transcript())
                                    if transcript_path is None
                                    else transcript_path)}
        data.update(extra)
        return json.dumps(data).encode()

    def default_stdin(self):
        return self.payload()

    def block_reason(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        out = json.loads(proc.stdout.decode())
        self.assertEqual(out["decision"], "block")
        return out["reason"]


class TestFastPaths(HookStopTestCase):
    def test_stop_hook_active_behaves_like_inactive(self):
        # stop_hook_active=true just means "this stop follows a stop-hook
        # block"; each of our blocks required a fresh human reply, so it is
        # NOT a loop signal — round 2+ of the remote conversation must still
        # ask the phone and may block again
        self.enable()
        p = self.run_hook(stdin=self.payload(stop_hook_active=True),
                          reply="keep going")
        self.assertIn("keep going", self.block_reason(p))
        self.assertEqual(len(self.asks()), 1)

    def test_stop_hook_active_timeout_idles_silently(self):
        # the loop terminates when the user stops replying: timeout under
        # stop_hook_active=true allows the stop (session idles)
        self.enable()
        p = self.run_hook(stdin=self.payload(stop_hook_active=True),
                          reply="__timeout__")
        self.assert_silent(p)
        self.assertEqual(len(self.asks()), 1)

    def test_mode_off_silent_no_ask(self):
        # configured but never enabled
        phonelib.save_config({"bot_token": "TOK", "chat_id": 42})
        p = self.run_hook(reply="keep going")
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


class TestReplies(HookStopTestCase):
    def test_substantive_reply_blocks_stop_with_reason(self):
        self.enable()
        p = self.run_hook(reply="fix the flaky test")
        reason = self.block_reason(p)
        self.assertTrue(reason.startswith(
            "The user replied from their phone"), reason)
        self.assertIn("fix the flaky test", reason)

    def test_ok_reply_lets_session_idle(self):
        self.enable()
        self.assert_silent(self.run_hook(reply="ok"))

    def test_ok_reply_case_and_whitespace_insensitive(self):
        self.enable()
        self.assert_silent(self.run_hook(reply="OK "))

    def test_thumbs_up_lets_session_idle(self):
        self.enable()
        self.assert_silent(self.run_hook(reply="\U0001f44d"))

    def test_timeout_lets_session_idle(self):
        self.enable()
        self.assert_silent(self.run_hook(reply="__timeout__"))

    def test_autopunctuated_acks_let_session_idle(self):
        # mobile keyboards auto-capitalize and auto-punctuate: "Ok." must
        # not burn a phone round-trip as a spurious instruction
        self.enable()
        for reply in ("Ok.", "ok!", "kk", "Sounds good!", "Thanks!",
                      "perfect...", "Great,", "sounds  good"):
            with self.subTest(reply=reply):
                self.assert_silent(self.run_hook(reply=reply))

    def test_pure_ack_emoji_lets_session_idle(self):
        self.enable()
        for reply in ("\U0001f44d\U0001f44d", "\U0001f44c",
                      "\U0001f64f", "\U0001f44d \U0001f64f"):
            with self.subTest(reply=reply):
                self.assert_silent(self.run_hook(reply=reply))

    def test_ack_prefix_with_instruction_still_forwards(self):
        # false-negative bias: "ok, but ..." is an instruction, not an ack
        # (the comma is not trailing), and must be forwarded verbatim
        self.enable()
        p = self.run_hook(reply="ok, but also update the readme")
        self.assertIn("ok, but also update the readme", self.block_reason(p))

    def test_overlong_reply_truncated_with_marker(self):
        self.enable()
        p = self.run_hook(reply="x" * 5000)
        reason = self.block_reason(p)
        self.assertTrue(reason.endswith(" …[truncated]"), reason[-40:])
        self.assertLess(len(reason), 4100)
        self.assertIn("x" * 3980, reason)


class TestOutputHygiene(HookStopTestCase):
    def test_closed_stdout_still_exits_zero(self):
        # Claude Code (the pipe reader) can die while the hook waits for the
        # phone; the block print then EPIPEs. That must never surface as a
        # non-zero exit (the shutdown flush used to turn it into 120).
        self.enable()
        rc, stderr = self.run_hook_closed_stdout(reply="z" * 5000)
        self.assertEqual(rc, 0, stderr.decode())
        self.assertNotIn(b"BrokenPipeError", stderr)

    def test_control_characters_stripped_from_reason(self):
        # a phone reply can carry ANSI escapes / terminal-control bytes that
        # would be replayed into the terminal via the block reason; strip
        # everything in Unicode category C* except \n and \t
        self.enable()
        p = self.run_hook(reply="\x1b[31mred alert\x07 now\nline2\tdone")
        reason = self.block_reason(p)
        self.assertNotIn("\x1b", reason)
        self.assertNotIn("\x07", reason)
        self.assertIn("[31mred alert now", reason)
        self.assertIn("line2\tdone", reason)
        self.assertIn("\n", reason)  # newlines preserved


class TestMessageShape(HookStopTestCase):
    def test_question_carries_summary_hint_no_buttons(self):
        self.enable()
        p = self.run_hook(reply="ok")
        self.assert_silent(p)
        asks = self.asks()
        self.assertEqual(len(asks), 1)
        self.assertEqual(asks[0]["session"], "sess1")
        self.assertIn(self.LAST_TEXT, asks[0]["text"])
        self.assertIn("Reply with the next instruction", asks[0]["text"])
        self.assertIn("[myproj]", asks[0]["text"])
        self.assertIsNone(asks[0]["options"])  # free text expected
        # default reply_timeout must fit under the clamp cap (495 = 540
        # wait budget minus the 45s pre-wait send window)
        self.assertLessEqual(asks[0]["timeout"], 495)

    def test_missing_transcript_still_asks_with_placeholder(self):
        self.enable()
        p = self.run_hook(stdin=self.payload(
            transcript_path=str(Path(self._tmp.name) / "nope.jsonl")),
            reply="ok")
        self.assert_silent(p)
        self.assertIn("(no summary available)", self.asks()[0]["text"])

    def test_absent_transcript_path_key_still_asks_with_placeholder(self):
        self.enable()
        stdin = json.dumps({"session_id": "sess1", "cwd": "/home/user/myproj",
                            "hook_event_name": "Stop",
                            "stop_hook_active": False}).encode()
        p = self.run_hook(stdin=stdin, reply="ok")
        self.assert_silent(p)
        self.assertIn("(no summary available)", self.asks()[0]["text"])

    def test_reply_timeout_clamped_to_hook_budget(self):
        # hooks.json kills the hook at 570s and ask() can burn up to 45s in
        # send_message before the wait starts; a user-set reply_timeout of
        # 900 must be clamped so the wait still ends before the SIGKILL
        self.enable(reply_timeout=900)
        p = self.run_hook(reply="ok")
        self.assert_silent(p)
        self.assertLessEqual(self.asks()[0]["timeout"], 495)
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("clamp", log)
