# Pebble

> A personal AI assistant that can run from a local CLI or a Telegram Gateway, with local memory, tool use, resumable conversations, scheduled tasks, and background work.

Pebble is a small personal agent assistant. It calls DeepSeek through the Anthropic-compatible API and stores conversations, memory, skills, scheduled tasks, and runtime state in a local `.pebble/` workspace.

The project currently has two runtime entrypoints:

- `cli`: local terminal interaction.
- `gateway`: starts the Telegram Bot Gateway.

The project is intentionally compact. Most of the core logic lives in `main.py`, so the full Agent loop, tool boundary, session storage, and Telegram integration can be read in one place.

## Core Capabilities

- Default personal assistant: `Pebble`.
- Route `/research <query>` to the research agent, `Scout`.
- Tools for shell commands, file read/write/edit, directory listing, workspace search, web search, web fetch, local memory, cron, and background tasks.
- Persist sessions as JSONL under `.pebble/sessions/`.
- Store user-readable conversation archives under `.pebble/conversations/`.
- Store long-term memory under `.pebble/memory/`.
- Load local skills from `.pebble/skills/`.
- Run heartbeat prompts and saved cron jobs.
- Require approval for unsafe shell commands.
- Restrict Telegram Gateway access to one user with `TELEGRAM_OWNER_ID`.

## Requirements

Before running Pebble, prepare:

- Python `>=3.14`
- [`uv`](https://docs.astral.sh/uv/)
- DeepSeek API Key
- Telegram Bot Token, only required for `gateway` mode
- Telegram numeric user ID, recommended for restricting the bot to your own account

## Quick Start

If you already know Python projects and Telegram bots, the shortest path is:

```bash
uv sync
cp .env.example .env
# edit .env
uv run python main.py cli
```

Start the Telegram Gateway:

```bash
uv run python main.py gateway
```

For a strict step-by-step setup, continue with the full configuration flow below.

## Step-by-Step Configuration

### 1. Install Dependencies

This project uses `uv` for dependency management:

```bash
uv sync
```

This installs dependencies from `pyproject.toml` and `uv.lock`, and creates the local `.venv/`.

### 2. Create `.env`

Create `.env` in the project root:

```bash
cp .env.example .env
```

Recommended content:

```env
DEEPSEEK_API_KEY=your_deepseek_api_key
DEEPSEEK_MODEL=deepseek-v4-flash
PEBBLE_TIMEZONE=Asia/Shanghai

# Required only for gateway mode
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
TELEGRAM_OWNER_ID=your_numeric_telegram_user_id
```

### 3. Understand Each Config Item

- `DEEPSEEK_API_KEY`
  DeepSeek API Key. Pebble must be able to read this variable on startup.

- `DEEPSEEK_MODEL`
  Model name. Defaults to `deepseek-v4-flash` when unset.

- `PEBBLE_TIMEZONE`
  Timezone used for local runtime context and scheduled tasks. Defaults to `Asia/Shanghai`.

- `TELEGRAM_BOT_TOKEN`
  Telegram Bot Token. Required only when running `uv run python main.py gateway`.

- `TELEGRAM_OWNER_ID`
  Your Telegram numeric user ID. When set, the Gateway only responds to this user. When unset, the bot does not enforce owner filtering.

### 4. Create a Telegram Bot and Get the Bot Token

Skip this step if you only use CLI mode.

To use the Telegram Gateway, create a bot through `@BotFather`:

1. Open Telegram and search for `@BotFather`.
2. Start a chat and send:

```text
/newbot
```

3. Enter the bot display name when prompted.
4. Enter the bot username when prompted.

The username must end with `bot`, for example:

```text
my_pebble_bot
```

After creation, BotFather returns an HTTP API token that looks like:

```text
123456789:AAExampleYourTelegramBotToken
```

Put it into `.env`:

```env
TELEGRAM_BOT_TOKEN=123456789:AAExampleYourTelegramBotToken
```

### 5. Find Your Telegram Numeric User ID

`TELEGRAM_OWNER_ID` restricts the bot to your own account. The most reliable way to get it is Telegram's official Bot API `getUpdates` endpoint.

First, send a message to your new bot in Telegram:

```text
/start
```

Then run this in your terminal:

```bash
curl "https://api.telegram.org/bot<YourBotToken>/getUpdates"
```

Replace `<YourBotToken>` with the real token returned by BotFather.

In the returned JSON, find a section like this:

```json
"from": {
  "id": 123456789
}
```

The value `123456789` is your Telegram numeric user ID. Put it into `.env`:

```env
TELEGRAM_OWNER_ID=123456789
```

If `getUpdates` does not return your message, check:

- Whether you have sent at least one message to the bot.
- Whether another process is already running with the same bot token.
- Whether you ran `getUpdates` before starting the Pebble Gateway.

### 6. Start CLI

CLI mode only needs `DEEPSEEK_API_KEY`; Telegram config is not required:

```bash
uv run python main.py cli
```

On success, you should see something like:

```text
Pebble
  Agents: Pebble, Scout
  Workspace: .pebble
  Commands: /help, /sessions, ...
You:
```

Start with:

```text
/help
```

Then enter a normal message to verify the assistant.

## 7. Start Telegram Gateway

Make sure `.env` contains:

```env
DEEPSEEK_API_KEY=...
TELEGRAM_BOT_TOKEN=...
TELEGRAM_OWNER_ID=...
```

Then start:

```bash
uv run python main.py gateway
```

Open Telegram and send this to your bot:

```text
/start
```

If configured correctly, the bot replies:

```text
Pebble is awake.

Use /help to see available commands.
```

### 8. Confirm Runtime Files Were Created

On first startup, Pebble creates `.pebble/` in the current directory:

```text
.pebble/
  sessions/
  conversations/
  memory/
  skills/
  cron/
  background/
  HEARTBEAT.md
  heartbeat.json
  exec-approvals.json
```

These are local runtime files and should not be committed to a public repository.

## Usage

### Basic Commands

Both CLI and Telegram Gateway support:

```text
/help                Show help
/new                 Start a new session
/clear               Clear current session
/sessions            List local sessions
/conversations       List resumable conversations
/resume <id>         Resume a conversation
/heartbeat           Show heartbeat status
/heartbeat_set <interval> <task>
                     Configure heartbeat
/heartbeat_clear     Disable heartbeat
/trigger             Run heartbeat now
/skills              List installed skills
/skill <name> [text] Use an installed skill
/memory <query>      Search local memory
/research <query>    Ask the research agent
```

CLI also supports:

```text
/quit
/exit
/q
```

Telegram Gateway also supports:

```text
/start
/approve
/deny
```

### Normal Conversation

You can enter natural language and ask Pebble to:

- Answer questions.
- Read or modify files inside the `.pebble/` workspace.
- Remember long-term information.
- Search local memory.
- Search or fetch web pages.
- Create heartbeat or cron tasks.
- Start background tasks.

### Memory System

Pebble's local memory mainly consists of:

1. `.pebble/sessions/*.jsonl`
   Stores model context and tool-call messages for session continuation.

2. `.pebble/memory/*.md`
   Stores long-term memory files.

3. `.pebble/conversations/YYYY-MM-DD.md`
   Stores user-readable conversation archives.

### Heartbeat

Heartbeat is a periodically executed prompt. Configure it with:

```text
/heartbeat_set 30 Review recent memory every 30 minutes and remind me what to do next
```

Supported interval formats:

```text
10s
5m
30
```

A number without a unit is treated as minutes.

Check status:

```text
/heartbeat
```

Run manually:

```text
/trigger
```

Disable:

```text
/heartbeat_clear
```

### Cron and Background Tasks

Cron and background tasks are Agent tools, not standalone commands. Ask Pebble in natural language and let it call the tools, for example:

```text
Remind me to plan my day every day at 09:00.
```

Or:

```text
Put this longer research task in the background and tell me the result when it finishes.
```

## Project Structure

```text
main.py          Agent loop, tools, sessions, CLI, Telegram Gateway, scheduling
pyproject.toml   Project metadata and dependencies
uv.lock          Locked dependency versions
.env.example     Environment variable template
README.md        project documentation
```
