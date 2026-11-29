---
name: verify-concurrency-models
description: Run and maintain the exhaustive BFS formal verification models for tgcli's login/setup promotion state machine, the archive explorer and the clone failure sweep. Use before editing login_state.py, commands/login.py or commands/setup.py.
---

# Verify concurrency models

Exhaustive BFS state-space models check every reachable interleaving of two
concurrent state machines where real bugs have repeatedly occurred in `tgcli`.

## Coverage record

Sync commit: `a5afb1e` (main)

1. **Login / `tg setup` promotion & cancel model** (`tests/models/concurrency_models.py:verify_login_promote`)
   - `src/tgcli/login_state.py`: `promote`
   - `src/tgcli/commands/login.py`: `continue_login`
   - `src/tgcli/commands/setup.py`: `SetupFlow._finish_authorized`, `_cancel`, `_watch_qr`
   - Bounds: 2 concurrent actors (`P1` = `tg setup` with QR cancel, `P2` = `accounts login`) racing on one new alias, one session lock, one backup slot, and one config entry.
   - Properties:
     - `CommittedSessionIntact`: once an alias is written to `config.toml`, its session file on disk belongs to that committed login across all rollbacks and concurrent failures.
     - `CancelledNeverCommits`: a cancelled `tg setup` run never promotes a session or writes `config.toml`.
     - `LockReleasedAtQuiescence`: once both actors finish, no session lock remains held.

The preview → commit handshake keeps no state between begin and finish and
relies on Telegram's `random_id` dedupe (ADR-0135); it has no model.

2. **Archive completeness explorer** (`tests/models/archive_model.py`, run by `tests/test_archive_model.py`)
   - Not an abstract model: every transition runs the real `archive.sync.sync_archive` and `archive.backfill.backfill_one` on a real SQLite store against a small fake Telegram.
   - Bounds (`Bounds`): one private chat with `history` messages, `posts` new messages, `edits` edits, one lost stretch of updates, pages of `page` messages, and one failure (kill, flood, connection error) at any request of any run.
   - Property: from every reachable state, clean `archive sync` and `archive backfill` runs reach a store that holds every message of the chat.
   - Before editing `src/tgcli/archive/{sync,backfill,store,sync_state,changes}.py`, also run the larger bounds the gate skips (about 3 minutes):
     `uv run python -c "from tests.models.archive_model import *; print(explore(Bounds()))"`

3. **Clone single-failure sweep** (`tests/models/clone_sweep.py`, run by `tests/test_clone_sweep.py`)
   - Runs the real `tg clone sync`, fails each request of the run in each way a request can fail (before Telegram ran it: flood, 5xx, kill; after a send landed: answer lost, kill), then runs cleanly until exit 0.
   - Property: the destination ends with exactly what a failure-free run produces: nothing lost, nothing sent twice, the same recorded copies and reply placement, no manual repair.
   - `sweep(scenario, depth=2)` also fails each request of the run after the first failure (minutes per scenario; not in the gate).
   - Two scenarios are `xfail(strict=True)` until issues #532 and #533 are fixed; the fix removes the mark.

What is left out: crash-induced disk corruption mid-`os.replace` and kernel flock failure (covered separately by `tests/test_atomic.py`).

## When to run

Check whether the diff touches any file listed in the Coverage record:

```bash
git diff --name-only a5afb1e..HEAD -- \
  src/tgcli/login_state.py src/tgcli/commands/login.py src/tgcli/commands/setup.py
```

Run the models and real-filesystem replays:

```bash
uv run pytest -q tests/test_concurrency_models.py
```

This also runs automatically in `./scripts/gate.sh` and GitHub Actions CI.

## Reading a failure

- **Violation on the clean model (`bug=None`)**: the failure prints the violated invariant name and the exact shortest sequence of atomic steps (`trace`). Replay that trace against the real Python code first:
  - If the real code exhibits the same bad outcome, you found a real concurrency or retry bug — fix the code, never weaken the invariant.
  - If the real code already prevents one of those steps via a new guard, update the model's transition so it matches the real atomic step, add a past-bug toggle proving the model fails without that guard, and advance `Sync commit` above after confirming the match.
- **Failure on a `*_catches_past_bugs` test**: a model change broke regression sensitivity for a historical bug (PR #515, #516). Fix the model before trusting a clean pass.
