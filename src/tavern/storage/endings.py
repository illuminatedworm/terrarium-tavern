"""Only the selected reply owns its current epilogue. Sealing belongs to the session."""

import json
import sqlite3
import time

from tavern.core.errors import NotFound
from tavern.storage.branch_history import branch_path
from tavern.storage.store import Conflict, Store, dump
from tavern.story.ending import MIN_ROUNDS, Ending, EndingEdit
from tavern.story.state import VERSION


def writable(db: sqlite3.Connection, sid: str) -> None:
    if db.execute("SELECT 1 FROM sessions WHERE id=? AND sealed_at IS NOT NULL", (sid,)).fetchone():
        raise Conflict("故事已完结，不能再改写。可以从游玩节点创建分支。")


def current_ending(db: sqlite3.Connection, sid: str, head: str | None) -> Ending:
    row = db.execute(
        "SELECT json_extract(snapshot,'$.story.version'), json_extract(snapshot,'$.story.ending') "
        "FROM messages WHERE session=? AND id=?",
        (sid, head),
    ).fetchone()
    if row and row[0] != VERSION and not (row[0] == 4 and row[1] is None):
        raise ValueError("不支持此剧情快照版本，无法更改尾声")
    return Ending.model_validate_json(row[1]) if row and row[1] is not None else Ending()


def save(db: sqlite3.Connection, sid: str, revision: int, head: str, ending: Ending, *, seal=False) -> None:
    if not db.execute(
        "UPDATE sessions SET revision=revision+1,sealed_at=? "
        "WHERE id=? AND revision=? AND head=? AND sealed_at IS NULL",
        (time.time() if seal else None, sid, revision, head),
    ).rowcount:
        raise Conflict("当前进度或结局草稿已改变，请刷新后重试")
    if not db.execute(
        "UPDATE messages SET snapshot=json_set(snapshot,'$.story.version',?,'$.story.ending',json(?)) "
        "WHERE session=? AND id=? AND role='assistant'",
        (VERSION, ending.model_dump_json(), sid, head),
    ).rowcount:
        raise Conflict("缺少当前游玩节点，未保存结局")


def change(store: Store, sid: str, edit: EndingEdit) -> dict:
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT head,revision FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            raise NotFound("故事不存在")
        writable(db, sid)
        if row["revision"] != edit.expected_revision:
            raise Conflict("故事已改变，请刷新后重试")
        if db.execute(
            "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review') "
            "UNION ALL SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')",
            (sid, sid),
        ).fetchone():
            raise Conflict("请先完成或取消当前回合、审核或上下文整理")
        head = row["head"]
        ending = current_ending(db, sid, head)
        action = edit.action
        if action == "enter":
            if ending.active:
                raise Conflict("已经进入尾声")
            if sum(m["role"] == "user" for m in branch_path(db, sid, head)) < MIN_ROUNDS:
                raise ValueError(f"请先完成至少 {MIN_ROUNDS} 轮游玩")
            ending.active = True
            ending.discussion_start = len(ending.exchanges)
        elif not ending.active:
            raise Conflict("请先进入尾声")
        if action in ("enter", "wishes"):
            if action == "enter" or ending.wishes != edit.wishes.strip():
                ending.wishes, ending.source = edit.wishes.strip(), "player"
            ending.extended = edit.extended
        elif action == "leave":
            ending = Ending(wishes=ending.wishes, source=ending.source, exchanges=ending.exchanges)
        elif action == "return":
            ending.draft, ending.question = None, False
        elif action == "dismiss":
            ending.invitation = "dismissed"
        elif action == "seal":
            if ending.question or not ending.draft or not ending.draft.complete():
                raise Conflict("请先完成并审阅结局草稿")
        save(db, sid, edit.expected_revision, head, ending, seal=action == "seal")
    return {"revision": edit.expected_revision + 1}


def commit_exchange(store: Store, tid: str, head: str, data: dict) -> None:
    """Commit only ending materials. Discard all transient script, lore and window changes."""
    ending = Ending.model_validate(data)
    with store.publishing(tid) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT session,status,request FROM turns WHERE id=?", (tid,)).fetchone()
        if not row or row["status"] != "running":
            raise Conflict("任务已取消或结束")
        sid = row["session"]
        if not current_ending(db, sid, head).active or not ending.active:
            raise Conflict("尾声已退出")
        save(db, sid, json.loads(row["request"])["expected_revision"], head, ending)
        db.execute("UPDATE turns SET status='committed',pending=NULL WHERE id=?", (tid,))
        store.story_cache.finish(db, sid, tid, "committed")
        db.execute("DELETE FROM story_progress WHERE turn=?", (tid,))
        db.execute("DELETE FROM story_lore_admissions WHERE turn=?", (tid,))
        db.execute(
            "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
            (tid, "committed", dump({"message_id": head, "ending_only": True}), time.time()),
        )
