"""Dialogue records belong to a pending attempt, then to its committed reply version."""

import json
import sqlite3


def save_admissions(db, records, *, turn=None, message=None):
    db.executemany(
        "INSERT INTO story_lore_admissions(turn,message_id,anchor_id,id,ref,title,text) VALUES (?,?,?,?,?,?,?)",
        ((turn, message, r["anchor_id"], r["id"], r["ref"], r["title"], r["text"]) for r in records),
    )


def turn_directory(db: sqlite3.Connection, tid: str) -> list[dict]:
    return [
        dict(row)
        for row in db.execute(
            "SELECT anchor_id,id,title FROM story_lore_admissions WHERE turn=? ORDER BY rowid", (tid,)
        )
    ]


def copy_reply_admissions(db: sqlite3.Connection, originals: str, ids: dict[str, str]) -> None:
    # Order only small references. Keep the complete, potentially large
    # admission text inside SQLite while copying it to the new reply.
    records = db.execute(
        "SELECT a.rowid, a.message_id, a.anchor_id FROM json_each(?) p "
        "CROSS JOIN story_lore_admissions a ON a.message_id=p.value ORDER BY p.key,a.rowid",
        (originals,),
    )
    db.executemany(
        "INSERT INTO story_lore_admissions(message_id,anchor_id,id,ref,title,text) "
        "SELECT ?,?,id,ref,title,text FROM story_lore_admissions WHERE rowid=?",
        ((ids[mid], ids.get(anchor, anchor), rowid) for rowid, mid, anchor in records),
    )


def remove_injection(db: sqlite3.Connection, branch: list[str], anchor: str, entry: str) -> None:
    """Locate the admission and affected slots before changing any snapshots."""
    try:
        path = branch[branch.index(anchor) :]
    except ValueError:
        raise ValueError("只能移除当前分支中的世界书注入") from None
    params = (json.dumps(path), anchor, entry)
    active = db.execute(
        """SELECT ids.key,r.key FROM json_each(?) ids
        CROSS JOIN messages m ON m.id=ids.value
        CROSS JOIN json_each(m.snapshot,'$.lore_injections') r
        WHERE json_extract(r.value,'$.anchor_id')=? AND json_extract(r.value,'$.id')=?""",
        params,
    ).fetchall()
    # A same-turn edit can retire the active copy before the reply commits.
    # Its admission still ends the pre-admission markers, without restoring presence.
    archived = db.execute(
        """SELECT ids.key,a.rowid FROM json_each(?) ids
        CROSS JOIN story_lore_admissions a ON a.message_id=ids.value
        WHERE a.anchor_id=? AND a.id=?""",
        params,
    ).fetchall()
    if not active and not archived:
        raise ValueError("世界书注入不存在")

    marker = {"id": entry, "anchor_id": anchor, "manually_removed": True}
    # The anchor/user snapshots can predate the first injection. Preserve
    # that removal across regeneration. Entry IDs are arbitrary JSON keys.
    first = min(row[0] for row in (*active, *archived))
    if first:
        rows = db.execute(
            "SELECT m.id,m.snapshot FROM json_each(?) ids CROSS JOIN messages m ON m.id=ids.value",
            (json.dumps(path[:first]),),
        )
        for mid, raw in rows:
            snapshot = json.loads(raw)
            snapshot.setdefault("lore_injections", []).append(marker)
            snapshot.setdefault("lore", {})[entry] = {"present": True}
            db.execute(
                "UPDATE messages SET snapshot=? WHERE id=?", (json.dumps(snapshot, ensure_ascii=False), mid)
            )

    # Replace only matching array elements. Slot positions never shift and
    # unrelated state, including the original cooldown, remains intact.
    value = json.dumps(marker, ensure_ascii=False)
    db.executemany(
        "UPDATE messages SET snapshot=json_replace(snapshot,?,json(?)) WHERE id=?",
        ((f"$.lore_injections[{slot}]", value, path[pos]) for pos, slot in active),
    )
    db.executemany("DELETE FROM story_lore_admissions WHERE rowid=?", ((row[1],) for row in archived))


def upgrade_admissions(db: sqlite3.Connection) -> None:
    """Recover each original admission once, including continuations of an edited draft."""
    from tavern.story.lore_records import freeze_admissions

    events = db.execute(
        "SELECT t.id,t.status,t.session,e.payload,c.message,json_extract(t.request,'$.resume_turn_id') AS resumed "
        "FROM events e JOIN turns t ON t.id=e.turn LEFT JOIN changes c ON c.turn=t.id WHERE e.kind='input_ready' "
        "AND json_type(e.payload,'$.lore_admissions') IS NULL AND json_type(e.payload,'$.message')='object' "
        "AND (json_array_length(e.payload,'$.lore_injections')>0 OR json_extract(t.request,'$.resume_turn_id') IS NOT NULL) "
        "ORDER BY e.seq"
    )
    for row in events:
        owner = row["message"] if row["status"] == "committed" else None
        if not owner and row["status"] == "committed":
            continue
        frozen = []
        if row["resumed"]:
            frozen = db.execute(
                "SELECT anchor_id,id,ref,title,text FROM story_lore_admissions WHERE turn=? ORDER BY rowid",
                (row["resumed"],),
            ).fetchall()
        if not frozen:
            event = json.loads(row["payload"])
            message = event["message"]
            records = [
                r
                for r in event.get("lore_injections", ())
                if not r.get("manually_removed") and r.get("source_ids", [])[-1:] == [message["id"]]
            ]
            if not records:
                continue
            snapshot = message["snapshot"]
            if owner:
                maps = db.execute(
                    "SELECT json_extract(snapshot,'$.story.lore_references'),json_extract(snapshot,'$.story.model_references') "
                    "FROM messages WHERE id=?",
                    (owner,),
                ).fetchone()
            else:
                maps = db.execute(
                    "SELECT json_extract(payload,'$.snapshot.story.lore_references'),"
                    "json_extract(payload,'$.snapshot.story.model_references') FROM story_progress WHERE turn=?",
                    (row["id"],),
                ).fetchone()
            story = dict(snapshot.get("story", {}))
            if maps:
                for name, value in zip(("lore_references", "model_references"), maps, strict=True):
                    if value is not None:
                        story[name] = json.loads(value)
            document = (snapshot.get("content") or {}).get("document")
            session = db.execute(
                "SELECT persona,CASE WHEN ? THEN json_extract(card_data,'$.document') END AS document "
                "FROM sessions WHERE id=?",
                (document is None, row["session"]),
            ).fetchone()
            frozen = freeze_admissions(
                document if document is not None else json.loads(session["document"]),
                snapshot,
                session["persona"],
                records,
                saved_references=story,
            )
        if owner:
            # Use this reply's tombstones. A shared user/first-message anchor can
            # also be marked by removal on a different regeneration of the reply.
            removed = {
                tuple(key)
                for key in db.execute(
                    "SELECT json_extract(r.value,'$.anchor_id'), json_extract(r.value,'$.id') "
                    "FROM messages m, json_each(m.snapshot,'$.lore_injections') r "
                    "WHERE m.id=? AND json_extract(r.value,'$.manually_removed')=1",
                    (owner,),
                )
            }
            if removed:
                frozen = [r for r in frozen if (r["anchor_id"], r["id"]) not in removed]
        save_admissions(db, frozen, message=owner, turn=None if owner else row["id"])
