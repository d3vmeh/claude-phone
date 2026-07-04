#!/usr/bin/env python3
"""PostToolUseFailure hook: when phone mode is on, text the user a short
alert about a failed tool call.

Alert-only: no reply is expected and nothing is ever blocked. A per-session
rate limit (phonelib.alert_gate, cfg error_alert_interval) keeps a burst of
failures from spamming the phone.

Contract with Claude Code:
- JSON payload on stdin (session_id, cwd, tool_name, error/tool_response, ...).
- This hook NEVER prints to stdout and always exits 0.

Fail-open everywhere: a crashing hook can break the user's session, so any
problem at all means exit 0 silently.
"""
import json, os, sys
from pathlib import Path

# The hook is run as `python3 <script>` from an arbitrary cwd; make the
# plugin root importable regardless.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main():
    from lib import phonelib

    try:
        # decode explicitly: sys.stdin's locale encoding (e.g. LANG=C ->
        # ASCII) must not crash the hook on a non-ASCII payload
        data = json.loads(sys.stdin.buffer.read()
                          .decode("utf-8", errors="replace"))
    except ValueError:
        return  # malformed/empty stdin: nothing to alert about
    if not isinstance(data, dict):
        return

    sid = data.get("session_id", "")
    cfg = phonelib.load_config()
    if not phonelib.active(sid, cfg):
        return  # fast path: no Telegram traffic when the mode is off

    if not phonelib.alert_gate(sid, cfg["error_alert_interval"]):
        return  # alerted recently for this session; stay quiet

    # tool_response may be an object rather than a string -> str() it
    snippet = str(data.get("error") or data.get("tool_response") or "")[:400]
    if not snippet:
        snippet = "(no error detail)"
    # _http_timeout=10: hooks.json marks this hook "async": true, but async
    # is not a documented hook field — if a Claude Code version ignores it,
    # this send runs synchronously inside the turn, so keep it short. A
    # dropped alert beats a 40s stall on every tool failure.
    phonelib.notify(f"⚠️ {phonelib.project_tag(data.get('cwd'))} "
                    f"{data.get('tool_name') or '?'} failed:\n{snippet}",
                    cfg=cfg, _http_timeout=10)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # ANY failure: stay silent
        try:
            from lib import phonelib
            phonelib.log_error(f"post_tool_failure hook: {e}")
        except Exception:
            pass
    sys.exit(0)
