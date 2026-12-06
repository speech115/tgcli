"""The listener: a keeper that takes pushes and syncs the archive (ADR-0134)."""

import asyncio
import datetime as dt
import json
import shutil
import tempfile
import threading
import time
from pathlib import Path

import pytest
from telethon.tl import functions, types
from telethon.tl.types.updates import DifferenceEmpty, State

from tests.fakes.archive import archive_dialog, archive_me, archive_msg, archive_user
from tests.fakes.connecting import ConnectingClient, install
from tgcli import cli, keep, pace, serve, session
from tgcli.archive import store as store_mod
from tgcli.commands import archive as archive_cmd
from tgcli.config import Account

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""

MAIN = Account("main", 12345, "abcdef0123456789", "main")
CHANNEL = -1001234567890


@pytest.fixture
def env(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="tgl"))
    (root / "config.toml").write_text(CONFIG)
    monkeypatch.setenv("TGCLI_CONFIG", str(root / "config.toml"))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(root / "state"))
    monkeypatch.delenv("TGCLI_KEEP", raising=False)
    monkeypatch.delenv("TGCLI_ACCOUNT", raising=False)
    monkeypatch.setattr(serve, "RELEASE_POLL_SECONDS", 0.02)
    monkeypatch.setattr(serve, "LISTEN_QUIET_SECONDS", 0.05)
    monkeypatch.setattr(serve, "LISTEN_BURST_SECONDS", 1.0)
    monkeypatch.setattr(serve, "LISTEN_GAP_SECONDS", 0.0)
    monkeypatch.setattr(serve, "LISTEN_RETRY_SECONDS", 0.02)
    monkeypatch.setattr(serve, "LISTEN_LEND_SECONDS", 2.0)
    monkeypatch.setattr(serve, "LISTEN_POLL_SECONDS", 0.01)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def syncs(root: Path) -> int:
    journal = root / "state" / "invocations.jsonl"
    if not journal.exists():
        return 0
    rows = [json.loads(line) for line in journal.read_text().splitlines()]
    return sum(row["command"] == "archive sync" for row in rows)


def wait_for(predicate, what: str, seconds: float = 5.0) -> None:
    deadline = time.perf_counter() + seconds
    while not predicate():
        assert time.perf_counter() < deadline, what
        time.sleep(0.01)


def push(client: ConnectingClient, update) -> None:
    for callback, _event in client.event_handlers:
        asyncio.run(callback(update))


def new_message(peer) -> types.UpdateNewMessage:
    message = types.Message(id=5, peer_id=peer, date=None, message="hi")
    return types.UpdateNewMessage(message=message, pts=2, pts_count=1)


def new_channel_message(channel_id: int) -> types.UpdateNewChannelMessage:
    message = types.Message(
        id=5, peer_id=types.PeerChannel(channel_id), date=None, message="hi"
    )
    return types.UpdateNewChannelMessage(message=message, pts=2, pts_count=1)


class Running:
    """`tg-serve --listen` on a thread, standing in for the launchd job."""

    def __init__(self):
        self.code = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        self.code = serve.listen("main", None)

    def start(self):
        self.thread.start()
        wait_for(lambda: keep.socket_path("main").exists(), "listener never listened")
        return self

    def stop(self, monkeypatch):
        monkeypatch.setattr(keep, "fingerprint", lambda: "newer code")
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


@pytest.mark.parametrize(
    ("update", "archivable"),
    [
        (new_message(types.PeerUser(7)), True),
        (types.UpdateDeleteMessages(messages=[5], pts=3, pts_count=1), True),
        (new_channel_message(1234567890), True),
        (new_channel_message(42), False),
        (types.UpdateDeleteChannelMessages(1234567890, [5], 3, 1), True),
        (types.UpdateUserTyping(7, types.SendMessageTypingAction()), False),
    ],
)
def test_only_updates_the_archive_keeps_count(update, archivable):
    assert serve.archivable(update, frozenset({CHANNEL})) is archivable


