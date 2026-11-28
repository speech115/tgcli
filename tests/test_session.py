import asyncio
import fcntl
import os
from pathlib import Path

import pytest
from telethon import errors as telethon_errors
from telethon.tl import functions, types

from tgcli import pace, session, state_paths
from tgcli.config import Account
from tgcli.errors import ConfigError, RateLimitError

ACCOUNT = Account(alias="t", api_id=1, api_hash="h", session="t")


class FakeTelethonClient:
    def __init__(self, authorized=True):
        self.authorized = authorized
        self.connected = False

    async def connect(self):
        self.connected = True

    async def is_user_authorized(self):
        return self.authorized

    async def disconnect(self):
        self.connected = False

    async def _call(self, sender, request, *args, **kwargs):
        """Present because the real client has it: `tg run` wraps it."""
        return None


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    return tmp_path


async def test_client_connects_and_disconnects(state, monkeypatch):
    fake = FakeTelethonClient()
    monkeypatch.setattr(
        session, "_make_client", lambda path, account, *, mutation_safe=False: fake
    )
    async with session.client(ACCOUNT) as tg:
        assert tg.connected is True
    assert fake.connected is False


async def test_client_creates_private_state_tree_under_wide_umask(
    state, monkeypatch, wide_umask
):
    """sessions/ (and the state root) must be 0700 regardless of umask —
    a .session file is full access to a Telegram account."""
    fake = FakeTelethonClient()
    monkeypatch.setattr(
        session, "_make_client", lambda path, account, *, mutation_safe=False: fake
    )
    async with session.client(ACCOUNT):
        pass
    assert state.stat().st_mode & 0o777 == 0o700
    assert (state / "sessions").stat().st_mode & 0o777 == 0o700


async def test_client_repairs_loose_state_dir_modes(state, monkeypatch, wide_umask):
    fake = FakeTelethonClient()
    monkeypatch.setattr(
        session, "_make_client", lambda path, account, *, mutation_safe=False: fake
    )
    (state / "sessions").mkdir(parents=True)
    os.chmod(state, 0o777)
    os.chmod(state / "sessions", 0o777)
    async with session.client(ACCOUNT):
        pass
    assert state.stat().st_mode & 0o777 == 0o700
    assert (state / "sessions").stat().st_mode & 0o777 == 0o700


async def test_client_never_chmods_above_the_state_root(
    tmp_path, monkeypatch, wide_umask
):
    """A custom TGCLI_STATE_DIR may live under a shared parent — the parent
    is not tgcli's property and must keep its mode."""
    parent = tmp_path / "custom"
    parent.mkdir()
    os.chmod(parent, 0o755)
    monkeypatch.setenv("TGCLI_STATE_DIR", str(parent / "state"))
    fake = FakeTelethonClient()
    monkeypatch.setattr(
        session, "_make_client", lambda path, account, *, mutation_safe=False: fake
    )
    async with session.client(ACCOUNT):
        pass
    assert parent.stat().st_mode & 0o777 == 0o755
    assert (parent / "state").stat().st_mode & 0o777 == 0o700


async def test_client_tightens_session_file_before_connect(
    state, monkeypatch, wide_umask
):
    """Telethon creates the SQLite session during client construction, so
    the 0600 tighten must land before any network use."""
    connect_mode = {}

    class RecordingClient(FakeTelethonClient):
        def __init__(self, path):
            super().__init__()
            self.path = path

        async def connect(self):
            connect_mode["mode"] = self.path.stat().st_mode & 0o777
            await super().connect()

    def make(path, account, *, mutation_safe=False):
        path.write_bytes(b"db")
        os.chmod(path, 0o644)
        return RecordingClient(path)

    monkeypatch.setattr(session, "_make_client", make)
    async with session.client(ACCOUNT):
        pass
    assert connect_mode["mode"] == 0o600


async def test_client_session_chmod_failure_is_fail_open(state, monkeypatch):
    """Permission repair is protection, not a new failure mode."""
    fake = FakeTelethonClient()

    def make(path, account, *, mutation_safe=False):
        path.write_bytes(b"db")
        return fake

    monkeypatch.setattr(session, "_make_client", make)

    def deny(path, mode, *args, **kwargs):
        raise PermissionError("chmod denied")

    monkeypatch.setattr(state_paths.os, "chmod", deny)
    async with session.client(ACCOUNT) as tg:
        assert tg.connected is True
    assert fake.connected is False


async def test_busy_lock_fails_fast_with_config_error(state, monkeypatch):
    monkeypatch.setattr(session, "BUSY_WAIT_SECONDS", 0.0)
    fake = FakeTelethonClient()
    monkeypatch.setattr(
        session, "_make_client", lambda path, account, *, mutation_safe=False: fake
    )
    lock_path = session.session_path(ACCOUNT).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = open(lock_path, "w")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with pytest.raises(ConfigError, match="busy"):
        async with session.client(ACCOUNT):
            pass
    holder.close()


