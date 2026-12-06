"""Direct pts-ordered application of Telegram live pushes into archive.db.

When ``tg-serve`` holds a session with updates enabled, Telegram pushes new,
edited, and deleted messages straight over the open MTProto socket. For
sequential private updates (``pts == cursor.pts + pts_count``) and in-scope
channel updates, writing the update directly into ``archive.db`` makes it
searchable within milliseconds and avoids triggering an ``archive sync`` RPC
round-trip. Any gap, unknown private peer, short update, or media needing
download falls back to ``archive sync``.
"""

from __future__ import annotations

import contextlib
import sqlite3
from typing import Any

from telethon import utils as telethon_utils
from telethon.tl import types

from tgcli import safety
from tgcli.archive import (
    changes as changes_engine,
    changes_cursor,
    dialogs_cache,
    store as store_mod,
    sync as sync_mod,
)
from tgcli.archive.changes_cursor import ChangesCursor
from tgcli.archive.schema import TRANSCRIBABLE_MEDIA_KINDS
from tgcli.commands import archive as archive_commands
from tgcli.errors import ConfigError, PolicyError

_DIRECT_PRIVATE = (
    types.UpdateNewMessage,
    types.UpdateEditMessage,
    types.UpdateDeleteMessages,
)
_DIRECT_CHANNEL = (
    types.UpdateNewChannelMessage,
    types.UpdateEditChannelMessage,
    types.UpdateDeleteChannelMessages,
)


def _needs_media(events: list[dict[str, Any]]) -> bool:
    for event in events:
        if event.get("type") not in ("message_new", "message_edit"):
            continue
        message = event.get("message") or {}
        if message.get("media_kind") in TRANSCRIBABLE_MEDIA_KINDS:
            return True
    return False


def _update_timestamp(update: object, fallback: int) -> int:
    message = getattr(update, "message", None)
    date = getattr(message, "date", None) if message is not None else None
    if date is None:
        return fallback
    return max(fallback, changes_engine._unix(date))


def _channel_peer_id(update: object) -> int | None:
    if isinstance(
        update, (types.UpdateNewChannelMessage, types.UpdateEditChannelMessage)
    ):
        peer = getattr(update.message, "peer_id", None)
        return telethon_utils.get_peer_id(peer) if peer is not None else None
    if isinstance(update, types.UpdateDeleteChannelMessages):
        return telethon_utils.get_peer_id(types.PeerChannel(update.channel_id))
    return None


def _touch_cached_dialogs(
    conn: sqlite3.Connection, events: list[dict[str, Any]]
) -> None:
    for event in events:
        if event.get("type") != "message_new":
            continue
        peer = event.get("peer")
        message = event.get("message") or {}
        if not isinstance(peer, int) or not isinstance(message, dict):
            continue
        dialogs_cache.touch_dialog(
            conn,
            peer,
            last_message_at=message.get("date"),
            outgoing=bool(message.get("out")),
        )


def _apply_private(conn: sqlite3.Connection, update: object) -> str:
    pts = getattr(update, "pts", None)
    pts_count = getattr(update, "pts_count", None)
    if (
        isinstance(pts, bool)
        or isinstance(pts_count, bool)
        or not isinstance(pts, int)
        or not isinstance(pts_count, int)
        or pts_count <= 0
    ):
        return "fallback"
    conn.execute("BEGIN IMMEDIATE")
    try:
        account = store_mod.read_account_sync(conn)
        raw_cursor = account.get("changes_cursor")
        if not raw_cursor or account.get("gap") or account.get("pending_catchups"):
            conn.rollback()
            return "fallback"
        try:
            cursor = changes_cursor.decode(raw_cursor)
        except PolicyError:
            conn.rollback()
            return "fallback"
        if pts <= cursor.pts:
            conn.rollback()
            return "duplicate"
        if pts != cursor.pts + pts_count:
            conn.rollback()
            return "fallback"
        events = changes_engine._map_update(
            update, chats=(), skipped={}, private_deletes=True
        )
        if not events or any(event.get("truncated") for event in events):
            conn.rollback()
            return "fallback"
        for event in events:
            if event.get("type") in ("message_new", "message_edit"):
                peer = event.get("peer")
                if not isinstance(peer, int):
                    conn.rollback()
                    return "fallback"
                if peer > 0 and store_mod.get_sync_state(conn, peer) is None:
                    conn.rollback()
                    return "fallback"
        sync_mod.apply_events(conn, events, commit=False)
        _touch_cached_dialogs(conn, events)
        new_cursor = ChangesCursor(
            pts=pts,
            qts=cursor.qts,
            date=_update_timestamp(update, cursor.date),
            seq=cursor.seq,
        )
        store_mod.write_account_sync(
            conn,
            changes_cursor=changes_cursor.encode(new_cursor),
            touch_sync=True,
        )
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    return "applied_needs_media" if _needs_media(events) else "applied"


