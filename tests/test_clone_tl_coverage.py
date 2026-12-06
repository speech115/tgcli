"""TL schema coverage invariants and AccountCapabilities boundary tests."""

from __future__ import annotations

import inspect
from types import SimpleNamespace

from telethon.tl import types

from tgcli.clone import capabilities, fidelity, replies


def _tl_classes(prefix: str) -> set[type]:
    return {
        getattr(types, name)
        for name in dir(types)
        if name.startswith(prefix) and inspect.isclass(getattr(types, name))
    }


def test_every_tl_message_media_type_is_classified():
    all_media = _tl_classes("MessageMedia")
    missing = all_media - set(fidelity.MEDIA_POLICY)
    extra = set(fidelity.MEDIA_POLICY) - all_media
    assert missing == set(), (
        f"unclassified MessageMedia types: {sorted(c.__name__ for c in missing)}"
    )
    assert extra == set(), (
        f"stale MEDIA_POLICY keys: {sorted(c.__name__ for c in extra)}"
    )


def test_every_tl_message_entity_type_is_classified():
    all_entities = _tl_classes("MessageEntity")
    missing = all_entities - set(fidelity.ENTITY_POLICY)
    extra = set(fidelity.ENTITY_POLICY) - all_entities
    assert missing == set(), (
        f"unclassified MessageEntity types: {sorted(c.__name__ for c in missing)}"
    )
    assert extra == set(), (
        f"stale ENTITY_POLICY keys: {sorted(c.__name__ for c in extra)}"
    )


def test_every_tl_message_reply_type_is_classified():
    all_replies = _tl_classes("MessageReply")
    assert set(replies.REPLY_HEADER_TYPES) == all_replies


def test_account_capabilities_from_me_and_config():
    free = capabilities.AccountCapabilities.from_me(
        SimpleNamespace(id=1, premium=False)
    )
    prem = capabilities.AccountCapabilities.from_me(SimpleNamespace(id=2, premium=True))
    assert free.caption_limit == 1024
    assert free.message_limit == 4096
    assert free.max_file_parts == 4000
    assert prem.caption_limit == 4096
    assert prem.message_limit == 8192
    assert prem.max_file_parts == 8000

    raw_cfg = SimpleNamespace(
        caption_length_max=4096,
        message_length_max=4096,
        forwarded_count_max=100,
    )
    app_cfg = SimpleNamespace(
        config=types.JsonObject(
            value=[
                types.JsonObjectValue(
                    key="caption_length_limit_premium",
                    value=types.JsonNumber(value=4096.0),
                ),
                types.JsonObjectValue(
                    key="message_length_limit_premium",
                    value=types.JsonNumber(value=8192.0),
                ),
                types.JsonObjectValue(
                    key="upload_max_fileparts_premium",
                    value=types.JsonNumber(value=8000.0),
                ),
                types.JsonObjectValue(
                    key="channels_limit_premium", value=types.JsonNumber(value=1000.0)
                ),
            ]
        )
    )
    parsed = capabilities.AccountCapabilities.from_config(
        SimpleNamespace(id=2, premium=True), raw_config=raw_cfg, app_config=app_cfg
    )
    assert parsed.caption_limit == 4096
    assert parsed.message_limit == 8192
    assert parsed.max_file_parts == 8000
    assert parsed.channels_limit == 1000
    assert parsed.forwarded_count_max == 100


def test_account_capabilities_cache_roundtrip_and_tier_invalidation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    caps = capabilities.AccountCapabilities(
        premium=True,
        caption_limit=4096,
        message_limit=8192,
        max_file_parts=8000,
        forwarded_count_max=100,
        channels_limit=1000,
        custom_emoji_allowed=True,
    )
    capabilities.save_cached(77, caps, now=1000.0)

    assert capabilities.load_cached(77, premium=True, now=1005.0) == caps
    assert capabilities.load_cached(77, premium=False, now=1005.0) is None
    assert (
        capabilities.load_cached(
            77, premium=True, now=1000.0 + capabilities.CACHE_TTL_SECONDS + 1
        )
        is None
    )
