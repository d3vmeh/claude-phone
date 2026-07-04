import json, os, time
from pathlib import Path
from tests.util import PhonelibTestCase, FakeUrlopen
from tests.test_broker import configure, upd_message, upd_callback
from lib import phonelib


class LazyFake(FakeUrlopen):
    """FakeUrlopen whose scripted entries may be callables.

    ask() creates its rid internally, so a test can't know the callback_data
    up front. A callable script entry is resolved at request time with the
    fake itself as argument, letting the test build the getUpdates payload
    from the already-recorded sendMessage call.
    """
    def __call__(self, req, timeout=None):
        method = req.full_url.rsplit("/", 1)[-1]
        queue = self.script.get(method, [])
        if queue and callable(queue[0]):
            queue[0] = queue[0](self)
        return super().__call__(req, timeout=timeout)


class AskTestCase(PhonelibTestCase):
    def setUp(self):
        super().setUp()
        self.cfg = configure()
        self.fake = LazyFake()
        self.tg = phonelib.Telegram("TOK", urlopen=self.fake)

    def pending_files(self):
        d = phonelib.data_dir() / "pending"
        return list(d.glob("*.json")) if d.is_dir() else []

    def sent(self, method="sendMessage"):
        return [c for c in self.fake.calls if c[0] == method]


