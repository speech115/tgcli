"""What the owner reads in the dialog before a commit writes to Telegram.

Rendered from the preview tgcli stored, never from the commit's argv. Names
and texts come from Telegram users and agents: invisible and bidi characters
are made visible, and long text is cut where the dialog says so. A preview of
a kind not listed here still names its action, chat and text.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tgcli.mcp.untrusted import neutralize

MAX_CHARS = 600
MAX_LINES = 12
MAX_NAME = 80
MAX_PATH = 120

_SOURCE_KINDS = {
    "broadcast": "channel",
    "megagroup": "group",
    "forum": "forum",
    "basic": "group",
    "dialog": "private chat",
}


@dataclass(frozen=True)
class Prompt:
    title: str
    message: str
    button: str


def render(payload: dict, account: str) -> Prompt:
    describe = _KINDS.get(str(payload.get("kind")), _other)
    return describe(payload, account)


def _send(payload: dict, account: str) -> Prompt:
    lines = [
        f"To: {_peer(payload.get('to'), payload.get('chat'))}",
        f"Account: {account}",
    ]
    if payload.get("reply_to"):
        lines.append(f"In reply to message {payload['reply_to']}")
    if payload.get("topic"):
        lines.append(f"In forum topic {payload['topic']}")
    if payload.get("silent"):
        lines.append("Without a notification")
    file = payload.get("file")
    if file:
        lines.append(f"File: {_path(str(file))}{_size(payload.get('file_size'))}")
    return Prompt(
        title="Send this file?" if file else "Send this message?",
        message=_with_text(lines, payload.get("text")),
        button="Send",
    )


def _edit(payload: dict, account: str) -> Prompt:
    lines = [
        f"Chat: {_chat(payload)}",
        f"Account: {account}",
        "",
        "Before:",
        _excerpt(payload.get("old_text") or ""),
        "",
        "After:",
        _excerpt(payload.get("text") or ""),
    ]
    return Prompt("Edit your message?", "\n".join(lines), "Edit")


def _delete(payload: dict, account: str) -> Prompt:
    lines = [f"Chat: {_chat(payload)}", f"Account: {account}"]
    text = payload.get("text") or "(a message without text)"
    return Prompt(
        "Delete this message for everyone?", _with_text(lines, text), "Delete"
    )


def _forward(payload: dict, account: str) -> Prompt:
    lines = [
        f"From: {_peer(payload.get('from'), payload.get('from_chat'))}",
        f"To: {_peer(payload.get('to'), payload.get('chat'))}",
        f"Account: {account}",
    ]
    if payload.get("copy"):
        lines.append('Without the "Forwarded from" header')
    if payload.get("silent"):
        lines.append("Without a notification")
    if payload.get("media_kind"):
        lines.append(f"Attachment: {_name(str(payload['media_kind']))}")
    return Prompt(
        "Forward this message?", _with_text(lines, payload.get("text")), "Forward"
    )


def _clone_init(payload: dict, account: str) -> Prompt:
    title = _name(str(payload.get("source_title") or payload.get("source") or "?"))
    kind = _SOURCE_KINDS.get(str(payload.get("source_kind")))
    lines = [f"Source: {title}" + (f" ({kind})" if kind else ""), f"Account: {account}"]
    peers = payload.get("peers_to_create")
    if isinstance(peers, int) and peers > 0:
        noun = "chat" if peers == 1 else "chats"
        lines.append(f"Creates {peers} new Telegram {noun} on this account")
    count = payload.get("approximate_message_count")
    if isinstance(count, int):
        lines.append(f"About {count} messages to copy")
    if payload.get("replace"):
        lines.append("Replaces the existing copy")
    if payload.get("no_comments"):
        lines.append("Without comments")
    return Prompt("Create a copy of this chat?", "\n".join(lines), "Create")


def _other(payload: dict, account: str) -> Prompt:
    target = payload.get("chat") or payload.get("source")
    lines = [
        f"Action: {_name(str(payload.get('kind') or 'unknown'))}",
        f"Chat: {_peer(payload.get('to'), target)}",
        f"Account: {account}",
    ]
    return Prompt(
        "Allow this Telegram write?", _with_text(lines, payload.get("text")), "Allow"
    )


_KINDS: dict[str, Callable[[dict, str], Prompt]] = {
    "send": _send,
    "edit": _edit,
    "delete": _delete,
    "forward": _forward,
    "clone-init": _clone_init,
}


def _with_text(lines: list[str], text: object) -> str:
    if not text:
        return "\n".join(lines)
    return "\n".join([*lines, "", _excerpt(str(text))])


def _peer(peer: object, ref: object) -> str:
    if isinstance(peer, dict) and peer.get("name"):
        return _name(str(peer["name"]))
    return _name(str(ref)) if ref else "?"


def _chat(payload: dict) -> str:
    return _name(str(payload.get("chat_name") or payload.get("chat") or "?"))


def _name(text: str) -> str:
    shown = " ".join(neutralize(text).split())
    return shown if len(shown) <= MAX_NAME else shown[: MAX_NAME - 1] + "…"


def _path(path: str) -> str:
    home = str(Path.home())
    if path.startswith(home + "/"):
        path = "~" + path.removeprefix(home)
    shown = " ".join(neutralize(path).split())
    return shown if len(shown) <= MAX_PATH else "…" + shown[1 - MAX_PATH :]


def _excerpt(text: str) -> str:
    full = neutralize(text).replace("\r\n", "\n").replace("\r", "\n")
    shown = "\n".join(full.split("\n")[:MAX_LINES])[:MAX_CHARS]
    hidden = len(full) - len(shown)
    if not hidden:
        return shown
    return f"{shown}…\n({hidden} more characters not shown)"


def _size(size: object) -> str:
    if not isinstance(size, int) or isinstance(size, bool):
        return ""
    if size < 1024:
        return f" ({size} bytes)"
    value, unit = size / 1024, "KB"
    for bigger in ("MB", "GB"):
        if value < 1024:
            break
        value, unit = value / 1024, bigger
    return f" ({value:.1f} {unit})"
