"""Live CDC mutations: PTS gap recovery, edit-as-reply history, poll updates,
profile drift sync, and opt-in tombstone deletions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import functions, types
from telethon.tl.types.updates import (
    ChannelDifference,
    ChannelDifferenceEmpty,
    ChannelDifferenceTooLong,
)

from tgcli import confirm, safety
from tgcli.clone import (
    attribution,
    init_peers,
    journal,
    send as clone_send,
    snapshot,
    state,
    topics,
    transport,
)
from tgcli.clone.legs import AnyLeg
from tgcli.output import note
from tgcli.tg_errors import NOT_REFUSALS

EDIT_PREFIX = "✏️ Изменено:\n\n"


@dataclass(frozen=True)
class ChannelDelta:
    pts: int | None
    edited: list[Any]
    deleted_ids: list[int]


def is_video_processing(message: object) -> bool:
    """True while Telegram is still transcoding a freshly uploaded video."""
    return bool(getattr(message, "video_processing_pending", False))


def _edit_timestamp(message: object) -> int:
    edit_date = getattr(message, "edit_date", None)
    if edit_date is None:
        return 0
    if isinstance(edit_date, (int, float)):
        return int(edit_date)
    return int(edit_date.timestamp())


async def collect_channel_difference(tg, channel, pts: int) -> ChannelDelta:
    """Fetch edits and deletions since ``pts`` via `updates.getChannelDifference`."""
    try:
        diff = await tg(
            functions.updates.GetChannelDifferenceRequest(
                channel=channel,
                filter=types.ChannelMessagesFilterEmpty(),
                pts=pts,
                limit=100,
            )
        )
    except NOT_REFUSALS:
        raise
    except Exception:
        return ChannelDelta(pts=pts, edited=[], deleted_ids=[])

    if isinstance(diff, ChannelDifferenceEmpty):
        return ChannelDelta(pts=int(diff.pts), edited=[], deleted_ids=[])
    if isinstance(diff, ChannelDifferenceTooLong):
        dialog = getattr(diff, "dialog", None)
        next_pts = getattr(dialog, "pts", None)
        return ChannelDelta(
            pts=int(next_pts) if isinstance(next_pts, int) else pts,
            edited=[],
            deleted_ids=[],
        )
    if isinstance(diff, ChannelDifference):
        edited: list[Any] = []
        deleted_ids: list[int] = []
        for upd in getattr(diff, "other_updates", None) or ():
            if isinstance(upd, types.UpdateEditChannelMessage):
                edited.append(upd.message)
            elif isinstance(upd, types.UpdateDeleteChannelMessages):
                deleted_ids.extend(int(mid) for mid in upd.messages)
        return ChannelDelta(
            pts=int(diff.pts),
            edited=edited,
            deleted_ids=deleted_ids,
        )
    return ChannelDelta(pts=pts, edited=[], deleted_ids=[])


async def apply_edit(
    run: clone_send.SendRun,
    destination,
    leg: AnyLeg,
    source,
    message,
    *,
    topic_dest: int | None = None,
) -> str | None:
    """Apply one source edit according to the owner's policy:

    - Polls: refresh the snapshot text in-place via ``EditMessageRequest``.
    - Regular posts/comments: preserve the original copy untouched and post the
      edited version as a reply to it so edit history is never overwritten.

    Returns ``"poll"``, ``"edit"``, or ``None`` when skipped/already applied.
    """
    orig_dest_id = leg.dest_for_raw(message.id)
    if orig_dest_id is None:
        return None
    edit_ts = _edit_timestamp(message)
    prior_ts = leg.last_raw_edit_date(message.id)
    if edit_ts > 0 and edit_ts <= prior_ts:
        return None

    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaPoll):
        rendered, entities, poll_marker = await snapshot.render(
            run.tg, message, peer=source, account_alias=run.account_alias
        )
        if poll_marker is not None:
            run.poll_votes.append(poll_marker)
        entities = await clone_send._prepare_entities(run, entities)
        run.audit("clone-sync-poll-update", [message.id], dest_id=orig_dest_id)
        try:
            await run.paces.send.call(
                lambda: run.tg(
                    functions.messages.EditMessageRequest(
                        peer=destination,
                        id=orig_dest_id,
                        message=rendered,
                        entities=entities,
                        no_webpage=True,
                    )
                )
            )
        except telethon_errors.MessageNotModifiedError:
            pass
        if edit_ts > 0:
            leg.record_raw_edit_date(message.id, edit_ts)
            state.save(run.clone_state)
        return "poll"

    reply_to = types.InputReplyToMessage(reply_to_msg_id=orig_dest_id)
    if topic_dest is not None:
        reply_to = topics.place(reply_to, topic_dest)
    plan = transport.TransportPlan(
        mode="reuploaded",
        reply_to=reply_to,
        reply_flattened=False,
        needs_author=leg.source_kind != "broadcast",
        body_prefix=EDIT_PREFIX,
    )
    author = None
    if plan.needs_author:
        author = await attribution.author_of(
            run.tg, source, message, run.me, run.author_cache
        )
    random_ids = [confirm.random_id()]
    overflow: list = []
    journal.begin(run.clone_state, leg, "edit", [message.id], random_ids=random_ids)
    run.audit("clone-sync-edit-reply", [message.id], reply_to_dest_id=orig_dest_id)
    response = await clone_send.reupload_batch(
        run,
        destination,
        [message],
        random_ids,
        reply_to,
        author,
        plan,
        source=source,
        by_reference=not getattr(source, "noforwards", False)
        and not getattr(message, "noforwards", False),
        overflow=overflow,
    )
    applied_ts = edit_ts if edit_ts > 0 else prior_ts + 1
    [dest_id] = clone_send._settle(
        run,
        leg,
        response,
        random_ids,
        "the edit reply",
        lambda ids: leg.record_raw_edit(message.id, ids[0], applied_ts),
    )
    await clone_send.send_caption_rests(
        run,
        destination,
        leg,
        overflow,
        {message.id: dest_id},
        threaded=True,
    )
    return "edit"


async def apply_deletes(
    tg,
    destination,
    clone_state: state.CloneState,
    leg: AnyLeg,
    deleted_ids: list[int],
    account_alias: str,
    *,
    mirror_deletes: bool,
) -> int:
    """Keep deleted messages as an archive by default; mirror deletions only
    when ``mirror_deletes=True``."""
    if not mirror_deletes or not deleted_ids:
        return 0
    dest_ids = [
        dest_id for sid in deleted_ids if (dest_id := leg.dest_for_raw(sid)) is not None
    ]
    if not dest_ids:
        return 0
    safety.append_audit(
        "clone-sync-tombstone-delete",
        account_alias,
        {"clone_id": clone_state.clone_id, "destination_ids": dest_ids},
    )
    await tg.delete_messages(destination, dest_ids)
    return len(dest_ids)


async def sync_profile_drift(
    tg,
    source_entity,
    destination,
    clone_state: state.CloneState,
    account_alias: str,
    *,
    force_check: bool = False,
) -> bool:
    """Sync source title, description, and avatar drift onto destination with
    zero extra RPCs when nothing changed."""
    current_title = attribution.display_name(source_entity)
    photo = getattr(source_entity, "photo", None)
    photo_id = getattr(photo, "photo_id", None)
    title_drifted = bool(current_title and current_title != clone_state.source_title)
    avatar_drifted = (
        photo_id is not None
        and clone_state.avatar_for(source_entity.id) is not None
        and clone_state.avatar_for(source_entity.id) != photo_id
    )
    if not (force_check or title_drifted or avatar_drifted):
        return False

    changed = False
    if title_drifted:
        new_dest_title = attribution.destination_title(current_title)
        if getattr(destination, "title", None) != new_dest_title:
            safety.append_audit(
                "clone-sync-title-drift",
                account_alias,
                {"clone_id": clone_state.clone_id, "title": new_dest_title},
            )
            try:
                await tg(
                    functions.channels.EditTitleRequest(
                        channel=destination, title=new_dest_title
                    )
                )
                destination.title = new_dest_title
                changed = True
            except telethon_errors.ChatNotModifiedError:
                pass
        clone_state.source_title = current_title
        clone_state.destination_title = getattr(destination, "title", new_dest_title)
        state.save(clone_state)

    if force_check or avatar_drifted:
        try:
            await init_peers.copy_profile(
                tg, source_entity, destination, account_alias, clone_state
            )
            changed = True
        except NOT_REFUSALS:
            raise
        except Exception as exc:
            note(f"warning: clone profile drift sync skipped: {exc}")
    return changed
