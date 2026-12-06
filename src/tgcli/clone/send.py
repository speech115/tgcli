"""Clone batch send execution: forward, snapshot, and reupload orchestration.

RPC send orchestration for a synced batch lives here so the command module
reads as sync glue rather than transfer mechanics.
"""

from __future__ import annotations

import asyncio
import copy
import shutil
from dataclasses import dataclass, field
from typing import Any

from telethon import errors as telethon_errors, utils as telethon_utils
from telethon.tl import functions, types

from tgcli import confirm, pace, safety
from tgcli.clone import (
    attribution,
    journal,
    quote_fallback,
    reforward,
    reupload,
    snapshot,
    state,
    topics,
)
from tgcli.clone.legs import AnyLeg
from tgcli.errors import PolicyError
from tgcli.output import note
from tgcli.tg_errors import TRANSIENT_ERRORS


class RunPace:
    """Adaptive request spacing for one sync run, shared by both of its legs."""

    def __init__(self) -> None:
        self.send = pace.Pace(
            pace.SEND_INTERVAL_S,
            min_interval=pace.SEND_MIN_INTERVAL_S,
            max_interval=pace.SEND_MAX_INTERVAL_S,
        )
        self.media = pace.Pace(
            pace.MEDIA_INTERVAL_S,
            min_interval=pace.MEDIA_MIN_INTERVAL_S,
            max_interval=pace.MEDIA_MAX_INTERVAL_S,
        )


@dataclass
class SendRun:
    """What every send of one sync run shares, so each step takes this
    instead of the same eight values one by one."""

    tg: Any
    clone_state: state.CloneState
    account_alias: str
    me: Any
    paces: RunPace
    progress: Any = None
    author_cache: dict = field(default_factory=dict)
    reforward_cache: dict | None = field(default_factory=dict)
    poll_votes: list = field(default_factory=list)

    def audit(self, action: str, source_ids, **extra) -> None:
        safety.append_audit(
            action,
            self.account_alias,
            {
                "clone_id": self.clone_state.clone_id,
                "source_message_ids": list(source_ids),
                **extra,
            },
        )


def _body_text(message, author, plan) -> tuple[str, list | None]:
    return quote_fallback.apply_body(message, author, plan)


FORWARD_BATCH_MAX = 50
ALBUM_MEDIA_CONCURRENCY = 3


def drops_author(leg: AnyLeg, messages) -> bool:
    """A broadcast clone hides the source-forward header on the channel's own
    posts, but a post that is itself a forward keeps drop_author=False so
    Telegram restores its original forward header instead of erasing the origin.
    """
    return leg.source_kind == "broadcast" and not any(
        getattr(message, "fwd_from", None) is not None for message in messages
    )


async def reupload_batch(
    run: SendRun,
    destination,
    messages,
    random_ids,
    reply_to,
    author,
    plan,
    *,
    by_reference=False,
    overflow,
):
    tg = run.tg
    source_ids = [m.id for m in messages]
    if by_reference:
        run.audit("clone-sync-reupload", source_ids)
        try:
            return await _send(
                run,
                destination,
                messages,
                random_ids,
                reply_to,
                author,
                plan,
                lambda message, album: _referenced(message),
                overflow,
            )
        except TRANSIENT_ERRORS:
            raise
        except telethon_errors.RPCError as exc:
            note(
                f"warning: clone media by reference refused ({exc}); reuploading "
                f"source message(s) {source_ids}"
            )
    cache = reupload.ensure_cache_dir(run.clone_state)
    downloads: dict[int, Any] = {}
    media_messages = [message for message in messages if _has_media(message)]

    async def fetch_one(message, semaphore: asyncio.Semaphore | None = None) -> None:
        if (cached := reupload.cached_download(message, cache)) is not None:
            downloads[message.id] = cached
            return
        if semaphore is None:
            await run.paces.media.wait()
            downloads[message.id] = await reupload.download_for_reupload(
                tg, message, cache, run.progress
            )
            return
        async with semaphore:
            await run.paces.media.wait()
            downloads[message.id] = await reupload.download_for_reupload(
                tg, message, cache, run.progress
            )

    if len(media_messages) <= 1:
        for message in media_messages:
            await fetch_one(message)
    else:
        semaphore = asyncio.Semaphore(ALBUM_MEDIA_CONCURRENCY)
        try:
            async with asyncio.TaskGroup() as group:
                for message in media_messages:
                    group.create_task(fetch_one(message, semaphore))
        except ExceptionGroup as eg:
            raise eg.exceptions[0] from eg
    if not by_reference:
        run.audit("clone-sync-reupload", source_ids)

    async def uploaded(message, album):
        media = await reupload.uploaded_media(
            tg, message, downloads[message.id], run.progress
        )
        if not album:
            return media
        stored = await tg(
            functions.messages.UploadMediaRequest(peer=destination, media=media)
        )
        input_media = telethon_utils.get_input_media(stored)
        input_media.spoiler = media.spoiler
        return input_media

    return await _send(
        run,
        destination,
        messages,
        random_ids,
        reply_to,
        author,
        plan,
        uploaded,
        overflow,
        parallel_album=True,
    )


