#!/usr/bin/env python3
"""Stdio MCP server for the claude-phone plugin.

Claude Code launches this once per session (plugin.json mcpServers) and
speaks MCP over stdio: newline-delimited JSON-RPC 2.0, one JSON object per
line, no Content-Length framing. Exposes two tools:

- ask_on_phone: send a question to the user's phone via Telegram (through
  lib/phonelib.ask) and wait for the reply.
- phone_status: report configured/enabled/paused state as JSON text.

Hard rules honored here:
- stdout carries ONLY protocol responses, each flushed immediately;
  diagnostics go to phonelib.log_error (never stdout/stderr noise).
- No input, however malformed, may kill the server; every loop iteration
  is exception-guarded. Per-request failures become JSON-RPC errors when
  an id is known, and are logged-and-skipped otherwise.
- EOF on stdin is a clean exit 0.

The file doubles as an importable module (tests exercise the helpers), so
all work happens in serve() behind the __main__ guard.
"""
import json
import os
import sys
from pathlib import Path

# Run as `python3 <plugin>/mcp/server.py` from an arbitrary cwd; make the
# plugin root importable so `from lib import phonelib` resolves.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import phonelib

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "claude-phone", "version": "0.1.0"}

# MCP tool calls have their own client-side timeout; never wait longer than
# this even if the user configured a larger reply_timeout — a predictable
# bound beats a reply that arrives after the client already gave up.
MAX_WAIT = 480

MAX_OPTIONS = 10       # more buttons than this is unusable on a phone
MAX_OPTION_LEN = 64    # keep button labels tappable/renderable

