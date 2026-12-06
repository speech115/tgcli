from tgcli import chatref, pace, safety
from tgcli.errors import NotFoundError
from tgcli.messages import dialog_name, message_to_dict


async def fetch_search(
    tg, chat: str, query: str, limit: int = 20, *, from_user=None, since=None
) -> dict:
    async def fetch(peer):
        found = []
        seen = None
        async for message in tg.iter_messages(
            peer,
            search=query,
            limit=limit + 1,
            from_user=from_user,
            wait_time=pace.INTERACTIVE_PAGE_WAIT,
        ):
            seen = seen or getattr(message, "chat", None)
            if since is not None and message.date is not None and message.date < since:
                break
            found.append(message)
        return found, seen

    try:
        entity, found = await chatref.resolve_with(tg, chat, fetch)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    return {
        "dialog": {"id": entity.id, "name": dialog_name(entity, chat)},
        "query": query,
        "messages": [message_to_dict(message, entity) for message in found[:limit]],
        "more": len(found) > limit,
    }


async def fetch_search_all(tg, query: str, limit: int = 20) -> dict:
    denied = safety.denied_peers()
    messages = []
    more = False
    async for message in tg.iter_messages(
        None, search=query, limit=limit + 1, wait_time=pace.INTERACTIVE_PAGE_WAIT
    ):
        chat_id = getattr(message, "chat_id", None)
        if chat_id is not None and chat_id in denied:
            continue
        if len(messages) >= limit:
            more = True
            break
        chat = getattr(message, "chat", None)
        entry = message_to_dict(message, chat)
        entry["dialog"] = {
            "id": chat_id,
            "name": dialog_name(chat, "") if chat is not None else None,
        }
        messages.append(entry)
    return {"query": query, "messages": messages, "more": more}
