"""Normalize CLI chat references and verify resolved peer identity.

Telethon treats a bare digit string as a phone number, so the documented
"dialog id" form must become an int before get_entity(). Its memory cache is
keyed by bare ids, and display names can match several session rows, so reads
and writes verify negative marked ids and expected peers.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from telethon import utils
from telethon.tl import types

from tgcli import safety
from tgcli.client import cached_peers, has_username
from tgcli.errors import PolicyError
from tgcli.tg_errors import unless_refused


def parse(chat: str) -> int | str:
    if chat.lstrip("-").isdigit():
        return int(chat)
    return chat


SAVED_MESSAGES = "Saved Messages"


def display_name(entity) -> str:
    """A chat's name as Telegram shows it to the owner; their own chat is
    Saved Messages, not their first name."""
    if getattr(entity, "is_self", None) is True:
        return SAVED_MESSAGES
    return (
        getattr(entity, "title", None)
        or getattr(entity, "first_name", None)
        or getattr(entity, "username", None)
        or str(getattr(entity, "id", ""))
    )


def marked_peer_id(entity) -> int | None:
    try:
        return utils.get_peer_id(entity)
    except TypeError:
        return None


async def _input_peer_id(tg, peer) -> int | None:
    if isinstance(peer, types.InputPeerSelf):
        self_id = getattr(getattr(tg, "_mb_entity_cache", None), "self_id", None)
        if self_id is not None:
            return int(self_id)
        me = await tg.get_me()
        return None if me is None else marked_peer_id(me)
    return marked_peer_id(peer)


async def resolve(tg, chat):
    """Resolve a target without accepting a different marked peer.

    Telethon's memory cache is keyed by bare ids, so even a negative marked
    id can resolve to a user or another chat type with the same bare id.
    Validate the full peer identity before a caller reads or returns data.
    Positive bare ids keep the CLI's existing, type-ambiguous resolution.
    """
    ref = parse(chat) if isinstance(chat, str) else chat
    if isinstance(ref, int):
        safety.enforce_peer_allowed(ref)
    entity = await tg.get_entity(ref)
    actual = marked_peer_id(entity)
    safety.enforce_peer_allowed(actual)
    if isinstance(ref, int) and ref < 0:
        if actual is not None and actual != ref:
            raise ValueError("resolved peer does not match the marked dialog id")
    return entity


async def resolve_with[T](
    tg, chat, fetch: Callable[[Any], Awaitable[tuple[T, Any]]]
) -> tuple[Any, T]:
    """Read a chat by its cached peer and take its entity from the reply.

    `fetch(peer)` returns its result and the chat entity Telegram sent with
    it, or None. A reply that names the chat replaces the lookup `resolve`
    would send; an empty one, a refusal or a username that moved falls back
    to `resolve`, so the chat that is read stays the one `resolve` finds.
    """
    ref = parse(chat) if isinstance(chat, str) else chat
    if isinstance(ref, int):
        safety.enforce_peer_allowed(ref)
    for peer, fits in await _cached_peers(tg, ref):
        answer, _ = await unless_refused(fetch(peer))
        if answer is None:
            continue
        result, seen = answer
        if seen is None:
            entity = await resolve(tg, ref)
            if await _same_peer(tg, entity, peer):
                return entity, result
            return entity, (await fetch(entity))[0]
        if await _same_peer(tg, seen, peer) and fits(seen):
            safety.enforce_peer_allowed(marked_peer_id(seen))
            return seen, result
    entity = await resolve(tg, ref)
    return entity, (await fetch(entity))[0]


async def _cached_peers(tg, ref) -> list[tuple[Any, Callable[[Any], bool]]]:
    if isinstance(ref, int) or ref.lower() in ("me", "self"):
        peer, refusal = await unless_refused(tg.get_input_entity(ref))
        if refusal is not None:
            return []
        if isinstance(ref, int) and ref < 0 and await _input_peer_id(tg, peer) != ref:
            return []
        return [(peer, lambda entity: True)]
    return [
        (peer, _with_username(username))
        for peer, username in cached_peers(tg.session, ref)
    ]


def _with_username(username: str | None) -> Callable[[Any], bool]:
    if username is None:
        return lambda entity: True
    return lambda entity: has_username(entity, username)


async def _same_peer(tg, entity, peer) -> bool:
    actual = marked_peer_id(entity)
    return actual is not None and actual == await _input_peer_id(tg, peer)


async def resolve_input(
    tg,
    chat,
    *,
    expected_peer_id: int | None = None,
) -> Any:
    """Resolve an input peer, checking negative marked ids and expected peer id."""
    ref = parse(chat) if isinstance(chat, str) else chat
    if isinstance(ref, int):
        safety.enforce_peer_allowed(ref)
    peer = await tg.get_input_entity(ref)
    if isinstance(peer, types.TLObject):
        actual = await _input_peer_id(tg, peer)
        safety.enforce_peer_allowed(actual)
        if isinstance(ref, int) and ref < 0 and actual != ref:
            raise ValueError("resolved peer does not match the marked dialog id")
        if expected_peer_id is not None and actual != expected_peer_id:
            raise PolicyError("resolved peer did not match the expected target peer")
    return peer
