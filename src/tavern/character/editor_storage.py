"""Card Author conversation storage; pending progress never replaces committed cards."""

import copy
import json
import time

from tavern.character.card_workflow import validate_document, validation_report
from tavern.character.cards import card_view, diagnose
from tavern.character.editor_cache import DEFAULT_FOLLOW
from tavern.character.editor_view import reader_cards, reader_runs
from tavern.character.editor_worldbook import (
    NAME_LIMIT,
    is_worldbook,
    library_document,
    reject_worldbook,
    validate_worldbook_document,
)
from tavern.character.resources import draft_assets, prune_assets
from tavern.core.errors import NotFound
from tavern.core.json_values import same_json
from tavern.core.model_view import ModelView
from tavern.storage import worldbooks
from tavern.storage.store import Conflict, dump, uid


def copy_name(names, name, limit=None):
    """First unused "（副本）" name; ``limit`` trims the original so numbered copies still fit."""
    index = 1
    while True:
        tail = "（副本）" if index == 1 else f"（副本） {index}"
        candidate = (name[: limit - len(tail)] if limit else name) + tail
        if candidate not in names:
            return candidate
        index += 1


def initialize(store):
    with store.connection() as db:
        db.executescript("""BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS card_author_conversations(
                id TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0, title TEXT NOT NULL DEFAULT '',
                payload TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, next_ref INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS card_author_progress(workspace TEXT PRIMARY KEY, run TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS card_author_messages(workspace TEXT NOT NULL, seq INTEGER NOT NULL,
                role TEXT NOT NULL, content TEXT NOT NULL, run TEXT NOT NULL, PRIMARY KEY(workspace,seq));
            CREATE TABLE IF NOT EXISTS card_author_traces(run TEXT PRIMARY KEY, payload TEXT NOT NULL);
        """)
        columns = {r[1] for r in db.execute("PRAGMA table_info(card_author_conversations)")}
        if "channel_origin" not in columns:
            db.execute("ALTER TABLE card_author_conversations ADD COLUMN channel_origin TEXT")
            db.execute(
                "ALTER TABLE card_author_conversations ADD COLUMN model_selection TEXT NOT NULL DEFAULT '{}'"
            )
        if "cache_follow" not in columns:
            db.execute(
                "ALTER TABLE card_author_conversations ADD COLUMN cache_follow TEXT NOT NULL DEFAULT '{}'"
            )
        if "ref" not in {r[1] for r in db.execute("PRAGMA table_info(card_edit_versions)")}:
            db.execute("ALTER TABLE card_edit_versions ADD COLUMN ref TEXT NOT NULL DEFAULT 'C1'")
        if "snapshot" not in {r[1] for r in db.execute("PRAGMA table_info(card_edit_versions)")}:
            db.execute("ALTER TABLE card_edit_versions ADD COLUMN snapshot TEXT")
        for row in db.execute("SELECT * FROM card_edits").fetchall():
            item = {key: json.loads(row[key]) for key in ("source", "base_document", "document")}
            item.update(
                ref="C1",
                card=row["card"],
                base_revision=row["base_revision"],
                kind="draft",
                brief="",
            )
            db.execute(
                "INSERT OR IGNORE INTO card_author_conversations(id,revision,title,payload,created,updated,next_ref) VALUES (?,?, '', ?, ?, ?, 2)",
                (
                    row["id"],
                    row["revision"],
                    dump({"cards": [item], "state": {}}),
                    row["created"],
                    row["created"],
                ),
            )
            seq = 0
            for run in db.execute(
                "SELECT * FROM card_edit_runs WHERE workspace=? ORDER BY created,rowid", (row["id"],)
            ):
                for role, text in (
                    ("user", json.loads(run["request"]).get("text", "")),
                    ("assistant", run["response"]),
                ):
                    if text:
                        seq += 1
                        db.execute(
                            "INSERT OR IGNORE INTO card_author_messages VALUES (?,?,?,?,?)",
                            (row["id"], seq, role, text, run["id"]),
                        )
            context = db.execute(
                "SELECT payload FROM card_edit_contexts WHERE workspace=?", (row["id"],)
            ).fetchone()
            latest = db.execute(
                "SELECT id FROM card_edit_runs WHERE workspace=? AND status='completed' ORDER BY created DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            if context and latest:
                record = json.loads(context[0])
                view = ModelView()
                view.reverse = record.get("view", {}).get("reverse", {})
                view.reserved = set(record.get("view", {}).get("reserved", []))
                messages = copy.deepcopy(record.get("messages", []))
                for message in messages:
                    if view.reverse:
                        if isinstance(message.get("content"), str):
                            message["content"] = view.restore(message["content"])
                        for call in message.get("tool_calls", []):
                            call["function"]["arguments"] = view.restore(call["function"]["arguments"])
                db.execute(
                    "INSERT OR IGNORE INTO card_author_traces VALUES (?,?)", (latest[0], dump(messages))
                )
        db.execute("DELETE FROM card_edits")
        # Keep only compact projections in the indexes. The shelf needs no
        # documents, and run ancestry needs neither input text nor responses.
        db.execute("""CREATE INDEX IF NOT EXISTS card_author_shelf ON card_author_conversations(
            id,revision,title,created,updated,channel_origin,model_selection,cache_follow,
            json_array_length(payload,'$.cards'),json_extract(payload,'$.cards[0].card'),
            json_array_length(payload,'$.files'),json_extract(payload,'$.files'),
            json_type(payload,'$.state.persona_attachments'))""")
        db.execute("""CREATE INDEX IF NOT EXISTS card_edit_runs_summary ON card_edit_runs(
            workspace,id,status,created,error,json_extract(request,'$.resume_run_id'),
            json_extract(request,'$.skill'),json_extract(request,'$._target_labels'))""")
        # id is the rowid, already ordered within each (workspace,ref).
        db.execute("CREATE INDEX IF NOT EXISTS card_edit_versions_ref ON card_edit_versions(workspace,ref)")
        db.execute("DROP INDEX IF EXISTS card_edit_versions_workspace")


class Conversations:
    def load(self, db, wid, *, metadata_only=False):
        columns = "id,revision,channel_origin,model_selection,cache_follow" if metadata_only else "*"
        index = "INDEXED BY card_author_shelf" if metadata_only else ""
        row = db.execute(
            f"SELECT {columns} FROM card_author_conversations {index} WHERE id=?", (wid,)
        ).fetchone()
        if not row:
            raise NotFound("制卡对话不存在")
        metadata = dict(row)
        payload = {} if metadata_only else json.loads(metadata.pop("payload"))
        return {
            **metadata,
            **payload,
            "model_selection": json.loads(row["model_selection"]),
            # Rows predating the strategy keep the fixed-prefix behavior.
            "cache_follow": {**DEFAULT_FOLLOW, "mode": "fixed", **json.loads(row["cache_follow"])},
        }

    def write(self, db, workspace, *, increment=True):
        payload = {"cards": workspace["cards"], "state": workspace["state"]}
        if "files" in workspace:
            payload["files"] = workspace["files"]
        if workspace.get("environment"):
            payload["environment"] = workspace["environment"]
        db.execute(
            "UPDATE card_author_conversations SET payload=?,revision=revision+?,updated=? WHERE id=?",
            (dump(payload), int(increment), time.time(), workspace["id"]),
        )

    def check(self, db, wid, revision, idle=True, *, metadata_only=False):
        workspace = self.load(db, wid, metadata_only=metadata_only)
        if workspace["revision"] != revision:
            raise Conflict("制卡对话已改变，请重新载入")
        if (
            idle
            and db.execute(
                "SELECT 1 FROM card_edit_runs WHERE workspace=? AND status IN ('queued','running')", (wid,)
            ).fetchone()
        ):
            raise Conflict("请先等待或停止当前编辑任务")
        if idle and db.execute("SELECT 1 FROM card_author_progress WHERE workspace=?", (wid,)).fetchone():
            raise Conflict("请先继续或丢弃本轮未完成进度")
        return workspace

    def set_cache_follow(self, wid, revision, mode, interval, offset, reply_ref):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, wid, revision, metadata_only=True)
            if mode == "manual" and (
                not reply_ref
                or not db.execute(
                    "SELECT 1 FROM card_author_messages WHERE workspace=? AND seq=? AND role='assistant'",
                    (wid, reply_ref[1:]),
                ).fetchone()
            ):
                raise ValueError("请选择本对话中已完成的制卡回复")
            baseline = db.execute(
                "SELECT count(*) FROM card_author_messages WHERE workspace=? AND role='assistant'", (wid,)
            ).fetchone()[0]
            policy = {
                "mode": mode,
                "interval": interval,
                "offset": offset,
                "baseline": baseline,
                "reply_ref": reply_ref,
            }
            db.execute(
                "UPDATE card_author_conversations SET cache_follow=?,revision=revision+1 WHERE id=?",
                (dump(policy), wid),
            )
        return self.conversation(wid)

    def initialize_channel(self, db, wid):
        from tavern.core.channels import provider_channel

        document = self.store.settings_document(db=db)
        profile = document.shared.card_author
        cfg = self.store.settings(document=document).for_role("card_author")
        selection = {key: getattr(profile, key) for key in ("provider_id", "model")}
        db.execute(
            "UPDATE card_author_conversations SET channel_origin=?,model_selection=?,cache_follow=? WHERE id=?",
            (provider_channel(cfg), dump(selection) if profile.model else "{}", dump(DEFAULT_FOLLOW), wid),
        )

    def create_conversation(self, title=""):
        wid, now = uid(), time.time()
        with self.store.connection() as db:
            db.execute(
                "INSERT INTO card_author_conversations(id,revision,title,payload,created,updated,next_ref) VALUES (?,0,?,?,?,?,1)",
                (wid, title, dump({"cards": [], "state": {}}), now, now),
            )
            self.initialize_channel(db, wid)
            self.store.create_message_adapter(db, "editor", wid)
        return self.conversation(wid)

    def conversations(self, cid=None):
        # The shelf only needs counts and labels. Card bodies and attachment
        # contents can dominate the stored JSON and never leave SQLite here.
        filter_card = (
            """WHERE json_extract(c.payload,'$.cards[0].card')=? OR
            (json_array_length(c.payload,'$.cards')>1 AND EXISTS (
                SELECT 1 FROM json_each(c.payload,'$.cards') item WHERE json_extract(item.value,'$.card')=?))"""
            if cid is not None
            else ""
        )
        with self.store.connection() as db:
            rows = db.execute(
                f"""SELECT c.id,c.revision,c.created,c.updated,c.channel_origin,
                coalesce(nullif(c.title,''),nullif((SELECT substr(content,1,64) FROM card_author_messages
                    WHERE workspace=c.id AND role='user' ORDER BY seq LIMIT 1),''),'新制卡对话') AS title,
                json_array_length(c.payload,'$.cards') AS card_count,
                CASE WHEN json_type(c.payload,'$.state.persona_attachments') IS NULL THEN 0
                  ELSE (SELECT count(*) FROM json_each(c.payload,'$.state.persona_attachments')) END
                    + coalesce(json_array_length(c.payload,'$.files'),0) AS other_count,
                coalesce((SELECT status FROM card_edit_runs WHERE workspace=c.id ORDER BY created DESC,rowid DESC LIMIT 1),'empty') AS status,
                (SELECT count(*) FROM card_edit_runs WHERE workspace=c.id) AS turn_count,
                EXISTS(SELECT 1 FROM card_author_progress WHERE workspace=c.id) AS resumable
                FROM card_author_conversations c INDEXED BY card_author_shelf {filter_card}
                ORDER BY c.updated DESC,c.rowid DESC""",
                (cid, cid) if cid is not None else (),
            )
            result = []
            for row in rows:
                item = dict(row)
                item.update(card=cid, reference_count=item.pop("other_count") + item["card_count"])
                result.append(item)
            return result

    @staticmethod
    def files(db, wid: str) -> list[dict]:
        row = db.execute(
            "SELECT json_extract(payload,'$.files') FROM card_author_conversations "
            "INDEXED BY card_author_shelf WHERE id=?",
            (wid,),
        ).fetchone()
        if row is None:
            raise NotFound("制卡对话不存在")
        return json.loads(row[0]) if row[0] else []

    def messages(self, wid, db=None, *, files=None, ref=None, search: tuple[str, int] | None = None):
        if db is None:
            with self.store.connection() as connection:
                connection.execute("BEGIN")
                return self.messages(wid, connection, files=files, ref=ref, search=search)
        if files is None:
            files = self.files(db, wid)
        attachments = {}
        for file in files:
            if message_ref := file.get("message_ref"):
                attachments.setdefault(message_ref, []).append(file)
        where = "AND m.seq=substr(?,2) AND 'H'||m.seq=?" if ref is not None else ""
        # Search returns the latest matching page in chronological order.
        # Walk backwards and stop at its limit, retaining Unicode casefold
        # and attachment-name matching instead of SQLite's ASCII lower().
        order = "DESC" if search else "ASC"
        terms = search[0].casefold().split() if search and search[0] != "*" else []
        rows = db.execute(
            f"""WITH RECURSIVE runs AS MATERIALIZED (
                    SELECT id,status,json_extract(request,'$.resume_run_id') AS prior,
                        json_extract(request,'$.skill') AS skill,json_extract(request,'$._target_labels') AS labels
                    FROM card_edit_runs INDEXED BY card_edit_runs_summary WHERE workspace=?
                ), live(id) AS (
                    SELECT id FROM runs WHERE status IN ('queued','running','completed')
                    UNION SELECT run FROM card_author_progress WHERE workspace=?
                    UNION SELECT r.prior FROM live l JOIN runs r ON r.id=l.id WHERE r.prior IS NOT NULL
                )
                SELECT m.*, r.skill, r.labels AS target_labels,
                   CASE WHEN r.id IS NOT NULL AND r.status NOT IN ('queued','running','completed')
                        AND r.id NOT IN (SELECT id FROM live) THEN 1 ELSE 0 END AS discarded
                   FROM card_author_messages m LEFT JOIN runs r ON m.role='user' AND r.id=m.run
                   WHERE m.workspace=? {where} ORDER BY m.seq {order}""",
            (wid, wid, wid, ref, ref) if ref is not None else (wid, wid, wid),
        )
        result = []
        for row in rows:
            message_ref = f"H{row['seq']}"
            attached = attachments.get(message_ref, [])
            if terms:
                text = (row["content"] + " " + " ".join(f["name"] for f in attached)).casefold()
                if not all(term in text for term in terms):
                    continue
            result.append(
                {
                    **dict(row),
                    "ref": message_ref,
                    "target_labels": json.loads(row["target_labels"] or "[]"),
                    "attachments": attached,
                }
            )
            if search and len(result) == search[1]:
                break
        if search:
            result.reverse()
        return result

    def message(self, db, wid, role, text, rid):
        seq = db.execute(
            "SELECT coalesce(max(seq),0)+1 FROM card_author_messages WHERE workspace=?", (wid,)
        ).fetchone()[0]
        db.execute("INSERT INTO card_author_messages VALUES (?,?,?,?,?)", (wid, seq, role, text, rid))
        return f"H{seq}"

    @staticmethod
    def exchange_runs(db, wid: str, completed: list[str]) -> set[str]:
        # Continuing a failed attempt creates a new run. Follow the explicit
        # chain so earlier inputs stay with their answer and discarded requests
        # are never assigned to the next unrelated reply.
        return {
            row[0]
            for row in db.execute(
                """WITH RECURSIVE attempts(id) AS (
                    SELECT value FROM json_each(?)
                    UNION
                    SELECT json_extract(r.request,'$.resume_run_id')
                    FROM attempts a JOIN card_edit_runs r ON r.id=a.id
                    WHERE r.workspace=? AND json_extract(r.request,'$.resume_run_id') IS NOT NULL
                ) SELECT id FROM attempts""",
                (dump(completed), wid),
            )
        }

    def message_trace(self, wid: str, message: dict) -> list[dict]:
        with self.store.connection() as db:
            rid = message["run"]
            if message["role"] == "user":
                reply = db.execute(
                    "SELECT run FROM card_author_messages WHERE workspace=? AND seq>? "
                    "AND role='assistant' ORDER BY seq LIMIT 1",
                    (wid, message["seq"]),
                ).fetchone()
                if not reply or rid not in self.exchange_runs(db, wid, [reply["run"]]):
                    return []
                rid = reply["run"]
            trace = db.execute("SELECT payload FROM card_author_traces WHERE run=?", (rid,)).fetchone()
        return json.loads(trace[0]) if trace else []

    @staticmethod
    def pending_drafts(db, wid):
        row = db.execute(
            """SELECT run,json_extract(payload,'$.working','$.persona_changes','$.calls') AS drafts
                FROM card_author_progress WHERE workspace=?""",
            (wid,),
        ).fetchone()
        if not row:
            return None
        working, personas, calls = json.loads(row["drafts"])
        return {
            "run": row["run"],
            "cards": working["cards"],
            "state": working["state"],
            "calls": calls if calls is not None else 0,
            "pending_personas": [
                {
                    "ref": ref,
                    "name": change["data"]["name"],
                    "action": "create" if change["base_version"] == 0 else "update",
                }
                for ref, change in (personas or {}).items()
            ],
        }

    @staticmethod
    def source_status(db, cards):
        from tavern.character.editor_images import portrait_digest

        # Committed and pending drafts can refer to the same shelf item. Read
        # metadata once, without selecting either document or portrait blobs.
        card_ids = {item["card"] for item in cards if item.get("card")}
        book_ids = {item["worldbook"] for item in cards if item.get("worldbook")}
        originals = (
            {
                row["id"]: dict(row)
                for row in db.execute(
                    "SELECT id,revision,container,original FROM cards WHERE id IN (SELECT value FROM json_each(?))",
                    (dump(list(card_ids)),),
                )
            }
            if card_ids
            else {}
        )
        books = (
            {
                row["id"]: row
                for row in db.execute(
                    "SELECT id,revision FROM worldbooks WHERE id IN (SELECT value FROM json_each(?))",
                    (dump(list(book_ids)),),
                )
            }
            if book_ids
            else {}
        )
        for item in cards:
            book = is_worldbook(item)
            source = books.get(item["worldbook"]) if book else originals.get(item["card"])
            item.update(
                source_exists=bool(source),
                source_changed=bool(source and source["revision"] != item["base_revision"]),
                portrait_changed=not book
                and portrait_digest(item["source"]) != portrait_digest(source or {}),
            )

    def conversation(self, wid):
        with self.store.connection() as db:
            db.execute("BEGIN")
            result = self.load(db, wid)
            result["messages"] = self.messages(wid, db, files=result.get("files", []))
            pending = result["pending"] = self.pending_drafts(db, wid)
            if self.reader:
                result["runs"] = reader_runs(db, wid, pending)
            else:
                result["runs"] = [
                    {**dict(r), "request": json.loads(r["request"])}
                    for r in db.execute(
                        "SELECT * FROM card_edit_runs WHERE workspace=? ORDER BY created,rowid", (wid,)
                    )
                ]
            self.source_status(db, result["cards"] + (pending["cards"] if pending else []))
            undoable = {
                row[0]
                for row in db.execute("SELECT DISTINCT ref FROM card_edit_versions WHERE workspace=?", (wid,))
            }
        for item in result["cards"]:
            item.update(validation=validation_report(item["document"]), can_undo=item["ref"] in undoable)
        if self.reader:
            reader_cards(result["cards"])
            if pending:
                reader_cards(pending["cards"])
        return result

    def title(self, wid, title, revision):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, wid, revision, metadata_only=True)
            db.execute(
                "UPDATE card_author_conversations SET title=?,revision=revision+1,updated=? WHERE id=?",
                (title, time.time(), wid),
            )
        return self.conversation(wid)

    @staticmethod
    def item(workspace, ref):
        item = next((c for c in workspace["cards"] if c["ref"] == ref), None)
        if item is None:
            raise NotFound("卡片引用不存在")
        return item

    def version(self, db, wid, item, reason):
        db.execute(
            "INSERT INTO card_edit_versions(workspace,document,reason,ref,snapshot) VALUES (?,?,?,?,?)",
            (wid, dump(item["document"]), reason, item["ref"], dump(item)),
        )

    def attach(self, wid, cid, revision, document=None, expected_card_revision=None):
        source = self.store.card(cid)
        source["dependencies"] = self.store.card_manifest(source)
        if expected_card_revision is not None and expected_card_revision != source["revision"]:
            raise Conflict("角色卡已改变，请刷新后引用")
        document = copy.deepcopy(source["document"] if document is None else document)
        validate_document(document)
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            if not any(c["card"] == cid for c in workspace["cards"]):
                current = db.execute("SELECT revision FROM cards WHERE id=?", (cid,)).fetchone()
                if not current or current[0] != source["revision"]:
                    raise Conflict("角色卡已改变或删除，请重新引用")
                workspace["cards"].append(
                    {
                        "ref": f"C{workspace['next_ref']}",
                        "card": cid,
                        "source": source,
                        "kind": "reference" if same_json(document, source["document"]) else "draft",
                        "base_revision": source["revision"],
                        "base_document": source["document"],
                        "document": document,
                        "brief": "",
                    }
                )
                db.execute("UPDATE card_author_conversations SET next_ref=next_ref+1 WHERE id=?", (wid,))
                self.write(db, workspace)
        return self.conversation(wid)

    def attach_worldbook(self, wid, book_id, revision, expected_book_revision=None):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            if not any(c.get("worldbook") == book_id for c in workspace["cards"]):
                row = worldbooks.read(db, book_id)
                if expected_book_revision is not None and expected_book_revision != row["revision"]:
                    raise Conflict("世界书已改变，请刷新后引用")
                document = library_document(row)
                workspace["cards"].append(
                    {
                        "ref": f"C{workspace['next_ref']}",
                        "card": None,
                        "worldbook": book_id,
                        "source": {},
                        "kind": "reference",
                        "base_revision": row["revision"],
                        "base_document": document,
                        "document": copy.deepcopy(document),
                        "brief": "",
                    }
                )
                db.execute("UPDATE card_author_conversations SET next_ref=next_ref+1 WHERE id=?", (wid,))
                self.write(db, workspace)
        return self.conversation(wid)

    def attach_persona(self, wid, pid, revision, expected_version):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            attachments = workspace["state"].setdefault("persona_attachments", {})
            if not any(item["id"] == pid for item in attachments.values()):
                row = db.execute("SELECT * FROM personas WHERE id=?", (pid,)).fetchone()
                if row is None:
                    raise NotFound("用户角色不存在")
                if row["version"] != expected_version:
                    raise Conflict("用户角色已改变，请刷新后引用")
                refs = workspace["state"].setdefault("persona_refs", {})
                ref = next((ref for ref, value in refs.items() if value == pid), None)
                if ref is None:
                    ref = f"P{workspace['next_ref']}"
                    db.execute("UPDATE card_author_conversations SET next_ref=next_ref+1 WHERE id=?", (wid,))
                    refs[ref] = pid
                attachments[ref] = {key: row[key] for key in ("id", "name", "description", "version")}
                self.write(db, workspace)
        return self.conversation(wid)

    def detach_persona(self, wid, ref, revision):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            attachments = workspace["state"].get("persona_attachments", {})
            if ref not in attachments:
                raise NotFound("用户角色引用不存在")
            del attachments[ref]
            self.write(db, workspace)
        return self.conversation(wid)

    def update_card(self, wid, ref, document, revision, reason="手工修改"):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            item = self.item(workspace, ref)
            (validate_worldbook_document if is_worldbook(item) else validate_document)(document)
            if not same_json(document, item["document"]):
                self.version(db, wid, item, reason)
                item.update(document=document, kind="draft")
                self.write(db, workspace)
        return self.conversation(wid)

    def undo_card(self, wid, ref, revision):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            item = self.item(workspace, ref)
            old = db.execute(
                "SELECT * FROM card_edit_versions WHERE workspace=? AND ref=? ORDER BY id DESC LIMIT 1",
                (wid, ref),
            ).fetchone()
            if old:
                if old["snapshot"]:
                    workspace["cards"][workspace["cards"].index(item)] = json.loads(old["snapshot"])
                else:
                    item["document"] = json.loads(old["document"])
                db.execute("DELETE FROM card_edit_versions WHERE id=?", (old["id"],))
                self.write(db, workspace)
        return self.conversation(wid)

    def reload_card(self, wid, ref, revision):
        with self.store.connection() as db:
            item = self.item(self.load(db, wid), ref)
        if is_worldbook(item):
            return self.reload_worldbook(wid, ref, revision)
        source = self.store.card(item["card"])
        source["dependencies"] = self.store.card_manifest(source)
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            item = self.item(workspace, ref)
            current = db.execute("SELECT revision FROM cards WHERE id=?", (item["card"],)).fetchone()
            if not current or current[0] != source["revision"]:
                raise Conflict("原卡再次改变，请重试")
            self.version(db, wid, item, "重新载入前的草稿")
            item.update(
                source=source,
                base_revision=source["revision"],
                base_document=source["document"],
                document=source["document"],
            )
            self.write(db, workspace)
        return self.conversation(wid)

    def reload_worldbook(self, wid, ref, revision):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            item = self.item(workspace, ref)
            row = worldbooks.read(db, item["worldbook"])
            document = library_document(row)
            self.version(db, wid, item, "重新载入前的草稿")
            item.update(base_revision=row["revision"], base_document=document, document=document)
            self.write(db, workspace)
        return self.conversation(wid)

    def set_portrait(self, wid, ref, file_ref, revision):
        from tavern.character.editor_images import apply_portrait, portrait_png

        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            item = self.item(workspace, ref)
            reject_worldbook(item, "头像")
            file = (
                next((f for f in workspace.get("files", []) if f["ref"] == file_ref), None)
                if file_ref
                else None
            )
            if file_ref and file is None:
                raise NotFound("文件引用不存在")
            digest = portrait_png(self.store, wid, file, db=db) if file else None
            if (
                digest != item.get("source", {}).get("original")
                or not digest
                and item.get("source", {}).get("container") == "png"
            ):
                self.version(db, wid, item, "设置头像" if digest else "移除头像")
                apply_portrait(item, digest)
                self.write(db, workspace)
        return self.conversation(wid)

    def portrait(self, wid, digest):
        """Serve only images that a current, pending or undoable draft actually uses."""
        with self.store.connection() as db:
            workspace = self.load(db, wid)
            sources = [c.get("source", {}) for c in workspace["cards"]]
            pending = db.execute(
                "SELECT payload FROM card_author_progress WHERE workspace=?", (wid,)
            ).fetchone()
            if pending:
                sources.extend(c.get("source", {}) for c in json.loads(pending[0])["working"]["cards"])
        if not any(s.get("container") == "png" and s.get("original") == digest for s in sources):
            raise NotFound("头像不存在")
        return self.store.root / "blobs" / digest

    def remove_card(self, wid, ref, revision):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision)
            item = self.item(workspace, ref)
            candidates = draft_assets(db, wid, [item], ref)
            workspace["cards"].remove(item)
            db.execute("DELETE FROM card_edit_versions WHERE workspace=? AND ref=?", (wid, ref))
            self.write(db, workspace)
        prune_assets(self.store, *candidates)
        return self.conversation(wid)

    def save_card(self, wid, ref, revision, mode, operation):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT result FROM card_edit_saves WHERE workspace=? AND operation=?", (wid, operation)
            ).fetchone()
            if prior:
                result = json.loads(prior[0])
                if result.pop("_ref", "C1") != ref:
                    raise Conflict("保存操作编号已用于另一张卡")
                return result
            workspace = self.check(db, wid, revision)
            item = self.item(workspace, ref)
            if is_worldbook(item):
                return self.save_worldbook(db, wid, ref, workspace, item, mode, operation)
            document, source = copy.deepcopy(item["document"]), item["source"]
            dependencies = {"resources": {}, "scripts": {}, **source.get("dependencies", {})}
            validate_document(document)
            # A portrait set in the draft replaces the PNG container image; removing it
            # leaves a JSON card whose original is the document itself.
            original = source.get("original") or self.store.blob(dump(document).encode(), db=db)
            if mode == "overwrite":
                current = db.execute("SELECT revision FROM cards WHERE id=?", (item["card"],)).fetchone()
                if not current or current[0] != item["base_revision"]:
                    raise Conflict("原卡已改变或删除；草稿已保留，请另存或重新载入")
                cid = item["card"]
                db.execute(
                    "UPDATE cards SET document=?,name=?,report=?,original=?,container=?,revision=revision+1 WHERE id=?",
                    (
                        dump(document),
                        card_view(document)["name"],
                        dump(diagnose(document)),
                        original,
                        source["container"],
                        cid,
                    ),
                )
            elif mode in {"copy", "create"}:
                if mode == "create" and item["card"]:
                    raise ValueError("草稿已有保存目标，请使用覆盖或另存")
                cid = uid()
                if mode == "copy":
                    data = document.get("data", document) if document.get("spec") else document
                    names = {r[0] for r in db.execute("SELECT name FROM cards")}
                    data["name"] = copy_name(names, data["name"])
                # Permission is a current user setting, not an editable draft field.
                # A long-lived editor source may predate either approval or revocation.
                live_source = db.execute(
                    "SELECT permission FROM cards WHERE id=?", (source.get("id"),)
                ).fetchone()
                permission = live_source["permission"] if live_source else source.get("permission", 0)
                db.execute(
                    "INSERT INTO cards(id,name,original,container,resources,permission,document,report) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        card_view(document)["name"],
                        original,
                        source.get("container", "json"),
                        dump(source.get("resources", {})),
                        permission,
                        dump(document),
                        dump(diagnose(document)),
                    ),
                )
                path = self.store.card_manifest_path({"id": cid})
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(dump(dependencies), encoding="utf-8")
            else:
                raise ValueError("保存方式无效")
            result = dict(db.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            for key in ("document", "resources", "report"):
                result[key] = json.loads(result[key])
            item.update(
                card=cid,
                source={**result, "dependencies": dependencies},
                base_revision=result["revision"],
                base_document=document,
                document=document,
                kind="draft",
            )
            db.execute("DELETE FROM card_edit_versions WHERE workspace=? AND ref=?", (wid, ref))
            db.execute(
                "INSERT INTO card_edit_saves VALUES (?,?,?)", (wid, operation, dump({**result, "_ref": ref}))
            )
            self.write(db, workspace)
        return result

    def save_worldbook(self, db, wid, ref, workspace, item, mode, operation):
        """Write a worldbook draft to the library inside the caller's save transaction."""
        document = copy.deepcopy(item["document"])
        validate_worldbook_document(document)
        if mode == "overwrite":
            row = worldbooks.update(
                db, item["worldbook"], document["name"], document["character_book"], item["base_revision"]
            )
        elif mode == "copy":
            names = {r[0] for r in db.execute("SELECT name FROM worldbooks")}
            name = copy_name(names, document["name"], NAME_LIMIT)
            row = worldbooks.insert(db, name, document["character_book"])
        else:
            raise ValueError("世界书草稿只能覆盖原世界书或另存副本")
        document = library_document(row)
        item.update(
            worldbook=row["id"],
            base_revision=row["revision"],
            base_document=document,
            document=copy.deepcopy(document),
            kind="draft",
        )
        result = {"id": row["id"], "name": row["name"], "revision": row["revision"]}
        db.execute("DELETE FROM card_edit_versions WHERE workspace=? AND ref=?", (wid, ref))
        db.execute(
            "INSERT INTO card_edit_saves VALUES (?,?,?)", (wid, operation, dump({**result, "_ref": ref}))
        )
        self.write(db, workspace)
        return result

    def delete(self, wid, revision):
        with self.store.bulk_write() as db:
            workspace = self.check(db, wid, revision)
            candidates = draft_assets(db, wid, workspace["cards"])
            db.execute(
                "DELETE FROM card_edit_events WHERE run IN (SELECT id FROM card_edit_runs WHERE workspace=?)",
                (wid,),
            )
            db.execute(
                "DELETE FROM card_author_traces WHERE run IN (SELECT id FROM card_edit_runs WHERE workspace=?)",
                (wid,),
            )
            for table in (
                "card_edit_runs",
                "card_edit_versions",
                "card_edit_saves",
                "card_edit_contexts",
                "card_author_messages",
                "card_author_progress",
            ):
                db.execute(f"DELETE FROM {table} WHERE workspace=?", (wid,))
            db.execute("DELETE FROM card_author_conversations WHERE id=?", (wid,))
            db.execute("DELETE FROM sent_cache_breakpoints WHERE owner=?", (wid,))
            db.execute("DELETE FROM context_token_samples WHERE owner=?", ("editor:" + wid,))
        prune_assets(self.store, *candidates)
        from tavern.character.editor_attachments import remove_files

        remove_files(self.store, wid, workspace.get("files", []), conversation_deleted=True)

    def discard(self, wid, revision):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, wid, revision, idle=False, metadata_only=True)
            if db.execute(
                "SELECT 1 FROM card_edit_runs WHERE workspace=? AND status IN ('queued','running')", (wid,)
            ).fetchone():
                raise Conflict("请先停止任务")
            db.execute("DELETE FROM card_author_progress WHERE workspace=?", (wid,))
            db.execute(
                "UPDATE card_author_conversations SET revision=revision+1,updated=? WHERE id=?",
                (time.time(), wid),
            )
        return self.conversation(wid)

    def reserve_refs(self, wid: str, count: int, prefix: str) -> list[str]:
        if not count:
            return []
        with self.store.connection() as db:
            end = db.execute(
                "UPDATE card_author_conversations SET next_ref=next_ref+? WHERE id=? RETURNING next_ref",
                (count, wid),
            ).fetchone()[0]
        return [f"{prefix}{number}" for number in range(end - count, end)]

    def reserve_ref(self, wid, prefix="C"):
        return self.reserve_refs(wid, 1, prefix)[0]

    def persona_headers(self) -> dict[str, dict]:
        with self.store.connection() as db:
            return {
                row["id"]: dict(row)
                for row in db.execute("SELECT id,name,version FROM personas ORDER BY name")
            }

    def progress(self, wid):
        with self.store.connection() as db:
            row = db.execute("SELECT payload FROM card_author_progress WHERE workspace=?", (wid,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_progress(self, wid, rid, payload, *, events=()):
        # A visible tool completion and its resumable result are one fact.
        with self.store.publishing(rid) if events else self.store.connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO card_author_progress VALUES (?,?,?)", (wid, rid, dump(payload))
            )
            for kind, event in events:
                self.event(rid, kind, event, db=db)

    def get(self, wid):
        value = self.conversation(wid)
        if len(value["cards"]) > 1:
            raise Conflict("多卡对话请明确指定卡片")
        return {**value, **value["cards"][0], "id": wid} if value["cards"] else value

    def create(self, cid, document=None, expected_revision=None):
        # Validate first, so a stale legacy request does not create an empty chat.
        source = self.store.card(cid)
        if expected_revision is not None and expected_revision != source["revision"]:
            raise Conflict("角色卡已改变，请刷新后创建编辑草稿")
        document = copy.deepcopy(document if document is not None else source["document"])
        validate_document(document)
        source["dependencies"] = self.store.card_manifest(source)
        wid, now = uid(), time.time()
        item = {
            "ref": "C1",
            "card": cid,
            "source": source,
            "kind": "draft",
            "base_revision": source["revision"],
            "base_document": source["document"],
            "document": document,
            "brief": "",
        }
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT revision FROM cards WHERE id=?", (cid,)).fetchone()
            if not current or current[0] != source["revision"]:
                raise Conflict("角色卡已改变或删除，请刷新后创建编辑草稿")
            db.execute(
                "INSERT INTO card_author_conversations(id,revision,title,payload,created,updated,next_ref) VALUES (?,0,'',?,?,?,2)",
                (wid, dump({"cards": [item], "state": {}}), now, now),
            )
            self.initialize_channel(db, wid)
            self.store.create_message_adapter(db, "editor", wid)
        return self.get(wid)

    def list(self, cid):
        return self.conversations(cid)

    def update(self, wid, document, revision, reason="手工修改"):
        self.update_card(wid, self.get(wid)["ref"], document, revision, reason)
        return self.get(wid)

    def undo(self, wid, revision):
        self.undo_card(wid, self.get(wid)["ref"], revision)
        return self.get(wid)

    def reload(self, wid, revision):
        self.reload_card(wid, self.get(wid)["ref"], revision)
        return self.get(wid)

    def save(self, wid, revision, mode, operation):
        return self.save_card(wid, self.get(wid)["ref"], revision, mode, operation)

    def new_context(self, wid, revision):
        new_id, now = uid(), time.time()
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            workspace = self.check(db, wid, revision, idle=False)
            if len(workspace["cards"]) != 1:
                raise Conflict("旧接口只支持单卡草稿；请从制卡入口创建对话并明确引用")
            db.execute(
                "INSERT INTO card_author_conversations(id,revision,title,payload,created,updated,next_ref) VALUES (?,0,'',?,?,?,?)",
                (new_id, dump({"cards": workspace["cards"], "state": {}}), now, now, workspace["next_ref"]),
            )
            db.execute(
                "UPDATE card_author_conversations SET channel_origin=?,model_selection=?,cache_follow=? WHERE id=?",
                (
                    workspace["channel_origin"],
                    dump(workspace["model_selection"]),
                    dump(DEFAULT_FOLLOW),
                    new_id,
                ),
            )
            self.store.copy_message_adapter(db, "editor", wid, new_id)
        return self.get(new_id)
