"""A provisional story view; later model responses do not reset accepted prose."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from tavern.core.story_segments import SEPARATOR, text_length
from tavern.storage.stream_text import TextStream


class TurnPreview:
    def __init__(self, store, tid):
        self.store, self.tid, self.text = store, tid, ""
        self.breaks: list[int] = []

    @asynccontextmanager
    async def segment(self, enabled: bool) -> AsyncIterator[Callable[[str], None] | None]:
        if not enabled:
            yield None
            return

        async with TextStream(self._append).batches(wait_for_prose=True) as receive:
            yield receive

    def _append(self, text: str, new_segment: bool = False) -> None:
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
