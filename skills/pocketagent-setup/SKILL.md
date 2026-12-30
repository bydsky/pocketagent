---
name: pocketagent-setup
description: Set up, configure, and run pocketagent, a bridge that lets the user drive Claude Code or Codex from Discord, Telegram, or Slack. Use when the user wants to chat with their coding agent from their phone or a chat app, create the bot for one of those platforms, write or change pocketagent.toml (channels, workspaces, allow lists, custom slash commands, daily reset, scheduled tasks), install pocketagent as a background service, or debug a pocketagent bot that isn't answering.
---

# pocketagent setup

pocketagent is a small Python service that connects a chat bot (Discord,
Telegram, Slack) to a coding-agent CLI (`claude` or `codex`) running on the
user's own machine. Each chat channel gets its own workspace folder and its
own resumable agent conversation.

Your job is to get the user from nothing to a working bot, or to change an
existing setup. Work through the phases below in order and skip any the user
has already done. Ask only for what you can't find out yourself.

## What this skill does to the user's machine

Tell the user this up front, before installing anything:

- It installs the `pocketagent` Python package and its dependencies
  (`discord.py`, `python-telegram-bot`, `slack_bolt`, `croniter`).
- It writes a config file holding the bot token(s) the user provides. The
  file is created with `0600` permissions and is never printed back.
- It can install a user-level background service (systemd on Linux, launchd
  on macOS) that keeps the bridge running. That service connects out to the
  chat platform's servers. No inbound port is opened.
- Anyone allowed to message the bot can make the coding agent read, write,
  and run commands in the workspace folders, as the user's account.
  pocketagent auto-approves the agent's tool permission prompts, because
  there's no approve/deny button in chat. That's why `allow_from` matters
  (phase 3).

## Phase 1: prerequisites

Check these yourself and report what's missing:

1. Python 3.11 or newer: `python3 --version`.
2. The agent CLI the user wants, installed and logged in:
   - Claude Code: `claude --version`. If it's missing:
     `npm install -g @anthropic-ai/claude-code`, then have the user run
     `claude` once interactively to log in. The service runs as the same
     user, so it reuses that login.
   - Codex: `codex --version`, installed and logged in the same way.
3. Which platform(s) they want: Discord, Telegram, or Slack. Any combination
   works from one process.

## Phase 2: install pocketagent

Prefer an isolated install so the service has a stable binary path:

```bash
python3 -m venv ~/.local/share/pocketagent/venv
~/.local/share/pocketagent/venv/bin/pip install "git+https://github.com/bydsky/pocketagent"
~/.local/share/pocketagent/venv/bin/pocketagent --help
```

If the user already has the source checked out, `pip install -e <checkout>`
into a venv works the same way. If they already have a venv they want to
reuse, use it instead of creating a new one.

## Phase 3: create the bot

Walk the user through the steps for their platform in
`references/platforms.md`. They have to do these steps in the platform's web
UI, so give them one step at a time and wait for confirmation. The steps
people miss most often:

- Discord: the **Message Content Intent** toggle. Without it the bot comes
  online but sees empty messages.
- Slack: Socket Mode plus *two* tokens (`xoxb-` bot token and `xapp-` app
  token).
- Telegram: group privacy mode, if they want the bot to answer group messages
  without being @-mentioned.

Also collect the user's own chat **user ID** for `allow_from` (the same
reference file says how to find it). Strongly recommend setting it. An empty
`allow_from` means anyone who can reach the bot can drive the agent.

Ask the user to paste the token(s) to you, or to write them into the config
themselves if they'd rather not share them. Never echo a token back in chat,
logs, or command lines. Write it straight into the file.

## Phase 4: write the config

Default location: `~/.config/pocketagent/pocketagent.toml`. Start from
`templates/pocketagent.toml`. Keep only the platform sections the user
needs, fill in the token, `allow_from`, and `base_dir`, and set
`default_agent` to the agent they installed. Then:

