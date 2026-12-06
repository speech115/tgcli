"""Commands that never talk to Telegram start without importing Telethon.

Importing Telethon is most of a `tg` process start (about 0.15 s on the
owner's Mac), and `archive read` and `archive search` are among the commands
agents run most. The command runs in a fresh interpreter where any import of
Telethon fails, through the same entry point as the installed `tg`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import pytest

from tests.fakes.archive import seed_search_corpus

SAMPLE = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
session = "main"
"""

WITHOUT_TELETHON = textwrap.dedent(
    """
    import sys
    import traceback

    class Refuse:
        def find_spec(self, name, path, target=None):
            if name == "telethon" or name.startswith("telethon."):
                chain = [
                    f"{frame.filename.rsplit('/src/', 1)[-1]}:{frame.lineno}"
                    for frame in traceback.extract_stack()
                    if "/tgcli/" in frame.filename
                ]
                raise ImportError(f"{name} imported via {' <- '.join(chain[::-1])}")

    sys.meta_path.insert(0, Refuse())
    from tgcli.keep import entrypoint

    sys.argv = ["tg", *sys.argv[1:]]
    entrypoint()
    """
)

LOCAL = [
    ["--json", "accounts", "list"],
    ["--json", "accounts", "show", "main"],
    ["--json", "clone", "status"],
    ["--json", "status"],
    ["--json", "archive", "read", "news"],
    ["--json", "archive", "search", "елка"],
    ["--json", "archive", "status"],
    ["--json", "archive", "list"],
    ["--version"],
]


@pytest.fixture
def archive(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(SAMPLE)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    state = tmp_path / "state"
    monkeypatch.setenv("TGCLI_STATE_DIR", str(state))
    (state / "sessions").mkdir(parents=True, exist_ok=True)
    (state / "sessions" / "main.session").write_bytes(b"x")
    seed_search_corpus(monkeypatch)
    return {**os.environ, "TGCLI_READONLY": "1", "TGCLI_KEEP": "0"}


@pytest.mark.parametrize("argv", LOCAL, ids=" ".join)
def test_a_local_command_never_imports_telethon(archive, argv):
    done = subprocess.run(
        [sys.executable, "-c", WITHOUT_TELETHON, *argv],
        env=archive,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr
    if "--json" in argv:
        assert "error" not in json.loads(done.stdout)
