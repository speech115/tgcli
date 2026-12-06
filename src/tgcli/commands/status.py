"""Fast offline multi-account status overview without importing Telethon."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tgcli import cooldown, keep, session, state_paths
from tgcli.config import Account, Config, resolve_account


def _archive_root(config: Config) -> Path:
    if config.archive_root is not None:
        return config.archive_root.expanduser()
    return state_paths.state_dir() / "archive"


def _archive_summary(
    alias: str, config: Config, now: datetime
) -> dict[str, Any] | None:
    db_path = _archive_root(config) / alias / "archive.db"
    if not db_path.is_file():
        return None
    try:
        with contextlib.closing(
            sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        ) as conn:
            sync_row = conn.execute(
                "SELECT last_sync_at, gap_json FROM account_sync WHERE id = 1"
            ).fetchone()
            messages = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            pending = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transcripts WHERE status = 'pending'"
                ).fetchone()[0]
            )
    except sqlite3.Error as exc:
        return {"path": str(db_path), "error": str(exc)}
    last_sync_at = sync_row[0] if sync_row else None
    raw_gap = sync_row[1] if sync_row else None
    gap = None
    if isinstance(raw_gap, str):
        with contextlib.suppress(ValueError):
            gap = json.loads(raw_gap)
    age_seconds: int | None = None
    if isinstance(last_sync_at, str):
        try:
            synced = datetime.fromisoformat(last_sync_at)
            if synced.tzinfo is None:
                synced = synced.replace(tzinfo=UTC)
            age_seconds = max(int((now - synced).total_seconds()), 0)
        except ValueError:
            age_seconds = None
    return {
        "last_sync_at": last_sync_at,
        "age_seconds": age_seconds,
        "gap": gap,
        "messages": messages,
        "pending_transcripts": pending,
    }


def _clones_summary(now: datetime) -> dict[str, int]:
    directory = state_paths.state_dir() / "clones"
    if not directory.is_dir():
        return {
            "total": 0,
            "half_initialized": 0,
            "retry_pending": 0,
            "unreadable": 0,
        }
    total = 0
    half_initialized = 0
    retry_pending = 0
    unreadable = 0
    for db_path in sorted(directory.glob("*.db")):
        total += 1
        try:
            with contextlib.closing(
                sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
            ) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT comments, discussion_linked, retry_not_before "
                    "FROM meta WHERE id = 1"
                ).fetchone()
        except sqlite3.Error:
            unreadable += 1
            continue
        if row is None:
            unreadable += 1
            continue
        if row["comments"] == "enabled" and not row["discussion_linked"]:
            half_initialized += 1
        retry = row["retry_not_before"]
        if isinstance(retry, str):
            try:
                retry_dt = datetime.fromisoformat(retry)
                if retry_dt.tzinfo is None:
                    retry_dt = retry_dt.replace(tzinfo=UTC)
                if retry_dt > now:
                    retry_pending += 1
            except ValueError:
                pass
    return {
        "total": total,
        "half_initialized": half_initialized,
        "retry_pending": retry_pending,
        "unreadable": unreadable,
    }


def _account_row(account: Account, config: Config, now: datetime) -> dict[str, Any]:
    path = session.session_path(account)
    keeper_name = keep.key(account.session, None)
    return {
        "alias": account.alias,
        "default": account.alias == config.default_account,
        "session": account.session,
        "session_exists": path.is_file(),
        "keeper_alive": keep.alive(keeper_name),
        "locked": session.lock_held(path) is True,
        "cooldowns": cooldown.active_cooldowns(
            cooldown.cooldown_path(account.session), now=now.timestamp()
        ),
        "archive": _archive_summary(account.alias, config, now),
    }


def overview(config: Config, alias: str | None = None) -> dict[str, Any]:
    now = datetime.now(UTC)
    accounts = (
        [resolve_account(config, alias)]
        if alias is not None
        else list(config.accounts.values())
    )
    return {
        "accounts": [_account_row(account, config, now) for account in accounts],
        "clones": _clones_summary(now),
    }
