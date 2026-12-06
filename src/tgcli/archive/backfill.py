"""Selected-dialog archive backfill."""

from __future__ import annotations

import sqlite3
from typing import Any

from tgcli import chatref, pace
from tgcli.archive import scope as scope_mod, store as store_mod
from tgcli.errors import NotFoundError, PolicyError, RateLimitError
from tgcli.messages import dialog_name, message_to_dict
from tgcli.tg_errors import FLOOD_ERRORS


async def enumerate_private_dialogs(
    tg,
    conn: sqlite3.Connection,
    *,
    max_dialogs: int,
) -> tuple[list[str], int, list[Any]]:
    """Walk the dialog list for private chats whose backfill is unfinished.

    Returns up to ``max_dialogs`` refs, how many finished chats were skipped,
    and the entities the walk saw, so backfill never resolves a ref again.
    """
    refs: list[str] = []
    entities: list[Any] = []
    skipped = 0
    async for dialog in pace.paged(tg.iter_dialogs(), pace.DIALOGS_PAGE):
        entity = dialog.entity
        try:
            kind = scope_mod.classify_entity(entity)
        except PolicyError:
            continue
        if kind != "user":
            continue
        peer = scope_mod.peer_id(entity)
        state = store_mod.get_sync_state(conn, peer)
        if (
            state is not None
            and state.get("last_backfill_at") is not None
            and not state.get("more", True)
        ):
            skipped += 1
            continue
        username = getattr(entity, "username", None)
        refs.append(f"@{username}" if username else str(peer))
        entities.append(entity)
        if len(refs) >= max_dialogs:
            break
    return refs, skipped, entities


async def resolve_entity(tg, chat: str):
    try:
        return await chatref.resolve(tg, chat)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None