TOOLS = [
    {
        "name": "ask_on_phone",
        "description": (
            "Ask the user a question on their phone via Telegram and wait "
            "for their reply. Use when phone mode is on and the user is "
            "away from the terminal. Returns the user's reply text."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The question to ask the user.",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "2-6 short choices rendered as tappable buttons; "
                        "free-text replies are always accepted too"),
                },
                "context": {
                    "type": "string",
                    "description": (
                        "one short line of context shown before the "
                        "question"),
                },
            },
            "required": ["question"],
        },
    },
    {
        "name": "phone_status",
        "description": (
            "Check whether phone mode (Telegram forwarding) is configured, "
            "enabled for this session, and not paused."),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class InvalidParams(ValueError):
    """Raised by tool handlers for caller mistakes -> JSON-RPC -32602."""


def _session_id():
    # The MCP server process may or may not inherit CLAUDE_SESSION_ID;
    # fall back to a stable "mcp" scope (empty string counts as unset)
    return os.environ.get("CLAUDE_SESSION_ID") or "mcp"


def _clean_options(options):
    """Normalize a caller-supplied options array for phonelib.ask.

    Coerces every entry via str(), trims whitespace, caps each label at
    MAX_OPTION_LEN chars, drops empties, and keeps at most MAX_OPTIONS.
    Returns None when nothing usable remains (ask then renders no buttons).
    """
    if not options:
        return None
    cleaned = []
    for o in options:
        label = str(o).strip()[:MAX_OPTION_LEN]
        if label:
            cleaned.append(label)
    return cleaned[:MAX_OPTIONS] or None


def _tool_text(text, is_error=False):
    out = {"content": [{"type": "text", "text": text}]}
    if is_error:
        out["isError"] = True
    return out


def _ask_on_phone(args):
    question = args.get("question")
    if not isinstance(question, str) or not question.strip():
        raise InvalidParams("question must be a non-empty string")
    options = args.get("options")
    if options is not None and not isinstance(options, list):
        raise InvalidParams("options must be an array of strings")
    cleaned = _clean_options(options)

    cfg = phonelib.load_config()
    sid = _session_id()
    if not phonelib.configured(cfg):
        return _tool_text("Phone is not configured. Ask the user in the "
                          "terminal instead.", is_error=True)
    if phonelib.is_paused():
        return _tool_text("Phone notifications are paused (user sent "
                          "/pause). Ask in the terminal instead.",
                          is_error=True)
    # Deliberately NOT gated on is_enabled(sid): the skill/hooks decide WHEN
    # Claude uses this tool; an explicit call with the phone configured must
    # work even if this session's flag is off (e.g. Claude calls it right
    # after /phone on, before the flag write is visible). Requiring the flag
    # would only add a confusing extra failure mode.
    text = ""
    context = args.get("context")
    if isinstance(context, str) and context.strip():
        text = context.strip() + "\n\n"
    text += f"❓ {phonelib.project_tag()} {question}"

    timeout = max(1, min(cfg.get("reply_timeout", MAX_WAIT), MAX_WAIT))
    reply = phonelib.ask(sid, text, options=cleaned, timeout=timeout, cfg=cfg)
    if reply is None:
        return _tool_text(
            f"No reply from the phone within {timeout}s. Fall back to "
            "asking in the terminal, or proceed with the safest reasonable "
            "default and say so.", is_error=True)
    return _tool_text(f"The user replied: {reply}")


def _phone_status():
    """Never errors: each field is guarded so a broken state file degrades
    to false instead of failing the whole status call."""
    sid = _session_id()
    status = {"configured": False, "enabled_for_session": False,
              "paused": False, "session_id": sid}
    try:
        status["configured"] = bool(phonelib.configured())
    except Exception as e:
        phonelib.log_error(f"mcp phone_status configured: {e}")
    try:
        status["enabled_for_session"] = bool(phonelib.is_enabled(sid))
    except Exception as e:
        phonelib.log_error(f"mcp phone_status enabled: {e}")
    try:
        status["paused"] = bool(phonelib.is_paused())
    except Exception as e:
        phonelib.log_error(f"mcp phone_status paused: {e}")
    return _tool_text(json.dumps(status))


def _result(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": code, "message": message}}


def _tools_call(rid, params):
    params = params if isinstance(params, dict) else {}
    name = params.get("name")
    args = params.get("arguments")
    args = args if isinstance(args, dict) else {}
    if name == "ask_on_phone":
        return _result(rid, _ask_on_phone(args))
    if name == "phone_status":
        return _result(rid, _phone_status())
    raise InvalidParams(f"unknown tool: {name!r}")


def _dispatch(rid, req):
    method = req.get("method")
    if not isinstance(method, str) or not method:
        return _error(rid, -32600, "invalid request: no method")
    if method == "initialize":
        return _result(rid, {"protocolVersion": PROTOCOL_VERSION,
                             "capabilities": {"tools": {}},
                             "serverInfo": dict(SERVER_INFO)})
    if method == "tools/list":
        return _result(rid, {"tools": TOOLS})
    if method == "tools/call":
        return _tools_call(rid, req.get("params"))
    if method == "ping":
        # MCP keepalive: clients may probe liveness; an error here would
        # read as an unhealthy server
        return _result(rid, {})
    return _error(rid, -32601, f"method not found: {method}")


def handle_line(raw):
    """One input line -> one response dict, or None when nothing must be
    sent (blank line, unparseable garbage, notification)."""
    line = raw.decode("utf-8", errors="replace").strip()
    if not line:
        return None
    try:
        req = json.loads(line)
    except ValueError:
        # No id is recoverable from an unparseable line, so there is
        # nothing to address a -32700 to; log and move on (real MCP
        # clients never send garbage).
        phonelib.log_error("mcp: dropped unparseable input line")
        return None
    if not isinstance(req, dict):
        phonelib.log_error("mcp: dropped non-object request")
        return None
    if "id" not in req:
        return None  # notification (notifications/initialized etc.): silence
    rid = req.get("id")
    try:
        return _dispatch(rid, req)
    except InvalidParams as e:
        return _error(rid, -32602, str(e))
    except Exception as e:
        phonelib.log_error(f"mcp: internal error handling request: {e}")
        return _error(rid, -32603, "internal error")


def serve(stdin=None, stdout=None):
    """Blocking request loop. Returns on EOF (or unusable pipes)."""
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout
    while True:
        try:
            raw = stdin.readline()
        except Exception as e:  # a broken stdin can never recover
            phonelib.log_error(f"mcp: stdin read failed: {e}")
            return
        if not raw:  # EOF: client is gone; exit cleanly
            return
        try:
            resp = handle_line(raw)
        except Exception as e:  # belt-and-braces: the loop must survive
            phonelib.log_error(f"mcp: unexpected error: {e}")
            continue
        if resp is None:
            continue
        try:
            # ensure_ascii stays on: the wire is ASCII-safe regardless of
            # the stdout locale encoding
            print(json.dumps(resp), file=stdout, flush=True)
        except Exception as e:  # stdout gone: no client left to serve
            phonelib.log_error(f"mcp: stdout write failed: {e}")
            return


if __name__ == "__main__":
    try:
        serve()
    except Exception as e:  # never a traceback on stdout/stderr
        try:
            phonelib.log_error(f"mcp: fatal: {e}")
        except Exception:
            pass
    finally:
        try:
            sys.stdout.flush()
        except Exception:
            pass
        try:
            # neutralize the interpreter-shutdown flush: point fd 1 at
            # /dev/null so a dead pipe can never turn exit 0 into 120
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except Exception:
            pass
    sys.exit(0)
