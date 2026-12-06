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
import importlib
import io
import json
import math
import os
import select
import signal
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, Any

from telethon import events, utils as telethon_utils
from telethon.tl import types

from tgcli import (
    atomic,
    cli,
    env as env_mod,
    events as events_mod,
    keep as keep_mod,
    loop,
    output,
    pace,
    registry,
    safety,
    session,
)
from tgcli.archive import live_push
from tgcli.commands import archive as archive_commands
from tgcli.config import Account, Config, load_config, resolve_account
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


def _fast_invoke_kept_json(
    argv: list[str],
    parser: argparse.ArgumentParser,
    *,
    parsed: argparse.Namespace | None = None,
    config: Config | None = None,
) -> dict | None:
    """Direct execution path for kept `--json` reads inside `tg-serve`."""
    if cli.HELP_TOKENS.intersection(argv):
        return None
    args = parsed
    if args is None:
        try:
            with (
                output.redirect_stdout(io.StringIO()),
                output.redirect_stderr(io.StringIO()),
            ):
                args = parser.parse_args(argv)
        except SystemExit:
            return None
    if (
        command_key(args) not in keep_mod.KEPT
        or not getattr(args, "json", False)
        or getattr(args, "verbose", False)
    ):
        return None
    spec = registry.lookup(args)
    if spec.emit == "none":
        return None
    return cli.run_parsed_json(args, spec, parser, config=config)


def invoke(argv: list[str], parser: argparse.ArgumentParser, stdin: str = "") -> dict:
    """Run one `tg` invocation in this process and capture what it printed."""
    if not stdin:
        fast = _fast_invoke_kept_json(argv, parser)
        if fast is not None:
            return fast
    out, err = io.StringIO(), io.StringIO()
    with (
        output.redirect_stdout(out),
        output.redirect_stderr(err),
        output.redirect_stdin(io.StringIO(stdin)),
    ):
        code = cli.main(argv, parser=parser)
    return {"exit_code": code, "stdout": out.getvalue(), "stderr": err.getvalue()}


def _new_event_loop() -> asyncio.AbstractEventLoop:
    try:
        uvloop = importlib.import_module("uvloop")
    except ImportError:
        return asyncio.new_event_loop()
    return uvloop.new_event_loop()


@contextlib.contextmanager
def _holding(
    account: Account, role: str | None, *, updates: bool = False
) -> Generator[Any]:
    """Keep the session connected on the shared loop (or a dedicated one)."""
    held = session.hold(account, role=role, updates=updates)
    if loop._loop is not None:
        tg = loop.run(held.__aenter__())
        try:
            yield tg
        finally:
            loop.run(held.__aexit__(None, None, None))
        return
    event_loop = _new_event_loop()
    thread = threading.Thread(
        target=event_loop.run_forever, name="tg-serve", daemon=True
    )
    thread.start()
    with loop.running_on(event_loop):
        tg = loop.run(held.__aenter__())
        try:
            yield tg
        finally:
            loop.run(held.__aexit__(None, None, None))
    event_loop.call_soon_threadsafe(event_loop.stop)
    thread.join(timeout=5)
    if not event_loop.is_running():
        event_loop.close()


