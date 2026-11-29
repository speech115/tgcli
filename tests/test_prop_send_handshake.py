"""`tg send` preview → commit against a model of Telegram, and its confirmation.

The fixed bugs in the handshake were each one path to the same two failures:
a message the owner approved once goes out twice, or something goes out that
no preview showed. The machine drives previews, commits Telegram answers in
every way it can (confirmed, answer lost after delivery, refused before
delivery, flood, a confirmation for another id), commits through the wrong
command or in readonly mode, expiry, and a username that moved to another
peer. Telegram is modelled as it behaves: it dedupes by `random_id`.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule
from telethon import errors as telethon_errors
from telethon.tl import types

from tests.conftest import make_session_fake, ns
from tgcli import confirm, safety
from tgcli.cli import main
from tgcli.errors import PolicyError

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""
ALICE, MALLORY = 7, 8
TEXTS = st.text(alphabet="abc xyz😀я", min_size=1, max_size=12).filter(
    lambda text: text.strip() == text and text != ""
)
ANSWERS = st.sampled_from(["confirmed", "lost", "refused", "flood", "garbled"])


class Telegram:
    """The account's Telegram: what reached it, and what it delivered."""

    def __init__(self):
        self.alice = ALICE
        self.received = []
        self.delivered: dict[int, str] = {}
        self.answer = "confirmed"

    async def get_entity(self, chat):
        return types.User(id=self.alice, access_hash=1, first_name="Alice")

    async def get_input_entity(self, chat):
        return types.InputPeerUser(user_id=self.alice, access_hash=1)

    async def __call__(self, request):
        answer, self.answer = self.answer, "confirmed"
        if answer == "flood":
            raise telethon_errors.FloodWaitError(request=None, capture=60)
        if answer == "refused":
            raise telethon_errors.ServerError(request=None, message="X", code=500)
        self.received.append(request)
        if request.random_id in self.delivered:
            raise telethon_errors.RandomIdDuplicateError(request=request)
        self.delivered[request.random_id] = request.message
        if answer == "lost":
            raise telethon_errors.ServerError(request=None, message="X", code=500)
        confirmed = request.random_id + (1 if answer == "garbled" else 0)
        return ns(
            updates=[types.UpdateMessageID(id=len(self.delivered), random_id=confirmed)]
        )


class SendHandshakeMachine(RuleBasedStateMachine):
    """H1-H4 of `preview_commit`, the retryable `random_id` (ADR-0028), the
    duplicate-confirmation and RANDOM_ID_DUPLICATE fixes (#390), expired
    previews never sticky-pending (ADR-0102), handshakes keyed by command
    (#449), the pinned preview peer (#520) and 0600 previews."""

    previews = Bundle("previews")

    def __init__(self):
        super().__init__()
        self.patch = pytest.MonkeyPatch()
        self.directory = tempfile.TemporaryDirectory()
        self.umask = os.umask(0)
        root = Path(self.directory.name)
        (root / "config.toml").write_text(SAMPLE)
        self.patch.setenv("TGCLI_CONFIG", str(root / "config.toml"))
        self.patch.setenv("TGCLI_STATE_DIR", str(root / "state"))
        for name in ("TGCLI_READONLY", "TGCLI_NO_SEND", "TGCLI_ACCOUNT"):
            self.patch.delenv(name, raising=False)
        self.telegram = Telegram()
        make_session_fake(self.patch, self.telegram)
        self.shown: dict[str, dict] = {}

    def _tg(self, *argv) -> tuple[int, dict]:
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = main([*argv, "--json"])
        return code, json.loads(out.getvalue())

    def _file(self, preview_id) -> Path:
        (found,) = (
            path
            for path in safety.previews_dir().iterdir()
            if path.stem == preview_id and path.suffix != ".attempted"
        )
        return found

    @rule(target=previews, text=TEXTS)
    def preview(self, text):
        self.telegram.alice = ALICE
        before = len(self.telegram.received)
        code, data = self._tg("send", "@alice", text, "--format", "plain", "--preview")
        assert code == 0 and len(self.telegram.received) == before
        preview_id = data["preview_id"]
        stored = json.loads(self._file(preview_id).read_text())["payload"]
        self.shown[preview_id] = {
            "text": text,
            "random_id": stored["random_id"],
            "used": False,
            "expired": False,
        }
        return preview_id

    @rule(
        preview_id=previews,
        answer=ANSWERS,
        expire_first=st.sampled_from([False] * 6 + [True]),
        owner=st.sampled_from([ALICE] * 5 + [MALLORY]),
    )
    def commit(self, preview_id, answer, expire_first, owner):
        shown = self.shown[preview_id]
        if expire_first:
            self._expire(preview_id)
        self.telegram.alice = owner
        was_delivered = shown["random_id"] in self.telegram.delivered
        before = len(self.telegram.received)
        self.telegram.answer = answer

        code, data = self._tg("send", "--commit", preview_id)

        self.telegram.answer = "confirmed"
        reached = len(self.telegram.received) - before
        if shown["used"] or shown["expired"] or owner != ALICE:
            assert (code, reached) == (2, 0)
            shown["refused_as_expired"] = shown["expired"] and not shown["used"]
            return
        if answer in ("flood", "refused"):
            assert (code, reached) == (5 if answer == "flood" else 1, 0)
            return
        assert reached == 1
        if was_delivered or answer == "confirmed":
            assert code == 0 and data["already_sent"] == was_delivered
            assert (data["message_id"] is None) == was_delivered
            shown["used"] = True
        else:
            assert code == (1 if answer == "lost" else 2)

    @rule(preview_id=previews, command=st.sampled_from(["edit", "delete"]))
    def commit_through_another_command(self, preview_id, command):
        before = len(self.telegram.received)
        code, _ = self._tg(command, "--commit", preview_id)
        assert (code, len(self.telegram.received)) == (2, before)

    @rule(preview_id=previews, how=st.sampled_from(["--readonly", "TGCLI_READONLY"]))
    def commit_in_readonly_mode(self, preview_id, how):
        before = len(self.telegram.received)
        if how == "--readonly":
            code, _ = self._tg("send", "--commit", preview_id, "--readonly")
        else:
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("TGCLI_READONLY", " True ")
                code, _ = self._tg("send", "--commit", preview_id)
        assert (code, len(self.telegram.received)) == (2, before)

    def _expire(self, preview_id):
        path = self._file(preview_id)
        if path.suffix == ".used":
            return
        record = json.loads(path.read_text())
        record["expires_at"] = "2020-01-01T00:00:00+00:00"
        path.write_text(json.dumps(record))
        self.shown[preview_id]["expired"] = True

    @invariant()
    def telegram_received_only_what_a_preview_showed_under_its_random_id(self):
        approved = {shown["random_id"]: shown["text"] for shown in self.shown.values()}
        for request in self.telegram.received:
            assert approved[request.random_id] == request.message
            assert request.peer.user_id == ALICE

    @invariant()
    def a_spent_or_expired_preview_is_never_left_pending(self):
        for preview_id, shown in self.shown.items():
            path = self._file(preview_id)
            assert path.stat().st_mode & 0o777 == 0o600
            assert (path.suffix == ".used") == shown["used"]
            if shown.get("refused_as_expired"):
                assert path.suffix == ".json"

    @invariant()
    def every_request_was_audited_before_it_left(self):
        try:
            rows = [
                json.loads(line)
                for line in safety.audit_path().read_text().splitlines()
            ]
        except FileNotFoundError:
            rows = []
        for preview_id, shown in self.shown.items():
            mine = [row for row in rows if row.get("preview_id") == preview_id]
            sent = [
                r for r in self.telegram.received if r.random_id == shown["random_id"]
            ]
            assert len([row for row in mine if row["action"] == "send"]) >= len(sent)
            results = [row for row in mine if row["action"] == "send-result"]
            assert len(results) == (1 if shown["used"] else 0)

    def teardown(self):
        safety.release_commit_locks()
        os.umask(self.umask)
        self.patch.undo()
        self.directory.cleanup()


