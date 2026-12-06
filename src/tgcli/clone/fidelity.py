"""Classify every Telegram TL media and entity constructor for clone fidelity."""

from __future__ import annotations

from enum import StrEnum

from telethon.tl import types


class MediaPolicy(StrEnum):
    """Explicit disposition for every `types.MessageMedia*` constructor."""

    NATIVE_UPLOAD = "native_upload"
    NATIVE_WEBPAGE = "native_webpage"
    NATIVE_INLINE = "native_inline"
    SNAPSHOT = "snapshot"
    EMPTY = "empty"
    UNSUPPORTED = "unsupported"


class EntityPolicy(StrEnum):
    """Explicit disposition for every `types.MessageEntity*` constructor."""

    NATIVE = "native"
    CONVERT_MENTION = "convert_mention"
    CUSTOM_EMOJI = "custom_emoji"
    SERVER_ONLY = "server_only"


MEDIA_POLICY: dict[type, MediaPolicy] = {
    types.MessageMediaPhoto: MediaPolicy.NATIVE_UPLOAD,
    types.MessageMediaDocument: MediaPolicy.NATIVE_UPLOAD,
    types.MessageMediaWebPage: MediaPolicy.NATIVE_WEBPAGE,
    types.MessageMediaGeo: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaGeoLive: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaVenue: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaContact: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaDice: MediaPolicy.NATIVE_INLINE,
    types.MessageMediaPoll: MediaPolicy.SNAPSHOT,
    types.MessageMediaStory: MediaPolicy.SNAPSHOT,
    types.MessageMediaToDo: MediaPolicy.SNAPSHOT,
    types.MessageMediaGiveaway: MediaPolicy.SNAPSHOT,
    types.MessageMediaGiveawayResults: MediaPolicy.SNAPSHOT,
    types.MessageMediaPaidMedia: MediaPolicy.SNAPSHOT,
    types.MessageMediaEmpty: MediaPolicy.EMPTY,
    types.MessageMediaGame: MediaPolicy.UNSUPPORTED,
    types.MessageMediaInvoice: MediaPolicy.UNSUPPORTED,
    types.MessageMediaVideoStream: MediaPolicy.UNSUPPORTED,
    types.MessageMediaWidget: MediaPolicy.UNSUPPORTED,
    types.MessageMediaUnsupported: MediaPolicy.UNSUPPORTED,
}


ENTITY_POLICY: dict[type, EntityPolicy] = {
    types.MessageEntityBankCard: EntityPolicy.NATIVE,
    types.MessageEntityBlockquote: EntityPolicy.NATIVE,
    types.MessageEntityBold: EntityPolicy.NATIVE,
    types.MessageEntityBotCommand: EntityPolicy.NATIVE,
    types.MessageEntityCashtag: EntityPolicy.NATIVE,
    types.MessageEntityCode: EntityPolicy.NATIVE,
    types.MessageEntityCustomEmoji: EntityPolicy.CUSTOM_EMOJI,
    types.MessageEntityDiffDelete: EntityPolicy.SERVER_ONLY,
    types.MessageEntityDiffInsert: EntityPolicy.SERVER_ONLY,
    types.MessageEntityDiffReplace: EntityPolicy.SERVER_ONLY,
    types.MessageEntityEmail: EntityPolicy.NATIVE,
    types.MessageEntityFormattedDate: EntityPolicy.NATIVE,
    types.MessageEntityHashtag: EntityPolicy.NATIVE,
    types.MessageEntityItalic: EntityPolicy.NATIVE,
    types.MessageEntityMention: EntityPolicy.NATIVE,
    types.MessageEntityMentionName: EntityPolicy.CONVERT_MENTION,
    types.MessageEntityPhone: EntityPolicy.NATIVE,
    types.MessageEntityPre: EntityPolicy.NATIVE,
    types.MessageEntitySpoiler: EntityPolicy.NATIVE,
    types.MessageEntityStrike: EntityPolicy.NATIVE,
    types.MessageEntityTextUrl: EntityPolicy.NATIVE,
    types.MessageEntityTonAddress: EntityPolicy.NATIVE,
    types.MessageEntityUnderline: EntityPolicy.NATIVE,
    types.MessageEntityUnknown: EntityPolicy.SERVER_ONLY,
    types.MessageEntityUrl: EntityPolicy.NATIVE,
}


