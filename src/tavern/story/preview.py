"""A provisional story view; later model responses do not reset accepted prose."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from tavern.core.story_segments import SEPARATOR, text_length

# The SSE endpoint checks for new events every 150 ms. Publish the first visible text
# immediately, then combine nearby deltas without waiting for another network read.
PREVIEW_INTERVAL = 0.05
MAX_PENDING_DELTAS = 256


class TurnPreview:
    def __init__(self, store, tid):
        self.store, self.tid, self.text = store, tid, ""
        self.breaks: list[int] = []

    @asynccontextmanager
    async def segment(self, enabled: bool) -> AsyncIterator[Callable[[str], None] | None]:
        if not enabled:
            yield None
            return

        started = False
        pending: list[str] = []
        timer: asyncio.Task[None] | None = None

        def flush() -> None:
            nonlocal started
            if pending:
                self._append("".join(pending), new_segment=not started)
                pending.clear()
                started = True

        async def flush_later() -> None:
            await asyncio.sleep(PREVIEW_INTERVAL)
            flush()

        def receive(text: str) -> None:
            nonlocal timer
            if not text:
                return
            pending.append(text)
            if not started and not text.strip():
                return
            # A buffered HTTP response can yield many deltas in one loop tick.
            if not started or len(pending) >= MAX_PENDING_DELTAS:
                flush()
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
        except ExceptionGroup as errors:
            if len(errors.exceptions) == 1:
                raise errors.exceptions[0] from None
            raise
        if started:
            flush()

    def _append(self, text: str, *, new_segment: bool = False) -> None:
        breaks = None
        if new_segment and self.text:
            breaks = [*self.breaks, text_length(self.text)]
            text = SEPARATOR + text
        self.store.write_turn_draft(self.tid, text, breaks=breaks)
        self.text += text
        if breaks is not None:
            self.breaks = breaks

    def replace(self, text: str, *, breaks=()) -> None:
        breaks = list(breaks)
        if not self.text and text and not breaks and not self.breaks:
            self._append(text)
            return
        if text != self.text or breaks != self.breaks:
            self.store.write_turn_draft(self.tid, text, replace=True, breaks=breaks)
            self.text = text
            self.breaks = breaks
