"""Tests for scripts/pair.py and scripts/live_smoke.py (Task 14).

Config-state exit paths run as real subprocesses with an isolated
CLAUDE_PLUGIN_DATA, exactly as an orchestrator would invoke them. The
network-touching cores (pair.pair, live_smoke.smoke) are driven in-process
through the injected FakeUrlopen transport, so nothing here ever reaches
Telegram. live_smoke's CLAUDE_PHONE_FAKE guard is itself under test: it
must refuse (exit 4) whenever the fake seam is set, which is also what
keeps it inert under this suite's own environment.

Exit-code contracts locked here:
  pair.py:       0 already/now paired, 1 no token, 2 not persisted or
                 argparse usage error (--code missing while unpaired),
                 3 timeout
  live_smoke.py: 0 reply, 1 unconfigured, 2 send failed, 3 no reply,
                 4 refused (CLAUDE_PHONE_FAKE set)
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
import urllib.error
from pathlib import Path

from tests.util import PhonelibTestCase, FakeUrlopen
from lib import phonelib
from scripts import pair as pair_mod
from scripts import live_smoke

REPO = Path(__file__).resolve().parent.parent
PAIR = REPO / "scripts" / "pair.py"
SMOKE = REPO / "scripts" / "live_smoke.py"


def _update(uid=7, chat=99, name="Sam", text="hi"):
    return {"update_id": uid,
            "message": {"chat": {"id": chat}, "from": {"first_name": name},
                        "date": time.time(), "text": text}}


class ScriptTestCase(PhonelibTestCase):
    """Runs a standalone script as a subprocess against this test's data
    dir, with the fake seam scrubbed unless a test sets it explicitly."""

    def setUp(self):
        super().setUp()
        # the in-process cores must not see a leaked seam either
        os.environ.pop("CLAUDE_PHONE_FAKE", None)

    def run_script(self, script, *args, fake=None, env_extra=None):
        env = dict(os.environ)
        env["CLAUDE_PLUGIN_DATA"] = self._tmp.name
        env.pop("CLAUDE_PHONE_FAKE", None)
        env.pop("CLAUDE_PHONE_FAKE_REPLY", None)
        env.pop("CLAUDE_PLUGIN_OPTION_BOT_TOKEN", None)
        if fake is not None:
            env["CLAUDE_PHONE_FAKE"] = fake
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True, text=True, timeout=30, cwd=str(REPO),
            env=env)


class PairSubprocessTest(ScriptTestCase):
    """Config-state exit paths, via subprocess (no network is reachable
    on any of these paths: they return before a Telegram client exists)."""

    def test_already_paired_exits_0_and_never_prints_token(self):
        phonelib.save_config({"bot_token": "SECRETTOKEN", "chat_id": 42})
        p = self.run_script(PAIR)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("already paired (chat 42)", p.stdout)
        self.assertNotIn("SECRETTOKEN", p.stdout + p.stderr)

    def test_already_paired_with_code_passed_still_short_circuits_exit_0(self):
        # an orchestrator may retry pair.py with the same --code after a
        # success; the short-circuit must win before any code validation
        phonelib.save_config({"bot_token": "SECRETTOKEN", "chat_id": 42})
        p = self.run_script(PAIR, "--code", "AB12CD")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("already paired (chat 42)", p.stdout)
        self.assertNotIn("SECRETTOKEN", p.stdout + p.stderr)

    def test_no_token_exits_1_with_setup_pointer(self):
        p = self.run_script(PAIR, "--code", "AB12CD")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("/phone setup --token", p.stdout)

    def test_missing_code_while_unpaired_is_argparse_error_2(self):
        # documented contract: argparse usage errors exit 2, same code as
        # "could not persist" — orchestrators disambiguate via stderr
        phonelib.save_config({"bot_token": "SECRETTOKEN"})
        p = self.run_script(PAIR)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("--code", p.stderr)
        self.assertNotIn("SECRETTOKEN", p.stdout + p.stderr)


class PairCoreTest(PhonelibTestCase):
    """pair.pair() in-process with the injected FakeUrlopen transport."""

    def setUp(self):
        super().setUp()
        os.environ.pop("CLAUDE_PHONE_FAKE", None)

    def _run(self, batches, code="AB12CD", timeout=5):
        fake = FakeUrlopen()
        fake.script["getUpdates"] = batches
        fake.script["sendMessage"] = [{"message_id": 1}]  # notify
        phonelib.save_config({"bot_token": "TOK"})
        cfg = phonelib.load_config()
        tg = phonelib.Telegram("TOK", urlopen=fake)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = pair_mod.pair(code, timeout, cfg, tg)
        return rc, buf.getvalue(), fake

    def test_success_saves_pairing_prints_and_notifies(self):
        rc, out, fake = self._run([[_update(uid=3, chat=99, name="Sam",
                                            text="AB12CD")]])
        self.assertEqual(rc, 0, out)
        self.assertIn("Paired with Sam (chat 99)", out)
        self.assertNotIn("TOK", out)  # token never printed
        self.assertEqual(phonelib.load_config()["chat_id"], 99)
        sends = [p for m, p in fake.calls if m == "sendMessage"]
        self.assertEqual(len(sends), 1)
        self.assertIn("claude-phone paired on", sends[0]["text"])

    def test_code_is_normalized_upper_and_stripped(self):
        # orchestrator passes lowercase/padded; the user typed it uppercase
        rc, out, _fake = self._run([[_update(chat=7, name="Ana",
                                             text="ab12cd")]],
                                   code="  ab12cd \n")
        self.assertEqual(rc, 0, out)
        self.assertEqual(phonelib.load_config()["chat_id"], 7)

    def test_timeout_exits_3_without_saving_or_notifying(self):
        rc, out, fake = self._run([], timeout=0.5)
        self.assertEqual(rc, 3, out)
        self.assertIn("no matching pairing message received", out)
        self.assertIsNone(phonelib.load_config()["chat_id"])
        self.assertFalse([1 for m, _p in fake.calls if m == "sendMessage"])

    def test_401_rejection_prints_rejected_exits_3_without_token(self):
        body = json.dumps({"ok": False, "error_code": 401,
                           "description": "Unauthorized"}).encode()
        err = urllib.error.HTTPError(
            "https://api.telegram.org/botTOK/getUpdates", 401,
            "Unauthorized", None, io.BytesIO(body))
        self.addCleanup(err.close)
        rc, out, _fake = self._run([err])
        self.assertEqual(rc, 3, out)
        self.assertIn("rejected", out)
        self.assertIn("Unauthorized", out)
        self.assertIn("@BotFather", out)
        self.assertNotIn("TOK", out)  # token never printed
        self.assertIsNone(phonelib.load_config()["chat_id"])

    def test_save_failure_exits_2(self):
        orig = phonelib.save_config
        self.addCleanup(setattr, phonelib, "save_config", orig)
        phonelib.save_config = lambda cfg: False
        fake = FakeUrlopen()
        fake.script["getUpdates"] = [[_update(chat=99, text="AB12CD")]]
        cfg = dict(phonelib._DEFAULTS, bot_token="TOK")
        tg = phonelib.Telegram("TOK", urlopen=fake)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = pair_mod.pair("AB12CD", 5, cfg, tg)
        self.assertEqual(rc, 2, buf.getvalue())
        self.assertIn("could not save", buf.getvalue())


class LiveSmokeSubprocessTest(ScriptTestCase):
    def test_refuses_under_fake_mode_exits_4(self):
        # the ONLY real-Telegram script must be inert in test environments:
        # ANY set value refuses, even one _fake_mode() would treat as falsey
        phonelib.save_config({"bot_token": "TOK", "chat_id": 42})
        for value in ("1", "0"):
            with self.subTest(value=value):
                p = self.run_script(SMOKE, fake=value)
                self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
                self.assertIn("refusing: fake mode set", p.stdout)

    def test_unconfigured_exits_1_before_any_network(self):
        p = self.run_script(SMOKE)  # empty data dir: no token, no chat
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("not configured", p.stdout)


class LiveSmokeCoreTest(PhonelibTestCase):
    """live_smoke.smoke() in-process with the injected FakeUrlopen."""

    def setUp(self):
        super().setUp()
        os.environ.pop("CLAUDE_PHONE_FAKE", None)
        phonelib.save_config({"bot_token": "TOK", "chat_id": 42})
        self.cfg = phonelib.load_config()

    def _run(self, fake, timeout=5):
        tg = phonelib.Telegram("TOK", urlopen=fake)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = live_smoke.smoke(timeout, self.cfg, tg)
        return rc, buf.getvalue()

    def test_reply_exits_0_and_notifies(self):
        fake = FakeUrlopen()
        fake.script["sendMessage"] = [{"message_id": 5}, {"message_id": 6}]
        # "1" resolves to options[0] via the numbered-options contract
        fake.script["getUpdates"] = [[
            {"update_id": 1,
             "message": {"chat": {"id": 42}, "date": time.time() + 1,
                         "text": "1"}}]]
        rc, out = self._run(fake)
        self.assertEqual(rc, 0, out)
        self.assertIn("reply received: It works \U0001F389", out)
        sends = [p for m, p in fake.calls if m == "sendMessage"]
        self.assertEqual(len(sends), 2)
        self.assertIn("live smoke test", sends[0]["text"])
        self.assertIn("Smoke test complete", sends[1]["text"])

    def test_no_reply_exits_3_and_says_tap_pending(self):
        fake = FakeUrlopen()
        fake.script["sendMessage"] = [{"message_id": 5}]
        rc, out = self._run(fake, timeout=0.5)  # every poll returns []
        self.assertEqual(rc, 3, out)
        self.assertIn("sent OK but no reply within 0.5 s", out)
        self.assertIn("tap verification pending", out)

    def test_send_failure_exits_2(self):
        fake = FakeUrlopen()
        fake.script["sendMessage"] = [urllib.error.URLError("boom")]
        rc, out = self._run(fake)
        self.assertEqual(rc, 2, out)
        self.assertIn("send failed", out)
        # send_question already cancelled the pending: nothing left behind
        self.assertFalse(list((phonelib.data_dir() / "pending")
                              .glob("*.json")))


if __name__ == "__main__":
    unittest.main()
