#!/usr/bin/env python3
"""PreToolUse hook (matcher: AskUserQuestion): when phone mode is on,
deny the terminal-rendered AskUserQuestion and tell Claude to use the
mcp__phone__ask_on_phone tool instead — the user is away from the keyboard,
so a terminal prompt would just hang.

This hook does NO Telegram traffic ever: it must return instantly.
active() is pure file checks, which is fine. When the mode is off (or
paused — the phone is unavailable, so a terminal question is then correct)
it stays silent.

Contract with Claude Code:
- JSON payload on stdin (session_id, cwd, tool_name, tool_input, ...).
- Printing {"hookSpecificOutput": {"hookEventName": "PreToolUse",
  "permissionDecision": "deny", "permissionDecisionReason": ...}} blocks
  the tool call and feeds the reason back to Claude.
- Exit 0 with NO output = no opinion.

Fail-open everywhere: a crashing hook can break the user's session, so any
problem at all means exit 0 silently.
"""
import json, os, sys
from pathlib import Path

# The hook is run as `python3 <script>` from an arbitrary cwd; make the
# plugin root importable regardless.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _mcp_available(root=None):
    """True when the MCP server the deny redirects to actually exists.

    The deny reason points Claude at mcp__phone__ask_on_phone; if
    mcp/server.py is missing (not shipped yet, or deleted by the user)
    that tool cannot exist, and denying would leave Claude with NO way to
    ask the user anything. Silence (terminal question proceeds) is then
    the only safe answer.
    """
    return ((_PLUGIN_ROOT if root is None else Path(root))
            / "mcp" / "server.py").exists()


_REASON = ("Phone mode is on for this session - the user is away from the "
           "terminal. Ask this question via the mcp__phone__ask_on_phone "
           "tool instead of AskUserQuestion (pass the question text, and an "
           "options array when discrete choices exist; free-text replies are "
           "always accepted; send one ask_on_phone call per question; the "
           "full tool name may carry a plugin namespace prefix - find it "
           "via tool search if the short name misses).")


def main():
    from lib import phonelib

    try:
        # decode explicitly: sys.stdin's locale encoding (e.g. LANG=C ->
        # ASCII) must not crash the hook on a non-ASCII payload
        data = json.loads(sys.stdin.buffer.read()
                          .decode("utf-8", errors="replace"))
    except ValueError:
        return  # malformed/empty stdin: no opinion
    if not isinstance(data, dict):
        return

    sid = data.get("session_id", "")
    cfg = phonelib.load_config()
    if not phonelib.active(sid, cfg):
        return  # mode off/paused: the terminal question is the right call

    if not _mcp_available():
        return  # no ask_on_phone tool to redirect to; let the terminal ask

    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": _REASON}}))


if __name__ == "__main__":
    try:
        main()
        # flush NOW so a dead pipe (Claude Code gone) EPIPEs inside this
        # handler instead of at interpreter-shutdown flush (exit 120)
        sys.stdout.flush()
    except Exception as e:  # ANY failure: stay silent, keep the native flow
        try:
            from lib import phonelib
            phonelib.log_error(f"pre_ask_user_question hook: {e}")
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