def test_the_listener_asks_telegram_for_pushes_and_syncs_on_taking_the_session(
    env, monkeypatch
):
    client = ConnectingClient()
    install(monkeypatch, client)
    running = Running().start()

    wait_for(lambda: syncs(env) == 1, "no sync on taking the session")
    assert client.receives_updates is True
    running.stop(monkeypatch)
    assert running.code == 0


def test_a_pushed_message_brings_one_sync_after_pushes_go_quiet(env, monkeypatch):
    client = ConnectingClient()
    install(monkeypatch, client)
    running = Running().start()
    wait_for(lambda: syncs(env) == 1, "no first sync")

    push(client, types.UpdateUserTyping(7, types.SendMessageTypingAction()))
    time.sleep(0.2)
    assert syncs(env) == 1, "typing is not a message"

    push(client, new_message(types.PeerUser(7)))
    push(client, new_message(types.PeerUser(7)))
    wait_for(lambda: syncs(env) == 2, "no sync after the pushes")
    time.sleep(0.2)
    assert syncs(env) == 2, "two pushes in a row are one sync"
    running.stop(monkeypatch)


def test_the_listener_lends_the_session_and_takes_it_back(env, monkeypatch):
    client = ConnectingClient()
    install(monkeypatch, client)
    running = Running().start()
    wait_for(lambda: syncs(env) == 1, "no first sync")
    path = session.session_path(MAIN)

    with session.session_file_lock(path):
        assert client.connected is False, "another tg got the session"
        time.sleep(0.1)
        assert client.connects == 1, "the listener waits while it is lent"

    wait_for(lambda: client.connects == 2, "the listener never took it back")
    time.sleep(0.2)
    assert syncs(env) == 1, "taking the session back is not a sync of its own"
    push(client, new_message(types.PeerUser(7)))
    wait_for(lambda: syncs(env) == 2, "pushes after taking it back still sync")
    running.stop(monkeypatch)


def test_the_listener_syncs_on_its_period_without_pushes(env, monkeypatch):
    monkeypatch.setattr(serve, "LISTEN_PERIOD_SECONDS", 0.3)
    install(monkeypatch, ConnectingClient())
    running = Running().start()

    wait_for(lambda: syncs(env) >= 3, "no periodic sync")
    running.stop(monkeypatch)


def test_a_listener_that_wakes_from_a_long_sleep_syncs_at_once(env, monkeypatch):
    install(monkeypatch, ConnectingClient())
    running = Running().start()
    wait_for(lambda: syncs(env) == 1, "no first sync")
    time.sleep(0.2)
    assert syncs(env) == 1

    real = time.time
    slept = serve.LISTEN_PERIOD_SECONDS + 60
    monkeypatch.setattr(time, "time", lambda: real() + slept)
    wait_for(lambda: syncs(env) == 2, "no sync after waking from a long sleep")
    running.stop(monkeypatch)


def test_kept_reads_go_to_the_listener(env, monkeypatch, capsys):
    install(monkeypatch, ConnectingClient())
    running = Running().start()
    wait_for(lambda: syncs(env) == 1, "no first sync")
    capsys.readouterr()

    assert keep.try_kept(["--json", "dialogs"]) == 0

    assert json.loads(capsys.readouterr().out)["dialogs"] == []
    running.stop(monkeypatch)


def test_the_listener_exits_for_new_code(env, monkeypatch):
    client = ConnectingClient()
    install(monkeypatch, client)
    running = Running().start()

    started = time.monotonic()
    running.stop(monkeypatch)
    took = time.monotonic() - started

    assert running.code == 0
    assert took < serve.LISTEN_LEND_SECONDS
    assert client.connected is False
    assert not keep.socket_path("main").exists()


def test_a_readonly_listener_says_its_syncs_are_blocked(env, monkeypatch, capsys):
    install(monkeypatch, ConnectingClient())
    monkeypatch.setenv("TGCLI_READONLY", "1")
    running = Running().start()
    wait_for(lambda: syncs(env) == 1, "no first sync")
    running.stop(monkeypatch)

    assert "use TGCLI_NO_SEND=1" in capsys.readouterr().err


