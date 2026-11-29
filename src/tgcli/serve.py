"""`tg-serve`: run `tg` commands one after another over one held session.

A parent process (an adapter such as an MCP server) starts it for one account
and session role and talks JSON lines over stdin/stdout:

    -> {"ready": true, "account": "main", "role": "mcp"}       once, after connecting
    <- {"argv": ["read", "--limit", "5", "--", "@chan"], "stdin": ""}
    -> {"exit_code": 0, "stdout": "...", "stderr": "..."}

Each request is a full `tg` invocation through `cli.main` (parsing, preflight,
readonly gates, preview -> commit, audit, the invocation journal), with
`--account`/`--session-role` fixed by the server and `--json` added. What
differs from a `tg` process: the session stays connected and locked between
requests, the coroutines run on one loop, and the parser is built once. The
server opens no socket and exits when stdin closes.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import io
import json
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Iterator
from typing import IO

from tgcli import cli, keep as keep_mod, loop, output, session
from tgcli.config import Account, load_config, resolve_account
from tgcli.errors import ConfigError, TgcliError
from tgcli.parser import build_parser, command_key
from tgcli.state_paths import ensure_state_dir

RESERVED_FLAGS = frozenset({"--account", "--session-role"})


def request_argv(request: object) -> list[str]:
    """The request's command argv, or ConfigError when it is malformed."""
    if not isinstance(request, dict):
        raise ConfigError("a request is a JSON object with an argv list")
    argv = request.get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(a, str) for a in argv)
    ):
        raise ConfigError("argv must be a non-empty list of strings")
    options = argv[: argv.index("--")] if "--" in argv else argv
    if any(a.split("=", 1)[0] in RESERVED_FLAGS for a in options):
        raise ConfigError("--account and --session-role are fixed by tg-serve")
    stdin = request.get("stdin", "")
    if not isinstance(stdin, str):
        raise ConfigError("stdin must be a string")
    return argv


def handle(line: str, prefix: list[str], parser: argparse.ArgumentParser) -> dict:
    """Run one request line as a `tg` invocation and capture what it printed."""
    try:
        request = json.loads(line)
        argv = request_argv(request)
    except (json.JSONDecodeError, TgcliError) as exc:
        message = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
        error = {"error": {"code": "USAGE", "message": f"bad request: {message}"}}
        return {"exit_code": 1, "stdout": json.dumps(error) + "\n", "stderr": ""}
    return invoke([*prefix, "--json", *argv], parser, request.get("stdin", ""))


def invoke(argv: list[str], parser: argparse.ArgumentParser, stdin: str = "") -> dict:
    """Run one `tg` invocation in this process and capture what it printed."""
    out, err = io.StringIO(), io.StringIO()
    with (
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
        _stdin(io.StringIO(stdin)),
    ):
        code = cli.main(argv, parser=parser)
    return {"exit_code": code, "stdout": out.getvalue(), "stderr": err.getvalue()}


@contextlib.contextmanager
def _stdin(stream: IO[str]):
    previous, sys.stdin = sys.stdin, stream
    try:
        yield
    finally:
        sys.stdin = previous


@contextlib.contextmanager
def _holding(account: Account, role: str | None) -> Iterator[None]:
    """Keep the session connected on a loop of its own for the block."""
    event_loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=event_loop.run_forever, name="tg-serve", daemon=True
    )
    thread.start()
    held = session.hold(account, role=role)
    with loop.running_on(event_loop):
        loop.run(held.__aenter__())
        try:
            yield
        finally:
            loop.run(held.__aexit__(None, None, None))
    event_loop.call_soon_threadsafe(event_loop.stop)
    thread.join(timeout=5)


def serve(
    alias: str | None, role: str | None, requests: IO[str], replies: IO[str]
) -> int:
    account = resolve_account(load_config(), alias)
    prefix = ["--account", account.alias, *(["--session-role", role] if role else [])]
    parser = build_parser()
    with _holding(account, role):
        _reply(replies, {"ready": True, "account": account.alias, "role": role})
        for line in requests:
            if line.strip():
                _reply(replies, handle(line, prefix, parser))
    return 0


KEEP_BUSY = 75
SLEEP_SKEW_SECONDS = 5.0
REQUEST_WAIT_SECONDS = 5.0
RELEASE_POLL_SECONDS = 1.0
_DECLINED = {"declined": True}


def keep(alias: str | None, role: str | None, idle: float) -> int:
    """Hold one session and answer kept commands until idle or asked to go."""
    account = resolve_account(load_config(), alias)
    name = keep_mod.key(account.session, role)
    ensure_state_dir("keep")
    with keep_mod.lock_path(name).open("w") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return KEEP_BUSY
        lock = session.session_path(account, role).with_suffix(".lock")
        if session.lock_file_held(lock) is True:
            return KEEP_BUSY
        parser = build_parser()
        path = keep_mod.socket_path(name)
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
        with _holding(account, role):
            path.unlink(missing_ok=True)
            keep_mod.release_path(name).unlink(missing_ok=True)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(path))
                os.chmod(path, 0o600)
                listener.listen(16)
                _keep_loop(listener, parser, name, idle)
            finally:
                listener.close()
                path.unlink(missing_ok=True)
                keep_mod.release_path(name).unlink(missing_ok=True)
    return 0


