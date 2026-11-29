"""What a read of a known chat costs in Telegram requests.

The session file already maps the chat to a peer, and Telegram sends the chat
itself with the messages. So a read is one history request after the session
opens; a lookup of the chat comes only when the reply cannot vouch for it.
"""

from __future__ import annotations

import asyncio
import datetime
import json

import pytest
from telethon import utils
from telethon.tl import functions, types

from tgcli import session
from tgcli.cli import main

NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
ME = types.User(id=42, access_hash=420, is_self=True, first_name="Me")
OPENING = ["GetConfigRequest", "GetUsersRequest"]


def _channel(channel_id: int, username: str) -> types.Channel:
    return types.Channel(
        id=channel_id,
        title=f"Channel {channel_id}",
        photo=types.ChatPhotoEmpty(),
        date=NOW,
        access_hash=channel_id * 10,
        broadcast=True,
        username=username,
    )


CACHED = _channel(7, "news")


class Telegram:
    """Answers one account's requests; records their types."""

    def __init__(self, *, now_named, history) -> None:
        self.now_named = now_named
        self.history = history
        self.sent: list[str] = []
        self.connected = False
        self.auth_key = None
        self.disconnected: asyncio.Future | None = None

    async def connect(self, connection) -> bool:
        del connection
        self.connected = True
        self.disconnected = asyncio.get_running_loop().create_future()
        return True

    def is_connected(self) -> bool:
        return self.connected

    async def disconnect(self) -> None:
        self.connected = False
        if self.disconnected is not None and not self.disconnected.done():
            self.disconnected.set_result(None)

    def send(self, request, *, ordered=False):
        del ordered
        while isinstance(
            request,
            functions.InvokeWithoutUpdatesRequest | functions.InvokeWithLayerRequest,
        ):
            request = request.query
        if isinstance(request, functions.InitConnectionRequest):
            request = request.query
        self.sent.append(type(request).__name__)
        future = asyncio.get_running_loop().create_future()
        future.set_result(self._answer(request))
        return future

    def _answer(self, request):
        if isinstance(request, functions.users.GetUsersRequest):
            return [ME]
        if isinstance(request, functions.channels.GetChannelsRequest):
            return types.messages.Chats(chats=[self.history[request.id[0].channel_id]])
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return types.contacts.ResolvedPeer(
                utils.get_peer(self.now_named), [self.now_named], []
            )
        if isinstance(
            request,
            functions.messages.GetHistoryRequest
            | functions.messages.SearchRequest
            | functions.channels.GetMessagesRequest,
        ):
            peer = getattr(request, "peer", None) or request.channel
            channel = self.history[peer.channel_id]
            messages = [
                types.Message(
                    id=item,
                    peer_id=types.PeerChannel(channel.id),
                    date=NOW,
                    message=f"message {item}",
                )
                for item in range(3, 0, -1)
                if getattr(request, "min_id", 0) < item
            ]
            return types.messages.Messages(
                messages=messages,
                chats=[channel] if messages else [],
                users=[],
                topics=[],
            )
        return None


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TGCLI_READONLY", "1")
    config = tmp_path / "config.toml"
    config.write_text(
        'default_account = "a"\n\n'
        '[accounts.a]\napi_id = 1\napi_hash = "h"\nsession = "s"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("TGCLI_CONFIG", str(config))
    session_file = tmp_path / "state" / "sessions" / "s.session"
    session_file.parent.mkdir(parents=True)
    session_file.touch()
    session_file.chmod(0o600)


def _install(monkeypatch, telegram: Telegram) -> None:
    real = session._make_client

    def make(path, account, *, mutation_safe=False):
        tg = real(path, account, mutation_safe=mutation_safe)
        tg.session.process_entities(
            types.contacts.ResolvedPeer(utils.get_peer(CACHED), [CACHED], [])
        )
        tg._sender = telegram
        return tg

    monkeypatch.setattr(session, "_make_client", make)


def _read(capsys, *argv) -> dict:
    assert main(["--json", "read", *argv]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("chat", ["@news", "-1000000000007", "Channel 7"])
def test_a_known_chat_is_read_with_one_history_request(
    account, monkeypatch, capsys, chat
):
    telegram = Telegram(now_named=CACHED, history={7: CACHED})
    _install(monkeypatch, telegram)

    payload = _read(capsys, "--", chat)

    assert telegram.sent == [*OPENING, "GetHistoryRequest"]
    assert payload["dialog"] == {"id": 7, "name": "Channel 7"}
    assert [message["id"] for message in payload["messages"]] == [3, 2, 1]


@pytest.mark.parametrize(
    "argv,request_name",
    [
        (["search", "--", "@news", "message"], "SearchRequest"),
        (["message", "--", "@news", "3"], "GetMessagesRequest"),
    ],
)
def test_search_and_message_send_only_their_own_request(
    account, monkeypatch, capsys, argv, request_name
):
    telegram = Telegram(now_named=CACHED, history={7: CACHED})
    _install(monkeypatch, telegram)

    assert main(["--json", *argv]) == 0

    assert telegram.sent == [*OPENING, request_name]
    assert json.loads(capsys.readouterr().out)["dialog"]["id"] == 7


def test_a_chat_with_no_new_messages_is_looked_up_once(account, monkeypatch, capsys):
    telegram = Telegram(now_named=CACHED, history={7: CACHED})
    _install(monkeypatch, telegram)

    payload = _read(capsys, "--after-id", "3", "--", "@news")

    assert telegram.sent == [*OPENING, "GetHistoryRequest", "GetChannelsRequest"]
    assert payload["dialog"] == {"id": 7, "name": "Channel 7"}
    assert payload["messages"] == []


def test_a_username_that_moved_reads_its_new_owner(account, monkeypatch, capsys):
    renamed = _channel(7, "old_news")
    owner = _channel(8, "news")
    telegram = Telegram(now_named=owner, history={7: renamed, 8: owner})
    _install(monkeypatch, telegram)

    payload = _read(capsys, "--", "@news")

    assert telegram.sent == [
        *OPENING,
        "GetHistoryRequest",
        "ResolveUsernameRequest",
        "GetHistoryRequest",
    ]
    assert payload["dialog"] == {"id": 8, "name": "Channel 8"}
