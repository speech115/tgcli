"""Process lifecycle for `tg`: parse, preflight, execute, emit, journal.

The grammar lives in parser.py, pre-network validation in preflight.py, and
network routing in dispatch.py. What stays here is the shape of a single
invocation and nothing else.
"""

import argparse
import contextlib
import io
import logging
import os
import signal
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from typing import NoReturn

from tgcli import (
    deadline,
    invocations,
    output,
    pace,
    preflight,
    registry,
    safety,
)
from tgcli.config import load_config, resolve_account
from tgcli.errors import CommandTimeoutError, PartialFailure, TgcliError
from tgcli.formatting import mask_phones_in_text
from tgcli.parser import build_parser, command_path, shared_tree

LOGGER = logging.getLogger(__name__)


def _error_site(err: BaseException) -> str | None:
    """`module:function` of the innermost tgcli frame that raised `err`."""
    site = None
    frame = err.__traceback__
    while frame is not None:
        module = frame.tb_frame.f_globals.get("__name__", "")
        if module.startswith("tgcli."):
            site = f"{module.removeprefix('tgcli.')}:{frame.tb_frame.f_code.co_name}"
        frame = frame.tb_next
    return site


__all__ = ["build_parser", "main", "entrypoint"]

HELP_TOKENS = frozenset({"-h", "--help", "--version"})

TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


class _TerminationSignal(BaseException):
    """SIGTERM/SIGHUP escape: a BaseException, for the same reason."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class UsageError(TgcliError):
    """Argument misuse; parser.error already put the detail on stderr."""

    code = "USAGE"


def _enable_verbose_diagnostics():
    configured = []
    for name in ("tgcli", "telethon"):
        logger = logging.getLogger(name)
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        configured.append((logger, logger.level, logger.propagate, handler))
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
    return configured


def _restore_diagnostics(configured) -> None:
    for logger, level, propagate, handler in configured:
        logger.removeHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate


def _apply_global_defaults(args) -> None:
    """Backfill global flags argparse suppressed on the subparser it matched.

    The default deadline (CONTRACT §1) is 60 s of wall time; long-running
    commands keep none — each command declares its own in `tgcli.registry`.
    """
    defaults = {
        "account": None,
        "json": False,
        "readonly": False,
        "timeout": registry.lookup(args).default_timeout(args),
        "verbose": False,
    }
    for name, default in defaults.items():
        if not hasattr(args, name):
            setattr(args, name, default)


@contextlib.contextmanager
def _honest_termination():
    """Let SIGTERM/SIGHUP journal the run, then die by the signal anyway.

    CONTRACT §6 promises one object per parsed command; a default-disposition
    kill appends none. Raising from the handler lets main's `finally` write the
    honest row, and `entrypoint` then restores the default disposition and
    re-raises so the shell still sees a signal death. Nothing else is done
    here: a killed run must not wait on cleanup that could hang.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def fire(signum, frame):
        raise _TerminationSignal(signum)

    previous = [(number, signal.signal(number, fire)) for number in TERMINATION_SIGNALS]
    try:
        yield
    finally:
        for number, handler in previous:
            signal.signal(number, handler)


@contextmanager
def _tolerate_hangup():
    """Let an error envelope fail to reach a reader that already hung up.

    The error arms are siblings of `except BrokenPipeError`, so without this
    a closed pipe would escape past the journal and leave the run recorded
    with its pre-failure codes.
    """
    try:
        yield
    except BrokenPipeError:
        _silence_stdout()


def _silence_stdout() -> None:
    """Point stdout at /dev/null so shutdown cannot re-raise a broken pipe."""
    try:
        fd = sys.stdout.fileno()
    except (OSError, ValueError):
        return
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, fd)
    os.close(devnull)


def _execute(args, spec: registry.Command, *, config=None) -> dict:
    """Run one prepared invocation, opening only the resources it needs."""
    if spec.needs == "none":
        return spec.run(args)
    cfg = config if config is not None else load_config()
    if spec.needs == "config":
        return spec.run(args, cfg)
    return _execute_network(args, cfg)


