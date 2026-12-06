import datetime as dt
import json

import pytest
from telethon.errors import RandomIdDuplicateError
from telethon.tl import functions, types

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli import safety
from tgcli.cli import main

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""

WHEN = dt.datetime(2026, 11, 18, 9, 0, tzinfo=dt.UTC)
CHAN_PEER = types.InputPeerChannel(channel_id=5, access_hash=50)
ALICE_PEER = types.InputPeerUser(user_id=7, access_hash=70)


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))


class ForwardClient(FakeClient):
    """Telegram confirms a forward by echoing its random_id with the new id."""

    peers = {"@chan": CHAN_PEER, "@alice": ALICE_PEER}

    def __init__(self, *, outcomes=(), **kwargs):
        super().__init__(**kwargs)
        self.forwards = []
        self._outcomes = list(outcomes)

    async def get_input_entity(self, key):
        if key not in self.peers:
            raise ValueError(f"Cannot find any entity corresponding to {key!r}")
        return self.peers[key]

    async def __call__(self, request):
        if not isinstance(request, functions.messages.ForwardMessagesRequest):
            return await super().__call__(request)
        self.forwards.append(request)
        if self._outcomes:
            raise self._outcomes.pop(0)
        return ns(
            updates=[types.UpdateMessageID(id=77, random_id=request.random_id[0])]
        )


def make_report(**overrides):
    fields = {
        "id": 42,
        "date": WHEN,
        "sender_id": 1,
        "sender": None,
        "text": "Q3 report",
        "media": ns(),
        "document": ns(id=900),
        "file": ns(
            name="report.pdf",
            mime_type="application/pdf",
            size=1234,
            duration=None,
            width=None,
            height=None,
        ),
        "reply_to_msg_id": None,
        "edit_date": None,
    }
    fields.update(overrides)
    return ns(**fields)


def make_client(*, protected=False, outcomes=(), messages=None):
    return ForwardClient(
        messages=[make_report()] if messages is None else messages,
        entities={
            "@chan": ns(id=5, title="Chan", noforwards=protected),
            "@alice": ns(id=7, first_name="Alice"),
        },
        outcomes=outcomes,
    )


def test_forward_sends_one_forward_request_and_audits(config_env, monkeypatch, capsys):
    client = make_client()
    make_session_fake(monkeypatch, client)

    assert main(["forward", "@chan", "42", "@alice", "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "from": {"id": 5, "name": "Chan"},
        "to": {"id": 7, "name": "Alice"},
        "message_id": 77,
        "already_sent": False,
    }
    [request] = client.forwards
    assert request == functions.messages.ForwardMessagesRequest(
        from_peer=CHAN_PEER,
        id=[42],
        to_peer=ALICE_PEER,
        random_id=request.random_id,
        silent=None,
        drop_author=None,
    )
    actions = [
        json.loads(line)["action"]
        for line in safety.audit_path().read_text().splitlines()
    ]
    assert actions == ["forward", "forward-result"]


def test_forward_copy_and_silent_flags(config_env, monkeypatch, capsys):
    client = make_client()
    make_session_fake(monkeypatch, client)

    assert (
        main(["forward", "@chan", "42", "@alice", "--copy", "--silent", "--json"]) == 0
    )

    [request] = client.forwards
    assert request.drop_author is True
    assert request.silent is True


def test_forward_reports_already_sent_on_duplicate_random_id(
    config_env, monkeypatch, capsys
):
    client = make_client(outcomes=[RandomIdDuplicateError(request=None)])
    make_session_fake(monkeypatch, client)

    assert main(["forward", "@chan", "42", "@alice", "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "from": {"id": 5, "name": "Chan"},
        "to": {"id": 7, "name": "Alice"},
        "message_id": None,
        "already_sent": True,
    }


@pytest.mark.parametrize("flag", ["--readonly", "TGCLI_READONLY", "TGCLI_NO_SEND"])
def test_forward_is_blocked_by_mutation_gates(config_env, monkeypatch, capsys, flag):
    client = make_client()
    make_session_fake(monkeypatch, client)
    if flag.startswith("TGCLI_"):
        monkeypatch.setenv(flag, "1")
        argv = ["forward", "@chan", "42", "@alice", "--json"]
    else:
        argv = [flag, "forward", "@chan", "42", "@alice", "--json"]

    assert main(argv) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"
    assert client.forwards == []


@pytest.mark.parametrize(
    "argv",
    [
        ["forward", "@chan", "99", "@alice"],
        ["forward", "@gone", "42", "@alice"],
        ["forward", "@chan", "42", "@gone"],
    ],
    ids=["message", "source", "destination"],
)
def test_forward_reports_missing_targets_as_not_found(
    config_env, monkeypatch, capsys, argv
):
    client = make_client()
    make_session_fake(monkeypatch, client)

    assert main([*argv, "--json"]) == 4
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "NOT_FOUND"
    assert client.forwards == []


def test_forward_refuses_a_protected_source(config_env, monkeypatch, capsys):
    client = make_client(protected=True)
    make_session_fake(monkeypatch, client)

    assert main(["forward", "@chan", "42", "@alice", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BLOCKED"
    assert client.forwards == []


@pytest.mark.parametrize(
    "argv",
    [
        ["forward"],
        ["forward", "@chan"],
        ["forward", "@chan", "42"],
    ],
)
def test_forward_requires_source_message_and_destination(argv, capsys):
    assert main(argv) == 1
    assert "required" in capsys.readouterr().err
