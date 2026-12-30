"""Revision-checked, resumable context maintenance without story/tool side effects."""

import asyncio
import copy
import json
import time
from typing import Literal

from pydantic import BaseModel, Field

from tavern.conversation.compaction import compact_once, completed_context, rebuild
from tavern.core.async_io import run_commit, run_io, start_queued
from tavern.core.cache_policy import fingerprint
from tavern.core.context_usage import context_overflow
from tavern.core.errors import NotFound
from tavern.core.message_adapter import adapter_snapshot, bind_adapter
from tavern.core.provider import make_provider
from tavern.scripting.request_context import response_origin
from tavern.storage.store import Conflict, dump, uid
from tavern.storage.story_cache import story_cache_window
from tavern.story.compaction import rebuild_local
from tavern.story.context import compile_window, load_trace
from tavern.story.state import story_state
from tavern.story.tools import tool_definitions


class ContextOperationRequest(BaseModel):
    operation_id: str = Field(min_length=1, max_length=100)
    expected_revision: int = Field(ge=0)
    kind: Literal["enable_compact", "compact", "enable_local"]


def _settings_identity(settings):
    # The effective text-tool format is already part of response_origin.
    # An inactive experiment must not invalidate an unrelated pending operation.
    return fingerprint(
        [
            settings.model_dump(exclude={"openai_text_tools"}),
            adapter_snapshot(settings),
            response_origin(settings),
        ]
    )


