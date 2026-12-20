"""Independent Card Author service and durable, explicitly resumed operations."""

import asyncio
import json
import time

import httpx

from tavern.character.card_author_store import EditorStore
from tavern.character.editor_config import SYSTEM as SYSTEM
from tavern.character.editor_guides import SKILL_ENTRIES, target_labels
from tavern.character.editor_run import EditorRun, PendingWrite
from tavern.character.editor_runtime_config import editor_runtime_config
from tavern.core.async_io import run_io
from tavern.core.models import CardAuthorRequest
from tavern.core.provider import make_provider, require_model_connection
from tavern.storage.store import Conflict, dump, uid


class CardAuthorService:
    def __init__(self, store):
        self.store, self.edits = store, EditorStore(store)
        self._reader = EditorStore(store, reader=True)
        self.tasks = {}
        self.provider_factory = None
        self.web_transport = None

    def workspace_store(self, reader: bool) -> EditorStore:
        """Select the response projection without changing shared request state."""
        return self._reader if reader else self.edits

    async def close(self):
        await asyncio.gather(*(self.cancel(rid) for rid in list(self.tasks)), return_exceptions=True)

    def submit(self, wid, request, *, legacy=True):
        return self.start(self.accept(wid, request, legacy=legacy))

    def accept(
        self, wid: str, request: CardAuthorRequest, *, legacy: bool = True
    ) -> tuple[dict, EditorRun | None]:
        rid = uid()
        payload = request.model_dump()
        payload["_legacy"] = legacy
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT id FROM card_edit_runs WHERE workspace=? AND operation=?", (wid, request.operation_id)
            ).fetchone()
            if prior:
                return self.edits.run(prior[0]), None
            workspace = self.edits.check(db, wid, request.expected_revision, idle=False)
            if db.execute(
                "SELECT 1 FROM card_edit_runs WHERE workspace=? AND status IN ('queued','running')", (wid,)
            ).fetchone():
                raise Conflict("当前已有运行中的编辑任务")
            pending = db.execute(
                "SELECT run,payload FROM card_author_progress WHERE workspace=?", (wid,)
            ).fetchone()
            progress = None
            if request.resume_run_id:
                if not pending or pending[0] != request.resume_run_id:
                    raise Conflict("只能继续当前对话最新的未完成进度")
                progress = json.loads(pending[1])
                payload["_input_ref"] = progress["current_refs"][-1]
                available = progress["working"]["cards"]
                if not request.text.strip() and not request.skill:
                    prior_request = json.loads(
                        db.execute("SELECT request FROM card_edit_runs WHERE id=?", (pending[0],)).fetchone()[
                            0
                        ]
                    )
                    # A blank resume cannot widen an existing grant. Old tasks
                    # predate the access selector and need an explicit supplement.
                    payload["persona_access"] = prior_request.get("persona_access", "off")
                    if progress.get("persona_changes") and payload["persona_access"] == "off":
                        raise ValueError("旧任务有待存用户角色，请补充要求并选择本轮角色库权限。")
                    for key in ("target_refs", "skill", "adapt"):
                        if key in prior_request:
                            payload[key] = prior_request[key]
            elif pending:
                raise Conflict("请先继续或丢弃本轮未完成进度")
            elif not request.text.strip() and not request.skill:
                raise ValueError("请输入制卡要求")
            else:
                available = workspace["cards"]
            if request.text.strip() or request.skill:
                targets = target_labels(self.edits, available, request.target_refs, request.skill)
                payload["target_refs"] = [c["ref"] for c in targets]
                payload["_target_labels"] = targets
                if not request.text.strip():
                    payload["text"] = SKILL_ENTRIES[request.skill][0]
            cfg = editor_runtime_config(self.store, wid, payload)
            if not self.provider_factory:
                require_model_connection(cfg)
            now = time.time()
            if payload["text"].strip():
                payload["_input_ref"] = self.edits.message(db, wid, "user", payload["text"], rid)
                payload["_file_refs"] = []
                for file in workspace.get("files", []):
                    if not file.get("message_ref"):
                        file["message_ref"] = payload["_input_ref"]
                        payload["_file_refs"].append(file["ref"])
            if payload.get("_file_refs"):
                self.edits.write(db, workspace, increment=False)
            db.execute(
                "INSERT INTO card_edit_runs(id,workspace,operation,request,status,created) VALUES (?,?,?,?,'queued',?)",
                (rid, wid, request.operation_id, dump(payload), now),
            )
            db.execute("UPDATE card_author_conversations SET updated=? WHERE id=?", (time.time(), wid))
        # A queued task can be stopped before its coroutine runs. Persist its
        # baseline now so shutdown/immediate cancellation remains resumable.
        try:
            owner = EditorRun(self, rid, workspace, cfg, payload, progress)
            owner.save()
        except Exception as error:
            self.edits.stop_run(rid, "error", str(error))
            raise
        return self.edits.run(rid), owner

    def start(self, accepted: tuple[dict, EditorRun | None]) -> dict:
        result, owner = accepted
        if owner is None:
            return result
        rid = result["id"]
        task = asyncio.create_task(self.run(rid, owner))
        self.tasks[rid] = task

        def finished(done):
            self.tasks.pop(rid, None)
            # Host shutdown can cancel a queued task before run() starts.
            # Its own cancellation handler cannot then release the workspace.
            if done.cancelled():
                self.edits.stop_run(rid, "cancelled", "已停止，可继续或丢弃本轮")

        task.add_done_callback(finished)
        return result

    async def cancel(self, rid):
        if rid not in self.tasks:
            # The request worker may have admitted the run just before start().
            await run_io(self.edits.stop_run, rid, "cancelled", "已停止，可继续或丢弃本轮")
        task = self.tasks.get(rid)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return await asyncio.to_thread(self.edits.run, rid)

    async def run(self, rid, owner):
        provider = None
        try:
            if not await run_io(self.store.begin_run, "card_edit_runs", rid):
                return

            def capture_request(payload):
                stats = owner.context.image_stats()
                self.edits.event(
                    rid,
                    "provider_request",
                    {
                        **payload,
                        **stats,
                        "image_payloads_omitted": bool(stats["image_count"]),
                    },
                )

            provider = (
                self.provider_factory()
                if self.provider_factory
                else await make_provider(owner.cfg, lambda payload: run_io(capture_request, payload))
            )
            await owner.run(provider)
        except asyncio.CancelledError:
            await run_io(self.edits.stop_run, rid, "cancelled", "已停止，未提交进度保留，可继续或丢弃")
        except Exception as error:
            # Transport timeouts/disconnects can stringify to "", which would
            # leave the failed run without any visible reason.
            detail = str(error) or f"运行中断（{type(error).__name__}），本轮进度已保留"
            if (
                isinstance(error, httpx.HTTPStatusError)
                and error.response.status_code in (400, 413, 415, 422)
                and owner
                and owner.context.image_stats()["image_count"]
            ):
                detail += "\n请求包含图片，请确认所选模型支持图片输入，并符合服务商的尺寸与请求大小限制。原图与本轮进度已保留。"
            await run_io(
                self.edits.stop_run, rid, "pending" if isinstance(error, PendingWrite) else "error", detail
            )
        finally:
            if provider:
                await provider.close()
