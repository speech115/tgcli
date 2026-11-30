"""Properties of the pure decisions a clone sync makes about each message.

`tests/test_clone_state_machine.py`, `test_clone_sync_faults.py`,
`test_clone_reply_placement.py`, `test_clone_media_cache_machine.py` and
`test_clone_sweep.py` drive whole syncs. These are the decisions inside
them whose fixed bugs a whole sync rarely reaches: whether a repost may be
forwarded natively out of the source group, how a batch travels, how an
album is cut, which clone a typed SOURCE names, and where a prefix moves
the formatting.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st
from telethon import utils as telethon_utils
from telethon.tl import types

from tgcli.clone import attribution, batching, legs, lookup, reforward, state, transport
from tgcli.errors import PolicyError

DATE = datetime(2026, 7, 25, 13, 55, tzinfo=UTC)
TEXTS = st.sampled_from(["body", "body ", "Body", "", "тело 😀"])
ENTITIES = st.lists(
    st.builds(
        lambda kind, offset, length: kind(offset=offset, length=length),
        st.sampled_from([types.MessageEntityBold, types.MessageEntityItalic]),
        st.integers(0, 2),
        st.integers(1, 2),
    ),
    max_size=2,
)
MARKUPS = st.none() | st.builds(
    lambda text, url: types.ReplyInlineMarkup(
        rows=[
            types.KeyboardInlineButtonRow(
                buttons=[
                    types.KeyboardInlineButton(
                        text=text, type=types.InlineButtonTypeUrl(url=url)
                    )
                ]
            )
        ]
    ),
    st.sampled_from(["Open", "open"]),
    st.sampled_from(["https://a.example", "https://b.example"]),
)
MEDIA = st.none() | st.builds(
    lambda photo_id, spoiler: _photo(photo_id, spoiler),
    st.sampled_from([7, 8]),
    st.booleans(),
)


def content():
    return st.fixed_dictionaries(
        {
            "message": TEXTS,
            "entities": ENTITIES,
            "reply_markup": MARKUPS,
            "media": MEDIA,
        }
    )


def _seen(fields) -> tuple:
    """What a reader of the message sees, as plain values."""
    media = fields["media"]
    return (
        fields["message"] or "",
        tuple(entity.to_dict() for entity in fields["entities"]),
        None if fields["reply_markup"] is None else fields["reply_markup"].to_dict(),
        None if media is None else (media.photo.id, bool(media.spoiler)),
    )


def _changed(post, change, other):
    """The post with one thing a reader would notice made different."""
    fields = dict(post)
    if change == "text":
        fields["message"] = (post["message"] or "") + "!"
    elif change == "formatting":
        first, *rest = post["entities"] or [types.MessageEntityBold(offset=0, length=1)]
        moved = types.MessageEntityBold(offset=first.offset + 1, length=first.length)
        fields["entities"] = [moved, *rest] if post["entities"] else [first]
    elif change == "keyboard":
        url = "https://c.example"
        button = types.KeyboardInlineButton(
            text="Open", type=types.InlineButtonTypeUrl(url=url)
        )
        row = types.KeyboardInlineButtonRow(buttons=[button])
        fields["reply_markup"] = types.ReplyInlineMarkup(rows=[row])
    elif change == "photo":
        photo_id = 9 if post["media"] is None else 15 - post["media"].photo.id
        spoiler = post["media"] is not None and bool(post["media"].spoiler)
        fields["media"] = _photo(photo_id, spoiler)
    elif change == "spoiler":
        media = post["media"]
        fields["media"] = (
            _photo(7, True)
            if media is None
            else _photo(media.photo.id, not media.spoiler)
        )
    elif change == "anything":
        fields = other
    return fields


def _photo(photo_id, spoiler):
    return types.MessageMediaPhoto(photo=types.PhotoEmpty(id=photo_id), spoiler=spoiler)


class SourceGroup:
    """The linked source group, as `reforward.locate` searches it."""

    def __init__(self, group, candidates):
        self.group = group
        self.candidates = candidates
        self.searches = 0

    async def get_entity(self, peer):
        return self.group

    async def get_messages(
        self, group, *, from_user=None, offset_date=None, limit=None
    ):
        self.searches += 1
        assert offset_date > DATE and limit == reforward.SEARCH_LIMIT
        return self.candidates


AUTHORS = {
    "user": types.PeerUser(user_id=9),
    "channel": types.PeerChannel(channel_id=9),
    "hidden": None,
}
CHANGES = st.sampled_from(
    [None, None, "text", "formatting", "keyboard", "photo", "spoiler", "anything"]
)


@settings(max_examples=600, derandomize=True, deadline=None)
@given(
    post=content(),
    candidates=st.tuples(
        st.tuples(CHANGES, st.sampled_from([0, 0, 0, 1]), content()),
        st.lists(
            st.tuples(st.just("anything"), st.sampled_from([0, 1, 1, -60]), content()),
            max_size=2,
        ),
    ).map(lambda pair: [pair[0], *pair[1]]),
    author=st.sampled_from(["user", "user", "channel", "hidden"]),
    group=st.sampled_from(["open", "open", "open", "protected", "none", "unlinked"]),
)
def test_a_repost_is_forwarded_natively_only_when_its_original_is_identical(
    post, candidates, author, group
):
    """A native forward republishes the group's message under a genuine
    header, so it is taken only when exactly one group message from that
    author at that moment says and shows what the post does: its text, its
    formatting, its keyboard (#183), its media and whether that media is
    behind a spoiler (the spoiler fix). A hidden author, or a protected or
    missing group, costs no search."""
    messages = [
        SimpleNamespace(
            id=100 + index,
            date=DATE + timedelta(seconds=shift),
            **_changed(post, change, other),
        )
        for index, (change, shift, other) in enumerate(candidates)
    ]
    entity = None
    if group in ("open", "protected"):
        entity = SimpleNamespace(id=55, noforwards=group == "protected")
    telegram = SourceGroup(entity, messages)
    clone_state = state.CloneState.new(
        account_user_id=1, source_peer_id=2, source_title="src", source_kind="broadcast"
    )
    clone_state.discussion_source_peer_id = None if group == "unlinked" else 55
    fwd = types.MessageFwdHeader(date=DATE, from_id=AUTHORS[author], from_name="X")
    repost = SimpleNamespace(fwd_from=fwd, **post)

    found = asyncio.run(reforward.locate(telegram, clone_state, repost, {}))

    at_that_moment = [m for m in messages if m.date == DATE]
    if group != "open" or author == "hidden":
        assert found is None and telegram.searches == 0
    elif len(at_that_moment) != 1:
        assert found is None
    else:
        (candidate,) = at_that_moment
        same = _seen(vars(candidate)) == _seen(post)
        assert found == ((entity, candidate.id) if same else None)


PROTECTION = st.sampled_from([False, False, True])


@settings(max_examples=400, derandomize=True, deadline=None)
@given(
    kind=st.sampled_from(["broadcast", "megagroup", "forum"]),
    size=st.integers(1, 3),
    source_protected=PROTECTION,
    protected=st.lists(PROTECTION, min_size=3, max_size=3),
    forwarded_from=st.booleans(),
    poll=st.booleans(),
)
def test_protected_content_is_never_forwarded_and_a_copy_names_its_author(
    kind, size, source_protected, protected, forwarded_from, poll
):
    """A protected channel or message can be copied but never forwarded,
    and every copy that loses Telegram's own header says who wrote it: a
    group member, or the author of a repost (the Переслано от fix)."""
    clone_state = state.CloneState.new(
        account_user_id=1, source_peer_id=2, source_title="src", source_kind=kind
    )
    fwd = types.MessageFwdHeader(date=DATE, from_name="X") if forwarded_from else None
    media = (
        types.MessageMediaPoll(
            poll=types.Poll(
                id=1,
                hash=0,
                question=types.TextWithEntities(text="?", entities=[]),
                answers=[],
            ),
            results=types.PollResults(),
        )
        if poll
        else None
    )
    messages = [
        SimpleNamespace(
            id=10 + index,
            reply_to=None,
            media=media,
            noforwards=protected[index],
            fwd_from=fwd,
        )
        for index in range(size)
    ]
    source = SimpleNamespace(id=2, noforwards=source_protected)

    plan = transport.decide(messages, legs.posts(clone_state), source)

    assert plan.reply_to is None and plan.reply_flattened is False
    if size == 1 and poll:
        assert plan.mode == "snapshots"
    elif source_protected or any(protected[:size]):
        assert plan.mode == "reuploaded"
    else:
        assert plan.mode == "forwarded"
    assert plan.needs_author is (
        plan.mode != "forwarded" and (kind != "broadcast" or forwarded_from)
    )


GROUPS = st.none() | st.sampled_from([1, 2, 3])


def message_stream():
    return st.lists(
        st.tuples(st.booleans(), GROUPS).map(
            lambda pair: SimpleNamespace(
                action=object() if pair[0] and pair[1] is None else None,
                grouped_id=pair[1],
            )
        ),
        max_size=12,
    ).map(
        lambda items: [
            SimpleNamespace(id=index + 1, **vars(item))
            for index, item in enumerate(items)
        ]
    )


async def _plan(messages):
    async def stream():
        for message in messages:
            yield message

    return [event async for event in batching.plan(stream())]


@settings(max_examples=500, derandomize=True, deadline=None)
@given(messages=message_stream())
def test_an_album_is_one_batch_and_nothing_is_dropped_or_reordered(messages):
    """Every message is sent once, in order: a service message is skipped
    where it stands, an album is one batch of its consecutive parts, and
    anything else goes alone."""
    events = asyncio.run(_plan(messages))

    flat = [
        message
        for event in events
        for message in (
            [event.message]
            if isinstance(event, batching.ServiceSkip)
            else event.messages
        )
    ]
    assert [message.id for message in flat] == [message.id for message in messages]
    for event in events:
        if isinstance(event, batching.ServiceSkip):
            assert event.message.action is not None
            continue
        groups = {message.grouped_id for message in event.messages}
        assert all(message.action is None for message in event.messages)
        assert len(groups) == 1
        assert len(event.messages) == 1 or groups != {None}
    batches = [event for event in events if isinstance(event, batching.Batch)]
    for before, after in zip(batches, batches[1:], strict=False):
        group = before.messages[-1].grouped_id
        touching = before.messages[-1].id + 1 == after.messages[0].id
        assert group is None or not touching or after.messages[0].grouped_id != group


@pytest.mark.parametrize("grouped_id", [True, "1", 1.0])
def test_an_album_id_that_is_not_a_number_stops_the_batch(grouped_id):
    message = SimpleNamespace(id=1, action=None, grouped_id=grouped_id)
    with pytest.raises(PolicyError, match="album group id"):
        asyncio.run(_plan([message]))


KINDS = {
    "broadcast": types.PeerChannel,
    "megagroup": types.PeerChannel,
    "forum": types.PeerChannel,
    "basic": types.PeerChat,
    "dialog": types.PeerUser,
}


@settings(max_examples=500, derandomize=True, deadline=None)
@given(
    kind=st.sampled_from(sorted(KINDS)),
    peer=st.integers(1, 10**12),
    other_kind=st.sampled_from(sorted(KINDS)),
    title=st.text(alphabet="aAбБ1²-_ ", max_size=6),
    typed=st.one_of(
        st.text(alphabet="aAбБ1²٣-_ ", max_size=6),
        st.sampled_from(["+1", "1_000", " 1", "1 ", "-", "--1", "²", "٣"]),
    ),
    in_title=st.booleans(),
)
def test_a_typed_source_names_a_clone_by_its_own_peer_or_its_title(
    kind, peer, other_kind, title, typed, in_title
):
    """ADR-0104: a number names a clone only as that clone's own marked
    peer id, never the same bare id of another peer class; anything else is
    a case-insensitive part of the title, even when Python would read it as
    a number (`+1`, `1_000`, ` 1`); no input crashes the lookup."""
    if in_title:
        title = title[:3] + typed.upper() + title[3:]
    clone_state = state.CloneState.new(
        account_user_id=1, source_peer_id=peer, source_title=title, source_kind=kind
    )
    own = telethon_utils.get_peer_id(KINDS[kind](peer))
    other = telethon_utils.get_peer_id(KINDS[other_kind](peer))

    assert lookup.matches(clone_state, str(own)) is True
    assert lookup.matches(clone_state, str(other)) is (own == other)
    assert lookup.matches(clone_state, None) is True
    found = lookup.matches(clone_state, typed)
    if _number(typed) is None:
        assert found is (typed.casefold() in title.casefold())
    else:
        assert found is (_number(typed) == own)


def _number(typed: str) -> int | None:
    """An optional minus sign and then decimal digits: the only number SOURCE takes."""
    digits = typed.removeprefix("-")
    return int(typed) if digits and digits.isdecimal() else None


@settings(max_examples=300, derandomize=True, deadline=None)
@given(
    text=st.text(alphabet="ab😀я\n", max_size=8),
    prefix=st.text(alphabet="Пер😀 :\n", max_size=8),
    spans=st.lists(st.tuples(st.integers(0, 8), st.integers(1, 4)), max_size=3),
)
def test_a_prefix_moves_every_entity_by_its_length_in_utf16_units(text, prefix, spans):
    """Telegram counts entity offsets in UTF-16 units: an attribution or quote
    prefix with an emoji moves the body's formatting by two per emoji, so
    every entity still covers the same characters of the body."""
    entities = [types.MessageEntityBold(offset=o, length=n) for o, n in spans]
    lead = [types.MessageEntityItalic(offset=0, length=1)] if prefix else []

    result, shifted = attribution.with_prefix(text, entities, prefix, lead)

    assert result == prefix + text
    shift = len(prefix.encode("utf-16-le")) // 2
    head, body = (shifted or [])[: len(lead)], (shifted or [])[len(lead) :]
    assert [e.to_dict() for e in head] == [e.to_dict() for e in lead]
    assert [(type(e), e.offset - shift, e.length) for e in body] == [
        (types.MessageEntityBold, o, n) for o, n in spans
    ]
    assert [e.offset for e in entities] == [o for o, _ in spans]
    if not prefix:
        assert shifted == (entities or None)
