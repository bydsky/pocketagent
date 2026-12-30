# pocketagent.toml reference

Only add what the user asks for. After any edit, run `scripts/check_config.py`
and restart the service.

## Top level

- `state_dir`: where resume ids and `/model` overrides are stored. Default
  `~/.pocketagent`.

## `[platforms.<discord|telegram|slack>]`

Required in every platform section:

- `default_agent`: the name of an `[agents.*]` section.
- `base_dir`: the parent folder for per-channel workspaces. Each channel gets
  a subfolder named after it. The binding is remembered in
  `.pocketagent-bindings.json`, so renaming a channel keeps its folder.

Tokens: `token` (Discord, Telegram), or `bot_token` + `app_token` (Slack).

Access and mentions:

- `allow_from`: comma-separated user IDs. Empty means everyone. Always set this.
- Discord: `group_reply_all_guilds` (server IDs, or `"*"`) answers without an
  @-mention, and `require_mention_channels` re-requires a mention in specific
  channels.
- Telegram: `group_reply_all_chats` / `require_mention_chats`.
- Slack: `group_reply_all_channels` / `require_mention_channels`.

Other options:

- `platform_system_prompt`: text added to the agent's system prompt for every
  channel on this platform. Useful for formatting rules. For example, Discord
  doesn't render Markdown tables, so tell the agent to use code blocks.
- `show_footer = true`: adds a model/tokens/cost footer to replies
  (claude_code only).
- `daily_reset_exclude_channels = ["<id>", ...]`: channels the app-wide
  daily reset skips.

### Per-channel overrides

```toml
[platforms.discord.channels."123456789012345678"]
agent = "codex"            # a different agent for this channel
workspace = "my-project"   # a fixed folder name under base_dir
show_footer = true
daily_reset_cron = "0 12 * * *"   # this channel's own reset schedule
daily_reset_timezone = "Europe/Berlin"
```

To point a channel at an existing project, set `workspace` to that project's
folder name and make sure the folder sits under `base_dir`. A symlink works,
for example `ln -s ~/code/my-project ~/pocketagent-workspaces/discord/my-project`.

## `[agents.claude_code]`

- `command`: the binary. Use an absolute path if the service can't find it.
- `model`: empty means the CLI's default. `/model` in chat overrides it per
  conversation.
- `permission_mode`: `default` | `acceptEdits` | `plan` | `bypassPermissions`.
  pocketagent auto-approves permission prompts either way, so this mainly
  changes how the agent itself behaves. Don't recommend `bypassPermissions`
  unless `allow_from` is set.
- `effort`: optional, `low` to `max`. Shown in the footer.
- `agent_system_prompt`: an always-on prompt for this agent on every platform.

## `[agents.codex]`

`command`, `model`, `sandbox` (`read-only` | `workspace-write` |
`danger-full-access`), `ask_for_approval` (keep `never`, since there's no
approval UI in chat), `skip_git_repo_check`, `agent_system_prompt`.

## `[daily_reset]`

```toml
[daily_reset]
cron = "0 4 * * *"
timezone = "America/New_York"
```

Clears every channel's conversation on the schedule, so the next message
starts fresh. It reloads on `kill -HUP <pid>` without a restart.

## Custom commands: `[commands.<name>]`

```toml
[commands.deploy]          # "/deploy api prod"
prompt = "Deploy {{1}} to the {{2:staging}} environment and report status."

[commands.status]          # runs in the channel's workspace, replies with output
exec = "git status"
```

Placeholders: `{{1}}` (first argument), `{{2:default}}` (with a default),
`{{2*}}` (argument 2 onward), `{{args}}` (all arguments). For `exec`, the
arguments are appended to the command, not substituted.

`exec = ""` turns the command into a raw shell passthrough (`/shell ls -la`).
Only suggest it when `allow_from` is set.

## `scheduled_tasks.toml` (same folder as pocketagent.toml)

It holds no secrets and reloads automatically within 30 seconds.

```toml
[[tasks]]
platform = "discord"
channel_id = "123456789012345678"
user_id = "234567890123456789"    # whose conversation to use
prompt = "Summarize today's commits in this repo."
cron = "0 21 * * 1-5"             # or run_at = "2027-01-15T09:00:00" for one-shot
timezone = "America/New_York"
# interval_weeks = 2              # every other matching week
```

A task fires into that user's existing conversation in that channel, and is
skipped if there isn't one yet. The agent can also add, list, and remove its
own tasks from chat. pocketagent teaches it how, so the user can just ask
"remind me every Friday at 5 to ...". In chat, `/scheduled` lists tasks and
`/unschedule <id>` cancels one.
