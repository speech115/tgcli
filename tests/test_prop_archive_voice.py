"""The life of a voice note in the archive: arrive, download, transcribe.

The fixed bugs here were all one kind: a note's row forgot or invented
something. A flood, a dropped connection or a busy download was counted
as a broken file until the note was given up for good; a media rate limit
rewound the update cursor; a finished transcript was reopened by a second
download; a row left `retryable` under one attempt cap was never ended
under a lower one. The machine drives `tg archive sync` and `tg archive
transcribe` at the CLI against a chat where notes arrive and captions are
edited, a download that answers in every way Telegram can, an engine that
answers in every way a local process can, and media files that vanish. A
small model of the two queues says what every row must be after every run.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule
from telethon import errors as telethon_errors
from telethon.tl import types
from telethon.tl.functions.updates import GetDifferenceRequest, GetStateRequest
from telethon.tl.types.updates import Difference, DifferenceEmpty, State

from tests.conftest import FakeClient, make_session_fake, ns
from tests.fakes.archive import archive_me, archive_user
from tgcli import pace
from tgcli.archive import (
    media as archive_media,
    store as store_mod,
    transcribe as transcribe_mod,
)
from tgcli.archive.media import MAX_MEDIA_ATTEMPTS
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd, media as media_cmd
from tgcli.errors import RateLimitError

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""
PEER = 7
DAY = datetime(2026, 1, 2, tzinfo=UTC)
ALICE = archive_user(user_id=PEER)
ITEM_FAILURES = ("gone", "short", "broken")
RUN_FAILURES = {
    "flood": (5, lambda: telethon_errors.FloodWaitError(request=None, capture=40)),
    "premium": (
        5,
        lambda: telethon_errors.FloodPremiumWaitError(request=None, capture=40),
    ),
    "limited": (5, lambda: RateLimitError("rate limited", retry_after=600)),
    "offline": (1, lambda: ConnectionError("connection lost")),
    "logged out": (
        1,
        lambda: telethon_errors.AuthKeyUnregisteredError(request=None),
    ),
}
DOWNLOADS = st.sampled_from(
    ["ok"] * 4 + [*ITEM_FAILURES] * 2 + [*RUN_FAILURES, "server", "busy"]
)
RETRYABLE = ("exit 1", "timeout", "cannot start")
TERMINAL = ("exit 2", "no output", "another engine", "silence")
ENGINE = st.sampled_from(["ok"] * 6 + [*RETRYABLE] * 3 + [*TERMINAL])
SINCE = st.sampled_from(
    ["nothing", "nothing", "a voice note arrives", "a caption is edited"]
    + ["a media file vanishes"] * 2
)


def voice_note(message_id: int, caption: str, size: int) -> types.Message:
    document = types.Document(
        id=message_id,
        access_hash=1,
        file_reference=b"",
        date=DAY,
        mime_type="audio/ogg",
        size=size,
        dc_id=2,
        attributes=[types.DocumentAttributeAudio(duration=3, voice=True)],
    )
    return types.Message(
        id=message_id,
        peer_id=types.PeerUser(PEER),
        message=caption,
        date=DAY + timedelta(minutes=message_id),
        out=False,
        media=types.MessageMediaDocument(document=document, voice=True),
        edit_date=DAY if "edited" in caption else None,
    )


class Chat(FakeClient):
    """A private chat where voice notes arrive; each file answers as planned."""

    def __init__(self):
        super().__init__(
            me=archive_me(), entities={PEER: ALICE, str(PEER): ALICE, "@alice": ALICE}
        )
        self.files: dict[int, bytes] = {}
        self.captions: dict[int, str] = {}
        self.log: list[tuple[str, int]] = []
        self.plan: dict[int, str] = {}
        self.asked: list[int] = []
        self.asked_from: list[int] = []

    def _state(self) -> State:
        return State(pts=len(self.log), qts=1, date=DAY, seq=1, unread_count=0)

    def _note(self, message_id: int) -> types.Message:
        size = len(self.files[message_id])
        return voice_note(message_id, self.captions[message_id], size)

    async def __call__(self, request):
        if isinstance(request, GetStateRequest):
            return self._state()
        assert isinstance(request, GetDifferenceRequest), request
        self.asked_from.append(request.pts)
        events = self.log[request.pts :]
        if not events:
            return DifferenceEmpty(date=DAY, seq=1)
        new = [mid for kind, mid in events if kind == "new"]
        edited = dict.fromkeys(mid for kind, mid in events if kind == "edit")
        return Difference(
            new_messages=[self._note(mid) for mid in new],
            new_encrypted_messages=[],
            other_updates=[
                types.UpdateEditMessage(message=self._note(mid), pts=0, pts_count=1)
                for mid in edited
                if mid not in new
            ],
            chats=[],
            users=[ALICE],
            state=self._state(),
        )

    async def get_messages(self, entity, ids=None, limit=None, reply_to=None):
        assert ids is not None
        self.asked.append(ids)
        outcome = self.plan.get(ids, "ok")
        if outcome in RUN_FAILURES:
            raise RUN_FAILURES[outcome][1]()
        if outcome == "server":
            raise telethon_errors.ServerError(request=None, message="X", code=500)
        if outcome == "broken":
            raise ValueError("no such file location")
        if outcome == "gone":
            return None
        return ns(
            id=ids,
            media=ns(document=ns(id=ids), photo=None),
            file=ns(name="voice.ogg", size=len(self.files[ids]), ext=".ogg"),
        )

    async def iter_download(self, media, *, offset=0, request_size=None, **kwargs):
        message_id = media.document.id
        data = self.files[message_id]
        if self.plan.get(message_id) == "short":
            data = data[:-1]
        yield data[offset:]


@dataclass
class Row:
    """What the archive must hold about one voice note."""

    status: str = "pending"
    attempts: int = 0
    media_status: str = "pending"
    media_attempts: int = 0
    has_path: bool = False
    text: str | None = None

    def media_failed(self) -> None:
        self.has_path = False
        self.media_attempts += 1
        gave_up = self.media_attempts >= MAX_MEDIA_ATTEMPTS
        self.media_status = "no_media" if gave_up else "retryable"
        if gave_up and self.status in ("pending", "retryable"):
            self.status = "no_transcript"


class VoiceNoteMachine(RuleBasedStateMachine):
    """#330 and #423 (a flood, a cooldown, a dropped connection, a dead
    session, a Telegram 500 and a busy download cost a note no attempt),
    #344 (the update cursor is saved before the media pass), #400 (a note
    whose media gave up ends as `no_transcript`), #407 (a finished or ended
    transcript stays so through a second download), the lower-cap fix (a row
    past this run's attempt cap is ended), a vanished media file going back
    to the media queue, and #403 (one sync and one transcribe at a time)."""

    def __init__(self):
        super().__init__()
        self.patch = pytest.MonkeyPatch()
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        (root / "config.toml").write_text(SAMPLE)
        self.patch.setenv("TGCLI_CONFIG", str(root / "config.toml"))
        self.patch.setenv("TGCLI_STATE_DIR", str(root / "state"))
        for name in ("TGCLI_READONLY", "TGCLI_NO_SEND", "TGCLI_ACCOUNT"):
            self.patch.delenv(name, raising=False)
        (root / "state" / "sessions").mkdir(parents=True)
        (root / "state" / "sessions" / "main.session").write_bytes(b"x")
        self.chat = Chat()
        make_session_fake(self.patch, self.chat)
        self.engine_plan: dict[int, str] = {}
        self.engine_ran: list[int] = []
        self.patch.setattr(transcribe_mod.shutil, "which", lambda _: "/bin/transcribe")
        self.patch.setattr(transcribe_mod.subprocess, "run", self._engine)
        pace.reset()
        self.rows: dict[int, Row] = {}
        self.captions: dict[int, str] = {}
        self.delivered = 0
        assert self._tg("archive", "init")[0] == 0
        assert self._tg("archive", "sync")[0] == 0
        self.account = archive_cmd.account_dir("main")

    def _tg(self, *argv) -> tuple[int, dict]:
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = main([*argv, "--json"])
        return code, json.loads(out.getvalue())

    def _engine(self, argv, **kwargs):
        media = Path(argv[1])
        message_id = int(media.stem)
        assert media.read_bytes() == self.chat.files[message_id]
        self.engine_ran.append(message_id)
        outcome = self.engine_plan.get(message_id, "ok")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        if outcome == "cannot start":
            raise OSError("exec format error")
        if outcome in ("exit 1", "exit 2"):
            return ns(returncode=int(outcome[-1]), stdout="", stderr="failed")
        out = Path(argv[argv.index("--out") + 1])
        engine = "whisper" if outcome == "another engine" else "fluidaudio-parakeet-v3"
        text = "" if outcome == "silence" else f"said in note {message_id}"
        if outcome != "no output":
            (out / "manifest.json").write_text(json.dumps({"engine": engine}))
            (out / "transcript.json").write_text(
                json.dumps({"turns": [{"text": text}]})
            )
        return ns(returncode=0, stdout="", stderr="")

    def _file(self, message_id: int) -> Path:
        return self.account / "media" / str(PEER) / f"{message_id}.ogg"

    @contextlib.contextmanager
    def _locked(self, paths):
        descriptors = []
        try:
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
                descriptors.append(descriptor)
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            for descriptor in descriptors:
                os.close(descriptor)

    @initialize(notes=st.integers(1, 3))
    def some_voice_notes_are_there(self, notes):
        for _ in range(notes):
            self._since_the_last_run("a voice note arrives", 0)

    def _since_the_last_run(self, since, pick) -> None:
        chat = self.chat
        if since == "a voice note arrives":
            message_id = len(chat.files) + 1
            chat.files[message_id] = bytes([message_id]) * (1 + pick % 9)
            chat.captions[message_id] = f"note {message_id}"
            chat.log.append(("new", message_id))
        elif since == "a caption is edited":
            message_id = 1 + pick % len(chat.files)
            chat.captions[message_id] += " edited"
            chat.log.append(("edit", message_id))
        elif since == "a media file vanishes":
            files = [mid for mid in sorted(self.rows) if self._file(mid).exists()]
            if files:
                self._file(files[pick % len(files)]).unlink()

    def _media_candidates(self) -> set[int]:
        return {
            mid
            for mid, row in self.rows.items()
            if row.media_attempts < MAX_MEDIA_ATTEMPTS
            and (
                (not row.has_path and row.media_status in ("pending", "retryable"))
                or (row.has_path and not self._file(mid).exists())
            )
        }

    @rule(
        since=SINCE,
        pick=st.integers(0, 50),
        runs=st.sampled_from(["sync", "transcribe", "both", "both"]),
        downloads=st.lists(DOWNLOADS, min_size=1, max_size=5),
        max_media=st.sampled_from([1, 2, 50]),
        engine=st.lists(ENGINE, min_size=1, max_size=5),
        max_attempts=st.sampled_from([1, 2, 3, 3, 5, 5]),
        limit=st.sampled_from([1, 2, 20]),
        another_runs=st.sampled_from([False] * 11 + [True]),
    )
    def the_scheduled_jobs_run(
        self,
        since,
        pick,
        runs,
        downloads,
        max_media,
        engine,
        max_attempts,
        limit,
        another_runs,
    ):
        """What launchd does every hour: `archive sync`, then `archive
        transcribe`, with whatever happened to the chat and the disk since."""
        self._since_the_last_run(since, pick)
        if runs != "transcribe":
            self._sync(downloads, max_media, another_runs)
        if runs != "sync":
            self._transcribe(engine, max_attempts, limit, another_runs)

    def _sync(self, outcomes, max_media, another_sync_runs):
        chat = self.chat
        chat.plan = {mid: outcomes[mid % len(outcomes)] for mid in chat.files}
        chat.asked.clear()
        chat.asked_from.clear()
        argv = ["archive", "sync", "--max-media", str(max_media)]
        if another_sync_runs:
            with self._locked([self.account / "sync.lock"]):
                code, data = self._tg(*argv)
            assert code == 3 and data["error"]["code"] == "CONFIG"
            assert chat.asked == []
            return
        busy = [
            media_cmd._state_paths(media_cmd.MediaSource(str(PEER), mid, None))[
                0
            ].with_suffix(".lock")
            for mid, outcome in chat.plan.items()
            if outcome == "busy"
        ]
        known = self.delivered
        for _, mid in chat.log[self.delivered :]:
            self.rows.setdefault(mid, Row())
            self.captions[mid] = chat.captions[mid]
        self.delivered = len(chat.log)
        candidates = self._media_candidates()

        with self._locked(busy):
            code, data = self._tg(*argv)

        assert chat.asked_from[0] == known and set(chat.asked_from) <= {
            known,
            len(chat.log),
        }
        assert len(set(chat.asked)) == len(chat.asked)
        assert set(chat.asked) <= candidates
        from tgcli.archive import sync as sync_mod

        stopped = [
            mid for mid in chat.asked if chat.plan[mid] in (*RUN_FAILURES, "server")
        ]
        tail = set(chat.asked[-sync_mod.ARCHIVE_MEDIA_CONCURRENCY :])
        assert set(stopped) <= tail
        if not stopped:
            assert len(chat.asked) == min(max_media, len(candidates))
        downloaded, failed, skipped = [], [], []
        for mid in chat.asked:
            outcome = chat.plan[mid]
            if outcome == "ok":
                row = self.rows[mid]
                row.has_path, row.media_attempts, row.media_status = True, 0, "done"
                assert self._file(mid).read_bytes() == chat.files[mid]
                downloaded.append(mid)
            elif outcome in ITEM_FAILURES:
                self.rows[mid].media_failed()
                failed.append(mid)
            elif outcome == "busy":
                skipped.append(mid)
        run_failures = [
            RUN_FAILURES[chat.plan[mid]]
            for mid in stopped
            if chat.plan[mid] in RUN_FAILURES
        ]
        if run_failures:
            assert code in {entry[0] for entry in run_failures}
            assert data["error"]["code"] == ("FLOOD_WAIT" if code == 5 else "RUNTIME")
            return
        assert code == 0, data
        media = data["media"]
        assert media["downloaded"] == len(downloaded)
        assert media["skipped"] == len(skipped)
        assert [item["message_id"] for item in media["failed"]] == failed
        assert media["remaining"] is bool(self._media_candidates())

    def _transcribe(self, outcomes, max_attempts, limit, another_transcribe_runs):
        self.engine_plan = {mid: outcomes[mid % len(outcomes)] for mid in self.rows}
        self.engine_ran.clear()
        argv = ["archive", "transcribe", "--max-attempts", str(max_attempts)]
        argv += ["--limit", str(limit)]
        if another_transcribe_runs:
            with self._locked([self.account / "transcribe.lock"]):
                code, data = self._tg(*argv)
            assert code == 3 and data["error"]["code"] == "CONFIG"
            assert self.engine_ran == []
            return

        code, data = self._tg(*argv)

        assert code == 0, data
        for row in self.rows.values():
            if row.status in ("pending", "retryable") and row.attempts >= max_attempts:
                row.status = "no_transcript"
        queue = sorted(
            (mid for mid, row in self.rows.items() if self._ready(row, max_attempts)),
            reverse=True,
        )[:limit]
        counted = {"transcribed": 0, "retryable": 0, "no_transcript": 0, "lost": 0}
        heard = []
        for mid in queue:
            row = self.rows[mid]
            if not self._file(mid).exists():
                row.media_failed()
                counted["lost"] += 1
                continue
            heard.append(mid)
            outcome = self.engine_plan[mid]
            if outcome == "ok":
                row.status, row.text = "done", f"said in note {mid}"
                counted["transcribed"] += 1
                continue
            row.attempts += 1
            ended = outcome in TERMINAL or row.attempts >= max_attempts
            row.status = "no_transcript" if ended else "retryable"
            counted["no_transcript" if ended else "retryable"] += 1
        assert sorted(self.engine_ran, reverse=True) == heard
        assert data["queued"] == len(queue) and data["attempted"] == len(heard)
        assert data["skipped_missing_media"] == counted.pop("lost")
        assert {key: data[key] for key in counted} == counted
        assert data["remaining"] is any(
            self._ready(row, max_attempts) for row in self.rows.values()
        )

    @staticmethod
    def _ready(row: Row, max_attempts: int) -> bool:
        return (
            row.status in ("pending", "retryable")
            and row.media_status == "done"
            and row.has_path
            and row.attempts < max_attempts
        )

    @invariant()
    def every_row_is_what_the_runs_so_far_made_it(self):
        conn = store_mod.connect(archive_cmd.db_path("main"))
        try:
            stored = {
                mid: store_mod.transcript_row(conn, PEER, mid) for mid in self.rows
            }
            captions = {
                int(row["message_id"]): row["text"]
                for row in conn.execute("SELECT message_id, text FROM messages")
            }
        finally:
            conn.close()
        assert captions == self.captions
        for mid, row in self.rows.items():
            found = stored[mid]
            assert found is not None, mid
            assert (
                Row(
                    status=found["status"],
                    attempts=found["attempts"],
                    media_status=found["media_status"],
                    media_attempts=found["media_attempts"],
                    has_path=found["media_path"] is not None,
                    text=found["text"],
                )
                == row
            ), (mid, found)

    @invariant()
    def status_counts_what_the_rows_say(self):
        code, data = self._tg("archive", "status")
        assert code == 0
        expected = dict.fromkeys(("pending", "retryable", "done", "no_transcript"), 0)
        for row in self.rows.values():
            expected[row.status] += 1
        assert data["transcript_status"] == expected

    def teardown(self):
        self.patch.undo()
        self.directory.cleanup()


VoiceNoteMachine.TestCase.settings = settings(
    max_examples=50, stateful_step_count=12, derandomize=True, deadline=None
)
test_voice_notes = VoiceNoteMachine.TestCase


@settings(max_examples=300, derandomize=True, deadline=None)
@given(
    ended=st.sampled_from(["done", "no_transcript"]),
    failures=st.integers(0, 4),
    events=st.lists(
        st.sampled_from(["the media fails", "the media is published", "an edit"])
        | st.integers(1, 5),
        max_size=10,
    ),
)
def test_nothing_that_happens_to_the_media_reopens_an_ended_transcript(
    ended, failures, events, tmp_path_factory
):
    """#407 for every order of events: a transcript that is finished, or
    given up, after any number of failed attempts, keeps its text, status
    and attempt count while its media is lost, fetched again or given up,
    its caption is edited, or a run with another attempt cap (the numbers)
    sweeps the queue."""
    conn = store_mod.connect(tmp_path_factory.mktemp("archive") / "archive.db")
    payload = {
        "id": 1,
        "date": "2026-01-02T00:00:00+00:00",
        "from": {"id": PEER},
        "text": "note",
        "media": "MessageMediaDocument",
        "media_kind": "voice",
    }
    try:
        store_mod.ensure_meta(conn, account_user_id=42, account_alias="main")
        with conn:
            store_mod.upsert_message(conn, PEER, payload)
            archive_media.set_media_path(
                conn, PEER, 1, path="media/7/1.ogg", media_kind="voice"
            )
            for _ in range(failures):
                store_mod.record_transcript_failure(
                    conn, PEER, 1, status="retryable", error="engine crashed"
                )
            if ended == "done":
                store_mod.record_transcript_success(
                    conn, PEER, 1, text="said", model="parakeet", model_version="v3"
                )
            else:
                store_mod.record_transcript_failure(
                    conn, PEER, 1, status="no_transcript", error="refused"
                )
        kept = ("status", "text", "attempts", "model")
        before = {key: store_mod.transcript_row(conn, PEER, 1)[key] for key in kept}
        for number, event in enumerate(events):
            with conn:
                if event == "the media fails":
                    archive_media.record_media_failure(conn, PEER, 1, error="gone")
                elif event == "the media is published":
                    archive_media.set_media_path(
                        conn, PEER, 1, path="media/7/1.ogg", media_kind="voice"
                    )
                elif event == "an edit":
                    edited = payload | {"text": f"note, edit {number}"}
                    store_mod.upsert_message(conn, PEER, edited)
                else:
                    store_mod.exhaust_transcripts(conn, max_attempts=event)
            row = store_mod.transcript_row(conn, PEER, 1)
            assert {key: row[key] for key in kept} == before
    finally:
        conn.close()
