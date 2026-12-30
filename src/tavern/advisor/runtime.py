"""Durable consultation loop; only an explicit preference edit can touch a story."""

import asyncio
import copy
import json
import time
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from tavern.advisor.config import ModelSource
from tavern.advisor.context import (
    compile_context,
    consultation_body,
    consultation_view,
    context_identity,
    model_choice,
    prepare_history,
    recipient,
    remap_message,
    runtime_config,
)
from tavern.advisor.legacy import legacy_window, resume_identities, verified_recipient
from tavern.advisor.lore import bind_read_anchors
from tavern.advisor.presentation import exchange_activity, public_trace
from tavern.advisor.storage import AdvisorStore
from tavern.advisor.story_window import (
    branch_lore_replay,
    freeze_window,
    frozen_recalls,
    project_images,
    question_position,
)
from tavern.advisor.tools import AdvisorTools, definitions
from tavern.core.async_io import run_commit, run_io, start_queued
from tavern.core.context_usage import context_overflow, exceeds
from tavern.core.message_adapter import provider_messages
from tavern.core.model_selection import ModelSelection
from tavern.core.provider import make_provider, require_model_connection
from tavern.novel.storage import NovelStore
from tavern.scripting.native_response import completion_message, message_digest
from tavern.scripting.request_context import ProviderRequestContext, configure_operation, response_origin
from tavern.storage.snapshot_documents import pack_history
from tavern.storage.store import Conflict, dump, uid
from tavern.storage.stream_text import TextStream
from tavern.web.client import WebTools
from tavern.web.cloud import WebSession


class ConsultationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = ""
    expected_revision: int = Field(ge=0)
    operation_id: str = Field(min_length=1, max_length=128)
    resume_run_id: str | None = None
    compact: bool = False
    image_authorization: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class AdvisorRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)


class OptionsRequest(AdvisorRevisionRequest):
    model_selection: ModelSelection | None = None
    model_source: ModelSource | None = None
    context_strategy: Literal["local", "openai_compact"] | None = None


