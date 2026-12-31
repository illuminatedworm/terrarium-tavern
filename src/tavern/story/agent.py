"""One model, one bounded native tool loop, model-controlled window rollover."""

import asyncio
import copy
import json
import sys
import time
from itertools import islice
from typing import Never

import jsonpatch
import jsonpointer

from tavern.character.cards import card_view, lore_entries, lore_title
from tavern.chatgpt import API_ROOT
from tavern.conversation.cache_breakpoint import model_messages
from tavern.conversation.context import macros, wrap_lorebook
from tavern.conversation.regeneration import reply_for_regeneration
from tavern.conversation.variable_rules import collect_variable_rules
from tavern.core.async_io import call_hook, run_io, settled_call
from tavern.core.cache_policy import fingerprint
from tavern.core.context_usage import exceeds
from tavern.core.history_refs import message_ref
from tavern.core.kemini import TOOL_NAME
from tavern.core.message_adapter import provider_messages
from tavern.core.model_view import ModelView
from tavern.core.provider import make_provider
from tavern.core.story_segments import MAX_SEGMENTS, SEPARATOR, text_length
from tavern.media.tools import MediaDraft
from tavern.scripting.calculation import ROLL_TOOLS
from tavern.scripting.kemini import split_auxiliary
from tavern.scripting.lore import merge_script_lore, sync_runtime_lore
from tavern.scripting.native_response import completion_message, message_digest
from tavern.scripting.protocols import tool_spec
from tavern.scripting.request_context import ProviderRequestContext, response_origin
from tavern.storage.story_cache import story_cache_window
from tavern.story.activity import novel_report_item, observe_report_dispatch
from tavern.story.config import MAX_BATCH_CALLS
from tavern.story.content import lore_references
from tavern.story.content_history import CONTENT_TOOLS_VERSION, content_history, retired_content_call
from tavern.story.context import compile_window, load_trace
from tavern.story.delivery import (
    LEGACY_TURN_TOOLS,
    RETIRED_DELIVERIES,
    StoryFormat,
    committed_story,
    decode_story_text,
    direct_story_records,
    plain_story_parts,
    project_rejected_kemini_notes,
)
from tavern.story.ending import prepare_writing
from tavern.story.ending import receive as receive_ending
from tavern.story.lore import LoreReplay, inject_lore, lore_match, retain_lore
from tavern.story.lore_records import freeze_admissions, publish_input_ready
from tavern.story.preview import TurnPreview
from tavern.story.protocol import ToolError, TurnError, encoded, failed, success
from tavern.story.recovery import PROGRESS_VERSION, saved_story_format
from tavern.story.state import story_state
from tavern.story.tools import AgentTools, tool_definitions
from tavern.story.visibility import context_messages