class _RWGate:
    """Allow concurrent read-only invocations while serializing mutations."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextlib.contextmanager
    def read(self) -> Generator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextlib.contextmanager
    def write(self) -> Generator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


def _is_read_argv(parser: argparse.ArgumentParser, argv: list[str]) -> bool:
    try:
        with (
            output.redirect_stdout(io.StringIO()),
            output.redirect_stderr(io.StringIO()),
        ):
            args = parser.parse_args(argv)
        return command_key(args) in keep_mod.KEPT
    except (SystemExit, TgcliError):
        return False


def serve(
    alias: str | None, role: str | None, requests: IO[str], replies: IO[str]
) -> int:
    account = resolve_account(load_config(), alias)
    prefix = ["--account", account.alias, *(["--session-role", role] if role else [])]
    parser = build_parser()
    reply_lock = threading.Lock()
    rw = _RWGate()
    pending: set[Any] = set()
    pending_lock = threading.Lock()

    def send(payload: dict) -> None:
        with reply_lock:
            _reply(replies, payload)

    def run_mux(line: str, req_id: Any, is_read: bool) -> None:
        scope = rw.read() if is_read else rw.write()
        with scope:
            reply = handle(line, prefix, parser)
        send({"id": req_id, **reply})

    with (
        _holding(account, role),
        output.thread_local_streams(),
        ThreadPoolExecutor(
            max_workers=KEEP_MAX_WORKERS, thread_name_prefix="tg-serve-req"
        ) as executor,
    ):
        send({"ready": True, "account": account.alias, "role": role})
        for line in requests:
            if not line.strip():
                continue
            parsed: object = None
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(line)
            if isinstance(parsed, dict) and "id" in parsed:
                req_id = parsed["id"]
                is_read = False
                with contextlib.suppress(TgcliError):
                    argv = request_argv(parsed)
                    is_read = _is_read_argv(parser, [*prefix, "--json", *argv])
                fut = executor.submit(run_mux, line, req_id, is_read)
                with pending_lock:
                    pending.add(fut)
                fut.add_done_callback(
                    lambda done: _discard_pending(pending, pending_lock, done)
                )
            else:
                _wait_pending(pending, pending_lock)
                with rw.write():
                    reply = handle(line, prefix, parser)
                send(reply)
        _wait_pending(pending, pending_lock)
    return 0


def _discard_pending(pending: set[Any], lock: threading.Lock, fut: Any) -> None:
    with lock:
        pending.discard(fut)


def _wait_pending(pending: set[Any], lock: threading.Lock) -> None:
    with lock:
        snapshot = list(pending)
    for fut in snapshot:
        fut.result()


KEEP_BUSY = 75
KEEP_MAX_WORKERS = 4
SLEEP_SKEW_SECONDS = 5.0
REQUEST_WAIT_SECONDS = 5.0
RELEASE_POLL_SECONDS = 1.0
_DECLINED = {"declined": True}


def _shim_meta_text(config: Config) -> str:
    lines = [
        f"fingerprint={keep_mod.fingerprint()}",
        f"py_root={Path(keep_mod.__file__).parent}",
        f"python={sys.executable}",
    ]
    with contextlib.suppress(TgcliError):
        default = resolve_account(config, None)
        lines.append(f"default={keep_mod.key(default.session, None)}")
    for alias, account in sorted(config.accounts.items()):
        lines.append(f"alias:{alias.casefold()}={keep_mod.key(account.session, None)}")
    return "\n".join(lines) + "\n"


def _write_shim_meta(config: Config, last_text: str | None = None) -> str:
    """Publish socket-routing metadata atomically for the native C shim."""
    text = _shim_meta_text(config)
    if text == last_text:
        return text
    ensure_state_dir("keep")
    with contextlib.suppress(OSError):
        atomic.replace_text(keep_mod.shim_meta_path(), text, mode=0o600)
    return text


@contextlib.contextmanager
def _listen_marker(name: str, active: bool) -> Generator[None]:
    """Hold an exclusive flock on `<name>.listen` while a push listener is live."""
    if not active:
        yield
        return
    marker_path = keep_mod.listen_lock_path(name)
    handle = marker_path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
        marker_path.unlink(missing_ok=True)


def keep(
    alias: str | None,
    role: str | None,
    idle: float,
    listener: Listener | None = None,
    *,
    shared_parser: argparse.ArgumentParser | None = None,
    shutdown_event: threading.Event | None = None,
) -> int:
    """Hold one session and answer kept commands until idle or asked to go.

    With a ``listener`` the client also takes Telegram's pushed updates, and
    the loop runs `archive sync` when they carry messages (ADR-0134).
    """
    config = load_config()
    account = resolve_account(config, alias)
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
        parser = shared_parser if shared_parser is not None else build_parser()
        path = keep_mod.socket_path(name)
        if (
            shutdown_event is None
            and threading.current_thread() is threading.main_thread()
        ):
            shutdown_event = threading.Event()
            stop_sig = shutdown_event
            signal.signal(signal.SIGTERM, lambda signum, frame: stop_sig.set())
        keep_mod.release_path(name).unlink(missing_ok=True)
        with (
            _holding(account, role, updates=listener is not None) as tg,
            _listen_marker(name, listener is not None),
        ):
            path.unlink(missing_ok=True)
            if listener is not None:
                listener.attach(tg, parser)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                server.bind(str(path))
                os.chmod(path, 0o600)
                server.listen(16)
                _write_shim_meta(config)
                _keep_loop(
                    server,
                    parser,
                    name,
                    idle,
                    listener,
                    shutdown_event=shutdown_event,
                )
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
    *,
    shutdown_event: threading.Event | None = None,
) -> None:
    mark = keep_mod.fingerprint()
    state_lock = threading.Lock()
    wall, mono = time.time(), time.monotonic()
    in_flight = 0
    stop_event = threading.Event()
    wake_r, wake_w = os.pipe()

    def wake() -> None:
        stop_event.set()
        with contextlib.suppress(OSError):
            os.write(wake_w, b"x")

    def serve_conn(conn: socket.socket) -> None:
        nonlocal wall, mono, in_flight
        stop = False
        try:
            with conn:
                request = _read_request(conn)
                if _hung_up(conn):
                    reply = None
                else:
                    try:
                        with (
                            loop.cancellable() as token,
                            _cancel_on_hangup(conn, token),
                        ):
                            reply, stop = answer(request, parser, name, mark)
                    except KeyboardInterrupt:
                        reply = None
                if reply is not None:
                    with contextlib.suppress(OSError):
                        conn.sendall(
                            json.dumps(reply, ensure_ascii=False).encode() + b"\n"
                        )
        finally:
            with state_lock:
                in_flight -= 1
                wall, mono = time.time(), time.monotonic()
            if stop:
                wake()

    executor = ThreadPoolExecutor(
        max_workers=KEEP_MAX_WORKERS, thread_name_prefix="tg-keep-req"
    )
    tick_thread: threading.Thread | None = None

    def run_tick() -> None:
        nonlocal wall, mono
        if listener is None:
            return
        try:
            listener.tick()
        finally:
            with state_lock:
                wall, mono = time.time(), time.monotonic()

    try:
        with output.thread_local_streams():
            while not stop_event.is_set() and (
                shutdown_event is None or not shutdown_event.is_set()
            ):
                with state_lock:
                    busy = in_flight > 0
                    cur_wall, cur_mono = wall, mono
                left = idle - (time.monotonic() - cur_mono)
                if (not busy and left <= 0) or keep_mod.release_path(name).exists():
                    break
                if listener is not None:
                    slept = (time.time() - cur_wall) - (time.monotonic() - cur_mono)
                    if slept > SLEEP_SKEW_SECONDS or keep_mod.fingerprint() != mark:
                        break
                    with state_lock:
                        wall, mono = time.time(), time.monotonic()
                    if (tick_thread is None or not tick_thread.is_alive()) and (
                        listener.due(time.monotonic())
                        or listener.clone_due(time.monotonic())
                    ):
                        tick_thread = threading.Thread(
                            target=run_tick,
                            name=f"tg-tick-{name}",
                            daemon=True,
                        )
                        tick_thread.start()
                timeout = min(
                    max(left, 0.05) if not busy else RELEASE_POLL_SECONDS,
                    RELEASE_POLL_SECONDS,
                )
                readable, _, _ = select.select([server, wake_r], [], [], timeout)
                if (
                    wake_r in readable
                    or stop_event.is_set()
                    or (shutdown_event is not None and shutdown_event.is_set())
                ):
                    break
                if server not in readable:
                    continue
                try:
                    conn, _ = server.accept()
                except OSError:
                    continue
                with state_lock:
                    slept = (time.time() - wall) - (time.monotonic() - mono)
                if slept > SLEEP_SKEW_SECONDS:
                    with conn:
                        _read_request(conn)
                        if not _hung_up(conn):
                            with contextlib.suppress(OSError):
                                conn.sendall(
                                    json.dumps(_DECLINED, ensure_ascii=False).encode()
                                    + b"\n"
                                )
                    break
                with state_lock:
                    in_flight += 1
                    wall, mono = time.time(), time.monotonic()
                executor.submit(serve_conn, conn)
    finally:
        executor.shutdown(wait=True)
        if tick_thread is not None and tick_thread.is_alive():
            tick_thread.join(timeout=5.0)
        with contextlib.suppress(OSError):
            os.close(wake_r)
        with contextlib.suppress(OSError):
            os.close(wake_w)


LISTEN_QUIET_SECONDS = 2.0
LISTEN_BURST_SECONDS = 10.0
LISTEN_GAP_SECONDS = 30.0
LISTEN_PERIOD_SECONDS = 900.0
LISTEN_RETRY_SECONDS = 5.0
LISTEN_LEND_SECONDS = keep_mod.RELEASE_GRACE_SECONDS
LISTEN_POLL_SECONDS = 0.1
LISTEN_SYNC_RUNTIME = "20"
CLONE_QUIET_SECONDS = 0.5
CLONE_PERIOD_SECONDS = 300.0
CLONE_SYNC_RUNTIME = "120"
DAEMON_SCAN_SECONDS = 30.0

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


def _account_user_id_from_archive(alias: str) -> int | None:
    path = archive_commands.db_path(alias)
    if not path.is_file():
        return None
    try:
        with contextlib.closing(
            sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        ) as conn:
            row = conn.execute(
                "SELECT account_user_id FROM meta WHERE id = 1"
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else None
    except (sqlite3.Error, ValueError):
        return None


def _cloned_peers_for(user_id: int | None) -> dict[int, str]:
    """Map watched source and discussion peers to their clone source ref."""
    if user_id is None:
        return {}
    from tgcli.clone import lookup as clone_lookup

    peers: dict[int, str] = {}
    for meta in clone_lookup.loaded_meta():
        if meta.get("account_user_id") != user_id:
            continue
        source_kind = str(meta["source_kind"])
        source_peer_id = int(meta["source_peer_id"])
        marked = clone_lookup._marked_peer_id(source_kind, source_peer_id)
        source_ref = str(marked)
        peers[marked] = source_ref
        disc_peer = meta.get("discussion_source_peer_id")
        if meta.get("comments") == "enabled" and disc_peer is not None:
            disc_marked = telethon_utils.get_peer_id(types.PeerChannel(int(disc_peer)))
            peers[int(disc_marked)] = source_ref
    return peers


def _update_peer_id(update: object) -> int | None:
    if isinstance(update, _CHANNEL_UPDATES):
        peer = getattr(update.message, "peer_id", None)
        return telethon_utils.get_peer_id(peer) if peer is not None else None
    if isinstance(update, types.UpdateDeleteChannelMessages):
        return telethon_utils.get_peer_id(types.PeerChannel(update.channel_id))
    if isinstance(update, (types.UpdateNewMessage, types.UpdateEditMessage)):
        peer = getattr(update.message, "peer_id", None)
        return telethon_utils.get_peer_id(peer) if peer is not None else None
    if isinstance(update, types.UpdateShortMessage):
        return telethon_utils.get_peer_id(types.PeerUser(update.user_id))
    if isinstance(update, types.UpdateShortChatMessage):
        return telethon_utils.get_peer_id(types.PeerChat(update.chat_id))
    return None


_READ_INBOX_UPDATES = (types.UpdateReadHistoryInbox, types.UpdateReadChannelInbox)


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
    """Turns Telegram's pushes into `archive sync` (and optional `clone sync`) runs.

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

    def __init__(
        self,
        alias: str,
        prefix: list[str],
        *,
        clone_sync: bool = False,
        auto_transcribe: bool = True,
        event_bus: events_mod.EventBus | None = None,
    ):
        self.alias, self.prefix = alias, prefix
        self.clone_sync = clone_sync
        self.auto_transcribe = auto_transcribe
        self.event_bus = event_bus
        self.channels: frozenset[int] = frozenset()
        self.cloned_peers: dict[int, str] = {}
        self.user_id: int | None = None
        self.parser: argparse.ArgumentParser | None = None
        self.first: float | None = None
        self.last: float | None = None
        self.synced: float | None = None
        self.synced_wall = 0.0
        self.clone_dirty = False
        self.clone_dirty_sources: set[str] = set()
        self.clone_pending_edits: dict[str, list[Any]] = {}
        self.clone_last: float | None = None
        self.clone_synced: float | None = None
        self.clone_synced_wall = 0.0
        self._tg: Any = None
        self._transcribe_thread: threading.Thread | None = None
        self._syncing = False
        self._deny_chats: frozenset[int] | None = None
        self.guard = threading.Lock()
        self._push_lock: asyncio.Lock | None = None
        self._push_lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_push_lock(self) -> asyncio.Lock:
        running = asyncio.get_running_loop()
        if self._push_lock is None or self._push_lock_loop is not running:
            self._push_lock = asyncio.Lock()
            self._push_lock_loop = running
        return self._push_lock

    def attach(self, tg: Any, parser: argparse.ArgumentParser) -> None:
        self._tg = tg
        self.parser = parser
        self.channels = _archived_channels(self.alias)
        if self.clone_sync:
            self.user_id = _account_user_id_from_archive(self.alias)
            if self.user_id is None:
                with contextlib.suppress(Exception):
                    me = loop.run(tg.get_me())
                    if me is not None and getattr(me, "id", None) is not None:
                        self.user_id = int(me.id)
            self.cloned_peers = _cloned_peers_for(self.user_id)
        tg.add_event_handler(self.on_update, events.Raw)

    async def on_update(self, update: object) -> None:
        now = time.monotonic()
        is_read_inbox = isinstance(update, _READ_INBOX_UPDATES)
        if is_read_inbox or archivable(update, self.channels):
            with self.guard:
                syncing = self._syncing
            if syncing:
                outcome = "fallback"
            else:
                async with self._get_push_lock():
                    outcome = await asyncio.to_thread(
                        live_push.apply_push, self.alias, update, self.channels
                    )
            if not is_read_inbox and outcome not in ("applied", "duplicate"):
                with self.guard:
                    self.first = self.first if self.first is not None else now
                    self.last = now
        if self.clone_sync and self.cloned_peers:
            peer_id = _update_peer_id(update)
            if peer_id is not None and peer_id in self.cloned_peers:
                source_ref = self.cloned_peers[peer_id]
                with self.guard:
                    self.clone_dirty = True
                    self.clone_dirty_sources.add(source_ref)
                    self.clone_last = now
                    if isinstance(update, types.UpdateEditChannelMessage):
                        self.clone_pending_edits.setdefault(source_ref, []).append(
                            update.message
                        )
        if self.event_bus is not None and not safety.readonly_env():
            if self._deny_chats is None:
                self._deny_chats = safety.denied_peers()
            normalized = events_mod.normalize_update(
                self.alias, update, deny_chats=self._deny_chats
            )
            if normalized is not None:
                stored = await asyncio.to_thread(
                    self.event_bus.store.append, normalized
                )
                self.event_bus.publish(stored)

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

    def clone_due(self, now: float) -> bool:
        if not self.clone_sync or not self.cloned_peers:
            return False
        if (
            self.clone_synced is None
            or now - self.clone_synced >= CLONE_PERIOD_SECONDS
            or time.time() - self.clone_synced_wall >= CLONE_PERIOD_SECONDS
        ):
            return True
        with self.guard:
            if not self.clone_dirty or self.clone_last is None:
                return False
            return now - self.clone_last >= CLONE_QUIET_SECONDS

    def _maybe_transcribe(self, stdout: str) -> None:
        if not self.auto_transcribe or self.parser is None:
            return
        if not _downloaded_media(stdout):
            return
        if self._transcribe_thread is not None and self._transcribe_thread.is_alive():
            return
        parser = self.parser

        def run_transcribe() -> None:
            argv = [*self.prefix, "--json", "--max-runtime", "300"]
            invoke([*argv, "archive", "transcribe", "--limit", "20"], parser)

        self._transcribe_thread = threading.Thread(
            target=run_transcribe,
            name=f"tg-transcribe-{self.alias}",
            daemon=True,
        )
        self._transcribe_thread.start()

    def tick(self) -> None:
        now = time.monotonic()
        if self.parser is None:
            return
        if self.due(now):
            with self.guard:
                self.first = self.last = None
                self._syncing = True
            self.synced, self.synced_wall = now, time.time()
            argv = [*self.prefix, "--json", "--max-runtime", LISTEN_SYNC_RUNTIME]
            try:
                result = invoke([*argv, "archive", "sync"], self.parser)
            finally:
                with self.guard:
                    self._syncing = False
            if result["exit_code"] != 0:
                output.note(
                    f"listen: archive sync exit {result['exit_code']}: "
                    f"{result['stdout'].strip()[-300:]}"
                )
            else:
                if _left_work(result["stdout"]):
                    with self.guard:
                        self.first = self.last = time.monotonic()
                self._maybe_transcribe(result["stdout"])
            self.channels = _archived_channels(self.alias)
        if self.clone_due(time.monotonic()):
            periodic = (
                self.clone_synced is None
                or time.monotonic() - self.clone_synced >= CLONE_PERIOD_SECONDS
                or time.time() - self.clone_synced_wall >= CLONE_PERIOD_SECONDS
            )
            with self.guard:
                dirty_sources = sorted(self.clone_dirty_sources)
                pending_edits = dict(self.clone_pending_edits)
                self.clone_dirty = False
                self.clone_dirty_sources.clear()
                self.clone_pending_edits.clear()
                self.clone_last = None
            argv = [*self.prefix, "--json", "--max-runtime", CLONE_SYNC_RUNTIME]
            if periodic or not dirty_sources:
                self.clone_synced, self.clone_synced_wall = (
                    time.monotonic(),
                    time.time(),
                )
                result = invoke([*argv, "clone", "sync", "--all"], self.parser)
                if result["exit_code"] != 0:
                    output.note(
                        f"listen: clone sync exit {result['exit_code']}: "
                        f"{result['stdout'].strip()[-300:]}"
                    )
            else:
                for source_ref in dirty_sources:
                    edits = pending_edits.get(source_ref)
                    if edits and self._tg is not None:
                        if safety.readonly_env() or safety.no_send_env():
                            output.note(
                                f"listen: clone live edit sync {source_ref} "
                                "blocked by readonly/no-send"
                            )
                            continue
                        from tgcli.clone import sync as clone_sync_mod

                        pace.reset(float(CLONE_SYNC_RUNTIME))
                        prev_retries = getattr(self._tg, "_request_retries", None)
                        prev_flood = getattr(self._tg, "flood_sleep_threshold", None)
                        if prev_retries is not None:
                            self._tg._request_retries = 0
                        if prev_flood is not None:
                            self._tg.flood_sleep_threshold = 0
                        try:
                            loop.run(
                                clone_sync_mod.sync_text(
                                    self._tg,
                                    source_ref,
                                    self.alias,
                                    pending_edits=edits,
                                )
                            )
                            continue
                        except Exception as exc:
                            output.note(
                                f"listen: clone live edit sync {source_ref}: {exc}"
                            )
                        finally:
                            if prev_retries is not None:
                                self._tg._request_retries = prev_retries
                            if prev_flood is not None:
                                self._tg.flood_sleep_threshold = prev_flood
                    result = invoke([*argv, "clone", "sync", source_ref], self.parser)
                    if result["exit_code"] != 0:
                        output.note(
                            f"listen: clone sync {source_ref} exit "
                            f"{result['exit_code']}: "
                            f"{result['stdout'].strip()[-300:]}"
                        )
            self.cloned_peers = _cloned_peers_for(self.user_id)


