"""On the owner's Mac a commit writes only after a native dialog says so."""

import json
import subprocess
import time
from types import SimpleNamespace

import pytest
from telethon.tl import functions

from tests.conftest import make_session_fake
from tests.fakes.clone_init import CloneInitClient
from tests.test_cli_forward import make_client as forward_client
from tests.test_cli_mutate import make_client as mutate_client
from tests.test_cli_send import SendClient
from tgcli import desktop, safety, serve
from tgcli.cli import main
from tgcli.parser import build_parser

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""

CONFIRMED = SimpleNamespace(returncode=0, stdout="confirmed\n", stderr="")
CANCELLED = SimpleNamespace(
    returncode=1, stdout="", stderr="0:120: execution error: User canceled. (-128)\n"
)
CANCELLED_RU = SimpleNamespace(
    returncode=1, stdout="", stderr="execution error: Отменено пользователем. (-128)"
)
NO_ANSWER = SimpleNamespace(returncode=0, stdout="unanswered\n", stderr="")
NO_GUI = SimpleNamespace(
    returncode=1, stdout="", stderr="execution error: No user interaction. (-1713)"
)
ODD_OUTPUT = SimpleNamespace(returncode=0, stdout="Send\n", stderr="")


class Osascript:
    """The `osascript` process behind the dialog: keeps what it was given and
    answers as told, after `delay` seconds of a person thinking."""

    def __init__(self, monkeypatch):
        self.calls = []
        self.answer: object = CONFIRMED
        self.delay = 0.0
        real_run = subprocess.run

        def run(argv, **kwargs):
            if argv[0] != "osascript":
                return real_run(argv, **kwargs)
            self.calls.append((argv, kwargs.get("input")))
            time.sleep(self.delay)
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer

        monkeypatch.setattr(desktop.subprocess, "run", run)

    @property
    def scripts(self) -> list[str]:
        return [script for _argv, script in self.calls]


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    return path


@pytest.fixture
def osascript(monkeypatch):
    return Osascript(monkeypatch)


@pytest.fixture
def mac(monkeypatch, osascript):
    monkeypatch.setattr(desktop, "dialog_available", lambda: True)
    return osascript


WRITES = {
    "send": (
        SendClient,
        ["send", "@alice", "hello"],
        lambda client: client.requests,
        ["Send this message?", "To: Alice", "Account: main", "hello", '"Send"'],
    ),
    "edit": (
        mutate_client,
        ["edit", "@chan", "2", "new"],
        lambda client: client.edited,
        ["Edit your message?", "Chat: Chan", "Before:\\nold", "After:\\nnew"],
    ),
    "delete": (
        mutate_client,
        ["delete", "@chan", "2"],
        lambda client: client.deleted,
        ["Delete this message for everyone?", "Chat: Chan", "old", '"Delete"'],
    ),
    "forward": (
        forward_client,
        ["forward", "@chan", "42", "@alice"],
        lambda client: client.forwards,
        ["From: Chan", "To: Alice", "Q3 report", '"Forward"'],
    ),
}


def preview(argv: list[str], capsys) -> str:
    assert main([*argv, "--preview", "--json"]) == 0
    return json.loads(capsys.readouterr().out)["preview_id"]


def audited(action: str) -> list[dict]:
    path = safety.audit_path()
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return [row for row in rows if row["action"] == action]


@pytest.mark.parametrize("kind", WRITES)
def test_a_confirmed_commit_writes_once_what_the_dialog_showed(
    config_path, mac, monkeypatch, capsys, kind
):
    make, argv, writes, shown = WRITES[kind]
    client = make()
    make_session_fake(monkeypatch, client)
    preview_id = preview(argv, capsys)
    assert mac.calls == []

    assert main([kind, "--commit", preview_id, "--json"]) == 0

    assert len(writes(client)) == 1
    [(command, script)] = mac.calls
    assert command == ["osascript", "-"]
    for text in shown:
        assert text in script


