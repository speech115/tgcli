"""Reupload media: the still-thumb picker, the upload, and the download cache.

Everything a reuploaded batch needs to turn a source message into
`InputMediaUploaded*` bytes on disk and back, kept out of the command module
so the sync path reads as decisions rather than transfer mechanics.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path

from telethon.tl import types

from tgcli import atomic, pace
from tgcli.clone import progress as clone_progress, state
from tgcli.errors import PolicyError
from tgcli.output import note
from tgcli.state_paths import ensure_state_dir
from tgcli.tg_errors import NOT_REFUSALS
from tgcli.transfer import (
    CHUNK_SIZE,
    CLONE_TRANSFER_PARALLEL,
    _photo_with_largest_size_last,
    download_resumable_windowed,
    keep_proven_bytes,
    media_byte_size,
    media_identity,
    upload_parts,
)

STILL_THUMB_SIZES = (
    types.PhotoSize,
    types.PhotoCachedSize,
    types.PhotoStrippedSize,
)


def thumb_weight(thumb) -> int:
    stored = getattr(thumb, "bytes", None)
    return len(stored) if stored is not None else getattr(thumb, "size", 0)


def document_thumb(document):
    """The document's largest still-image thumb size, or None.

    The size *object* is returned, never an index into ``document.thumbs``:
    Telethon sorts the sizes and drops `PhotoPathSize` before it indexes, so an
    index taken from the original list is out of range on an animated sticker.
    """
    stills = [
        thumb
        for thumb in getattr(document, "thumbs", None) or ()
        if isinstance(thumb, STILL_THUMB_SIZES)
    ]
    return max(stills, key=thumb_weight) if stills else None


async def uploaded_thumb(tg, message, document, path: Path):
    """Upload the source document's still preview, or None.

    Telegram will not regenerate a document preview (a PDF page, a sticker
    still) from the bytes alone, so a reupload without it degrades to a bare
    file row. A preview is fidelity and not content: any refusal below a
    FloodWait drops the thumb and lets the reupload finish.
    """
    thumb = document_thumb(document)
    if thumb is None:
        return None
    try:
        if isinstance(thumb, types.PhotoCachedSize) and thumb.bytes:
            cached_path = path.with_suffix(".jpg")
            with cached_path.open("wb") as handle:
                handle.write(thumb.bytes)
            return await tg.upload_file(str(cached_path))
        downloaded = await tg.download_media(message, file=path, thumb=thumb)
        if downloaded is None:
            return None
        return await tg.upload_file(downloaded)
    except NOT_REFUSALS:
        raise
    except Exception as exc:
        note(f"warning: clone thumb skipped for source message {message.id}: {exc}")
        return None


def _plain_video(attributes) -> bool:
    """A video that is not a GIF: Telegram must keep showing it as a video."""
    return any(
        isinstance(item, types.DocumentAttributeVideo) for item in attributes
    ) and not any(
        isinstance(item, types.DocumentAttributeAnimated) for item in attributes
    )


PHOTO_EXTENSIONS = (".jpg", ".jpeg", ".png")


def upload_name(message, path) -> str:
    """The file name the upload declares: the cache file's, except that a photo
    streamed to the extensionless ``src-<id>`` cache name gets ``.jpg``."""
    path = Path(path)
    if isinstance(message.media, types.MessageMediaPhoto) and (
        path.suffix.lower() not in PHOTO_EXTENSIONS
    ):
        return f"{path.stem}.jpg"
    return path.name


async def uploaded_media(tg, message, path, progress=None):
    spoiler = getattr(message.media, "spoiler", None) or None
    if isinstance(message.media, types.MessageMediaPhoto):
        input_file = await upload_parts(
            tg,
            path,
            parallel=CLONE_TRANSFER_PARALLEL,
            file_name=upload_name(message, path),
            progress=clone_progress.transfer_of(progress, message, "upload"),
        )
        return types.InputMediaUploadedPhoto(file=input_file, spoiler=spoiler)
    document = message.media.document
    attributes: list = list(getattr(document, "attributes", None) or ())
    thumb_path = Path(path).with_name(f"thumb-{message.id}")
    if document_thumb(document) is None:
        input_file = await upload_parts(
            tg,
            path,
            parallel=CLONE_TRANSFER_PARALLEL,
            file_name=upload_name(message, path),
            progress=clone_progress.transfer_of(progress, message, "upload"),
        )
        thumb = None
    else:
        try:
            async with asyncio.TaskGroup() as group:
                file_task = group.create_task(
                    upload_parts(
                        tg,
                        path,
                        parallel=CLONE_TRANSFER_PARALLEL,
                        file_name=upload_name(message, path),
                        progress=clone_progress.transfer_of(
                            progress, message, "upload"
                        ),
                    )
                )
                thumb_task = group.create_task(
                    uploaded_thumb(tg, message, document, thumb_path)
                )
        except ExceptionGroup as eg:
            raise eg.exceptions[0] from eg
        input_file = file_task.result()
        thumb = thumb_task.result()
    return types.InputMediaUploadedDocument(
        file=input_file,
        mime_type=getattr(document, "mime_type", None) or "application/octet-stream",
        attributes=attributes,
        nosound_video=_plain_video(attributes) or None,
        spoiler=spoiler,
        thumb=thumb,
    )


def cache_dir(clone_state: state.CloneState) -> Path:
    """Per-clone reupload download cache. Survives a failed batch."""
    return state.clones_dir() / f"{clone_state.clone_id}-media"


def ensure_cache_dir(clone_state: state.CloneState) -> Path:
    """`cache_dir`, created with every level under the state root 0700."""
    return ensure_state_dir("clones", cache_dir(clone_state).name)


def clear_batch_cache(clone_state: state.CloneState, source_ids) -> None:
    """Remove cached download files for settled ``source_ids`` only, leaving any
    concurrently prefetched batches untouched; drop the directory when empty."""
    directory = cache_dir(clone_state)
    if not directory.is_dir():
        return
    prefixes = tuple(f"src-{sid}" for sid in source_ids) + tuple(
        f"thumb-{sid}" for sid in source_ids
    )
    for entry in list(directory.iterdir()):
        name = entry.name
        if any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes):
            entry.unlink(missing_ok=True)
    try:
        directory.rmdir()
    except OSError:
        pass


class MediaPrefetcher:
    """Bounded background downloader overlapping batch N+1 fetch with batch N send."""

    def __init__(self, tg, clone_state: state.CloneState, source, paces, progress):
        self._tg = tg
        self._clone_state = clone_state
        self._source = source
        self._paces = paces
        self._progress = progress
        self._tasks: dict[int, asyncio.Task[Path | None]] = {}
        self._sem = asyncio.Semaphore(2)

    def schedule(self, messages) -> None:
        if pace.exhausted():
            return
        cache = ensure_cache_dir(self._clone_state)
        for message in messages:
            media = getattr(message, "media", None)
            if not isinstance(
                media, (types.MessageMediaPhoto, types.MessageMediaDocument)
            ):
                continue
            if message.id in self._tasks or cached_download(message, cache) is not None:
                continue
            self._tasks[message.id] = asyncio.create_task(self._fetch(message, cache))

    async def _fetch(self, message, cache: Path) -> Path | None:
        async with self._sem:
            if pace.exhausted():
                return None
            if (hit := cached_download(message, cache)) is not None:
                return hit
            await self._paces.media.wait()
            return await download_for_reupload(
                self._tg, message, cache, self._progress, source=self._source
            )

    async def wait_for(self, message_id: int) -> Path | None:
        task = self._tasks.pop(message_id, None)
        if task is None:
            return None
        path = await task
        return path if path is not None and path.is_file() else None

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def complete_marker(target: Path) -> Path:
    """Sibling file that means "this cached download finished".

    Size alone cannot prove it: a pre-fix binary killed mid-stripe left a
    full-size sparse file at the final name, which the reuse check would
    upload as if it were the real media.
    """
    return target.with_name(f"{target.name}.done")


def completed_download(target: Path) -> Path | None:
    """The finished download for ``target``, or None.

    The marker names the file when Telethon chose it (a one-chunk download
    gets an extension); an empty marker means ``target`` itself.
    """
    try:
        name = complete_marker(target).read_text().strip()
    except OSError:
        return None
    if not name or Path(name).name != name:
        return target
    return target.with_name(name)


def download_checkpoint(part: Path) -> Path:
    """Sidecar recording how much of ``part`` is proven media bytes."""
    return part.with_name(f"{part.name}.offset")


def _write_checkpoint(part: Path, size: int, media_id: int | None, offset: int) -> None:
    atomic.replace_text(
        download_checkpoint(part),
        json.dumps({"size": size, "media_id": media_id, "offset": offset}),
    )


def resume_offset(part: Path, size: int, media_id: int | None) -> int:
    """Bytes of ``part`` that may be kept, truncating it to that point.

    Without a checkpoint no byte is proven — a killed pre-resume run left a
    full-size *sparse* `.part` behind, and reusing it would upload zeroes as
    media. A checkpoint whose recorded size or media id differs describes
    another file. Either way the partial is dropped and the download restarts.
    """
    record_path = download_checkpoint(part)
    try:
        record = json.loads(record_path.read_text())
        offset = record["offset"]
        recorded = (record["size"], record["media_id"])
    except (OSError, ValueError, KeyError, TypeError):
        offset, recorded = None, None
    kept = keep_proven_bytes(part, offset) if recorded == (size, media_id) else None
    if kept is None:
        part.unlink(missing_ok=True)
        record_path.unlink(missing_ok=True)
        return 0
    return kept


def cached_download(message, workdir: Path) -> Path | None:
    """Completed on-disk download matching ``message``'s size, or None."""
    target = workdir / f"src-{message.id}"
    size = media_byte_size(message)
    cached = completed_download(target)
    if (
        size is not None
        and cached is not None
        and cached.is_file()
        and cached.stat().st_size == size
    ):
        return cached
    return None


