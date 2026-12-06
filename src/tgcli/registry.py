"""Every `tg` command and what it needs, in one table.

`COMMANDS` maps each leaf of the parser (`"archive sync"`, `"send"`) to a
`Command`. The lifecycle (`cli`), preflight and network dispatch look a
command's properties up here instead of comparing `args.command`, so adding a
command is one entry plus its handler. `tests/test_command_classes.py` fails
the gate when a parser leaf has no entry or an entry has no leaf.
"""

from __future__ import annotations

import argparse
import importlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from tgcli import preflight
from tgcli.archive import preflight as archive_preflight
from tgcli.parser import command_key

Predicate = Callable[[argparse.Namespace], bool]
Hook = Callable[[argparse.ArgumentParser, argparse.Namespace], None]


def _always(args: argparse.Namespace) -> bool:
    return True


def _never(args: argparse.Namespace) -> bool:
    return False


@dataclass(frozen=True)
class Command:
    """What one command needs from the lifecycle.

    kind: `read` asks Telegram, `local-read` touches neither Telegram nor
      tgcli state, `write` changes Telegram or local state.
    needs: `none` runs `run(args)` before the config is loaded, `config` runs
      `run(args, config)`, `network` awaits `run(tg, args, account)` in one
      session.
    gate: the readonly gate preflight enforces when `gated(args)` holds —
      `telegram` (readonly and TGCLI_NO_SEND), `local` (readonly only), or
      `handler` (enforced by the handler itself).
    deadline: the default `--timeout` (CONTRACT §1); None is no deadline.
    mutation_safe: open a session that never retries a request blind, for
      writes whose resend is not idempotent.
    prepare: argument checks run in preflight, after the gate.
    emit: `data` prints the result document, `none` prints nothing (the
      command owns stdout).
    """

    kind: Literal["read", "local-read", "write"]
    needs: Literal["none", "config", "network"]
    run: Callable
    gate: Literal["none", "telegram", "local", "handler"] = "none"
    gated: Predicate = _always
    deadline: float | None | Callable[[argparse.Namespace], float | None] = 60.0
    mutation_safe: Predicate = _never
    prepare: Hook | None = None
    emit: Literal["data", "none"] = "data"

    def default_timeout(self, args: argparse.Namespace) -> float | None:
        deadline = self.deadline
        if deadline is None or isinstance(deadline, (int, float)):
            return deadline
        return deadline(args)


def _then(*hooks: Hook) -> Hook:
    def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
        for hook in hooks:
            hook(parser, args)

    return run


def _lazy(module: str, name: str) -> Callable:
    def call(*args, **kwargs):
        return getattr(importlib.import_module(module), name)(*args, **kwargs)

    return call


def _handler(name: str) -> Callable:
    return _lazy("tgcli.handlers", name)


def _archive(name: str) -> Callable:
    return _lazy("tgcli.archive.handlers", name)


def _args_only(check: Callable[[argparse.Namespace], None]) -> Hook:
    return lambda parser, args: check(args)


def _flag(name: str) -> Predicate:
    return lambda args: bool(getattr(args, name, None))


def _login_deadline(args: argparse.Namespace) -> float | None:
    return None if getattr(args, "continue_id", None) else 60.0


def _read(run: Callable, **kwargs) -> Command:
    return Command(kind="read", needs="network", run=run, **kwargs)


def _write(run: Callable, **kwargs) -> Command:
    return Command(kind="write", needs="network", run=run, gate="telegram", **kwargs)


def _archive_write(run: Callable, **kwargs) -> Command:
    return Command(kind="write", needs="network", run=run, gate="local", **kwargs)


def _archive_read(run: Callable, **kwargs) -> Command:
    return Command(kind="local-read", needs="config", run=run, **kwargs)