async def test_unauthorized_session_raises_config_error(state, monkeypatch):
    fake = FakeTelethonClient(authorized=False)
    monkeypatch.setattr(
        session, "_make_client", lambda path, account, *, mutation_safe=False: fake
    )
    with pytest.raises(ConfigError, match="not authorized") as excinfo:
        async with session.client(ACCOUNT):
            pass
    assert "tg accounts login" in str(excinfo.value)
    assert "phase 6" not in str(excinfo.value)
    assert "authorize manually" not in str(excinfo.value)
    assert fake.connected is False


DEAD_SESSION_ERRORS = [
    telethon_errors.SessionRevokedError,
    telethon_errors.AuthKeyUnregisteredError,
    telethon_errors.SessionExpiredError,
    telethon_errors.UserDeactivatedError,
]


@pytest.mark.parametrize("error_type", DEAD_SESSION_ERRORS)
async def test_revoked_session_during_command_raises_reauthentication_error(
    state, monkeypatch, error_type
):
    fake = FakeTelethonClient()
    monkeypatch.setattr(
        session, "_make_client", lambda path, account, *, mutation_safe=False: fake
    )

    with pytest.raises(ConfigError, match="needs reauthentication") as excinfo:
        async with session.client(ACCOUNT):
            raise error_type(request=None)
    assert excinfo.value.exit_code == 3


class FailingSender:
    def __init__(self, error_factory):
        self.error_factory = error_factory
        self.calls = 0

    def send(self, request, *, ordered=False):
        del ordered
        self.calls += 1
        future = asyncio.get_running_loop().create_future()
        future.set_exception(self.error_factory(request))
        return future


@pytest.mark.parametrize("mutation_safe", [True, False], ids=["mutation", "regular"])
async def test_telegram_internal_error_surfaces_as_itself_not_a_value_error(
    tmp_path, monkeypatch, mutation_safe
):
    """Telethon reports a call whose retries ran out as ValueError, the same
    type `get_entity` uses for "no such peer". Callers turned that into
    permanent state: one 500 switched a clone's comments off for good."""

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", fake_sleep)
    tg = session._make_client(
        Path(tmp_path / "client"), ACCOUNT, mutation_safe=mutation_safe
    )
    request = functions.messages.GetHistoryRequest(
        peer=types.InputPeerEmpty(),
        offset_id=0,
        offset_date=None,
        add_offset=0,
        limit=1,
        max_id=0,
        min_id=0,
        hash=0,
    )
    sender = FailingSender(
        lambda sent: telethon_errors.ServerError(
            request=sent, message="INTERNAL", code=500
        )
    )

    with pytest.raises(telethon_errors.ServerError):
        await tg._call(sender, request)


class FloodingSender:
    """Answers the first send with a FloodWait, every later one with a result."""

    def __init__(self, seconds, *, premium=False, failures=1):
        self.seconds = seconds
        self.premium = premium
        self.failures = failures
        self.calls = 0

    def send(self, request, *, ordered=False):
        del ordered
        self.calls += 1
        future = asyncio.get_running_loop().create_future()
        if self.calls <= self.failures:
            error_cls = (
                telethon_errors.FloodPremiumWaitError
                if self.premium
                else telethon_errors.FloodWaitError
            )
            future.set_exception(error_cls(request=request, capture=self.seconds))
        else:
            future.set_result(types.messages.AffectedMessages(pts=1, pts_count=1))
        return future


def _read_request():
    return functions.messages.ReadMessageContentsRequest(id=[1])


async def test_regular_telethon_client_sleeps_a_short_flood_and_resends(
    tmp_path, monkeypatch
):
    """a flood of up to 30 s costs a read its wait, not exit 5."""
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", fake_sleep)
    tg = session._make_client(Path(tmp_path / "regular"), ACCOUNT)
    sender = FloodingSender(30)

    result = await tg._call(sender, _read_request())

    assert isinstance(result, types.messages.AffectedMessages)
    assert sender.calls == 2
    assert sleeps == [30]


async def test_regular_telethon_client_raises_a_long_flood_unslept(
    tmp_path, monkeypatch
):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", fake_sleep)
    tg = session._make_client(Path(tmp_path / "regular"), ACCOUNT)
    sender = FloodingSender(31)

    with pytest.raises(telethon_errors.FloodWaitError) as raised:
        await tg._call(sender, _read_request())

    assert raised.value.seconds == 31
    assert sender.calls == 1
    assert sleeps == []


def test_real_telethon_creates_the_session_file_during_construction(tmp_path):
    """Boundary test: the 0600 session tighten runs right after
    `_make_client` and before any network use, so it is a no-op unless the
    real Telethon library creates the SQLite file eagerly in
    `TelegramClient.__init__`. Every other guard fakes the constructor; this
    one uses the real library so a Telethon upgrade that made session
    creation lazy fails the gate instead of silently leaving `.session`
    files at umask mode. Construction alone must not connect."""
    path = tmp_path / "eager.session"

    tg = session._make_client(path, ACCOUNT)
    try:
        assert path.is_file()
        assert tg.is_connected() is False
    finally:
        tg.session.close()


