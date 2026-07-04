"""End-to-end tests for the stdio MCP server (mcp/server.py).

The server is driven as a REAL subprocess over stdin/stdout pipes, exactly
as Claude Code runs it (newline-delimited JSON-RPC 2.0). CLAUDE_PHONE_FAKE
keeps everything hermetic: phonelib.ask() records to fake_asks.jsonl and
returns the scripted reply instead of touching Telegram.

Responses are read through a reader thread + queue so a hung server FAILS
the test instead of hanging the suite.
"""
import json
import queue
import signal
import subprocess
import sys
import threading
import time
import unittest

from tests.hook_util import REPO, HookSubprocessTestCase
from tests.util import FakeUrlopen, PhonelibTestCase
from lib import phonelib

SERVER = REPO / "mcp" / "server.py"


class McpServerTestCase(HookSubprocessTestCase):
    """Starts mcp/server.py and speaks line-delimited JSON-RPC to it."""

    def start_server(self, reply=None, fake=True, sid=None, extra_env=None):
        env = self.hook_env(reply=reply, fake=fake, extra_env=extra_env)
        env.pop("CLAUDE_SESSION_ID", None)
        if sid is not None:
            env["CLAUDE_SESSION_ID"] = sid
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=str(REPO), env=env)
        self.addCleanup(self._stop_server)
        self._q = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        return self.proc

    def _pump(self):
        for line in self.proc.stdout:
            self._q.put(line)
        self._q.put(None)  # EOF sentinel

    def _stop_server(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                pipe.close()
            except Exception:
                pass

    def send_raw(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def send(self, obj):
        self.send_raw((json.dumps(obj) + "\n").encode())

    def recv(self, timeout=10):
        try:
            line = self._q.get(timeout=timeout)
        except queue.Empty:
            self.fail(f"no response from server within {timeout}s "
                      f"(alive={self.proc.poll() is None})")
        if line is None:
            self.fail("server closed stdout before responding")
        return json.loads(line)

    def assert_no_response(self, grace=0.4):
        try:
            line = self._q.get(timeout=grace)
        except queue.Empty:
            return
        self.fail(f"unexpected server output: {line!r}")

    def initialize(self):
        self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                   "params": {"protocolVersion": "2024-11-05",
                              "capabilities": {},
                              "clientInfo": {"name": "test", "version": "0"}}})
        resp = self.recv()
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return resp

    def call_tool(self, name, arguments=None, rid=1):
        self.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments or {}}})
        return self.recv()

    def result_text(self, resp):
        """Unwrap a tools/call response into (text, is_error)."""
        self.assertNotIn("error", resp, resp)
        res = resp["result"]
        content = res["content"]
        self.assertEqual(len(content), 1, content)
        self.assertEqual(content[0]["type"], "text")
        return content[0]["text"], bool(res.get("isError", False))

    def recv_until_response(self, timeout=15):
        """Read lines until a response (carries an id) arrives.

        Returns (response, notifications-seen-before-it)."""
        notes = []
        deadline = time.monotonic() + timeout
        while True:
            msg = self.recv(timeout=max(0.1, deadline - time.monotonic()))
            if "id" in msg:
                return msg, notes
            notes.append(msg)

    def pending_files(self):
        d = phonelib.data_dir() / "pending"
        return list(d.glob("*.json")) if d.is_dir() else []


class TestHandshake(McpServerTestCase):
    def test_initialize_result_shape(self):
        self.start_server()
        self.send({"jsonrpc": "2.0", "id": 7, "method": "initialize",
                   "params": {"protocolVersion": "2024-11-05",
                              "capabilities": {},
                              "clientInfo": {"name": "t", "version": "0"}}})
        resp = self.recv()
        self.assertEqual(resp["jsonrpc"], "2.0")
        self.assertEqual(resp["id"], 7)
        self.assertNotIn("error", resp)
        r = resp["result"]
        self.assertEqual(r["protocolVersion"], "2024-11-05")
        self.assertEqual(r["serverInfo"]["name"], "claude-phone")
        self.assertEqual(r["serverInfo"]["version"], "0.1.0")
        self.assertIn("tools", r["capabilities"])

    def test_initialized_notification_gets_no_response(self):
        self.start_server()
        self.initialize()
        self.assert_no_response()

    def test_request_shaped_method_without_id_gets_no_response(self):
        # ANY message without an id is a notification: never answered,
        # even when the method would normally produce a result
        self.start_server()
        self.initialize()
        self.send({"jsonrpc": "2.0", "method": "tools/list"})
        self.assert_no_response()


