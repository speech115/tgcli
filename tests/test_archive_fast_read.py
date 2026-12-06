"""Archive-first fast path tests for `tg read` and `tg search`."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from tests.conftest import make_session_fake
from tests.fakes.archive import (
    archive_client,
    archive_msg,
    archive_user,
    block_telegram_session,
    seed_search_corpus,
)
from tgcli.archive import store as store_mod
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""


def _seed_fresh_archive(tmp_path, monkeypatch, *, age_seconds: int = 5):
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        synced_at = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
        with conn:
            store_mod.upsert_sync_state(
                conn,
                7,
                oldest_id=1,
                newest_id=2,
                more=False,
                kind="user",
                title="Alice",
                username="alice",
                chat_ref="@alice",
            )
            conn.execute(
                "INSERT OR REPLACE INTO account_sync (id, last_sync_at, gap_json) "
                "VALUES (1, ?, NULL)",
                (synced_at,),
            )
    finally:
        conn.close()


def test_read_uses_fresh_archive_without_opening_telegram(
    tmp_path, monkeypatch, capsys
):
    _seed_fresh_archive(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    block_telegram_session(monkeypatch)

    assert main(["--json", "read", "@alice", "--limit", "5"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "archive"
    assert payload["dialog"]["id"] == 7
    assert [m["id"] for m in payload["messages"]] == [2, 1]
    assert payload["page"] == {"oldest_id": 1, "newest_id": 2}


def test_read_live_flag_bypasses_fresh_archive(tmp_path, monkeypatch, capsys):
    _seed_fresh_archive(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    user = archive_user()
    client = archive_client(
        entities={"@alice": user, 7: user},
        messages=[archive_msg(mid=2, text="live")],
    )
    make_session_fake(monkeypatch, client)

    assert main(["--json", "read", "@alice", "--limit", "5", "--live"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "source" not in payload
    assert client.iter_messages_calls


def test_read_stale_archive_falls_back_to_telegram(tmp_path, monkeypatch, capsys):
    _seed_fresh_archive(tmp_path, monkeypatch, age_seconds=600)
    capsys.readouterr()
    user = archive_user()
    client = archive_client(
        entities={"@alice": user, 7: user},
        messages=[archive_msg(mid=2, text="live")],
    )
    make_session_fake(monkeypatch, client)

    assert main(["--json", "read", "@alice", "--limit", "5"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "source" not in payload
    assert client.iter_messages_calls


def test_search_uses_fresh_complete_archive_without_opening_telegram(
    tmp_path, monkeypatch, capsys
):
    _seed_fresh_archive(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    block_telegram_session(monkeypatch)

    assert main(["--json", "search", "@alice", "елка"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "archive"
    assert [m["id"] for m in payload["messages"]] == [1]
    assert payload["more"] is False


def test_dialogs_populates_cache_and_subsequent_call_answers_from_archive(
    tmp_path, monkeypatch, capsys
):
    from tests.fakes.archive import archive_dialog

    _seed_fresh_archive(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    alice = archive_user(user_id=7, username="alice", first="Alice")
    dlg = archive_dialog(alice)
    dlg.unread_count = 2
    client = archive_client(dialogs=[dlg])
    make_session_fake(monkeypatch, client)

    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert "source" not in first
    assert len(first["dialogs"]) == 1
    assert first["dialogs"][0]["id"] == 7

    block_telegram_session(monkeypatch)
    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    cached = json.loads(capsys.readouterr().out)
    assert cached["source"] == "archive"
    assert cached["more"] is False
    assert cached["dialogs"][0]["id"] == 7
    assert cached["dialogs"][0]["unread"] == 2

    make_session_fake(monkeypatch, client)
    assert main(["--json", "dialogs", "--limit", "10", "--live"]) == 0
    live = json.loads(capsys.readouterr().out)
    assert "source" not in live

    assert main(["--json", "dialogs", "--limit", "10", "--unread-only"]) == 0
    unread = json.loads(capsys.readouterr().out)
    assert "source" not in unread


def test_live_push_updates_cached_dialog_timestamp_and_unread(
    tmp_path, monkeypatch, capsys
):
    from telethon.tl import types

    from tests.fakes.archive import archive_dialog
    from tgcli.archive import changes_cursor, live_push
    from tgcli.archive.changes_cursor import ChangesCursor

    _seed_fresh_archive(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    alice = archive_user(user_id=7, username="alice", first="Alice")
    make_session_fake(monkeypatch, archive_client(dialogs=[archive_dialog(alice)]))
    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    capsys.readouterr()

    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        cursor = ChangesCursor(pts=9, qts=1, date=1_735_689_600, seq=1)
        store_mod.write_account_sync(conn, changes_cursor=changes_cursor.encode(cursor))
        conn.commit()
    finally:
        conn.close()

    newer = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    msg = types.Message(
        id=99,
        peer_id=types.PeerUser(7),
        date=newer,
        message="fresh push",
        out=False,
    )
    outcome = live_push.apply_push(
        "main", types.UpdateNewMessage(message=msg, pts=10, pts_count=1), frozenset()
    )
    assert outcome == "applied"

    block_telegram_session(monkeypatch)
    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    cached = json.loads(capsys.readouterr().out)
    assert cached["source"] == "archive"
    assert cached["dialogs"][0]["last_message_at"] == newer.isoformat()
    assert cached["dialogs"][0]["unread"] == 1


def test_live_listener_keeps_archive_and_dialogs_fresh_beyond_120s(
    tmp_path, monkeypatch, capsys
):
    from tests.fakes.archive import archive_dialog
    from tgcli import keep

    _seed_fresh_archive(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    alice = archive_user(user_id=7, username="alice", first="Alice")
    make_session_fake(monkeypatch, archive_client(dialogs=[archive_dialog(alice)]))
    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    capsys.readouterr()

    stale_iso = (datetime.now(UTC) - timedelta(seconds=600)).isoformat()
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            conn.execute(
                "UPDATE account_sync SET last_sync_at = ? WHERE id = 1", (stale_iso,)
            )
            conn.execute(
                "UPDATE dialogs_cache_meta SET updated_at = ? WHERE id = 1",
                (stale_iso,),
            )
    finally:
        conn.close()

    monkeypatch.setattr(keep, "listener_alive", lambda name: True, raising=False)
    block_telegram_session(monkeypatch)

    assert main(["--json", "read", "@alice", "--limit", "5"]) == 0
    read_payload = json.loads(capsys.readouterr().out)
    assert read_payload["source"] == "archive"
    assert [m["id"] for m in read_payload["messages"]] == [2, 1]

    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    dialogs_payload = json.loads(capsys.readouterr().out)
    assert dialogs_payload["source"] == "archive"
    assert dialogs_payload["dialogs"][0]["id"] == 7


def test_short_message_push_writes_archive_and_read_inbox_clears_unread(
    tmp_path, monkeypatch, capsys
):
    from telethon.tl import types

    from tests.fakes.archive import archive_dialog
    from tgcli.archive import changes_cursor, live_push
    from tgcli.archive.changes_cursor import ChangesCursor

    _seed_fresh_archive(tmp_path, monkeypatch, age_seconds=5)
    capsys.readouterr()
    alice = archive_user(user_id=7, username="alice", first="Alice")
    make_session_fake(monkeypatch, archive_client(dialogs=[archive_dialog(alice)]))
    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    capsys.readouterr()

    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        cursor = ChangesCursor(pts=19, qts=1, date=1_735_689_600, seq=1)
        store_mod.write_account_sync(conn, changes_cursor=changes_cursor.encode(cursor))
        conn.commit()
    finally:
        conn.close()

    newer = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    short = types.UpdateShortMessage(
        id=101,
        user_id=7,
        message="short dm push",
        pts=20,
        pts_count=1,
        date=newer,
        out=False,
    )
    assert live_push.apply_push("main", short, frozenset()) == "applied"

    read_upd = types.UpdateReadHistoryInbox(
        peer=types.PeerUser(7),
        max_id=101,
        still_unread_count=0,
        pts=21,
        pts_count=1,
    )
    assert live_push.apply_push("main", read_upd, frozenset()) == "applied"

    block_telegram_session(monkeypatch)
    assert main(["--json", "read", "@alice", "--limit", "5"]) == 0
    read_payload = json.loads(capsys.readouterr().out)
    assert read_payload["source"] == "archive"
    assert read_payload["messages"][0]["id"] == 101
    assert read_payload["messages"][0]["text"] == "short dm push"

    assert main(["--json", "dialogs", "--limit", "10"]) == 0
    dialogs_payload = json.loads(capsys.readouterr().out)
    assert dialogs_payload["source"] == "archive"
    assert dialogs_payload["dialogs"][0]["unread"] == 0
