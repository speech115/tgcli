"""`tg`'s entry point: ask a kept connection first, else run the command here.

Opening a session costs a process start, a TCP connect and three Telegram
round trips before the command's own request. A short read command therefore
goes to a keeper: a `tg-serve --keep` process this module starts on the first
call, which holds the account's session connected, answers over a private unix
socket and exits after `TGCLI_KEEP` idle seconds (default 300, `0` turns it
off). Everything else, and every case where no keeper answers, runs in this
process exactly as before.

This module imports only the standard library and tgcli's config, so the fast
path never pays for Telethon. `KEPT` lists the commands a keeper answers; they
only read, so a request whose answer was lost is simply run again here.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
import sys
import time
from pathlib import Path

from tgcli.config import Account, load_config, resolve_account, validate_role_name
from tgcli.state_paths import ensure_state_dir, state_dir

KEPT = frozenset({"dialogs", "read", "search", "message", "info", "resolve"})

DEFAULT_IDLE_SECONDS = 300
SPAWN_WAIT_SECONDS = 20.0
REPLY_WAIT_SECONDS = 200.0
RELEASE_GRACE_SECONDS = 15.0
RELEASE_ASK_SECONDS = 2.0
RELEASE_RETRY_SECONDS = 1.0
RELEASE_QUIET_SECONDS = 1.0

_VALUE_FLAGS = frozenset({"--account", "--session-role", "--timeout", "--max-runtime"})
_STOP_TOKENS = frozenset({"-h", "--help", "--version"})
SHARED_ENV = ("TGCLI_CONFIG", "TGCLI_STATE_DIR")


def idle_seconds() -> int:
    """How long a keeper stays without requests; 0 means no keeper at all."""
    raw = os.environ.get("TGCLI_KEEP", "").strip()
    if not raw:
        return DEFAULT_IDLE_SECONDS
    try:
        return max(int(raw), 0)
    except ValueError:
        return 0


def key(session: str, role: str | None) -> str:
    """The keeper's name for one session: its file stem, case-folded."""
    return (session if role is None else f"{session}@{role}").casefold()


def socket_path(name: str) -> Path:
    return state_dir() / "keep" / f"{name}.sock"


def lock_path(name: str) -> Path:
    return state_dir() / "keep" / f"{name}.lock"


def release_path(name: str) -> Path:
    """A file whose presence tells the keeper to go; it looks once a second."""
    return state_dir() / "keep" / f"{name}.release"


def fingerprint() -> str:
    """Identifies the installed code, so an updated `tg` retires an old keeper."""
    root = Path(__file__).parent
    marks = []
    for path in (root, root / "__init__.py", root / "cli.py"):
        try:
            info = path.stat()
        except OSError:
            continue
        marks.append(f"{info.st_ino}:{info.st_mtime_ns}:{info.st_size}")
    return "|".join(marks)


def tgcli_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.startswith("TGCLI_")}


def _flock_held(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        handle = path.open("r")
    except OSError:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        handle.close()


def alive(name: str) -> bool:
    """True while a keeper process holds this session."""
    return _flock_held(lock_path(name))


def _session_busy(session: str, role: str | None) -> bool:
    """True while some process holds the session lock a new keeper would need."""
    stem = session if role is None else f"{session}@{role}"
    return _flock_held(state_dir() / "sessions" / f"{stem}.lock")


def ask(name: str, payload: dict, wait: float = REPLY_WAIT_SECONDS) -> dict | None:
    """One request to the keeper; None when none answered.

    A refused connect (no permission to reach the socket) raises, so the
    caller does not wait for a keeper it can never talk to.
    """
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(wait)
    try:
        conn.connect(str(socket_path(name)))
        conn.sendall(json.dumps(payload).encode() + b"\n")
        chunks = []
        while chunk := conn.recv(65536):
            chunks.append(chunk)
        reply = json.loads(b"".join(chunks))
    except PermissionError:
        raise
    except (OSError, ValueError):
        return None
    finally:
        conn.close()
    return reply if isinstance(reply, dict) else None


def release(session_file: Path) -> bool:
    """Tell the keeper holding `session_file` to let go; True when one holds it.

    Asked over the socket, and through `release_path` when that got no answer.
    """
    name = session_file.stem.casefold()
    if not alive(name):
        return False
    _dismiss(name)
    return True


def _dismiss(name: str) -> None:
    try:
        if ask(name, {"release": True}, wait=RELEASE_ASK_SECONDS) is not None:
            return
    except OSError:
        pass
    with contextlib.suppress(OSError):
        release_path(name).touch()


def target(argv: list[str]) -> tuple[str | None, str | None] | None:
    """The `(account, role)` flags of a kept command, or None for any other."""
    head = argv[: argv.index("--")] if "--" in argv else argv
    if _STOP_TOKENS.intersection(head):
        return None
    chosen: dict[str, str] = {}
    command = None
    index = 0
    while index < len(head):
        name, has_value, value = head[index].partition("=")
        if name in _VALUE_FLAGS:
            if not has_value:
                index += 1
                if index >= len(head):
                    return None
                value = head[index]
            if name in ("--account", "--session-role"):
                chosen[name] = value
        elif command is None and not name.startswith("-"):
            command = name
        index += 1
    if command not in KEPT:
        return None
    return chosen.get("--account"), chosen.get("--session-role")


def _spawn(alias: str, role: str | None, idle: int):
    import subprocess

    command = [sys.executable, "-m", "tgcli.serve", "--account", alias]
    if role is not None:
        command += ["--session-role", role]
    command += ["--keep", str(idle)]
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd=str(state_dir()),
    )


def _start_and_ask(
    name: str, account: Account, role: str | None, idle: int, payload: dict
) -> dict | None:
    """Ask again under the start guard, starting a keeper when none is alive."""
    ensure_state_dir("keep")
    with (state_dir() / "keep" / f"{name}.spawn").open("w") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        keeper = None
        deadline = time.monotonic() + SPAWN_WAIT_SECONDS
        while True:
            reply = ask(name, payload)
            if reply is not None:
                return reply
            if keeper is None and not alive(name):
                if _session_busy(account.session, role):
                    return None
                keeper = _spawn(account.alias, role, idle)
            elif keeper is not None and keeper.poll() is not None:
                return None
            if time.monotonic() >= deadline:
                _dismiss(name)
                return None
            time.sleep(0.02)


def try_kept(argv: list[str]) -> int | None:
    """Run `argv` on a kept connection; None means run it in this process."""
    idle = idle_seconds()
    if idle <= 0:
        return None
    flags = target(argv)
    if flags is None:
        return None
    try:
        account = resolve_account(load_config(), flags[0])
        role = flags[1]
        if role is not None:
            validate_role_name(role)
        name = key(account.session, role)
        payload = {"argv": argv, "env": tgcli_env(), "fingerprint": fingerprint()}
        reply = ask(name, payload)
        if reply is None:
            reply = _start_and_ask(name, account, role, idle, payload)
    except Exception:
        return None
    if reply is None or "exit_code" not in reply:
        return None
    return _emit(reply)


def _emit(reply: dict) -> int:
    sys.stderr.write(reply.get("stderr", ""))
    sys.stderr.flush()
    try:
        sys.stdout.write(reply.get("stdout", ""))
        sys.stdout.flush()
    except BrokenPipeError:
        with contextlib.suppress(OSError, ValueError):
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        return 0
    return int(reply["exit_code"])


def entrypoint() -> None:
    try:
        code = try_kept(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
    if code is not None:
        sys.exit(code)
    from tgcli import cli

    cli.entrypoint()
