from __future__ import annotations

import fcntl
import time

import pytest

from tgcli import pace, session, state_paths
from tgcli.config import Account
from tgcli.errors import ConfigError

ACCOUNT = Account(alias="t", api_id=1, api_hash="h", session="t")


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    state_paths.ensure_state_dir("sessions")
    return tmp_path


def _hold(path):
    holder = path.with_suffix(".lock").open("w")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return holder


def test_a_busy_session_is_waited_for_then_reported(state, capsys):
    path = session.session_path(ACCOUNT)
    holder = _hold(path)
    started = time.monotonic()
    try:
        with pytest.raises(ConfigError, match=r"session 't' is busy.*after 0.3s"):
            with session.session_file_lock(path, wait=0.3):
                pass
    finally:
        holder.close()
    assert time.monotonic() - started >= 0.3
    assert capsys.readouterr().err.count("waiting up to 0.3s") == 1


def test_the_wait_never_outlasts_max_runtime(state):
    path = session.session_path(ACCOUNT)
    holder = _hold(path)
    pace.reset(0.05)
    started = time.monotonic()
    try:
        with pytest.raises(ConfigError, match="busy"):
            with session.session_file_lock(path, wait=5):
                pass
    finally:
        holder.close()
        pace.reset()
    assert time.monotonic() - started < 1