```bash
chmod 600 ~/.config/pocketagent/pocketagent.toml
```

For anything beyond the basics (per-channel agent or workspace overrides,
custom commands, daily reset, footers, system prompts), see
`references/config.md`. Add only what the user asks for. A minimal config is
easier to debug.

Validate before running:

```bash
~/.local/share/pocketagent/venv/bin/python scripts/check_config.py ~/.config/pocketagent/pocketagent.toml
```

Fix every `ERROR` it reports. Read each `WARN` to the user and let them
decide. The script never prints token values.

## Phase 5: first run in the foreground

```bash
~/.local/share/pocketagent/venv/bin/pocketagent run -c ~/.config/pocketagent/pocketagent.toml -v
```

Have the user DM the bot (on Discord or Slack, @-mention it in a channel),
for example: "what directory are you in?". The reply should name a folder
under `base_dir`. If it doesn't work, go to Troubleshooting. Stop the
foreground process with Ctrl-C once it works.

## Phase 6: run it as a service

```bash
python3 scripts/install_service.py \
  --pocketagent ~/.local/share/pocketagent/venv/bin/pocketagent \
  --config ~/.config/pocketagent/pocketagent.toml
```

This prints the unit file and the commands it would run. Show them to the
user, then rerun with `--write` to install and start the service. On Linux
it also prints a `loginctl enable-linger` command. Without it, user services
stop when the user logs out. Explain this and let the user decide whether to
run it, since it needs sudo on some systems.

Check the service:

- Linux: `systemctl --user status pocketagent` and
  `journalctl --user -u pocketagent -f`
- macOS: `launchctl print gui/$(id -u)/io.pocketagent` and
  `tail -f ~/Library/Logs/pocketagent.log`

## Making changes later

- Edits to `pocketagent.toml` need a restart
  (`systemctl --user restart pocketagent`). The exception is `[daily_reset]`,
  which reloads on `kill -HUP <pid>`.
- `scheduled_tasks.toml` (next to `pocketagent.toml`) reloads on its own
  within 30 seconds. The agent can also manage it from chat. See
  `references/config.md`.
- Run `scripts/check_config.py` after every edit.
- To find a channel ID for a per-channel override, see
  `references/platforms.md`.

## In-chat commands the user gets

Tell the user these exist once the bot works:

- `/model` shows the current model, `/model <name>` switches it,
  `/model reset` goes back to the default. Switching restarts that
  conversation.
- `/scheduled` lists scheduled tasks for the conversation, and
  `/unschedule <id>` cancels one.
- Any `[commands.<name>]` they defined. On Discord these show up as real
  slash commands.

## Troubleshooting

Check the logs first (foreground output with `-v`, or the service log).

- **Bot is offline.** Wrong or revoked token, or the process isn't running.
  On Discord a bad token shows up in the log as
  `discord.errors.LoginFailure: Improper token has been passed.` Reset the
  token in the platform's UI and update the config.
- **Bot is online but never answers.**
  - Discord: Message Content Intent is off, or the message wasn't an
    @-mention in a server channel.
  - Slack: event subscriptions are missing `message.*`, or the bot isn't
    invited to the channel (`/invite @bot`).
  - Telegram: group privacy mode is on and the bot wasn't mentioned.
  - Any platform: the sender isn't in `allow_from`.
- **"command not found: claude" in the log.** The service's PATH doesn't
  include the agent CLI. Rerun `install_service.py`, which bakes in the
  directory of the `claude`/`codex` it finds, or set
  `[agents.claude_code].command` to the absolute path.
- **The agent replies with a login or auth error.** Run `claude` (or
  `codex`) interactively once as the same user the service runs as.
- **Replies stop for hours with a usage-limit message.** That's the agent's
  own usage limit. pocketagent queues incoming messages and replays them
  when the limit resets. Nothing to fix.
- **The agent "forgot" the conversation.** That's expected after a
  `[daily_reset]` or a `/model` switch. Otherwise check that `state_dir` is
  writable.
