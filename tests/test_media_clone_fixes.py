"""Regression tests for media --output dir, clone small-photo PhotoSize, and lookup."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl import types

from tgcli.clone import lookup, resolve, reupload, state
from tgcli.commands import media as media_cmd
from tgcli.errors import PolicyError


def test_destination_for_accepts_existing_directory_and_still_blocks_existing_file(
    tmp_path: Path,
):
    out_dir = tmp_path / "downloads"
    out_dir.mkdir()
    dest = media_cmd.destination_for("photo.jpg", str(out_dir))
    assert dest == out_dir / "photo.jpg"

    dest.write_bytes(b"already here")
    with pytest.raises(PolicyError, match="output path already exists"):
        media_cmd.destination_for("photo.jpg", str(out_dir))


def test_upload_name_normalizes_webp_to_jpg_for_photos():
    msg = SimpleNamespace(
        id=1,
        media=types.MessageMediaPhoto(
            photo=types.Photo(
                id=1,
                access_hash=1,
                file_reference=b"r",
                date=dt.datetime(2026, 12, 6, tzinfo=dt.UTC),
                sizes=[],
                dc_id=2,
            )
        ),
    )
    assert reupload.upload_name(msg, Path("/tmp/src-1.webp")) == "src-1.jpg"


def test_clone_small_photo_download_picks_highest_res_size(tmp_path: Path):
    big = types.PhotoSize(type="y", w=1280, h=960, size=120_000)
    small = types.PhotoSize(type="m", w=320, h=240, size=12_000)
    photo = types.Photo(
        id=10,
        access_hash=20,
        file_reference=b"ref",
        date=dt.datetime(2026, 12, 6, tzinfo=dt.UTC),
        sizes=[big, small],
        dc_id=2,
    )
    msg = SimpleNamespace(
        id=42,
        media=types.MessageMediaPhoto(photo=photo),
        file=SimpleNamespace(size=120_000),
    )
    seen_last_types: list[str] = []

    class FakeDownloadClient:
        async def download_media(self, target_media, file):
            p = getattr(target_media, "photo", None) or getattr(
                getattr(target_media, "media", None), "photo", None
            )
            seen_last_types.append(p.sizes[-1].type)
            Path(file).write_bytes(b"x" * p.sizes[-1].size)
            return str(file)

    result = asyncio.run(
        reupload.download_for_reupload(FakeDownloadClient(), msg, tmp_path)
    )
    assert result.exists()
    assert seen_last_types == ["y"], (
        f"downloaded sizes[-1]={seen_last_types}, expected ['y']"
    )


def test_recorded_source_ref_uses_loaded_meta_not_loaded_states(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    s = state.CloneState(
        account_user_id=7,
        source_peer_id=123456,
        source_kind="broadcast",
        source_title="My Private Channel",
        destination_peer_id=999999,
        created_at="2026-12-06T00:00:00+00:00",
    )
    state.save(s)

    def fail_loaded_states():
        raise AssertionError(
            "recorded_source_ref should use loaded_meta(), not loaded_states()"
        )

    monkeypatch.setattr(lookup, "loaded_states", fail_loaded_states)
    peer = lookup.recorded_source_ref(7, "My Private Channel")
    assert peer == types.PeerChannel(123456)


def test_clone_resolve_source_handles_private_tme_c_link():
    chan = types.Channel(
        id=1457138589,
        title="Private Notes",
        photo=types.ChatPhotoEmpty(),
        date=dt.datetime(2026, 12, 6, tzinfo=dt.UTC),
        broadcast=True,
        access_hash=99,
    )
    seen_refs: list[object] = []

    class FakeClient:
        async def get_entity(self, ref):
            seen_refs.append(ref)
            if ref == -1001457138589 or ref == types.PeerChannel(1457138589):
                return chan
            raise ValueError(f"cannot find {ref!r}")

    entity, kind, name = asyncio.run(
        resolve.resolve_source(FakeClient(), "https://t.me/c/1457138589/42")
    )
    assert entity is chan
    assert kind == "broadcast"
    assert name == "Private Notes"
