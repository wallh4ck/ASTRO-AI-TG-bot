<div align="center">
  <img src="https://capsule-render.vercel.app/api?type=soft&color=0:0d1117,100:0a2540&height=230&section=header&text=ASTRO&fontSize=86&fontColor=ffffff&animation=fadeIn&fontAlignY=40&desc=TELEGRAM%20LLM%20AGENT%20WITH%20ISOLATED%20VM%20SANDBOX&descSize=19&descAlignY=63&descColor=79c0ff" alt="ASTRO — Telegram LLM agent with isolated VM sandbox" width="100%" />

  <p>
    <strong>An LLM agent that lives in your Telegram — and works inside a VM.</strong><br />
    <sub>Multi-provider, self-hosted, one-script install. Your keys never leave the machine.</sub>
  </p>

  <img src="https://img.shields.io/badge/VERSION-0.1.0-0d1117?style=for-the-badge&labelColor=161b22&color=0a2540" alt="Version 0.1.0" />
  <img src="https://img.shields.io/badge/PLATFORM-ALPINE%20%2B%20DEBIAN%20%2B%20MACOS-0d1117?style=for-the-badge&labelColor=161b22&color=0a2540" alt="Alpine, Debian, macOS" />
  <img src="https://img.shields.io/badge/PYTHON-3.12%2B-0d1117?style=for-the-badge&logo=python&logoColor=79c0ff&labelColor=161b22" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/LICENSE-MIT-0d1117?style=for-the-badge&labelColor=161b22&color=0a2540" alt="MIT" />

  <br /><br />

  <a href="#meet-astro"><strong>Meet ASTRO</strong></a>
  &nbsp;·&nbsp;
  <a href="#features"><strong>Features</strong></a>
  &nbsp;·&nbsp;
  <a href="#install"><strong>Install</strong></a>
  &nbsp;·&nbsp;
  <a href="#commands"><strong>Commands</strong></a>
  &nbsp;·&nbsp;
  <a href="#security-model"><strong>Security model</strong></a>
  &nbsp;·&nbsp;
  <a href="#roadmap"><strong>Roadmap</strong></a>
  &nbsp;·&nbsp;
  <a href="https://github.com/wallh4ck/ASTRO-AI-TG-bot/issues"><strong>Issues</strong></a>
</div>

<br />

## Meet ASTRO

**ASTRO** is an open-source Telegram bot that turns an LLM into a working agent: it runs shell commands, reads and writes files, explores a workspace — and does all of it **inside an isolated virtual machine** on your host. Or, at your explicit choice, directly on the host ("native" mode) for machines too weak for VMs.

```
╭──────────────────────────╮
│· ✦ ▐█▜█▜█▌ ✦ ·  ASTRO AI │
│──  ▐█████▌  ──  /help    │
╰──────────────────────────╯
```

While the model thinks, the chat shows a live animated placeholder — `· Orbiting…` → `✧` → `✦` — and every answer lands with a signature quote footer:

> Astro RnD / claude-haiku-5.6 / 42 t/s

Sessions are wipe-and-resume: `/new` clears the whole chat (your messages included) and shows a fresh mascot card, keeping the old context reachable through `/resume`. `/compact` squeezes history into a summary and starts clean. Model replies and command noise are ephemeral — the chat stays readable by design.

## Features

| Feature | Details |
| :--- | :--- |
| **Multi-provider** | Claude, OpenAI, Gemini, OpenRouter, DeepSeek, xAI, llama.cpp, any OpenAI-compatible endpoint, custom presets — API keys entered in a private chat, message deleted right after |
| **Auto model lists** | `/models` fetches and paginates the provider's live model catalog; pick by number or `/model <id> [low\|medium\|high]` |
| **Reasoning effort** | low / medium / high maps to each provider's native thinking controls (Anthropic thinking budget, OpenAI reasoning effort, Gemini thinkingBudget) |
| **Isolated sandbox** | Per-chat QEMU/KVM VM (qcow2 overlay + cloud-init + SSH bridge) or Lima VM on macOS — no host mounts, tool paths confined to `/workspace` |
| **Native mode** | Direct host access for weak machines — single-user only, gated behind an explicit `I UNDERSTAND` confirmation |
| **Sessions** | `/new` wipe-and-archive, `/resume`, `/rename`, `/delete`, `/compact` with LLM summary, `/init` writes an auto-included `ASTRO.md` |
| **Agent loop** | Model-driven tool calls (shell, read/write/list files, mkdir) with 20-iteration and 10-minute caps, timeouts, output truncation, `/cancel` that kills process groups |
| **Groups** | Answers only @mentions from allowlisted users; model and history shared per chat; destructive commands admin-only; key entry blocked in groups |
| **Ephemeral UX** | Command + reply auto-delete after 3s; session card edits in place when model/effort change |
| **One-script install** | Alpine/OpenRC, Debian/systemd, macOS/launchd; bot token prompted and validated live; first-run `/start <code>` pairing; runs as unprivileged user, never root |
| **No buttons** | Everything is plain commands and numbered lists — no inline keyboards |

## Install

```sh
git clone https://github.com/wallh4ck/ASTRO-AI-TG-bot.git
cd ASTRO-AI-TG-bot
./install.sh
```

The installer asks for everything interactively:

1. **Telegram bot token** — create a bot with [@BotFather](https://t.me/BotFather), paste it when asked (hidden input, validated live, never logged)
2. **Admin** — your numeric Telegram ID, or skip and claim ownership later with `/start <code>` (one-time code printed by the installer)
3. **Sandbox backend** — `qemu` (isolated VM, recommended), `lima` (macOS), or `native` (direct host access — read the [security model](#security-model) first)
4. VM resources and install paths (defaults are fine)

Uninstall keeps your config and data unless you type `DELETE EVERYTHING`.

## Commands

```
setup     /login /logout /providers /models /models refresh /model <id> [effort]
sessions  /new /clear /sessions /resume <id> /rename /delete /init /compact
agent     /cancel /retry /usage /status /effort /help
sandbox   /sandbox [status|stop|restart|reset]
```

## Security model

- **qemu / lima**: every chat gets its own VM. No host directories are mounted, provider API keys never enter the VM, tool paths are confined to `/workspace`, commands have timeouts and output caps, idle VMs stop after 30 minutes. A VM is a strong boundary — but not a guarantee against hypervisor exploits.
- **native**: the model executes commands directly on your host as the unprivileged `astro-tg` user. Prompt injection can do anything that user can. The secrets file, database and config are blacklisted from all tools, the subprocess environment is scrubbed — but arbitrary shell cannot be fully filtered. Single-user installs only.
- **Credentials**: API keys live in a `0600` secrets file, never in SQLite, never in logs (a redacting formatter covers tracebacks too), never in command arguments. Key messages in Telegram are deleted immediately after processing.
- **Access**: numeric-ID allowlist only; unknown users are ignored silently.

## Roadmap

| Status | Item |
| :--- | :--- |
| ✅ | Core bot, providers, sessions, agent loop, sandboxes (qemu/lima/native), installer, group mode |
| 🔜 | Telegram file attachments in/out, `apply_patch` tool, encrypted secrets backend, Fedora/Arch support |
| 🔜 | Firecracker microVM backend, model-cost tracking |

## Development

```sh
uv venv --python 3.12 .venv && . .venv/bin/activate
uv pip install -e ".[dev]"
pytest            # 267 tests, no network or hypervisor required
ruff check .
```

## License

MIT — see [LICENSE](LICENSE). ASTRO is an independent open-source implementation and is not affiliated with Telegram, Anthropic, OpenAI, Google or any provider.
