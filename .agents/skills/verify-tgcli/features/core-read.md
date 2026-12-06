# Core Read & Diagnostics

Core read and diagnostic commands inspect accounts, dialogs, message histories, individual messages, search results, peer metadata, and session health over either the local archive/keeper or live MTProto.

## Sub-features

- `accounts-inspect` lists configured accounts (`accounts list`) and per-account session/lock/role details (`accounts show`).
- `status-doctor` reports offline overview (`status`) and live connection health (`doctor --connect`).
- `dialogs-read` fetches dialogs with filters (`--unread-only`, `--kind`, `--limit`, `--live`) and reads chat history (`read --limit`, `--before-id`, `--after-id`, `--since`, `--until`, `--topic`, `--live`).
- `message-info-resolve` fetches a single message with context (`message`), peer metadata (`info [--full]`), and identifier resolution (`resolve`).
- `search-chat-global` runs per-chat (`search CHAT QUERY`) and global (`search --all QUERY`) search.

## How to get to it (user POV)

- Run `tg --account <alias> --json <command> ...` in a terminal or agent tool call.
- Run `tg-py --account <alias> --json <command> ...` to bypass the native C shim.

## Driving it with verify-tgcli

Preconditions:

- `verify_tgcli.py doctor --accounts main --connect` returned `ok: true`.
- `TGCLI_READONLY=1` and `TGCLI_NO_SEND=1` are set.

- **Offline account & status checks.** Run `verify_tgcli.py probe -- --json status`, `verify_tgcli.py probe -- --json accounts list`, and `verify_tgcli.py probe --account main -- --json accounts show main`. Exit `0`, valid JSON, zero MTProto RPCs.
- **Dialogs and live read profiling.** Run `verify_tgcli.py probe --account main --profile-rpc -- --json dialogs --limit 10 --live` and `verify_tgcli.py probe --account main --profile-rpc -- --json read me --limit 10 --live`. Exit `0`; record `rpc_count` and `rpc_counts` (expect no spurious `ResolveUsernameRequest` for `me` or numeric IDs).
- **Differential read & info oracle.** Run `verify_tgcli.py diff-oracle --account main --chat me --limit 20 --evidence "$TGCLI_VERIFY_EVIDENCE/core-read-diff.json"`. Exit `0`, `ids_match: true`, `text_diffs: 0`.
- **Single message, resolve, and bounded search.** Run `verify_tgcli.py probe --account main --profile-rpc -- --json message me <id> --context 2`, `verify_tgcli.py probe --account main --profile-rpc -- --json resolve me`, and `verify_tgcli.py probe --account main --profile-rpc -- --json search me "test" --limit 5 --live`. Exit `0` with expected JSON keys.
- **Free vs Premium parity.** Repeat `dialogs`, `read me`, `info me`, and `doctor --connect` on `--account <secondary>` (non-Premium). Exit `0` and verify non-Premium account works without assumptions from `main`.

## Gotchas

- `tg read` and `tg dialogs` without `--live` may serve cached archive rows (`0` MTProto RPCs) when a fresh archive exists. Always test both default and `--live` paths, and never confuse cached latency with live MTProto latency.
- Resolving `@username` via cold cache invokes `contacts.ResolveUsernameRequest`, which Telegram rate-limits (~200/day). Never loop uncached username resolutions in tests.
- Display-name resolution can hit `ChannelPrivateError` on stale session rows; verify on real ambiguous/private peer names rather than only `me`.
