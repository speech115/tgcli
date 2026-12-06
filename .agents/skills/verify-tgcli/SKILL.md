---
name: verify-tgcli
description: Scripted live verification harness for tgcli (CLI, native C shim, tg-serve daemon, archive, clone, media, events). Use to prove real Telegram behavior, measure MTProto RPC/byte/lock amplification, check shim parity, and run differential oracles against raw Telethon without risking live writes.
---

# Verify tgcli

Scripted verification harness for `tgcli` across its real user surfaces: the installed native C shim (`tg`), the Python entrypoint (`tg-py`), the live `tg-serve --daemon` keeper/listener, local SQLite archives, and live MTProto reads.

## Safety invariants (non-negotiable)

- **Always run with `TGCLI_READONLY=1` and `TGCLI_NO_SEND=1`** unless the owner explicitly approves a write run in the current session against an isolated sandbox channel.
- **Respect excluded accounts.** Set `TGCLI_VERIFY_FORBIDDEN_ACCOUNTS=alias1,alias2` to hard-block any sensitive account aliases in `verify_tgcli.py`. Default verification account is `main` (pass `--accounts main,<secondary>` to cover both Premium and Free accounts).
- **Serialize live MTProto probes per account.** Parallel code analysis is fine; concurrent live probes against the same `.session` cause `session_file_lock` contention or `FloodWait`.
- **Never open `.session` files with bare `python3`.** All session access goes through `tg` or `tgcli.session`.

## Launch

`tgcli` is a short-lived CLI backed by an already-running user daemon (`com.tgcli.daemon` → `tg-serve --daemon`). Do **not** restart or kill `com.tgcli.daemon` during verification.

1. Ensure the repo virtual environment and dev deps are synced (no network needed if `.venv` exists):
   ```bash
   uv sync --frozen --extra fast
   ```
2. Build/check the native C shim when testing shim changes (compiles to a scratch path, never overwrites `~/.local/bin/tg` during verification):
   ```bash
   cc -O2 -std=c11 -Wall -Wextra -Werror shim/tg_fast.c -o /tmp/tg-shim-verify -lm
   ```
3. Run the static + unit baseline gate when verifying code changes:
   ```bash
   ./scripts/gate.sh
   ```
4. Pick a per-run evidence directory that survives cleanup:
   ```bash
   export TGCLI_VERIFY_EVIDENCE="/tmp/tgcli-verify-evidence-$(date +%Y%m%d-%H%M%S)"
   mkdir -p "$TGCLI_VERIFY_EVIDENCE"
   ```

## Doctor

Run this first whenever starting a verification pass or when results look off. It is strictly read-only and verifies binaries, versions, daemon keeper state, local archive freshness, and live session auth (with `--connect`):

```bash
uv run --frozen python .agents/skills/verify-tgcli/scripts/verify_tgcli.py doctor \
  --accounts main --connect \
  --evidence "$TGCLI_VERIFY_EVIDENCE/doctor.json"
```

Ready means `ok: true`, `tg` and `tg-py` report the same version, `status` shows `keeper_alive: true` and `locked: false` for tested accounts, and `doctor --connect` exits `0`.

## Drive

Read [`features/README.md`](./features/README.md) first, then follow the matching feature file. All driving goes through `.agents/skills/verify-tgcli/scripts/verify_tgcli.py`:

- **Real CLI path (native C shim → `tg-serve` socket):**
  ```bash
  uv run --frozen python .agents/skills/verify-tgcli/scripts/verify_tgcli.py probe \
    --account main --evidence "$TGCLI_VERIFY_EVIDENCE/dialogs.json" \
    -- --json dialogs --limit 10
  ```
- **In-process MTProto RPC / byte / lock-wait profiler** (zero source edits; hooks `tgcli.session.Client` + `session_file_lock` with `TGCLI_KEEP=0`):
  ```bash
  uv run --frozen python .agents/skills/verify-tgcli/scripts/verify_tgcli.py probe \
    --account main --profile-rpc --evidence "$TGCLI_VERIFY_EVIDENCE/read-rpc.json" \
    -- --json read me --limit 10 --live
  ```
- **Differential oracle against raw Telethon** (holds session once via `session.hold`, compares `tg --json read/info/media download` to raw Telethon responses and SHA-256 of downloaded files):
  ```bash
  uv run --frozen python .agents/skills/verify-tgcli/scripts/verify_tgcli.py diff-oracle \
    --account main --chat me --limit 20 --download-photo \
    --scratch-dir /tmp/tgcli-verify-scratch \
    --evidence "$TGCLI_VERIFY_EVIDENCE/diff-oracle-main.json"
  ```
- **Native C shim vs Python parity & latency:**
  ```bash
  uv run --frozen python .agents/skills/verify-tgcli/scripts/verify_tgcli.py shim-parity \
    --account main --samples 3 --include-direct \
    --evidence "$TGCLI_VERIFY_EVIDENCE/shim-parity.json" \
    -- --json read me --limit 5
  ```
- **Existing live pytest suites (opt-in):**
  ```bash
  TGCLI_LIVE_SMOKE=1 uv run --frozen pytest -q tests/live/test_live_smoke.py
  TGCLI_LIVE_CLONE_CANARY=1 uv run --frozen pytest -q tests/live/test_live_clone_canary.py
  ```

## Evidence

Store every JSON proof file in `$TGCLI_VERIFY_EVIDENCE` (outside scratch download dirs). Every claim must include:

- Exact command (`argv`), binary path, exit code, wall-clock ms, and raw JSON/stderr excerpt.
- For RPC/efficiency claims: `rpc_count`, `rpc_counts` per TL request type, `bytes_downloaded`, `lock_wait_ms`, and run-to-run spread when measuring latency.
- For differential/media claims: `ids_match`, `text_diffs`, file byte size, and SHA-256 parity with raw Telethon.
- Verdict taxonomy: `VERIFIED`, `BUG_FOUND`, `BLOCKED_WRITE_GATE`, or `INCONCLUSIVE` (`INCONCLUSIVE` never counts as a pass).
- Verify side effects: for `media download`, confirm `.part`/`.state`/`.lock` files are cleaned up on disk after completion; for read-only write-gate probes (`TGCLI_READONLY=1`), confirm zero MTProto write RPCs in `rpc_counts`.

## Cleanup

Remove only temporary scratch directories (`/tmp/tgcli-verify-scratch*`) created for downloaded media or compiled test shims. Never remove `$TGCLI_VERIFY_EVIDENCE`, and never kill `tg-serve` / `com.tgcli.daemon`:

```bash
uv run --frozen python .agents/skills/verify-tgcli/scripts/verify_tgcli.py cleanup \
  /tmp/tgcli-verify-scratch
```

After cleanup, verify that `$TGCLI_VERIFY_EVIDENCE/*.json` still exist and are non-empty.

## Helpers

- [`scripts/verify_tgcli.py`](./scripts/verify_tgcli.py) — executable harness (`doctor`, `probe`, `diff-oracle`, `shim-parity`, `cleanup`). Enforces `TGCLI_READONLY=1`, `TGCLI_NO_SEND=1`, and honors `TGCLI_VERIFY_FORBIDDEN_ACCOUNTS`.
