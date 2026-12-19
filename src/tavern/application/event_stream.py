"""Wake local SSE readers after commit. SQLite cursors also cover reconnects and external writers."""

import asyncio
from collections.abc import Callable

from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from tavern.storage.store import Store, dump


def event_response(
    store: Store, key: str, request: Request, after: int, read: Callable[[int], tuple[bool, list[dict]]]
) -> StreamingResponse:
    async def stream():
        cursor = max(after, int(request.headers.get("last-event-id", "0")))
        with store.watch_events(key) as changed:
            while True:
                # Clear before the read. A commit during the query or while yielding a
                # batch leaves the signal set, even if the batch was initially empty.
                changed.clear()
                active, batch = await run_in_threadpool(read, cursor)
                for event in batch:
                    cursor = event["seq"]
                    yield f"id: {cursor}\ndata: {dump(event)}\n\n"
                if len(batch) < 200 and not active:
                    yield "event: end\ndata: {}\n\n"
                    return
                if await request.is_disconnected():
                    return
                if len(batch) < 200:
                    try:
                        async with asyncio.timeout(1):
                            await changed.wait()
                    except TimeoutError:
                        # Another process cannot notify this loop. Replay from the
                        # durable cursor even when the local publisher is silent.
                        continue

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
