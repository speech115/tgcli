# Offline Archive

Archive commands inspect and query the per-account SQLite message archive (`archive status`, `archive list`, `archive read`, `archive search`) with zero Telegram RPCs, and manage archive ingestion (`archive init/add/remove/backfill/sync/transcribe`) as local write operations.

## Sub-features

- `archive-status-list` reports sync freshness, message totals, gaps, pending transcripts, and scoped chat list.
- `archive-read` reads messages from SQLite with bounds (`--limit`, `--since`, `--until`, `--around-id`, `--around-date`) in chronological order.
- `archive-search` runs FTS5 full-text queries across archived chats including punctuation, quotes, Cyrillic, and `--chat`/`--from`/`--since` filters.
- `archive-write-gate` blocks mutating archive commands (`init`, `add`, `remove`, `backfill`, `sync`, `transcribe`) under `TGCLI_READONLY=1`.

## How to get to it (user POV)

- Run `tg --account <alias> --json archive status|list|read|search ...`.

## Driving it with verify-tgcli

Preconditions:

- `verify_tgcli.py doctor --accounts main` returned `ok: true`.
- An archive DB exists for `main` (check via `tg --json status`).

- **Status and scope list.** Run `verify_tgcli.py probe --account main --profile-rpc -- --json archive status` and `verify_tgcli.py probe --account main --profile-rpc -- --json archive list`. Exit `0`, `rpc_count: 0`.
- **Archive read ordering & bounds.** Run `verify_tgcli.py probe --account main --profile-rpc -- --json archive read me --limit 10`. Exit `0`, `rpc_count: 0`, messages ordered by date/id (not raw SQLite `rowid` insertion order).
- **Archive FTS5 edge-case search.** Run `verify_tgcli.py probe --account main -- --json archive search "test" --limit 5` plus punctuation edge cases (e.g., `"c++"`, `"foo-bar"`, `'a"b'`, Cyrillic). Expect exit `0` (not `OperationalError` from raw FTS5 syntax).
- **Readonly gate check.** Run `verify_tgcli.py probe --account main -- --json archive sync` under `TGCLI_READONLY=1`. Expect exit `2` (`BLOCKED`) with zero SQLite/network writes.

## Gotchas

- `archive search` passes queries into SQLite FTS5; unescaped `-`, `:`, `"`, `*`, or `NOT` can trigger `sqlite3.OperationalError` (observed in `invocations.jsonl`).
- `archive read` enforces `archive.limits:bounded` caps; verify whether the error message explains the cap clearly.
- When `archive sync` runs concurrently with `com.tgcli.daemon` or another process, `session_file_lock` contention can occur.