@pytest.mark.parametrize("kind", WRITES)
def test_a_declined_commit_writes_nothing(config_path, mac, monkeypatch, capsys, kind):
    make, argv, writes, _shown = WRITES[kind]
    client = make()
    make_session_fake(monkeypatch, client)
    preview_id = preview(argv, capsys)
    mac.answer = CANCELLED

    assert main([kind, "--commit", preview_id, "--json"]) == 2

    assert writes(client) == []
    assert audited(kind) == []


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (CANCELLED, "declined this send"),
        (CANCELLED_RU, "declined this send"),
        (NO_ANSWER, "did not answer"),
        (NO_GUI, "could not be shown"),
        (ODD_OUTPUT, "could not be shown"),
        (OSError("osascript vanished"), "could not be shown"),
        (subprocess.TimeoutExpired("osascript", 125), "did not answer"),
    ],
    ids=["cancel", "cancel-localized", "no-answer", "no-gui", "odd", "oserror", "hung"],
)
def test_anything_but_a_click_blocks_and_keeps_the_preview(
    config_path, mac, monkeypatch, capsys, answer, reason
):
    client = SendClient()
    make_session_fake(monkeypatch, client)
    preview_id = preview(["send", "@alice", "hello"], capsys)
    mac.answer = answer

    assert main(["send", "--commit", preview_id, "--json"]) == 2

    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "BLOCKED"
    assert reason in error["message"]
    assert "nothing reached Telegram" in error["message"]
    assert client.requests == []
    assert audited("send") == []

    mac.answer = CONFIRMED
    assert main(["send", "--commit", preview_id, "--json"]) == 0
    assert [request.message for request in client.requests] == ["hello"]


@pytest.mark.parametrize(("answer", "code"), [(CANCELLED, 2), (CONFIRMED, 0)])
def test_clone_init_creates_its_chats_only_after_a_click(
    config_path, mac, monkeypatch, capsys, answer, code
):
    client = CloneInitClient()
    make_session_fake(monkeypatch, client)
    assert main(["clone", "init", "@source", "--json"]) == 0
    preview_id = json.loads(capsys.readouterr().out)["preview_id"]
    client.requests.clear()
    mac.answer = answer

    assert main(["clone", "init", "@source", "--commit", preview_id, "--json"]) == code

    created = [
        request
        for request in client.requests
        if isinstance(request, functions.channels.CreateChannelRequest)
    ]
    assert len(created) == (1 if code == 0 else 0)
    [script] = mac.scripts
    assert "Create a copy of this chat?" in script
    assert "Source: Source channel (channel)" in script


def test_off_a_mac_a_commit_writes_without_a_dialog(
    config_path, osascript, monkeypatch, capsys
):
    client = SendClient()
    make_session_fake(monkeypatch, client)
    preview_id = preview(["send", "@alice", "hello"], capsys)

    assert main(["send", "--commit", preview_id, "--json"]) == 0

    assert len(client.requests) == 1
    assert osascript.calls == []


def test_the_owner_can_turn_the_dialog_off_in_the_config(
    config_path, mac, monkeypatch, capsys
):
    config_path.write_text(SAMPLE + "\n[commit]\ndialog = false\n")
    client = SendClient()
    make_session_fake(monkeypatch, client)
    preview_id = preview(["send", "@alice", "hello"], capsys)

    assert main(["send", "--commit", preview_id, "--json"]) == 0

    assert len(client.requests) == 1
    assert mac.calls == []


@pytest.mark.parametrize(
    "config", [SAMPLE + '\n[commit]\ndialog = "no"\n', "commit = false\n" + SAMPLE]
)
def test_an_unclear_dialog_setting_is_a_config_error(
    config_path, mac, monkeypatch, capsys, config
):
    client = SendClient()
    make_session_fake(monkeypatch, client)
    preview_id = preview(["send", "@alice", "hello"], capsys)
    config_path.write_text(config)

    assert main(["send", "--commit", preview_id, "--json"]) == 3

    assert client.requests == []
    assert mac.calls == []


def test_commit_argv_cannot_change_what_the_owner_approves(
    config_path, mac, monkeypatch, capsys
):
    client = SendClient()
    make_session_fake(monkeypatch, client)
    preview_id = preview(["send", "@alice", "hello"], capsys)

    assert main(["send", "@bob", "evil", "--commit", preview_id]) == 1
    assert mac.calls == []

    assert main(["send", "--commit", preview_id, "--json"]) == 0
    [script] = mac.scripts
    assert "hello" in script and "evil" not in script and "@bob" not in script
    assert [request.message for request in client.requests] == ["hello"]


def test_the_owner_has_longer_than_the_timeout_to_answer(
    config_path, mac, monkeypatch, capsys
):
    client = SendClient()
    make_session_fake(monkeypatch, client)
    preview_id = preview(["send", "@alice", "hello"], capsys)
    mac.delay = 1.5

    assert main(["--timeout", "0.2", "send", "--commit", preview_id]) == 0

    assert len(client.requests) == 1


def test_tg_serve_asks_before_a_commit_too(config_path, mac, monkeypatch, capsys):
    client = SendClient()
    make_session_fake(monkeypatch, client)
    preview_id = preview(["send", "@alice", "hello"], capsys)
    mac.answer = CANCELLED

    result = serve.invoke(
        ["--account", "main", "--json", "send", "--commit", preview_id],
        build_parser(),
    )

    assert result["exit_code"] == 2
    assert len(mac.calls) == 1
    assert client.requests == []
