import json

import pytest
from telethon.errors import MessageNotModifiedError

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli import safety
from tgcli.cli import main

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))


class MutateClient(FakeClient):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.edited = []
        self.edited_entities = []
        self.deleted = []

    async def edit_message(
        self, chat, message_id, text, *, formatting_entities=None, parse_mode=()
    ):
        self.edited.append((chat, message_id, text))
        self.edited_entities.append(formatting_entities)
        return ns(id=message_id)

    async def delete_messages(self, chat, ids, revoke=True):
        self.deleted.append((chat, ids, revoke))


class UnknownPeerClient(MutateClient):
    async def delete_messages(self, chat, ids, revoke=True):
        raise ValueError(f"Cannot find any entity corresponding to {chat!r}")

    async def edit_message(
        self, chat, message_id, text, *, formatting_entities=None, parse_mode=()
    ):
        raise ValueError(f"Cannot find any entity corresponding to {chat!r}")

    async def get_input_entity(self, key):
        raise ValueError(f"Cannot find any entity corresponding to {key!r}")


class ConvergedEditClient(MutateClient):
    async def edit_message(
        self, chat, message_id, text, *, formatting_entities=None, parse_mode=()
    ):
        self.edited.append((chat, message_id, text))
        self.edited_entities.append(formatting_entities)
        raise MessageNotModifiedError(request=None)


def make_client():
    message = ns(
        id=2,
        date=None,
        sender_id=1,
        sender=None,
        text="old",
        media=None,
        reply_to_msg_id=None,
    )
    return MutateClient(messages=[message], entities={"@chan": ns(id=5, title="Chan")})


@pytest.mark.parametrize(
    ("command", "arguments", "mutation"),
    [
        ("edit", ["@chan", "2", "new"], "edited"),
        ("delete", ["@chan", "2"], "deleted"),
    ],
)
@pytest.mark.parametrize("flag", ["--readonly", "TGCLI_READONLY", "TGCLI_NO_SEND"])
def test_mutations_are_blocked_by_gates(
    config_env, monkeypatch, capsys, command, arguments, mutation, flag
):
    client = make_client()
    make_session_fake(monkeypatch, client)
    if flag.startswith("TGCLI_"):
        monkeypatch.setenv(flag, "1")
        argv = [command, *arguments, "--json"]
    else:
        argv = [flag, command, *arguments, "--json"]

    assert main(argv) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"
    assert getattr(client, mutation) == []


def test_edit_updates_message_and_audits(config_env, monkeypatch, capsys):
    client = make_client()
    make_session_fake(monkeypatch, client)

    assert main(["edit", "@chan", "2", "new", "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == {"message_id": 2}
    assert client.edited == [("@chan", 2, "new")]
    actions = [
        json.loads(line)["action"]
        for line in safety.audit_path().read_text().splitlines()
    ]
    assert actions == ["edit", "edit-result"]


def test_edit_renders_html_format(config_env, monkeypatch, capsys):
    client = make_client()
    make_session_fake(monkeypatch, client)

    assert (
        main(
            [
                "edit",
                "@chan",
                "2",
                "до <tg-spoiler>секрет</tg-spoiler>",
                "--format",
                "html",
                "--json",
            ]
        )
        == 0
    )

    assert json.loads(capsys.readouterr().out) == {"message_id": 2}
    assert client.edited == [("@chan", 2, "до секрет")]
    assert len(client.edited_entities[0]) == 1


def test_edit_treats_message_not_modified_as_success(config_env, monkeypatch, capsys):
    base = make_client()
    client = ConvergedEditClient(messages=base._messages, entities=base._entities)
    make_session_fake(monkeypatch, client)

    assert main(["edit", "@chan", "2", "new", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"message_id": 2}
    assert client.edited == [("@chan", 2, "new")]


def test_delete_revokes_and_audits(config_env, monkeypatch, capsys):
    client = make_client()
    make_session_fake(monkeypatch, client)

    assert main(["delete", "@chan", "2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"message_id": 2}
    assert client.deleted == [("@chan", [2], True)]
    actions = [
        json.loads(line)["action"]
        for line in safety.audit_path().read_text().splitlines()
    ]
    assert actions == ["delete", "delete-result"]


def test_delete_reports_unknown_dialog_as_not_found(config_env, monkeypatch, capsys):
    base = make_client()
    client = UnknownPeerClient(messages=base._messages, entities=base._entities)
    make_session_fake(monkeypatch, client)

    assert main(["delete", "@gone", "2", "--json"]) == 4
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "NOT_FOUND"


def test_edit_reports_unknown_dialog_as_not_found(config_env, monkeypatch, capsys):
    base = make_client()
    client = UnknownPeerClient(messages=base._messages, entities=base._entities)
    make_session_fake(monkeypatch, client)

    assert main(["edit", "@gone", "2", "new", "--json"]) == 4
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "NOT_FOUND"
