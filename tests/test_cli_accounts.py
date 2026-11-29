import json

import pytest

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
    return path


def test_accounts_list_never_leaks_api_hash(config_env, capsys):
    main(["--json", "accounts", "list"])
    assert "abcdef" not in capsys.readouterr().out


def test_accounts_list_verbose_keeps_data_on_stdout_and_writes_debug_to_stderr(
    config_env, capsys
):
    code = main(["accounts", "list", "--readonly", "-v"])

    assert code == 0
    captured = capsys.readouterr()
    assert (
        "DEBUG tgcli.cli: completed command=accounts exit_code=0 duration_ms="
        in captured.err
    )
    assert json.loads(captured.out)["accounts"][0]["alias"] == "main"
    assert captured.out.startswith("{\n  ")
