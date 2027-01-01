---
sidebar_position: 3
title: "Discord"
description: "Set up Hermes Agent as a Discord bot"
---

# Discord Setup

Hermes Agent integrates with Discord as a bot, letting you chat with your AI assistant through direct messages or server channels. The bot receives your messages, processes them through the Hermes Agent pipeline (including tool use, memory, and reasoning), and responds in real time. It supports text, voice messages, file attachments, and slash commands.

Before setup, here's the part most people want to know: how Hermes behaves once it's in your server.

## How Hermes Behaves

| Context | Behavior |
|---------|----------|
| **DMs** | Hermes responds to every message. No `@mention` needed. Each DM has its own session. |
| **Server channels** | By default, Hermes only responds when you `@mention` it. If you post in a channel without mentioning it, Hermes ignores the message. |
| **Free-response channels** | You can make specific channels mention-free with `DISCORD_FREE_RESPONSE_CHANNELS`, or disable mentions globally with `DISCORD_REQUIRE_MENTION=false`. Messages in these channels are answered inline by default — auto-threading is skipped so the channel stays a lightweight chat. Set `discord.free_response_auto_thread: true` to get both mention-free replies and a thread per top-level message. |
| **Threads** | Hermes replies in the same thread. Mention rules still apply unless that thread or its parent channel is configured as free-response. Threads stay isolated from the parent channel for session history. |
| **Shared channels with multiple users** | By default, Hermes isolates session history per user inside the channel for safety and clarity. Two people talking in the same channel do not share one transcript unless you explicitly disable that. |
| **Messages mentioning other users** | When `DISCORD_IGNORE_NO_MENTION` is `true` (the default), Hermes stays silent if a message @mentions other users but does **not** mention the bot. This prevents the bot from jumping into conversations directed at other people. Set to `false` if you want the bot to respond to all messages regardless of who is mentioned. This only applies in server channels, not DMs. |

:::tip
If you want a normal bot-help channel where people can talk to Hermes without tagging it every time, add that channel to `DISCORD_FREE_RESPONSE_CHANNELS`.
:::

### Discord Gateway Model

Hermes on Discord is not a webhook that replies statelessly. It runs through the full messaging gateway, which means each incoming message goes through:

1. authorization (`DISCORD_ALLOWED_USERS`)
2. mention / free-response checks
3. session lookup
4. session transcript loading
5. normal Hermes agent execution, including tools, memory, and slash commands
6. response delivery back to Discord

That matters because behavior in a busy server depends on both Discord routing and Hermes session policy.

### Session Model in Discord

By default:

- each DM gets its own session
- each server thread gets its own session namespace
- each user in a shared channel gets their own session inside that channel

So if Alice and Bob both talk to Hermes in `#research`, Hermes treats those as separate conversations by default even though they are using the same visible Discord channel.

This is controlled by `config.yaml`:

```yaml
group_sessions_per_user: true
```

Set it to `false` only if you explicitly want one shared conversation for the entire room:

```yaml
group_sessions_per_user: false
```

Shared sessions can be useful for a collaborative room, but they also mean:

- users share context growth and token costs
- one person's long tool-heavy task can bloat everyone else's context
- one person's in-flight run can interrupt another person's follow-up in the same room

### Interrupts and Concurrency

Hermes tracks running agents by session key.

With the default `group_sessions_per_user: true`:

- Alice interrupting her own in-flight request only affects Alice's session in that channel
- Bob can keep talking in the same channel without inheriting Alice's history or interrupting Alice's run

With `group_sessions_per_user: false`:

- the whole room shares one running-agent slot for that channel/thread
- follow-up messages from different people can interrupt or queue behind each other

This guide walks you through the full setup process — from creating your bot on Discord's Developer Portal to sending your first message.

### Gateway WebSocket health

Discord REST and the Gateway WebSocket are separate transports. A successful REST response (including `fetch_user()` returning HTTP 200) does not prove that the bot can still receive Gateway events. Hermes therefore combines the ready state, client/socket closure state, socket openness, heartbeat ACK age, finite heartbeat latency, and — since the dispatch-side dimension — how long it has been since the last parsed Gateway event.

