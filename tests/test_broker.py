import fcntl, json, threading, time
from tests.util import PhonelibTestCase, FakeUrlopen
from lib import phonelib

def configure(chat_id=100):
    cfg = phonelib.load_config()
    cfg["bot_token"], cfg["chat_id"] = "TOK", chat_id
    phonelib.save_config(cfg)
    return phonelib.load_config()

def upd_message(uid, chat, text, reply_to=None):
    m = {"message_id": uid + 1000, "chat": {"id": chat}, "text": text}
    if reply_to is not None:
        m["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": uid, "message": m}

def upd_callback(uid, chat, data):
    return {"update_id": uid,
            "callback_query": {"id": f"cb{uid}", "data": data,
                               "message": {"chat": {"id": chat}},
                               "from": {"id": chat}}}

def backdate(rid, secs):
    f = phonelib.data_dir() / "pending" / f"{rid}.json"
    e = json.loads(f.read_text())
    e["created"] -= secs
    f.write_text(json.dumps(e))

class BrokerTestCase(PhonelibTestCase):
    def setUp(self):
        super().setUp()
        self.cfg = configure()
        self.fake = FakeUrlopen()
        self.tg = phonelib.Telegram("TOK", urlopen=self.fake)

    def inbox_text(self, rid):
        f = phonelib.data_dir() / "inbox" / f"{rid}.json"
        return json.loads(f.read_text())["text"] if f.exists() else None

    def pending_exists(self, rid):
        return (phonelib.data_dir() / "pending" / f"{rid}.json").exists()

class TestRouting(BrokerTestCase):
    def test_callback_selects_option_and_answers(self):
        rid = phonelib.new_request("s1", options=["Allow", "Deny"], message_id=5)
        self.fake.script["answerCallbackQuery"] = [True]
        phonelib.route_update(upd_callback(1, 100, f"{rid}:1"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid), "Deny")
        self.assertFalse(self.pending_exists(rid))
        self.assertIn("answerCallbackQuery", [c[0] for c in self.fake.calls])

    def test_callback_out_of_range_idx_delivers_raw(self):
        rid = phonelib.new_request("s1", options=["Allow", "Deny"])
        self.fake.script["answerCallbackQuery"] = [True]
        phonelib.route_update(upd_callback(1, 100, f"{rid}:7"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid), "7")
        self.assertFalse(self.pending_exists(rid))

    def test_free_text_routes_to_newest_pending(self):
        rid_old = phonelib.new_request("s1")
        rid_new = phonelib.new_request("s2")
        backdate(rid_old, 10)
        phonelib.route_update(upd_message(2, 100, "hello there"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid_new), "hello there")
        self.assertIsNone(self.inbox_text(rid_old))
        self.assertTrue(self.pending_exists(rid_old))

    def test_numeric_text_with_options_selects_label(self):
        rid = phonelib.new_request("s1", options=["Yes", "No"])
        phonelib.route_update(upd_message(3, 100, "2"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid), "No")

    def test_numeric_text_without_options_delivers_raw(self):
        rid = phonelib.new_request("s1")
        phonelib.route_update(upd_message(3, 100, "2"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid), "2")

    def test_reply_to_routes_to_matching_older_pending(self):
        rid_old = phonelib.new_request("s1", message_id=11)
        rid_new = phonelib.new_request("s2", message_id=22)
        backdate(rid_old, 10)
        phonelib.route_update(upd_message(4, 100, "for the old one", reply_to=11),
                              self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid_old), "for the old one")
        self.assertIsNone(self.inbox_text(rid_new))
        self.assertTrue(self.pending_exists(rid_new))

    def test_untrusted_message_and_callback_fully_ignored(self):
        rid = phonelib.new_request("s1", options=["Yes", "No"])
        phonelib.route_update(upd_message(5, 999, "/pause"), self.cfg, self.tg)
        phonelib.route_update(upd_message(6, 999, "1"), self.cfg, self.tg)
        phonelib.route_update(upd_callback(7, 999, f"{rid}:0"), self.cfg, self.tg)
        self.assertFalse(phonelib.is_paused())
        self.assertIsNone(self.inbox_text(rid))
        self.assertTrue(self.pending_exists(rid))
        self.assertEqual(self.fake.calls, [])

    def test_pause_and_resume_commands(self):
        self.fake.script["sendMessage"] = [{"message_id": 1}, {"message_id": 2}]
        phonelib.route_update(upd_message(8, 100, "/PAUSE"), self.cfg, self.tg)
        self.assertTrue(phonelib.is_paused())
        phonelib.route_update(upd_message(9, 100, "/resume"), self.cfg, self.tg)
        self.assertFalse(phonelib.is_paused())
        sends = [c for c in self.fake.calls if c[0] == "sendMessage"]
        self.assertEqual(len(sends), 2)