class TestAsk(AskTestCase):
    def test_options_flow_button_tap_returns_label(self):
        def tap_first(fake):
            send = next(c for c in fake.calls if c[0] == "sendMessage")
            kb = json.loads(send[1]["reply_markup"])
            data = kb["inline_keyboard"][0][0]["callback_data"]
            return [upd_callback(1, 100, data)]

        self.fake.script["sendMessage"] = [{"message_id": 42}]
        self.fake.script["getUpdates"] = [tap_first]
        out = phonelib.ask("s1", "Deploy to prod?", options=["Yes", "No"],
                           timeout=10, cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "Yes")
        send = self.sent()[0]
        self.assertIn("Deploy to prod?", send[1]["text"])
        self.assertIn("1. Yes", send[1]["text"])
        self.assertIn("2. No", send[1]["text"])
        kb = json.loads(send[1]["reply_markup"])
        first = kb["inline_keyboard"][0][0]
        rid, sep, idx = first["callback_data"].partition(":")
        self.assertEqual(sep, ":")
        self.assertEqual(idx, "0")
        self.assertTrue(rid.isalnum() and len(rid) == 10)
        self.assertEqual(first["text"], "Yes")
        second = kb["inline_keyboard"][0][1]
        self.assertEqual(second["callback_data"], f"{rid}:1")

    def test_free_text_flow(self):
        self.fake.script["sendMessage"] = [{"message_id": 7}]
        self.fake.script["getUpdates"] = [[upd_message(1, 100, "go ahead")]]
        out = phonelib.ask("s1", "Anything else?", timeout=10,
                           cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "go ahead")
        self.assertNotIn("reply_markup", self.sent()[0][1])

    def test_send_failure_returns_none_and_cleans_pending(self):
        self.fake.script["sendMessage"] = [
            phonelib.TelegramError("sendMessage: boom")]
        out = phonelib.ask("s1", "hello?", options=["A"], timeout=5,
                           cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertEqual(self.pending_files(), [])
        self.assertEqual(self.sent("getUpdates"), [])
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("ask send", log)

    def test_timeout_returns_none_and_cleans_pending(self):
        self.fake.script["sendMessage"] = [{"message_id": 9}]
        # getUpdates unscripted -> always []
        out = phonelib.ask("s1", "still there?", timeout=2,
                           cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertEqual(self.pending_files(), [])

    def test_message_id_set_before_waiting_enables_reply_to_routing(self):
        def reply_with_decoy(fake):
            # backdate ask's pending, then register a NEWER decoy request:
            # only reply_to routing via the stored message_id can now hit
            # ask's request; the newest-pending fallback would pick the decoy
            for f in (phonelib.data_dir() / "pending").glob("*.json"):
                e = json.loads(f.read_text())
                e["created"] -= 5
                f.write_text(json.dumps(e))
            phonelib.new_request("decoy", message_id=99)
            return [upd_message(1, 100, "targeted", reply_to=42)]

        self.fake.script["sendMessage"] = [{"message_id": 42}]
        self.fake.script["getUpdates"] = [reply_with_decoy]
        out = phonelib.ask("s1", "pick me", timeout=5,
                           cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "targeted")

    def test_ask_stamps_per_request_expiry(self):
        # ask's pending must carry its resolved timeout as an expiry so a
        # foreign process's shorter reply_timeout cannot prune it mid-wait
        seen = {}

        def capture(fake):
            f = next(iter((phonelib.data_dir() / "pending").glob("*.json")))
            seen.update(json.loads(f.read_text()))
            return [upd_message(1, 100, "ok")]

        self.fake.script["sendMessage"] = [{"message_id": 1}]
        self.fake.script["getUpdates"] = [capture]
        out = phonelib.ask("s1", "q?", timeout=10, cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "ok")
        self.assertAlmostEqual(seen["expires"], seen["created"] + 10, delta=1)

    def test_timeout_zero_is_honored_not_upgraded_to_default(self):
        # an explicit 0 means "immediate deadline", not cfg["reply_timeout"]
        self.fake.script["sendMessage"] = [{"message_id": 9}]
        cfg = dict(self.cfg)
        cfg["reply_timeout"] = 3  # buggy fallback would wait ~3s
        start = time.time()
        out = phonelib.ask("s1", "quick?", timeout=0, cfg=cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertLess(time.time() - start, 1.5)
        self.assertEqual(self.pending_files(), [])


class TestNotify(AskTestCase):
    def test_success_sends_message(self):
        self.fake.script["sendMessage"] = [{"message_id": 3}]
        phonelib.notify("build done", cfg=self.cfg, tg=self.tg)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.sent()[0][1]["text"], "build done")

    def test_http_timeout_param_flows_to_the_wire(self):
        # post_tool_failure passes _http_timeout=10 so a failure alert can
        # never stall a turn for the default 40s if the hook runs sync
        # ("async" is not a documented hooks.json field)
        self.fake.script["sendMessage"] = [{"message_id": 3}]
        phonelib.notify("alert", cfg=self.cfg, tg=self.tg, _http_timeout=10)
        self.assertEqual(self.fake.timeouts, [10])

    def test_default_http_timeout_is_40(self):
        self.fake.script["sendMessage"] = [{"message_id": 3}]
        phonelib.notify("hi", cfg=self.cfg, tg=self.tg)
        self.assertEqual(self.fake.timeouts, [40])

    def test_failure_does_not_raise_and_logs(self):
        self.fake.script["sendMessage"] = [
            phonelib.TelegramError("sendMessage: down")]
        phonelib.notify("build done", cfg=self.cfg, tg=self.tg)  # must not raise
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("notify", log)

    def test_poisoned_config_does_not_raise(self):
        # valid-JSON-non-dict config: notify resolves cfg itself and must
        # still fail open (defaults leave chat_id unset -> send skipped
        # cleanly, no network, never a raise)
        (phonelib.data_dir() / "config.json").write_text("[1,2,3]")
        phonelib.notify("hi", tg=self.tg)  # must not raise
        self.assertEqual(self.sent(), [])
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertTrue("notify" in log or "config.json" in log)


class TestProjectTag(PhonelibTestCase):
    def test_explicit_path(self):
        self.assertEqual(phonelib.project_tag("/home/x/myproj"), "[myproj]")

    def test_defaults_to_cwd_basename(self):
        self.assertEqual(phonelib.project_tag(),
                         f"[{Path(os.getcwd()).name}]")

    def test_non_string_input_returns_placeholder(self):
        self.assertEqual(phonelib.project_tag(123), "[?]")  # must not raise


class TestLastAssistantText(PhonelibTestCase):
    def transcript(self, lines):
        p = Path(self._tmp.name) / "transcript.jsonl"
        p.write_text("\n".join(lines) + "\n")
        return p

    def test_returns_last_assistant_text_blocks(self):
        p = self.transcript([
            json.dumps({"type": "user",
                        "message": {"content": [{"type": "text", "text": "hi"}]}}),
            json.dumps({"type": "assistant",
                        "message": {"content": [{"type": "text", "text": "first"}]}}),
            "this is not json {",
            json.dumps([1, 2, 3]),
            json.dumps({"type": "assistant", "message": "not a dict"}),
            json.dumps({"type": "assistant",
                        "message": {"content": [{"type": "text", "text": 5}]}}),
            json.dumps({"type": "assistant", "message": {"content": "str"}}),
            json.dumps({"type": "assistant",
                        "message": {"content": [
                            {"type": "text", "text": "final answer"},
                            {"type": "tool_use", "name": "Bash", "input": {}}]}}),
        ])
        self.assertEqual(phonelib.last_assistant_text(p), "final answer")

    def test_plain_string_content_is_treated_as_the_text(self):
        # some transcript modes store message.content as a plain string
        # rather than a block list; it must count as the assistant text
        p = self.transcript([
            json.dumps({"type": "assistant",
                        "message": {"content": [{"type": "text",
                                                 "text": "older"}]}}),
            json.dumps({"type": "assistant",
                        "message": {"content": "string mode summary"}}),
        ])
        self.assertEqual(phonelib.last_assistant_text(p),
                         "string mode summary")

    def test_empty_string_content_does_not_clobber_previous(self):
        p = self.transcript([
            json.dumps({"type": "assistant",
                        "message": {"content": "real"}}),
            json.dumps({"type": "assistant", "message": {"content": ""}}),
        ])
        self.assertEqual(phonelib.last_assistant_text(p), "real")

    def test_max_chars_truncation(self):
        p = self.transcript([
            json.dumps({"type": "assistant",
                        "message": {"content": [{"type": "text",
                                                 "text": "x" * 2000}]}}),
        ])
        self.assertEqual(len(phonelib.last_assistant_text(p)), 800)
        self.assertEqual(phonelib.last_assistant_text(p, max_chars=10), "x" * 10)

    def test_empty_text_block_does_not_clobber_previous(self):
        # a later assistant entry whose only text block is "" (common while
        # streaming into a tool_use) must not wipe the last real text
        p = self.transcript([
            json.dumps({"type": "assistant",
                        "message": {"content": [{"type": "text", "text": "real"}]}}),
            json.dumps({"type": "assistant",
                        "message": {"content": [
                            {"type": "text", "text": ""},
                            {"type": "tool_use", "name": "Bash", "input": {}}]}}),
        ])
        self.assertEqual(phonelib.last_assistant_text(p), "real")

    def test_assistant_entry_without_text_blocks_keeps_previous(self):
        p = self.transcript([
            json.dumps({"type": "assistant",
                        "message": {"content": [{"type": "text", "text": "keep me"}]}}),
            json.dumps({"type": "assistant",
                        "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}),
        ])
        self.assertEqual(phonelib.last_assistant_text(p), "keep me")

    def test_non_path_inputs_return_empty_without_touching_fds(self):
        # open(True) means open(fd 1): iterating fails, but the context
        # manager CLOSES stdout on exit — the guard must reject non-path
        # inputs before any open happens
        import sys
        for bad in (True, 1, None, 0, ["x"], {"p": 1}):
            with self.subTest(bad=bad):
                self.assertEqual(phonelib.last_assistant_text(bad), "")
        os.fstat(sys.stdout.fileno())  # stdout fd still alive
        sys.stdout.flush()             # and still usable
        self.assertEqual(
            phonelib.last_assistant_text(Path(self._tmp.name) / "nope.jsonl"), "")

    def test_binary_garbage_returns_empty(self):
        p = Path(self._tmp.name) / "garbage.jsonl"
        p.write_bytes(b"\xff\xfe\x00\x01" * 50)
        self.assertEqual(phonelib.last_assistant_text(p), "")
