"""Shared resumable download and parallel part upload."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import os
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Generator,
    Iterable,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from telethon import TelegramClient, errors as telethon_errors, helpers, utils
from telethon.network import MTProtoSender
from telethon.tl import functions, types
from telethon.tl.alltlobjects import LAYER

from tgcli import pace, tg_errors
from tgcli.errors import ConfigError
from tgcli.state_paths import ensure_parent_dir, restrict_file

CHUNK_SIZE = 512 * 1024
CLONE_TRANSFER_PARALLEL = 4
PROGRESS_EVERY_CHUNKS = 16
MAX_FILE_REF_REFRESHES = 2
MULTI_CONN_THRESHOLD = 10 * 1024 * 1024
MULTI_CONN_MAX_SENDERS = 4


def _photo_size_rank(size: object) -> tuple[int, int]:
    """Rank downloadable photo sizes by pixel area first, then byte count."""
    if isinstance(
        size,
        (types.PhotoCachedSize, types.PhotoStrippedSize, types.PhotoPathSize),
    ):
        return (-1, -1)
    byte_count = utils._photo_size_byte_count(size) or 0
    if byte_count <= 0:
        return (-1, -1)
    width = getattr(size, "w", 0) or 0
    height = getattr(size, "h", 0) or 0
    return (int(width) * int(height), int(byte_count))


def best_photo_size(photo: object) -> Any | None:
    """Return the highest-resolution downloadable size from a ``types.Photo``."""
    sizes = getattr(photo, "sizes", None)
    if not sizes:
        return None
    best = max(sizes, key=_photo_size_rank)
    if _photo_size_rank(best)[1] <= 0:
        return None
    return best


def photo_best_byte_size(photo: object) -> int | None:
    """Byte count of the photo size chosen by ``best_photo_size``."""
    best = best_photo_size(photo)
    if best is None:
        return None
    count = utils._photo_size_byte_count(best)
    return int(count) if isinstance(count, int) and count > 0 else None


def _photo_with_largest_size_last(media):
    """Return media whose Photo.sizes ends with the highest-resolution size.

    Telethon's ``utils._get_file_info`` (used by ``iter_download``) takes
    ``sizes[-1]`` as-is, whereas ``File.size`` picks by byte count (which can
    prefer a lower-resolution baseline JPEG over a higher-resolution
    progressive JPEG). Reorder a shallow Photo copy so ``iter_download``,
    ``media_byte_size``, and ``media._message_size`` all agree on the highest
    resolution without dropping ``dc_id``. Documents are returned as-is.
    """
    photo = None
    if isinstance(media, types.MessageMediaPhoto):
        photo = media.photo
    elif isinstance(media, types.Photo):
        photo = media
    if not isinstance(photo, types.Photo) or len(photo.sizes) <= 1:
        return media
    largest = best_photo_size(photo)
    if largest is None or photo.sizes[-1] is largest:
        return media
    reordered = [size for size in photo.sizes if size is not largest]
    reordered.append(largest)
    new_photo = types.Photo(
        id=photo.id,
        access_hash=photo.access_hash,
        file_reference=photo.file_reference,
        date=photo.date,
        sizes=reordered,
        dc_id=photo.dc_id,
        has_stickers=photo.has_stickers or None,
        video_sizes=list(photo.video_sizes) if photo.video_sizes else None,
    )
    if isinstance(media, types.MessageMediaPhoto):
        return types.MessageMediaPhoto(
            spoiler=media.spoiler or None,
            live_photo=getattr(media, "live_photo", None) or None,
            photo=new_photo,
            ttl_seconds=media.ttl_seconds,
            video=getattr(media, "video", None),
        )
    return new_photo


async def _run_workers(coros: Iterable[Coroutine[Any, Any, None]]) -> None:
    try:
        async with asyncio.TaskGroup() as group:
            for coro in coros:
                group.create_task(coro)
    except ExceptionGroup as eg:
        raise eg.exceptions[0] from eg


CHECKPOINT_EVERY_CHUNKS = 32


def _record(handle, checkpoint: Callable[[int], None], current: int) -> None:
    """Make ``current`` durable in the part file, then record it.

    The fsync comes *before* the checkpoint and is not optional: the sidecar
    is written through ``atomic.replace_text``, which fsyncs itself, so a
    flushed-but-unsynced tail would let a power loss leave a record claiming
    bytes the file does not have — and the next run would resume onto a hole
    (review finding).
    """
    handle.flush()
    os.fsync(handle.fileno())
    checkpoint(current)


class DownloadBusyError(ConfigError):
    """Another tg process is downloading this same source right now."""


@contextmanager
def checkpoint_lock(state_path: Path, label: str) -> Generator[None]:
    """Hold the `.lock` beside a download checkpoint for the whole transfer.

    `download_resumable` appends to the shared `.part` file, so two runs
    resuming one source would interleave their chunks, record an offset past
    the media size, and wedge every later run at that offset. Never waits:
    the other run may be a long transfer. Verifies `(st_dev, st_ino)` after
    locking so unlinking the lock file upon completion cannot let two callers
    lock different inodes for the same checkpoint.
    """
    ensure_parent_dir(state_path)
    lock = state_path.with_suffix(".lock")
    while True:
        handle = os.fdopen(os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600), "w")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise DownloadBusyError(
                f"media download of {label} is already running in another "
                "tg process; retry when it finishes"
            ) from None
        try:
            fd_stat = os.fstat(handle.fileno())
            path_stat = os.stat(lock)
            same = (fd_stat.st_dev, fd_stat.st_ino) == (
                path_stat.st_dev,
                path_stat.st_ino,
            )
        except FileNotFoundError:
            same = False
        if same:
            break
        handle.close()
    try:
        yield
    finally:
        handle.close()


def keep_proven_bytes(part: Path, offset: object) -> int | None:
    """Truncate ``part`` to the checkpointed ``offset`` and return it.

    None when the checkpoint cannot describe ``part``: no partial file, or an
    offset that is not a byte count within it. Bytes past a valid offset were
    written after the last checkpoint and are not proven, so they are cut.
    """
    on_disk = part.stat().st_size if part.is_file() else None
    if on_disk is None or type(offset) is not int or not 0 <= offset <= on_disk:
        return None
    if offset < on_disk:
        with part.open("r+b") as handle:
            handle.truncate(offset)
    return offset


async def download_resumable(
    tg,
    media,
    part: Path,
    *,
    offset: int,
    size: int | None,
    checkpoint: Callable[[int], None],
    progress: Callable[[int, int | None], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    refresh_media: Callable[[], Awaitable[Any]] | None = None,
) -> int:
    """Append ``media`` into ``part`` from ``offset``; return the bytes on disk.

    Serial and resumable, the opposite trade from :func:`download_striped`:
    one request at a time, but every checkpointed byte survives the run. A
    parallel transfer writes its stripes at scattered offsets, so no byte
    count describes what it already has — which is why a transfer that must
    make progress *across* runs cannot be striped.

    ``checkpoint`` is called with the absolute byte count every
    ``CHECKPOINT_EVERY_CHUNKS`` chunks and once more on the way out, whether
    the transfer finished or raised. The caller owns what that record looks
    like and what makes it valid to resume from; this owns only the loop.
    ``should_stop``, checked after every chunk, ends the loop early; the
    bytes so far are checkpointed like any other exit. When Telegram answers
    ``FileReferenceExpiredError`` and ``refresh_media`` is provided, the media
    handle is refreshed up to ``MAX_FILE_REF_REFRESHES`` times and the loop
    resumes from ``current``.
    """
    media = _photo_with_largest_size_last(media)
    ensure_parent_dir(part)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if offset else os.O_TRUNC)
    descriptor = os.open(part, flags, 0o600)
    restrict_file(part)
    with os.fdopen(descriptor, "ab" if offset else "wb") as handle:
        current = offset
        chunks_since_checkpoint = 0
        chunks_since_progress = 0
        refreshes = 0
        try:
            while True:
                try:
                    async for chunk in tg.iter_download(
                        media, offset=current, request_size=CHUNK_SIZE
                    ):
                        handle.write(bytes(chunk))
                        current = handle.tell()
                        chunks_since_checkpoint += 1
                        chunks_since_progress += 1
                        if chunks_since_checkpoint >= CHECKPOINT_EVERY_CHUNKS:
                            _record(handle, checkpoint, current)
                            chunks_since_checkpoint = 0
                        if progress is not None and chunks_since_progress >= (
                            PROGRESS_EVERY_CHUNKS
                        ):
                            progress(current, size)
                            chunks_since_progress = 0
                        if should_stop is not None and should_stop():
                            break
                    break
                except telethon_errors.FileReferenceExpiredError:
                    if refresh_media is None or refreshes >= MAX_FILE_REF_REFRESHES:
                        raise
                    refreshes += 1
                    media = _photo_with_largest_size_last(await refresh_media())
        except BaseException:
            with contextlib.suppress(Exception):
                _record(handle, checkpoint, current)
            raise
        _record(handle, checkpoint, current)
        if progress is not None and chunks_since_progress:
            progress(current, size)
    return current


class _StopRequested(Exception):
    """A worker saw ``should_stop``; the windowed download ends cleanly."""


class _FallbackSingleSender(Exception):
    """Multi-connection transfer needs Telethon's single-sender fallback."""