def _left_work(stdout: str) -> bool:
    """True when a sync stopped at its runtime cap with work left over."""
    try:
        return bool(json.loads(stdout).get("remaining"))
    except (ValueError, AttributeError):
        return False


def _downloaded_media(stdout: str) -> int:
    try:
        media = json.loads(stdout).get("media")
        return int(media.get("downloaded", 0)) if isinstance(media, dict) else 0
    except (ValueError, AttributeError, TypeError):
        return 0


def listen(
    alias: str | None,
    role: str | None,
    *,
    clone_sync: bool = False,
    shared_parser: argparse.ArgumentParser | None = None,
    event_bus: events_mod.EventBus | None = None,
    shutdown_event: threading.Event | None = None,
) -> int:
    """Hold the session for good and keep its archive current (ADR-0134).

    The session is lent to any other `tg` that asks, as a keeper's is; the
    listener takes it back once it is free. It exits
    when the installed code changes, for its supervisor to start the new one.
    """
    account = resolve_account(load_config(), alias)
    name = keep_mod.key(account.session, role)
    prefix = ["--account", account.alias, *(["--session-role", role] if role else [])]
    listener = Listener(
        account.alias, prefix, clone_sync=clone_sync, event_bus=event_bus
    )
    if safety.readonly_env():
        output.note(
            "listen: TGCLI_READONLY blocks archive sync, a local write; "
            "use TGCLI_NO_SEND=1 to keep Telegram writes off"
        )
    if shutdown_event is None and threading.current_thread() is threading.main_thread():
        shutdown_event = threading.Event()
        stop_sig = shutdown_event
        signal.signal(signal.SIGTERM, lambda signum, frame: stop_sig.set())
    mark = keep_mod.fingerprint()
    lock = session.session_path(account, role).with_suffix(".lock")
    while keep_mod.fingerprint() == mark and (
        shutdown_event is None or not shutdown_event.is_set()
    ):
        if (
            keep(
                account.alias,
                role,
                math.inf,
                listener,
                shared_parser=shared_parser,
                shutdown_event=shutdown_event,
            )
            != KEEP_BUSY
        ):
            if (
                shutdown_event is not None and shutdown_event.is_set()
            ) or keep_mod.fingerprint() != mark:
                break
            _let_borrower_in(lock)
        elif keep_mod.alive(name):
            keep_mod.release_path(name).touch()
        if shutdown_event is not None:
            shutdown_event.wait(LISTEN_RETRY_SECONDS)
        else:
            time.sleep(LISTEN_RETRY_SECONDS)
    return 0


