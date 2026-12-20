"""Public conversation-oriented authoring API; all mutations check a revision."""

import json
from types import SimpleNamespace
from typing import Any, Literal

from anyio import from_thread
from fastapi import BackgroundTasks, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from tavern.character.editor_cache import follows_replies
from tavern.character.editor_context import EditorContext, cancel_pending_calls
from tavern.character.editor_guides import SKILL_ENTRIES, target_labels
from tavern.character.editor_personas import apply_persona_scope
from tavern.character.editor_runtime_config import editor_runtime_config
from tavern.character.editor_sandbox import test_card
from tavern.character.editor_tools import EditorTools, tool_definitions
from tavern.character.editor_view import reader_cards
from tavern.character.editor_worldbook import reject_worldbook
from tavern.core.errors import NotFound
from tavern.core.models import CardAuthorModelOptions, CardAuthorRequest


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Create(Body):
    title: str = Field(default="", max_length=100)


class Revision(Body):
    expected_revision: int = Field(ge=0)


class Title(Revision):
    title: str = Field(min_length=1, max_length=100)


class CacheFollow(Revision):
    mode: Literal["fixed", "auto", "manual"]
    interval: int = Field(ge=1, le=2**31 - 1, strict=True)
    offset: int = Field(ge=1, le=2**31 - 1, strict=True)
    reply_ref: str | None = Field(default=None, max_length=20, pattern=r"^H[1-9][0-9]*$")


class Reference(Revision):
    card_id: str
    document: dict[str, Any] | None = None
    expected_card_revision: int | None = Field(default=None, ge=0)


class Document(Revision):
    document: dict[str, Any]


class PersonaReference(Revision):
    persona_id: str
    expected_persona_version: int = Field(ge=0)


class WorldbookReference(Revision):
    worldbook_id: str
    expected_worldbook_revision: int | None = Field(default=None, ge=0)


class Save(Revision):
    mode: Literal["overwrite", "copy", "create"]
    operation_id: str = Field(min_length=1, max_length=100)


class PortraitChoice(Revision):
    file_ref: str | None = Field(pattern=r"^F[1-9]\d*$")


class Probe(Revision):
    index: int = Field(default=0, ge=0)
    samples: list[str] = Field(default_factory=list, max_length=10)


class Preview(CardAuthorModelOptions, Body):
    text: str = ""


