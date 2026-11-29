"""Exhaustive single-fault sweep of `tg clone sync`, on the real code.

For a scenario (a fake Telegram plus a seeded clone), ``sweep`` first runs the
real ``tg clone sync`` cleanly and records what the destination received: the
oracle. It then replays the scenario once for every (request, fault) pair: the
n-th request the run makes to Telegram fails in each way a request can fail,
and clean runs follow until one exits 0. The property is the one the clone
exists for:

    After any single fault, clean runs alone bring the destination to exactly
    the oracle's content: nothing lost, nothing sent twice, no manual repair.

Every pair that breaks it is returned with the request it hit.
"""

from __future__ import annotations

import contextlib
import functools
import io
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes import clone_faults, clone_world
from tests.fakes.clone import SAMPLE, message
from tgcli import pace
from tgcli.cli import main
from tgcli.clone import legs, state

SENDS = (
    functions.messages.ForwardMessagesRequest,
    functions.messages.SendMessageRequest,
    functions.messages.SendMediaRequest,
    functions.messages.SendMultiMediaRequest,
    functions.messages.CreateForumTopicRequest,
)
BEFORE = ("flood", "server", "kill")
AFTER = ("lost", "kill_after")


class Killed(BaseException):
    """The process died: no handler of the code under test runs."""


def _content(request) -> list[tuple]:
    """What a landed request put into the destination, by content."""
    peer = getattr(request, "peer", None) or getattr(request, "to_peer", None)
    chat = getattr(peer, "id", None)
    if isinstance(request, functions.messages.ForwardMessagesRequest):
        return [(chat, "forward", source_id) for source_id in request.id]
    if isinstance(request, functions.messages.SendMultiMediaRequest):
        return [(chat, "media", item.message) for item in request.multi_media]
    if isinstance(request, functions.messages.CreateForumTopicRequest):
        return [(chat, "topic", request.title)]
    kind = "media" if hasattr(request, "media") else "text"
    return [(chat, kind, request.message)]


def faulty(base: type) -> type:
    """``base`` with a fault plan: its ``fault[0]``-th request to Telegram
    fails as ``fault[1]`` says, and every landed send is recorded."""

    class Faulty(base):
        fault: tuple[int, str] | None = None
        operations = 0
        log: list[str]
        landed: Counter

        def _tick(self, what: str, *, send: bool = False) -> str | None:
            index, self.operations = self.operations, self.operations + 1
            self.log.append(("send " if send else "") + what)
            if self.fault is None or self.fault[0] != index:
                return None
            kind = self.fault[1]
            if kind == "flood":
                raise telethon_errors.FloodWaitError(request=None, capture=60)
            if kind == "server":
                raise telethon_errors.ServerError(
                    request=None, message="INTERNAL", code=500
                )
            if kind == "kill":
                raise Killed
            return kind

        async def get_entity(self, ref):
            self._tick("get_entity")
            return await super().get_entity(ref)

        async def get_messages(self, entity, **kwargs):
            self._tick("get_messages")
            return await super().get_messages(entity, **kwargs)

        async def iter_messages(self, entity, **kwargs):
            async for item in super().iter_messages(entity, **kwargs):
                self._tick(f"history #{item.id}")
                yield item

        async def __call__(self, request):
            send = isinstance(request, SENDS)
            after = self._tick(type(request).__name__, send=send)
            response = await super().__call__(request)
            if send:
                self.landed.update(_content(request))
            if after == "lost":
                raise ConnectionError("connection lost after Telegram ran the request")
            if after == "kill_after":
                raise Killed
            return response

    return Faulty


@dataclass(frozen=True)
class Scenario:
    """``make`` seeds the clone state and returns the (faulty) client;
    ``facts`` adds what else of the outcome a fault must not change."""

    name: str
    make: Callable[[], object]
    window: int | None = None
    facts: Callable[[object], object] = lambda client: None


class _World(clone_world.WorldClient):
    """A world whose discussion group shows the copies that landed in it."""

    async def __call__(self, request):
        response = await super().__call__(request)
        peer = getattr(request, "peer", None) or getattr(request, "to_peer", None)
        if isinstance(request, clone_world.SENDS) and peer is self.destination_group:
            assigned = {
                update.random_id: update.id
                for update in response.updates
                if isinstance(update, types.UpdateMessageID)
            }
            for source_id, random_id in clone_world._sources(request):
                self.group_tail[assigned[random_id]] = message(
                    assigned[random_id],
                    chat=self.destination_group,
                    message=clone_world._text(source_id),
                )
        return response


_FaultyWorld = faulty(_World)