def _has_media(message) -> bool:
    media = getattr(message, "media", None)
    return media is not None and not isinstance(media, types.MessageMediaWebPage)


async def _referenced(message):
    return telethon_utils.get_input_media(message.media)


async def _send(
    run: SendRun,
    destination,
    messages,
    random_ids,
    reply_to,
    author,
    plan,
    media_for,
    overflow,
    *,
    parallel_album: bool = False,
):
    """One SendMessage/SendMedia/SendMultiMedia for the batch; ``media_for``
    turns a source message into the InputMedia this send carries."""
    if len(messages) == 1:
        message = messages[0]
        media = getattr(message, "media", None)
        text, entities = _body_text(message, author, plan)
        if not _has_media(message):
            request = functions.messages.SendMessageRequest(
                peer=destination,
                message=text,
                random_id=random_ids[0],
                reply_to=reply_to,
                entities=entities,
                no_webpage=media is None,
            )
        else:
            request = functions.messages.SendMediaRequest(
                peer=destination,
                message=text,
                random_id=random_ids[0],
                reply_to=reply_to,
                entities=entities,
                media=await media_for(message, False),
            )
        return await _send_fitting_captions(run, request, messages, overflow)
    for message in messages:
        if not _has_media(message):
            raise PolicyError(f"clone album item is not reconstructable: {message.id}")
    if parallel_album:
        prepared: list[types.InputSingleMedia | None] = [None] * len(messages)
        semaphore = asyncio.Semaphore(ALBUM_MEDIA_CONCURRENCY)

        async def build_item(index: int, message, random_id: int) -> None:
            text, entities = _body_text(message, author if index == 0 else None, plan)
            async with semaphore:
                media = await media_for(message, True)
            prepared[index] = types.InputSingleMedia(
                media=media,
                random_id=random_id,
                message=text,
                entities=entities,
            )

        try:
            async with asyncio.TaskGroup() as group:
                for index, (message, random_id) in enumerate(
                    zip(messages, random_ids, strict=True)
                ):
                    group.create_task(build_item(index, message, random_id))
        except ExceptionGroup as eg:
            raise eg.exceptions[0] from eg
        multi_media = [item for item in prepared if item is not None]
    else:
        multi_media = []
        for index, (message, random_id) in enumerate(
            zip(messages, random_ids, strict=True)
        ):
            text, entities = _body_text(message, author if index == 0 else None, plan)
            multi_media.append(
                types.InputSingleMedia(
                    media=await media_for(message, True),
                    random_id=random_id,
                    message=text,
                    entities=entities,
                )
            )
    request = functions.messages.SendMultiMediaRequest(
        peer=destination, multi_media=multi_media, reply_to=reply_to
    )
    return await _send_fitting_captions(run, request, messages, overflow)


CAPTION_LIMIT = 1024


async def _send_fitting_captions(run: SendRun, request, messages, overflow):
    """Send ``request``; on MEDIA_CAPTION_TOO_LONG split every caption past
    ``CAPTION_LIMIT``, keep the head as the caption, retry once, and append
    ``(message, rest, entities)`` to ``overflow`` for the caller to send once
    the batch's mapping is saved. A refusal with no caption past the limit
    stands."""
    bodies = getattr(request, "multi_media", None) or [request]
    try:
        return await _send_without_unavailable_emoji(run, request, messages)
    except telethon_errors.MediaCaptionTooLongError:
        long_ones = [
            (message, body)
            for message, body in zip(messages, bodies, strict=True)
            if attribution.utf16_len(body.message or "") > CAPTION_LIMIT
        ]
        if not long_ones:
            raise
    run.audit("clone-sync-caption-fallback", [message.id for message, _ in long_ones])
    rests = []
    for message, body in long_ones:
        body.message, body.entities, rest, rest_entities = split_caption(
            body.message, body.entities
        )
        if rest:
            rests.append((message, rest, rest_entities))
    response = await _send_without_unavailable_emoji(run, request, messages)
    overflow.extend(rests)
    return response


