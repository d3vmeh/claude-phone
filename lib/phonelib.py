"""Shared library for the claude-phone plugin. Python stdlib only."""
import errno, fcntl, hashlib, json, os, time, urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path

API_BASE = "https://api.telegram.org"

# reply_timeout 480 (not 540): the Stop hook's wait budget is 540s and up
# to ~45s of it can go to the send_message HTTP call before the reply wait
# even starts, so the default wait must leave that headroom.
_DEFAULTS = {"bot_token": None, "chat_id": None,
             "permission_timeout": 300, "reply_timeout": 480,
             "error_alert_interval": 120}

def data_dir():
    d = os.environ.get("CLAUDE_PLUGIN_DATA")
    p = Path(d) if d else Path.home() / ".claude" / "plugins" / "data" / "claude-phone"
    try:
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        # unconditional (idempotent): also tightens a pre-existing loose dir
        os.chmod(p, 0o700)
    except OSError:
        pass
    return p

def _subdir(name):
    d = data_dir() / name
    try:
        if not d.is_dir():
            d.mkdir(mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)  # mkdir's mode is umask-masked; enforce
    except OSError:
        pass
    return d

def _atomic_write(path, text, mode=0o600):
    """Write text to path atomically via a same-dir temp file + os.replace.

    The temp file is created with `mode` (default 0o600: everything we
    persist is private state) so the final file never exists with looser
    permissions. Raises OSError to the caller on failure; the temp file is
    cleaned up on ANY exception (including KeyboardInterrupt) before it
    propagates.

    CAVEAT: the temp name embeds only the PID, so two THREADS of one process
    writing the SAME path concurrently could interleave via the stranded-temp
    unlink+retry below (thread B unlinking thread A's live temp). Impossible
    in this lib's current call graph (offset/offset.token writes are
    flock-serialized; other paths are written by their owner only), but a
    future multithreaded caller (e.g. an MCP server) must not write the same
    path from concurrent threads.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    perm = mode
    try:
        fd = os.open(tmp, flags, perm)
    except FileExistsError:
        # A stranded temp from an interrupted write (same PID, possibly a
        # dead process whose PID was reused) would wedge every future write
        # of this file; clear it and retry once.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        fd = os.open(tmp, flags, perm)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def log_error(msg):
    try:
        # single-line entries only: embedded newlines (possibly attacker-
        # influenced text) must not forge extra log records
        msg = " ".join(str(msg).splitlines())
        # O_NOFOLLOW: never append through a planted symlink
        fd = os.open(data_dir() / "error.log",
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                     0o600)
        with os.fdopen(fd, "w") as f:
            try:
                if os.fstat(fd).st_size > 1_000_000:
                    os.ftruncate(fd, 0)  # crude 1 MB cap; no rotation
            except OSError:
                pass
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except OSError:
        pass

_config_warned = False  # one bad-chat_id diagnostic per process

def load_config():
    global _config_warned
    cfg = dict(_DEFAULTS)
    f = data_dir() / "config.json"
    if f.exists():
        try:
            loaded = json.loads(f.read_text())
            if isinstance(loaded, dict):
                cfg.update(loaded)
            else:
                log_error("config.json not an object; using defaults")
        except (ValueError, OSError):
            log_error("config.json unreadable; using defaults")
    env_tok = os.environ.get("CLAUDE_PLUGIN_OPTION_BOT_TOKEN")
    if env_tok:
        cfg["bot_token"] = env_tok
    # a hand-edited config may hold numbers as strings; coerce or fall back
    # so downstream arithmetic never TypeErrors
    for k in ("permission_timeout", "reply_timeout", "error_alert_interval"):
        try:
            cfg[k] = int(cfg[k])
        except (TypeError, ValueError):
            cfg[k] = _DEFAULTS[k]
    cid = cfg.get("chat_id")
    if cid is not None and not isinstance(cid, int):
        # Telegram chat ids are integers (updates carry ints); a string id
        # would silently never match, so coerce numeric strings
        try:
            cfg["chat_id"] = int(str(cid).strip())
        except ValueError:
            cfg["chat_id"] = None
            if not _config_warned:
                _config_warned = True
                log_error(f"config chat_id {cid!r} is not an integer; ignored")
    return cfg

def save_config(cfg):
    """Persist cfg to config.json. Returns True on success, False on
    failure (already logged) — callers with a user in front of them
    (phone_ctl setup) must be able to report a token that did NOT stick."""
    try:
        _atomic_write(data_dir() / "config.json", json.dumps(cfg, indent=2), 0o600)
        return True
    except OSError:
        log_error("save_config failed; config not persisted")
        return False

def _session_file(session_id):
    d = _subdir("sessions")
    if session_id is None:
        return d / "_global.json"
    safe = "".join(c for c in str(session_id) if c.isalnum() or c in "-_") or "unknown"
    return d / f"sess-{safe}.json"

def is_enabled(session_id):
    for f in (_session_file(session_id), _session_file(None)):
        try:
            if f.exists() and json.loads(f.read_text()).get("enabled"):
                return True
        except (ValueError, OSError):
            pass
    return False

def set_enabled(session_id, on):
    try:
        _atomic_write(_session_file(session_id),
                      json.dumps({"enabled": bool(on), "ts": time.time()}),
                      0o600)
    except OSError:
        log_error("set_enabled failed; state not persisted")

def is_paused():
    return (data_dir() / "paused").exists()

def set_paused(on):
    p = data_dir() / "paused"
    try:
        if on:
            # O_NOFOLLOW: the marker must never be created through a
            # planted symlink
            os.close(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
                             0o600))
        else:
            p.unlink(missing_ok=True)
    except OSError:
        log_error("set_paused failed; state not persisted")

def configured(cfg=None):
    cfg = load_config() if cfg is None else cfg
    return bool(cfg.get("bot_token") and cfg.get("chat_id"))

def active(session_id, cfg=None):
    return is_enabled(session_id) and not is_paused() and configured(cfg)

class TelegramError(RuntimeError):
    """Raised for any Telegram API failure.

    code: HTTP status of the failed request, or None.
    retry_after: seconds to wait before retrying (from a 429 response's
        parameters.retry_after), or None.
    """
    def __init__(self, message, code=None, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after

class Telegram:
    """Minimal Telegram Bot API client with an injectable transport.

    The urlopen callable is injected so tests never hit the real API.
    """
    def __init__(self, token, urlopen=None, base=API_BASE):
        self.token = token
        self.base = base
        self._urlopen = urlopen or urllib.request.urlopen

    def _redact(self, s):
        """Strip the token from text destined for a TelegramError message
        (server error bodies may echo the request path, which contains it)."""
        return s.replace(self.token, "***") if self.token else s

    def _description(self, out):
        """Safe, redacted description from an error-body dict. Never embeds
        the raw dict."""
        desc = out.get("description")
        return self._redact(desc) if isinstance(desc, str) else "unrecognized error body"

    def call(self, method, _http_timeout=40, **params):
        payload = {}
        for k, v in params.items():
            if v is None:
                continue
            payload[k] = v if isinstance(v, str) else json.dumps(v)
        req = urllib.request.Request(
            f"{self.base}/bot{self.token}/{method}",
            data=urllib.parse.urlencode(payload).encode())
        try:
            with self._urlopen(req, timeout=_http_timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            # Telegram sends most logical errors as non-2xx responses whose
            # body still carries description/error_code/parameters. Recover
            # it, but never embed the error's str (it can contain the URL,
            # hence the token).
            try:
                body = e.read()
            except (OSError, AttributeError):
                body = b""
            try:
                out = json.loads(body.decode())
            except (ValueError, UnicodeDecodeError):
                out = None
            if isinstance(out, dict):
                p = out.get("parameters")
                ra = p.get("retry_after") if isinstance(p, dict) else None
                try:
                    ra = int(ra) if ra is not None else None
                except (TypeError, ValueError):
                    ra = None
                raise TelegramError(f"{method}: {self._description(out)}",
                                    code=e.code, retry_after=ra) from None
            raise TelegramError(f"{method}: {type(e).__name__}: {self._redact(str(e.reason))}",
                                code=e.code) from None
        except urllib.error.URLError as e:
            # Same token-safety rule: report only the class and its reason.
            detail = getattr(e, "reason", None)
            if detail is None:
                detail = getattr(e, "code", "?")
            # reason can echo the full request URL (hence the token)
            raise TelegramError(
                f"{method}: {type(e).__name__}: {self._redact(str(detail))}") from None
        try:
            out = json.loads(raw.decode())
        except (ValueError, UnicodeDecodeError):
            raise TelegramError(f"{method}: invalid response body") from None
        if not isinstance(out, dict):
            raise TelegramError(f"{method}: invalid response body")
        if not out.get("ok"):
            raise TelegramError(f"{method}: {self._description(out)}")
        return out["result"]

    def send_message(self, chat_id, text, buttons=None, _http_timeout=40):
        if chat_id is None:
            raise TelegramError("sendMessage: chat_id not configured")
        kb = None
        if buttons:
            kb = {"inline_keyboard":
                  [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        # belt-and-braces: outbound text can echo our own token (failure
        # snippets/summaries may quote a request path); never send it
        return self.call("sendMessage", _http_timeout=_http_timeout,
                         chat_id=str(chat_id), text=self._redact(text)[:4000],
                         reply_markup=kb)

    def get_updates(self, offset, timeout=25):
        return self.call("getUpdates", _http_timeout=timeout + 15,
                         offset=str(offset), timeout=str(timeout))

    def answer_callback(self, callback_query_id, _http_timeout=40):
        if callback_query_id is None:
            raise TelegramError("answerCallbackQuery: callback_query_id missing")
        return self.call("answerCallbackQuery", _http_timeout=_http_timeout,
                         callback_query_id=callback_query_id)

# --- pending-request registry, update routing, poll broker ------------------
#
# Telegram allows one getUpdates consumer per bot token, but several plugin
# processes may wait for replies at once. Whoever grabs a non-blocking flock
# on <data>/poll.lock becomes the poller and routes ALL updates into per-
# request inbox files; everyone else just watches their own inbox file.

_flock_warned = False  # one unexpected-flock-errno diagnostic per process
_skew_warned = False       # one date-guard-drop diagnostic per process
_stale_cmd_warned = False  # one stale-command-drop diagnostic per process
_conflict_warned = False   # one getUpdates-409-conflict diagnostic per process

def _pending_dir():
    return _subdir("pending")

def _inbox_dir():
    return _subdir("inbox")

def new_request(session_id, options=None, message_id=None, timeout=None):
    """Register a pending request; returns its rid.

    timeout, when given, bounds this request's lifetime: prune_stale honors
    the per-request expiry instead of the pruning process's own config
    horizon (other processes may run with a very different reply_timeout,
    and must never delete someone else's live pending)."""
    rid = uuid.uuid4().hex[:10]
    created = time.time()
    _atomic_write(_pending_dir() / f"{rid}.json", json.dumps(
        {"id": rid, "session": session_id, "options": list(options or []),
         "created": created, "message_id": message_id,
         "expires": created + timeout if timeout is not None else None}),
        0o600)
    return rid

def set_request_message_id(rid, message_id):
    f = _pending_dir() / f"{rid}.json"
    try:
        entry = json.loads(f.read_text())
    except (ValueError, OSError):
        return
    entry["message_id"] = message_id
    # re-check just before writing: _deliver may have consumed (unlinked)
    # the request since we read it, and we must not resurrect the ghost
    if not f.exists():
        return
    try:
        _atomic_write(f, json.dumps(entry), 0o600)
    except OSError:
        log_error("set_request_message_id failed; not persisted")
        return
    # _deliver may still have won the race between the exists() check and
    # the write above: if the answer is already in the inbox, the pending we
    # just rewrote is a ghost that would swallow later free text — drop it.
    if (_inbox_dir() / f"{rid}.json").exists():
        try:
            f.unlink()
        except OSError:
            pass

def cancel_request(rid):
    """Drop a request's pending entry and any reply already routed for it.
    Fail-open; tolerates either file being absent."""
    for d in (_pending_dir(), _inbox_dir()):
        try:
            (d / f"{rid}.json").unlink(missing_ok=True)
        except OSError:
            pass

def _pending_all():
    out = []
    for f in _pending_dir().glob("*.json"):
        try:
            e = json.loads(f.read_text())
        except (ValueError, OSError):
            continue
        if isinstance(e, dict) and e.get("id"):
            out.append(e)
    return out

def _deliver(rid, text):
    try:
        _atomic_write(_inbox_dir() / f"{rid}.json", json.dumps({"text": text}),
                      0o600)
    except OSError:
        log_error(f"deliver failed for {rid}")
        return
    try:
        (_pending_dir() / f"{rid}.json").unlink()
    except OSError:
        pass

def route_update(update, cfg, tg):
    """Route one getUpdates entry. Only the configured chat_id is trusted;
    anything else is ignored entirely. Offset advancement is the caller's
    job, so ignored updates are still consumed."""
    chat_id = cfg.get("chat_id")
    cq = update.get("callback_query")
    if cq is not None:
        if chat_id is None or (cq.get("from") or {}).get("id") != chat_id:
            return
        data = cq.get("data") or ""
        rid, sep, idx = data.partition(":")
        # rid is one of our own uuid hexes; the isalnum() check keeps a
        # malicious callback from steering the path out of pending/.
        if sep and rid.isalnum() and (_pending_dir() / f"{rid}.json").exists():
            try:
                entry = json.loads((_pending_dir() / f"{rid}.json").read_text())
            except (ValueError, OSError):
                entry = {}
            if not isinstance(entry, dict):
                entry = {}
            options = entry.get("options") or []
            try:
                i = int(idx)
            except ValueError:
                i = -1
            _deliver(rid, options[i] if 0 <= i < len(options) else idx)
        try:
            # short HTTP timeout: this ack runs inside the poll loop,
            # possibly near the hook's SIGKILL deadline — bound the tail
            tg.answer_callback(cq.get("id"), _http_timeout=10)
        except Exception as e:
            log_error(f"answerCallbackQuery failed: {e}")
        return
    msg = update.get("message")
    if not msg:
        return
    if chat_id is None or (msg.get("chat") or {}).get("id") != chat_id:
        return
    text = msg.get("text")
    if not text:
        return
    cmd = text.strip().lower()
    if cmd.startswith("/"):
        cmd = cmd.split()[0].split("@", 1)[0]  # "/pause@mybot now" -> "/pause"
        # Telegram redelivers up to 24h of backlog after an offset reset;
        # a stale command (and its confirmation) must not fire long after
        # it was sent — e.g. an ancient /pause silencing notifications now.
        # A local clock >10min ahead makes EVERY command look stale, so
        # leave one diagnostic per process instead of dropping silently.
        date = msg.get("date")
        if isinstance(date, (int, float)) and time.time() - date > 600:
            global _stale_cmd_warned
            if not _stale_cmd_warned:
                _stale_cmd_warned = True
                log_error(f"command dropped as stale (>600s old): {cmd} — "
                          "redelivered backlog, or the local clock is more "
                          "than 10 minutes ahead (clock skew)")
            return
        # confirmations use a short HTTP timeout: these sends run inside the
        # poll loop, possibly near the hook's SIGKILL deadline — bound the
        # tail instead of hanging for the default 40s
        if cmd in ("/pause", "/resume"):
            set_paused(cmd == "/pause")
            try:
                tg.send_message(chat_id, "Paused. Send /resume to turn notifications back on."
                                if cmd == "/pause" else "Resumed.",
                                _http_timeout=10)
            except Exception as e:
                log_error(f"{cmd} confirmation failed: {e}")
        else:
            # unknown/typo'd command ("/resune"): never let it become the
            # answer to a live prompt
            try:
                tg.send_message(chat_id, "Unknown command.", _http_timeout=10)
            except Exception as e:
                log_error(f"unknown-command reply failed: {e}")
        return
    pending = _pending_all()
    if not pending:
        return
    target = None
    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    if reply_to is not None:
        for p in pending:
            if p.get("message_id") == reply_to:
                target = p
                break
    if target is None:
        # Best-effort: free text with several requests pending is inherently
        # ambiguous; we pick the newest DELIVERED one (message_id set means
        # its sendMessage completed). A pending still mid-send is invisible
        # on the phone and must not swallow a reply meant for a visible
        # question. reply_to and inline buttons are the precise channels —
        # prompts should prefer those.
        delivered = [p for p in pending if p.get("message_id") is not None]
        if not delivered:
            return
        target = max(delivered, key=lambda p: p.get("created", 0))
    # A message older than the request it would answer is Telegram backlog
    # (fresh offset file, or a batch redelivered after a crash between
    # routing and offset persistence) — never let it answer a live prompt.
    # A clock skewed ahead of Telegram's makes EVERY fast reply look stale,
    # so leave one diagnostic per process instead of dropping silently.
    date = msg.get("date")
    if isinstance(date, (int, float)) and date < target.get("created", 0) - 5:
        global _skew_warned
        if not _skew_warned:
            _skew_warned = True
            log_error("reply dropped: message older than prompt (clock skew "
                      "or backlog); check the system clock if replies keep "
                      "timing out")
        return
    options = target.get("options") or []
    t = text.strip()
    if t.isdigit() and options and 1 <= int(t) <= len(options):
        _deliver(target["id"], options[int(t) - 1])
    else:
        _deliver(target["id"], text)

def _read_offset():
    try:
        return int((data_dir() / "offset").read_text().strip())
    except (ValueError, OSError):
        return 0

def _offset_for_token(token):
    """The persisted getUpdates offset, validated against the token it was
    produced for. An offset is only meaningful for its own bot token (after
    a token change it would skip or replay the new bot's queue), so it is
    bound to a token fingerprint and reset to 0 — with the fingerprint file
    rewritten — whenever the fingerprint no longer matches. Callers must
    hold poll.lock."""
    offset = _read_offset()
    fp = hashlib.sha256((token or "").encode()).hexdigest()[:12]
    fp_file = data_dir() / "offset.token"
    try:
        stored = fp_file.read_text().strip()
    except OSError:
        stored = None
    if stored != fp:
        offset = 0
        try:
            _atomic_write(fp_file, fp, 0o600)
        except OSError:
            log_error("offset.token not persisted")
    return offset

def _sweep_json(files, key, horizon, now):
    """Unlink files whose <key> timestamp is older than horizon. Poisoned
    files (non-JSON, non-dict, non-numeric timestamp) can never become
    valid, so they are dropped too rather than left to crash every reader."""
    for f in files:
        try:
            e = json.loads(f.read_text())
        except ValueError:
            e = None       # poisoned
        except OSError:
            continue       # transient; leave it alone
        if isinstance(e, dict):
            ts = e.get(key, now)
            drop = not isinstance(ts, (int, float)) or now - ts > horizon
        else:
            drop = True
        if drop:
            try:
                f.unlink()
            except OSError:
                pass

def _prune_pending(files, horizon, now):
    """Pendings carry their own lifetime when created with a timeout: the
    pruning process's config horizon must never delete a live pending owned
    by a process waiting longer (its reply_timeout may be much larger than
    ours). Pendings without a numeric expiry (legacy/corrupt) fall back to
    the created-vs-horizon rule; poisoned files are dropped outright."""
    for f in files:
        try:
            e = json.loads(f.read_text())
        except ValueError:
            e = None       # poisoned
        except OSError:
            continue       # transient; leave it alone
        if isinstance(e, dict):
            exp = e.get("expires")
            if isinstance(exp, (int, float)):
                drop = now > exp + 60  # grace: expiring != instantly dead
            else:
                created = e.get("created", now)
                drop = (not isinstance(created, (int, float))
                        or now - created > horizon)
        else:
            drop = True
        if drop:
            try:
                f.unlink()
            except OSError:
                pass

def prune_stale(cfg):
    """Drop pending requests past their own expiry (plus 60s grace) — or,
    for pendings without one, older than 2x reply_timeout — plus orphaned
    inbox files older than 2x reply_timeout, session flags older than 7
    days (never the global flag), and alert-gate stamps (alerts/last_*)
    older than 7 days. Poisoned state files are removed everywhere."""
    now = time.time()
    horizon = 2 * cfg.get("reply_timeout", _DEFAULTS["reply_timeout"])
    _prune_pending(_pending_dir().glob("*.json"), horizon, now)
    sess = data_dir() / "sessions"
    if sess.is_dir():
        # the sess-* glob can never match _global.json
        _sweep_json(sess.glob("sess-*.json"), "ts", 7 * 86400, now)
    # inbox files carry no timestamp; orphans (delivered but never picked
    # up) are swept by mtime
    for f in _inbox_dir().glob("*.json"):
        try:
            if now - f.stat().st_mtime > horizon:
                f.unlink()
        except OSError:
            pass
    # alert-gate stamps accumulate one file per session forever otherwise;
    # a stamp untouched for 7 days belongs to a dead session (mtime is
    # refreshed on every alert, so live sessions are never swept)
    alerts = data_dir() / "alerts"
    if alerts.is_dir():
        for f in alerts.glob("last_*"):
            try:
                if now - f.stat().st_mtime > 7 * 86400:
                    f.unlink()
            except OSError:
                pass
    # stray atomic-write temps: a crash between open and replace leaves a
    # .<name>.<pid>.tmp behind; sweep anything older than an hour
    for d in (data_dir(), _pending_dir(), _inbox_dir(), data_dir() / "sessions"):
        if not d.is_dir():
            continue
        for f in d.glob(".*.tmp"):
            try:
                if now - f.stat().st_mtime > 3600:
                    f.unlink()
            except OSError:
                pass

def wait_for_reply(rid, timeout, cfg=None, tg=None, cleanup=True):
    """Wait until someone (possibly us) routes a reply into our inbox.

    Whoever holds poll.lock long-polls Telegram and routes every update;
    the rest sleep and watch their own inbox file. Returns the reply text,
    or None on timeout (the pending file is then cleaned up).

    cleanup=False leaves the pending in place on timeout so the SAME rid
    can be waited on again — sliced waits (the MCP server waits in short
    slices to heartbeat/check cancellation between them) would otherwise
    lose the question after the first empty slice: with the pending gone,
    the broker drops the eventual reply as unroutable. A cleanup=False
    caller owns the final cancel_request(rid)."""
    cfg = load_config() if cfg is None else cfg
    if tg is None:
        tg = Telegram(cfg.get("bot_token"))
    inbox = _inbox_dir() / f"{rid}.json"
    lock_path = data_dir() / "poll.lock"
    # deadline math is monotonic so wall-clock jumps (NTP, DST, manual set)
    # can neither stretch nor cut the wait; message-date vs pending-created
    # comparisons stay wall-clock because they cross processes
    deadline = time.monotonic() + timeout
    # prune AFTER fixing the deadline: a slow prune (huge pending dir, cold
    # NFS) then eats wait budget instead of extending the whole wait past
    # the hook's SIGKILL margin
    prune_stale(cfg)

    def take_inbox():
        try:
            data = json.loads(inbox.read_text())
            text = data.get("text") if isinstance(data, dict) else None
        except (ValueError, OSError):
            text = None
        try:
            inbox.unlink()
        except OSError:
            pass
        return text

    while time.monotonic() < deadline:
        if inbox.exists():
            return take_inbox()
        locked = False
        try:
            lf = open(lock_path, "a")
        except OSError:
            time.sleep(1)
            continue
        try:
            try:
                # NOTE: never os.fork() (or fork-based multiprocessing) while
                # wait_for_reply is live: a forked child inherits this fd and
                # keeps the flock even after the parent exits, wedging every
                # other waiter until the child dies. Plain exec (subprocess)
                # is safe: Python opens fds with O_CLOEXEC.
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as e:
                # busy is normal; anything else (e.g. ENOLCK on NFS) is
                # worth one diagnostic line per process
                global _flock_warned
                if (e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK,
                                    errno.EACCES) and not _flock_warned):
                    _flock_warned = True
                    log_error(f"poll.lock flock failed: {e}")
            if locked:
                # the previous holder may have routed our reply while we
                # waited for the lock; don't sit in a 25s long poll with it
                if inbox.exists():
                    continue  # finally releases; loop top returns it
                offset = _offset_for_token(tg.token)
                remaining = deadline - time.monotonic()
                try:
                    updates = tg.get_updates(
                        offset + 1, timeout=min(25, max(1, int(remaining))))
                except TelegramError as e:
                    log_error(f"poll failed: {e}")
                    if e.code == 409:
                        # only one getUpdates consumer may exist per token;
                        # this is a fixable setup problem, so say so once
                        global _conflict_warned
                        if not _conflict_warned:
                            _conflict_warned = True
                            log_error("getUpdates conflict (409): another "
                                      "consumer is using this bot token — a "
                                      "webhook or a second machine? See "
                                      "README.")
                    if e.code in (401, 404):
                        # revoked or malformed token: every retry will fail
                        # identically, so give up instead of grinding the
                        # deadline (break lands on the normal cleanup path)
                        break
                    if e.retry_after:
                        time.sleep(max(0, min(e.retry_after, remaining, 35)))
                    else:
                        time.sleep(2)
                    continue  # finally still releases the lock
                # Persist the advanced offset BEFORE routing: a crash after
                # routing but before persisting would make Telegram redeliver
                # this batch, and the newest-pending fallback could hand a
                # consumed answer to a different, newer request. For a
                # permission channel, drop-not-double-deliver is the right
                # crash semantics (the user just re-taps).
                for u in updates:
                    uid = u.get("update_id") if isinstance(u, dict) else None
                    if isinstance(uid, int):
                        offset = max(offset, uid)
                try:
                    _atomic_write(data_dir() / "offset", str(offset), 0o600)
                except OSError:
                    # Routing an unacked batch would let Telegram replay it
                    # into pendings that already consumed it (double
                    # delivery). Drop the whole batch instead; it will be
                    # redelivered on the next successful poll.
                    log_error("offset not persisted; batch not routed")
                    time.sleep(1)
                    continue  # finally still releases the lock
                for u in updates:
                    try:
                        route_update(u, cfg, tg)
                    except Exception as e:
                        log_error(f"route_update failed: {e}")
        finally:
            if locked:
                try:
                    fcntl.flock(lf, fcntl.LOCK_UN)
                except OSError:
                    pass
            lf.close()
        if not locked:
            time.sleep(1)  # someone else is polling; just watch the inbox
    if cleanup:
        try:
            (_pending_dir() / f"{rid}.json").unlink()
        except OSError:
            pass
    # the reply may have been routed in during our final sleep; don't drop
    # it on the floor (and don't leak the inbox file)
    if inbox.exists():
        return take_inbox()
    return None

