"""Regression tests for tg-serve accept-loop blocking, FD leaks, and session._reuse."""

from __future__ import annotations

import asyncio
import fcntl
import json
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest

from tests.fakes.connecting import ConnectingClient
from tgcli import cli, keep as keep_mod, pace, serve, session
from tgcli.config import Account
from tgcli.errors import ConfigError


@pytest.fixture
def isolated_state(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'default_account = "main"\n'
        "[accounts.main]\n"
        "api_id = 12345\n"
        'api_hash = "abcdef0123456789"\n'
        'session = "main"\n'
    )
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "keep").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    return state


def test_keep_loop_serves_requests_while_listener_tick_runs(
    isolated_state, monkeypatch
):
    tick_started = threading.Event()
    allow_tick_finish = threading.Event()
    shutdown = threading.Event()

    class BlockingListener:
        def due(self, now: float) -> bool:
            return not tick_started.is_set()

        def clone_due(self, now: float) -> bool:
            return False

        def tick(self) -> None:
            tick_started.set()
            allow_tick_finish.wait(timeout=5.0)

    def fake_answer(request, parser, name, mark):
        return ({"exit_code": 0, "stdout": '{"ok": true}\n', "stderr": ""}, False)

    monkeypatch.setattr(serve, "answer", fake_answer)
    sock_dir = Path(tempfile.mkdtemp(prefix="tgs"))
    sock_path = sock_dir / "t.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(8)

    loop_thread = threading.Thread(
        target=serve._keep_loop,
        args=(server, cli.build_parser(), "main", 30.0, BlockingListener()),
        kwargs={"shutdown_event": shutdown},
        daemon=True,
    )
    loop_thread.start()
    try:
        assert tick_started.wait(timeout=2.0), "listener tick never started"
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(1.0)
        try:
            client.connect(str(sock_path))
            client.sendall(b'{"argv": ["status"]}\n')
            raw = client.recv(4096)
        finally:
            client.close()
        assert raw, "kept read timed out while listener.tick() was running"
        assert json.loads(raw.decode())["exit_code"] == 0
    finally:
        allow_tick_finish.set()
        shutdown.set()
        loop_thread.join(timeout=3.0)
        server.close()
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_holding_closes_event_loop_on_exit(isolated_state, monkeypatch):
    created_loops: list[asyncio.AbstractEventLoop] = []
    orig_new = serve._new_event_loop

    def track_new():
        ev = orig_new()
        created_loops.append(ev)
        return ev

    fake = ConnectingClient()
    monkeypatch.setattr(serve, "_new_event_loop", track_new)
    monkeypatch.setattr(session, "Client", lambda *a, **kw: fake)
    account = Account(
        alias="main", api_id=12345, api_hash="abcdef0123456789", session="main"
    )
    with serve._holding(account, None):
        pass
    assert len(created_loops) == 1
    assert created_loops[0].is_closed()


def test_input_peer_id_uses_self_id_cache_without_get_me_rpc():
    from types import SimpleNamespace

    from telethon.tl import types

    from tgcli import chatref

    calls = 0

    class FakeSelfClient:
        _mb_entity_cache = SimpleNamespace(self_id=7091037467)

        async def get_me(self):
            nonlocal calls
            calls += 1
            return SimpleNamespace(id=7091037467)

    peer_id = asyncio.run(
        chatref._input_peer_id(FakeSelfClient(), types.InputPeerSelf())
    )
    assert peer_id == 7091037467
    assert calls == 0


def test_reuse_concurrent_mutation_safe_restores_retries_cleanly(
    isolated_state, monkeypatch
):
    fake = ConnectingClient()
    fake._request_retries = 5
    fake.flood_sleep_threshold = 30
    monkeypatch.setattr(session, "Client", lambda *a, **kw: fake)
    account = Account(
        alias="main", api_id=12345, api_hash="abcdef0123456789", session="main"
    )

    async def scenario():
        entered_first = asyncio.Event()
        release_first = asyncio.Event()

        async def first():
            async with session.client(account, mutation_safe=True) as tg:
                assert tg._request_retries == 0
                assert tg.flood_sleep_threshold == 0
                entered_first.set()
                await release_first.wait()

        async def second():
            await entered_first.wait()
            async with session.client(account, mutation_safe=True) as tg:
                assert tg._request_retries == 0
                assert tg.flood_sleep_threshold == 0

        async with session.hold(account) as tg:
            t1 = asyncio.create_task(first())
            t2 = asyncio.create_task(second())
            await asyncio.sleep(0.05)
            release_first.set()
            await asyncio.gather(t1, t2)
            assert tg._request_retries == 5
            assert tg.flood_sleep_threshold == 30

    asyncio.run(scenario())


