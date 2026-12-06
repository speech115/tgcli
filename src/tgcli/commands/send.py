"""Send new messages and forward existing ones."""

import mimetypes
from pathlib import Path

from telethon.tl import functions, types

from tgcli import chatref, confirm, markup, safety, transfer
from tgcli.errors import NotFoundError, PolicyError


def _target_to_dict(entity) -> dict:
    return {"id": entity.id, "name": chatref.display_name(entity)}


async def _entity(tg, chat: str):
    try:
        return await chatref.resolve(tg, chat)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None


async def _input_peer(tg, chat: str, *, expected_peer_id: int | None = None):
    try:
        return await chatref.resolve_input(tg, chat, expected_peer_id=expected_peer_id)
    except ValueError:
        raise NotFoundError(f"dialog not found: {chat!r}") from None


def _boxes(stream, end: int):
    """Yield (type, payload offset, payload end) for ISO media boxes."""
    while stream.tell() + 8 <= end:
        start = stream.tell()
        header = stream.read(8)
        size, kind = int.from_bytes(header[:4], "big"), header[4:]
        if size == 1:
            size = int.from_bytes(stream.read(8), "big")
        elif size == 0:
            size = end - start
        if size < stream.tell() - start or start + size > end:
            return
        yield kind, stream.tell(), start + size
        stream.seek(start + size)


def _video_info(path: Path) -> tuple[float, int, int] | None:
    """Duration in seconds and the first visual track's size, read from the
    `mvhd` and `tkhd` boxes of an MP4/QuickTime file; None when absent."""
    duration, size = None, None
    with path.open("rb") as stream:
        file_end = stream.seek(0, 2)
        stream.seek(0)
        for kind, _start, end in _boxes(stream, file_end):
            if kind != b"moov":
                continue
            for child, child_start, child_end in _boxes(stream, end):
                header = stream.read(min(child_end - child_start, 120))
                if child == b"mvhd" and duration is None:
                    wide = header[:1] == b"\x01"
                    at = 20 if wide else 12
                    timescale = int.from_bytes(header[at : at + 4], "big")
                    length = header[at + 4 : at + (12 if wide else 8)]
                    if timescale:
                        duration = int.from_bytes(length, "big") / timescale
                elif child == b"trak" and size is None:
                    stream.seek(child_start)
                    for leaf, leaf_start, leaf_end in _boxes(stream, child_end):
                        if leaf != b"tkhd":
                            continue
                        tkhd = stream.read(min(leaf_end - leaf_start, 104))
                        at = 88 if tkhd[:1] == b"\x01" else 76
                        w = int.from_bytes(tkhd[at : at + 4], "big") >> 16
                        h = int.from_bytes(tkhd[at + 4 : at + 8], "big") >> 16
                        if int.from_bytes(tkhd[at - 36 : at - 32], "big") == 0:
                            w, h = h, w
                        if w and h:
                            size = (w, h)
                        break
            break
    if duration is None or size is None:
        return None
    return duration, *size


_STREAMABLE_VIDEO = frozenset({"video/mp4", "video/quicktime"})


def _uploaded_media(uploaded, file: str, source: Path):
    mime = mimetypes.guess_type(file)[0] or "application/octet-stream"
    if mime in ("image/jpeg", "image/png"):
        return types.InputMediaUploadedPhoto(file=uploaded)
    attributes: list = [types.DocumentAttributeFilename(Path(file).name)]
    video = mime.startswith("video/")
    if video:
        duration, w, h = _video_info(source) or (0, 1, 1)
        attributes.insert(
            0,
            types.DocumentAttributeVideo(
                duration=duration,
                w=w,
                h=h,
                supports_streaming=mime in _STREAMABLE_VIDEO or None,
            ),
        )
    return types.InputMediaUploadedDocument(
        file=uploaded,
        mime_type=mime,
        attributes=attributes,
        nosound_video=video or None,
    )


async def send_message(
    tg,
    chat: str,
    text: str | None = None,
    *,
    account: str,
    reply_to: int | None = None,
    file: str | None = None,
    caption: str | None = None,
    topic: int | None = None,
    silent: bool = False,
    fmt: str = "md",
) -> dict:
    path = None
    if file is not None:
        if text is not None:
            raise PolicyError("send --file takes --caption, not positional text")
        path = Path(file).expanduser()
        if not path.is_file():
            raise NotFoundError(f"file not found: {file}")
        path = path.resolve()
        body = caption or ""
    else:
        if caption is not None:
            raise PolicyError("send --caption requires --file")
        if text is None:
            raise PolicyError("send requires TEXT or --file")
        body = text

    message, entities = markup.render(body, fmt)
    entity = await _entity(tg, chat)
    peer = await _input_peer(tg, chat, expected_peer_id=chatref.marked_peer_id(entity))
    random_id = confirm.random_id()
    safety.append_audit(
        "send",
        account,
        {"chat": chat, "to": _target_to_dict(entity), "random_id": random_id},
    )
    reply_header = confirm.reply_header(reply_to, topic)
    silent_flag = silent or None
    if path is not None:
        uploaded = await transfer.upload_parts(
            tg,
            path,
            parallel=transfer.CLONE_TRANSFER_PARALLEL,
            file_name=path.name,
        )
        request = functions.messages.SendMediaRequest(
            peer=peer,
            media=_uploaded_media(uploaded, str(path), path),
            message=message,
            entities=entities,
            random_id=random_id,
            silent=silent_flag,
            reply_to=reply_header,
        )
    else:
        request = functions.messages.SendMessageRequest(
            peer=peer,
            message=message,
            entities=entities,
            random_id=random_id,
            silent=silent_flag,
            reply_to=reply_header,
        )
    sent = await confirm.send_confirmed(tg, request, random_id)
    safety.append_audit(
        "send-result",
        account,
        {
            "message_id": sent.get("message_id"),
            "already_sent": sent.get("already_sent"),
        },
    )
    result = {"to": _target_to_dict(entity), **sent}
    if path is not None:
        result["file_name"] = path.name
    return result


async def forward_message(
    tg,
    from_chat: str,
    message_id: int,
    chat: str,
    *,
    account: str,
    copy: bool = False,
    silent: bool = False,
) -> dict:
    source = await _entity(tg, from_chat)
    message = await tg.get_messages(source, ids=message_id)
    if message is None:
        raise NotFoundError(f"message not found: {message_id}")
    if getattr(source, "noforwards", False) or getattr(message, "noforwards", False):
        raise PolicyError(
            f"{from_chat!r} is protected: Telegram refuses to forward its messages"
        )
    destination = await _entity(tg, chat)
    source_peer = await _input_peer(
        tg, from_chat, expected_peer_id=chatref.marked_peer_id(source)
    )
    destination_peer = await _input_peer(
        tg, chat, expected_peer_id=chatref.marked_peer_id(destination)
    )
    random_id = confirm.random_id()
    safety.append_audit(
        "forward",
        account,
        {
            "from_chat": from_chat,
            "message_id": message_id,
            "chat": chat,
            "random_id": random_id,
        },
    )
    request = functions.messages.ForwardMessagesRequest(
        from_peer=source_peer,
        id=[message_id],
        to_peer=destination_peer,
        random_id=[random_id],
        silent=silent or None,
        drop_author=copy or None,
    )
    sent = await confirm.send_confirmed(tg, request, random_id)
    safety.append_audit(
        "forward-result",
        account,
        {
            "message_id": sent.get("message_id"),
            "already_sent": sent.get("already_sent"),
        },
    )
    return {
        "from": _target_to_dict(source),
        "to": _target_to_dict(destination),
        **sent,
    }
