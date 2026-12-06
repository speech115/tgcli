"""Tests for Dictator-grade peer blacklist and the real-time event bus."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import hmac
import http.server
import json
import shutil
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl import types

from tests.conftest import make_session_fake, ns
from tests.fakes.archive import (
    archive_client,
    archive_msg,
    archive_user,
    block_telegram_session,
    seed_search_corpus,
)
from tests.fakes.connecting import ConnectingClient
from tgcli import cli, events as events_mod, keep, serve, session
from tgcli.archive import store as store_mod
from tgcli.commands import archive as archive_cmd, events as events_cmd

CONFIG = """
default_account = "main"

[safety]
deny_chats = [999111]

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""


@pytest.fixture
def env(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="tge"))
    cfg = root / "config.toml"
    cfg.write_text(CONFIG)
    state = root / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def test_service_chat_777000_and_deny_chats_are_blocked_on_read_and_dialogs(
    env, monkeypatch, capsys
):
    service = archive_user(user_id=777000, username="Telegram", first="Telegram")
    denied = archive_user(user_id=999111, username="secret", first="Secret")
    alice = archive_user(user_id=7, username="alice", first="Alice")

    def mk_dialog(entity):
        return ns(
            id=entity.id,
            name=entity.first_name,
            is_channel=False,
            is_group=False,
            entity=entity,
            unread_count=1,
            date=dt.datetime(2026, 12, 6, 10, 0, tzinfo=dt.UTC),
        )

    client = archive_client(
        entities={777000: service, 999111: denied, 7: alice, "@alice": alice},
        dialogs=[mk_dialog(service), mk_dialog(denied), mk_dialog(alice)],
        messages=[archive_msg(mid=1, text="code 12345")],
    )
    make_session_fake(monkeypatch, client)

    assert cli.main(["--json", "read", "777000", "--live"]) == 2
    err = json.loads(capsys.readouterr().out)["error"]
    assert err["code"] == "BLOCKED"

    assert cli.main(["--json", "read", "999111", "--live"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"

    assert cli.main(["--json", "dialogs", "--limit", "10", "--live"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [d["id"] for d in payload["dialogs"]] == [7]


def test_archive_fast_read_blocks_777000_and_deny_chats(env, monkeypatch, capsys):
    seed_search_corpus(monkeypatch)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        now = dt.datetime.now(dt.UTC).isoformat()
        with conn:
            store_mod.upsert_sync_state(
                conn,
                777000,
                oldest_id=1,
                newest_id=1,
                more=False,
                kind="user",
                title="Telegram",
                username="Telegram",
                chat_ref="777000",
            )
            conn.execute(
                "INSERT OR REPLACE INTO account_sync (id, last_sync_at, gap_json) "
                "VALUES (1, ?, NULL)",
                (now,),
            )
    finally:
        conn.close()

    capsys.readouterr()
    block_telegram_session(monkeypatch)
    assert cli.main(["--json", "read", "777000"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"


def test_normalize_update_drops_777000_and_covers_core_update_types(env):
    now = dt.datetime(2026, 12, 6, 10, 0, tzinfo=dt.UTC)
    code_msg = types.UpdateShortMessage(
        id=1, user_id=777000, message="Login code: 55555", pts=1, pts_count=1, date=now
    )
    assert events_mod.normalize_update("main", code_msg) is None

    denied_msg = types.UpdateShortMessage(
        id=2, user_id=999111, message="private", pts=2, pts_count=1, date=now
    )
    assert events_mod.normalize_update("main", denied_msg) is None

    dm = types.UpdateShortMessage(
        id=3, user_id=7, message="hello", pts=3, pts_count=1, date=now, out=False
    )
    evt = events_mod.normalize_update("main", dm)
    assert evt is not None
    assert evt["name"] == "telegram.message_new"
    assert evt["peer_id"] == 7
    assert evt["chat_kind"] == "user"
    assert evt["data"]["message"]["text"] == "hello"

    read_upd = types.UpdateReadHistoryInbox(
        peer=types.PeerUser(7), max_id=3, still_unread_count=0, pts=4, pts_count=1
    )
    read_evt = events_mod.normalize_update("main", read_upd)
    assert read_evt is not None and read_evt["name"] == "telegram.read_inbox"
    assert read_evt["data"]["still_unread_count"] == 0


def test_event_store_ring_buffer_gap_and_unix_bus_streaming(env):
    store = events_mod.EventStore(max_events=3)
    for idx in range(5):
        store.append(
            {
                "name": "telegram.message_new",
                "ts": "2026-12-06T10:00:00+00:00",
                "account": "main",
                "peer_id": 7,
                "chat_kind": "user",
                "pts": idx + 1,
                "data": {"message": {"id": idx + 1, "text": f"m{idx}"}},
            }
        )
    items, gap = store.read_since(1, limit=10)
    assert gap == 3
    assert [i["seq"] for i in items] == [3, 4, 5]

    async def scenario():
        bus = events_mod.EventBus(store)
        sock = await bus.start_unix(env / "ev.sock")
        try:
            reader, writer = await asyncio.open_unix_connection(str(sock))
            writer.write(
                json.dumps({"since_seq": 4, "kinds": ["user"]}).encode() + b"\n"
            )
            await writer.drain()
            replayed = json.loads((await reader.readline()).decode())
            assert replayed["seq"] == 5

            live = store.append(
                {
                    "name": "telegram.message_new",
                    "ts": "2026-12-06T10:01:00+00:00",
                    "account": "main",
                    "peer_id": 7,
                    "chat_kind": "user",
                    "pts": 6,
                    "data": {"message": {"id": 6, "text": "live"}},
                }
            )
            bus.publish(live)
            received = json.loads((await reader.readline()).decode())
            assert received["seq"] == 6
            assert received["data"]["message"]["text"] == "live"
            writer.close()
            await writer.wait_closed()
        finally:
            await bus.close()

    asyncio.run(scenario())


def test_webhook_standard_signing_cursor_advance_and_dlq_replay(
    env, monkeypatch, capsys
):
    received: list[tuple[dict[str, str], bytes]] = []
    fail_mode = {"fail": False}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            if fail_mode["fail"]:
                self.send_response(500)
                self.end_headers()
                return
            received.append(({k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        store = events_mod.EventStore()
        e1 = store.append(
            {
                "name": "telegram.message_new",
                "ts": "2026-12-06T10:00:00+00:00",
                "account": "main",
                "peer_id": 7,
                "chat_kind": "user",
                "pts": 1,
                "data": {"message": {"id": 1, "text": "wake grokbot", "out": False}},
            }
        )
        raw_secret = b"0123456789abcdef0123456789abcdef"
        secret_b64 = "whsec_" + base64.b64encode(raw_secret).decode("ascii")
        monkeypatch.setenv("TEST_HOOK_TOKEN", "grok-bearer-123")
        monkeypatch.setenv("TEST_HOOK_SECRET", secret_b64)
        url = f"http://127.0.0.1:{port}/hook"

        assert (
            cli.main(
                [
                    "--json",
                    "events",
                    "webhook",
                    "--url",
                    url,
                    "--consumer",
                    "grok",
                    "--token-env",
                    "TEST_HOOK_TOKEN",
                    "--secret-env",
                    "TEST_HOOK_SECRET",
                    "--once",
                ]
            )
            == 0
        )
        out = json.loads(capsys.readouterr().out)
        assert out["delivered"] == 1 and out["dead_lettered"] == 0
        assert len(received) == 1
        headers, body = received[0]
        assert headers["authorization"] == "Bearer grok-bearer-123"
        assert headers["webhook-id"] == e1["event_id"]
        expected_sig = hmac.new(
            raw_secret,
            f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body,
            hashlib.sha256,
        ).digest()
        assert (
            headers["webhook-signature"]
            == f"v1,{base64.b64encode(expected_sig).decode('ascii')}"
        )

        fail_mode["fail"] = True
        store.append(
            {
                "name": "telegram.message_new",
                "ts": "2026-12-06T10:01:00+00:00",
                "account": "main",
                "peer_id": 7,
                "chat_kind": "user",
                "pts": 2,
                "data": {"message": {"id": 2, "text": "fail first", "out": False}},
            }
        )
        assert (
            cli.main(
                [
                    "--json",
                    "events",
                    "webhook",
                    "--url",
                    url,
                    "--consumer",
                    "grok",
                    "--max-retries",
                    "1",
                    "--once",
                ]
            )
            == 0
        )
        out2 = json.loads(capsys.readouterr().out)
        assert out2["dead_lettered"] == 1

        assert cli.main(["--json", "events", "dlq", "--consumer", "grok"]) == 0
        dlq_list = json.loads(capsys.readouterr().out)
        assert dlq_list["count"] == 1

        fail_mode["fail"] = False
        assert (
            cli.main(
                [
                    "--json",
                    "events",
                    "dlq",
                    "--consumer",
                    "grok",
                    "--replay",
                    "--token-env",
                    "TEST_HOOK_TOKEN",
                ]
            )
            == 0
        )
        replayed = json.loads(capsys.readouterr().out)
        assert replayed == {"replayed": 1, "failed": 0, "remaining": 0}
        assert len(received) == 2
    finally:
        server.shutdown()


def test_claude_channel_rpc_and_daemon_event_emission(env, monkeypatch, capsys):
    init = events_cmd.handle_channel_rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    )
    assert init is not None
    assert "claude/channel" in init["result"]["capabilities"]["experimental"]

    notif = events_cmd.channel_notification(
        {
            "event_id": "evt_main_7",
            "name": "telegram.message_new",
            "account": "main",
            "peer_id": 7,
            "chat_kind": "user",
            "data": {"message": {"id": 42, "text": "ping from tg"}},
        }
    )
    assert notif["method"] == "notifications/claude/channel"
    assert notif["params"]["content"] == "ping from tg"
    assert notif["params"]["meta"]["peer_id"] == "7"

    client = ConnectingClient()
    monkeypatch.setattr(
        session,
        "_make_client",
        lambda path, account, mutation_safe=False, updates=False: client,
    )
    monkeypatch.setattr(serve, "DAEMON_SCAN_SECONDS", 0.05)
    monkeypatch.setattr(serve, "RELEASE_POLL_SECONDS", 0.02)
    stop = threading.Event()
    thread = threading.Thread(
        target=lambda: serve.daemon(shutdown_event=stop), daemon=True
    )
    thread.start()
    try:
        deadline = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=5)
        while not (
            keep.socket_path("main").exists()
            and events_mod.events_socket_path().exists()
        ):
            assert dt.datetime.now(dt.UTC) < deadline
            threading.Event().wait(0.02)
        upd = types.UpdateShortMessage(
            id=88,
            user_id=7,
            message="daemon live event",
            pts=1,
            pts_count=1,
            date=dt.datetime(2026, 12, 6, 10, 5, tzinfo=dt.UTC),
            out=False,
        )
        for cb, _ in client.event_handlers:
            asyncio.run(cb(upd))
        assert cli.main(["--json", "events", "tail", "--limit", "5"]) == 0
        tail = json.loads(capsys.readouterr().out)
        assert any(
            e["data"].get("message", {}).get("text") == "daemon live event"
            for e in tail["events"]
        )
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not events_mod.events_socket_path().exists()
    _ = SimpleNamespace()
