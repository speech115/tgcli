"""`tg media download` against a channel whose file changes and a wire that fails.

Every fixed bug of the download was one way to the same failures: the final
name holding something other than one whole version of the file (a partial,
or two versions spliced), a checkpoint claiming bytes the partial file does
not hold, or bytes already on disk fetched again. The machine interrupts
downloads at any chunk (lost connection, flood, a stream that ends early),
replaces the file behind the message, loses or damages what the last run
left on disk, and holds the download from another process.

The chunk size is scaled down so that a file of a few dozen chunks is a few
hundred bytes; the code under test is otherwise untouched.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
)
from telethon import errors as telethon_errors
from telethon.tl import functions

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli import tg_errors, transfer
from tgcli.cli import main
from tgcli.commands import media as media_cmd

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""
CHUNK = 8
UPLOAD_PART = 128 * 1024
REAL_SLEEP = asyncio.sleep
SOURCE = media_cmd.MediaSource(chat="@channel", message_id=42, private_channel_id=None)
SIZES = st.builds(
    lambda chunks, tail: chunks * CHUNK + tail,
    st.integers(0, 24),
    st.integers(0, CHUNK - 1),
)
FAULT = st.tuples(
    st.sampled_from(["drop", "flood", "premium", "short"]),
    st.integers(0, 12),
    st.sampled_from([1, 7, 30, 31, 400]),
)
FAULTS = st.one_of(st.none(), FAULT, FAULT, FAULT)
DELAYS = st.lists(st.integers(0, 3), min_size=1, max_size=6)
JUNK = st.sampled_from([b"{", b"[]", b'{"offset": 1, "source": "\xd0'])
BAD_OFFSETS = st.sampled_from([True, -1, "8", 10**6])
SINCE = st.sampled_from(
    ["nothing"] * 8
    + ["another file of the same length", "a new file"]
    + ["the same document re-encoded", "the run died past its checkpoint"] * 2
    + ["the partial file is lost", "the partial file is cut"]
    + ["the checkpoint is junk", "the checkpoint offset is no byte count"]
    + ["the checkpoint is deleted"]
)


def version_bytes(version: int, size: int) -> bytes:
    return hashlib.shake_256(str(version).encode()).digest(size)


class Channel(FakeClient):
    """One post with one file. The file can be replaced; the wire can fail."""

    def __init__(self):
        super().__init__(entities={"@channel": ns(id=5, title="Channel")})
        self.version = 0
        self.media_id = 1000
        self.name = "clip.bin"
        self.extension = ".bin"
        self.content = b""
        self.fault: tuple[str, int, int] | None = None
        self.delays = [0]
        self.streams: list[int] = []
        self.served = 0

    def replace(self, size: int, *, new_id: bool) -> None:
        self.version += 1
        self.media_id += int(new_id)
        self.content = version_bytes(self.version, size)

    async def get_messages(self, entity, ids=None, **kwargs):
        return ns(
            id=ids,
            media=ns(document=ns(id=self.media_id), photo=None),
            file=ns(name=self.name, size=len(self.content), ext=self.extension),
        )

    async def iter_download(
        self, media, *, offset=0, request_size=None, stride=None, **kwargs
    ):
        assert request_size == CHUNK
        self.streams.append(offset)
        position = offset
        while position < len(self.content):
            delay = self.delays[(position // CHUNK) % len(self.delays)]
            for _ in range(delay + 1):
                await REAL_SLEEP(0)
            if self.fault is not None and self.served >= self.fault[1]:
                kind, _, seconds = self.fault
                if kind == "short":
                    return
                self.fault = None
                if kind == "drop":
                    raise ConnectionError("connection lost")
                if kind == "flood":
                    raise telethon_errors.FloodWaitError(request=None, capture=seconds)
                raise telethon_errors.FloodPremiumWaitError(
                    request=None, capture=seconds
                )
            self.served += 1
            yield self.content[position : position + CHUNK]
            position += stride or CHUNK


class MediaDownloadMachine(RuleBasedStateMachine):
    """ADR-0091 (the final name means complete), ADR-0084 and #180 (a resume
    is tied to the media, not the path), #398 (a lost partial restarts),
    #446 (one check of a checkpoint offset), #422 (one process per
    download), ADR-0052 (bytes already fetched survive a flood), #498 (only
    the contiguous prefix is ever recorded) and #525 (a short premium flood
    steps a parallel download down to one stream)."""

    def __init__(self):
        super().__init__()
        self.patch = pytest.MonkeyPatch()
        self.directory = tempfile.TemporaryDirectory()
        self.umask = os.umask(0)
        root = Path(self.directory.name)
        (root / "config.toml").write_text(SAMPLE)
        (root / "out").mkdir()
        self.patch.setenv("TGCLI_CONFIG", str(root / "config.toml"))
        self.patch.setenv("TGCLI_STATE_DIR", str(root / "state"))
        for name in ("TGCLI_READONLY", "TGCLI_NO_SEND", "TGCLI_ACCOUNT"):
            self.patch.delenv(name, raising=False)
        self.patch.setattr(transfer, "CHUNK_SIZE", CHUNK)
        self.patch.setattr(media_cmd, "CHUNK_SIZE", CHUNK)
        self.sleeps: list[float] = []

        async def sleep(seconds):
            self.sleeps.append(seconds)
            await REAL_SLEEP(0)

        self.patch.setattr(transfer.asyncio, "sleep", sleep)
        self.channel = Channel()
        make_session_fake(self.patch, self.channel)
        self.out = root / "out"
        self.published: dict[Path, bytes] = {}
        self.target = self.out / "file-0.bin"
        self.proven: tuple[int, int, int] | None = None
        self.damage: str | None = None
        self.state_path, self.part_path = media_cmd._state_paths(SOURCE)

    def _tg(self, parallel: int) -> tuple[int, dict]:
        self.channel.streams.clear()
        self.channel.served = 0
        self.sleeps.clear()
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = main(
                ["media", "download", "@channel", "42", "--output", str(self.target)]
                + ["--parallel", str(parallel), "--json"]
            )
        return code, json.loads(out.getvalue())

    @contextlib.contextmanager
    def _held_by_another_process(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.state_path.with_suffix(".lock")
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(descriptor)

    def _expected_start(self) -> int | None:
        """Where the run must pick up, or None when it may only refuse."""
        if not self.state_path.exists():
            return 0
        if self.damage == "junk":
            return None
        assert self.proven is not None
        media_id, size, offset = self.proven
        if (media_id, size) != (self.channel.media_id, len(self.channel.content)):
            return 0
        if not self.part_path.exists():
            return 0
        if self.damage is not None:
            return None
        return offset

    @initialize(size=SIZES)
    def a_file_is_posted(self, size):
        self.channel.replace(size, new_id=True)

    def _since_the_last_run(self, since, size, tail, junk, offset) -> None:
        """What happened to the post, or to what the last run left on disk."""
        channel, part = self.channel, self.part_path.exists()
        if since == "another file of the same length":
            channel.replace(len(channel.content), new_id=True)
        elif since == "a new file":
            channel.replace(size, new_id=True)
        elif since == "the same document re-encoded":
            channel.replace(size + (size == len(channel.content)), new_id=False)
        if not self.state_path.exists():
            return
        if since == "the run died past its checkpoint" and part and not self.damage:
            with self.part_path.open("ab") as handle:
                handle.write(tail)
        elif since == "the partial file is lost":
            self.part_path.unlink(missing_ok=True)
        elif since == "the partial file is cut" and part and self.proven[2] > 0:
            with self.part_path.open("r+b") as handle:
                handle.truncate(self.proven[2] - 1)
            self.damage = self.damage or "offset"
        elif since == "the checkpoint is junk":
            self.state_path.write_bytes(junk)
            self.damage = "junk"
        elif since == "the checkpoint offset is no byte count" and (
            self.damage != "junk"
        ):
            state = json.loads(self.state_path.read_text())
            state["offset"] = offset
            self.state_path.write_text(json.dumps(state))
            self.damage = "offset"
        elif since == "the checkpoint is deleted":
            self.state_path.unlink()
            self.proven, self.damage = None, None

    @rule(
        since=SINCE,
        size=SIZES,
        tail=st.binary(min_size=1, max_size=20),
        junk=JUNK,
        offset=BAD_OFFSETS,
        parallel=st.integers(1, 5),
        fault=FAULTS,
        delays=DELAYS,
        busy=st.sampled_from([False] * 14 + [True]),
        output=st.sampled_from(["same"] * 12 + ["finished", "another"]),
    )
    def download(
        self, since, size, tail, junk, offset, parallel, fault, delays, busy, output
    ):
        self._since_the_last_run(since, size, tail, junk, offset)
        channel = self.channel
        channel.fault, channel.delays = fault, delays
        content, size = channel.content, len(channel.content)
        start = self._expected_start()
        before = self.state_path.read_bytes() if self.state_path.exists() else None

        if busy:
            with self._held_by_another_process():
                code, data = self._tg(parallel)
            assert code == 3 and data["error"]["code"] == "CONFIG"
            assert channel.streams == []
            return
        refused = {
            "finished": min(self.published, default=None),
            "another": self.out / "another.bin" if before is not None else None,
        }.get(output)
        if refused is not None:
            wanted, self.target = self.target, refused
            try:
                code, data = self._tg(parallel)
            finally:
                self.target = wanted
            assert code == 2 and data["error"]["code"] == "BLOCKED"
            assert channel.streams == []
            assert before is None or self.state_path.read_bytes() == before
            return
        code, data = self._tg(parallel)

        refusable = self.damage == "offset" and not channel.streams
        if start is None or (refusable and code == 2):
            assert code == 2 and data["error"]["code"] == "BLOCKED"
            assert channel.streams == []
            assert self.state_path.read_bytes() == before
            return
        left = -(-(size - start) // CHUNK)
        striped = size > CHUNK and parallel > 1 and start % CHUNK == 0 and left > 1
        kind, after, seconds = fault or ("none", 0, 0)
        hit = fault is not None and after < left
        stepped_down = hit and kind == "premium" and striped and seconds <= 30
        if channel.streams:
            assert min(channel.streams) == start
        if not hit or stepped_down:
            assert code == 0, data
            assert self.target.read_bytes() == content
            assert data["bytes"] == size and data["path"] == str(self.target)
            assert data["resumed"] is (start > 0)
            assert data["parallel"] == (parallel if size > CHUNK else 1)
            assert self.sleeps == ([seconds] if stepped_down else [])
            assert not self.state_path.exists() and not self.part_path.exists()
            self.published[self.target] = content
            self.target = self.out / f"file-{len(self.published)}.bin"
            self.proven, self.damage = None, None
            return
        if kind == "drop":
            assert code == 1 and data["error"]["code"] == "RUNTIME"
        elif kind == "short":
            assert code == 2 and data["error"]["code"] == "BLOCKED"
            assert f"/{size} bytes" in data["error"]["message"]
        else:
            assert code == 5 and data["error"]["code"] == "FLOOD_WAIT"
            assert data["error"]["retry_after"] == seconds
        assert not self.target.exists()
        state = json.loads(self.state_path.read_text())
        kept = self.part_path.read_bytes()
        assert state["offset"] == len(kept) and kept == content[: len(kept)]
        if striped:
            assert start <= len(kept) <= start + (after + parallel) * CHUNK
        else:
            assert len(kept) == start + after * CHUNK
        self.proven = (channel.media_id, size, len(kept))
        self.damage = None

    @invariant()
    def a_final_name_holds_one_whole_version_and_nothing_else_is_there(self):
        assert {path: path.read_bytes() for path in self.out.iterdir()} == (
            self.published
        )

    @invariant()
    def what_a_download_leaves_in_the_state_root_is_private(self):
        for path in self.state_path.parent.glob("*"):
            assert path.stat().st_mode & 0o777 == 0o600, path

    def teardown(self):
        os.umask(self.umask)
        self.patch.undo()
        self.directory.cleanup()


MediaDownloadMachine.TestCase.settings = settings(
    max_examples=100, stateful_step_count=14, derandomize=True, deadline=None
)
test_media_download = MediaDownloadMachine.TestCase


FIXTURES_OK = [HealthCheck.function_scoped_fixture]
HOSTILE_NAMES = st.one_of(
    st.sampled_from(
        ["../../x", "/etc/passwd", "..", ".", "a/../b", "C:\\x\\y.txt", "", " . "]
        + [".profile", "~", "x" * 300, "ж" * 150, "a\x00b", "a\nb", "\x1b[2Jx", "x/"]
    ),
    st.text(alphabet="ab. /\\~-\x00\n\t\x1b\u202eё😀", max_size=30),
)
HOSTILE_EXTENSIONS = st.sampled_from(
    [None, "", ".jpg", ".ogg", "jpg", ".", "./..", ".a/b", ".a\\b", "../x", ".\x00"]
)


@settings(
    max_examples=300, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(name=st.none() | HOSTILE_NAMES, extension=HOSTILE_EXTENSIONS)
def test_a_file_name_from_telegram_never_leaves_the_downloads_folder(
    name, extension, monkeypatch, capsys
):
    """The name of a file is written by whoever posted it. Whatever it says,
    the download lands as one printable name directly in `~/Downloads`."""
    with tempfile.TemporaryDirectory() as home:
        (Path(home) / "config.toml").write_text(SAMPLE)
        monkeypatch.setenv("TGCLI_CONFIG", str(Path(home) / "config.toml"))
        monkeypatch.setenv("TGCLI_STATE_DIR", str(Path(home) / "state"))
        monkeypatch.setenv("HOME", home)
        channel = Channel()
        channel.replace(5, new_id=True)
        channel.name, channel.extension = name, extension
        monkeypatch.setattr(transfer, "CHUNK_SIZE", CHUNK)
        make_session_fake(monkeypatch, channel)
        capsys.readouterr()

        code = main(["media", "download", "@channel", "42", "--json"])

        data = json.loads(capsys.readouterr().out)
        assert code == 0, data
        downloads = Path(home).resolve() / "Downloads"
        written = Path(data["path"])
        assert written.resolve().parent == downloads
        assert [path.name for path in downloads.iterdir()] == [written.name]
        assert written.read_bytes() == channel.content
        assert written.name.isprintable() and written.name not in ("", ".", "..")
        assert not set(written.name) & set("/\\")
        assert name is not None or written.name.startswith("media-42.")
        assert len(written.name.encode()) <= media_cmd.MAX_FILENAME_BYTES
        assert sorted(path.name for path in Path(home).iterdir()) == (
            ["Downloads", "config.toml", "state"]
        )


@settings(
    max_examples=300, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(
    size=SIZES,
    done=st.integers(0, 24),
    parallel=st.integers(0, 5),
    fault=FAULTS,
    delays=DELAYS,
    stop_after=st.none() | st.integers(1, 20),
)
def test_a_checkpoint_never_claims_a_byte_the_partial_file_does_not_hold(
    size, done, parallel, fault, delays, stop_after, tmp_path_factory, monkeypatch
):
    """Both download loops, stopped anywhere by an error or by the caller's
    clock (#487): every offset they record is a true prefix of the file, the
    last one is all that is left on disk, and none goes backwards."""
    monkeypatch.setattr(transfer, "CHUNK_SIZE", CHUNK)
    channel = Channel()
    channel.replace(size, new_id=True)
    channel.fault, channel.delays = fault, delays
    offset = min(done, size // CHUNK) * CHUNK
    part = tmp_path_factory.mktemp("download") / "file.part"
    part.write_bytes(channel.content[:offset] + b"unproven tail")
    transfer.keep_proven_bytes(part, offset)
    recorded = [offset]
    asked = []

    def checkpoint(current):
        assert current >= recorded[-1]
        assert part.read_bytes()[:current] == channel.content[:current]
        recorded.append(current)

    def should_stop():
        asked.append(1)
        return stop_after is not None and len(asked) >= stop_after

    async def sleep(seconds):
        await REAL_SLEEP(0)

    monkeypatch.setattr(transfer.asyncio, "sleep", sleep)
    loop = (
        transfer.download_resumable_windowed
        if parallel
        else transfer.download_resumable
    )
    options = {"parallel": parallel} if parallel else {}
    try:
        returned = asyncio.run(
            loop(
                channel,
                ns(document=ns(id=1), photo=None),
                part,
                offset=offset,
                size=size,
                checkpoint=checkpoint,
                should_stop=should_stop,
                **options,
            )
        )
    except (ConnectionError, *tg_errors.FLOOD_ERRORS):
        returned = recorded[-1]
    assert returned == recorded[-1] == part.stat().st_size
    assert part.read_bytes() == channel.content[:returned]
    if stop_after is not None:
        assert returned <= offset + (stop_after + max(parallel - 1, 0)) * CHUNK
    elif fault is None:
        assert returned == size


@settings(max_examples=500, derandomize=True, deadline=None)
@given(
    on_disk=st.none() | st.binary(max_size=40),
    offset=st.one_of(
        st.integers(-3, 45),
        st.booleans(),
        st.none(),
        st.floats(0, 40),
        st.integers(0, 40).map(str),
    ),
)
def test_only_a_byte_count_within_the_partial_file_is_a_checkpoint(
    on_disk, offset, tmp_path_factory
):
    """#446, for the download and the clone reupload alike: a recorded offset
    is believed only when it is a whole number of bytes the partial file
    has. Then the file is cut to it; otherwise nothing is touched."""
    part = tmp_path_factory.mktemp("partial") / "file.part"
    if on_disk is not None:
        part.write_bytes(on_disk)

    kept = transfer.keep_proven_bytes(part, offset)

    valid = on_disk is not None and type(offset) is int and 0 <= offset <= len(on_disk)
    if valid:
        assert kept == offset and part.read_bytes() == on_disk[:offset]
    else:
        assert kept is None
        assert (part.read_bytes() if part.exists() else None) == on_disk


class Uploads:
    """Telegram taking the parts of one file; a part can be refused once."""

    def __init__(self, fault):
        self.fault = fault
        self.taken: list[object] = []
        self.sent = 0

    async def __call__(self, request):
        await REAL_SLEEP(0)
        self.sent += 1
        if self.fault is not None and self.sent > self.fault[1]:
            kind, _, seconds = self.fault
            self.fault = None
            if kind == "drop":
                raise ConnectionError("connection lost")
            if kind == "short":
                return False
            if kind == "flood":
                raise telethon_errors.FloodWaitError(request=None, capture=seconds)
            raise telethon_errors.FloodPremiumWaitError(request=None, capture=seconds)
        self.taken.append(request)
        return True


@settings(
    max_examples=120, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(
    size=st.builds(
        lambda parts, tail: parts * UPLOAD_PART + tail,
        st.integers(0, 4),
        st.sampled_from([0, 1, UPLOAD_PART - 1]),
    ),
    parallel=st.integers(1, 6),
    fault=st.none()
    | st.tuples(
        st.sampled_from(["drop", "flood", "premium", "premium", "short"]),
        st.integers(0, 4),
        st.sampled_from([1, 30, 31, 400]),
    ),
)
def test_an_upload_hands_telegram_every_part_of_the_file_once_or_fails(
    size, parallel, fault, tmp_path_factory, monkeypatch
):
    """The parallel upload behind a clone reupload (#493) and its step down
    to one stream after a short premium flood (#525): Telegram ends up with
    each part exactly once and they join into the file, or the upload fails
    and names no file."""
    path = tmp_path_factory.mktemp("upload") / "file.bin"
    content = version_bytes(size, size)
    path.write_bytes(content)
    telegram = Uploads(fault)
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        await REAL_SLEEP(0)

    monkeypatch.setattr(transfer.asyncio, "sleep", sleep)
    parts = max(1, -(-size // UPLOAD_PART))
    hit = fault is not None and fault[1] < parts
    steps_down = (
        hit and fault[0] == "premium" and fault[2] <= 30 and min(parallel, parts) > 1
    )
    try:
        handle = asyncio.run(transfer.upload_parts(telegram, path, parallel=parallel))
    except (ConnectionError, RuntimeError, *tg_errors.FLOOD_ERRORS):
        assert hit and not steps_down
        return
    assert not hit or steps_down
    assert slept == ([fault[2]] if steps_down else [])
    assert all(
        isinstance(request, functions.upload.SaveFilePartRequest)
        and request.file_id == handle.id
        for request in telegram.taken
    )
    assert sorted(request.file_part for request in telegram.taken) == list(range(parts))
    joined = b"".join(
        request.bytes
        for request in sorted(telegram.taken, key=lambda request: request.file_part)
    )
    assert joined == content
    assert handle.parts == parts and handle.name == "file.bin"
    assert handle.md5_checksum == hashlib.md5(content).hexdigest()
