"""Per-invocation `TGCLI_*` environment overrides backed by `ContextVar`.

Daemon worker threads serve concurrent requests whose callers may pass
different `TGCLI_*` flags (such as `TGCLI_READONLY` or `TGCLI_ACCOUNT`).
Isolating those overrides in a `ContextVar` avoids mutating process-wide
`os.environ`, so background syncs and concurrent kept reads never serialize
on a global environment lock.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Generator
from contextvars import ContextVar

_OVERRIDES: ContextVar[dict[str, str] | None] = ContextVar(
    "tgcli_env_overrides", default=None
)


def get(name: str, default: str | None = None) -> str | None:
    """Read `name` from the active invocation override, else `os.environ`."""
    scoped = _OVERRIDES.get()
    if scoped is not None and name.startswith("TGCLI_"):
        return scoped.get(name, default)
    return os.environ.get(name, default)


def tgcli_env() -> dict[str, str]:
    """Current `TGCLI_*` variables for the active invocation."""
    scoped = _OVERRIDES.get()
    if scoped is not None:
        return dict(scoped)
    return {k: v for k, v in os.environ.items() if k.startswith("TGCLI_")}


@contextlib.contextmanager
def override(values: dict[str, str]) -> Generator[None]:
    """Run the block with `TGCLI_*` variables taken exclusively from `values`."""
    token = _OVERRIDES.set(dict(values))
    try:
        yield
    finally:
        _OVERRIDES.reset(token)
