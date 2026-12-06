"""tg-serve: many `tg` invocations over one held session."""

import asyncio
import datetime as dt
import io
import json
import threading

import pytest
from telethon import errors as telethon_errors

from tests.conftest import ns
from tests.fakes.connecting import ConnectingClient, install
from tgcli import serve, session
from tgcli.config import Account

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    return tmp_path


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


def run_serve(requests: list, role=None) -> tuple[int, list[dict]]:
    lines = "".join(
        (r if isinstance(r, str) else json.dumps(r)) + "\n" for r in requests
    )
    replies = io.StringIO()
    code = serve.serve(None, role, io.StringIO(lines), replies)
    return code, [json.loads(line) for line in replies.getvalue().splitlines()]


def test_serves_several_commands_over_one_connection(env, monkeypatch):
    client = ConnectingClient(dialogs=[dialog("Alice", 1), dialog("Bob", 2)])
    made = install(monkeypatch, client)

    code, replies = run_serve(
        [{"argv": ["dialogs", "--limit", "5"]}, {"argv": ["dialogs", "--limit", "1"]}]
    )

    assert code == 0
    assert replies[0] == {"ready": True, "account": "main", "role": None}
    first, second = (json.loads(r["stdout"]) for r in replies[1:])
    assert [d["name"] for d in first["dialogs"]] == ["Alice", "Bob"]
    assert [d["name"] for d in second["dialogs"]] == ["Alice"]
    assert all(r["exit_code"] == 0 for r in replies[1:])
    assert len(made) == 1 and client.connects == 1, "one client, connected once"
    assert client.connected is False, "the held session is closed when stdin ends"


def test_session_stays_locked_while_served(env, monkeypatch):
    client = ConnectingClient(dialogs=[dialog("Alice", 1)])
    install(monkeypatch, client)
    path = session.session_path(Account("main", 12345, "h", "main"))
    seen = []
    original = serve.handle

    def handle(line, prefix, parser):
        seen.append(session.lock_held(path))
        return original(line, prefix, parser)

    monkeypatch.setattr(serve, "handle", handle)

    run_serve([{"argv": ["dialogs"]}])

    assert seen == [True]
    assert session.lock_held(path) is False


def test_a_request_cannot_choose_another_account_or_role(env, monkeypatch):
    install(monkeypatch, ConnectingClient())

    _, replies = run_serve(
        [
            {"argv": ["--account", "other", "dialogs"]},
            {"argv": ["dialogs", "--session-role=job"]},
            {"argv": ["search", "--all", "--", "--account"]},
        ]
    )

    for reply in replies[1:3]:
        assert reply["exit_code"] == 1
        assert "fixed by tg-serve" in json.loads(reply["stdout"])["error"]["message"]
    assert "fixed by tg-serve" not in replies[3]["stdout"], "after -- it is text"


def test_bad_request_lines_answer_and_the_server_keeps_going(env, monkeypatch):
    install(monkeypatch, ConnectingClient(dialogs=[dialog("Alice", 1)]))

    _, replies = run_serve(["not json", {"argv": []}, {"argv": ["dialogs"]}])

    assert [r["exit_code"] for r in replies[1:]] == [1, 1, 0]
    assert json.loads(replies[1]["stdout"])["error"]["code"] == "USAGE"


def test_mutations_on_the_held_client_are_never_retried_blind(env, monkeypatch):
    client = ConnectingClient()
    install(monkeypatch, client)
    account = Account("main", 12345, "h", "main")

    async def scenario():
        async with session.hold(account):
            async with session.client(account, mutation_safe=True) as tg:
                client.retries_seen.append(
                    (tg._request_retries, tg.flood_sleep_threshold)
                )
            async with session.client(account) as tg:
                client.retries_seen.append(
                    (tg._request_retries, tg.flood_sleep_threshold)
                )

    asyncio.run(scenario())

    assert client.retries_seen == [(0, 0), (5, 30)]


def test_held_client_reconnects_after_a_drop(env, monkeypatch):
    client = ConnectingClient()
    install(monkeypatch, client)
    account = Account("main", 12345, "h", "main")

    async def scenario():
        async with session.hold(account):
            client.connected = False
            async with session.client(account) as tg:
                assert tg.is_connected()

    asyncio.run(scenario())

    assert client.connects == 2


def test_revoked_held_session_reads_as_reauthentication(env, monkeypatch):
    client = ConnectingClient()
    install(monkeypatch, client)
    account = Account("main", 12345, "h", "main")

    async def scenario():
        async with session.hold(account):
            async with session.client(account):
                raise telethon_errors.AuthKeyUnregisteredError(request=None)

    with pytest.raises(session.ConfigError, match="needs reauthentication"):
        asyncio.run(scenario())


def test_failed_start_answers_on_stdout_with_the_contract_error(
    env, monkeypatch, capsys
):
    install(monkeypatch, ConnectingClient(authorized=False))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    code = serve.main([])

    error = json.loads(capsys.readouterr().out)["error"]
    assert code == 3 and error["code"] == "CONFIG"
    assert "not authorized" in error["message"]