def split_caption(text: str, entities) -> tuple[str, list | None, str, list | None]:
    """``text``, longer than ``CAPTION_LIMIT``, split into a head that fits it
    and the rest, each with the entities inside it, offsets rebased.

    The head ends at the last line break in its second half, else the last
    space there, else at the limit; whitespace at the seam is dropped. Counted
    in UTF-16 units, as Telegram counts; a surrogate pair is never split.
    """
    end = 0
    units = 0
    for char in text:
        width = attribution.utf16_len(char)
        if units + width > CAPTION_LIMIT:
            break
        units += width
        end += 1
    window = text[:end]
    floor = end // 2
    for separator in ("\n", " "):
        at = window.rfind(separator)
        if at > floor and window[:at].strip():
            end = at
            break
    head = text[:end].rstrip() or text[:end]
    rest = text[end:].lstrip()
    head_end = attribution.utf16_len(head)
    rest_start = attribution.utf16_len(text) - attribution.utf16_len(rest)
    if entities is None:
        return head, None, rest, None
    head_entities, rest_entities = [], []
    for entity in entities:
        stop = entity.offset + entity.length
        if entity.offset < head_end:
            clipped = copy.copy(entity)
            clipped.length = min(stop, head_end) - entity.offset
            head_entities.append(clipped)
        if stop > rest_start:
            moved = copy.copy(entity)
            moved.offset = max(entity.offset, rest_start) - rest_start
            moved.length = stop - rest_start - moved.offset
            rest_entities.append(moved)
    return head, head_entities, rest, rest_entities


async def send_caption_rests(
    run: SendRun, destination, leg: AnyLeg, overflow, destination_of, threaded
):
    """Send each caption's rest right after its post, as a reply to it when
    the batch sits in a thread or topic so the rest stays there too. Each rest
    is saved as the clone's own message, so the next run's tail guard knows it."""
    if not overflow:
        return
    run.audit("clone-sync-caption-rest", [message.id for message, _, _ in overflow])
    for message, rest, entities in overflow:
        destination_id = destination_of[message.id]
        random_id = confirm.random_id()
        request = functions.messages.SendMessageRequest(
            peer=destination,
            message=rest,
            random_id=random_id,
            reply_to=types.InputReplyToMessage(reply_to_msg_id=destination_id)
            if threaded
            else None,
            no_webpage=True,
            entities=entities,
        )
        journal.begin(run.clone_state, leg, "rest", [message.id])
        try:
            response = await _send_without_unavailable_emoji(run, request, [message])
        except Exception:
            note(
                f"warning: clone source message {message.id}: caption past "
                f"{CAPTION_LIMIT} characters was split and its rest was not sent; "
                f"the post is message {destination_id}"
            )
            raise
        [rest_id] = _settle(
            run,
            leg,
            response,
            [random_id],
            "the caption rest",
            lambda ids, source_id=message.id: leg.record_raw_caption_rest(
                source_id, ids[0]
            ),
        )
        note(
            f"warning: clone source message {message.id}: caption past "
            f"{CAPTION_LIMIT} characters (longer needs Premium) continues in "
            f"message {rest_id}"
        )


async def _send_without_unavailable_emoji(run: SendRun, request, messages):
    """Send ``request``; on DOCUMENT_INVALID drop the custom emoji Telegram can
    no longer resolve and retry once. Their Unicode text stays, so the copy
    loses only the custom look. If none proves unavailable, the error stands."""
    tg = run.tg
    bodies = getattr(request, "multi_media", None) or [request]
    try:
        return await run.paces.send.call(lambda: tg(request))
    except telethon_errors.DocumentInvalidError:
        wanted = {
            entity.document_id
            for body in bodies
            for entity in body.entities or ()
            if isinstance(entity, types.MessageEntityCustomEmoji)
        }
        unavailable = await _unavailable_emoji(tg, wanted) if wanted else set()
        if not unavailable:
            raise
    dropped = {}
    for message, body in zip(messages, bodies, strict=True):
        kept = [
            entity
            for entity in body.entities or ()
            if not isinstance(entity, types.MessageEntityCustomEmoji)
            or entity.document_id not in unavailable
        ]
        if len(kept) != len(body.entities or ()):
            dropped[message.id] = len(body.entities) - len(kept)
        body.entities = kept
    run.audit("clone-sync-emoji-fallback", dropped, document_ids=sorted(unavailable))
    response = await run.paces.send.call(lambda: tg(request))
    for message_id, count in dropped.items():
        note(
            f"warning: clone source message {message_id}: {count} unavailable "
            "custom emoji sent as plain text"
        )
    return response


async def _unavailable_emoji(tg, document_ids) -> set[int]:
    """Emoji whose document is gone or whose set answers STICKERSET_INVALID."""
    documents = await tg(
        functions.messages.GetCustomEmojiDocumentsRequest(
            document_id=sorted(document_ids)
        )
    )
    unavailable = set(document_ids) - {
        document.id for document in documents if isinstance(document, types.Document)
    }
    sets = {}
    for document in documents:
        for attribute in getattr(document, "attributes", ()):
            if not isinstance(attribute, types.DocumentAttributeCustomEmoji):
                continue
            stickerset = attribute.stickerset
            if isinstance(stickerset, types.InputStickerSetID):
                _, members = sets.setdefault(stickerset.id, (stickerset, []))
                members.append(document.id)
    for stickerset, members in sets.values():
        try:
            await tg(functions.messages.GetStickerSetRequest(stickerset, hash=0))
        except telethon_errors.StickersetInvalidError:
            unavailable.update(members)
    return unavailable


