"""Copy supported Telegram chats into user-owned channels."""

import secrets

from telethon.tl import functions, types

from tgcli import safety
from tgcli.clone import (
    attribution,
    ergonomics,
    init_peers,
    resolve,
    roster,
    state,
    topics,
)
from tgcli.clone.state import Comments
from tgcli.clone.status import half_initialized, list_clones
from tgcli.errors import PolicyError
from tgcli.output import note
from tgcli.tg_errors import unless_refused

__all__ = ["half_initialized", "init_clone", "list_clones"]


async def init_clone(
    tg,
    source: str,
    account_alias: str,
    *,
    replace: bool = False,
    no_comments: bool = False,
) -> dict:
    entity, source_kind, source_title = await resolve.resolve_source(tg, source)
    me = await tg.get_me()
    with state.slot_lock(state.clone_id(me.id, entity.id, source_kind)):
        return await _init_slot(
            tg,
            entity,
            source_kind,
            source_title,
            me,
            account_alias,
            replace=replace,
            no_comments=no_comments,
        )


async def _init_slot(
    tg,
    entity,
    source_kind,
    source_title: str,
    me,
    account_alias: str,
    *,
    replace: bool,
    no_comments: bool,
) -> dict:
    """Initialize a clone slot in resumable phases: supersede on --replace,
    load or start the clone, find or create its destination, title it, copy the
    profile and discussion, then mute and file the peers."""
    clone_id = state.resolve_slot(me.id, entity.id, source_kind)
    if replace and (
        archived := state.supersede(clone_id, (roster.path_for(clone_id),))
    ):
        safety.append_audit(
            "clone-init-replace",
            account_alias,
            {"clone_id": clone_id, "archived": [path.name for path in archived]},
        )
    clone_state, disable_comments, fresh_marker = _load_for_init(
        clone_id,
        entity,
        source_kind,
        source_title,
        me,
        no_comments=no_comments,
    )
    destination = await _destination(
        tg, clone_state, clone_id, account_alias, fresh_marker=fresh_marker
    )
    titled = await _shape_destination(
        tg, clone_state, destination, clone_id, account_alias
    )
    full_chat = await init_peers.copy_profile(
        tg,
        entity,
        destination,
        account_alias,
        clone_state,
    )
    if disable_comments:
        clone_state.comments = Comments.DISABLED
        state.save(clone_state)
    else:
        await init_peers.init_discussion(
            tg,
            destination,
            clone_state,
            full_chat,
            account_alias,
            clone_id,
            fresh_marker=fresh_marker,
        )
    applied = await _apply_ergonomics(
        tg, clone_state, destination, clone_id, account_alias
    )
    return {
        "clone": {
            "id": clone_state.clone_id,
            "source": {
                "id": clone_state.source_peer_id,
                "title": clone_state.source_title,
                "kind": clone_state.source_kind,
            },
            "destination": {
                "id": clone_state.destination_peer_id,
                "title": getattr(destination, "title", titled),
            },
            "comments": clone_state.comments,
            "status": "ready",
        },
        "ergonomics": applied,
    }


def _load_for_init(
    clone_id: str,
    entity,
    source_kind,
    source_title: str,
    me,
    *,
    no_comments: bool,
) -> tuple[state.CloneState, bool, bool]:
    """The clone to initialize, with its creation marker saved, whether
    it copies posts only, and whether the marker was newly generated."""
    try:
        existing = state.load(clone_id)
    except PolicyError as exc:
        raise PolicyError(
            f"{exc}; re-run clone init --replace to supersede it"
        ) from exc
    clone_state = existing or state.CloneState.new(
        account_user_id=me.id,
        source_peer_id=entity.id,
        source_title=source_title,
        source_kind=source_kind,
    )
    if clone_state.source_kind != source_kind:
        raise PolicyError("clone source kind no longer matches initialized state")
    disable_comments = no_comments or clone_state.comments == Comments.DISABLED
    paused = clone_state.comments == Comments.NONE and clone_state.discussion_linked
    if disable_comments and (clone_state.comments == Comments.ENABLED or paused):
        raise PolicyError(
            "clone init --no-comments cannot disable an existing linked discussion; "
            "re-run with --replace to start a fresh posts-only clone"
        )
    fresh_marker = clone_state.creation_marker is None
    if fresh_marker:
        nonce = secrets.token_hex(3)
        clone_state.creation_marker = f"tgcli-clone-{clone_id[:12]}-{nonce}"
    state.save(clone_state)
    return clone_state, disable_comments, fresh_marker


