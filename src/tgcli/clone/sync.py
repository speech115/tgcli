"""`clone sync`: copy new source posts and comments into the destination.

The run behind `tg clone sync`: it checks the recorded
destination, alternates the posts and comments legs, carries pins
over and lists the roster, then reports the sync document. A run with nothing
new finishes early, and one that ends in a FloodWait
it cannot ride out remembers it in the clone, so the next run asks nothing of
Telegram until it has passed.

Invariants (tests: test_clone_sync_faults' CloneSyncFaultMachine):

- L1. A batch's cursor and map rows land in one SQLite transaction after
  Telegram confirmed every message; the cursor never passes an unmapped copy.
- L2. A copy Telegram made but tgcli did not record (a crash between send and
  save) is caught before the next copy. Each send first saves its leg's send
  intent; ``journal.guard_tail`` maps a tail that is exactly the copies the
  intent names, and refuses any other destination message above the highest
  mapped id (exit 2, manual repair). A split caption's rest is recorded, so it
  counts as mapped.
- L3. The reupload cache is cleared only after the batch's mapping is saved,
  so a crash resumes the download.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import types

from tgcli import pace, transfer
from tgcli.clone import (
    batching,
    cdc,
    comments,
    fidelity,
    idle,
    init_peers,
    journal,
    legs,
    lookup,
    pin,
    progress as clone_progress,
    quotes,
    replies,
    resolve,
    reupload,
    roster,
    send as clone_send,
    state,
    topics,
    transport,
)
from tgcli.clone.state import Comments
from tgcli.errors import PartialFailure, PolicyError, RateLimitError, TgcliError
from tgcli.output import note
from tgcli.tg_errors import FLOOD_ERRORS, RUN_ABORTING_ERRORS, TRANSIENT_ERRORS


@dataclass
class _ForwardChunk:
    """Consecutive compatible forwarded batches waiting to go in one RPC."""

    leg: legs.AnyLeg
    source: Any
    dest: Any
    drop_author: bool
    topic_dest: int | None
    batches: list[tuple[list[Any], transport.TransportPlan]] = field(
        default_factory=list
    )
    messages: list[Any] = field(default_factory=list)
    message_ids: set[int] = field(default_factory=set)
    cursor_end: int = 0

    @property
    def top_key(self) -> int | None:
        return (
            None
            if self.topic_dest in (None, topics.GENERAL_TOPIC_ID)
            else self.topic_dest
        )

    def accepts(
        self,
        leg: legs.AnyLeg,
        drop_author: bool,
        topic_dest: int | None,
        count: int,
        *,
        max_batch: int = clone_send.FORWARD_BATCH_MAX,
    ) -> bool:
        top_key = None if topic_dest in (None, topics.GENERAL_TOPIC_ID) else topic_dest
        return (
            self.leg.kind == leg.kind
            and self.drop_author == drop_author
            and self.top_key == top_key
            and len(self.messages) + count <= max_batch
        )

    def append(self, messages: list[Any], plan: transport.TransportPlan) -> None:
        self.batches.append((messages, plan))
        self.messages.extend(messages)
        self.message_ids.update(message.id for message in messages)
        self.cursor_end = max(self.cursor_end, messages[-1].id)


def _coalescable(plan: transport.TransportPlan) -> bool:
    return (
        plan.mode == "forwarded"
        and plan.reply_to is None
        and plan.body_prefix is None
        and plan.quote_flattened is None
    )


def _references_buffered(messages, buffered_ids: set[int]) -> bool:
    header = getattr(messages[0], "reply_to", None)
    if header is None:
        return False
    return (
        getattr(header, "reply_to_msg_id", None) in buffered_ids
        or getattr(header, "reply_to_top_id", None) in buffered_ids
    )


async def sync_text(
    tg,
    source: str,
    account_alias: str,
    *,
    limit: int | None = None,
    known: dict[int, int] | None = None,
    mirror_deletes: bool = False,
    pending_edits: list[Any] | None = None,
) -> dict:
    me_id = await idle.account_id(tg)
    peer = await idle.source_peer(tg, source, me_id)
    resolved = None
    if peer is None:
        resolved = await resolve.resolve_source(tg, source, account_user_id=me_id)
        slot = state.clone_id(me_id, resolved[0].id, resolved[1])
    else:
        slot = idle.slot_id(peer, me_id)
    with state.slot_lock(slot):
        try:
            preloaded: state.CloneState | None = None
            if peer is not None and not pending_edits and not mirror_deletes:
                done, preloaded = await _finish_if_idle(tg, slot, peer, known)
                if done is not None:
                    return done
            if resolved is None:
                resolved = await resolve.resolve_source(
                    tg, source, account_user_id=me_id
                )
            me = await tg.get_me()
            source_entity, source_kind, _ = resolved
            return await _sync_slot(
                tg,
                source,
                account_alias,
                me,
                source_entity,
                source_kind,
                limit=limit,
                preloaded=preloaded,
                mirror_deletes=mirror_deletes,
                pending_edits=pending_edits,
            )
        except FLOOD_ERRORS as flood:
            _remember_flood(slot, flood.seconds)
            raise


async def _finish_if_idle(
    tg, slot: str, peer, known=None
) -> tuple[dict | None, state.CloneState | None]:
    held = state.load(slot)
    if held is None:
        return None, None
    _refuse_during_flood(held)
    if not await idle.up_to_date(tg, held, peer, known):
        return None, held
    idle.finish(held)
    return _idle_document(held), held


async def sync_all(
    tg,
    account_alias: str,
    *,
    limit: int | None = None,
    mirror_deletes: bool = False,
) -> dict:
    """`clone sync --all`: every clone of this account, one after another, in
    this one session.

    A FloodWait is the account's, not one clone's: while any clone of the
    account remembers one, the run asks Telegram nothing, and a flood mid-run
    stops it there, the clones after it left for the next run. A clone that
    refuses on its own (a tail needing repair, a destination gone) is reported
    and the run goes on to the next one. Newest ids for the idle check come
    from one GetPeerDialogs per 100 peers instead of a history read per peer.
    """
    me_id = await idle.account_id(tg)
    clones = sorted(
        (found for found in lookup.loaded_states() if found.account_user_id == me_id),
        key=lambda found: found.clone_id,
    )
    waits = [left for found in clones if (left := found.flood_left()) is not None]
    if waits:
        raise RateLimitError(
            f"a clone of this account is rate limited for {max(waits)}s; "
            "no request was sent",
            retry_after=max(waits),
        )
    peers = []
    for found in clones:
        if (
            peer := await idle.source_peer(tg, lookup.source_ref(found), me_id)
        ) is not None:
            peers.append(peer)
        if (group := await idle.discussion_peer(tg, found)) is not None:
            peers.append(group)
    known = await idle.newest_ids(tg, peers)
    results: list[dict] = []
    failure: TgcliError | None = None
    for index, found in enumerate(clones):
        source = lookup.source_ref(found)
        entry: dict = {
            "id": found.clone_id,
            "source": source,
            "title": found.source_title,
        }
        try:
            entry.update(
                await sync_text(
                    tg,
                    source,
                    account_alias,
                    limit=limit,
                    known=known,
                    mirror_deletes=mirror_deletes,
                )
            )
        except (*FLOOD_ERRORS, RateLimitError) as flood:
            seconds = int(
                getattr(flood, "seconds", None)
                or getattr(flood, "details", {}).get("retry_after")
                or 0
            )
            entry["error"] = {"code": "RATE_LIMIT", "retry_after": seconds}
            results.append(entry)
            data = {
                "clones": results,
                "deferred": [lookup.source_ref(rest) for rest in clones[index + 1 :]],
            }
            raise PartialFailure(
                f"clone sync --all stopped at {source}: rate limited for {seconds}s",
                data,
                cause=RateLimitError(
                    f"clone {source} is rate limited for {seconds}s",
                    retry_after=seconds,
                ),
            ) from flood
        except TgcliError as refusal:
            entry["error"] = {"code": refusal.code, "message": str(refusal)}
            failure = failure or refusal
        results.append(entry)
    data = {"clones": results, "deferred": []}
    if failure is not None:
        raise PartialFailure(
            "clone sync --all: a clone refused; see its error", data, cause=failure
        )
    return data


def _refuse_during_flood(clone_state: state.CloneState) -> None:
    left = clone_state.flood_left()
    if left is not None:
        raise RateLimitError(
            f"clone is rate limited for {left}s; no request was sent", retry_after=left
        )


def _remember_flood(slot: str, seconds: int) -> None:
    """Record a flood this run could not ride out. The state is read afresh:
    what the run held in memory but never saved stays unsaved, as before."""
    clone_state = state.load(slot)
    if clone_state is not None:
        clone_state.remember_flood(seconds)
        state.save(clone_state)


async def _sync_slot(
    tg,
    source,
    account_alias,
    me,
    source_entity,
    source_kind,
    *,
    limit,
    preloaded: state.CloneState | None = None,
    mirror_deletes: bool = False,
    pending_edits: list[Any] | None = None,
) -> dict:
    """One clone's run, in phases: check the recorded destination, copy the
    posts and comments legs, apply CDC mutations/edits, carry pins and profile
    drift, list the roster and report."""
    clone_state, destination, warned_unstarted = await _open_slot(
        tg, source, me, source_entity, source_kind, preloaded=preloaded
    )
    with state.writing(clone_state.clone_id):
        async with transfer.transfer_pool(tg):
            run = _Run(
                tg,
                clone_state,
                destination,
                source_entity,
                account_alias,
                me,
                limit,
                mirror_deletes=mirror_deletes,
                pending_edits=pending_edits,
            )
            await run.copy_legs()
            return await _finish(run, warned_unstarted)


async def _open_slot(
    tg,
    source,
    me,
    source_entity,
    source_kind,
    *,
    preloaded: state.CloneState | None = None,
):
    """Load the clone and check its destination before any copy: refused
    during a remembered flood, on a changed source or destination kind, an
    unlinked discussion group, or an unexpected destination tail."""
    slot = state.resolve_slot(me.id, source_entity.id, source_kind)
    clone_state = (
        preloaded
        if preloaded is not None and preloaded.clone_id == slot
        else state.load(slot)
    )
    if clone_state is None or clone_state.destination_peer_id is None:
        raise PolicyError("clone is not initialized; run clone init first")
    _refuse_during_flood(clone_state)
    if clone_state.source_kind != source_kind:
        raise PolicyError("clone source kind no longer matches initialized state")
    if clone_state.comments == Comments.ENABLED and not clone_state.discussion_linked:
        raise PolicyError(
            "clone discussion group is not linked yet; finish the clone with: "
            f"tg clone init {source}"
        )
    warned_unstarted = clone_progress.comments_unstarted(clone_state)
    destination = await resolve.resolve_destination(tg, clone_state.destination_peer_id)
    resolve.record_destination_name(clone_state, destination)
    state.save(clone_state)
    forum = clone_state.destination_kind == "forum"
    valid_destination = (
        (
            topics.is_forum_destination(destination)
            and getattr(destination, "forum", False)
        )
        if forum
        else init_peers.is_private_owned_broadcast(destination)
    )
    if not valid_destination:
        kind_name = "forum megagroup" if forum else "broadcast channel"
        raise PolicyError(f"clone destination is not a private owned {kind_name}")
    await journal.guard_tail(
        tg,
        destination,
        legs.posts(clone_state),
        clone_state.max_destination_id(),
        "destination",
        lambda item: (
            getattr(item, "action", None) is not None
            and not (
                isinstance(item.action, types.MessageActionTopicCreate)
                and item.id not in clone_state.topic_map.values()
            )
        ),
    )
    return clone_state, destination, warned_unstarted


class _Run:
    """The copy phase of one clone's run and what it counts for the report."""

    def __init__(
        self,
        tg,
        clone_state,
        destination,
        source_entity,
        account_alias,
        me,
        limit,
        *,
        mirror_deletes: bool = False,
        pending_edits: list[Any] | None = None,
    ):
        self.tg = tg
        self.clone_state = clone_state
        self.destination = destination
        self.source_entity = source_entity
        self.account_alias = account_alias
        self.limit = limit
        self.mirror_deletes = mirror_deletes
        self.pending_edits = list(pending_edits or ())
        self.forum = clone_state.destination_kind == "forum"
        self.copied = 0
        self.copied_batches = 0
        self.skipped_unsupported: list[dict] = []
        self.transport_counts = {"forwarded": 0, "reuploaded": 0, "snapshots": 0}
        self.counters = {
            "topics_created": 0,
            "topics_edited": 0,
            "skipped_service": 0,
            "skipped_autoforward": 0,
            "edits_replied": 0,
            "polls_updated": 0,
            "deleted_mirrored": 0,
        }
        self.pin_changed = False
        self.profile_changed = False
        self.reply_flattened = 0
        self.quote_flattened: list[dict] = []
        self.markup_dropped: list[dict] = []
        self.more = False
        self.posts_leg = legs.posts(clone_state)
        self.resolve_ctx = quotes.ResolveContext(
            tg=tg, mutate=tg, destination=destination
        )
        self.progress = clone_progress.SyncProgress(
            source_entity.id, copied=len(clone_state.id_map)
        )
        self.send = clone_send.SendRun(
            tg=tg,
            clone_state=clone_state,
            account_alias=account_alias,
            me=me,
            paces=clone_send.RunPace(account_alias=account_alias),
            progress=self.progress,
        )
        self._forward_batch_max = min(
            clone_send.FORWARD_BATCH_MAX,
            self.send.capabilities.forwarded_count_max,
        )
        self._dirty_posts_cursor = False
        self._skipped_since_save = 0
        self.posts_exhausted = False
        self.posts_waiting = False
        self.comments_stalled = clone_state.comments != Comments.ENABLED
        self.release_waiting = False
        self._pending: _ForwardChunk | None = None

    def _buffered_batches(self) -> int:
        return len(self._pending.batches) if self._pending is not None else 0

    def limit_reached(self) -> bool:
        return (
            self.limit is not None
            and self.copied_batches + self._buffered_batches() >= self.limit
        )

    async def flush_forwards(self) -> None:
        """Send any buffered forwarded batches in one ``ForwardMessagesRequest``.

        When ``--max-runtime`` has already expired, drops the unsent buffer
        instead of issuing a late RPC so the next run picks them up cleanly.
        If Telegram rejects a coalesced multi-batch with a non-transient
        ``RPCError``, falls back to sending each logical batch on its own.
        """
        chunk = self._pending
        self._pending = None
        if chunk is None or pace.exhausted():
            return
        if len(chunk.batches) == 1:
            sub_messages, sub_plan = chunk.batches[0]
            await self._send_one(
                sub_messages,
                sub_plan,
                chunk.leg,
                chunk.source,
                chunk.dest,
                topic_dest=chunk.topic_dest,
                cursor_end=chunk.cursor_end,
            )
            return
        coalesced_plan = transport.TransportPlan(
            mode="forwarded",
            reply_to=None,
            reply_flattened=False,
            needs_author=False,
        )
        try:
            batch_copied, mode, _flattened, _quote = await clone_send.forward_batch(
                self.send,
                chunk.source,
                chunk.dest,
                chunk.leg,
                chunk.messages,
                coalesced_plan,
                topic_dest=chunk.topic_dest,
                cursor_end=chunk.cursor_end,
            )
        except (*RUN_ABORTING_ERRORS, *TRANSIENT_ERRORS):
            raise
        except pace.CapReached as paused:
            note(str(paused))
            return
        except telethon_errors.RPCError:
            for sub_messages, sub_plan in chunk.batches:
                if pace.exhausted():
                    return
                await self._send_one(
                    sub_messages,
                    sub_plan,
                    chunk.leg,
                    chunk.source,
                    chunk.dest,
                    topic_dest=chunk.topic_dest,
                )
            return
        self.copied += batch_copied
        self.transport_counts[mode] += batch_copied
        self.reply_flattened += sum(
            int(sub_plan.reply_flattened) for _, sub_plan in chunk.batches
        )
        self.copied_batches += len(chunk.batches)
        self.progress.batch(batch_copied, mode)

    async def copy_legs(self) -> None:
        clone_state = self.clone_state
        if clone_state.comments != Comments.ENABLED:
            await self.run_posts_window(None)
            return
        while not self.more and not pace.exhausted():
            self.progress.phase("posts", copied=len(clone_state.id_map))
            self.posts_waiting = False
            ran = await self.run_posts_window(legs.WINDOW)
            if self.more or pace.exhausted():
                break
            self.posts_exhausted = ran < legs.WINDOW and not self.posts_waiting
            discussion_before = clone_state.discussion_cursor
            self.progress.phase("comments", copied=len(clone_state.discussion_id_map))
            self.more = await comments.sync_phase(
                self.tg,
                clone_state,
                self.source_entity,
                self.destination,
                self.copy_batch,
                self.counters,
                self.limit_reached,
                self.resolve_ctx,
                posts_exhausted=self.posts_exhausted,
                flush=self.flush_forwards,
            )
            if self.posts_exhausted:
                break
            if clone_state.comments != Comments.ENABLED:
                self.comments_stalled = True
                await self.run_posts_window(None)
                break
            self.release_waiting = (
                self.posts_waiting
                and clone_state.discussion_cursor == discussion_before
            )

    async def run_posts_window(self, max_batches: int | None) -> int:
        """Copy up to max_batches posts (None = exhaust). Sets more on --limit."""
        tg = self.tg
        ran = 0
        prefetch_enabled = bool(getattr(self.source_entity, "noforwards", False))
        prefetcher = (
            reupload.MediaPrefetcher(
                tg,
                self.clone_state,
                self.source_entity,
                self.send.paces,
                self.progress,
            )
            if prefetch_enabled
            else None
        )
        self.send.prefetcher = prefetcher
        stream = aiter(
            batching.plan(
                tg.iter_messages(
                    self.source_entity,
                    min_id=self.posts_leg.cursor,
                    reverse=True,
                    wait_time=pace.PAGE_WAIT_S,
                )
            )
        )
        try:
            queued = await anext(stream, None)
            while queued is not None:
                event = queued
                if self.limit_reached():
                    self.more = True
                    break
                if pace.exhausted():
                    break
                if isinstance(event, batching.ServiceSkip):
                    await self._skip_service(event)
                    queued = await anext(stream, None)
                    continue
                if any(cdc.is_video_processing(item) for item in event.messages):
                    await self.flush_forwards()
                    self.more = True
                    note(
                        f"clone: deferring source message {event.messages[0].id} "
                        "while Telegram finishes video processing"
                    )
                    break
                if self.release_waiting:
                    self.release_waiting = False
                elif not self.comments_stalled:
                    classified = replies.target(
                        event.messages,
                        self.posts_leg,
                        self.source_entity,
                        comments_stalled=False,
                    )
                    if classified is not None and classified.kind == "deferred":
                        await self.flush_forwards()
                        self.posts_waiting = True
                        break
                need_next = max_batches is None or (ran + 1) < max_batches
                queued = await anext(stream, None) if need_next else None
                if (
                    prefetcher is not None
                    and queued is not None
                    and isinstance(queued, batching.Batch)
                    and not self.limit_reached()
                ):
                    prefetcher.schedule(queued.messages)
                await self.copy_batch(
                    event.messages, self.posts_leg, self.source_entity, self.destination
                )
                ran += 1
                if max_batches is not None and ran >= max_batches:
                    break
            await self.flush_forwards()
            if self._dirty_posts_cursor:
                state.save(self.clone_state)
                self._dirty_posts_cursor = False
                self._skipped_since_save = 0
        finally:
            if prefetcher is not None:
                await prefetcher.close()
                self.send.prefetcher = None
        return ran

    async def _skip_service(self, event) -> None:
        clone_state = self.clone_state
        source_message = event.message
        if self.forum and isinstance(
            source_message.action, types.MessageActionTopicCreate
        ):
            await self.flush_forwards()
            if clone_state.topic_dest_for(source_message.id) is None:
                await topics.create_topic(
                    self.tg,
                    self.destination,
                    clone_state,
                    source_message.id,
                    account_alias=self.account_alias,
                    title=source_message.action.title,
                    icon_color=getattr(source_message.action, "icon_color", None),
                    icon_emoji_id=getattr(source_message.action, "icon_emoji_id", None),
                )
                self.counters["topics_created"] += 1
            self.posts_leg.cursor = event.message_id
            state.save(clone_state)
            self._dirty_posts_cursor = False
            self._skipped_since_save = 0
            return
        if self.forum and isinstance(
            source_message.action, types.MessageActionTopicEdit
        ):
            await self.flush_forwards()
            edited = await topics.edit_topic(
                self.tg,
                self.destination,
                clone_state,
                topics.topic_id_of(source_message),
                account_alias=self.account_alias,
                title=getattr(source_message.action, "title", None),
                icon_emoji_id=getattr(source_message.action, "icon_emoji_id", None),
                closed=getattr(source_message.action, "closed", None),
                hidden=getattr(source_message.action, "hidden", None),
            )
            if edited:
                self.counters["topics_edited"] += 1
            self.posts_leg.cursor = event.message_id
            state.save(clone_state)
            self._dirty_posts_cursor = False
            self._skipped_since_save = 0
            return
        if isinstance(source_message.action, types.MessageActionPinMessage):
            self.pin_changed = True
        if isinstance(
            source_message.action,
            (types.MessageActionChatEditPhoto, types.MessageActionChatDeletePhoto),
        ):
            self.profile_changed = True
        self.counters["skipped_service"] += 1
        if self._pending is not None and self._pending.leg.kind == "posts":
            self._pending.cursor_end = max(self._pending.cursor_end, event.message_id)
            return
        self.posts_leg.cursor = event.message_id
        self._dirty_posts_cursor = True
        self._skipped_since_save += 1
        if self._skipped_since_save >= 50:
            state.save(clone_state)
            self._dirty_posts_cursor = False
            self._skipped_since_save = 0

    async def copy_batch(self, messages, leg: legs.AnyLeg, source, dest) -> None:
        clone_state = self.clone_state
        tg = self.tg
        unsupported = [
            {"id": message.id, "kind": kind}
            for message in messages
            if (kind := fidelity.unsupported_kind(message)) is not None
        ]
        if unsupported:
            await self.flush_forwards()
            self.skipped_unsupported.extend(unsupported)
            leg.cursor = messages[-1].id
            state.save(clone_state)
            for item in unsupported:
                note(
                    f"warning: source message {item['id']} skipped unsupported "
                    f"{item['kind']}"
                )
            return
        if self._pending is not None and (
            self._pending.leg.kind != leg.kind
            or _references_buffered(messages, self._pending.message_ids)
        ):
            await self.flush_forwards()
        await self.progress.resolve_total(tg, source)
        plan = transport.decide(
            messages,
            leg,
            source,
            posts_cursor=clone_state.cursor,
            posts_exhausted=self.posts_exhausted,
        )
        if plan.mode == "deferred":
            await self.flush_forwards()
            return
        plan = await quotes.resolve(
            messages,
            plan,
            leg,
            source,
            self.resolve_ctx,
            posts_cursor=clone_state.cursor,
            posts_exhausted=self.posts_exhausted,
        )
        topic_dest = None
        if self.forum:
            topic_dest = await topics.ensure_topic(
                tg,
                source,
                dest,
                clone_state,
                topics.topic_id_of(messages[0]),
                self.counters,
                account_alias=self.account_alias,
            )
        if _coalescable(plan):
            drop_author = clone_send.drops_author(leg, messages)
            if self._pending is not None and not self._pending.accepts(
                leg,
                drop_author,
                topic_dest,
                len(messages),
                max_batch=self._forward_batch_max,
            ):
                await self.flush_forwards()
            if len(messages) >= self._forward_batch_max:
                await self._send_one(
                    list(messages), plan, leg, source, dest, topic_dest=topic_dest
                )
                return
            if self._pending is None:
                self._pending = _ForwardChunk(
                    leg=leg,
                    source=source,
                    dest=dest,
                    drop_author=drop_author,
                    topic_dest=topic_dest,
                )
            self._pending.append(list(messages), plan)
            if len(self._pending.messages) >= self._forward_batch_max:
                await self.flush_forwards()
            return
        await self.flush_forwards()
        await self._send_one(
            list(messages), plan, leg, source, dest, topic_dest=topic_dest
        )

    async def _send_one(
        self,
        messages,
        plan,
        leg: legs.AnyLeg,
        source,
        dest,
        *,
        topic_dest=None,
        cursor_end: int | None = None,
    ) -> None:
        if leg.kind == "posts":
            self._dirty_posts_cursor = False
            self._skipped_since_save = 0
        try:
            sent = await quotes.send_with_degrade(
                lambda active_plan: clone_send.forward_batch(
                    self.send,
                    source,
                    dest,
                    leg,
                    list(messages),
                    active_plan,
                    topic_dest=topic_dest,
                    cursor_end=cursor_end,
                ),
                list(messages),
                plan,
                leg,
                source,
                self.resolve_ctx,
            )
        except pace.CapReached as paused:
            note(str(paused))
            return
        batch_copied, mode, flattened, flattened_quote = sent
        self.copied += batch_copied
        self.transport_counts[mode] += batch_copied
        if mode != "forwarded":
            for message in messages:
                buttons = fidelity.dropped_buttons(message)
                if buttons is None:
                    continue
                note(
                    f"warning: source message {message.id} lost {len(buttons)} "
                    "bot button(s); a keyboard belongs to the bot that "
                    "attached it and no copy can recreate one"
                )
                self.markup_dropped.append({"id": message.id, "buttons": buttons})
        self.reply_flattened += int(flattened)
        if flattened_quote is not None:
            self.quote_flattened.append(flattened_quote)
            note(
                f"warning: source message {flattened_quote['id']} planted quote "
                f"fallback ({flattened_quote['reason']})"
            )
        self.copied_batches += 1
        self.progress.batch(batch_copied, mode)


