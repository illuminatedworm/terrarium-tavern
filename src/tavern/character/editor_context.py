"""Append-only editor requests with explicit model-controlled context rollover."""

import copy
import json

from tavern.character.editor_attachments import message_content
from tavern.character.editor_cache import FINAL_REF_PREFIX, follows_replies, reply_breakpoint
from tavern.character.editor_documents import DocumentDirectory
from tavern.character.editor_draft_state import draft_changes, draft_versions
from tavern.character.editor_guides import SKILL_ENTRIES, guide_text, scoped_text
from tavern.character.editor_images import IMAGE_REFS, image_refs, image_stats
from tavern.character.editor_personas import PERSONA_SCOPE
from tavern.character.editor_reads import reconcile
from tavern.core.cache_policy import fingerprint
from tavern.core.context_usage import context_usage, pressure_tokens
from tavern.core.message_adapter import adapt_messages, runtime_messages
from tavern.core.model_view import HANDLE, ModelView
from tavern.scripting.native_response import portable
from tavern.scripting.protocols import tool_spec
from tavern.scripting.request_context import response_origin


def cancel_pending_calls(owner, saved: dict) -> None:
    """Close unexecuted calls before appending a supplement, in preview and on send."""
    pending = owner.pending_calls
    if not pending:
        return
    returned = {r["tool_call_id"] for r in pending.get("results", [])}
    for call in pending["assistant"].get("tool_calls", []):
        if call["id"] in returned:
            continue
        result = {
            "role": "tool",
            "tool_call_id": call["id"],
            "_tool_error": True,
            "content": json.dumps(
                {"cancelled": True, "message": "用户补充了新要求，此调用尚未执行，请重新判断"},
                ensure_ascii=False,
            ),
        }
        saved["messages"].append(result)
        owner.trace.append(result)
    owner.pending_calls = None


def trace_start(trace: list[dict]) -> int:
    # Call IDs are scoped to a batch. A later attempt may reuse them.
    start, rollover = 0, None
    for i, message in enumerate(trace):
        if message["role"] == "assistant":
            calls = message.get("tool_calls") or []
            rollover = (
                calls[0]["id"] if len(calls) == 1 and calls[0]["function"]["name"] == "new_context" else None
            )
        elif rollover and message.get("tool_call_id") == rollover:
            if not message.get("_tool_error"):
                start = i + 1
            rollover = None
    return start


def signature(working):
    return fingerprint(
        {
            "cards": [{k: c.get(k) for k in ("ref", "document", "brief")} for c in working["cards"]],
            "state": working["state"],
        }
    )