class ArchiveClient(ConnectingClient):
    """A connectable fake that answers the archive's update-state requests.

    Each GetDifference records how much `--max-runtime` the sync had left and
    then moves the clock on by the next of ``jumps``, as a slow request would.
    """

    def __init__(self, *args, jumps=(), clock=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.jumps, self.clock, self.left = list(jumps), clock, []

    async def __call__(self, request, *args, **kwargs):
        when = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
        if isinstance(request, functions.updates.GetStateRequest):
            return State(pts=9, qts=1, date=when, seq=1, unread_count=0)
        if isinstance(request, functions.updates.GetDifferenceRequest):
            self.left.append(pace.remaining())
            if self.jumps:
                self.clock.offset += self.jumps.pop(0)
            return DifferenceEmpty(date=when, seq=1)
        return await super().__call__(request, *args, **kwargs)


class Clock:
    def __init__(self, monkeypatch):
        self.offset = 0.0
        real = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real() + self.offset)


def test_a_sync_stops_at_its_cap_and_one_that_left_work_runs_again(
    env, monkeypatch, capsys
):
    user = archive_user()
    clock = Clock(monkeypatch)
    client = ArchiveClient(
        me=archive_me(),
        entities={"@alice": user, 7: user},
        messages=[archive_msg(mid=mid) for mid in range(3, 0, -1)],
        dialogs=[archive_dialog(user)],
        clock=clock,
    )
    install(monkeypatch, client)
    assert cli.main(["--json", "archive", "init"]) == 0
    conn = store_mod.connect(archive_cmd.db_path("main"))
    store_mod.write_account_sync(conn, pending_catchups=[7])
    conn.close()
    client.left.clear()
    client.jumps = [float(serve.LISTEN_SYNC_RUNTIME) + 5]

    running = Running().start()
    wait_for(
        lambda: len(client.left) == 2,
        f"the sync that left work never ran again: {client.left}",
    )
    time.sleep(0.3)
    running.stop(monkeypatch)

    assert len(client.left) == 2, "a finished sync waits for a push or the period"
    assert all(0 < left <= 20 for left in client.left), client.left
    assert (
        store_mod.read_account_sync(store_mod.connect(archive_cmd.db_path("main")))[
            "pending_catchups"
        ]
        == []
    )


def test_daemon_holds_multiple_accounts_in_one_process(env, monkeypatch, capsys):
    two = CONFIG + (
        '\n[accounts.spare]\napi_id = 12345\napi_hash = "abcdef0123456789"\n'
    )
    (env / "config.toml").write_text(two)
    sessions = env / "state" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "main.session").write_bytes(b"x")
    (sessions / "spare.session").write_bytes(b"x")

    clients: dict[str, ConnectingClient] = {}

    def make_client(path, account, mutation_safe=False, updates=False):
        c = ConnectingClient()
        clients[account.alias] = c
        return c

    monkeypatch.setattr(session, "_make_client", make_client)
    monkeypatch.setattr(serve, "DAEMON_SCAN_SECONDS", 0.05)

    stop = threading.Event()
    result: list[int] = []
    thread = threading.Thread(
        target=lambda: result.append(serve.daemon(shutdown_event=stop)),
        daemon=True,
    )
    thread.start()
    try:
        wait_for(
            lambda: (
                keep.socket_path("main").exists() and keep.socket_path("spare").exists()
            ),
            "daemon did not open sockets for both accounts",
        )
        capsys.readouterr()
        assert keep.try_kept(["--account", "main", "--json", "dialogs"]) == 0
        assert json.loads(capsys.readouterr().out)["dialogs"] == []
        assert keep.try_kept(["--account", "spare", "--json", "dialogs"]) == 0
        assert json.loads(capsys.readouterr().out)["dialogs"] == []
        assert set(clients) == {"main", "spare"}
        assert all(c.connects == 1 for c in clients.values())
    finally:
        stop.set()
        thread.join(timeout=10)

    assert not thread.is_alive()
    assert result == [0]
    assert not keep.socket_path("main").exists()
    assert not keep.socket_path("spare").exists()


