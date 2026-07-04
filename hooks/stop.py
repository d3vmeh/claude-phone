#!/usr/bin/env python3
"""Stop hook: when phone mode is on, text the user a done-summary via
Telegram and wait for a reply; a substantive reply becomes the next
instruction.

Contract with Claude Code:
- JSON payload on stdin (session_id, cwd, transcript_path,
  stop_hook_active, ...).
- Printing {"decision": "block", "reason": <text>} blocks the stop; the
  reason is injected back to Claude as the next user instruction.
- Exit 0 with NO output = allow the stop normally (session goes idle).

Fail-open everywhere: a crashing hook can break the user's session, so any
problem at all means exit 0 silently.
"""
import json, os, sys, unicodedata
from pathlib import Path

# The hook is run as `python3 <script>` from an arbitrary cwd; make the
# plugin root importable regardless.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# hooks.json wires WIRED_TIMEOUT seconds for this hook; stay under it.
# Claude Code SIGKILLs the subprocess at that limit, which would orphan the
# phone question and leave the stop hanging, so our wait must always end
# first. tests/test_packaging.py asserts hooks.json matches.
WIRED_TIMEOUT = 570
HOOK_TIMEOUT_MARGIN = 30
_MAX_WAIT = WIRED_TIMEOUT - HOOK_TIMEOUT_MARGIN  # 540s
# ask() sends the Telegram message BEFORE its reply wait starts, and that
# HTTP call can take up to ~40s (phonelib's _http_timeout); reserve it so
# send-time + wait-time still fits inside _MAX_WAIT.
SEND_BUDGET = 45

# replies meaning "nothing more to do": let the session go idle. Matched
# after normalization (see is_ack) because mobile keyboards auto-capitalize
# and auto-punctuate ("Ok.", "Sounds good!").
_ACK = {"ok", "okay", "k", "kk", "kkk", "done", "stop", "thanks",
        "thank you", "thx", "ty", "nice", "cool", "good", "sounds good",
        "great", "perfect", "\U0001f44d", "\U0001f44c", "\U0001f64f", ""}
_ACK_EMOJI = {"\U0001f44d", "\U0001f44c", "\U0001f64f"}  # 👍 👌 🙏
_TRAILING_PUNCT = ".!?…, "


def is_ack(reply):
    """True when a (stripped) phone reply is a casual acknowledgment rather
    than an instruction.

    Bias to false negatives: an unrecognized ack merely gets forwarded as a
    harmless instruction, but an instruction swallowed as an ack would be
    lost — so only TRAILING punctuation is stripped ("ok, but ..." never
    matches) and only messages made ENTIRELY of ack emoji count as emoji
    acks.
    """
    norm = " ".join(reply.lower().split())  # casefold + collapse whitespace
    if norm.rstrip(_TRAILING_PUNCT) in _ACK:
        return True
    compact = norm.replace(" ", "")
    return bool(compact) and all(c in _ACK_EMOJI for c in compact)


def main():
    from lib import phonelib

    try:
        # decode explicitly: sys.stdin's locale encoding (e.g. LANG=C ->
        # ASCII) must not crash the hook on a non-ASCII payload
        data = json.loads(sys.stdin.buffer.read()
                          .decode("utf-8", errors="replace"))
    except ValueError:
        return  # malformed/empty stdin: allow the stop
    if not isinstance(data, dict):
        return

    # stop_hook_active=true only means "this stop follows a stop-hook
    # block", NOT "we are looping": it is deliberately ignored so the
    # phone conversation can run for multiple rounds. The loop is bounded
    # anyway: (a) every block we emit requires a fresh human reply — no
    # reply means ask() times out and we allow the stop (session idles);
    # (b) Claude Code itself force-ends the loop after 8 consecutive
    # stop-hook blocks. So bailing here would kill round 2+ of the remote
    # workflow without preventing anything.

    sid = data.get("session_id", "")
    cfg = phonelib.load_config()
    if not phonelib.active(sid, cfg):
        return  # fast path: no Telegram traffic when the mode is off

    # "or ''" so a payload without transcript_path degrades to the
    # placeholder instead of TypeErroring inside last_assistant_text
    summary = (phonelib.last_assistant_text(data.get("transcript_path") or "")
               or "(no summary available)")
    message = (f"✅ {phonelib.project_tag(data.get('cwd'))} Done.\n\n"
               f"{summary}\n\n"
               "Reply with the next instruction, or 'ok' to leave the "
               "session idle.")

    # clamp below _MAX_WAIT minus the pre-wait send window: ask() may burn
    # SEND_BUDGET seconds sending the message before the reply wait starts
    timeout = cfg["reply_timeout"]
    cap = _MAX_WAIT - SEND_BUDGET
    if timeout > cap:
        phonelib.log_error(f"reply_timeout {timeout} clamped to "
                           f"{cap}s (hooks.json kills the hook at "
                           f"{WIRED_TIMEOUT}s, minus the send budget)")
        timeout = cap

    # no buttons: free text is the expected answer here
    reply = phonelib.ask(sid, message, options=None, timeout=timeout, cfg=cfg)
    if reply is None:
        return  # timeout or soft failure: session idles

    norm = reply.strip()
    if is_ack(norm):
        return  # acknowledged; nothing more to do

    # strip control/format characters (Unicode category C*) except \n and
    # \t before embedding: a phone reply can smuggle ANSI escapes or other
    # terminal-control bytes that would be replayed via the block reason
    norm = "".join(c for c in norm if c == "\n" or c == "\t"
                   or not unicodedata.category(c).startswith("C"))

    # the reply IS the next prompt, so forward the original text (minus the
    # control characters above — never the ack-normalized form); the cap is
    # purely defensive against a pathological message, and truncation must
    # be visible to Claude
    if len(norm) > 4000:
        norm = norm[:3980] + " …[truncated]"
    print(json.dumps({"decision": "block",
                      "reason": "The user replied from their phone with the "
                                f"next instruction: {norm}"}))


if __name__ == "__main__":
    try:
        main()
        # flush NOW so a dead pipe (Claude Code gone) EPIPEs inside this
        # handler instead of at interpreter-shutdown flush (exit 120)
        sys.stdout.flush()
    except Exception as e:  # ANY failure: stay silent, allow the stop
        try:
            from lib import phonelib
            phonelib.log_error(f"stop hook: {e}")
        except Exception:
            pass
    finally:
        try:
            sys.stdout.flush()
        except Exception:
            pass
        try:
            # neutralize the shutdown flush entirely: point fd 1 at
            # /dev/null so buffered bytes can never EPIPE after us
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except Exception:
            pass
    sys.exit(0)