COMMANDS: dict[str, Command] = {
    "accounts list": Command(
        kind="local-read", needs="config", run=_handler("accounts_list")
    ),
    "accounts show": Command(
        kind="local-read", needs="config", run=_handler("accounts_show")
    ),
    "accounts remove": Command(
        kind="write",
        needs="config",
        run=_handler("accounts_remove"),
        gate="handler",
        gated=_flag("confirm"),
    ),
    "accounts login": Command(
        kind="write",
        needs="config",
        run=_handler("accounts_login"),
        gate="local",
        deadline=_login_deadline,
        prepare=preflight.prepare_login,
    ),
    "archive list": _archive_read(_archive("list_scope")),
    "archive read": _archive_read(
        _archive("read"),
        prepare=_then(
            preflight.bounds("since", "until", "around_date"),
            _args_only(archive_preflight.prepare_read),
        ),
    ),
    "archive search": _archive_read(
        _archive("search"),
        prepare=_then(
            preflight.bounds("since", "until"),
            _args_only(archive_preflight.prepare_search),
        ),
    ),
    "archive status": _archive_read(_archive("status")),
    "archive transcribe": Command(
        kind="write",
        needs="config",
        run=_archive("transcribe"),
        gate="local",
        deadline=None,
        prepare=_args_only(archive_preflight.prepare_transcribe),
    ),
    "archive init": _archive_write(_archive("init")),
    "archive add": _archive_write(_archive("add")),
    "archive remove": _archive_write(_archive("remove")),
    "archive backfill": _archive_write(
        _archive("backfill"),
        deadline=None,
        prepare=_args_only(archive_preflight.apply_backfill),
    ),
    "archive sync": _archive_write(
        _archive("sync"),
        deadline=None,
        prepare=_args_only(archive_preflight.apply_sync),
    ),
    "clone status": Command(
        kind="local-read", needs="none", run=_handler("clone_status")
    ),
    "clone init": _write(
        _handler("clone_init"),
        deadline=None,
        mutation_safe=_always,
    ),
    "clone sync": _write(
        _handler("clone_sync"),
        deadline=None,
        mutation_safe=_always,
        prepare=preflight.limit("clone sync"),
    ),
    "clone verify": Command(
        kind="read",
        needs="network",
        run=_handler("clone_verify"),
        deadline=None,
        prepare=preflight.limit("clone verify"),
    ),
    "doctor": Command(kind="local-read", needs="config", run=_handler("doctor")),
    "status": Command(kind="local-read", needs="config", run=_handler("status")),
    "events tail": Command(
        kind="local-read",
        needs="none",
        run=_lazy("tgcli.commands.events", "tail"),
        deadline=None,
    ),
    "events webhook": Command(
        kind="write",
        needs="none",
        run=_lazy("tgcli.commands.events", "webhook"),
        gate="telegram",
        deadline=None,
    ),
    "events dlq": Command(
        kind="write",
        needs="none",
        run=_lazy("tgcli.commands.events", "dlq"),
        gate="telegram",
        gated=_flag("replay"),
    ),
    "events channel": Command(
        kind="local-read",
        needs="none",
        run=_lazy("tgcli.commands.events", "channel"),
        deadline=None,
        emit="none",
    ),
    "setup": Command(
        kind="write",
        needs="none",
        run=_handler("setup"),
        gate="local",
        deadline=900.0,
    ),
    "dialogs": _read(
        _handler("dialogs"), prepare=preflight.limit("dialogs", allow_zero=True)
    ),
    "info": _read(_handler("info")),
    "message": _read(_handler("message")),
    "read": _read(
        _handler("read"),
        prepare=_then(preflight.bounds("since", "until"), preflight.limit("read")),
    ),
    "resolve": _read(_handler("resolve")),
    "search": _read(_handler("search"), prepare=preflight.prepare_search),
    "media manifest": _read(
        _handler("media_manifest"),
        deadline=None,
        prepare=_then(preflight.bounds("since"), preflight.limit("media manifest")),
    ),
    "media download": _read(
        _handler("media_download"), deadline=None, prepare=preflight.bounds("since")
    ),
    "send": _write(_handler("send"), prepare=preflight.prepare_send),
    "edit": _write(_handler("edit")),
    "delete": _write(_handler("delete")),
    "forward": _write(_handler("forward")),
}


def lookup(args: argparse.Namespace) -> Command:
    key = command_key(args)
    try:
        return COMMANDS[key]
    except KeyError:
        raise AssertionError(f"unregistered command: {key}") from None
