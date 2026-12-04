"""What the owner reads before a commit writes to Telegram.

`tg hook claude-code` puts it in Claude Code's permission prompt, which shows
the reason as one paragraph: so the card is one line, in the owner's Russian,
and names the account only when it is not the default one. Rendered
from the preview tgcli stored, never from the commit's argv. Names and texts
come from Telegram users and agents: invisible and bidi characters are made
visible, and long text is cut where the prompt says so. A preview of a kind
not listed here still names its action, chat and text.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tgcli.mcp.untrusted import neutralize

MAX_CHARS = 300
MAX_NAME = 80
MAX_PATH = 120

SAVED = "Избранное"
_SAVED_NAMES = {"me", "self", "saved messages", "избранное"}
_SOURCE_KINDS = {
    "broadcast": "канал",
    "megagroup": "группа",
    "forum": "форум",
    "basic": "группа",
    "dialog": "личный чат",
}


@dataclass(frozen=True)
class Prompt:
    title: str
    message: str

    def line(self) -> str:
        return f"{self.title} {self.message}"


def render(payload: dict, account: str, default_account: str | None = None) -> Prompt:
    describe = _KINDS.get(str(payload.get("kind")), _other)
    prompt = describe(payload)
    if account and account != default_account:
        return Prompt(prompt.title, f"{prompt.message} · аккаунт {_name(account)}")
    return prompt


def _send(payload: dict) -> Prompt:
    parts = [f"Кому: {_peer(payload.get('to'), payload.get('chat'))}"]
    if payload.get("reply_to"):
        parts.append(f"ответ на сообщение {payload['reply_to']}")
    if payload.get("topic"):
        parts.append(f"тема форума {payload['topic']}")
    if payload.get("silent"):
        parts.append("без звука")
    file = payload.get("file")
    if file:
        parts.append(f"файл {_path(str(file))}{_size(payload.get('file_size'))}")
    title = "Отправить файл в Telegram?" if file else "Отправить в Telegram?"
    return Prompt(title, _with_text(parts, payload.get("text")))


def _edit(payload: dict) -> Prompt:
    old = _quote(payload.get("old_text") or "")
    new = _quote(payload.get("text") or "")
    return Prompt(
        "Изменить сообщение в Telegram?",
        f"Чат: {_chat(payload)} · было {old} → станет {new}",
    )


def _delete(payload: dict) -> Prompt:
    text = payload.get("text")
    parts = [f"Чат: {_chat(payload)}"]
    if not text:
        parts.append("сообщение без текста")
    return Prompt("Удалить сообщение у всех в Telegram?", _with_text(parts, text))


def _forward(payload: dict) -> Prompt:
    parts = [
        f"Откуда: {_peer(payload.get('from'), payload.get('from_chat'))}",
        f"куда: {_peer(payload.get('to'), payload.get('chat'))}",
    ]
    if payload.get("copy"):
        parts.append("без подписи «Переслано от»")
    if payload.get("silent"):
        parts.append("без звука")
    if payload.get("media_kind"):
        parts.append(f"вложение: {_name(str(payload['media_kind']))}")
    return Prompt(
        "Переслать сообщение в Telegram?", _with_text(parts, payload.get("text"))
    )


def _clone_init(payload: dict) -> Prompt:
    title = _name(str(payload.get("source_title") or payload.get("source") or "?"))
    kind = _SOURCE_KINDS.get(str(payload.get("source_kind")))
    parts = [f"Источник: {title}" + (f" ({kind})" if kind else "")]
    peers = payload.get("peers_to_create")
    if isinstance(peers, int) and peers > 0:
        parts.append(f"новых чатов в Telegram: {peers}")
    count = payload.get("approximate_message_count")
    if isinstance(count, int):
        parts.append(f"примерно {count} сообщений")
    if payload.get("replace"):
        parts.append("заменит прежнюю копию")
    if payload.get("no_comments"):
        parts.append("без комментариев")
    return Prompt("Создать копию чата в Telegram?", " · ".join(parts))


def _other(payload: dict) -> Prompt:
    target = payload.get("chat") or payload.get("source")
    parts = [
        f"Действие: {_name(str(payload.get('kind') or 'неизвестно'))}",
        f"чат: {_peer(payload.get('to'), target)}",
    ]
    return Prompt(
        "Разрешить запись в Telegram?", _with_text(parts, payload.get("text"))
    )


_KINDS: dict[str, Callable[[dict], Prompt]] = {
    "send": _send,
    "edit": _edit,
    "delete": _delete,
    "forward": _forward,
    "clone-init": _clone_init,
}


def _with_text(parts: list[str], text: object) -> str:
    if text:
        parts = [*parts, _quote(str(text))]
    return " · ".join(parts)


def _peer(peer: object, ref: object) -> str:
    if isinstance(peer, dict) and peer.get("name"):
        return _name(str(peer["name"]))
    return _name(str(ref)) if ref else "?"


def _chat(payload: dict) -> str:
    return _name(str(payload.get("chat_name") or payload.get("chat") or "?"))


def _name(text: str) -> str:
    shown = " ".join(neutralize(text).split())
    if shown.casefold() in _SAVED_NAMES:
        return SAVED
    return shown if len(shown) <= MAX_NAME else shown[: MAX_NAME - 1] + "…"


def _path(path: str) -> str:
    home = str(Path.home())
    if path.startswith(home + "/"):
        path = "~" + path.removeprefix(home)
    shown = " ".join(neutralize(path).split())
    return shown if len(shown) <= MAX_PATH else "…" + shown[1 - MAX_PATH :]


def _quote(text: str) -> str:
    """The text on one line: line breaks become ↵, and past MAX_CHARS it is cut
    with a count of what is hidden."""
    lines = neutralize(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    full = " ↵ ".join(" ".join(line.split()) for line in lines).strip(" ↵")
    if len(full) <= MAX_CHARS:
        return f"«{full}»"
    return f"«{full[:MAX_CHARS]}…» (ещё {len(full) - MAX_CHARS} символов)"


def _size(size: object) -> str:
    if not isinstance(size, int) or isinstance(size, bool):
        return ""
    if size < 1024:
        return f" ({size} байт)"
    value, unit = size / 1024, "КБ"
    for bigger in ("МБ", "ГБ"):
        if value < 1024:
            break
        value, unit = value / 1024, bigger
    return f" ({value:.1f} {unit})"