def capture_first_chat(tg, timeout=60, cfg=None, expected_text=None,
                       on_error=None):
    """Pairing primitive: wait for a message pairing this bot to a chat and
    return (chat_id, first_name) — or None on timeout or TelegramError
    (logged; additionally reported to `on_error`, when given, with the
    redacted error message so interactive callers can distinguish "Telegram
    rejected the request" — e.g. a 401 from a bad token — from a plain
    timeout). first_name is "" when Telegram omits it.

    Listening to ANY chat is unavoidable — this IS the pairing step, before
    a trusted chat_id exists — but "any chat" must not mean "anyone wins":
    new bot usernames are searchable, and Telegram redelivers up to 24h of
    backlog, so the first message could come from a bot-scanning stranger
    who would then own the permission channel. Production callers therefore
    pass expected_text (a fresh pairing code shown only in the user's
    terminal): only a message whose text.strip().upper() equals it pairs.
    Non-matching (or text-less) messages are consumed — the offset still
    advances — and skipped, with a redacted log line naming the chat id but
    NEVER the message text (it may be a stranger's private content). With
    expected_text=None the first message wins; kept only for callers that
    enforce a code themselves (Task 14's pair.py also passes one).

    The caller decides whether to persist the pairing; config is never
    modified here (cfg is accepted for signature symmetry with the other
    high-level entry points).

    Discipline shared with the reply broker: getUpdates allows ONE consumer
    per token, so we poll only while holding the poll.lock flock —
    non-blocking acquire, retried until the deadline (a live poller rarely
    coexists with pairing, but must never be raced). The advanced offset
    and its token fingerprint are maintained with the same helpers
    wait_for_reply uses, so consumed updates are not redelivered to it.

    Deliberately does NOT route_update the non-matching updates it consumes:
    pairing runs while the plugin is unconfigured (no trusted chat_id), so
    there is no concurrent broker whose replies could be starved, and
    routing through an unconfigured cfg would just drop everything anyway.
    Documented residual: a mid-flight RE-pair (unpair + pair) with a very
    long timeout could consume a live session's reply — acceptable, since
    unpair already tears down the trusted channel.
    """
    if expected_text is not None:
        # normalize once; the same strip+upper is applied to message text
        expected_text = str(expected_text).strip().upper()
    deadline = time.monotonic() + timeout
    lock_path = data_dir() / "poll.lock"
    while time.monotonic() < deadline:
        try:
            lf = open(lock_path, "a")
        except OSError:
            time.sleep(0.5)
            continue
        locked = False
        try:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                pass  # busy: another poller owns the slot; retry below
            if locked:
                offset = _offset_for_token(tg.token)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    # short slices (≤10s) so a lost race with the deadline
                    # never overshoots it by a whole 25s long poll
                    updates = tg.get_updates(
                        offset + 1, timeout=min(10, max(1, int(remaining))))
                except TelegramError as e:
                    log_error(f"capture_first_chat: {e}")
                    if on_error is not None:
                        try:
                            # str(e) is already token-redacted by Telegram
                            on_error(str(e))
                        except Exception:
                            pass  # a broken collector must not mask the None
                    return None
                found = None
                for u in updates:
                    if not isinstance(u, dict):
                        continue
                    uid = u.get("update_id")
                    if isinstance(uid, int):
                        offset = max(offset, uid)
                    msg = u.get("message")
                    if found is None and isinstance(msg, dict):
                        chat_id = (msg.get("chat") or {}).get("id")
                        if chat_id is not None:
                            text = msg.get("text")
                            if (expected_text is None
                                    or (isinstance(text, str)
                                        and text.strip().upper()
                                        == expected_text)):
                                frm = msg.get("from") or {}
                                found = (chat_id,
                                         str(frm.get("first_name") or ""))
                            else:
                                # deliberately redacted: never log the
                                # message text — it may be a stranger's
                                # private content
                                log_error("pairing: ignored non-matching "
                                          f"message from chat {chat_id}")
                if updates:
                    try:
                        _atomic_write(data_dir() / "offset", str(offset),
                                      0o600)
                    except OSError:
                        # unlike the reply broker, a redelivered pairing
                        # message is harmless (no pending can double-consume
                        # it), so keep the result and just log
                        log_error("capture_first_chat: offset not persisted")
                if found:
                    return found
        finally:
            if locked:
                try:
                    fcntl.flock(lf, fcntl.LOCK_UN)
                except OSError:
                    pass
            lf.close()
        if not locked:
            time.sleep(0.5)
    return None

