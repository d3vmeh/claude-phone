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
import subprocess
import sys
import threading
import unittest

from tests.hook_util import REPO, HookSubprocessTestCase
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
