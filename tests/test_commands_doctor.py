"""Offline-first doctor checks."""

import json
from contextlib import asynccontextmanager

import pytest

from tgcli import state_paths
from tgcli.cli import main

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))


def _touch_session(name: str) -> None:

    path = state_paths.state_dir() / "sessions" / f"{name}.session"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"session")
    path.chmod(0o600)


def test_doctor_offline_does_not_open_client(config_env, monkeypatch, capsys):
    from tgcli import session

    _touch_session("main")

    @asynccontextmanager
    async def boom(account):
        raise AssertionError("offline doctor must not open session.client")
        yield

    monkeypatch.setattr(session, "client", boom)

    assert main(["doctor", "--account", "main", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    report = data["accounts"][0]
    assert report["checks"]["authorized"] is None
    assert report["checks"]["session_file"] is True
    assert report["checks"]["state_writable"] is True
    assert "state_size" in report["checks"]
    assert "audit_perms_ok" in report["checks"]
    assert report["checks"]["session_perms_ok"] is True
    assert report["ok"] is True
    assert data["ok"] is True


@pytest.mark.parametrize(
    ("cryptg", "libssl", "expected"),
    [(object(), None, "cryptg"), (None, len, "libssl"), (None, None, "pyaes")],
)
def test_doctor_reports_the_aes_backend(
    config_env, capsys, monkeypatch, cryptg, libssl, expected
):
    """Telethon picks cryptg, then OpenSSL, then pure-Python pyaes (~150x slower
    than cryptg); the report says which one transfers will use."""
    from telethon.crypto import aes

    monkeypatch.setattr(aes, "cryptg", cryptg)
    monkeypatch.setattr(aes.libssl, "decrypt_ige", libssl)
    _touch_session("main")

    assert main(["doctor", "--account", "main", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["runtime"]["aes"] == expected


def test_doctor_flags_loose_session_file_modes(config_env, capsys):
    """A 0644 .session file is full account access for every local reader."""

    _touch_session("main")
    (state_paths.state_dir() / "sessions" / "main.session").chmod(0o644)

    assert main(["doctor", "--account", "main", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["accounts"][0]
    assert report["checks"]["session_perms_ok"] is False
    assert report["ok"] is False