# --- high-level API used by hooks and the MCP server -------------------------
#
# Everything here is fail-open: hooks must never crash a Claude session over a
# phone problem, so these wrap all failures into log_error + a soft return.

_fake_warned = False  # one CLAUDE_PHONE_FAKE diagnostic per process
_datadir_logged = False  # one data-dir diagnostic per process

def _log_data_dir_once():
    """One line per process, on the first REAL send, naming the data dir.

    Hooks run with CLAUDE_PLUGIN_DATA set by Claude Code, while /phone may
    run via the Bash tool where it is unset — two different data dirs would
    make /phone on silently ineffective. This breadcrumb in error.log lets
    `/phone status` (which prints ITS resolved dir and the log tail) expose
    the mismatch. Called from send_question (covering ask() and the MCP
    server) and notify(); fake-mode traffic never reaches it.
    """
    global _datadir_logged
    if not _datadir_logged:
        _datadir_logged = True
        log_error(f"phone traffic active; data dir: {data_dir()}")

def _fake_mode():
    """True when the CLAUDE_PHONE_FAKE test seam is engaged.

    Hook scripts run as SUBPROCESSES in tests, where monkeypatching cannot
    reach; the seam lets ask()/notify() record traffic to jsonl files
    instead of touching Telegram. Set to anything but a falsey "", "0",
    "false", "no". Unset in real use, so production behavior is untouched;
    the once-per-process log_error makes a leaked env var diagnosable.
    """
    fake = os.environ.get("CLAUDE_PHONE_FAKE") or ""
    if fake.strip().lower() in ("", "0", "false", "no"):
        return False
    global _fake_warned
    if not _fake_warned:
        _fake_warned = True
        log_error("CLAUDE_PHONE_FAKE active; phone traffic bypassed")
    return True

