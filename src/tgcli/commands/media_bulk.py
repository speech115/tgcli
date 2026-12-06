"""`tg media download` over many messages, and `tg media manifest`."""

import asyncio
from pathlib import Path

from telethon import errors as telethon_errors

from tgcli import chatref, pace
from tgcli.commands import media
from tgcli.errors import (
    NotFoundError,
    PartialFailure,
    PolicyError,
    RateLimitError,
    TgcliError,
)
from tgcli.messages import dialog_name, media_kind
from tgcli.tg_errors import FLOOD_ERRORS

BULK_DOWNLOAD_CAP = 100
BULK_MEDIA_CONCURRENCY = 3
ALBUM_NEIGHBOR_WINDOW = 10


def parse_message_ids(raw: str) -> list[int]:
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise PolicyError("--message-ids must list at least one id")
    ids: list[int] = []
    for part in parts:
        try:
            value = int(part)
        except ValueError as exc:
            raise PolicyError(f"invalid message id in --message-ids: {part!r}") from exc
        if value < 1:
            raise PolicyError(f"invalid message id in --message-ids: {part!r}")
        ids.append(value)
    if len(ids) > BULK_DOWNLOAD_CAP:
        raise PolicyError(
            f"--message-ids accepts at most {BULK_DOWNLOAD_CAP} ids (got {len(ids)})"
        )
    return ids


