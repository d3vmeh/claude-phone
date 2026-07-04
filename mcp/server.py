#!/usr/bin/env python3
"""Stdio MCP server for the claude-phone plugin.

Claude Code launches this once per session (plugin.json mcpServers) and
speaks MCP over stdio: newline-delimited JSON-RPC 2.0, one JSON object per
line, no Content-Length framing. Exposes two tools:

- ask_on_phone: send a question to the user's phone via Telegram and wait
  for the reply — in short SLICES, so the server can emit progress
  heartbeats (clients reset their tool timeout on notifications/progress),
  honor notifications/cancelled for the in-flight call, and notice stdin
  EOF instead of orphaning a 480s wait.
- phone_status: report configured/enabled/paused state as JSON text.

Hard rules honored here:
- stdout carries ONLY protocol messages, each flushed immediately;
  diagnostics go to phonelib.log_error (never stdout/stderr noise).
- No input, however malformed, may kill the server; every loop iteration
  is exception-guarded. Per-request failures become JSON-RPC errors when
  an id is known, and are logged-and-skipped otherwise.
- EOF on stdin is a clean exit 0; so is SIGINT (Claude Code shutdown
  sends SIGINT then SIGTERM — neither may produce a traceback).

Input is consumed by a dedicated reader thread feeding a queue: requests
arriving while a tool call is mid-wait stay queued FIFO and are served
after it completes; ONLY a notifications/cancelled for the in-flight
request is acted on early (consumed mid-wait).

The file doubles as an importable module (tests exercise the helpers), so
all work happens in serve() behind the __main__ guard.
"""
import collections
import json
import os
import queue
import sys
import threading
import time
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

# Between wait slices the server heartbeats/checks cancellation and EOF.
# CLAUDE_PHONE_SLICE overrides the slice length (tests use tiny slices).
DEFAULT_SLICE = 15.0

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


# Returned instead of a response dict when NOTHING may be written for the
# request: per the MCP spec, receivers SHOULD NOT send a response for a
# request that was cancelled via notifications/cancelled (the TS SDK logs
# unknown-id errors when one arrives anyway). handle_line/serve skip the
# write entirely when they see this sentinel.
NO_RESPONSE = object()


def _session_id():
    # The MCP server process may or may not inherit CLAUDE_SESSION_ID;
    # fall back to a stable "mcp" scope (empty string counts as unset)
    return os.environ.get("CLAUDE_SESSION_ID") or "mcp"


def _slice_seconds():
    raw = os.environ.get("CLAUDE_PHONE_SLICE") or ""
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_SLICE
    return min(max(val, 0.05), 60.0)