def _supports_multi_conn(tg: Any) -> bool:
    return isinstance(tg, TelegramClient)


def _file_location(media: Any) -> tuple[int | None, Any]:
    try:
        info = utils._get_file_info(media)
    except Exception:
        return None, None
    dc_id = getattr(info, "dc_id", None)
    location = getattr(info, "location", None)
    if not isinstance(dc_id, int) or location is None:
        return None, None
    return dc_id, location


async def _open_dc_sender(tg: Any, dc_id: int) -> Any:
    """Open an independent TCP MTProtoSender bound to ``dc_id``."""
    if dc_id != getattr(tg.session, "dc_id", None):
        return await tg._create_exported_sender(dc_id)
    dc = await tg._get_dc(dc_id)
    sender = MTProtoSender(tg.session.auth_key, loggers=tg._log)
    await sender.connect(
        tg._connection(
            dc.ip_address,
            dc.port,
            dc.id,
            loggers=tg._log,
            proxy=tg._proxy,
            local_addr=tg._local_addr,
        )
    )
    try:
        init_req = tg._init_request
        await sender.send(
            functions.InvokeWithLayerRequest(
                LAYER,
                functions.InitConnectionRequest(
                    api_id=init_req.api_id,
                    device_model=init_req.device_model,
                    system_version=init_req.system_version,
                    app_version=init_req.app_version,
                    system_lang_code=init_req.system_lang_code,
                    lang_pack=init_req.lang_pack,
                    lang_code=init_req.lang_code,
                    query=functions.help.GetConfigRequest(),
                ),
            )
        )
    except BaseException:
        with contextlib.suppress(Exception):
            await sender.disconnect()
        raise
    return sender