def test_lock_held_missing_session_is_false_and_creates_no_lock(tmp_path):
    session_file = tmp_path / "ghost.session"

    assert session.lock_held(session_file) is False
    assert not (tmp_path / "ghost.lock").exists()


def test_lock_held_free_lock_is_false(tmp_path):
    session_file = tmp_path / "t.session"
    session_file.write_bytes(b"x")

    assert session.lock_held(session_file) is False


def test_lock_held_taken_lock_is_true(tmp_path):
    session_file = tmp_path / "t.session"
    session_file.write_bytes(b"x")
    holder = (tmp_path / "t.lock").open("w")
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert session.lock_held(session_file) is True
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()


def test_session_path_rejects_stem_escaping_sessions_dir(state):
    """T07 defense-in-depth: even an Account built without going through
    ``load_config`` (e.g. a future caller, or a test double) must not be
    able to make ``session_path`` resolve outside ``sessions/``."""
    escaping = Account(alias="t", api_id=1, api_hash="h", session="../escaped")
    with pytest.raises(ConfigError, match="outside"):
        session.session_path(escaping)


def test_lock_held_unprobeable_lock_is_none(tmp_path):
    """An unopenable lock path is unknown, not free: doctor must flag it,
    accounts show must not invent a held lock."""
    session_file = tmp_path / "t.session"
    session_file.write_bytes(b"x")
    (tmp_path / "t.lock").mkdir()

    assert session.lock_held(session_file) is None


async def test_opening_a_client_writes_nothing_to_stderr(state, monkeypatch, capsys):
    fake = FakeTelethonClient()
    monkeypatch.setattr(
        session, "_make_client", lambda path, account, *, mutation_safe=False: fake
    )
    async with session.client(ACCOUNT):
        pass

    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("premium", [False, True], ids=["flood", "premium"])
async def test_mutation_safe_client_sleeps_and_retries_short_floods(
    state, monkeypatch, premium
):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", fake_sleep)
    tg = session._make_client(state / "mut.session", ACCOUNT, mutation_safe=True)
    sender = FloodingSender(3, premium=premium, failures=2)

    result = await tg._call(sender, _read_request())

    assert isinstance(result, types.messages.AffectedMessages)
    assert sender.calls == 3
    assert sleeps == [3, 3]


async def test_mutation_safe_client_raises_long_flood_and_caps_retries(
    state, monkeypatch
):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", fake_sleep)
    tg = session._make_client(state / "mut-cap.session", ACCOUNT, mutation_safe=True)
    sender = FloodingSender(2, failures=5)

    with pytest.raises(telethon_errors.FloodWaitError):
        await tg._call(sender, _read_request())

    assert sender.calls == pace.FLOOD_MAX_RETRIES + 1
    assert sleeps == [2] * pace.FLOOD_MAX_RETRIES


async def test_mutation_safe_client_respects_threshold_and_max_runtime(
    state, monkeypatch
):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", fake_sleep)
    tg = session._make_client(state / "mut-limit.session", ACCOUNT, mutation_safe=True)
    long_sender = FloodingSender(31)
    with pytest.raises(telethon_errors.FloodWaitError):
        await tg._call(long_sender, _read_request())
    assert long_sender.calls == 1
    assert sleeps == []

    capped_tg = session._make_client(
        state / "mut-runtime.session", ACCOUNT, mutation_safe=True
    )
    pace.reset(4)
    try:
        capped_sender = FloodingSender(5)
        with pytest.raises(telethon_errors.FloodWaitError):
            await capped_tg._call(capped_sender, _read_request())
        assert capped_sender.calls == 1
        assert sleeps == []
    finally:
        pace.reset()


async def test_long_flood_records_per_method_cooldown_across_clients(
    state, monkeypatch
):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("telethon.client.users.asyncio.sleep", fake_sleep)
    session_path = state / "sessions" / "t.session"
    session_path.parent.mkdir(parents=True, exist_ok=True)

    first = session._make_client(session_path, ACCOUNT)
    with pytest.raises(telethon_errors.FloodWaitError):
        await first._call(FloodingSender(120), _read_request())

    second = session._make_client(session_path, ACCOUNT)
    blocked_sender = FloodingSender(0, failures=0)
    with pytest.raises(RateLimitError) as caught:
        await second._call(blocked_sender, _read_request())
    assert caught.value.details["retry_after"] > 0
    assert blocked_sender.calls == 0

    other_sender = FloodingSender(0, failures=0)
    other_request = functions.messages.GetHistoryRequest(
        peer=types.InputPeerEmpty(),
        offset_id=0,
        offset_date=None,
        add_offset=0,
        limit=1,
        max_id=0,
        min_id=0,
        hash=0,
    )
    result = await second._call(other_sender, other_request)
    assert isinstance(result, types.messages.AffectedMessages)
    assert other_sender.calls == 1
    assert sleeps == []
