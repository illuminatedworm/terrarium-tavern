"""Advisor API and reconnectable event observation."""

from anyio import from_thread
from fastapi import BackgroundTasks, Query, Request
from starlette.concurrency import run_in_threadpool

from tavern.advisor.presentation import exchange_trace, preview_view
from tavern.advisor.runtime import AdvisorRevisionRequest, ConsultationRequest, OptionsRequest
from tavern.application.event_stream import event_response
from tavern.core.errors import NotFound


def register_routes(app, advisor):
    @app.get("/api/sessions/{sid}/advisor")
    def read(sid: str, reader: bool = False, after: int = Query(0, ge=0)):
        return advisor.public(sid, reader=reader, after=after)

    @app.get("/api/sessions/{sid}/advisor/exchanges/{seq}/trace")
    def trace(sid: str, seq: int):
        with advisor.store.connection() as db:
            return exchange_trace(db, sid, seq)

    @app.patch("/api/sessions/{sid}/advisor/options")
    def options(sid: str, payload: OptionsRequest, reader: bool = False, after: int = Query(0, ge=0)):
        return advisor.options(sid, payload, reader=reader, after=after)

    @app.get("/api/sessions/{sid}/advisor/preview")
    def preview(sid: str, reader: bool = False, image_authorization: str | None = None):
        value = advisor.preview(sid, local_estimate=True, image_authorization=image_authorization)
        return preview_view(value) if reader else value

    @app.get("/api/sessions/{sid}/advisor/stats")
    def stats(sid: str, image_authorization: str | None = None):
        preview = advisor.preview(sid, stats_only=True, image_authorization=image_authorization)
        return {key: preview[key] for key in ("context_usage", "context_limit", "image_share")}

    @app.post("/api/sessions/{sid}/advisor/runs")
    def submit(sid: str, payload: ConsultationRequest):
        # FastAPI runs sync handlers in a worker. Schedule only the accepted
        # task on the application loop, even if the SSE observer disconnects.
        return from_thread.run_sync(advisor.start, advisor.accept(sid, payload))

    @app.post("/api/sessions/{sid}/advisor/discard")
    def discard(sid: str, payload: AdvisorRevisionRequest, reader: bool = False, after: int = Query(0, ge=0)):
        advisor.data.discard(sid, payload.expected_revision)
        return advisor.public(sid, reader=reader, after=after)

    @app.post("/api/sessions/{sid}/advisor/clear")
    def clear(
        sid: str, payload: AdvisorRevisionRequest, background_tasks: BackgroundTasks, reader: bool = False
    ):
        advisor.data.clear(sid, payload.expected_revision)
        background_tasks.add_task(advisor.store.checkpoint_wal)
        return advisor.public(sid, reader=reader)

    @app.get("/api/advisor-runs/{rid}")
    def run(rid: str):
        return advisor.data.run(rid)

    @app.post("/api/advisor-runs/{rid}/cancel")
    async def cancel(rid: str):
        return await advisor.cancel(rid)

    @app.get("/api/advisor-runs/{rid}/events")
    async def events(rid: str, request: Request, after: int = Query(0, ge=0), reader: bool = False):
        await run_in_threadpool(advisor.data.run_status, rid)

        def read(cursor: int):
            try:
                active = advisor.data.run_status(rid) in ("queued", "running")
            except NotFound:
                active = False  # Another tab may have cleared the consultation.
            return active, advisor.data.events(rid, cursor, reader=reader)

        return event_response(advisor.store, rid, request, after, read)
