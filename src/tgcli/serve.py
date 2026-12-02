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
import math
import os
import signal
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import IO, Any

from telethon import events, utils as telethon_utils
from telethon.tl import types

from tgcli import cli, keep as keep_mod, loop, output, safety, session
from tgcli.commands import archive as archive_commands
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
def _holding(
    account: Account, role: str | None, *, updates: bool = False
) -> Generator[Any]:
    """Keep the session connected on a loop of its own for the block."""
    event_loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=event_loop.run_forever, name="tg-serve", daemon=True
    )
    thread.start()
    held = session.hold(account, role=role, updates=updates)
    with loop.running_on(event_loop):
        tg = loop.run(held.__aenter__())
        try:
            yield tg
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


def keep(
    alias: str | None,
    role: str | None,
    idle: float,
    listener: Listener | None = None,
) -> int:
    """Hold one session and answer kept commands until idle or asked to go.

    With a ``listener`` the client also takes Telegram's pushed updates, and
    the loop runs `archive sync` when they carry messages (ADR-0134).
    """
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
        with _holding(account, role, updates=listener is not None) as tg:
            path.unlink(missing_ok=True)
            keep_mod.release_path(name).unlink(missing_ok=True)
            if listener is not None:
                listener.attach(tg, parser)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                server.bind(str(path))
                os.chmod(path, 0o600)
                server.listen(16)
                _keep_loop(server, parser, name, idle, listener)
            finally:
                server.close()
                path.unlink(missing_ok=True)
                keep_mod.release_path(name).unlink(missing_ok=True)
    return 0


def _keep_loop(
    server: socket.socket,
    parser: argparse.ArgumentParser,
    name: str,
    idle: float,
    listener: Listener | None = None,
) -> None:
    mark = keep_mod.fingerprint()
    wall, mono = time.time(), time.monotonic()
    while True:
        left = idle - (time.monotonic() - mono)
        if left <= 0 or keep_mod.release_path(name).exists():
            return
        if listener is not None:
            slept = (time.time() - wall) - (time.monotonic() - mono)
            if slept > SLEEP_SKEW_SECONDS or keep_mod.fingerprint() != mark:
                return
            wall, mono = time.time(), time.monotonic()
            listener.tick()
        server.settimeout(min(left, RELEASE_POLL_SECONDS))
        try:
            conn, _ = server.accept()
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


LISTEN_QUIET_SECONDS = 2.0
LISTEN_BURST_SECONDS = 10.0
LISTEN_GAP_SECONDS = 30.0
LISTEN_PERIOD_SECONDS = 900.0
LISTEN_RETRY_SECONDS = 5.0
LISTEN_LEND_SECONDS = keep_mod.RELEASE_GRACE_SECONDS
LISTEN_POLL_SECONDS = 0.1
LISTEN_SYNC_RUNTIME = "20"

_PRIVATE_UPDATES = (
    types.UpdateNewMessage,
    types.UpdateEditMessage,
    types.UpdateDeleteMessages,
    types.UpdateShortMessage,
    types.UpdateShortChatMessage,
)
_CHANNEL_UPDATES = (types.UpdateNewChannelMessage, types.UpdateEditChannelMessage)


def _archived_channels(alias: str) -> frozenset[int]:
    """Peer ids of the groups and channels opted into this account's archive."""
    path = archive_commands.db_path(alias)
    if not path.is_file():
        return frozenset()
    try:
        with contextlib.closing(
            sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        ) as conn:
            return frozenset(
                int(r[0]) for r in conn.execute("SELECT peer_id FROM scope")
            )
    except sqlite3.Error:
        return frozenset()


def archivable(update: object, channels: frozenset[int]) -> bool:
    """True when a pushed update may change what the archive holds."""
    if isinstance(update, _PRIVATE_UPDATES):
        return True
    if isinstance(update, _CHANNEL_UPDATES):
        peer = getattr(update.message, "peer_id", None)
        return peer is not None and telethon_utils.get_peer_id(peer) in channels
    if isinstance(update, types.UpdateDeleteChannelMessages):
        peer = types.PeerChannel(update.channel_id)
        return telethon_utils.get_peer_id(peer) in channels
    return False


