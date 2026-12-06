"""Exhaustive bounded exploration of archive completeness, on the real code.

Not an abstract model: every transition runs the real ``backfill_one`` and
``sync_archive`` against a real SQLite store, with Telegram replaced by a
small deterministic server. The explorer walks every reachable state of a
bounded world (one private chat, a handful of messages, one edit, one lost
stretch of updates, one fault per run) breadth-first, and from every state
checks the one property the archive exists for:

    Completeness: once the faults stop, repeating ``archive sync`` and
    ``archive backfill`` reaches a store that holds every message the chat
    has.

A violation comes back as the shortest sequence of operations that reaches a
state from which a message can no longer be recovered.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from telethon import errors as telethon_errors
from telethon.tl.functions.updates import GetDifferenceRequest, GetStateRequest
from telethon.tl.types import Message, PeerUser, UpdateEditMessage, User
from telethon.tl.types.updates import (
    Difference,
    DifferenceEmpty,
    DifferenceTooLong,
    State,
)

from tgcli import pace
from tgcli.archive import (
    backfill as backfill_mod,
    changes_cursor,
    schema,
    store as store_mod,
    sync as sync_mod,
)
from tgcli.errors import RateLimitError
from tgcli.tg_errors import FLOOD_ERRORS

PEER = 7
ME = 42
DAY = datetime(2026, 1, 2, tzinfo=UTC)
USER = User(id=PEER, access_hash=2, first_name="Alice", username="alice")
FAULTS = ("kill", "flood", "error")


class Killed(BaseException):
    """The process died: no handler of the code under test runs."""


@dataclass(frozen=True)
class Bounds:
    history: int = 5
    posts: int = 1
    edits: int = 1
    forgets: int = 1
    page: int = 2
    faults: tuple[str, ...] = FAULTS
    synced_first: bool = False


@dataclass(frozen=True)
class World:
    """The server's side plus the store's bytes.

    ``log`` is the account's update log; a stored cursor is an index into it.
    ``floor`` is how much of the log the server has forgotten: a difference
    asked from before it answers ``differenceTooLong``.
    """

    server: tuple[int, ...]
    log: tuple[tuple[str, int], ...] = ()
    floor: int = 0
    edited: tuple[int, ...] = ()
    db: bytes = b""
    shape: tuple = ()


def _message(message_id: int, *, edited: bool) -> Message:
    return Message(
        id=message_id,
        peer_id=PeerUser(PEER),
        message=f"m{message_id}" + (" (edited)" if edited else ""),
        date=DAY,
        out=False,
        edit_date=DAY if edited else None,
    )


def _state(world: World) -> State:
    return State(pts=len(world.log), qts=0, date=DAY, seq=0, unread_count=0)


class Server:
    """Telegram for one private chat; fails its ``fault[0]``-th operation."""

    def __init__(self, world: World, fault: tuple[int, str] | None = None):
        self.world = world
        self.fault = fault
        self.operations = 0

    def _tick(self) -> None:
        index, self.operations = self.operations, self.operations + 1
        if self.fault is None or self.fault[0] != index:
            return
        kind = self.fault[1]
        if kind == "kill":
            raise Killed
        if kind == "flood":
            raise telethon_errors.FloodWaitError(request=None, capture=30)
        raise ConnectionError("connection lost")

    def _one(self, message_id: int) -> Message:
        return _message(message_id, edited=message_id in self.world.edited)

    async def __call__(self, request):
        self._tick()
        world = self.world
        if isinstance(request, GetStateRequest):
            return _state(world)
        assert isinstance(request, GetDifferenceRequest), request
        if request.pts < world.floor:
            return DifferenceTooLong(pts=len(world.log))
        events = world.log[request.pts :]
        if not events:
            return DifferenceEmpty(date=DAY, seq=0)
        return Difference(
            new_messages=[self._one(mid) for kind, mid in events if kind == "new"],
            new_encrypted_messages=[],
            other_updates=[
                UpdateEditMessage(message=self._one(mid), pts=0, pts_count=1)
                for kind, mid in events
                if kind == "edit"
            ],
            chats=[],
            users=[USER],
            state=_state(world),
        )

    async def get_entity(self, ref):
        self._tick()
        return USER

    async def iter_messages(
        self,
        entity,
        *,
        limit=None,
        min_id=0,
        offset_id=0,
        reverse=False,
        wait_time=None,
    ):
        ids = [mid for mid in sorted(self.world.server) if mid > min_id]
        if offset_id:
            ids = [mid for mid in ids if mid < offset_id]
        if not reverse:
            ids.reverse()
        for mid in ids[:limit]:
            self._tick()
            yield self._one(mid)

    async def iter_dialogs(self):
        self._tick()
        top = max(self.world.server, default=0)
        yield SimpleNamespace(
            id=PEER, entity=USER, message=SimpleNamespace(id=top) if top else None
        )


def _open(db: bytes) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", cached_statements=0)
    conn.row_factory = sqlite3.Row
    conn.create_function("tgcli_casefold", 1, schema._casefold)
    if db:
        conn.deserialize(db)
    else:
        conn.executescript(schema._SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version={schema.SCHEMA_VERSION}")
        store_mod.ensure_meta(conn, account_user_id=ME, account_alias="main")
    return conn


def _restore(conn: sqlite3.Connection, db: bytes) -> None:
    if conn.in_transaction:
        conn.rollback()
    conn.deserialize(db)


def _stored_ids_from(conn: sqlite3.Connection) -> tuple[int, ...]:
    rows = conn.execute(
        "SELECT message_id FROM messages WHERE peer_id = ? ORDER BY message_id",
        (PEER,),
    ).fetchall()
    return tuple(int(row[0]) for row in rows)


def stored_ids(db: bytes) -> tuple[int, ...]:
    conn = _open(db)
    try:
        return _stored_ids_from(conn)
    finally:
        conn.close()


def summary(conn: sqlite3.Connection) -> tuple:
    """What of the store decides its future: rows, ranges, cursor, queue."""
    rows = conn.execute(
        "SELECT message_id, edited_at FROM messages WHERE peer_id = ? "
        "ORDER BY message_id",
        (PEER,),
    ).fetchall()
    state = store_mod.get_sync_state(conn, PEER)
    account = store_mod.read_account_sync(conn)
    cursor = account["changes_cursor"]
    return (
        tuple((int(row[0]), row[1] is not None) for row in rows),
        None
        if state is None
        else (
            state["oldest_id"],
            state["newest_id"],
            state["more"],
            state["last_backfill_at"] is not None,
        ),
        None if cursor is None else changes_cursor.decode(cursor).pts,
        tuple(account["pending_catchups"]),
        json.dumps(account["gaps"], sort_keys=True),
    )


async def _exec(
    conn: sqlite3.Connection,
    world: World,
    action,
    fault: tuple[int, str] | None,
) -> tuple[tuple, int]:
    """Run one real operation on `conn` starting from `world.db`."""
    _restore(conn, world.db)
    server = Server(world, fault)
    try:
        await action(server, conn)
    except (Killed, RateLimitError, ConnectionError, *FLOOD_ERRORS):
        pass
    finally:
        if conn.in_transaction:
            conn.rollback()
    return summary(conn), server.operations


def _backfill(limit: int):
    async def action(server, conn):
        await backfill_mod.backfill_one(
            server, conn, str(PEER), limit=limit, account_user_id=ME
        )

    return action


def _sync(budget: int):
    async def action(server, conn):
        await sync_mod.sync_archive(
            server,
            conn,
            account_user_id=ME,
            max_events=budget,
            max_dialogs=10,
            max_media=0,
            account_alias="main",
            account_dir=Path("/nonexistent"),
        )

    return action


async def _settle_missing(
    conn: sqlite3.Connection, world: World, rounds: int = 40
) -> tuple[int, ...]:
    """Run clean syncs and backfills on `conn` until the store stops changing."""
    _restore(conn, world.db)
    before = world.shape
    sync_all = _sync(100)
    backfill_all = _backfill(100)
    for _ in range(rounds):
        for action in (sync_all, backfill_all):
            server = Server(world, None)
            try:
                await action(server, conn)
            except (Killed, RateLimitError, ConnectionError, *FLOOD_ERRORS):
                pass
            finally:
                if conn.in_transaction:
                    conn.rollback()
        after = summary(conn)
        if after == before:
            have = set(_stored_ids_from(conn))
            return tuple(mid for mid in world.server if mid not in have)
        before = after
    raise AssertionError("the store never settled")


@dataclass(frozen=True)
class Result:
    states: int
    violation: tuple[str, ...] | None
    missing: tuple[int, ...] = ()


async def _explore(bounds: Bounds, max_states: int) -> Result:
    conn = _open(b"")
    try:
        start = World(
            server=tuple(range(1, bounds.history + 1)),
            db=conn.serialize(),
            shape=summary(conn),
        )
        with _fast_pacing(bounds):
            if bounds.synced_first:
                shape, _ = await _exec(conn, start, _sync(100), None)
                start = replace(start, db=conn.serialize(), shape=shape)

            def key(world: World) -> tuple:
                return (world.server, world.log, world.floor, world.shape)

            settled: dict[tuple, tuple[int, ...]] = {}
            seen = {key(start)}
            queue: deque[tuple[World, tuple[str, ...]]] = deque([(start, ())])
            actions = (
                (f"backfill --limit {bounds.page}", _backfill(bounds.page)),
                ("sync", _sync(100)),
                (f"sync --max-events {bounds.page}", _sync(bounds.page)),
            )

            while queue:
                world, path = queue.popleft()
                probe = key(world)
                lost = settled.get(probe)
                if lost is None:
                    lost = await _settle_missing(conn, world)
                    settled[probe] = lost
                if lost:
                    return Result(len(seen), path, lost)

                posted = sum(1 for kind, _ in world.log if kind == "new")
                edits = sum(1 for kind, _ in world.log if kind == "edit")
                pure: list[tuple[str, World]] = []
                if posted < bounds.posts:
                    new_id = max(world.server, default=0) + 1
                    pure.append(
                        (
                            f"post {new_id}",
                            replace(
                                world,
                                server=(*world.server, new_id),
                                log=(*world.log, ("new", new_id)),
                            ),
                        )
                    )
                if edits < bounds.edits:
                    for mid in world.server:
                        if mid not in world.edited:
                            pure.append(
                                (
                                    f"edit {mid}",
                                    replace(
                                        world,
                                        log=(*world.log, ("edit", mid)),
                                        edited=(*world.edited, mid),
                                    ),
                                )
                            )
                if world.floor < len(world.log) and bounds.forgets:
                    pure.append(
                        (
                            "server forgets its update log",
                            replace(world, floor=len(world.log)),
                        )
                    )
                for label, following in pure:
                    next_key = key(following)
                    if next_key in seen:
                        continue
                    seen.add(next_key)
                    if len(seen) > max_states:
                        raise AssertionError("state limit exceeded")
                    queue.append((following, (*path, label)))

                for name, action in actions:
                    shape, operations = await _exec(conn, world, action, None)
                    next_key = (world.server, world.log, world.floor, shape)
                    if next_key not in seen:
                        seen.add(next_key)
                        if len(seen) > max_states:
                            raise AssertionError("state limit exceeded")
                        queue.append(
                            (
                                replace(world, db=conn.serialize(), shape=shape),
                                (*path, name),
                            )
                        )
                    for index in range(operations):
                        for kind in bounds.faults:
                            shape, _ = await _exec(conn, world, action, (index, kind))
                            next_key = (world.server, world.log, world.floor, shape)
                            if next_key not in seen:
                                seen.add(next_key)
                                if len(seen) > max_states:
                                    raise AssertionError("state limit exceeded")
                                queue.append(
                                    (
                                        replace(
                                            world, db=conn.serialize(), shape=shape
                                        ),
                                        (*path, f"{name} [{kind} at request {index}]"),
                                    )
                                )
            return Result(len(seen), None)
    finally:
        conn.close()


def explore(bounds: Bounds | None = None, *, max_states: int = 200_000) -> Result:
    """Walk every reachable state breadth-first; from each one settle the
    store and require that no message of the chat is missing."""
    return asyncio.run(_explore(bounds or Bounds(), max_states))


class _fast_pacing:
    """No waits between pages, and catch-up pages as small as the bounds."""

    def __init__(self, bounds: Bounds):
        self.page = bounds.page

    def __enter__(self):
        self.saved = (pace.PAGE_WAIT_S, sync_mod.CATCHUP_LIMIT)
        pace.PAGE_WAIT_S = 0.0
        sync_mod.CATCHUP_LIMIT = self.page

    def __exit__(self, *exc):
        pace.PAGE_WAIT_S, sync_mod.CATCHUP_LIMIT = self.saved
