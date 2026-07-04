---
description: Toggle phone (Telegram) forwarding for this session - on, off, status, setup, test, pause, resume
argument-hint: "on|off|status|setup|test|pause|resume"
allowed-tools: Bash
---

Run this command and relay its output to the user concisely:

```bash
CLAUDE_PLUGIN_DATA="${CLAUDE_PLUGIN_DATA}" CLAUDE_SESSION_ID="${CLAUDE_SESSION_ID}" python3 "${CLAUDE_PLUGIN_ROOT}/scripts/phone_ctl.py" $ARGUMENTS
```

Notes for you (Claude):
- If it reports "not configured", walk the user through: message @BotFather on Telegram, /newbot, copy the token, then run `/phone setup --token <TOKEN>`, then send the new bot any message to pair.
- After `/phone on` succeeds, use the mcp__phone__ask_on_phone tool for questions to the user (see the using-phone skill) and expect permission prompts and done-notices to go to their phone.
- If the user asks why nothing arrives on their phone: run `/phone status` and `/phone test`, and check the error.log lines it prints.