def _settle(run: SendRun, leg: AnyLeg, response, random_ids, what, record):
    """The one tail of every send: confirm what Telegram made, record it,
    clear the send intent and save, in that order (a crash before the save
    leaves the intent for ``journal.guard_tail`` to adopt)."""
    destination_ids = confirm.confirmed_ids(response, random_ids, what=what)
    record(destination_ids)
    journal.settle(run.clone_state, leg)
    state.save(run.clone_state)
    return destination_ids


async def forward_batch(
    run: SendRun,
    source,
    destination,
    leg: AnyLeg,
    messages,
    plan,
    *,
    topic_dest=None,
):
    """Copy one batch, by the transport ``plan`` chose, and record it."""
    tg = run.tg
    clone_state = run.clone_state
    source_ids = [message.id for message in messages]
    random_ids = [confirm.random_id() for _ in messages]
    reply_to = plan.reply_to
    if topic_dest is not None:
        reply_to = topics.place(reply_to, topic_dest)
    top_msg_id = None if topic_dest in (None, topics.GENERAL_TOPIC_ID) else topic_dest

    proven = None
    if run.reforward_cache is not None and reforward.eligible(leg, messages, plan):
        proven = await reforward.locate(
            tg, clone_state, messages[0], run.reforward_cache
        )
    author = None
    if plan.needs_author and proven is None:
        if (
            leg.source_kind == "broadcast"
            and getattr(messages[0], "fwd_from", None) is not None
        ):
            author = await attribution.forwarded_author_of(
                tg, messages[0], run.author_cache
            )
        else:
            author = await attribution.author_of(
                tg, source, messages[0], run.me, run.author_cache
            )
    mode = plan.mode
    overflow = []
    journal.begin(clone_state, leg, "batch", source_ids)
    if proven is not None:
        group, group_message_id = proven
        mode = "forwarded"
        run.audit(
            "clone-sync-reforward", source_ids, group_message_ids=[group_message_id]
        )
        response = await run.paces.send.call(
            lambda: tg(
                functions.messages.ForwardMessagesRequest(
                    from_peer=group,
                    id=[group_message_id],
                    random_id=random_ids,
                    to_peer=destination,
                    drop_author=False,
                    top_msg_id=top_msg_id,
                ),
            )
        )
    elif plan.mode == "snapshots":
        rendered_text, rendered_entities, poll_marker = await snapshot.render(
            tg,
            messages[0],
            peer=source,
            account_alias=run.account_alias,
        )
        if poll_marker is not None:
            run.poll_votes.append(poll_marker)
        text, entities = quote_fallback.apply_to_text(
            rendered_text, rendered_entities, author, plan
        )
        run.audit("clone-sync-snapshot", source_ids)
        response = await _send_without_unavailable_emoji(
            run,
            functions.messages.SendMessageRequest(
                peer=destination,
                message=text,
                random_id=random_ids[0],
                reply_to=reply_to,
                no_webpage=True,
                entities=entities,
            ),
            messages,
        )
    elif plan.mode == "forwarded":
        run.audit("clone-sync-forward", source_ids)
        request = functions.messages.ForwardMessagesRequest(
            from_peer=source,
            id=source_ids,
            random_id=random_ids,
            to_peer=destination,
            drop_author=drops_author(leg, messages),
            top_msg_id=top_msg_id,
        )
        response = await run.paces.send.call(lambda: tg(request))
    else:
        response = await reupload_batch(
            run,
            destination,
            messages,
            random_ids,
            reply_to,
            author,
            plan,
            by_reference=not getattr(source, "noforwards", False)
            and not any(getattr(m, "noforwards", False) for m in messages),
            overflow=overflow,
        )

    def record(destination_ids):
        for source_id, destination_id in zip(source_ids, destination_ids, strict=True):
            leg.record_raw_mapping(source_id, destination_id)
        leg.cursor = source_ids[-1]

    destination_ids = _settle(
        run, leg, response, random_ids, "the complete cloned batch", record
    )
    await send_caption_rests(
        run,
        destination,
        leg,
        overflow,
        dict(zip(source_ids, destination_ids, strict=True)),
        threaded=reply_to is not None,
    )
    if mode == "reuploaded":
        shutil.rmtree(reupload.cache_dir(clone_state), ignore_errors=True)
    return len(source_ids), mode, plan.reply_flattened, plan.quote_flattened