class TestToolsList(McpServerTestCase):
    def test_lists_exactly_two_tools_with_schemas(self):
        self.start_server()
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        resp = self.recv()
        self.assertEqual(resp["id"], 2)
        tools = resp["result"]["tools"]
        self.assertEqual([t["name"] for t in tools],
                         ["ask_on_phone", "phone_status"])

        ask, status = tools
        self.assertIn("phone", ask["description"])
        schema = ask["inputSchema"]
        self.assertEqual(schema["type"], "object")
        self.assertEqual(schema["required"], ["question"])
        props = schema["properties"]
        self.assertEqual(props["question"]["type"], "string")
        self.assertEqual(props["options"]["type"], "array")
        self.assertEqual(props["options"]["items"], {"type": "string"})
        self.assertEqual(props["context"]["type"], "string")
        for p in props.values():
            self.assertIn("description", p)

        self.assertIn("phone mode", status["description"])
        self.assertEqual(status["inputSchema"],
                         {"type": "object", "properties": {}})


class TestAskOnPhone(McpServerTestCase):
    def test_reply_roundtrip_and_recorded_ask(self):
        self.enable("sess-A")
        self.start_server(reply="Option B", sid="sess-A")
        self.initialize()
        resp = self.call_tool("ask_on_phone", {
            "question": "Deploy now?",
            "options": ["Option A", "Option B"],
            "context": "CI is green."})
        text, is_error = self.result_text(resp)
        self.assertEqual(text, "The user replied: Option B")
        self.assertFalse(is_error)

        asks = self.asks()
        self.assertEqual(len(asks), 1)
        rec = asks[0]
        self.assertIn("Deploy now?", rec["text"])
        self.assertIn("[claude-phone]", rec["text"])  # project tag (cwd=REPO)
        self.assertIn("❓", rec["text"])
        # context precedes the question
        self.assertLess(rec["text"].index("CI is green."),
                        rec["text"].index("Deploy now?"))
        self.assertEqual(rec["options"], ["Option A", "Option B"])
        self.assertLessEqual(rec["timeout"], 480)
        self.assertEqual(rec["session"], "sess-A")

    def test_session_defaults_to_mcp_without_env(self):
        self.enable("whatever")
        self.start_server(reply="ok")
        self.initialize()
        self.call_tool("ask_on_phone", {"question": "q?"})
        self.assertEqual(self.asks()[0]["session"], "mcp")

    def test_timeout_capped_at_480_even_with_larger_config(self):
        self.enable("sess-A", reply_timeout=600)
        self.start_server(reply="ok", sid="sess-A")
        self.initialize()
        self.call_tool("ask_on_phone", {"question": "q?"})
        self.assertEqual(self.asks()[0]["timeout"], 480)

    def test_works_even_when_session_flag_off(self):
        # deliberate: configured but NOT enabled must still ask (the skill
        # gates usage; a /phone-on race must not surface a bogus failure)
        phonelib.save_config({"bot_token": "TOK", "chat_id": 42})
        self.start_server(reply="fine", sid="sess-A")
        self.initialize()
        text, is_error = self.result_text(
            self.call_tool("ask_on_phone", {"question": "q?"}))
        self.assertEqual(text, "The user replied: fine")
        self.assertFalse(is_error)

    def test_unconfigured_is_operational_error(self):
        self.start_server(reply="never used")
        self.initialize()
        text, is_error = self.result_text(
            self.call_tool("ask_on_phone", {"question": "q?"}))
        self.assertTrue(is_error)
        self.assertIn("not configured", text)
        self.assertEqual(self.asks(), [])  # no Telegram traffic attempted

    def test_paused_is_operational_error(self):
        self.enable("sess-A")
        phonelib.set_paused(True)
        self.start_server(reply="never used", sid="sess-A")
        self.initialize()
        text, is_error = self.result_text(
            self.call_tool("ask_on_phone", {"question": "q?"}))
        self.assertTrue(is_error)
        self.assertIn("paused", text)
        self.assertEqual(self.asks(), [])

    def test_no_reply_times_out_as_operational_error(self):
        self.enable("sess-A")
        # reply=None leaves CLAUDE_PHONE_FAKE_REPLY unset -> "__timeout__"
        self.start_server(sid="sess-A")
        self.initialize()
        text, is_error = self.result_text(
            self.call_tool("ask_on_phone", {"question": "q?"}))
        self.assertTrue(is_error)
        self.assertIn("No reply", text)
        self.assertIn("480", text)

    def test_missing_question_is_invalid_params(self):
        self.enable("sess-A")
        self.start_server(reply="never", sid="sess-A")
        self.initialize()
        resp = self.call_tool("ask_on_phone", {})
        self.assertEqual(resp["error"]["code"], -32602)
        self.assertEqual(resp["id"], 1)

    def test_empty_or_nonstring_question_is_invalid_params(self):
        self.enable("sess-A")
        self.start_server(reply="never", sid="sess-A")
        self.initialize()
        for rid, q in ((1, ""), (2, "   "), (3, 42)):
            resp = self.call_tool("ask_on_phone", {"question": q}, rid=rid)
            self.assertEqual(resp["error"]["code"], -32602, resp)
        self.assertEqual(self.asks(), [])

    def test_options_cleaned_before_sending(self):
        self.enable("sess-A")
        self.start_server(reply="ok", sid="sess-A")
        self.initialize()
        self.call_tool("ask_on_phone", {
            "question": "q?", "options": [" A ", "", 42, "B" * 100]})
        rec = self.asks()[0]
        self.assertEqual(rec["options"], ["A", "42", "B" * 64])

    def test_empty_options_list_treated_as_no_options(self):
        self.enable("sess-A")
        self.start_server(reply="ok", sid="sess-A")
        self.initialize()
        self.call_tool("ask_on_phone", {"question": "q?", "options": []})
        self.call_tool("ask_on_phone",
                       {"question": "q2?", "options": ["", "  "]}, rid=2)
        asks = self.asks()
        self.assertIsNone(asks[0]["options"])
        self.assertIsNone(asks[1]["options"])


