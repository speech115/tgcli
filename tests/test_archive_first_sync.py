"""The first sync catches up a chat that was backfilled before it."""

from __future__ import annotations

from datetime import UTC, datetime

from telethon.tl import functions
from telethon.tl.types.updates import DifferenceEmpty, State

from tests.conftest import FakeClient, make_session_fake
from tests.fakes.archive import archive_dialog, archive_me, archive_msg, archive_user
from tests.fakes.clone import SAMPLE
from tgcli.archive import store as store_mod
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd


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


def test_a_message_between_backfill_and_the_first_sync_is_fetched(
    tmp_path, monkeypatch, capsys
):
    (tmp_path / "config.toml").write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    user = archive_user()

    class Client(FakeClient):
        async def __call__(self, request):
            if isinstance(request, functions.updates.GetStateRequest):
                return State(
                    pts=9,
                    qts=1,
                    date=datetime(2026, 1, 1, tzinfo=UTC),
                    seq=1,
                    unread_count=0,
                )
            if isinstance(request, functions.updates.GetDifferenceRequest):
                return DifferenceEmpty(date=datetime(2026, 1, 1, tzinfo=UTC), seq=1)
            raise AssertionError(f"unexpected {request!r}")

    dialog = archive_dialog(user)
    client = Client(
        me=archive_me(),
        entities={"@alice": user, 7: user},
        messages=[archive_msg(mid=mid, text=f"m{mid}") for mid in range(5, 0, -1)],
        dialogs=[dialog],
    )
    make_session_fake(monkeypatch, client)
    assert main(["archive", "init", "--json"]) == 0
    assert main(["archive", "backfill", "@alice", "--limit", "100", "--json"]) == 0
    assert _stored_ids(7) == [1, 2, 3, 4, 5]

    late = archive_msg(mid=6, text="posted before the first sync")
    client._messages.insert(0, late)
    dialog.message = late

    assert main(["archive", "sync", "--json"]) == 0
    capsys.readouterr()
    assert _stored_ids(7) == [1, 2, 3, 4, 5, 6]
