#!/usr/bin/env python3
"""PermissionRequest hook: forward Claude Code permission prompts to the
phone via Telegram and translate the reply into an allow/deny/ask decision.

Contract with Claude Code:
- JSON payload on stdin (session_id, cwd, tool_name, tool_input, ...).
- Printing {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
  "decision": {"behavior": ...}}} decides the request.
- Exit 0 with NO output = no opinion (native permission flow untouched).

Fail-open everywhere: a crashing hook can break the user's session, so any
problem at all means exit 0 silently.
"""
import json, os, sys
from pathlib import Path

# The hook is run as `python3 <script>` from an arbitrary cwd; make the
# plugin root importable regardless.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_ALLOW = {"allow", "yes", "y", "approve", "ok"}
_DENY = {"deny", "no", "n", "reject", "block"}


def main():
    from lib import phonelib

    try:
        data = json.loads(sys.stdin.read())
    except (ValueError, UnicodeDecodeError):
        return  # malformed/empty stdin: no opinion
    if not isinstance(data, dict):
        return

    sid = data.get("session_id", "")
    cfg = phonelib.load_config()
    if not phonelib.active(sid, cfg):
        return  # fast path: no Telegram traffic when the mode is off

    tool_name = data.get("tool_name") or "?"
    tool_input = data.get("tool_input")
    detail = None
    if tool_name == "Bash" and isinstance(tool_input, dict):
        cmd = tool_input.get("command")
        if isinstance(cmd, str) and cmd:
            detail = cmd  # the command itself reads better than a JSON dump
    if detail is None:
        detail = json.dumps(tool_input, ensure_ascii=False)
    detail = detail[:1000]

    message = (f"\U0001f510 {phonelib.project_tag(data.get('cwd'))} "
               f"Claude wants to run {tool_name}:\n{detail}")
    reply = phonelib.ask(sid, message, options=["Allow", "Deny"],
                         timeout=cfg["permission_timeout"], cfg=cfg)

    norm = reply.strip().lower() if isinstance(reply, str) else None
    if norm in _ALLOW:
        behavior = "allow"
    elif norm in _DENY:
        behavior = "deny"
    else:
        # timeout, unrecognized text, or any soft failure: fall back to the
        # terminal prompt. NEVER auto-allow.
        behavior = "ask"

    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PermissionRequest",
        "decision": {"behavior": behavior}}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # ANY failure: stay silent, keep the native flow
        try:
            from lib import phonelib
            phonelib.log_error(f"permission_request hook: {e}")
        except Exception:
            pass
    sys.exit(0)
