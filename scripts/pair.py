#!/usr/bin/env python3
"""Headless pairing for orchestration (Task 14).

Pairs the bot to a chat WITHOUT a human at this terminal: an orchestrator
runs it with a pairing code that was communicated to the user out-of-band
(e.g. quoted in a chat transcript), and the user sends that code to the bot
from their phone. Only a message matching the code can pair — see
phonelib.capture_first_chat for why (searchable bot usernames, 24h backlog).

Exit codes (part of the orchestration contract):

  0  paired (now, or already)
  1  no bot token configured
  2  pairing captured but could not be persisted — or argparse usage error
     (e.g. --code missing while unpaired; argparse's own exit code is 2)
  3  no matching pairing message arrived within the timeout, or Telegram
     rejected the poll (e.g. 401 from a bad token — stdout says which)

The bot token is NEVER printed. Same fail-open/logging discipline as
scripts/phone_ctl.py: failures land in error.log via phonelib, and the
notify confirmation is best effort.
"""
import argparse
import os
import socket
import sys
from pathlib import Path

# runs standalone (python3 .../scripts/pair.py); make the repo root
# importable so `from lib import phonelib` resolves
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import phonelib

MAX_TIMEOUT = 3600


def _data_dir_note():
    """One-line resolved-data-dir echo when an env override is active."""
    if os.environ.get("CLAUDE_PLUGIN_DATA"):
        print(f"(data dir: {phonelib.data_dir()})")


def pair(code, timeout, cfg, tg):
    """Wait for the pairing code and persist the pairing. Returns the exit
    code (0 paired / 2 not persisted / 3 timeout).

    Factored out of main() so tests can drive it in-process with an
    injected Telegram transport; main() owns the config-state checks.
    """
    code = str(code).strip().upper()
    errors = []  # collector: distinguishes an API rejection from a timeout
    r = phonelib.capture_first_chat(tg, timeout, cfg, expected_text=code,
                                    on_error=errors.append)
    if not r:
        if errors:
            # e.g. 401 Unauthorized from a mistyped/revoked token; the
            # message is already token-redacted by phonelib
            print(f"Telegram rejected the request ({errors[-1]}) — check "
                  "the token with @BotFather")
        else:
            print("no matching pairing message received")
        return 3
    chat_id, first_name = r
    cfg["chat_id"] = chat_id
    if not phonelib.save_config(cfg):
        print("ERROR: could not save pairing (data dir not writable?)")
        _data_dir_note()
        return 2
    print(f"Paired with {first_name} (chat {chat_id})")
    # best effort: pairing succeeded even if the confirmation doesn't land
    phonelib.notify(f"✅ claude-phone paired on {socket.gethostname()}",
                    cfg=cfg, tg=tg)
    _data_dir_note()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="pair",
        description="Headless pairing: wait for the pairing code from "
                    "Telegram and persist the chat id.")
    ap.add_argument("--code", default=None,
                    help="pairing code the user will send to the bot "
                         "(required unless already paired)")
    ap.add_argument("--timeout", type=float, default=55,
                    help=f"seconds to wait (default 55, max {MAX_TIMEOUT})")
    args = ap.parse_args(argv)
    cfg = phonelib.load_config()
    if phonelib.configured(cfg):
        print(f"already paired (chat {cfg['chat_id']})")
        _data_dir_note()
        return 0
    if not cfg.get("bot_token"):
        print("no bot token configured; run /phone setup --token <TOKEN>")
        _data_dir_note()
        return 1
    if not args.code:
        ap.error("--code is required when not already paired")  # exits 2
    timeout = max(1.0, min(args.timeout, MAX_TIMEOUT))
    tg = phonelib.Telegram(cfg["bot_token"])
    return pair(args.code, timeout, cfg, tg)


if __name__ == "__main__":
    sys.exit(main())
