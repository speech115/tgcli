"""Regression tests for photo size selection, lock cleanup, and `--album`."""

from __future__ import annotations

import json
from types import SimpleNamespace

from telethon import utils as telethon_utils
from telethon.tl import types

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli.cli import main
from tgcli.state_paths import state_dir

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""


def _config_env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))


def _progressive_photo_message(
    message_id: int,
    *,
    grouped_id: int | None = None,
    baseline_bytes: int = 1840,
    progressive_bytes: int = 1835,
):
    small_x = types.PhotoSize(type="x", w=978, h=1280, size=baseline_bytes)
    large_y = types.PhotoSizeProgressive(
        type="y", w=1320, h=1728, sizes=[200, 900, progressive_bytes]
    )
    photo = types.Photo(
        id=9000 + message_id,
        access_hash=123,
        file_reference=b"ref",
        date=None,
        sizes=[small_x, large_y],
        dc_id=2,
    )
    media = types.MessageMediaPhoto(photo=photo)
    return SimpleNamespace(
        id=message_id,
        media=media,
        photo=photo,
        grouped_id=grouped_id,
        date=None,
        file=SimpleNamespace(
            name=None,
            ext=".jpg",
            size=baseline_bytes,
            mime_type="image/jpeg",
        ),
    )


class _PhotoStreamClient(FakeClient):
    """Streams exact byte count of Telethon's selected `Photo.sizes[-1]`."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.downloaded_thumbs: list[str] = []

    async def iter_download(self, media, *, offset=0, request_size=None, **kwargs):
        info = telethon_utils._get_file_info(media)
        self.downloaded_thumbs.append(info.location.thumb_size)
        payload = (b"P" * info.size)[offset:]
        if payload:
            yield payload


def test_resumable_photo_download_picks_highest_resolution_and_cleans_lock(
    tmp_path, monkeypatch, capsys
):
    _config_env(tmp_path, monkeypatch)
    msg = _progressive_photo_message(3404, baseline_bytes=1840, progressive_bytes=1835)
    client = _PhotoStreamClient(
        messages=[msg],
        entities={"@psiop": ns(id=2233538199, title="PSIOP")},
    )
    make_session_fake(monkeypatch, client)

    out_file = tmp_path / "out" / "3404.jpg"
    code = main(
        [
            "--json",
            "media",
            "download",
            "https://t.me/psiop/3404",
            "--output",
            str(out_file),
        ]
    )
    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["bytes"] == 1835
    assert out_file.read_bytes() == b"P" * 1835
    assert client.downloaded_thumbs == ["y"]
    downloads_dir = state_dir() / "downloads"
    assert list(downloads_dir.glob("*.lock")) == []


def test_resumable_photo_download_reorders_when_highest_res_is_not_last(
    tmp_path, monkeypatch, capsys
):
    _config_env(tmp_path, monkeypatch)
    msg = _progressive_photo_message(3405, baseline_bytes=1840, progressive_bytes=1835)
    msg.photo.sizes.reverse()
    client = _PhotoStreamClient(
        messages=[msg],
        entities={"@psiop": ns(id=2233538199, title="PSIOP")},
    )
    make_session_fake(monkeypatch, client)

    out_file = tmp_path / "out" / "3405.jpg"
    code = main(
        [
            "--json",
            "media",
            "download",
            "@psiop",
            "3405",
            "--output",
            str(out_file),
        ]
    )
    assert code == 0, capsys.readouterr().err
    assert out_file.read_bytes() == b"P" * 1835
    assert client.downloaded_thumbs == ["y"]


def test_media_download_album_fetches_every_item_from_one_link(
    tmp_path, monkeypatch, capsys
):
    _config_env(tmp_path, monkeypatch)
    msgs = [
        _progressive_photo_message(3403, grouped_id=111),
        _progressive_photo_message(3404, grouped_id=999),
        _progressive_photo_message(3405, grouped_id=999),
        _progressive_photo_message(3406, grouped_id=999),
        _progressive_photo_message(3407, grouped_id=222),
    ]
    client = _PhotoStreamClient(
        messages=msgs,
        entities={"@psiop": ns(id=2233538199, title="PSIOP")},
    )
    make_session_fake(monkeypatch, client)

    out_dir = tmp_path / "album"
    code = main(
        [
            "--json",
            "media",
            "download",
            "https://t.me/psiop/3405",
            "--album",
            "--output",
            str(out_dir),
        ]
    )
    assert code == 0, capsys.readouterr().err
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 3
    assert [item["message_id"] for item in data["items"]] == [3404, 3405, 3406]
    for mid in (3404, 3405, 3406):
        assert (out_dir / f"{mid}-media-{mid}.jpg").read_bytes() == b"P" * 1835
    assert not (out_dir / "3403-media-3403.jpg").exists()
    assert not (out_dir / "3407-media-3407.jpg").exists()


def test_media_download_album_rejects_bulk_flags_and_story_links(tmp_path, monkeypatch):
    _config_env(tmp_path, monkeypatch)
    make_session_fake(monkeypatch, FakeClient())
    assert (
        main(["media", "download", "@psiop", "3404", "--album", "--type", "photo"]) == 2
    )
    assert main(["media", "download", "https://t.me/psiop/s/12", "--album"]) == 2


def test_checkpoint_lock_verifies_inode_after_flock(tmp_path, monkeypatch):
    """Unlinking a completed lock cannot let two callers lock different inodes."""
    import fcntl
    import os

    import pytest

    from tgcli.transfer import DownloadBusyError, checkpoint_lock

    state_path = tmp_path / "dl" / "item.json"
    lock_path = state_path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch()

    real_flock = fcntl.flock
    unlinked_once = False

    def unlink_before_first_lock(handle, op):
        nonlocal unlinked_once
        if not unlinked_once:
            unlinked_once = True
            lock_path.unlink(missing_ok=True)
        return real_flock(handle, op)

    monkeypatch.setattr(fcntl, "flock", unlink_before_first_lock)
    with checkpoint_lock(state_path, "src:1"):
        assert lock_path.exists()
        with pytest.raises(DownloadBusyError):
            with checkpoint_lock(state_path, "src:1"):
                pass
        assert os.stat(lock_path).st_ino > 0
