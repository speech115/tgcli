"""Offline archive reads do not scan the whole store; damage is still refused."""

from __future__ import annotations

import json
import sqlite3

import pytest

from tests.conftest import make_session_fake
from tests.fakes.archive import (
    archive_client,
    block_telegram_session,
    seed_search_corpus,
)
from tgcli.archive import schema
from tgcli.cli import main
from tgcli.commands import archive as archive_cmd

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""

READS = [
    ["--json", "archive", "search", "елка"],
    ["--json", "archive", "read", "7"],
    ["--json", "archive", "status"],
    ["--json", "archive", "list"],
]


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    state = tmp_path / "state"
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    (state / "sessions").mkdir(parents=True, exist_ok=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    return state


@pytest.fixture
def full_scans(monkeypatch):
    seen = []
    original = schema.integrity_report

    def counted(conn):
        seen.append(True)
        return original(conn)

    monkeypatch.setattr(schema, "integrity_report", counted)
    return seen


@pytest.mark.parametrize("argv", READS)
def test_an_offline_read_does_not_scan_the_whole_store(
    config_env, monkeypatch, capsys, full_scans, argv
):
    seed_search_corpus(monkeypatch)
    block_telegram_session(monkeypatch)
    full_scans.clear()

    assert main(argv) == 0

    assert full_scans == []


def test_a_writer_still_checks_the_whole_store(
    config_env, monkeypatch, capsys, full_scans
):
    seed_search_corpus(monkeypatch)
    full_scans.clear()
    make_session_fake(monkeypatch, archive_client())

    main(["--json", "archive", "add", "@news"])

    assert full_scans, "a writer opened the store without the integrity check"


def _damage(path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    data = bytearray(path.read_bytes())
    page = 4096
    for offset in range(page, len(data), page):
        data[offset : offset + 64] = b"\xff" * 64
    path.write_bytes(bytes(data))


@pytest.mark.parametrize("argv", READS[:3])
def test_a_damaged_store_is_refused_by_a_read(config_env, monkeypatch, capsys, argv):
    seed_search_corpus(monkeypatch)
    block_telegram_session(monkeypatch)
    _damage(archive_cmd.db_path("main"))
    capsys.readouterr()

    assert main(argv) == 2

    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "BLOCKED"
    assert "corrupted" in error["message"]