async def _apply_cdc_mutations(run: _Run) -> None:
    """Apply buffered live edits and PTS channel-difference mutations."""
    clone_state = run.clone_state
    edits: list[Any] = list(run.pending_edits)
    deleted_ids: list[int] = []
    if (
        clone_state.source_pts is not None
        and clone_state.source_kind in ("broadcast", "megagroup", "forum")
        and not pace.exhausted()
    ):
        delta = await cdc.collect_channel_difference(
            run.tg, run.source_entity, clone_state.source_pts
        )
        if delta.pts is not None:
            clone_state.source_pts = delta.pts
        edits.extend(delta.edited)
        deleted_ids.extend(delta.deleted_ids)

    for edited_msg in edits:
        if pace.exhausted():
            break
        topic_dest = None
        if run.forum:
            topic_dest = clone_state.topic_dest_for(topics.topic_id_of(edited_msg))
        outcome = await cdc.apply_edit(
            run.send,
            run.destination,
            run.posts_leg,
            run.source_entity,
            edited_msg,
            topic_dest=topic_dest,
        )
        if outcome == "edit":
            run.counters["edits_replied"] += 1
        elif outcome == "poll":
            run.counters["polls_updated"] += 1

    if deleted_ids and not pace.exhausted():
        run.counters["deleted_mirrored"] += await cdc.apply_deletes(
            run.tg,
            run.destination,
            clone_state,
            run.posts_leg,
            deleted_ids,
            run.account_alias,
            mirror_deletes=run.mirror_deletes,
        )