async def backfill_dialogs(
    tg,
    conn: sqlite3.Connection,
    chats: list[str],
    *,
    limit: int,
    account_user_id: int,
    entities: list[Any] | None = None,
    history_tg=None,
    page_wait: float = pace.PAGE_WAIT_S,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch up to ``limit`` recent messages per chat; resume older pages.

    Returns ``(results, stop_reason)``: ``stop_reason`` is set when the
    explicit ``--max-runtime`` wall-clock cap ran out mid-sweep and the run
    stopped normally — the caller turns that into exit 0 with a deferred
    report, never an error. ``entities``, when given, holds each chat's
    already-fetched entity, so its ref is never resolved again.
    """
    results: list[dict[str, Any]] = []
    between_dialogs = (
        pace.Pace(
            pace.PAGE_WAIT_S,
            min_interval=pace.SEND_MIN_INTERVAL_S,
            max_interval=pace.SEND_MAX_INTERVAL_S,
        )
        if page_wait > 0
        else None
    )
    known = entities if entities is not None else [None] * len(chats)
    for chat, entity in zip(chats, known, strict=True):
        if pace.exhausted():
            return results, "wall_clock_cap"
        if between_dialogs is not None:
            await between_dialogs.wait()
        results.append(
            await backfill_one(
                tg,
                conn,
                chat,
                limit=limit,
                account_user_id=account_user_id,
                entity=entity,
                history_tg=history_tg,
                page_wait=page_wait,
            )
        )
    return results, None


def _checkpoint_flood(
    conn: sqlite3.Connection,
    peer: int | None,
    ids: list[int],
    prior: dict[str, Any] | None,
    seconds: int,
) -> None:
    if peer is None:
        return
    with conn:
        store_mod.upsert_sync_state(
            conn,
            peer,
            oldest_id=min(ids) if ids else (prior or {}).get("oldest_id"),
            newest_id=max(ids) if ids else (prior or {}).get("newest_id"),
            more=True,
            last_error=f"FLOOD_WAIT:{seconds}",
        )


async def backfill_one(
    tg,
    conn: sqlite3.Connection,
    chat: str,
    *,
    limit: int,
    account_user_id: int,
    entity=None,
    history_tg=None,
    page_wait: float = pace.PAGE_WAIT_S,
) -> dict[str, Any]:
    peer: int | None = None
    kind: str | None = None
    state = None
    stored = 0
    inserted = 0
    updated = 0
    ids: list[int] = []
    batch: list[dict[str, Any]] = []
    more = False

    def _flush() -> None:
        nonlocal stored, inserted, updated
        if not batch or peer is None:
            return
        with conn:
            for item in batch:
                action = store_mod.upsert_message(conn, peer, item)
                stored += 1
                if action == "inserted":
                    inserted += 1
                elif action == "updated":
                    updated += 1
                ids.append(int(item["id"]))
        batch.clear()

    try:
        if entity is None:
            entity = await resolve_entity(tg, chat)
        kind = scope_mod.classify_entity(entity)
        scope_mod.allow_backfill(
            kind,
            explicitly_scoped=store_mod.in_explicit_scope(
                conn, scope_mod.peer_id(entity)
            ),
        )
        peer = scope_mod.peer_id(entity)
        state = store_mod.get_sync_state(conn, peer)
        offset_id = int(state["oldest_id"]) if state and state.get("oldest_id") else 0
        reader = history_tg if history_tg is not None else tg
        async for message in reader.iter_messages(
            entity, limit=limit, offset_id=offset_id, wait_time=page_wait
        ):
            batch.append(message_to_dict(message, entity))
            if len(batch) >= 100:
                _flush()
        _flush()
        more = stored >= limit and limit > 0
    except FLOOD_ERRORS as exc:
        _flush()
        seconds = int(exc.seconds)
        _checkpoint_flood(conn, peer, ids, state, seconds)
        raise RateLimitError(
            f"rate limited during archive backfill of {chat!r}",
            retry_after=seconds,
        ) from exc
    except Exception as exc:
        _flush()
        if peer is not None:
            with conn:
                store_mod.upsert_sync_state(
                    conn,
                    peer,
                    oldest_id=min(ids) if ids else (state or {}).get("oldest_id"),
                    newest_id=max(ids) if ids else (state or {}).get("newest_id"),
                    more=True,
                    last_error=f"{type(exc).__name__}:{exc}",
                )
        raise

    assert entity is not None and peer is not None and kind is not None
    username = getattr(entity, "username", None)
    title = scope_mod.entity_title(entity)
    chat_ref = chat
    if username and not str(chat).lstrip("@").casefold() == str(username).casefold():
        chat_ref = f"@{username}" if not str(chat).startswith("@") else chat
    with conn:
        store_mod.upsert_sync_state(
            conn,
            peer,
            oldest_id=min(ids) if ids else (state or {}).get("oldest_id"),
            newest_id=max(ids) if ids else (state or {}).get("newest_id"),
            more=more,
            last_error=None,
            kind=kind,
            title=title,
            username=username,
            chat_ref=chat_ref,
        )
    return {
        "chat": chat,
        "peer_id": peer,
        "kind": kind,
        "dialog": {"id": entity.id, "name": dialog_name(entity, chat)},
        "stored": stored,
        "inserted": inserted,
        "updated": updated,
        "more": more,
        "oldest_id": min(ids) if ids else None,
        "newest_id": max(ids) if ids else None,
    }


def validate_dialogs(chats: list[str], *, maximum: int) -> list[str]:
    if not chats:
        raise PolicyError(
            "archive backfill requires at least one CHAT or --private; "
            "there is no empty-list all-dialogs sentinel"
        )
    cleaned = [chat for chat in chats if chat]
    if len(cleaned) != len(chats) or not cleaned:
        raise PolicyError("archive backfill CHAT values must be non-empty")
    if len(cleaned) > maximum:
        raise PolicyError(
            f"archive backfill accepts at most {maximum} dialogs per invocation"
        )
    return cleaned


def validate_private_mode(*, private: bool, chats: list[str]) -> None:
    if private and chats:
        raise PolicyError(
            "archive backfill --private enumerates private dialogs; "
            "do not pass CHAT arguments with --private"
        )
    if not private and not chats:
        raise PolicyError(
            "archive backfill requires at least one CHAT or --private; "
            "there is no empty-list all-dialogs sentinel"
        )


async def backfill_private(
    tg,
    conn: sqlite3.Connection,
    *,
    limit: int,
    max_dialogs: int,
    account_user_id: int,
    history_tg=None,
    page_wait: float = pace.PAGE_WAIT_S,
) -> dict[str, Any]:
    refs, skipped, entities = await enumerate_private_dialogs(
        tg, conn, max_dialogs=max_dialogs
    )
    if not refs:
        return {
            "mode": "private",
            "limit": limit,
            "max_dialogs": max_dialogs,
            "dialogs": [],
            "stored": 0,
            "skipped_complete": skipped,
        }
    dialogs, stop_reason = await backfill_dialogs(
        tg,
        conn,
        refs,
        limit=limit,
        account_user_id=account_user_id,
        entities=entities,
        history_tg=history_tg,
        page_wait=page_wait,
    )
    data: dict[str, Any] = {
        "mode": "private",
        "limit": limit,
        "max_dialogs": max_dialogs,
        "dialogs": dialogs,
        "stored": sum(item["stored"] for item in dialogs),
        "skipped_complete": skipped,
    }
    if stop_reason is not None:
        data["stop_reason"] = stop_reason
        data["deferred"] = len(refs) - len(dialogs)
        data["resume"] = refs[len(dialogs)] if len(dialogs) < len(refs) else None
    return data
