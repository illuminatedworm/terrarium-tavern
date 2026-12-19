"""Card editing workspaces are independent of story sessions and turn snapshots."""

import json
import time

from tavern.character.editor_activity import PUBLIC_KINDS
from tavern.character.editor_storage import Conversations
from tavern.core.errors import NotFound
from tavern.core.usage import aggregate_cache_usage
from tavern.storage.store import dump

READER_EVENT_COLUMNS = "seq,run,kind,created,CASE WHEN kind='completed' THEN '{}' ELSE payload END AS payload"


def initialize_editor_tables(store):
    with store.connection() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS card_edits(
                id TEXT PRIMARY KEY, card TEXT NOT NULL, source TEXT NOT NULL,
                base_revision INTEGER NOT NULL, base_document TEXT NOT NULL,
                document TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS card_edit_versions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL,
                document TEXT NOT NULL, reason TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS card_edit_runs(
                id TEXT PRIMARY KEY, workspace TEXT NOT NULL, operation TEXT NOT NULL,
                request TEXT NOT NULL, status TEXT NOT NULL, response TEXT NOT NULL DEFAULT '',
                error TEXT, created REAL NOT NULL, UNIQUE(workspace,operation));
            CREATE INDEX IF NOT EXISTS card_edit_runs_recent ON card_edit_runs(workspace,created);
            CREATE INDEX IF NOT EXISTS card_edit_runs_active ON card_edit_runs(workspace)
                WHERE status IN ('queued','running');
            CREATE TABLE IF NOT EXISTS card_edit_events(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL,
                kind TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS card_edit_saves(
                workspace TEXT NOT NULL, operation TEXT NOT NULL, result TEXT NOT NULL,
                PRIMARY KEY(workspace,operation));
            CREATE TABLE IF NOT EXISTS card_edit_contexts(
                workspace TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS card_edit_events_run ON card_edit_events(run,seq);
            CREATE INDEX IF NOT EXISTS card_edit_versions_workspace ON card_edit_versions(workspace,id);
            CREATE INDEX IF NOT EXISTS card_edits_card ON card_edits(card);
        """)

    from tavern.character.editor_storage import initialize

    initialize(store)
    from tavern.character.editor_attachments import migrate_message_attachments

    migrate_message_attachments(store)


def recover_editor_runs(store):
    with store.connection() as db:
        db.execute(
            "UPDATE card_edit_runs SET status='interrupted',error='服务重启，可继续本轮或丢弃进度' "
            "WHERE status IN ('queued','running')"
        )


class EditorStore(Conversations):
    def __init__(self, store):
        self.store = store

    def stream_state(self, rid):
        with self.store.connection() as db:
            row = db.execute("SELECT status,workspace FROM card_edit_runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise NotFound("编辑任务不存在")
        return row

    def run(self, rid):
        with self.store.connection() as db:
            row = db.execute("SELECT * FROM card_edit_runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise NotFound("编辑任务不存在")
        return {**dict(row), "request": json.loads(row["request"])}

    def context(self, wid, db=None):
        if db is None:
            with self.store.connection() as connection:
                return self.context(wid, connection)
        row = db.execute("SELECT payload FROM card_edit_contexts WHERE workspace=?", (wid,)).fetchone()
        return json.loads(row[0]) if row else None

    def event(self, rid, kind, payload, *, db=None):
        if db is None:
            with self.store.publishing(rid) as connection:
                return self.event(rid, kind, payload, db=connection)
        db.execute(
            "INSERT INTO card_edit_events(run,kind,payload,created) VALUES (?,?,?,?)",
            (rid, kind, dump(payload), time.time()),
        )

    def stop_run(self, rid: str, status: str, error: str) -> None:
        """Publish a terminal state and its final SSE event as one fact."""
        with self.store.publishing(rid) as db:
            changed = db.execute(
                "UPDATE card_edit_runs SET status=?,error=? WHERE id=? AND status IN ('queued','running')",
                (status, error, rid),
            ).rowcount
            if changed:
                if status == "cancelled":
                    self.event(rid, "cancelled", {}, db=db)
                else:
                    self.event(rid, "error", {"message": error}, db=db)

    def events(self, rid, after=0, *, reader=False):
        kinds = (*PUBLIC_KINDS, "context_stats", "context_warning") if reader else ()
        where = f"AND kind IN ({','.join('?' for _ in kinds)})" if kinds else ""
        columns = READER_EVENT_COLUMNS if reader else "*"
        with self.store.connection() as db:
            return [
                {**dict(r), "payload": json.loads(r["payload"])}
                for r in db.execute(
                    f"SELECT {columns} FROM card_edit_events WHERE run=? AND seq>? {where} ORDER BY seq LIMIT 200",
                    (rid, after, *kinds),
                )
            ]

    def conversation_cache_usage(self, wid):
        with self.store.connection() as db:
            rows = db.execute(
                """SELECT r.id,e.kind,json_extract(e.payload,'$.usage') AS usage,
                json_extract(e.payload,'$.calls') AS calls FROM card_edit_runs r
                LEFT JOIN card_edit_events e ON e.run=r.id AND
                    (e.kind='completed' OR (e.kind IN ('context_stats','usage') AND json_type(e.payload,'$.usage')='object'))
                WHERE r.workspace=? ORDER BY r.created,r.id,e.seq""",
                (wid,),
            ).fetchall()
        runs = {}
        for row in rows:
            run = runs.setdefault(row["id"], {"usages": [], "calls": 0})
            if row["kind"] in ("context_stats", "usage"):
                run["usages"].append(json.loads(row["usage"]))
            elif row["kind"] == "completed":
                # completed repeats the last response, not a new request. Old
                # pruned per-call records cannot be reconstructed from it.
                run["calls"] = row["calls"] if row["calls"] is not None else 1
        usages = []
        for run in runs.values():
            usages.extend(run["usages"])
            if not run["usages"] or len(run["usages"]) < run["calls"]:
                usages.append(None)
        return aggregate_cache_usage(usages)

    def activity(self, rid, after=0, *, reader=False):
        with self.store.connection() as db:
            placeholders = ",".join("?" for _ in PUBLIC_KINDS)
            rows = db.execute(
                f"""SELECT {READER_EVENT_COLUMNS if reader else "*"} FROM card_edit_events WHERE run=? AND seq>?
                AND kind IN ({placeholders}) ORDER BY seq LIMIT 201""",
                (rid, after, *PUBLIC_KINDS),
            ).fetchall()
        events = [{**dict(row), "payload": json.loads(row["payload"])} for row in rows[:200]]
        return {
            "events": events,
            "has_more": len(rows) > 200,
            "next_cursor": events[-1]["seq"] if events else after,
        }
