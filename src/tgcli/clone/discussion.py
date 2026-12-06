"""Discussion groups: detection, linking and anchors for comment clones."""

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli.clone import topics
from tgcli.clone.ids import DestCommentId, DestPostId
from tgcli.errors import PolicyError

PEER_UNAVAILABLE = (
    ValueError,
    telethon_errors.ChannelPrivateError,
    telethon_errors.ChannelInvalidError,
    telethon_errors.ChatForbiddenError,
)


def linked_chat_id(full_channel) -> int | None:
    """ChannelFull.linked_chat_id only. linked_monoforum_id is a monoforum,
    not a comment section (live-proven on @groks) — never read it."""
    chat_id = getattr(full_channel, "linked_chat_id", None)
    if type(chat_id) is not int or chat_id <= 0:
        return None
    return chat_id


def is_discussion_destination(entity, *, title: str | None = None) -> bool:
    """Private owned megagroup that is not a forum."""
    return topics.is_forum_destination(entity, title=title) and not getattr(
        entity, "forum", False
    )


def autoforward_post_id(message, source_channel_id: int) -> int | None:
    """Source post id if message is Telegram's auto-forward anchor for
    source_channel_id, else None. Matches fwd_from.saved_from_peer +
    saved_from_msg_id (live-proven)."""
    header = getattr(message, "fwd_from", None)
    if not isinstance(header, types.MessageFwdHeader):
        return None
    peer = header.saved_from_peer
    if not isinstance(peer, types.PeerChannel) or peer.channel_id != source_channel_id:
        return None
    post_id = header.saved_from_msg_id
    if type(post_id) is not int or not 0 < post_id <= 2_147_483_647:
        return None
    return post_id


async def scan_tail(
    tg, destination, recorded_last_id, label, expected
) -> tuple[list, list]:
    """Return `(unexpected, full_tail)` past `recorded_last_id`, oldest first."""
    latest = await tg.get_messages(destination, limit=1)
    destination_last_id = latest[0].id if latest else 0
    if recorded_last_id is not None and recorded_last_id > destination_last_id:
        raise PolicyError(
            f"clone {label} recorded tail is missing; manual repair is required"
        )
    baseline = recorded_last_id or 1
    if destination_last_id <= baseline:
        return [], []
    tail = await tg.get_messages(destination, limit=destination_last_id - baseline)
    ordered = sorted((item for item in tail if item.id > baseline), key=lambda i: i.id)
    unexpected = [item for item in ordered if not expected(item)]
    return unexpected, ordered


async def unexpected_tail(tg, destination, recorded_last_id, label, expected) -> list:
    """Messages past the recorded tail that `expected` does not vouch for,
    oldest first. A recorded tail Telegram no longer has refuses outright."""
    unexpected, _ = await scan_tail(tg, destination, recorded_last_id, label, expected)
    return unexpected


def index_anchors(
    messages,
    destination_channel_id: int,
    cache: dict[DestPostId, DestCommentId | None],
) -> int:
    """Populate `cache[dest_post_id] = dest_anchor_id` from auto-forwards in a
    discussion tail scan, avoiding per-post GetDiscussionMessageRequest RPCs."""
    indexed = 0
    for item in messages:
        post_id = autoforward_post_id(item, destination_channel_id)
        if post_id is None:
            continue
        key = DestPostId(post_id)
        if key not in cache:
            cache[key] = DestCommentId(item.id)
            indexed += 1
    return indexed


async def destination_group(tg, peer_id: int):
    """The clone's recorded discussion group, checked for the owned shape."""
    try:
        group = await tg.get_entity(types.PeerChannel(peer_id))
    except PEER_UNAVAILABLE:
        raise PolicyError("clone discussion destination is unavailable") from None
    if not is_discussion_destination(group):
        raise PolicyError(
            "clone discussion destination is not a private owned megagroup"
        )
    return group


async def adopt(
    tg,
    mutate,
    marker_candidates,
    marker,
    recorded_peer_id,
    on_create,
    *,
    fresh_marker: bool = False,
):
    """The recorded peer, else the single marker-matched group, else a fresh
    one. Same marker discipline as the destination channel."""
    if recorded_peer_id is not None:
        try:
            return await tg.get_entity(types.PeerChannel(recorded_peer_id))
        except PEER_UNAVAILABLE:
            raise PolicyError("clone discussion group is unavailable") from None
    valid: list = []
    wrong_shape: list = []
    if not fresh_marker:
        valid, wrong_shape = await marker_candidates(marker, is_discussion_destination)
    if len(valid) + len(wrong_shape) > 1:
        raise PolicyError("clone discussion marker matched multiple groups")
    if wrong_shape:
        raise PolicyError("clone discussion marker matched a group with wrong shape")
    if valid:
        return valid[0]
    on_create()
    update = await mutate(topics.create_request(marker))
    candidates = [
        item
        for item in getattr(update, "chats", ())
        if is_discussion_destination(item, title=marker)
    ]
    if len(candidates) != 1:
        raise PolicyError("Telegram did not return the created discussion group")
    return candidates[0]


async def ensure_linked(mutate, channel, group) -> None:
    """Idempotent: unhide pre-history, then SetDiscussionGroupRequest. Telegram
    answers a no-op with an error rather than silence, and both no-ops are the
    normal path (live-proven): a megagroup it just created already shows its
    history, and crash recovery re-links an already-linked pair."""
    for request, benign in (
        (
            functions.channels.TogglePreHistoryHiddenRequest(
                channel=group, enabled=False
            ),
            telethon_errors.ChatNotModifiedError,
        ),
        (
            functions.channels.SetDiscussionGroupRequest(
                broadcast=channel, group=group
            ),
            telethon_errors.LinkNotModifiedError,
        ),
    ):
        try:
            await mutate(request)
        except benign:
            pass


async def anchor_for(
    mutate,
    destination_channel,
    destination_post_id: DestPostId,
    cache: dict[DestPostId, DestCommentId | None],
) -> DestCommentId | None:
    """Destination anchor message id in the discussion group, via
    messages.getDiscussionMessage. Cached per run; None when Telegram
    returns no anchor."""
    if destination_post_id in cache:
        return cache[destination_post_id]
    response = await mutate(
        functions.messages.GetDiscussionMessageRequest(
            peer=destination_channel, msg_id=destination_post_id
        )
    )
    anchors = [
        getattr(item, "id", None)
        for item in (getattr(response, "messages", None) or ())
    ]
    found = [
        item for item in anchors if type(item) is int and 0 < item <= 2_147_483_647
    ]
    anchor = DestCommentId(found[0]) if found else None
    cache[destination_post_id] = anchor
    return anchor
