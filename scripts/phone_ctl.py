#!/usr/bin/env python3
"""Terminal control for the claude-phone plugin (backs the /phone command).

Subcommands: on, off, status, setup, test, pause, resume, unpair. Output is
relayed to the user by commands/phone.md, and the exit codes are part of
that contract:

  0  success
  1  not configured / setup instructions printed
  2  could not persist config (token or pairing)
  3  pairing failed (setup): wait timed out, or Telegram rejected the poll
     (e.g. 401 from a bad token — stdout says which)

Parity note: hooks run with CLAUDE_PLUGIN_DATA set by Claude Code, while
this script may run via the Bash tool where it could be unset — different
data dirs would make `/phone on` silently ineffective. commands/phone.md
passes the data dir through explicitly (as --data-dir, NOT as an env-var
assignment prefix: an env-prefix glob in allowed-tools would auto-approve
arbitrary env injection such as PYTHONPATH/LD_PRELOAD riding the same
wildcard), and every subcommand here surfaces the RESOLVED data dir
(status/on always; the rest whenever an override is active) so a mismatch
is visible instead of mysterious.
"""
import argparse
import os
import secrets
import socket
import sys
from pathlib import Path

# runs standalone (python3 .../scripts/phone_ctl.py); make the repo root
# importable so `from lib import phonelib` resolves
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import phonelib

BOTFATHER_HELP = """\
claude-phone is not configured yet. To set it up:
  1. In Telegram, message @BotFather and send: /newbot
  2. Pick a name and username; copy the bot token BotFather gives you.
  3. Run: /phone setup --token <TOKEN>
  4. Send your new bot the pairing code that setup prints.
"""


def _data_dir_note():
    """One-line resolved-data-dir echo when an env override is active."""
    if os.environ.get("CLAUDE_PLUGIN_DATA"):
        print(f"(data dir: {phonelib.data_dir()})")


def _resolve_session(args):
    # empty strings are treated as absent everywhere: phone.md substitutes
    # --session "${CLAUDE_SESSION_ID}" verbatim, which is "" when the
    # variable is unset, and "" must mean "no session", not a session named ""
    return (args.session or getattr(args, "session_top", None)
            or os.environ.get("CLAUDE_SESSION_ID") or None)


def cmd_on(args):
    sid = _resolve_session(args)
    if not phonelib.configured():
        print(BOTFATHER_HELP, end="")
        _data_dir_note()
        return 1
    if sid is None:
        print("(no session id — toggling global flag)")
    phonelib.set_enabled(sid, True)
    scope = f"session {sid}" if sid else "all sessions (global)"
    print(f"Phone forwarding ON for {scope}.")
    print(f"Data dir: {phonelib.data_dir()}")
    print("Claude: use the mcp__phone__ask_on_phone tool for questions to "
          "the user; permission prompts and done-notices now go to the "
          "phone.")
    return 0


def cmd_off(args):
    # works even unconfigured: turning forwarding off must never require
    # a working Telegram setup
    sid = _resolve_session(args)
    if sid is None:
        print("(no session id — toggling global flag)")
    phonelib.set_enabled(sid, False)
    scope = f"session {sid}" if sid else "all sessions (global)"
    print(f"Phone forwarding OFF for {scope}.")
    _data_dir_note()
    return 0


def _token_source(cfg):
    """Where the effective bot token comes from — never the token itself.
    The plugin userConfig env var overrides config.json inside load_config,
    so a stale config.json token can silently lose; naming the winner here
    makes that diagnosable from /phone status."""
    if os.environ.get("CLAUDE_PLUGIN_OPTION_BOT_TOKEN"):
        return "from plugin userConfig (env)"
    if cfg.get("bot_token"):
        return "from config.json"
    return "missing"


def cmd_status(args):
    sid = _resolve_session(args)
    cfg = phonelib.load_config()
    has_token = bool(cfg.get("bot_token"))
    has_chat = cfg.get("chat_id") is not None
    detail = ("token present" if has_token else "token missing",
              "chat paired" if has_chat else "chat not paired")
    print(f"configured: {'yes' if has_token and has_chat else 'no'} "
          f"({', '.join(detail)})")
    print(f"token: {_token_source(cfg)}")
    if sid is not None:
        print(f"enabled (session {sid}): "
              f"{'yes' if phonelib.is_enabled(sid) else 'no'}")
    print(f"enabled (global): {'yes' if phonelib.is_enabled(None) else 'no'}")
    print(f"paused: {'yes' if phonelib.is_paused() else 'no'}")
    d = phonelib.data_dir()
    print(f"data dir: {d}")
    print(f"config: {d / 'config.json'}")
    log = d / "error.log"
    if log.exists():
        try:
            lines = log.read_text().splitlines()[-3:]
        except OSError:
            lines = []
        if lines:
            print("recent errors (error.log):")
            for line in lines:
                print(f"  {line}")
    return 0


