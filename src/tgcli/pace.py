"""Request spacing for bulk loops, and the `--max-runtime` cap.

Telethon sleeps a FloodWait of up to `FLOOD_SLEEP_THRESHOLD` seconds and
raises a longer one, which exits 5 with `retry_after`. Neither keeps a loop
from drawing the flood, so every loop that sends many requests spaces them
here. A command that sends a handful never waits.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextvars import ContextVar

FLOOD_SLEEP_THRESHOLD = 30
FLOOD_MAX_RETRIES = 2

PAGE_WAIT_S = 1.0
INTERACTIVE_PAGE_WAIT = None
SEND_INTERVAL_S = 0.5
SEND_MIN_INTERVAL_S = 0.3
SEND_MAX_INTERVAL_S = 6.0
MEDIA_INTERVAL_S = 0.3
MEDIA_MIN_INTERVAL_S = 0.15
MEDIA_MAX_INTERVAL_S = 4.0

BACKOFF_FACTOR = 2.0
RECOVER_AFTER = 10
RECOVER_FACTOR = 0.75

DIALOGS_PAGE = 100
PARTICIPANTS_PAGE = 200

_flood_epoch = 0
_last_flood_seconds = 0.0


def record_flood(seconds: float) -> None:
    """Broadcast an observed FloodWait so adaptive loops back off."""
    global _flood_epoch, _last_flood_seconds
    _flood_epoch += 1
    _last_flood_seconds = max(float(seconds), 0.0)


class Pace:
    """Start-to-start spacing for the requests of one loop, with optional AIMD.

    The first ``free`` calls go at once; each later one waits until the current
    interval has elapsed since the previous call was let through. When
    ``min_interval`` or ``max_interval`` is set, any FloodWait observed in the
    process widens the interval multiplicatively up to ``max_interval`` and
    consecutive clean calls step it back down toward ``min_interval``.
    """

    def __init__(
        self,
        interval: float,
        *,
        free: int = 5,
        min_interval: float | None = None,
        max_interval: float | None = None,
        backoff_factor: float = BACKOFF_FACTOR,
        recover_after: int = RECOVER_AFTER,
        recover_factor: float = RECOVER_FACTOR,
        sleep=asyncio.sleep,
        clock=time.monotonic,
    ) -> None:
        self._interval = interval
        self._free = free
        self._min_interval = interval if min_interval is None else min_interval
        self._max_interval = interval if max_interval is None else max_interval
        self._adaptive = min_interval is not None or max_interval is not None
        self._backoff_factor = backoff_factor
        self._recover_after = recover_after
        self._recover_factor = recover_factor
        self._sleep = sleep
        self._clock = clock
        self._calls = 0
        self._clean = 0
        self._last: float | None = None
        self._seen_flood_epoch = _flood_epoch

    @property
    def interval(self) -> float:
        return self._interval

    def backoff(self, seconds: float = 0.0) -> None:
        """Multiplicatively widen the interval after a FloodWait."""
        if not self._adaptive:
            return
        bumped = max(self._interval * self._backoff_factor, float(seconds))
        self._interval = min(self._max_interval, max(self._min_interval, bumped))
        self._clean = 0

    def _sync_flood(self) -> bool:
        if self._seen_flood_epoch == _flood_epoch:
            return False
        self._seen_flood_epoch = _flood_epoch
        self.backoff(_last_flood_seconds)
        return True

    def _note_clean(self) -> None:
        if not self._adaptive:
            return
        self._clean += 1
        if self._clean >= self._recover_after:
            self._clean = 0
            self._interval = max(
                self._min_interval, self._interval * self._recover_factor
            )

    async def wait(self) -> None:
        self._sync_flood()
        self._calls += 1
        now = self._clock()
        start = now
        if self._calls > self._free and self._last is not None:
            start = max(now, self._last + self._interval)
        self._last = start
        if start > now:
            await self._sleep(start - now)
        if not self._sync_flood():
            self._note_clean()

    async def call[T](self, send: Callable[[], Awaitable[T]]) -> T:
        """Space ``send()`` and invoke it once.

        Short FloodWait retries live in one place: ``Client._call`` (for
        mutation-safe clients) or Telethon's ``flood_sleep_threshold`` (for
        read clients). Any flood observed during or escaping ``send()`` feeds
        back into adaptive pacing.
        """
        from tgcli.tg_errors import FLOOD_ERRORS

        await self.wait()
        try:
            result = await send()
        except FLOOD_ERRORS as flood:
            self.backoff(flood.seconds)
            self._seen_flood_epoch = _flood_epoch
            raise
        self._sync_flood()
        return result


async def paged[T](
    rows: AsyncIterable[T], page_size: int, pace: Pace | None = None
) -> AsyncIterator[T]:
    """Yield ``rows``, waiting before each further page.

    For the Telethon iterators that take no ``wait_time``: dialogs and
    participants. ``iter_messages`` takes ``wait_time`` instead.
    """
    pace = pace or Pace(PAGE_WAIT_S)
    seen = 0
    async for row in rows:
        yield row
        seen += 1
        if seen % page_size == 0:
            await pace.wait()


_cap_var: ContextVar[float | None] = ContextVar("tgcli_pace_cap", default=None)
_started_var: ContextVar[float] = ContextVar("tgcli_pace_started", default=0.0)


def reset(cap: float | None = None) -> None:
    """Start this invocation's `--max-runtime` clock; ``None`` is no cap."""
    _cap_var.set(cap)
    _started_var.set(time.monotonic())


def remaining() -> float | None:
    """Seconds left under `--max-runtime`, or ``None`` when no cap is set."""
    cap = _cap_var.get()
    if cap is None:
        return None
    return cap - (time.monotonic() - _started_var.get())


class CapReached(Exception):
    """`--max-runtime` ran out inside one step (a long download): the step
    kept what it had and the run stops as a normal wall-clock cap."""


def exhausted() -> bool:
    """Whether `--max-runtime` was set and has run out."""
    left = remaining()
    return left is not None and left <= 0