class StoryAgent:
    def __init__(
        self,
        store,
        tid,
        document,
        session,
        history,
        snapshot,
        request,
        script,
        settings,
        user_message,
        retrieval,
        progress=None,
        *,
        output_id: str,
        script_mirror=None,
        novel=None,
        story_format: StoryFormat = "plain",
    ):
        self.store, self.tid, self.document = store, tid, document
        self.novel, self.novel_operation = novel, ""
        self.novel_status: tuple[str, str | None, bool] | None = None
        self.session = {**session, "messages": history}
        self.history, self.snapshot, self.request, self.script = history, snapshot, request, script
        self.regenerate_reply = reply_for_regeneration(request, session)
        self.settings, self.user_message, self.lane = settings, user_message, retrieval
        self.output_id = output_id
        self.source_history = history + [user_message]
        self.state = story_state(snapshot)
        self.epilogue = self.state.get("ending", {}).get("active", False)
        self.discussion = self.epilogue and request.mode == "send" and not user_message["raw"].strip()
        self.ending_only = (progress or {}).get("ending_only", False)
        self.reviewing_ending = request.write_ending and prepare_writing(
            session["snapshot"]["story"]["ending"], self.state["ending"], progress, player=request.ooc
        )
        self.exiting = set()
        if not progress and script_mirror and script_mirror.get("loreModified"):
            # Initialization callbacks precede the model. Merge their authored
            # changes before freezing rules and constructing the model view.
            self.apply_script_lore(script_mirror["lore"], script_mirror, include_existing=True)
            document = self.document
        self.lore_replay = LoreReplay.for_branch(history, snapshot, load_trace(store, session["id"], history))
        self.continuation, self.new_trace = [], []
        self.story_format = saved_story_format(progress) if progress is not None else story_format
        # A saved opening (including an unexecuted, already accepted call)
        # keeps its staged contract even if the experiment was enabled later.
        staged = bool(
            progress
            and (
                progress.get("awaiting_story")
                or progress["version"] < 14
                or any(
                    call["function"]["name"] == "begin_story"
                    for row in progress["new_trace"]
                    for call in row["message"].get("tool_calls", ())
                )
            )
        )
        self.definitions = tool_definitions(
            session,
            settings.story_config,
            settings=settings,
            story_format=self.story_format,
            staged_delivery=staged,
        )
        self.direct_story = any(t.get("name") == "write_story" for t in self.definitions)
        self.tools = AgentTools(self, replay_speech_voice=(progress or {}).get("replay_speech_voice", False))
        # Tool exchanges survive turns/windows. Their short document handles
        # must keep the same meaning after document reorder or a new provider.
        initial_view = {"document": document, "state": snapshot["state"]}
        self.model_view = ModelView(initial_view, references=self.state.setdefault("model_references", {}))
        self.rolled, self.retrieval_query = False, ""
        self.must_rollover = False
        self.lore_result_metadata = {}
        self.patch_state_done = False
        # Keep macro values and rule edits stable across tools, rollovers and
        # failed-request resumes. The next turn takes a fresh rule snapshot.
        self.variable_rules = (
            copy.deepcopy(progress["variable_rules"])
            if progress is not None and "variable_rules" in progress
            else collect_variable_rules(
                document, session["persona"], snapshot["state"], snapshot.get("scopes")
            )
            if request.update_variables
            else None
        )
        self.resumed = progress is not None
        self.story = copy.deepcopy((progress or {}).get("story"))
        if self.story is not None:
            self.story.setdefault("breaks", [])
            self.source_history.append(
                {
                    "id": self.output_id,
                    "role": "assistant",
                    "raw": self.story["content"],
                }
            )
        self.model_completed = (progress or {}).get("model_completed", False)
        self.awaiting_story = (progress or {}).get("awaiting_story", False)
        self.replay_submission = bool(
            progress and progress.get("replay_submission", progress["version"] < 14)
        )
        self.resume_reason = (progress or {}).get("resume_reason", "")
        self.legacy_protocol = (progress or {}).get("legacy_protocol", False)
        self.preview = TurnPreview(store, tid)
        self.context_epoch = ""
        self.native_epoch = ""
        saved_context = (progress or {}).get("request_context", {})
        self.request_context = ProviderRequestContext(
            session["id"],
            saved_context.get("turn_id", request.resume_turn_id or tid),
            self.state["window"]["id"],
            store.device_id(),
            routing=copy.deepcopy(saved_context.get("routing", {})),
            sent_breakpoints=store.cache_breakpoint_history(session["id"]),
        )
        if progress:
            self.continuation, retired = content_history(progress["continuation"])
            cleaned = self.settings.kemini.enabled and project_rejected_kemini_notes(
                self.continuation, self.settings.kemini, resume_reason=self.resume_reason
            )
            # A v13 or earlier route can refer to old calls on the committed
            # branch even when the interrupted request only retrieved lore.
            if self.replay_submission or retired or cleaned:
                self.request_context.routing.clear()
            self.new_trace = copy.deepcopy(progress["new_trace"])
            if self.replay_submission and "submit_story" in self.resume_reason:
                self.resume_reason = (
                    self.delivery_instruction() if self.story is None else "请继续完成剩余工作。"
                )
            self.retrieval_query = progress["retrieval_query"]
            self.must_rollover = progress["must_rollover"]
            if progress.get("provider_origin") and progress["provider_origin"] != response_origin(settings):
                # A different model may have a different context limit. Reassess
                # it from portable history instead of inheriting the old limit.
                self.must_rollover = False
            self.exiting = set(progress["exiting"])
            self.tools.reads.restore(progress.get("tool_reads", {}))
            self.patch_state_done = progress["patch_state_done"]
        self.media = MediaDraft(self, (progress or {}).get("media"))
        self.progress_events: list[tuple[str, dict]] = []

    async def save_progress(self, *, script_mirror=None):
        if script_mirror is None:
            script_mirror = await self.script.call("snapshot") if self.script else {}
        # Only publish accepted messages and tool results together with
        # their recoverable state. No other actor mutates this turn draft.
        result = await run_io(
            self.store.save_story_progress,
            self.tid,
            self.progress_record(script_mirror),
            events=self.progress_events,
        )
        self.progress_events.clear()
        return result

    def progress_record(self, script_mirror: dict) -> dict:
        return {
            "version": PROGRESS_VERSION,
            **({"ending_only": True} if self.ending_only else {}),
            "media": self.media.saved(),
            "user": self.user_message,
            "output_id": self.output_id,
            "snapshot": self.snapshot,
            "document": self.document,
            "script_mirror": script_mirror,
            "continuation": self.continuation,
            "new_trace": self.new_trace,
            "retrieval_query": self.retrieval_query,
            "must_rollover": self.must_rollover,
            "patch_state_done": self.patch_state_done,
            "story": self.story,
            "story_format": self.story_format,
            "model_completed": self.model_completed,
            "awaiting_story": self.awaiting_story,
            "replay_submission": self.replay_submission,
            "resume_reason": self.resume_reason,
            "legacy_protocol": self.legacy_protocol,
            # Each recovered result is checkpointed before the next unpaired call.
            "replay_speech_voice": self.tools.replay_speech_voice,
            "variable_rules": self.variable_rules,
            "exiting": sorted(self.exiting),
            "tool_reads": copy.deepcopy(self.tools.reads.records),
            "request_context": self.request_context.saved(),
            "provider_origin": response_origin(self.settings),
        }

    async def stop_for_user(self, code: str, reason: str) -> Never:
        """A terminal response never becomes an automatic paid correction loop."""
        self.model_completed = False
        self.resume_reason = reason
        await self.restore_preview()
        await self.save_progress()
        raise TurnError(code, reason + "；草稿未提交，继续时保留已完成的工作")

    def delivery_instruction(self) -> str:
        if self.direct_story:
            return "请单独调用 write_story 交付本段正文原文"
        return "请先单独调用 begin_story"

    async def finished_text(self, *, batch_failed=False):
        if self.epilogue and self.ending_only and not self.must_rollover and not batch_failed:
            return None
        missing = []
        if self.awaiting_story:
            missing.append("已经开写，仍需交付这一段正文")
        elif self.request.write_ending:
            missing.append("请先完成工具调用，再以单独的尾声回复提交稿件或提出场外问题")
        elif self.story is None:
            missing.append("模型已结束，但本轮尚未交付正文。" + self.delivery_instruction())
        if self.must_rollover:
            missing.append("当前上下文须先完成 new_context 换窗")
        if self.request.update_variables and not self.patch_state_done:
            missing.append("本轮要求的 patch_state 尚未成功")
        if self.session.get("plot_enabled", False) and not self.state["plot"]["text"].strip():
            missing.append("请调用 write_plot 建立初始大纲")
        if batch_failed:
            missing.append("本次结束响应包含失败的工具调用")
        if missing:
            await self.stop_for_user("TURN_NOT_READY", "；".join(missing))
        return self.story["content"]

    async def receive_story(self, text: str, *, auxiliary: list[dict] | None = None) -> dict:
        if self.story is not None and len(self.story["breaks"]) + 1 >= MAX_SEGMENTS:
            raise ToolError("STORY_LIMIT_REACHED", f"本轮已接收 {MAX_SEGMENTS} 段正文，不能再追加。")
        if self.must_rollover:
            await self.stop_for_user("CONTEXT_ROLLOVER_REQUIRED", "当前须先换窗，本次正文未接收")
        if auxiliary is None:
            text, auxiliary, error = split_auxiliary(text, self.settings.kemini)
            if error:
                raise ToolError("INVALID_ARGUMENTS", str(error)) from error
        if not text.strip():
            raise ToolError("INVALID_ARGUMENTS", "没有收到非空白正文")
        if self.epilogue and any(
            tag in text for tag in ("<场外>", "<筹备>", "<约定>", "<邀请落幕/>", "<交稿/>")
        ):
            raise ToolError("INVALID_ARGUMENTS", "尾声协议标签不得夹入正文，请在正文接收后另行发送")
        breaks = []
        if self.story is not None:
            breaks = [*self.story["breaks"], text_length(self.story["content"])]
            text = self.story["content"] + SEPARATOR + text
        mirror = await self.script.call("snapshot")
        mirror["messages"][-1]["message"] = text
        await self.script.call("update", mirror)
        source = {"id": self.output_id, "role": "assistant", "raw": text}
        if self.story is None:
            self.source_history.append(source)
        else:
            # All deliveries belong to the same message and H reference.
            self.source_history[-1] = source
        all_auxiliary = [*(self.story["auxiliary"] if self.story else []), *auxiliary]
        self.story = {"content": text, "auxiliary": all_auxiliary, "breaks": breaks}
        await self.preview.replace(text, breaks=breaks)
        if auxiliary:
            await run_io(self.event, "kemini_auxiliary", {"items": all_auxiliary})
        return {
            "input_id": self.user_message["id"],
            "content_hash": fingerprint(text),
            "segment": len(breaks) + 1,
        }

    async def receive_writing(
        self, assistant: dict, direct_input: str | None = None
    ) -> tuple[dict, dict | None]:
        commentary, candidate = plain_story_parts(assistant) if direct_input is None else ("", direct_input)
        kemini = self.settings.kemini
        note, _, _ = split_auxiliary(commentary, kemini)
        try:
            decoded = decode_story_text(candidate, self.story_format)
            prose, auxiliary, error = split_auxiliary(decoded, kemini)
            if error:
                raise ToolError("INVALID_ARGUMENTS", str(error)) from error
            # An explicit progress note followed by the protocol's exact end
            # signal is ambiguous. Compare the prose that would be committed,
            # after transport decoding. A standalone short answer is valid.
            if commentary.strip() and prose.strip() == "完成":
                raise ToolError(
                    "INVALID_ARGUMENTS",
                    "同一次回复包含过程备注，最终回答只有收尾词“完成”。请把本段正文写入最终回答（final_answer），收到回执后再收尾",
                )
            receipt = await self.receive_story(prose, auxiliary=auxiliary)
        except ToolError as error:
            # Only the diagnostic event may contain a rejected response. Neither
            # continuation nor the executable trace should replay it on resume.
            self.request_context.routing.clear()
            instruction = self.delivery_instruction() if direct_input is not None else "请直接重写本段正文"
            if error.result["error"]["code"] == "STORY_LIMIT_REACHED":
                await self.stop_for_user("STORY_LIMIT_REACHED", f"{error}继续时请完成剩余工具操作并收尾")
            await self.stop_for_user("TURN_NOT_READY", f"本段未接收。{error}。继续时{instruction}")
        self.awaiting_story = False
        if direct_input is not None:
            return direct_story_records(assistant, prose, receipt)
        process_note = {"role": "assistant", "content": note} if note else None
        return {**committed_story(assistant, prose), "_story_received": receipt}, process_note

    def tool_choice(self) -> str | dict:
        if self.must_rollover:
            return {"type": "function", "function": {"name": "new_context"}}
        settings = self.settings
        # Keep the full catalog in both phases. Only this exact cloud route was
        # verified to reuse the prefix across auto -> none -> auto.
        if (
            self.awaiting_story
            and settings.auth_mode == "openai_api_key"
            and settings.api_mode == "responses"
            and settings.base_url.rstrip("/") == API_ROOT
            and settings.model == "gpt-6.3-astra"
            and settings.cache.mode == "cloud"
        ):
            return "none"
        return "auto"

    async def restore_preview(self):
        await self.preview.replace(
            self.story["content"] if self.story else "",
            breaks=self.story["breaks"] if self.story else [],
        )

    def event(self, kind, payload):
        cache = (
            (self.session["id"], story_cache_window(self.snapshot, self.settings.context_strategy))
            if kind == "usage"
            else None
        )
        self.store.event(self.tid, kind, {"purpose": "story", **payload}, cache=cache)

    def apply_script_lore(self, initial_lore, processed, *, include_existing=False):
        if not self.request.allow_content_edit:
            raise TurnError("CONTENT_EDIT_NOT_ALLOWED", "卡片脚本尝试修改设定，但本轮未授权；草稿未提交")
        try:
            revised = merge_script_lore(
                self.document, initial_lore, processed, include_existing=include_existing
            )
            if revised == self.document:
                return
            old = {entry["id"]: entry for entry in lore_entries(self.document, read_only=True)}
            current = {entry["id"]: entry for entry in lore_entries(revised, read_only=True)}
        except (ValueError, KeyError, TypeError) as error:
            # A successful callback has already changed its realms. Do not let
            # the tool loop continue with a worldbook that failed to merge.
            raise TurnError("SCRIPT_LORE_INVALID", "角色脚本修改世界书失败，停止回合；草稿未提交") from error
        changed = {key for key in old if old[key] != current.get(key)}
        self.snapshot["lore_injections"] = [
            row for row in self.snapshot.get("lore_injections", []) if row["id"] not in changed
        ]
        for key in changed:
            self.snapshot.get("lore", {}).pop(key, None)
        self.exiting.difference_update(changed)
        self.document = revised
        self.snapshot["content"] = {"document": revised, "reason": "角色脚本修改世界书", "turn": self.tid}

    def expand(self, text):
        return macros(
            text,
            card_view(self.document),
            self.session["persona"],
            self.snapshot["state"],
            self.snapshot.get("scopes"),
        )

    def lore_refs(self):
        return lore_references(self.document, self.state)

    def visible_lore_history(self):
        window = self.state["window"]
        return (
            self.history
            if self.settings.context_strategy == "openai_compact"
            else self.history[window["start"] :]
        )

    def lore_tool_messages(self, visible):
        yield from self.lore_replay.tool_messages(
            visible, self.state["window"], compact=self.settings.context_strategy == "openai_compact"
        )
        yield from (m for m in self.continuation if m["role"] == "tool" and m.get("lore_ids"))

    def retain(self):
        visible = self.visible_lore_history()
        recalled = {eid for message in self.lore_tool_messages(visible) for eid in message["lore_ids"]}
        self.exiting |= retain_lore(
            self.document,
            self.snapshot,
            visible,
            self.user_message["id"],
            sum(m["role"] == "user" for m in self.history) + 1,
            recalled=recalled,
        )
        return visible

    async def retrieve(self, query, *, source, ooc="", include_ref=False, include_title=False):
        visible = self.retain()
        settings = self.settings.model_copy(deep=True)
        if source == "agent":
            settings.retrieval.query_lookback = 0
        result = await self.lane.prepare(
            self.document,
            visible,
            query,
            self.snapshot,
            settings,
            self.session,
            self.tid,
            source=source,
            ooc=ooc,
        )
        query = "\n".join(filter(None, [query, ooc]))
        added, notes = inject_lore(
            self.document,
            self.session,
            visible,
            self.snapshot,
            query,
            settings,
            self.tid,
            self.user_message["id"],
            result,
            self.exiting,
            persist=source == "auto",
        )
        await run_io(
            self.event,
            "retrieval",
            {
                **{k: v for k, v in result.items() if k != "entries"},
                "source": source,
                "injected": [r["id"] for r in added] if source == "auto" else [],
                "tool_results": [r["id"] for r in added] if source == "agent" else [],
                "injection_diagnostics": notes,
            },
        )
        if source == "auto":
            return added
        if not added and not include_ref:
            return {"matches": []}
        refs = {eid: ref for ref, eid in self.lore_refs().items()}
        matches, tails = [], {}
        for record in added:
            eid, content = record["id"], record["content"]
            body = self.model_view.text(content)
            match = lore_match(
                refs[eid], body, settings.lore_preview_chars, title=record["title"] if include_title else ""
            )
            if "preview" in match:
                opening = match["preview"]
                match["preview"] = wrap_lorebook(opening)
                tails[eid] = body[len(opening) :]
            else:
                match["text"] = wrap_lorebook(body)
            matches.append(match)
            self.snapshot.setdefault("lore", {}).setdefault(eid, {}).update(present=True)
        if added:
            self.lore_result_metadata = {"lore_ids": [r["id"] for r in added]}
            if tails:
                self.lore_result_metadata["_lore_tails"] = tails
        result = {"matches": matches}
        if include_ref:
            omitted = {r["id"] for r in added} | {
                r["id"] for r in self.snapshot.get("lore_injections", []) if r.get("manually_removed")
            }
            present = (
                eid
                for eid, old in self.snapshot.get("lore", {}).items()
                if old.get("present") and eid not in omitted
            )
            directory = {eid: {"ref": refs[eid]} for eid in islice(present, 20)}
            if include_title and directory:
                for entry in lore_entries(self.document, "narrative", read_only=True):
                    if entry["id"] in directory:
                        directory[entry["id"]]["title"] = lore_title(entry) or "世界书"
            result["already_in_context"] = list(directory.values())
        return result

    def compile(self):
        self.retain()
        result = compile_window(
            self.document,
            self.session,
            self.history,
            self.snapshot,
            self.request.text,
            self.settings,
            self.definitions,
            lore_replay=self.lore_replay,
            continuation=self.continuation,
            input_id=self.user_message["id"],
            source_history=self.source_history,
            instruction=(
                self.settings.regenerate_prompt + "\n" + self.request.regenerate_note
                if self.request.regenerate_note
                else ""
            ),
            force_rollover=self.must_rollover,
            require_state_patch=self.request.update_variables,
            variable_rules=self.variable_rules,
            allow_content_edit=self.request.allow_content_edit,
            regenerate_reply=self.regenerate_reply,
            story=self.story,
            awaiting_story=self.awaiting_story,
            write_ending=self.request.write_ending,
            model_view=self.model_view,
        )
        self.must_rollover = result["rollover_required"]
        self.context_epoch = result["context_ledger"]["epoch"]
        self.native_epoch = result["context_ledger"]["native_epoch"]
        self.request_context.window_id = self.state["window"]["id"]
        self.request_context.diagnostics = copy.deepcopy(result["context_ledger"])
        self.tools.reads.observe_context(context_messages(result))
        for message in result["context_additions"]:
            self.append(message, self.state["window"]["id"])
        if result["context_ledger"]["rebuild_reason"]:
            self.event("context_baseline", result["context_ledger"])
        if exceeds(result["context_usage"], self.settings.context_tokens):
            self.event(
                "context_warning",
                {"message": "上次剧情请求的实测输入超过窗口上限；新增内容尚未计量，仍保留完整文本"},
            )
        self.store.set_turn(self.tid, preview=encoded(result))
        return result

    def append(self, message, window_id):
        message = {**message, "_context_epoch": self.context_epoch}
        self.continuation.append(copy.deepcopy(message))
        self.new_trace.append({"window_id": window_id, "message": copy.deepcopy(message)})

    def append_assistant(self, assistant: dict, window_id: str) -> int:
        seq = len(self.new_trace) + 1
        self.append(assistant, window_id)
        if assistant["content"].strip():
            self.progress_events.append(
                (
                    "story_assistant",
                    {
                        "activity_id": f"text-{seq}",
                        "order": seq * 10,
                        "content": assistant["content"],
                        "is_story": bool(assistant.get("_story_received")),
                        **({"ending": True} if assistant.get("_ending") else {}),
                    },
                )
            )
        return seq

    def novel_sources(self) -> tuple[str | None, bool]:
        return self.novel.data.active_sources(self.session["id"]) if self.novel else (None, False)

    async def prepare_request(self, provider, step: int):
        compact = self.settings.context_strategy == "openai_compact" and self.settings.compact_auto
        compacted = False
        while True:
            mirror = await self.script.call("snapshot") if self.script else {}
            sources = await run_io(self.novel_sources)
            enabled = any(sources)
            if self.novel and enabled != self.session.get("novel_enabled", False):
                self.session["novel_enabled"] = enabled
                self.definitions = tool_definitions(
                    self.session,
                    self.settings.story_config,
                    settings=self.settings,
                    story_format=self.story_format,
                    staged_delivery=not self.direct_story,
                )

            # Maintenance may await the provider. Claim mail after it, using the
            # same live authorization as the tool catalog and the narrative request.
            compiled = await run_io(self.compile) if compact else None
            if compiled is not None and (
                compiled["_compact_stale"]
                or step == 0
                and not compacted
                and exceeds(compiled["context_usage"], self.settings.context_tokens)
            ):
                await self.rebuild_compaction(provider, compiled)
                compacted = True
                mirror = await self.script.call("snapshot") if self.script else {}
                await self.save_progress(script_mirror=mirror)
                sources = await run_io(self.novel_sources)
                if any(sources) != enabled:
                    continue
                compiled = None

            if self.novel and await self.novel.deliver(self, sources, script_mirror=mirror):
                if await run_io(self.novel_sources) != sources:
                    continue
                compiled = None
            if compiled is None:
                compiled = await run_io(self.compile)
            if self.must_rollover and not any(
                tool_spec(t)["name"] == "new_context" for t in self.definitions
            ):
                raise ValueError(
                    "上下文已满，但 new_context 已关闭。请在工具页启用它；已有交接覆盖退出范围时，也可在场景页手动换新窗口。"
                )
            # Preserve the final runtime frames even if the first model request fails.
            await self.save_progress(script_mirror=mirror)
            # A permission change can land while the worker commits the checkpoint.
            if self.novel and await run_io(self.novel_sources) != sources:
                continue
            return compiled

    async def rebuild_compaction(self, provider, compiled):
        from tavern.conversation.compaction import prepare_turn

        async def save_replay(value):
            self.state["compact_replay"] = value

            def record_batch():
                self.event("context_replay", {key: value[key] for key in ("batches", "processed", "total")})
                self.event("usage", {"usage": value["usage"][-1], "calls": 1, "context_maintenance": True})

            # A stop while writing the receipt must not lose the paid batch
            # or make a continuation replay it from the previous boundary.
            _, cancelled = await settled_call(record_batch)
            await self.save_progress()
            if cancelled is not None:
                raise cancelled

        self.state["compaction"] = await prepare_turn(
            compiled, self.settings, provider, progress=self.state.get("compact_replay"), save=save_replay
        )
        self.state.pop("compact_replay", None)
        await run_io(self.event, "context_compacted", {"message": "云端上下文压缩已完成"})

    async def run(self, provider=None, *, provider_factory=None, request_observer=None):
        try:
            added = []
            if self.settings.story_config.auto_retrieval and not self.resumed:
                from tavern.core.ooc import model_ooc, story_of

                ooc = model_ooc(self.request.ooc, write_ending=self.request.write_ending)
                added = await self.retrieve(story_of(self.request.text, ooc), source="auto", ooc=ooc)
            await run_io(
                publish_input_ready,
                self.store,
                self.tid,
                self.user_message,
                self.snapshot.get("lore_injections", []),
                freeze_admissions(
                    self.document,
                    self.snapshot,
                    self.session["persona"],
                    added,
                    model_view=self.model_view,
                    send_titles=self.settings.lore_injection_title,
                ),
            )
            if self.resumed:
                if self.story is not None:
                    await self.restore_preview()
                await self.resume_tools()
                if self.model_completed:
                    return await self.finished_text()
                if self.resume_reason and not self.request.write_ending:
                    # Only narrative delivery changes protocol. A manuscript
                    # correction can quote the player's original wishes verbatim.
                    obsolete = (
                        "请先单独调用 begin_story"
                        if self.direct_story
                        else "请单独调用 write_story 交付本段正文原文"
                    )
                    self.resume_reason = self.resume_reason.replace(obsolete, self.delivery_instruction())
                if self.resume_reason:
                    self.append(
                        {
                            "role": "system",
                            "content": "上次回合未提交：" + self.resume_reason,
                            "message_type": "reply_correction",
                            "runtime_phase": "body",
                        },
                        self.state["window"]["id"],
                    )
                    self.resume_reason = ""
            # A saved natural end needs only local finalization. Do not
            # refresh credentials or create a network client to replay it.
            provider = provider or (
                provider_factory()
                if provider_factory
                else await make_provider(
                    self.settings,
                    lambda payload: run_io(self.event, "provider_request", payload),
                    request_context=self.request_context,
                )
            )
            dispatching_reports = []

            async def observe_request(request):
                if request_observer:
                    await call_hook(request_observer, request)
                if dispatching_reports:
                    observe_report_dispatch(
                        request, dispatching_reports, lambda kind, payload: run_io(self.event, kind, payload)
                    )

            provider.request_observer = observe_request if self.novel else request_observer
            provider.operation_purpose = "narrative"
            provider.failed_usage_capture = lambda payload: run_io(self.event, "usage", payload)
            if hasattr(provider, "request_context"):
                provider.request_context = self.request_context
                self.request_context.bind(response_origin(provider.settings, provider.key))
            if hasattr(provider, "echo_reasoning"):
                provider.echo_reasoning = True
            request_number = 0
            previous_context = None

            async def record_usage(
                attempts: int, usage: dict, observation: dict | None, identity: str | None
            ):
                nonlocal request_number, previous_context
                request_number += attempts
                payload = {"usage": usage, "calls": 1, "duration_s": time.perf_counter() - started}
                if observation is not None:
                    tokens = observation["tokens"]
                    comparison = (identity, observation["input_scope"], observation["model"])
                    # A cache retry follows an unmeasured request, even in the same tool step.
                    delta = None
                    if (
                        tokens is not None
                        and attempts == 1
                        and previous_context
                        and previous_context[0] == comparison
                    ):
                        delta = tokens - previous_context[1]
                    payload["context_input"] = {
                        "request_number": request_number,
                        "tokens": tokens,
                        "context_limit": self.settings.context_tokens,
                        "input_scope": observation["input_scope"],
                        "delta": delta,
                    }
                    previous_context = (comparison, tokens) if identity and tokens is not None else None
                else:
                    previous_context = None
                await run_io(self.event, "usage", payload)

            for step in range(self.settings.story_config.max_steps):
                # Publish the catalog once per turn/window, after the fixed prefix.
                # Its contents are user-visible configuration and short resource names.
                if not any(m.get("_media_catalog") for m in self.continuation) and any(
                    tool_spec(t)["name"] in ("generate_speech", "generate_image", "view_image")
                    for t in self.definitions
                ):
                    self.append(
                        {**await run_io(self.media.context_frame), "_media_catalog": True},
                        self.state["window"]["id"],
                    )
                compiled = await self.prepare_request(provider, step)
                reports = []
                for seq in range(len(self.new_trace), 0, -1):
                    message = self.new_trace[seq - 1]["message"]
                    if message["role"] == "assistant":
                        break
                    if item := novel_report_item(seq, message):
                        reports.append(item)
                reports.reverse()
                for item in reports:
                    await run_io(self.event, "story_runtime", item)
                started = time.perf_counter()
                writing = self.awaiting_story and not self.must_rollover
                direct_preview = (
                    self.direct_story
                    and not self.request.write_ending
                    and not self.must_rollover
                    and self.story_format == "plain"
                    and (self.story is None or len(self.story["breaks"]) + 1 < MAX_SEGMENTS)
                )
                preview = (writing and self.story_format == "plain") or direct_preview
                tool_options = {
                    "tools": self.definitions,
                    "tool_choice": self.tool_choice(),
                    "parallel_tool_calls": self.settings.story_config.parallel_tool_calls
                    and not self.must_rollover,
                }
                await self.restore_preview()
                try:
                    messages = await run_io(
                        provider_messages, provider, model_messages(compiled), self.settings
                    )
                    # Compaction can send requests too; only this narrative/tool
                    # continuation acknowledges forwarding the newly received reports.
                    dispatching_reports = reports.copy()
                    complete = getattr(provider, "chat_complete_with_preview", None)
                    if complete:
                        async with self.preview.segment(preview) as on_text:
                            response = await complete(
                                messages,
                                on_text,
                                on_usage=record_usage,
                                _story_text=writing,
                                _story_tool=direct_preview,
                                extra_body=tool_options,
                            )
                    else:
                        response = await provider.chat_complete(
                            messages, extra_body=tool_options, _story_text=writing
                        )
                except Exception as error:
                    record = getattr(provider, "last_response_record", {})
                    if record.get("error"):
                        await run_io(self.event, "provider_response", record)
                    raise TurnError("PROVIDER_ERROR", str(error) or type(error).__name__) from error
                finally:
                    dispatching_reports.clear()
                record = getattr(provider, "last_response_record", {})
                if not complete:
                    await record_usage(
                        1,
                        response.usage or {},
                        record.get("context_observation"),
                        getattr(provider, "last_context_identity", None),
                    )
                calls = getattr(provider, "last_tool_calls", []) or []
                completion = provider.last_completion
                await run_io(
                    self.event,
                    "story_response",
                    {
                        "content": response.content or "",
                        "finish_reason": getattr(response, "finish_reason", None),
                        "completion": {"action": completion.action, "reason": completion.reason},
                        "tool_calls": [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls],
                        "provider_response": copy.deepcopy(record),
                    },
                )
                if completion.action == "incomplete":
                    raise TurnError(
                        "PROVIDER_INCOMPLETE",
                        completion_message("剧情回复未完整结束，本回合未提交", completion),
                    )
                if writing and calls:
                    # A late call is still a call, even after a native stop. Reject
                    # before saving a batch so recovery cannot later execute it.
                    self.request_context.routing.clear()
                    await self.stop_for_user(
                        "TURN_NOT_READY",
                        "写正文时夹带工具调用。本段未接收，工具均未执行，继续时请直接重写本段",
                    )
                delivering = any(c.name == "write_story" for c in calls)
                if self.request.write_ending and delivering:
                    self.request_context.routing.clear()
                    await self.stop_for_user(
                        "TURN_NOT_READY", "撰写结局时请按尾声补丁直接分篇交稿，不能交付游玩正文"
                    )
                if delivering and (
                    not self.direct_story
                    or len(calls) != 1
                    or self.must_rollover
                    or completion.action != "tools"
                ):
                    # Refuse before recording any executable calls. A later
                    # resume must never execute a sibling of a rejected segment.
                    self.request_context.routing.clear()
                    await self.stop_for_user(
                        "TURN_NOT_READY",
                        "正文必须单独交付。本批未执行，已保留此前接收的内容。" + self.delivery_instruction(),
                    )
                if any(c.name in RETIRED_DELIVERIES for c in calls):
                    # Historical projections remove these calls and their results.
                    # Retrying an identical request without feedback would only spend the budget.
                    self.request_context.routing.clear()
                    await self.stop_for_user(
                        "TOOL_PROTOCOL_INVALID",
                        "当前未提供这种交付工具。本批未执行。" + self.delivery_instruction(),
                    )
                if any(not c.id for c in calls) or len({c.id for c in calls}) != len(calls):
                    raise TurnError("TOOL_PROTOCOL_INVALID", "模型返回了无效的工具调用序列")
                if len(calls) > MAX_BATCH_CALLS:
                    raise TurnError(
                        "TOOL_PROTOCOL_INVALID",
                        f"模型单次返回 {len(calls)} 个工具调用，超过 {MAX_BATCH_CALLS} 个上限；本次响应未执行任何工具",
                    )
                # A malformed protocol payload (observed from relays as
                # '{}{"content":...}') cannot be repaired by executing a tool.
                # Do not echo it through up to max_steps paid requests. Usage and
                # the raw response are already recorded; prior progress survives.
                direct_input = None
                for call in calls:
                    try:
                        args = json.loads(call.arguments)
                    except (ValueError, TypeError):
                        raise TurnError(
                            "TOOL_PROTOCOL_INVALID",
                            f"服务商返回的 {call.name} 工具参数不是合法 JSON；已停止本回合，避免连续付费重试。"
                            "请检查提供商的工具调用协议；Claude 可尝试 Anthropic Messages 接口。",
                        ) from None
                    if delivering:
                        if (
                            not isinstance(args, dict)
                            or set(args) != {"content"}
                            or not isinstance(args["content"], str)
                        ):
                            raise TurnError("TOOL_PROTOCOL_INVALID", "原生正文工具未返回有效文本")
                        direct_input = args["content"]
                assistant = self.response_message(response, provider, calls)
                text = response.content or ""
                # Writing and forced maintenance can end their own native response
                # without ending the turn. A pause keeps the open segment pending.
                self.model_completed = completion.action == "end" and not self.awaiting_story
                commentary = None
                if delivering or (writing and completion.action == "end"):
                    assistant, commentary = await self.receive_writing(assistant, direct_input)
                elif self.settings.kemini.enabled and not calls:
                    visible, _, _ = split_auxiliary(text, self.settings.kemini)
                    assistant = committed_story(assistant, visible)
                if (
                    (delivering and (commentary or not assistant.get("_native_response")))
                    or (not delivering and assistant["content"] != text)
                    or (writing and self.story_format != "plain")
                ):
                    self.request_context.routing.clear()
                elif self.settings.context_strategy == "openai_compact":
                    from tavern.story.compaction import capture_checkpoint

                    # The checkpoint covers the unmodified response, before any tool results.
                    if capture_checkpoint(self.state, compiled, self.settings, provider, assistant):
                        self.progress_events.append(
                            (
                                "context_compacted",
                                {"message": "云端已压缩上下文", "window": self.state["window"]["number"]},
                            )
                        )
                more = False
                if self.epilogue and self.model_completed and not self.must_rollover and not calls:
                    # Never interpret a progress note, staged prose, tool output or
                    # incomplete stream as a player-facing answer.
                    _, final = plain_story_parts(assistant)
                    try:
                        updated, more = receive_ending(
                            self.state["ending"],
                            final,
                            writing=self.request.write_ending,
                            story=self.story is not None,
                            player=self.request.ooc,
                            discussion=self.discussion,
                            reviewing=self.reviewing_ending,
                        )
                    except ValueError as error:
                        self.request_context.routing.clear()
                        await self.stop_for_user("TURN_NOT_READY", str(error))
                    assistant["_ending"] = True
                    self.state["ending"] = updated
                    self.model_completed = not more
                    self.ending_only = not more and self.story is None
                window_id = self.state["window"]["id"]
                if commentary:
                    self.append_assistant(commentary, window_id)
                assistant_seq = self.append_assistant(assistant, window_id)
                if more:
                    self.reviewing_ending = False
                    self.append(
                        {
                            "role": "system",
                            "message_type": "reply_correction",
                            "content": "已接收本次稿件。请继续撰写其余部分，全部完成时加 <交稿/>。",
                        },
                        window_id,
                    )
                # The accepted text and the switch back to tools share a checkpoint.
                # Unexecuted tool batches are persisted before the first side effect.
                await self.save_progress()
                batch_failed = await self.execute_tools(assistant, window_id, assistant_seq)
                if self.model_completed or (self.must_rollover and completion.action == "end"):
                    return await self.finished_text(batch_failed=batch_failed)
                if self.story is None:
                    await self.preview.replace("")
            raise TurnError("BUDGET_EXHAUSTED", "本回合已达到模型调用上限，草稿未提交；换窗不会重置调用额度")
        finally:
            failure = sys.exception()
            try:
                if self.story is not None or self.preview.text:
                    # Failed later segments must not obscure the accepted prefix.
                    await self.restore_preview()
            except Exception as error:
                if failure is None:
                    raise
                # A failed draft write is secondary to the model error/cancellation.
                # Keep its diagnostic for the host without replacing that outcome.
                failure.add_note(f"正文预览恢复失败：{error}")
            finally:
                if provider is not None:
                    try:
                        await asyncio.wait_for(provider.close(), timeout=10)
                    except TimeoutError:
                        # A stuck HTTP connection can hang client shutdown. Closing
                        # only releases it; it must not replace the story already
                        # returned or the real error that ended the loop.
                        await run_io(self.event, "runtime_warning", {"message": "模型连接关闭超时"})

    async def resume_tools(self):
        records = list(self.new_trace)
        for seq, item in enumerate(records, 1):
            message = copy.deepcopy(item["message"])
            if message.get("tool_calls"):
                message["tool_calls"] = [
                    call for call in message["tool_calls"] if not retired_content_call(message, call)
                ]
            if item["window_id"] != self.state["window"]["id"] or not message.get("tool_calls"):
                continue
            returned = set()
            for following in records[seq:]:
                part = following["message"]
                if part["role"] == "assistant":
                    break
                if part["role"] == "tool":
                    returned.add(part["tool_call_id"])
            if any(call["id"] not in returned for call in message["tool_calls"]):
                self.context_epoch = message.get("_context_epoch", "")
                batch_failed = await self.execute_tools(
                    message, item["window_id"], seq, returned, legacy=self.legacy_protocol
                )
                if self.model_completed and batch_failed:
                    await self.finished_text(batch_failed=True)
        self.legacy_protocol = False
        self.replay_submission = False
        self.tools.replay_speech_voice = False
        if frame := self.media.image_frame():
            self.append(frame, self.state["window"]["id"])
        await self.save_progress()

    async def execute_tools(self, assistant, window_id, assistant_seq, returned=(), *, legacy=False):
        calls = assistant["tool_calls"]
        # Old checkpoints accepted their prose before saving the call batch.
        # Resume only its missing receipt; fresh responses cannot use this route.
        legacy_transport = next(
            (
                call
                for call in calls
                if call["id"] == assistant.get("_story_call_id") and call["function"]["name"] == TOOL_NAME
            ),
            None,
        )
        business_calls = [
            call
            for call in calls
            if not (legacy and call["function"]["name"] in LEGACY_TURN_TOOLS) and call is not legacy_transport
        ]
        mixed_rollover = len(business_calls) > 1 and any(
            call["function"]["name"] == "new_context" for call in business_calls
        )
        disabled_batch = len(business_calls) > 1 and not self.settings.story_config.parallel_tool_calls
        mixed_story = len(business_calls) > 1 and any(
            call["function"]["name"] == "begin_story" for call in business_calls
        )
        rejected_batch = mixed_rollover or mixed_story or disabled_batch
        batch_failed = False
        for index, call in enumerate(calls):
            if call["id"] in returned:
                continue
            name, arguments = call["function"]["name"], call["function"]["arguments"]
            self.lore_result_metadata = {}
            activity = {
                "activity_id": f"call-{assistant_seq}-{index}",
                "order": assistant_seq * 10 + index + 1,
                "name": name,
                "arguments": arguments,
            }
            await run_io(self.event, "story_tool_started", activity)
            tool_started = time.perf_counter()
            previous_document = self.document
            legacy_receipt = None
            try:
                if self.request.write_ending and not (
                    name.startswith(("read_", "search_"))
                    or name
                    in {
                        "recall_lore",
                        "find_lore_for_edit",
                        "new_context",
                        "write_handoff",
                    }
                ):
                    raise ToolError("PERMISSION_DENIED", "撰写结局只能查阅资料和整理当前工作窗口")
                if mixed_story:
                    raise ToolError("MIXED_STORY_CALLS", "begin_story 必须单独调用，本批次未执行任何工具")
                if mixed_rollover:
                    raise ToolError("MIXED_CONTEXT_CALLS", "new_context 必须单独调用；当前批次未执行任何工具")
                if self.must_rollover and (name != "new_context" or len(business_calls) != 1):
                    raise ToolError(
                        "CONTEXT_ROLLOVER_REQUIRED",
                        "当前必须换窗；仅接受单独的 new_context，其他调用已否决且未执行",
                    )
                if disabled_batch:
                    raise ToolError(
                        "PARALLEL_TOOL_CALLS_DISABLED",
                        "每次只能调用一个工具。本批中尚未执行的调用均被拒绝",
                    )
                if legacy and name in LEGACY_TURN_TOOLS:
                    # Only migration of a previously saved response reaches
                    # this branch. These names never enter the new tool catalog.
                    args = json.loads(arguments)
                    if name == "finish_turn":
                        if args != {}:
                            raise ToolError("INVALID_ARGUMENTS", "旧收尾调用不接受参数")
                        self.model_completed = True
                        result = success({"finalization_requested": True})
                    elif self.story is not None:
                        result = {
                            "ok": False,
                            "error": {"code": "STORY_ALREADY_RECEIVED", "message": "本轮已输出正文"},
                        }
                    else:
                        if (
                            not isinstance(args, dict)
                            or set(args) != {"content"}
                            or not isinstance(args["content"], str)
                            or not args["content"].strip()
                        ):
                            raise ToolError("INVALID_ARGUMENTS", "旧正文调用需要字符串 content")
                        legacy_receipt = await self.receive_story(args["content"])
                        result = success(
                            {"saved_to_draft": True, "ref": message_ref(len(self.source_history))}
                        )
                elif call is legacy_transport:
                    result = success({"story_received": True, "ref": message_ref(len(self.source_history))})
                elif self.replay_submission and name == "submit_story":
                    receipt, decoded = await self.tools.resume_submission(arguments)
                    result = success({"saved_to_draft": True, "ref": message_ref(len(self.source_history))})
                    self.request_context.routing.clear()
                    # The saved batch can be interrupted again after any result.
                    # Keep its original arguments for audit, including encoded text.
                    original = self.new_trace[assistant_seq - 1]["message"]
                    current = next(m for m in reversed(self.continuation) if m.get("role") == "assistant")
                    for record in (original, current):
                        record["_story_received"] = receipt
                        record["_story_call_id"] = call["id"]
                        record.setdefault("_story_segments", {})[call["id"]] = receipt["segment"]
                        if self.story_format != "plain":
                            record.setdefault("_unicode_story_arguments", {})[call["id"]] = encoded(
                                {"content": decoded}
                            )
                    if self.story_format != "plain":
                        activity["decoded_arguments"] = encoded({"content": decoded})
                else:
                    self.novel_operation = self.request_context.turn_id + ":" + call["id"]
                    result = await self.tools.execute(name, arguments)
            except TurnError:
                raise
            except ToolError as error:
                result = error.result
                if error.__cause__ is not None:
                    await run_io(
                        self.event,
                        "story_tool_diagnostic",
                        {
                            "name": name,
                            "error_type": type(error.__cause__).__name__,
                            "message": str(error.__cause__),
                        },
                    )
            except jsonpointer.JsonPointerException as error:
                result = ToolError("INVALID_PATH", str(error)).result
            except jsonpatch.JsonPatchException as error:
                result = ToolError("PATCH_VALIDATION_FAILED", str(error)).result
            except (ValueError, KeyError, TypeError) as error:
                result = ToolError("INVALID_ARGUMENTS", str(error)).result
            if failed(result) and name == "patch_state":
                result["error"]["patch_state_completed"] = self.patch_state_done
            tool_error = failed(result)
            batch_failed |= tool_error
            if name == "revise_content" and not tool_error:
                # Later callbacks must read the same authored worldbook the
                # model just saved, without reinstalling scripts or rules.
                mirror = await self.script.call("snapshot")
                sync_runtime_lore(mirror, self.document, previous_document)
                await self.script.call("update", mirror)
            # AgentTools already projected successes according to their source.
            if tool_error:
                result = self.model_view.expose(result)
            message = {"role": "tool", "tool_call_id": call["id"], "content": encoded(result)}
            if legacy_receipt:
                message["_roleplay_received"] = legacy_receipt
            if not tool_error:
                message.update(self.lore_result_metadata)
            if tool_error:
                message["_tool_error"] = True
            self.append(message, window_id)
            # A player may disconnect as soon as a roll appears in activity.
            # Persist its randomness before publishing it so resume cannot redraw.
            saved_calculation = name in ROLL_TOOLS and not tool_error
            if saved_calculation:
                await self.save_progress()
            finished = {
                **activity,
                "result": result,
                "duration_s": time.perf_counter() - tool_started,
                "message": name + (" · 调用错误" if failed(result) else " · 完成"),
            }
            if saved_calculation or rejected_batch:
                # Rolls already have a durable receipt. A mixed rejected
                # batch cannot checkpoint even one result until all are paired.
                await run_io(self.event, "story_tool", finished)
            else:
                self.progress_events.append(("story_tool", finished))
            if self.rolled:
                self.continuation = []
                self.model_completed = False
                self.rolled = False
                self.must_rollover = False
                self.retain()
                self.progress_events.append(
                    (
                        "context_rollover",
                        {
                            "window": self.state["window"]["number"],
                            "message": "Agent 已保存 handoff 并换新窗口",
                        },
                    )
                )
            if not rejected_batch and not saved_calculation:
                await self.save_progress()
        if rejected_batch:
            # A rejected batch must never persist just its first error. Recovery
            # removes failed calls; a partial checkpoint could otherwise turn the
            # remaining call into a valid standalone call.
            await self.save_progress()
        if legacy and batch_failed:
            self.model_completed = False
            await self.save_progress()
        # Native tool results must all be paired before a user image message.
        # Pending refs were saved with each result, so recovery cannot lose a view.
        if frame := self.media.image_frame():
            self.append(frame, self.state["window"]["id"])
            await self.save_progress()
        return batch_failed

    def response_message(self, response, provider, calls):
        message = {
            "role": "assistant",
            "_content_tools_version": CONTENT_TOOLS_VERSION,
            "content": response.content or "",
            "_model_completion": {
                "action": provider.last_completion.action,
                "reason": provider.last_completion.reason,
            },
            "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                for c in calls
            ],
        }
        if self.settings.kemini.enabled and not calls:
            # Fresh notes reflect the auxiliary settings at receipt. Only legacy untyped rejections need projection.
            message["message_type"] = "assistant"
        message.update(
            {
                k: copy.deepcopy(v)
                for k, v in getattr(provider, "last_assistant_extra_fields", {}).items()
                if k in ("reasoning_content", "reasoning_details", "reasoning")
            }
        )
        message["_response_origin"] = response_origin(self.settings)
        message["_response_digest"] = message_digest(message)
        message["_context_epoch"] = self.context_epoch
        message["_native_epoch"] = self.native_epoch
        native = getattr(provider, "last_native_response", None)
        if native:
            message["_native_response"] = copy.deepcopy(native)
            message["_response_origin"] = copy.deepcopy(native["origin"])
        return message