class TestPhoneStatus(McpServerTestCase):
    def test_configured_enabled_status(self):
        self.enable("sess-S")
        self.start_server(sid="sess-S")
        self.initialize()
        text, is_error = self.result_text(self.call_tool("phone_status"))
        self.assertFalse(is_error)
        status = json.loads(text)
        self.assertIs(status["configured"], True)
        self.assertIs(status["enabled_for_session"], True)
        self.assertIs(status["paused"], False)
        self.assertEqual(status["session_id"], "sess-S")

    def test_paused_status(self):
        self.enable("sess-S")
        phonelib.set_paused(True)
        self.start_server(sid="sess-S")
        self.initialize()
        text, _ = self.result_text(self.call_tool("phone_status"))
        self.assertIs(json.loads(text)["paused"], True)

    def test_unconfigured_status_never_errors(self):
        self.start_server()
        self.initialize()
        text, is_error = self.result_text(self.call_tool("phone_status"))
        self.assertFalse(is_error)
        status = json.loads(text)
        self.assertIs(status["configured"], False)
        self.assertIs(status["enabled_for_session"], False)
        self.assertIs(status["paused"], False)
        self.assertEqual(status["session_id"], "mcp")


class TestProtocolErrors(McpServerTestCase):
    def test_unknown_tool_is_invalid_params(self):
        self.start_server()
        self.initialize()
        resp = self.call_tool("bogus_tool", {"x": 1}, rid=9)
        self.assertEqual(resp["error"]["code"], -32602)
        self.assertEqual(resp["id"], 9)

    def test_unknown_method_is_method_not_found(self):
        self.start_server()
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
        resp = self.recv()
        self.assertEqual(resp["error"]["code"], -32601)
        self.assertEqual(resp["id"], 3)

    def test_request_without_method_is_invalid_request(self):
        self.start_server()
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 4})
        resp = self.recv()
        self.assertEqual(resp["error"]["code"], -32600)
        self.assertEqual(resp["id"], 4)

    def test_garbage_lines_do_not_kill_the_server(self):
        self.start_server()
        self.send_raw(b"{{{ this is not json\n")
        self.send_raw(b"\n")
        self.send_raw(b"   \n")
        self.send_raw(b'"a bare json string"\n')
        self.send_raw(b"[1, 2, 3]\n")
        self.assert_no_response()  # nothing answerable in any of those
        resp = self.initialize()  # server must still be alive and correct
        self.assertEqual(resp["result"]["serverInfo"]["name"], "claude-phone")

    def test_invalid_utf8_line_survives(self):
        self.start_server()
        self.send_raw(b"\xff\xfe garbage \xff\n")
        self.assert_no_response()
        resp = self.initialize()
        self.assertIn("result", resp)


