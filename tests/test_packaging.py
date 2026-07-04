"""Packaging invariants: hooks.json wiring, manifests, timeout relationships.

These tests lock the contract between the JSON that Claude Code reads
(hooks/hooks.json, .claude-plugin/plugin.json) and the Python that runs.
Timeout numbers are IMPORTED from the hook modules, never duplicated here.
"""
import json
import re
import unittest
from pathlib import Path

from hooks import permission_request, stop
from lib import phonelib

REPO = Path(__file__).resolve().parent.parent
HOOKS_JSON = REPO / "hooks" / "hooks.json"
PLUGIN_JSON = REPO / ".claude-plugin" / "plugin.json"
MARKETPLACE_JSON = REPO / ".claude-plugin" / "marketplace.json"

# path after ${CLAUDE_PLUGIN_ROOT}/ inside a double-quoted command string
_PLUGIN_PATH_RE = re.compile(r"\$\{CLAUDE_PLUGIN_ROOT\}/([^\"]+)")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def hook_entries(cfg):
    """Yield (event_name, block, hook_dict) for every wired hook."""
    for event, blocks in cfg["hooks"].items():
        for block in blocks:
            for hook in block["hooks"]:
                yield event, block, hook


def single_hook(cfg, event):
    """The one wired hook dict for an event (asserts exactly one)."""
    entries = [h for ev, _b, h in hook_entries(cfg) if ev == event]
    assert len(entries) == 1, f"{event}: expected 1 hook, got {len(entries)}"
    return entries[0]


class ManifestParseTest(unittest.TestCase):
    def test_hooks_json_parses(self):
        cfg = load(HOOKS_JSON)
        self.assertIsInstance(cfg.get("hooks"), dict)
        self.assertTrue(cfg["hooks"])

    def test_plugin_json_parses(self):
        self.assertIsInstance(load(PLUGIN_JSON), dict)

    def test_marketplace_json_parses(self):
        market = load(MARKETPLACE_JSON)
        self.assertTrue(market.get("plugins"))

    def test_plugin_points_at_hooks_json(self):
        plugin = load(PLUGIN_JSON)
        self.assertEqual(plugin["hooks"], "./hooks/hooks.json")
        self.assertTrue(HOOKS_JSON.is_file())


class CommandWiringTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load(HOOKS_JSON)

    def test_every_command_is_python3_with_quoted_path(self):
        for event, _block, hook in hook_entries(self.cfg):
            self.assertEqual(hook["type"], "command", event)
            self.assertTrue(hook["command"].startswith('python3 "'),
                            f"{event}: command must be python3 with a "
                            f"double-quoted path: {hook['command']!r}")

    def test_every_command_references_existing_hook_script(self):
        for event, _block, hook in hook_entries(self.cfg):
            m = _PLUGIN_PATH_RE.search(hook["command"])
            self.assertIsNotNone(
                m, f"{event}: no ${{CLAUDE_PLUGIN_ROOT}} path in "
                   f"{hook['command']!r}")
            rel = m.group(1)
            self.assertTrue(rel.startswith("hooks/"),
                            f"{event}: script outside hooks/: {rel}")
            self.assertTrue((REPO / rel).is_file(),
                            f"{event}: {rel} does not exist in the repo")

    def test_scripts_and_wiring_match_one_to_one(self):
        wired = [_PLUGIN_PATH_RE.search(h["command"]).group(1)
                 for _e, _b, h in hook_entries(self.cfg)]
        self.assertEqual(len(wired), len(set(wired)),
                         f"script wired more than once: {wired}")
        on_disk = {f"hooks/{p.name}"
                   for p in (REPO / "hooks").glob("*.py")
                   if p.name != "__init__.py"}
        self.assertEqual(set(wired), on_disk)


class TimeoutInvariantTest(unittest.TestCase):
    """Wired timeouts vs. the modules' own wait budgets, by import."""

    def setUp(self):
        self.cfg = load(HOOKS_JSON)

    def _check_module(self, event, module):
        hook = single_hook(self.cfg, event)
        self.assertEqual(hook["timeout"], module.WIRED_TIMEOUT,
                         f"{event}: hooks.json timeout drifted from "
                         f"{module.__name__}.WIRED_TIMEOUT")
        self.assertEqual(module._MAX_WAIT + module.HOOK_TIMEOUT_MARGIN,
                         module.WIRED_TIMEOUT, module.__name__)

    def test_permission_request_timeouts(self):
        self._check_module("PermissionRequest", permission_request)
        self.assertGreater(permission_request._MAX_WAIT,
                           phonelib._DEFAULTS["permission_timeout"])

    def test_stop_timeouts(self):
        self._check_module("Stop", stop)
        self.assertLessEqual(phonelib._DEFAULTS["reply_timeout"],
                             stop._MAX_WAIT)


class EventShapeTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load(HOOKS_JSON)

    def test_post_tool_failure_is_async_and_short(self):
        hook = single_hook(self.cfg, "PostToolUseFailure")
        self.assertIs(hook.get("async"), True)
        self.assertLessEqual(hook["timeout"], 60)

    def test_pre_tool_use_matches_ask_user_question(self):
        blocks = self.cfg["hooks"]["PreToolUse"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["matcher"], "AskUserQuestion")
        hook = single_hook(self.cfg, "PreToolUse")
        self.assertLessEqual(hook["timeout"], 30)


class McpServerConfigTest(unittest.TestCase):
    def test_mcp_server_config_shape(self):
        plugin = load(PLUGIN_JSON)
        phone = plugin["mcpServers"]["phone"]
        self.assertEqual(phone["command"], "python3")
        self.assertEqual(phone["args"],
                         ["${CLAUDE_PLUGIN_ROOT}/mcp/server.py"])

    @unittest.skipUnless((REPO / "mcp" / "server.py").exists(),
                         "mcp/server.py lands in Task 11")
    def test_mcp_server_script_exists(self):
        self.assertTrue((REPO / "mcp" / "server.py").is_file())


if __name__ == "__main__":
    unittest.main()
