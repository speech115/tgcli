"""Invocation-lifecycle tests: the deadline and the usage envelope.

These live apart from the per-command suites because what they pin belongs to
cli.py — how long one invocation may run and what a `--json` caller reads back
when the invocation never reached a command at all.
"""

import json
import time

import pytest

from tgcli import __version__
from tgcli.cli import main
from tgcli.state_paths import state_dir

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


def read_journal():
    return [
        json.loads(line)
        for line in (state_dir() / "invocations.jsonl").read_text().splitlines()
    ]


class NeverEofStdin:
    """A stdin whose read() never reaches EOF — bounded so a test cannot hang."""

    LIMIT = 5.0

    def read(self):
        deadline = time.monotonic() + self.LIMIT
        while time.monotonic() < deadline:
            time.sleep(0.02)
        return ""


def test_blocking_sync_handler_hits_the_timeout(config_env, monkeypatch, capsys):
    from tgcli import handlers

    def stall(args, config):
        deadline = time.monotonic() + NeverEofStdin.LIMIT
        while time.monotonic() < deadline:
            time.sleep(0.02)
        return {"accounts": []}

    monkeypatch.setattr(handlers, "accounts_list", stall)

    started = time.monotonic()
    assert main(["--timeout", "0.3", "--json", "accounts", "list"]) == 1
    elapsed = time.monotonic() - started

    assert elapsed < NeverEofStdin.LIMIT
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "TIMEOUT"
    assert read_journal()[-1]["error"] == "TIMEOUT"


def test_usage_error_without_json_stays_stderr_only(config_env, capsys):
    assert main(["search"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "search requires CHAT QUERY" in captured.err


def test_option_like_text_is_not_a_silent_help_exit(config_env, capsys):
    """argparse groups short options, so a `-hi` message fires -h and exits 0."""
    assert main(["send", "@somebody", "-hi"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "show this help message" not in captured.err
    assert "usage: tg" in captured.err


def test_option_like_text_writes_nothing_to_stdout_under_json(config_env, capsys):
    assert main(["send", "@somebody", "-hi", "--json"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "show this help message" not in captured.err


def test_explicit_version_still_prints_and_exits_zero(config_env, capsys):
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == __version__
