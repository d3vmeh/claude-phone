#!/usr/bin/env python3
"""PermissionRequest hook: forward Claude Code permission prompts to the
phone via Telegram and translate the reply into an allow/deny decision (or
no opinion, which falls back to the native terminal prompt).

Contract with Claude Code:
- JSON payload on stdin (session_id, cwd, tool_name, tool_input, ...).
- Printing {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
  "decision": {"behavior": ...}}} decides the request; the ONLY defined
  behaviors are "allow" and "deny".
- Exit 0 with NO output = no opinion (native permission flow untouched).
  Timeouts and unrecognized replies take this path: there is no "ask"
  behavior in the contract, so falling back to the terminal prompt means
  printing nothing at all.

Fail-open everywhere: a crashing hook can break the user's session, so any
problem at all means exit 0 silently.
"""
import json, os, sys
from pathlib import Path

# The hook is run as `python3 <script>` from an arbitrary cwd; make the
# plugin root importable regardless.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# no "ok" here: it is the Stop hook's idle ack, and a cross-session "ok"
# meant for a Stop question can be routed to a newer permission pending —
# it must never silently allow a tool. Unrecognized replies fall back to
# the native terminal prompt instead.
_ALLOW = {"allow", "yes", "y", "approve"}
_DENY = {"deny", "no", "n", "reject", "block"}

# hooks.json wires WIRED_TIMEOUT seconds for this hook; stay under it.
# Claude Code SIGKILLs the subprocess at that limit, which would orphan the
# phone question and leave the terminal prompt unanswered, so our wait must
# always end first. tests/test_packaging.py asserts hooks.json matches.
WIRED_TIMEOUT = 570
HOOK_TIMEOUT_MARGIN = 30
_MAX_WAIT = WIRED_TIMEOUT - HOOK_TIMEOUT_MARGIN  # 540s
# ask() sends the Telegram message BEFORE its reply wait starts, and that
# HTTP call can take up to ~40s (phonelib's _http_timeout); reserve it so
# send-time + wait-time still fits inside _MAX_WAIT.
SEND_BUDGET = 45


def summarize_tool_input(tool_name, tool_input):
    """Human-readable summary of a tool call for a phone screen.

    Bash shows the command itself; file editors show the path plus short
    old/new prefixes; everything else falls back to a JSON dump. The caller
    applies the overall length cap.
    """
    if isinstance(tool_input, dict):
        if tool_name == "Bash":
            cmd = tool_input.get("command")
            if isinstance(cmd, str) and cmd:
                return cmd  # reads better than a JSON dump
        elif tool_name in ("Edit", "Write", "NotebookEdit"):
            path = tool_input.get("file_path") or tool_input.get("notebook_path")
            if isinstance(path, str) and path:
                lines = [path]
                old = tool_input.get("old_string")
                if isinstance(old, str) and old:
                    lines.append(f"- old: {old[:200]}")
                # new_string (Edit), content (Write), new_source (NotebookEdit)
                for key in ("new_string", "content", "new_source"):
                    new = tool_input.get(key)
                    if isinstance(new, str) and new:
                        lines.append(f"+ new: {new[:200]}")
                        break
                return "\n".join(lines)
    return json.dumps(tool_input, ensure_ascii=False)


def main():
    from lib import phonelib

    try:
        # decode explicitly: sys.stdin's locale encoding (e.g. LANG=C ->
        # ASCII) must not turn a non-ASCII payload into a silent no-opinion
        data = json.loads(sys.stdin.buffer.read()
                          .decode("utf-8", errors="replace"))
    except ValueError:
        return  # malformed/empty stdin: no opinion
    if not isinstance(data, dict):
        return

    sid = data.get("session_id", "")
    cfg = phonelib.load_config()
    if not phonelib.active(sid, cfg):
        return  # fast path: no Telegram traffic when the mode is off

    tool_name = data.get("tool_name") or "?"
    detail = summarize_tool_input(tool_name, data.get("tool_input"))[:1000]

    # clamp below _MAX_WAIT minus the pre-wait send window: ask() may burn
    # SEND_BUDGET seconds sending the message before the reply wait starts
    timeout = cfg["permission_timeout"]
    cap = _MAX_WAIT - SEND_BUDGET
    if timeout > cap:
        phonelib.log_error(f"permission_timeout {timeout} clamped to "
                           f"{cap}s (hooks.json kills the hook at "
                           f"{WIRED_TIMEOUT}s, minus the send budget)")
        timeout = cap

    message = (f"\U0001f510 {phonelib.project_tag(data.get('cwd'))} "
               f"Claude wants to run {tool_name}:\n{detail}")
    reply = phonelib.ask(sid, message, options=["Allow", "Deny"],
                         timeout=timeout, cfg=cfg)

    norm = reply.strip().lower() if isinstance(reply, str) else None
    if norm in _ALLOW:
        behavior = "allow"
    elif norm in _DENY:
        behavior = "deny"
    else:
        # timeout, unrecognized text, or any soft failure: print NOTHING so
        # Claude Code falls back to the native terminal prompt ("no opinion"
        # per the contract; "ask" is not a defined behavior). NEVER
        # auto-allow.
        return

    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PermissionRequest",
        "decision": {"behavior": behavior}}}))


if __name__ == "__main__":
    try:
        main()
        # flush NOW so a dead pipe (Claude Code gone) EPIPEs inside this
        # handler instead of at interpreter-shutdown flush (exit 120)
        sys.stdout.flush()
    except Exception as e:  # ANY failure: stay silent, keep the native flow
        try:
            from lib import phonelib
            phonelib.log_error(f"permission_request hook: {e}")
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
