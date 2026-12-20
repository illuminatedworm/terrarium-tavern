"""Revision-checked controls for story context maintenance."""

import asyncio
from typing import Literal

from tavern.application.context_operations import ContextOperationRequest
from tavern.core.async_io import settled_call
from tavern.core.errors import NotFound


def register_context_routes(app, store, context_operations):
    # A resume reuses its operation ID. Close the gap between committing a
    # queued row and registering its task before another stop/resume can run.
    registering = asyncio.Lock()

    async def schedule(accept, *args):
        async with registering:
            accepted, cancelled = await settled_call(accept, *args)
            operation = context_operations.launch(accepted)
            if cancelled is not None:
                raise cancelled
            return operation

    @app.get("/api/sessions/{sid}/context-operation")
    def context_operation(sid: str):
        return context_operations.latest(sid)

    @app.post("/api/sessions/{sid}/context-operations", status_code=202)
    async def start_context_operation(sid: str, request: ContextOperationRequest):
        return await schedule(context_operations.accept, sid, request)

    def check_owner(sid: str, oid: str) -> None:
        with store.connection() as db:
            row = db.execute("SELECT session FROM context_operations WHERE id=?", (oid,)).fetchone()
        if row is None:
            raise NotFound("上下文操作不存在")
        if row["session"] != sid:
            raise ValueError("上下文操作不属于此对话")

    @app.post("/api/sessions/{sid}/context-operations/{oid}/{action}")
    async def change_context_operation(sid: str, oid: str, action: Literal["cancel", "resume"]):
        await asyncio.to_thread(check_owner, sid, oid)
        if action == "resume":
            return await schedule(context_operations.accept_resume, oid)
        if oid not in context_operations.tasks:
            async with registering:
                return await context_operations.cancel(oid)
        return await context_operations.cancel(oid)

    @app.put("/api/sessions/{sid}/compact-auto")
    def compact_auto(sid: str, edit: dict, changes_only: bool = False):
        session = store.model_session(sid)
        if session["channel_origin"] != "chatgpt" or type(edit.get("enabled")) is not bool:
            raise ValueError("自动压缩仅适用于官方渠道，请提供有效开关")
        return store.update_session(
            sid, edit.get("expected_revision"), compact_auto=edit["enabled"], changes_only=changes_only
        )
