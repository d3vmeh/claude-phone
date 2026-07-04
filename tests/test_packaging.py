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

# the events this plugin wires; guards accidental event-name typos/renames
EXPECTED_EVENTS = frozenset(
    {"PermissionRequest", "Stop", "PostToolUseFailure", "PreToolUse"})

# path after ${CLAUDE_PLUGIN_ROOT}/ in an exec-form args entry
_PLUGIN_PATH_RE = re.compile(r"^\$\{CLAUDE_PLUGIN_ROOT\}/(.+)$")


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

    def test_event_names_are_exactly_the_expected_set(self):
        self.assertEqual(set(self.cfg["hooks"]), EXPECTED_EVENTS)

    def test_every_command_is_exec_form_python3(self):
        # exec form (command + args array): no shell quoting pitfalls when
        # ${CLAUDE_PLUGIN_ROOT} contains spaces
        for event, _block, hook in hook_entries(self.cfg):
            self.assertEqual(hook["type"], "command", event)
            self.assertEqual(hook["command"], "python3",
                             f"{event}: exec form requires bare python3, "
                             f"got {hook['command']!r}")
            self.assertIsInstance(hook.get("args"), list, event)
            self.assertEqual(len(hook["args"]), 1, event)

    def test_every_command_references_existing_hook_script(self):
        for event, _block, hook in hook_entries(self.cfg):
            arg = hook["args"][0]
            m = _PLUGIN_PATH_RE.match(arg)
            self.assertIsNotNone(
                m, f"{event}: args[0] must be a ${{CLAUDE_PLUGIN_ROOT}} "
                   f"path, got {arg!r}")
            rel = m.group(1)
            self.assertTrue(rel.startswith("hooks/"),
                            f"{event}: script outside hooks/: {rel}")
            self.assertTrue((REPO / rel).is_file(),
                            f"{event}: {rel} does not exist in the repo")

    def test_scripts_and_wiring_match_one_to_one(self):
        wired = [_PLUGIN_PATH_RE.match(h["args"][0]).group(1)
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
        # ask() can spend up to SEND_BUDGET seconds in send_message HTTP
        # before the reply wait starts; the default wait plus that send
        # window must still fit inside the module's wait budget
        self.assertLessEqual(phonelib._DEFAULTS["permission_timeout"]
                             + permission_request.SEND_BUDGET,
                             permission_request._MAX_WAIT)

    def test_stop_timeouts(self):
        self._check_module("Stop", stop)
        self.assertLessEqual(phonelib._DEFAULTS["reply_timeout"]
                             + stop.SEND_BUDGET,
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

    def test_blocking_hooks_are_not_async(self):
        # PermissionRequest and Stop must block: an async run would let
        # Claude Code proceed without the phone decision/reply
        for event in ("PermissionRequest", "Stop"):
            hook = single_hook(self.cfg, event)
            self.assertIsNot(hook.get("async"), True, event)


class SkillTest(unittest.TestCase):
    def setUp(self):
        self.path = REPO / "skills" / "using-phone" / "SKILL.md"
        self.assertTrue(self.path.is_file(), "skills/using-phone/SKILL.md missing")
        self.text = self.path.read_text(encoding="utf-8")

    def _frontmatter(self):
        m = re.match(r"^---\n(.*?)\n---\n", self.text, re.DOTALL)
        self.assertIsNotNone(m, "SKILL.md must start with --- frontmatter ---")
        return m.group(1)

    def test_frontmatter_has_expected_name(self):
        front = self._frontmatter()
        self.assertIn("name: using-phone", front)

    def test_frontmatter_description_mentions_phone(self):
        front = self._frontmatter()
        desc_lines = [line for line in front.splitlines()
                      if line.startswith("description:")]
        self.assertEqual(len(desc_lines), 1)
        desc = desc_lines[0].lower()
        self.assertTrue("ask_on_phone" in desc or "phone" in desc,
                         f"description does not mention phone: {desc_lines[0]!r}")

    def test_body_mentions_phone_tools(self):
        self.assertIn("mcp__phone__ask_on_phone", self.text)
        self.assertIn("mcp__phone__phone_status", self.text)


class StandaloneScriptsTest(unittest.TestCase):
    """scripts/pair.py and scripts/live_smoke.py are manual tools: they
    ship in the plugin (invoked via python3, like phone_ctl.py) but must
    never be wired into hooks.json — live_smoke in particular talks to the
    REAL Telegram API and may only ever run when a human/orchestrator
    invokes it explicitly."""

    SCRIPTS = ("scripts/pair.py", "scripts/live_smoke.py")

    def test_scripts_exist_and_are_python3_invocable(self):
        for rel in self.SCRIPTS:
            p = REPO / rel
            self.assertTrue(p.is_file(), f"{rel} missing")
            first = p.read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(first, "#!/usr/bin/env python3", rel)

    def test_scripts_are_wired_nowhere_in_hooks_json(self):
        cfg = load(HOOKS_JSON)
        wired = json.dumps([h for _e, _b, h in hook_entries(cfg)])
        for rel in self.SCRIPTS:
            self.assertNotIn(Path(rel).name, wired,
                             f"{rel} must not be hook-wired")


class ReadmeTest(unittest.TestCase):
    """README/LICENSE must exist and keep the load-bearing user guidance:
    the BotFather walkthrough, the pairing command, the two-machine token
    caveat, the macOS python3 bootstrap note, and the never-auto-allow
    security promise."""

    def setUp(self):
        self.readme = REPO / "README.md"
        self.assertTrue(self.readme.is_file(), "README.md missing")
        self.text = self.readme.read_text(encoding="utf-8")

    def test_mentions_botfather(self):
        self.assertIn("@BotFather", self.text)

    def test_mentions_phone_setup(self):
        self.assertIn("/phone setup", self.text)

    def test_mentions_one_token_per_machine_caveat(self):
        self.assertIn("one bot token per machine", self.text)

    def test_mentions_macos_python3_bootstrap(self):
        self.assertIn("python3 --version", self.text)

    def test_promises_never_auto_allow(self):
        self.assertIn("auto-allow", self.text.lower())

    def test_license_exists_and_is_mit(self):
        lic = REPO / "LICENSE"
        self.assertTrue(lic.is_file(), "LICENSE missing")
        self.assertIn("MIT", lic.read_text(encoding="utf-8"))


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
