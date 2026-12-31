"""Story runtime: authorization, script IO, cancellation, atomic commit."""

import asyncio
import copy

from tavern.character.cards import regex_scripts
from tavern.conversation.regeneration import turn_start
from tavern.conversation.update_review import finish_turn
from tavern.core.async_io import run_commit, run_io, start_queued
from tavern.core.cache_policy import fingerprint
from tavern.core.errors import NotFound
from tavern.core.model_view import STATE_METADATA
from tavern.core.models import TurnRequest
from tavern.core.provider import require_model_connection
from tavern.core.story_segments import split_segments
from tavern.scripting.runtime import ScriptRuntime
from tavern.scripting.story_display import transform_display
from tavern.storage.snapshot_documents import SnapshotDocuments
from tavern.storage.store import Conflict, dump, uid
from tavern.story.agent import StoryAgent
from tavern.story.delivery import StoryFormat
from tavern.story.lore import RetrievalLane
from tavern.story.prefix_debug import PrefixDebug
from tavern.story.protocol import TurnError
from tavern.story.tools import new_story_format


class StoryRuntime:
    def __init__(self, store, retrieval, dependencies):
        self.store, self.dependencies = store, dependencies
        self.retrieval = RetrievalLane(retrieval)
        self.runtime = ScriptRuntime()
        self.tasks, self.agents = {}, {}
        self.provider_factory = None
        self.prefix_debug = PrefixDebug()
        from tavern.novel.service import NovelService

        self.novel = NovelService(store)

    def submit(self, sid, request):
        return self.start(self.accept(sid, request))

    def accept(self, sid: str, request: TurnRequest) -> tuple[dict, StoryFormat | None]:
        # The worker freezes the branch after admission. Model preflight only
        # needs the conversation's routing, tool permissions and delivery format.
        session = self.store.model_session(sid)
        if request.update_variables and "patch_state" in session["disabled_tools"]:
            raise ValueError("本轮要求更新 MVU 变量，请先在工具页启用 patch_state")
        settings = self.store.session_settings(session).for_role("story")
        resumed = self.store.story_progress(request.resume_turn_id) if request.resume_turn_id else None
        # A saved natural end replays only local finalization; every other
        # run, including a resume, needs a usable model connection up front.
        if self.provider_factory is None and not (resumed or {}).get("model_completed"):
            require_model_connection(settings)
        tid, created = self.store.create_turn(sid, request)
        return self.store.turn(tid), new_story_format(session, settings) if created else None

    def start(self, accepted: tuple[dict, StoryFormat | None]) -> dict:
        record, story_format = accepted
        tid = record["id"]
        if story_format is not None:
            self.tasks[tid] = start_queued(
                lambda: self.run(tid, story_format),
                lambda: self.store.stop_turn(tid, "cancelled", "用户取消，草稿未提交", {}),
            )

            def completed(_):
                for key in [k for k, v in self.tasks.items() if v.done()][:-30]:
                    self.tasks.pop(key, None)

            self.tasks[tid].add_done_callback(completed)
        return record

    async def close(self):
        for task in self.tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        await self.novel.close()
        await self.runtime.close()
        self.prefix_debug.clear()

    async def cancel(self, tid):
        if tid not in self.tasks:
            # A second client can stop a just-admitted turn before start() installs
            # its task. If the worker claimed it first, cancel that task below.
            await run_io(self.store.stop_turn, tid, "cancelled", "用户取消，草稿未提交", {}, queued_only=True)
        task = self.tasks.get(tid)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        status = await run_io(self.store.turn_status, tid)
        if status == "awaiting_review":
            await run_io(self.store.reject_review, tid)

    async def initialize_session(self, sid: str, *, created: dict | None = None) -> dict:
        from tavern.scripting.opening import prepare_opening

        session = created if created is not None else await run_io(self.store.session, sid)
        greeting = await prepare_opening(
            self.runtime, self.dependencies, session, session["card_data"], session["messages"][-1]
        )
        return await run_io(self._publish_opening, sid, session, greeting)

    def _publish_opening(self, sid: str, session: dict, greeting: dict) -> dict:
        new_opening = session["revision"] == 0 and not session["snapshot"]["state"]
        variables = greeting["snapshot"]["state"].get("stat_data")
        has_variables = isinstance(variables, dict) and any(key not in STATE_METADATA for key in variables)
        with self.store.connection() as db:
            # Script initialization can yield to another client or a first model task.
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM sessions WHERE id=? AND head=? AND revision=? AND opening_locked=0",
                (sid, greeting["id"], session["revision"]),
            ).fetchone():
                raise Conflict("对话已改变或开场白已锁定，未覆盖当前进度")
            db.execute(
                "UPDATE messages SET snapshot=?,model=?,display=? WHERE id=?",
                (
                    SnapshotDocuments(db, sid).encode(greeting["snapshot"]),
                    greeting["model"],
                    greeting["display"],
                    greeting["id"],
                ),
            )
            if new_opening and not has_variables:
                # Publish the defaults with the initialized opening, preserving any newer user settings.
                disabled_tools = sorted({*session["disabled_tools"], "read_state", "patch_state"})
                db.execute(
                    "UPDATE sessions SET disabled_tools=? WHERE id=? AND revision=0 AND head=? AND opening_locked=0",
                    (dump(disabled_tools), sid, greeting["id"]),
                )
        return self.store.session(sid)

    async def run(self, tid, story_format: StoryFormat):
        with self.retrieval.engine.dictionary.bind():
            await self._run(tid, story_format)

    def _turn_input(self, tid: str):
        with self.store.connection() as db:
            return db.execute("SELECT session,request FROM turns WHERE id=?", (tid,)).fetchone()

    def _turn_context(self, sid: str, request: TurnRequest):
        from tavern.core.message_adapter import bind_adapter

        # Resolve media and model connections from one settings revision.
        # The runtime projection can also read the account vault.
        document = self.store.settings_document()
        session = self.store.session(sid, settings_document=document, for_turn=request)
        settings = self.store.session_settings(session, document=document).for_role("story")
        return session, bind_adapter(settings.model_copy(deep=True), self.store, "story", sid)

    async def _run(self, tid, story_format: StoryFormat):
        script = None
        deadline = asyncio.timeout(None)
        try:
            turn = await run_io(self._turn_input, tid)
            if turn is None:
                raise NotFound("回合不存在")
            await self.novel.cancel_invalidated(turn["session"])
            async with deadline:
                request = TurnRequest.model_validate_json(turn["request"])
                session, settings = await run_io(self._turn_context, turn["session"], request)
                start = turn_start(session, request)
                ending = start.snapshot.get("story", {}).get("ending", {})
                if ending.get("active") and ending.get("extended"):
                    # Explicit branch-local permission for these tasks only. Keep
                    # provider limits and the global story settings untouched.
                    factor = 3 if request.write_ending else 1.5
                    budget = settings.story_config
                    budget.max_steps = min(100, int(budget.max_steps * factor))
                    budget.max_duration_seconds = min(7200, int(budget.max_duration_seconds * factor))
                deadline.reschedule(
                    asyncio.get_running_loop().time() + settings.story_config.max_duration_seconds
                )
                if request.reasoning_effort is not None:
                    settings.reasoning_effort = request.reasoning_effort
                history, reused, before = start.history, start.reused_user, start.snapshot
                request.text, request.ooc = start.text, start.ooc
                progress = await run_io(self.store.story_progress, tid) if request.resume_turn_id else None
                snapshot = copy.deepcopy(progress["snapshot"] if progress else before)
                card = session["card_data"]
                document = copy.deepcopy(
                    progress["document"]
                    if progress
                    else (snapshot.get("content") or {}).get("document", card["document"])
                )
                if not await run_io(self.store.begin_run, "turns", tid):
                    return
                await run_io(
                    self.store.story_cache.begin,
                    session["id"],
                    tid,
                    settings,
                    session["snapshot"],
                    resume=request.resume_turn_id,
                )
                await run_io(self.store.event, tid, "started", {"purpose": "story"})
                script_card = {**card, "document": document}
                scripts_allowed = bool(card["permission"]) and not request.write_ending
                manifest = await self.dependencies.resolve(script_card) if scripts_allowed else None

                def prepare_markup(html):
                    return self.dependencies.markup(script_card, html, manifest=manifest)

                async def host(method, args):
                    if method == "log":
                        await run_io(self.store.event, tid, "script_log", args)
                        return None
                    if method == "cancel":
                        return False
                    raise ValueError("角色脚本不能发起模型请求，请在对话输入框发起剧情回合")

                # A manuscript has no playable messages. Never initialize the card
                # realm, run regexes or copy the entire script mirror for a writing task.
                mirror = None
                rules, input_raw = [], request.text
                from tavern.core.ooc import model_ooc, with_ooc

                if not request.write_ending:
                    script = await self.runtime.open(
                        document,
                        history,
                        snapshot,
                        scripts_allowed,
                        host,
                        self.dependencies.scripts(script_card, manifest=manifest)
                        if scripts_allowed
                        else None,
                        prepare_markup,
                        persona=session["persona"],
                    )
                    mirror = (
                        copy.deepcopy(progress["script_mirror"])
                        if progress
                        else await script.call("snapshot")
                    )
                    snapshot.update(state=mirror["state"], scopes=mirror["scopes"])
                    rules = regex_scripts(document)
                model_input = (
                    progress["user"]["model"]
                    if progress
                    else with_ooc(
                        await script.call("transform", input_raw, rules, 1, "model", 0) if script else "",
                        model_ooc(request.ooc, write_ending=request.write_ending),
                    )
                )
                request.text = model_input
                input_id, output_id = (
                    (progress["user"]["id"] if progress else reused["id"] if reused else uid()),
                    progress["output_id"] if progress else uid(),
                )
                user = (
                    copy.deepcopy(progress["user"])
                    if progress
                    else reused
                    or {
                        "id": input_id,
                        "parent": history[-1]["id"] if history else None,
                        "role": "user",
                        "raw": input_raw,
                        "model": request.text,
                        "display": await script.call("transform", input_raw, rules, 1, "display", 0)
                        if script
                        else "",
                        "ooc": request.ooc,
                        "snapshot": copy.deepcopy(before) if script else {},
                    }
                )
                if progress and request.write_ending:
                    # Older checkpoints copied the button instruction into the player's field.
                    # Resume already verified the submitted request. Keep the frozen model text.
                    user["ooc"] = request.ooc
                if not progress and script:
                    for mid, role, text in ((input_id, "user", input_raw), (output_id, "assistant", "")):
                        mirror["messages"].append(
                            {
                                "message_id": len(mirror["messages"]),
                                "id": mid,
                                "role": role,
                                "message": text,
                                "variables": copy.deepcopy(snapshot["state"]),
                            }
                        )
                if script:
                    # New progress owns this identity independently of mutable
                    # script mirrors; legacy progress used the reserved mirror ID.
                    mirror["messages"][-1]["id"] = output_id
                    await script.call("update", mirror)
                # Construction reads the durable trace, versioned documents
                # and request identity. Register only a fully initialized agent.
                agent = await run_io(
                    StoryAgent,
                    self.store,
                    tid,
                    document,
                    session,
                    history,
                    snapshot,
                    request,
                    script,
                    settings,
                    user,
                    self.retrieval,
                    progress,
                    script_mirror=mirror,
                    novel=None
                    if request.write_ending or (ending.get("active") and not input_raw.strip())
                    else self.novel,
                    story_format=story_format,
                    output_id=output_id,
                )
                self.agents[tid] = agent
                if not settings.debug_story_prefix:
                    self.prefix_debug.clear()

                async def observe_request(request):
                    await run_io(agent.event, "story_prefix_debug", self.prefix_debug.record(request))

                text = await agent.run(
                    provider_factory=self.provider_factory,
                    request_observer=observe_request if settings.debug_story_prefix else None,
                )
                if not agent.epilogue and (inactive := agent.state.get("ending")):
                    inactive["exchanges"] = []
                    inactive["discussion_start"] = 0
                if text is None:
                    from tavern.storage.endings import commit_exchange

                    await run_commit(commit_exchange, self.store, tid, session["head"], agent.state["ending"])
                    return
                try:
                    mirror = await script.call("snapshot")
                    mirror["messages"][-1]["message"] = text
                    await script.call("update", mirror)
                    raw_breaks = agent.story["breaks"]
                    candidate, candidate_breaks = await transform_display(
                        script, text, rules, breaks=raw_breaks
                    )
                    for part in split_segments(candidate, candidate_breaks):
                        if card["permission"] and "<script" in part.lower():
                            await script.add_message_frame(
                                prepare_markup(part),
                                {
                                    **mirror,
                                    "serverMain": False,
                                    "currentMessage": len(mirror["messages"]) - 1,
                                },
                                host,
                            )
                    processed = await script.call("process", text, [], "")
                    snapshot.update(state=processed["state"], scopes=processed["scopes"])
                    if processed.get("loreModified"):
                        # The mirror can predate model edits and successful variable
                        # tools. Only this final callback's delta may replace them.
                        agent.apply_script_lore(mirror["lore"], processed)
                    if processed["text"] != text:
                        # The callback's complete text is authoritative; delivery
                        # offsets no longer describe it, but cannot block commit.
                        raw_breaks = []
                    text = processed["text"]
                    if not text.strip():
                        raise ValueError("正文回调返回了空白内容，本回合未提交")
                    model = await script.call("transform", text, rules, 2, "model", 0)
                    display, display_breaks = await transform_display(
                        script,
                        text,
                        rules,
                        breaks=raw_breaks,
                        markup=prepare_markup if card["permission"] else None,
                    )
                    if not display_breaks:
                        raw_breaks = []
                except Exception as error:
                    # Progress was saved before callbacks. A user continuation
                    # retries only this local phase, without accumulating partial
                    # script effects or paying the model to rewrite the story.
                    detail = str(error) or type(error).__name__
                    raise TurnError(
                        "STORY_FINALIZATION_FAILED",
                        f"正文回调或最终校验失败：{detail}；正文已保留，继续时仅重试本地收尾；需要新正文请重新生成。",
                    ) from error
                output = {
                    "id": output_id,
                    "parent": input_id,
                    "role": "assistant",
                    "raw": text,
                    "model": model,
                    "display": display,
                    "snapshot": snapshot,
                    "retrieval_query": agent.retrieval_query,
                    "auxiliary": agent.story["auxiliary"],
                    "story_segments": {"raw": raw_breaks, "display": display_breaks},
                }
                # The story and native replies already live in the trace. This
                # marker records observations without replaying another body.
                agent.new_trace.append(
                    {
                        "window_id": agent.state["window"]["id"],
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "_story_final": True,
                            "_history_observations": {
                                user["id"]: fingerprint(user["model"]),
                                output_id: fingerprint(model),
                            },
                        },
                    }
                )
                pending = {
                    "messages": [output] if reused else [user, output],
                    "before": before,
                    "reason": "剧情回合提交",
                    "story_trace": agent.new_trace,
                    "media": agent.media.saved(),
                }
                await agent.preview.replace(text, breaks=raw_breaks)
                await run_commit(finish_turn, self.store, tid, session, pending, snapshot)
        except asyncio.CancelledError as error:
            message = "\n".join(["用户取消，草稿未提交", *getattr(error, "__notes__", [])])
            await run_io(self.store.stop_turn, tid, "cancelled", message, {})
        except Exception as error:
            if isinstance(error, TimeoutError) and deadline.expired():
                error = TurnError(
                    "TIME_BUDGET_EXHAUSTED",
                    f"本次运行达到 {settings.story_config.max_duration_seconds} 秒总时限；草稿未提交，可显式继续。",
                )
            message = "\n".join([str(error) or type(error).__name__, *getattr(error, "__notes__", [])])
            await run_io(
                self.store.stop_turn,
                tid,
                "error",
                message,
                {
                    "message": message,
                    "error_type": type(error.__cause__ or error).__name__,
                    "error_code": getattr(error, "code", "RUNTIME_FAILURE"),
                },
            )
        finally:
            self.agents.pop(tid, None)
            if script:
                try:
                    await asyncio.wait_for(script.close(), timeout=10)
                except TimeoutError:
                    # A card script stuck in a busy loop can block browser-context
                    # shutdown. The turn outcome is already recorded above;
                    # cleanup only reports the leak instead of rewriting it.
                    await run_io(
                        self.store.event, tid, "runtime_warning", {"message": "卡片脚本上下文关闭超时"}
                    )
