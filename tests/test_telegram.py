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
                super().__call__(req, timeout=timeout)  # keep the recording contract
                return io.BytesIO(json.dumps({"ok": False, "description": "bad"}).encode())
        fake = ErrUrlopen()
        tg = phonelib.Telegram("TOK", urlopen=fake)
        with self.assertRaises(phonelib.TelegramError):
            tg.send_message(1, "x")
        self.assertEqual(fake.calls[0][0], "sendMessage")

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

    @staticmethod
    def _http_error(method, code, msg, body):
        import io, urllib.error
        return urllib.error.HTTPError(
            url=f"https://api.telegram.org/botTOK/{method}", code=code,
            msg=msg, hdrs=None, fp=io.BytesIO(body))

    def test_http_429_exposes_code_and_retry_after(self):
        import json
        body = json.dumps({"ok": False, "error_code": 429,
                           "description": "Too Many Requests: retry after 30",
                           "parameters": {"retry_after": 30}}).encode()
        self.fake.script["sendMessage"] = [
            self._http_error("sendMessage", 429, "Too Many Requests", body)]
        with self.assertRaises(phonelib.TelegramError) as cm:
            self.tg.send_message(1, "x")
        self.assertEqual(cm.exception.code, 429)
        self.assertEqual(cm.exception.retry_after, 30)
        self.assertNotIn("TOK", str(cm.exception))

    def test_http_409_conflict_description_recovered(self):
        import json
        body = json.dumps({"ok": False, "error_code": 409,
                           "description": "Conflict: terminated by other getUpdates request"}).encode()
        self.fake.script["getUpdates"] = [
            self._http_error("getUpdates", 409, "Conflict", body)]
        with self.assertRaises(phonelib.TelegramError) as cm:
            self.tg.get_updates(offset=0)
        self.assertEqual(cm.exception.code, 409)
        self.assertIsNone(cm.exception.retry_after)
        self.assertIn("terminated by other getUpdates request", str(cm.exception))
        self.assertNotIn("TOK", str(cm.exception))

    def test_http_error_with_non_json_body_is_generic(self):
        self.fake.script["sendMessage"] = [
            self._http_error("sendMessage", 502, "Bad Gateway", b"<html>bad gateway</html>")]
        with self.assertRaises(phonelib.TelegramError) as cm:
            self.tg.send_message(1, "x")
        self.assertEqual(cm.exception.code, 502)
        self.assertIn("sendMessage", str(cm.exception))
        self.assertNotIn("TOK", str(cm.exception))

    def test_non_json_200_body_raises_telegram_error(self):
        import io
        class HtmlUrlopen(FakeUrlopen):
            def __call__(self, req, timeout=None):
                super().__call__(req, timeout=timeout)
                return io.BytesIO(b"<html>oops</html>")
        tg = phonelib.Telegram("TOK", urlopen=HtmlUrlopen())
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.send_message(1, "x")
        self.assertIn("invalid response body", str(cm.exception))
        self.assertNotIn("TOK", str(cm.exception))

    def test_send_message_redacts_own_token_in_outbound_text(self):
        # belt-and-braces: failure snippets/summaries we forward can echo
        # our own token (e.g. a logged request path); never put it on the
        # wire in a message body
        self.fake.script["sendMessage"] = [{"message_id": 1}]
        self.tg.send_message(42, "poll failed: /botTOK/getUpdates timed out")
        text = self.fake.calls[0][1]["text"]
        self.assertNotIn("TOK", text)
        self.assertIn("/bot***/getUpdates", text)

    def test_send_message_default_http_timeout(self):
        self.fake.script["sendMessage"] = [{"message_id": 1}]
        self.tg.send_message(42, "hi")
        self.assertEqual(self.fake.timeouts, [40])

    def test_send_message_and_answer_callback_accept_short_timeout(self):
        self.fake.script["sendMessage"] = [{"message_id": 1}]
        self.fake.script["answerCallbackQuery"] = [True]
        self.tg.send_message(42, "hi", _http_timeout=10)
        self.tg.answer_callback("cb1", _http_timeout=10)
        self.assertEqual(self.fake.timeouts, [10, 10])

    def test_send_message_emoji_round_trip(self):
        self.fake.script["sendMessage"] = [{"message_id": 3}]
        self.tg.send_message(5, "ping 📳 café")
        self.assertEqual(self.fake.calls[0][1]["text"], "ping 📳 café")

    def test_send_message_without_chat_id_raises_before_wire(self):
        with self.assertRaises(phonelib.TelegramError) as cm:
            self.tg.send_message(None, "x")
        self.assertIn("chat_id", str(cm.exception))
        self.assertEqual(self.fake.calls, [])

    def _leaky_tg(self, method, code, body):
        """Telegram with a distinctive token and one scripted HTTPError."""
        import json
        fake = FakeUrlopen()
        fake.script[method] = [self._http_error(
            method, code, "err", json.dumps(body).encode())]
        return phonelib.Telegram("SECRETTOK9X", urlopen=fake)

    def test_http_error_description_echoing_url_is_redacted(self):
        tg = self._leaky_tg("sendMessage", 404,
                            {"description": "Not found: /botSECRETTOK9X/sendMessage"})
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.send_message(1, "x")
        self.assertNotIn("SECRETTOK9X", str(cm.exception))
        self.assertIn("Not found", str(cm.exception))

    def test_http_error_json_without_description_not_embedded(self):
        tg = self._leaky_tg("sendMessage", 404,
                            {"error": "no route for /botSECRETTOK9X/sendMessage"})
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.send_message(1, "x")
        self.assertIn("unrecognized error body", str(cm.exception))
        self.assertNotIn("SECRETTOK9X", str(cm.exception))
        self.assertNotIn("{", str(cm.exception))

    def test_ok_false_200_description_is_redacted(self):
        import io, json
        class EchoUrlopen(FakeUrlopen):
            def __call__(self, req, timeout=None):
                super().__call__(req, timeout=timeout)
                return io.BytesIO(json.dumps(
                    {"ok": False, "description": "bad /botSECRETTOK9X/sendMessage"}).encode())
        tg = phonelib.Telegram("SECRETTOK9X", urlopen=EchoUrlopen())
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.send_message(1, "x")
        self.assertNotIn("SECRETTOK9X", str(cm.exception))
        self.assertIn("bad", str(cm.exception))

    def test_urlerror_reason_echoing_url_is_redacted(self):
        import urllib.error

        class LeakyReasonUrlopen(FakeUrlopen):
            def __call__(self, req, timeout=None):
                raise urllib.error.URLError(
                    f"cannot connect to {req.full_url}")

        tg = phonelib.Telegram("SECRETTOK9X", urlopen=LeakyReasonUrlopen())
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.get_updates(offset=1)
        self.assertNotIn("SECRETTOK9X", str(cm.exception))
        self.assertIn("getUpdates", str(cm.exception))

    def test_non_numeric_retry_after_coerced_to_none(self):
        tg = self._leaky_tg("sendMessage", 429,
                            {"ok": False, "description": "rate",
                             "parameters": {"retry_after": "soon"}})
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.send_message(1, "x")
        self.assertIsNone(cm.exception.retry_after)
        self.assertEqual(cm.exception.code, 429)

    def test_parameters_not_a_dict_does_not_crash(self):
        tg = self._leaky_tg("sendMessage", 429,
                            {"ok": False, "description": "rate", "parameters": [1, 2]})
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.send_message(1, "x")
        self.assertIsNone(cm.exception.retry_after)

    def test_json_non_dict_200_body_raises_telegram_error(self):
        import io
        class WeirdUrlopen(FakeUrlopen):
            def __call__(self, req, timeout=None):
                super().__call__(req, timeout=timeout)
                return io.BytesIO(b'"weird"')
        tg = phonelib.Telegram("TOK", urlopen=WeirdUrlopen())
        with self.assertRaises(phonelib.TelegramError) as cm:
            tg.send_message(1, "x")
        self.assertIn("invalid response body", str(cm.exception))