def daemon(
    role: str | None = None,
    *,
    clone_sync: bool = False,
    clone_sync_accounts: frozenset[str] = frozenset(),
    shutdown_event: threading.Event | None = None,
) -> int:
    """Hold every configured account in one process and one asyncio event loop."""
    ensure_state_dir("keep")
    lock_name = "daemon" if role is None else f"daemon@{role}"
    with keep_mod.lock_path(lock_name).open("w") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return KEEP_BUSY
        stop = shutdown_event if shutdown_event is not None else threading.Event()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
            signal.signal(signal.SIGINT, lambda signum, frame: stop.set())
        mark = keep_mod.fingerprint()
        parser = build_parser()
        event_loop = _new_event_loop()
        loop_thread = threading.Thread(
            target=event_loop.run_forever, name="tg-daemon-loop", daemon=True
        )
        loop_thread.start()
        workers: dict[str, threading.Thread] = {}
        bus = events_mod.EventBus()
        last_shim_meta: str | None = None
        try:
            with loop.running_on(event_loop), output.thread_local_streams():
                loop.run(bus.start_unix())
                try:
                    while not stop.is_set() and keep_mod.fingerprint() == mark:
                        try:
                            config = load_config()
                        except TgcliError as exc:
                            output.note(f"daemon: config error: {exc}")
                            stop.wait(DAEMON_SCAN_SECONDS)
                            continue
                        last_shim_meta = _write_shim_meta(config, last_shim_meta)
                        for account in config.accounts.values():
                            existing = workers.get(account.alias)
                            if existing is not None and existing.is_alive():
                                continue
                            if not session.session_path(account, role).is_file():
                                continue
                            enable_clone = (
                                clone_sync or account.alias in clone_sync_accounts
                            )
                            thread = threading.Thread(
                                target=_run_daemon_account,
                                args=(account.alias, role),
                                kwargs={
                                    "clone_sync": enable_clone,
                                    "shared_parser": parser,
                                    "event_bus": bus,
                                    "shutdown_event": stop,
                                },
                                name=f"tg-daemon-{account.alias}",
                                daemon=True,
                            )
                            workers[account.alias] = thread
                            thread.start()
                        stop.wait(DAEMON_SCAN_SECONDS)
                    stop.set()
                    for thread in workers.values():
                        thread.join(timeout=10)
                finally:
                    loop.run(bus.close())
        finally:
            event_loop.call_soon_threadsafe(event_loop.stop)
            loop_thread.join(timeout=5)
            if not event_loop.is_running():
                event_loop.close()
    return 0


