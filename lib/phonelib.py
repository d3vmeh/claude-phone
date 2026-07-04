"""Shared library for the claude-phone plugin. Python stdlib only."""
import json, os, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

API_BASE = "https://api.telegram.org"

_DEFAULTS = {"bot_token": None, "chat_id": None,
             "permission_timeout": 300, "reply_timeout": 540,
             "error_alert_interval": 120}

def data_dir():
    d = os.environ.get("CLAUDE_PLUGIN_DATA")
    p = Path(d) if d else Path.home() / ".claude" / "plugins" / "data" / "claude-phone"
    if not p.exists():
        try:
            p.mkdir(parents=True, exist_ok=True)
            os.chmod(p, 0o700)
        except OSError:
            pass
    return p

def _atomic_write(path, text, mode=None):
    """Write text to path atomically via a same-dir temp file + os.replace.

    If mode is given, the temp file is created with those permissions so the
    final file never exists with looser ones.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                 mode if mode is not None else 0o666)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def log_error(msg):
    try:
        with open(data_dir() / "error.log", "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except OSError:
        pass

def load_config():
    cfg = dict(_DEFAULTS)
    f = data_dir() / "config.json"
    if f.exists():
        try:
            cfg.update(json.loads(f.read_text()))
        except (ValueError, OSError):
            log_error("config.json unreadable; using defaults")
    env_tok = os.environ.get("CLAUDE_PLUGIN_OPTION_BOT_TOKEN")
    if env_tok:
        cfg["bot_token"] = env_tok
    return cfg

def save_config(cfg):
    try:
        _atomic_write(data_dir() / "config.json", json.dumps(cfg, indent=2), 0o600)
    except OSError:
        log_error("save_config failed; config not persisted")

def _session_file(session_id):
    d = data_dir() / "sessions"
    try:
        d.mkdir(exist_ok=True)
    except OSError:
        pass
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
                      json.dumps({"enabled": bool(on), "ts": time.time()}))
    except OSError:
        log_error("set_enabled failed; state not persisted")

def is_paused():
    return (data_dir() / "paused").exists()

def set_paused(on):
    p = data_dir() / "paused"
    try:
        if on:
            p.write_text("1")
        elif p.exists():
            p.unlink()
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
            raise TelegramError(f"{method}: {type(e).__name__}: {e.reason}",
                                code=e.code) from None
        except urllib.error.URLError as e:
            # Same token-safety rule: report only the class and its reason.
            detail = getattr(e, "reason", None)
            if detail is None:
                detail = getattr(e, "code", "?")
            raise TelegramError(f"{method}: {type(e).__name__}: {detail}") from None
        try:
            out = json.loads(raw.decode())
        except (ValueError, UnicodeDecodeError):
            raise TelegramError(f"{method}: invalid response body") from None
        if not isinstance(out, dict):
            raise TelegramError(f"{method}: invalid response body")
        if not out.get("ok"):
            raise TelegramError(f"{method}: {self._description(out)}")
        return out["result"]

    def send_message(self, chat_id, text, buttons=None):
        if chat_id is None:
            raise TelegramError("sendMessage: chat_id not configured")
        kb = None
        if buttons:
            kb = {"inline_keyboard":
                  [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        return self.call("sendMessage", chat_id=str(chat_id), text=text[:4000],
                         reply_markup=kb)

    def get_updates(self, offset, timeout=25):
        return self.call("getUpdates", _http_timeout=timeout + 15,
                         offset=str(offset), timeout=str(timeout))

    def answer_callback(self, callback_query_id):
        if callback_query_id is None:
            raise TelegramError("answerCallbackQuery: callback_query_id missing")
        return self.call("answerCallbackQuery", callback_query_id=callback_query_id)