SendHandshakeMachine.TestCase.settings = settings(
    max_examples=100, stateful_step_count=12, derandomize=True, deadline=None
)
test_send_handshake = SendHandshakeMachine.TestCase


IDS = st.integers(-2, 6) | st.booleans() | st.none()
RANDOM_IDS = st.lists(st.integers(1, 6), min_size=1, max_size=4)
CONFIRMATIONS = st.lists(
    st.tuples(st.integers(1, 7), IDS).map(
        lambda pair: types.UpdateMessageID(id=pair[1], random_id=pair[0])
    )
    | st.just(types.UpdateReadHistoryInbox(types.PeerUser(1), 1, 0, 1, 1)),
    max_size=6,
)


@settings(max_examples=500, derandomize=True, deadline=None)
@given(random_ids=RANDOM_IDS, updates=CONFIRMATIONS)
def test_ids_are_reported_only_for_a_one_to_one_confirmation(random_ids, updates):
    """The duplicate-confirmation fix: an id is reported only when Telegram
    confirmed every `random_id` exactly once, each with its own real id."""
    confirmations = [
        (update.random_id, update.id)
        for update in updates
        if isinstance(update, types.UpdateMessageID)
    ]
    try:
        ids = confirm.confirmed_ids(ns(updates=updates), random_ids)
    except PolicyError:
        return

    assert sorted(confirmations) == sorted(zip(random_ids, ids, strict=True))
    assert len(set(ids)) == len(ids) == len(set(random_ids))
    assert all(type(item) is int and item > 0 for item in ids)


@settings(max_examples=300, derandomize=True, deadline=None)
@given(
    pairs=st.dictionaries(st.integers(1, 2**62), st.integers(1, 2**31), max_size=5)
    .filter(lambda pairs: len(set(pairs.values())) == len(pairs))
    .filter(bool),
    data=st.data(),
)
def test_a_complete_confirmation_is_read_in_the_order_of_the_request(pairs, data):
    random_ids = list(pairs)
    updates = [
        types.UpdateMessageID(id=message_id, random_id=random_id)
        for random_id, message_id in pairs.items()
    ]

    shuffled = data.draw(st.permutations(updates))

    assert confirm.confirmed_ids(ns(updates=shuffled), random_ids) == [
        pairs[random_id] for random_id in random_ids
    ]