def _execute_network(args, config) -> dict:
    """Own account resolution, audit context, and one network invocation."""
    from tgcli import dispatch
    from tgcli.archive import fast_read

    account = resolve_account(config, args.account)
    args.account = account.alias
    if args.verbose:
        LOGGER.debug("resolved account=%s command=%s", account.alias, args.command)
    token = safety.set_audit_role(getattr(args, "session_role", None))
    try:
        with fast_read.use_config(config):
            network = dispatch.run_network(args, account)
            return deadline.run(network, args.timeout)
    finally:
        safety.reset_audit_role(token)


def _emit(args, spec: registry.Command, data) -> None:
    if spec.emit == "none":
        return
    if args.json:
        output.emit_json(data)
    else:
        output.emit_readable(data)


def _parse(
    parser: argparse.ArgumentParser, argv: list[str] | None
) -> argparse.Namespace | int:
    """Parse argv, or return the exit code of a run that never got a command.

    argparse prints help on stdout and exits 0 for `-h`, and it reaches `-h`
    from any grouped short option: the value `-hi` would otherwise be a silent
    no-op reported as success. Held-back help text reaches stdout only when an
    exact help or version token proves the caller asked for it.
    """
    tokens = sys.argv[1:] if argv is None else argv
    printed = io.StringIO()
    try:
        with output.redirect_stdout(printed):
            return parser.parse_args(tokens)
    except SystemExit as err:
        if err.code == 0 and HELP_TOKENS.intersection(tokens):
            sys.stdout.write(printed.getvalue())
            return 0
        if err.code == 0:
            with contextlib.suppress(SystemExit):
                parser.error(
                    "a value starting with '-' was read as options; pass the "
                    "flags first and such values after '--'"
                )
        return 1


def _error_json_line(err: TgcliError) -> str:
    payload = {
        "error": {
            "code": err.code,
            "message": mask_phones_in_text(str(err)),
            **err.details,
        }
    }
    return output._json_line(payload)


def run_parsed_json(
    args: argparse.Namespace,
    spec: registry.Command,
    parser: argparse.ArgumentParser,
    *,
    config=None,
) -> dict:
    """Direct `--json` execution for pre-parsed kept reads inside `tg-serve`."""
    _apply_global_defaults(args)
    pace.reset(getattr(args, "max_runtime", None))
    started = time.monotonic()
    exit_code = 1
    error_code = None
    error_site = error_type = None
    retry_after = None
    result_data: dict | None = None
    envelope: TgcliError | None = None
    stdout_text = ""
    err_buf = io.StringIO()
    with output.redirect_stderr(err_buf):
        try:
            with deadline.armed(args.timeout):
                preflight.prepare(parser, args, spec)
                data = _execute(args, spec, config=config)
            result_data = data
            stdout_text = output._json_line(data)
            exit_code = 0
        except SystemExit:
            error_code = "USAGE"
            exit_code = 1
            envelope = UsageError("invalid arguments")
        except PartialFailure as err:
            error_code = err.code
            exit_code = err.exit_code
            retry_after = err.cause.details.get("retry_after")
            stdout_text = output._json_line(err.data)
        except deadline.AlarmFired:
            envelope = CommandTimeoutError("invocation deadline exceeded")
            error_code = envelope.code
            exit_code = envelope.exit_code
        except TgcliError as err:
            error_code = err.code
            error_site = _error_site(err)
            exit_code = err.exit_code
            retry_after = err.details.get("retry_after")
            envelope = err
        except Exception as err:
            error_code = "RUNTIME"
            error_site, error_type = _error_site(err), type(err).__name__
            exit_code = 1
            envelope = TgcliError(str(err) or type(err).__name__)
        except BaseException as err:
            interrupted = isinstance(err, KeyboardInterrupt)
            error_code = "INTERRUPTED" if interrupted else "UNHANDLED"
            exit_code = 130 if interrupted else 1
            raise
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            if envelope is not None:
                line = _error_json_line(envelope)
                stdout_text = line
                err_buf.write(line)
            stop_reason = None
            if isinstance(result_data, dict):
                stop_reason = result_data.get("stop_reason")
            invocations.log_invocation(
                command=command_path(parser, args),
                account=args.account,
                role=getattr(args, "session_role", None),
                exit_code=exit_code,
                error=error_code,
                error_site=error_site,
                error_type=error_type,
                duration_ms=duration_ms,
                retry_after=retry_after,
                stop_reason=stop_reason,
            )
    return {"exit_code": exit_code, "stdout": stdout_text, "stderr": err_buf.getvalue()}