class AdvisorService:
    def __init__(self, store, retrieval):
        self.store, self.data, self.retrieval = store, AdvisorStore(store), retrieval
        self.novel = NovelStore(store)
        self.tasks, self.provider_factory = {}, None
        self.web_transport = None

    def public(self, sid, *, reader=False, after=0):
        with self.store.connection() as db:
            db.execute("BEGIN")
            session = self.data.story_head(db, sid)
            document = self.store.settings_document(db=db)
            config = document.shared.advisor
            state = self.data.state(db, sid, public=True)
            state["run"] = self.data.latest_run(db, sid, reader=reader)
            run = state["run"]
            if run and run["resumable"] and "recipient" not in run["request"]:
                original = verified_recipient(self.store, db, run["id"], session, state["options"], document)
                if original:
                    run["request"]["recipient"] = original
            # Clear deletes all exchanges. A cursor from a cleared conversation
            # must rebuild the browser's list, even if new exchanges now exist.
            if not reader or (
                after
                and not db.execute(
                    "SELECT 1 FROM advisor_exchanges WHERE session=? AND seq=?", (sid, after)
                ).fetchone()
            ):
                after = 0
            older = (
                {
                    r["seq"]: json.loads(r["story_sources"])
                    for r in db.execute(
                        "SELECT seq,story_sources FROM advisor_exchanges WHERE session=? AND seq<=?",
                        (sid, after),
                    )
                }
                if after
                else {}
            )
            state["exchanges"] = self.data.exchanges(db, sid, after)
            references = {mid for group in older.values() for mid in group}
            for exchange in state["exchanges"]:
                references.update(exchange["story_sources"])
            current_sources = self.data.branch_sources(db, sid, session["head"], references)
        source, selection = model_choice(session, state["options"], document)
        state["effective"] = {
            "model_source": source,
            "model_selection": selection,
            "context_strategy": (state["options"].get("context_strategy") or config.context_strategy)
            if session["channel_origin"] == "chatgpt"
            else "local",
            "channel": session["channel_origin"],
        }

        def stale(record):
            return any(current_sources.get(mid) != value for mid, value in record.items())

        if reader:
            state.update(after=after, stale=[seq for seq, record in older.items() if stale(record)])
        for exchange in state["exchanges"]:
            exchange["story_position"] = len(exchange["story_sources"])
            exchange["stale"] = stale(exchange.pop("story_sources"))
            trace = exchange.pop("trace")
            if reader:
                exchange.update(exchange_activity(trace))
            else:
                exchange["trace"] = public_trace(trace)
        state["context"] = {
            key: state["context"].get(key) for key in ("summary", "through", "created", "strategy")
        }
        return state

    def preview(self, sid, *, local_estimate=False, stats_only=False, image_authorization=None):
        with self.store.connection() as db:
            db.execute("BEGIN")
            document = self.store.settings_document(db=db)
            story = self.data.frozen_story(db, sid, preview=True)
            state = self.data.state(db, sid)
            exchanges = self.data.exchanges(db, sid)
            references = set(state["context"].get("sources", {}))
            for exchange in exchanges:
                references.update(exchange["story_sources"])
            # Recompute only evidence consulted by previous answers or the
            # summary, from this same read snapshot. No preview is persisted.
            sources = self.data.branch_sources(db, sid, story["head"], references)
            novel_access = self.novel.advisor_access(db, sid)
            cfg, config = runtime_config(self.store, story, state["options"], document=document)
            story["advisor_window"] = freeze_window(self.store, db, story, document, cfg)
        image_share = project_images(story, cfg, state["revision"], image_authorization, preview=True)
        web = WebSession(config.web.mode, cfg, "advisor")
        result = compile_context(
            story,
            config,
            cfg,
            exchanges,
            state["context"],
            [],
            web.definitions(
                definitions(
                    novel=bool(novel_access),
                    channels=cfg.retrieval.channels,
                    sealed=bool(story.get("sealed_at")),
                )
            ),
            current_sources=prepare_history(story, exchanges, precomputed=sources),
            stats_only=stats_only,
        )
        result["image_share"] = image_share
        if not stats_only:
            changes = next(
                (
                    m["_advisor_tool_changes"]
                    for m in result["runtime_messages"]
                    if "_advisor_tool_changes" in m
                ),
                None,
            )
            declared = result["tools"]
            if changes:
                hosted = [d for d in declared if d["type"] != "function"]
                top = [*changes["base"], *hosted]
                result["tool_placement"] = {
                    "top_level": [d.get("function", d).get("name", d["type"]) for d in top],
                    "added": [f["name"] for f in changes["add"]],
                    "removed": changes["remove"] if cfg.api_mode == "anthropic" else [],
                }
                declared = [*top, *({"type": "function", "function": f} for f in changes["add"])]
            if local_estimate:
                from tavern.core.local_estimate import attach_local_estimate

                attach_local_estimate(result, cfg, declared_tools=declared)
        return result

    def options(self, sid, request, *, reader=False, after=0):
        with self.store.connection() as db:
            session = self.data.story_head(db, sid)
            row = db.execute("SELECT options FROM advisor_conversations WHERE session=?", (sid,)).fetchone()
            options = json.loads(row[0]) if row else {}
            document = self.store.settings_document(db=db)
        update = request.model_dump(exclude_unset=True, exclude={"expected_revision"})
        if request.model_selection:
            if request.model_source == "story":
                raise ValueError("指定独立模型时请选择独立模型来源")
            update.setdefault("model_source", "independent")
            config = document.shared.advisor
            profile = config.official_model if session["channel_origin"] == "chatgpt" else config.model
            if profile is not None:
                update["model_selection"] = request.model_selection.remember(
                    options.get("model_selection"), profile
                ).model_dump(exclude_defaults=True)
        elif "model_selection" in update:
            # Older clients clear only this field to restore the global choice.
            update.setdefault("model_source", None)
        if update.get("context_strategy") == "openai_compact" and session["channel_origin"] != "chatgpt":
            raise ValueError("只有官方渠道可使用云端 compact")
        runtime_config(self.store, session, {**options, **update}, document=document)
        self.data.update_options(sid, request.expected_revision, update)
        return self.public(sid, reader=reader, after=after)

    def submit(self, sid, request):
        return self.start(self.accept(sid, request))

    def accept(self, sid, request):
        # Compile against one read snapshot. Large committed histories must not
        # hold SQLite's writer lock while narrative generation saves progress.
        def prior_operation(db):
            row = db.execute(
                "SELECT id FROM advisor_runs WHERE session=? AND operation=?", (sid, request.operation_id)
            ).fetchone()
            if row is None:
                return None
            prior = self.data.run(row[0], db=db)
            saved = prior["request"]
            fields = ("expected_revision", "resume_run_id")
            if not request.resume_run_id:
                fields += ("text", "compact", "image_authorization")
            # Resumes require blank text and inherit the old question, compact
            # mode and image grant. Those stored values are not retry inputs.
            if (request.resume_run_id and request.text.strip()) or any(
                saved.get(key) != getattr(request, key) for key in fields
            ):
                raise Conflict("相同 operation_id 不能用于不同咨询请求")
            return prior

        with self.store.connection() as db:
            db.execute("BEGIN")
            if prior := prior_operation(db):
                return prior, None
            session = self.data.story_head(db, sid)
            state = self.data.state(db, sid)
            document = self.store.settings_document(db=db)
            if state["revision"] != request.expected_revision:
                raise Conflict("参谋 agent 对话已改变，请刷新后重试")
            if db.execute(
                "SELECT 1 FROM advisor_runs WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("参谋 agent 正在回答")
            pending = db.execute(
                "SELECT id FROM advisor_runs WHERE session=? AND progress IS NOT NULL",
                (sid,),
            ).fetchone()
            progress = None
            payload = request.model_dump()
            if request.resume_run_id:
                if not pending or pending[0] != request.resume_run_id or request.text.strip():
                    raise Conflict("只能继续最新进度；修改问题请先丢弃旧进度")
                prior = self.data.run(request.resume_run_id, db=db, private=True)
                progress = prior["progress"]
                if (
                    progress.get("preference") is not None
                    and progress["story"]["revision"] != session["revision"]
                ):
                    raise Conflict("故事已改变，旧偏好修改不能继续；请丢弃后重新提问")
                original = prior["request"]
                payload.update(
                    text=original["text"],
                    compact=original.get("compact", False),
                    image_authorization=original.get("image_authorization"),
                )
                if "legacy_recent_exchanges" in original:
                    payload["legacy_recent_exchanges"] = original["legacy_recent_exchanges"]
            elif pending:
                raise Conflict("请先继续或丢弃上次未完成的咨询")
            elif not request.text.strip() and not request.compact:
                raise ValueError("请输入咨询内容")
            frozen_selection = (
                progress["story"] if progress and "model_selection" in progress["story"] else session
            )
            cfg, config = runtime_config(self.store, frozen_selection, state["options"], document=document)
            if not self.provider_factory and not (progress or {}).get("model_completed"):
                require_model_connection(cfg)
            # The composer can switch providers without a story revision. Keep
            # the actual recipient on the small run record for live and resumed UI.
            payload["recipient"] = recipient(cfg)
            identity = context_identity(cfg, config)
            if progress:
                previous = resume_identities(
                    cfg,
                    config,
                    inherited="advisor_window" in progress["story"],
                    prompt=progress.pop("previous_default_prompt", None),
                    mappings=progress.pop("previous_adapter_mappings", None),
                )
                if progress["identity"] not in previous:
                    raise Conflict("参谋 agent 配置已改变，请丢弃旧进度后重新提问")
                progress["identity"] = identity
            rid = uid()
            if progress is None:
                story = self.data.frozen_story(db, sid)
                story["advisor_window"] = freeze_window(self.store, db, story, document, cfg)
                progress = {
                    "story": story,
                    "context": state["context"],
                    "identity": identity,
                    "trace": [],
                    "preference": None,
                    "pending": None,
                    "novel_access": self.novel.advisor_access(db, sid) if not request.compact else None,
                }
            elif "advisor_window" not in progress["story"]:
                story = progress["story"]
                story["advisor_window"] = legacy_window(story, payload["legacy_recent_exchanges"])
            elif "recall_anchors" not in progress["story"]["advisor_window"]:
                # Upgrade a stopped 41/42 projection using only its frozen branch.
                from tavern.story.content_history import content_history

                story = progress["story"]
                window = story["advisor_window"]
                recalled, window["recall_anchors"] = frozen_recalls(story, branch_lore_replay(db, story))
                window.setdefault("recalled_lore", recalled)
                if story["context_strategy"] == "openai_compact":
                    window["messages"], _ = content_history(window["messages"])
            offer = project_images(
                progress["story"],
                cfg,
                state["revision"],
                payload["image_authorization"],
                resume=bool(request.resume_run_id),
            )
            if offer and payload["image_authorization"] is not None:
                payload["image_authorization"] = offer["token"]
            mutable = {k: v for k, v in progress.items() if k != "story"}
            mutable["story_revision"] = progress["story"]["revision"]
            encoded_progress, encoded_story = (
                dump(mutable),
                dump(pack_history(progress["story"], advisor=True)),
            )
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if prior := prior_operation(db):
                return prior, None
            self.data.ensure(db, sid, request.expected_revision)
            live = db.execute(
                "SELECT id,status FROM advisor_runs WHERE session=? AND "
                "(status IN ('queued','running') OR progress IS NOT NULL)",
                (sid,),
            ).fetchone()
            if live and live["status"] in ("queued", "running"):
                raise Conflict("参谋 agent 正在回答")
            if (live["id"] if live else None) != request.resume_run_id:
                raise Conflict("参谋 agent 进度已改变，请刷新后重试")
            if (
                not session["opening_locked"]
                and self.data.story_head(db, sid)["revision"] != session["revision"]
            ):
                raise Conflict("开场所在对话已改变，请重新发起咨询")
            if live:
                db.execute("UPDATE advisor_runs SET progress=NULL WHERE id=?", (live["id"],))
            db.execute(
                "INSERT INTO advisor_runs(id,session,operation,request,status,created,progress) "
                "VALUES (?,?,?,?,'queued',?,?)",
                (rid, sid, request.operation_id, dump(payload), time.time(), encoded_progress),
            )
            # The frozen branch can dwarf each progress update. Keep it on its own
            # pages until progress is released by completion, discard or resume.
            db.execute("INSERT INTO advisor_frozen_stories(run,payload) VALUES (?,?)", (rid, encoded_story))
            # Consultation also consumes the opening; clearing its history must not unlock it.
            db.execute("UPDATE sessions SET opening_locked=1 WHERE id=? AND opening_locked=0", (sid,))
        try:
            owner = AdvisorRun(self, sid, rid, cfg, config, payload, progress)
        except Exception as error:
            self.fail(rid, "error", str(error))
            raise
        return {**self.data.run(rid), "story_revision": progress["story"]["revision"]}, owner

    def start(self, accepted):
        result, owner = accepted
        if owner is not None:
            rid = owner.rid

            task = start_queued(
                lambda: self.run(owner), lambda: self.fail(rid, "cancelled", "已停止，可继续或丢弃本次咨询")
            )
            self.tasks[rid] = task
            task.add_done_callback(lambda _: self.tasks.pop(rid, None))
        return result

    async def run(self, owner):
        provider = None
        try:
            if not await run_io(self.store.begin_run, "advisor_runs", owner.rid):
                return
            if owner.model_completed:
                # A stopped terminal batch or failed commit needs only its
                # unpaired tool results and local writes, never another reply.
                await run_io(owner.event, "started", {})
                await owner.execute_pending()
                await run_commit(owner.finish)
                return
            provider = self.provider_factory() if self.provider_factory else await make_provider(owner.cfg)
            await owner.run(provider)
        except asyncio.CancelledError:
            await run_io(self.fail, owner.rid, "cancelled", "已停止，可继续或丢弃本次咨询")
        except Exception as error:
            await run_io(self.fail, owner.rid, "error", str(error))
        finally:
            if provider:
                await provider.close()

    def fail(self, rid, status, message):
        with self.store.publishing(rid) as db:
            # A late cancellation during provider.close() cannot undo a commit.
            changed = db.execute(
                "UPDATE advisor_runs SET status=?,error=? WHERE id=? AND status IN ('queued','running')",
                (status, message, rid),
            )
            if changed.rowcount:
                self.data.event(rid, status, {"message": message}, db=db)

    async def cancel(self, rid):
        if rid not in self.tasks:
            # Admission can finish before start() registers the task. Recheck
            # registration after waiting for the database writer.
            await run_io(self.fail, rid, "cancelled", "已停止，可继续或丢弃本次咨询")
        task = self.tasks.get(rid)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return await asyncio.to_thread(self.data.run, rid)

    async def cancel_session(self, sid):
        if self.tasks:
            owned = await run_io(self.store.session_tasks, sid, "advisor_runs", list(self.tasks))
            await asyncio.gather(*(self.cancel(rid) for rid in owned))

    async def close(self):
        await asyncio.gather(*(self.cancel(rid) for rid in list(self.tasks)), return_exceptions=True)


class AdvisorRun:
    def __init__(self, service, sid, rid, cfg, config, request, progress):
        self.service, self.store, self.data, self.rid = service, service.store, service.data, rid
        self.reply_text = TextStream(lambda text, _: service.data.event(rid, "text", {"text": text}))
        self.cfg, self.config = cfg, config
        self.sid, self.request = sid, request
        self.story, self.context = progress["story"], progress["context"]
        self.novel_access = progress.get("novel_access")
        self.novel_chars = progress.get("novel_chars", 0)
        self.trace, self.preference, self.pending = (
            progress["trace"],
            progress["preference"],
            progress["pending"],
        )
        self.web_events = progress.get("web_events", [])
        self.web_sources = progress.get("web_sources", [])
        with self.store.connection() as db:
            self.exchanges = self.data.exchanges(db, self.sid)
        self.story_sources = prepare_history(self.story, self.exchanges)
        saved_view = progress if "view" in progress or "references" in progress else self.context
        self.view, self.reference_epoch, self.story_messages, changed = consultation_view(
            self.story, saved_view, self.exchanges, [self.request["text"], self.context.get("summary", "")]
        )
        if changed and saved_view is progress:
            # Both the already paired results and any unexecuted calls still use
            # the saved run's numbering. Call IDs and execution order stay intact.
            self.trace = [remap_message(m, changed) for m in self.trace]
            if self.pending:
                self.pending = remap_message(self.pending, changed)
        if self.context.get("reference_epoch") != self.reference_epoch:
            # Never re-sign an older opaque checkpoint with a newly assigned handle map.
            self.context = {}
        self.web_session = WebSession(
            config.web.mode, cfg, "advisor", self.stream_event, failed=progress.get("web_fallback", False)
        )
        legacy = "legacy_recent_exchanges" in request
        self.base_definitions = definitions(
            novel=bool(self.novel_access),
            legacy=legacy,
            channels=cfg.retrieval.channels,
            sealed=bool(self.story.get("sealed_at")),
        )
        self.definitions = self.web_session.definitions(self.base_definitions)
        self.tools = AdvisorTools(self, legacy=legacy)
        self.web = WebTools(
            cfg.web, cfg.network, service.web_transport, mode=config.web.mode, event=self.stream_event
        )
        self.context_prepared = progress.get("context_prepared", False)
        self.model_completed = progress.get("model_completed", False)
        self.calls = 0
        self.request_context = ProviderRequestContext(
            str(uuid5(NAMESPACE_URL, "advisor:" + self.sid)),
            rid,
            "consultation",
            self.store.device_id(),
            sent_breakpoints=self.store.cache_breakpoint_history(
                self.sid,
                "advisor",
                inherit="narrative" if self.story["advisor_window"]["same_origin"] else None,
            ),
            cache_key=str(UUID(self.sid)) if self.story["advisor_window"]["same_origin"] else None,
        )

    async def stream_event(self, kind, payload):
        await self.reply_text.flush()
        await run_io(self.event, kind, payload)

    def event(self, kind, payload):
        if kind == "web_activity":
            self.web_events.append(copy.deepcopy(payload))
        if kind == "web_sources":
            sources = {row["url"]: row for row in self.web_sources}
            sources.update({row["url"]: row for row in payload["sources"]})
            self.web_sources = list(sources.values())
        if kind not in {"provider_request", "provider_response"}:
            self.data.event(self.rid, kind, payload)

    def save(self, *, events=()):
        progress = {
            "story_revision": self.story["revision"],
            "context": self.context,
            "trace": self.trace,
            "preference": self.preference,
            "pending": self.pending,
            "reference_epoch": self.reference_epoch,
            "references": self.view.reverse,
            "identity": context_identity(self.cfg, self.config),
            "context_prepared": self.context_prepared,
            "model_completed": self.model_completed,
            "reserved": sorted(self.view.reserved),
            "web_fallback": self.web_session.failed,
            "web_events": self.web_events,
            "web_sources": self.web_sources,
            "novel_access": self.novel_access,
            "novel_chars": self.novel_chars,
        }
        # Publish a tool result only after the matching continuation, file
        # budget and staged preference have been committed together.
        with self.store.publishing(self.rid) if events else self.store.connection() as db:
            db.execute("UPDATE advisor_runs SET progress=? WHERE id=?", (dump(progress), self.rid))
            for kind, payload in events:
                self.data.event(self.rid, kind, payload, db=db)

    def compiled(self):
        pending = [
            {
                "role": "user",
                "content": question_position(len(self.story["messages"])) + "\n" + self.request["text"],
            },
            *self.trace,
        ]
        return compile_context(
            self.story,
            self.config,
            self.cfg,
            self.exchanges,
            self.context,
            pending,
            self.definitions,
            self.view,
            current_sources=self.story_sources,
            reference_epoch=self.reference_epoch,
            story_messages=self.story_messages,
        )

    def report_context(self, compiled):
        self.event(
            "context_stats",
            {key: compiled[key] for key in ("context_usage", "context_limit", "story_position", "opaque")},
        )

    def web_fallback(self, provider):
        self.definitions = self.web_session.definitions(self.base_definitions)
        self.request_slot()
        self.save()
        return provider_messages(provider, self.compiled()["runtime_messages"], self.cfg)

    def check_preference_write(self, db=None):
        if db is None:
            with self.store.connection() as connection:
                return self.check_preference_write(connection)
        from tavern.storage.endings import writable

        writable(db, self.sid)
        current = db.execute(
            "SELECT revision,turn_preference FROM sessions WHERE id=?", (self.sid,)
        ).fetchone()
        if (
            not current
            or current["revision"] != self.story["revision"]
            or current["turn_preference"] != self.story["turn_preference"]
        ):
            raise Conflict("故事或本轮偏好已改变，请重新咨询后再修改")
        if db.execute(
            "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
            (self.sid,),
        ).fetchone():
            raise Conflict("正文正在运行或待审核，本次只能只读咨询")
        if db.execute(
            "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (self.sid,)
        ).fetchone():
            raise Conflict("故事正在整理上下文，请完成后再修改偏好")

    def request_slot(self):
        if self.calls >= self.config.max_steps:
            raise ValueError("本次调用额度已用完，可继续咨询；待保存偏好尚未生效")
        self.calls += 1

    async def prepare_context(self, provider):
        compiled = await run_io(self.compiled)
        usage = compiled["context_usage"]
        # A resumed consultation may have been checked before its last request
        # was rejected. Reconsider that new evidence without repeating a
        # successful compaction or re-running any of its pending tools.
        if self.context_prepared and not (usage["overflow"] and not usage["pending"]):
            return compiled
        force = self.request.get("compact", False)
        if not force and (
            not self.config.auto_compact or not exceeds(compiled["context_usage"], self.cfg.context_tokens)
        ):
            self.context_prepared = True
            return compiled
        old = self.exchanges[: -self.config.keep_recent]
        if not old:
            await run_io(
                self.event, "context_warning", {"message": "没有可整理的旧咨询，选中的资料将完整发送。"}
            )
            self.context_prepared = True
            return compiled
        await run_io(self.event, "compacting", {"message": "正在整理旧咨询；故事记忆保持不变。"})
        through = self.context.get("through", 0) if compiled["context_valid"] else 0
        old = [e for e in old if e["seq"] > through]
        if not old:
            self.context_prepared = True
            return compiled
        # Process whole exchanges in bounded groups. No individual source block
        # or tool result is clipped to fit a budget.
        summary = self.context.get("summary", "") if compiled["context_valid"] else ""
        checkpoint = self.context.get("checkpoint", []) if compiled["context_valid"] else []
        base = [
            {
                "role": "system",
                "content": "整理用户与参谋 agent 的旧咨询，保留用户要求、已查证结论及来源、方案取舍和未完成问题。明确这只是咨询摘要，不是已发生剧情。仅返回摘要，不调用工具。",
            }
        ]

        async def save_partial(summary_value, checkpoint_value, through_value):
            self.context = {
                "identity": context_identity(self.cfg, self.config),
                "reference_epoch": self.reference_epoch,
                "sources": self.story_sources,
                "through": through_value,
                "summary": summary_value,
                "checkpoint": checkpoint_value,
                "strategy": self.config.context_strategy,
                "created": time.time(),
            }
            await run_io(self.save)

        async def summarize(rows, previous):
            messages = (
                base
                + ([{"role": "system", "content": "此前咨询摘要：\n" + previous}] if previous else [])
                + consultation_body(rows, self.story_sources, self.reference_epoch, self.view)
            )
            self.request_slot()
            response = await provider.chat_complete(
                await run_io(provider_messages, provider, self.view.messages(messages), self.cfg),
                extra_body={"tool_choice": "none"},
            )
            if getattr(response, "finish_reason", None) in ("length", "content_filter"):
                raise ValueError(
                    completion_message(
                        "咨询整理响应被截断或过滤，本批摘要未保存；原咨询保留。",
                        getattr(provider, "last_completion", None),
                        response.finish_reason,
                    )
                )
            if getattr(provider, "last_tool_calls", []):
                raise ValueError("咨询整理返回工具调用，未执行")
            text = getattr(response, "text", None) or getattr(response, "content", "")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("咨询整理没有返回有效摘要")
            text = self.view.restore(text)
            await save_partial(text, [], rows[-1]["seq"])
            return text

        from tavern.conversation.compaction import checkpoint_items, opaque_message

        position = 0
        # Later batches start from the last size the provider accepted.
        size = len(old)
        while position < len(old):
            end = min(len(old), position + size)
            while True:
                rows = old[position:end]
                try:
                    if self.config.context_strategy == "openai_compact":
                        messages = (
                            base
                            + ([opaque_message(checkpoint, self.cfg)] if checkpoint else [])
                            + self.view.messages(
                                consultation_body(rows, self.story_sources, self.reference_epoch, self.view)
                            )
                        )
                        self.request_slot()
                        await provider.chat_complete(
                            await run_io(provider_messages, provider, messages, self.cfg),
                            extra_body={"tool_choice": "none"},
                            _compact_threshold=1024,
                            _maintenance_instructions="仅整理已完成咨询，不执行历史工具，返回 OK。",
                        )
                        if getattr(provider, "last_tool_calls", []):
                            raise ValueError("咨询整理返回工具调用，未执行")
                        next_checkpoint = checkpoint_items(
                            (getattr(provider, "last_native_response", None) or {}).get("items", [])
                        )
                        if not next_checkpoint:
                            raise ValueError("服务端未返回有效参谋 agent 压缩状态，未继续咨询")
                        checkpoint = [item for item in next_checkpoint if item.get("type") != "message"]
                        await save_partial("", checkpoint, rows[-1]["seq"])
                    else:
                        summary = await summarize(rows, summary)
                    break
                except Exception as error:
                    # Only a definite size rejection can split whole exchanges;
                    # transport, validation and cancellation keep their errors.
                    if not context_overflow(error) or end - position <= 1:
                        raise
                    end = position + max(1, (end - position) // 2)
            size = end - position
            position = end
        await save_partial(summary, checkpoint, old[-1]["seq"])
        self.context_prepared = True
        await run_io(
            self.save,
            events=[
                (
                    "compacted",
                    {"through": old[-1]["seq"], "summary": summary, "strategy": self.config.context_strategy},
                )
            ],
        )

    async def execute_pending(self):
        if not self.pending:
            return
        returned = {m.get("tool_call_id") for m in self.trace if m["role"] == "tool"}
        calls = self.pending["tool_calls"]
        for index, call in enumerate(calls):
            if call["id"] in returned:
                continue
            name, raw = call["function"]["name"], call["function"]["arguments"]
            await run_io(self.event, "tool_started", {"tool": name, "call_id": call["id"]})
            try:
                result = await self.tools.execute(name, raw)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                result = {"error": self.view.text(str(error))}
            self.trace.append({"role": "tool", "tool_call_id": call["id"], "content": dump(result)})
            if index + 1 == len(calls):
                self.pending = None
            await run_io(
                self.save, events=[("tool_finished", {"tool": name, "call_id": call["id"], "result": result})]
            )
        if self.pending:
            # Legacy progress may already have a result for every call.
            self.pending = None
            await run_io(self.save)

    def reply(self):
        """Prose from every response of this consultation, in order; tools may sit between."""
        return "\n\n".join(
            m["content"] for m in self.trace if m["role"] == "assistant" and (m.get("content") or "").strip()
        )

    def finish(self):
        reply = self.reply()
        if not reply.strip():
            # Executed tools stay paired; resume asks the model for the answer.
            self.model_completed = False
            self.save()
            raise ValueError("模型已结束但未返回回答，本次进度保留")
        self.commit(reply)

    def commit(self, text, *, compact_only=False):
        response = self.view.restore(text)
        # Opaque compact state can contain projected handles. Keep its mapping
        # stable across later consultations, not just within a single run.
        self.context.pop("view", None)
        self.context.update(
            reference_epoch=self.reference_epoch,
            references=self.view.reverse,
            reserved=sorted(self.view.reserved),
        )
        # Portable complete tool history is independent of the model origin.
        trace = []
        for message in self.trace:
            row = {
                k: copy.deepcopy(v)
                for k, v in message.items()
                if k
                in {
                    "role",
                    "content",
                    "tool_calls",
                    "tool_call_id",
                    "web_sources",
                    "_native_response",
                    "_response_origin",
                    "_response_digest",
                    "reasoning",
                }
            }
            if isinstance(row.get("content"), str):
                row["content"] = self.view.restore(row["content"])
            for call in row.get("tool_calls", []):
                call["function"]["arguments"] = self.view.restore(call["function"]["arguments"])
            trace.append(row)
        if trace:
            bind_read_anchors(
                trace,
                self.tools.lore_refs,
                self.story["snapshot"],
                self.story["advisor_window"]["recall_anchors"],
            )
            # Legacy L numbers are physical slots. Keep those exchanges portable
            # and mark their numbers as local to the original consultation.
            if "legacy_recent_exchanges" not in self.request:
                trace[-1]["_advisor_view_epoch"] = self.reference_epoch
        if trace and self.web_events:
            trace[-1]["web_activity"] = copy.deepcopy(self.web_events)
        if trace and self.web_sources:
            trace[-1]["web_sources"] = copy.deepcopy(self.web_sources)
        with self.store.publishing(self.rid) as db:
            db.execute("BEGIN IMMEDIATE")
            self.data.ensure(db, self.sid)
            if self.preference is not None:
                self.check_preference_write(db)
                db.execute(
                    "UPDATE sessions SET turn_preference=?,revision=revision+1 WHERE id=?",
                    (self.preference, self.sid),
                )
            if not compact_only:
                db.execute(
                    """INSERT INTO advisor_exchanges(session,run,user_text,response,trace,story_head,story_sources,created)
                              VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        self.sid,
                        self.rid,
                        self.request["text"],
                        response,
                        dump(trace),
                        self.story["head"],
                        dump(self.story_sources),
                        time.time(),
                    ),
                )
            db.execute(
                "UPDATE advisor_conversations SET context=?,revision=revision+1 WHERE session=?",
                (dump(self.context), self.sid),
            )
            db.execute(
                "UPDATE advisor_runs SET status='completed',response=?,progress=NULL WHERE id=?",
                (response, self.rid),
            )
            self.data.event(
                self.rid,
                "completed",
                {"preference_updated": self.preference is not None, "response": response},
                db=db,
            )

    async def run(self, provider):
        configure_operation(provider, self.request_context, self.stream_event, "advisor")
        await run_io(self.event, "started", {})
        previous_through = self.context.get("through")
        previous_purpose = getattr(provider, "operation_purpose", "advisor")
        provider.operation_purpose = "advisor_maintenance"
        try:
            compiled = await self.prepare_context(provider)
        finally:
            provider.operation_purpose = previous_purpose
        if self.request.get("compact"):
            await run_commit(
                self.commit,
                "咨询上下文整理完成。"
                if self.context.get("through") != previous_through
                else "当前没有可退出的旧咨询，原文保持完整。",
                compact_only=True,
            )
            return
        if self.pending:
            await self.execute_pending()
            compiled = None
        # Without a compaction or pending tools the initial projection is
        # already the request. Each later projection serves both stats and
        # the next call, with no await between compilation and reuse.
        if compiled is None:
            compiled = await run_io(self.compiled)
        await run_io(self.report_context, compiled)
        for _ in range(max(0, self.config.max_steps - self.calls)):
            events = []
            if exceeds(compiled["context_usage"], self.cfg.context_tokens):
                events.append(
                    (
                        "context_warning",
                        {"message": "上次实测输入超过窗口上限；新增内容尚未计量，仍完整发送已选资料。"},
                    )
                )
            events.append(("response_started", {"reply": self.view.restore(self.reply())}))
            await run_io(self.save, events=events)
            self.request_slot()
            chunks = self.web_session.chat(
                provider,
                await run_io(provider_messages, provider, compiled["runtime_messages"], self.cfg),
                self.base_definitions,
                extra_body={"parallel_tool_calls": self.story["advisor_window"]["parallel_tool_calls"]},
                on_fallback=lambda: run_io(self.web_fallback, provider),
            )
            text = await self.reply_text.collect(chunks)
            calls = getattr(provider, "last_tool_calls", []) or []
            completion = provider.last_completion
            if completion.action == "incomplete":
                raise ValueError(completion_message("模型回复未完整结束，本次进度保留", completion))
            used_calls = {c["id"] for m in self.trace for c in m.get("tool_calls", [])}
            if (
                len(calls) > 32
                or len({c.id for c in calls}) != len(calls)
                or any(not c.id or c.id in used_calls for c in calls)
            ):
                raise ValueError("模型返回无效工具调用，本次进度保留")
            assistant = {"role": "assistant", "content": text}
            if calls:
                assistant["tool_calls"] = [
                    {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                    for c in calls
                ]
            assistant.update(copy.deepcopy(getattr(provider, "last_assistant_extra_fields", {}) or {}))
            native = getattr(provider, "last_native_response", None)
            if native:
                assistant["_native_response"] = copy.deepcopy(native)
            assistant["_response_origin"], assistant["_response_digest"] = (
                response_origin(self.cfg),
                message_digest(assistant),
            )
            usage = getattr(provider, "last_usage", {}) or {}
            # As in story generation, only the native end signal completes the reply; a
            # response yielding for tools continues even when it carries prose.
            ended = completion.action == "end"
            if ended and not calls and not text.strip() and not self.reply().strip():
                await run_io(self.event, "usage", usage)
                raise ValueError("模型未返回完整回答，本次进度保留")
            self.trace.append(assistant)
            self.model_completed = ended
            self.pending = assistant if calls else None
            # Preserve complete text-only answers too. If the commit fails,
            # an explicit resume can retry locally without paying for a rewrite.
            await run_io(self.save, events=[("usage", usage)])
            if calls:
                await self.execute_pending()
            compiled = await run_io(self.compiled)
            await run_io(self.report_context, compiled)
            if ended:
                return await run_commit(self.finish)
        raise ValueError("本次调用额度已用完，可继续咨询；待保存偏好尚未生效")
