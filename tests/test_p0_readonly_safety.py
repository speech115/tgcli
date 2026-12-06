"""Regression tests for P0 readonly, safety, webhook, and search --all bugs."""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import io
import json
import threading
from pathlib import Path

import pytest
from telethon.tl import types

from tests.conftest import make_session_fake, ns
from tests.fakes.archive import archive_client, archive_user
from tgcli import cli, events as events_mod, serve
from tgcli.commands import events as events_cmd
from tgcli.errors import ConfigError, PolicyError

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
def safety_env(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
    return tmp_path


def test_listener_tick_blocks_live_clone_edit_when_readonly_or_no_send(
    safety_env, monkeypatch
):
    called: list[str] = []

    async def fake_sync_text(tg, source_ref, alias, *, pending_edits=None):
        called.append(source_ref)
        return {"ok": True}

    monkeypatch.setattr("tgcli.clone.sync.sync_text", fake_sync_text)

    for env_var in ("TGCLI_READONLY", "TGCLI_NO_SEND"):
        monkeypatch.delenv("TGCLI_READONLY", raising=False)
        monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
        monkeypatch.setenv(env_var, "1")
        listener = serve.Listener(
            "main",
            ["--account", "main"],
            clone_sync=True,
        )
        listener.parser = cli.build_parser()
        listener._tg = object()
        listener.synced = 1e12
        listener.synced_wall = 1e12
        listener.clone_synced = 1e12
        listener.clone_synced_wall = 1e12
        listener.cloned_peers = {-10012345: "-10012345"}
        listener.clone_dirty = True
        listener.clone_dirty_sources = {"-10012345"}
        listener.clone_pending_edits = {"-10012345": [ns(id=1, message="edited")]}
        listener.clone_last = 0.0

        listener.tick()
        assert called == [], f"live clone edit bypassed {env_var}=1"


def test_listener_on_update_skips_event_store_append_when_readonly(
    safety_env, monkeypatch
):
    monkeypatch.setenv("TGCLI_READONLY", "1")
    store = events_mod.EventStore()
    bus = events_mod.EventBus(store)
    listener = serve.Listener("main", ["--account", "main"], event_bus=bus)
    upd = types.UpdateShortMessage(
        id=10,
        user_id=7,
        message="hello",
        pts=1,
        pts_count=1,
        date=dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC),
    )
    asyncio.run(listener.on_update(upd))
    assert store.latest_seq() == 0


def test_events_webhook_and_dlq_replay_blocked_under_readonly_and_no_send(
    safety_env, monkeypatch, capsys
):
    for env_var in ("TGCLI_READONLY", "TGCLI_NO_SEND"):
        monkeypatch.delenv("TGCLI_READONLY", raising=False)
        monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
        monkeypatch.setenv(env_var, "1")

        rc_wh = cli.main(
            [
                "--json",
                "events",
                "webhook",
                "--url",
                "http://127.0.0.1:9/hook",
                "--once",
            ]
        )
        assert rc_wh == 2, f"events webhook bypassed {env_var}=1"
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"

        rc_replay = cli.main(["--json", "events", "dlq", "--replay"])
        assert rc_replay == 2, f"events dlq --replay bypassed {env_var}=1"
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"

        rc_list = cli.main(["--json", "events", "dlq"])
        assert rc_list == 0
        capsys.readouterr()


def test_webhook_url_blocks_cleartext_non_loopback_and_redirects(safety_env):
    with pytest.raises(ConfigError):
        events_mod.validate_webhook_url("http://example.com/hook")
    assert events_mod.validate_webhook_url("https://example.com/hook")
    assert events_mod.validate_webhook_url("http://127.0.0.1:8080/hook")
    assert events_mod.validate_webhook_url("http://localhost:8080/hook")

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/secret")
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(PolicyError, match="redirect"):
            events_mod.deliver_webhook(
                f"http://127.0.0.1:{port}/hook",
                {"event_id": "evt_main_1", "seq": 1},
            )
    finally:
        server.shutdown()
        server.server_close()


def test_search_all_filters_denied_peers_777000_and_config_deny_chats(
    safety_env, monkeypatch, capsys
):
    service = archive_user(user_id=777000, username="Telegram", first="Telegram")
    denied = archive_user(user_id=999111, username="secret", first="Secret")
    alice = archive_user(user_id=7, username="alice", first="Alice")

    now = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC)
    m_service = ns(
        id=1,
        text="Login code: 12345",
        message="Login code: 12345",
        date=now,
        chat=service,
        chat_id=777000,
        sender=service,
        sender_id=777000,
        media=None,
        reply_to=None,
        reply_to_msg_id=None,
    )
    m_denied = ns(
        id=2,
        text="Login secret",
        message="Login secret",
        date=now,
        chat=denied,
        chat_id=999111,
        sender=denied,
        sender_id=999111,
        media=None,
        reply_to=None,
        reply_to_msg_id=None,
    )
    m_alice = ns(
        id=3,
        text="Login note",
        message="Login note",
        date=now,
        chat=alice,
        chat_id=7,
        sender=alice,
        sender_id=7,
        media=None,
        reply_to=None,
        reply_to_msg_id=None,
    )

    client = archive_client(messages=[m_service, m_denied, m_alice])
    make_session_fake(monkeypatch, client)

    rc = cli.main(["--json", "search", "--all", "Login", "--limit", "10"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert [m["dialog"]["id"] for m in payload["messages"]] == [7]


def test_events_channel_echoes_protocol_version_and_waits_for_initialize(
    safety_env, monkeypatch
):
    reply = events_cmd.handle_channel_rpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        }
    )
    assert reply is not None
    assert reply["result"]["protocolVersion"] == "2024-11-05"

    started_before_init = []
    orig_stream = events_cmd._stream_socket

    def spy_stream(*args, **kwargs):
        started_before_init.append("started")
        return orig_stream(*args, **kwargs)

    monkeypatch.setattr(events_cmd, "_stream_socket", spy_stream)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    events_cmd.channel(
        ns(account=None, name=None, kind=None, peer=None, incoming_only=False)
    )
    assert started_before_init == []
