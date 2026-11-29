"""A sync cut short by a flood or a lost connection keeps the slices it read."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types
from telethon.tl.types.updates import DifferenceEmpty, DifferenceSlice, State

from tests.conftest import FakeClient, make_session_fake
from tests.fakes.archive import archive_dialog, archive_me, archive_msg, archive_user
from tests.fakes.clone import SAMPLE
from tgcli.archive import store as store_mod
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd

DAY = datetime(2026, 1, 1, tzinfo=UTC)


def _state(pts: int) -> State:
    return State(pts=pts, qts=1, date=DAY, seq=1, unread_count=0)


def _text(peer_id: int, message_id: int) -> str:
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        row = conn.execute(
            "SELECT text FROM messages WHERE peer_id = ? AND message_id = ?",
            (peer_id, message_id),
        ).fetchone()
    finally:
        conn.close()
    return str(row[0])


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (telethon_errors.FloodWaitError(request=None, capture=40), 5),
        (ConnectionError("connection lost"), 1),
    ],
    ids=["flood", "offline"],
)
def test_an_edit_read_before_a_failure_is_stored_and_not_read_again(
    tmp_path, monkeypatch, capsys, failure, code
):
    (tmp_path / "config.toml").write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    user = archive_user()
    asked: list[int] = []
    answers: dict[int, object] = {}

    class Client(FakeClient):
        async def __call__(self, request):
            if isinstance(request, functions.updates.GetStateRequest):
                return _state(9)
            assert isinstance(request, functions.updates.GetDifferenceRequest)
            asked.append(request.pts)
            answer = answers.get(request.pts)
            if isinstance(answer, Exception):
                raise answer
            return answer or DifferenceEmpty(date=DAY, seq=1)

    client = Client(
        me=archive_me(),
        entities={"@alice": user, 7: user},
        messages=[archive_msg(mid=mid, text=f"m{mid}") for mid in range(3, 0, -1)],
        dialogs=[archive_dialog(user)],
    )
    make_session_fake(monkeypatch, client)
    assert main(["archive", "init", "--json"]) == 0
    assert main(["archive", "backfill", "@alice", "--limit", "100", "--json"]) == 0
    assert main(["archive", "sync", "--json"]) == 0

    edited = archive_msg(mid=2, text="m2 edited", edit_date=DAY)
    answers[9] = DifferenceSlice(
        new_messages=[],
        new_encrypted_messages=[],
        other_updates=[types.UpdateEditMessage(message=edited, pts=10, pts_count=1)],
        chats=[],
        users=[user],
        intermediate_state=_state(10),
    )
    answers[10] = failure
    asked.clear()
    assert main(["archive", "sync", "--json"]) == code
    assert asked == [9, 10]
    assert _text(7, 2) == "m2 edited"

    answers.clear()
    asked.clear()
    assert main(["archive", "sync", "--json"]) == 0
    capsys.readouterr()
    assert asked == [10]
