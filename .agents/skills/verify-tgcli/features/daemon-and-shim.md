# Daemon & Native C Shim

`tg-serve --daemon` keeps account sessions connected over private Unix sockets (`~/.local/state/tgcli/keep/<account>.sock`), while the native C shim (`shim/tg_fast.c`, installed at `~/.local/bin/tg`) dispatches kept read commands directly over that socket for sub-5ms startup without importing Python, falling back to `tg-py` for everything else.

## Sub-features

- `shim-kept-fast-path` routes `dialogs`, `read`, `search`, `message`, `info`, `resolve`, and `media manifest` directly to `<account>.sock` via `shim.meta`.
- `shim-fallback-parity` falls back transparently to `tg-py` for non-kept commands (`status`, `doctor`, `archive *`, `clone *`, `events *`, `media download`, writes) with identical stdout, stderr, and exit code.
- `shim-version-drift` checks that installed `~/.local/bin/tg` matches repo `shim/tg_fast.c` and `tg-py` code version.
- `daemon-socket-health` verifies `daemon.lock`, `<account>.sock`, `<account>.listen`, `events.sock`, and `shim.meta` are fresh and responsive.

## How to get to it (user POV)

- Run `tg ...` (native C shim) vs `tg-py ...` (Python entrypoint) vs `TGCLI_KEEP=0 tg-py ...` (direct connection bypassing keeper).

## Driving it with verify-tgcli

Preconditions:

- `com.tgcli.daemon` is running (`tg --json status` reports `keeper_alive: true`).
- Both `~/.local/bin/tg` and `~/.local/bin/tg-py` exist.

- **Kept read parity & latency.** Run `verify_tgcli.py shim-parity --account main --samples 5 --evidence "$TGCLI_VERIFY_EVIDENCE/shim-read-parity.json" -- --json read me --limit 5`. Expect `parity_ok: true`, `shim_exit == py_exit == 0`, and `shim_ms` measurably faster than `py_kept_ms`.
- **Non-kept fallback parity.** Run `verify_tgcli.py shim-parity --account main --samples 2 --evidence "$TGCLI_VERIFY_EVIDENCE/shim-status-parity.json" -- --json status`. Expect `parity_ok: true`.
- **Error-path & flag-order parity.** Compare `tg` vs `tg-py` on flag edge cases (flags after subcommand, unknown flag, `--readonly`, `--timeout`, Unicode arguments, `TGCLI_READONLY=1` write block). Expect identical exit codes and JSON payloads.
- **Compile check on repo shim.** Compile `shim/tg_fast.c` with `cc -O2 -std=c11 -Wall -Wextra -Werror shim/tg_fast.c -o /tmp/tg-shim-verify -lm` and compare against installed `tg`. Remove `/tmp/tg-shim-verify` in cleanup.

## Gotchas

- `shim/tg_fast.c` parses a subset of argv flags in C before deciding whether to hit the Unix socket or `execv` `tg-py`. Subtle flag combinations (e.g., `--account=main`, `--json` after subcommand, `--live`, `-v`, or non-ASCII arguments) are prime candidates for shim/Python divergence.
- Never benchmark `TGCLI_KEEP=0` inside a tight loop while `com.tgcli.daemon` is active: each `TGCLI_KEEP=0` call forces the daemon to release and re-acquire the session lock.
- Look at `shim.meta` mtime vs `tg-py` install time; stale `shim.meta` silently forces fallback to Python, hiding regressions in the fast path.