def _init_archive_with_alice(env, monkeypatch, client) -> None:
    install(monkeypatch, client)
    assert cli.main(["--json", "archive", "init"]) == 0
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        store_mod.upsert_sync_state(
            conn,
            7,
            oldest_id=1,
            newest_id=1,
            more=False,
            kind="user",
            title="Alice",
            username="alice",
            chat_ref="@alice",
            touch_sync=True,
        )
        conn.commit()
    finally:
        conn.close()


def test_sequential_private_push_writes_archive_without_triggering_sync(
    env, monkeypatch
):
    from tgcli.archive import changes_cursor

    user = archive_user()
    client = ArchiveClient(
        me=archive_me(),
        entities={"@alice": user, 7: user},
        dialogs=[archive_dialog(user)],
    )
    _init_archive_with_alice(env, monkeypatch, client)
    running = Running().start()
    try:
        wait_for(lambda: syncs(env) == 1, "no initial sync")
        msg = types.Message(
            id=10,
            peer_id=types.PeerUser(7),
            date=dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
            message="instant push",
        )
        push(client, types.UpdateNewMessage(message=msg, pts=10, pts_count=1))

        conn = store_mod.connect(archive_cmd.db_path("main"))
        try:
            row = conn.execute(
                "SELECT text FROM messages WHERE peer_id = 7 AND message_id = 10"
            ).fetchone()
            assert row is not None and row["text"] == "instant push"
            cursor = changes_cursor.decode(
                store_mod.read_account_sync(conn)["changes_cursor"]
            )
            assert cursor.pts == 10
        finally:
            conn.close()

        push(client, types.UpdateNewMessage(message=msg, pts=10, pts_count=1))
        time.sleep(0.2)
        assert syncs(env) == 1

        gap_msg = types.Message(
            id=12,
            peer_id=types.PeerUser(7),
            date=dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
            message="after gap",
        )
        push(client, types.UpdateNewMessage(message=gap_msg, pts=15, pts_count=1))
        wait_for(lambda: syncs(env) == 2, "pts gap must trigger archive sync")
    finally:
        running.stop(monkeypatch)


def test_voice_push_writes_message_and_triggers_sync_for_media(env, monkeypatch):
    user = archive_user()
    client = ArchiveClient(
        me=archive_me(),
        entities={"@alice": user, 7: user},
        dialogs=[archive_dialog(user)],
    )
    _init_archive_with_alice(env, monkeypatch, client)
    running = Running().start()
    try:
        wait_for(lambda: syncs(env) == 1, "no initial sync")
        doc = types.Document(
            id=55,
            access_hash=1,
            file_reference=b"ref",
            date=dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
            mime_type="audio/ogg",
            size=1024,
            dc_id=2,
            attributes=[types.DocumentAttributeAudio(duration=3, voice=True)],
        )
        msg = types.Message(
            id=11,
            peer_id=types.PeerUser(7),
            date=dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
            message="",
            media=types.MessageMediaDocument(document=doc),
        )
        push(client, types.UpdateNewMessage(message=msg, pts=10, pts_count=1))

        conn = store_mod.connect(archive_cmd.db_path("main"))
        try:
            row = conn.execute(
                "SELECT message_id FROM messages WHERE peer_id = 7 AND message_id = 11"
            ).fetchone()
            assert row is not None
        finally:
            conn.close()
        wait_for(lambda: syncs(env) == 2, "voice push must schedule media sync")
    finally:
        running.stop(monkeypatch)


