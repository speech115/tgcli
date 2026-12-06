"""Every `tg archive` leaf's handler, offline and network, for `tgcli.registry`.

Offline leaves take ``(args, config)``; network leaves take ``(tg, args,
account)`` inside the session dispatch opens. Each returns the result document.
"""

from __future__ import annotations

from tgcli import pace
from tgcli.archive import explore as explore_mod
from tgcli.commands import archive as archive_cmd
from tgcli.config import Config


def list_scope(args, config: Config) -> dict:
    alias = archive_cmd.resolve_alias(args.account, config)
    return archive_cmd.list_scope(alias, config)


def status(args, config: Config) -> dict:
    alias = archive_cmd.resolve_alias(args.account, config)
    return archive_cmd.status(alias, config)


def transcribe(args, config: Config) -> dict:
    alias = archive_cmd.resolve_alias(args.account, config)
    return archive_cmd.transcribe(
        alias,
        limit=args.limit,
        max_attempts=args.max_attempts,
        config=config,
        should_stop=pace.exhausted,
    )


def read(args, config: Config) -> dict:
    alias = archive_cmd.resolve_alias(args.account, config)
    return archive_cmd.offline_read(
        alias,
        explore_mod.read,
        args.chat,
        around_id=getattr(args, "around_id", None),
        around_date=getattr(args, "around_date", None),
        since=getattr(args, "since", None),
        until=getattr(args, "until", None),
        limit=args.limit,
        config=config,
    )


def search(args, config: Config) -> dict:
    alias = archive_cmd.resolve_alias(args.account, config)
    return archive_cmd.offline_read(
        alias,
        explore_mod.search,
        args.query,
        chat=getattr(args, "chat", None),
        from_user=getattr(args, "from_user", None),
        since=getattr(args, "since", None),
        until=getattr(args, "until", None),
        kind=getattr(args, "kind", None),
        transcripts_only=bool(getattr(args, "transcripts_only", False)),
        sort=getattr(args, "sort", "relevance"),
        limit=args.limit,
        page=args.page,
        config=config,
    )


async def init(tg, args, account) -> dict:
    return await archive_cmd.init_archive(tg, account.alias)


async def add(tg, args, account) -> dict:
    return await archive_cmd.add_chat(tg, account.alias, args.chat)


async def remove(tg, args, account) -> dict:
    return await archive_cmd.remove_chat(tg, account.alias, args.chat)


async def backfill(tg, args, account) -> dict:
    return await archive_cmd.backfill(
        tg,
        account.alias,
        list(getattr(args, "chats", None) or []),
        limit=args.limit,
        private=bool(getattr(args, "private", False)),
        max_dialogs=args.max_dialogs,
        takeout=bool(getattr(args, "takeout", False)),
        should_stop=pace.exhausted,
    )


async def sync(tg, args, account) -> dict:
    data = await archive_cmd.sync(
        tg,
        account.alias,
        max_events=args.max_events,
        max_dialogs=args.max_dialogs,
        max_media=args.max_media,
        should_stop=pace.exhausted,
    )
    if data.get("remaining") and pace.exhausted():
        data["stop_reason"] = "wall_clock_cap"
    return data
