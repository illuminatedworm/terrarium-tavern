"""User-visible handoff/notes and explicit recovery from a full window."""

from typing import Literal

from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field, model_validator

from tavern.conversation.cache_breakpoint import breakpoint_reason, effective_message_id
from tavern.core.history_refs import message_positions
from tavern.core.tokens import count_text
from tavern.media.config import SPECS as MEDIA_SPECS
from tavern.novel.tools import MAIN_SPECS
from tavern.scripting.protocols import tool_spec
from tavern.storage.endings import change, writable
from tavern.storage.store import Conflict, dump
from tavern.story.activity import compact, message_items, part_page, turn_items
from tavern.story.ending import EndingEdit
from tavern.story.handoff import render_text, require_coverage
from tavern.story.state import note_view, rollover, rollover_start, story_state
from tavern.story.tools import RESULT_FIELDS, SPECS, result_field, tool_definitions
from tavern.story.visuals import message_visuals


class ContextRollover(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)
    keep_recent: int = Field(
        default=2,
        ge=0,
        le=12,
        description="Recent story messages to retain, 0–12 inclusive, default 2; expands to whole exchanges.",
    )


class ActivityQuery(BaseModel):
    message_ids: list[str] = Field(min_length=1, max_length=100)


class ToolSettings(BaseModel):
    expected_revision: int = Field(ge=0)
    disabled_tools: list[str] = Field(max_length=len(SPECS))
    tool_result_options: dict[str, dict[str, bool]] | None = None
    unicode_story: bool | None = Field(default=None, strict=True)


class PlotEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)
    enabled: bool | None = None
    content: str | None = Field(default=None, max_length=64000)

    @model_validator(mode="after")
    def require_change(self):
        if self.enabled is None and self.content is None:
            raise ValueError("请提供剧情规划开关或正文")
        return self


