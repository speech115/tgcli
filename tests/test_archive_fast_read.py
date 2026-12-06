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
