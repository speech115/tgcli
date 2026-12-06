"""`tgcli.pace`: spacing for one loop's requests, and the `--max-runtime` cap."""

from __future__ import annotations

import asyncio

import pytest
from hypothesis import given, settings, strategies as st
from telethon import errors as telethon_errors

from tgcli import pace
from tgcli.pace import Pace

DETERMINISTIC = settings(max_examples=200, derandomize=True)


class Clock:
    """Fake time: a sleep advances it, and so does the caller between calls."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


async def _let_through(interval, free, gaps) -> tuple[list[float], list[float], Clock]:
    """Call `wait()` once per gap; return when each call arrived and left."""
    time = Clock()
    spacing = Pace(interval, free=free, sleep=time.sleep, clock=time.clock)
    arrived, left = [], []
    for gap in gaps:
        time.now += gap
        arrived.append(time.now)
        await spacing.wait()
        left.append(time.now)
    return arrived, left, time


@DETERMINISTIC
@given(
    interval=st.floats(min_value=0.1, max_value=30),
    free=st.integers(min_value=0, max_value=8),
    gaps=st.lists(st.floats(min_value=0, max_value=60), min_size=1, max_size=40),
)
def test_calls_past_the_free_ones_start_at_least_an_interval_apart(
    interval, free, gaps
):
    arrived, left, time = asyncio.run(_let_through(interval, free, gaps))

    assert left[: max(free, 1)] == arrived[: max(free, 1)], "a free call waited"
    for index in range(max(free, 1), len(left)):
        assert left[index] - left[index - 1] >= interval - 1e-9
    assert all(wait <= interval + 1e-9 for wait in time.sleeps)


async def _rows(count):
    for index in range(count):
        yield index


async def test_paged_by_default_lets_the_first_pages_through(pace_clock):
    rows = [row async for row in pace.paged(_rows(700), 100)]

    assert len(rows) == 700
    assert pace_clock.sleeps == [pace.PAGE_WAIT_S, pace.PAGE_WAIT_S]


class Sender:
    """A ``send`` that raises one flood per entry of ``floods``, then answers."""

    def __init__(self, *floods):
        self.floods = list(floods)
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        if self.floods:
            raise self.floods.pop(0)
        return "sent"


def _flood(seconds, premium=False):
    kind = (
        telethon_errors.FloodPremiumWaitError
        if premium
        else telethon_errors.FloodWaitError
    )
    return kind(request=None, capture=seconds)


async def test_call_does_not_retry_short_floods():
    """Short FloodWait retries live in Client._call, not in Pace.call."""
    time = Clock()
    send = Sender(_flood(5))

    with pytest.raises(telethon_errors.FloodWaitError):
        await Pace(3.0, sleep=time.sleep, clock=time.clock).call(send)

    assert send.calls == 1
    assert time.sleeps == []


async def test_adaptive_pace_backs_off_on_flood_and_recovers_after_clean_calls():
    time = Clock()
    spacing = Pace(
        0.5,
        free=0,
        min_interval=0.25,
        max_interval=4.0,
        recover_after=4,
        recover_factor=0.5,
        sleep=time.sleep,
        clock=time.clock,
    )

    await spacing.wait()
    pace.record_flood(2)
    await spacing.wait()

    assert spacing.interval == 2.0
    assert time.sleeps == [2.0]

    for _ in range(4):
        await spacing.wait()
    assert spacing.interval == 1.0

    for _ in range(8):
        await spacing.wait()
    assert spacing.interval == 0.25


async def test_adaptive_pace_backs_off_when_send_raises_flood():
    time = Clock()
    spacing = Pace(
        0.5,
        free=0,
        min_interval=0.25,
        max_interval=3.0,
        sleep=time.sleep,
        clock=time.clock,
    )
    send = Sender(_flood(10))

    with pytest.raises(telethon_errors.FloodWaitError):
        await spacing.call(send)

    assert spacing.interval == 3.0


async def test_adaptive_pace_reacts_to_flood_retried_inside_client():
    time = Clock()
    spacing = Pace(
        0.5,
        free=0,
        min_interval=0.25,
        max_interval=6.0,
        sleep=time.sleep,
        clock=time.clock,
    )

    async def retried_send():
        pace.record_flood(3)
        return "ok"

    assert await spacing.call(retried_send) == "ok"
    assert spacing.interval == 3.0
    await spacing.wait()
    assert time.sleeps == [3.0]