def register_story_routes(app, store, context_operations=None):
    @app.put("/api/sessions/{sid}/channel-origin")
    def classify_legacy(sid: str, edit: dict, changes_only: bool = False):
        from tavern.core.channels import CHANNELS

        if edit.get("channel_origin") not in CHANNELS:
            raise ValueError("未知渠道")
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            result = db.execute(
                "UPDATE sessions SET channel_origin=?,revision=revision+1 WHERE id=? AND revision=? AND channel_origin IS NULL",
                (edit["channel_origin"], sid, edit.get("expected_revision")),
            )
            if result.rowcount != 1:
                raise Conflict("渠道归属已经确定或会话已改变，不能跨渠道修改")
        return store.session_controls(sid) if changes_only else store.session(sid)

    @app.get("/api/sessions/{sid}/story/tools")
    def list_tools(sid: str, update_variables: bool = False, allow_content_edit: bool = False):
        document = store.settings_document()
        session = store.session_controls(sid, settings_document=document)
        settings = store.session_settings(session, document=document).for_role("story")
        active = tool_definitions(session, settings.story_config, settings=settings)
        defined_tools = {tool_spec(t)["name"] for t in active}
        # Authorization only affects UI execution indicators, never the catalog.
        turn_permissions = {"patch_state": update_variables, "revise_content": allow_content_edit}
        definitions = tool_definitions(session, settings.story_config, settings=settings, catalog=True)
        edit_capabilities = {
            "character": "revise_content" in defined_tools and allow_content_edit,
            "lore_update_remove": "revise_content" in defined_tools and allow_content_edit,
            "lore_add": "revise_content" in defined_tools and allow_content_edit,
        }
        return {
            "tools": [
                {
                    **tool,
                    "enabled": (
                        tool["name"] in defined_tools
                        if tool["name"] in MEDIA_SPECS or tool["name"] == "roll_dice"
                        else True
                        if tool["name"] in {"begin_story", "write_story", "read_lore_full"}
                        else session["plot_enabled"]
                        if tool["name"] == "write_plot"
                        else session["novel_enabled"]
                        if tool["name"] in MAIN_SPECS
                        else tool["name"] not in session["disabled_tools"]
                    ),
                    **({"controlled_by": "plot_enabled"} if tool["name"] == "write_plot" else {}),
                    **({"controlled_by": "calculate"} if tool["name"] == "roll_dice" else {}),
                    **({"controlled_by": "media"} if tool["name"] in MEDIA_SPECS else {}),
                    **({"controlled_by": "lore_preview"} if tool["name"] == "read_lore_full" else {}),
                    **(
                        {"controlled_by": "story_protocol"}
                        if tool["name"] in {"begin_story", "write_story"}
                        else {}
                    ),
                    **({"controlled_by": "novel_enabled"} if tool["name"] in MAIN_SPECS else {}),
                    "available": tool["name"] in defined_tools and turn_permissions.get(tool["name"], True),
                    **({"edit_capabilities": edit_capabilities} if tool["name"] == "revise_content" else {}),
                    "result_options": {
                        key: result_field(session, tool["name"], key)
                        for key in RESULT_FIELDS.get(tool["name"], {})
                    },
                }
                for tool in map(tool_spec, definitions)
            ]
        }

    @app.put("/api/sessions/{sid}/story/tools")
    def save_tools(sid: str, edit: ToolSettings, changes_only: bool = False):
        if "write_story" in edit.disabled_tools:
            raise ValueError("write_story 是正文交付工具，不能关闭")
        if set(edit.disabled_tools) - set(SPECS):
            raise ValueError("未知的剧情工具")
        if "write_plot" in edit.disabled_tools:
            raise ValueError("write_plot 由剧情规划开关统一控制，请在记忆面板调整")
        if "roll_dice" in edit.disabled_tools:
            raise ValueError("roll_dice 由“运算与掷骰”开关统一控制")
        if "begin_story" in edit.disabled_tools:
            raise ValueError("begin_story 是本轮开写工具，不能关闭")
        if "read_lore_full" in edit.disabled_tools:
            raise ValueError("read_lore_full 用于展开世界书预览，始终启用")
        if set(edit.disabled_tools) & MAIN_SPECS.keys():
            raise ValueError("资料调查工具由「调查」页的总开关统一控制")
        if set(edit.disabled_tools) & MEDIA_SPECS.keys():
            raise ValueError("媒体工具由会话设置的配音与生图开关统一控制")
        options = edit.tool_result_options
        if any(
            name not in RESULT_FIELDS or set(fields) - set(RESULT_FIELDS[name])
            for name, fields in (options or {}).items()
        ):
            raise ValueError("未知的工具返回选项")
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("请先完成或取消上下文整理")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            writable(db, sid)
            result = db.execute(
                "UPDATE sessions SET disabled_tools=?,tool_result_options=coalesce(?,tool_result_options),"
                "unicode_story=COALESCE(?,unicode_story),revision=revision+1 "
                "WHERE id=? AND revision=?",
                (
                    dump(sorted(set(edit.disabled_tools))),
                    dump(options) if options is not None else None,
                    edit.unicode_story,
                    sid,
                    edit.expected_revision,
                ),
            )
            if result.rowcount != 1:
                raise Conflict("会话已改变，请刷新后重试")
        if changes_only:
            return {
                "id": sid,
                "revision": edit.expected_revision + 1,
                "disabled_tools": sorted(set(edit.disabled_tools)),
                **({"unicode_story": edit.unicode_story} if edit.unicode_story is not None else {}),
                **({"tool_result_options": options} if options is not None else {}),
            }
        return store.session(sid)

    @app.post("/api/sessions/{sid}/story/activity")
    def dialogue_activity(sid: str, query: ActivityQuery):
        groups = message_items(store, sid, query.message_ids, with_details=False)
        return {"messages": {mid: compact(items) for mid, items in groups.items()}}

    @app.post("/api/sessions/{sid}/story/visuals")
    def dialogue_visuals(sid: str, query: ActivityQuery):
        return {"messages": message_visuals(store, sid, query.message_ids)}

    @app.get("/api/sessions/{sid}/story/messages/{mid}/activity/{activity_id}")
    def dialogue_activity_part(
        sid: str,
        mid: str,
        activity_id: str,
        part: Literal["arguments", "result", "content"],
        offset: int = Query(0, ge=0),
    ):
        items = message_items(store, sid, [mid])[mid]
        return part_page(items, activity_id, part, offset)

    @app.get("/api/sessions/{sid}/story/turns/{tid}/activity")
    def pending_activity(sid: str, tid: str):
        return {"items": turn_items(store, sid, tid, summary=True)}

    @app.get("/api/sessions/{sid}/story/turns/{tid}/activity/{activity_id}")
    def pending_activity_part(
        sid: str,
        tid: str,
        activity_id: str,
        part: Literal["arguments", "result", "content"],
        offset: int = Query(0, ge=0),
    ):
        return part_page(turn_items(store, sid, tid), activity_id, part, offset)

    @app.get("/api/sessions/{sid}/story")
    def story_details(sid: str):
        session = store.story_outline(sid)
        state = story_state(session["snapshot"])
        tools = store.settings_document().story.tools
        positions = message_positions(session["messages"]) if state["notes"] else {}
        return {
            "window": {k: v for k, v in state["window"].items() if k != "id"},
            "pressure_ratio": tools.pressure_ratio,
            "context_strategy": session["context_strategy"],
            "channel_origin": session["channel_origin"],
            "compact_auto": session["compact_auto"],
            "context_operation": context_operations.latest(sid),
            "handoff": {"text": render_text(state["handoff"], session["messages"])},
            "plot_enabled": session["plot_enabled"],
            "plot": state["plot"],
            "plot_tokens": tools.plot_tokens,
            "notes": [
                note_view(n, session["messages"], positions=positions) for n in state["notes"].values()
            ],
            "history_messages": len(session["messages"]),
        }

    @app.put("/api/sessions/{sid}/story/ending")
    def edit_ending(sid: str, edit: EndingEdit):
        return change(store, sid, edit)

    @app.put("/api/sessions/{sid}/story/plot")
    def edit_plot(sid: str, edit: PlotEdit, changes_only: bool = False):
        session = store.story_outline(sid)
        snapshot = session["snapshot"]
        if edit.content is not None:
            if not session["head"]:
                raise ValueError("空白故事尚无可保存规划的剧情节点；可以先开启功能，再发送一条消息")
            settings = store.session_settings(session, require_origin=False).for_role("story")
            content = edit.content if edit.content.strip() else ""
            if count_text(content, settings) > settings.story_config.plot_tokens:
                raise ValueError("剧情规划超过配置的 token 上限")
            state = story_state(snapshot)
            state["plot"] = {"text": content, "revision": state["plot"]["revision"] + 1}
        enabled = session["plot_enabled"] if edit.enabled is None else edit.enabled
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("请先完成或取消上下文整理")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            writable(db, sid)
            if session["revision"] != edit.expected_revision:
                raise Conflict("会话已改变，请刷新后重试；未提交的规划仍可保留")
            result = db.execute(
                "UPDATE sessions SET plot_enabled=?,revision=revision+1 WHERE id=? AND revision=?",
                (int(enabled), sid, edit.expected_revision),
            )
            if result.rowcount != 1:
                raise Conflict("会话已改变，请刷新后重试；未提交的规划仍可保留")
            if edit.content is not None:
                db.execute(
                    "UPDATE messages SET snapshot=json_set(snapshot,'$.story',json(?)) WHERE id=? AND session=?",
                    (dump(state), session["head"], sid),
                )
        if changes_only:
            return {
                "id": sid,
                "revision": edit.expected_revision + 1,
                "plot_enabled": enabled,
                **({"plot": state["plot"]} if edit.content is not None else {}),
            }
        return store.session(sid)

    @app.post("/api/sessions/{sid}/story/new-context")
    def new_context(sid: str, request: ContextRollover, changes_only: bool = False):
        session = store.story_outline(sid)
        if not session["head"]:
            raise ValueError("空白故事还没有可换窗的剧情节点；请先发送一条消息")
        if session["context_strategy"] == "openai_compact":
            raise ValueError("云端 compact 模式不使用 handoff；请先切回本地换窗")
        snapshot = session["snapshot"]
        state = story_state(snapshot)
        history = session["messages"]
        require_coverage(state["handoff"], history, rollover_start(state, history, request.keep_recent))
        rollover(state, history, None, request.keep_recent)
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("请先完成或取消上下文整理")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            writable(db, sid)
            result = db.execute(
                "UPDATE sessions SET revision=revision+1 WHERE id=? AND revision=?",
                (sid, request.expected_revision),
            )
            if result.rowcount != 1 or request.expected_revision != session["revision"]:
                raise Conflict("会话已改变，请刷新后重试")
            db.execute(
                "UPDATE messages SET snapshot=json_set(snapshot,'$.story',json(?)) WHERE id=? AND session=?",
                (dump(state), session["head"], sid),
            )
            store.story_cache.reset(db, sid)
        if changes_only:
            effective = effective_message_id(session)
            return {
                "id": sid,
                "revision": request.expected_revision + 1,
                "window": state["window"],
                "cache_breakpoint_effective_id": effective,
                "cache_breakpoint_reason": breakpoint_reason(session, effective),
            }
        return store.session(sid)