def world_scenario(world: clone_world.World) -> Scenario:
    """A generated channel with comments (``clone_world.worlds()``); beyond
    content, a fault must not change which copies are recorded or where each
    reply points."""

    def make():
        seeded, plain = clone_world.build(world)
        client = _FaultyWorld(plain.messages, plain.comments)
        client.destination_last_id = plain.destination_last_id
        client.group_last_id = plain.group_last_id
        client.anchor_ids = plain.anchor_ids
        client.copies = dict(plain.copies)
        client.clone_id = seeded.clone_id
        return client

    def facts(client):
        saved = state.load(client.clone_id)
        recorded = {("channel", s, d) for s, d in saved.id_map.items()} | {
            ("group", s, d) for s, d in saved.discussion_id_map.items()
        }
        return (
            sorted(saved.id_map),
            sorted(saved.discussion_id_map),
            clone_faults.shape(client, recorded),
        )

    name = f"{len(world.posts)} posts, {len(world.comments)} comments"
    return Scenario(name, make, window=world.window, facts=facts)


@dataclass(frozen=True)
class Counterexample:
    scenario: str
    request: int
    what: str
    fault: str
    outcome: str


class _Env:
    """One isolated state root, a clock, and a client routed into `tg`."""

    def __init__(self, scenario: Scenario):
        self.patch = pytest.MonkeyPatch()
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        (root / "config.toml").write_text(SAMPLE)
        self.patch.setenv("TGCLI_CONFIG", str(root / "config.toml"))
        self.patch.setenv("TGCLI_STATE_DIR", str(root / "state"))
        self.patch.delenv("TGCLI_READONLY", raising=False)
        self.now = datetime.now(UTC)
        self.patch.setattr(state, "_now", lambda: self.now)
        clock = [0.0]

        async def sleep(seconds: float) -> None:
            clock[0] += seconds

        self.patch.setattr(
            pace,
            "Pace",
            functools.partial(pace.Pace, sleep=sleep, clock=lambda: clock[0]),
        )
        if scenario.window is not None:
            self.patch.setattr(legs, "WINDOW", scenario.window)
        self.client = scenario.make()
        self.client.log = []
        self.client.landed = Counter()
        make_session_fake(self.patch, self.client)

    def run(self, fault=None) -> tuple[int | None, str]:
        self.client.fault = fault
        self.client.operations = 0
        self.client.log = []
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            try:
                code = main(["clone", "sync", "@source", "--json"])
            except Killed:
                code = None
            except BaseExceptionGroup as group:
                if group.subgroup(Killed) is None:
                    raise
                code = None
        self.now += timedelta(hours=1)
        return code, err.getvalue()

    def close(self) -> None:
        self.patch.undo()
        self.directory.cleanup()


def _faults(log: list[str]):
    for index, what in enumerate(log):
        for kind in BEFORE + (AFTER if what.startswith("send ") else ()):
            yield index, what, kind


def sweep(
    scenario: Scenario, *, depth: int = 1, clean_runs: int = 4
) -> tuple[int, list]:
    """Fail every request of the run in every way (and, at ``depth`` 2,
    every request of the run after it too). Returns (cases tried,
    counterexamples)."""
    env = _Env(scenario)
    try:
        code, err = env.run()
        assert code == 0, err
        oracle = Counter(env.client.landed), scenario.facts(env.client)
        log = list(env.client.log)
    finally:
        env.close()
    found: list[Counterexample] = []
    tried = 0

    def judge(env: _Env, label: tuple) -> None:
        nonlocal tried
        tried += 1
        code, err = None, ""
        for _ in range(clean_runs):
            code, err = env.run()
            if code == 0:
                break
        landed = Counter(env.client.landed)
        outcome = None
        if code != 0:
            outcome = f"clean runs keep failing: exit {code}: {err.strip()[-160:]}"
        elif landed != oracle[0]:
            lost = sorted((oracle[0] - landed).elements(), key=repr)
            twice = sorted((landed - oracle[0]).elements(), key=repr)
            outcome = f"lost {lost} sent twice {twice}"
        elif scenario.facts(env.client) != oracle[1]:
            outcome = "copies differ from the clean run's (reply placement)"
        if outcome:
            found.append(Counterexample(scenario.name, *label, outcome))

    for index, what, kind in _faults(log):
        env = _Env(scenario)
        try:
            env.run((index, kind))
            second = list(env.client.log)
            judge(env, (index, what, kind))
        finally:
            env.close()
        if depth < 2:
            continue
        env = _Env(scenario)
        try:
            env.run((index, kind))
            env.run()
            second = list(env.client.log)
        finally:
            env.close()
        for index2, what2, kind2 in _faults(second):
            env = _Env(scenario)
            try:
                env.run((index, kind))
                env.run((index2, kind2))
                judge(env, (index, f"{what} then #{index2} {what2}", f"{kind}+{kind2}"))
            finally:
                env.close()
    return tried, found
