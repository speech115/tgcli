"""Native C shim fast-path against a live `tg-serve --keep` Unix socket."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import ns
from tests.fakes.connecting import ConnectingClient, install
from tgcli import keep, serve

ROOT = Path(__file__).resolve().parent.parent
SHIM_SRC = ROOT / "shim" / "tg_fast.c"

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"

[accounts.other]
api_id = 12345
api_hash = "abcdef0123456789"
"""


@pytest.fixture(scope="module")
def shim_bin():
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("C compiler not available")
    out_dir = Path(tempfile.mkdtemp(prefix="tgshim"))
    binary = out_dir / "tg-fast"
    subprocess.run(
        [
            cc,
            "-O2",
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(SHIM_SRC),
            "-o",
            str(binary),
            "-lm",
        ],
        check=True,
    )
    yield binary
    shutil.rmtree(out_dir, ignore_errors=True)


@pytest.fixture
def env(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="tgs"))
    (root / "config.toml").write_text(CONFIG)
    monkeypatch.setenv("TGCLI_CONFIG", str(root / "config.toml"))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(root / "state"))
    monkeypatch.delenv("TGCLI_KEEP", raising=False)
    monkeypatch.delenv("TGCLI_ACCOUNT", raising=False)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _dialog(name: str, id_: int):
    return ns(
        id=id_,
        name=name,
        is_channel=False,
        is_group=False,
        entity=ns(username=None),
        unread_count=0,
        date=dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.UTC),
    )


class _Keeper:
    def __init__(self, alias: str = "main", role: str | None = None):
        self.alias = alias
        self.role = role
        self.thread = threading.Thread(
            target=lambda: serve.keep(alias, role, 30.0), daemon=True
        )

    def start(self):
        self.thread.start()
        name = keep.key(self.alias, self.role)
        deadline = time.monotonic() + 5.0
        while (
            not (keep.socket_path(name).exists() and keep.shim_meta_path().exists())
            and self.thread.is_alive()
        ):
            assert time.monotonic() < deadline, "keeper did not publish socket/meta"
            time.sleep(0.01)
        assert self.thread.is_alive(), "keeper thread exited during startup"
        return self

    def stop(self):
        if self.thread.is_alive():
            keep.ask(keep.key(self.alias, self.role), {"release": True})
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


def _make_fallback_stub(root: Path) -> Path:
    stub = root / "tg-py-stub"
    stub.write_text('#!/bin/sh\necho "FALLBACK:$*"\nexit 42\n')
    stub.chmod(0o755)
    return stub


def test_native_shim_answers_kept_dialogs_with_unicode_and_low_latency(
    shim_bin: Path, env: Path, monkeypatch
):
    client = ConnectingClient(
        dialogs=[
            _dialog('Привет "мир" \n🚀🎉', 101),
            _dialog("Alice \\ Bob", 102),
        ]
    )
    install(monkeypatch, client)
    stub = _make_fallback_stub(env)
    keeper = _Keeper("main").start()
    try:
        proc_env = {
            **os.environ,
            "TGCLI_CONFIG": str(env / "config.toml"),
            "TGCLI_STATE_DIR": str(env / "state"),
            "TGCLI_PY_BIN": str(stub),
        }
        proc_env.pop("TGCLI_ACCOUNT", None)
        proc_env.pop("TGCLI_KEEP", None)

        warmup = subprocess.run(
            [str(shim_bin), "--json", "dialogs", "--limit", "5"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert warmup.returncode == 0, warmup.stderr
        data = json.loads(warmup.stdout)
        names = [d["name"] for d in data["dialogs"]]
        assert names == ['Привет "мир" \n🚀🎉', "Alice \\ Bob"]

        t0 = time.perf_counter()
        timed = subprocess.run(
            [str(shim_bin), "--json", "dialogs", "--limit", "5"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert timed.returncode == 0
        assert timed.stdout == warmup.stdout
        assert elapsed_ms < 100.0
    finally:
        keeper.stop()


def test_native_shim_routes_account_and_role_and_falls_back_cleanly(
    shim_bin: Path, env: Path, monkeypatch
):
    sessions_dir = env / "state" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "other@job.session").touch()
    client = ConnectingClient(dialogs=[_dialog("OtherRole", 202)])
    install(monkeypatch, client)
    stub = _make_fallback_stub(env)
    keeper = _Keeper("other", role="job").start()
    try:
        proc_env = {
            **os.environ,
            "TGCLI_CONFIG": str(env / "config.toml"),
            "TGCLI_STATE_DIR": str(env / "state"),
            "TGCLI_PY_BIN": str(stub),
        }
        proc_env.pop("TGCLI_ACCOUNT", None)
        proc_env.pop("TGCLI_KEEP", None)

        hit = subprocess.run(
            [
                str(shim_bin),
                "--account",
                "other",
                "--session-role=job",
                "--json",
                "dialogs",
            ],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert hit.returncode == 0
        assert json.loads(hit.stdout)["dialogs"][0]["name"] == "OtherRole"

        non_kept = subprocess.run(
            [str(shim_bin), "--json", "accounts", "list"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert non_kept.returncode == 42
        assert non_kept.stdout.strip() == "FALLBACK:--json accounts list"

        help_req = subprocess.run(
            [str(shim_bin), "dialogs", "--help"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert help_req.returncode == 42
        assert help_req.stdout.strip() == "FALLBACK:dialogs --help"

        keep_off = subprocess.run(
            [str(shim_bin), "--account", "other", "--session-role", "job", "dialogs"],
            capture_output=True,
            text=True,
            env={**proc_env, "TGCLI_KEEP": "0"},
            check=False,
        )
        assert keep_off.returncode == 42

        missing_sock = subprocess.run(
            [str(shim_bin), "--account", "main", "--json", "dialogs"],
            capture_output=True,
            text=True,
            env=proc_env,
            check=False,
        )
        assert missing_sock.returncode == 42
    finally:
        keeper.stop()