async def download_media_bulk(
    tg,
    chat: str,
    account_alias: str,
    *,
    message_ids: list[int] | None = None,
    kind: str | None = None,
    since=None,
    limit: int | None = None,
    output: str | None = None,
    progress=None,
    resolved_entity=None,
    preloaded_messages: list | None = None,
    private_channel_id: int | None = None,
) -> dict:
    """Download many media messages. Raises PartialFailure if any fail."""

    if resolved_entity is not None:
        entity = resolved_entity
    else:
        try:
            entity = await chatref.resolve(tg, chat)
        except ValueError:
            raise NotFoundError(f"dialog not found: {chat!r}") from None

    effective_limit = BULK_DOWNLOAD_CAP if limit is None else limit
    if effective_limit < 1:
        raise PolicyError("bulk media --limit must be positive")
    if effective_limit > BULK_DOWNLOAD_CAP:
        raise PolicyError(f"bulk media --limit may not exceed {BULK_DOWNLOAD_CAP}")

    if message_ids is not None and len(message_ids) > BULK_DOWNLOAD_CAP:
        raise PolicyError(
            f"bulk media accepts at most {BULK_DOWNLOAD_CAP} downloads per call"
        )

    output_dir = Path(output).expanduser() if output else Path.home() / "Downloads"
    output_dir.mkdir(parents=True, exist_ok=True)

    items: list[dict] = []
    failed: list[dict] = []
    skipped: list[dict] = []
    hard_error: BaseException | None = None
    between_files = pace.Pace(
        pace.MEDIA_INTERVAL_S,
        min_interval=pace.MEDIA_MIN_INTERVAL_S,
        max_interval=pace.MEDIA_MAX_INTERVAL_S,
    )

    async def _run_one(source, target, out_path: Path):
        await between_files.wait()
        try:
            result = await media.download_media(
                tg,
                source,
                account_alias,
                output=str(out_path),
                progress=progress,
                target=target,
            )
            return (
                "ok",
                {
                    "message_id": source.message_id,
                    "path": result["path"],
                    "bytes": result["bytes"],
                    "resumed": result["resumed"],
                },
                None,
            )
        except NotFoundError as exc:
            return (
                "not_found",
                {"message_id": source.message_id, "error": str(exc)},
                None,
            )
        except PolicyError as exc:
            if str(exc).startswith("output path already exists: "):
                return (
                    "skipped",
                    {"message_id": source.message_id, "reason": str(exc)},
                    None,
                )
            return (
                "hard",
                {"message_id": source.message_id, "error": str(exc)},
                exc,
            )
        except FLOOD_ERRORS as exc:
            return (
                "hard",
                {"message_id": source.message_id, "error": str(exc)},
                exc,
            )
        except telethon_errors.UnauthorizedError:
            raise
        except Exception as exc:
            return (
                "hard",
                {"message_id": source.message_id, "error": str(exc)},
                exc,
            )

    async def _flush_wave(wave: list[tuple]) -> bool:
        nonlocal hard_error
        if not wave:
            return False
        if len(wave) == 1:
            outcomes = [await _run_one(*wave[0])]
        else:
            outcomes = [None] * len(wave)

            async def _slot(idx: int, args: tuple) -> None:
                outcomes[idx] = await _run_one(*args)

            try:
                async with asyncio.TaskGroup() as group:
                    for idx, args in enumerate(wave):
                        group.create_task(_slot(idx, args))
            except ExceptionGroup as eg:
                raise eg.exceptions[0] from eg
        wave.clear()
        for outcome in outcomes:
            if outcome is None:
                continue
            status, payload, exc = outcome
            if status == "ok":
                items.append(payload)
            elif status == "skipped":
                skipped.append(payload)
            elif status == "not_found":
                failed.append(payload)
            else:
                failed.append(payload)
                if hard_error is None:
                    hard_error = exc
        return hard_error is not None

    wave: list[tuple] = []
    async for source, target, resolve_error in _iter_bulk_candidates(
        tg,
        entity,
        chat,
        account_alias,
        message_ids=message_ids,
        kind=kind,
        since=since,
        preloaded_messages=preloaded_messages,
        private_channel_id=private_channel_id,
    ):
        if len(items) + len(wave) >= effective_limit:
            if await _flush_wave(wave) or len(items) >= effective_limit:
                break
        if resolve_error is not None:
            failed.append(
                {"message_id": source.message_id, "error": str(resolve_error)}
            )
            continue
        if target is None:
            continue
        fallback_id = (
            source.story_id if source.story_id is not None else source.message_id
        )
        if fallback_id is None:
            continue
        unprefixed = media.safe_filename(target.filename, fallback_id)
        name = f"{fallback_id}-{unprefixed}"
        out_path = output_dir / name
        media._adopt_checkpoint(
            source,
            [output_dir / unprefixed, output_dir / f"media-{fallback_id}.bin"],
            out_path,
        )
        wave.append((source, target, out_path))
        if (
            len(wave) >= BULK_MEDIA_CONCURRENCY
            or len(items) + len(wave) >= effective_limit
        ):
            if await _flush_wave(wave):
                break
    if hard_error is None and wave:
        await _flush_wave(wave)

    data = {
        "dialog": {"id": entity.id, "name": dialog_name(entity, chat)},
        "items": items,
        "count": len(items),
        "failed": failed,
        "skipped": skipped,
    }
    if failed or hard_error is not None:
        if isinstance(hard_error, FLOOD_ERRORS):
            cause = RateLimitError(
                f"rate limited for {hard_error.seconds}s",
                retry_after=hard_error.seconds,
            )
        elif isinstance(hard_error, TgcliError):
            cause = hard_error
        elif hard_error is not None:
            cause = TgcliError(str(hard_error))
        else:
            cause = NotFoundError("one or more media messages were not found")
        raise PartialFailure(
            f"bulk media download finished with {len(failed)} failure(s)",
            data,
            cause=cause,
        )
    return data


async def download_media_album(
    tg,
    source: media.MediaSource,
    account_alias: str,
    *,
    output: str | None = None,
    progress=None,
) -> dict:
    """Download every media message belonging to ``source``'s Telegram album."""
    if source.message_id is None:
        raise NotFoundError(f"invalid media source: {media._source_label(source)}")
    try:
        if source.private_channel_id is not None:
            entity = await media._resolve_private_entity(
                tg, source.private_channel_id, account_alias
            )
        else:
            assert source.chat is not None
            entity = await chatref.resolve(tg, source.chat)
    except ValueError:
        raise NotFoundError(f"dialog not found: {source.chat!r}") from None

    anchor = await tg.get_messages(entity, ids=source.message_id)
    if anchor is None:
        raise NotFoundError(f"downloadable media not found: {source.message_id}")
    grouped_id = getattr(anchor, "grouped_id", None)
    if grouped_id is not None:
        lo = max(1, source.message_id - ALBUM_NEIGHBOR_WINDOW)
        hi = source.message_id + ALBUM_NEIGHBOR_WINDOW
        neighbors = await tg.get_messages(entity, ids=list(range(lo, hi + 1)))
        album_messages = sorted(
            (
                item
                for item in (neighbors or ())
                if item is not None
                and getattr(item, "grouped_id", None) == grouped_id
                and getattr(item, "media", None)
            ),
            key=lambda item: item.id,
        )
    else:
        album_messages = [anchor] if getattr(anchor, "media", None) else []
    if not album_messages:
        raise NotFoundError(f"downloadable media not found: {source.message_id}")

    chat_label = (
        f"-100{source.private_channel_id}"
        if source.private_channel_id is not None
        else (source.chat or str(entity.id))
    )
    return await download_media_bulk(
        tg,
        chat_label,
        account_alias,
        message_ids=[item.id for item in album_messages],
        output=output,
        progress=progress,
        resolved_entity=entity,
        preloaded_messages=album_messages,
        private_channel_id=source.private_channel_id,
    )


