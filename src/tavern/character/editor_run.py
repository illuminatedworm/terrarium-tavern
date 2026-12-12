"""Recoverable native tool loop, isolated from all roleplay sessions."""

import asyncio
import copy
import json
import time

from tavern.character.card_workflow import diagnostics, validate_document
from tavern.character.editor_context import EditorContext
from tavern.character.editor_images import materialize_images, portrait_digest
from tavern.character.editor_tools import EditorTools, tool_definitions
from tavern.character.editor_worldbook import is_worldbook, validate_worldbook_document
from tavern.core.json_values import same_json
from tavern.core.message_adapter import provider_messages
from tavern.scripting.native_response import completion_message, message_digest
from tavern.scripting.request_context import ProviderRequestContext, configure_operation
from tavern.storage.store import dump
from tavern.web.client import WebTools
from tavern.web.cloud import WebSession


class PendingWrite(ValueError):
    """A native final response included a rejected write; only the user can resume."""


WRITE_TOOLS = {
    "create_draft",
    "patch_draft",
    "set_text_field",
    "edit_document_text",
    "transfer_document",
    "set_opening",
    "set_portrait",
    "revert_draft",
    "create_persona",
    "update_persona",
}


class EditorRun:
    def __init__(self, service, rid, workspace, cfg, request, progress):
        self.service, self.store, self.edits, self.rid = service, service.store, service.edits, rid
        self.wid, self.request, self.cfg = workspace["id"], request, cfg
        self.environment = workspace.get("environment")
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
        self.trace = progress.get("trace", []) if progress else []
        self.pending_calls = progress.get("pending_calls") if progress else None
        saved = progress["context"] if progress else self.edits.context(self.wid)
        self.rolled = bool(progress and progress.get("rolled"))
        self.web_session = WebSession(
            self.cfg.card_author_config.web.mode,
            self.cfg,
            "card_author",
            self.event,
            failed=bool(progress and progress.get("web_fallback")),
        )
        self.definitions = self.web_session.definitions(tool_definitions())
        self.web = WebTools(
            self.cfg.web,
            self.cfg.network,
            service.web_transport,
            mode=self.cfg.card_author_config.web.mode,
            event=self.event,
        )
        # Steering must close an old batch before a new user message reaches the
        # provider. Never execute a stale proposed mutation after changed intent.
        if progress and self.request.get("text", "").strip() and self.pending_calls:
            returned = {r["tool_call_id"] for r in self.pending_calls.get("results", [])}
            for call in self.pending_calls["assistant"].get("tool_calls", []):
                if call["id"] not in returned:
                    result = {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "_tool_error": True,
                        "content": dump(
                            {"cancelled": True, "message": "用户补充了新要求，此调用尚未执行，请重新判断"}
                        ),
                    }
                    saved["messages"].append(result)
                    self.trace.append(result)
            self.pending_calls = None
        self.context = EditorContext(saved, self)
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

    def event(self, kind, payload):
        self.edits.event(self.rid, kind, payload)

    @staticmethod
    def usage(provider):
        # last_usage supplies numeric zeros for legacy accounting; the transport
        # history preserves unknown cache counters for truthful UI statistics.
        history = getattr(provider, "usage_history", [])
        return copy.deepcopy(history[-1] if history else getattr(provider, "last_usage", {}) or {})

    def save(self):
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
        )

    def web_fallback(self):
        self.definitions = self.web_session.definitions(tool_definitions())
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
            self.event(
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
                self.event(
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
            # State plus paired result are one persisted fact; resumes skip it.
            self.save()
            self.event(
                "tool_finished",
                {
                    "action_id": action,
                    "tool": name,
                    "status": status,
                    "result": encoded[:4000],
                    "detail": result.get("error", ""),
                    "result_truncated": len(encoded) > 4000,
                    "duration_ms": round((time.monotonic() - started) * 1000),
                },
            )
        for ref in batch.get("image_history", []):
            self.context.recall_images(ref)
        self.pending_calls = None
        if self.rolled:
            self.context.rollover()
            self.persona_reads = {}
            self.rolled = False
            self.request_context.window_id = self.context.epoch
            self.cfg.cache_window = self.context.epoch
            self.event("context_rollover", {"window": self.working["state"].get("window", 0)})
        self.save()
        return batch["results"]

    def archived_trace(self):
        result = []
        for message in self.trace:
            item = {
                k: copy.deepcopy(v)
                for k, v in message.items()
                if k in {"role", "content", "tool_calls", "tool_call_id", "_tool_error", "web_sources"}
            }
            if isinstance(item.get("content"), str):
                item["content"] = self.context.view.restore(item["content"])
            for call in item.get("tool_calls", []):
                call["function"]["arguments"] = self.context.view.restore(call["function"]["arguments"])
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
            {
                "context_usage": self.context.usage(),
                "context_limit": self.cfg.context_tokens,
                "model": self.cfg.model,
                **self.context.image_stats(),
            },
        )
        with self.store.connection() as db:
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

    async def run(self, provider):
        configure_operation(provider, self.request_context, self.event, "card_author")
        self.event("started", {})
        if self.context.reason:
            self.event("context_baseline", self.request_context.audit())
        await self.execute_pending()
        maximum = 12 if self.legacy else self.cfg.card_author_config.max_steps
        # The final answer is this run's last prose, possibly written beside the
        # closing tool batch; intermediate prose stays in the activity log.
        reply = ""
        for _ in range(maximum):
            if self.calls >= maximum:
                break
            self.calls += 1
            self.requests += 1
            messages = self.context.prepare()
            if self.context.must_rollover:
                self.event("context_warning", {"message": "编辑上下文达到窗口上限，要求换窗；原文仍完整保留"})
            self.save()
            self.event("model_call", {"call": self.requests, "model": self.cfg.model})
            image_stats = self.context.image_stats()
            self.event(
                "context_stats",
                {
                    "context_usage": self.context.last_usage,
                    "context_limit": self.cfg.context_tokens,
                    "model": self.cfg.model,
                    **image_stats,
                },
            )
            text = ""
            options = {"parallel_tool_calls": False}
            if self.context.must_rollover:
                options["tool_choice"] = {"type": "function", "function": {"name": "new_context"}}
            outbound = (
                await asyncio.to_thread(materialize_images, messages, self.store, self.wid, self.files)
                if image_stats["image_count"]
                else messages
            )
            async for chunk in self.web_session.chat(
                provider,
                provider_messages(provider, outbound, self.cfg),
                tool_definitions(),
                extra_body=options,
                on_fallback=self.web_fallback,
            ):
                if chunk is None:
                    text = ""
                elif chunk:
                    text += chunk
                    self.event("text", {"text": chunk})
            self.event(
                "context_stats",
                {
                    "context_usage": self.context.usage(),
                    "context_limit": self.cfg.context_tokens,
                    "model": self.cfg.model,
                    "usage": self.usage(provider),
                    **self.context.image_stats(),
                },
            )
            calls = getattr(provider, "last_tool_calls", []) or []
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
            if text.strip():
                reply = text
            # As in story generation, only the native end signal completes the round; a
            # response yielding for tools continues even when it carries prose.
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
                if not reply.strip():
                    raise ValueError("模型没有返回完整说明，本轮进度保留")
                self.commit(provider, reply, assistant)
                return
            self.context.messages.append(assistant)
            self.trace.append(assistant)
            self.pending_calls = {"assistant": assistant, "results": [], "forced": self.context.must_rollover}
            self.save()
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
                # Executed tools stay paired; a resume asks the model again.
                if not reply.strip():
                    raise ValueError("模型没有返回完整说明，本轮进度保留")
                self.commit(provider, reply)
                return
        raise ValueError("本次模型调用额度已用完，进度已保留；可继续或补充要求")
