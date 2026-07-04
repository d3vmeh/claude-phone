"""Shared base class for tests that run hook scripts as real subprocesses."""
import json, os, subprocess, sys

from pathlib import Path

from tests.util import PhonelibTestCase
from lib import phonelib

REPO = Path(__file__).resolve().parent.parent


class HookSubprocessTestCase(PhonelibTestCase):
    """Runs a hook as a real subprocess, exactly as Claude Code does.

    CLAUDE_PHONE_FAKE makes phonelib.ask() return a scripted reply and
    record the question to data_dir()/fake_asks.jsonl instead of touching
    Telegram, so these tests are hermetic. Subclasses set HOOK to the
    script path and override default_stdin()."""

    HOOK = None  # Path to the hook script under test; set by subclasses

    def default_stdin(self):
        raise NotImplementedError("subclasses provide their default payload")

    def hook_env(self, reply=None, fake=True, extra_env=None):
        env = dict(os.environ)
        env.pop("CLAUDE_PLUGIN_OPTION_BOT_TOKEN", None)
        env["CLAUDE_PLUGIN_DATA"] = self._tmp.name
        env.pop("CLAUDE_PHONE_FAKE", None)
        env.pop("CLAUDE_PHONE_FAKE_REPLY", None)
        if fake:
            env["CLAUDE_PHONE_FAKE"] = "1"
        if reply is not None:
            env["CLAUDE_PHONE_FAKE_REPLY"] = reply
        if extra_env:
            env.update(extra_env)
        return env

    def run_hook(self, stdin=None, reply=None, fake=True, extra_env=None):
        return subprocess.run(
            [sys.executable, str(self.HOOK)],
            input=stdin if stdin is not None else self.default_stdin(),
            capture_output=True, timeout=30, cwd=str(REPO),
            env=self.hook_env(reply=reply, fake=fake, extra_env=extra_env))

    def run_hook_closed_stdout(self, stdin=None, reply=None):
        """Run the hook with the stdout pipe's read end closed before the
        hook can write (Claude Code died mid-hook). A hook whose output hits
        the dead pipe must STILL exit 0: block-buffered stdout otherwise
        EPIPEs at interpreter-shutdown flush, exiting 120."""
        p = subprocess.Popen(
            [sys.executable, str(self.HOOK)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=str(REPO),
            env=self.hook_env(reply=reply))
        p.stdout.close()  # reader gone before the hook even starts
        p.stdin.write(stdin if stdin is not None else self.default_stdin())
        p.stdin.close()
        stderr = p.stderr.read()
        p.stderr.close()
        rc = p.wait(timeout=30)
        return rc, stderr

    def enable(self, sid="sess1", **cfg_extra):
        cfg = {"bot_token": "TOK", "chat_id": 42}
        cfg.update(cfg_extra)
        phonelib.save_config(cfg)
        phonelib.set_enabled(sid, True)

    def asks(self):
        f = phonelib.data_dir() / "fake_asks.jsonl"
        if not f.exists():
            return []
        return [json.loads(l) for l in f.read_text().splitlines() if l]

    def assert_silent(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(proc.stdout, b"")
