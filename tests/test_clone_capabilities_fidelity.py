"""CLI-seam tests for clone capabilities, inline media, snapshots, and entities."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tests.conftest import make_session_fake
from tests.fakes.clone import (
    SAMPLE,
    CloneReuploadClient,
    message,
    seed_clone,
)
from tgcli.cli import main
from tgcli.clone import reupload, state, topics


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))


class TieredClient(CloneReuploadClient):
    """Fake enforcing Premium vs non-Premium caption and message text limits."""

    def __init__(self, messages, *, premium: bool, protected: bool = True):
        super().__init__(messages, protected=protected)
        self.premium = premium
        self.caption_limit = 4096 if premium else 1024
        self.message_limit = 8192 if premium else 4096

    async def get_me(self, input_peer=False):
        if input_peer:
            return types.InputPeerSelf()
        return SimpleNamespace(id=self._self_id, first_name="Me", premium=self.premium)

    async def get_input_entity(self, ref):
        if isinstance(ref, types.PeerUser):
            return types.InputPeerUser(
                user_id=ref.user_id, access_hash=ref.user_id * 11
            )
        return await super().get_input_entity(ref)

    async def __call__(self, request):
        if isinstance(request, functions.messages.SendMessageRequest):
            if (
                len((request.message or "").encode("utf-16-le")) // 2
                > self.message_limit
            ):
                raise telethon_errors.MessageTooLongError(request=None)
        if isinstance(
            request,
            (
                functions.messages.SendMediaRequest,
                functions.messages.SendMultiMediaRequest,
            ),
        ):
            bodies = getattr(request, "multi_media", None) or [request]
            if any(
                len((b.message or "").encode("utf-16-le")) // 2 > self.caption_limit
                for b in bodies
            ):
                raise telethon_errors.MediaCaptionTooLongError(request=None)
        return await super().__call__(request)


def test_premium_account_sends_3000_char_caption_and_splits_at_4096(
    config_env, monkeypatch, capsys
):
    seed_clone()
    photo = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=7))
    client = TieredClient(
        [
            message(2, media=photo, message="x" * 3000),
            message(3, media=photo, message="y" * 4500),
        ],
        premium=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    media_sends = [
        r for r in client.requests if isinstance(r, functions.messages.SendMediaRequest)
    ]
    text_sends = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert len(media_sends) == 2
    assert len(media_sends[0].message) == 3000
    assert len(media_sends[1].message) == 4096
    assert len(text_sends) == 1
    assert len(text_sends[0].message) == 404


def test_long_text_over_4096_splits_cleanly_on_non_premium(
    config_env, monkeypatch, capsys
):
    clone_state = seed_clone()
    bold = types.MessageEntityBold(offset=0, length=4)
    tail_ent = types.MessageEntityItalic(offset=4500, length=10)
    client = TieredClient(
        [message(2, message="a" * 4600, entities=[bold, tail_ent])],
        premium=False,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sends = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert len(sends) == 2
    assert len(sends[0].message) == 4096
    assert len(sends[1].message) == 504
    assert sends[0].entities == [bold]
    assert sends[1].entities == [
        types.MessageEntityItalic(offset=4500 - 4096, length=10)
    ]
    loaded = state.load(clone_state.clone_id)
    assert loaded.dest_for(2) is not None
    assert loaded.caption_rest_map[2] == loaded.dest_for(2) + 1


def test_message_media_empty_is_copied_not_skipped(config_env, monkeypatch, capsys):
    seed_clone()
    client = TieredClient(
        [message(2, message="hello empty media", media=types.MessageMediaEmpty())],
        premium=False,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 1
    assert sync["skipped_unsupported"] == []
    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert sent.message == "hello empty media"
    assert sent.no_webpage is True


def test_native_inline_media_and_invert_media_require_no_transfer(
    config_env, monkeypatch, capsys
):
    seed_clone()
    geo_point = types.GeoPoint(long=37.61, lat=55.75, access_hash=1)
    webpage = types.MessageMediaWebPage(
        webpage=types.WebPage(
            id=1, url="https://example.org", display_url="example.org", hash=0
        ),
        force_large_media=True,
    )
    client = TieredClient(
        [
            message(2, media=types.MessageMediaGeo(geo=geo_point)),
            message(
                3,
                media=types.MessageMediaVenue(
                    geo=geo_point,
                    title="Cafe",
                    address="Street 1",
                    provider="",
                    venue_id="",
                    venue_type="",
                ),
            ),
            message(
                4,
                media=types.MessageMediaContact(
                    phone_number="+10000000000",
                    first_name="Ada",
                    last_name="Lovelace",
                    vcard="",
                    user_id=0,
                ),
            ),
            message(5, media=types.MessageMediaDice(value=6, emoticon="\U0001f3b2")),
            message(6, message="https://example.org", media=webpage, invert_media=True),
            message(7, media=types.MessageMediaGeo(geo=types.GeoPointEmpty())),
        ],
        premium=False,
        protected=True,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["copied"] == 5
    assert sync["skipped_unsupported"] == [{"id": 7, "kind": "MessageMediaGeo"}]
    assert client.downloads == [] and client.uploads == []
    media_sends = [
        r for r in client.requests if isinstance(r, functions.messages.SendMediaRequest)
    ]
    assert [type(r.media) for r in media_sends] == [
        types.InputMediaGeoPoint,
        types.InputMediaVenue,
        types.InputMediaContact,
        types.InputMediaDice,
        types.InputMediaWebPage,
    ]
    assert media_sends[-1].invert_media is True
    assert media_sends[-1].media.force_large_media is True


def test_todo_giveaway_and_paid_media_render_snapshots(config_env, monkeypatch, capsys):
    seed_clone()
    todo = types.MessageMediaToDo(
        todo=types.TodoList(
            title=types.TextWithEntities(text="Launch", entities=[]),
            list=[
                types.TodoItem(
                    id=1, title=types.TextWithEntities(text="Tests", entities=[])
                ),
                types.TodoItem(
                    id=2, title=types.TextWithEntities(text="Deploy", entities=[])
                ),
            ],
        ),
        completions=[
            types.TodoCompletion(id=1, completed_by=types.PeerUser(1), date=None)
        ],
    )
    giveaway = types.MessageMediaGiveaway(
        channels=[123], quantity=3, until_date=None, months=6
    )
    paid = types.MessageMediaPaidMedia(stars_amount=50, extended_media=[])
    client = TieredClient(
        [
            message(2, media=todo),
            message(3, media=giveaway),
            message(4, media=paid, message="Secret"),
        ],
        premium=False,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["snapshots"] == 3
    texts = [
        r.message
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert "Launch" in texts[0] and "[x] Tests" in texts[0] and "[ ] Deploy" in texts[0]
    assert "Розыгрыш" in texts[1] and "6 мес." in texts[1]
    assert "50 ★" in texts[2] and "Secret" in texts[2]


def test_mention_name_converts_to_input_entity_and_server_only_entities_drop(
    config_env, monkeypatch
):
    seed_clone()
    client = TieredClient(
        [
            message(
                2,
                message="Hi User!",
                entities=[
                    types.MessageEntityMentionName(offset=3, length=4, user_id=99),
                    types.MessageEntityUnknown(offset=0, length=2),
                ],
            )
        ],
        premium=False,
    )
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 0

    [sent] = [
        r
        for r in client.requests
        if isinstance(r, functions.messages.SendMessageRequest)
    ]
    assert len(sent.entities) == 1
    assert isinstance(sent.entities[0], types.InputMessageEntityMentionName)
    assert sent.entities[0].user_id == types.InputUser(user_id=99, access_hash=99 * 11)


def test_non_premium_refuses_file_above_2gb_before_download(
    config_env, monkeypatch, capsys
):
    seed_clone()
    huge_doc = types.MessageMediaDocument(
        document=types.Document(
            id=5,
            access_hash=1,
            file_reference=b"ref",
            date=None,
            mime_type="video/mp4",
            size=3 * 1024 * 1024 * 1024,
            dc_id=2,
            attributes=[],
        )
    )
    client = TieredClient([message(2, media=huge_doc)], premium=False, protected=True)
    make_session_fake(monkeypatch, client)

    assert main(["clone", "sync", "@source", "--json"]) == 2
    assert client.downloads == []
    assert "exceeds account upload limit" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_download_for_reupload_wires_refresh_media_callback(
    tmp_path, monkeypatch
):
    seen_refresh = []

    async def fake_windowed(tg, media, part, **kwargs):
        refresh = kwargs.get("refresh_media")
        assert refresh is not None
        seen_refresh.append(await refresh())
        part.write_bytes(b"x" * (600 * 1024))
        return 600 * 1024

    monkeypatch.setattr(reupload, "download_resumable_windowed", fake_windowed)

    class RefreshClient:
        async def get_messages(self, source, *, ids):
            return SimpleNamespace(media="refreshed-media")

    doc = types.MessageMediaDocument(
        document=types.Document(
            id=9,
            access_hash=1,
            file_reference=b"old",
            date=None,
            mime_type="application/octet-stream",
            size=600 * 1024,
            dc_id=2,
            attributes=[],
        )
    )
    msg = message(10, media=doc)
    path = await reupload.download_for_reupload(
        RefreshClient(), msg, tmp_path, source=SimpleNamespace(id=123)
    )
    assert path.is_file()
    assert seen_refresh == ["refreshed-media"]


@pytest.mark.asyncio
async def test_create_topic_falls_back_when_custom_icon_requires_premium(
    config_env, monkeypatch
):
    clone_state = seed_clone(kind="forum")
    calls = []

    async def fake_mutate(request):
        calls.append(request)
        if request.icon_emoji_id is not None:
            raise telethon_errors.PremiumAccountRequiredError(request=None)
        return types.Updates(
            updates=[types.UpdateMessageID(id=77, random_id=request.random_id)],
            users=[],
            chats=[],
            date=None,
            seq=0,
        )

    dest_id = await topics.create_topic(
        fake_mutate,
        SimpleNamespace(id=999),
        clone_state,
        source_topic_id=5,
        account_alias="main",
        title="News",
        icon_color=1,
        icon_emoji_id=987654321,
    )
    assert dest_id == 77
    assert len(calls) == 2
    assert calls[0].icon_emoji_id == 987654321
    assert calls[1].icon_emoji_id is None