class TestWaitForReply(BrokerTestCase):
    def test_end_to_end_numeric_reply(self):
        rid = phonelib.new_request("s1", options=["Yes", "No"], message_id=1)
        self.fake.script["getUpdates"] = [[upd_message(1, 100, "2")]]
        out = phonelib.wait_for_reply(rid, 10, cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "No")
        self.assertEqual((phonelib.data_dir() / "offset").read_text(), "1")

    def test_timeout_returns_none_and_cleans_pending(self):
        rid = phonelib.new_request("s1")
        out = phonelib.wait_for_reply(rid, 2, cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertFalse(self.pending_exists(rid))

    def test_lock_contention_non_holder_does_not_poll(self):
        rid = phonelib.new_request("s1")
        lock_path = phonelib.data_dir() / "poll.lock"
        acquired = threading.Event()
        release = threading.Event()

        def holder():
            with open(lock_path, "w") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                acquired.set()
                time.sleep(1.0)
                (phonelib.data_dir() / "inbox").mkdir(exist_ok=True)
                (phonelib.data_dir() / "inbox" / f"{rid}.json").write_text(
                    json.dumps({"text": "from-holder"}))
                # keep the lock until the waiter has returned so it can
                # never become the poller during this test
                release.wait(15)
                fcntl.flock(f, fcntl.LOCK_UN)

        t = threading.Thread(target=holder)
        t.start()
        self.assertTrue(acquired.wait(5))
        try:
            out = phonelib.wait_for_reply(rid, 10, cfg=self.cfg, tg=self.tg)
        finally:
            release.set()
            t.join()
        self.assertEqual(out, "from-holder")
        self.assertEqual([c for c in self.fake.calls if c[0] == "getUpdates"], [])

    def test_telegram_error_logged_and_survived(self):
        rid = phonelib.new_request("s1")
        self.fake.script["getUpdates"] = [
            phonelib.TelegramError("getUpdates: boom")]
        out = phonelib.wait_for_reply(rid, 2, cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertFalse(self.pending_exists(rid))
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("getUpdates", log)

    def test_429_respects_retry_after_then_recovers(self):
        rid = phonelib.new_request("s1")
        self.fake.script["getUpdates"] = [
            phonelib.TelegramError("getUpdates: flood", code=429, retry_after=1),
            [upd_message(1, 100, "answer")]]
        start = time.time()
        out = phonelib.wait_for_reply(rid, 8, cfg=self.cfg, tg=self.tg)
        elapsed = time.time() - start
        self.assertEqual(out, "answer")
        self.assertGreaterEqual(elapsed, 1.0)
        self.assertLess(elapsed, 8.0)
        self.assertEqual(len([c for c in self.fake.calls
                              if c[0] == "getUpdates"]), 2)

    def test_offset_only_moves_forward(self):
        (phonelib.data_dir() / "offset").write_text("5")
        rid = phonelib.new_request("s1")
        self.fake.script["getUpdates"] = [[upd_message(3, 100, "hi")]]
        out = phonelib.wait_for_reply(rid, 10, cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "hi")
        self.assertEqual((phonelib.data_dir() / "offset").read_text(), "5")
        self.assertEqual(self.fake.calls[0][1]["offset"], "6")

    def test_ignored_updates_still_consumed(self):
        rid = phonelib.new_request("s1")
        self.fake.script["getUpdates"] = [[upd_message(9, 999, "stranger")]]
        out = phonelib.wait_for_reply(rid, 2, cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertIsNone(self.inbox_text(rid))
        self.assertEqual((phonelib.data_dir() / "offset").read_text(), "9")

class TestPruneStale(BrokerTestCase):
    def test_prunes_old_pending_and_old_sessions(self):
        rid_old = phonelib.new_request("s1")
        rid_new = phonelib.new_request("s2")
        backdate(rid_old, 3000)  # > 2 * reply_timeout (1080s)
        phonelib.set_enabled("fresh", True)
        phonelib.set_enabled(None, True)  # _global.json
        sess_dir = phonelib.data_dir() / "sessions"
        (sess_dir / "sess-old.json").write_text(
            json.dumps({"enabled": True, "ts": time.time() - 8 * 86400}))
        phonelib.prune_stale(self.cfg)
        self.assertFalse(self.pending_exists(rid_old))
        self.assertTrue(self.pending_exists(rid_new))
        self.assertFalse((sess_dir / "sess-old.json").exists())
        self.assertTrue((sess_dir / "sess-fresh.json").exists())
        self.assertTrue((sess_dir / "_global.json").exists())
