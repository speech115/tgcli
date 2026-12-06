from telethon import errors as telethon_errors

from tgcli import chatref, pace
from tgcli.errors import NotFoundError
from tgcli.messages import dialog_name, message_to_dict


async def fetch_message(tg, chat: str, message_id: int, context: int = 0) -> dict:
    batch_ids = (
        [
            item
            for item in range(message_id - context, message_id + context + 1)
            if item > 0
        ]
        if context > 0
        else None
    )

    async def fetch(peer):
        if batch_ids is not None:
            raw = await tg.get_messages(peer, ids=batch_ids)
            items = list(raw) if raw is not None else []
            by_id = {
                item.id: item
                for item in items
                if item is not None and getattr(item, "id", None) is not None
            }
            target = by_id.get(message_id)
            neighbors = [
                by_id[item_id]
                for item_id in batch_ids
                if item_id != message_id and item_id in by_id
            ]
            seen = getattr(target, "chat", None)
            if seen is None:
                for item in neighbors:
                    seen = getattr(item, "chat", None)
                    if seen is not None:
                        break
            return (target, neighbors), seen
        message = await tg.get_messages(peer, ids=message_id)
        return (message, []), getattr(message, "chat", None)

    try:
        entity, (message, neighbors) = await chatref.resolve_with(tg, chat, fetch)
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    if message is None:
        raise NotFoundError(f"message not found: {message_id}")

    data = {
        "dialog": {"id": entity.id, "name": dialog_name(entity, chat)},
        "message": message_to_dict(message, entity),
    }
    if context > 0:
        data["context"] = [message_to_dict(item, entity) for item in neighbors]
    return data


async def fetch_messages(
    tg,
    chat: str,
    limit: int = 20,
    *,
    before_id: int | None = None,
    after_id: int | None = None,
    since=None,
    until=None,
    topic: int | None = None,
) -> dict:
    async def fetch(peer):
        found = []
        seen = None
        async for message in tg.iter_messages(
            peer,
            limit=limit,
            offset_id=before_id or 0,
            min_id=after_id or 0,
            offset_date=until,
            reply_to=topic,
            wait_time=pace.INTERACTIVE_PAGE_WAIT,
        ):
            seen = seen or getattr(message, "chat", None)
            if since is not None and message.date is not None and message.date < since:
                break
            found.append(message)
        return found, seen

    try:
        entity, found = await chatref.resolve_with(tg, chat, fetch)
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {chat!r}") from None

    messages = [message_to_dict(message, entity) for message in found]
    ids = [message["id"] for message in messages]
    return {
        "dialog": {"id": entity.id, "name": dialog_name(entity, chat)},
        "messages": messages,
        "page": {
            "oldest_id": min(ids) if ids else None,
            "newest_id": max(ids) if ids else None,
        },
    }
