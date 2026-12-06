"""Forum destinations and topic maps for forum clones."""

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import confirm, safety
from tgcli.clone import state
from tgcli.errors import PolicyError
from tgcli.output import note

GENERAL_TOPIC_ID = 1


def is_forum_destination(entity, *, title: str | None = None) -> bool:
    active = any(
        getattr(item, "active", False)
        for item in (getattr(entity, "usernames", None) or ())
    )
    return bool(
        (title is None or getattr(entity, "title", None) == title)
        and getattr(entity, "creator", False)
        and getattr(entity, "megagroup", False)
        and not getattr(entity, "broadcast", False)
        and getattr(entity, "username", None) is None
        and not active
    )


def create_request(marker: str):
    return functions.channels.CreateChannelRequest(
        title=marker, about="", broadcast=False, megagroup=True
    )


async def ensure_forum(mutate, destination) -> None:
    if not getattr(destination, "forum", False):
        await mutate(
            functions.channels.ToggleForumRequest(
                channel=destination, enabled=True, tabs=False, sidebar=False
            )
        )
        destination.forum = True


async def create_topic(
    mutate,
    destination,
    clone_state,
    source_topic_id,
    *,
    account_alias: str,
    title: str,
    icon_color=None,
    icon_emoji_id=None,
) -> int:
    random_id = confirm.random_id()
    request = functions.messages.CreateForumTopicRequest(
        peer=destination,
        title=title,
        random_id=random_id,
        icon_color=icon_color,
        icon_emoji_id=icon_emoji_id,
    )
    safety.append_audit(
        "clone-sync-topic",
        account_alias,
        {
            "clone_id": clone_state.clone_id,
            "source_topic_id": source_topic_id,
        },
    )
    try:
        response = await mutate(request)
    except (
        telethon_errors.PremiumAccountRequiredError,
        telethon_errors.DocumentInvalidError,
        telethon_errors.ChatAdminRequiredError,
        telethon_errors.BadRequestError,
    ) as exc:
        if icon_emoji_id is None or not _icon_emoji_refusal(exc):
            raise
        note(
            f"warning: clone forum topic {source_topic_id} custom icon skipped "
            f"({exc}); creating topic with default icon"
        )
        fallback = functions.messages.CreateForumTopicRequest(
            peer=destination,
            title=title,
            random_id=random_id,
            icon_color=icon_color,
            icon_emoji_id=None,
        )
        response = await mutate(fallback)
    [destination_topic_id] = confirm.confirmed_ids(
        response, [random_id], what="the complete cloned batch"
    )
    clone_state.record_topic(source_topic_id, destination_topic_id)
    state.save(clone_state)
    return destination_topic_id


def _icon_emoji_refusal(exc: Exception) -> bool:
    if isinstance(
        exc,
        (
            telethon_errors.PremiumAccountRequiredError,
            telethon_errors.DocumentInvalidError,
        ),
    ):
        return True
    message = str(getattr(exc, "message", "") or exc).upper()
    return any(
        token in message for token in ("ICON", "EMOJI", "PREMIUM", "DOCUMENT_INVALID")
    )


def topic_id_of(message) -> int:
    header = getattr(message, "reply_to", None)
    if header is None or not getattr(header, "forum_topic", False):
        return GENERAL_TOPIC_ID
    topic_id = header.reply_to_top_id
    topic_id = header.reply_to_msg_id if topic_id is None else topic_id
    if type(topic_id) is not int or not 0 < topic_id <= 2_147_483_647:
        raise PolicyError("clone topic id is invalid")
    return topic_id


def placement_only(header) -> bool:
    return bool(
        header is not None
        and getattr(header, "forum_topic", False)
        and header.reply_to_top_id is None
    )


async def ensure_topic(
    mutate,
    source,
    destination,
    clone_state,
    source_topic_id: int,
    counters: dict,
    *,
    account_alias: str,
) -> int:
    if source_topic_id == GENERAL_TOPIC_ID:
        return GENERAL_TOPIC_ID
    known = clone_state.topic_dest_for(source_topic_id)
    if known is not None:
        return known
    response = await mutate(
        functions.messages.GetForumTopicsByIDRequest(
            peer=source, topics=[source_topic_id]
        )
    )
    found = [
        item
        for item in getattr(response, "topics", ())
        if getattr(item, "id", None) == source_topic_id
        and isinstance(getattr(item, "title", None), str)
        and item.title
    ]
    if len(found) != 1:
        raise PolicyError("Telegram did not return exactly one valid topic")
    counters["topics_created"] += 1
    return await create_topic(
        mutate,
        destination,
        clone_state,
        source_topic_id,
        account_alias=account_alias,
        title=found[0].title,
    )


def place(reply_to, destination_topic_id: int):
    if destination_topic_id == GENERAL_TOPIC_ID:
        return reply_to
    if reply_to is None:
        return types.InputReplyToMessage(reply_to_msg_id=destination_topic_id)
    reply_to.top_msg_id = destination_topic_id
    return reply_to


async def edit_topic(
    mutate,
    destination,
    clone_state,
    source_topic_id: int,
    *,
    account_alias: str,
    title: str | None = None,
    icon_emoji_id: int | None = None,
    closed: bool | None = None,
    hidden: bool | None = None,
) -> bool:
    """Mirror a forum topic rename, close, hide, or icon change onto destination."""
    dest_topic_id = clone_state.topic_dest_for(source_topic_id)
    if dest_topic_id is None:
        return False
    if all(v is None for v in (title, icon_emoji_id, closed, hidden)):
        return False
    request = functions.messages.EditForumTopicRequest(
        peer=destination,
        topic_id=dest_topic_id,
        title=title,
        icon_emoji_id=icon_emoji_id,
        closed=closed,
        hidden=hidden,
    )
    safety.append_audit(
        "clone-sync-topic-edit",
        account_alias,
        {"clone_id": clone_state.clone_id, "source_topic_id": source_topic_id},
    )
    try:
        await mutate(request)
    except telethon_errors.ChatNotModifiedError:
        return False
    except (
        telethon_errors.PremiumAccountRequiredError,
        telethon_errors.DocumentInvalidError,
        telethon_errors.ChatAdminRequiredError,
        telethon_errors.BadRequestError,
    ) as exc:
        if icon_emoji_id is None or not _icon_emoji_refusal(exc):
            raise
        if all(v is None for v in (title, closed, hidden)):
            return False
        fallback = functions.messages.EditForumTopicRequest(
            peer=destination,
            topic_id=dest_topic_id,
            title=title,
            icon_emoji_id=None,
            closed=closed,
            hidden=hidden,
        )
        try:
            await mutate(fallback)
        except telethon_errors.ChatNotModifiedError:
            return False
    return True
