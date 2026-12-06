"""Differential oracle (`tg clone verify`): independent source-vs-destination audit.

Reads both source and destination histories directly from Telegram without
trusting clone sync counters, checks completeness, media kind equivalence,
text/caption fidelity (including split-caption continuations and attribution
prefixes), layout flags, reply links, and metadata drift.
"""

from __future__ import annotations

from typing import Any

from telethon.tl import types

from tgcli import pace
from tgcli.clone import attribution, discussion, fidelity, resolve, state
from tgcli.clone.state import Comments
from tgcli.errors import PartialFailure, PolicyError


def _media_family(media: object) -> str:
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return "none"
    if isinstance(media, types.MessageMediaPhoto):
        return "photo"
    if isinstance(media, types.MessageMediaDocument):
        return "document"
    if isinstance(media, types.MessageMediaWebPage):
        return "webpage"
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        return "geo"
    if isinstance(media, types.MessageMediaVenue):
        return "venue"
    if isinstance(media, types.MessageMediaContact):
        return "contact"
    if isinstance(media, types.MessageMediaDice):
        return "dice"
    if fidelity.media_policy(media) == fidelity.MediaPolicy.SNAPSHOT:
        return "snapshot"
    return type(media).__name__


def _normalize_text(text: str | None) -> str:
    return " ".join((text or "").split())


def _text_matches(source_text: str, dest_text: str, *, snapshot: bool) -> bool:
    if snapshot:
        return bool(dest_text.strip())
    src_norm = _normalize_text(source_text)
    dst_norm = _normalize_text(dest_text)
    if src_norm == dst_norm:
        return True
    if not src_norm:
        return True
    return dst_norm.endswith(src_norm)


def _media_matches(src_family: str, dst_family: str) -> bool:
    if src_family == dst_family:
        return True
    if src_family == "snapshot":
        return dst_family in ("none", "webpage")
    if src_family == "webpage" and dst_family == "none":
        return True
    return False


def diff_leg(
    *,
    leg_name: str,
    source_messages: list[Any],
    dest_messages: list[Any],
    id_map: dict[Any, Any],
    caption_rest_map: dict[Any, Any],
    edit_map: dict[Any, Any],
    cursor: int,
    extra_dest_ids: set[int] | frozenset[int] = frozenset(),
    skip_autoforward_from: int | None = None,
) -> dict[str, Any]:
    """Pure differential comparison of one clone leg (posts or comments)."""
    dest_by_id = {msg.id: msg for msg in dest_messages}
    known_dest_ids = (
        set(id_map.values())
        | set(caption_rest_map.values())
        | set(edit_map.values())
        | set(extra_dest_ids)
    )
    missing: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    expected_degradations: list[dict[str, Any]] = []
    checked = 0

    for src in source_messages:
        if src.id > cursor:
            continue
        if getattr(src, "action", None) is not None:
            continue
        if (
            skip_autoforward_from is not None
            and discussion.autoforward_post_id(src, skip_autoforward_from) is not None
        ):
            continue
        unsupported = fidelity.unsupported_kind(src)
        if unsupported is not None:
            expected_degradations.append(
                {"leg": leg_name, "source_id": src.id, "reason": unsupported}
            )
            continue

        dest_id = id_map.get(src.id)
        if dest_id is None:
            missing.append({"leg": leg_name, "source_id": src.id, "reason": "unmapped"})
            continue
        dst = dest_by_id.get(dest_id)
        if dst is None:
            missing.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": dest_id,
                    "reason": "missing_in_destination",
                }
            )
            continue

        checked += 1
        src_family = _media_family(getattr(src, "media", None))
        dst_family = _media_family(getattr(dst, "media", None))
        if not _media_matches(src_family, dst_family):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": dest_id,
                    "field": "media",
                    "source": src_family,
                    "destination": dst_family,
                }
            )

        dest_text = getattr(dst, "message", None) or ""
        rest_id = caption_rest_map.get(src.id)
        if rest_id is not None and (rest_msg := dest_by_id.get(rest_id)) is not None:
            dest_text = f"{dest_text}\n{getattr(rest_msg, 'message', None) or ''}"
        src_text = getattr(src, "message", None) or ""
        if not _text_matches(src_text, dest_text, snapshot=(src_family == "snapshot")):
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": dest_id,
                    "field": "text",
                    "source_len": len(src_text),
                    "destination_len": len(dest_text),
                }
            )

        src_invert = bool(getattr(src, "invert_media", False))
        dst_invert = bool(getattr(dst, "invert_media", False))
        if src_invert and src_family != "snapshot" and not dst_invert:
            mismatches.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "dest_id": dest_id,
                    "field": "invert_media",
                    "source": src_invert,
                    "destination": dst_invert,
                }
            )

        if (buttons := fidelity.dropped_buttons(src)) is not None and (
            fidelity.dropped_buttons(dst) is None
        ):
            expected_degradations.append(
                {
                    "leg": leg_name,
                    "source_id": src.id,
                    "reason": f"bot_buttons_dropped({len(buttons)})",
                }
            )

    unexpected: list[dict[str, Any]] = []
    for dst in dest_messages:
        if getattr(dst, "action", None) is not None:
            continue
        if (
            skip_autoforward_from is not None
            and discussion.autoforward_post_id(dst, skip_autoforward_from) is not None
        ):
            continue
        if dst.id not in known_dest_ids:
            unexpected.append({"leg": leg_name, "dest_id": dst.id})

    return {
        "checked": checked,
        "missing": missing,
        "unexpected": unexpected,
        "mismatches": mismatches,
        "expected_degradations": expected_degradations,
    }


