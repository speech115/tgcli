# Clone & Real-Time Events

Clone commands inspect clone state (`clone status`) and differentially verify mirrored channels against their sources (`clone verify`), while real-time event commands consume the daemon's event bus (`events tail`, `events dlq`, `events webhook`, `events channel`).

## Sub-features

- `clone-status` lists all configured clone pairs, cursors, retry queues, and health offline (`0` RPCs).
- `clone-verify` compares recent mirrored posts against live source posts across text, media, replies, and albums.
- `clone-write-gate` blocks `clone init` and `clone sync` under `TGCLI_READONLY=1`.
- `events-surface` inspects dead-letter queue (`events dlq`), connects to `events.sock` (`events tail`), validates webhook config (`events webhook`), and speaks stdio MCP handshake (`events channel`).

## How to get to it (user POV)

- Run `tg --json clone status` or `tg --account <alias> --json clone verify SOURCE --limit 20`.
- Run `tg --json events dlq` / `tg events tail` / `tg events webhook ...` / `tg events channel`.

## Driving it with verify-tgcli

Preconditions:

- `verify_tgcli.py doctor --accounts main` returned `ok: true`.
- `com.tgcli.daemon` is running (check `~/.local/state/tgcli/keep/events.sock` exists).

- **Offline clone status.** Run `verify_tgcli.py probe -- --json clone status`. Exit `0`, `rpc_count: 0`, valid JSON with clone entries.
- **Live clone differential verify.** Run `verify_tgcli.py probe --account main --profile-rpc --evidence "$TGCLI_VERIFY_EVIDENCE/clone-verify.json" -- --json clone verify -1003974013967 --limit 10` (or `TGCLI_LIVE_CLONE_CANARY=1 uv run --frozen pytest -q tests/live/test_live_clone_canary.py`). Exit `0`, `ok: true`, `missing: []`, `mismatches: []`.
- **Events DLQ & socket liveness.** Run `verify_tgcli.py probe -- --json events dlq` (exit `0`) and test `events tail --since-seq 0` with a short timeout (`timeout 2 tg events tail`) to confirm socket connect without immediate crash.
- **Events channel MCP initialize handshake.** Send a single JSON-RPC `initialize` request over stdin to `tg events channel` and confirm valid MCP `initialize` JSON-RPC response on stdout without stray logs.

## Gotchas

- `events tail`, `events webhook`, and `events channel` are streaming/long-running commands (`deadline=None`); always wrap them in a bounded timeout during verification so they never hang.
- `clone sync` and `clone init` mutate Telegram channels; never run them without explicit owner authorization and `TGCLI_READONLY=0`.
- `clone verify` checks channel pairs that belong to the specified account; running it under a different account returns `NOT_FOUND` or access errors.
