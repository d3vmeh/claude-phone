# claude-phone

Forward permission prompts, questions, done-notices, and error alerts from Claude Code to your phone via a Telegram bot. Reply straight from your phone — tap the inline buttons or just type. Built for stepping away from the keyboard while Claude works.

## Requirements

- Linux or macOS
- Python 3.8+ as `python3` on PATH (stdlib only — no pip installs)
  - **macOS note:** run `python3 --version` once in Terminal before first use. On a fresh machine, macOS may pop a GUI prompt to install the Command Line Tools; if that prompt fires inside a hook instead, it can stall the hook for ~9.5 minutes.
- A Telegram account

## Setup (5 minutes)

1. **Create a bot.** Message [@BotFather](https://t.me/BotFather) on Telegram, send `/newbot`, follow the prompts, and copy the bot token it gives you.

2. **Install the plugin.** In Claude Code:

   ```
   /plugin marketplace add <path-or-github-url>
   /plugin install claude-phone@claude-phone-marketplace
   ```

   (Or for a quick trial without installing: `claude --plugin-dir <path>`.)

3. **Pair your phone.** In any project:

   ```
   /phone setup --token <TOKEN>
   ```

   It prints a 6-character pairing code. Send that code to your bot on Telegram within 60 seconds. The code requirement prevents strangers from hijacking your bot during setup — only the person who can see your terminal can pair.

4. **Confirm it works:**

   ```
   /phone test
   ```

5. **Enable it for the session:**

   ```
   /phone on
   ```

## Daily use

From the terminal:

| Command | Effect |
|---|---|
| `/phone on` / `/phone off` | Enable/disable forwarding for this session |
| `/phone status` | Show config state, pairing, and recent error.log lines |
| `/phone pause` / `/phone resume` | Mute/unmute all phone traffic globally |
| `/phone unpair` | Forget the paired chat (keeps the token) |

From Telegram: send `/pause` or `/resume` to your bot, tap the inline buttons, reply with an option number (`1`, `2`, ...) or free text. When several questions are pending, use Telegram's reply-to on a specific question message to target it; otherwise free text goes to the newest pending question.

What arrives on your phone:

- 🔐 **Permission prompt** — tool + command/file summary with ✅ Allow / ❌ Deny buttons.
- ❓ **Question** — Claude's question, with numbered option buttons when there are discrete choices; free text always works.
- ✅ **Done-notice** — a summary when Claude finishes a turn. Reply with the next instruction, or `ok` to leave the session idle.
- ⚠️ **Failure alert** — a tool just errored. Alert-only (no reply expected), rate-limited so a failing loop can't flood you.

Every message is prefixed with `[<project dir name>]` so concurrent sessions are distinguishable.

## How it works

Claude Code hooks plus a bundled MCP tool (`ask_on_phone`), all sharing one stdlib-Python core library. Replies are fetched by a single lock-brokered `getUpdates` poller: whichever process is waiting takes a file lock and long-polls Telegram; everyone else reads their answer from an inbox file. There is no daemon, no webhook, and nothing listening on your network — all traffic is outbound HTTPS to `api.telegram.org`. State lives in `~/.claude/plugins/data/claude-phone` (or `$CLAUDE_PLUGIN_DATA`); the bot token is stored in `config.json` with mode 600.

## Security model

- **Only your paired chat ID is trusted.** Messages from any other Telegram chat are ignored entirely.
- **Pairing needs the printed code.** A stranger who finds your bot cannot pair themselves; they'd need the 6-character code that only exists in your terminal.
- **Permission timeouts fall back to the normal terminal prompt — never auto-allow.** If you don't answer on your phone in time, Claude Code asks in the terminal exactly as if the plugin weren't there.
- **Replies become instructions only from your paired chat.** A done-notice reply is fed back to Claude as your next instruction, so treat your paired account as having terminal-level authority.
- **Failure alerts can include raw tool output.** That output goes to your own bot channel, but treat the bot chat as sensitive — anything a tool prints (paths, snippets, error payloads) may appear there.
- **The bot token can impersonate the bot.** It lives in `config.json` (chmod 600). Anyone who obtains it can send messages as your bot and read its updates — keep it private, and `/revoke` it via @BotFather if it leaks.

## IMPORTANT: one bot token per machine

Telegram allows exactly **one** `getUpdates` consumer per bot token. If a second machine polls with the same token, its poller will consume — and silently DROP — the first machine's replies. Symptom: replies randomly ignored on both machines.

For your Mac (or any second machine), create a second bot — it takes 30 seconds with @BotFather — and run `/phone setup` there with the new token.

## Troubleshooting

- **First stop:** `/phone status` — it shows the config state and the tail of `error.log`.
- **Nothing arrives on the phone:** run `/phone test`; check `~/.claude/plugins/data/claude-phone/error.log`.
- **`ask_on_phone` tool not found by its short name:** under `--plugin-dir` installs the MCP tool's full name is namespaced (e.g. `mcp__plugin_claude-phone_phone__ask_on_phone`). Harmless — Claude resolves it via tool search.
- **Hooks and `/phone` disagreeing about state:** hooks log their resolved data dir to `error.log` on first use; compare it with the `data dir:` line from `/phone status` (they must match).
- **Replies are ignored:** look for `clock skew` or `409 conflict` lines in `error.log`. A 409 means something else is polling this token — a webhook you set on the bot, or another machine (see the one-token-per-machine warning above). Clock skew means your machine's clock is far enough off that replies look stale and are dropped for safety.
- **Changed the bot token:** nothing to do — the getUpdates offset is validated against the token and resets automatically.
- **Button taps do nothing:** the question probably timed out. Permission prompts wait 5 minutes by default, then fall back to the terminal prompt; a tap after that is answering a question that no longer exists.

## Config reference

`~/.claude/plugins/data/claude-phone/config.json` (edit while no session is active):

| Key | Default | Meaning |
|---|---|---|
| `permission_timeout` | `300` | Seconds to wait for a permission reply before falling back to the terminal prompt |
| `reply_timeout` | `480` | Seconds to wait for question/done-notice replies |
| `error_alert_interval` | `120` | Minimum seconds between failure alerts per session |

**Token precedence:** if the plugin's userConfig token is set (it reaches hook/MCP processes as `CLAUDE_PLUGIN_OPTION_BOT_TOKEN`), it overrides the `bot_token` in `config.json` — don't set both, or the config.json one silently loses. `/phone setup` writes `config.json` only; `/phone status` names which source is winning.

## Uninstall

1. `/plugin uninstall claude-phone@claude-phone-marketplace`
2. Delete the data dir: `rm -rf ~/.claude/plugins/data/claude-phone`
3. Optionally `/revoke` the bot token via @BotFather.

## License

MIT — see [LICENSE](LICENSE).
