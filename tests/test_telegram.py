from tests.util import PhonelibTestCase, FakeUrlopen
from lib import phonelib

class TestTelegram(PhonelibTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeUrlopen()
        self.tg = phonelib.Telegram("TOK", urlopen=self.fake)

    def test_send_message_plain(self):
        self.fake.script["sendMessage"] = [{"message_id": 7}]
        msg = self.tg.send_message(42, "hello")
        self.assertEqual(msg["message_id"], 7)
        method, params = self.fake.calls[0]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(params["chat_id"], "42")
        self.assertEqual(params["text"], "hello")

    def test_send_message_with_buttons_builds_inline_keyboard(self):
        import json
        self.fake.script["sendMessage"] = [{"message_id": 8}]
        self.tg.send_message(42, "q?", buttons=[[("Allow", "r1:0"), ("Deny", "r1:1")]])
        kb = json.loads(self.fake.calls[0][1]["reply_markup"])
        self.assertEqual(kb["inline_keyboard"][0][0], {"text": "Allow", "callback_data": "r1:0"})

    def test_get_updates_passes_offset(self):
        self.fake.script["getUpdates"] = [[{"update_id": 5}]]
        ups = self.tg.get_updates(offset=4)
        self.assertEqual(ups[0]["update_id"], 5)
        self.assertEqual(self.fake.calls[0][1]["offset"], "4")

    def test_api_error_raises(self):
        import io, json
        class ErrUrlopen(FakeUrlopen):
            def __call__(self, req, timeout=None):
                return io.BytesIO(json.dumps({"ok": False, "description": "bad"}).encode())
        tg = phonelib.Telegram("TOK", urlopen=ErrUrlopen())
        with self.assertRaises(phonelib.TelegramError):
            tg.send_message(1, "x")

    def test_message_text_truncated_to_4000(self):
        self.fake.script["sendMessage"] = [{"message_id": 1}]
        self.tg.send_message(1, "x" * 9000)
        self.assertLessEqual(len(self.fake.calls[0][1]["text"]), 4000)

    def test_answer_callback(self):
        self.fake.script["answerCallbackQuery"] = [True]
        self.tg.answer_callback("cb99")
        self.assertEqual(self.fake.calls[0][0], "answerCallbackQuery")
        self.assertEqual(self.fake.calls[0][1]["callback_query_id"], "cb99")

    def test_network_error_wrapped_without_token(self):
        import urllib.error
        class RefusedUrlopen(FakeUrlopen):
            def __call__(self, req, timeout=None):
                raise urllib.error.URLError("connection refused")
        tg = phonelib.Telegram("TOK", urlopen=RefusedUrlopen())
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.send_message(1, "x")
        self.assertNotIn("TOK", str(cm.exception))
        self.assertIn("sendMessage", str(cm.exception))
