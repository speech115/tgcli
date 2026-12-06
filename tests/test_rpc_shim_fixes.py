"""Regression tests for RPC dedup, ChannelPrivateError, login, and shim timeout."""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest
from telethon import errors as telethon_errors

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli import cli
from tgcli.commands import login as login_cmd
from tgcli.errors import ConfigError


def test_info_full_resolves_entity_only_once(config_env, monkeypatch, capsys):
    chan = ns(
        id=42,
        title="Chan",
        username="chan",
        broadcast=True,
        megagroup=False,
        creator=True,
        admin_rights=None,
    )
    resolve_calls: list[object] = []

    class CountingClient(FakeClient):
        async def get_entity(self, chat):
            resolve_calls.append(chat)
            return chan

        async def __call__(self, request):
            return ns(
                full_chat=ns(slowmode_seconds=0, participants_count=10, about="desc")
            )

    make_session_fake(monkeypatch, CountingClient(entities={"@chan": chan}))
    assert cli.main(["info", "@chan", "--full", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["id"] == 42
    assert len(resolve_calls) == 1, (
        f"expected 1 entity resolve, got {len(resolve_calls)}"
    )


def test_message_context_fetches_in_single_batched_rpc(config_env, monkeypatch, capsys):
    chan = ns(id=42, title="Chan", username="chan")
    msgs = {
        i: ns(
            id=i,
            date=None,
            sender_id=1,
            sender=None,
            text=f"m{i}",
            media=None,
            reply_to_msg_id=None,
            chat=chan,
        )
        for i in (1, 2, 3)
    }
    get_messages_calls: list[object] = []

    class CountingClient(FakeClient):
        async def get_messages(self, entity, ids=None, **kwargs):
            get_messages_calls.append(ids)
            if isinstance(ids, list):
                return [msgs.get(i) for i in ids]
            return msgs.get(ids)

    make_session_fake(monkeypatch, CountingClient(entities={"@chan": chan}))
    assert cli.main(["message", "@chan", "2", "--context", "1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["message"]["id"] == 2
    assert [m["id"] for m in data["context"]] == [1, 3]
    assert len(get_messages_calls) == 1, (
        f"expected 1 batched get_messages RPC, got {get_messages_calls}"
    )


def test_channel_private_error_maps_to_not_found_across_read_info_resolve_manifest(
    config_env, monkeypatch, capsys
):
    class PrivateClient(FakeClient):
        async def get_entity(self, chat):
            raise telethon_errors.ChannelPrivateError(request=None)

        async def get_input_entity(self, chat):
            raise telethon_errors.ChannelPrivateError(request=None)

        async def iter_messages(self, entity, **kwargs):
            raise telethon_errors.ChannelPrivateError(request=None)
            yield  # pragma: no cover

    make_session_fake(monkeypatch, PrivateClient())
    for argv in (
        ["info", "-1009999999999", "--json"],
        ["read", "-1009999999999", "--live", "--json"],
        ["resolve", "-1009999999999", "--json"],
        ["media", "manifest", "-1009999999999", "--json"],
    ):
        rc = cli.main(argv)
        out = json.loads(capsys.readouterr().out)
        assert rc == 4, f"{argv} returned exit {rc} instead of 4: {out}"
        assert out["error"]["code"] == "NOT_FOUND"


def test_login_password_stdin_strips_cr_and_rejects_empty(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("my-pass\r\n"))
    assert login_cmd._collect_password(password_stdin=True) == "my-pass"

    monkeypatch.setattr("sys.stdin", io.StringIO("\r\n"))
    with pytest.raises(ConfigError):
        login_cmd._collect_password(password_stdin=True)


def test_native_shim_returns_timeout_instead_of_double_exec_on_recv_timeout():
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("C compiler unavailable")

    tmp = Path(tempfile.mkdtemp(prefix="tgshm"))
    try:
        shim_bin = tmp / "tg-fast"
        subprocess.run(
            [
                cc,
                "-O2",
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                "shim/tg_fast.c",
                "-o",
                str(shim_bin),
                "-lm",
            ],
            check=True,
        )
        state = tmp / "st"
        keep_dir = state / "keep"
        keep_dir.mkdir(parents=True)
        sock_path = keep_dir / "main.sock"
        (keep_dir / "shim.meta").write_text(
            f"default=main\n"
            f"alias:main=main\n"
            f"python={tmp / 'fallback.sh'}\n"
            f"py_root={tmp / 'missing_root'}\n"
            f"fingerprint=fp-test\n"
        )
        fallback_ran = tmp / "fallback_ran"
        fallback = tmp / "fallback.sh"
        fallback.write_text(f"#!/bin/sh\ntouch {fallback_ran}\necho fallback\nexit 0\n")
        os.chmod(fallback, 0o755)

        accepted = threading.Event()
        release = threading.Event()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(4)

        def slow_keeper():
            try:
                conn, _ = srv.accept()
                conn.recv(4096)
                accepted.set()
                release.wait(timeout=5.0)
                conn.close()
            except OSError:
                pass

        t = threading.Thread(target=slow_keeper, daemon=True)
        t.start()
        try:
            env = {
                **os.environ,
                "TGCLI_STATE_DIR": str(state),
                "TGCLI_PY_BIN": str(fallback),
                "TGCLI_KEEP": " 300 ",
            }
            proc = subprocess.run(
                [
                    str(shim_bin),
                    "--timeout",
                    "0.2",
                    "--json",
                    "read",
                    "me",
                    "--limit",
                    "1",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=10.0,
            )
            assert accepted.is_set(), (
                "shim did not hit fast path (check TGCLI_KEEP trim)"
            )
            assert not fallback_ran.exists(), (
                "shim fell back and double-executed after timeout"
            )
            assert proc.returncode == 1
            err = json.loads(proc.stdout)["error"]
            assert err["code"] == "TIMEOUT"
        finally:
            release.set()
            srv.close()
            t.join(timeout=2.0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
