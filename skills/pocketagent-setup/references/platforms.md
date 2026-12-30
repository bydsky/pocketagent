# Creating the bot on each platform

Give the user one step at a time. These all happen in the platform's own UI.

## Discord

1. Open https://discord.com/developers/applications and click **New Application**.
2. **Bot** tab: click **Reset Token** and copy the token. It goes in
   `[platforms.discord].token`.
3. Still on **Bot**, under "Privileged Gateway Intents", turn on **Message
   Content Intent** and save. This step is required.
4. **OAuth2 > URL Generator**: tick the `bot` scope (add `applications.commands`
   too, so custom commands appear as slash commands). Then tick the
   permissions `Send Messages`, `Read Message History`, and `Attach Files`.
   Open the generated URL and invite the bot to a server.
5. Test: DM the bot, or @-mention it in a server channel. Server channels
   need a mention unless the server is listed in `group_reply_all_guilds`.

IDs: in Discord, go to **Settings > Advanced** and turn on **Developer Mode**.
Then right-click a user and choose **Copy User ID** (for `allow_from`), or
right-click a channel and choose **Copy Channel ID** (for `[platforms.discord.channels."<id>"]`).
Right-click a server icon and choose **Copy Server ID** for `group_reply_all_guilds`.

## Telegram

1. In Telegram, message **@BotFather** and send `/newbot`. Pick a display name
   and a username ending in `bot`.
2. BotFather replies with a token like `123456789:AA...`. It goes in
   `[platforms.telegram].token`.
3. Optional, for groups: by default the bot only sees group messages that
   @-mention it, which is also pocketagent's default. To have it answer every
   message in some groups, send BotFather `/setprivacy`, choose **Disable**,
   and list those chat IDs in `group_reply_all_chats`. After changing privacy,
   remove the bot from the group and add it back.
4. Test: open the bot's chat and send it a message.

IDs: message **@userinfobot** to get your own numeric user ID (for
`allow_from`). Group chat IDs are negative numbers (often `-100...`). The
easiest way to get one is to run pocketagent with `-v`, send a message in the
group, and read the chat ID from the log.

## Slack

1. Open https://api.slack.com/apps, click **Create New App**, then **From scratch**,
   and pick the workspace.
2. **Socket Mode**: enable it. Slack creates an app-level token (`xapp-...`)
   with `connections:write`. It goes in `[platforms.slack].app_token`.
3. **OAuth & Permissions > Bot Token Scopes**: add `chat:write`,
   `channels:history`, `groups:history`, `im:history`, `users:read`,
   `channels:read`, `groups:read`, and `files:read` (for attachments). Click
   **Install to Workspace** and copy the **Bot User OAuth Token**
   (`xoxb-...`). It goes in `[platforms.slack].bot_token`.
4. **Event Subscriptions**: enable it and subscribe to the bot events
   `message.channels`, `message.groups`, and `message.im`.
5. **App Home**: under "Show Tabs", enable the **Messages Tab** and tick
   "Allow users to send Slash commands and messages from the messages tab",
   so DMs work.
6. Invite the bot to a channel with `/invite @<bot name>`, then @-mention it.
   DMs work without a mention.

Custom pocketagent commands work in Slack when typed as text (`/deploy api`),
as long as no installed Slack app owns that slash command name.

IDs: click a user's profile, open the **⋮** menu, and choose **Copy member ID**
(`U...`) for `allow_from`. For a channel ID (`C...`), open the channel details;
it's at the bottom.
