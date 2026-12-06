"""Phase 2 of clone sync: copy a source discussion group into the clone's own.

Anchors are Telegram's auto-forwards of channel posts into the linked group.
They already exist on both sides, so they are never copied — they are only read,
as the source-anchor -> source-post map that lets a comment find the destination
thread it belongs to.
"""

from typing import cast

from telethon import errors as telethon_errors
from telethon.tl import types

from tgcli import pace
from tgcli.clone import batching, discussion, journal, legs, replies, state
from tgcli.clone.ids import SourceCommentId, SourcePostId
from tgcli.clone.state import Comments
from tgcli.errors import PolicyError
from tgcli.tg_errors import NOT_REFUSALS, unless_refused


def _anchor_posts(
    messages, source_channel_id
) -> dict[SourceCommentId, SourcePostId] | None:
    """Anchor id -> source post id for a batch of Telegram's own auto-forwards,
    or None when the batch is real content. A channel album auto-forwards as an
    album, so an anchor batch can carry several messages."""
    found = {
        SourceCommentId(message.id): discussion.autoforward_post_id(
            message, source_channel_id
        )
        for message in messages
    }
    if all(post_id is None for post_id in found.values()):
        return None
    if any(post_id is None for post_id in found.values()):
        raise PolicyError("clone discussion anchor album is incomplete")
    return cast(dict[SourceCommentId, SourcePostId], found)


async def sync_phase(
    tg,
    clone_state,
    source_channel,
    destination,
    copy_batch,
    counters,
    limited,
    resolve_ctx,
    *,
    posts_exhausted: bool = False,
    flush=None,
) -> bool:
    """Copy the source discussion group into the clone's. Parent posts that
    this phase needs must already be mapped, or a cross-leg comment whose
    parent sits beyond the posts cursor defers instead of
    flattening — unless the posts leg is already exhausted, in which case
    that parent is permanently gone and flattens. Returns True when the
    --limit stop landed inside this phase."""
    leg = legs.discussion(clone_state)

    def degrade() -> None:
        clone_state.clear_discussion_progress()
        clone_state.comments = Comments.UNAVAILABLE
        state.save(clone_state)

    source_group = getattr(resolve_ctx, "source_group", None)
    if source_group is None:
        source_group, refusal = await unless_refused(
            tg.get_entity(types.PeerChannel(clone_state.discussion_source_peer_id))
        )
        if refusal is not None:
            degrade()
            return False
    group = getattr(resolve_ctx, "destination_group", None)
    if group is None:
        group = await discussion.destination_group(
            tg, clone_state.discussion_destination_peer_id
        )
        resolve_ctx.destination_group = group
    tail = await journal.guard_tail(
        tg,
        group,
        leg,
        clone_state.max_discussion_destination_id(),
        "discussion destination",
        lambda item: (
            getattr(item, "action", None) is not None
            or discussion.autoforward_post_id(item, destination.id) is not None
        ),
    )
    if (anchor_cache := getattr(resolve_ctx, "anchor_cache", None)) is not None:
        discussion.index_anchors(tail, destination.id, anchor_cache)
    resolve_ctx.source_group = source_group
    resolve_ctx.source_channel_id = source_channel.id
    resolve_ctx.destination = destination

    events = aiter(
        batching.plan(
            tg.iter_messages(
                source_group,
                min_id=leg.cursor,
                reverse=True,
                wait_time=pace.PAGE_WAIT_S,
            )
        )
    )
    pending_cursor_skips = 0
    cursor_save_batch = 50

    async def _flush(*, save_cursor: bool = True) -> None:
        nonlocal pending_cursor_skips
        if flush is not None:
            await flush()
        if save_cursor and pending_cursor_skips:
            state.save(clone_state)
            pending_cursor_skips = 0

    while True:
        try:
            event = await anext(events)
        except StopAsyncIteration:
            await _flush()
            break
        except NOT_REFUSALS:
            raise
        except (ValueError, telethon_errors.RPCError):
            await _flush()
            degrade()
            return False
        if limited():
            await _flush()
            return True
        if pace.exhausted():
            await _flush()
            return False
        if isinstance(event, batching.ServiceSkip):
            await _flush(save_cursor=False)
            counters["skipped_service"] += 1
            leg.cursor = event.message_id
            pending_cursor_skips += 1
        elif (posts := _anchor_posts(event.messages, source_channel.id)) is not None:
            await _flush(save_cursor=False)
            if not posts_exhausted and any(
                post_id > clone_state.cursor for post_id in posts.values()
            ):
                await _flush()
                return False
            resolve_ctx.anchors.update(posts)
            counters["skipped_autoforward"] += len(posts)
            leg.cursor = event.messages[-1].id
            pending_cursor_skips += 1
        else:
            classified = replies.target(
                event.messages,
                leg,
                source_group,
                posts_cursor=clone_state.cursor,
                posts_exhausted=posts_exhausted,
            )
            if classified is not None and classified.kind == "deferred":
                await _flush()
                return False
            pending_cursor_skips = 0
            await copy_batch(event.messages, leg, source_group, group)
            continue
        if pending_cursor_skips >= cursor_save_batch:
            state.save(clone_state)
            pending_cursor_skips = 0
    return False
