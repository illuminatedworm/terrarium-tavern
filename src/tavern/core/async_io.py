"""Keep blocking work off the server loop and settle in-flight writes before cancellation."""

import asyncio
import inspect
import threading
from collections.abc import Callable
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")


# Keep the stop signal on the actual writer thread. Notifications scheduled by a
# commit can carry context variables back to the loop and start unrelated media jobs.
_commit = threading.local()


def check_commit() -> None:
    """Abort a terminal transaction if stop arrived while waiting for its writer lock."""
    stop = getattr(_commit, "stop", None)
    if stop is not None and stop.is_set():
        raise asyncio.CancelledError


async def _join(
    task: asyncio.Task[T], stop: threading.Event | None = None
) -> tuple[T, asyncio.CancelledError | None]:
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if stop is not None:
                stop.set()
            cancelled = error
    return task.result(), cancelled


async def run_commit(operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """A terminal write can still roll back before COMMIT. Once committed it wins."""
    stop = threading.Event()

    def write():
        _commit.stop = stop
        try:
            return operation(*args, **kwargs)
        finally:
            del _commit.stop

    result, _ = await _join(asyncio.create_task(asyncio.to_thread(write)), stop)
    return result


async def settled_call(
    operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> tuple[T, asyncio.CancelledError | None]:
    """A cancelled await cannot stop a worker's transaction. Join even on repeated stops.

    Callers such as metering must install the returned sequence before propagating cancellation.
    """
    return await _join(asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs)))


async def run_io(operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    result, cancelled = await settled_call(operation, *args, **kwargs)
    if cancelled is not None:
        raise cancelled
    return result


async def call_hook(callback: Callable[P, T], *args: P.args, **kwargs: P.kwargs):
    """Transport hooks may be synchronous observers or ordered async sinks."""
    result = callback(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result