async def _refresh_source_media(tg, source, message_id: int):
    refreshed = await tg.get_messages(source, ids=message_id)
    if refreshed is None or getattr(refreshed, "media", None) is None:
        raise PolicyError(
            f"clone media file reference refresh returned no media for "
            f"message {message_id}"
        )
    return refreshed.media


async def download_for_reupload(
    tg, message, workdir: Path, progress=None, *, source=None
) -> Path:
    if (hit := cached_download(message, workdir)) is not None:
        return hit
    target = workdir / f"src-{message.id}"
    marker = complete_marker(target)
    size = media_byte_size(message)
    cached = completed_download(target)
    if cached is not None:
        cached.unlink(missing_ok=True)
    target.unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    if size is not None and size > CHUNK_SIZE:
        part = target.with_name(f"{target.name}.part")
        media_id = media_identity(message.media)
        offset = resume_offset(part, size, media_id)
        refresh_cb = (
            None
            if source is None
            else lambda: _refresh_source_media(tg, source, message.id)
        )
        written = await download_resumable_windowed(
            tg,
            message.media,
            part,
            offset=offset,
            size=size,
            parallel=CLONE_TRANSFER_PARALLEL,
            checkpoint=lambda current: _write_checkpoint(part, size, media_id, current),
            progress=clone_progress.transfer_of(progress, message, "download"),
            should_stop=pace.exhausted,
            refresh_media=refresh_cb,
        )
        if written != size and pace.exhausted():
            raise pace.CapReached(
                f"clone media download paused at {written}/{size} bytes for "
                f"source message {message.id}"
            )
        if written != size:
            raise PolicyError(
                f"clone media download stopped at {written}/{size} bytes "
                f"for source message {message.id}"
            )
        os.replace(part, target)
        download_checkpoint(part).unlink(missing_ok=True)
        marker.touch()
        return target
    download_target = message
    if isinstance(getattr(message, "media", None), types.MessageMediaPhoto):
        reordered = _photo_with_largest_size_last(message.media)
        if reordered is not message.media:
            download_target = copy.copy(message)
            download_target.media = reordered
    downloaded = await tg.download_media(download_target, file=target)
    if downloaded is None:
        raise PolicyError(f"clone media download failed at source message {message.id}")
    path = Path(downloaded)
    if path.parent == target.parent:
        atomic.replace_text(marker, "" if path == target else path.name)
    return path
