"""Direct mutations on existing messages: edit and delete."""

from telethon.errors import MessageNotModifiedError

from tgcli import chatref, markup, safety
from tgcli.errors import NotFoundError


async def _input_peer(tg, chat: str):
    try:
        return await chatref.resolve_input(tg, chat)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None


async def edit_message(
    tg,
    chat: str,
    message_id: int,
    text: str,
    *,
    account: str,
    fmt: str = "plain",
) -> dict:
    body, entities = markup.render(text, fmt)
    peer = await _input_peer(tg, chat)
    safety.append_audit("edit", account, {"chat": chat, "message_id": message_id})
    try:
        message = await tg.edit_message(
            peer,
            message_id,
            body,
            formatting_entities=entities,
            parse_mode=None,
        )
        edited_id = message.id
    except MessageNotModifiedError:
        edited_id = message_id
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    safety.append_audit("edit-result", account, {"message_id": edited_id})
    return {"message_id": edited_id}


async def delete_message(
    tg,
    chat: str,
    message_id: int,
    *,
    account: str,
) -> dict:
    peer = await _input_peer(tg, chat)
    safety.append_audit("delete", account, {"chat": chat, "message_id": message_id})
    try:
        await tg.delete_messages(peer, [message_id], revoke=True)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None
    safety.append_audit("delete-result", account, {"message_id": message_id})
    return {"message_id": message_id}