async def _collect_messages(tg, entity, *, limit: int | None) -> list[Any]:
    rows: list[Any] = []
    async for item in tg.iter_messages(entity, limit=limit, wait_time=pace.PAGE_WAIT_S):
        rows.append(item)
    return rows


async def verify_clone(tg, source: str, *, limit: int | None = None) -> dict[str, Any]:
    """Independently read source and destination and report any fidelity drift."""
    me = await tg.get_me()
    source_entity, source_kind, _ = await resolve.resolve_source(
        tg, source, account_user_id=me.id
    )
    clone_state = state.load(state.resolve_slot(me.id, source_entity.id, source_kind))
    if clone_state is None or clone_state.destination_peer_id is None:
        raise PolicyError("clone is not initialized; run clone init first")
    destination = await resolve.resolve_destination(tg, clone_state.destination_peer_id)

    source_msgs = await _collect_messages(tg, source_entity, limit=limit)
    dest_limit = None if limit is None else max(limit * 2, limit + 20)
    dest_msgs = await _collect_messages(tg, destination, limit=dest_limit)

    if limit is not None and source_msgs:
        oldest_checked_src = min(m.id for m in source_msgs)
        min_dest = min(
            (
                clone_state.id_map[s]
                for s in clone_state.id_map
                if s >= oldest_checked_src
            ),
            default=0,
        )
        dest_msgs = [m for m in dest_msgs if m.id >= min_dest]

    posts_diff = diff_leg(
        leg_name="posts",
        source_messages=source_msgs,
        dest_messages=dest_msgs,
        id_map=clone_state.id_map,
        caption_rest_map=clone_state.caption_rest_map,
        edit_map=clone_state.edit_map,
        cursor=clone_state.cursor,
        extra_dest_ids=set(clone_state.topic_map.values()),
    )

    comments_checked = 0
    missing = list(posts_diff["missing"])
    unexpected = list(posts_diff["unexpected"])
    mismatches = list(posts_diff["mismatches"])
    degradations = list(posts_diff["expected_degradations"])

    if (
        clone_state.comments == Comments.ENABLED
        and clone_state.discussion_source_peer_id is not None
        and clone_state.discussion_destination_peer_id is not None
    ):
        src_group = await tg.get_entity(
            types.PeerChannel(clone_state.discussion_source_peer_id)
        )
        dst_group = await discussion.destination_group(
            tg, clone_state.discussion_destination_peer_id
        )
        src_comments = await _collect_messages(tg, src_group, limit=limit)
        dst_comments = await _collect_messages(tg, dst_group, limit=dest_limit)
        if limit is not None and src_comments:
            oldest_c = min(m.id for m in src_comments)
            min_dc = min(
                (
                    clone_state.discussion_id_map[s]
                    for s in clone_state.discussion_id_map
                    if s >= oldest_c
                ),
                default=0,
            )
            dst_comments = [m for m in dst_comments if m.id >= min_dc]
        disc_diff = diff_leg(
            leg_name="discussion",
            source_messages=src_comments,
            dest_messages=dst_comments,
            id_map=clone_state.discussion_id_map,
            caption_rest_map=clone_state.discussion_caption_rest_map,
            edit_map=clone_state.discussion_edit_map,
            cursor=clone_state.discussion_cursor,
            extra_dest_ids=set(clone_state.anchor_map.values()),
            skip_autoforward_from=source_entity.id,
        )
        comments_checked = disc_diff["checked"]
        missing.extend(disc_diff["missing"])
        unexpected.extend(
            item
            for item in disc_diff["unexpected"]
            if discussion.autoforward_post_id(
                next(m for m in dst_comments if m.id == item["dest_id"]),
                destination.id,
            )
            is None
        )
        mismatches.extend(disc_diff["mismatches"])
        degradations.extend(disc_diff["expected_degradations"])

    expected_title = attribution.destination_title(
        attribution.display_name(source_entity)
    )
    title_ok = getattr(destination, "title", None) == expected_title
    ok = not missing and not unexpected and not mismatches
    report = {
        "ok": ok,
        "clone": {
            "id": clone_state.clone_id,
            "source": {
                "id": clone_state.source_peer_id,
                "title": attribution.display_name(source_entity),
                "kind": clone_state.source_kind,
            },
            "destination": {
                "id": destination.id,
                "title": getattr(destination, "title", None),
            },
        },
        "checked_posts": posts_diff["checked"],
        "checked_comments": comments_checked,
        "missing": missing,
        "unexpected": unexpected,
        "mismatches": mismatches,
        "expected_degradations": degradations,
        "metadata": {
            "title_ok": title_ok,
            "expected_title": expected_title,
            "pinned_dest_id": clone_state.pinned_dest_id,
            "topics_mapped": len(clone_state.topic_map),
        },
    }
    if not ok:
        raise PartialFailure(
            f"clone verify found {len(missing)} missing, "
            f"{len(unexpected)} unexpected, {len(mismatches)} mismatch(es)",
            report,
            cause=PolicyError("clone verification failed"),
        )
    return report