def _run_daemon_account(
    alias: str,
    role: str | None,
    *,
    clone_sync: bool,
    shared_parser: argparse.ArgumentParser,
    event_bus: events_mod.EventBus,
    shutdown_event: threading.Event,
) -> None:
    try:
        listen(
            alias,
            role,
            clone_sync=clone_sync,
            shared_parser=shared_parser,
            event_bus=event_bus,
            shutdown_event=shutdown_event,
        )
    except Exception as exc:
        output.note(f"daemon({alias}): stopped with error: {exc}")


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
def _cancel_on_hangup(conn: socket.socket, token: loop.CancelToken) -> Generator[None]:
    """Cancel this request's loop task when its caller closes the socket.

    The caller sends nothing after its request, so a read that returns is
    the caller closing: it was interrupted, killed, or ran out of its
    `--timeout`. Cancelling the per-request token turns into KeyboardInterrupt
    only on this worker thread, so sibling kept reads continue undisturbed
    and this request's journal row says INTERRUPTED.
    """
    done = threading.Event()
    guard = threading.Lock()

    def watch() -> None:
        try:
            conn.recv(1)
        except OSError:
            pass
        with guard:
            if not done.is_set():
                token.cancel()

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
    request: object,
    parser: argparse.ArgumentParser,
    name: str,
    mark: str,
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
    with env_mod.override(env):
        matched = _parse_kept(parser, argv, name)
        if matched is None:
            return _DECLINED, False
        parsed, config = matched
        fast = _fast_invoke_kept_json(argv, parser, parsed=parsed, config=config)
        if fast is not None:
            return fast, False
        return invoke(argv, parser), False