After the configured number of consecutive unhealthy samples, the adapter emits one retryable fatal event. A closed transport (`socket_closed` / `client_closed`) is a confirmed death and forces the reconnect on the first unhealthy sample; the threshold applies to soft signals only (stale heartbeat ACK, latency, event silence) — see [#118487](https://github.com/NousResearch/hermes-agent/issues/118487). The existing gateway reconnect watcher creates a fresh adapter; the Discord adapter does not start a second unbounded reconnect loop.

Configure the non-secret thresholds in `config.yaml`:

```yaml
discord:
  websocket_liveness_interval_seconds: 15
  websocket_liveness_failure_threshold: 2
  websocket_heartbeat_ack_max_age_seconds: 60
  websocket_max_latency_seconds: 30
  websocket_event_max_silence_seconds: 14400
```

The old `liveness_interval_seconds` and `liveness_failure_threshold` names remain compatibility aliases only; they no longer mean REST probing.

Any knob at `0` disables the whole WebSocket liveness probe. Values that fail to parse as a positive number (e.g. `15s`, `nan`, `true`, `-1`) also disable it, and log a warning each time the adapter starts — check `gateway.log` if the probe seems inactive.

`websocket_event_max_silence_seconds` is the exception: it guards a single dimension (event dispatch), so `0` opts out of **that check only** — ready/ACK/latency keep guarding. A socket can stay ESTABLISHED and keep ACKing heartbeats while delivering zero Gateway events; heartbeat ACKs are frames without an event type, so no transport-side check can see that state. The default (4 hours) matches the outage window operators have observed in the field; a quiet guild can legitimately go hours without a single Gateway event, so keep this bound generous unless you know your traffic.

:::tip[Shortcut: let the wizard do Steps 5–7]
Create the application and copy the bot token (Steps 1–4), then run `hermes gateway setup` and pick **Discord**. Hermes checks the token with Discord, tells you if **Message Content Intent** is off (with a link straight to the toggle), prints a ready-made invite link for your server, and allowlists you as the bot's owner — no Developer Mode needed.
:::

## Step 1: Create a Discord Application

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and sign in with your Discord account.
2. Click **New Application** in the top-right corner.
3. Enter a name for your application (e.g., "Hermes Agent") and accept the Developer Terms of Service.
4. Click **Create**.

You'll land on the **General Information** page. Note the **Application ID** — you'll need it later to build the invite URL.

## Step 2: Create the Bot

1. In the left sidebar, click **Bot**.
2. Discord automatically creates a bot user for your application. You'll see the bot's username, which you can customize.
3. Under **Authorization Flow**:
   - Set **Public Bot** to **ON** — required to use the Discord-provided invite link (recommended). This allows the Installation tab to generate a default authorization URL.
   - Leave **Require OAuth2 Code Grant** set to **OFF**.

:::tip
You can set a custom avatar and banner for your bot on this page. This is what users will see in Discord.
:::

:::info[Private Bot Alternative]
If you prefer to keep your bot private (Public Bot = OFF), you **must** use the **Manual URL** method in Step 5 instead of the Installation tab. The Discord-provided link requires Public Bot to be enabled.
:::

## Step 3: Enable Privileged Gateway Intents

This is the most critical step in the entire setup. Hermes always asks Discord for message content, so if **Message Content Intent** is off, Discord **refuses the bot's connection** and the bot never comes online.

On the **Bot** page, scroll down to **Privileged Gateway Intents**. You'll see three toggles:

| Intent | Purpose | Required? |
|--------|---------|-----------| 
| **Presence Intent** | See user online/offline status | Optional |
| **Server Members Intent** | Access the member list, resolve usernames | **Required** |
| **Message Content Intent** | Read the text content of messages | **Required** |

**Enable both Server Members Intent and Message Content Intent** by toggling them **ON**.

- Without **Message Content Intent**, Discord rejects the connection; `gateway.log` shows "Discord rejected the connection because privileged Gateway Intents are not enabled".
- Without **Server Members Intent**, the bot cannot resolve usernames for the allowed users list and may fail to identify who is messaging it.

:::warning[This is the #1 reason Discord bots don't work]
If your bot stays offline and `gateway.log` mentions privileged Gateway Intents, the **Message Content Intent** is disabled. Go back to the [Developer Portal](https://discord.com/developers/applications), select your application → Bot → Privileged Gateway Intents, and make sure **Message Content Intent** is toggled ON. Click **Save Changes**.
:::

**Regarding server count:**
- If your bot is in **fewer than 100 servers**, you can simply toggle intents on and off freely.
- If your bot is in **100 or more servers**, Discord requires you to submit a verification application to use privileged intents. For personal use, this is not a concern.

Click **Save Changes** at the bottom of the page.

## Step 4: Get the Bot Token

The bot token is the credential Hermes Agent uses to log in as your bot. Still on the **Bot** page:

1. Under the **Token** section, click **Reset Token**.
2. If you have two-factor authentication enabled on your Discord account, enter your 2FA code.
3. Discord will display your new token. **Copy it immediately.**

:::warning[Token shown only once]
The token is only displayed once. If you lose it, you'll need to reset it and generate a new one. Never share your token publicly or commit it to Git — anyone with this token has full control of your bot.
:::

Store the token somewhere safe (a password manager, for example). You'll need it in Step 8.

## Step 5: Generate the Invite URL

You need an OAuth2 URL to invite the bot to your server. There are two ways to do this:

### Option A: Using the Installation Tab (Recommended)

:::note[Requires Public Bot]
This method requires **Public Bot** to be set to **ON** in Step 2. If you set Public Bot to OFF, use the Manual URL method below instead.
:::

1. In the left sidebar, click **Installation**.
2. Under **Installation Contexts**, enable **Guild Install**.
3. For **Install Link**, select **Discord Provided Link**.
4. Under **Default Install Settings** for Guild Install:
   - **Scopes**: select `bot` and `applications.commands`
   - **Permissions**: select the permissions listed below.

### Option B: Manual URL

You can construct the invite URL directly using this format:

```
https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot+applications.commands&permissions=309237763136
```

Replace `YOUR_APP_ID` with the Application ID from Step 1.

### Required Permissions

These are the minimum permissions your bot needs:

- **View Channels** — see the channels it has access to
- **Send Messages** — respond to your messages
- **Embed Links** — format rich responses
- **Attach Files** — send images, audio, and file outputs
- **Read Message History** — maintain conversation context

### Recommended Additional Permissions

- **Create Public Threads** — create isolated conversations with `/thread` and auto-threading
- **Send Messages in Threads** — respond in thread conversations
- **Add Reactions** — react to messages for acknowledgment

### Permission Integers

| Level | Permissions Integer | What's Included |
|-------|-------------------|-----------------|
| Minimal | `117760` | View Channels, Send Messages, Embed Links, Attach Files, Read Message History |
| Recommended | `309237763136` | All of the above plus Create Public Threads, Send Messages in Threads, Add Reactions |
| Full (what `hermes gateway setup` prints) | `309240908864` | Recommended plus Connect and Speak (voice channels) |

Existing installations do not gain newly requested permissions automatically.
If you used an older Recommended URL, re-invite the bot with the URL above to
grant **Create Public Threads**.

## Step 6: Invite to Your Server

1. Open the invite URL in your browser (from the Installation tab or the manual URL you constructed).
2. In the **Add to Server** dropdown, select your server.
3. Click **Continue**, then **Authorize**.
4. Complete the CAPTCHA if prompted.

:::info
You need the **Manage Server** permission on the Discord server to invite a bot. If you don't see your server in the dropdown, ask a server admin to use the invite link instead.
:::

After authorizing, the bot will appear in your server's member list (it will show as offline until you start the Hermes gateway).

## Step 7: Find Your Discord User ID

Hermes Agent uses your Discord User ID to control who can interact with the bot. To find it:

1. Open Discord (desktop or web app).
2. Go to **Settings** → **Advanced** → toggle **Developer Mode** to **ON**.
3. Close settings.
4. Right-click your own username (in a message, the member list, or your profile) → **Copy User ID**.

Your User ID is a long number like `284102345871466496`.

:::tip
Developer Mode also lets you copy **Channel IDs** and **Server IDs** the same way — right-click the channel or server name and select Copy ID. You'll need a Channel ID if you want to set a home channel manually.
:::

## Step 8: Configure Hermes Agent

### Option A: Interactive Setup (Recommended)

Run the guided setup command:

```bash
hermes gateway setup
```

Select **Discord** when prompted and paste your bot token. The wizard verifies it with Discord (a wrong or stale token is rejected before it is saved), checks the privileged intents, prints the invite link, and offers to allowlist the bot's owner — you. Extra users can be added by user ID or username.

### Option B: Manual Configuration

Add the following to your `~/.hermes/.env` file:

```bash
# Required
DISCORD_BOT_TOKEN=your-bot-token
DISCORD_ALLOWED_USERS=284102345871466496

# Multiple allowed users (comma-separated)
# DISCORD_ALLOWED_USERS=284102345871466496,198765432109876543
```

Then start the gateway:

```bash
hermes gateway
```

The bot should come online in Discord within a few seconds. Send it a message — either a DM or in a channel it can see — to test.

:::tip
You can run `hermes gateway` in the background or as a systemd service for persistent operation. See the deployment docs for details.
:::

## Configuration Reference

Discord behavior is controlled through two files: **`~/.hermes/.env`** for credentials and env-level toggles, and **`~/.hermes/config.yaml`** for structured settings. Environment variables always take precedence over config.yaml values when both are set.

### Environment Variables (`.env`)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DISCORD_BOT_TOKEN` | **Yes** | — | Bot token from the [Discord Developer Portal](https://discord.com/developers/applications). |
| `DISCORD_ALLOWED_USERS` | Conditional | — | Comma-separated Discord user IDs allowed to interact with the bot. Without an allowlist or approved Hermes pairing, the gateway denies access unless `DISCORD_ALLOW_ALL_USERS=true`, `GATEWAY_ALLOW_ALL_USERS=true`, or `DISCORD_ALLOWED_CHANNELS` explicitly scopes guild access. Usernames also work: they are resolved to IDs when the bot connects (requires the **Server Members Intent**). Display names and server nicknames are never matched, because any member can set them. |
| `DISCORD_ALLOWED_ROLES` | No | — | Comma-separated Discord role IDs. Members with an allowed role in the guild where the message or slash command originated are authorized, OR with `DISCORD_ALLOWED_USERS`. Auto-enables the **Server Members Intent** on connect. Role-based authorization in DMs requires `discord.dm_role_auth_guild` in `config.yaml`. |
| `DISCORD_ALLOW_ALL_USERS` | No | `false` | Explicit opt-in to allow every Discord user who can reach the bot. This restores the pre-0.18 open behavior for Discord only; use only for trusted/private guilds or development. |
| `GATEWAY_ALLOW_ALL_USERS` | No | `false` | Global allow-all opt-in for every gateway platform. Prefer the platform-specific `DISCORD_ALLOW_ALL_USERS` unless you intentionally want all connected platforms open. |
| `DISCORD_HOME_CHANNEL` | No | — | Channel ID where the bot sends proactive messages (cron output, reminders, notifications). |
| `DISCORD_HOME_CHANNEL_NAME` | No | `"Home"` | Display name for the home channel in logs and status output. |
| `DISCORD_COMMAND_SYNC_POLICY` | No | `"safe"` | Controls native slash-command startup sync. `"safe"` diffs existing global commands and only updates what changed, recreating commands when Discord metadata changes cannot be applied via patch. `"bulk"` preserves the old `tree.sync()` behavior. `"off"` skips startup sync entirely. |
| `DISCORD_REQUIRE_MENTION` | No | `true` | When `true`, the bot only responds in server channels when `@mentioned`. Set to `false` to respond to all messages in every channel. |
| `DISCORD_THREAD_REQUIRE_MENTION` | No | `false` | When `true`, the in-thread mention shortcut is disabled — threads are gated the same as channels, requiring `@mention` even after the bot has already participated. Use this when multiple bots share a thread and you want each to fire only on explicit `@mention`. |
| `DISCORD_FREE_RESPONSE_CHANNELS` | No | — | Comma-separated channel IDs where the bot responds without requiring an `@mention`, even when `DISCORD_REQUIRE_MENTION` is `true`. |
| `DISCORD_IGNORE_NO_MENTION` | No | `true` | When `true`, the bot stays silent if a message `@mentions` other users but does **not** mention the bot. Prevents the bot from jumping into conversations directed at other people. Only applies in server channels, not DMs. |
| `DISCORD_AUTO_THREAD` | No | `true` | When `true`, automatically creates a new thread for every `@mention` in a text channel, so each conversation is isolated (similar to Slack behavior). Messages already inside threads or DMs are unaffected. |
| `DISCORD_FREE_RESPONSE_AUTO_THREAD` | No | `false` | When `true`, free-response channels (listed in `DISCORD_FREE_RESPONSE_CHANNELS`) also auto-create a thread for each top-level message, while staying mention-free. Default `false` preserves the lightweight inline-chat behavior. Requires `DISCORD_AUTO_THREAD=true`; `DISCORD_NO_THREAD_CHANNELS` still wins, and voice-linked channels always ignore it. |
| `DISCORD_ALLOW_BOTS` | No | `"none"` | Controls how the bot handles messages from other Discord bots and webhooks (any post carrying a `webhook_id`, such as CI or deploy alerts, counts as a bot even when Discord omits the bot flag). `"none"` — ignore all other bots. `"mentions"` — only accept bot messages that `@mention` Hermes. `"all"` — accept all bot messages. By default, either enabled mode still requires a literal inline mention; see the next setting. |
| `DISCORD_BOTS_REQUIRE_INLINE_MENTION` | No | `true` | Require a literal `<@BOT_ID>` / `<@!BOT_ID>` token to start a bot handoff. Reply metadata alone does not start one. Brief same-sender/channel continuations are admitted as described below. Set to `false` only for trusted relays needing legacy admission. Human messages are unaffected. |
| `DISCORD_REACTIONS` | No | `true` | When `true`, the bot adds emoji reactions to messages during processing (👀 when starting, ✅ on success, ❌ on error). Set to `false` to disable reactions entirely. |
| `DISCORD_IGNORED_CHANNELS` | No | — | Comma-separated channel IDs where the bot **never** responds, even when `@mentioned`. Takes priority over all other channel settings. |
| `DISCORD_ALLOWED_CHANNELS` | No | — | Comma-separated channel IDs. When set, the bot **only** responds in these channels (plus DMs if allowed). Overrides `config.yaml` `discord.allowed_channels`. Combine with `DISCORD_IGNORED_CHANNELS` to express allow/deny rules. |
| `DISCORD_NO_THREAD_CHANNELS` | No | — | Comma-separated channel IDs where the bot responds directly in the channel instead of creating a thread. Only relevant when `DISCORD_AUTO_THREAD` is `true`. |
| `DISCORD_HISTORY_BACKFILL` | No | `true` | When `true`, prepend recent channel scrollback (since the bot's last response) to the user message when the bot is mentioned. Recovers context the bot would otherwise miss with `require_mention`. Skipped in DMs and free-response channels. Set to `false` to disable. |
| `DISCORD_HISTORY_BACKFILL_LIMIT` | No | `50` | Maximum number of messages to scan backwards when assembling the backfill block. In practice the scan usually stops earlier — at the bot's own last message in the channel. |
| `DISCORD_REPLY_TO_MODE` | No | `"first"` | Controls reply-reference behavior: `"off"` — never reply to the original message, `"first"` — reply-reference on the first message chunk only (default), `"all"` — reply-reference on every chunk. |
| `DISCORD_ALLOW_MENTION_EVERYONE` | No | `false` | When `false` (default), the bot cannot ping `@everyone` or `@here` even if its response contains those tokens. Set to `true` to opt back in. See [Mention Control](#mention-control) below. |
| `DISCORD_ALLOW_MENTION_ROLES` | No | `false` | When `false` (default), the bot cannot ping `@role` mentions. Set to `true` to allow. |
| `DISCORD_ALLOW_MENTION_USERS` | No | `true` | When `true` (default), the bot can ping individual users by ID. |
| `DISCORD_ALLOW_MENTION_REPLIED_USER` | No | `true` | When `true` (default), replying to a message pings the original author. |
| `DISCORD_PROXY` | No | — | Proxy URL for Discord connections (HTTP, WebSocket, REST). Overrides `HTTPS_PROXY`/`ALL_PROXY`. Supports `http://`, `https://`, and `socks5://` schemes. |
| `DISCORD_ALLOW_ANY_ATTACHMENT` | No | `false` | When `true`, the bot accepts attachments of any file type (not just the built-in PDF/text/zip/office allowlist). Unknown types are cached to disk and surfaced to the agent as a local path with `application/octet-stream` MIME so it can inspect them with `terminal` / `read_file` / `ffprobe` / etc. |
| `DISCORD_MAX_ATTACHMENT_BYTES` | No | `33554432` | Maximum bytes per attachment the gateway will download and cache. Default 32 MiB. Set to `0` for no cap (attachments are held in memory while being written, so unlimited carries a real memory cost). |
| `DISCORD_HIDE_SLASH_COMMANDS` | No | `false` | When `true`, hides the bot's slash commands from non-admin guild members. Authorization is still enforced when a command runs; this only changes what the command picker shows. |
| `HERMES_DISCORD_TEXT_BATCH_DELAY_SECONDS` | No | `0.6` | Grace window the adapter waits before flushing a queued text chunk. Useful for smoothing streamed output. |
| `HERMES_DISCORD_TEXT_BATCH_SPLIT_DELAY_SECONDS` | No | `2.0` | Longer quiet period for near-limit Discord splits and continuation chunks from a recently tagged bot in the same channel. |

### Bot-to-bot handoffs: tag once, collect the burst

Bot input remains opt-in (`DISCORD_ALLOW_BOTS=none` by default). When enabled with `mentions` or `all`, **starting a bot handoff requires a literal `<@BOT_ID>` / `<@!BOT_ID>` in the message content by default**. Discord's automatic reply ping alone does not start a handoff. Human-authored messages retain their existing mention behavior.

After an admitted bot mention, Hermes briefly accepts unmentioned follow-ups from **that same bot in that same channel or thread**. Text follow-ups enter the existing text batcher, so a rapidly split response can reach the agent together without repeating the tag on every part. No special sender protocol or part markers are required.

For example, bot A sends `<@BOT_B_ID> Here is the review …`, followed immediately by two untagged text chunks in the same thread. Bot B admits those chunks during the continuation window and batches them with the tagged text. After the window expires, an untagged message or reply ping cannot start another handoff under the default policy. Explicit reciprocal tags remain supported; this prevents accidental reply-metadata loops, not intentionally continued conversations.

#### Timing and limits

The admission window lasts `max(HERMES_DISCORD_TEXT_BATCH_DELAY_SECONDS, HERMES_DISCORD_TEXT_BATCH_SPLIT_DELAY_SECONDS)` after the admitted mention (2 seconds with the defaults), and each admitted continuation re-arms it, so a long handoff paced at Discord's send rate arrives whole. Separately, each queued text chunk restarts the batch's quiet timer; a tagged bot batch uses the split quiet period even when its first chunk is short. These settings control receiver batching, not sender pacing. Disabling text batching (`HERMES_DISCORD_TEXT_BATCH_DELAY_SECONDS=0`) also disables continuation admission.

This is a short-burst heuristic, not guaranteed multipart delivery. A delayed chunk outside the window needs its own mention under the default policy. Unrelated messages from the same bot and channel inside the window can also be admitted. The exception is not restricted to text: attachments and commands may pass admission, but only text enters this batcher; other message types follow their normal handling. Existing channel restrictions and `DISCORD_ALLOW_BOTS=none` still apply. History/backfill behavior is unchanged. The gateway's bot loop guard remains as a backstop: after 20 bot-authored messages in one channel inside 5 minutes, further bot messages there are dropped for 10 minutes (tunable under `gateway.bot_loop_guard` in `config.yaml`; human messages are never counted).

#### Compatibility with trusted relays

The inline-mention requirement now defaults to **true** (previously false), including when `DISCORD_ALLOW_BOTS=all`. If an existing relay intentionally relies on reply pings or unmentioned bot messages, retain the old admission behavior explicitly:

```yaml
discord:
  bots_require_inline_mention: false
```

The existing `DISCORD_BOTS_REQUIRE_INLINE_MENTION=false` environment override is also supported when the YAML option is unset. With this opt-out, `mentions` accepts Discord's resolved mentions, including reply pings, and `all` removes the bot-specific mention requirement; other channel mention rules still apply. An admitted reply ping can also open the continuation window in this compatibility mode. Use it only for trusted relays because it restores the accidental reply-loop risk.

### Config File (`config.yaml`)

The `discord` section in `~/.hermes/config.yaml` mirrors most env vars above and includes config-only settings such as `dm_role_auth_guild`. For bridged platform settings, an explicit key in `config.yaml` overrides an inherited process env var, while values in `~/.hermes/.env` (or the managed `.env`) still take precedence over `config.yaml`.

```yaml
# Discord-specific settings
discord:
  require_mention: true           # Require @mention in server channels
  thread_require_mention: false   # If true, require @mention in threads too (multi-bot threads)
  bots_require_inline_mention: true  # Bot authors must type a literal @mention (default: true)
  free_response_channels: ""      # Comma-separated channel IDs (or YAML list)
  auto_thread: true               # Auto-create threads on @mention
  free_response_auto_thread: false # If true, free_response_channels also auto-thread (default: inline)
  reactions: true                 # Add emoji reactions during processing
  ignored_channels: []            # Channel IDs where bot never responds
  no_thread_channels: []          # Channel IDs where bot responds without threading
  new_session_thread_channels: [] # Channel IDs where /new opens the fresh session in a new thread
  history_backfill: true          # Prepend recent channel scrollback on mention (default: true)
  history_backfill_limit: 50      # Max messages to scan backwards (default: 50)
  missed_message_backfill:        # Replay messages missed while disconnected (opt-in)
    enabled: false
    channels: []                  # Empty uses free_response_channels
    window_seconds: 21600         # Look back at most 6 hours
    limit: 100                    # Global scan cap per reconnect
    max_dispatches: 10            # Recovery dispatch cap per reconnect
    max_attempts: 3               # Lifetime re-dispatch cap per message
  channel_prompts: {}             # Per-channel ephemeral system prompts
  dm_role_auth_guild: ""          # Optional trusted guild ID for role authorization in DMs
  voice_channel_inactivity_timeout_seconds: 300  # Set 0 to stay in VC until explicit /voice leave
  voice_channel_inactivity_cycles: 3              # Silent intervals until leaving; a spoken check-in after each but the last
  voice_playback_timeout_seconds: 120             # Minimum playback watchdog; long clips get duration+padding
  voice_barge_in: true                            # Talking over the bot ducks, then stops it (see "Talking over the bot")
  voice_barge_in_duck_ms: 200                     # Speech that ducks the bot's voice
  voice_barge_in_stop_ms: 600                     # Continuous speech that stops it
  voice_barge_in_gap_ms: 250                      # A pause this long ends a run of speech
  voice_barge_in_duck_gain: 0.3                   # The bot's voice level while ducked (0.0-1.0)
  voice_barge_in_needs_words: true                # With live transcription, only a real word stops it
  voice_speakers_tail_ms: 800                     # Speaker mode: mic stays closed this long after the bot stops
  voice_speakers_drop_echo: true                  # Speaker mode: drop the bot's own words heard back
  voice_ack_cache: true                           # Keep acknowledgement audio ready (see below)
  voice_announcements: true                       # Background results wait for a pause in the call (see below)
  voice_announcement_offers: true                 # Mid-conversation, a result is offered in one line (see below)
  voice_task_check_ins: true                      # One spoken check-in for a long background task (see below)
  voice_quiet_progress: true                      # No tool-progress messages in a live call's chat (see below)
  voice_endpoint:                 # Silence (ms) that ends a spoken utterance in a voice channel
    finished_ms: 700              # ...once it reads as a finished sentence
    unclear_ms: 1500              # ...when it can't tell (the only wait without voice.streaming_stt)
    unfinished_ms: 5000           # ...when it trails off ("and", "um", a comma)
  voice_streamed_speech: true                     # Speak the reply while the model writes it (see below)
  allow_mentions:                 # What the bot is allowed to ping (safe defaults)
    everyone: false               # @everyone / @here pings (default: false)
    roles: false                  # @role pings (default: false)
    users: true                   # @user pings (default: true)
    replied_user: true            # reply-reference pings the author (default: true)

# Session isolation (applies to all gateway platforms, not just Discord)
group_sessions_per_user: true     # Isolate sessions per user in shared channels
```

#### `discord.require_mention`

**Type:** boolean — **Default:** `true`

When enabled, the bot only responds in server channels when directly `@mentioned`. DMs always get a response regardless of this setting.

#### `discord.thread_require_mention`

**Type:** boolean — **Default:** `false`

By default, once the bot has participated in a thread (auto-created on `@mention` or replied in once), it keeps responding to every subsequent message in that thread without needing to be `@mentioned` again. That's the right default for one-on-one conversations.

In **multi-bot threads** where users address one bot per turn, this default becomes a footgun — every other bot in the thread also fires on every message, burning credits and spamming the channel. Set `thread_require_mention: true` to disable the in-thread shortcut and gate threads the same way channels are gated. Explicit `@mentions` still work as before.

```yaml
discord:
  require_mention: true
  thread_require_mention: true    # multi-bot setup
```

#### `discord.free_response_channels`

**Type:** string or list — **Default:** `""`

Channel IDs where the bot responds to all messages without needing an `@mention`. Accepts either a comma-separated string or a YAML list:

```yaml
# String format
discord:
  free_response_channels: "1234567890,9876543210"

# List format
discord:
  free_response_channels:
    - 1234567890
    - 9876543210
```

If a thread's parent channel is in this list, the thread also becomes mention-free.

Free-response channels also **skip auto-threading** by default — the bot replies inline rather than spinning off a new thread per message. This keeps the channel usable as a lightweight chat surface.

To opt in to threading for free-response channels, set `discord.free_response_auto_thread: true` (or `DISCORD_FREE_RESPONSE_AUTO_THREAD=true`). In that mode each new top-level message in a free channel still gets its own thread, but the channel remains @mention-free. Requires `discord.auto_thread: true`.

#### `discord.free_response_auto_thread`

**Type:** boolean — **Default:** `false`

When `true`, channels listed in `discord.free_response_channels` also auto-create a thread for each top-level message, instead of answering inline. The channel stays mention-free; it only changes where the conversation lives.

```yaml
discord:
  free_response_channels:
    - 1234567890
  auto_thread: true                # required — this flag refines it
  free_response_auto_thread: true  # thread every top-level message there
```

Requires `discord.auto_thread: true` (with it off, nothing threads anywhere). [`discord.no_thread_channels`](#discordno_thread_channels) still wins, voice-linked text channels always reply inline, and reply-type messages are never auto-threaded.

`DISCORD_FREE_RESPONSE_AUTO_THREAD` wins over the `config.yaml` key when both are set — the YAML value only seeds the env var when it isn't already set, like every other `discord.*` bridge.

#### `discord.auto_thread`

**Type:** boolean — **Default:** `true`

When enabled, every `@mention` in a regular text channel automatically creates a new thread for the conversation. This keeps the main channel clean and gives each conversation its own isolated session history. Once a thread is created, subsequent messages in that thread don't require `@mention` — the bot knows it's already participating. Set [`thread_require_mention`](#discordthread_require_mention) to `true` to disable this in-thread shortcut for multi-bot setups.

Messages sent in existing threads or DMs are unaffected by this setting. Channels listed in `discord.no_thread_channels`, and channels listed in `discord.free_response_channels` unless [`discord.free_response_auto_thread`](#discordfree_response_auto_thread) is `true`, also bypass auto-threading and get inline replies instead.

#### `discord.reactions`

**Type:** boolean — **Default:** `true`

Controls whether the bot adds emoji reactions to messages as visual feedback:
- 👀 added when the bot starts processing your message
- ✅ added when the response is delivered successfully
- ❌ added if an error occurs during processing

Disable this if you find the reactions distracting or if the bot's role doesn't have the **Add Reactions** permission.

This setting covers only the bot's own reactions. Your reaction to one of the bot's messages (👍, 👎 or any other emoji) always reaches the conversation as your message, such as `[Reacted 👍 to message 1234]`, together with the text you reacted to. It follows the same user and channel rules as a typed message. It never runs a slash command or answers an approval or question prompt: use the buttons for those.

#### `discord.ignored_channels`

**Type:** string or list — **Default:** `[]`

Channel IDs where the bot **never** responds, even when directly `@mentioned`. This takes the highest priority — if a channel is in this list, the bot silently ignores all messages there, regardless of `require_mention`, `free_response_channels`, or any other setting.

```yaml
# String format
discord:
  ignored_channels: "1234567890,9876543210"

# List format
discord:
  ignored_channels:
    - 1234567890
    - 9876543210
```

If a thread's parent channel is in this list, messages in that thread are also ignored.

#### `discord.no_thread_channels`

**Type:** string or list — **Default:** `[]`

Channel IDs where the bot responds directly in the channel instead of auto-creating a thread. This only has an effect when `auto_thread` is `true` (the default). In these channels, the bot responds inline like a normal message rather than spawning a new thread.

```yaml
discord:
  no_thread_channels:
    - 1234567890  # Bot responds inline here
```

Useful for channels dedicated to bot interaction where threads would add unnecessary noise.

#### `discord.new_session_thread_channels`

**Type:** string or list — **Default:** `[]`

Channel IDs where `/new` starts the fresh session in a new public thread under the channel, named `Chat - YYYY-MM-DD HH:MM` (gateway local time). It applies when `/new` is sent in a listed channel or in any thread under it. The bot posts the new-session notice in the thread, and `/new <prompt>` runs the prompt there. The bot posts nothing back in the chat you sent `/new` from; Discord shows the new thread there. The previous conversation ends as with any `/new`. `/reset` always resets in place. If the thread can't be created (for example, the bot lacks the **Create Public Threads** permission), `/new` resets in place as usual.

```yaml
discord:
  new_session_thread_channels:
    - 1234567890  # /new here (or in its threads) opens a new thread
```

#### `discord.channel_prompts`

**Type:** mapping — **Default:** `{}`

Per-channel ephemeral system prompts that are injected on every turn in the matching Discord channel or thread without being persisted to transcript history.

```yaml
discord:
  channel_prompts:
    "1234567890": |
      This channel is for research tasks. Prefer deep comparisons,
      citations, and concise synthesis.
    "9876543210": |
      This forum is for therapy-style support. Be warm, grounded,
      and non-judgmental.
```

Behavior:
- Exact thread/channel ID matches win.
- If a message arrives inside a thread or forum post and that thread has no explicit entry, Hermes falls back to the parent channel/forum ID.
- Prompts are applied ephemerally at runtime, so changing them affects future turns immediately without rewriting past session history.

#### `discord.history_backfill`

**Type:** boolean — **Default:** `true`

When enabled, the bot recovers missed channel messages on each `@mention`. With `require_mention: true`, the bot only processes messages that tag it directly — everything else in the channel is invisible to the session transcript. History backfill scans backwards through recent channel history when triggered, collecting messages between the bot's last response and the current mention, and includes them as context.

Behavior by surface:

- **Server channels** (with `require_mention: true`): backfill scans the channel since the bot's last response. Useful when other participants posted while the bot wasn't addressed.
- **Threads**: backfill scans the thread only — Discord's `channel.history()` on a thread returns only that thread's messages, not the parent channel. This is the right scope because threads are usually self-contained conversations.
- **DMs**: skipped. Every DM message triggers the bot, so the session transcript is already complete — there's no mention gap to fill.
- **Free-response channels** and **bot's own auto-created threads**: skipped for the same reason — no mention gating means no gap.

Per-user sessions (`group_sessions_per_user: true`, the default) also benefit: a user's session is missing the context posted by other channel participants and the user's own messages from before they tagged the bot. Backfill fills both gaps.

```yaml
discord:
  history_backfill: true   # default
```

To turn it off:

```yaml
discord:
  history_backfill: false
```

> **Note:** Messages that arrive *while* the bot is processing (between a trigger and its response) are not captured. This is an accepted simplification — the user can re-send or tag again.

#### `discord.history_backfill_limit`

**Type:** integer — **Default:** `50`

Maximum number of messages to scan backwards when recovering channel context. In practice the scan usually stops much earlier — at the bot's own last message in the channel, which is the natural boundary between turns. This limit is a safety cap for cold starts and long gaps where no prior bot message exists in recent history.

```yaml
discord:
  history_backfill: true
  history_backfill_limit: 50
```

#### `discord.missed_message_backfill`

**Type:** object — **Default:** disabled

Discord's WebSocket resume window can expire during a restart or network outage. Messages sent during that gap are not delivered as live gateway events. When this option is enabled, Hermes scans a bounded set of configured channel and thread histories after Discord reconnects, then sends still-unhandled messages through the same authorization, mention, channel, deduplication, and dispatch path as live events.

```yaml
discord:
  missed_message_backfill:
    enabled: true
    channels: ["123456789012345678"]
    window_seconds: 3600
    limit: 100
    max_dispatches: 10
    max_attempts: 3
```

If `channels` is empty, Hermes uses `discord.free_response_channels`. Set it to `"*"` only when the bot should inspect every reachable server text channel. The recovery ledger is stored per agent under `gateway/discord_message_recovery.db`, preventing a successfully answered message from being replayed again after a later restart. A message counts as answered once its turn delivered a final reply, whether or not that reply carried a Discord reply reference (`reply_to_mode: "off"`, streamed replies and media-only replies included).

`max_dispatches` caps one scan; `max_attempts` (default 3) caps how many times a single message can ever be re-dispatched, so a message whose turn keeps failing is not re-run on every reconnect. `window_seconds` is always honoured: the per-channel scan cursor can narrow a scan but never reaches further back than the window.

#### `group_sessions_per_user`

**Type:** boolean — **Default:** `true`

This is a global gateway setting (not Discord-specific) that controls whether users in the same channel get isolated session histories.

When `true`: Alice and Bob talking in `#research` each have their own separate conversation with Hermes. When `false`: the entire channel shares one conversation transcript and one running-agent slot.

```yaml
group_sessions_per_user: true
```

See the [Session Model](#session-model-in-discord) section above for the full implications of each mode.

#### `display.tool_progress`

**Type:** string — **Default:** `"all"` — **Values:** `off`, `new`, `all`, `verbose`

Controls whether the bot sends progress messages in the chat while processing (e.g., "Reading file...", "Running terminal command..."). This is a global gateway setting that applies to all platforms.

```yaml
display:
  tool_progress: "all"    # off | new | all | verbose
```

- `off` — no progress messages
- `new` — only show the first tool call per turn
- `all` — show all tool calls (truncated to 40 characters in gateway messages)
- `verbose` — show full tool call details (can produce long messages)

#### `display.tool_progress_command`

**Type:** boolean — **Default:** `false`

When enabled, makes the `/verbose` slash command available in the gateway, letting you cycle through tool progress modes (`off → new → all → verbose → off`) without editing config.yaml.

```yaml
display:
  tool_progress_command: true
```

#### `display.reasoning_style`

**Type:** string — **Default (Discord):** `"subtext"` — **Values:** `code`, `blockquote`, `subtext`

Controls how the model's reasoning block is rendered when reasoning display is enabled. Discord defaults to `subtext`, which uses Discord's native `-# ` small grey metadata text so reasoning stays visually secondary to the answer. `blockquote` renders it as a `>` quote, and `code` (the default on other platforms) uses a fenced code block. Long reasoning is collapsed to the first 15 lines.

```yaml
display:
  platforms:
    discord:
      reasoning_style: subtext   # code | blockquote | subtext
```

#### `discord.mention_repair`

**Type:** list of rules — **Default:** none (off)

Turns a plain-text `@Alias` that this bot sends into a real `<@USER_ID>` mention, in threads the rule names. A model sometimes types `@Sunny` instead of the mention token; Discord delivers that as plain text, and a bot that only starts a handoff on a literal mention (see [Bot-to-bot handoffs](#bot-to-bot-handoffs-tag-once-collect-the-burst)) never sees it. Set this on the **sending** profile.

```yaml
discord:
  mention_repair:
    - alias: Sunny                          # matches "@Sunny", any case
      user_id: "222222222222222222"         # the token it becomes: <@222222222222222222>
      parent_channels: ["333333333333333333"]   # thread must live in one of these channels
      thread_starters: ["222222222222222222"]   # thread's starter message must be by one of these users
```

A message is rewritten only when all of these hold:

- it has no `<@USER_ID>` / `<@!USER_ID>` for that user yet;
- `@Alias` stands alone (`@Sunny`, `@Sunny's` and `@Sunny,` match; `@Sunnyside`, `@sunny-bot`, `a@sunny`, URLs and an escaped `\@Sunny` don't) and sits outside code blocks, inline code, `>` quote lines and a `>>>` block quote;
- the destination is a thread in a text channel whose parent is in `parent_channels` and whose starter message (the channel message the thread was opened from) was posted by one of `thread_starters`. Forum posts are out of scope. Hermes reads the thread and its starter once and caches the answer; if Discord can't be asked, the text goes out unchanged and the next send asks again.

For the bot's own replies, every matching tag is rewritten before the reply is split into 2,000-character chunks. `send_message`, cron delivery and `hermes send` split first and repair each chunk on its own: a chunk that already carries the token is left alone, a repair that would push a chunk past 2,000 characters is skipped, and media captions and replies sent as a file are not repaired. Edits are not rewritten. Each repair logs one INFO line with the thread id and the tag count, never the message text; a lookup that rules a thread out logs why. Edits to this key apply to the next message without a restart, so removing the key turns the feature off.

## Slash Command Access Control

By default, every allowed user can run every slash command. To split your allowlist into **admins** (full slash command access) and **regular users** (only commands you explicitly enable), add `allow_admin_from` and `user_allowed_commands` to the Discord platform's `extra` block:

```yaml
gateway:
  platforms:
    discord:
      extra:
        # Existing user allowlist (unchanged)
        allow_from:
          - "123456789012345678"  # admin user ID
          - "999888777666555444"  # regular user ID

        # NEW — admins get all slash commands (built-in + plugin)
        allow_admin_from:
          - "123456789012345678"

        # NEW — non-admin allowed users can only run these slash commands.
        # /help and /whoami are always allowed so users can see their access.
        user_allowed_commands:
          - status
          - model
          - history

        # Optional: separate admin / command lists for server channels
        group_allow_admin_from:
          - "123456789012345678"
        group_user_allowed_commands:
          - status
```

**Behavior:**

- A user in `allow_admin_from` for a scope (DM or server channel) can run **every** registered slash command — built-in AND plugin-registered — through the live command registry.
- A user not in `allow_admin_from` can only run commands listed in `user_allowed_commands`, plus the always-allowed floor: `/help` and `/whoami`.
- Forms folded into another command keep their own key, so allowing the parent alone does not allow them: `goal-add` (`/goal add`, `/goal remove`, `/goal subgoals`), `model-runtime` (`/model --runtime`), `status-egress` (the egress block of `/status`) and `help-pages` (`/help <page>`). A list that still names the old command (`subgoal`, `codex-runtime`, `egress`, `commands`) grants its new key, and `topup` grants `billing`. `reload-mcp` and `reload-skills` still admit `/reload mcp` and `/reload skills` (one each); `reload` admits both.
- Plain chat (non-slash messages) is unaffected. Non-admin users can still talk to the agent normally; they just can't trigger arbitrary commands.
- **Backward compat:** if `allow_admin_from` is not set for a scope, slash command gating is disabled for that scope. Existing installs keep working with no changes.
- DM admin status does not imply server-channel admin status. Each scope has its own admin list.

Use `/whoami` to see the active scope, your tier (admin / user / unrestricted), and which slash commands you can run.

## Interactive Model Picker

Send `/model` with no arguments in a Discord channel to open a dropdown-based model picker:

1. **Provider selection** — a Select dropdown showing available providers (up to 25).
2. **Model selection** — a second dropdown with models for the chosen provider (up to 25).

The picker times out after 120 seconds. Only authorized users (those in `DISCORD_ALLOWED_USERS`) can interact with it. If you know the model name, type `/model <name>` directly.

## Native Slash Commands for Skills

Hermes automatically registers installed skills as **native Discord Application Commands**. This means skills appear in Discord's autocomplete `/` menu alongside built-in commands.

- Each skill becomes a Discord slash command (e.g., `/code-review`, `/ascii-art`)
- Skills accept an optional `args` string parameter
- Discord has a limit of 100 application commands per bot — if you have more skills than available slots, extra skills are skipped with a warning in the logs
- Skills are registered during bot startup alongside built-in commands like `/model`, `/reset`, and `/bg`

No extra configuration is needed — any skill installed via `hermes skills install` is automatically registered as a Discord slash command on the next gateway restart.

### Disabling Slash Command Registration

If you run multiple Hermes gateways against the same Discord application (e.g. staging + production), only one of them should own the global slash-command registration — otherwise the last startup wins and the registrations flap. Turn slash registration off on the "follower" gateway:

```yaml
gateway:
  platforms:
    discord:
      extra:
        slash_commands: false   # default: true
```

Leaving this at `true` on the "primary" gateway keeps the normal behavior — global `/`-menu commands for built-ins and installed skills.

## Sending Media (inline `MEDIA:` tags)

The Discord adapter supports native file uploads for every common media type via inline `MEDIA:/path/to/file` tags emitted in the agent's response — the adapter strips the tag and auto-uploads the file:

| Type | How it's delivered |
|---|---|
| Images (PNG/JPG/WebP) | Native Discord image attachment with inline preview |
| Animated GIFs | `send_animation` uploads as `animation.gif` so Discord plays it inline (not as a static thumbnail) |
| Video (MP4/MOV) | `send_video` — native video player |
| Audio / Voice | `send_voice` — native voice message when possible, file attachment otherwise |
| Documents (PDF/ZIP/docx/etc.) | `send_document` — native attachment with download button |

Discord's per-upload size limit depends on the server's boost tier (25 MB free, up to 500 MB). If Hermes gets an HTTP 413, the adapter falls back to a link pointing at the local cache path rather than failing silently.

## Long Replies

A reply that would need more than 8 Discord messages (about 16,000 characters) is sent as one `reply-<id>.md` attachment holding the complete text, with a short caption, instead of a long run of 2,000-character messages. While a long reply streams, Hermes stops opening new messages at the limit, uploads the finished reply, then deletes the partial messages it had already posted for it. If the upload fails (no **Attach Files** permission, for example), nothing is deleted and the whole reply is delivered as messages, never cut short; they go out at the pace Discord's rate limits allow (about five per channel every five seconds), and a rate-limited message is retried after the wait Discord asks for. A reply over the attachment limit is split across numbered files of at most 7 MB each.

## Receiving Arbitrary File Types

Any file type a user uploads is accepted. Authorization to message the agent is the gate — not the file extension. Every upload is downloaded, cached under `~/.hermes/cache/documents/`, and surfaced to the agent as a `DOCUMENT`-typed message event so it can inspect the file with `terminal` (`ffprobe`, `unzip`, `file`, `strings`, etc.) or `read_file`.

- Known types (PDF, docx/xlsx/pptx, zip, images/audio/video, etc.) keep their precise MIME.
- Unknown types fall back to the upload's reported content type, or `application/octet-stream` when none is given.
- Small UTF-8-decodable files (text, code, config, HTML, CSS, JSON, YAML, ...) have their contents auto-injected into the prompt up to 100 KiB. Binary files that can't be decoded are surfaced as a path-pointing context note only (auto-translated for Docker/Modal sandboxed terminals via `to_agent_visible_cache_path`), so they don't blow up the context window.

The only inbound limit is the per-file size cap (default 32 MiB):

```yaml
discord:
  # Optional — raise/disable the per-file size cap. Default is 32 MiB.
  # The whole file is held in memory while being cached, so unlimited
  # uploads carry a real memory cost.
  max_attachment_bytes: 33554432   # bytes; 0 = unlimited
```

Equivalent env var: `DISCORD_MAX_ATTACHMENT_BYTES=33554432` (or `0` for no cap).

A document over the cap is not downloaded, but the agent still gets a notice naming the
skipped file and its size next to the user's message, so a "see attached" request
doesn't reach the agent with nothing attached and no explanation.

The legacy `discord.allow_any_attachment` flag is now a no-op — any file type is always accepted — and is kept only so existing configs don't error.

:::warning[Memory cost of unlimited]
Disabling the size cap (`max_attachment_bytes: 0`) means a user can drop a multi-GB file on the bot and the gateway will dutifully buffer it through memory while caching to disk. Only set this in trusted single-user installs. For shared bots, keep the default 32 MiB or raise it conservatively.
:::

## Interactive Prompts (clarify)

When the agent calls the `clarify` tool — to ask which approach you prefer, get post-task feedback, or check before a non-trivial decision — Discord renders the question with **one button per choice**:

> Which framework should I use for the dashboard?
>
> [1. Next.js] [2. Remix] [3. Astro] [Other (type answer)]

Click a numbered button to answer, or click **Other** to type a free-form response (the next message you send in that channel becomes the answer). Open-ended `clarify` calls (no preset choices) skip the buttons and just capture your next message.

The buttons disable themselves once a choice is made so duplicate clicks don't double-resolve the prompt. Configure the response timeout via `agent.clarify_timeout` in `~/.hermes/config.yaml` (default `90` seconds; `0` or less = unlimited). If you don't respond within the timeout, the agent unblocks with `"outcome": "timed_out"` and adapts rather than hanging. Reply `skip` to skip a question.

### Prompt layout

Interactive prompts (command approvals, `clarify` questions, and slash-command confirmations) share one layout: the **plain message** carries the full payload — the command and why it was flagged plus the approval deadline, or the question and reply hint — the **embed card** underneath is a header only, and the buttons sit below the card. Everything you need to decide is in the plain text, so the prompt reads correctly on clients that hide or detach embeds, and nothing is shown twice on clients that render them.

`approvals.discord_prompt_timeout` controls Discord's interactive button views for
command approvals, clarification questions, update prompts, and slash-command
confirmations. It defaults to 300 seconds, with a minimum of 30 seconds and the same
platform-safe upper bound as `approvals.timeout`.

`approvals.timeout` separately controls how long a command waits for approval. To
allow one hour for both the command and its Discord buttons, set both in the owning
agent's `config.yaml`:

```yaml
approvals:
  timeout: 3600
  discord_prompt_timeout: 3600
```

Each command-approval card answers its own request. Its controls retire when that
request is answered, cancelled, or expires, even if the Discord view timeout is
longer. A shorter Discord timeout retires the buttons without extending or ending
the underlying approval wait.

## Home Channel

You can designate a "home channel" where the bot sends proactive messages (such as cron job output, reminders, and notifications). There are two ways to set it:

### Using the Slash Command

Type `/sethome` in any Discord channel where the bot is present. That channel becomes the home channel.

### Manual Configuration

Add these to your `~/.hermes/.env`:

```bash
DISCORD_HOME_CHANNEL=123456789012345678
DISCORD_HOME_CHANNEL_NAME="#bot-updates"
```

Replace the ID with the actual channel ID (right-click → Copy Channel ID with Developer Mode on).

## Voice Messages

Hermes Agent supports Discord voice messages:

- **Incoming voice messages** are automatically transcribed using the configured STT provider: local `faster-whisper` (no key), Groq Whisper (`GROQ_API_KEY`), or OpenAI Whisper (`VOICE_TOOLS_OPENAI_KEY`).
- **Text-to-speech**: Use `/voice tts` to have the bot send spoken audio responses alongside text replies, or `/voice memo` for a short spoken summary after each one.
- **Discord voice channels**: Hermes can also join a voice channel, listen to users speaking, and talk back in the channel.

For the full setup and operational guide, see:
- [Voice Mode](../features/voice-mode.md)
- [Use Voice Mode with Hermes](../../guides/use-voice-mode-with-hermes.md)

### Voice Channel Audio Effects (ambient + verbal acks)

When the bot is in a voice channel, you can give it a more conversational feel: a short verbal acknowledgement ("let me look into that") before it starts working, and a subtle ambient "thinking" bed that plays underneath while tools run — the speech ducks the ambient down and swells it back when finished, similar to Grok voice mode.

discord.py plays only one audio stream per connection, so Hermes installs a software mixer on the outgoing stream that sums an ambient loop, acknowledgements, and TTS replies into that single stream — they overlap instead of cutting each other off.

This is **off by default**. Enable it in `config.yaml`:

```yaml
discord:
  voice_fx:
    enabled: true          # master switch
    ambient_enabled: true  # idle "thinking" bed while tools run
    ambient_path: ""       # custom loop file (any audio format); "" = built-in synthesised pad
    ambient_gain: 0.18     # idle bed loudness (0.0–1.0)
    duck_gain: 0.06        # ambient loudness while the bot is speaking
    speech_gain: 1.0       # TTS / acknowledgement loudness
    ack_enabled: true      # speak a short phrase before the first tool call of a turn
    ack_delay_seconds: 1.5 # ...once that tool has run this long (0 = at once)
    ack_phrases:           # picked at random; set to [] to disable the spoken ack
      - "Let me look into that."
      - "One moment."
      - "Checking on that now."
    progress_lines_enabled: true  # speak short mid-turn commentary ("Checking the logs.")
    speech_gap_seconds: 1.0       # silence between consecutive spoken items, a cut one included; 0 = off
    heard_cue: true               # a short tick when the call takes your utterance
```

Notes:
- After `voice_channel_inactivity_timeout_seconds` of silence in the call the bot checks in out loud with a short line ("Still there?", "Anybody here?", "I feel ghosted."), never the same one twice in a row, and does it again after each further silent interval; it leaves after `voice_channel_inactivity_cycles` intervals (default 300 seconds and 3: check-ins at 5 and 10 minutes, leave at 15). Anyone speaking, or the bot replying, restarts the count; a check-in does not. A check-in is skipped, keeping the schedule, while the bot is already speaking or someone is talking, and it is never posted to the text channel. `voice_channel_inactivity_cycles: 1` leaves at the first interval with no check-in, as before. Under `/voice off` the bot neither checks in nor leaves.
- Set `voice_channel_inactivity_timeout_seconds: 0` if you want the bot to remain in the voice channel until an explicit `/voice leave` or manual disconnect, with no check-ins.
- `voice_playback_timeout_seconds` is a floor, not a hard cap for long TTS. Hermes probes the generated audio duration and waits for `duration + 30s` when that is longer than the configured floor.
- The acknowledgement fires at most once per turn, only when the bot is in a voice channel and the mixer is active. It uses your configured TTS provider. It waits `ack_delay_seconds` (1.5) after the tool call starts and is skipped when the tool finishes or the reply starts first, so a quick answer gets no "On it"; a later, slower tool call in the same turn can still get it. Calls that answer at once never trigger it: `delegate_task` `list`, `stop` and `steer`, `tool_describe` and `tool_search`.
- With `voice_ack_cache: true` (the default), every acknowledgement phrase the bot could say is made ready when it joins a call, in the background, so an acknowledgement plays without waiting on TTS. A phrase that names the model is made ready on first use. Each phrase is synthesized once per voice and kept in the profile's `cache/voice_acks/`, so later calls make no TTS requests for it; changing anything under `tts:` makes new clips, and the folder is safe to delete. Set `voice_ack_cache: false` to synthesize each acknowledgement when it plays, as before. Read when the bot joins a call.
- With the mixer active, short mid-turn commentary the agent writes while it works ("Checking the logs.") is also spoken in the call, on the same provider and voice; one line stands in for the generic acknowledgement. Lines play one at a time in the order written, never over other speech, and wait while someone in the call is talking. Lines not yet spoken are dropped when the reply starts or the turn is interrupted, and a line in progress stops on an interrupt. Commentary over 160 characters, and lines past six in one turn, stay text-only, as do all lines while Grok Voice owns the call. The text still posts to the chat as before. Set `progress_lines_enabled: false` to keep commentary text-only.
- With the mixer active, consecutive spoken items (an acknowledgement, a progress line, the reply) are separated by at least `speech_gap_seconds` of silence, including after an item that was cut off. Speech that starts after a longer pause is not delayed, and Grok Voice keeps its own timing.
- With the mixer active, a short tick (about 80 ms) plays the moment the call takes an utterance from someone allowed to talk to the bot, before any acknowledgement or reply, so you know your turn was heard. It does not lower the ambient bed and does not hold back the next spoken item. Set `heard_cue: false` to turn it off; the setting is read once per call, so the change applies from the next join.
- With the mixer active, the agent is told what the person in the call actually heard: each progress line, acknowledgement and spoken reply is reported as heard in full, cut off (with roughly how far it got), dropped before it was spoken, or text only. The report reaches the model once, on its next request for the same person in that call's chat (with the next tool result mid-turn, otherwise with the next message), as a labeled note apart from the conversation text; the chat display is unchanged. Unheard lines carry their text so the agent can relay what still matters.
- Short slash commands in a spoken reply ("Say `/stop` to cut me off.") are read aloud as "slash stop". File paths, filenames, hashes and IDs stay silent.
- A slash command said in the call (a spoken alias for `/new`, for example) is answered aloud with one short line, the first line of its reply ("Session reset! Starting fresh."), and the full reply still posts to the chat. A reply the model writes for a command (`/new <prompt>`, `/retry`) is spoken in full, and so is the reply `/voice repeat` repeats.
- With the mixer active, a spoken reply to voice input starts playing once its first sentence is synthesized instead of after the whole reply. The rest is synthesized a clip of a few sentences at a time on the same provider and voice, and the clips play back to back without gaps as one utterance (no event acknowledgement plays between them). A one-sentence reply is synthesized whole as before. This sends a few more TTS requests per reply for the same number of characters.
- `ambient_path` accepts any file `ffmpeg` can decode; it's looped seamlessly. Leave it empty to use the built-in synthesised pad (no asset needed).
- All settings live in `config.yaml` (not `.env`) — they're behavioral, not secrets.
- When `voice_fx.enabled` is `false`, voice playback uses the original one-shot path and nothing changes.

### Talking over the bot (barge-in)

With the mixer on, the bot keeps listening while it talks, so you can interrupt it. Once you have
been talking for `voice_barge_in_duck_ms` (200 ms) its voice drops to `voice_barge_in_duck_gain`;
after `voice_barge_in_stop_ms` (600 ms) of continuous speech it stops, and what you say becomes a
normal turn. Speech that ends sooner, such as "mm-hmm" or "yeah", is a backchannel: the bot's
voice returns to full volume and those words are dropped, never answered. A pause longer than
`voice_barge_in_gap_ms` (250 ms) ends a run of speech. This covers the spoken reply, progress
lines and acknowledgements alike, and the agent is told how much of a cut-off reply you heard.

With live transcription on (`voice.streaming_stt`, see "Voice Channel Listening" below), duration alone
never stops the bot: your speech ducks it, and it stops only once the live transcript holds a real
word. Background talk, a laugh, or "mm-hmm", "uh-huh", "yeah", "okay", "right", "sure" or "got it"
only duck it; when that speech ends the bot's voice returns to full volume and nothing you said
becomes a turn. Set `voice_barge_in_needs_words: false` to keep the duration rule.

On open speakers the bot would hear its own voice. Say or type `/voice speakers on` for the current
call: the microphone then closes while the bot talks, as it did before barge-in, so it cannot answer
itself (and cannot be interrupted). `/voice speakers off` reopens it. The setting ends with the call.
The end of the bot's speech still plays from your speakers after it finishes, so in speaker mode the
microphone stays closed `voice_speakers_tail_ms` (800 ms) longer, and anything it then hears that is
mostly what the bot said in the last 20 seconds is dropped as its own echo
(`voice_speakers_drop_echo: false` keeps it). Repeating two or more of the bot's words back to it
word for word ("Tuesday morning") is dropped too while speaker mode is on.

These settings are read when the bot joins a call: edit them, then have it leave and rejoin. Set
`voice_barge_in: false` to keep the microphone closed while the bot talks in every call.

### Results from background work

When work the bot handed off in the background finishes during a call, its spoken result waits
for a pause: the bot must be silent and nobody talking for a moment. Then a short chime plays, the
result is spoken, and its text and any attachment post to the chat as it starts (or after a few
seconds, if the call stays busy, while the speech still waits for the pause). Several results play
one at a time in the order they finished. You can talk over one to stop it, as with any reply. If
the call ends first, results still waiting post as text only, at once, and a reply finished after
the call ended never arrives as an audio file. Set `voice_announcements: false` to speak each result
the moment it arrives, as before. Read when the bot joins a call.

A silence while you wait for an answer is not a pause: once the call takes something you said, a
result waits until the bot's reply to it has finished (a streamed reply counts until it is fully
written, tool calls in between included). Something said that turns out to be noise holds results
for at most 10 seconds, and a request answered only in text for at most 90.

While the conversation is active (someone spoke in the last 90 seconds), a result is offered rather
than read: the bot says one short line ("Separately, your LED rundown is ready. Want it now, or stay
on the game?") and posts the full result to the chat; say yes and it tells you. A result arriving in
a quiet call is read in full, as before. Set `voice_announcement_offers: false` to read every result
in full. Read when the bot joins a call.

Background work the bot started from the call's chat gets one short spoken check-in once it has run
for a minute ("Still working on that in the background."; one line for several due at once). It waits
for at least three seconds of quiet, plays no chime, and is dropped if the work finishes first. Set
`voice_task_check_ins: false` to keep the call silent until the result arrives. Read when the bot
joins a call.

When a tool needs your approval during a call, the bot asks aloud ("I need your approval to write to
AGENTS dot md in the folder notes.") as well as posting the card. Answer by speaking: "approve", "yes",
"agreed", "sure, go ahead", "I approve writing to agents.md", "deny", or "no, put it in notes.md" (the reason
reaches the agent). A question ("what's in it?") is answered right away from the conversation, without
running anything; the request stays open and is asked again after the answer. Anything else you say waits
its turn and the bot asks again, as it does every 30 seconds without an answer. A conditional or partial answer ("approve it if the tests pass", or one file of two) approves
nothing, and "approve" counts only once the request has been read out to its end. A long or hard to
say command is left to the chat (you hear the reason), so it takes "approve", not just "yes".
Spoken answers are understood in English. "Stop" still cancels the turn.
Clarifying questions are read out the same way, with their choices. Both use the spoken
progress-line setting: with `progress_lines_enabled: false` they appear only in the chat.

While the bot is in a call, turns in the call's text chat post no tool-progress messages
(`display.tool_progress`), so the chat does not ding on every tool call: the call's acknowledgement,
spoken progress lines and check-ins already say the bot is working. Replies, attachments and
background results still post, and the chat posts its progress as before once the call ends. Set
`voice_quiet_progress: false` to keep the progress messages. Read when the bot joins a call.

Background work you asked the bot to stop says nothing more: when every task in it was stopped on
request (not by the stall monitor), the reply to its completion plays no chime and no speech in the
call, and posts to the chat only if it carries an attachment. The bot already said it stopped the
work; the completion stays in the conversation for the model.

### Speaking while the model writes

With the mixer on and a streaming TTS provider configured (ElevenLabs, for example), a reply to
voice input starts playing as soon as the model has written its first sentence, instead of after the
whole reply. Commentary the model writes before running a tool is spoken the same way, once (no
separate progress line), and the answer after the tool is a new utterance, so a long tool call
leaves the call quiet in between. You can talk over the streamed speech to stop it, as with any
reply; the rest of that reply is then not spoken, and its text still posts. If synthesis still
needs more than about ten seconds once the model finishes, the rest is cut and the text posts in full.
Memo mode (`/voice memo`), calls without the mixer and calls with Grok Voice keep the
whole-reply path. Set `voice_streamed_speech: false` to synthesize each reply once the model
finishes, as before. Read when the bot joins a call.

The voice provider's software (the ElevenLabs SDK) loads in the background when the bot joins, so the
first reply after a restart does not wait for it.

Approval requests, progress lines and the answers to spoken commands play the same way: as the provider
makes them, not once their audio is complete.

#### When speech sounds choppy

Every stretch of speech in a call leaves one line in `agent.log`:

```text
Voice playback: guild=... kind=streamed-speech played_s=9.2 gaps=1 gap_ms=260 longest_gap_ms=260 gaps_at_s=1.0 late_frames=0 longest_frame_ms=22
```

`gaps` are silences where the audio ran out mid-speech (the voice provider or the model was slower than
playback). `late_frames` are 20 ms frames this machine sent more than 40 ms after the one before (it was
too busy); Python's full garbage collections, a common cause, wait until the speech ends. With both at 0, the audio left the machine whole and was broken up on the way to you.


### Voice Channel Listening

In a voice channel the bot takes what you said once you have been quiet for a moment. How long it waits is `discord.voice_endpoint`, in milliseconds:

```yaml
discord:
  voice_endpoint:
    finished_ms: 700      # you finished a sentence or asked a question
    unclear_ms: 1500      # the bot can't tell
    unfinished_ms: 5000   # you trailed off mid-thought ("and", "um", "the", a comma)
```

With live transcription the bot transcribes each speaker while they talk and picks the wait from how the words so far end: `finished_ms` after a sentence, a question or a command ("check the logs"), `unfinished_ms` while you trail off or have only said a lead-in ("Oh, and one other thing.", "Actually, no.", "Hold on."), `unclear_ms` otherwise. A reply that is only a backchannel ("Mm-hmm.", "Yeah.", "Got it.") is finished, never trailing off. Words you say over the bot, ducking or stopping it, never get the `finished_ms` wait: they wait at least `unclear_ms`, since people who cut in pause to think. The transcript is ready when the wait ends, so a finished question is answered sooner and a pause mid-thought is not cut off. Live transcription follows `voice.streaming_stt`, the same switch as Desktop Voice Chat (default `auto`: on whenever the STT provider has a live wire and credentials, which `openai`, `xai` and `elevenlabs` do); `off` turns it off for both. Only allowed speakers are transcribed live. An utterance whose live session cannot open or fails, or hears nothing, is transcribed from its recording as before.

Without live transcription every utterance waits `unclear_ms`, so raise it if the bot answers while you are still thinking. The settings are read when the bot joins a call; rejoin after changing them. The gateway log has one line per utterance with the class and wait it ended on (no transcript text), and one with its audio length and how loud its first 0.4 s, next 0.4 s and the rest were, in dBFS (no audio is kept): a start about 25 dB below the rest is one live transcription may miss.

With live transcription and an external memory provider that supports it, the memory lookup for your question starts about 0.3 s after you stop talking, while the bot is still checking whether you have finished. If you go on, that lookup is dropped. A turn in a call waits at most 2 s for memory (8 s elsewhere), then answers with what the provider has found by then, or without memories. The first question of a new session has no head start.

If the bot ends your utterance at a pause and you go on before its reply starts playing, the two parts run as one request: the turn on the first part is interrupted and restarts on both, joined, and the interrupted turn neither says nor posts a "send it again" notice. A reply spoken while the model is still writing it counts as started once its first audio plays. The text channel still shows each part as it was heard. This follows `busy_input_mode: interrupt` (the default); under `queue` or `steer` each part is handled as that mode handles any message sent while the bot is busy.

## Forum Channels

Discord forum channels (type 15) don't accept direct messages — every post in a forum must be a thread. Hermes auto-detects forum channels and creates a new thread post whenever it needs to send there, so text replies, TTS, images, voice messages, and file attachments all work without special handling from the agent.

- **Thread name** is derived from the first line of the message (markdown heading prefix stripped, capped at 100 chars). When the message is attachment-only, the filename is used as the fallback thread name.
- **Attachments** ride along on the starter message of the new thread — no separate upload step, no partial sends.
- **One call, one thread**: each forum send creates a new thread. Successive sends to the same forum will therefore produce separate threads.
- **Detection is three-layered**: the channel directory cache first, a process-local probe cache second, and a live `GET /channels/{id}` probe as a last resort (whose result is then memoized for the life of the process).

Refreshing the directory (`/channels refresh` on platforms that expose it, or a gateway restart) populates the cache with any forum channels created after the bot started.

## Troubleshooting

### Bot is online but not responding to messages

**Cause**: Usually Discord auth is failing closed because no access policy is configured. (A disabled Message Content Intent keeps the bot offline instead; see Step 3.)

**Fix**:

1. Go to [Developer Portal](https://discord.com/developers/applications) → your app → Bot → Privileged Gateway Intents → enable **Message Content Intent** → Save Changes.
2. Verify that at least one Discord access policy is configured:

   ```bash
   # recommended: allow specific users
   DISCORD_ALLOWED_USERS=284102345871466496

   # or allow a trusted guild/dev bot to behave like pre-0.18 Discord
   DISCORD_ALLOW_ALL_USERS=true
   ```

3. Restart the gateway:

   ```bash
   hermes gateway restart
   ```

If the gateway log says Discord is connected and REST API checks work, but every inbound message is silent, look for this warning in `~/.hermes/logs/gateway.log`:

```text
No Discord access policy configured; inbound Discord messages will be denied by default.
```

Hermes 0.18 intentionally fails closed on externally reachable adapters. A Discord bot with no `DISCORD_ALLOWED_USERS`, no `DISCORD_ALLOWED_ROLES`, no `DISCORD_ALLOWED_CHANNELS`, and no explicit allow-all flag will connect successfully but deny inbound users before normal message handling.

### "Privileged intents" / `PrivilegedIntentsRequired` error on startup

**Cause**: Hermes requests privileged Gateway Intents that are not enabled for your bot in the Developer Portal. Discord then rejects the WebSocket connection. Hermes always requests **Message Content Intent**. It also requests **Server Members Intent** when your allowlist uses usernames (not numeric IDs) or when `DISCORD_ALLOWED_ROLES` is set. Presence Intent is not required.

**Fix**:

1. Go to [Developer Portal](https://discord.com/developers/applications) → your app → Bot → Privileged Gateway Intents.
2. Enable **Message Content Intent** (required). Enable **Server Members Intent** if you use usernames or role allowlists.
3. Click **Save Changes**, then restart the gateway (`hermes gateway restart`).

The gateway log should name the exact intent(s) Hermes requested. Until they are enabled, Discord will keep rejecting the connection — this is a portal configuration error, not a flaky network issue.

### Bot can't see messages in a specific channel

**Cause**: The bot's role doesn't have permission to view that channel.

**Fix**: In Discord, go to the channel's settings → Permissions → add the bot's role with **View Channel** and **Read Message History** enabled.

### 403 Forbidden errors

**Cause**: The bot is missing required permissions.

**Fix**: Re-invite the bot with the correct permissions using the URL from Step 5, or manually adjust the bot's role permissions in Server Settings → Roles.

If `/thread` reports Discord error `50001` (`Missing Access`), verify the bot's
effective permissions in the parent channel. It needs **View Channel**, **Send
Messages**, **Create Public Threads**, and **Send Messages in Threads**. Check
the parent category and channel-specific permission overrides as well: an
explicit deny there can override permissions granted by the server role.

### Bot is offline

**Cause**: The Hermes gateway isn't running, or the token is incorrect.

**Fix**: Check that `hermes gateway` is running. Verify `DISCORD_BOT_TOKEN` in your `.env` file. If you recently reset the token, update it.

### "User not allowed" / Bot ignores you

**Cause**: Your User ID isn't in `DISCORD_ALLOWED_USERS`.

**Fix**: Add your User ID to `DISCORD_ALLOWED_USERS` in `~/.hermes/.env` and restart the gateway.

### People in the same channel are sharing context unexpectedly

**Cause**: `group_sessions_per_user` is disabled, or the platform cannot provide a user ID for the messages in that context.

**Fix**: Set this in `~/.hermes/config.yaml` and restart the gateway:

```yaml
group_sessions_per_user: true
```

If you intentionally want a shared room conversation, leave it off — just expect shared transcript history and shared interrupt behavior.

## Security

:::warning
Use `DISCORD_ALLOWED_USERS`, `DISCORD_ALLOWED_ROLES`, or approved Hermes pairings to authorize trusted users. Without these, access is denied unless an explicit allow-all setting or a validated guild channel allowlist grants access. Only authorize people you trust; authorized users have full access to the agent's capabilities, including tool use and system access.
:::

### Role-Based Access Control

For servers where access is managed by roles instead of individual user lists (moderator teams, support staff, internal tooling), use `DISCORD_ALLOWED_ROLES`, a comma-separated list of role IDs. A member with an allowed role in the originating guild is authorized. DM role authorization uses the separately configured trusted guild described below.

```bash
# ~/.hermes/.env — works alongside or instead of DISCORD_ALLOWED_USERS
DISCORD_ALLOWED_ROLES=987654321098765432,876543210987654321
```

Semantics:

- **OR with user allowlist.** A user is authorized if their ID is in `DISCORD_ALLOWED_USERS` **or** they have an allowed role in the guild checked for that interaction, as described below.
- **Server Members Intent auto-enabled.** When `DISCORD_ALLOWED_ROLES` is set, the bot enables the Members intent on connect — required for Discord to send role information with member records.
- **Role IDs, not names.** Grab them from Discord: **User Settings → Advanced → Developer Mode ON**, then right-click any role → **Copy Role ID**.
- **Guild-scoped checks.** Server messages and slash commands check roles only in the guild where they originated, never in other mutual guilds.
- **DM role authorization is opt-in.** By default, roles do not authorize DMs. Set `discord.dm_role_auth_guild` in `config.yaml` to one trusted guild ID to check the DM sender's membership and allowed roles there. Hermes does not scan other mutual guilds. Explicit user allowlist entries and approved Hermes pairings authorize independently of this setting.

```yaml
discord:
  dm_role_auth_guild: "123456789012345678"
```

This is the preferred pattern when the moderation team churns — new moderators get access the moment the role is granted, with no `.env` edit or gateway restart.

**Editing the lists in `config.yaml` takes effect on the next message.** `discord.allowed_roles`, `discord.allow_from` and the channel lists are re-read when `config.yaml` changes, with no gateway restart: a role or user you remove is refused from their next message, slash command or button click. This holds for every agent a multiplexed gateway (`gateway.multiplex_profiles`) serves, including the host agent it was started with. A value set in `.env` or an external secret source still wins over `config.yaml`; one only inherited from the gateway's process environment does not. Adding the *first* role or username to a bot connected without the Server Members intent still needs a restart, because the intent is chosen at connect. A username added later is matched only after the next reconnect resolves it to an ID.

### Mention Control

By default, Hermes blocks the bot from pinging `@everyone`, `@here`, and role mentions, even if its reply contains those tokens. This prevents a poorly-worded prompt or echoed user content from spamming a whole server. Individual `@user` pings and reply-reference pings (the little "replying to…" chip) stay enabled so normal conversation still works.

You can relax these defaults via either env vars or `config.yaml`:

```yaml
# ~/.hermes/config.yaml
discord:
  allow_mentions:
    everyone: false      # allow the bot to ping @everyone / @here
    roles: false         # allow the bot to ping @role mentions
    users: true          # allow the bot to ping individual @users
    replied_user: true   # ping the author when replying to their message
```

```bash
# ~/.hermes/.env — env vars win over config.yaml
DISCORD_ALLOW_MENTION_EVERYONE=false
DISCORD_ALLOW_MENTION_ROLES=false
DISCORD_ALLOW_MENTION_USERS=true
DISCORD_ALLOW_MENTION_REPLIED_USER=true
```

:::tip
Leave `everyone` and `roles` at `false` unless you know exactly why you need them. It is very easy for an LLM to produce the string `@everyone` inside a normal-looking response; without this protection, that would notify every member of your server.
:::

For more information on securing your Hermes Agent deployment, see the [Security Guide](../security.md).