def main(
    argv: list[str] | None = None, *, parser: argparse.ArgumentParser | None = None
) -> int:
    """Run one invocation. `tg-serve` passes the parser it built once."""
    parser = parser or shared_tree()
    parsed = _parse(parser, argv)
    if isinstance(parsed, int):
        return parsed
    args = parsed
    spec = registry.lookup(args)
    _apply_global_defaults(args)

    pace.reset(getattr(args, "max_runtime", None))
    verbose_diagnostics = _enable_verbose_diagnostics() if args.verbose else []
    started = time.monotonic()
    exit_code = 1
    error_code = None
    error_site = error_type = None
    retry_after = None
    result_data: dict | None = None
    envelope: TgcliError | None = None
    try:
        with _honest_termination():
            with deadline.armed(args.timeout):
                preflight.prepare(parser, args, spec)
                data = _execute(args, spec)
            result_data = data
            _emit(args, spec, data)
            exit_code = 0
    except SystemExit:
        error_code = "USAGE"
        exit_code = 1
        if args.json:
            envelope = UsageError("invalid arguments")
    except BrokenPipeError:
        _silence_stdout()
        error_code = "BROKEN_PIPE"
        exit_code = 0
    except PartialFailure as err:
        error_code = err.code
        exit_code = err.exit_code
        retry_after = err.cause.details.get("retry_after")
        with _tolerate_hangup():
            if args.json:
                output.emit_json(err.data)
            else:
                output.emit_error(err, as_json=False)
    except deadline.AlarmFired:
        envelope = CommandTimeoutError("invocation deadline exceeded")
        error_code = envelope.code
        exit_code = envelope.exit_code
    except _TerminationSignal as err:
        error_code = "TERMINATED"
        exit_code = 128 + err.signum
        raise
    except TgcliError as err:
        error_code = err.code
        error_site = _error_site(err)
        exit_code = err.exit_code
        retry_after = err.details.get("retry_after")
        envelope = err
    except Exception as err:
        error_code = "RUNTIME"
        error_site, error_type = _error_site(err), type(err).__name__
        exit_code = 1
        if args.verbose:
            sys.stderr.write(mask_phones_in_text(traceback.format_exc()))
        envelope = TgcliError(str(err) or type(err).__name__)
    except BaseException as err:
        interrupted = isinstance(err, KeyboardInterrupt)
        error_code = "INTERRUPTED" if interrupted else "UNHANDLED"
        exit_code = 130 if interrupted else 1
        raise
    finally:
        duration_ms = int((time.monotonic() - started) * 1000)
        if args.verbose:
            LOGGER.debug(
                "completed command=%s exit_code=%s duration_ms=%s",
                args.command,
                exit_code,
                duration_ms,
            )
        if envelope is not None:
            with _tolerate_hangup():
                output.emit_error(envelope, as_json=args.json)
        stop_reason = None
        if isinstance(result_data, dict):
            stop_reason = result_data.get("stop_reason")
        invocations.log_invocation(
            command=command_path(parser, args),
            account=args.account,
            role=getattr(args, "session_role", None),
            exit_code=exit_code,
            error=error_code,
            error_site=error_site,
            error_type=error_type,
            duration_ms=duration_ms,
            retry_after=retry_after,
            stop_reason=stop_reason,
        )
        _restore_diagnostics(verbose_diagnostics)
    return exit_code


def _die_by_signal(signum: int) -> NoReturn:
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)
    sys.exit(128 + signum)


def entrypoint() -> None:
    try:
        exit_code = main()
    except BrokenPipeError:
        _silence_stdout()
        exit_code = 0
    except _TerminationSignal as err:
        _die_by_signal(err.signum)
    sys.exit(exit_code)