async def _finish(run: _Run, warned_unstarted) -> dict:
    """CDC mutations, pins, profile drift, roster and the sync document."""
    clone_state = run.clone_state
    tg = run.tg
    destination = run.destination
    more = run.more
    capped = pace.exhausted()
    if not capped:
        await _apply_cdc_mutations(run)
    pinned_result = None
    if not run.forum:
        if not more and not capped:
            pinned_result = await pin.sync_phase(
                tg,
                clone_state,
                run.source_entity,
                destination,
                tg,
                run.account_alias,
                force_refresh=run.pin_changed,
            )
        else:
            pinned_result = pin.snapshot(clone_state)
    profile_synced = False
    if not more and not capped:
        profile_synced = await cdc.sync_profile_drift(
            tg,
            run.source_entity,
            destination,
            clone_state,
            run.account_alias,
            force_check=run.profile_changed,
        )
    if not warned_unstarted:
        clone_progress.comments_unstarted(clone_state)
    if pace.exhausted():
        participants = roster.deferred(clone_state, "wall_clock_cap")
    elif not roster.due(clone_state):
        participants = roster.fresh(clone_state)
    else:
        run.progress.phase("roster")
        participants = await roster.collect(tg, clone_state, run.source_entity)
    clone_state.last_synced_at = datetime.now(UTC).isoformat()
    clone_state.retry_not_before = None
    state.save(clone_state)
    data = _document(
        clone_state,
        {"id": destination.id, "title": destination.title},
        {
            "copied": run.copied,
            "skipped_unsupported": run.skipped_unsupported,
            **run.transport_counts,
            **run.counters,
            "profile_synced": profile_synced,
            "reply_flattened": run.reply_flattened,
            "quote_flattened": run.quote_flattened,
            "markup_dropped": run.markup_dropped,
            "poll_votes": run.send.poll_votes,
        },
        more=more,
        participants=participants,
        pinned=pinned_result,
    )
    data["remaining"] = bool(more or capped)
    if run.quote_flattened:
        raise PartialFailure(
            f"clone sync finished with {len(run.quote_flattened)} quote fallback(s)",
            data,
            cause=PolicyError("clone planted quote fallback(s)"),
        )
    if capped and not more:
        data["stop_reason"] = "wall_clock_cap"
        data["resume"] = {"cursor": clone_state.cursor}
    return data