class Listener:
    """Turns Telegram's pushes into `archive sync` runs inside a keeper.

    A push is only a hint: the sync itself reads the archive's own changes
    cursor, so a push that never came, or a stretch while the session was
    lent out, is caught up by the next sync. One runs when the listener
    first takes the session, after pushes go quiet, and every
    LISTEN_PERIOD_SECONDS; taking the session back from a borrower is not a
    reason on its own. The period counts wall-clock time as well, because
    the monotonic clock stops while a Mac sleeps: a listener that wakes after
    a long sleep syncs at once instead of a period of waking time later. Each
    sync stops after LISTEN_SYNC_RUNTIME seconds,
    well inside a kept read's default timeout, so kept reads are not left
    waiting; one that stopped with work left runs again after the gap.
    """

    def __init__(self, alias: str, prefix: list[str]):
        self.alias, self.prefix = alias, prefix
        self.channels: frozenset[int] = frozenset()
        self.parser: argparse.ArgumentParser | None = None
        self.first: float | None = None
        self.last: float | None = None
        self.synced: float | None = None
        self.synced_wall = 0.0
        self.guard = threading.Lock()

    def attach(self, tg: Any, parser: argparse.ArgumentParser) -> None:
        self.parser = parser
        self.channels = _archived_channels(self.alias)
        tg.add_event_handler(self.on_update, events.Raw)

    async def on_update(self, update: object) -> None:
        if archivable(update, self.channels):
            now = time.monotonic()
            with self.guard:
                self.first = self.first if self.first is not None else now
                self.last = now

    def due(self, now: float) -> bool:
        if (
            self.synced is None
            or now - self.synced >= LISTEN_PERIOD_SECONDS
            or time.time() - self.synced_wall >= LISTEN_PERIOD_SECONDS
        ):
            return True
        with self.guard:
            if self.first is None or self.last is None:
                return False
            settled = (
                now - self.last >= LISTEN_QUIET_SECONDS
                or now - self.first >= LISTEN_BURST_SECONDS
            )
        return settled and now - self.synced >= LISTEN_GAP_SECONDS

    def tick(self) -> None:
        now = time.monotonic()
        if self.parser is None or not self.due(now):
            return
        with self.guard:
            self.first = self.last = None
        self.synced, self.synced_wall = now, time.time()
        argv = [*self.prefix, "--json", "--max-runtime", LISTEN_SYNC_RUNTIME]
        result = invoke([*argv, "archive", "sync"], self.parser)
        if result["exit_code"] != 0:
            output.note(
                f"listen: archive sync exit {result['exit_code']}: "
                f"{result['stdout'].strip()[-300:]}"
            )
        elif _left_work(result["stdout"]):
            with self.guard:
                self.first = self.last = time.monotonic()
        self.channels = _archived_channels(self.alias)


def _left_work(stdout: str) -> bool:
    """True when a sync stopped at its runtime cap with work left over."""
    try:
        return bool(json.loads(stdout).get("remaining"))
    except (ValueError, AttributeError):
        return False


def listen(alias: str | None, role: str | None) -> int:
    """Hold the session for good and keep its archive current (ADR-0134).

    The session is lent to any other `tg` that asks, as a keeper's is; the
    listener takes it back once it is free. It exits
    when the installed code changes, for its supervisor to start the new one.
    """
    account = resolve_account(load_config(), alias)
    name = keep_mod.key(account.session, role)
    prefix = ["--account", account.alias, *(["--session-role", role] if role else [])]
    listener = Listener(account.alias, prefix)
    if safety.readonly_env():
        output.note(
            "listen: TGCLI_READONLY blocks archive sync, a local write; "
            "use TGCLI_NO_SEND=1 to keep Telegram writes off"
        )
    mark = keep_mod.fingerprint()
    lock = session.session_path(account, role).with_suffix(".lock")
    while keep_mod.fingerprint() == mark:
        if keep(account.alias, role, math.inf, listener) != KEEP_BUSY:
            _let_borrower_in(lock)
        elif keep_mod.alive(name):
            keep_mod.release_path(name).touch()
        time.sleep(LISTEN_RETRY_SECONDS)
    return 0


def _let_borrower_in(lock: Path) -> None:
    """Give the process that asked for the session time to take it."""
    deadline = time.monotonic() + LISTEN_LEND_SECONDS
    while time.monotonic() < deadline and session.lock_file_held(lock) is not True:
        time.sleep(LISTEN_POLL_SECONDS)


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
def _cancel_on_hangup(conn: socket.socket) -> Generator[None]:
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
def _environment(env: dict[str, str]) -> Generator[None]:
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
    parser.add_argument(
        "--listen",
        action="store_true",
        help="hold the session for good and keep its archive current",
    )
    args = parser.parse_args(argv)
    replies = sys.stdout
    sys.stdout = sys.stderr
    try:
        if args.listen:
            return listen(args.account, args.session_role)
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
