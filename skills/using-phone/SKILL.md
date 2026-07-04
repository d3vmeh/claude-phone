---
name: using-phone
description: Use when phone mode is on for this session (after /phone on) or when the user is away from the keyboard - routes questions, option choices, and confirmations through the user's phone via the ask_on_phone MCP tool instead of terminal prompts
---

# Asking the user via their phone

When phone mode is ON for this session (check with the mcp__phone__phone_status tool
if unsure), the user is likely away from the keyboard. Route interactions through
their phone:

1. **Questions and choices:** call `mcp__phone__ask_on_phone` with a concise
   `question` and, when the choices are discrete, an `options` array (2-6 short
   options). Free-text replies are always accepted, so open-ended questions work
   without options. Do NOT use AskUserQuestion - it renders in the terminal the
   user cannot see (a hook will remind you if you forget). Send one ask_on_phone
   call per question. (The full tool name may carry a plugin namespace prefix;
   find it via tool search if the short name misses.)
2. **Keep it phone-sized:** one screen of text; lead with the decision, not the
   backstory. Batch related decisions into one question when natural.
3. **Free-text answers are authoritative:** treat the reply text as the user's
   answer even when you offered buttons.
4. **Timeouts:** if the tool reports no reply, continue with the safest
   reasonable default if one exists and say what you chose; otherwise ask again
   in the terminal and proceed with any pending work that does not depend on
   the answer.
5. **Do not duplicate the Stop hook:** a done-summary is already texted
   automatically when you finish a turn. Don't send an extra "I'm done" question
   via ask_on_phone.
6. **Permission prompts are automatic:** the PermissionRequest hook already
   forwards them; never ask for tool permissions via ask_on_phone.
