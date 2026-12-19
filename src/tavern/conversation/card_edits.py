"""Conversation edits make a reviewable sibling of the current reply."""

import json

from tavern.character.card_sync import apply_sync, sync_items
from tavern.character.card_workflow import validate_document
from tavern.character.cards import card_root, card_view
from tavern.character.worldbooks import REGISTRY, apply_mounts, mounted_ids
from tavern.conversation.update_review import finish_turn
from tavern.core.errors import NotFound
from tavern.core.models import CardSync, ContentEdit, SessionWorldbooks, TurnRequest
from tavern.storage.message_copy import copy_snapshot
from tavern.storage.snapshot_documents import SnapshotDocuments
from tavern.storage.store import Conflict, Store, uid
from tavern.storage.worldbooks import read as read_worldbook
from tavern.story.state import read_story_state


def edit_source(store: Store, sid: str) -> dict:
    # The head, its complete snapshot and the pinned shelf baseline must come
    # from one read, without decoding the entire history just to edit a card.
    with store.connection() as db:
        db.execute("BEGIN")
        row = db.execute("SELECT id,head,card,card_data,policy FROM sessions WHERE id=?", (sid,)).fetchone()
        if row is None:
            raise NotFound("会话不存在")
        reply = db.execute(
            "SELECT * FROM messages WHERE id=? AND session=? AND role='assistant'", (row["head"], sid)
        ).fetchone()
        if reply is None:
            raise ValueError("请先选择有开场白或角色回复的对话进度")
        policy = row["policy"] or store.settings_document(db=db).story.policy
        message = dict(reply)
        snapshot = SnapshotDocuments(db, sid).decode(message.pop("snapshot"))
    read_story_state(snapshot)
    for field in ("story_segments", "auxiliary"):
        message[field] = json.loads(message[field])
    return {
        "id": sid,
        "head": row["head"],
        "card": row["card"],
        "card_data": json.loads(row["card_data"]),
        "policy_effective": policy,
        "snapshot": snapshot,
        "reply": message,
    }


def _document(session):
    return (session["snapshot"].get("content") or {}).get("document", session["card_data"]["document"])


def _shelf_card(store, session):
    try:
        return store.card(session["card"])
    except NotFound:
        raise NotFound("书架角色卡已删除，无法同步") from None


def sync_preview(store: Store, sid: str) -> dict:
    session = edit_source(store, sid)
    card = _shelf_card(store, session)
    return {
        "card": {"id": card["id"], "name": card["name"], "revision": card["revision"]},
        "items": sync_items(
            session["card_data"]["document"],
            _document(session),
            card["document"],
            mounted_ids(session["snapshot"]),
        ),
    }


def _mount_books(store, session, change):
    registry = session["snapshot"].get(REGISTRY, [])
    names = {item["id"]: item["name"] for item in registry}
    wanted, reload = set(change.worldbook_ids), set(change.reload)
    if names.keys() == wanted and not reload:
        raise ValueError("挂载选择没有变化")
    with store.connection() as db:
        db.execute("BEGIN")
        rows = {
            wid: read_worldbook(db, wid) for wid in change.worldbook_ids if wid not in names or wid in reload
        }
    document, mounted = apply_mounts(_document(session), registry, change.worldbook_ids, reload, rows)
    groups = (
        ("挂载", [rows[wid]["name"] for wid in change.worldbook_ids if wid not in names]),
        ("卸载", [name for wid, name in names.items() if wid not in wanted]),
        ("重新载入", [rows[wid]["name"] for wid in change.reload]),
    )
    reason = "；".join(f"{label}「{'」「'.join(items)}」" for label, items in groups if items)
    return document, mounted, reason


def apply_card_edit(store: Store, sid: str, change: ContentEdit | SessionWorldbooks | CardSync) -> None:
    if change.expected_revision is None:
        raise ValueError("缺少对话版本")
    session = edit_source(store, sid)
    mounted = None
    if isinstance(change, ContentEdit):
        text, reason = "编辑对话世界书", "手工编辑对话世界书"
        original = _document(session)
        data = {**card_view(original), "character_book": card_view(change.document).get("character_book", {})}
        document = {**original, "data": data} if card_root(original) else data
    elif isinstance(change, SessionWorldbooks):
        text = "调整挂载世界书"
        document, mounted, reason = _mount_books(store, session, change)
    else:
        card = _shelf_card(store, session)
        if card["revision"] != change.card_revision:
            raise Conflict("书架角色卡已更新，请重新打开同步")
        text, reason = "同步书架角色卡", f"从书架角色卡同步 {len(set(change.keys))} 项"
        document = apply_sync(
            session["card_data"]["document"],
            _document(session),
            card["document"],
            change.keys,
            mounted_ids(session["snapshot"]),
        )
    validate_document(document)
    request = TurnRequest(
        text=text,
        expected_revision=change.expected_revision,
        operation_id=change.operation_id or uid(),
        allow_content_edit=True,
    )
    tid, created = store.create_turn(sid, request, model_task=False)
    if not created:
        return
    try:
        store.set_turn(tid, status="running")
        before = session["snapshot"]
        mid = uid()
        snapshot = copy_snapshot(before, {session["head"]: mid})
        snapshot["content"] = {"document": document, "reason": reason, "turn": tid}
        if mounted is not None:
            snapshot[REGISTRY] = mounted
        message = {**session["reply"], "id": mid, "snapshot": snapshot}
        pending = {
            "messages": [message],
            "before": before,
            "reason": reason,
            "version_of": session["head"],
        }
        finish_turn(store, tid, session, pending, snapshot)
    except Exception as error:
        store.stop_turn(tid, "error", str(error), {"message": str(error)})
        raise