def _apply_channel(
    conn: sqlite3.Connection, update: object, channels: frozenset[int]
) -> str:
    peer_id = _channel_peer_id(update)
    if peer_id is None or peer_id not in channels:
        return "ignore"
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not store_mod.in_explicit_scope(conn, peer_id):
            conn.rollback()
            return "ignore"
        account = store_mod.read_account_sync(conn)
        if peer_id in (account.get("pending_catchups") or ()):
            conn.rollback()
            return "fallback"
        state = store_mod.get_sync_state(conn, peer_id)
        if state is None:
            conn.rollback()
            return "fallback"
        pts = getattr(update, "pts", None)
        pts_count = getattr(update, "pts_count", None)
        stored_pts = state.get("channel_pts")
        next_channel_pts: int | None = None
        if (
            isinstance(stored_pts, int)
            and stored_pts > 0
            and not isinstance(pts, bool)
            and not isinstance(pts_count, bool)
            and isinstance(pts, int)
            and isinstance(pts_count, int)
            and pts_count > 0
        ):
            if pts <= stored_pts:
                conn.rollback()
                return "duplicate"
            if pts != stored_pts + pts_count:
                conn.rollback()
                return "fallback"
            next_channel_pts = pts
        events = changes_engine._map_update(
            update, chats=(), skipped={}, private_deletes=False
        )
        if not events or any(event.get("truncated") for event in events):
            conn.rollback()
            return "fallback"
        sync_mod.apply_events(conn, events, commit=False)
        _touch_cached_dialogs(conn, events)
        if next_channel_pts is not None:
            store_mod.upsert_sync_state(
                conn,
                peer_id,
                oldest_id=None,
                newest_id=None,
                more=bool(state["more"]),
                last_error=state.get("last_error"),
                channel_pts=next_channel_pts,
                touch_sync=True,
            )
        store_mod.write_account_sync(conn, touch_sync=True)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    return "applied_needs_media" if _needs_media(events) else "applied"


def apply_push(alias: str, update: object, channels: frozenset[int]) -> str:
    """Try to apply a pushed update directly to ``archive.db``.

    Returns one of ``"applied"``, ``"applied_needs_media"``, ``"duplicate"``,
    ``"ignore"``, or ``"fallback"``. Any SQLite or policy error returns
    ``"fallback"`` so the listener schedules a regular ``archive sync``.
    """
    try:
        if safety.readonly_env():
            return "fallback"
    except ConfigError:
        return "fallback"
    if not isinstance(update, (_DIRECT_PRIVATE, _DIRECT_CHANNEL)):
        return "fallback"
    path = archive_commands.db_path(alias)
    if not path.is_file():
        return "fallback"
    try:
        conn = store_mod.connect(path, verify=False)
    except (PolicyError, sqlite3.Error, OSError):
        return "fallback"
    try:
        if isinstance(update, _DIRECT_PRIVATE):
            return _apply_private(conn, update)
        return _apply_channel(conn, update, channels)
    except (PolicyError, sqlite3.Error, ValueError):
        return "fallback"
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()