def _clean_options(options):
    """Normalize a caller-supplied options array for phonelib.

    Coerces every entry via str(), trims whitespace, caps each label at
    MAX_OPTION_LEN chars, drops empties, and keeps at most MAX_OPTIONS.
    Returns None when nothing usable remains (no buttons are rendered).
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


# --- stdin reader + shared server context ------------------------------------

class _StdinReader:
    """Owns stdin: a daemon thread pushes raw lines into a queue so the
    main loop can watch for cancellation/EOF while a tool call is
    mid-wait. EOF is signalled twice: an Event (checkable from anywhere)
    plus a None sentinel that wakes a blocked queue.get.

    The thread reads the RAW fd with os.read, never the BufferedReader:
    a daemon thread blocked inside BufferedReader.readline() holds the
    buffer lock, and CPython interpreter shutdown ABORTS the process
    ("could not acquire lock ... at interpreter shutdown", SIGABRT) when
    it tries to close the busy buffer — exactly what happens on SIGINT
    mid-session. Raw reads hold no such lock. Objects without a fileno
    (unit-test streams) fall back to readline."""

    def __init__(self, stdin):
        self.queue = queue.Queue()
        self.eof = threading.Event()
        self._stdin = stdin
        try:
            self._fd = stdin.fileno()
        except (AttributeError, OSError, ValueError):
            self._fd = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def _log(self, e):
        try:
            phonelib.log_error(f"mcp: stdin read failed: {e}")
        except Exception:
            pass

    def _run(self):
        buf = b""
        while True:
            try:
                if self._fd is not None:
                    chunk = os.read(self._fd, 65536)
                else:
                    chunk = self._stdin.readline()
            except Exception as e:  # a broken stdin can never recover
                self._log(e)
                break
            if not chunk:  # EOF
                break
            buf += chunk
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                self.queue.put(buf[:nl + 1])
                buf = buf[nl + 1:]
        if buf.strip():
            self.queue.put(buf)  # final unterminated line still counts
        self.eof.set()
        self.queue.put(None)


def _is_cancellation(raw, req_id):
    """True when the raw line is a notifications/cancelled aimed at the
    in-flight request id. Parse failures are False (the line then queues
    for normal handling, which logs it)."""
    try:
        msg = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return False
    if not isinstance(msg, dict) or "id" in msg:
        return False
    if msg.get("method") != "notifications/cancelled":
        return False
    params = msg.get("params")
    got = params.get("requestId") if isinstance(params, dict) else None
    # lenient id match: clients may echo a numeric id as a string
    return got == req_id or str(got) == str(req_id)


class _Ctx:
    """Shared server state: the reader thread's queue, the FIFO backlog of
    lines received mid-wait but not yet served, and the protocol writer."""

    def __init__(self, reader, stdout):
        self.reader = reader
        self.backlog = collections.deque()
        self._stdout = stdout

    def write(self, obj):
        # ensure_ascii stays on (json.dumps default): the wire is
        # ASCII-safe regardless of the stdout locale encoding
        print(json.dumps(obj), file=self._stdout, flush=True)

    def eof_seen(self):
        return self.reader.eof.is_set()

    def next_line(self):
        """Next input line to serve (backlog first), or None on EOF."""
        if self.backlog:
            return self.backlog.popleft()
        while True:
            try:
                raw = self.reader.queue.get(timeout=0.5)
            except queue.Empty:
                # the None sentinel may have been consumed by a mid-wait
                # drain; the Event still marks EOF
                if self.reader.eof.is_set():
                    return None
                continue
            if raw is None:  # EOF sentinel; nothing queued before it
                return None
            return raw

    def take_cancellation(self, req_id):
        """Drain everything queued so far into the backlog, consuming (and
        reporting) any notifications/cancelled aimed at req_id. Everything
        else keeps FIFO order and is served after the in-flight call —
        only cancellation acts early, by design."""
        hit = False
        while True:
            try:
                raw = self.reader.queue.get_nowait()
            except queue.Empty:
                break
            if raw is None:  # EOF sentinel; eof_seen() covers it
                break
            if _is_cancellation(raw, req_id):
                hit = True
                continue
            self.backlog.append(raw)
        return hit


# --- the sliced phone wait ----------------------------------------------------

class _FakeWait:
    """CLAUDE_PHONE_FAKE flavor of the wait.

    phonelib.ask() owns the whole fake seam (records the ask to
    fake_asks.jsonl, honors CLAUDE_PHONE_FAKE_REPLY and _DELAY) — the seam
    must stay in ONE place or the MCP fake path would drift from the
    hooks'. ask() is a single blocking call, so it runs in a worker thread
    and poll() joins it in slices: the slice loop (progress heartbeats,
    cancellation, EOF) is exercised exactly as in production."""

    def __init__(self, sid, text, options, total, cfg):
        self._box = {}

        def run():
            self._box["reply"] = phonelib.ask(sid, text, options=options,
                                              timeout=total, cfg=cfg)

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def poll(self, seconds):
        self._thread.join(seconds)
        if self._thread.is_alive():
            return False, None
        return True, self._box.get("reply")

    def abort(self):
        pass  # fake mode registers nothing with the broker


class _BrokerWait:
    """Real flavor: the question was already sent (send_question); each
    poll is a wait_for_reply slice with cleanup=False so the pending
    survives empty slices. abort() withdraws the pending — the broker then
    drops a late reply as unroutable, which is the correct outcome for a
    cancelled/abandoned question."""

    def __init__(self, rid, cfg):
        self.rid = rid
        self._cfg = cfg

    def poll(self, seconds):
        reply = phonelib.wait_for_reply(self.rid, seconds, cfg=self._cfg,
                                        cleanup=False)
        return (reply is not None), reply

    def abort(self):
        phonelib.cancel_request(self.rid)


def _sliced_wait(waiter, total, ctx=None, req_id=None, progress_token=None):
    """Wait for the phone reply in short slices instead of one long block.

    Between slices: honor notifications/cancelled for THIS request, abandon
    the wait on stdin EOF, and (when the call carried a progressToken) emit
    a notifications/progress heartbeat — clients reset their per-tool
    timeout on progress, so a long phone wait no longer races the client's
    tool timeout. Returns (outcome, reply) with outcome one of "reply",
    "timeout", "cancelled", "eof".
    """
    slice_s = _slice_seconds()
    start = time.monotonic()
    while True:
        remaining = total - (time.monotonic() - start)
        if remaining <= 0:
            waiter.abort()
            return "timeout", None
        done, reply = waiter.poll(min(slice_s, remaining))
        if done:
            return "reply", reply
        if ctx is not None:
            if ctx.take_cancellation(req_id):
                waiter.abort()
                return "cancelled", None
            if ctx.eof_seen():
                waiter.abort()
                return "eof", None
            if progress_token is not None:
                try:
                    ctx.write({"jsonrpc": "2.0",
                               "method": "notifications/progress",
                               "params": {
                                   "progressToken": progress_token,
                                   "progress": round(time.monotonic() - start, 1),
                                   "total": total,
                                   "message": "Waiting for phone reply..."}})
                except Exception as e:
                    # a failed heartbeat must not abort a live phone wait
                    phonelib.log_error(f"mcp: progress write failed: {e}")


# --- tools ----------------------------------------------------------------------

def _ask_on_phone(args, ctx=None, req_id=None, progress_token=None):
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

    total = max(1, min(cfg.get("reply_timeout", MAX_WAIT), MAX_WAIT))
    if phonelib._fake_mode():
        waiter = _FakeWait(sid, text, cleaned, total, cfg)
    else:
        rid = phonelib.send_question(sid, text, options=cleaned,
                                     timeout=total, cfg=cfg)
        if rid is None:
            return _tool_text("Could not send the question to the phone "
                              "(Telegram send failed; see the plugin error "
                              "log). Ask in the terminal instead.",
                              is_error=True)
        waiter = _BrokerWait(rid, cfg)

    outcome, reply = _sliced_wait(waiter, total, ctx=ctx, req_id=req_id,
                                  progress_token=progress_token)
    if outcome == "cancelled":
        # the pending was already withdrawn (waiter.abort); per the MCP
        # spec no response may be sent for a cancelled request id, so the
        # whole result is dropped rather than answered with an error text
        return NO_RESPONSE
    if outcome == "eof":
        # client is gone; this response is best-effort (serve() exits next)
        return _tool_text("Client disconnected; the phone question was "
                          "withdrawn.", is_error=True)
    if reply is None:  # "timeout", or fake-mode scripted no-answer
        return _tool_text(
            f"No reply from the phone within {total}s. Fall back to "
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


# --- JSON-RPC plumbing ------------------------------------------------------------

def _result(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": code, "message": message}}


def _tools_call(rid, params, ctx=None):
    params = params if isinstance(params, dict) else {}
    name = params.get("name")
    args = params.get("arguments")
    args = args if isinstance(args, dict) else {}
    if name == "ask_on_phone":
        meta = params.get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        out = _ask_on_phone(args, ctx=ctx, req_id=rid, progress_token=token)
        if out is NO_RESPONSE:  # cancelled mid-wait: never answer this id
            return NO_RESPONSE
        return _result(rid, out)
    if name == "phone_status":
        return _result(rid, _phone_status())
    raise InvalidParams(f"unknown tool: {name!r}")


def _dispatch(rid, req, ctx=None):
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
        return _tools_call(rid, req.get("params"), ctx=ctx)
    if method == "ping":
        # MCP keepalive: clients may probe liveness; an error here would
        # read as an unhealthy server
        return _result(rid, {})
    return _error(rid, -32601, f"method not found: {method}")


def handle_line(raw, ctx=None):
    """One input line -> one response dict, or None when nothing must be
    sent (blank line, unparseable garbage, notification, or a request that
    was cancelled mid-wait — see NO_RESPONSE)."""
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
        resp = _dispatch(rid, req, ctx=ctx)
        # NO_RESPONSE: the request was cancelled mid-wait; MCP receivers
        # SHOULD NOT respond to cancelled requests, so write nothing
        return None if resp is NO_RESPONSE else resp
    except InvalidParams as e:
        return _error(rid, -32602, str(e))
    except Exception as e:
        phonelib.log_error(f"mcp: internal error handling request: {e}")
        return _error(rid, -32603, "internal error")


def serve(stdin=None, stdout=None):
    """Blocking request loop. Returns on EOF (or unusable pipes)."""
    stdin = stdin if stdin is not None else sys.stdin.buffer
    stdout = stdout if stdout is not None else sys.stdout
    reader = _StdinReader(stdin)
    reader.start()
    ctx = _Ctx(reader, stdout)
    while True:
        raw = ctx.next_line()
        if raw is None:  # EOF: client gone; exit cleanly
            return
        try:
            resp = handle_line(raw, ctx)
        except Exception as e:  # belt-and-braces: the loop must survive
            phonelib.log_error(f"mcp: unexpected error: {e}")
            continue
        if resp is None:
            continue
        try:
            ctx.write(resp)
        except Exception as e:  # stdout gone: no client left to serve
            phonelib.log_error(f"mcp: stdout write failed: {e}")
            return


if __name__ == "__main__":
    try:
        serve()
    except KeyboardInterrupt:
        # normal Claude Code shutdown: SIGINT, then SIGTERM ~400ms later.
        # Exiting 130 with a traceback on stderr would break the "nothing
        # but protocol on the pipes" invariant, so swallow it silently.
        pass
    except BaseException as e:  # never a traceback on stdout/stderr
        try:
            phonelib.log_error(f"mcp: fatal: {type(e).__name__}: {e}")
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
