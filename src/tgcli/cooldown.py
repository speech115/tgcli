"""Per-(session, RPC method) cooldowns for long FloodWait responses."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable
from pathlib import Path
from typing import cast

from tgcli import atomic, state_paths


def cooldown_path(session_stem: str) -> Path:
    return state_paths.state_dir() / "cooldowns" / f"{session_stem}.json"


def _load(path: Path) -> dict[str, float]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    loaded: dict[str, float] = {}
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            loaded[key] = float(value)
    return loaded


def remaining(
    path: Path, constructor_id: int, *, now: float | None = None
) -> int | None:
    """Whole seconds left on a recorded cooldown for ``constructor_id``."""
    if not path.is_file():
        return None
    current = time.time() if now is None else now
    deadline = _load(path).get(str(constructor_id))
    if deadline is None or deadline <= current:
        return None
    return max(math.ceil(deadline - current), 1)


def active_cooldowns(path: Path, *, now: float | None = None) -> dict[str, int]:
    """Every active cooldown on ``path`` as ``{constructor_id: remaining_seconds}``."""
    if not path.is_file():
        return {}
    current = time.time() if now is None else now
    return {
        key: max(math.ceil(deadline - current), 1)
        for key, deadline in _load(path).items()
        if deadline > current
    }


def record(
    path: Path, constructor_id: int, seconds: int, *, now: float | None = None
) -> None:
    """Persist a cooldown deadline for ``constructor_id``, pruning expired rows."""
    if seconds <= 0:
        return
    current = time.time() if now is None else now
    data = {key: value for key, value in _load(path).items() if value > current}
    data[str(constructor_id)] = current + seconds
    state_paths.ensure_parent_dir(path)
    atomic.replace_text(path, json.dumps(data, sort_keys=True))
    state_paths.restrict_file(path)


def request_constructor_id(request: object) -> int | None:
    """TL constructor ID of ``request``, unwrapping invoke wrappers."""
    current = request
    while type(current).__module__.startswith("telethon.tl.functions") and hasattr(
        current, "query"
    ):
        current = current.query
    cid = getattr(current, "CONSTRUCTOR_ID", None)
    return cid if isinstance(cid, int) else None


def request_constructor_ids(request: object) -> list[int]:
    from telethon import utils as telethon_utils

    items = (
        list(cast(Iterable[object], request))
        if telethon_utils.is_list_like(request)
        else [request]
    )
    seen: list[int] = []
    for item in items:
        cid = request_constructor_id(item)
        if cid is not None and cid not in seen:
            seen.append(cid)
    return seen