def test_what_a_command_installs_on_the_client_ends_with_it(env, monkeypatch):
    client = ConnectingClient(dialogs=[dialog("Alice", 1)])
    install(monkeypatch, client)
    calls = []
    original = serve.handle

    def handle(line, prefix, parser):
        reply = original(line, prefix, parser)
        calls.append(client._call)
        return reply

    monkeypatch.setattr(serve, "handle", handle)

    _, replies = run_serve(
        [{"argv": ["dialogs"]}, {"argv": ["run", "-"], "stdin": "x = 1\n"}]
    )

    assert [r["exit_code"] for r in replies[1:]] == [0, 0]
    assert calls[1] == calls[0], "tg run's read-only gate stayed on the client"


def test_a_timed_out_step_finishes_its_cleanup_before_the_next_starts(monkeypatch):
    from tgcli import deadline, loop
    from tgcli.errors import CommandTimeoutError

    monkeypatch.setattr(deadline, "GRACE", 0.01)
    cleaned = []

    async def slow():
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.05)
            cleaned.append(True)

    event_loop = asyncio.new_event_loop()
    thread = threading.Thread(target=event_loop.run_forever, daemon=True)
    thread.start()
    try:
        with loop.running_on(event_loop), pytest.raises(CommandTimeoutError):
            deadline.run(slow(), 0.05)
        assert cleaned == [True]
    finally:
        event_loop.call_soon_threadsafe(event_loop.stop)
        thread.join(5)


def test_doctor_connect_checks_the_held_session_instead_of_its_own_lock(
    env, monkeypatch
):
    client = ConnectingClient(me=ns(id=7, username="owner", first_name="O"))
    install(monkeypatch, client)

    code, replies = run_serve([{"argv": ["--json", "doctor", "--connect"]}])

    [report] = json.loads(replies[1]["stdout"])["accounts"]
    assert report["checks"]["lock_free"] is True
    assert report["checks"]["authorized"] is True
    assert report["user"]["id"] == 7


def test_tg_mcp_command_and_untrusted_contract_surface():
    """External connector (tg-mcp) relies on these tg-serve commands and fencing API."""
    from tgcli.mcp import untrusted
    from tgcli.registry import COMMANDS

    required_commands = {
        "dialogs",
        "read",
        "search",
        "message",
        "info",
        "resolve",
        "send",
        "run",
    }
    assert required_commands <= set(COMMANDS)
    wrapped, report = untrusted.wrap({"text": "hello"}, "0123456789ab")
    assert wrapped["text"].startswith(untrusted.OPEN.format(nonce="0123456789ab"))
    assert wrapped["text"].endswith(untrusted.CLOSE.format(nonce="0123456789ab"))
    assert callable(untrusted.neutralize)
    assert {"nonce", "wrapped", "neutralized", "signals"} <= set(vars(report))


def test_serve_multiplexes_id_tagged_reads_concurrently(env, monkeypatch):
    class BarrierClient(ConnectingClient):
        def __init__(self, dialogs):
            super().__init__(dialogs=dialogs)
            self.in_flight = 0
            self.max_in_flight = 0
            self._both = asyncio.Event()

        async def iter_dialogs(self, *args, **kwargs):
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            if self.in_flight >= 2:
                self._both.set()
            try:
                await asyncio.wait_for(self._both.wait(), timeout=2.0)
                async for row in super().iter_dialogs(*args, **kwargs):
                    yield row
            finally:
                self.in_flight -= 1

    client = BarrierClient(dialogs=[dialog("Alice", 1), dialog("Bob", 2)])
    install(monkeypatch, client)

    code, replies = run_serve(
        [
            {"id": "a", "argv": ["dialogs", "--limit", "1"]},
            {"id": "b", "argv": ["dialogs", "--limit", "2"]},
        ]
    )

    assert code == 0
    assert client.max_in_flight == 2
    by_id = {row["id"]: row for row in replies[1:]}
    assert set(by_id) == {"a", "b"}
    assert [d["name"] for d in json.loads(by_id["a"]["stdout"])["dialogs"]] == ["Alice"]
    assert [d["name"] for d in json.loads(by_id["b"]["stdout"])["dialogs"]] == [
        "Alice",
        "Bob",
    ]


def test_fast_invoke_kept_json_bypasses_cli_main_and_logs_invocation(env, monkeypatch):
    install(monkeypatch, ConnectingClient(dialogs=[dialog("Alice", 1)]))

    def fail_cli_main(*args, **kwargs):
        raise AssertionError("fast kept json read must not go through cli.main")

    monkeypatch.setattr(serve.cli, "main", fail_cli_main)
    code, replies = run_serve([{"argv": ["dialogs", "--limit", "1"]}])

    assert code == 0
    assert replies[1]["exit_code"] == 0
    assert [d["name"] for d in json.loads(replies[1]["stdout"])["dialogs"]] == ["Alice"]
    journal = env / "state" / "invocations.jsonl"
    rows = [json.loads(line) for line in journal.read_text().splitlines()]
    assert any(row["command"] == "dialogs" and row["exit_code"] == 0 for row in rows)
