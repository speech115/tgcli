"""Differential oracle (`tg clone verify`) tests and live-proven MTProto contracts."""

from __future__ import annotations

import json

import pytest
from telethon.tl import types

from tests.conftest import make_session_fake
from tests.fakes.clone import SAMPLE, CloneSyncClient, message, seed_clone
from tgcli.cli import main
from tgcli.clone import capabilities, fidelity, legs, state, transport


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))


class VerifyClient(CloneSyncClient):
    """Fake serving independent histories for both source and destination peers."""

    def __init__(self, source_msgs, dest_msgs):
        super().__init__(source_msgs)
        self.dest_msgs = list(dest_msgs)
        self.destination.title = "[Clone] Source channel"

    async def iter_messages(
        self, entity, *, min_id=0, limit=None, reverse=False, wait_time=None
    ):
        pool = self.messages if entity is self.source else self.dest_msgs
        ordered = sorted(pool, key=lambda m: m.id, reverse=not reverse)
        if limit is not None:
            ordered = ordered[:limit]
        for item in ordered:
            yield item


def test_clone_verify_passes_on_matching_clone_with_split_caption(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    clone_state.record_mapping(2, 20)
    clone_state.record_mapping(3, 21)
    clone_state.record_caption_rest(3, 22)
    clone_state.cursor = 3
    state.save(clone_state)

    photo = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7))
    src = [
        message(2, message="hello world"),
        message(3, media=photo, message="part one\npart two"),
    ]
    dst = [
        message(20, chat=999, message="hello world"),
        message(21, chat=999, media=photo, message="part one"),
        message(22, chat=999, message="part two"),
    ]
    make_session_fake(monkeypatch, VerifyClient(src, dst))

    assert main(["clone", "verify", "@source", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["checked_posts"] == 2
    assert report["missing"] == []
    assert report["unexpected"] == []
    assert report["mismatches"] == []
    assert report["metadata"]["title_ok"] is True


def test_clone_verify_fails_closed_on_missing_and_mismatched_messages(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    clone_state.record_mapping(2, 20)
    clone_state.cursor = 3
    state.save(clone_state)

    src = [
        message(2, message="original text"),
        message(3, message="never copied"),
    ]
    dst = [
        message(20, chat=999, message="corrupted text"),
        message(25, chat=999, message="stray message"),
    ]
    make_session_fake(monkeypatch, VerifyClient(src, dst))

    assert main(["clone", "verify", "@source", "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert [m["source_id"] for m in report["missing"]] == [3]
    assert [u["dest_id"] for u in report["unexpected"]] == [25]
    assert report["mismatches"][0]["field"] == "text"


def test_mtproto_contract_broadcast_reply_never_uses_forward_mode():
    """Live-proven on Telegram LAYER 233: ForwardMessagesRequest silently drops
    reply_to in broadcast channels, so mapped replies must route to reupload."""
    clone_state = state.CloneState.new(
        account_user_id=1, source_peer_id=123, source_title="Open"
    )
    clone_state.record_mapping(1, 10)
    leg = legs.posts(clone_state)
    reply_msg = message(
        2, message="reply", reply_to=types.MessageReplyHeader(reply_to_msg_id=1)
    )
    source = type("S", (), {"id": 123, "noforwards": False})()

    plan = transport.decide([reply_msg], leg, source)
    assert plan.mode == "reuploaded"
    assert plan.reply_to is not None


def test_mtproto_contract_todo_snapshots_and_inline_media_builds():
    """Live-proven on Telegram LAYER 233: InputMediaTodo raises MediaInvalidError
    in broadcast channels (must snapshot), while Geo/Venue/Contact/Dice/WebPage
    send natively."""
    todo_msg = message(
        2,
        media=types.MessageMediaToDo(
            todo=types.TodoList(
                title=types.TextWithEntities(text="List", entities=[]), list=[]
            )
        ),
    )
    assert fidelity.supports(todo_msg) is True

    geo = types.MessageMediaGeo(geo=types.GeoPoint(long=37.6, lat=55.7, access_hash=1))
    assert isinstance(fidelity.inline_input_media(geo), types.InputMediaGeoPoint)

    dice = types.MessageMediaDice(value=5, emoticon="\U0001f3b2")
    assert isinstance(fidelity.inline_input_media(dice), types.InputMediaDice)


def test_mtproto_contract_tier_limits_match_live_probe():
    """Live-proven via help.getConfig / help.getAppConfig on main (Premium) and
    teamsyncsage (non-Premium) on 2026-12-06."""
    prem = capabilities.AccountCapabilities.from_me(
        type("Me", (), {"id": 1, "premium": True})()
    )
    free = capabilities.AccountCapabilities.from_me(
        type("Me", (), {"id": 2, "premium": False})()
    )
    assert (prem.caption_limit, prem.message_limit, prem.max_file_parts) == (
        4096,
        8192,
        8000,
    )
    assert (free.caption_limit, free.message_limit, free.max_file_parts) == (
        1024,
        4096,
        4000,
    )
    assert prem.forwarded_count_max == 100
    assert free.forwarded_count_max == 100
