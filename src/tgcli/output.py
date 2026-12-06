"""The only module allowed to write to stdout and stderr."""

import contextlib
import json
import sys
import threading
from collections.abc import Generator
from typing import IO

from tgcli.errors import TgcliError
from tgcli.formatting import mask_phones_in_text

_SENTINEL = object()
_STREAMS_LOCK = threading.Lock()
_STREAMS_DEPTH = 0
_ORIG_STREAMS: tuple[IO[str], IO[str], IO[str]] | None = None


class _ThreadLocalStream:
    """Proxy for a standard stream whose target can be scoped per thread."""

    def __init__(self, fallback: IO[str]) -> None:
        self._fallback = fallback
        self._local = threading.local()

    def _current(self) -> IO[str]:
        return getattr(self._local, "stream", self._fallback)

    def __getattr__(self, name: str):
        return getattr(self._current(), name)


@contextlib.contextmanager
def thread_local_streams() -> Generator[None]:
    """Install thread-local proxies on sys.stdout/stderr/stdin."""
    global _STREAMS_DEPTH, _ORIG_STREAMS
    with _STREAMS_LOCK:
        if _STREAMS_DEPTH == 0:
            orig_out, orig_err, orig_in = sys.stdout, sys.stderr, sys.stdin
            _ORIG_STREAMS = (orig_out, orig_err, orig_in)
            if not isinstance(orig_out, _ThreadLocalStream):
                sys.stdout = _ThreadLocalStream(orig_out)  # type: ignore[assignment]
            if not isinstance(orig_err, _ThreadLocalStream):
                sys.stderr = _ThreadLocalStream(orig_err)  # type: ignore[assignment]
            if not isinstance(orig_in, _ThreadLocalStream):
                sys.stdin = _ThreadLocalStream(orig_in)  # type: ignore[assignment]
        _STREAMS_DEPTH += 1
    try:
        yield
    finally:
        with _STREAMS_LOCK:
            _STREAMS_DEPTH -= 1
            if _STREAMS_DEPTH == 0 and _ORIG_STREAMS is not None:
                sys.stdout, sys.stderr, sys.stdin = _ORIG_STREAMS
                _ORIG_STREAMS = None


@contextlib.contextmanager
def _redirect(attr: str, stream: IO[str]) -> Generator[None]:
    current = getattr(sys, attr)
    if isinstance(current, _ThreadLocalStream):
        previous = getattr(current._local, "stream", _SENTINEL)
        current._local.stream = stream
        try:
            yield
        finally:
            if previous is _SENTINEL:
                delattr(current._local, "stream")
            else:
                current._local.stream = previous
        return
    setattr(sys, attr, stream)
    try:
        yield
    finally:
        setattr(sys, attr, current)


def redirect_stdout(stream: IO[str]) -> contextlib.AbstractContextManager[None]:
    return _redirect("stdout", stream)


def redirect_stderr(stream: IO[str]) -> contextlib.AbstractContextManager[None]:
    return _redirect("stderr", stream)


def redirect_stdin(stream: IO[str]) -> contextlib.AbstractContextManager[None]:
    return _redirect("stdin", stream)


_CONTROLS = dict.fromkeys(
    [*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0)],
    None,
)

_NOTE_CONTROLS = {k: v for k, v in _CONTROLS.items() if k != 0x0A}


_JSON_CONTROL_ESCAPES = {code: f"\\u{code:04x}" for code in range(0x7F, 0xA0)}


def _json_line(data) -> str:
    text = json.dumps(data, ensure_ascii=False, default=str)
    return text.translate(_JSON_CONTROL_ESCAPES) + "\n"


def sanitize(text: str) -> str:
    """Drop C0/C1 control characters from Telegram-controlled text."""
    return text.translate(_CONTROLS)


def emit_json(data) -> None:
    encoder = json.JSONEncoder(ensure_ascii=False, default=str)
    chunks = [
        chunk.translate(_JSON_CONTROL_ESCAPES) for chunk in encoder.iterencode(data)
    ]
    sys.stdout.writelines(chunks)
    sys.stdout.write("\n")
    sys.stdout.flush()


def emit_readable(data) -> None:
    """The same document as `--json`, indented for a person to read."""
    text = json.dumps(data, ensure_ascii=False, default=str, indent=2)
    sys.stdout.write(text.translate(_JSON_CONTROL_ESCAPES) + "\n")
    sys.stdout.flush()


def note(message: str) -> None:
    cleaned = mask_phones_in_text(message).translate(_NOTE_CONTROLS)
    sys.stderr.write(cleaned + "\n")


def emit_error(err: TgcliError, *, as_json: bool) -> None:
    message = mask_phones_in_text(str(err))
    if as_json:
        payload = {"error": {"code": err.code, "message": message, **err.details}}
        line = _json_line(payload)
        sys.stdout.write(line)
        sys.stdout.flush()
        sys.stderr.write(line)
    else:
        note(f"error: {sanitize(message)}")
