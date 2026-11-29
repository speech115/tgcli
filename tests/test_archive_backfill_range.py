"""An edit of an old message must not move a chat's backfill position."""

from __future__ import annotations

from datetime import UTC, datetime

from telethon.tl import functions
from telethon.tl.functions.updates import GetDifferenceRequest
from telethon.tl.types import PeerUser, UpdateEditMessage
from telethon.tl.types.updates import Difference, State

from tests.conftest import FakeClient, make_session_fake
from tests.fakes.archive import archive_me, archive_msg, archive_user
from tests.fakes.clone import SAMPLE
from tgcli.archive import store as store_mod
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd


def _state(pts):
    return State(
        pts=pts, qts=1, date=datetime(2026, 1, 1, tzinfo=UTC), seq=1, unread_count=0
    )


def _stored_ids(peer_id: int) -> list[int]:
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        rows = conn.execute(
            "SELECT message_id FROM messages WHERE peer_id = ? ORDER BY message_id",
            (peer_id,),
        ).fetchall()
    finally:
        conn.close()
    return [int(row[0]) for row in rows]


def test_edit_of_an_unfetched_old_message_leaves_no_hole_in_backfill(
    tmp_path, monkeypatch, capsys
):
    (tmp_path / "config.toml").write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    user = archive_user()
    edited = archive_msg(
        mid=2,
        text="edited",
        peer=PeerUser(7),
        edit_date=datetime(2026, 1, 3, tzinfo=UTC),
    )

    class Client(FakeClient):
        async def __call__(self, request):
            if isinstance(request, GetDifferenceRequest):
                return Difference(
                    new_messages=[],
                    new_encrypted_messages=[],
                    other_updates=[
                        UpdateEditMessage(message=edited, pts=6, pts_count=1)
                    ],
                    chats=[],
                    users=[user],
                    state=_state(6),
                )
            if isinstance(request, functions.updates.GetStateRequest):
                return _state(5)
            raise AssertionError(f"unexpected {request!r}")

    client = Client(
        me=archive_me(),
        entities={"@alice": user, 7: user},
        messages=[archive_msg(mid=mid, text=f"m{mid}") for mid in range(10, 0, -1)],
    )
    make_session_fake(monkeypatch, client)
    assert main(["archive", "init", "--json"]) == 0
    assert main(["archive", "backfill", "@alice", "--limit", "3", "--json"]) == 0
    assert _stored_ids(7) == [8, 9, 10]

    assert main(["archive", "sync", "--json"]) == 0
    assert _stored_ids(7) == [2, 8, 9, 10]

    assert main(["archive", "backfill", "@alice", "--limit", "100", "--json"]) == 0
    capsys.readouterr()
    assert _stored_ids(7) == list(range(1, 11))
