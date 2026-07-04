import fcntl, hashlib, io, json, os, threading, time, urllib.error
from tests.util import PhonelibTestCase, FakeUrlopen
from lib import phonelib

def seed_offset_token(token="TOK"):
    """Bind the persisted offset to `token` so it is not reset on poll."""
    (phonelib.data_dir() / "offset.token").write_text(
        hashlib.sha256(token.encode()).hexdigest()[:12])

def configure(chat_id=100):
    cfg = phonelib.load_config()
    cfg["bot_token"], cfg["chat_id"] = "TOK", chat_id
    phonelib.save_config(cfg)
    return phonelib.load_config()

def upd_message(uid, chat, text, reply_to=None, date=None):
    m = {"message_id": uid + 1000, "chat": {"id": chat}, "text": text,
         "date": int(time.time() if date is None else date)}
    if reply_to is not None:
        m["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": uid, "message": m}

def upd_callback(uid, chat, data):
    return {"update_id": uid,
            "callback_query": {"id": f"cb{uid}", "data": data,
                               "message": {"chat": {"id": chat}},
                               "from": {"id": chat}}}

def backdate(rid, secs):
    """Shift a pending back in time (created and, when set, expires)."""
    f = phonelib.data_dir() / "pending" / f"{rid}.json"
    e = json.loads(f.read_text())
    e["created"] -= secs
    if isinstance(e.get("expires"), (int, float)):
        e["expires"] -= secs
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
        rid_old = phonelib.new_request("s1", message_id=1)
        rid_new = phonelib.new_request("s2", message_id=2)
        backdate(rid_old, 10)
        phonelib.route_update(upd_message(2, 100, "hello there"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid_new), "hello there")
        self.assertIsNone(self.inbox_text(rid_old))
        self.assertTrue(self.pending_exists(rid_old))

    def test_free_text_ignores_undelivered_pending(self):
        # a pending whose sendMessage has not completed (message_id unset)
        # is invisible on the phone: fresh free text must route to the
        # newest DELIVERED question instead
        rid_a = phonelib.new_request("a", message_id=11)
        backdate(rid_a, 10)
        rid_b = phonelib.new_request("b")  # newer, but not yet delivered
        phonelib.route_update(upd_message(1, 100, "answer A"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid_a), "answer A")
        self.assertIsNone(self.inbox_text(rid_b))
        self.assertTrue(self.pending_exists(rid_b))
        # once B's message hits the phone, it becomes the eligible target
        phonelib.set_request_message_id(rid_b, 22)
        phonelib.route_update(upd_message(2, 100, "answer B"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid_b), "answer B")

    def test_free_text_dropped_when_no_delivered_pending(self):
        rid = phonelib.new_request("a")
        phonelib.route_update(upd_message(1, 100, "hello"), self.cfg, self.tg)
        self.assertIsNone(self.inbox_text(rid))
        self.assertTrue(self.pending_exists(rid))

    def test_numeric_text_with_options_selects_label(self):
        rid = phonelib.new_request("s1", options=["Yes", "No"], message_id=1)
        phonelib.route_update(upd_message(3, 100, "2"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid), "No")

    def test_numeric_text_without_options_delivers_raw(self):
        rid = phonelib.new_request("s1", message_id=1)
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

    def test_fresh_message_delivered(self):
        rid = phonelib.new_request("s1", message_id=1)
        phonelib.route_update(upd_message(1, 100, "yo"), self.cfg, self.tg)
        self.assertEqual(self.inbox_text(rid), "yo")

    def test_pause_with_bot_username_suffix(self):
        self.fake.script["sendMessage"] = [{"message_id": 1}]
        phonelib.route_update(upd_message(8, 100, "/pause@devmehbot"),
                              self.cfg, self.tg)
        self.assertTrue(phonelib.is_paused())

    def test_unknown_command_not_delivered_and_answered(self):
        # "/resune" (typo of /resume) must never become the answer to a
        # live prompt; the user gets a heads-up instead
        rid = phonelib.new_request("s1", options=["Allow", "Deny"], message_id=1)
        self.fake.script["sendMessage"] = [{"message_id": 2}]
        phonelib.route_update(upd_message(1, 100, "/resune"), self.cfg, self.tg)
        self.assertIsNone(self.inbox_text(rid))
        self.assertTrue(self.pending_exists(rid))
        sends = [c for c in self.fake.calls if c[0] == "sendMessage"]
        self.assertEqual(len(sends), 1)
        self.assertIn("Unknown command", sends[0][1]["text"])

    def test_pause_with_trailing_args_still_pauses(self):
        # the command token is split()[0]; trailing words are ignored
        self.fake.script["sendMessage"] = [{"message_id": 1}]
        phonelib.route_update(upd_message(8, 100, "/pause now"), self.cfg, self.tg)
        self.assertTrue(phonelib.is_paused())

    def test_stale_backdated_pause_ignored(self):
        # a backlog /pause (e.g. redelivered after an offset reset) must not
        # silence notifications long after it was sent
        phonelib.route_update(
            upd_message(8, 100, "/pause", date=time.time() - 86000),
            self.cfg, self.tg)
        self.assertFalse(phonelib.is_paused())
        self.assertEqual(self.fake.calls, [])

    def test_stale_command_drop_logged_once_per_process(self):
        # a clock >10min ahead makes every command look stale; that must be
        # diagnosable, but with one line per process, not one per command
        for uid in (8, 9):
            phonelib.route_update(
                upd_message(uid, 100, "/pause", date=time.time() - 86000),
                self.cfg, self.tg)
        self.assertFalse(phonelib.is_paused())
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertEqual(log.count("command dropped"), 1)
        self.assertIn("clock", log)

    def test_date_guard_drop_logged_once_per_process(self):
        rid = phonelib.new_request("s1", options=["Allow", "Deny"], message_id=1)
        for uid in (1, 2):  # two skewed drops, one diagnostic
            phonelib.route_update(
                upd_message(uid, 100, "Allow", date=time.time() - 6),
                self.cfg, self.tg)
        self.assertIsNone(self.inbox_text(rid))
        self.assertTrue(self.pending_exists(rid))
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertEqual(log.count("reply dropped"), 1)
        self.assertIn("clock skew", log)

    def test_string_chat_id_from_config_routes_end_to_end(self):
        # config.json written with chat_id "100" (string) must still match
        # Telegram's integer chat ids
        (phonelib.data_dir() / "config.json").write_text(json.dumps(
            {"bot_token": "TOK", "chat_id": "100"}))
        cfg = phonelib.load_config()
        rid = phonelib.new_request("s1", message_id=1)
        phonelib.route_update(upd_message(1, 100, "the answer"), cfg, self.tg)
        self.assertEqual(self.inbox_text(rid), "the answer")

    def test_pause_and_resume_commands(self):
        self.fake.script["sendMessage"] = [{"message_id": 1}, {"message_id": 2}]
        phonelib.route_update(upd_message(8, 100, "/PAUSE"), self.cfg, self.tg)
        self.assertTrue(phonelib.is_paused())
        phonelib.route_update(upd_message(9, 100, "/resume"), self.cfg, self.tg)
        self.assertFalse(phonelib.is_paused())
        sends = [c for c in self.fake.calls if c[0] == "sendMessage"]
        self.assertEqual(len(sends), 2)

    def test_side_effect_sends_use_short_http_timeout(self):
        # confirmations/acks fired from inside route_update run in the poll
        # loop, possibly near the hook's SIGKILL deadline; a 40s HTTP hang
        # there would blow the wait budget, so these use 10s
        self.fake.script["sendMessage"] = [{"message_id": 1}, {"message_id": 2}]
        self.fake.script["answerCallbackQuery"] = [True]
        phonelib.route_update(upd_message(1, 100, "/pause"), self.cfg, self.tg)
        phonelib.route_update(upd_message(2, 100, "/bogus"), self.cfg, self.tg)
        rid = phonelib.new_request("s1", options=["A"], message_id=5)
        phonelib.route_update(upd_callback(3, 100, f"{rid}:0"),
                              self.cfg, self.tg)
        self.assertEqual(
            [c[0] for c in self.fake.calls],
            ["sendMessage", "sendMessage", "answerCallbackQuery"])
        self.assertEqual(self.fake.timeouts, [10, 10, 10])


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

    def test_prune_cost_eats_wait_budget_not_extends_it(self):
        # the deadline must be computed BEFORE prune_stale runs: a slow
        # prune (huge pending dir, cold NFS) then consumes wait budget
        # instead of pushing the whole wait past the hook's SIGKILL margin
        seed_offset_token()
        rid = phonelib.new_request("s1")
        orig = phonelib.prune_stale
        def slow_prune(cfg):
            time.sleep(1.0)
            orig(cfg)
        phonelib.prune_stale = slow_prune
        self.addCleanup(setattr, phonelib, "prune_stale", orig)
        start = time.monotonic()
        out = phonelib.wait_for_reply(rid, 0.5, cfg=self.cfg, tg=self.tg)
        elapsed = time.monotonic() - start
        self.assertIsNone(out)
        # old order (prune, then deadline) would take >= 1.5s
        self.assertLess(elapsed, 1.4)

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
                # atomic: the waiter polls this path and must never observe
                # a torn/partial write
                phonelib._atomic_write(
                    phonelib.data_dir() / "inbox" / f"{rid}.json",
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
        rid = phonelib.new_request("s1", message_id=1)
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
        seed_offset_token()
        rid = phonelib.new_request("s1", message_id=1)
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

    def test_stale_backlog_message_dropped_but_offset_advances(self):
        # first-ever poll starts at offset 0; Telegram retains 24h of
        # backlog, which must never answer a live prompt
        rid = phonelib.new_request("s1", message_id=1)
        self.fake.script["getUpdates"] = [
            [upd_message(4, 100, "hi", date=time.time() - 3600)]]
        out = phonelib.wait_for_reply(rid, 2, cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertIsNone(self.inbox_text(rid))
        self.assertEqual((phonelib.data_dir() / "offset").read_text(), "4")

    def test_replayed_batch_not_delivered_to_new_pending(self):
        rid1 = phonelib.new_request("s1", message_id=1)
        backdate(rid1, 20)
        batch = [upd_message(1, 100, "yes", date=time.time() - 10)]
        self.fake.script["getUpdates"] = [batch]
        self.assertEqual(
            phonelib.wait_for_reply(rid1, 10, cfg=self.cfg, tg=self.tg), "yes")
        # a crash between routing and offset persistence makes Telegram
        # redeliver the same batch; it must not answer a newer request
        rid2 = phonelib.new_request("s2", message_id=2)
        fake2 = FakeUrlopen()
        fake2.script["getUpdates"] = [batch]
        tg2 = phonelib.Telegram("TOK", urlopen=fake2)
        out = phonelib.wait_for_reply(rid2, 2, cfg=self.cfg, tg=tg2)
        self.assertIsNone(out)
        self.assertIsNone(self.inbox_text(rid2))

    def test_offset_reset_when_token_fingerprint_differs(self):
        # offsets are per-token: after a token change the stored offset would
        # skip (or replay) the wrong bot's queue, so it resets to 0
        (phonelib.data_dir() / "offset").write_text("500")
        (phonelib.data_dir() / "offset.token").write_text("deadbeef0000")
        rid = phonelib.new_request("s1", message_id=1)
        self.fake.script["getUpdates"] = [[upd_message(1, 100, "hi")]]
        out = phonelib.wait_for_reply(rid, 10, cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "hi")
        polls = [c for c in self.fake.calls if c[0] == "getUpdates"]
        self.assertEqual(polls[0][1]["offset"], "1")
        self.assertEqual((phonelib.data_dir() / "offset.token").read_text(),
                         hashlib.sha256(b"TOK").hexdigest()[:12])

    def test_offset_kept_when_token_fingerprint_matches(self):
        (phonelib.data_dir() / "offset").write_text("500")
        seed_offset_token()
        rid = phonelib.new_request("s1", message_id=1)
        self.fake.script["getUpdates"] = [[upd_message(501, 100, "hi")]]
        out = phonelib.wait_for_reply(rid, 10, cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "hi")
        polls = [c for c in self.fake.calls if c[0] == "getUpdates"]
        self.assertEqual(polls[0][1]["offset"], "501")

    def test_409_conflict_logs_distinct_diagnostic_once(self):
        # a second getUpdates consumer (webhook / other machine) is a setup
        # problem the user can fix; say so explicitly, once per process
        rid = phonelib.new_request("s1", message_id=1)
        self.fake.script["getUpdates"] = [
            phonelib.TelegramError("getUpdates: conflict", code=409),
            phonelib.TelegramError("getUpdates: conflict", code=409),
            [upd_message(1, 100, "hi")]]
        out = phonelib.wait_for_reply(rid, 12, cfg=self.cfg, tg=self.tg)
        self.assertEqual(out, "hi")
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertEqual(log.count("another consumer"), 1)
        self.assertEqual(log.count("poll failed"), 2)

    def test_fatal_401_gives_up_immediately(self):
        # revoked/wrong token: grinding the deadline is pointless
        rid = phonelib.new_request("s1")
        body = json.dumps({"ok": False, "error_code": 401,
                           "description": "Unauthorized"}).encode()
        err = urllib.error.HTTPError(
            "https://api.telegram.org/botTOK/getUpdates", 401,
            "Unauthorized", None, io.BytesIO(body))
        self.addCleanup(err.close)
        self.fake.script["getUpdates"] = [err]
        start = time.monotonic()
        out = phonelib.wait_for_reply(rid, 30, cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertLess(time.monotonic() - start, 5)
        self.assertFalse(self.pending_exists(rid))
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("poll failed", log)

    def test_poisoned_non_dict_state_files_cleaned_without_crash(self):
        pending = phonelib.data_dir() / "pending"
        pending.mkdir(exist_ok=True)
        sess = phonelib.data_dir() / "sessions"
        sess.mkdir(exist_ok=True)
        inbox = phonelib.data_dir() / "inbox"
        inbox.mkdir(exist_ok=True)
        (pending / "x.json").write_text("[1]")
        (sess / "sess-y.json").write_text('"str"')
        rid = phonelib.new_request("s1")
        (inbox / f"{rid}.json").write_text("[1]")
        out = phonelib.wait_for_reply(rid, 2, cfg=self.cfg, tg=self.tg)
        self.assertIsNone(out)
        self.assertFalse((pending / "x.json").exists())
        self.assertFalse((sess / "sess-y.json").exists())
        self.assertFalse((inbox / f"{rid}.json").exists())

    def test_broker_handoff_holder_routes_waiters_reply(self):
        rid_a = phonelib.new_request("a")
        rid_b = phonelib.new_request("b", message_id=77)
        polling = threading.Event()

        class HoldingFake(FakeUrlopen):
            """Every getUpdates blocks 1.5s, like a real long poll, so the
            holder keeps the flock for the whole test window."""
            def __call__(self, req, timeout=None):
                if req.full_url.endswith("getUpdates"):
                    polling.set()
                    time.sleep(1.5)
                return super().__call__(req, timeout=timeout)

        fake_a = HoldingFake()
        fake_a.script["getUpdates"] = [[upd_message(1, 100, "handed off",
                                                    reply_to=77)]]
        tg_a = phonelib.Telegram("TOK", urlopen=fake_a)
        errors = []

        def waiter_a():
            try:
                phonelib.wait_for_reply(rid_a, 3, cfg=self.cfg, tg=tg_a)
            except Exception as e:  # surface thread failures in the test
                errors.append(e)

        t = threading.Thread(target=waiter_a)
        t.start()
        try:
            self.assertTrue(polling.wait(5))  # A holds the lock and is polling
            out = phonelib.wait_for_reply(rid_b, 10, cfg=self.cfg, tg=self.tg)
        finally:
            t.join()
        self.assertEqual(out, "handed off")
        self.assertEqual(errors, [])
        # B's reply arrived through A's routing; B itself never polled
        self.assertEqual([c for c in self.fake.calls if c[0] == "getUpdates"], [])

class TestCrashSemantics(BrokerTestCase):
    def test_offset_persist_failure_defers_routing_until_persisted(self):
        # drop-not-double-deliver: if the advanced offset cannot be persisted
        # the batch must NOT be routed (Telegram will redeliver it; a routed-
        # but-unacked batch could be replayed into an older live pending)
        rid = phonelib.new_request("s1", message_id=1)
        batch = [upd_message(1, 100, "yes")]
        inbox_at_poll = []
        outer = self

        class RecordingFake(FakeUrlopen):
            def __call__(self, req, timeout=None):
                if req.full_url.endswith("getUpdates"):
                    inbox_at_poll.append(outer.inbox_text(rid))
                return super().__call__(req, timeout=timeout)

        fake = RecordingFake()
        fake.script["getUpdates"] = [batch, batch]  # unacked batch redelivered
        tg = phonelib.Telegram("TOK", urlopen=fake)
        real = phonelib._atomic_write
        state = {"failed": False}

        def flaky(path, text, mode=None):
            if path.name == "offset" and not state["failed"]:
                state["failed"] = True
                raise PermissionError(13, "simulated offset write failure")
            return real(path, text, mode)

        phonelib._atomic_write = flaky
        try:
            out = phonelib.wait_for_reply(rid, 10, cfg=self.cfg, tg=tg)
        finally:
            phonelib._atomic_write = real
        self.assertEqual(out, "yes")
        self.assertTrue(state["failed"])
        # nothing was routed while offset persistence was broken: at both
        # polls (initial + redelivery) the inbox was still empty
        self.assertEqual(inbox_at_poll, [None, None])
        log = (phonelib.data_dir() / "error.log").read_text()
        self.assertIn("offset not persisted", log)

    def test_set_message_id_losing_race_with_deliver_leaves_no_ghost(self):
        # interleaving: _deliver consumes the pending after set_request_
        # message_id's exists() check but before its write; the rewritten
        # pending is a ghost that would swallow later free text
        rid = phonelib.new_request("s1", options=["Yes", "No"])
        real = phonelib._atomic_write

        def racy(path, text, mode=None):
            if path.parent.name == "pending":
                phonelib._atomic_write = real  # interleave only once
                phonelib._deliver(rid, "Yes")
            return real(path, text, mode)

        phonelib._atomic_write = racy
        try:
            phonelib.set_request_message_id(rid, 42)
        finally:
            phonelib._atomic_write = real
        self.assertEqual(self.inbox_text(rid), "Yes")
        self.assertFalse(self.pending_exists(rid))

    def test_wait_deadline_uses_monotonic_clock(self):
        # a backward wall-clock jump mid-wait must not stretch the deadline
        rid = phonelib.new_request("s1")
        real_time = time
        calls = {"n": 0}

        class SkewedTime:
            def time(self):
                calls["n"] += 1
                return real_time.time() - (5 if calls["n"] > 2 else 0)

            def monotonic(self):
                return real_time.monotonic()

            def sleep(self, s):
                real_time.sleep(s)

            def strftime(self, *a, **k):
                return real_time.strftime(*a, **k)

        phonelib.time = SkewedTime()
        try:
            start = real_time.monotonic()
            out = phonelib.wait_for_reply(rid, 1, cfg=self.cfg, tg=self.tg)
            elapsed = real_time.monotonic() - start
        finally:
            phonelib.time = real_time
        self.assertIsNone(out)
        self.assertLess(elapsed, 3)


class TestCancelRequest(BrokerTestCase):
    def test_removes_pending_and_inbox(self):
        rid = phonelib.new_request("s1")
        inbox = phonelib.data_dir() / "inbox"
        inbox.mkdir(exist_ok=True)
        (inbox / f"{rid}.json").write_text(json.dumps({"text": "x"}))
        phonelib.cancel_request(rid)
        self.assertFalse(self.pending_exists(rid))
        self.assertIsNone(self.inbox_text(rid))

    def test_tolerates_absence(self):
        phonelib.cancel_request("nonexistent")  # must not raise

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

    def test_pending_with_own_expiry_survives_foreign_short_config(self):
        # another process may run with a much smaller reply_timeout; its
        # prune must not kill a live pending that owns a longer lifetime
        # (e.g. a permission hook 130s into a legitimate 300s wait)
        cfg_short = dict(self.cfg)
        cfg_short["reply_timeout"] = 60  # horizon 120s < the 130s age below
        rid = phonelib.new_request("perm-hook", timeout=300)
        backdate(rid, 130)
        phonelib.prune_stale(cfg_short)
        self.assertTrue(self.pending_exists(rid))

    def test_pending_past_own_expiry_pruned(self):
        cfg_long = dict(self.cfg)
        cfg_long["reply_timeout"] = 100000  # pruner horizon must not matter
        rid = phonelib.new_request("perm-hook", timeout=300)
        backdate(rid, 700)  # 400s past expires (>> 60s grace)
        phonelib.prune_stale(cfg_long)
        self.assertFalse(self.pending_exists(rid))

    def test_pending_within_expiry_grace_kept(self):
        rid = phonelib.new_request("perm-hook", timeout=300)
        backdate(rid, 330)  # 30s past expires, inside the 60s grace
        phonelib.prune_stale(self.cfg)
        self.assertTrue(self.pending_exists(rid))

    def test_pending_with_non_numeric_expiry_uses_legacy_horizon(self):
        rid_fresh = phonelib.new_request("a")
        rid_old = phonelib.new_request("b")
        backdate(rid_old, 3000)  # > 2 * reply_timeout (1080s)
        for rid in (rid_fresh, rid_old):
            f = phonelib.data_dir() / "pending" / f"{rid}.json"
            e = json.loads(f.read_text())
            e["expires"] = "soon"  # corrupt: treated as absent
            f.write_text(json.dumps(e))
        phonelib.prune_stale(self.cfg)
        self.assertTrue(self.pending_exists(rid_fresh))
        self.assertFalse(self.pending_exists(rid_old))

    def test_prunes_stale_alert_stamps_keeps_fresh_ones(self):
        # alert-gate stamps otherwise accumulate one file per session
        # forever; anything untouched for 7 days belongs to a dead session
        self.assertTrue(phonelib.alert_gate("dead", 120))
        self.assertTrue(phonelib.alert_gate("live", 120))
        alerts = phonelib.data_dir() / "alerts"
        old = time.time() - 8 * 86400
        os.utime(alerts / "last_dead", (old, old))
        phonelib.prune_stale(self.cfg)
        self.assertFalse((alerts / "last_dead").exists())
        self.assertTrue((alerts / "last_live").exists())

    def test_prunes_orphaned_inbox_files(self):
        inbox = phonelib.data_dir() / "inbox"
        inbox.mkdir(exist_ok=True)
        old = inbox / "orphan.json"
        old.write_text(json.dumps({"text": "x"}))
        t = time.time() - 3000  # > 2 * reply_timeout (1080s)
        os.utime(old, (t, t))
        fresh = inbox / "fresh.json"
        fresh.write_text(json.dumps({"text": "y"}))
        phonelib.prune_stale(self.cfg)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