def _document(
    clone_state: state.CloneState,
    destination: dict,
    copy: dict,
    *,
    more: bool,
    participants: dict,
    pinned: dict | None,
    up_to_date: bool = False,
) -> dict:
    return {
        "clone": {
            "id": clone_state.clone_id,
            "source": {
                "id": clone_state.source_peer_id,
                "title": clone_state.source_title,
                "kind": clone_state.source_kind,
            },
            "destination": destination,
        },
        "sync": {
            **copy,
            "cursor": clone_state.cursor,
            "discussion_cursor": clone_state.discussion_cursor,
            "more": more,
            "up_to_date": up_to_date,
            "participants": participants,
            **({"pinned": pinned} if pinned is not None else {}),
        },
    }


def _idle_document(clone_state: state.CloneState) -> dict:
    data = _document(
        clone_state,
        {"id": clone_state.destination_peer_id, "title": clone_state.destination_title},
        {
            "copied": 0,
            "skipped_unsupported": [],
            "forwarded": 0,
            "reuploaded": 0,
            "snapshots": 0,
            "topics_created": 0,
            "topics_edited": 0,
            "skipped_service": 0,
            "skipped_autoforward": 0,
            "edits_replied": 0,
            "polls_updated": 0,
            "deleted_mirrored": 0,
            "profile_synced": False,
            "reply_flattened": 0,
            "quote_flattened": [],
            "markup_dropped": [],
            "poll_votes": [],
        },
        more=False,
        participants=roster.fresh(clone_state),
        pinned=(
            None
            if clone_state.destination_kind == "forum"
            else pin.snapshot(clone_state)
        ),
        up_to_date=True,
    )
    data["remaining"] = False
    return data
