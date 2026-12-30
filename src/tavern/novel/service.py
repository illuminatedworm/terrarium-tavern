"""Own independently scheduled investigators and wakeups, never story commits."""

import asyncio

from tavern.core.async_io import run_commit, run_io, settled_call
from tavern.core.channels import require_channel
from tavern.core.context_usage import bind_meter
from tavern.core.model_view import HANDLE
from tavern.core.provider import make_provider, require_model_connection
from tavern.novel.source import available, directory
from tavern.novel.storage import (
    DISABLED,
    MAX_LIVING,
    MAX_STARTS,
    NovelStore,
    ResearchAccessError,
    exhausted,
    job_access_error,
    research_sources,
)
from tavern.novel.worker import NovelWorker
from tavern.scripting.request_context import ProviderRequestContext
from tavern.search.retrieval_config import ModelProfile
from tavern.storage.store import dump

START_NOTICE = "调查已在后台开始。本轮正文需要结论时，用 wait_novel_research 等待。"
DELIVERY_NOTICE = "报告、提问和失败通知会在本次工具结果之后作为单独消息出现；已发出的正文不会被改写。"


class NovelService:
    def __init__(self, store):
        self.store, self.data = store, NovelStore(store)
        self.tasks = {}
        self.running = {}
        self.dispatch_lock = asyncio.Lock()
        self.workers = {}
        self.restart_requested = set()
        self.provider_factory = None
        self.web_transport = None
        self.changed = asyncio.Event()
        self.generation = 0
        self.closed = False

    def notify(self):
        self.generation += 1
        self.changed.set()

    async def wait_change(self, generation, timeout=30):
        if generation != self.generation:
            return
        self.changed.clear()
        if generation != self.generation:
            return
        try:
            await asyncio.wait_for(self.changed.wait(), timeout)
        except TimeoutError:
            pass  # An SSE heartbeat / explicit bounded wait is not a failed investigation.

    def snapshot_config(self, sid, *, main_settings=None):
        with self.store.connection() as db:
            row = db.execute(
                "SELECT id,channel_origin,context_strategy,compact_auto,model_selection,kemini "
                "FROM sessions WHERE id=?",
                (sid,),
            ).fetchone()
        if row is None:
            raise ValueError("对话不存在")
        session = dict(row)
        document = self.store.settings_document()
        return self._config(session, document, main_settings)

    def _config(self, session, document, main_settings=None):
        config = document.story.novel_research
        main = main_settings or self.store.session_settings(session, document=document)
        override = config.official_model if session["channel_origin"] == "chatgpt" else config.model
        profile = override or main.story
        selected = profile.model_dump()
        if override is None:
            # Follow the actual delegator, including the user's per-turn reasoning
            # choice, rather than a global profile edited after that turn started.
            effective = main.model_dump()
            selected.update(
                {
                    key: effective[key]
                    for key in ModelProfile.model_fields
                    if key in effective and key not in {"provider_id", "provider_connections"}
                }
            )
        return {
            "profile": selected,
            "follows_main": override is None,
            "channel": session["channel_origin"],
            "max_requests": config.max_requests,
            "timeout_seconds": config.timeout_seconds,
        }

    def settings(self, job):
        frozen = job["config"]
        cfg = self.store.settings(frozen["channel"])
        cfg.novel_research = ModelProfile.model_validate(frozen["profile"])
        cfg = cfg.for_role("novel_research")
        require_channel(cfg, frozen["channel"])
        cfg.channel_origin = frozen["channel"]
        cfg.context_strategy = "openai_compact" if frozen["channel"] == "chatgpt" else "new_context"
        cfg.compact_auto = True
        cfg.kemini.enabled = False
        cfg.cache_scope, cfg.cache_window = "novel:" + job["id"], "research"
        bind_meter(cfg, self.store, "novel", job["id"])
        return cfg

    def public(self, sid):
        from tavern.advisor.context import model_choice
        from tavern.advisor.storage import AdvisorStore

        with self.store.connection() as db:
            db.execute("BEGIN")
            session = AdvisorStore.story_head(db, sid)
            options = AdvisorStore.state(db, sid, public=True)["options"]
            document = self.store.settings_document(db=db)
            advisor_source, advisor_model = model_choice(session, options, document)
            # Capture the cursor before detached reads. A concurrent commit
            # must be visible here or still trigger a subsequent refresh.
            event_seq = db.execute(
                "SELECT coalesce(max(seq),0) FROM novel_events WHERE session=?", (sid,)
            ).fetchone()[0]
        binding = self.data.binding(sid)
        file, web = research_sources(self.store.root, binding)
        enabled = bool(binding["enabled"] and (file or web))
        jobs = self.data.jobs(sid)
        for job in jobs:
            if job["status"] != "destroyed":
                job["access_error"] = job_access_error(enabled, file, web, job)
            job["elapsed"] = self.elapsed(job)
        with self.store.connection() as db:
            history = [
                dict(r)
                for r in db.execute(
                    "SELECT s.* FROM novel_sources s JOIN novel_source_history h "
                    "ON h.source=s.id WHERE h.session=? ORDER BY s.created DESC",
                    (sid,),
                )
            ]
        for source in history:
            folder = directory(self.store.root, source["id"])
            source["missing"] = not available(folder)
            source["location"] = str(folder)
            source["current"] = source["id"] == binding["source"]
        return {
            "revision": binding["revision"],
            "event_seq": event_seq,
            "enabled": enabled,
            "authorized": bool(binding["enabled"]),
            "can_enable": bool(file or web),
            "web_enabled": bool(binding["web_enabled"]),
            "web_guidance": binding["web_guidance"],
            "advisor_enabled": bool(binding["advisor_enabled"]),
            "advisor_model_selection": advisor_model,
            "advisor_model_source": advisor_source,
            "source": next((s for s in history if s["current"]), None),
            "history": history,
            "jobs": jobs,
            "archive_before": self.data.archive_before(sid, jobs),
            "active": sum(j["status"] != "destroyed" for j in jobs),
            "effective": self._config(session, document),
        }

    def elapsed(self, job: dict) -> float:
        # SQLite records elapsed at each checkpoint. During a long request,
        # report the same live budget to the panel and to the delegator.
        worker = self.workers.get(job["id"])
        if worker and job["status"] == "running":
            return min(worker.live_elapsed(), job["config"]["timeout_seconds"])
        return job["elapsed"]

    def summaries(self, sid):
        return [
            {
                "ref": j["ref"],
                "status": j["status"],
                "question": j["task"],
                "origin": f"H{j['round_position']}",
                "message_pending": bool(j["pending_messages"]),
                "requests_remaining": max(0, j["config"]["max_requests"] - j["requests"]),
                "seconds_remaining": max(0, round(j["config"]["timeout_seconds"] - self.elapsed(j), 1)),
            }
            for j in self.data.jobs(sid, living_only=True)
        ]

    def _start(self, owner, args):
        sid = owner.session["id"]
        with self.store.connection() as db:
            previous = db.execute(
                "SELECT ref,status FROM novel_jobs WHERE session=? AND operation=?",
                (sid, owner.novel_operation),
            ).fetchone()
        if previous:
            return None, {
                "ref": f"R{previous['ref']}",
                "status": previous["status"],
                "created": False,
                "notice": "此委派已启动，不重复创建或刷新额度；已暂停或失败时用 resume_novel_research 恢复。",
            }
        config = self.snapshot_config(sid, main_settings=owner.settings)
        config["auto_destroy"] = args.auto_destroy
        cfg = self.settings({"id": owner.tid, "config": config})
        if self.provider_factory is None:
            require_model_connection(cfg)
        job_id, created = self.data.create(
            sid,
            owner.novel_operation,
            len(owner.history) + 1,
            owner.tid,
            self.delegated_text(owner, args.question),
            self.delegated_text(owner, args.background),
            config,
        )
        with self.store.connection() as db:
            job = db.execute("SELECT ref,status FROM novel_jobs WHERE id=?", (job_id,)).fetchone()
        return job_id, {
            "ref": f"R{job['ref']}",
            "status": job["status"],
            "created": created,
            "notice": START_NOTICE,
        }

    async def start(self, owner, args):
        async with self.dispatch_lock:
            if self.closed:
                raise ValueError("应用正在关闭，调查已暂停")
            identity, result = await run_commit(self._start, owner, args)
            if result["created"]:
                await self._register(identity)
            return result

    @staticmethod
    def delegated_text(owner, text):
        # Natural-language tasks can contain literal @D text. Only actual parent
        # handles are restored; the investigator projects its independent view.
        return HANDLE.sub(
            lambda match: (
                owner.model_view.reverse.get(match[0], match[0])
                if match[0] not in owner.model_view.reserved
                else match[0]
            ),
            text,
        )

    async def launch(self, job_id, *, resume=False):
        async with self.dispatch_lock:
            if self.closed:
                raise ValueError("应用正在关闭，调查已暂停")
            await run_commit(self.data.mark_running, job_id, check_only=job_id in self.tasks, resume=resume)
            await self._register(job_id)

    async def _register(self, job_id):
        # Hold dispatch_lock from admission until the owner is visible to
        # pause/revoke. The host can also stop all producers synchronously.
        if self.closed:
            await run_io(self.data.pause, job_id)
        elif job_id in self.tasks:
            self.restart_requested.add(job_id)
        else:
            task = self.running[job_id] = asyncio.create_task(self.drive(job_id))
            self.tasks[job_id] = asyncio.create_task(self._settle(job_id, task))
        self.notify()

    async def _settle(self, job_id: str, task: asyncio.Task) -> None:
        try:
            await task
        except asyncio.CancelledError:
            # drive() may not have executed its first instruction.
            await run_io(self.data.pause, job_id)
        finally:
            async with self.dispatch_lock:
                del self.running[job_id]
                del self.tasks[job_id]
                requested = job_id in self.restart_requested
                self.restart_requested.discard(job_id)
                self.notify()
                if not self.closed:
                    # A follow-up can race with transport cleanup or an earlier
                    # pause. Never restart consumed mail or a destroyed task.
                    state = await run_io(self.data.dispatch_state, job_id)
                    if (
                        state
                        and state["status"] != "destroyed"
                        and (
                            requested
                            and state["status"] in {"paused", "failed"}
                            or state["pending"]
                            and (requested or state["status"] in {"completed", "waiting"})
                        )
                    ):
                        await run_io(self.data.mark_running, job_id)
                        await self._register(job_id)

    def _worker(self, job: dict) -> NovelWorker:
        cfg = self.settings(job)
        context = ProviderRequestContext(
            job["id"],
            job["id"],
            "research",
            self.store.device_id(),
            routing=job["progress"].get("routing", {}),
        )
        return NovelWorker(self, job, cfg, context)

    async def drive(self, job_id):
        job, worker, provider = await run_io(self.data.job, job_id), None, None
        deadline = None
        try:
            if job["status"] != "running":
                return
            if exhausted(job):
                raise ValueError("调查者额度已耗尽；跨轮、追问和恢复不会重置额度")
            # create/mark_running already committed the running state.
            worker = self.workers[job_id] = await run_io(self._worker, job)
            async with asyncio.timeout(job["config"]["timeout_seconds"] - job["elapsed"]) as deadline:
                provider = (
                    self.provider_factory(worker.cfg)
                    if self.provider_factory
                    else await make_provider(worker.cfg, request_context=worker.request_context)
                )
                await worker.run(provider)
        except asyncio.CancelledError:
            if worker:
                worker.account_time()
            await run_io(self.data.pause, job_id, elapsed=job["elapsed"])
        except Exception as error:
            # A background task has no awaiting caller: persist and surface its actual failure.
            if worker:
                worker.account_time()
            if (
                isinstance(error, TimeoutError)
                and deadline is not None
                and deadline.expired()
                and job["status"] in {"completed", "waiting"}
            ):
                # A report or question finished committing while its deadline
                # elapsed. Its mail and visible state have already won.
                return
            job["status"] = "failed"
            if isinstance(error, TimeoutError) and deadline is not None and deadline.expired():
                # An individual provider or tool can also raise TimeoutError.
                # Only our cumulative deadline consumes the remaining budget.
                job["elapsed"] = max(job["elapsed"], job["config"]["timeout_seconds"])
                job["error"] = "调查者累计运行时限已耗尽"
            else:
                job["error"] = str(error) or type(error).__name__
            advice = (
                "额度已耗尽，不能恢复；可销毁后按需新建，或按本局已有信息继续。"
                if exhausted(job)
                else "仍有剩余额度，可用 resume_novel_research 恢复，或销毁后按本局已有信息继续。"
            )
            await run_io(
                self.data.save,
                job,
                mail={
                    "kind": "error",
                    "content": f"调查未完成，不能当作已经查证。{advice}",
                    "operation": f"error-{job['requests']}",
                },
            )
        finally:
            if worker:
                del self.workers[job_id]
            if provider:
                try:
                    await asyncio.wait_for(provider.close(), 5)
                except TimeoutError:
                    # Closing a spent transport must not erase a saved report or the original failure.
                    job["error"] = (job["error"] or "") + "；模型连接关闭超时"
                    await run_io(self.data.save, job)
            self.notify()

    def _cancel(self, identities) -> list[asyncio.Task]:
        owners = []
        for identity in identities:
            self.restart_requested.discard(identity)
            if task := self.running.get(identity):
                task.cancel()
                owners.append(self.tasks[identity])
        self.notify()
        return owners

    @staticmethod
    async def _wait(owners: list[asyncio.Task]) -> None:
        # Cancelling a client must never cancel the owner settling a worker.
        if owners:
            await asyncio.gather(*(asyncio.shield(task) for task in owners))

    async def pause(self, job_id):
        async with self.dispatch_lock:
            owners = self._cancel([job_id])
            if not owners:
                await run_io(self.data.pause, job_id, active_only=False)
                self.notify()
        await self._wait(owners)

    async def configure(self, sid, expected, **changes) -> None:
        # A rapid re-enable cannot reach a previous invocation between the
        # authorization commit and its cancellation.
        async with self.dispatch_lock:
            paused, cancelled = await settled_call(self.data.configure, sid, expected, **changes)
            owners = self._cancel(paused)
        await self._wait(owners)
        if cancelled is not None:
            raise cancelled

    async def cancel_paused(self, identities):
        await self._wait(self._cancel(identities))

    async def destroy(self, job_id, *, require_delivered=False):
        async with self.dispatch_lock:
            was_running, cancelled = await settled_call(
                self.data.destroy, job_id, require_delivered=require_delivered
            )
            self.restart_requested.discard(job_id)
            if was_running and job_id in self.running:
                self.running[job_id].cancel()
            owner = self.tasks.get(job_id)
            self.notify()
        if owner:
            await asyncio.shield(owner)
        if cancelled is not None:
            raise cancelled

    async def cancel_invalidated(self, sid):
        refresh, revoked = await run_io(self.data.invalidated, sid, list(self.tasks))
        if revoked or refresh:
            await self.cancel_paused(revoked)

    def stop(self) -> None:
        self.closed = True
        self.restart_requested.clear()
        for task in self.running.values():
            task.cancel()
        self.notify()

    async def close(self):
        self.stop()
        async with self.dispatch_lock:
            owners = list(self.tasks.values())
        await self._wait(owners)

    async def execute(self, owner, name, args):
        try:
            return await self._execute(owner, name, args)
        except ResearchAccessError as error:
            raise ValueError("当前无法使用这项调查所需的来源，请依据已有资料或其他可用来源继续。") from error

    async def _execute(self, owner, name, args):
        sid = owner.session["id"]
        if not await run_io(self.data.enabled, sid):
            raise ResearchAccessError(DISABLED)
        if name == "start_novel_research":
            return await self.start(owner, args)
        if name == "list_novel_research":
            investigators = await run_io(self.summaries, sid)
            return {
                "investigators": investigators,
                "slots_remaining": max(0, MAX_LIVING - len(investigators)),
                "starts_remaining_this_turn": max(
                    0, MAX_STARTS - await run_io(self.data.starts, sid, len(owner.history) + 1)
                ),
            }
        job = await run_io(self.data.resolve, sid, args.ref, details=False)
        if name == "destroy_novel_research":
            await self.destroy(job["id"], require_delivered=True)
            return {"ref": args.ref, "status": "destroyed"}
        if name == "message_novel_research":
            async with self.dispatch_lock:
                if self.closed:
                    raise ValueError("应用正在关闭，调查已暂停")
                if await run_commit(
                    self.data.send,
                    job["id"],
                    self.delegated_text(owner, args.message),
                    owner.novel_operation,
                    wake=job["id"] not in self.tasks,
                ):
                    await self._register(job["id"])
        elif name == "resume_novel_research":
            if job["status"] not in {"paused", "failed"}:
                raise ValueError("只能恢复已暂停或失败的调查者；已完成的调查请用 message_novel_research 追问")
            await self.launch(job["id"], resume=True)
        elif name == "wait_novel_research":
            deadline = asyncio.get_running_loop().time() + args.timeout_seconds
            while await run_io(self.data.enabled, sid):
                generation = self.generation
                state = await run_io(self.data.dispatch_state, job["id"])
                if not state or state["status"] == "destroyed":
                    break
                if not (
                    state["status"] == "running"
                    or job["id"] in self.restart_requested
                    or state["pending"]
                    and state["status"] in {"completed", "waiting"}
                ):
                    break
                if state["outgoing"]:
                    break
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                await self.wait_change(generation, remaining)
        current = await run_io(self.data.dispatch_state, job["id"])
        if not current:
            raise ValueError("此分支不存在该调查者")
        return {"ref": args.ref, "status": current["status"], "notice": DELIVERY_NOTICE}

    async def deliver(self, owner, sources: tuple[str | None, bool], *, script_mirror) -> bool:
        sid = owner.session["id"]
        window = owner.state["window"]["id"]
        file, web = sources
        enabled = bool(file or web)
        status_key = (window, file, web)
        previous_status = owner.novel_status
        needs_status = previous_status != status_key and (
            enabled
            or (
                any(previous_status[1:])
                if previous_status
                else any(item["message"].get("_novel_status") for item in owner.new_trace)
            )
        )
        owner.novel_status = status_key
        packets = await run_io(self.data.inbox, sid) if enabled else []
        if not needs_status and not packets:
            return False
        file_label = None
        if file and (needs_status or any(packet["source"] == file for packet in packets)):
            file_label = await run_io(self.data.current_file_label, sid, file)
        if needs_status:
            scope = ([file_label] if file_label else []) + (["公开网页"] if web else [])
            status = {"sources": scope}
            if enabled:
                status["investigators"] = [
                    {k: row[k] for k in ("ref", "status", "origin")}
                    for row in await run_io(self.summaries, sid)
                ]
            else:
                status["notice"] = "当前不能委派或继续调查，请依据已有资料写作。"
            if file_label:
                status["notice"] = "仅同一 F 编号的文件报告可作为当前文件的证据。"
            owner.append(
                {
                    "role": "system",
                    "message_type": "novel_status",
                    "content": "可委派的调查来源与现有调查者：\n" + dump(owner.model_view.expose(status)),
                    "_novel_status": True,
                },
                window,
            )
        for packet in packets:
            body = {
                "investigator": f"R{packet['ref']}",
                "created_from": f"H{packet['round_position']}",
                # The background was written by the main agent itself; repeating it on every
                # report, question and error would cost up to 16k characters each time.
                "initial_question": packet["task"],
                "kind": packet["kind"],
                "content": packet["content"],
                "notice": "资料供写作参考。请以用户设定和本局已发生的剧情为准，并结合当前进度判断资料的适用范围。",
            }
            if packet["source"]:
                if packet["source"] == file:
                    body["file"] = file_label
                else:
                    body["file"] = packet["source_name"]
                    body["notice"] += "该文件当前不可用，报告只作历史参考。"
            if packet["auto_destroy"] and packet["kind"] == "report":
                body["notice"] += "本报告送达后调查者自动销毁，报告和历史保留；如需继续调查请新建。"
            owner.append(
                {
                    "role": "system",
                    "message_type": "novel_research",
                    "content": "资料调查消息：\n" + dump(owner.model_view.expose(body)),
                    "_novel_mail": packet["seq"],
                },
                owner.state["window"]["id"],
            )
        # Mail can be revoked while the worker waits for SQLite. Only publish a
        # checkpoint that claimed all newly appended packets. Settle auto-destruction
        # before propagating a stop received while the transaction was in flight.
        destroyed, cancelled = await settled_call(
            self.store.save_story_progress,
            owner.tid,
            owner.progress_record(script_mirror),
            required_mail={packet["seq"] for packet in packets},
        )
        # Revoke in SQLite before cancelling any follow-up still using this job.
        await self.cancel_paused(destroyed)
        if cancelled is not None:
            raise cancelled
        return True
