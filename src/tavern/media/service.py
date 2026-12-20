"""Event-driven post-commit queue. Unknown remote outcomes require a manual retry."""

import asyncio
import json
import time
from collections import defaultdict
from contextlib import asynccontextmanager

from tavern.core.async_io import run_commit
from tavern.core.async_io import run_io as file_io
from tavern.core.errors import NotFound
from tavern.media import storage
from tavern.media.config import validate_frozen_voice
from tavern.media.providers import ADAPTERS, connection, reference_bytes
from tavern.storage.store import Conflict

MEDIA_ENABLED = "json_extract(s.media_config, '$.' || j.kind || '.enabled') = 1"


class MediaService:
    def __init__(self, store):
        self.store = store
        self.tasks = {}
        self.running = {}
        self.claim_lock = asyncio.Lock()
        self.listeners = defaultdict(set)
        self.wake = asyncio.Event()
        self.closed = False
        self.loop = None
        self.cancelled = set()
        self.deleting = set()
        store.media_listener = self.notify

    async def start(self):
        self.loop = asyncio.get_running_loop()
        await file_io(self._recover)
        self.tasks["dispatcher"] = asyncio.create_task(self.dispatch())
        self.wake.set()

    def _recover(self) -> None:
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT j.id,j.session,j.status FROM media_jobs j JOIN sessions s ON s.id=j.session "
                f"WHERE j.status='running' OR (j.status='queued' AND NOT coalesce({MEDIA_ENABLED},0))"
            ).fetchall()
            for row in rows:
                if row["status"] == "running":
                    status = "interrupted"
                    error = "应用中断，服务端结果不明；未自动重发，手动重试可能再次计费"
                else:
                    status = "cancelled"
                    error = "此故事已关闭生成，未发起请求"
                db.execute(
                    "UPDATE media_jobs SET status=?,error=?,updated=?,seq=? WHERE id=?",
                    (
                        status,
                        error,
                        time.time(),
                        storage.next_sequence(db, row["session"]),
                        row["id"],
                    ),
                )

    def notify(self, sid):
        # Commits and API actions can finish on FastAPI's worker threads.
        if self.loop and not self.closed:
            self.loop.call_soon_threadsafe(self.changed, sid)

    def changed(self, sid, jid=None):
        if self.closed:
            return
        self.wake.set()
        for queue in self.listeners.get(sid, ()):
            # A hint never advances the durable cursor. Collapse a burst into
            # one reload instead of retaining whole jobs for slow observers.
            if queue.full():
                queue.get_nowait()
                queue.put_nowait("")
            else:
                queue.put_nowait(jid or "")

    def _claim(self, excluded: list[str], active: list[str], slots: int) -> list[dict]:
        with self.store.connection() as db:
            # Most notifications concern settings or finished jobs. An empty
            # queue needs no writer. The actual claim rechecks under the lock.
            if not db.execute("SELECT 1 FROM media_jobs WHERE status='queued' LIMIT 1").fetchone():
                return []
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT j.* FROM media_jobs j JOIN sessions s ON s.id=j.session "
                f"WHERE j.status='queued' AND {MEDIA_ENABLED} "
                "AND j.session NOT IN (SELECT value FROM json_each(?)) "
                "AND j.id NOT IN (SELECT value FROM json_each(?)) "
                "ORDER BY j.updated,j.rowid LIMIT ?",
                (json.dumps(excluded), json.dumps(active), slots),
            ).fetchall()
            for row in rows:
                db.execute(
                    "UPDATE media_jobs SET status='running',updated=?,seq=? WHERE id=?",
                    (time.time(), storage.next_sequence(db, row["session"]), row["id"]),
                )
            return [dict(row) for row in rows]

    async def dispatch(self):
        while not self.closed:
            await self.wake.wait()
            self.wake.clear()
            # Cancellation and deletion must see either an unclaimed SQL row
            # or a registered task, including while waiting for another writer.
            async with self.claim_lock:
                if self.closed or len(self.running) >= 2:
                    continue
                rows = await run_commit(
                    self._claim, list(self.deleting), list(self.running), 2 - len(self.running)
                )
                for row in rows:
                    if self.closed:
                        await file_io(self.failed, row, "interrupted", "应用已关闭，未发起生成")
                        continue
                    jid = row["id"]
                    task = asyncio.create_task(self.run(row))
                    self.running[jid] = (row, task)
                    self.tasks[jid] = asyncio.create_task(self._settle(row, task))
                    self.changed(row["session"], jid)

    def finish(self, row, result):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT status FROM media_jobs WHERE id=?", (row["id"],)).fetchone()
            if current is None or current[0] != "running":
                return
            request = json.loads(row["request"])
            name = request["speaker"] if row["kind"] == "speech" else "剧情插图"
            asset = storage.add_asset(
                self.store,
                db,
                row["session"],
                data=result.data,
                kind=row["kind"],
                mime=result.mime,
                name=name,
                description=request.get("prompt", ""),
                message=row["message"],
            )
            db.execute(
                "UPDATE media_jobs SET status='completed',asset=?,error='',updated=?,seq=? WHERE id=?",
                (asset, time.time(), storage.next_sequence(db, row["session"]), row["id"]),
            )

    def failed(self, row, status, error):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM media_jobs WHERE id=? AND status='running'", (row["id"],)
            ).fetchone():
                db.execute(
                    "UPDATE media_jobs SET status=?,error=?,updated=?,seq=? WHERE id=?",
                    (status, error, time.time(), storage.next_sequence(db, row["session"]), row["id"]),
                )

    async def run(self, row):
        key = ""
        try:
            request = json.loads(row["request"])
            if row["kind"] == "speech":
                # Queued and manually retried jobs can predate the current voice checks.
                validate_frozen_voice(request)
            key, proxy = await file_io(connection, self.store, request)
            references = (
                await file_io(reference_bytes, self.store, row["session"], request)
                if request.get("references")
                else []
            )
            async with asyncio.timeout(request["connection"]["timeout_seconds"]):
                result = await ADAPTERS[request["connection"]["adapter"]].generate(
                    request,
                    key=key,
                    proxy=proxy,
                    references=references,
                )
            # A SQLite/blob publication already running in a worker must finish
            # before shutdown releases this owner. Never report a partial save.
            await file_io(self.finish, row, result)
        except Exception as error:
            # This is the background task boundary: expose failure on its own
            # media card without reverting the committed story or retrying it.
            detail = str(error) or type(error).__name__
            if key:
                detail = detail.replace(key, "[API Key]")
            await file_io(self.failed, row, "failed", detail)

    async def _settle(self, row: dict, task: asyncio.Task) -> None:
        # The child can be cancelled before its first instruction. Its owner
        # waits for the terminal write before releasing the worker slot.
        jid = row["id"]
        try:
            await task
        except asyncio.CancelledError:
            await file_io(
                self.failed,
                row,
                "cancelled" if jid in self.cancelled else "interrupted",
                "已停止本地处理；服务端可能已计费，未自动重发",
            )
        finally:
            del self.running[jid]
            del self.tasks[jid]
            self.cancelled.discard(jid)
            self.changed(row["session"], jid)

    def request_cancel(self, jid):
        self.cancelled.add(jid)
        self.running[jid][1].cancel()
        return self.tasks[jid]

    def _cancel_queued(self, sid: str, jid: str) -> bool:
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM media_jobs WHERE id=? AND session=?", (jid, sid)).fetchone()
            if row is None:
                raise NotFound("媒体任务不存在")
            if row["status"] == "queued":
                db.execute(
                    "UPDATE media_jobs SET status='cancelled',error='用户取消，未发起请求',updated=?,seq=? "
                    "WHERE id=?",
                    (time.time(), storage.next_sequence(db, sid), jid),
                )
        return row["status"] == "queued"

    async def cancel(self, sid, jid):
        async with self.claim_lock:
            active = self.running.get(jid)
            if not active or active[0]["session"] != sid or active[1].done():
                if await file_io(self._cancel_queued, sid, jid):
                    self.changed(sid, jid)
                return
            task = self.request_cancel(jid)
        await asyncio.shield(task)

    async def cancel_running(self, sid, kinds=("speech", "image")):
        async with self.claim_lock:
            tasks = [
                self.request_cancel(jid)
                for jid, (row, _) in self.running.items()
                if row["session"] == sid and row["kind"] in kinds
            ]
        await asyncio.gather(*(asyncio.shield(task) for task in tasks))

    @asynccontextmanager
    async def deleting_session(self, sid):
        if sid in self.deleting:
            raise Conflict("正在删除此故事")
        # Keep queued jobs ineligible through cancellation and the final delete
        # transaction. On failure, surviving queued jobs are still recoverable.
        self.deleting.add(sid)
        try:
            await self.cancel_running(sid)
            yield
        finally:
            self.deleting.remove(sid)
            self.changed(sid)

    def stop(self):
        if self.closed:
            return
        self.closed = True
        self.wake.set()
        for queues in self.listeners.values():
            for queue in queues:
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(None)
        if dispatcher := self.tasks.get("dispatcher"):
            dispatcher.cancel()
        for _, task in self.running.values():
            task.cancel()

    async def close(self):
        self.stop()
        await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)
