# ASTRO TG

Open-source Telegram LLM agent bot that runs its tools (shell, file
operations) inside an **isolated virtual machine** — or, at your explicit
choice, directly on the host ("native" mode).

✦ multi-provider: Claude, OpenAI, Gemini, OpenRouter, DeepSeek, xAI,
  llama.cpp, any OpenAI-compatible endpoint, custom presets
✦ model lists fetched automatically (`/models`)
✦ sessions: `/new`, `/clear`, `/resume`, `/compact`, `/init`
✦ group support: answers only @mentions, model/session shared per chat
✦ reasoning effort control: `/model <id> [low|medium|high]`
✦ install script: Alpine/OpenRC, Debian/systemd, macOS/launchd
✦ no inline buttons — plain commands only

```
╭──────────────────────────╮
│· ✦ ▐█▜█▜█▌ ✦ ·  ASTRO AI │
│──  ▐█████▌  ──  /help    │
╰──────────────────────────╯
```

## Install

```sh
git clone <repo> && cd astro-tg
./install.sh
```

The installer asks for everything it needs interactively:

1. **Telegram bot token** — create a bot with [@BotFather](https://t.me/BotFather),
   paste the token when asked (hidden input, validated live; the token never
   appears in logs or command arguments).
2. **Admin** — your numeric Telegram ID, or skip it and claim ownership later
   by sending `/start <code>` to the bot (the installer prints a one-time code).
3. **Sandbox backend**:
   - `qemu` — isolated VM per chat (default; needs KVM for good performance)
   - `lima` — macOS VM backend (Virtualization.framework)
   - `native` — **direct host access, no VM**: the model can run any command
     on the machine as the `astro-tg` user. Single-user installs only,
     requires typing `I UNDERSTAND` at the warning.
4. VM resources (qemu/lima only), install paths.

Supported first-class: Alpine (OpenRC), Debian/Ubuntu (systemd), macOS
(launchd). The bot runs as an unprivileged `astro-tg` user, never root.

Uninstall: `./uninstall.sh` (keeps config/state unless you type
`DELETE EVERYTHING`).

## Usage

Connect a provider in a **private chat** with the bot (API keys are never
entered in groups — everyone would see them):

```
/login          → numbered provider list → pick by number
                  → send the API key as your next message
                  (the message is deleted right after processing)
/models         → pick a model (auto-fetched list, pages)
/model <id> [low|medium|high]   → set model + reasoning effort
```

Then just talk. While thinking, the bot shows an animated placeholder
(`· Orbiting…` → `✧` → `✦`), and each answer ends with a quote footer:

> Astro RnD / claude-haiku-5.6 / 42 t/s

### Commands

```
setup     /login /logout /providers /models /models refresh /model <id> [effort]
sessions  /new /clear /sessions /resume <id> /rename /delete /init /compact
agent     /cancel /retry /usage /status /effort /help
sandbox   /sandbox [status|stop|restart|reset]
```

`/new` — archive the session (resumable), wipe the chat, show the mascot
card. `/clear` — same, but context discarded. `/compact` — summarize the
context, wipe the chat, start fresh from the summary. `/init` — the agent
explores the workspace and writes `ASTRO.md` (auto-included in every
request afterwards).

### Groups

Add the bot to a group. It only reacts to @mentions from allowlisted users
(`@astro_bot write a haiku`). Model and history are shared by the whole
chat; `/model <id> [effort]` sets them; destructive commands (`/new`,
`/clear`, `/compact`) are admin-only. Disable with `chats.groups_enabled
= false`.

## Security model

Read this before choosing `native`.

- **qemu/lima**: every chat gets its own VM (qcow2 overlay / Lima instance).
  No host directories are mounted. Provider API keys never enter the VM.
  Tool paths are confined to `/workspace`; `..` and absolute paths are
  rejected. Commands have timeouts and output caps. Idle VMs stop after 30
  minutes (disk kept). A VM is a strong boundary but not a guarantee against
  hypervisor exploits.
- **native**: the model executes commands **directly on your host** as the
  `astro-tg` user. A prompt-injected instruction can read/modify anything
  that user can, and exfiltrate data over the network. Timeouts and output
  caps still apply, filesystem access is unrestricted. Use only on machines
  you fully trust the model with, single-user.
- API keys live in `/etc/astro-tg/secrets.json` (mode 0600, not encrypted —
  consider full-disk encryption). Keys are never written to SQLite, never
  logged, never passed as command arguments, and key messages in Telegram
  are deleted after processing.
- Access is allowlist-only (numeric Telegram IDs). Unknown users are ignored
  silently.

## Configuration

Main config: `/etc/astro-tg/astro-tg.toml` (macOS: `~/Library/Application
Support/ASTRO TG/`). See `config.example.toml` for every option.

State: `/var/lib/astro-tg` (SQLite in WAL mode, workspaces, VM overlays,
base images).

## Development

```sh
uv venv --python 3.12 .venv && . .venv/bin/activate
uv pip install -e ".[dev]"
pytest            # 205 tests, no network/hypervisor required
ruff check .
cp config.example.toml astro-tg.toml   # edit admin_ids
echo '{"telegram_bot_token": "..."}' > secrets.json && chmod 600 secrets.json
astro-tg run
```

## License

MIT — see [LICENSE](LICENSE). ASTRO TG is an independent open-source
implementation, not affiliated with Telegram, Anthropic, OpenAI, Google or
any provider.