def test_in_scope_channel_push_writes_archive_without_sync(env, monkeypatch):
    user = archive_user()
    client = ArchiveClient(
        me=archive_me(),
        entities={"@alice": user, 7: user},
        dialogs=[archive_dialog(user)],
    )
    _init_archive_with_alice(env, monkeypatch, client)
    conn = store_mod.connect(archive_cmd.db_path("main"))
    try:
        store_mod.add_scope(
            conn,
            peer_id=CHANNEL,
            kind="channel",
            title="News",
            username="news",
            chat_ref="@news",
        )
        store_mod.upsert_sync_state(
            conn,
            CHANNEL,
            oldest_id=1,
            newest_id=4,
            more=False,
            kind="channel",
            title="News",
            username="news",
            chat_ref="@news",
            channel_pts=1,
            touch_sync=True,
        )
        conn.commit()
    finally:
        conn.close()

    running = Running().start()
    try:
        wait_for(lambda: syncs(env) == 1, "no initial sync")
        msg = types.Message(
            id=5,
            peer_id=types.PeerChannel(1234567890),
            date=dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
            message="channel push",
        )
        push(client, types.UpdateNewChannelMessage(message=msg, pts=2, pts_count=1))
        conn = store_mod.connect(archive_cmd.db_path("main"))
        try:
            row = conn.execute(
                "SELECT text FROM messages WHERE peer_id = ? AND message_id = 5",
                (CHANNEL,),
            ).fetchone()
            assert row is not None and row["text"] == "channel push"
            assert store_mod.get_sync_state(conn, CHANNEL)["channel_pts"] == 2
        finally:
            conn.close()
        time.sleep(0.2)
        assert syncs(env) == 1
        push(client, types.UpdateNewChannelMessage(message=msg, pts=9, pts_count=1))
        wait_for(lambda: syncs(env) == 2, "channel pts gap must trigger archive sync")
    finally:
        running.stop(monkeypatch)


def test_update_peer_id_recognizes_short_private_and_chat_updates():
    short_dm = types.UpdateShortMessage(
        id=1,
        user_id=7,
        message="hi",
        pts=2,
        pts_count=1,
        date=dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
    )
    short_chat = types.UpdateShortChatMessage(
        id=2,
        from_id=7,
        chat_id=99,
        message="yo",
        pts=3,
        pts_count=1,
        date=dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
    )
    assert serve._update_peer_id(short_dm) == 7
    assert serve._update_peer_id(short_chat) == -99


def test_listener_on_update_does_not_block_event_loop(env, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def slow_apply(*args, **kwargs):
        started.set()
        release.wait(timeout=2.0)
        return "applied"

    monkeypatch.setattr(serve.live_push, "apply_push", slow_apply)
    listener = serve.Listener("main", ["--account", "main"])
    listener.synced = time.monotonic()

    async def scenario() -> bool:
        task = asyncio.create_task(listener.on_update(new_message(types.PeerUser(7))))
        await asyncio.sleep(0.05)
        ran_while_blocked = started.is_set() and not task.done()
        release.set()
        await task
        return ran_while_blocked

    assert asyncio.run(scenario()) is True


def test_daemon_kept_reads_do_not_block_during_background_sync(
    env, monkeypatch, capsys
):
    two = CONFIG + (
        '\n[accounts.spare]\napi_id = 12345\napi_hash = "abcdef0123456789"\n'
    )
    (env / "config.toml").write_text(two)
    sessions = env / "state" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "main.session").write_bytes(b"x")
    (sessions / "spare.session").write_bytes(b"x")

    sync_entered = threading.Event()
    sync_release = threading.Event()
    orig_invoke = serve.invoke

    def blocking_sync(argv, parser, stdin=""):
        if "archive" in argv and "sync" in argv and "--account" in argv:
            idx = argv.index("--account")
            if argv[idx + 1] == "spare":
                sync_entered.set()
                sync_release.wait(timeout=3.0)
                return {"exit_code": 0, "stdout": "{}\n", "stderr": ""}
        return orig_invoke(argv, parser, stdin)

    monkeypatch.setattr(serve, "invoke", blocking_sync)
    monkeypatch.setattr(serve, "DAEMON_SCAN_SECONDS", 0.05)
    monkeypatch.setattr(
        session,
        "_make_client",
        lambda path, account, mutation_safe=False, updates=False: ConnectingClient(),
    )

    stop = threading.Event()
    thread = threading.Thread(
        target=lambda: serve.daemon(shutdown_event=stop), daemon=True
    )
    thread.start()
    try:
        wait_for(lambda: sync_entered.is_set(), "spare sync never started")
        wait_for(lambda: keep.socket_path("main").exists(), "main socket not ready")
        capsys.readouterr()
        t0 = time.monotonic()
        assert keep.try_kept(["--account", "main", "--json", "dialogs"]) == 0
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"kept read blocked on spare sync ({elapsed:.2f}s)"
    finally:
        sync_release.set()
        stop.set()
        thread.join(timeout=10)
