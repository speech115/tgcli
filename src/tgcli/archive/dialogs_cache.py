"""Local dialog list cache stored inside archive.db.

Live ``tg dialogs`` calls persist their top-N snapshot here when the account
has an ``archive.db`` and is not in readonly mode. Subsequent ``tg dialogs``
calls (without ``--live`` or ``--unread-only``) can then answer locally in a
few milliseconds whenever both the archive and dialog cache are fresh, while
live pushes bump ``last_message_at`` and ``unread`` in place.
"""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import UTC, datetime
from typing import Any

from tgcli import safety
from tgcli.archive import store as store_mod
from tgcli.commands import archive as archive_commands
from tgcli.errors import ConfigError, PolicyError

DIALOGS_CACHE_FRESH_SECONDS = 300

_CACHE_SQL = """
CREATE TABLE IF NOT EXISTS dialogs_cache (
    peer_id INTEGER PRIMARY KEY,
    rank INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    username TEXT,
    unread INTEGER NOT NULL DEFAULT 0,
    mentions INTEGER NOT NULL DEFAULT 0,
    last_message_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dialogs_cache_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    updated_at TEXT NOT NULL,
    fetched_limit INTEGER NOT NULL,
    has_more INTEGER NOT NULL
);
"""


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(_CACHE_SQL)


def save_dialogs(
    alias: str,
    dialogs: list[dict[str, Any]],
    *,
    fetched_limit: int,
    has_more: bool,
) -> None:
    """Persist a full-filter live ``tg dialogs`` snapshot into ``archive.db``."""
    try:
        if safety.readonly_env():
            return
    except ConfigError:
        return
    path = archive_commands.db_path(alias)
    if not path.is_file():
        return
    try:
        conn = store_mod.connect(path, verify=False)
    except (PolicyError, sqlite3.Error, OSError):
        return
    now = datetime.now(UTC).isoformat()
    try:
        ensure_tables(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM dialogs_cache")
        conn.executemany(
            "INSERT INTO dialogs_cache("
            "peer_id, rank, name, kind, username, unread, mentions, "
            "last_message_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    int(item["id"]),
                    index,
                    str(item.get("name") or ""),
                    str(item.get("kind") or "user"),
                    item.get("username"),
                    int(item.get("unread") or 0),
                    int(item.get("mentions") or 0),
                    item.get("last_message_at"),
                    now,
                )
                for index, item in enumerate(dialogs)
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO dialogs_cache_meta("
            "id, updated_at, fetched_limit, has_more"
            ") VALUES (1, ?, ?, ?)",
            (now, int(fetched_limit), int(bool(has_more))),
        )
        conn.commit()
    except (sqlite3.Error, ValueError, KeyError):
        if conn.in_transaction:
            conn.rollback()
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()


def touch_dialog(
    conn: sqlite3.Connection,
    peer_id: int,
    *,
    last_message_at: str | None,
    outgoing: bool,
) -> None:
    """Update an existing cached dialog row on a live push (inside caller tx)."""
    if not last_message_at:
        return
    now = datetime.now(UTC).isoformat()
    delta = 0 if outgoing else 1
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute(
            "UPDATE dialogs_cache SET "
            "last_message_at = CASE "
            "WHEN last_message_at IS NULL OR ? > last_message_at THEN ? "
            "ELSE last_message_at END, "
            "unread = unread + ?, updated_at = ? "
            "WHERE peer_id = ?",
            (last_message_at, last_message_at, delta, now, peer_id),
        )


def mark_read(
    conn: sqlite3.Connection,
    peer_id: int,
    *,
    still_unread_count: int,
) -> None:
    """Update cached unread count on an inbox read-receipt push (inside caller tx)."""
    now = datetime.now(UTC).isoformat()
    with contextlib.suppress(sqlite3.OperationalError):
        conn.execute(
            "UPDATE dialogs_cache SET unread = ?, updated_at = ? WHERE peer_id = ?",
            (max(int(still_unread_count), 0), now, peer_id),
        )
