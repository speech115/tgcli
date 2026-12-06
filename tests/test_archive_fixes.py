"""Regression tests for archive FTS5 quoting, 'me' resolution, and fast_read bugs."""

from __future__ import annotations

import datetime as dt
import json

from tests.fakes.archive import seed_search_corpus
from tgcli import cli
from tgcli.archive import dialogs_cache, fast_read, store as store_mod
from tgcli.commands import archive as archive_cmd


def _fresh_sync(conn, *, pending_catchups: list[int] | None = None) -> None:
    now = dt.datetime.now(dt.UTC).isoformat()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO account_sync "
            "(id, last_sync_at, gap_json, pending_catchups_json) "
            "VALUES (1, ?, NULL, ?)",
            (now, json.dumps(pending_catchups) if pending_catchups else None),
        )


def test_archive_search_punctuation_queries_do_not_crash_fts5(
    config_env, monkeypatch, capsys
):
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.upsert_message(
                conn,
                7,
                {
                    "id": 99,
                    "date": "2026-12-06T10:00:00+00:00",
                    "from": {"id": 7, "name": "Alice"},
                    "text": "check foo-bar foo:bar C++ user@example.com",
                    "media": None,
                    "reply_to": None,
                },
            )
    finally:
        conn.close()
    capsys.readouterr()

    for query in ("foo-bar", "foo:bar", "C++", "user@example.com"):
        rc = cli.main(["--json", "archive", "search", query, "--limit", "5"])
        out = capsys.readouterr().out
        assert rc == 0, f"archive search {query!r} failed: {out}"
        data = json.loads(out)
        assert data["hits"], f"expected hit for {query!r}"


def test_archive_read_and_fast_read_resolve_me(config_env, monkeypatch, capsys):
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.upsert_sync_state(
                conn,
                42,
                oldest_id=1,
                newest_id=1,
                more=False,
                kind="user",
                title="Saved Messages",
                username=None,
                chat_ref="42",
            )
            store_mod.upsert_message(
                conn,
                42,
                {
                    "id": 1,
                    "date": "2026-12-06T10:00:00+00:00",
                    "from": {"id": 42, "name": "Me"},
                    "text": "saved note",
                    "media": None,
                    "reply_to": None,
                },
            )
        _fresh_sync(conn)
    finally:
        conn.close()
    capsys.readouterr()

    rc = cli.main(["--json", "archive", "read", "me", "--limit", "5"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["messages"][0]["text"] == "saved note"

    fast = fast_read.try_read("main", "me", limit=5)
    assert fast is not None
    assert fast["messages"][0]["text"] == "saved note"


def test_fast_read_rejects_when_pending_catchups_present(config_env, monkeypatch):
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.upsert_sync_state(
                conn,
                7,
                oldest_id=1,
                newest_id=1,
                more=False,
                kind="user",
                title="Alice",
                username="alice",
                chat_ref="7",
            )
        _fresh_sync(conn, pending_catchups=[7])
    finally:
        conn.close()

    assert fast_read.try_read("main", "7", limit=5) is None


def test_fast_read_entity_id_strips_prefix_for_group_kind():
    assert fast_read._entity_id(-1001547781249, "group") == 1547781249
    assert fast_read._entity_id(-12345, "group") == 12345


def test_fast_read_falls_back_when_after_id_predates_oldest_with_more(
    config_env, monkeypatch
):
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        with conn:
            store_mod.upsert_sync_state(
                conn,
                99,
                oldest_id=100,
                newest_id=105,
                more=True,
                kind="user",
                title="Carol",
                username="carol",
                chat_ref="99",
            )
            store_mod.upsert_message(
                conn,
                99,
                {
                    "id": 105,
                    "date": "2026-12-06T10:00:00+00:00",
                    "from": {"id": 99, "name": "Carol"},
                    "text": "newer",
                    "media": None,
                    "reply_to": None,
                },
            )
        _fresh_sync(conn)
    finally:
        conn.close()

    assert fast_read.try_read("main", "99", limit=5, after_id=50) is None


def test_fast_read_try_dialogs_does_not_short_page_when_denied_peer_in_top(
    config_env, monkeypatch
):
    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        _fresh_sync(conn)
    finally:
        conn.close()
    dialogs_cache.save_dialogs(
        "main",
        [
            {
                "id": 777000,
                "name": "Telegram",
                "kind": "user",
                "username": "Telegram",
                "unread": 0,
                "mentions": 0,
                "last_message_at": "2026-12-06T12:00:00+00:00",
            },
            {
                "id": 10,
                "name": "Alice",
                "kind": "user",
                "username": "alice",
                "unread": 0,
                "mentions": 0,
                "last_message_at": "2026-12-06T11:00:00+00:00",
            },
            {
                "id": 11,
                "name": "Bob",
                "kind": "user",
                "username": "bob",
                "unread": 0,
                "mentions": 0,
                "last_message_at": "2026-12-06T10:00:00+00:00",
            },
        ],
        fetched_limit=10,
        has_more=False,
    )

    res = fast_read.try_dialogs("main", limit=1, listener_live=True)
    assert res is not None
    assert [d["id"] for d in res["dialogs"]] == [10]
    assert res["more"] is True
