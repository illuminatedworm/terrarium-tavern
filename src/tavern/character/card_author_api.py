from anyio import from_thread
from fastapi import BackgroundTasks, Query, Request
from starlette.concurrency import run_in_threadpool

from tavern.application.event_stream import event_response
from tavern.core.models import (
    CardAuthorCreate,
    CardAuthorRequest,
    CardAuthorRevision,
    CardAuthorSave,
    ContentEdit,
)


def register_editor_routes(app, editor):
    from tavern.character.editor_api import register_conversation_routes

    register_conversation_routes(app, editor)

    @app.get("/api/card-edits")
    def orphan_edits():
        with editor.store.connection() as db:
            return [
                dict(row)
                for row in db.execute("""SELECT w.id,w.created,
                json_extract(a.value,'$.card') AS card, json_extract(a.value,'$.source.name') AS name
                FROM card_author_conversations w JOIN json_each(w.payload,'$.cards') a
                LEFT JOIN cards c ON c.id=json_extract(a.value,'$.card')
                WHERE json_array_length(w.payload,'$.cards')=1
                    AND json_extract(a.value,'$.card') IS NOT NULL AND c.id IS NULL ORDER BY w.created DESC""")
            ]

    @app.get("/api/cards/{cid}/edits")
    def list_edits(cid: str):
        return editor.edits.list(cid)

    @app.post("/api/cards/{cid}/edits")
    def create(cid: str, payload: CardAuthorCreate):
        return editor.edits.create(cid, payload.document, payload.expected_revision)

    @app.get("/api/card-edits/{wid}")
    def get(wid: str):
        return editor.edits.get(wid)

    @app.post("/api/card-edits/{wid}/new-context")
    def new_context(wid: str, payload: CardAuthorRevision):
        return editor.edits.new_context(wid, payload.expected_revision)

    @app.put("/api/card-edits/{wid}")
    def update(wid: str, payload: ContentEdit):
        if payload.expected_revision is None:
            raise ValueError("缺少草稿版本")
        return editor.edits.update(wid, payload.document, payload.expected_revision)

    @app.delete("/api/card-edits/{wid}")
    def discard(wid: str, payload: CardAuthorRevision, background_tasks: BackgroundTasks):
        editor.edits.delete(wid, payload.expected_revision)
        background_tasks.add_task(editor.store.checkpoint_wal)
        return {"deleted": True}

    @app.post("/api/card-edits/{wid}/undo")
    def undo(wid: str, payload: CardAuthorRevision):
        return editor.edits.undo(wid, payload.expected_revision)

    @app.post("/api/card-edits/{wid}/reload")
    def reload(wid: str, payload: CardAuthorRevision):
        return editor.edits.reload(wid, payload.expected_revision)

    @app.post("/api/card-edits/{wid}/save")
    def save(wid: str, payload: CardAuthorSave):
        return editor.edits.save(wid, payload.expected_revision, payload.mode, payload.operation_id)

    @app.post("/api/card-edits/{wid}/runs")
    def submit(wid: str, payload: CardAuthorRequest):
        return from_thread.run_sync(editor.start, editor.accept(wid, payload))

    @app.get("/api/card-edit-runs/{rid}")
    def get_run(rid: str):
        return editor.edits.run(rid)

    @app.post("/api/card-edit-runs/{rid}/cancel")
    async def cancel(rid: str):
        return await editor.cancel(rid)

    @app.get("/api/card-edit-runs/{rid}/activity")
    def activity(rid: str, after: int = Query(0, ge=0), reader: bool = False):
        editor.edits.stream_state(rid)
        return editor.edits.activity(rid, after, reader=reader)

    @app.get("/api/card-edit-runs/{rid}/events")
    async def events(rid: str, request: Request, after: int = Query(0, ge=0), reader: bool = False):
        run = await run_in_threadpool(editor.edits.stream_state, rid)

        def read(cursor: int):
            active = editor.edits.stream_state(rid)["status"] in ("queued", "running")
            batch = editor.edits.events(rid, cursor, reader=reader)
            if not reader and any(e["kind"] == "context_stats" for e in batch):
                _, usage = editor.edits.conversation_usage(run["workspace"])
                for event in batch:
                    if event["kind"] == "context_stats":
                        event["payload"]["cache_usage"] = usage
            return active, batch

        return event_response(editor.store, rid, request, after, read)
