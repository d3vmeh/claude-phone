"""Shared library for the claude-phone plugin. Python stdlib only."""
import json, os, time
from pathlib import Path

_DEFAULTS = {"bot_token": None, "chat_id": None,
             "permission_timeout": 300, "reply_timeout": 540,
             "error_alert_interval": 120}

def data_dir():
    d = os.environ.get("CLAUDE_PLUGIN_DATA")
    p = Path(d) if d else Path.home() / ".claude" / "plugins" / "data" / "claude-phone"
    p.mkdir(parents=True, exist_ok=True)
    return p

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
    f = data_dir() / "config.json"
    f.write_text(json.dumps(cfg, indent=2))
    os.chmod(f, 0o600)

def _session_file(session_id):
    d = data_dir() / "sessions"
    d.mkdir(exist_ok=True)
    if session_id is None:
        return d / "_global.json"
    safe = "".join(c for c in str(session_id) if c.isalnum() or c in "-_") or "unknown"
    return d / f"{safe}.json"

def is_enabled(session_id):
    for f in (_session_file(session_id), _session_file(None)):
        try:
            if f.exists() and json.loads(f.read_text()).get("enabled"):
                return True
        except (ValueError, OSError):
            pass
    return False

def set_enabled(session_id, on):
    _session_file(session_id).write_text(json.dumps({"enabled": bool(on), "ts": time.time()}))

def is_paused():
    return (data_dir() / "paused").exists()

def set_paused(on):
    p = data_dir() / "paused"
    if on:
        p.write_text("1")
    elif p.exists():
        p.unlink()

def configured(cfg=None):
    cfg = cfg or load_config()
    return bool(cfg.get("bot_token") and cfg.get("chat_id"))

def active(session_id, cfg=None):
    return is_enabled(session_id) and not is_paused() and configured(cfg)