def register_conversation_routes(app, editor):
    base = "/api/card-author/conversations"

    @app.get(base)
    def list_conversations():
        return editor.edits.conversations()

    @app.post(base)
    def create_conversation(payload: Create):
        return editor.edits.create_conversation(payload.title)

    @app.get(base + "/{wid}")
    def conversation(wid: str, reader: bool = False):
        return editor.workspace_store(reader).conversation(wid)

    @app.put(base + "/{wid}")
    def rename(wid: str, payload: Title, reader: bool = False):
        return editor.workspace_store(reader).title(wid, payload.title, payload.expected_revision)

    @app.put(base + "/{wid}/cache-follow")
    def save_cache_follow(wid: str, payload: CacheFollow, reader: bool = False):
        if not follows_replies(editor_runtime_config(editor.store, wid, {})):
            raise ValueError("当前制卡模型或缓存方式不支持按回复设置断点")
        return editor.workspace_store(reader).set_cache_follow(
            wid,
            payload.expected_revision,
            payload.mode,
            payload.interval,
            payload.offset,
            payload.reply_ref,
        )

    @app.delete(base + "/{wid}")
    def delete(wid: str, payload: Revision, background_tasks: BackgroundTasks):
        editor.edits.delete(wid, payload.expected_revision)
        background_tasks.add_task(editor.store.checkpoint_wal)
        return {"deleted": True}

    @app.post(base + "/{wid}/references")
    def attach(wid: str, payload: Reference, reader: bool = False):
        return editor.workspace_store(reader).attach(
            wid,
            payload.card_id,
            payload.expected_revision,
            payload.document,
            payload.expected_card_revision,
        )

    def check_upload(wid, expected_revision):
        with editor.store.connection() as db:
            editor.edits.check(db, wid, expected_revision, metadata_only=True)

    @app.post(base + "/{wid}/files")
    async def upload_file(
        wid: str, expected_revision: int = Form(...), file: UploadFile = File(...), reader: bool = False
    ):
        from tavern.character.editor_attachments import attach_file
        from tavern.character.editor_files import MAX_FILE_BYTES

        try:
            await run_in_threadpool(check_upload, wid, expected_revision)
            data = bytearray()
            while chunk := await file.read(1024 * 1024):
                data.extend(chunk)
                if len(data) > MAX_FILE_BYTES:
                    raise ValueError("文件超过 32 MiB，请先拆分。")
            # Image verification decodes the original pixels and can be
            # expensive. Keep it and the file publication off the SSE loop.
            return await run_in_threadpool(
                attach_file, editor.workspace_store(reader), wid, expected_revision, file.filename, data
            )
        finally:
            await file.close()

    @app.delete(base + "/{wid}/files/{ref}")
    def remove_file(wid: str, ref: str, payload: Revision, reader: bool = False):
        from tavern.character.editor_attachments import detach_file

        return detach_file(editor.workspace_store(reader), wid, payload.expected_revision, ref)

    @app.delete(base + "/{wid}/references/{ref}")
    def detach(wid: str, ref: str, payload: Revision, reader: bool = False):
        return editor.workspace_store(reader).remove_card(wid, ref, payload.expected_revision)

    @app.post(base + "/{wid}/persona-references")
    def attach_persona(wid: str, payload: PersonaReference, reader: bool = False):
        return editor.workspace_store(reader).attach_persona(
            wid, payload.persona_id, payload.expected_revision, payload.expected_persona_version
        )

    @app.post(base + "/{wid}/worldbook-references")
    def attach_worldbook(wid: str, payload: WorldbookReference, reader: bool = False):
        return editor.workspace_store(reader).attach_worldbook(
            wid, payload.worldbook_id, payload.expected_revision, payload.expected_worldbook_revision
        )

    @app.delete(base + "/{wid}/persona-references/{ref}")
    def detach_persona(wid: str, ref: str, payload: Revision, reader: bool = False):
        return editor.workspace_store(reader).detach_persona(wid, ref, payload.expected_revision)

    @app.put(base + "/{wid}/drafts/{ref}")
    def edit(wid: str, ref: str, payload: Document, reader: bool = False):
        return editor.workspace_store(reader).update_card(
            wid, ref, payload.document, payload.expected_revision
        )

    @app.post(base + "/{wid}/drafts/{ref}/save")
    def save(wid: str, ref: str, payload: Save, reader: bool = False):
        saved = editor.edits.save_card(
            wid, ref, payload.expected_revision, payload.mode, payload.operation_id
        )
        return editor.workspace_store(True).conversation(wid) if reader else saved

    @app.put(base + "/{wid}/drafts/{ref}/portrait")
    def set_portrait(wid: str, ref: str, payload: PortraitChoice, reader: bool = False):
        return editor.workspace_store(reader).set_portrait(
            wid, ref, payload.file_ref, payload.expected_revision
        )

    @app.get(base + "/{wid}/portraits/{digest}")
    def portrait(wid: str, digest: str):
        path = editor.edits.portrait(wid, digest)
        if not path.is_file():
            raise HTTPException(404, "头像文件不存在")
        return FileResponse(path, media_type="image/png")

    @app.post(base + "/{wid}/drafts/{ref}/undo")
    def undo(wid: str, ref: str, payload: Revision, reader: bool = False):
        return editor.workspace_store(reader).undo_card(wid, ref, payload.expected_revision)

    @app.post(base + "/{wid}/drafts/{ref}/reload")
    def reload(wid: str, ref: str, payload: Revision, reader: bool = False):
        return editor.workspace_store(reader).reload_card(wid, ref, payload.expected_revision)

    def probe_item(wid: str, ref: str, revision: int) -> dict:
        with editor.store.connection() as db:
            workspace = editor.edits.check(db, wid, revision)
            return editor.edits.item(workspace, ref)

    @app.post(base + "/{wid}/drafts/{ref}/test")
    async def test(wid: str, ref: str, payload: Probe):
        item = await run_in_threadpool(probe_item, wid, ref, payload.expected_revision)
        reject_worldbook(item, "开场，无法做本地开场验证")
        return await test_card(editor.store, item, payload.index, payload.samples)

    @app.post(base + "/{wid}/runs")
    def run(wid: str, payload: CardAuthorRequest):
        return from_thread.run_sync(editor.start, editor.accept(wid, payload, legacy=False))

    @app.delete(base + "/{wid}/progress")
    def discard(wid: str, payload: Revision, reader: bool = False):
        return editor.workspace_store(reader).discard(wid, payload.expected_revision)

    @app.get(base + "/{wid}/pending-drafts")
    def pending_drafts(wid: str):
        with editor.store.connection() as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM card_author_conversations WHERE id=?", (wid,)).fetchone():
                raise NotFound("制卡对话不存在")
            pending = editor.edits.pending_drafts(db, wid)
            if pending:
                editor.edits.source_status(db, pending["cards"])
                reader_cards(pending["cards"])
        return pending

    @app.get(base + "/{wid}/tools")
    def tools(wid: str):
        from tavern.web.cloud import WebSession

        cfg = editor_runtime_config(editor.store, wid, {})
        with editor.store.connection() as db:
            row = db.execute(
                """SELECT json_extract(p.payload,'$.web_fallback'),json_extract(r.request,'$.persona_access')
                FROM card_author_progress p JOIN card_edit_runs r ON r.id=p.run WHERE p.workspace=?""",
                (wid,),
            ).fetchone()
        return WebSession(
            cfg.card_author_config.web.mode,
            cfg,
            "card_author",
            failed=bool(row and row[0]),
        ).definitions(tool_definitions(row[1] if row and row[1] else "off", settings=cfg))

    @app.get(base + "/{wid}/context")
    def context(wid: str):
        with editor.store.connection() as db:
            row = db.execute(
                """SELECT revision,json_extract(payload,'$.state') AS state,
                EXISTS(SELECT 1 FROM card_author_progress WHERE workspace=c.id) AS pending,
                (SELECT json_group_array(json_object('card_ref',json_extract(value,'$.ref'),'text',json_extract(value,'$.brief')))
                 FROM json_each(c.payload,'$.cards') WHERE json_extract(value,'$.brief')!='') AS briefs
                FROM card_author_conversations c WHERE id=?""",
                (wid,),
            ).fetchone()
        if row is None:
            raise NotFound("制卡对话不存在")
        return {
            "revision": row["revision"],
            "state": json.loads(row["state"]),
            "pending": bool(row["pending"]),
            "confirmed_briefs": json.loads(row["briefs"]),
        }

    def preview_owner(wid, payload):
        options = payload.model_dump()
        request = options
        with editor.store.connection() as db:
            db.execute("BEGIN")
            # The working copy supplies the pending drafts. Preview does not
            # need the undo baseline or a second set of committed documents.
            pending = db.execute(
                "SELECT run,json_remove(payload,'$.base') AS payload FROM card_author_progress WHERE workspace=?",
                (wid,),
            ).fetchone()
            progress = json.loads(pending["payload"]) if pending else None
            workspace = editor.edits.load(db, wid, metadata_only=bool(progress))
            if progress:
                workspace["files"] = editor.edits.files(db, wid)
            history = editor.edits.messages(wid, db, files=workspace.get("files", []))
            saved = progress["context"] if progress else editor.edits.context(wid, db)
            if progress and not (payload.text.strip() or payload.skill):
                request = json.loads(
                    db.execute("SELECT request FROM card_edit_runs WHERE id=?", (pending["run"],)).fetchone()[
                        0
                    ]
                )
        working = (
            progress["working"] if progress else {"cards": workspace["cards"], "state": workspace["state"]}
        )
        owner = SimpleNamespace(
            store=editor.store,
            edits=editor.edits,
            wid=wid,
            rid="preview",
            legacy=False,
            cache_follow=workspace["cache_follow"],
            files=workspace.get("files", []),
            working=working,
            cfg=editor_runtime_config(editor.store, wid, options),
            current_refs=progress.get("current_refs", []) if progress else [],
            pending_calls=progress.get("pending_calls") if progress else None,
            trace=progress.get("trace", []) if progress else [],
            persona_changes=progress.get("persona_changes", {}) if progress else {},
            request=request,
            reads={},
        )
        from tavern.web.cloud import WebSession

        owner.definitions = WebSession(
            owner.cfg.card_author_config.web.mode,
            owner.cfg,
            "card_author",
            failed=bool(progress and progress.get("web_fallback")),
        ).definitions(tool_definitions(request.get("persona_access", "off"), settings=owner.cfg))
        if payload.text.strip() or payload.skill:
            sequence = history[-1]["seq"] + 1 if history else 1
            owner.current_refs.append(f"H{sequence}")
            apply_persona_scope(owner, steering=bool(progress))
            if progress:
                cancel_pending_calls(owner, saved)
            labels = target_labels(editor.edits, working["cards"], payload.target_refs, payload.skill)
            text = payload.text if payload.text.strip() else SKILL_ENTRIES[payload.skill][0]
            history.append(
                {
                    "seq": sequence,
                    "role": "user",
                    "ref": f"H{sequence}",
                    "content": text,
                    "skill": payload.skill,
                    "target_labels": labels,
                    "attachments": [f for f in workspace.get("files", []) if not f.get("message_ref")],
                }
            )
        owner.context = EditorContext(saved, owner, history=history)
        owner.tools = EditorTools(owner)
        return owner

    @app.post(base + "/{wid}/stats")
    def stats(wid: str, payload: Preview):
        owner = preview_owner(wid, payload)
        owner.context.prepare()
        usage, cache_usage = editor.edits.conversation_usage(wid)
        return {
            **owner.context.request_stats(owner.context.last_usage),
            "usage": usage,
            "cache_usage": cache_usage,
            "cache_breakpoint": owner.context.cache_breakpoint,
        }

    @app.post(base + "/{wid}/preview")
    def preview(wid: str, payload: Preview):
        owner = preview_owner(wid, payload)
        messages = owner.context.prepare()
        from tavern.character.editor_attachments import file_metadata
        from tavern.character.editor_images import IMAGE_REFS
        from tavern.core.message_adapter import WIRE_FIELDS, adapt_messages, adapter_snapshot

        messages = [
            {
                **{k: v for k, v in message.items() if k in WIRE_FIELDS},
                **(
                    {
                        "attachments": file_metadata(
                            [f for f in owner.files if f["ref"] in message[IMAGE_REFS]]
                        )
                    }
                    if message.get(IMAGE_REFS)
                    else {}
                ),
            }
            for message in adapt_messages(messages, owner.cfg)[0]
        ]
        tools = owner.context.request_tools()
        return {
            "messages": messages,
            "adapter_revision": adapter_snapshot(owner.cfg)["revision"],
            "tools": tools,
            "context_usage": owner.context.last_usage,
            "context_limit": owner.cfg.context_tokens,
            "preview_only": True,
            **owner.context.image_stats(),
            "note": "只读预览；图片仅展示引用、格式和尺寸，发送副本移除附带的卡片数据和图片元数据。预览不执行工具。",
        }
