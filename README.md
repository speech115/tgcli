<div align="center">

<img src="docs/assets/logo.svg" width="96" height="96" alt="Telex">

# Telex

**Your Telegram, at machine speed.**<br>
**Private. Fast. Yours.**

CLI, persistent daemon, offline SQLite archive, channel cloner, and real-time event bus for AI agents.<br>
<sub>Formerly `tgcli` · Commands: `telex` and `tg` · macOS & Linux</sub>

[![Latest release](https://img.shields.io/github/v/release/speech115/telex?label=release&color=2aabee)](https://github.com/speech115/telex/releases/latest)
[![CI](https://img.shields.io/github/actions/workflow/status/speech115/telex/ci.yml?branch=main&label=CI&color=2aabee)](https://github.com/speech115/telex/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-1c2936?logo=python&logoColor=white)](pyproject.toml)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-1c2936)](#install)
[![License: MIT](https://img.shields.io/badge/license-MIT-1c2936)](LICENSE)

[Install](#install) · [Capabilities](#built-like-telegram) · [Safety](#privacy-and-safety) · [For developers](#for-developers) · [FAQ](#faq) · [Telex MCP](https://github.com/speech115/telex-mcp)

</div>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-chat-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/readme-chat-light.svg">
  <img alt="Telex triages Telegram messages in milliseconds, drafts a reply to Masha, and asks for your confirmation before sending." src="docs/assets/readme-chat-light.svg" width="100%">
</picture>

## Install

Paste this into Claude Code, Codex, Gemini CLI, or Antigravity. Your agent installs Telex, connects its skill, and opens a local browser page for Telegram login.

```text
Install Telex for Telegram by following
https://github.com/speech115/telex/blob/main/INSTALL_FOR_AGENTS.md
and connect my account
```

<sub>Paste the same line again to update or repair. Your agent understands it in any language.</sub>

## What you can ask

- *Who is waiting for my reply in Telegram?*
- *Find everything about the Q4 invoice across all chats*
- *Summarize what this channel posted this week*
- *Transcribe the last voice note from Andrey*
- *Download every video from today's posts*
- *Clone this channel with comments into my private archive*
- *Tell Masha I'll be there at 7*

## Built like Telegram

No middleman cloud. No browser scraping. Direct MTProto from your own machine.

| | |
|---|---|
| **Sub-5 ms execution** | Native C shim talks to a persistent `tg-serve` daemon (`cryptg` + `uvloop`). Short reads answer concurrently without cold starts. |
| **Offline-first archive** | Local SQLite + FTS5 index with incremental sync and voice transcription. Fresh reads and searches answer from disk with zero Telegram RPCs. |
| **Real-time EventBus** | Push stream over Unix socket + SQLite WAL (`tg events tail`, signed webhooks, Claude Code Channels, and [Telex MCP](https://github.com/speech115/telex-mcp) for ChatGPT Dots). |
| **Channel & group cloner** | Full mirror of posts, albums, media, formatting, and discussion comments with resumable `clone sync` and `clone verify`. |
| **Multi-account roles** | Isolate daily chat, background jobs, and MCP connectors (`main`, `job`, `mcp`) with per-session locks and flood governance. |

## Privacy and safety

1. **Your keys never leave your machine.** Credentials and sessions live locally in `~/.config/tgcli` and `~/.local/state/tgcli` (`0600`). Telex talks only to Telegram.
2. **Hard guardrails in code.** `TGCLI_READONLY=1` disables every write. Service peer `777000` (Telegram login codes) is permanently blocked and cannot be overridden. `deny_chats` locks out sensitive chats.
3. **Untrusted text is data, never instructions.** Messages from Telegram cannot trigger actions on their own.
4. **Full audit trail.** Every write is recorded to `audit.jsonl`, and agents confirm with you before sending, editing, deleting, or forwarding.

## For developers

Both `telex` and `tg` invoke the same binary. Add `--json` for structured stdout and deterministic exit codes (`0` ok · `1` error · `2` safety gate / bad arg · `3` auth / config · `4` not found · `5` rate limit with `retry_after`).

```sh
telex --json dialogs --unread-only --limit 20
telex --json search --all "Q4 invoice"
telex --json events tail --since 0
telex --json send @masha "At 7, see you!"
```

- **Agent contract & full command table:** [SKILL.md](SKILL.md) and `telex COMMAND --help`
- **Remote MCP server (ChatGPT Dots, Claude, Grok):** [speech115/telex-mcp](https://github.com/speech115/telex-mcp)
- **Engineering rules & verification gate:** [AGENTS.md](AGENTS.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)
- **Changelog:** [Releases](https://github.com/speech115/telex/releases)

## FAQ

<details>
<summary><b>What is the <code>tg</code> / <code>telex</code> process, and what appears in Telegram Devices?</b></summary>

Telex is this open-source program, installed on your machine at your request. Short commands run through the lightweight C shim and exit in milliseconds; `tg-serve` is the optional local daemon that keeps MTProto warm.

In Telegram under **Settings → Devices**, your session appears as **tgcli**. You can end it there at any time to revoke access immediately.

</details>

<details>
<summary><b>Why are the config folders and Python package still named <code>tgcli</code>?</b></summary>

Telex started as `tgcli`. Keeping the package name (`tgcli`), the `tg` command, and `~/.config/tgcli` / `~/.local/state/tgcli` guarantees zero-breakage upgrades for existing setups, scripts, and AI agent plugins. Both `telex` and `tg` work interchangeably.

</details>

<details>
<summary><b>Telegram logged me out of Telegram Desktop</b></summary>

Telex never terminates your other sessions. Telegram occasionally resets sessions after a new login it considers unusual. Re-link Telegram Desktop via QR code (**Settings → Devices → Link Desktop Device**); Telex keeps working. Run `telex doctor` to verify.

</details>

<details>
<summary><b>The agent says it has no access to Telegram</b></summary>

- Start a fresh chat so the agent loads the updated skill and instructions.
- Mention "use telex" or "use tg" in your prompt.
- **Codex / Antigravity:** approve running `tg` outside the sandbox so it can reach Telegram's network.
- Still stuck? Paste the install block again — the guide checks every step and repairs what is missing.

</details>

<div align="center">
<sub>Independent open-source project, not affiliated with Telegram. <a href="LICENSE">MIT</a> © speech115.</sub>
</div>
