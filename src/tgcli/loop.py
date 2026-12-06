"""Where a synchronous command step runs its coroutine.

A `tg` process runs each one with `asyncio.run`: a fresh loop per step. `tg-serve`
keeps one Telegram client connected across many commands, and a Telethon client
belongs to the loop it connected on, so the server points `run` at its own
long-lived loop instead.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import threading
from collections.abc import Coroutine, Generator
from typing import Any

_loop: asyncio.AbstractEventLoop | None = None


class CancelToken:
    """Thread-safe cancellation handle for one invocation on the shared loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._future: concurrent.futures.Future[Any] | None = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def bind(self, future: concurrent.futures.Future[Any]) -> bool:
        with self._lock:
            if self._cancelled:
                future.cancel()
                return False
            self._future = future
            return True

    def clear(self, future: concurrent.futures.Future[Any]) -> None:
        with self._lock:
            if self._future is future:
                self._future = None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            future = self._future
        if future is not None:
            future.cancel()


_cancel_var: contextvars.ContextVar[CancelToken | None] = contextvars.ContextVar(
    "tgcli_loop_cancel", default=None
)


@contextlib.contextmanager
def cancellable() -> Generator[CancelToken]:
    """Bind a per-request CancelToken to the current context."""
    token = CancelToken()
    reset = _cancel_var.set(token)
    try:
        yield token
    finally:
        _cancel_var.reset(reset)


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run `coro` to completion and return its result."""
    if _loop is None:
        return asyncio.run(coro)
    target_loop = _loop
    token = _cancel_var.get()
    if token is not None and token.cancelled:
        coro.close()
        raise KeyboardInterrupt
    ctx = contextvars.copy_context()
    future: concurrent.futures.Future[T] = concurrent.futures.Future()
    started: list[asyncio.Task[T]] = []

    def _schedule() -> None:
        if future.cancelled():
            coro.close()
            return
        task = target_loop.create_task(coro, context=ctx)
        started.append(task)

        def _finish(done_task: asyncio.Task[T]) -> None:
            if future.done():
                return
            if done_task.cancelled():
                future.cancel()
            elif (exc := done_task.exception()) is not None:
                future.set_exception(exc)
            else:
                future.set_result(done_task.result())

        task.add_done_callback(_finish)
        future.add_done_callback(
            lambda fut: (
                target_loop.call_soon_threadsafe(task.cancel)
                if fut.cancelled() and not task.done() and not target_loop.is_closed()
                else None
            )
        )

    if token is not None and not token.bind(future):
        coro.close()
        raise KeyboardInterrupt
    target_loop.call_soon_threadsafe(_schedule)

    async def _drain() -> None:
        if started:
            for task in started:
                if not task.done():
                    task.cancel()
            await asyncio.wait(started)

    try:
        return future.result()
    except concurrent.futures.CancelledError:
        future.cancel()
        asyncio.run_coroutine_threadsafe(_drain(), target_loop).result()
        if token is not None and token.cancelled:
            raise KeyboardInterrupt from None
        raise
    except BaseException:
        future.cancel()
        asyncio.run_coroutine_threadsafe(_drain(), target_loop).result()
        raise
    finally:
        if token is not None:
            token.clear(future)


@contextlib.contextmanager
def running_on(loop: asyncio.AbstractEventLoop) -> Generator[None]:
    """Route every `run` to `loop`, which another thread keeps running."""
    global _loop
    previous, _loop = _loop, loop
    try:
        yield
    finally:
        _loop = previous
