"""tgcli's TelegramClient: resolves a known @username without ResolveUsername.

Telethon's ``get_entity("@name")`` always sends contacts.ResolveUsername,
which Telegram caps at about 200 a day per account and then answers with a
FloodWait of up to a day. The session already maps every username it has
seen to a peer, so a cached ``@name`` is fetched by peer (users.GetUsers or
channels.GetChannels) instead. The fresh entity is used only while Telegram
still reports that username on it; a username that moved to someone else, or
a peer that refuses us, falls through to ResolveUsername as before.

A display name is tried against every session row that carries it, not only
the first, and a peer that refuses us is skipped. ``get_input_entity`` takes
the same path, so a commit targets the peer its preview showed.

It also never logs in Telethon's live-updates machinery. tgcli handles no
pushed updates (`archive sync` asks for its own difference), yet a stock
client spends updates.GetState and updates.GetDifference on every connect and
then chases update gaps with more GetDifference calls for as long as it runs.
Built with `receive_updates=False`, it asks Telegram for no pushes, skips
that login and drops the updates that ride on RPC results. The GetUsers that
proves the session is authorized also answers the command's own `get_me()`.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from pathlib import Path
from typing import Any, cast

from telethon import TelegramClient, utils
from telethon.sessions import SQLiteSession
from telethon.tl import functions, types

from tgcli import cooldown, pace
from tgcli.errors import RateLimitError
from tgcli.state_paths import restrict_file
from tgcli.tg_errors import FLOOD_ERRORS, unless_refused


def _enable_session_wal(session: Any) -> None:
    if not isinstance(session, SQLiteSession):
        return
    filename = getattr(session, "filename", None)
    if not filename or filename == ":memory:":
        return
    with contextlib.suppress(sqlite3.Error, OSError):
        cursor = session._cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{filename}{suffix}")
            if sidecar.exists():
                restrict_file(sidecar)


_FORWARD_CIDS = frozenset({functions.messages.ForwardMessagesRequest.CONSTRUCTOR_ID})
_SEND_CIDS = frozenset(
    {
        functions.messages.SendMessageRequest.CONSTRUCTOR_ID,
        functions.messages.SendMediaRequest.CONSTRUCTOR_ID,
        functions.messages.SendMultiMediaRequest.CONSTRUCTOR_ID,
        functions.messages.EditMessageRequest.CONSTRUCTOR_ID,
    }
)
_MEDIA_CIDS = frozenset(
    {
        functions.upload.GetFileRequest.CONSTRUCTOR_ID,
        functions.upload.SaveFilePartRequest.CONSTRUCTOR_ID,
        functions.upload.SaveBigFilePartRequest.CONSTRUCTOR_ID,
        functions.messages.UploadMediaRequest.CONSTRUCTOR_ID,
    }
)
_READ_CIDS = frozenset(
    {
        functions.messages.GetHistoryRequest.CONSTRUCTOR_ID,
        functions.channels.GetParticipantsRequest.CONSTRUCTOR_ID,
        functions.messages.GetDiscussionMessageRequest.CONSTRUCTOR_ID,
        functions.messages.GetPeerDialogsRequest.CONSTRUCTOR_ID,
    }
)


def _bucket_for_cids(cids: list[int]) -> str | None:
    for cid in cids:
        if cid in _FORWARD_CIDS:
            return "forward"
        if cid in _SEND_CIDS:
            return "send"
        if cid in _MEDIA_CIDS:
            return "media"
        if cid in _READ_CIDS:
            return "read"
    return None


class Client(TelegramClient):
    _cached_me: types.User | None = None
    _cooldown_path: Path | None = None

    def _record_long_flood(self, cids: list[int], flood: BaseException) -> None:
        if self._cooldown_path is None:
            return
        seconds = int(getattr(flood, "seconds", 0) or 0)
        if seconds <= pace.FLOOD_SLEEP_THRESHOLD:
            return
        for cid in cids:
            cooldown.record(self._cooldown_path, cid, seconds)

    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        cids = cooldown.request_constructor_ids(request)
        bucket = _bucket_for_cids(cids)
        if self._cooldown_path is not None:
            for cid in cids:
                left = cooldown.remaining(self._cooldown_path, cid)
                if left is not None:
                    raise RateLimitError(
                        f"method is rate limited for {left}s; no request was sent",
                        retry_after=left,
                    )
        if self._request_retries != 0:
            tracked = [*cids, functions.InvokeWithoutUpdatesRequest.CONSTRUCTOR_ID]
            before = {cid: self._flood_waited_requests.get(cid) for cid in tracked}
            started = time.time()
            try:
                result = await super()._call(
                    sender,
                    request,
                    ordered=ordered,
                    flood_sleep_threshold=flood_sleep_threshold,
                )
            except FLOOD_ERRORS as flood:
                pace.record_flood(max(int(flood.seconds), 1), bucket=bucket)
                self._record_long_flood(cids, flood)
                raise
            for cid in tracked:
                after = self._flood_waited_requests.get(cid)
                if after is not None and after != before[cid]:
                    pace.record_flood(max(round(after - started), 1), bucket=bucket)
                    break
            return result
        threshold = (
            pace.FLOOD_SLEEP_THRESHOLD
            if flood_sleep_threshold is None
            else flood_sleep_threshold
        )
        for attempt in range(pace.FLOOD_MAX_RETRIES + 1):
            try:
                return await super()._call(
                    sender,
                    request,
                    ordered=ordered,
                    flood_sleep_threshold=0,
                )
            except FLOOD_ERRORS as flood:
                wait = max(int(flood.seconds), 1)
                pace.record_flood(wait, bucket=bucket)
                left = pace.remaining()
                if (
                    attempt >= pace.FLOOD_MAX_RETRIES
                    or wait > threshold
                    or (left is not None and wait > left)
                ):
                    self._record_long_flood(cids, flood)
                    raise
                for cid in cids:
                    self._flood_waited_requests.pop(cid, None)
                self._flood_waited_requests.pop(
                    functions.InvokeWithoutUpdatesRequest.CONSTRUCTOR_ID, None
                )
                await asyncio.sleep(wait)

    async def connect(self) -> None:
        self._cached_me = None
        _enable_session_wal(self.session)
        await super().connect()

    async def get_me(self, input_peer: bool = False):
        if self._cached_me is None or input_peer:
            me = await super().get_me(input_peer=input_peer)
            if not input_peer and isinstance(me, types.User):
                self._cached_me = me
            return me
        return self._cached_me

    async def _on_login(self, user):
        if not self._no_updates:
            return await super()._on_login(user)
        self._mb_entity_cache.set_self_user(user.id, user.bot, user.access_hash)
        self._authorized = True
        return user

    async def _update_loop(self) -> None:
        if not self._no_updates:
            return await super()._update_loop()
        while True:
            await self._updates_queue.get()

    async def get_entity(self, entity):
        if isinstance(entity, str):
            cached = await self._cached_username(entity)
            if cached is not None:
                return cached
            if _is_display_name(entity):
                return await self._by_display_name(entity)
        return await super().get_entity(entity)

    async def get_input_entity(self, peer):
        if isinstance(peer, str) and _is_display_name(peer):
            entity = await self._by_display_name(peer)
            return cast(types.TypeInputPeer, utils.get_input_peer(entity))
        return await super().get_input_entity(peer)

    async def _by_display_name(self, name: str):
        for marked_id, access_hash in _rows_named(self.session, name):
            peer = _input_peer(marked_id, access_hash)
            fresh, _ = await unless_refused(super().get_entity(peer))
            if fresh is not None:
                return fresh
        raise ValueError(f'Cannot find any entity corresponding to "{name}"')

    async def _cached_username(self, ref: str):
        username, is_invite = utils.parse_username(ref)
        if not username or is_invite:
            return None
        session: Any = self.session
        row = session.get_entity_rows_by_username(username)
        if not row:
            return None
        if utils.resolve_id(row[0])[1] is types.PeerChat:
            return None
        fresh, _ = await unless_refused(super().get_entity(_input_peer(*row)))
        if fresh is None or not has_username(fresh, username):
            return None
        return fresh


def _is_display_name(ref: str) -> bool:
    if utils.parse_phone(ref) or ref.lower() in ("me", "self"):
        return False
    username, is_invite = utils.parse_username(ref)
    return not username and not is_invite


def _rows_named(session: Any, name: str) -> list[tuple[int, int]]:
    if isinstance(session, SQLiteSession):
        cursor = session._cursor()
        try:
            return cursor.execute(
                "select id, hash from entities where name = ?", (name,)
            ).fetchall()
        finally:
            cursor.close()
    row = session.get_entity_rows_by_name(name)
    return [row] if row else []


def cached_peers(
    session: Any, ref: str
) -> list[tuple[types.TypeInputPeer, str | None]]:
    """Peers the session file maps `ref` to, each with the username to confirm."""
    if _is_display_name(ref):
        return [(_input_peer(*row), None) for row in _rows_named(session, ref)]
    username, is_invite = utils.parse_username(ref)
    if not username or is_invite:
        return []
    row = session.get_entity_rows_by_username(username)
    if not row or utils.resolve_id(row[0])[1] is types.PeerChat:
        return []
    return [(_input_peer(*row), username)]


def _input_peer(marked_id: int, access_hash: int) -> types.TypeInputPeer:
    real_id, kind = utils.resolve_id(marked_id)
    if kind is types.PeerUser:
        return types.InputPeerUser(real_id, access_hash)
    if kind is types.PeerChannel:
        return types.InputPeerChannel(real_id, access_hash)
    return types.InputPeerChat(real_id)


def has_username(entity, username: str) -> bool:
    return username.lower() in _usernames(entity)


def _usernames(entity) -> set[str]:
    names = {getattr(entity, "username", None)}
    names.update(item.username for item in getattr(entity, "usernames", None) or ())
    return {name.lower() for name in names if name}