def project_tag(cwd=None):
    """Short [dirname] prefix identifying the project a message is about."""
    try:
        return f"[{Path(cwd or os.getcwd()).name}]"
    except Exception:  # e.g. TypeError from a non-path, OSError from a dead cwd
        return "[?]"

def alert_gate(session_id, interval):
    """Per-session rate limit for fire-and-forget alerts.

    True (and the session's timestamp file under <data>/alerts/ is stamped)
    when no alert was sent for this session within the last `interval`
    seconds; False otherwise. Atomic under concurrent callers: creation
    uses O_EXCL (exactly one racer wins) and restamping is serialized under
    an flock on the stamp fd, with the mtime re-checked under the lock
    (losers see the winner's fresh stamp and get False). Fail-quiet: on any
    OSError returns False — a dropped alert is safer than a crashing (or
    spamming) alert channel.
    """
    try:
        safe = ("".join(c for c in str(session_id) if c.isalnum() or c in "-_")
                or "unknown")
        f = _subdir("alerts") / f"last_{safe}"
        try:
            # O_EXCL: of N concurrent creators exactly one wins; the rest
            # fall through to the restamp path and find a fresh mtime.
            # O_NOFOLLOW: the stamp must never be created through a planted
            # symlink (mirrors set_paused).
            os.close(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o600))
            return True
        except FileExistsError:
            pass
        # Existing stamp: maybe stale. O_NOFOLLOW so a symlink swapped into
        # the path can be neither locked nor stamped through (ELOOP ->
        # False); follow_symlinks=False on the utime for the same reason.
        fd = os.open(f, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            # re-check under the lock: a racer may have restamped while we
            # waited, and only ONE caller per interval may alert
            if time.time() - os.fstat(fd).st_mtime <= interval:
                return False
            os.utime(f, follow_symlinks=False)  # gate closes for `interval`
            return True
        finally:
            os.close(fd)
    except (OSError, NotImplementedError):
        # NotImplementedError: platforms without utime follow_symlinks
        return False

def send_question(session_id, text, options=None, timeout=None, cfg=None,
                  tg=None):
    """Register a pending request and send its question message to the
    phone. Returns the rid to pass to wait_for_reply, or None when the
    send failed (the pending is then already cancelled). Never raises.

    This is the single source of truth for the question message format
    (numbered options in the body, inline buttons 2 per row): ask()
    composes it with one blocking wait_for_reply; the MCP server composes
    it with SLICED wait_for_reply(cleanup=False) calls so it can emit
    progress heartbeats and honor client cancellation between slices.
    """
    try:
        _log_data_dir_once()
        cfg = load_config() if cfg is None else cfg
        tg = tg or Telegram(cfg["bot_token"])
        timeout = cfg["reply_timeout"] if timeout is None else timeout
        # the pending carries the caller's FULL wait as its lifetime, so a
        # sliced waiter's request is never pruned between short slices
        rid = new_request(session_id, options=options, timeout=timeout)
        buttons, body = None, text
        if options:
            body += "\n\n" + "\n".join(f"{i+1}. {o}" for i, o in enumerate(options))
            body += "\n\nTap a button, or reply with a number or text."
            flat = [(str(o)[:32], f"{rid}:{i}") for i, o in enumerate(options)]
            buttons = [flat[i:i+2] for i in range(0, len(flat), 2)]
        try:
            msg = tg.send_message(cfg["chat_id"], body, buttons=buttons)
            set_request_message_id(rid, msg.get("message_id"))
        except Exception as e:
            log_error(f"ask send: {e}")
            cancel_request(rid)
            return None
        return rid
    except Exception as e:
        log_error(f"send_question: {e}")
        return None

def ask(session_id, text, options=None, timeout=None, cfg=None, tg=None):
    """Send a question to the phone and wait for the reply.

    With options, numbered choices plus inline buttons (2 per row) are
    offered; the reply is the chosen option's label. Returns the reply text,
    or None on timeout or any failure. Never raises.
    """
    # Test seam (see _fake_mode): record the question to
    # data_dir()/fake_asks.jsonl (so tests can assert what was asked) and
    # return the scripted CLAUDE_PHONE_FAKE_REPLY without any network or
    # pending-registry work. "__timeout__" (the default) simulates no answer.
    # CLAUDE_PHONE_FAKE_DELAY=<seconds> sleeps before answering so callers'
    # mid-wait behavior (the MCP server's progress heartbeats, cancellation
    # and EOF handling) is observable in subprocess tests.
    if _fake_mode():
        try:
            with open(data_dir() / "fake_asks.jsonl", "a") as f:
                f.write(json.dumps({"session": session_id, "text": text,
                                    "options": options, "timeout": timeout})
                        + "\n")
        except Exception:  # seam sits outside the try below; keep never-raises
            pass
        delay = os.environ.get("CLAUDE_PHONE_FAKE_DELAY") or ""
        if delay.strip():
            try:
                time.sleep(max(0.0, min(float(delay), 30.0)))
            except ValueError:
                pass
        r = os.environ.get("CLAUDE_PHONE_FAKE_REPLY", "__timeout__")
        return None if r == "__timeout__" else r
    try:
        cfg = load_config() if cfg is None else cfg
        tg = tg or Telegram(cfg["bot_token"])
        timeout = cfg["reply_timeout"] if timeout is None else timeout
        rid = send_question(session_id, text, options=options,
                            timeout=timeout, cfg=cfg, tg=tg)
        if rid is None:
            return None
        return wait_for_reply(rid, timeout, cfg=cfg, tg=tg)
    except Exception as e:
        log_error(f"ask: {e}")
        return None

def notify(text, cfg=None, tg=None, _http_timeout=40):
    """Fire-and-forget message to the phone. Never raises.

    _http_timeout bounds the sendMessage HTTP call: callers that may run
    synchronously inside a turn (see hooks/post_tool_failure.py) pass a
    short value so a slow Telegram cannot stall the session."""
    # Test seam (see _fake_mode): record the message to
    # data_dir()/fake_notifies.jsonl instead of any network work.
    if _fake_mode():
        try:
            with open(data_dir() / "fake_notifies.jsonl", "a") as f:
                f.write(json.dumps({"text": text}) + "\n")
        except Exception:  # seam sits outside the try below; keep never-raises
            pass
        return
    try:
        _log_data_dir_once()
        cfg = load_config() if cfg is None else cfg
        tg = tg or Telegram(cfg["bot_token"])
        tg.send_message(cfg["chat_id"], text, _http_timeout=_http_timeout)
    except Exception as e:
        log_error(f"notify: {e}")

def last_assistant_text(transcript_path, max_chars=800):
    """Text blocks of the LAST assistant entry in a Claude Code transcript
    (JSONL) that has any, truncated to max_chars. Returns "" on any problem;
    never raises."""
    # reject non-path inputs BEFORE open(): open(True) means open(fd 1),
    # and the with-block would then CLOSE stdout — killing the hook
    # protocol for the rest of the process
    if not isinstance(transcript_path, (str, os.PathLike)) or not transcript_path:
        return ""
    try:
        result = ""
        with open(transcript_path) as f:
            for line in f:
                if '"assistant"' not in line:  # cheap prefilter; multi-MB files
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "assistant":
                    continue
                message = entry.get("message")
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                # some transcript modes store content as a plain string
                # rather than a block list; treat it as the text directly
                if isinstance(content, str):
                    if content:
                        result = content
                    continue
                if not isinstance(content, list):
                    continue
                # empty text blocks (streamed alongside tool_use) must not
                # clobber the last real text, hence the truthiness filter
                texts = [b["text"] for b in content
                         if isinstance(b, dict) and b.get("type") == "text"
                         and isinstance(b.get("text"), str) and b["text"]]
                if texts:
                    result = "\n".join(texts)
        return result[:max_chars]
    except (OSError, UnicodeDecodeError):
        return ""
