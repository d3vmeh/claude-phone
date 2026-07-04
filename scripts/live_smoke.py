#!/usr/bin/env python3
"""End-to-end smoke test against the REAL Telegram API (Task 14).

Run manually (or by an orchestrator) once paired: sends one question with
inline buttons through the same send_question/wait_for_reply path the hooks
use, and waits for a tap or reply. This is the ONLY script in the repo
allowed to hit real Telegram, and only when invoked explicitly — it REFUSES
to run when CLAUDE_PHONE_FAKE is set, so a test suite that exports the fake
seam can never accidentally send real traffic.

Exit codes (part of the orchestration contract):

  0  reply received — full send+poll+tap round trip verified
  1  not configured (token or pairing missing)
  2  send failed
  3  sent OK but no reply within the timeout (send+poll verified,
     tap verification pending)
  4  refused: CLAUDE_PHONE_FAKE is set

Same fail-open/logging discipline as scripts/phone_ctl.py; the completion
notify is best effort. The bot token is NEVER printed.
"""
import argparse
import os
import sys
from pathlib import Path

# runs standalone (python3 .../scripts/live_smoke.py); make the repo root
# importable so `from lib import phonelib` resolves
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import phonelib

SMOKE_TEXT = ("\U0001F9EA claude-phone live smoke test — "
              "tap a button or reply.")
SMOKE_OPTIONS = ["It works \U0001F389", "Nope"]


def smoke(timeout, cfg, tg):
    """Send the smoke question and wait for the reply. Returns the exit
    code (0 reply / 2 send failed / 3 timeout).

    Factored out of main() so tests can drive it in-process with an
    injected Telegram transport; main() owns the guard and config checks.
    """
    rid = phonelib.send_question("smoke", SMOKE_TEXT, options=SMOKE_OPTIONS,
                                 timeout=timeout, cfg=cfg, tg=tg)
    if rid is None:
        print("send failed — see error.log (/phone status shows the tail)")
        return 2
    reply = phonelib.wait_for_reply(rid, timeout, cfg=cfg, tg=tg)
    if reply is None:
        print(f"sent OK but no reply within {timeout:g} s (send+poll paths "
              "verified; tap verification pending)")
        return 3
    print(f"reply received: {reply}")
    # best effort: the round trip already succeeded
    phonelib.notify("\U0001F64C Smoke test complete.", cfg=cfg, tg=tg)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="live_smoke",
        description="Send one real Telegram question and wait for the "
                    "reply. Explicit manual use only.")
    ap.add_argument("--timeout", type=float, default=120,
                    help="seconds to wait for the reply (default 120)")
    args = ap.parse_args(argv)
    # Guard FIRST: any value (even '0') refuses — a set seam means a test
    # environment, and this script must never fire from a test suite.
    if os.environ.get("CLAUDE_PHONE_FAKE") is not None:
        print("refusing: fake mode set")
        return 4
    cfg = phonelib.load_config()
    if not phonelib.configured(cfg):
        print("not configured (need bot token + paired chat); "
              "run /phone setup")
        return 1
    tg = phonelib.Telegram(cfg["bot_token"])
    return smoke(max(1.0, args.timeout), cfg, tg)


if __name__ == "__main__":
    sys.exit(main())
