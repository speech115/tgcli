"""Render truthful text snapshots for polls and stories."""

from __future__ import annotations

from typing import Any

from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import safety
from tgcli.output import note
from tgcli.tg_errors import unless_refused

BREAKDOWN_UNAVAILABLE = "распределение по вариантам недоступно"


def _vote_word(value: int) -> str:
    if value % 10 == 1 and value % 100 != 11:
        return "голос"
    if value % 10 in (2, 3, 4) and value % 100 not in (12, 13, 14):
        return "голоса"
    return "голосов"


def _bar(percent: int, width: int = 10) -> str:
    eighths = round(percent * width * 8 / 100)
    full, remainder = divmod(eighths, 8)
    partial = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")[remainder]
    empty = width - full - bool(remainder)
    return "█" * full + partial + "░" * empty


def _breakdown_available(results) -> bool:
    return bool(getattr(results, "results", None))


def _answer_option(answer: object) -> bytes | None:
    option = getattr(answer, "option", None)
    return bytes(option) if option is not None else None


def _poll_snapshot(
    media: types.MessageMediaPoll, *, chosen_option: bytes | None = None
) -> tuple[str, list]:
    total = media.results.total_voters or 0
    raw_counts = {
        result.option: result.voters or 0 for result in (media.results.results or ())
    }
    if chosen_option is not None and total > 0:
        total = max(0, total - 1)
        raw_counts = {
            option: max(0, voters - (1 if option == chosen_option else 0))
            for option, voters in raw_counts.items()
        }
    heading = "📊 Результаты опроса"
    question = media.poll.question.text
    if total > 0 and not raw_counts:
        text = "\n\n".join(
            [heading, question, BREAKDOWN_UNAVAILABLE, f"Проголосовало: {total}"]
        )
        return text, []
    options = []
    for answer in media.poll.answers:
        option = _answer_option(answer)
        voters = raw_counts.get(option, 0) if option is not None else 0
        percent = round(voters * 100 / total) if total else 0
        options.append(
            f"{answer.text.text}\n{_bar(percent)} {percent}% · "
            f"{voters} {_vote_word(voters)}"
        )
    text = "\n\n".join([heading, question, *options, f"Проголосовало: {total}"])
    return text, []


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _vote_capture_allowed() -> bool:
    return not (safety.readonly_env() or safety.no_send_env())


def _poll_eligible_for_vote(poll) -> bool:
    if getattr(poll, "closed", None):
        return False
    if getattr(poll, "quiz", None):
        return False
    if getattr(poll, "public_voters", None):
        return False
    return True


def _results_from_updates(updates) -> types.PollResults | None:
    for item in getattr(updates, "updates", None) or ():
        if isinstance(item, types.UpdateMessagePoll):
            return item.results
    return None


class _RetractFailed(Exception):
    """Internal: the retract failed after warning; the vote stands."""


async def _capture_breakdown(
    tg,
    message,
    media: types.MessageMediaPoll,
    *,
    peer,
    account_alias: str,
) -> tuple[types.MessageMediaPoll, bytes | None, dict[str, Any]]:
    option = _answer_option(media.poll.answers[0])
    assert option is not None
    cast = functions.messages.SendVoteRequest(
        peer=peer, msg_id=message.id, options=[option]
    )
    safety.append_audit(
        "clone-sync-poll-vote",
        account_alias,
        {"message_id": message.id, "option": option.hex()},
    )
    updates = await tg(cast)
    retract = functions.messages.SendVoteRequest(
        peer=peer, msg_id=message.id, options=[]
    )
    safety.append_audit(
        "clone-sync-poll-retract",
        account_alias,
        {"message_id": message.id},
    )

    async def retract_vote() -> None:
        try:
            await tg(retract)
        except (telethon_errors.RPCError, OSError) as exc:
            safety.append_audit(
                "clone-sync-poll-retract-result",
                account_alias,
                {"message_id": message.id, "status": "failed", "error": str(exc)},
            )
            note(
                f"warning: clone poll vote retract failed for message "
                f"{message.id}: {exc}"
            )
            raise _RetractFailed(exc) from exc
        safety.append_audit(
            "clone-sync-poll-retract-result",
            account_alias,
            {"message_id": message.id, "status": "retracted"},
        )

    results = _results_from_updates(updates)
    if results is None or not _breakdown_available(results):
        retract_error: BaseException | None = None
        try:
            await retract_vote()
        except _RetractFailed as exc:
            retract_error = exc.args[0] if exc.args else exc
        note(
            "warning: clone poll vote did not reveal a breakdown for message "
            f"{message.id}"
        )
        marker: dict[str, Any] = {
            "message_id": message.id,
            "status": "capture_failed",
            "error": "poll vote did not reveal a breakdown",
        }
        if retract_error is not None:
            marker["retract_error"] = str(retract_error)
        return media, None, marker
    captured = types.MessageMediaPoll(poll=media.poll, results=results)
    try:
        await retract_vote()
    except _RetractFailed as exc:
        return (
            captured,
            option,
            {
                "message_id": message.id,
                "status": "retract_failed",
                "error": str(exc.args[0] if exc.args else exc),
            },
        )
    return captured, option, {"message_id": message.id, "status": "captured"}