async def _iter_bulk_candidates(
    tg,
    entity,
    chat: str,
    account_alias: str,
    *,
    message_ids: list[int] | None,
    kind: str | None,
    since,
    preloaded_messages: list | None = None,
    private_channel_id: int | None = None,
):
    """Yield ``(source, target, resolve_error)`` rows for bulk download.

    Candidate-resolution ``NotFoundError`` is yielded as ``resolve_error`` so
    the caller can record an additive ``failed`` row and continue the batch.
    """
    if message_ids is not None:
        fetched = (
            preloaded_messages
            if preloaded_messages is not None
            else await tg.get_messages(entity, ids=list(message_ids))
        )
        by_id = {
            msg.id: msg
            for msg in (fetched or ())
            if msg is not None and hasattr(msg, "id")
        }
        for message_id in message_ids:
            source = media.MediaSource(
                chat=None if private_channel_id is not None else chat,
                message_id=message_id,
                private_channel_id=private_channel_id,
            )
            message = by_id.get(message_id)
            if message is None:
                msg = (
                    f"message not found: {message_id}"
                    if (kind is not None or since is not None)
                    else f"downloadable media not found: {message_id}"
                )
                yield source, None, NotFoundError(msg)
                continue
            if kind is not None and media_kind(message) != kind:
                continue
            if since is not None and message.date is not None and message.date < since:
                continue
            if not getattr(message, "media", None):
                yield (
                    source,
                    None,
                    NotFoundError(f"downloadable media not found: {message_id}"),
                )
                continue
            target = media._DownloadTarget(
                media=message.media,
                filename=media._message_filename(message, message_id),
                size=media._message_size(message),
            )
            yield source, target, None
        return

    async for message in tg.iter_messages(
        entity, limit=None, wait_time=pace.PAGE_WAIT_S
    ):
        if since is not None and message.date is not None and message.date < since:
            break
        if kind is not None and media_kind(message) != kind:
            continue
        if not getattr(message, "media", None):
            continue
        yield (
            media.MediaSource(
                chat=chat, message_id=message.id, private_channel_id=None
            ),
            media._DownloadTarget(
                media=message.media,
                filename=media._message_filename(message, message.id),
                size=media._message_size(message),
            ),
            None,
        )


def _manifest_item(message, kind: str) -> dict:
    file = getattr(message, "file", None)
    return {
        "message_id": message.id,
        "type": kind,
        "size": getattr(file, "size", None) if file else None,
        "mime": getattr(file, "mime_type", None) if file else None,
        "filename": getattr(file, "name", None) if file else None,
    }


async def manifest(
    tg,
    source: str,
    *,
    kind: str | None = None,
    since=None,
    limit: int = 100,
) -> dict:

    try:
        entity = await chatref.resolve(tg, source)
    except (ValueError, telethon_errors.ChannelPrivateError):
        raise NotFoundError(f"dialog not found: {source!r}") from None

    items = []
    async for message in tg.iter_messages(
        entity, limit=limit, wait_time=pace.INTERACTIVE_PAGE_WAIT
    ):
        if since is not None and message.date is not None and message.date < since:
            break
        found = media_kind(message)
        if found is None:
            continue
        if kind is not None and found != kind:
            continue
        items.append(_manifest_item(message, found))

    return {
        "dialog": {"id": entity.id, "name": dialog_name(entity, source)},
        "items": items,
        "count": len(items),
    }
