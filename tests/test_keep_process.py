"""Real `tg` processes and the real keeper process they start, fake Telegram."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tgcli import keep, session
from tgcli.config import Account

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "tests" / "fakes" / "keep_site"
MAIN = Account("main", 12345, "abcdef0123456789", "main")
CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = Path(os.path.realpath("/tmp")) / f"tgkp{os.getpid()}{tmp_path.name[-6:]}"
    root.mkdir()
    (root / "config.toml").write_text(CONFIG)
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("TGCLI_")},
        "TGCLI_CONFIG": str(root / "config.toml"),
        "TGCLI_STATE_DIR": str(root / "state"),
        "TGCLI_READONLY": "1",
        "TGCLI_KEEP": "30",
        "TGCLI_TEST_FAKE": str(root / "connects"),
        "PYTHONPATH": os.pathsep.join([str(SITE), str(ROOT)]),
    }
    for name in ("TGCLI_CONFIG", "TGCLI_STATE_DIR"):
        monkeypatch.setenv(name, env[name])
    yield root, env
    keep.release(session.session_path(MAIN))
    deadline = time.monotonic() + 10
    while keep.alive("main") and time.monotonic() < deadline:
        time.sleep(0.05)
    subprocess.run(["rm", "-rf", str(root)], check=False)


def tg(env, *argv, **kwargs):
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from tgcli.keep import entrypoint; entrypoint()",
            *argv,
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **kwargs,
    )


def run(env, *argv):
    proc = tg(env, *argv)
    out, err = proc.communicate(timeout=60)
    return proc.returncode, out, err


def journal(root):
    path = root / "state" / "invocations.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def connects(root):
    return (root / "connects").read_text().splitlines()


def test_reads_in_a_row_share_one_keeper_process(world):
    root, env = world

    first = run(env, "--json", "dialogs")
    second = run(env, "--json", "dialogs", "--limit", "1")

    assert first[0] == 0 and second[0] == 0
    assert json.loads(second[1])["dialogs"][0]["name"] == "Alice"
    pids = connects(root)
    assert len(pids) == 1, "one connection for both"
    assert int(pids[0]) != os.getpid()
    assert keep.alive("main"), "a keeper process holds the session"
    assert [row["command"] for row in journal(root)] == ["dialogs", "dialogs"]


def test_the_timeout_covers_the_wait_for_a_busy_keeper(world):
    root, env = world
    assert run(env, "--json", "dialogs")[0] == 0
    (root / "connects.delay").write_text("4")
    busy = tg(env, "--json", "dialogs")
    time.sleep(0.4)

    started = time.monotonic()
    code, out, _ = run(env, "--json", "--timeout", "1", "dialogs")
    took = time.monotonic() - started

    assert code == 1
    assert json.loads(out)["error"]["code"] == "TIMEOUT"
    assert took < 3.2, "it did not wait for the keeper to come free"
    assert busy.wait(timeout=30) == 0
    run(env, "--json", "accounts", "list")
    rows = [(row["command"], row.get("error")) for row in journal(root)]
    assert rows == [
        ("dialogs", None),
        ("dialogs", "TIMEOUT"),
        ("dialogs", None),
        ("accounts list", None),
    ], "the keeper skipped the request its caller gave up on"


def test_an_interrupted_caller_stops_its_request_in_the_keeper(world):
    root, env = world
    assert run(env, "--json", "dialogs")[0] == 0
    (root / "connects.delay").write_text("30")

    proc = tg(env, "--json", "dialogs")
    time.sleep(0.4)
    proc.send_signal(signal.SIGINT)
    proc.communicate(timeout=10)

    assert proc.returncode == 130
    deadline = time.monotonic() + 10
    while journal(root)[-1].get("error") != "INTERRUPTED":
        assert time.monotonic() < deadline, journal(root)
        time.sleep(0.05)
    assert [row["command"] for row in journal(root)] == ["dialogs", "dialogs"]


def test_a_terminated_listener_leaves_no_socket(world):
    root, env = world
    proc = subprocess.Popen(
        [sys.executable, "-m", "tgcli.serve", "--account", "main", "--listen"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 20
    while not keep.socket_path("main").exists():
        assert proc.poll() is None, proc.communicate()
        assert time.monotonic() < deadline, "the listener never listened"
        time.sleep(0.05)
    time.sleep(0.3)

    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=10)

    assert proc.returncode == 0
    assert not keep.socket_path("main").exists()
    assert not keep.alive("main")
