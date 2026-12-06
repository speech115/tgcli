"""CLI-seam tests for the offline multi-account `tg status` overview."""

from __future__ import annotations

import json
import time

from tests.fakes.archive import seed_search_corpus
from tgcli import cooldown
from tgcli.cli import main

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"

[accounts.spare]
api_id = 12345
api_hash = "abcdef0123456789"
session = "spare"
"""


def _setup_env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG)
    state = tmp_path / "state"
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    return state


def test_status_reports_all_accounts_cooldowns_and_archive(
    tmp_path, monkeypatch, capsys
):
    _setup_env(tmp_path, monkeypatch)
    seed_search_corpus(monkeypatch)
    capsys.readouterr()
    monkeypatch.setenv("TGCLI_READONLY", "1")
    cooldown.record(cooldown.cooldown_path("main"), 1234, 120, now=time.time())

    assert main(["--json", "status"]) == 0
    payload = json.loads(capsys.readouterr().out)

    by_alias = {row["alias"]: row for row in payload["accounts"]}
    assert set(by_alias) == {"main", "spare"}
    assert by_alias["main"]["default"] is True
    assert by_alias["main"]["session_exists"] is True
    assert by_alias["main"]["cooldowns"]["1234"] > 0
    assert by_alias["main"]["archive"]["messages"] >= 1
    assert by_alias["spare"]["default"] is False
    assert by_alias["spare"]["session_exists"] is False
    assert by_alias["spare"]["archive"] is None
    assert payload["clones"]["total"] == 0


def test_status_filters_single_account(tmp_path, monkeypatch, capsys):
    _setup_env(tmp_path, monkeypatch)

    assert main(["--account", "spare", "--json", "status"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [row["alias"] for row in payload["accounts"]] == ["spare"]
