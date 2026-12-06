# tgcli verification map

This directory is the maintained source for verifying user-facing behavior of `tgcli`. Read this index before driving `tgcli`, then follow the matching feature file.

## Baseline preconditions

- `TGCLI_READONLY=1` and `TGCLI_NO_SEND=1` are set for every read-only check.
- Export `TGCLI_VERIFY_FORBIDDEN_ACCOUNTS` for any accounts that must never be touched. Default verification account is `main` (add a secondary Free account via `--accounts main,<secondary>` when testing tier parity).
- Run `verify_tgcli.py doctor --accounts main --connect` and require `ok: true`.
- Export `TGCLI_VERIFY_EVIDENCE` to a dedicated directory separate from any scratch media download folder.
- Serialize live MTProto probes per account; never run two live probes concurrently against the same account.

## Driving conventions

- Prefer the real installed `tg` (native C shim) for user-path checks, and `verify_tgcli.py probe --profile-rpc` for MTProto RPC/byte/lock-wait measurement.
- Keep quoted chat refs, flags, and account aliases literal.
- For media downloads, always write to a disposable scratch directory under `/tmp/tgcli-verify-scratch*`, inspect sidecar cleanup (`.part`, `.state`, `.lock`), then run `verify_tgcli.py cleanup` on the scratch dir while retaining `$TGCLI_VERIFY_EVIDENCE`.
- Never claim a command is verified if it only ran via `FakeClient` or skipped a precondition.

## Proof and skip reporting

- Every proof artifact records command, account, exit code, wall-clock ms, stdout/stderr, and (when profiled) `rpc_count`, `rpc_counts`, `bytes_downloaded`, and `lock_wait_ms`.
- Differential checks include direct comparison against raw Telethon objects or file SHA-256.
- Write commands (`send`, `edit`, `delete`, `forward`, `clone init/sync`, `accounts remove/login`, `setup`, `archive init/add/remove/backfill/sync/transcribe`) must report `BLOCKED_WRITE_GATE` unless run in an explicitly owner-approved isolated sandbox.

## Feature entry contract

Each feature file starts with an H1 title and one summary paragraph, followed by four H2 sections in order: `Sub-features`, `How to get to it (user POV)`, `Driving it with verify-tgcli`, and `Gotchas`.

## Features

- [Core Read & Diagnostics](./core-read.md) covers `dialogs`, `read`, `message`, `search`, `info`, `resolve`, `status`, `doctor`, and `accounts list/show`.
- [Media Manifest & Download](./media.md) covers `media manifest` and `media download` (single photo, album, video, round video, voice, bulk, resume/lock sidecar hygiene).
- [Offline Archive](./archive.md) covers `archive status`, `archive list`, `archive read`, `archive search`, FTS query handling, and local SQLite vs live parity.
- [Clone & Real-Time Events](./clone-and-events.md) covers `clone status`, `clone verify` differential oracle, and `events tail/dlq/webhook/channel`.
- [Daemon & Native C Shim](./daemon-and-shim.md) covers `tg-serve --daemon` kept socket routing, `shim/tg_fast.c` byte-for-byte parity with `tg-py`, and latency accounting.