async def _destination(
    tg,
    clone_state: state.CloneState,
    clone_id: str,
    account_alias: str,
    *,
    fresh_marker: bool = False,
):
    """The recorded destination, else the one a crashed init created under
    this clone's marker, else a new one; recorded before it is returned."""
    forum = clone_state.destination_kind == "forum"
    shape_ok = (
        topics.is_forum_destination if forum else init_peers.is_private_owned_broadcast
    )
    if clone_state.destination_peer_id is not None:
        destination = await resolve.resolve_destination(
            tg, clone_state.destination_peer_id
        )
        if not shape_ok(destination):
            kind_name = "forum megagroup" if forum else "broadcast channel"
            raise PolicyError(f"clone destination is not a private owned {kind_name}")
        return destination
    marker = clone_state.creation_marker
    assert marker is not None
    valid: list = []
    wrong_shape: list = []
    if not fresh_marker:
        valid, wrong_shape = await init_peers.marker_candidates(tg, marker, shape_ok)
    if len(valid) + len(wrong_shape) > 1:
        raise PolicyError("clone destination marker matched multiple channels")
    if wrong_shape:
        raise PolicyError("clone destination marker matched a channel with wrong shape")
    if valid:
        destination = valid[0]
    else:
        safety.append_audit("clone-init-create", account_alias, {"clone_id": clone_id})
        update = await tg(
            topics.create_request(marker)
            if forum
            else functions.channels.CreateChannelRequest(
                title=marker, about="", broadcast=True, megagroup=False
            ),
        )
        candidates = [
            item
            for item in getattr(update, "chats", ())
            if shape_ok(item, title=marker)
        ]
        if len(candidates) != 1:
            raise PolicyError("Telegram did not return the created private channel")
        destination = candidates[0]
    clone_state.destination_peer_id = destination.id
    state.save(clone_state)
    return destination


async def _shape_destination(
    tg, clone_state: state.CloneState, destination, clone_id: str, account_alias: str
) -> str:
    """Turn a forum destination's topics on and give it the clone's title."""
    forum = clone_state.destination_kind == "forum"
    if forum and not getattr(destination, "forum", False):
        safety.append_audit("clone-init-forum", account_alias, {"clone_id": clone_id})
    if forum:
        await topics.ensure_forum(lambda request: tg(request), destination)
    titled = attribution.destination_title(clone_state.source_title)
    if getattr(destination, "title", None) != titled:
        safety.append_audit("clone-init-title", account_alias, {"clone_id": clone_id})
        await tg(
            functions.channels.EditTitleRequest(channel=destination, title=titled),
        )
        destination.title = titled
    resolve.record_destination_name(clone_state, destination)
    state.save(clone_state)
    return titled


async def _apply_ergonomics(
    tg, clone_state: state.CloneState, destination, clone_id: str, account_alias: str
) -> dict:
    """Mute the destination and its discussion group and file them in the
    "Clone" folder."""
    peers = [destination]
    discussion_unresolved = False
    if clone_state.discussion_destination_peer_id is not None:
        group, refusal = await unless_refused(
            tg.get_entity(types.PeerChannel(clone_state.discussion_destination_peer_id))
        )
        if refusal is None:
            peers.append(group)
        else:
            discussion_unresolved = True
            note(
                "warning: clone mute skipped for discussion peer "
                f"{clone_state.discussion_destination_peer_id}: unresolved"
            )
    safety.append_audit("clone-init-ergonomics", account_alias, {"clone_id": clone_id})
    applied = await ergonomics.apply(tg, peers)
    if discussion_unresolved:
        applied["muted"] = False
    return applied
