"""Recoverable native tool loop, isolated from all roleplay sessions."""

import asyncio
import copy
import json
import time

from tavern.character.card_workflow import diagnostics, validate_document
from tavern.character.editor_context import EditorContext, cancel_pending_calls
from tavern.character.editor_images import materialize_images, portrait_digest
from tavern.character.editor_personas import apply_persona_scope
from tavern.character.editor_tools import WRITE_TOOLS, EditorTools, tool_definitions
from tavern.character.editor_worldbook import is_worldbook, validate_worldbook_document
from tavern.core.async_io import run_commit, run_io, settled_call
from tavern.core.json_values import same_json
from tavern.core.message_adapter import provider_messages
from tavern.scripting.native_response import completion_message, message_digest
from tavern.scripting.request_context import ProviderRequestContext, configure_operation
from tavern.storage.store import dump
from tavern.storage.stream_text import TextStream
from tavern.web.client import WebTools
from tavern.web.cloud import WebSession


class PendingWrite(ValueError):
    """A native final response included a rejected write; only the user can resume."""


class EditorRun:
    def __init__(self, service, rid, workspace, cfg, request, progress):
        self.service, self.store, self.edits, self.rid = service, service.store, service.edits, rid
        self.reply_text = TextStream(lambda text, _: service.edits.event(rid, "text", {"text": text}))
        self.draft_events = []
        self.wid, self.request, self.cfg = workspace["id"], request, cfg
        self.cache_follow = workspace["cache_follow"]
        self.files = [f for f in workspace.get("files", []) if f.get("message_ref")]
        self.working = (
            progress["working"] if progress else {"cards": workspace["cards"], "state": workspace["state"]}
        )
        # New rounds need an independent undo baseline. Decoded resume data
        # already owns separate working and baseline documents.
        self.base = progress["base"] if progress else copy.deepcopy(self.working)
        self.current_refs = list(progress["current_refs"] if progress else [])
        if self.request.get("_input_ref") and self.request["_input_ref"] not in self.current_refs:
            self.current_refs.append(self.request["_input_ref"])
        self.legacy = self.request.get("_legacy", False)
        self.reads = {}  # Restored with the visible context, not the run boundary.
        self.persona_reads = progress.get("persona_reads", {}) if progress else {}
        self.persona_changes = progress.get("persona_changes", {}) if progress else {}
        apply_persona_scope(self, steering=bool(progress and self.request.get("text", "").strip()))
        self.trace = progress.get("trace", []) if progress else []
        self.pending_calls = progress.get("pending_calls") if progress else None
        saved = progress["context"] if progress else self.edits.context(self.wid)
        self.rolled = bool(progress and progress.get("rolled"))
        self.web_session = WebSession(
            self.cfg.card_author_config.web.mode,
            self.cfg,
            "card_author",
            self.stream_event,
            failed=bool(progress and progress.get("web_fallback")),
        )
        self.base_tools = tool_definitions(request.get("persona_access", "off"), settings=self.cfg)
        self.definitions = self.web_session.definitions(self.base_tools)
        self.web = WebTools(
            self.cfg.web,
            self.cfg.network,
            service.web_transport,
            mode=self.cfg.card_author_config.web.mode,
            event=self.stream_event,
        )
        if progress and self.request.get("text", "").strip():
            cancel_pending_calls(self, saved)
        self.context = EditorContext(saved, self)
        if self.context.reason:
            self.persona_reads = {}
        self.tools = EditorTools(self)
        # `calls` is this run's budget; `requests` numbers every attempt of the
        # unfinished round, so an explicit continue does not restart at 1.
        self.calls = 0
        self.requests = progress.get("requests", 0) if progress else 0
        self.request_context = ProviderRequestContext(
            self.wid,
            rid,
            self.context.epoch,
            self.store.device_id(),
            sent_breakpoints=self.store.cache_breakpoint_history(self.wid, "card_author"),
        )
        self.request_context.diagnostics = {"rebuild_reason": self.context.reason}
        self.cfg.cache_scope, self.cfg.cache_window = self.wid, self.context.epoch

    async def stream_event(self, kind, payload):
        await self.reply_text.flush()
        await run_io(self.event, kind, payload)

    def event(self, kind, payload):
        if kind == "draft_change":
            # Publish the updated draft only once its paired tool result is
            # recoverable. One operation can change more than one card.
            self.draft_events.append((kind, payload))
            return
        self.edits.event(self.rid, kind, payload)

    @staticmethod
    def usage(provider):
        # last_usage supplies numeric zeros for legacy accounting; the transport
        # history preserves unknown cache counters for truthful UI statistics.
        history = getattr(provider, "usage_history", [])
        return copy.deepcopy(history[-1] if history else getattr(provider, "last_usage", {}) or {})

    def save(self, *, events=()):
        self.edits.save_progress(
            self.wid,
            self.rid,
            {
                "working": self.working,
                "base": self.base,
                "current_refs": self.current_refs,
                "context": self.context.storage_payload(),
                "trace": self.trace,
                "pending_calls": self.pending_calls,
                "persona_reads": self.persona_reads,
                "persona_changes": self.persona_changes,
                "calls": self.calls,
                "requests": self.requests,
                "rolled": self.rolled,
                "web_fallback": self.web_session.failed,
            },
            events=(*self.draft_events, *events),
        )
        self.draft_events.clear()

    def web_fallback(self):
        self.definitions = self.web_session.definitions(self.base_tools)
        # Switching only the search executor must not discard this unfinished
        # turn's completed reads/results on a later resume.
        self.context.refresh_tool_policy()
        self.save()
        if self.calls >= (12 if self.legacy else self.cfg.card_author_config.max_steps):
            raise ValueError("本次模型调用额度已用完，可继续使用本地搜索")
        self.calls += 1
        self.requests += 1
        self.event("model_call", {"call": self.requests, "model": self.cfg.model, "search_fallback": True})

    def response(self, provider, text, calls):
        message = {"role": "assistant", "content": text}
        if calls:
            message["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                for c in calls
            ]
        message.update(copy.deepcopy(getattr(provider, "last_assistant_extra_fields", {}) or {}))
        native = getattr(provider, "last_native_response", None)
        if native:
            message["_native_response"] = copy.deepcopy(native)
        message["_response_origin"] = self.context.origin
        message["_response_digest"] = message_digest(message)
        return message

    async def execute_pending(self):
        batch = self.pending_calls
        if not batch:
            return
        calls = batch["assistant"]["tool_calls"]
        returned = {r["tool_call_id"] for r in batch.get("results", [])}
        for index, call in enumerate(calls):
            if call["id"] in returned:
                continue
            name, args = call["function"]["name"], call["function"]["arguments"]
            action = f"{self.rid}:{call['id']}"
            started = time.monotonic()
            await run_io(
                self.event,
                "tool_started",
                {
                    "action_id": action,
                    "tool": name,
                    "arguments": args[:4000],
                    "arguments_truncated": len(args) > 4000,
                },
            )
            status = "completed"
            try:
                if (self.context.must_rollover or batch.get("forced")) and (
                    name != "new_context" or len(calls) != 1
                ):
                    raise ValueError("上下文已满，只能单独调用 new_context")
                if len(calls) != 1 and any(c["function"]["name"] == "new_context" for c in calls):
                    raise ValueError("new_context 必须单独调用，当前混合批次不执行")
                result = await self.tools.execute(name, args)
            except asyncio.CancelledError:
                await run_io(
                    self.event,
                    "tool_finished",
                    {
                        "action_id": action,
                        "tool": name,
                        "status": "cancelled",
                        "detail": "工具中断，尚未提交",
                    },
                )
                raise
            except Exception as error:
                status = "error"
                result = {"error": self.context.view.text(str(error))}
            encoded = dump(result)
            result_message = {"role": "tool", "tool_call_id": call["id"], "content": encoded}
            if status == "error":
                result_message["_tool_error"] = True
            elif name == "read_history":
                batch.setdefault("image_history", []).append(result["ref"])
            batch.setdefault("results", []).append(result_message)
            self.context.messages.append(result_message)
            self.trace.append(result_message)
            event = {
                "action_id": action,
                "tool": name,
                "status": status,
                "result": encoded[:4000],
                "detail": result.get("error", ""),
                "result_truncated": len(encoded) > 4000,
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
            # Rollover and image replay need a durable last result before
            # further work. Ordinary batches can clear pending in that write.
            finished = index + 1 == len(calls) and not self.rolled and not batch.get("image_history")
            if finished:
                self.pending_calls = None
            await run_io(self.save, events=[("tool_finished", event)])
            if finished:
                return batch["results"]
        for ref in batch.get("image_history", []):
            self.context.recall_images(ref)
        self.pending_calls = None
        events = []
        if self.rolled:
            await run_io(self.context.rollover)
            self.persona_reads = {}
            self.rolled = False
            self.request_context.window_id = self.context.epoch
            self.cfg.cache_window = self.context.epoch
            events.append(("context_rollover", {"window": self.working["state"].get("window", 0)}))
        await run_io(self.save, events=events)
        return batch["results"]

    def archived_trace(self):
        # Rejected inputs and later read_history results can contain the very
        # handle that was rejected. Only this read-only archive may retain it.
        # Draft writes and the final reply still require valid references.
        view = self.context.view
        result = []
        for message in self.trace:
            item = {
                k: copy.deepcopy(v)
                for k, v in message.items()
                if k in {"role", "content", "tool_calls", "tool_call_id", "_tool_error", "web_sources"}
            }
            if isinstance(item.get("content"), str):
                item["content"] = view.restore_text(item["content"], diagnostic=True)
            for call in item.get("tool_calls", []):
                function = call["function"]
                function["arguments"] = view.restore_text(function["arguments"], diagnostic=True)
            result.append(item)
        return result

    def commit(self, provider, text, assistant=None):
        reports = []
        for item in self.working["cards"]:
            validate = validate_worldbook_document if is_worldbook(item) else validate_document
            entries = validate(item["document"])
            reports.append({"card_ref": item["ref"], **diagnostics(item["document"], entries)})
        response = self.context.view.restore(text)
        if assistant:  # A closing tool batch is already in the context and trace.
            self.context.messages.append(assistant)
            self.trace.append(assistant)
        self.event(
            "context_stats",
            self.context.request_stats(self.context.usage()),
        )
        with self.store.publishing(self.rid) as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.edits.check(db, self.wid, self.request["expected_revision"], idle=False)
            self.tools.commit_personas(db)
            if self.persona_changes:
                self.context.update("persona_changes", [], "待保存的用户角色已全部保存到用户角色库：")
            existing = {card["ref"]: card for card in workspace["cards"]}
            changed = False
            for item in self.working["cards"]:
                previous = existing.get(item["ref"])
                # Portrait edits live in the container source, outside the card JSON,
                # but must be undone as the same complete round as text edits.
                if previous and (
                    not same_json(previous["document"], item["document"])
                    or portrait_digest(previous["source"]) != portrait_digest(item["source"])
                ):
                    self.edits.version(db, self.wid, previous, self.request["text"])
                    changed = True
            if (
                changed
                or workspace["cards"] != self.working["cards"]
                or not same_json(workspace["state"], self.working["state"])
            ):
                workspace.update(self.working)
                self.edits.write(db, workspace)
            else:
                # A consultation can leave megabytes of draft data unchanged.
                db.execute(
                    "UPDATE card_author_conversations SET updated=? WHERE id=?", (time.time(), self.wid)
                )
            history_ref = self.edits.message(db, self.wid, "assistant", response, self.rid)
            self.context.seen[history_ref] = None
            self.context.final_reply(history_ref)
            db.execute(
                "INSERT OR REPLACE INTO card_edit_contexts VALUES (?,?)",
                (self.wid, dump(self.context.storage_payload())),
            )
            db.execute(
                "INSERT OR REPLACE INTO card_author_traces VALUES (?,?)",
                (self.rid, dump(self.archived_trace())),
            )
            db.execute("DELETE FROM card_author_progress WHERE workspace=?", (self.wid,))
            db.execute(
                "UPDATE card_edit_runs SET status='completed',response=? WHERE id=?", (response, self.rid)
            )
            self.edits.event(
                self.rid,
                "completed",
                {
                    "validation": reports[0] if len(reports) == 1 else reports,
                    "usage": self.usage(provider),
                    "calls": self.calls,
                },
                db=db,
            )

    def _prepare_request(self):
        messages = self.context.prepare()
        events = []
        if self.context.must_rollover:
            events.append(
                ("context_warning", {"message": "编辑上下文达到窗口上限，要求换窗；原文仍完整保留"})
            )
        stats = self.context.request_stats(self.context.last_usage)
        events.extend(
            [
                ("model_call", {"call": self.requests, "model": self.cfg.model}),
                ("context_stats", stats),
            ]
        )
        self.save(events=events)
        return messages, stats

    def _record_usage(self, provider):
        self.event(
            "context_stats",
            {**self.context.request_stats(self.context.usage()), "usage": self.usage(provider)},
        )

    async def run(self, provider):
        configure_operation(provider, self.request_context, self.stream_event, "card_author")
        await run_io(self.event, "started", {})
        if self.context.reason:
            await run_io(self.event, "context_baseline", self.request_context.audit())
        await self.execute_pending()
        maximum = 12 if self.legacy else self.cfg.card_author_config.max_steps
        # Text accompanying a tool call predates its result. Only a later
        # response can interpret a check, a failed read or a context switch.
        for _ in range(maximum):
            if self.calls >= maximum:
                break
            self.calls += 1
            self.requests += 1
            messages, stats = await run_io(self._prepare_request)
            options = {"parallel_tool_calls": False}
            if self.context.must_rollover:
                options["tool_choice"] = {"type": "function", "function": {"name": "new_context"}}
            outbound = (
                await asyncio.to_thread(materialize_images, messages, self.store, self.wid, self.files)
                if stats["image_count"]
                else messages
            )
            chunks = self.web_session.chat(
                provider,
                await run_io(provider_messages, provider, outbound, self.cfg),
                self.context.request_tools() if self.context.must_rollover else self.base_tools,
                extra_body=options,
                on_fallback=lambda: run_io(self.web_fallback),
            )
            text = await self.reply_text.collect(chunks)
            # Do not lose an already accepted tool batch to cancellation
            # while its usage is being recorded. Save before executing it.
            _, cancelled = await settled_call(self._record_usage, provider)
            calls = getattr(provider, "last_tool_calls", []) or []
            if cancelled is not None and not calls:
                raise cancelled
            completion = provider.last_completion
            if completion.action == "incomplete":
                raise ValueError(completion_message("模型回复未完整结束，本轮进度保留", completion))
            if len(calls) > 16 or len({c.id for c in calls}) != len(calls) or any(not c.id for c in calls):
                raise ValueError("无效的工具调用序列，本轮进度保留")
            for call in calls:
                try:
                    args = json.loads(call.arguments)
                    if not isinstance(args, dict):
                        raise ValueError()
                except (ValueError, TypeError):
                    raise ValueError("模型工具参数不是合法 JSON 对象；本轮进度保留") from None
            assistant = self.response(provider, text, calls)
            ended = completion.action == "end"
            if not calls:
                if self.context.must_rollover:
                    self.context.messages.extend(
                        [
                            assistant,
                            {
                                "role": "system",
                                "message_type": "reply_correction",
                                "runtime_phase": "body",
                                "content": "回复未提交，当前必须先单独调用 new_context 换窗。",
                            },
                        ]
                    )
                    continue
                if not ended:
                    self.context.messages.append(assistant)
                    self.trace.append(assistant)
                    continue
                if not text.strip():
                    raise ValueError("模型没有返回完整说明，本轮进度保留")
                await run_commit(self.commit, provider, text, assistant)
                return
            self.context.messages.append(assistant)
            self.trace.append(assistant)
            self.pending_calls = {"assistant": assistant, "results": [], "forced": self.context.must_rollover}
            await run_io(self.save)
            if cancelled is not None:
                raise cancelled
            results = await self.execute_pending()
            if ended:
                errors = {
                    r["tool_call_id"]: json.loads(r["content"])["error"]
                    for r in results
                    if r.get("_tool_error")
                }
                rejected = []
                for call in calls:
                    if call.id in errors and call.name in WRITE_TOOLS:
                        args = json.loads(call.arguments)
                        rejected.append(
                            f"{args.get('card_ref') or args.get('persona_ref') or ''} {call.name}（{errors[call.id]}）".strip()
                        )
                if rejected:
                    previous = {c["ref"]: c for c in self.base["cards"]}
                    changed = [
                        c["ref"] for c in self.working["cards"] if not same_json(c, previous.get(c["ref"]))
                    ]
                    changed.extend(self.persona_changes)
                    raise PendingWrite(
                        f"待续。已暂存变更：{'、'.join(changed) or '无'}。未执行成功：{'、'.join(rejected)}。可继续、补充要求或丢弃进度。"
                    )
                # Retain the one-request legacy single-card write protocol.
                # For the workspace, even an end signal with calls needs a
                # follow-up. Never commit a guess about the last tool result.
                if self.legacy and text.strip() and all(c.name in WRITE_TOOLS for c in calls):
                    await run_commit(self.commit, provider, text)
                    return
        raise ValueError("本次模型调用额度已用完，进度已保留；可继续或补充要求")
