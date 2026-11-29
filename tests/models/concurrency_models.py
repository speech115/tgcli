"""Exhaustive BFS explicit-state models for tgcli concurrency & retry machines.

A finite-state model checks every reachable interleaving (not random samples)
and returns shortest-path counterexamples in plain code terms when an invariant
breaks. Each model carries named past-bug toggles so tests prove the model
reproduces and rejects every real historical bug before trusting a pass.

Model 1 (login_promote):
  Covers src/tgcli/login_state.py (promote), src/tgcli/commands/login.py
  (continue_login), and src/tgcli/commands/setup.py (SetupFlow._finish_authorized,
  _cancel, _watch_qr).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class ModelResult:
    states_explored: int
    violations: dict[str, tuple[str, ...]]


def check_bfs[S](
    initial: S,
    step: Callable[[S], Iterable[tuple[str, S]]],
    invariants: list[tuple[str, Callable[[S], bool]]],
    *,
    max_states: int = 100_000,
) -> ModelResult:
    """Explore every reachable state breadth-first; record shortest trace per
    broken invariant."""
    visited: set[S] = {initial}
    queue: deque[tuple[S, tuple[str, ...]]] = deque([(initial, ())])
    violations: dict[str, tuple[str, ...]] = {}
    while queue:
        state, path = queue.popleft()
        for name, predicate in invariants:
            if name not in violations and not predicate(state):
                violations[name] = path
        if len(violations) == len(invariants):
            return ModelResult(len(visited), violations)
        for label, nxt in step(state):
            if nxt in visited:
                continue
            visited.add(nxt)
            if len(visited) > max_states:
                violations["STATE_LIMIT_EXCEEDED"] = path + (label,)
                return ModelResult(len(visited), violations)
            queue.append((nxt, path + (label,)))
    return ModelResult(len(visited), violations)


@dataclass(frozen=True)
class LoginState:
    p1_pc: str = "qr"
    p2_pc: str = "ready"
    p1_backup: str | None = None
    p2_backup: str | None = None
    session_owner: str | None = None
    backup_owner: str | None = None
    lock_holder: str | None = None
    config_owner: str | None = None
    p1_cancelled: bool = False


def verify_login_promote(*, bug: str | None = None) -> ModelResult:
    """Model two concurrent logins (P1=tg setup with QR/cancel, P2=accounts login)
    racing on the same new alias.

    Past-bug toggles:
      - "no_backup_on_new" (PR #516): promote omits backup for a new alias.
      - "unlock_before_config" (PR #516 Codex P2): promote releases session lock
        before config write and re-acquires it to rollback.
      - "cancel_without_recheck" (PR #515 Cursor High): QR scan completes after
        cancel without re-checking step == "qr".
    """
    keep_backup = bug != "no_backup_on_new"
    hold_lock_over_config = bug != "unlock_before_config"
    recheck_cancel = bug != "cancel_without_recheck"

    def step(s: LoginState) -> list[tuple[str, LoginState]]:
        out: list[tuple[str, LoginState]] = []

        if s.p1_pc == "qr":
            out.append(
                (
                    "P1:user_clicks_cancel",
                    replace(s, p1_pc="cancelled", p1_cancelled=True),
                )
            )
            out.append(("P1:qr_scanned", replace(s, p1_pc="qr_scanned")))

        if s.p1_pc == "qr_scanned":
            out.append(
                (
                    "P1:user_clicks_cancel_mid_handoff",
                    replace(s, p1_pc="cancelled_mid", p1_cancelled=True),
                )
            )
            out.append(("P1:enter_promote", replace(s, p1_pc="ready")))

        if s.p1_pc == "cancelled_mid":
            if recheck_cancel:
                out.append(
                    (
                        "P1:watcher_sees_cancelled_and_aborts",
                        replace(s, p1_pc="cancelled"),
                    )
                )
            else:
                out.append(
                    (
                        "P1:watcher_ignores_cancel_and_promotes",
                        replace(s, p1_pc="ready"),
                    )
                )

        for actor in ("P1", "P2"):
            pc = s.p1_pc if actor == "P1" else s.p2_pc
            my_bak = s.p1_backup if actor == "P1" else s.p2_backup

            def set_actor(
                st: LoginState,
                new_pc: str,
                new_bak: str | None = my_bak,
                who: str = actor,
            ) -> LoginState:
                if who == "P1":
                    return replace(st, p1_pc=new_pc, p1_backup=new_bak)
                return replace(st, p2_pc=new_pc, p2_backup=new_bak)

            if pc == "ready" and s.lock_holder is None:
                out.append(
                    (
                        f"{actor}:acquire_session_lock",
                        set_actor(replace(s, lock_holder=actor), "locked"),
                    )
                )

            if pc == "locked" and s.lock_holder == actor:
                had = s.session_owner
                bak = had if (had is not None and keep_backup) else None
                nxt = replace(
                    s,
                    session_owner=actor,
                    backup_owner=bak if bak is not None else s.backup_owner,
                    lock_holder=actor if hold_lock_over_config else None,
                )
                out.append(
                    (f"{actor}:promote_session", set_actor(nxt, "promoted", bak))
                )

            if pc == "promoted":
                if s.config_owner is None:
                    nxt = replace(s, config_owner=actor, lock_holder=None)
                    out.append((f"{actor}:append_config_ok", set_actor(nxt, "done")))
                else:
                    if hold_lock_over_config:
                        restored = my_bak if my_bak is not None else None
                        nxt = replace(
                            s,
                            session_owner=restored,
                            backup_owner=None if my_bak is not None else s.backup_owner,
                            lock_holder=None,
                        )
                        out.append(
                            (
                                f"{actor}:config_conflict_rollback_under_lock",
                                set_actor(nxt, "failed", None),
                            )
                        )
                    else:
                        out.append(
                            (
                                f"{actor}:config_conflict_need_rollback",
                                set_actor(s, "need_rollback"),
                            )
                        )

            if pc == "need_rollback" and s.lock_holder is None:
                restored = my_bak if my_bak is not None else None
                nxt = replace(
                    s,
                    session_owner=restored,
                    backup_owner=None if my_bak is not None else s.backup_owner,
                    lock_holder=None,
                )
                out.append(
                    (
                        f"{actor}:rollback_reacquired_lock",
                        set_actor(nxt, "failed", None),
                    )
                )

        return out

    def committed_session_intact(s: LoginState) -> bool:
        if s.config_owner is None or s.lock_holder is not None:
            return True
        return s.session_owner == s.config_owner

    def cancelled_never_commits(s: LoginState) -> bool:
        if not s.p1_cancelled:
            return True
        return s.session_owner != "P1" and s.config_owner != "P1"

    def lock_released_at_quiescence(s: LoginState) -> bool:
        terminal = {"done", "failed", "cancelled"}
        if s.p1_pc in terminal and s.p2_pc in terminal:
            return s.lock_holder is None
        return True

    return check_bfs(
        LoginState(),
        step,
        [
            ("CommittedSessionIntact", committed_session_intact),
            ("CancelledNeverCommits", cancelled_never_commits),
            ("LockReleasedAtQuiescence", lock_released_at_quiescence),
        ],
    )