def _parse_kept(
    parser: argparse.ArgumentParser, argv: list[str], name: str
) -> tuple[argparse.Namespace, Config] | None:
    try:
        with (
            output.redirect_stdout(io.StringIO()),
            output.redirect_stderr(io.StringIO()),
        ):
            args = parser.parse_args(argv)
        if command_key(args) not in keep_mod.KEPT:
            return None
        config = load_config()
        account = resolve_account(config, getattr(args, "account", None))
    except (SystemExit, TgcliError):
        return None
    if keep_mod.key(account.session, getattr(args, "session_role", None)) != name:
        return None
    return args, config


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
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="hold every configured account in one process and event loop",
    )
    parser.add_argument(
        "--clone-sync",
        action="store_true",
        help="run clone sync on the held session for accounts that own clones",
    )
    parser.add_argument(
        "--clone-sync-account",
        action="append",
        default=[],
        metavar="ALIAS",
        help="run clone sync inside --daemon for the named account alias",
    )
    args = parser.parse_args(argv)
    replies = sys.stdout
    sys.stdout = sys.stderr
    try:
        if args.daemon:
            return daemon(
                args.session_role,
                clone_sync=args.clone_sync,
                clone_sync_accounts=frozenset(args.clone_sync_account),
            )
        if args.listen:
            return listen(args.account, args.session_role, clone_sync=args.clone_sync)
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
