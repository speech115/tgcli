"""Archive-first fast path for `tg dialogs`, `tg read`, and `tg search`."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tgcli import keep as keep_mod, safety, state_paths
from tgcli.archive import (
    dialogs_cache as dialogs_cache_mod,
    search as archive_search_mod,
)
from tgcli.config import Account, Config, load_config

ARCHIVE_FRESH_SECONDS = 120
LISTENER_FRESH_SECONDS = 1020

_ACTIVE_CONFIG: ContextVar[Config | None] = ContextVar(
    "tgcli_fast_read_config", default=None
)


@contextmanager
def use_config(config: Config | None):
    """Share an already-loaded `Config` with archive-first reads on this call."""
    token = _ACTIVE_CONFIG.set(config)
    try:
        yield
    finally:
        _ACTIVE_CONFIG.reset(token)


def _archive_db(alias: str, config: Config | None = None) -> Path:
    cfg = config if config is not None else (_ACTIVE_CONFIG.get() or load_config())
    root = (
        cfg.archive_root.expanduser()
        if cfg.archive_root is not None
        else state_paths.state_dir() / "archive"
    )
    return root / alias / "archive.db"


def _open_fresh(
    alias: str, config: Config | None = None, *, listener_live: bool = False
) -> sqlite3.Connection | None:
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
            "SELECT last_sync_at, gap_json, pending_catchups_json "
            "FROM account_sync WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        conn.close()
        return None
    if row is None or not row["last_sync_at"] or row["gap_json"]:
        conn.close()
        return None
    pending_raw = row["pending_catchups_json"]
    if pending_raw and pending_raw not in ("[]", "null"):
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
    max_age = LISTENER_FRESH_SECONDS if listener_live else ARCHIVE_FRESH_SECONDS
    if age < 0 or age > max_age:
        conn.close()
        return None
    return conn


def _resolve_peer(conn: sqlite3.Connection, chat: str) -> sqlite3.Row | None:
    ref = chat.strip()
    if not ref:
        return None
    if ref.casefold() in ("me", "self"):
        meta = conn.execute("SELECT account_user_id FROM meta WHERE id = 1").fetchone()
        if meta is None:
            return None
        return conn.execute(
            "SELECT * FROM sync_state WHERE peer_id = ?",
            (int(meta["account_user_id"]),),
        ).fetchone()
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
        kind in ("channel", "broadcast", "megagroup", "forum", "group")
        and peer_id <= -1_000_000_000_000
    ):
        return abs(peer_id) - 1_000_000_000_000
    if kind in ("basic", "group") and peer_id < 0:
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
    listener_live: bool = False,
) -> dict[str, Any] | None:
    """Serve `tg read` from a fresh local archive.db when coverage is complete."""
    if topic is not None:
        return None
    conn = _open_fresh(alias, config, listener_live=listener_live)
    if conn is None:
        return None
    try:
        peer = _resolve_peer(conn, chat)
        if peer is None:
            return None
        peer_id = int(peer["peer_id"])
        safety.enforce_peer_allowed(peer_id)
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
        if more and after_id is not None:
            oldest = peer["oldest_id"]
            if oldest is None or after_id < int(oldest):
                return None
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
    listener_live: bool = False,
) -> dict[str, Any] | None:
    """Serve single-chat `tg search` from a fresh, complete local archive.db."""
    if chat is None or from_user is not None:
        return None
    conn = _open_fresh(alias, config, listener_live=listener_live)
    if conn is None:
        return None
    try:
        peer = _resolve_peer(conn, chat)
        if peer is None or bool(peer["more"]):
            return None
        peer_id = int(peer["peer_id"])
        safety.enforce_peer_allowed(peer_id)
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


def try_dialogs(
    alias: str,
    *,
    limit: int,
    unread_only: bool = False,
    kind: str | None = None,
    config: Config | None = None,
    listener_live: bool = False,
) -> dict[str, Any] | None:
    """Serve `tg dialogs` from a fresh local dialogs_cache in archive.db."""
    if unread_only:
        return None
    conn = _open_fresh(alias, config, listener_live=listener_live)
    if conn is None:
        return None
    try:
        meta = conn.execute(
            "SELECT updated_at, fetched_limit, has_more "
            "FROM dialogs_cache_meta WHERE id = 1"
        ).fetchone()
        if meta is None or not meta["updated_at"]:
            return None
        updated = _parse_iso(meta["updated_at"])
        if updated is None:
            return None
        age = (datetime.now(UTC) - updated).total_seconds()
        max_age = (
            LISTENER_FRESH_SECONDS
            if listener_live
            else dialogs_cache_mod.DIALOGS_CACHE_FRESH_SECONDS
        )
        if age < 0 or age > max_age:
            return None
        has_more = bool(meta["has_more"])
        fetched_limit = int(meta["fetched_limit"])
        if kind is not None and has_more:
            return None
        if kind is None and has_more and limit > fetched_limit:
            return None
        denied = safety.denied_peers(config.deny_chats if config else None)
        fetch_n = limit + 1 + len(denied)
        if kind is not None:
            rows = conn.execute(
                "SELECT peer_id, name, kind, username, unread, mentions, "
                "last_message_at FROM dialogs_cache WHERE kind = ? "
                "ORDER BY COALESCE(last_message_at, '') DESC, rank ASC LIMIT ?",
                (kind, fetch_n),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT peer_id, name, kind, username, unread, mentions, "
                "last_message_at FROM dialogs_cache "
                "ORDER BY COALESCE(last_message_at, '') DESC, rank ASC LIMIT ?",
                (fetch_n,),
            ).fetchall()
        dialogs = [
            {
                "id": int(row["peer_id"]),
                "name": str(row["name"]),
                "kind": str(row["kind"]),
                "username": row["username"],
                "unread": int(row["unread"]),
                "mentions": int(row["mentions"]),
                "last_message_at": row["last_message_at"],
            }
            for row in rows
            if int(row["peer_id"]) not in denied
        ]
        more = len(dialogs) > limit or (
            kind is None and has_more and limit >= fetched_limit
        )
        return {"dialogs": dialogs[:limit], "more": more, "source": "archive"}
    except (sqlite3.Error, ValueError, KeyError):
        return None
    finally:
        conn.close()


def try_command(
    args: Any, account: Account, *, config: Config | None = None
) -> dict[str, Any] | None:
    """Attempt to answer `dialogs`, `read`, or `search` from a fresh local archive."""
    if getattr(args, "live", False):
        return None
    from tgcli.errors import PolicyError

    command = getattr(args, "command", None)
    role = getattr(args, "session_role", None)
    listener_live = keep_mod.listener_alive(keep_mod.key(account.session, role))
    try:
        if command == "dialogs":
            return try_dialogs(
                account.alias,
                limit=args.limit,
                unread_only=bool(args.unread_only),
                kind=args.kind,
                config=config,
                listener_live=listener_live,
            )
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
                config=config,
                listener_live=listener_live,
            )
        if command == "search" and not getattr(args, "all", False):
            return try_search(
                account.alias,
                args.chat,
                args.query,
                limit=args.limit,
                from_user=args.from_user,
                since=args.since,
                config=config,
                listener_live=listener_live,
            )
    except PolicyError:
        raise
    except Exception:
        return None
    return None