class TestLifecycle(McpServerTestCase):
    def test_eof_exits_zero(self):
        self.start_server()
        self.initialize()
        self.proc.stdin.close()
        self.assertEqual(self.proc.wait(timeout=5), 0)

    def test_two_sequential_tool_calls_one_process(self):
        self.enable("sess-A")
        self.start_server(reply="yes", sid="sess-A")
        self.initialize()
        r1 = self.call_tool("ask_on_phone", {"question": "first?"}, rid=1)
        self.assertEqual(r1["id"], 1)
        r2 = self.call_tool("ask_on_phone", {"question": "second?"}, rid=2)
        self.assertEqual(r2["id"], 2)
        text, _ = self.result_text(r2)
        self.assertEqual(text, "The user replied: yes")
        asks = self.asks()
        self.assertEqual(len(asks), 2)
        self.assertIn("first?", asks[0]["text"])
        self.assertIn("second?", asks[1]["text"])
        text3, _ = self.result_text(self.call_tool("phone_status", rid=3))
        self.assertIs(json.loads(text3)["configured"], True)


class TestSlicedWait(McpServerTestCase):
    """The 480s wait runs in short slices (CLAUDE_PHONE_SLICE overrides the
    slice length for tests; CLAUDE_PHONE_FAKE_DELAY makes the fake ask take
    real time) so the server can heartbeat, honor cancellation, and notice
    EOF mid-wait."""

    def test_progress_notifications_emitted_while_waiting(self):
        self.enable("sess-A")
        self.start_server(reply="Ship it", sid="sess-A",
                          extra_env={"CLAUDE_PHONE_FAKE_DELAY": "2",
                                     "CLAUDE_PHONE_SLICE": "0.3"})
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                   "params": {"name": "ask_on_phone",
                              "arguments": {"question": "go?"},
                              "_meta": {"progressToken": "tok-1"}}})
        resp, notes = self.recv_until_response()
        self.assertEqual(resp["id"], 11)
        text, is_error = self.result_text(resp)
        self.assertEqual(text, "The user replied: Ship it")
        self.assertFalse(is_error)

        progress = [n for n in notes
                    if n.get("method") == "notifications/progress"]
        self.assertGreaterEqual(len(progress), 1, notes)
        p = progress[0]["params"]
        self.assertEqual(p["progressToken"], "tok-1")
        self.assertEqual(p["total"], 480)
        self.assertGreater(p["progress"], 0)
        self.assertLess(p["progress"], p["total"])
        self.assertIn("Waiting for phone reply", p["message"])
        # progress must be monotonic across heartbeats
        values = [n["params"]["progress"] for n in progress]
        self.assertEqual(values, sorted(values))

    def test_no_progress_without_token(self):
        self.enable("sess-A")
        self.start_server(reply="ok", sid="sess-A",
                          extra_env={"CLAUDE_PHONE_FAKE_DELAY": "1",
                                     "CLAUDE_PHONE_SLICE": "0.2"})
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 12, "method": "tools/call",
                   "params": {"name": "ask_on_phone",
                              "arguments": {"question": "quiet?"}}})
        resp, notes = self.recv_until_response()
        self.assertEqual(resp["id"], 12)
        self.assertEqual(notes, [])  # no token -> no heartbeats

    def test_cancellation_mid_wait_sends_no_response_for_that_id(self):
        # MCP spec: receivers SHOULD NOT respond to cancelled requests (the
        # TS SDK logs unknown-id errors otherwise) — after the cancellation
        # NOTHING may be written for id 5; the next response on the wire
        # belongs to the next request
        self.enable("sess-A")
        self.start_server(reply="late", sid="sess-A",
                          extra_env={"CLAUDE_PHONE_FAKE_DELAY": "8",
                                     "CLAUDE_PHONE_SLICE": "0.2"})
        self.initialize()
        start = time.monotonic()
        self.send({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                   "params": {"name": "ask_on_phone",
                              "arguments": {"question": "slow?"}}})
        time.sleep(0.5)
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                   "params": {"requestId": 5, "reason": "user gave up"}})
        # the wait ends promptly (well before the 8s fake delay) and the
        # server serves the NEXT request without ever answering id 5
        self.send({"jsonrpc": "2.0", "id": 6, "method": "ping"})
        resp, notes = self.recv_until_response(timeout=6)
        elapsed = time.monotonic() - start
        self.assertEqual(resp["id"], 6, resp)  # id 5 was never answered
        self.assertEqual(notes, [])
        self.assertLess(elapsed, 5)
        # and no stray id-5 response follows later either
        self.assert_no_response(grace=1.0)
        # no pending request left to swallow a late reply
        self.assertEqual(self.pending_files(), [])

    def test_cancellation_for_other_id_is_ignored_mid_wait(self):
        self.enable("sess-A")
        self.start_server(reply="done", sid="sess-A",
                          extra_env={"CLAUDE_PHONE_FAKE_DELAY": "1.5",
                                     "CLAUDE_PHONE_SLICE": "0.2"})
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                   "params": {"name": "ask_on_phone",
                              "arguments": {"question": "q?"}}})
        time.sleep(0.4)
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                   "params": {"requestId": 999}})
        resp, _ = self.recv_until_response(timeout=10)
        text, is_error = self.result_text(resp)
        self.assertEqual(text, "The user replied: done")
        self.assertFalse(is_error)

    def test_eof_mid_wait_exits_quickly_and_cleans_up(self):
        self.enable("sess-A")
        # no scripted reply: the fake ask would block ~8s, but EOF must end
        # the wait within about one slice
        self.start_server(sid="sess-A",
                          extra_env={"CLAUDE_PHONE_FAKE_DELAY": "8",
                                     "CLAUDE_PHONE_SLICE": "0.2"})
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                   "params": {"name": "ask_on_phone",
                              "arguments": {"question": "q?"}}})
        time.sleep(0.4)
        start = time.monotonic()
        self.proc.stdin.close()
        self.assertEqual(self.proc.wait(timeout=5), 0)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.pending_files(), [])

    def test_request_arriving_mid_wait_is_served_after_in_order(self):
        # only cancellation acts early; other requests queue FIFO behind the
        # in-flight call and are answered once it completes
        self.enable("sess-A")
        self.start_server(reply="done", sid="sess-A",
                          extra_env={"CLAUDE_PHONE_FAKE_DELAY": "1.5",
                                     "CLAUDE_PHONE_SLICE": "0.2"})
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 20, "method": "tools/call",
                   "params": {"name": "ask_on_phone",
                              "arguments": {"question": "q?"}}})
        time.sleep(0.3)
        self.send({"jsonrpc": "2.0", "id": 21, "method": "ping"})
        resp1, _ = self.recv_until_response(timeout=10)
        self.assertEqual(resp1["id"], 20)
        resp2 = self.recv()
        self.assertEqual(resp2["id"], 21)
        self.assertEqual(resp2["result"], {})

    def test_ping_before_tool_call_regression(self):
        self.enable("sess-A")
        self.start_server(reply="ok", sid="sess-A")
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        resp = self.recv()
        self.assertEqual(resp["result"], {})
        text, _ = self.result_text(
            self.call_tool("ask_on_phone", {"question": "q?"}, rid=2))
        self.assertEqual(text, "The user replied: ok")


