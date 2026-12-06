"""The kept connection: `tg` read commands answered by a `tg-serve --keep`."""

import datetime as dt
import json
import shutil
import tempfile
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import ns
from tests.fakes.connecting import ConnectingClient, install
from tgcli import keep, serve, session
from tgcli.config import Account
from tgcli.errors import PolicyError

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"

[accounts.other]
api_id = 12345
api_hash = "abcdef0123456789"
"""

MAIN = Account("main", 12345, "abcdef0123456789", "main")


@pytest.fixture
def env(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="tgk"))
    (root / "config.toml").write_text(CONFIG)
    monkeypatch.setenv("TGCLI_CONFIG", str(root / "config.toml"))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(root / "state"))
    monkeypatch.delenv("TGCLI_KEEP", raising=False)
    monkeypatch.delenv("TGCLI_ACCOUNT", raising=False)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def dialog(name: str, id_: int):
    return ns(
        id=id_,
        name=name,
        is_channel=False,
        is_group=False,
        entity=ns(username=None),
        unread_count=0,
        date=dt.datetime(2026, 11, 9, 12, 0, tzinfo=dt.UTC),
    )


class Keeper:
    """A keeper on a thread, standing in for the process `tg` would start."""

    def __init__(self, alias="main", role=None, idle=30.0):
        self.code = None
        self.alias, self.role, self.idle = alias, role, idle
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        self.code = serve.keep(self.alias, self.role, self.idle)

    def start(self):
        self.thread.start()
        name = keep.key(self.alias, self.role)
        deadline = time.monotonic() + 5
        while not keep.socket_path(name).exists() and self.thread.is_alive():
            assert time.monotonic() < deadline, "keeper never listened"
            time.sleep(0.01)
        return self

    def poll(self):
        return None if self.thread.is_alive() else self.code

    def stop(self):
        if self.thread.is_alive():
            keep.ask(keep.key(self.alias, self.role), {"release": True})
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


@pytest.fixture
def started(monkeypatch):
    """Record every keeper `tg` starts, running each on a thread."""
    keepers = []

    def spawn(alias, role, idle):
        keeper = Keeper(alias, role, idle)
        keepers.append(keeper)
        keeper.thread.start()
        return keeper

    monkeypatch.setattr(keep, "_spawn", spawn)
    yield keepers
    for keeper in keepers:
        keeper.stop()


def request(argv: list[str], **extra) -> dict:
    return {
        "argv": argv,
        "env": keep.tgcli_env(),
        "fingerprint": keep.fingerprint(),
        **extra,
    }


def test_the_first_read_starts_a_keeper_and_later_reads_reuse_its_connection(
    env, monkeypatch, started, capsys
):
    client = ConnectingClient(dialogs=[dialog("Alice", 1), dialog("Bob", 2)])
    install(monkeypatch, client)

    assert keep.try_kept(["--json", "dialogs", "--limit", "5"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert keep.try_kept(["dialogs", "--json", "--limit", "1"]) == 0
    second = json.loads(capsys.readouterr().out)

    assert [d["name"] for d in first["dialogs"]] == ["Alice", "Bob"]
    assert [d["name"] for d in second["dialogs"]] == ["Alice"]
    assert len(started) == 1, "one keeper for both calls"
    assert (started[0].alias, started[0].role) == ("main", None)
    assert client.connects == 1, "the session was opened once"


def test_a_kept_read_prints_and_exits_like_the_command_itself(
    env, monkeypatch, started, capsys
):
    install(monkeypatch, ConnectingClient(dialogs=[dialog("Alice", 1)]))

    code = keep.try_kept(["--json", "read", "--limit", "5", "--", "nobody-here"])

    out = capsys.readouterr().out
    assert code == 4
    assert json.loads(out)["error"]["code"] == "NOT_FOUND"


def test_each_kept_read_is_journaled(env, monkeypatch, started, capsys):
    install(monkeypatch, ConnectingClient(dialogs=[dialog("Alice", 1)]))

    keep.try_kept(["--json", "dialogs"])
    keep.try_kept(["--json", "dialogs"])

    journal = (env / "state" / "invocations.jsonl").read_text().splitlines()
    assert [json.loads(row)["command"] for row in journal] == ["dialogs", "dialogs"]


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "send", "@chat", "hello", "--preview"],
        ["--json", "send", "--commit", "abc"],
        ["--json", "run", "-"],
        ["--json", "clone", "sync", "--all"],
        ["--json", "archive", "read", "chat"],
        ["--json", "accounts", "list"],
        ["read", "--help"],
        ["--version"],
        [],
    ],
)
def test_only_short_reads_go_to_a_keeper(env, monkeypatch, started, argv):
    install(monkeypatch, ConnectingClient())

    assert keep.try_kept(argv) is None
    assert started == [], "nothing was started for it"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["read", "chat"], (None, None)),
        (["media", "manifest", "@chan"], (None, None)),
        (["--account", "other", "media", "manifest", "@chan"], ("other", None)),
        (["media", "download", "@chan"], None),
        (["--account", "other", "--json", "read", "chat"], ("other", None)),
        (["--timeout", "5", "search", "--all", "x"], (None, None)),
        (["read", "chat", "--account=other"], ("other", None)),
        (["--session-role", "job", "dialogs"], (None, "job")),
        (["search", "--all", "--", "--account", "other"], (None, None)),
        (["--account"], None),
        (["--max-runtime", "read", "clone", "sync"], None),
        (["--timeout", "soon", "read", "chat"], None),
    ],
)
def test_target_reads_the_session_flags_wherever_they_stand(argv, expected):
    found = keep.target(argv)
    assert (found and (found.account, found.role)) == expected


@pytest.mark.parametrize(
    ("argv", "timeout"),
    [
        (["read", "chat"], 60.0),
        (["--timeout", "5", "read", "chat"], 5.0),
        (["read", "chat", "--timeout=2.5"], 2.5),
        (["--timeout", "0", "read", "chat"], None),
        (["--timeout", "inf", "read", "chat"], None),
        (["media", "manifest", "@chan"], None),
        (["--timeout", "12", "media", "manifest", "@chan"], 12.0),
    ],
)
def test_target_reads_the_timeout_the_command_will_use(argv, timeout):
    found = keep.target(argv)
    assert found is not None and found.timeout == timeout


def test_a_keeper_refuses_what_is_not_a_kept_read_for_its_session(
    env, monkeypatch, started
):
    client = ConnectingClient(dialogs=[dialog("Alice", 1)])
    install(monkeypatch, client)
    keeper = Keeper().start()
    started.append(keeper)

    refused = [
        request(["--json", "send", "@chat", "hello", "--preview"]),
        request(["--json", "run", "-"]),
        request(["--json", "--account", "other", "dialogs"]),
        request(["--json", "--session-role", "job", "dialogs"]),
        request(["--json", "dialogs"], env={**keep.tgcli_env(), "TGCLI_CONFIG": "/x"}),
        request(["--json", "dialogs"], env={"PATH": "/bin"}),
        request(["--json", "no-such-command"]),
        {**request([]), "argv": "dialogs"},
    ]

    for payload in refused:
        assert keep.ask("main", payload) == {"declined": True}, payload
    assert keeper.poll() is None, "it keeps serving"
    assert keep.ask("main", request(["--json", "dialogs"]))["exit_code"] == 0
    assert client.call_requests == [], "nothing refused reached Telegram"


def test_a_request_runs_under_its_callers_environment(env, monkeypatch, started):
    install(monkeypatch, ConnectingClient(dialogs=[dialog("Alice", 1)]))
    keeper = Keeper().start()
    started.append(keeper)
    caller = {**keep.tgcli_env(), "TGCLI_ACCOUNT": "other"}

    theirs = keep.ask("main", request(["--json", "dialogs"], env=caller))
    ours = keep.ask("main", request(["--json", "dialogs"]))

    assert theirs == {"declined": True}, "TGCLI_ACCOUNT chose another session"
    assert ours["exit_code"] == 0, "the caller's variables did not stay behind"


def test_another_tg_process_takes_the_session_from_a_keeper(env, monkeypatch, started):
    install(monkeypatch, ConnectingClient(dialogs=[dialog("Alice", 1)]))
    keeper = Keeper().start()
    started.append(keeper)
    path = session.session_path(MAIN)
    assert session.lock_file_held(path.with_suffix(".lock")) is True

    with session.session_file_lock(path, busy_error=PolicyError):
        assert keeper.poll() == 0, "the keeper let go and exited"

    assert not keep.socket_path("main").exists()


def test_a_keeper_nobody_can_reach_is_told_to_go_through_a_file(
    env, monkeypatch, started
):
    install(monkeypatch, ConnectingClient())
    monkeypatch.setattr(serve, "RELEASE_POLL_SECONDS", 0.05)
    keeper = Keeper().start()
    started.append(keeper)

    def unreachable(name, payload, wait=0.0):
        raise PermissionError("sandboxed")

    monkeypatch.setattr(keep, "ask", unreachable)

    assert keep.try_kept(["--json", "dialogs"]) is None, "no waiting for it"
    with session.session_file_lock(session.session_path(MAIN)):
        assert keeper.poll() == 0

    assert not keep.release_path("main").exists()


def test_a_busy_keeper_is_told_to_go_through_the_file(env, monkeypatch, started):
    install(monkeypatch, ConnectingClient())
    monkeypatch.setattr(serve, "RELEASE_POLL_SECONDS", 0.05)
    keeper = Keeper().start()
    started.append(keeper)

    def busy(name, payload, wait=0.0):
        raise keep.ReplyTimeout

    monkeypatch.setattr(keep, "ask", busy)

    with session.session_file_lock(session.session_path(MAIN)):
        assert keeper.poll() == 0, "the keeper saw the release file and let go"


def test_a_read_without_a_deadline_waits_for_its_reply(env, monkeypatch):
    waits = []

    def answered(name, payload, wait=0.0):
        waits.append(wait)
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(keep, "ask", answered)

    assert keep.try_kept(["--timeout", "0", "--json", "dialogs"]) == 0
    assert waits == [None], "no deadline means no wait limit"


def test_a_kept_session_is_not_reported_locked(env, monkeypatch, started):
    install(monkeypatch, ConnectingClient())
    path = session.session_path(MAIN)
    keeper = Keeper().start()
    started.append(keeper)

    assert session.lock_held(path) is False
    assert session.lock_free(path) is True


def test_a_keeper_from_older_code_retires(env, monkeypatch, started):
    install(monkeypatch, ConnectingClient(dialogs=[dialog("Alice", 1)]))
    keeper = Keeper().start()
    started.append(keeper)

    reply = keep.ask("main", request(["--json", "dialogs"], fingerprint="older"))

    assert reply == {"declined": True}
    keeper.thread.join(timeout=5)
    assert keeper.poll() == 0


def test_a_keeper_retires_after_the_machine_slept(env, monkeypatch, started):
    client = ConnectingClient(dialogs=[dialog("Alice", 1)])
    install(monkeypatch, client)
    keeper = Keeper().start()
    started.append(keeper)
    wall = time.time
    monkeypatch.setattr(serve.time, "time", lambda: wall() + 60)

    reply = keep.ask("main", request(["--json", "dialogs"]))

    assert reply == {"declined": True}
    keeper.thread.join(timeout=5)
    assert keeper.poll() == 0
    assert client.iter_dialogs_calls == [], "the stale connection was not used"


def test_an_idle_keeper_exits_and_frees_the_session(env, monkeypatch):
    client = ConnectingClient()
    install(monkeypatch, client)

    assert serve.keep("main", None, 0.05) == 0

    assert client.connects == 1 and client.connected is False
    assert not keep.socket_path("main").exists()
    assert session.lock_file_held(session.session_path(MAIN).with_suffix(".lock")) is (
        False
    )


def test_no_keeper_starts_while_the_session_is_in_use(env, monkeypatch):
    client = ConnectingClient()
    install(monkeypatch, client)
    path = session.session_path(MAIN)
    path.parent.mkdir(parents=True)

    with session.session_file_lock(path):
        assert serve.keep("main", None, 30.0) == serve.KEEP_BUSY

    assert client.connects == 0


def test_no_keeper_is_started_for_a_session_another_process_holds(
    env, monkeypatch, started
):
    install(monkeypatch, ConnectingClient())
    path = session.session_path(MAIN)
    path.parent.mkdir(parents=True)

    with session.session_file_lock(path):
        assert keep.try_kept(["--json", "dialogs"]) is None

    assert started == []


def test_only_one_keeper_holds_a_session(env, monkeypatch, started):
    install(monkeypatch, ConnectingClient())
    keeper = Keeper().start()
    started.append(keeper)

    assert serve.keep("main", None, 30.0) == serve.KEEP_BUSY


def test_tgcli_keep_zero_turns_the_keeper_off(env, monkeypatch, started):
    install(monkeypatch, ConnectingClient())
    monkeypatch.setenv("TGCLI_KEEP", "0")

    assert keep.try_kept(["--json", "dialogs"]) is None
    assert started == []


def test_a_keeper_that_cannot_start_leaves_the_command_to_this_process(
    env, monkeypatch
):
    monkeypatch.setattr(keep, "_spawn", lambda alias, role, idle: ns(poll=lambda: 3))

    assert keep.try_kept(["--json", "dialogs"]) is None


def test_an_unknown_account_is_left_to_the_command_to_report(env, started):
    assert keep.try_kept(["--account", "nobody", "--json", "dialogs"]) is None
    assert started == []


def test_concurrent_kept_reads_overlap_without_mixing_output(env, monkeypatch, started):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    class ConcurrentDialogsClient(ConnectingClient):
        def __init__(self, dialogs):
            super().__init__(dialogs=dialogs)
            self.in_flight = 0
            self.max_in_flight = 0
            self._both_entered = asyncio.Event()

        async def iter_dialogs(self, *args, **kwargs):
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            if self.in_flight >= 2:
                self._both_entered.set()
            try:
                await asyncio.wait_for(self._both_entered.wait(), timeout=2.0)
                async for row in super().iter_dialogs(*args, **kwargs):
                    yield row
            finally:
                self.in_flight -= 1

    client = ConcurrentDialogsClient(dialogs=[dialog("Alice", 1), dialog("Bob", 2)])
    install(monkeypatch, client)
    keeper = Keeper().start()
    started.append(keeper)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_fut = pool.submit(
            keep.ask, "main", request(["--json", "dialogs", "--limit", "1"])
        )
        second_fut = pool.submit(
            keep.ask, "main", request(["--json", "dialogs", "--limit", "2"])
        )
        first = first_fut.result(timeout=5)
        second = second_fut.result(timeout=5)

    assert client.max_in_flight == 2
    assert first["exit_code"] == 0 and second["exit_code"] == 0
    assert [d["name"] for d in json.loads(first["stdout"])["dialogs"]] == ["Alice"]
    assert [d["name"] for d in json.loads(second["stdout"])["dialogs"]] == [
        "Alice",
        "Bob",
    ]


def test_media_manifest_goes_through_the_keeper(env, monkeypatch, started, capsys):
    class ManifestClient(ConnectingClient):
        async def get_entity(self, chat):
            return ns(id=42, title="Chan", username="chan")

        async def iter_messages(self, entity, limit=None, wait_time=None):
            yield ns(
                id=10,
                date=dt.datetime(2026, 11, 9, 12, 0, tzinfo=dt.UTC),
                media=ns(photo=object()),
                photo=object(),
                video=None,
                voice=None,
                audio=None,
                document=None,
                sticker=None,
                gif=None,
                file=ns(size=123, mime_type="image/jpeg", name="a.jpg"),
            )

    client = ManifestClient()
    install(monkeypatch, client)

    assert keep.try_kept(["--json", "media", "manifest", "@chan"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 1
    assert payload["items"][0]["message_id"] == 10
    assert len(started) == 1
    assert client.connects == 1