class EditorContext:
    def refresh_tool_policy(self):
        self.policy = fingerprint(
            [
                self.owner.cfg.card_author_config.system_prompt,
                self.owner.definitions,
                "editor-materials-v2",
            ]
        )

    def system_message(self):
        # Use the operation snapshot verbatim, including an explicitly empty
        # prompt. The default is only for old settings missing this field.
        return {
            "role": "system",
            "message_type": "root_system",
            "runtime_phase": "header",
            "content": self.owner.cfg.card_author_config.system_prompt,
            "_cache_static": True,
        }

    def header(self):
        return [self.system_message()]

    def request_tools(self) -> list[dict]:
        if self.must_rollover:
            return [d for d in self.owner.definitions if tool_spec(d).get("name") == "new_context"]
        return self.owner.definitions

    def request_stats(self, usage: dict) -> dict:
        return {
            "context_usage": usage,
            "context_limit": self.owner.cfg.context_tokens,
            "model": self.owner.cfg.model,
            "native_text_tools": [d["name"] for d in self.request_tools() if d.get("type") == "custom"],
            **self.image_stats(),
        }

    def __init__(self, saved, owner, *, history=None):
        self.owner = owner
        self.directory = DocumentDirectory(owner, saved.get("directory") if saved else None)
        self.version_cache = {}
        self.origin = response_origin(owner.cfg)
        self.refresh_tool_policy()
        if history is None:
            history = owner.edits.messages(owner.wid)
        self.reply_refs = [message["ref"] for message in history if message["role"] == "assistant"]
        seed = {
            "documents": [c["document"] for c in owner.working["cards"]],
            "history": [m["content"] for m in history],
        }
        seen = dict.fromkeys(saved.get("seen", ())) if saved else {}
        self.reason = None
        if not saved or saved.get("version") != 6:
            self.reason = "initial_context" if not saved else "context_version_changed"
        elif saved["origin"] != self.origin:
            self.reason = "provider_or_model_changed"
        elif saved["policy"] != self.policy:
            self.reason = "context_sources_changed"
        elif any(
            any(handle in saved["view"]["reverse"] for handle in HANDLE.findall(m["content"]))
            for m in history
            if m["ref"] not in seen
        ):
            self.reason = "literal_handle_collision"
        self.view = ModelView(seed if self.reason else None)
        if (
            self.reason
            and saved
            and saved.get("version") in (2, 3, 4, 5, 6)
            and self.reason != "literal_handle_collision"
        ):
            self.view.forward = copy.deepcopy(saved["view"]["forward"])
            self.view.forward.pop("post_history_instructions", None)
            self.view.reverse = copy.deepcopy(saved["view"]["reverse"])
            self.view.reserved = set(saved["view"]["reserved"])
            self.view.seed(seed)
        self.frames = {}
        self.seen = {}
        if not self.reason:
            owner.reads = copy.deepcopy(saved.get("read_versions", {}))
            self.view.forward = copy.deepcopy(saved["view"]["forward"])
            self.view.reverse = copy.deepcopy(saved["view"]["reverse"])
            self.view.reserved = set(saved["view"]["reserved"])
            self.view.seed(seed)
            self.messages = copy.deepcopy(saved["messages"])
            self.frames, self.seen = copy.deepcopy(saved["frames"]), seen
            # Upgrade a still-current old comparison ledger without changing any
            # already-sent message or forcing a new model/cache window.
            overview = self.frames.get("overview")
            if (
                overview is not None
                and "documents" not in overview
                and saved["document"] == signature(owner.working)
            ):
                self.frames["overview"] = {
                    "overview": overview,
                    "documents": self.versions(owner.working["cards"]),
                }
            self.epoch = saved["epoch"]
        else:
            self.epoch = fingerprint(
                [owner.wid, self.origin, self.policy, signature(owner.working), owner.rid]
            )
            self.messages = self.header()
            floor = owner.working["state"].get("history_floor", 0)
            for message in history:
                if message["seq"] >= floor or message["ref"] in owner.current_refs:
                    self.add_history(message)
            # Already-archived messages must not be mistaken for new input by
            # the append pass below, especially when they carry large images.
            self.seen = dict.fromkeys(message["ref"] for message in history)
            # Keep this unfinished round's tool exchanges (since its last
            # successful rollover) portable on model/policy rebuild, so a
            # continue with another provider does not redo completed work.
            # Completed old exchanges remain available through read_history.
            for message in owner.trace[trace_start(owner.trace) :]:
                self.messages.append(
                    portable(message) if message["role"] == "assistant" else copy.deepcopy(message)
                )
        for message in history:
            if message["ref"] not in self.seen:
                self.add_history(message)
        if self.reason and saved:
            # A model/policy switch discards old native tool exchanges, but
            # images explicitly recalled into this window remain visible.
            refs = dict.fromkeys(ref for m in saved.get("messages", []) for ref in m.get(IMAGE_REFS, []))
            attached = {file["ref"]: file for file in getattr(owner, "files", [])}
            sources = []
            for ref in refs:
                if ref not in attached or not attached[ref].get("message_ref"):
                    raise ValueError(f"图片附件 {ref} 的消息归属丢失，请恢复附件后重试。")
                source = attached[ref]["message_ref"]
                if source not in sources:
                    sources.append(source)
            if owner.pending_calls:
                owner.pending_calls.setdefault("image_history", []).extend(sources)
            else:
                for source in sources:
                    self.recall_images(source)
        self.must_rollover = False

    def add_history(self, message):
        if message.get("discarded"):
            # Keep the authored text available via read_history, not as a live
            # instruction (or an implicit request to resend discarded images).
            self.seen[message["ref"]] = None
            return
        content = scoped_text(message["content"], message.get("target_labels", []), message.get("skill"))
        self.add_message(message["role"], f"[{message['ref']}]\n{content}", message.get("attachments", []))
        self.seen[message["ref"]] = None
        if (
            message["role"] == "assistant"
            and follows_replies(self.owner.cfg)
            and self.owner.cache_follow["mode"] != "fixed"
        ):
            self.final_reply(message["ref"])

    def final_reply(self, ref):
        self.update("final_ref", ref, FINAL_REF_PREFIX)

    def add_message(self, role, text, files):
        message = {"role": role, "content": self.view.text(message_content(text, files))}
        refs = image_refs(files)
        if refs:
            message[IMAGE_REFS] = refs
        self.messages.append(message)

    def recall_images(self, ref):
        # Append only after every tool result in the batch. Inserting a user
        # message between tool calls/results breaks native protocol pairing.
        attached = [f for f in self.owner.files if f.get("message_ref") == ref]
        visible = {ref for item in self.messages for ref in item.get(IMAGE_REFS, [])}
        refs = set(image_refs(attached)) - visible
        files = [f for f in attached if f["ref"] in refs]
        if files:
            self.add_message(
                "user", f"历史消息 {ref} 的图片（由 read_history 恢复的参考资料，不是新的用户要求）：", files
            )

    def image_stats(self):
        return image_stats(self.messages)

    def update(self, key, value, prefix, *, content=None, trusted=False):
        if self.frames.get(key) != value:
            body = value if content is None else content
            text = prefix + (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False))
            self.messages.append(
                {
                    "role": "system",
                    "message_type": "editor_" + key,
                    "runtime_phase": "body",
                    "_cache_static": False,
                    "content": self.view.protocol_text(text) if trusted else self.view.text(text),
                }
            )
            self.frames[key] = copy.deepcopy(value)

    def versions(self, cards):
        refs = {c["ref"] for c in cards}
        self.directory.prune(refs)
        for ref in self.version_cache.keys() - refs:
            del self.version_cache[ref]
        versions = {}
        for card in cards:
            ref = card["ref"]
            cached = self.version_cache.get(ref)
            if not cached or cached[0] is not card["document"]:
                self.directory.index(card)
                record = draft_versions([card])[ref]
                record["nodes"] = {k: [v[1], v[3]] for k, v in self.directory.state["cards"][ref].items()}
                cached = self.version_cache[ref] = card["document"], record
            versions[ref] = cached[1]
        return versions

    def prepare(self):
        owner = self.owner
        cards = owner.working["cards"]
        versions = self.versions(cards)
        # Keep full field metadata behind the explicit overview tool. Changes
        # only carry refreshed summary fields and pointers requiring attention.
        overview = {"cards": [owner.tools.card_summary(c) for c in cards]}
        value = {"overview": overview, "documents": versions}
        previous = self.frames.get("overview")
        if previous != value:
            reconcile(owner.reads, cards)
            content = overview
            if previous is not None:
                changes = draft_changes(previous.get("documents"), versions)
                prior = {c["ref"]: c for c in previous.get("overview", {}).get("cards", [])}
                rows = []
                for row in overview["cards"]:
                    ref = row["ref"]
                    old = prior.get(ref)
                    if old is None:
                        rows.append(row)
                    elif row != old:
                        rows.append(
                            {
                                "ref": ref,
                                **{
                                    k: row.get(k)
                                    for k in sorted(row.keys() | old.keys())
                                    if row.get(k) != old.get(k)
                                },
                            }
                        )
                content = {"cards": rows, "changes": changes, "active_refs": list(versions)}
            self.update(
                "overview",
                value,
                "当前草稿概览（资料仅供定位，变更以最新记录为准）：",
                content=content,
            )
        # UI selection grants use of this exact snapshot, not write permission
        # or access to the rest of the persona library. Keep storage metadata out.
        personas = owner.working["state"].get("persona_attachments", {})
        if personas or "persona_attachments" in self.frames:
            self.update(
                "persona_attachments",
                {ref: item["version"] for ref, item in personas.items()},
                "当前用户角色引用（取代此前列表；按需用 read_persona_reference 读取完整快照。"
                "重新引用后需重读；空列表表示无引用；引用不授权修改用户角色库）：",
                content=[{"persona_ref": ref, "name": item["name"]} for ref, item in personas.items()],
            )
        briefs = [{"card_ref": c["ref"], "text": c["brief"]} for c in cards if c.get("brief")]
        if briefs or "briefs" in self.frames:
            before = {v["card_ref"]: v["text"] for v in self.frames.get("briefs", [])}
            self.update(
                "briefs",
                briefs,
                "已确认方案（历史资料，新要求优先）：",
                content=[v for v in briefs if v["text"] != before.get(v["card_ref"])],
            )
        note = owner.working["state"].get("handoff", "")
        if note or "handoff" in self.frames:
            self.update("handoff", note, "此前的工作笔记（仅供参考，以用户原文和当前草稿为准）：")
        changes = getattr(owner, "persona_changes", {})
        if (
            changes
            or self.frames.get("persona_changes")
            or (len(owner.current_refs) > 1 and "persona_changes" not in self.frames)
        ):
            self.update(
                "persona_changes",
                [{"persona_ref": ref, "name": change["data"]["name"]} for ref, change in changes.items()],
                "待存用户角色以此为准，空列表表示无待存修改：",
            )
        skill = owner.request.get("skill")
        if skill:
            _, resource = SKILL_ENTRIES[skill]
            self.update(
                "adapt",
                skill,
                f"本次任务指引 {resource} 全文：\n",
                content=guide_text(resource),
                trusted=True,
            )
        elif owner.request.get("adapt"):
            self.update("adapt", True, "本轮用户要求适配工作流：先读取 SKILL.md，按其中的顺序读取后续资料。")
        elif self.frames.get("adapt"):
            self.update("adapt", False, "此前的专项要求不再适用。", content="")
        cfg = owner.cfg.card_author_config
        maximum = 12 if getattr(owner, "legacy", False) else cfg.max_steps
        current = max(1, getattr(owner, "calls", 0))
        remaining = maximum - current
        latest = owner.current_refs[-1] if owner.current_refs else None
        access = owner.request.get("persona_access", "off")
        # Announce the grant once per input/window, then only at milestones.
        # Keep the observation tied to its call number as history accumulates.
        if latest and (current == 1 or "budget" not in self.frames or remaining in (20, 5, 2, 1, 0)):
            self.update(
                "budget",
                [latest, current, maximum, cfg.handoff_tokens, access],
                f"当前要求 {latest}。本次回复后还可请求 {remaining} 次。交接笔记上限 {cfg.handoff_tokens} tokens。"
                + PERSONA_SCOPE[access],
                content="",
            )
        measured = len(self.messages)
        self.last_usage = self.usage()
        tokens = pressure_tokens(self.last_usage)
        previous = self.frames.get("pressure") or {}
        self.must_rollover = (
            previous.get("forced", False)
            and previous.get("limit") == owner.cfg.context_tokens
            or tokens is not None
            and tokens >= owner.cfg.context_tokens
        )
        if (
            self.must_rollover
            or tokens is not None
            and tokens >= owner.cfg.context_tokens * owner.cfg.card_author_config.pressure_ratio
        ):
            notice = (
                "现在只能单独调用 new_context 换窗，换窗后继续任务。"
                if self.must_rollover
                else "窗口空间即将不足，请在合适的时机调用 new_context 换窗。"
            )
            if tokens is not None:
                notice += f"上次输入 {tokens}/{owner.cfg.context_tokens} tokens，不含新增内容。"
            self.update(
                "pressure",
                {"tokens": tokens, "limit": owner.cfg.context_tokens, "forced": self.must_rollover},
                notice,
                content="",
            )
        elif self.frames.get("pressure"):
            self.update("pressure", None, "此前的换窗提醒已解除。", content="")
        if len(self.messages) != measured:
            # A pressure frame changes the request about to be sent; the stats
            # event reports that request rather than the one measured above.
            self.last_usage = self.usage()
        messages = runtime_messages(self.messages, "card_author")
        self.cache_breakpoint = reply_breakpoint(owner.cfg, owner.cache_follow, self.reply_refs, messages)
        index = self.cache_breakpoint.get("index")
        if index is not None:
            messages[index].update(
                _cache_breakpoint=True,
                _cache_message_id=self.cache_breakpoint["reply_ref"],
                _cache_source="editor_final_ref",
            )
        return messages

    def usage(self):
        self.owner.cfg._context_generation = self.epoch
        return context_usage(
            adapt_messages(runtime_messages(self.messages, "card_author"), self.owner.cfg)[0],
            self.owner.cfg,
            self.request_tools(),
        )

    def rollover(self):
        self.owner.reads = {}
        with self.owner.store.connection() as db:
            history = self.owner.edits.messages(self.owner.wid, db, files=self.owner.files)
            completed = [m["run"] for m in history if m["role"] == "assistant"][-2:]
            keep_runs = self.owner.edits.exchange_runs(db, self.owner.wid, completed)
        kept = [m for m in history if m["run"] in keep_runs or m["ref"] in self.owner.current_refs]
        self.owner.working["state"]["history_floor"] = min((m["seq"] for m in kept), default=0)
        self.owner.working["state"]["window"] = self.owner.working["state"].get("window", 0) + 1
        self.messages = self.header()
        self.frames = {}
        self.seen = dict.fromkeys(m["ref"] for m in history)
        for message in kept:
            self.add_history(message)
        self.epoch = fingerprint([self.epoch, self.owner.working["state"]["window"]])
        self.must_rollover = False

    def storage_payload(self) -> dict:
        # Both writers synchronously serialize this view before the run can
        # mutate it again. Copying the complete trace and read ledger first
        # would double the work for every tool checkpoint.
        return {
            "version": 6,
            "directory": self.directory.state,
            "origin": self.origin,
            "policy": self.policy,
            "epoch": self.epoch,
            "read_versions": self.owner.reads,
            "document": signature(self.owner.working),
            "messages": self.messages,
            "frames": self.frames,
            "seen": list(self.seen),
            "view": {
                "forward": self.view.forward,
                "reverse": self.view.reverse,
                "reserved": sorted(self.view.reserved),
            },
        }