async def render(
    tg,
    message,
    *,
    peer=None,
    account_alias: str | None = None,
) -> tuple[str, list, dict[str, Any] | None]:
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaPoll):
        marker: dict[str, Any] | None = None
        chosen: bytes | None = None
        working = media
        needs_breakdown = (
            media.results.total_voters or 0
        ) > 0 and not _breakdown_available(media.results)
        if needs_breakdown:
            if (
                peer is not None
                and account_alias is not None
                and _vote_capture_allowed()
                and _poll_eligible_for_vote(media.poll)
            ):
                working, chosen, marker = await _capture_breakdown(
                    tg,
                    message,
                    media,
                    peer=peer,
                    account_alias=account_alias,
                )
            else:
                if not _vote_capture_allowed():
                    reason = "readonly"
                else:
                    reason = "ineligible"
                marker = {
                    "message_id": message.id,
                    "status": "skipped",
                    "reason": reason,
                }
        text, entities = _poll_snapshot(working, chosen_option=chosen)
        return text, entities, marker
    if isinstance(media, types.MessageMediaToDo):
        return _todo_snapshot(media), [], None
    if isinstance(media, types.MessageMediaGiveaway):
        return _giveaway_snapshot(media), [], None
    if isinstance(media, types.MessageMediaGiveawayResults):
        return _giveaway_results_snapshot(media), [], None
    if isinstance(media, types.MessageMediaPaidMedia):
        return (
            _paid_media_snapshot(media, getattr(message, "message", None) or ""),
            [],
            None,
        )
    assert isinstance(media, types.MessageMediaStory), (
        "render() requires fidelity.supports()"
    )
    peer_entity, _ = await unless_refused(tg.get_entity(media.peer))
    title = getattr(peer_entity, "title", None)
    name = " ".join(
        item
        for item in (
            getattr(peer_entity, "first_name", None),
            getattr(peer_entity, "last_name", None),
        )
        if item
    )
    username = getattr(peer_entity, "username", None)
    label = title or name or (f"@{username}" if username else "неизвестен")
    prefix = "Stories недоступна\nАвтор: "
    text = prefix + label
    entities = (
        [
            types.MessageEntityTextUrl(
                offset=_utf16_length(prefix),
                length=_utf16_length(label),
                url=f"https://t.me/{username}",
            )
        ]
        if username
        else []
    )
    return text, entities, None


def _todo_snapshot(media: types.MessageMediaToDo) -> str:
    todo = getattr(media, "todo", None)
    title = getattr(getattr(todo, "title", None), "text", None) or "Чеклист"
    completed = {
        getattr(item, "id", None)
        for item in (getattr(media, "completions", None) or ())
    }
    lines = [f"☑️ {title}"]
    for item in getattr(todo, "list", None) or ():
        mark = "[x]" if getattr(item, "id", None) in completed else "[ ]"
        label = getattr(getattr(item, "title", None), "text", None) or ""
        lines.append(f"{mark} {label}".rstrip())
    return "\n".join(lines)


def _giveaway_snapshot(media: types.MessageMediaGiveaway) -> str:
    quantity = getattr(media, "quantity", 0) or 0
    months = getattr(media, "months", None)
    stars = getattr(media, "stars", None)
    until = getattr(media, "until_date", None)
    prize_desc = getattr(media, "prize_description", None)
    parts = ["🎁 Розыгрыш"]
    if quantity:
        parts.append(f"Победителей: {quantity}")
    if months:
        parts.append(f"Telegram Premium: {months} мес.")
    if stars:
        parts.append(f"Звёзд: {stars}")
    if prize_desc:
        parts.append(f"Приз: {prize_desc}")
    if until is not None:
        parts.append(f"До: {until}")
    return "\n".join(parts)


def _giveaway_results_snapshot(media: types.MessageMediaGiveawayResults) -> str:
    winners = getattr(media, "winners_count", 0) or 0
    unclaimed = getattr(media, "unclaimed_count", 0) or 0
    months = getattr(media, "months", None)
    stars = getattr(media, "stars", None)
    parts = ["🏆 Итоги розыгрыша", f"Победителей: {winners}"]
    if unclaimed:
        parts.append(f"Невостребовано: {unclaimed}")
    if months:
        parts.append(f"Telegram Premium: {months} мес.")
    if stars:
        parts.append(f"Звёзд: {stars}")
    return "\n".join(parts)


def _paid_media_snapshot(media: types.MessageMediaPaidMedia, caption: str) -> str:
    stars = getattr(media, "stars_amount", 0) or 0
    items = len(getattr(media, "extended_media", None) or ())
    head = f"⭐ Платный контент ({stars} ★, медиа: {items})"
    return f"{head}\n\n{caption}" if caption else head