def _keep_loop(
    listener: socket.socket, parser: argparse.ArgumentParser, name: str, idle: float
) -> None:
    mark = keep_mod.fingerprint()
    wall, mono = time.time(), time.monotonic()
    while True:
        left = idle - (time.monotonic() - mono)
        if left <= 0 or keep_mod.release_path(name).exists():
            return
        listener.settimeout(min(left, RELEASE_POLL_SECONDS))
        try:
            conn, _ = listener.accept()
        except TimeoutError:
            continue
        with conn:
            slept = (time.time() - wall) - (time.monotonic() - mono)
            request = _read_request(conn)
            if _hung_up(conn):
                reply, stop = None, False
            elif slept > SLEEP_SKEW_SECONDS:
                reply, stop = _DECLINED, True
            else:
                try:
                    with _cancel_on_hangup(conn):
                        reply, stop = answer(request, parser, name, mark)
                except KeyboardInterrupt:
                    return
            if reply is not None:
                with contextlib.suppress(OSError):
                    conn.sendall(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        if stop:
            return
        wall, mono = time.time(), time.monotonic()


def _hung_up(conn: socket.socket) -> bool:
    """True when the caller closed its end: it gave up on this request."""
    conn.setblocking(False)
    try:
        return conn.recv(1, socket.MSG_PEEK) == b""
    except BlockingIOError:
        return False
    except OSError:
        return True
    finally:
        conn.setblocking(True)


@contextlib.contextmanager
def _cancel_on_hangup(conn: socket.socket) -> Iterator[None]:
    """Interrupt the running request when its caller goes away.

    The caller sends nothing after its request, so a read that returns is
    the caller closing: it was interrupted, killed, or ran out of its
    `--timeout`. The request then stops as a Ctrl-C would, and its journal
    row says INTERRUPTED. Off the main thread there is no signal to raise.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    done = threading.Event()
    guard = threading.Lock()

    def watch() -> None:
        try:
            conn.recv(1)
        except OSError:
            pass
        with guard:
            if not done.is_set():
                os.kill(os.getpid(), signal.SIGINT)

    conn.settimeout(None)
    watcher = threading.Thread(target=watch, name="tg-keep-watch", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        with guard:
            done.set()
        with contextlib.suppress(OSError):
            conn.shutdown(socket.SHUT_RD)
        watcher.join(timeout=1)


def _read_request(conn: socket.socket) -> object:
    conn.settimeout(REQUEST_WAIT_SECONDS)
    try:
        with conn.makefile("r", encoding="utf-8") as reader:
            return json.loads(reader.readline())
    except (OSError, ValueError):
        return None


def answer(
    request: object, parser: argparse.ArgumentParser, name: str, mark: str
) -> tuple[dict, bool]:
    """The reply to one keeper request, and whether the keeper must exit.

    A request is declined, for the caller to run itself, unless it is a
    `keep.KEPT` command for the held session from the same installed code and
    the same config and state directory.
    """
    if not isinstance(request, dict):
        return _DECLINED, False
    if request.get("release") or request.get("fingerprint") != mark:
        return _DECLINED, True
    argv, env = request.get("argv"), request.get("env")
    if not (
        isinstance(argv, list)
        and all(isinstance(a, str) for a in argv)
        and isinstance(env, dict)
        and all(
            isinstance(k, str) and k.startswith("TGCLI_") and isinstance(v, str)
            for k, v in env.items()
        )
    ):
        return _DECLINED, False
    if any(env.get(n) != os.environ.get(n) for n in keep_mod.SHARED_ENV):
        return _DECLINED, False
    with _environment(env):
        if not _is_kept(parser, argv, name):
            return _DECLINED, False
        return invoke(argv, parser), False


def _is_kept(parser: argparse.ArgumentParser, argv: list[str], name: str) -> bool:
    try:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            args = parser.parse_args(argv)
        if command_key(args) not in keep_mod.KEPT:
            return False
        account = resolve_account(load_config(), getattr(args, "account", None))
    except (SystemExit, TgcliError):
        return False
    return keep_mod.key(account.session, getattr(args, "session_role", None)) == name


@contextlib.contextmanager
def _environment(env: dict[str, str]) -> Iterator[None]:
    """Run the block under the caller's `TGCLI_*` variables, not the keeper's."""
    saved = keep_mod.tgcli_env()
    _set_tgcli_env(env)
    try:
        yield
    finally:
        _set_tgcli_env(saved)


def _set_tgcli_env(env: dict[str, str]) -> None:
    for variable in keep_mod.tgcli_env():
        del os.environ[variable]
    os.environ.update(env)


def _reply(replies: IO[str], payload: dict) -> None:
    replies.write(json.dumps(payload, ensure_ascii=False) + "\n")
    replies.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tg-serve", description="Run tg commands over one held session."
    )
    parser.add_argument("--account", help="account alias from config")
    parser.add_argument(
        "--session-role",
        dest="session_role",
        metavar="NAME",
        help="session role to hold",
    )
    parser.add_argument("--keep", type=float, metavar="SECONDS", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    replies = sys.stdout
    sys.stdout = sys.stderr
    try:
        if args.keep is not None:
            return keep(args.account, args.session_role, args.keep)
        return serve(args.account, args.session_role, sys.stdin, replies)
    except TgcliError as err:
        sys.stdout = replies
        output.emit_error(err, as_json=True)
        return err.exit_code
    finally:
        sys.stdout = replies


def entrypoint() -> None:
    sys.exit(main())


if __name__ == "__main__":
    entrypoint()
