"""Account tier limits for clone sync, derived from Telegram config or `me`."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from telethon.tl import functions, types

from tgcli import atomic, state_paths
from tgcli.tg_errors import NOT_REFUSALS

DEFAULT_CAPTION_LIMIT = 1024
PREMIUM_CAPTION_LIMIT = 4096
DEFAULT_MESSAGE_LIMIT = 4096
PREMIUM_MESSAGE_LIMIT = 8192
DEFAULT_MAX_FILE_PARTS = 4000
PREMIUM_MAX_FILE_PARTS = 8000
PART_SIZE_BYTES = 512 * 1024
DEFAULT_FORWARDED_COUNT_MAX = 100
DEFAULT_CHANNELS_LIMIT = 500
PREMIUM_CHANNELS_LIMIT = 1000
CACHE_TTL_SECONDS = 24 * 3600


@dataclass(frozen=True)
class AccountCapabilities:
    """Effective Telegram limits for one sending account."""

    premium: bool = False
    caption_limit: int = DEFAULT_CAPTION_LIMIT
    message_limit: int = DEFAULT_MESSAGE_LIMIT
    max_file_parts: int = DEFAULT_MAX_FILE_PARTS
    forwarded_count_max: int = DEFAULT_FORWARDED_COUNT_MAX
    channels_limit: int = DEFAULT_CHANNELS_LIMIT
    custom_emoji_allowed: bool = False

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_parts * PART_SIZE_BYTES

    @classmethod
    def from_me(cls, me: Any) -> AccountCapabilities:
        """Zero-RPC tier defaults derived from `me.premium`."""
        premium = bool(getattr(me, "premium", False))
        return cls(
            premium=premium,
            caption_limit=PREMIUM_CAPTION_LIMIT if premium else DEFAULT_CAPTION_LIMIT,
            message_limit=PREMIUM_MESSAGE_LIMIT if premium else DEFAULT_MESSAGE_LIMIT,
            max_file_parts=(
                PREMIUM_MAX_FILE_PARTS if premium else DEFAULT_MAX_FILE_PARTS
            ),
            forwarded_count_max=DEFAULT_FORWARDED_COUNT_MAX,
            channels_limit=(
                PREMIUM_CHANNELS_LIMIT if premium else DEFAULT_CHANNELS_LIMIT
            ),
            custom_emoji_allowed=premium,
        )

    @classmethod
    def from_config(
        cls,
        me: Any,
        *,
        raw_config: Any = None,
        app_config: Any = None,
    ) -> AccountCapabilities:
        """Parse live `help.getConfig` and `help.getAppConfig` values."""
        base = cls.from_me(me)
        values = _app_config_dict(app_config)
        tier = "premium" if base.premium else "default"

        caption_limit = _positive_int(
            values.get(f"caption_length_limit_{tier}"),
            _positive_int(
                getattr(raw_config, "caption_length_max", None), base.caption_limit
            ),
        )
        message_limit = _positive_int(
            values.get(f"message_length_limit_{tier}"),
            _positive_int(
                getattr(raw_config, "message_length_max", None), base.message_limit
            ),
        )
        max_file_parts = _positive_int(
            values.get(f"upload_max_fileparts_{tier}"), base.max_file_parts
        )
        forwarded_count_max = _positive_int(
            getattr(raw_config, "forwarded_count_max", None), base.forwarded_count_max
        )
        channels_limit = _positive_int(
            values.get(f"channels_limit_{tier}"), base.channels_limit
        )
        return cls(
            premium=base.premium,
            caption_limit=caption_limit,
            message_limit=message_limit,
            max_file_parts=max_file_parts,
            forwarded_count_max=forwarded_count_max,
            channels_limit=channels_limit,
            custom_emoji_allowed=base.premium,
        )


def _positive_int(value: Any, fallback: int) -> int:
    if isinstance(value, bool):
        return fallback
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return fallback


def _app_config_dict(app_config: Any) -> dict[str, Any]:
    config = getattr(app_config, "config", None)
    entries = getattr(config, "value", None)
    if not isinstance(entries, list):
        return {}
    result: dict[str, Any] = {}
    for entry in entries:
        key = getattr(entry, "key", None)
        if not isinstance(key, str):
            continue
        raw_val = getattr(entry, "value", None)
        if isinstance(raw_val, (types.JsonNumber, types.JsonBool, types.JsonString)):
            result[key] = raw_val.value
    return result


def cache_path(account_user_id: int) -> Path:
    return state_paths.state_dir() / "capabilities" / f"{account_user_id}.json"


def load_cached(
    account_user_id: int,
    *,
    premium: bool,
    now: float | None = None,
) -> AccountCapabilities | None:
    """Return a fresh cached capabilities entry matching `premium`, or None."""
    path = cache_path(account_user_id)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    fetched_at = payload.get("fetched_at")
    current = time.time() if now is None else now
    if (
        isinstance(fetched_at, bool)
        or not isinstance(fetched_at, (int, float))
        or current - float(fetched_at) > CACHE_TTL_SECONDS
    ):
        return None
    if payload.get("premium") is not premium:
        return None
    try:
        return AccountCapabilities(
            premium=bool(payload["premium"]),
            caption_limit=int(payload["caption_limit"]),
            message_limit=int(payload["message_limit"]),
            max_file_parts=int(payload["max_file_parts"]),
            forwarded_count_max=int(payload["forwarded_count_max"]),
            channels_limit=int(payload["channels_limit"]),
            custom_emoji_allowed=bool(payload["custom_emoji_allowed"]),
        )
    except (KeyError, ValueError, TypeError):
        return None


def save_cached(
    account_user_id: int,
    caps: AccountCapabilities,
    *,
    now: float | None = None,
) -> None:
    """Persist capabilities atomically for 24h reuse."""
    path = cache_path(account_user_id)
    state_paths.ensure_parent_dir(path)
    payload = {**asdict(caps), "fetched_at": time.time() if now is None else now}
    atomic.replace_text(path, json.dumps(payload, sort_keys=True))
    state_paths.restrict_file(path)


def load_or_default(me: Any) -> AccountCapabilities:
    """Read cached capabilities for `me`, else zero-RPC defaults from `me.premium`."""
    user_id = getattr(me, "id", None)
    premium = bool(getattr(me, "premium", False))
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        cached = load_cached(user_id, premium=premium)
        if cached is not None:
            return cached
    return AccountCapabilities.from_me(me)


async def refresh(tg: Any, me: Any) -> AccountCapabilities:
    """Fetch live Telegram config for `me` and persist it; degrade to defaults."""
    raw_config = None
    app_config = None
    try:
        raw_config = await tg(functions.help.GetConfigRequest())
    except NOT_REFUSALS:
        raise
    except Exception:
        raw_config = None
    try:
        app_config = await tg(functions.help.GetAppConfigRequest(hash=0))
    except NOT_REFUSALS:
        raise
    except Exception:
        app_config = None
    caps = AccountCapabilities.from_config(
        me, raw_config=raw_config, app_config=app_config
    )
    user_id = getattr(me, "id", None)
    if (
        (raw_config is not None or app_config is not None)
        and isinstance(user_id, int)
        and not isinstance(user_id, bool)
    ):
        save_cached(user_id, caps)
    return caps
