import json
from pathlib import Path

import pytest

from tests.conftest import FakeClient, make_session_fake
from tests.fakes.media import StreamingClient, media_message, photo_media, real_message
from tgcli.cli import main
from tgcli.commands import media as media_cmd

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""

RESULT = {
    "source": "@channel:42",
    "path": "/tmp/clip.bin",
    "bytes": 6,
    "resumed": False,
    "parallel": 1,
}


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))


def test_media_download_json_reports_progress_only_on_stderr(
    config_env, monkeypatch, capsys
):
    make_session_fake(monkeypatch, FakeClient())

    async def fake_download(tg, source, account_alias, **kwargs):
        assert source.chat == "@channel"
        assert source.message_id == 42
        assert account_alias == "main"
        kwargs["progress"](3, 6)
        return RESULT

    monkeypatch.setattr(media_cmd, "download_media", fake_download)

    assert main(["--json", "media", "download", "@channel", "42"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == RESULT
    assert captured.err == "downloaded 3/6 bytes\n"


def test_media_download_accepts_complete_tme_link(config_env, monkeypatch, capsys):
    make_session_fake(monkeypatch, FakeClient())

    async def fake_download(tg, source, account_alias, **kwargs):
        assert source.chat == "@channel"
        assert source.message_id == 42
        return RESULT

    monkeypatch.setattr(media_cmd, "download_media", fake_download)

    assert main(["--json", "media", "download", "t.me/channel/42"]) == 0
    assert json.loads(capsys.readouterr().out) == RESULT


def test_media_manifest_lists_media_without_downloading(
    config_env, monkeypatch, capsys
):
    from datetime import UTC, datetime

    from tests.conftest import ns

    entity = ns(id=-1001, title="Channel", username="channel")
    messages = [
        media_message(3, "photo", filename="a.jpg", mime="image/jpeg", size=11),
        ns(
            id=2,
            date=datetime(2026, 7, 20, 11, 0, tzinfo=UTC),
            sender_id=1,
            sender=None,
            text="plain",
            media=None,
            reply_to_msg_id=None,
            file=None,
            photo=None,
            video=None,
            audio=None,
            voice=None,
            document=None,
        ),
        media_message(1, "video", filename="b.mp4", mime="video/mp4", size=22),
    ]
    client = FakeClient(messages=messages, entities={"@channel": entity})

    async def boom(*args, **kwargs):
        raise AssertionError("download must not run for media manifest")

    client.download_media = boom
    make_session_fake(monkeypatch, client)

    assert main(["--json", "media", "manifest", "@channel"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dialog"] == {"id": -1001, "name": "Channel"}
    assert payload["count"] == 2
    assert payload["items"] == [
        {
            "message_id": 3,
            "type": "photo",
            "size": 11,
            "mime": "image/jpeg",
            "filename": "a.jpg",
        },
        {
            "message_id": 1,
            "type": "video",
            "size": 22,
            "mime": "video/mp4",
            "filename": "b.mp4",
        },
    ]


def test_media_manifest_type_filter(config_env, monkeypatch, capsys):
    from tests.conftest import ns

    entity = ns(id=-1001, title="Channel")
    client = FakeClient(
        messages=[
            media_message(3, "photo"),
            media_message(2, "video"),
            media_message(1, "audio"),
        ],
        entities={"@channel": entity},
    )
    make_session_fake(monkeypatch, client)

    assert main(["--json", "media", "manifest", "@channel", "--type", "video"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 1
    assert payload["items"][0]["type"] == "video"
    assert payload["items"][0]["message_id"] == 2


def test_media_manifest_since_excludes_older(config_env, monkeypatch, capsys):
    from datetime import UTC, datetime

    from tests.conftest import ns

    entity = ns(id=-1001, title="Channel")
    client = FakeClient(
        messages=[
            media_message(3, "photo", date=datetime(2026, 7, 22, 12, 0, tzinfo=UTC)),
            media_message(2, "video", date=datetime(2026, 7, 20, 12, 0, tzinfo=UTC)),
            media_message(1, "audio", date=datetime(2026, 7, 18, 12, 0, tzinfo=UTC)),
        ],
        entities={"@channel": entity},
    )
    make_session_fake(monkeypatch, client)

    assert (
        main(
            [
                "--json",
                "media",
                "manifest",
                "@channel",
                "--since",
                "2026-07-20T00:00:00+00:00",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [item["message_id"] for item in payload["items"]] == [3, 2]


HOSTILE_FILENAME = "cl\x1bip\rX\x08Y\nZ\tW.mp4"


def _hostile_manifest_client():
    from tests.conftest import ns

    return FakeClient(
        messages=[media_message(3, "video", filename=HOSTILE_FILENAME, size=11)],
        entities={"@channel": ns(id=-1001, title="Channel")},
    )


def test_media_manifest_readable_output_carries_no_raw_control_characters(
    config_env, monkeypatch, capsys
):
    make_session_fake(monkeypatch, _hostile_manifest_client())

    assert main(["media", "manifest", "@channel"]) == 0

    out = capsys.readouterr().out
    assert json.loads(out)["items"][0]["filename"] == HOSTILE_FILENAME
    assert not any(ch in out for ch in "\x1b\r\x08")


def test_media_download_resumes_a_checkpoint_from_the_bin_name(
    config_env, monkeypatch, tmp_path, capsys
):
    from tests.conftest import ns

    monkeypatch.setenv("HOME", str(tmp_path))
    media = photo_media()
    client = StreamingClient(
        messages=[real_message(42, media)],
        entities={"@chan": ns(id=5, title="C")},
    )
    make_session_fake(monkeypatch, client)
    source = media_cmd.MediaSource(chat="@chan", message_id=42, private_channel_id=None)
    state_path, part_path = media_cmd._state_paths(source)
    part_path.parent.mkdir(parents=True)
    part_path.write_bytes(b"a")
    target = media_cmd._DownloadTarget(media=media, filename="media-42.bin", size=3)
    downloads = tmp_path / "Downloads"
    media_cmd._write_state(state_path, source, downloads / "media-42.bin", target, 1)

    assert main(["--json", "media", "download", "@chan", "42"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["path"] == str(downloads / "media-42.jpg")
    assert data["resumed"] is True
    assert (downloads / "media-42.jpg").read_bytes() == b"abc"


def _interrupted_photo(monkeypatch, tmp_path, destination):
    """A photo download stopped after one byte, recorded for ``destination``."""
    from tests.conftest import ns

    monkeypatch.setenv("HOME", str(tmp_path))
    media = photo_media()
    client = StreamingClient(
        messages=[real_message(42, media)],
        entities={"@chan": ns(id=5, title="C")},
    )
    make_session_fake(monkeypatch, client)
    source = media_cmd.MediaSource(chat="@chan", message_id=42, private_channel_id=None)
    state_path, part_path = media_cmd._state_paths(source)
    part_path.parent.mkdir(parents=True)
    part_path.write_bytes(b"a")
    target = media_cmd._DownloadTarget(media=media, filename="media-42.bin", size=3)
    media_cmd._write_state(state_path, source, destination, target, 1)
    return state_path


def test_media_download_refuses_a_checkpoint_whose_destination_is_not_a_path(
    config_env, monkeypatch, tmp_path, capsys
):
    state_path = _interrupted_photo(monkeypatch, tmp_path, tmp_path / "unused")
    state = json.loads(state_path.read_text())
    state["destination"] = ["not", "a", "path"]
    state_path.write_text(json.dumps(state))

    assert main(["--json", "media", "download", "@chan", "42"]) == 2
    error = json.loads(capsys.readouterr().err)
    assert error["error"]["code"] == "BLOCKED"
    assert "does not match requested output" in error["error"]["message"]


def test_media_download_explicit_output_does_not_adopt_a_bin_checkpoint(
    config_env, monkeypatch, tmp_path, capsys
):
    out = tmp_path / "out"
    _interrupted_photo(monkeypatch, tmp_path, out / "media-42.bin")

    argv = ["--json", "media", "download", "@chan", "42"]
    assert main([*argv, "--output", str(out / "media-42.png")]) == 2
    error = json.loads(capsys.readouterr().err)
    assert error["error"]["code"] == "BLOCKED"
    assert not (out / "media-42.png").exists()


def test_media_download_restarts_when_the_checkpoint_has_no_partial_file(
    config_env, monkeypatch, tmp_path, capsys
):
    downloads = tmp_path / "Downloads"
    state_path = _interrupted_photo(monkeypatch, tmp_path, downloads / "media-42.jpg")
    source = media_cmd.MediaSource(chat="@chan", message_id=42, private_channel_id=None)
    _, part_path = media_cmd._state_paths(source)
    part_path.unlink()

    assert main(["--json", "media", "download", "@chan", "42"]) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["resumed"] is False
    assert Path(data["path"]).read_bytes() == b"abc"
    assert "restarting it from the beginning" in captured.err
    assert not state_path.exists()


async def test_private_channel_link_resolves_cached_entity_without_iter_dialogs():
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from telethon.tl import functions, types

    channel = types.Channel(
        id=987654,
        title="Private Vault",
        photo=None,
        date=datetime(2026, 1, 1, tzinfo=UTC),
        access_hash=12345,
        megagroup=False,
    )
    marked = -1_000_000_000_000 - 987654
    seen = {"input": [], "requests": [], "iter_dialogs": 0}

    class CachedSession:
        def get_input_entity(self, peer):
            seen["input"].append(peer)
            return types.InputPeerChannel(channel_id=987654, access_hash=12345)

    class CachedPrivateClient:
        session = CachedSession()

        async def __call__(self, request):
            seen["requests"].append(request)
            assert isinstance(request, functions.channels.GetChannelsRequest)
            return SimpleNamespace(chats=[channel])

        async def iter_dialogs(self):
            seen["iter_dialogs"] += 1
            if False:
                yield None

    resolved = await media_cmd._resolve_private_entity(
        CachedPrivateClient(), 987654, "main"
    )
    assert resolved is channel
    assert seen["input"] == [marked]
    assert len(seen["requests"]) == 1
    assert seen["iter_dialogs"] == 0