async def _close_senders(senders: list[Any]) -> None:
    if not senders:
        return
    await asyncio.gather(
        *(sender.disconnect() for sender in senders),
        return_exceptions=True,
    )


async def _open_sender_pool(tg: Any, dc_id: int, count: int) -> list[Any]:
    results = await asyncio.gather(
        *(_open_dc_sender(tg, dc_id) for _ in range(count)),
        return_exceptions=True,
    )
    opened: list[Any] = []
    abort_exc: BaseException | None = None
    failed = False
    for item in results:
        if isinstance(item, BaseException):
            failed = True
            if isinstance(item, tg_errors.RUN_ABORTING_ERRORS) and abort_exc is None:
                abort_exc = item
        else:
            opened.append(item)
    if abort_exc is not None:
        await _close_senders(opened)
        raise abort_exc
    if failed or len(opened) < 2:
        await _close_senders(opened)
        return []
    return opened


class _TransferPool:
    """Reusable per-DC MTProtoSender pool scoped to one multi-file transfer run."""

    def __init__(self, tg: Any) -> None:
        self._tg = tg
        self._idle: dict[int, list[Any]] = {}

    async def acquire(self, dc_id: int, count: int) -> list[Any]:
        bucket = self._idle.setdefault(dc_id, [])
        taken: list[Any] = []
        while bucket and len(taken) < count:
            taken.append(bucket.pop())
        missing = count - len(taken)
        if missing <= 0:
            return taken
        results = await asyncio.gather(
            *(_open_dc_sender(self._tg, dc_id) for _ in range(missing)),
            return_exceptions=True,
        )
        opened: list[Any] = []
        abort_exc: BaseException | None = None
        failed = False
        for item in results:
            if isinstance(item, BaseException):
                failed = True
                if (
                    isinstance(item, tg_errors.RUN_ABORTING_ERRORS)
                    and abort_exc is None
                ):
                    abort_exc = item
            else:
                opened.append(item)
        if abort_exc is not None:
            bucket.extend(taken)
            await _close_senders(opened)
            raise abort_exc
        if failed or len(taken) + len(opened) < 2:
            bucket.extend(taken)
            await _close_senders(opened)
            return []
        return [*taken, *opened]

    async def release(
        self, dc_id: int, senders: list[Any], *, healthy: bool = True
    ) -> None:
        if not senders:
            return
        if healthy:
            self._idle.setdefault(dc_id, []).extend(senders)
        else:
            await _close_senders(senders)

    async def close(self) -> None:
        all_senders = [s for bucket in self._idle.values() for s in bucket]
        self._idle.clear()
        await _close_senders(all_senders)


