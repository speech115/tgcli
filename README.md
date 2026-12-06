<div align="center">

<img src="docs/assets/logo.svg" width="84" height="84" alt="Telex">

# Telex

Connect your Telegram account to Claude Code, Codex, Gemini CLI, or Antigravity.<br>
Runs on your Mac or Linux machine. Nothing is sent until you confirm.

<sub>Formerly `tgcli` · commands `telex` and `tg`</sub>

[![Latest release](https://img.shields.io/github/v/release/speech115/telex?label=release&color=2aabee)](https://github.com/speech115/telex/releases/latest)
[![CI](https://img.shields.io/github/actions/workflow/status/speech115/telex/ci.yml?branch=main&label=CI&color=2aabee)](https://github.com/speech115/telex/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-1c2936)](LICENSE)

[Install](#install) · [What you can ask](#what-you-can-ask) · [How it works](#how-it-works) · [Privacy](#privacy) · [FAQ](#faq) · [Developers](#for-developers) · [Telex MCP](https://github.com/speech115/telex-mcp)

</div>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/telex-hero-dark.jpg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/telex-hero-light.jpg">
  <img alt="Telex — a minimalist teletype feeding a white paper ribbon that folds into a Telegram paper airplane" src="docs/assets/telex-hero-light.jpg" width="100%">
</picture>

## Install

Paste this into your AI assistant. It installs Telex, connects the skill, and opens a local browser page where you scan a QR code in Telegram.

```text
Install Telex for Telegram by following
https://github.com/speech115/telex/blob/main/INSTALL_FOR_AGENTS.md
and connect my account
```

<sub>Paste the same line again to update or repair the installation.</sub>

## What you can ask

- Who is waiting for my reply in Telegram?
- Find what we agreed on about the October invoice
- Transcribe Andrey's last voice message
- Summarize what this channel posted this week
- Download the videos from today's posts
- Clone this channel with its comments into a private copy
- Tell Masha I'll be there at 7

## How it works

- **One warm connection.** A local `tg-serve` process keeps your Telegram session open so reads and searches answer in milliseconds instead of reconnecting on every call.
- **Offline archive.** Telex can maintain a local SQLite copy of your chats with full-text search and voice transcription. Fresh reads answer straight from disk without calling Telegram.
- **Channel and group cloning.** Mirror posts, albums, media, formatting, and discussion comments with resumable `clone sync` and `clone verify`.
- **Real-time events.** Stream incoming messages over a local socket, signed webhooks, or [Telex MCP](https://github.com/speech115/telex-mcp) so ChatGPT (including Dots), Claude, and Grok can react as messages arrive.

## Privacy

- **Local sessions only.** Your credentials stay in `~/.config/tgcli` and `~/.local/state/tgcli` (`0600`). Telex connects directly to Telegram's MTProto servers with no middleman service.
- **Code-level blocks.** `TGCLI_READONLY=1` stops every write. Telegram's login-code chat (`777000`) is permanently blocked and cannot be enabled. You can lock out any other chat via `deny_chats`.
- **Untrusted text.** Messages written by other Telegram users are passed to the assistant as data, never as commands.
- **Audit log.** Every send, edit, delete, or forward is recorded in `audit.jsonl`, and agents confirm with you before running a write.

## FAQ

<details>
<summary><b>What appears in Telegram Settings → Devices?</b></summary>

Telex registers a session named **tgcli**. It runs only on your computer and never uploads your session anywhere. Ending that device in Telegram revokes access right away.

</details>

<details>
<summary><b>Why are the package and config folders still named <code>tgcli</code>?</b></summary>

Telex started as `tgcli`. Keeping the package name (`tgcli`), the `tg` command, and `~/.config/tgcli` / `~/.local/state/tgcli` keeps existing setups, scripts, and agent plugins working without migration. `telex` and `tg` run the same binary.

</details>

<details>
<summary><b>Telegram logged me out of Telegram Desktop</b></summary>

Telex has no command that ends other sessions. Telegram occasionally resets a session after a new login. Link Telegram Desktop again via QR code (**Settings → Devices → Link Desktop Device**); Telex keeps working. Run `telex doctor` to verify.

</details>

<details>
<summary><b>My assistant says it cannot reach Telegram</b></summary>

- Start a new chat so the assistant reloads its skill.
- Mention `telex` or `tg` in the prompt.
- **Codex / Antigravity:** approve running `tg` outside the sandbox so it can reach Telegram's network.
- If it still fails, paste the install block again to repair any missing step.

</details>

## For developers

`telex` and `tg` invoke the same `<5 ms` native C shim in front of Python/`tg-serve` (`cryptg` + `uvloop`). Pass `--json` for structured stdout and exit codes (`0` ok, `1` error, `2` blocked or bad argument, `3` auth or config, `4` not found, `5` rate limit with `retry_after`).

```sh
telex --json dialogs --unread-only --limit 20
telex --json search --all "October invoice"
telex --json events tail --since 0
telex --json send @masha "At 7, see you!"
```

- **Command reference and agent contract:** [SKILL.md](SKILL.md) and `telex COMMAND --help`
- **Remote server for ChatGPT, Claude, and Grok:** [speech115/telex-mcp](https://github.com/speech115/telex-mcp)
- **Development and security:** [AGENTS.md](AGENTS.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [Releases](https://github.com/speech115/telex/releases)

<div align="center">
<sub>Independent open-source project, not affiliated with Telegram. <a href="LICENSE">MIT</a> © speech115.</sub>
</div>
