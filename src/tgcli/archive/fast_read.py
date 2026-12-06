"""Archive-first fast path for `tg read` and `tg search`."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tgcli import state_paths
from tgcli.archive import search as archive_search_mod
from tgcli.config import Account, Config, load_config

ARCHIVE_FRESH_SECONDS = 120


def _archive_db(alias: str, config: Config | None = None) -> Path:
    cfg = config if config is not None else load_config()
    root = (
        cfg.archive_root.expanduser()
        if cfg.archive_root is not None
        else state_paths.state_dir() / "archive"
    )
    return root / alias / "archive.db"


def _open_fresh(alias: str, config: Config | None = None) -> sqlite3.Connection | None:
    db_path = _archive_db(alias, config)
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT last_sync_at, gap_json FROM account_sync WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        conn.close()
        return None
    if row is None or not row["last_sync_at"] or row["gap_json"]:
        conn.close()
        return None
    try:
        synced = datetime.fromisoformat(row["last_sync_at"])
    except ValueError:
        conn.close()
        return None
    if synced.tzinfo is None:
        synced = synced.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - synced).total_seconds()
    if age < 0 or age > ARCHIVE_FRESH_SECONDS:
        conn.close()
        return None
    return conn


def _resolve_peer(conn: sqlite3.Connection, chat: str) -> sqlite3.Row | None:
    ref = chat.strip()
    if not ref:
        return None
    if ref.lstrip("-").isdigit():
        try:
            peer_id = int(ref)
        except ValueError:
            peer_id = None
        if peer_id is not None:
            row = conn.execute(
                "SELECT * FROM sync_state WHERE peer_id = ?", (peer_id,)
            ).fetchone()
            if row is not None:
                return row
    bare = ref.lstrip("@").casefold()
    rows = conn.execute("SELECT * FROM sync_state").fetchall()
    exact: list[sqlite3.Row] = []
    for row in rows:
        username = (row["username"] or "").lstrip("@").casefold()
        chat_ref = (row["chat_ref"] or "").strip().casefold()
        title = (row["title"] or "").strip().casefold()
        if (
            (username and username == bare)
            or (chat_ref and chat_ref == ref.casefold())
            or (title and title == ref.casefold())
        ):
            exact.append(row)
    return exact[0] if len(exact) == 1 else None


def _entity_id(peer_id: int, kind: str | None) -> int:
    if (
        kind in ("channel", "broadcast", "megagroup", "forum")
        and peer_id <= -1_000_000_000_000
    ):
        return abs(peer_id) - 1_000_000_000_000
    if kind == "basic" and peer_id < 0:
        return abs(peer_id)
    return peer_id


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def try_read(
    alias: str,
    chat: str,
    *,
    limit: int,
    before_id: int | None = None,
    after_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    topic: int | None = None,
    config: Config | None = None,
) -> dict[str, Any] | None:
    """Serve `tg read` from a fresh local archive.db when coverage is complete."""
    if topic is not None:
        return None
    conn = _open_fresh(alias, config)
    if conn is None:
        return None
    try:
        peer = _resolve_peer(conn, chat)
        if peer is None:
            return None
        peer_id = int(peer["peer_id"])
        more = bool(peer["more"])
        clauses = ["peer_id = ?"]
        params: list[Any] = [peer_id]
        if before_id is not None:
            clauses.append("message_id < ?")
            params.append(before_id)
        if after_id is not None:
            clauses.append("message_id > ?")
            params.append(after_id)
        sql = (
            f"SELECT message_id, date, payload FROM messages "
            f"WHERE {' AND '.join(clauses)} ORDER BY message_id DESC"
        )
        messages: list[dict[str, Any]] = []
        hit_since = False
        for row in conn.execute(sql, params):
            msg_dt = _parse_iso(row["date"])
            if until is not None and msg_dt is not None and msg_dt >= until:
                continue
            if since is not None and msg_dt is not None and msg_dt < since:
                hit_since = True
                break
            messages.append(json.loads(row["payload"]))
            if len(messages) >= limit:
                break
        if more and len(messages) < limit and not hit_since and after_id is None:
            return None
        ids = [int(item["id"]) for item in messages]
        name = peer["title"] or peer["chat_ref"] or chat
        return {
            "dialog": {"id": _entity_id(peer_id, peer["kind"]), "name": name},
            "messages": messages,
            "page": {
                "oldest_id": min(ids) if ids else None,
                "newest_id": max(ids) if ids else None,
            },
            "source": "archive",
        }
    except (sqlite3.Error, ValueError, KeyError):
        return None
    finally:
        conn.close()


def try_search(
    alias: str,
    chat: str | None,
    query: str,
    *,
    limit: int,
    from_user: str | None = None,
    since: datetime | None = None,
    config: Config | None = None,
) -> dict[str, Any] | None:
    """Serve single-chat `tg search` from a fresh, complete local archive.db."""
    if chat is None or from_user is not None:
        return None
    conn = _open_fresh(alias, config)
    if conn is None:
        return None
    try:
        peer = _resolve_peer(conn, chat)
        if peer is None or bool(peer["more"]):
            return None
        peer_id = int(peer["peer_id"])
        cleaned = archive_search_mod.validate_query(query)
        fts_query, _ = archive_search_mod.build_match(cleaned)
        rows = conn.execute(
            "SELECT m.date, m.payload "
            "FROM messages_fts f "
            "JOIN messages m "
            "  ON m.peer_id = f.peer_id AND m.message_id = f.message_id "
            "WHERE f.peer_id = ? AND messages_fts MATCH ? "
            "ORDER BY m.message_id DESC",
            (peer_id, fts_query),
        ).fetchall()
        found: list[dict[str, Any]] = []
        for row in rows:
            msg_dt = _parse_iso(row["date"])
            if since is not None and msg_dt is not None and msg_dt < since:
                continue
            found.append(json.loads(row["payload"]))
            if len(found) > limit:
                break
        name = peer["title"] or peer["chat_ref"] or chat
        return {
            "dialog": {"id": _entity_id(peer_id, peer["kind"]), "name": name},
            "query": query,
            "messages": found[:limit],
            "more": len(found) > limit,
            "source": "archive",
        }
    except (sqlite3.Error, ValueError, KeyError):
        return None
    finally:
        conn.close()


def try_command(args: Any, account: Account) -> dict[str, Any] | None:
    """Attempt to answer `read` or `search` from a fresh local archive."""
    if getattr(args, "live", False):
        return None
    command = getattr(args, "command", None)
    with contextlib.suppress(Exception):
        if command == "read":
            return try_read(
                account.alias,
                args.chat,
                limit=args.limit,
                before_id=args.before_id,
                after_id=args.after_id,
                since=args.since,
                until=args.until,
                topic=args.topic,
            )
        if command == "search" and not getattr(args, "all", False):
            return try_search(
                account.alias,
                args.chat,
                args.query,
                limit=args.limit,
                from_user=args.from_user,
                since=args.since,
            )
    return None
