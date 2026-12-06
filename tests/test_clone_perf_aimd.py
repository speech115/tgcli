"""Tests for PR 2: cost-weighted finish-to-start AIMD, batch anchors, and random_ids."""

from __future__ import annotations

import asyncio

import pytest
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    SAMPLE,
    CloneCommentsClient,
    CloneSyncClient,
    anchor,
    message,
    seed_clone,
)
from tgcli import pace
from tgcli.cli import main
from tgcli.clone import journal, legs, reupload, state


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.mark.asyncio
async def test_pace_finish_to_start_waits_full_interval_after_slept_flood():
    clock = FakeClock()
    spacing = pace.Pace(
        0.5,
        free=0,
        min_interval=0.3,
        max_interval=15.0,
        bucket="forward",
        sleep=clock.sleep,
        clock=clock.clock,
    )

    async def slept_flood_send():
        clock.now += 22.0
        pace.record_flood(22, bucket="forward")
        return "ok"

    await spacing.call(slept_flood_send, weight=50)
    assert spacing.interval == 15.0
    await spacing.call(lambda: asyncio.sleep(0), weight=1)
    assert clock.sleeps == [15.0]


@pytest.mark.asyncio
async def test_pace_per_bucket_flood_does_not_throttle_other_buckets():
    clock = FakeClock()
    forward_pace = pace.Pace(
        0.5,
        free=0,
        min_interval=0.3,
        max_interval=10.0,
        bucket="forward",
        sleep=clock.sleep,
        clock=clock.clock,
    )
    send_pace = pace.Pace(
        0.5,
        free=0,
        min_interval=0.3,
        max_interval=10.0,
        bucket="send",
        sleep=clock.sleep,
        clock=clock.clock,
    )

    pace.record_flood(8, bucket="read")
    await forward_pace.wait()
    await send_pace.wait()

    assert forward_pace.interval == 0.5
    assert send_pace.interval == 0.5


@pytest.mark.asyncio
async def test_pace_cost_weighted_and_hourly_budget_throttles_heavy_batches():
    clock = FakeClock()
    spacing = pace.Pace(
        0.5,
        free=0,
        min_interval=0.3,
        max_interval=15.0,
        per_item_interval=0.1,
        hourly_budget=100,
        sleep=clock.sleep,
        clock=clock.clock,
    )

    await spacing.wait(weight=60)
    await spacing.wait(weight=40)
    assert clock.sleeps == [6.0]

    await spacing.wait(weight=50)
    assert clock.sleeps[-1] >= 3590.0


def test_pace_interval_persists_across_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    first = pace.Pace(
        0.5,
        min_interval=0.3,
        max_interval=15.0,
        bucket="forward",
        account_alias="main",
    )
    first.backoff(9.0)
    assert first.interval == 9.0

    second = pace.Pace(
        0.5,
        min_interval=0.3,
        max_interval=15.0,
        bucket="forward",
        account_alias="main",
    )
    assert second.interval == 9.0


def test_send_intents_persist_random_ids_and_validate_on_load(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    clone_state = seed_clone()
    leg = legs.posts(clone_state)
    journal.begin(clone_state, leg, "batch", [2, 3], random_ids=[111, 222])

    loaded = state.load(clone_state.clone_id)
    assert loaded is not None
    assert loaded.send_intents["posts"] == {
        "kind": "batch",
        "sources": [2, 3],
        "random_ids": [111, 222],
    }


def test_forwards_coalesce_across_service_messages(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    clone_state = seed_clone()
    client = CloneSyncClient(
        [
            message(2, message="one"),
            message(
                3,
                action=types.MessageActionChatEditTitle(title="renamed"),
            ),
            message(4, message="two"),
        ]
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    forwards = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.ForwardMessagesRequest)
    ]
    assert len(forwards) == 1
    assert forwards[0].id == [2, 4]
    assert state.load(clone_state.clone_id).cursor == 4


def test_batch_anchor_indexing_skips_get_discussion_message(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    clone_state = seed_clone()
    clone_state.comments = state.Comments.ENABLED
    clone_state.discussion_source_peer_id = 55
    clone_state.discussion_destination_peer_id = 888
    clone_state.discussion_linked = True
    state.save(clone_state)

    class AutoAnchorClient(CloneCommentsClient):
        async def __call__(self, request):
            res = await super().__call__(request)
            if isinstance(request, functions.messages.ForwardMessagesRequest):
                for upd in res.updates:
                    if isinstance(upd, types.UpdateMessageID):
                        self.group_last_id += 1
                        self.anchor_ids[upd.id] = self.group_last_id
            return res

    client = AutoAnchorClient(
        [message(2, message="post 2")],
        [
            anchor(10, 2, source_channel_id=123, chat=55),
            message(
                11,
                chat=55,
                message="comment 11",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=10),
            ),
        ],
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    disc_reqs = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.GetDiscussionMessageRequest)
    ]
    assert disc_reqs == []


def test_clear_batch_cache_preserves_other_prefetched_files(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    clone_state = seed_clone()
    cache = reupload.ensure_cache_dir(clone_state)
    (cache / "src-2").write_bytes(b"a")
    (cache / "src-2.done").write_text("")
    (cache / "src-3").write_bytes(b"b")
    (cache / "src-3.done").write_text("")

    reupload.clear_batch_cache(clone_state, [2])

    assert not (cache / "src-2").exists()
    assert not (cache / "src-2.done").exists()
    assert (cache / "src-3").exists()
    assert (cache / "src-3.done").exists()