def cmd_setup(args):
    cfg = phonelib.load_config()
    if args.token:
        cfg["bot_token"] = args.token
        if phonelib.save_config(cfg):
            print("Token saved.")
        else:
            print("ERROR: could not save token (data dir not writable?)")
            _data_dir_note()
            return 2
    if not cfg.get("bot_token"):
        print(BOTFATHER_HELP, end="")
        _data_dir_note()
        return 1
    if cfg.get("chat_id") is not None:
        print(f"Already paired (chat {cfg['chat_id']}). Phone forwarding "
              "is ready; use /phone on to enable it for a session.")
        _data_dir_note()
        return 0
    # Pairing code: without it, the first message from ANYONE (24h backlog,
    # or a stranger who found the searchable bot username) would own the
    # permission channel. The code exists only in this terminal, so only
    # its owner can pair; capture_first_chat consumes and ignores the rest.
    code = secrets.token_hex(3).upper()
    print(f"Send this code to your bot on Telegram within 60s: {code}")
    sys.stdout.flush()  # the user must see the code BEFORE the wait
    tg = phonelib.Telegram(cfg["bot_token"])
    errors = []  # collector: distinguishes an API rejection from a timeout
    r = phonelib.capture_first_chat(tg, 60, cfg, expected_text=code,
                                    on_error=errors.append)
    if not r:
        if errors:
            # e.g. 401 Unauthorized from a mistyped/revoked token; the
            # message is already token-redacted by phonelib
            print(f"Telegram rejected the request ({errors[-1]}) — check "
                  "the token with @BotFather")
        else:
            print("No message received — run /phone setup again when ready.")
        return 3
    chat_id, first_name = r
    cfg["chat_id"] = chat_id
    if not phonelib.save_config(cfg):
        print("ERROR: could not save pairing (data dir not writable?)")
        _data_dir_note()
        return 2
    print(f"Paired with {first_name} (chat {chat_id}).")
    print("If this name isn't you, run: /phone unpair")
    phonelib.notify(f"✅ claude-phone paired on {socket.gethostname()}",
                    cfg=cfg)
    _data_dir_note()
    return 0


def cmd_test(args):
    if not phonelib.configured():
        print("Not configured — run /phone setup first.")
        _data_dir_note()
        return 1
    phonelib.notify(f"\U0001F4F3 Test from claude-phone on "
                    f"{socket.gethostname()}")
    # notify never raises and gives no delivery signal; be honest about it
    print("Test message sent (best effort — check your phone; if nothing "
          "arrives, /phone status shows the last error.log lines).")
    _data_dir_note()
    return 0


def cmd_unpair(args):
    """Escape hatch for a wrong pairing (and the path to re-pairing):
    clears chat_id, keeps the bot token, so /phone setup can pair afresh."""
    cfg = phonelib.load_config()
    if cfg.get("chat_id") is None:
        print("Not paired.")
        _data_dir_note()
        return 0
    cfg["chat_id"] = None
    if not phonelib.save_config(cfg):
        print("ERROR: could not save (data dir not writable?)")
        _data_dir_note()
        return 2
    print("Unpaired. The bot token is kept; run /phone setup to pair "
          "again with a fresh code.")
    _data_dir_note()
    return 0


def cmd_pause(args):
    phonelib.set_paused(True)
    print("Paused. Nothing will be sent to the phone until /phone resume "
          "(or /resume in Telegram).")
    _data_dir_note()
    return 0


def cmd_resume(args):
    phonelib.set_paused(False)
    print("Resumed.")
    _data_dir_note()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="phone_ctl",
        description="Control claude-phone forwarding from the terminal.")
    # --data-dir/--session as PRE-subcommand flags: commands/phone.md invokes
    # this script with them so its allowed-tools grant can be a single rule
    # scoped to `python3 <script> *`. The alternative — env-var assignments
    # before python3, matched by an allowed-tools glob — would auto-approve
    # arbitrary env injection (PYTHONPATH/LD_PRELOAD can ride the same
    # wildcard that admits CLAUDE_PLUGIN_DATA=...).
    ap.add_argument("--data-dir", default=None, dest="data_dir",
                    help="data directory override (empty string is ignored; "
                         "default: $CLAUDE_PLUGIN_DATA)")
    ap.add_argument("--session", default=None, dest="session_top",
                    help="session id (empty string is ignored; default: "
                         "$CLAUDE_SESSION_ID)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn, help_ in (
            ("on", cmd_on, "enable forwarding for this session"),
            ("off", cmd_off, "disable forwarding for this session"),
            ("status", cmd_status, "show configuration and state"),
            ("setup", cmd_setup, "store the bot token and pair a chat"),
            ("test", cmd_test, "send a test message to the phone"),
            ("pause", cmd_pause, "pause all phone traffic"),
            ("resume", cmd_resume, "resume phone traffic"),
            ("unpair", cmd_unpair, "forget the paired chat (keeps token)")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--session", default=None,
                       help="session id (default: $CLAUDE_SESSION_ID)")
        if name == "setup":
            p.add_argument("--token", default=None,
                           help="bot token from @BotFather")
        p.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    # FIRST, before any phonelib.data_dir() use: every state read/write below
    # resolves the data dir from CLAUDE_PLUGIN_DATA, so the override must be
    # in the environment before the first touch. A non-empty --data-dir wins
    # over an inherited env var; "" (phone.md substitutes the possibly-unset
    # ${CLAUDE_PLUGIN_DATA} verbatim) is treated as absent.
    if args.data_dir:
        os.environ["CLAUDE_PLUGIN_DATA"] = args.data_dir
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