_ACTIVE_POOL: ContextVar[_TransferPool | None] = ContextVar(
    "tgcli_transfer_pool", default=None
)


@asynccontextmanager
async def transfer_pool(tg: Any) -> AsyncGenerator[_TransferPool]:
    """Keep multi-connection DC senders open across files in a sync run."""
    existing = _ACTIVE_POOL.get()
    if existing is not None and existing._tg is tg:
        yield existing
        return
    pool = _TransferPool(tg)
    token = _ACTIVE_POOL.set(pool)
    try:
        yield pool
    finally:
        _ACTIVE_POOL.reset(token)
        await pool.close()


async def _borrow_senders(
    tg: Any, dc_id: int, count: int
) -> tuple[list[Any], _TransferPool | None]:
    pool = _ACTIVE_POOL.get()
    if pool is not None and pool._tg is tg:
        return await pool.acquire(dc_id, count), pool
    return await _open_sender_pool(tg, dc_id, count), None


async def _return_senders(
    pool: _TransferPool | None,
    dc_id: int,
    senders: list[Any],
    *,
    healthy: bool = True,
) -> None:
    if not senders:
        return
    if pool is not None:
        await pool.release(dc_id, senders, healthy=healthy)
    else:
        await _close_senders(senders)


async def download_resumable_windowed(
    tg,
    media,
    part: Path,
    *,
    offset: int,
    size: int,
    parallel: int,
    checkpoint: Callable[[int], None],
    progress: Callable[[int, int | None], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    refresh_media: Callable[[], Awaitable[Any]] | None = None,
) -> int:
    """:func:`download_resumable` with ``parallel`` chunk requests in flight.

    For large files (at least ``MULTI_CONN_THRESHOLD``) on a real
    ``TelegramClient``, workers open up to ``MULTI_CONN_MAX_SENDERS`` separate
    TCP connections to the file's DC so chunks stream over parallel sockets.
    Smaller files, fake test clients, CDN redirects, and DC migrations fall
    back to Telethon's ``iter_download`` transparently. Only the contiguous
    prefix of finished chunks is ever checkpointed, so the resume contract is
    the serial one. A flood or any other error on one worker cancels the
    others, records the prefix and re-raises, so every stream pauses together.
    """
    if offset % CHUNK_SIZE:
        return await download_resumable(
            tg,
            media,
            part,
            offset=offset,
            size=size,
            checkpoint=checkpoint,
            progress=progress,
            should_stop=should_stop,
            refresh_media=refresh_media,
        )
    media = _photo_with_largest_size_last(media)
    media = _photo_with_largest_size_last(media)
    ensure_parent_dir(part)
    descriptor = os.open(part, os.O_WRONLY | os.O_CREAT, 0o600)
    restrict_file(part)
    os.ftruncate(descriptor, offset)
    remaining_chunks = max(1, (size - offset + CHUNK_SIZE - 1) // CHUNK_SIZE)
    workers = max(1, min(parallel, remaining_chunks))
    finished: dict[int, int] = {}
    prefix = offset
    chunks_since_checkpoint = 0
    chunks_since_progress = 0

    def record() -> None:
        os.fsync(descriptor)
        checkpoint(prefix)

    def write_chunk(position: int, data: bytes) -> None:
        nonlocal prefix, chunks_since_checkpoint, chunks_since_progress
        os.pwrite(descriptor, data, position)
        finished[position] = len(data)
        while prefix in finished:
            prefix += finished.pop(prefix)
        chunks_since_checkpoint += 1
        chunks_since_progress += 1
        if chunks_since_checkpoint >= CHECKPOINT_EVERY_CHUNKS:
            record()
            chunks_since_checkpoint = 0
        if progress is not None and chunks_since_progress >= PROGRESS_EVERY_CHUNKS:
            progress(prefix, size)
            chunks_since_progress = 0
        if should_stop is not None and should_stop():
            raise _StopRequested

    async def iter_worker(
        index: int, start_offset: int, worker_count: int, cur_media: Any
    ) -> None:
        stride = worker_count * CHUNK_SIZE
        position = start_offset + index * CHUNK_SIZE
        if position >= size:
            return
        async for chunk in tg.iter_download(
            cur_media, offset=position, stride=stride, request_size=CHUNK_SIZE
        ):
            data = bytes(chunk)
            if not data:
                return
            write_chunk(position, data)
            position += stride
            if position >= size or len(data) < CHUNK_SIZE:
                return

    async def pool_worker(
        index: int,
        start_offset: int,
        worker_count: int,
        location: Any,
        sender: Any,
    ) -> None:
        stride = worker_count * CHUNK_SIZE
        position = start_offset + index * CHUNK_SIZE
        while position < size:
            try:
                result = await sender.send(
                    functions.upload.GetFileRequest(
                        location=location, offset=position, limit=CHUNK_SIZE
                    )
                )
            except telethon_errors.FileMigrateError as exc:
                raise _FallbackSingleSender from exc
            if isinstance(result, types.upload.FileCdnRedirect):
                raise _FallbackSingleSender
            data = bytes(getattr(result, "bytes", b""))
            if not data:
                return
            write_chunk(position, data)
            position += stride
            if len(data) < CHUNK_SIZE:
                return

    step_down_wait: int | None = None
    unaligned_resume = False
    use_pool = _supports_multi_conn(tg) and size >= MULTI_CONN_THRESHOLD and workers > 1
    start_offset = offset
    refreshes = 0
    try:
        while True:
            remaining = max(1, (size - start_offset + CHUNK_SIZE - 1) // CHUNK_SIZE)
            active_workers = max(1, min(workers, remaining))
            senders: list[Any] = []
            borrowed_pool: _TransferPool | None = None
            borrowed_dc: int | None = None
            senders_healthy = True
            location: Any = None
            if use_pool and active_workers > 1:
                dc_id, location = _file_location(media)
                if dc_id is not None and location is not None:
                    pool_count = min(active_workers, MULTI_CONN_MAX_SENDERS)
                    senders, borrowed_pool = await _borrow_senders(
                        tg, dc_id, pool_count
                    )
                    borrowed_dc = dc_id
                    if not senders:
                        use_pool = False
                else:
                    use_pool = False
            try:
                if senders:
                    pool_workers = len(senders)
                    await _run_workers(
                        pool_worker(
                            index,
                            start_offset,
                            pool_workers,
                            location,
                            senders[index],
                        )
                        for index in range(pool_workers)
                    )
                else:
                    await _run_workers(
                        iter_worker(index, start_offset, active_workers, media)
                        for index in range(active_workers)
                    )
                break
            except _StopRequested:
                break
            except _FallbackSingleSender:
                senders_healthy = False
                use_pool = False
                finished.clear()
                start_offset = prefix
                if start_offset >= size:
                    break
                if start_offset % CHUNK_SIZE:
                    unaligned_resume = True
                    break
            except telethon_errors.FileReferenceExpiredError:
                if refresh_media is None or refreshes >= MAX_FILE_REF_REFRESHES:
                    raise
                refreshes += 1
                media = _photo_with_largest_size_last(await refresh_media())
                finished.clear()
                start_offset = prefix
                if start_offset >= size:
                    break
                if start_offset % CHUNK_SIZE:
                    unaligned_resume = True
                    break
            except tg_errors.FLOOD_ERRORS as flood:
                wait = max(int(flood.seconds), 1)
                pace.record_flood(wait)
                left = pace.remaining()
                if (
                    active_workers > 1
                    and tg_errors.is_premium_flood(flood)
                    and wait <= pace.FLOOD_SLEEP_THRESHOLD
                    and (left is None or wait <= left)
                ):
                    step_down_wait = wait
                    break
                raise
            except BaseException:
                senders_healthy = False
                raise
            finally:
                if borrowed_dc is not None:
                    await _return_senders(
                        borrowed_pool, borrowed_dc, senders, healthy=senders_healthy
                    )
    except BaseException:
        with contextlib.suppress(Exception):
            record()
        raise
    finally:
        with contextlib.suppress(Exception):
            os.ftruncate(descriptor, prefix)
        os.close(descriptor)
    with open(part, "rb+") as handle:
        _record(handle, checkpoint, prefix)
    if unaligned_resume and prefix < size:
        return await download_resumable(
            tg,
            media,
            part,
            offset=prefix,
            size=size,
            checkpoint=checkpoint,
            progress=progress,
            should_stop=should_stop,
            refresh_media=refresh_media,
        )
    if step_down_wait is not None:
        if prefix >= size:
            if progress is not None and chunks_since_progress:
                progress(prefix, size)
            return prefix
        await asyncio.sleep(step_down_wait)
        return await download_resumable(
            tg,
            media,
            part,
            offset=prefix,
            size=size,
            checkpoint=checkpoint,
            progress=progress,
            should_stop=should_stop,
            refresh_media=refresh_media,
        )
    if progress is not None and chunks_since_progress:
        progress(prefix, size)
    return prefix


async def upload_parts(
    tg,
    path: Path | str,
    *,
    parallel: int = CLONE_TRANSFER_PARALLEL,
    file_name: str | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> types.TypeInputFile:
    """Upload ``path`` with up to ``parallel`` concurrent Save*FilePart RPCs.

    Small single-part files still go through this path (one request). FloodWait
    or any other failure cancels sibling workers.
    """
    if parallel < 1:
        raise ValueError("parallel must be positive")
    path = Path(path)
    file_size = path.stat().st_size
    part_size = int(utils.get_appropriated_part_size(file_size) * 1024)
    file_id = helpers.generate_random_long()
    name = file_name or path.name or str(file_id)
    is_big = file_size > 10 * 1024 * 1024
    part_count = max(1, (file_size + part_size - 1) // part_size)
    hash_md5 = hashlib.md5()
    if not is_big:
        hash_md5.update(path.read_bytes())

    completed_parts: set[int] = set()
    uploaded = 0
    parts_since_progress = 0

    async def worker(index: int, step: int, sender: Any = None) -> None:
        nonlocal uploaded, parts_since_progress
        with path.open("rb") as handle:
            for part_index in range(index, part_count, step):
                if part_index in completed_parts:
                    continue
                handle.seek(part_index * part_size)
                part = handle.read(part_size)
                if is_big:
                    request: object = functions.upload.SaveBigFilePartRequest(
                        file_id, part_index, part_count, part
                    )
                else:
                    request = functions.upload.SaveFilePartRequest(
                        file_id, part_index, part
                    )
                result = (
                    await sender.send(request)
                    if sender is not None
                    else await tg(request)
                )
                if not result:
                    raise RuntimeError(f"Failed to upload file part {part_index}")
                completed_parts.add(part_index)
                uploaded += len(part)
                parts_since_progress += 1
                if (
                    progress is not None
                    and parts_since_progress >= PROGRESS_EVERY_CHUNKS
                ):
                    progress(uploaded, file_size)
                    parts_since_progress = 0

    worker_count = min(parallel, part_count)
    upload_dc = getattr(getattr(tg, "session", None), "dc_id", None)
    use_pool = (
        _supports_multi_conn(tg)
        and file_size >= MULTI_CONN_THRESHOLD
        and worker_count > 1
        and isinstance(upload_dc, int)
    )
    senders: list[Any] = []
    borrowed_pool: _TransferPool | None = None
    senders_healthy = True
    if use_pool and isinstance(upload_dc, int):
        pool_count = min(worker_count, MULTI_CONN_MAX_SENDERS)
        senders, borrowed_pool = await _borrow_senders(tg, upload_dc, pool_count)
    try:
        if senders:
            pool_workers = len(senders)
            await _run_workers(
                worker(index, pool_workers, senders[index])
                for index in range(pool_workers)
            )
        else:
            await _run_workers(
                worker(index, worker_count) for index in range(worker_count)
            )
    except tg_errors.FLOOD_ERRORS as flood:
        wait = max(int(flood.seconds), 1)
        pace.record_flood(wait)
        left = pace.remaining()
        if (
            worker_count > 1
            and tg_errors.is_premium_flood(flood)
            and wait <= pace.FLOOD_SLEEP_THRESHOLD
            and (left is None or wait <= left)
        ):
            await asyncio.sleep(wait)
            await worker(0, 1)
        else:
            raise
    except BaseException:
        senders_healthy = False
        raise
    finally:
        if senders and isinstance(upload_dc, int):
            await _return_senders(
                borrowed_pool, upload_dc, senders, healthy=senders_healthy
            )
    if progress is not None and parts_since_progress:
        progress(uploaded, file_size)

    if is_big:
        return types.InputFileBig(file_id, part_count, name)
    return types.InputFile(
        id=file_id,
        parts=part_count,
        name=name,
        md5_checksum=hash_md5.hexdigest(),
    )


def media_identity(media) -> int | None:
    """Telegram's own id for a media object, or None when it has none.

    Byte length does not identify media: a source can replace the file behind
    a message, and resuming a partial download onto the replacement splices
    two files into one that passes every length check and is neither
    (#169 for clone, #180 for `media download`). The document/photo id
    changes whenever the file does, so it is the identity a resume must hold.

    Accepts every shape the two callers hold: a ``MessageMedia*`` wrapper, or
    a bare ``Document`` picked out of a story's alternative encodings.

    The final fallback reads ``media.id`` off the wrapper itself, which is
    right for a bare document and wrong for any wrapper carrying an unrelated
    top-level id — ``MessageMediaStory.id`` is the *story* id, not a file's.
    That is harmless only because Telethon cannot resolve such media to a
    download location at all: ``iter_download`` raises before a byte is
    written, so no partial file exists to mis-identify. A future media type
    that is both downloadable and carries its own id would break that, and
    the fallback would need to name the types it accepts (review finding).
    """
    for candidate in (
        getattr(media, "document", None),
        getattr(media, "photo", None),
        media,
    ):
        value = getattr(candidate, "id", None)
        if type(value) is int:
            return value
    return None


def media_byte_size(message) -> int | None:
    """Best-effort media size matching the PhotoSize chosen for download."""
    media = getattr(message, "media", None)
    photo = getattr(media, "photo", None)
    if isinstance(photo, types.Photo):
        best = photo_best_byte_size(photo)
        if best is not None:
            return best
    file = getattr(message, "file", None)
    size = getattr(file, "size", None)
    if isinstance(size, int) and size > 0:
        return size
    document = getattr(media, "document", None)
    size = getattr(document, "size", None)
    if isinstance(size, int) and size > 0:
        return size
    return None