def test_session_file_lock_release_grace_respects_max_runtime(
    isolated_state, monkeypatch
):
    session_file = isolated_state / "sessions" / "main.session"
    lock_file = session_file.with_suffix(".lock")
    keeper_handle = lock_file.open("w")
    fcntl.flock(keeper_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.setattr(keep_mod, "release", lambda path: True)
    pace.reset(0.25)
    t0 = time.monotonic()
    try:
        with pytest.raises(ConfigError):
            with session.session_file_lock(session_file, wait=10.0):
                pass
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"lock wait ignored --max-runtime (waited {elapsed:.2f}s)"
    finally:
        pace.reset(None)
        fcntl.flock(keeper_handle, fcntl.LOCK_UN)
        keeper_handle.close()


def test_listener_clone_edit_sync_serializes_with_held_mutation_safe(
    isolated_state, monkeypatch
):
    from tgcli import loop as loop_mod

    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    monkeypatch.delenv("TGCLI_NO_SEND", raising=False)
    fake = ConnectingClient()
    fake._request_retries = 5
    fake.flood_sleep_threshold = 30
    monkeypatch.setattr(session, "Client", lambda *a, **kw: fake)
    monkeypatch.setattr(serve, "_cloned_peers_for", lambda uid: {})
    account = Account(
        alias="main", api_id=12345, api_hash="abcdef0123456789", session="main"
    )

    active = 0
    max_active = 0
    sync_entered = threading.Event()
    send_entered = threading.Event()
    release_send = threading.Event()

    async def fake_sync_text(tg, source_ref, alias, *, pending_edits=None):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        sync_entered.set()
        assert tg._request_retries == 0
        assert tg.flood_sleep_threshold == 0
        await asyncio.sleep(0.05)
        active -= 1
        return {"edited": 1}

    monkeypatch.setattr("tgcli.clone.sync.sync_text", fake_sync_text)

    listener = serve.Listener("main", ["--account", "main"], clone_sync=True)
    listener._tg = fake
    listener.parser = cli.build_parser()
    listener.cloned_peers = {-100123456: "@src"}
    listener.synced = time.monotonic()
    listener.synced_wall = time.time()
    listener.clone_synced = time.monotonic()
    listener.clone_synced_wall = time.time()
    listener.clone_dirty = True
    listener.clone_dirty_sources = {"@src"}
    listener.clone_pending_edits = {"@src": [object()]}
    listener.clone_last = time.monotonic() - (serve.CLONE_QUIET_SECONDS + 5.0)

    ev_loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=ev_loop.run_forever, daemon=True)
    loop_thread.start()
    prev_loop = loop_mod._loop
    loop_mod._loop = ev_loop
    try:
        hold_cm = session.hold(account)
        loop_mod.run(hold_cm.__aenter__())
        try:

            async def send_like():
                nonlocal active, max_active
                async with session.client(account, mutation_safe=True) as tg:
                    active += 1
                    max_active = max(max_active, active)
                    assert tg._request_retries == 0
                    assert tg.flood_sleep_threshold == 0
                    send_entered.set()
                    while not release_send.is_set():
                        await asyncio.sleep(0.01)
                    assert tg._request_retries == 0
                    assert tg.flood_sleep_threshold == 0
                    active -= 1

            send_future = asyncio.run_coroutine_threadsafe(send_like(), ev_loop)
            assert send_entered.wait(timeout=2.0)

            tick_thread = threading.Thread(target=listener.tick)
            tick_thread.start()
            time.sleep(0.08)
            release_send.set()
            send_future.result(timeout=3.0)
            tick_thread.join(timeout=3.0)

            assert sync_entered.is_set()
            assert max_active == 1
            assert fake._request_retries == 5
            assert fake.flood_sleep_threshold == 30
        finally:
            loop_mod.run(hold_cm.__aexit__(None, None, None))
    finally:
        loop_mod._loop = prev_loop
        ev_loop.call_soon_threadsafe(ev_loop.stop)
        loop_thread.join(timeout=2.0)
        ev_loop.close()