def media_policy(media: object) -> MediaPolicy:
    if media is None:
        return MediaPolicy.EMPTY
    return MEDIA_POLICY.get(type(media), MediaPolicy.UNSUPPORTED)


def supports(message) -> bool:
    """True when the message travels as a rendered text snapshot."""
    return media_policy(getattr(message, "media", None)) == MediaPolicy.SNAPSHOT


def is_inline_media(media: object) -> bool:
    """True for lightweight media reconstructed directly into `InputMedia*`."""
    return media_policy(media) == MediaPolicy.NATIVE_INLINE


def inline_input_media(media: object):
    """Build a direct `InputMedia*` for geo, venue, contact, dice, or web preview."""
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive)):
        geo = getattr(media, "geo", None)
        if not isinstance(geo, types.GeoPoint):
            return None
        return types.InputMediaGeoPoint(
            geo_point=types.InputGeoPoint(
                lat=geo.lat,
                long=geo.long,
                accuracy_radius=getattr(geo, "accuracy_radius", None),
            )
        )
    if isinstance(media, types.MessageMediaVenue):
        geo = getattr(media, "geo", None)
        if not isinstance(geo, types.GeoPoint):
            return None
        return types.InputMediaVenue(
            geo_point=types.InputGeoPoint(
                lat=geo.lat,
                long=geo.long,
                accuracy_radius=getattr(geo, "accuracy_radius", None),
            ),
            title=media.title or "",
            address=media.address or "",
            provider=media.provider or "",
            venue_id=media.venue_id or "",
            venue_type=media.venue_type or "",
        )
    if isinstance(media, types.MessageMediaContact):
        return types.InputMediaContact(
            phone_number=media.phone_number or "",
            first_name=media.first_name or "",
            last_name=media.last_name or "",
            vcard=media.vcard or "",
        )
    if isinstance(media, types.MessageMediaDice):
        return types.InputMediaDice(emoticon=media.emoticon)
    if isinstance(media, types.MessageMediaWebPage):
        force_large = bool(getattr(media, "force_large_media", False))
        force_small = bool(getattr(media, "force_small_media", False))
        webpage = getattr(media, "webpage", None)
        url = getattr(webpage, "url", None)
        if (force_large or force_small) and isinstance(url, str) and url:
            return types.InputMediaWebPage(
                url=url,
                force_large_media=force_large,
                force_small_media=force_small,
                optional=True,
            )
    return None


def dropped_buttons(message) -> list[dict] | None:
    """The message's keyboard buttons, or None when it carries no keyboard.

    Telegram binds a keyboard to the bot that attached it, so no copy this
    tool can make will carry one: a user account cannot send `reply_markup`,
    and `InputSingleMedia` has no markup field at all, which puts an album
    out of reach even in principle. Only a native forward keeps the rows, and
    that path is closed to a protected source. The buttons are reported so the
    loss is visible, and never reconstructed — a rebuilt callback row would
    claim a bot's behaviour the clone cannot honour.
    """
    rows = getattr(getattr(message, "reply_markup", None), "rows", None) or ()
    buttons = [
        {"type": _button_type(button), "text": getattr(button, "text", None)}
        for row in rows
        for button in getattr(row, "buttons", None) or ()
    ]
    return buttons or None


def _button_type(button) -> str:
    if isinstance(button, types.KeyboardInlineButton):
        kind = type(button.type).__name__.removeprefix("InlineButtonType")
        return f"KeyboardButton{kind}"
    return type(button).__name__


def unsupported_kind(message) -> str | None:
    media = getattr(message, "media", None)
    if getattr(media, "ttl_seconds", None) is not None:
        return f"{type(media).__name__}TTL"
    policy = media_policy(media)
    if policy == MediaPolicy.UNSUPPORTED:
        return type(media).__name__
    if policy == MediaPolicy.NATIVE_INLINE and inline_input_media(media) is None:
        return type(media).__name__
    return None