class ContextOperations:
    def __init__(self, store):
        self.store, self.tasks = store, {}
        self.provider_factory = None
        with store.connection() as db:
            db.execute(
                "UPDATE context_operations SET status='interrupted' WHERE status IN ('queued','running')"
            )

    def get(self, operation_id, *, private=False):
        with self.store.connection() as db:
            row = db.execute("SELECT * FROM context_operations WHERE id=?", (operation_id,)).fetchone()
        if row is None:
            raise NotFound("上下文操作不存在")
        value = dict(row)
        payload = json.loads(value.pop("payload"))
        value.update(
            progress=payload.get("progress", {}),
            usage=payload.get("usage", []),
            compacted=payload.get("compacted", False),
            converted=payload.get("converted", False),
        )
        if private:
            value["payload"] = payload
        return value

    def latest(self, sid):
        with self.store.connection() as db:
            row = db.execute(
                """SELECT o.id,o.session,o.operation,o.kind,o.status,o.expected_revision,o.error,o.created,
                    json_extract(o.payload,'$.progress') AS progress,json_extract(o.payload,'$.usage') AS usage,
                    json_extract(o.payload,'$.compacted') AS compacted,json_extract(o.payload,'$.converted') AS converted
                FROM sessions s LEFT JOIN context_operations o ON o.id=(
                    SELECT id FROM context_operations WHERE session=s.id ORDER BY created DESC,rowid DESC LIMIT 1)
                WHERE s.id=?""",
                (sid,),
            ).fetchone()
        if row is None:
            raise NotFound("会话不存在")
        if row["id"] is None:
            return None
        return {
            **dict(row),
            "progress": json.loads(row["progress"] or "{}"),
            "usage": json.loads(row["usage"] or "[]"),
            "compacted": bool(row["compacted"]),
            "converted": bool(row["converted"]),
        }

    def _settings(self, sid):
        return bind_adapter(self.store.session_settings(sid).for_role("story"), self.store, "story", sid)

    def start(self, sid, request):
        return self.launch(self.accept(sid, request))

    def accept(self, sid: str, request: ContextOperationRequest) -> tuple[dict, bool]:
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute(
                "SELECT head,channel_origin,context_strategy,revision FROM sessions WHERE id=?", (sid,)
            ).fetchone()
            if session is None:
                raise NotFound("会话不存在")
            if session["channel_origin"] != "chatgpt":
                raise ValueError("此操作仅适用于 OpenAI 官方渠道的对话")
            previous = db.execute(
                "SELECT id,kind,expected_revision FROM context_operations WHERE session=? AND operation=?",
                (sid, request.operation_id),
            ).fetchone()
            if previous:
                if (
                    previous["kind"] != request.kind
                    or previous["expected_revision"] != request.expected_revision
                ):
                    raise Conflict("相同操作 ID 不能用于不同上下文请求")
                return self.get(previous["id"]), False
            from tavern.storage.endings import writable

            writable(db, sid)
            if request.kind == "compact" and session["context_strategy"] != "openai_compact":
                raise ValueError("请先切换为云端 compact 模式")
            if not session["head"]:
                raise ValueError("当前对话没有可整理的历史")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("此对话已有上下文操作")
            if session["revision"] != request.expected_revision:
                raise Conflict("会话已改变，请刷新后重试")
            # Persist the identity before queueing so a restart before the first
            # request can still check the original settings on resume.
            payload = {"head": session["head"], "source_settings": _settings_identity(self._settings(sid))}
            oid = uid()
            db.execute(
                "INSERT INTO context_operations(id,session,operation,kind,status,expected_revision,payload,created) VALUES (?,?,?,?,?,?,?,?)",
                (
                    oid,
                    sid,
                    request.operation_id,
                    request.kind,
                    "queued",
                    request.expected_revision,
                    dump(payload),
                    time.time(),
                ),
            )
            db.execute("UPDATE sessions SET opening_locked=1 WHERE id=? AND opening_locked=0", (sid,))
        return self.get(oid), True

    def _stop_queued(self, oid: str, *, owner: asyncio.Task | None = None) -> None:
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # A newer resume can own this ID by the time the old transport
            # has closed and this worker acquires its writer lock.
            if owner is not None and self.tasks.get(oid) is not owner:
                return
            db.execute(
                "UPDATE context_operations SET status='cancelled',error=? WHERE id=? AND status='queued'",
                ("整理已取消，原上下文保持不变", oid),
            )

    def launch(self, accepted: tuple[dict, bool]) -> dict:
        operation, created = accepted
        if not created:
            return operation
        oid = operation["id"]

        def finished(task):
            # A failed attempt can be resumed while its provider is closing.
            # Its callback must never retire the new task under the same ID.
            if self.tasks.get(oid) is not task:
                return
            del self.tasks[oid]

        task = start_queued(lambda: self.run(oid), lambda: self._stop_queued(oid, owner=task))
        self.tasks[oid] = task
        task.add_done_callback(finished)
        return operation

    def save(self, sid, oid, payload, *, status="running", error=None, cache=None):
        with self.store.connection() as db:
            db.execute(
                "UPDATE context_operations SET payload=?,status=?,error=? WHERE id=?",
                (dump(payload), status, error, oid),
            )
            if cache is not None:
                window, usage = cache
                self.store.story_cache.record(db, sid, oid, window, usage)
            if status != "running":
                self.store.story_cache.finish(db, sid, oid, status)

    async def run(self, oid):
        op = await run_io(self.get, oid, private=True)
        if op["status"] != "queued":
            return  # A stop can reach SQLite between admission and registration.
        payload = op["payload"]
        provider = None
        sid = op["session"]
        try:
            session = await run_io(self.store.session, sid, view="preview")
            if session["revision"] != op["expected_revision"] or session["head"] != payload["head"]:
                raise Conflict("历史已改变，不能继续旧的上下文操作；请重新发起")
            source_settings = payload.get("source_settings")
            if source_settings is None:
                raise Conflict("无法核对旧整理记录的原始设置，请重新发起整理")
            settings = await run_io(self._settings, sid)
            if _settings_identity(settings) != source_settings:
                raise Conflict("整理设置或官方连接与原记录不匹配，请重新发起整理")
            strategy = "new_context" if op["kind"] == "enable_local" else "openai_compact"
            if op["kind"] != "compact" and session["context_strategy"] == strategy:
                await run_commit(self.save, sid, oid, payload, status="completed")
                return
            snapshot = copy.deepcopy(session["snapshot"])
            state = story_state(snapshot)
            window = story_cache_window(snapshot, settings.context_strategy)
            await run_io(self.store.story_cache.begin, sid, oid, settings, snapshot, resume=oid)
            settings.context_strategy = strategy
            source = {**session, "context_strategy": strategy}
            if op["kind"] != "compact":
                # Both directions derive fresh state from the same durable
                # originals. Old opaque state and handoff are not inputs.
                previous = state.pop("compaction", None)
                # Only whether server compaction had happened carries over: it
                # is the evidence that the originals need a handoff on return.
                payload.setdefault("source_compacted", bool(previous and previous.get("items")))
                state.pop("compact_replay", None)
            document = (snapshot.get("content") or {}).get("document", session["card_data"]["document"])
            tools = tool_definitions(source, settings.story_config, settings=settings)

            compiled = await run_io(
                compile_window,
                document,
                source,
                session["messages"],
                snapshot,
                "",
                settings,
                tools,
                trace=await run_io(load_trace, self.store, sid, session["messages"]),
                replay_all=op["kind"] != "compact",
            )
            if strategy == "openai_compact":
                compiled = completed_context(compiled)
            await run_io(self.save, sid, oid, payload)

            def capture_usage(usage):
                usages = [*payload.get("usage", []), usage]
                self.save(sid, oid, {**payload, "usage": usages}, cache=(window, usage))
                payload["usage"] = usages

            class LazyProvider:
                async def chat_complete(_, *args, **kwargs):
                    nonlocal provider
                    if provider is None:
                        provider = (
                            self.provider_factory(settings)
                            if self.provider_factory
                            else await make_provider(settings)
                        )
                        provider.failed_usage_capture = lambda event: run_io(capture_usage, event["usage"])
                    response = await provider.chat_complete(*args, **kwargs)
                    await run_io(capture_usage, response.usage or {})
                    return response

                def __getattr__(_, name):
                    if provider is None:
                        raise AttributeError(name)
                    return getattr(provider, name)

            lazy_provider = LazyProvider()

            async def save_progress(value):
                payload["replay"] = value
                payload["progress"] = {key: value[key] for key in ("batches", "processed", "total")}
                await run_io(self.save, sid, oid, payload)

            if op["kind"] == "enable_local":
                replay = await rebuild_local(
                    compiled,
                    settings,
                    lazy_provider,
                    session["messages"],
                    progress=payload.get("replay"),
                    save=save_progress,
                    compacted=payload["source_compacted"],
                )
                state["handoff"] = {**replay["handoff"], "revision": state["handoff"]["revision"] + 1}
                state["window"] = {
                    "id": uid(),
                    "number": state["window"]["number"] + 1,
                    "start": replay["history_start"],
                    "replay_history": True,
                }
                payload["converted"] = bool(replay["batches"])
            elif (
                compiled["compact_requires_rebuild"]
                or op["kind"] == "enable_compact"
                or payload.get("replay")
            ):
                # Manual re-compaction can start from the existing checkpoint,
                # but rebuilding from originals is required on identity changes.
                checkpoint, replay = await rebuild(
                    compiled,
                    settings,
                    lazy_provider,
                    progress=payload.get("replay"),
                    save=save_progress,
                    force=op["kind"] == "compact",
                )
                state["compaction"] = checkpoint
                payload["compacted"] = any(i.get("type") == "compaction" for i in checkpoint["items"])
                payload["converted"] = bool(replay["batches"])
            elif op["kind"] == "compact":
                try:
                    checkpoint, _ = await compact_once(compiled, settings, lazy_provider)
                except Exception as error:
                    if not context_overflow(error):
                        raise
                    # The old checkpoint plus plaintext tail may itself be too
                    # large. Replay originals at whole-exchange boundaries,
                    # keeping successful batches resumable just like rebuilds.
                    checkpoint, _ = await rebuild(
                        compiled, settings, lazy_provider, save=save_progress, force=True
                    )
                if checkpoint:
                    state["compaction"] = checkpoint
                payload["compacted"] = bool(
                    checkpoint and any(item.get("type") == "compaction" for item in checkpoint["items"])
                )
                payload["converted"] = True

            def commit():
                with self.store.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    current_settings = self._settings(sid)
                    if _settings_identity(current_settings) != source_settings:
                        raise Conflict("整理期间设置或官方连接已改变，请重新发起整理")
                    updated = db.execute(
                        "UPDATE sessions SET context_strategy=?,revision=revision+1 WHERE id=? AND revision=? AND head=?",
                        (strategy, session["id"], op["expected_revision"], payload["head"]),
                    )
                    if updated.rowcount != 1:
                        raise Conflict("整理期间对话已改变，未覆盖当前状态")
                    db.execute(
                        "UPDATE messages SET snapshot=json_set(snapshot,'$.story',json(?)) WHERE session=? AND id=?",
                        (dump(state), session["id"], payload["head"]),
                    )
                    completed = {k: v for k, v in payload.items() if k != "replay"}
                    db.execute(
                        "UPDATE context_operations SET status='completed',payload=?,error=NULL WHERE id=?",
                        (dump(completed), oid),
                    )
                    self.store.story_cache.finish(
                        db,
                        sid,
                        oid,
                        "committed",
                        snapshot=snapshot,
                        strategy=strategy,
                        keep_segment=op["kind"] == "compact" and not payload["compacted"],
                    )

            await run_commit(commit)
        except asyncio.CancelledError:
            await run_io(
                self.save, sid, oid, payload, status="cancelled", error="整理已取消，原上下文保持不变"
            )
        except Exception as error:
            await run_io(self.save, sid, oid, payload, status="error", error=str(error))
        finally:
            if provider is not None:
                await provider.close()

    async def cancel(self, oid):
        if oid not in self.tasks:
            await run_io(self._stop_queued, oid)
        if oid in self.tasks:
            self.tasks[oid].cancel()
            await asyncio.gather(self.tasks[oid], return_exceptions=True)
        return await asyncio.to_thread(self.get, oid)

    def resume(self, oid):
        return self.launch(self.accept_resume(oid))

    def accept_resume(self, oid: str) -> tuple[dict, bool]:
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            op = db.execute("SELECT session,status FROM context_operations WHERE id=?", (oid,)).fetchone()
            if op is None:
                raise NotFound("上下文操作不存在")
            from tavern.storage.endings import writable

            writable(db, op["session"])
            if op["status"] not in ("error", "cancelled", "interrupted"):
                raise Conflict("此操作不可恢复")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (op["session"],),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')",
                (op["session"],),
            ).fetchone():
                raise Conflict("此对话已有上下文操作")
            db.execute("UPDATE context_operations SET status='queued',error=NULL WHERE id=?", (oid,))
        return self.get(oid), True

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