class TestSignals(McpServerTestCase):
    def test_sigint_exits_zero_with_clean_stderr(self):
        # Claude Code shutdown sends SIGINT then SIGTERM ~400ms later; the
        # SIGINT window must not produce a KeyboardInterrupt traceback/130
        self.start_server()
        self.initialize()
        self.proc.send_signal(signal.SIGINT)
        self.assertEqual(self.proc.wait(timeout=5), 0)
        self.assertEqual(self.proc.stderr.read(), b"")

    def test_sigint_mid_wait_exits_zero_with_clean_stderr(self):
        self.enable("sess-A")
        self.start_server(sid="sess-A",
                          extra_env={"CLAUDE_PHONE_FAKE_DELAY": "8",
                                     "CLAUDE_PHONE_SLICE": "0.2"})
        self.initialize()
        self.send({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                   "params": {"name": "ask_on_phone",
                              "arguments": {"question": "q?"}}})
        time.sleep(0.4)
        self.proc.send_signal(signal.SIGINT)
        self.assertEqual(self.proc.wait(timeout=5), 0)
        self.assertEqual(self.proc.stderr.read(), b"")


class TestPhonelibSlicePrimitives(PhonelibTestCase):
    """The phonelib pieces the sliced wait is built from, exercised on the
    REAL broker path (FakeUrlopen transport, no fake seam)."""

    def setUp(self):
        super().setUp()
        from tests.test_broker import configure
        self.cfg = configure()
        self.fake = FakeUrlopen()
        self.tg = phonelib.Telegram("TOK", urlopen=self.fake)

    def pending_files(self):
        d = phonelib.data_dir() / "pending"
        return list(d.glob("*.json")) if d.is_dir() else []

    def test_send_question_returns_rid_and_registers_pending(self):
        self.fake.script["sendMessage"] = [{"message_id": 42}]
        rid = phonelib.send_question("s1", "pick", options=["A", "B"],
                                     timeout=30, cfg=self.cfg, tg=self.tg)
        self.assertIsNotNone(rid)
        files = self.pending_files()
        self.assertEqual(len(files), 1)
        entry = json.loads(files[0].read_text())
        self.assertEqual(entry["id"], rid)
        self.assertEqual(entry["message_id"], 42)
        self.assertEqual(entry["options"], ["A", "B"])
        # message format identical to ask()'s: numbered options + hint
        sent = next(c for c in self.fake.calls if c[0] == "sendMessage")
        self.assertIn("1. A", sent[1]["text"])
        self.assertIn("2. B", sent[1]["text"])
        self.assertIn("Tap a button", sent[1]["text"])

    def test_send_question_failure_returns_none_and_cleans_pending(self):
        self.fake.script["sendMessage"] = [
            phonelib.TelegramError("sendMessage: boom")]
        rid = phonelib.send_question("s1", "q?", timeout=5,
                                     cfg=self.cfg, tg=self.tg)
        self.assertIsNone(rid)
        self.assertEqual(self.pending_files(), [])
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("ask send", log)

    def test_wait_cleanup_false_keeps_pending_across_slices(self):
        self.fake.script["sendMessage"] = [{"message_id": 7}]
        rid = phonelib.send_question("s1", "q?", timeout=30,
                                     cfg=self.cfg, tg=self.tg)
        # slice 1: no reply yet — the pending must SURVIVE the timeout so a
        # later slice (same rid) can still receive the reply
        out = phonelib.wait_for_reply(rid, 0.3, cfg=self.cfg, tg=self.tg,
                                      cleanup=False)
        self.assertIsNone(out)
        self.assertEqual(len(self.pending_files()), 1)
        # reply lands between slices; slice 2 picks it up
        from tests.test_broker import upd_message
        self.fake.script["getUpdates"] = [[upd_message(1, 100, "yes do it")]]
        out = phonelib.wait_for_reply(rid, 5, cfg=self.cfg, tg=self.tg,
                                      cleanup=False)
        self.assertEqual(out, "yes do it")
        self.assertEqual(self.pending_files(), [])

    def test_wait_default_cleanup_still_removes_pending_on_timeout(self):
        self.fake.script["sendMessage"] = [{"message_id": 7}]
        rid = phonelib.send_question("s1", "q?", timeout=30,
                                     cfg=self.cfg, tg=self.tg)
        out = phonelib.wait_for_reply(rid, 0.3, cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertEqual(self.pending_files(), [])

    def test_mid_wait_cancellation_withdraws_pending_and_drops_late_reply(self):
        # REAL broker path (send_question + _BrokerWait + _sliced_wait), no
        # fake seam: a cancellation between slices must remove the pending
        # file, and a reply routed afterwards must be unroutable (no inbox
        # entry) instead of being handed to a withdrawn question.
        import os
        import urllib.request
        from mcp import server
        # _BrokerWait's wait_for_reply slices construct their own Telegram
        # client; point the module-level urlopen at the scripted fake so the
        # whole path stays hermetic (getUpdates unscripted -> always [])
        orig = urllib.request.urlopen
        urllib.request.urlopen = self.fake
        self.addCleanup(setattr, urllib.request, "urlopen", orig)
        os.environ["CLAUDE_PHONE_SLICE"] = "0.1"
        self.addCleanup(os.environ.pop, "CLAUDE_PHONE_SLICE", None)

        self.fake.script["sendMessage"] = [{"message_id": 9}]
        rid = phonelib.send_question("s1", "q?", options=["A", "B"],
                                     timeout=30, cfg=self.cfg, tg=self.tg)
        self.assertIsNotNone(rid)
        self.assertEqual(len(self.pending_files()), 1)

        class CancelCtx:
            """Reports a cancellation for the in-flight id at the first
            between-slice check; never EOF, never writes."""
            def take_cancellation(self, req_id):
                return True

            def eof_seen(self):
                return False

            def write(self, obj):
                raise AssertionError("nothing may be written mid-cancel")

        waiter = server._BrokerWait(rid, self.cfg)
        outcome, reply = server._sliced_wait(waiter, 30, ctx=CancelCtx(),
                                             req_id=5)
        self.assertEqual(outcome, "cancelled")
        self.assertIsNone(reply)
        self.assertEqual(self.pending_files(), [])  # withdrawn

        # a reply routed after the withdrawal produces NO inbox entry
        from tests.test_broker import upd_message
        phonelib.route_update(upd_message(1, 100, "too late"),
                              self.cfg, self.tg)
        inbox = phonelib.data_dir() / "inbox"
        self.assertEqual(list(inbox.glob("*.json")) if inbox.is_dir() else [],
                         [])

    def test_fake_delay_seam_sleeps_before_reply(self):
        import os
        os.environ["CLAUDE_PHONE_FAKE"] = "1"
        os.environ["CLAUDE_PHONE_FAKE_REPLY"] = "hi"
        os.environ["CLAUDE_PHONE_FAKE_DELAY"] = "0.5"
        self.addCleanup(os.environ.pop, "CLAUDE_PHONE_FAKE", None)
        self.addCleanup(os.environ.pop, "CLAUDE_PHONE_FAKE_REPLY", None)
        self.addCleanup(os.environ.pop, "CLAUDE_PHONE_FAKE_DELAY", None)
        start = time.monotonic()
        out = phonelib.ask("s1", "q?")
        self.assertEqual(out, "hi")
        self.assertGreaterEqual(time.monotonic() - start, 0.45)


class TestImportable(unittest.TestCase):
    """server.py doubles as a module (helpers unit-tested here)."""

    def test_clean_options_helper(self):
        from mcp import server
        self.assertEqual(server._clean_options([" A ", "", 42, "B" * 100]),
                         ["A", "42", "B" * 64])
        self.assertIsNone(server._clean_options([]))
        self.assertIsNone(server._clean_options(["", "   "]))
        self.assertIsNone(server._clean_options(None))
        # more than 10 survive cleaning -> capped to 10
        self.assertEqual(len(server._clean_options([str(i) for i in range(15)])),
                         10)


if __name__ == "__main__":
    unittest.main()
