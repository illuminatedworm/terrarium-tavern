"""Coalesce model deltas before publishing durable, ordered reader events."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager

from tavern.core.async_io import run_io

# Publish the first fragment immediately, then bound the delay on a quiet connection
# and the number of tiny deltas accumulated from an already buffered response.
PREVIEW_INTERVAL = 0.05
MAX_PENDING_DELTAS = 256


class TextStream:
    def __init__(self, publish: Callable[[str, bool], None]):
        self._publish = publish
        self._pending: list[str] = []
        self._first = True
        self._writing = asyncio.Lock()

    async def flush(self) -> None:
        """Preserve event order when a tool, search or response boundary arrives."""
        # A timer flush and the producer can overlap. Wait for the older transaction
        # even with no pending text so a tool or reset cannot overtake it.
        async with self._writing:
            if not self._pending:
                return
            text = "".join(self._pending)
            self._pending.clear()
            first, self._first = self._first, False
            await run_io(self._publish, text, first)

    @asynccontextmanager
    async def batches(
        self, *, wait_for_prose: bool = False
    ) -> AsyncIterator[Callable[[str], Awaitable[None]]]:
        self._first = True
        timer: asyncio.Task[None] | None = None

        async def flush_later() -> None:
            # At most one timer and one producer can wait on a contended writer.
            while self._pending:
                await asyncio.sleep(PREVIEW_INTERVAL)
                await self.flush()

        async def receive(text: str) -> None:
            nonlocal timer
            if not text:
                return
            self._pending.append(text)
            if self._first and wait_for_prose and not text.strip():
                return
            if self._first or len(self._pending) >= MAX_PENDING_DELTAS:
                await self.flush()
            elif timer is None or timer.done():
                timer = tasks.create_task(flush_later())

        # A failed write must stop the request. Never let a delayed write outlive
        # its response and append stale text after cancellation or a correction.
        try:
            async with asyncio.TaskGroup() as tasks:
                try:
                    yield receive
                finally:
                    if timer is not None:
                        timer.cancel()
            if not self._first:
                await self.flush()
        except ExceptionGroup as errors:
            if len(errors.exceptions) == 1:
                raise errors.exceptions[0] from None
            raise
        finally:
            self._pending.clear()

    async def collect(self, chunks: AsyncGenerator[str | None, None]) -> str:
        """Keep auxiliary activity, including received text from interrupted attempts."""
        parts = []
        async with aclosing(chunks), self.batches() as receive:
            try:
                async for chunk in chunks:
                    if chunk is None:
                        # WebSession emitted response_restarted before yielding None.
                        # Only the replacement answer belongs to the model trace.
                        parts.clear()
                        self._pending.clear()
                        self._first = True
                    elif chunk:
                        parts.append(chunk)
                        await receive(chunk)
            finally:
                await self.flush()
        return "".join(parts)
