from tgcli import safety


def _kind(dialog) -> str:
    if dialog.is_group:
        return "group"
    if dialog.is_channel or getattr(dialog, "is_community", False):
        return "channel"
    return "user"


async def fetch_dialogs(
    tg, limit: int = 50, *, unread_only: bool = False, kind: str | None = None
) -> dict:
    dialogs = []
    more = False
    denied = safety.denied_peers()
    async for dialog in tg.iter_dialogs():
        if dialog.id in denied:
            continue
        mentions = (
            getattr(getattr(dialog, "dialog", None), "unread_mentions_count", 0) or 0
        )
        if unread_only and not (dialog.unread_count or mentions):
            continue
        if kind is not None and _kind(dialog) != kind:
            continue
        if len(dialogs) >= limit:
            more = True
            break
        dialogs.append(
            {
                "id": dialog.id,
                "name": dialog.name,
                "kind": _kind(dialog),
                "username": getattr(dialog.entity, "username", None),
                "unread": dialog.unread_count,
                "mentions": mentions,
                "last_message_at": dialog.date.isoformat() if dialog.date else None,
            }
        )
    return {"dialogs": dialogs, "more": more}
