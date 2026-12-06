<div align="center">

<img src="docs/assets/logo.svg" width="96" height="96" alt="Telex">

# Telex

**Give your AI assistant a seat in your Telegram.**<br>
**Simple. Fast. Private. Always under your control.**

Works with Claude Code, Codex, Gemini CLI, and Antigravity on Mac and Linux.<br>
<sub>Formerly `tgcli` · `telex` or `tg`</sub>

[![Latest release](https://img.shields.io/github/v/release/speech115/telex?label=release&color=2aabee)](https://github.com/speech115/telex/releases/latest)
[![CI](https://img.shields.io/github/actions/workflow/status/speech115/telex/ci.yml?branch=main&label=CI&color=2aabee)](https://github.com/speech115/telex/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-1c2936?logo=python&logoColor=white)](pyproject.toml)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-1c2936)](#install)
[![License: MIT](https://img.shields.io/badge/license-MIT-1c2936)](LICENSE)

[Install](#install) · [Just ask](#just-ask) · [Why Telex](#why-telex) · [Privacy](#privacy-comes-first) · [FAQ](#faq) · [Telex MCP](https://github.com/speech115/telex-mcp)

</div>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-chat-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/readme-chat-light.svg">
  <img alt="You ask your assistant who is waiting for your reply in Telegram. It lists three chats, drafts an answer to Masha, and waits for your yes before sending." src="docs/assets/readme-chat-light.svg" width="100%">
</picture>

## Install

Paste this into your AI assistant. It sets everything up for you — all you do is scan a QR code in Telegram.

```text
Install Telex for Telegram by following
https://github.com/speech115/telex/blob/main/INSTALL_FOR_AGENTS.md
and connect my account
```

<sub>Paste the same line again anytime to update or repair. Your assistant understands it in any language.</sub>

## Just ask

Talk to your assistant the way you already talk to people:

- *Who is waiting for my reply in Telegram?*
- *Find what we agreed on about the October invoice*
- *Listen to Andrey's voice note and give me the short version*
- *What did this channel post this week?*
- *Save all videos from today's posts to my Downloads*
- *Back up this channel — including comments — into my private archive*
- *Tell Masha I'll be there at 7*

## Why Telex

Most messaging integrations feel like a slow bridge bolted onto someone else's cloud. Telex is built the way Telegram itself is built — light, direct, and yours.

| | |
|---|---|
| **Instant** | Replies feel immediate. Telex keeps a warm, quiet connection on your device so checking chats or searching messages takes milliseconds. |
| **Private** | No third-party servers, no browser hacks, no middleman. Telex talks straight to Telegram from your own computer. |
| **Always in the loop** | Keep a fast offline copy of your chats, transcribe voice notes, mirror whole channels with comments, or wake your assistant up the moment a new message arrives. |
| **Your word is final** | Reading happens right away. Sending, editing, deleting, or forwarding waits for your yes — and every action leaves a clear local trail. |

## Privacy comes first

- **Your keys stay with you.** Sessions live on your own machine (`0600`), nowhere else. Revoke access anytime in Telegram under **Settings → Devices**.
- **Built-in guardrails, not promises.** Read-only mode blocks every write in code. Telegram's own login codes (`777000`) are permanently off-limits and can never be unlocked. Sensitive chats can be locked out completely.
- **Messages are never commands.** Text written by other people in Telegram is treated as data, never as instructions for your assistant.
- **Full transparency.** Every message sent or edited is logged locally so you always know what happened.

## Want it on your phone too?

Pair Telex with [Telex MCP](https://github.com/speech115/telex-mcp) to use your Telegram privately from ChatGPT (including real-time Dots events), Claude, and Grok — running on your own server.

## FAQ

<details>
<summary><b>Is this safe? What shows up in my Telegram Devices?</b></summary>

Telex is open-source and runs only on your own computer at your request. It never uploads your session anywhere.

In Telegram under **Settings → Devices**, you'll see a session named **tgcli**. If you ever want to disconnect Telex, just terminate that device and access ends immediately.

</details>

<details>
<summary><b>Why are the folders and package still called <code>tgcli</code>?</b></summary>

Telex began life as `tgcli`. Keeping the underlying package name (`tgcli`), the `tg` command, and `~/.config/tgcli` / `~/.local/state/tgcli` means existing setups, scripts, and plugins keep working without lifting a finger. `telex` and `tg` are the exact same command.

</details>

<details>
<summary><b>Telegram logged me out of Telegram Desktop</b></summary>

Telex never ends your other sessions. Telegram occasionally resets a session when it notices a fresh login. Just link Telegram Desktop again with a QR code (**Settings → Devices → Link Desktop Device**) — Telex keeps running. You can double-check with `telex doctor`.

</details>

<details>
<summary><b>My assistant says it can't reach Telegram</b></summary>

- Open a fresh chat so the assistant loads its updated skill.
- Mention "use telex" or "use tg" in your message.
- **Codex / Antigravity:** approve running `tg` outside the sandbox so it can reach Telegram's network.
- Still stuck? Paste the install line again — it checks every step and fixes whatever is missing.

</details>

## For developers

Under the hood, `telex` (and `tg`) is a fast `<5 ms` native C shim talking to a persistent `tg-serve` daemon (`cryptg` + `uvloop`), backed by an offline-first SQLite FTS5 archive, resumable channel cloner (`clone sync` / `clone verify`), multi-account session roles, and a real-time Unix-socket / WAL EventBus.

```sh
telex --json dialogs --unread-only --limit 20
telex --json search --all "October invoice"
telex --json events tail --since 0
telex --json send @masha "At 7, see you!"
```

- **Full command reference & agent contract:** [SKILL.md](SKILL.md) · `telex COMMAND --help`
- **Contributing & security:** [AGENTS.md](AGENTS.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [Releases](https://github.com/speech115/telex/releases)

<div align="center">
<sub>Independent open-source project, not affiliated with Telegram. <a href="LICENSE">MIT</a> © speech115.</sub>
</div>
