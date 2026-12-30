"""SQLite is the authority; all branch-changing writes use revision checks."""

import asyncio
import copy
import hashlib
import json
import re
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Collection, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from tavern.character.cards import card_view, parse_card, upgrade_card_purposes
from tavern.character.resources import card_sessions
from tavern.core.async_io import check_commit
from tavern.core.errors import NotFound
from tavern.core.model_selection import story_connection_missing
from tavern.core.models import TurnRequest
from tavern.core.settings import SettingsDocument, from_runtime
from tavern.media.routing import StoryMediaSettings, story_key
from tavern.storage.branch_history import (
    BRANCH_MESSAGES,
    HistoryView,
    branch_history,
    branch_path,
    message_graph,
    reader_prefix,
    version_group,
)
from tavern.storage.message_adapters import MessageAdapters
from tavern.storage.schema import SCHEMA_VERSION as SCHEMA_VERSION
from tavern.storage.schema import SETTINGS_VERSIONS as SETTINGS_VERSIONS
from tavern.storage.schema import StagedCleanup, initialize_database
from tavern.storage.session_deletion import (
    delete_session_rows,
    exclusive_sources,
    release_sources,
    run_owner,
    runs_directory,
)
from tavern.storage.snapshot_documents import SnapshotDocuments
from tavern.storage.story_cache import StoryCache
from tavern.storage.turn_retry import RETRY_HEAD
from tavern.story.recovery import load_progress, resume_progress


def uid():
    return uuid.uuid4().hex


def dump(value):
    return json.dumps(value, ensure_ascii=False)


def sql_bytes(column: str) -> str:
    """Byte length of a trusted SQL column without loading its overflow pages."""
    if sqlite3.sqlite_version_info >= (3, 43, 0):
        return f"octet_length({column})"
    # Older system SQLite builds need a BLOB cast to count bytes, not characters.
    return f"length(CAST({column} AS BLOB))"


def new_snapshot() -> dict:
    from tavern.story.state import new_state

    return {"state": {}, "lore": {}, "scopes": {}, "content": None, "story": new_state()}


def insert_row(db, table, row):
    """Only use internal table names and columns known to the target schema."""
    marks = ",".join("?" * len(row))
    db.execute(f"INSERT INTO {table}({','.join(row)}) VALUES ({marks})", tuple(row.values()))


def write_blob(path: Path, data: bytes):
    """Content-addressed files are trusted by name, so publish them only when complete."""
    temporary = path.with_name(f"{path.name}.{uid()}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Conflict(ValueError):
    pass


class Store(MessageAdapters):
    def __init__(self, root: Path, *, _clear_staged_stories: StagedCleanup | None = None):
        self.root = root
        self.path = root / "tavern.sqlite3"
        self.story_cache = StoryCache(self)
        self.compacted_editor_seq = 0
        self._watchers: dict[str, dict[asyncio.Event, asyncio.AbstractEventLoop]] = {}
        self._watch_lock = threading.Lock()
        initialize_database(self, clear_staged_stories=_clear_staged_stories)

    @contextmanager
    def watch_events(self, key: str) -> Iterator[asyncio.Event]:
        changed = asyncio.Event()
        with self._watch_lock:
            self._watchers.setdefault(key, {})[changed] = asyncio.get_running_loop()
        try:
            yield changed
        finally:
            with self._watch_lock:
                observers = self._watchers[key]
                del observers[changed]
                if not observers:
                    del self._watchers[key]

    @contextmanager
    def publishing(self, key: str) -> Iterator[sqlite3.Connection]:
        # Notify after commit, including when a terminal event shares the state transaction.
        with self.connection() as db:
            yield db
        with self._watch_lock:
            for changed, loop in self._watchers.get(key, {}).items():
                loop.call_soon_threadsafe(changed.set)

    def begin_run(self, table: Literal["turns", "advisor_runs", "card_edit_runs"], run_id: str) -> bool:
        """A stop between admission in the request worker and task registration wins."""
        with self.connection() as db:
            return bool(
                db.execute(
                    f"UPDATE {table} SET status='running' WHERE id=? AND status='queued'", (run_id,)
                ).rowcount
            )

    def notify_media(self, sid):
        if listener := getattr(self, "media_listener", None):
            listener(sid)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        try:
            yield db
            if db.in_transaction:
                check_commit()
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def keep_wal_open(self) -> Iterator[None]:
        """Keep SQLite from checkpointing and reopening the WAL after every short operation."""
        # Opening the handle alone does not attach to the WAL. Finish one read,
        # then keep no cursor or transaction that could pin an old snapshot.
        # Requests still use independent connections and normal durable commits.
        with self.connection() as db:
            db.execute("SELECT 1 FROM meta LIMIT 1").fetchone()
            yield

    def checkpoint_wal(self) -> None:
        """Copy committed pages back without waiting for active readers or writers."""
        with self.connection() as db:
            db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

    @contextmanager
    def bulk_write(self) -> Iterator[sqlite3.Connection]:
        """Commit durably to WAL. The API checkpoints after sending its response."""
        # A large copy or secure deletion can dirty most pages in a story.
        # Avoid copying them a second time on the request path. Only this
        # connection opts out. Other writers and last-close still checkpoint.
        with self.connection() as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def device_id(self):
        """An application-local opaque identity, never a hardware/user identifier."""
        with self.connection() as db:
            existing = db.execute("SELECT value FROM meta WHERE key='provider_device_id'").fetchone()
            if existing:
                return existing[0]
            # Concurrent first requests still agree on one persisted identity.
            db.execute(
                "INSERT OR IGNORE INTO meta(key,value) VALUES ('provider_device_id',?)",
                (secrets.token_hex(32),),
            )
            return db.execute("SELECT value FROM meta WHERE key='provider_device_id'").fetchone()[0]

    def cache_breakpoint_history(self, owner, scope="narrative", *, inherit=None):
        """Durable send facts, independent of story commits and log retention."""
        from tavern.scripting.sent_breakpoints import SentBreakpoints

        def load(identity):
            with self.connection() as db:
                return {
                    row["prefix"]: json.loads(row["value"])
                    for row in db.execute(
                        "SELECT prefix,value FROM sent_cache_breakpoints WHERE owner=? AND scope IN (?,?) AND identity=?",
                        (owner, scope, inherit, identity),
                    )
                }

        def save(identity, entries):
            with self.connection() as db:
                db.executemany(
                    "INSERT OR REPLACE INTO sent_cache_breakpoints VALUES (?,?,?,?,?)",
                    [(owner, scope, identity, prefix, dump(value)) for prefix, value in entries.items()],
                )

        return SentBreakpoints(load, save)

    def recover(self):
        from tavern.core.context_usage import recover_samples

        with self.connection() as db:
            recover_samples(db)
            self.story_cache.recover(db)
            db.execute(
                "UPDATE novel_jobs SET status='paused',error='应用已重启，调查暂停；已用额度保留' "
                "WHERE status='running'"
            )
            db.execute(
                "UPDATE advisor_runs SET status='error',error='应用已重启，可继续或丢弃咨询' WHERE status IN ('queued','running')"
            )
        from tavern.character.card_author_store import recover_editor_runs

        recover_editor_runs(self)
        with self.connection() as db:
            rows = db.execute(
                "UPDATE turns SET status='interrupted',error='服务重启，未提交的回合已中断' "
                "WHERE status IN ('queued','running') RETURNING id"
            ).fetchall()
            payload = dump({"message": "服务重启；草稿保留，未重放脚本"})
            db.executemany(
                "INSERT INTO events(turn,kind,payload,created) VALUES (?,'interrupted',?,?)",
                ((row[0], payload, time.time()) for row in rows),
            )

    def blob(self, data, *, db=None):
        if db is None:
            # Import rollback can remove newly published blobs. Standalone
            # resource writers must wait for that transaction before reusing one.
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                return self.blob(data, db=db)
        digest = hashlib.sha256(data).hexdigest()
        path = self.root / "blobs" / digest
        if not path.exists():
            write_blob(path, data)
        return digest

    def import_card(self, data):
        document, container, resources, report = parse_card(data)
        from tavern.character.card_workflow import validate_document

        upgrade_card_purposes(document)
        validate_document(document)
        card = uid()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            original = self.blob(data, db=db)
            mapped = {k: self.blob(v, db=db) for k, v in resources.items()}
            db.execute(
                "INSERT INTO cards(id,name,original,container,resources,permission,document,report) VALUES (?,?,?,?,?,0,?,?)",
                (
                    card,
                    card_view(document)["name"],
                    original,
                    container,
                    dump(mapped),
                    dump(document),
                    dump(report),
                ),
            )
        return self.card(card)

    def create_card(self):
        """Blank V2 card stored like an imported JSON file, so export and editing need no special case."""
        from tavern.character.editor_config import blank_card

        with self.connection() as db:
            names = {row[0] for row in db.execute("SELECT name FROM cards")}
        name, index = "新角色", 2
        while name in names:
            name, index = f"新角色 {index}", index + 1
        return self.import_card(dump(blank_card(name)).encode())

    @staticmethod
    def _card_row(row):
        return {
            **dict(row),
            "document": json.loads(row["document"]),
            "report": json.loads(row["report"]),
            "resources": json.loads(row["resources"]),
        }

    def card(self, card):
        with self.connection() as db:
            row = db.execute("SELECT * FROM cards WHERE id=?", (card,)).fetchone()
        if row is None:
            raise NotFound("角色不存在")
        return self._card_row(row)

    def cards(self):
        with self.connection() as db:
            rows = db.execute("SELECT * FROM cards ORDER BY rowid DESC").fetchall()
        return [self._card_row(row) for row in rows]

    def set_card_permission(self, cid: str, enabled: bool, expected: int | None) -> dict:
        with self.connection() as db:
            row = db.execute(
                "UPDATE cards SET permission=?,revision=revision+1 "
                "WHERE id=? AND (? IS NULL OR revision=?) RETURNING *",
                (enabled, cid, expected, expected),
            ).fetchone()
            if row is None:
                if not db.execute("SELECT 1 FROM cards WHERE id=?", (cid,)).fetchone():
                    raise NotFound("角色卡不存在或已删除")
                raise Conflict("角色卡已改变，请重新载入后再修改脚本权限")
        return self._card_row(row)

    def copy_card(self, cid):
        from tavern.character.card_workflow import validate_document
        from tavern.character.cards import diagnose

        source = self.card(cid)
        document = source["document"]
        validate_document(document)
        data = card_view(document)
        base, new_id = data["name"] + "（副本）", uid()
        manifest = self.card_manifest(source)
        # Materialize the independent manifest before the DB row becomes visible.
        path = self.card_manifest_path({"id": new_id})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dump(manifest), encoding="utf-8")
        try:
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute(
                    "SELECT 1 FROM cards WHERE id=? AND revision=?", (cid, source["revision"])
                ).fetchone():
                    raise Conflict("角色卡已改变或已删除，请刷新后再复制")
                names = {r[0] for r in db.execute("SELECT name FROM cards")}
                name, index = base, 2
                while name in names:
                    name, index = f"{base} {index}", index + 1
                data["name"] = name
                db.execute(
                    "INSERT INTO cards(id,name,original,container,resources,permission,document,report) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (
                        new_id,
                        name,
                        source["original"],
                        source["container"],
                        dump(source["resources"]),
                        source["permission"],
                        dump(document),
                        dump(diagnose(document)),
                    ),
                )
                from tavern.storage.worldbooks import copy_defaults

                copy_defaults(db, source["id"], new_id)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return self.card(new_id)

    def delete_card(self, cid):
        """Physically delete a card; existing stories own their required data."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,original,resources FROM cards WHERE id=?", (cid,)).fetchone()
            if row is None:
                raise NotFound("角色卡不存在或已删除")
            if db.execute(
                "SELECT 1 FROM turns t JOIN sessions s ON t.session=s.id WHERE s.card=? "
                "AND t.status IN ('queued','running','awaiting_review')",
                (cid,),
            ).fetchone():
                raise Conflict("请先完成或取消使用此角色卡的当前回合")
            card = {**dict(row), "resources": json.loads(row["resources"])}
            manifest = self.card_manifest(card, siblings=card_sessions(db, [cid]).get(cid, ()))
            db.execute("DELETE FROM cards WHERE id=?", (cid,))
        self.prune_card_assets(card, manifest)

    def session_card(self, sid):
        with self.connection() as db:
            row = db.execute("SELECT card,card_data FROM sessions WHERE id=?", (sid,)).fetchone()
            if row is None:
                raise NotFound("会话不存在")
        return json.loads(row["card_data"])

    @staticmethod
    def visible_reply_ids(
        db: sqlite3.Connection, sid: str, head: str | None, message_ids: Collection[str]
    ) -> set[str]:
        """Resolve requested replies against a single read transaction's branch head."""
        placeholders = ",".join("?" for _ in message_ids)
        return {
            row[0]
            for row in db.execute(
                BRANCH_MESSAGES + f"SELECT id FROM branch WHERE role='assistant' AND id IN ({placeholders})",
                (sid, head, sid, *message_ids),
            )
        }

    def branch_message_card(self, sid: str, mid: str) -> dict:
        """Read permission, branch membership and the frozen card in one snapshot."""
        with self.connection() as db:
            db.execute("BEGIN")
            session = db.execute("SELECT head,card_data FROM sessions WHERE id=?", (sid,)).fetchone()
            if session is None:
                raise NotFound("会话不存在")
            row = db.execute(
                BRANCH_MESSAGES + "SELECT json_extract(m.snapshot,'$.content.document') FROM branch b "
                "JOIN messages m ON m.id=b.id WHERE b.id=?",
                (sid, session["head"], sid, mid),
            ).fetchone()
            if row is None:
                raise NotFound("图片所属消息不在当前分支")
            card = json.loads(session["card_data"])
            if row[0] is not None:
                card["document"] = SnapshotDocuments(db, sid).display(row[0], scripts=True)
            return card

    @staticmethod
    def _manifest_name(card: dict) -> str:
        return f"session-{card['session_id']}" if card.get("session_id") else card["id"]

    def card_manifest_path(self, card):
        filename = self._manifest_name(card)
        directory = (self.root / "dependencies").resolve()
        path = directory / f"{filename}.json"
        if path.resolve().parent != directory:
            raise ValueError("角色依赖缓存路径无效")
        return path

    def _existing_manifest(self, card: dict) -> Path | None:
        # A shelf can contain thousands of cards with no downloaded files.
        # Skip full path resolution only on a confirmed missing generated
        # name. Existing entries, symlinks and legacy IDs retain all checks.
        name = self._manifest_name(card)
        if re.fullmatch(r"(?:session-)?[a-f0-9]{32}", name):
            try:
                (self.root / "dependencies" / f"{name}.json").lstat()
            except FileNotFoundError:
                return None
        path = self.card_manifest_path(card)
        return path if path.exists() else None

    def card_manifest(self, card, *, siblings: Collection[str] | None = None):
        path = self._existing_manifest(card)
        manifest = (
            json.loads(path.read_text(encoding="utf-8"))
            if path is not None
            else copy.deepcopy(card.get("dependencies", {"resources": {}, "scripts": {}}))
        )
        if card.get("session_id"):
            return manifest
        manifest["resources"] = {
            url: resource
            for url, resource in manifest["resources"].items()
            if (self.root / "blobs" / resource["hash"]).is_file()
        }
        manifest["scripts"] = {
            source: blob
            for source, blob in manifest["scripts"].items()
            if (self.root / "blobs" / blob).is_file()
        }
        # A session may have resolved resources after the library card was imported.
        # Reuse its pinned blobs when creating another conversation from that card.
        if siblings is None:
            with self.connection() as db:
                siblings = card_sessions(db, [card["id"]]).get(card["id"], ())
        for sid in siblings:
            sibling_path = self._existing_manifest({"session_id": sid})
            if sibling_path is None:
                continue
            try:
                sibling = json.loads(sibling_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                # Sibling manifests are only a reuse hint: a file being replaced by another
                # conversation or left damaged must not block this card's own manifest.
                continue
            for url, resource in sibling.get("resources", {}).items():
                if (self.root / "blobs" / resource.get("hash", "")).is_file():
                    manifest["resources"].setdefault(url, resource)
            for source_hash, blob_hash in sibling.get("scripts", {}).items():
                if (self.root / "blobs" / blob_hash).is_file():
                    manifest["scripts"].setdefault(source_hash, blob_hash)
        return manifest

    def cache_card_dependencies(self, card_id, manifest):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM cards WHERE id=?", (card_id,)).fetchone():
                return
            path = self.card_manifest_path({"id": card_id})
            current = (
                json.loads(path.read_text(encoding="utf-8"))
                if path.exists()
                else {"resources": {}, "scripts": {}}
            )
            for url, resource in manifest["resources"].items():
                if (self.root / "blobs" / resource["hash"]).is_file():
                    pinned = current["resources"].get(url)
                    if not pinned or not (self.root / "blobs" / pinned["hash"]).is_file():
                        current["resources"][url] = resource
            for source, blob in manifest["scripts"].items():
                if (self.root / "blobs" / blob).is_file():
                    pinned = current["scripts"].get(source)
                    if not pinned or not (self.root / "blobs" / pinned).is_file():
                        current["scripts"][source] = blob
            temporary = path.with_name(path.name + "." + uid() + ".tmp")
            temporary.write_text(dump(current), encoding="utf-8")
            temporary.replace(path)

    def prune_card_assets(self, card, manifest, extra_blobs=()):
        from tavern.character.resources import prune_card_assets

        prune_card_assets(self, card, manifest, extra_blobs)

    def edit_card(self, card, document, expected_revision=None):
        from tavern.character.card_workflow import validate_document
        from tavern.character.cards import diagnose

        validate_document(document)
        name = card_view(document).get("name")
        if not name:
            raise ValueError("角色必须有名称")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT revision FROM cards WHERE id=?", (card,)).fetchone()
            if current is None:
                raise NotFound("角色卡不存在或已删除")
            if expected_revision is not None and current[0] != expected_revision:
                raise Conflict("角色卡已改变；草稿已保留，请重新载入或另存副本")
            row = db.execute(
                "UPDATE cards SET name=?,document=?,report=?,revision=revision+1 WHERE id=? RETURNING *",
                (name, dump(document), dump(diagnose(document)), card),
            ).fetchone()
        return self._card_row(row)

    def settings_document(self, *, db=None):
        if db is None:
            with self.connection() as connection:
                return self.settings_document(db=connection)
        return SettingsDocument.model_validate_json(
            db.execute("SELECT value FROM meta WHERE key='settings'").fetchone()[0]
        )

    def settings(self, channel=None, *, document=None):
        settings = (document or self.settings_document()).runtime(channel)
        generations = {
            provider.chatgpt_account_id: self.chatgpt.generation(provider.chatgpt_account_id)
            for provider in settings.providers
            if provider.auth_mode == "chatgpt_subscription" and provider.chatgpt_account_id
        }
        settings._data_root = self.root
        settings._chatgpt = self.chatgpt
        settings._auth_generations = generations
        if settings.auth_mode == "chatgpt_subscription":
            settings._auth_generation = generations.get(settings.chatgpt_account_id, "")
        return settings

    def model_session(self, sid: str) -> dict:
        with self.connection() as db:
            row = db.execute(
                "SELECT id,channel_origin,context_strategy,compact_auto,model_selection,kemini,unicode_story,"
                "plot_enabled,disabled_tools "
                "FROM sessions WHERE id=?",
                (sid,),
            ).fetchone()
        if row is None:
            raise NotFound("对话不存在")
        return {**dict(row), "disabled_tools": json.loads(row["disabled_tools"])}

    @staticmethod
    def _resolve_controls(result: dict, document: SettingsDocument) -> None:
        """Resolve the same effective settings for the reader, tools and small save responses."""
        result["model_selection"] = json.loads(result["model_selection"])
        result["disabled_tools"] = json.loads(result["disabled_tools"])
        result["tool_result_options"] = json.loads(result["tool_result_options"])
        for key in ("unicode_story", "compact_auto", "plot_enabled", "kemini"):
            result[key] = bool(result[key])
        # A pinned model can still be displayed when its provider is missing.
        result["story_connection_missing"] = story_connection_missing(result, document)
        media = StoryMediaSettings.model_validate_json(result["media_config"])
        result["media_source"] = media.source
        text_model = story_key(result, document)
        result["media_story_model"] = text_model.model_dump()
        result["media_config"] = media.resolve(document.story.media, text_model).model_dump()

    def session_controls(self, sid: str, *, settings_document=None) -> dict:
        from tavern.novel.storage import research_enabled

        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT id,revision,channel_origin,context_strategy,compact_auto,model_selection,kemini,"
                "unicode_story,plot_enabled,disabled_tools,tool_result_options,media_config,"
                "coalesce((SELECT media_sequence FROM media_sequences WHERE session=s.id),0) AS media_sequence "
                "FROM sessions s WHERE id=?",
                (sid,),
            ).fetchone()
            if row is None:
                raise NotFound("会话不存在")
            result = dict(row)
            document = settings_document or self.settings_document(db=db)
            novel = db.execute("SELECT * FROM novel_bindings WHERE session=?", (sid,)).fetchone()
        result["novel_enabled"] = research_enabled(self.root, novel)
        self._resolve_controls(result, document)
        return result

    def story_outline(self, sid: str) -> dict:
        """Notes, planning and window coverage only need branch positions and the head story."""
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT s.id,s.head,s.revision,s.channel_origin,s.context_strategy,s.compact_auto,"
                "s.model_selection,s.kemini,s.plot_enabled,s.cache_breakpoint_auto,s.cache_breakpoint_message,"
                "s.cache_breakpoint_follow,json_extract(m.snapshot,'$.story') AS story "
                "FROM sessions s LEFT JOIN messages m ON m.id=s.head AND m.session=s.id WHERE s.id=?",
                (sid,),
            ).fetchone()
            if row is None:
                raise NotFound("会话不存在")
            result = dict(row)
            result["messages"] = [dict(m) for m in branch_path(db, sid, result["head"])]
        raw = result.pop("story")
        result["snapshot"] = {"story": json.loads(raw)} if raw else new_snapshot()
        result["cache_breakpoint_follow"] = json.loads(result["cache_breakpoint_follow"])
        result["plot_enabled"] = bool(result["plot_enabled"])
        result["compact_auto"] = bool(result["compact_auto"])
        return result

    def session_settings(self, session, *, require_origin=True, document=None):
        if isinstance(session, str):
            session = self.model_session(session)
        sid = session["id"]
        channel = session.get("channel_origin")
        if not channel and require_origin:
            raise ValueError("请先确认此旧对话的渠道归属")
        settings = self.settings(channel or "standard", document=document)
        settings._story_plot_enabled = bool(session.get("plot_enabled"))
        settings.context_strategy = session.get("context_strategy", "new_context")
        settings.compact_auto = bool(session.get("compact_auto", True))
        if settings.context_strategy == "openai_compact" and channel != "chatgpt":
            raise ValueError("只有 OpenAI 官方渠道的对话可以使用云端 compact")
        selection = session.get("model_selection") or {}
        if isinstance(selection, str):
            selection = json.loads(selection)
        if selection:
            from tavern.core.model_selection import select_runtime

            settings = select_runtime(settings, "story", selection, channel)
        if session["kemini"]:
            settings.kemini.enabled = True
        from tavern.media.images import materialize

        settings._image_loader = lambda messages: materialize(messages, self, sid)
        return settings

    @property
    def chatgpt(self):
        if not hasattr(self, "_chatgpt_accounts"):
            from tavern.chatgpt.service import ChatGPTAccounts

            self._chatgpt_accounts = ChatGPTAccounts(
                self.root, lambda: self.settings_document().shared.network
            )
        return self._chatgpt_accounts

    def save_settings(self, settings):
        document = settings if isinstance(settings, SettingsDocument) else from_runtime(settings)
        document = SettingsDocument.model_validate(document.model_dump())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = SettingsDocument.model_validate_json(
                db.execute("SELECT value FROM meta WHERE key='settings'").fetchone()[0]
            )
            for scope, revision in current.revisions.items():
                changed = getattr(current, scope) != getattr(document, scope)
                document.revisions[scope] = revision + int(changed)
            self.write_settings(db, current, document)

    def write_settings(
        self, db, previous: SettingsDocument, document: SettingsDocument, *, restoring: bool = False
    ) -> None:
        if not restoring:
            document.story.media.speech.validate_voice_edits(previous.story.media.speech)
        db.execute("UPDATE meta SET value=? WHERE key='settings'", (document.model_dump_json(),))
        if (
            previous.story.model != document.story.model
            or previous.story.official_model != document.story.official_model
            or previous.shared.providers != document.shared.providers
        ):
            self.story_cache.settings_changed(db, document)

    def new_session(self, options):
        document = self.settings_document()
        channel = options.channel_origin or document.story.default_channel
        if options.kemini and not document.shared.kemini.enabled:
            raise ValueError("请先在全局设置 → 杂项启用 Kemini 式实验功能")
        if options.kemini and channel != "standard":
            raise ValueError("OpenAI 官方渠道不能创建 Kemini 实验对话")
        card = self.card(options.card_id)
        data = card_view(card["document"])
        greetings = [data.get("first_mes", ""), *data.get("alternate_greetings", [])]
        if not 0 <= options.greeting < len(greetings):
            raise ValueError("开场白不存在")
        sid, mid = uid(), uid()
        snapshot = new_snapshot()
        from tavern.character.card_workflow import validate_document

        validate_document(card["document"])
        raw = greetings[options.greeting]
        persona_data = self.persona(options.persona_id) if options.persona_id else {}
        dependencies = self.card_manifest(card)
        now = time.time()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT revision FROM cards WHERE id=?", (card["id"],)).fetchone()
            if current is None:
                raise NotFound("角色卡不存在或已删除")
            if current["revision"] != card["revision"]:
                raise Conflict("角色卡已改变，请刷新后再创建对话")
            if options.worldbook_ids:
                from tavern.character.worldbooks import REGISTRY, apply_mounts
                from tavern.storage.worldbooks import read as read_worldbook

                rows = {wid: read_worldbook(db, wid) for wid in options.worldbook_ids}
                # card_data stays the plain shelf copy: it is the shelf-sync baseline.
                document, snapshot[REGISTRY] = apply_mounts(
                    card["document"], [], options.worldbook_ids, [], rows
                )
                validate_document(document)
                snapshot["content"] = {"document": document, "reason": "新建对话时挂载世界书"}
            insert_row(
                db,
                "sessions",
                {
                    "id": sid,
                    "card": card["id"],
                    "head": mid,
                    "revision": 0,
                    "persona": persona_data.get("name", options.persona),
                    "persona_data": dump(persona_data),
                    "policy": options.policy,
                    "created": now,
                    "title": card["name"],
                    "disabled_tools": dump(["present_ui"]),
                    "media_config": StoryMediaSettings().model_dump_json(),
                    "card_data": dump({**card, "session_id": sid, "dependencies": dependencies}),
                    "channel_origin": channel,
                    "context_strategy": "openai_compact" if channel == "chatgpt" else "new_context",
                    "kemini": int(options.kemini),
                    "opening_locked": 0,
                },
            )
            insert_row(
                db,
                "messages",
                {
                    "id": mid,
                    "session": sid,
                    "parent": None,
                    "role": "assistant",
                    "raw": raw,
                    "model": raw,
                    "display": raw,
                    "snapshot": SnapshotDocuments(db, sid).encode(snapshot),
                    "created": now,
                },
            )
            self.create_message_adapter(db, "story", sid)
        return self.session(sid)

    def discard_new_session(self, sid: str, opening: str) -> None:
        """Only undo a failed creation while it still owns the untouched opening."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "DELETE FROM sessions WHERE id=? AND head=? AND revision=0 AND opening_locked=0",
                (sid, opening),
            ).rowcount:
                db.execute("DELETE FROM messages WHERE session=?", (sid,))

    def fork_session(self, sid, head, expected_revision, *, confirm_novel=False, changes_only=False):
        """Copy a committed assistant prefix into a session with independent message IDs."""
        from tavern.advisor.storage import fork as fork_advisor
        from tavern.conversation.cache_breakpoint import reset_follow
        from tavern.storage.message_copy import copy_traces, remap_snapshot

        new_sid = uid()
        with self.bulk_write() as db:
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("请先完成或取消上下文整理")
            source = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
            if source is None:
                raise NotFound("会话不存在")
            if source["revision"] != expected_revision:
                raise Conflict("会话已改变，请刷新后重试")
            if (
                not confirm_novel
                and db.execute(
                    "SELECT 1 FROM novel_jobs WHERE session=? AND status!='destroyed'", (sid,)
                ).fetchone()
            ):
                raise Conflict("存在活跃资料调查者；确认后才能分支。调查仍留在原分支，不会复制到新分支")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            prefix = branch_path(db, sid, head)
            if not prefix or prefix[-1]["role"] != "assistant":
                raise ValueError("请选择当前会话中的 AI 回复")
            card_data = json.loads(source["card_data"]) if source["card_data"] else None
            if card_data:
                card_data["dependencies"] = self.card_manifest(card_data)
                card_data["session_id"] = new_sid
            base_title = (source["title"] or (card_data or {}).get("name") or "对话")[:90]
            title, suffix = f"{base_title} · 副本", 2
            titles = {row[0] for row in db.execute("SELECT title FROM sessions")}
            while title in titles:
                title, suffix = f"{base_title} · 副本 {suffix}", suffix + 1
            ids = {m["id"]: uid() for m in prefix}
            copies = {
                m["id"]: {"id": ids[m["id"]], "parent": ids.get(m["parent"]), "role": m["role"]}
                for m in prefix
            }
            # Every story setting carries over; only identity, progress and references are rewritten.
            insert_row(
                db,
                "sessions",
                {
                    **dict(source),
                    "id": new_sid,
                    "head": ids[head],
                    "sealed_at": None,
                    "revision": 0,
                    "created": time.time(),
                    "title": title,
                    "card_data": dump(card_data) if card_data else None,
                    # A breakpoint outside the copied prefix has no counterpart in the fork.
                    "cache_breakpoint_message": ids.get(source["cache_breakpoint_message"]),
                    "cache_breakpoint_follow": dump(
                        reset_follow(copies.values(), json.loads(source["cache_breakpoint_follow"]))
                    ),
                },
            )
            # Materialize one selected snapshot at a time. The remaining JSON
            # columns need no identity rewrites and can be copied byte for byte.
            copied_documents = set()
            rows = db.execute(
                "SELECT m.* FROM json_each(?) p CROSS JOIN messages m ON m.id=p.value WHERE m.session=?",
                (dump(list(ids)), sid),
            )
            for row in rows:
                snapshot = json.loads(row["snapshot"])
                ref = (snapshot.get("content") or {}).get("document")
                if type(ref) is int and ref not in copied_documents:
                    # Reuse the local number, not the original story's lifetime.
                    # Only documents in the selected ancestry belong in this fork.
                    if not db.execute(
                        "INSERT INTO story_documents SELECT ?,ref,digest,document FROM story_documents "
                        "WHERE session=? AND ref=?",
                        (new_sid, sid, ref),
                    ).rowcount:
                        raise ValueError("剧情快照引用的角色文档缺失，未创建分支")
                    copied_documents.add(ref)
                if head == row["id"] and (ending := snapshot.get("story", {}).get("ending")):
                    # A manuscript is outside the playable timeline, even for a sealed source.
                    ending.update(draft=None, question=False)
                remap_snapshot(snapshot, ids)
                insert_row(
                    db,
                    "messages",
                    {**row, **copies[row["id"]], "session": new_sid, "snapshot": dump(snapshot)},
                )
            self.copy_message_adapter(db, "story", sid, new_sid)
            fork_advisor(db, sid, new_sid)
            from tavern.novel.storage import fork as fork_novel

            fork_novel(db, sid, new_sid)
            from tavern.media.storage import copy_media

            copy_media(db, sid, new_sid, ids)
            # Prefix hashes need no message-ID remapping. Only matching content
            # boundaries will be replayed in the fork's actual request.
            db.execute(
                "INSERT INTO sent_cache_breakpoints SELECT ?,scope,identity,prefix,value "
                "FROM sent_cache_breakpoints WHERE owner=? AND scope<>'advisor'",
                (new_sid, sid),
            )
            copy_traces(db, new_sid, ids, new_story=True)
        return {"id": new_sid} if changes_only else self.session(new_sid)

    def session(
        self,
        sid,
        *,
        settings_document=None,
        view: HistoryView = "full",
        for_turn: TurnRequest | None = None,
        reader_base: tuple[str, int] | None = None,
    ):
        if for_turn is not None:
            view = "turn"
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT s.*,coalesce(ms.media_sequence,0) AS media_sequence FROM sessions s "
                "LEFT JOIN media_sequences ms ON ms.session=s.id WHERE s.id=?",
                (sid,),
            ).fetchone()
            if row is None:
                raise NotFound("会话不存在")
            result = dict(row)
            document = settings_document or self.settings_document(db=db)
            result["persona_data"] = json.loads(result["persona_data"])
            result["card_data"] = json.loads(result["card_data"]) if result["card_data"] else None
            if view in ("full", "reader"):
                # These are the reader's recovery cards. Compiling a preview
                # or a model turn never uses earlier attempts' draft text.
                result["turns"] = [
                    dict(r)
                    for r in db.execute(
                        "SELECT id,status,draft,error,created FROM turns WHERE session=? "
                        "ORDER BY created DESC,rowid DESC LIMIT 10",
                        (sid,),
                    )
                ]
                result["work_count"] = db.execute(
                    "SELECT count(*) FROM turns WHERE session=?", (sid,)
                ).fetchone()[0]
            opening_unlocked = (
                not result["opening_locked"]
                and not db.execute(
                    "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                    (sid,),
                ).fetchone()
            )
            from tavern.novel.storage import research_enabled

            novel = db.execute("SELECT * FROM novel_bindings WHERE session=?", (sid,)).fetchone()
            result["novel_enabled"] = research_enabled(self.root, novel)
            result["novel_active"] = db.execute(
                "SELECT count(*) FROM novel_jobs WHERE session=? AND status!='destroyed'", (sid,)
            ).fetchone()[0]
            replay_reply = None
            if for_turn is not None and for_turn.mode == "regenerate":
                replay_reply = for_turn.message_id or result["head"]
            scripts = bool((result["card_data"] or {}).get("permission"))
            prefix = []
            graph = None
            if view == "reader" and reader_base and not scripts:
                # Script-bearing displays may need to resolve newly available assets.
                graph = message_graph(db, sid)
                prefix = reader_prefix(graph, result["head"], result["revision"], reader_base)
            # Cache anchors, editability and H labels still see the complete ancestry.
            tail = branch_history(
                db,
                sid,
                result["head"],
                view,
                scripts,
                replay_reply=replay_reply,
                reader_offset=len(prefix),
                graph=graph,
            )
            result["messages"] = prefix + tail if prefix else tail
            if result["messages"]:
                if view == "full":
                    result["snapshot"] = copy.deepcopy(result["messages"][-1]["snapshot"])
                else:
                    result["snapshot"] = SnapshotDocuments(db, sid).decode(
                        db.execute(
                            "SELECT snapshot FROM messages WHERE id=? AND session=?", (result["head"], sid)
                        ).fetchone()[0]
                    )
        empty_window = result.pop("empty_window_id")
        if not result["messages"]:
            # No message owns this snapshot yet. Repeated reads, retries and the
            # first committed user message must agree on the initial window.
            result["snapshot"] = new_snapshot()
            result["snapshot"]["story"]["window"]["id"] = empty_window or sid
        result["opening_editable"] = (
            opening_unlocked
            and len(result["messages"]) == 1
            and result["messages"][0]["role"] == "assistant"
            and result["messages"][0]["parent"] is None
        )
        from tavern.story.state import read_story_state

        read_story_state(result["snapshot"])
        self._resolve_controls(result, document)
        result["update_variables"] = bool(result["update_variables"])
        from tavern.core.update_policy import normalize_policy

        result["policy"] = normalize_policy(result["policy"])
        result["policy_effective"] = result["policy"] or normalize_policy(document.story.policy)
        result["cache_breakpoint_auto"] = bool(result["cache_breakpoint_auto"])
        from tavern.conversation.cache_breakpoint import (
            advance_follow,
            breakpoint_reason,
            effective_message_id,
        )

        result["cache_breakpoint_follow"] = advance_follow(
            result["messages"], json.loads(result["cache_breakpoint_follow"])
        )
        result["cache_breakpoint_effective_id"] = effective_message_id(result)
        result["cache_breakpoint_reason"] = breakpoint_reason(result, result["cache_breakpoint_effective_id"])
        if prefix:
            result["messages_after"] = prefix[-1]["id"]
            result["messages"] = tail
        return result

    def session_index_source(self, sid: str) -> tuple[dict, dict, dict]:
        """Only the current document, macro variables and session settings affect index entries."""
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT s.id,s.persona,s.channel_origin,s.context_strategy,s.compact_auto,s.model_selection,"
                "s.kemini,s.head,m.id AS message, json_extract(m.snapshot,'$.state') AS state,"
                "json_extract(m.snapshot,'$.scopes') AS scopes,"
                "coalesce(json_extract(m.snapshot,'$.content.document'),json_extract(s.card_data,'$.document')) AS document "
                "FROM sessions s LEFT JOIN messages m ON m.id=s.head AND m.session=s.id WHERE s.id=?",
                (sid,),
            ).fetchone()
            if row is None:
                raise NotFound("会话不存在")
            if row["head"] and not row["message"]:
                raise ValueError("剧情分支无效")
            source = dict(row)
            document = SnapshotDocuments(db, sid).display(source.pop("document"), scripts=True)
        state = json.loads(source.pop("state") or "{}")
        scopes = json.loads(source.pop("scopes") or "{}")
        return source, document, {"state": state, "scopes": scopes}

    def sessions(self):
        with self.connection() as db:
            return [
                dict(x)
                for x in db.execute(
                    "SELECT s.*,coalesce(ms.media_sequence,0) AS media_sequence,"
                    "COALESCE(c.name,json_extract(s.card_data,'$.name')) AS name "
                    "FROM sessions s LEFT JOIN cards c ON c.id=s.card "
                    "LEFT JOIN media_sequences ms ON ms.session=s.id ORDER BY s.created DESC, s.rowid DESC"
                )
            ]

    def session_tasks(
        self, sid: str, table: Literal["advisor_runs", "context_operations"], candidates: list[str]
    ) -> list[str]:
        """Check ownership without loading other stories' replies or replay checkpoints."""
        with self.connection() as db:
            return [
                row[0]
                for row in db.execute(
                    f"SELECT t.id FROM json_each(?) ids CROSS JOIN {table} t ON t.id=ids.value WHERE t.session=?",
                    (dump(candidates), sid),
                )
            ]

    def session_turn_ids(self, sid: str) -> list[str]:
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
                raise NotFound("会话不存在")
            return [row[0] for row in db.execute("SELECT id FROM turns WHERE session=?", (sid,))]

    def delete_session(self, sid: str) -> None:
        """Delete all database state owned by a session in one transaction."""
        with self.bulk_write() as db:
            row = db.execute("SELECT card_data FROM sessions WHERE id=?", (sid,)).fetchone()
            if row is None:
                raise NotFound("会话不存在")
            card = json.loads(row["card_data"]) if row["card_data"] else None
            manifest = self.card_manifest(card) if card else None
            media_blobs = {
                row[0] for row in db.execute("SELECT blob FROM media_assets WHERE session=?", (sid,))
            }
            sources = exclusive_sources(db, self.root, sid)
            delete_session_rows(db, "id=?", (sid,))
            db.executemany("DELETE FROM novel_sources WHERE id=?", ((folder.name,) for folder in sources))
        # File IDs are immutable. Publish the SQL deletion first so a rollback
        # can never leave a surviving story pointing to a removed file.
        release_sources(sources)
        if card:
            self.prune_card_assets(card, manifest, media_blobs)

    def prune_turn_runs(self, turn_ids: Collection[str]) -> None:
        """Remove derived run diagnostics after the owning story is gone."""
        runs = runs_directory(self.root)
        owners = set(turn_ids)
        for path in runs.glob("*"):
            if run_owner(path.name) not in owners:
                continue
            if path.is_symlink() or path.is_junction() or path.resolve().parent != runs:
                raise ValueError("会话运行文件路径无效")
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)

    def history(self, sid, head):
        with self.connection() as db:
            db.execute("BEGIN")
            return branch_history(db, sid, head)

    def switch_message_version(self, sid, mid, target, expected_revision, *, changes_only=False):
        with self.connection() as db:
            db.execute("BEGIN")
            session = db.execute("SELECT head,revision FROM sessions WHERE id=?", (sid,)).fetchone()
            if session is None:
                raise NotFound("会话不存在")
            # A version group is determined by the replies and their direct
            # parents, even when an edit created a separate user message.
            graph = {
                row["id"]: row
                for row in db.execute(
                    "SELECT id,parent,role FROM messages WHERE session=? AND id IN ("
                    "SELECT ? UNION ALL SELECT ? UNION ALL SELECT parent FROM messages WHERE id IN (?,?))",
                    (sid, mid, target, mid, target),
                )
            }
        if session["revision"] != expected_revision:
            raise Conflict("会话已改变，请刷新后重试")
        if session["head"] != mid or mid not in graph or graph[mid]["role"] != "assistant":
            raise ValueError("只能切换最新一轮的版本")
        if (
            target not in graph
            or graph[target]["role"] != "assistant"
            or version_group(graph, graph[target]) != version_group(graph, graph[mid])
        ):
            raise ValueError("目标版本不属于当前轮次")
        return self.update_session(sid, expected_revision, head=target, changes_only=changes_only)

    def branches(self, sid):
        with self.connection() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT id,parent,role,raw,created FROM messages WHERE session=? ORDER BY created", (sid,)
                )
            ]

    def remove_lore_injection(self, sid, anchor_id, entry_id, expected_revision, *, changes_only=False):
        from tavern.storage.lore_admissions import remove_injection

        with self.bulk_write() as db:
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("请先完成或取消上下文整理")
            session = db.execute("SELECT head,revision FROM sessions WHERE id=?", (sid,)).fetchone()
            if session is None:
                raise NotFound("会话不存在")
            if session["revision"] != expected_revision:
                raise Conflict("会话已改变，请刷新后重试")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            from tavern.storage.endings import writable

            writable(db, sid)
            branch = branch_path(db, sid, session["head"])
            remove_injection(db, [m["id"] for m in branch], anchor_id, entry_id)
            db.execute("UPDATE sessions SET revision=revision+1 WHERE id=?", (sid,))
        return {"revision": expected_revision + 1} if changes_only else self.session(sid)

    def set_session_script_permission(self, sid, expected, enabled, *, changes_only=False):
        """Change the story-owned permission without replacing its card or replaying initialization."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision FROM sessions WHERE id=?", (sid,)).fetchone()
            if row is None:
                raise NotFound("会话不存在")
            if row["revision"] != expected:
                raise Conflict("会话已改变，请刷新后重试")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("请先完成或取消上下文整理")
            from tavern.storage.endings import writable

            writable(db, sid)
            db.execute(
                "UPDATE sessions SET card_data=json_set(card_data,'$.permission',?),revision=revision+1 WHERE id=?",
                (int(enabled), sid),
            )
        if changes_only:
            return {"revision": expected + 1, "permission": int(enabled)}
        session = self.session(sid)
        return {"session": session, "card": session["card_data"]}

    def update_session(self, sid, expected, *, changes_only=False, **fields):
        if "policy" in fields:
            from pydantic import TypeAdapter

            from tavern.core.update_policy import Policy

            fields["policy"] = TypeAdapter(Policy | None).validate_python(fields["policy"])
        if not fields or not set(fields).issubset(
            {
                "head",
                "persona",
                "policy",
                "persona_data",
                "turn_preference",
                "update_variables",
                "title",
                "cache_breakpoint_auto",
                "cache_breakpoint_message",
                "cache_breakpoint_follow",
                "compact_auto",
            }
        ):
            raise ValueError("无效会话字段")
        if "title" in fields:
            title = fields["title"].strip()
            if not title or len(title) > 100:
                raise ValueError("对话标题须为 1 到 100 个字符")
            fields["title"] = title
        if "head" in fields and fields["head"] is None:
            fields["empty_window_id"] = uid()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone()
            if active:
                raise Conflict("请先完成或取消当前回合")
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("请先完成或取消上下文整理")
            if set(fields) - {"title"}:
                from tavern.storage.endings import writable

                writable(db, sid)
            assignments = ",".join(f"{k}=?" for k in fields)
            r = db.execute(
                f"UPDATE sessions SET {assignments},revision=revision+1 WHERE id=? AND revision=?",
                (*fields.values(), sid, expected),
            )
            if r.rowcount != 1:
                raise Conflict("会话已改变，请刷新后重试")
            if "head" in fields:
                from tavern.novel.storage import invalidate as invalidate_novel

                # Validate the ancestry under the same lock as the head change,
                # including a reset to an empty history.
                self._update_cache_follow(db, sid, fields["head"], reset=fields["head"] is None)
                invalidate_novel(db, sid, "剧情进度已切换，旧调查及未送达报告已撤销")
                db.execute(
                    "DELETE FROM context_token_samples WHERE owner IN (?,?)",
                    ("story:" + sid, "advisor:" + sid),
                )
            if changes_only:
                changes = dict(fields)
                if "persona_data" in changes:
                    changes["persona_data"] = json.loads(changes["persona_data"])
                if "policy" in changes:
                    changes["policy_effective"] = (
                        changes["policy"] or self.settings_document(db=db).story.policy
                    )
                return {"revision": expected + 1, **changes}
        return self.session(sid)

    def set_cache_breakpoint(
        self,
        sid,
        expected,
        automatic,
        message_id,
        follow_interval=None,
        reply_offset=None,
        *,
        changes_only=False,
    ):
        from tavern.conversation.cache_breakpoint import (
            advance_follow,
            breakpoint_reason,
            effective_message_id,
            reply_ids,
            reset_follow,
        )

        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT s.head,s.cache_breakpoint_follow,json_extract(m.snapshot,'$.story.window.start') "
                "AS start FROM sessions s LEFT JOIN messages m ON m.id=s.head WHERE s.id=?",
                (sid,),
            ).fetchone()
            if row is None:
                raise NotFound("会话不存在")
            history = [dict(m) for m in branch_path(db, sid, row["head"])]
        if not automatic and message_id is not None:
            if message_id not in reply_ids(history):
                raise ValueError("请选择当前分支上已完成的 AI 正文回复")
        follow = advance_follow(history, json.loads(row["cache_breakpoint_follow"]))
        for key, value in (("interval", follow_interval), ("offset", reply_offset)):
            if value is not None:
                if type(value) is not int or value < 1:
                    raise ValueError("跟进间隔和回复位置须为正整数")
                follow[key] = value
        if automatic:
            follow = reset_follow(history, follow)
        result = self.update_session(
            sid,
            expected,
            changes_only=changes_only,
            cache_breakpoint_auto=int(automatic),
            cache_breakpoint_message=None if automatic else message_id,
            cache_breakpoint_follow=dump(follow),
        )
        if changes_only:
            result.update(
                cache_breakpoint_auto=automatic, cache_breakpoint_follow=advance_follow(history, follow)
            )
            snapshot = {"story": {"window": {"start": row["start"] or 0}}}
            session = {**result, "messages": history, "snapshot": snapshot}
            effective = effective_message_id(session)
            result.update(
                cache_breakpoint_effective_id=effective,
                cache_breakpoint_reason=breakpoint_reason(session, effective),
            )
        return result

    def _update_cache_follow(self, db, sid, head, *, advance=False, reset=False):
        from tavern.conversation.cache_breakpoint import advance_follow, reply_ids, reset_follow

        row = db.execute(
            "SELECT cache_breakpoint_follow,cache_breakpoint_auto FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        follow = json.loads(row["cache_breakpoint_follow"])
        history = [dict(message) for message in branch_path(db, sid, head)]
        follow = (
            reset_follow(history, follow)
            if reset
            else advance_follow(
                history,
                follow,
                advance
                and bool(row["cache_breakpoint_auto"])
                and bool(history)
                and history[-1]["id"] in reply_ids(history),
            )
        )
        encoded = dump(follow)
        if encoded != row["cache_breakpoint_follow"]:
            db.execute("UPDATE sessions SET cache_breakpoint_follow=? WHERE id=?", (encoded, sid))

    def save_opening(self, session, greeting):
        """Publish text and its initialized state together, after the async sandbox finishes."""
        sid = session["id"]
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT revision,head,opening_locked FROM sessions WHERE id=?", (sid,)
            ).fetchone()
            if current is None:
                raise NotFound("会话不存在")
            if current["opening_locked"]:
                raise Conflict("已启动模型任务，不能再修改开场白")
            if current["revision"] != session["revision"] or current["head"] != greeting["id"]:
                raise Conflict("会话已改变，请刷新后重试")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("请先完成或取消当前回合")
            db.execute(
                "UPDATE messages SET raw=?,model=?,display=?,snapshot=? WHERE id=? AND session=?",
                (
                    greeting["raw"],
                    greeting["model"],
                    greeting["display"],
                    SnapshotDocuments(db, sid).encode(greeting["snapshot"]),
                    greeting["id"],
                    sid,
                ),
            )
            db.execute("UPDATE sessions SET revision=revision+1 WHERE id=?", (sid,))
        return self.session(sid)

    def create_turn(self, sid, request, *, model_task=True):
        experiment_allowed = self.settings_document().shared.kemini.enabled
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM context_operations WHERE session=? AND status IN ('queued','running')", (sid,)
            ).fetchone():
                raise Conflict("上下文正在整理，请先完成或取消整理")
            existing = db.execute(
                "SELECT id,request FROM turns WHERE session=? AND operation=?", (sid, request.operation_id)
            ).fetchone()
            if existing:
                if TurnRequest.model_validate_json(existing["request"]).model_dump() != request.model_dump():
                    raise Conflict("相同 operation_id 不能用于不同请求")
                return existing["id"], False
            session = db.execute("SELECT revision,kemini,head FROM sessions WHERE id=?", (sid,)).fetchone()
            if not session:
                raise NotFound("会话不存在")
            if session["kemini"] and not experiment_allowed:
                raise ValueError("Kemini 式实验功能已在全局设置 → 杂项关闭；重新启用后才能继续此对话")
            if session[0] != request.expected_revision:
                raise Conflict("会话已改变，请刷新后重试")
            if db.execute(
                "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')",
                (sid,),
            ).fetchone():
                raise Conflict("当前会话已有运行中的回合")
            from tavern.storage.endings import writable

            writable(db, sid)
            # Admission only needs scalar flags, not a second decoded manuscript
            # under the SQLite writer lock.
            ending = db.execute(
                "SELECT json_extract(snapshot,'$.story.ending.active') AS active,"
                "json_type(snapshot,'$.story.ending.draft')='object' AS reviewing,"
                "json_extract(snapshot,'$.story.ending.question') AS question "
                "FROM messages WHERE session=? AND id=?",
                (sid, session["head"]),
            ).fetchone()
            if request.write_ending:
                if not ending or not ending["active"] or request.mode != "send" or request.text.strip():
                    raise Conflict("只能在尾声中通过场外要求撰写结局")
                if request.update_variables or request.allow_content_edit:
                    raise Conflict("撰写结局不能修改变量或设定")
            elif ending and (ending["reviewing"] or ending["question"]):
                raise Conflict("请先审阅结局或选择「返回故事」")
            if request.replacement_text is not None:
                target = request.message_id or session["head"]
                user = db.execute(
                    "SELECT u.id FROM messages a JOIN messages u ON u.id=a.parent "
                    "WHERE a.session=? AND a.id=? AND a.role='assistant' AND u.role='user'",
                    (sid, target),
                ).fetchone()
                if target != session["head"] or user is None:
                    raise ValueError("只能修改当前分支最新一轮的用户输入并重试")
            if request.resume_turn_id:
                source = db.execute(
                    "SELECT session,status,request FROM turns WHERE id=?", (request.resume_turn_id,)
                ).fetchone()
                latest = db.execute(
                    "SELECT id FROM turns WHERE session=? ORDER BY created DESC,rowid DESC LIMIT 1", (sid,)
                ).fetchone()
                if (
                    source is None
                    or source["session"] != sid
                    or source["status"] not in ("error", "cancelled", "interrupted")
                    or latest["id"] != request.resume_turn_id
                ):
                    raise Conflict("只能续接当前会话最新的失败或中断回合")
                if not db.execute(
                    "SELECT 1 FROM story_progress WHERE turn=?", (request.resume_turn_id,)
                ).fetchone():
                    raise Conflict("此回合没有可续接进度；已拒绝的审核草稿不能恢复，请重新开始")
                previous = TurnRequest.model_validate_json(source["request"])
                matching = (
                    "text",
                    "ooc",
                    "expected_revision",
                    "mode",
                    "message_id",
                    "allow_content_edit",
                    "update_variables",
                    "regenerate_include_reply",
                    "replacement_text",
                    "write_ending",
                )
                if any(getattr(previous, field) != getattr(request, field) for field in matching):
                    raise Conflict("续接请求的输入或授权已改变，请重新开始本轮")
            tid = uid()
            prior_attempt = db.execute(
                "SELECT status FROM turns WHERE session=? ORDER BY created DESC,rowid DESC LIMIT 1",
                (sid,),
            ).fetchone()
            restarts_attempt = bool(
                prior_attempt and prior_attempt["status"] in {"error", "cancelled", "interrupted"}
            )
            if not request.resume_turn_id and (
                request.mode == "regenerate" or request.replacement_text is not None or restarts_attempt
            ):
                from tavern.novel.storage import invalidate as invalidate_novel

                invalidate_novel(db, sid, "本轮剧情重新生成，旧调查及未送达报告已撤销")
            db.execute(
                "INSERT INTO turns(id,session,operation,request,status,created) VALUES (?,?,?,?,?,?)",
                (tid, sid, request.operation_id, request.model_dump_json(), "queued", time.time()),
            )
            if model_task:
                # The task owns the opening before any async preparation, even if it later fails.
                db.execute("UPDATE sessions SET opening_locked=1 WHERE id=? AND opening_locked=0", (sid,))
            if request.resume_turn_id:
                row = db.execute(
                    "SELECT payload FROM story_progress WHERE turn=?", (request.resume_turn_id,)
                ).fetchone()
                if row:
                    progress = resume_progress(json.loads(row["payload"]))
                    db.execute("INSERT INTO story_progress(turn,payload) VALUES (?,?)", (tid, dump(progress)))
                    db.execute(
                        "INSERT INTO story_lore_admissions(turn,anchor_id,id,ref,title,text) "
                        "SELECT ?,anchor_id,id,ref,title,text FROM story_lore_admissions WHERE turn=? ORDER BY rowid",
                        (tid, request.resume_turn_id),
                    )
                    trace = progress["new_trace"]
                    for index, item in enumerate(trace):
                        message = item["message"]
                        if (
                            message["role"] != "assistant"
                            or message.get("_story_final")
                            or message.get("_story_rejected")
                        ):
                            continue
                        assistant_seq = index + 1
                        if message.get("content") and not message.get("_story_call_id"):
                            db.execute(
                                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                                (
                                    tid,
                                    "story_assistant",
                                    dump(
                                        {
                                            "activity_id": f"text-{assistant_seq}",
                                            "order": assistant_seq * 10,
                                            "content": message["content"],
                                            "is_story": bool(message.get("_story_received")),
                                            **({"ending": True} if message.get("_ending") else {}),
                                        }
                                    ),
                                    time.time(),
                                ),
                            )
                        if not message.get("tool_calls"):
                            continue
                        results = {}
                        # Only this batch can pair with its calls. Slicing the
                        # entire suffix per assistant makes long resumes quadratic.
                        for offset in range(index + 1, len(trace)):
                            part = trace[offset]["message"]
                            if part["role"] == "assistant":
                                break
                            if part["role"] == "tool":
                                results[part["tool_call_id"]] = part["content"]
                        for call_index, call in enumerate(message["tool_calls"]):
                            activity = {
                                "activity_id": f"call-{assistant_seq}-{call_index}",
                                "order": assistant_seq * 10 + call_index + 1,
                                "name": call["function"]["name"],
                                "arguments": call["function"]["arguments"],
                            }
                            result = results.get(call["id"])
                            if result is None:
                                continue
                            db.execute(
                                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                                (tid, "story_tool_started", dump(activity), time.time()),
                            )
                            if call["id"] in message.get("_unicode_story_arguments", {}):
                                activity["decoded_arguments"] = message["_unicode_story_arguments"][
                                    call["id"]
                                ]
                            db.execute(
                                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                                (
                                    tid,
                                    "story_tool",
                                    dump({**activity, "result": json.loads(result)}),
                                    time.time(),
                                ),
                            )
        return tid, True

    def story_progress(self, tid):
        with self.connection() as db:
            row = db.execute("SELECT payload FROM story_progress WHERE turn=?", (tid,)).fetchone()
        return load_progress(json.loads(row["payload"])) if row else None

    def review_turn(self, tid, accept, *, reader=False):
        # Acceptance needs the pending transaction, rejection only its status.
        with self.connection() as db:
            turn = db.execute(
                "SELECT status,CASE WHEN ? THEN pending END AS pending FROM turns WHERE id=?", (accept, tid)
            ).fetchone()
        if turn is None:
            raise NotFound("回合不存在")
        if turn["status"] != "awaiting_review":
            raise Conflict("此回合没有待审核变更")
        if not accept:
            return self.reject_review(tid, reader=reader)
        self.commit_turn(tid, json.loads(turn["pending"]))
        return self.turn(tid, reader=reader)

    def reject_review(self, tid, *, reader=False):
        """Explicit rejection retires executable work but preserves its audit trail."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "UPDATE turns SET status='cancelled',pending=NULL,draft='' "
                "WHERE id=? AND status='awaiting_review' RETURNING session",
                (tid,),
            ).fetchone()
            if row is None:
                raise Conflict("此回合没有待审核变更")
            self.story_cache.finish(db, row["session"], tid, "cancelled")
            db.execute("DELETE FROM turn_previews WHERE turn=?", (tid,))
            db.execute("DELETE FROM story_progress WHERE turn=?", (tid,))
            db.execute(
                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                (tid, "text_reset", dump({"text": ""}), time.time()),
            )
            db.execute(
                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                (tid, "cancelled", dump({"reason": "review_rejected", "resumable": False}), time.time()),
            )
        return self.turn(tid, reader=reader)

    def save_story_progress(self, tid, progress, *, required_mail: set[int] | None = None, events=()):
        # Encoding a long script mirror and trace needs no database state. Only
        # publishing them and claiming their mail require the same writer lock.
        payload = dump(progress)
        activity = [(tid, kind, dump({"purpose": "story", **item}), time.time()) for kind, item in events]
        deliveries = [
            item["message"]["_novel_mail"]
            for item in progress["new_trace"]
            if "_novel_mail" in item["message"]
        ]
        destroyed = set()
        with self.publishing(tid) if activity else self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR REPLACE INTO story_progress(turn,payload) VALUES (?,?)", (tid, payload))
            if activity:
                db.executemany("INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)", activity)
            if not deliveries:
                return destroyed
            # The trace retains previous deliveries. Probe those sequence numbers
            # together, checking ownership only for mail that is still unclaimed.
            claimed = db.execute(
                """UPDATE novel_mail SET delivered=?
                   WHERE seq IN (SELECT value FROM json_each(?)) AND delivered IS NULL AND revoked=0
                   AND EXISTS (SELECT 1 FROM novel_jobs j JOIN turns t ON t.session=j.session
                               WHERE j.id=novel_mail.job AND t.id=?)
                   RETURNING seq,job,kind""",
                (tid, dump(deliveries), tid),
            ).fetchall()
            if required_mail and not required_mail.issubset(row["seq"] for row in claimed):
                raise Conflict("资料调查消息的送达状态已改变，进度未保存，请重新检查调查权限")
            if claimed:
                from tavern.novel.storage import event as novel_event

                sid = db.execute("SELECT session FROM turns WHERE id=?", (tid,)).fetchone()[0]
                novel_event(db, sid, "delivered")
                # Only newly claimed reports may trigger destruction. Older
                # receipts remain in new_trace and must not retrigger on saves.
                reports = [packet["job"] for packet in claimed if packet["kind"] == "report"]
                if reports:
                    destroyed = {
                        row[0]
                        for row in db.execute(
                            "SELECT id FROM novel_jobs WHERE id IN (SELECT value FROM json_each(?)) "
                            "AND json_extract(config,'$.auto_destroy')",
                            (dump(reports),),
                        )
                    }
                for job_id in destroyed:
                    db.execute("UPDATE novel_jobs SET status='destroyed' WHERE id=?", (job_id,))
                    db.execute("UPDATE novel_mail SET revoked=1 WHERE job=? AND delivered IS NULL", (job_id,))
                    novel_event(db, sid, "destroyed", job_id)
        return destroyed

    def turn_status(self, tid: str) -> str:
        with self.connection() as db:
            row = db.execute("SELECT status FROM turns WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise NotFound("回合不存在")
        return row[0]

    def turn(self, tid, *, reader=False):
        # Old pending records need their full before/after snapshots to derive a review.
        columns = (
            """id,session,operation,request,status,draft,error,created,draft_breaks,
            CASE WHEN json_type(pending,'$.review_changes') IS NOT NULL
            THEN json_object('review_changes',json_extract(pending,'$.review_changes')) ELSE pending END AS pending"""
            if reader
            else "t.*,(SELECT payload FROM turn_previews WHERE turn=t.id) AS preview"
        )
        with self.connection() as db:
            db.execute("BEGIN")
            r = db.execute(
                f"SELECT {columns},{RETRY_HEAD} AS retry_head FROM turns t WHERE t.id=?", (tid,)
            ).fetchone()
            if r is None:
                raise NotFound("回合不存在")
            resumable = r["status"] in ("error", "cancelled", "interrupted") and bool(
                db.execute("SELECT 1 FROM story_progress WHERE turn=?", (tid,)).fetchone()
            )
            # Consecutive failed continuations replay the same saved context, so
            # the page can suggest a fresh start. Only the latest failed turn can
            # be resumed, hence every link of the chain is itself a failure.
            resume_failures = 0
            source = r
            while resumable and (previous := json.loads(source["request"]).get("resume_turn_id")):
                resume_failures += 1
                source = db.execute("SELECT request FROM turns WHERE id=?", (previous,)).fetchone()
        result = dict(r)
        result["draft_breaks"] = json.loads(result["draft_breaks"])
        result["resumable"] = resumable
        result["resume_failures"] = resume_failures
        for key in ("request", "pending") if reader else ("request", "preview", "pending"):
            result[key] = json.loads(result[key]) if result[key] else None
        if result["pending"] and "review_changes" not in result["pending"]:
            from tavern.conversation.update_review import review_changes

            pending = result["pending"]
            after = pending["messages"][-1]["snapshot"]
            changes = review_changes(
                pending.get("before", {}), after, self.session_card(result["session"])["document"]
            )
            if reader:
                result["pending"] = {"review_changes": changes}
            else:
                pending["review_changes"] = changes
        return result

    def stop_turn(
        self,
        tid: str,
        status: Literal["cancelled", "error"],
        message: str,
        payload: dict,
        *,
        queued_only: bool = False,
    ) -> bool:
        """Stop a live producer once, including cancellation before its first await."""
        with self.publishing(tid) as db:
            row = db.execute(
                "UPDATE turns SET status=?,error=? WHERE id=? AND (status='queued' OR (NOT ? AND status='running')) "
                "RETURNING session",
                (status, message, tid, queued_only),
            ).fetchone()
            if row is None:
                return False
            self.story_cache.finish(db, row["session"], tid, status)
            db.execute(
                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                (tid, status, dump(payload), time.time()),
            )
        return True

    def set_turn(self, tid, *, cache_snapshot=None, review_event=None, **fields):
        if not set(fields).issubset({"status", "draft", "error", "preview", "pending"}):
            raise ValueError("无效回合字段")
        with self.publishing(tid) if review_event is not None else self.connection() as db:
            # SQLite rewrites the row (including overflow pages) on every draft append.
            # Keep multi-MB context previews separate even while the turn is running.
            if "preview" in fields:
                preview = fields.pop("preview")
                if preview is None:
                    db.execute("DELETE FROM turn_previews WHERE turn=?", (tid,))
                else:
                    db.execute(
                        "INSERT INTO turn_previews(turn,payload) VALUES (?,?) "
                        "ON CONFLICT(turn) DO UPDATE SET payload=excluded.payload",
                        (tid, preview),
                    )
                if not fields:
                    return
            result = db.execute(
                f"UPDATE turns SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), tid)
            )
            status = fields.get("status")
            if result.rowcount and status in ("awaiting_review", "cancelled", "error"):
                sid = db.execute("SELECT session FROM turns WHERE id=?", (tid,)).fetchone()[0]
                self.story_cache.finish(db, sid, tid, status, snapshot=cache_snapshot)
                # An SSE reader stops on awaiting_review. It must see the review
                # event in the same snapshot as the newly reviewable draft.
                if review_event is not None:
                    db.execute(
                        "INSERT INTO events(turn,kind,payload,created) VALUES (?,'awaiting_review',?,?)",
                        (tid, dump(review_event), time.time()),
                    )

    def event(self, tid, kind, payload, *, cache=None):
        with self.publishing(tid) as db:
            cur = db.execute(
                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                (tid, kind, dump(payload), time.time()),
            )
            if cache is not None:
                sid, window = cache
                self.story_cache.record(db, sid, tid, window, payload.get("usage"))
            return cur.lastrowid

    def write_turn_draft(self, tid: str, text: str, *, replace: bool = False, breaks=None) -> None:
        """Persist a provisional preview and its replay event in one transaction.

        Draft writes cannot change committed history or resurrect a stopped turn.
        Replacement is required when a tool preamble/rejected reply is discarded.
        """
        with self.publishing(tid) as db:
            value = "?" if replace else "draft || ?"
            if replace and breaks is None:
                breaks = []
            boundary_update = ",draft_breaks=?" if breaks is not None else ""
            changed = db.execute(
                f"UPDATE turns SET draft={value}{boundary_update} WHERE id=? AND status='running'",
                (text, *([dump(breaks)] if breaks is not None else []), tid),
            )
            if changed.rowcount != 1:
                raise Conflict("回合已结束，不能继续更新正文预览")
            db.execute(
                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                (
                    tid,
                    "text_reset" if replace else "text",
                    dump({"text": text, **({"breaks": breaks} if breaks is not None else {})}),
                    time.time(),
                ),
            )

    def events(self, tid, after=0, *, limit=-1, reader=False):
        from tavern.storage.turn_events import reader_events

        with self.connection() as db:
            if reader:
                return reader_events(db, tid, after, limit)
            return [
                {**dict(r), "payload": json.loads(r["payload"])}
                for r in db.execute(
                    "SELECT * FROM events WHERE turn=? AND seq>? ORDER BY seq LIMIT ?", (tid, after, limit)
                )
            ]

    def work_turns(self, sid, before=None, limit=20):
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
                raise NotFound("会话不存在")
            params = [sid]
            condition = "session=?"
            if before:
                cursor = db.execute(
                    "SELECT created,id FROM turns WHERE id=? AND session=?", (before, sid)
                ).fetchone()
                if cursor is None:
                    raise ValueError("工作记录分页位置无效")
                condition += " AND (created<? OR (created=? AND id<?))"
                params.extend([cursor["created"], cursor["created"], cursor["id"]])
            rows = db.execute(
                f"SELECT id,status,created,request,error FROM turns WHERE {condition} "
                "ORDER BY created DESC,id DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
            total = db.execute("SELECT count(*) FROM turns WHERE session=?", (sid,)).fetchone()[0]
        items = []
        for row in rows[:limit]:
            req = json.loads(row["request"])
            kind = "maintenance" if req.get("allow_content_edit") else "send"
            items.append(
                {
                    "id": row["id"],
                    "status": row["status"],
                    "created": row["created"],
                    "kind": kind,
                    "mode": req.get("mode", "send"),
                    "text": req.get("text", "")[:120],
                    "error": row["error"],
                }
            )
        return {"items": items, "total": total, "next": items[-1]["id"] if len(rows) > limit else None}

    def work_events(self, sid, tid, after=0, limit=50):
        from tavern.storage.turn_events import work_page

        with self.connection() as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM turns WHERE id=? AND session=?", (tid, sid)).fetchone():
                raise NotFound("回合不属于当前会话")
            return work_page(db, tid, after, limit)

    def work_event_payload(self, sid, tid, seq):
        with self.connection() as db:
            row = db.execute(
                "SELECT e.payload FROM events e JOIN turns t ON t.id=e.turn "
                "WHERE e.turn=? AND e.seq=? AND t.session=?",
                (tid, seq, sid),
            ).fetchone()
        if row is None:
            raise NotFound("工作记录不存在")
        return json.loads(row["payload"])

    def latest_usage(self, sid):
        """Return the newest narrative provider usage for a session, if reported."""
        with self.connection() as db:
            # Order the sparse usage cursors, not the full provider payloads.
            # A legacy narrative sample takes precedence over newer fallback data.
            rows = db.execute(
                """SELECT payload FROM events WHERE seq IN (
                    SELECT e.seq FROM turns t JOIN events e ON e.turn=t.id
                    WHERE t.session=? AND e.kind='usage'
                ) ORDER BY seq DESC""",
                (sid,),
            )
            fallback = None
            for row in rows:
                payload = json.loads(row["payload"])
                fallback = fallback or payload.get("usage")
                if payload.get("purpose") == "narrative":
                    return payload.get("usage") or {}
        return fallback

    def commit_turn(self, tid, pending):
        with self.publishing(tid) as db:
            db.execute("BEGIN IMMEDIATE")
            # Review already loaded the pending transaction. Recheck its
            # owner and state under the writer without fetching another copy.
            turn = db.execute("SELECT session,status,request FROM turns WHERE id=?", (tid,)).fetchone()
            if turn is None:
                raise NotFound("回合不存在或所属对话已删除")
            if turn["status"] == "committed":
                return
            if turn["status"] not in ("running", "awaiting_review"):
                raise Conflict("回合已取消或结束")
            from tavern.storage.endings import writable

            writable(db, turn["session"])
            req = json.loads(turn["request"])
            current = db.execute(
                "SELECT head,cache_breakpoint_follow FROM sessions WHERE id=?", (turn["session"],)
            ).fetchone()
            if "anchor" not in json.loads(current["cache_breakpoint_follow"]):
                self._update_cache_follow(db, turn["session"], current["head"])
            last = pending["messages"][-1]["id"]
            after = pending["messages"][-1]["snapshot"]
            r = db.execute(
                "UPDATE sessions SET head=?,revision=revision+1 WHERE id=? AND revision=?",
                (last, turn["session"], req["expected_revision"]),
            )
            if r.rowcount != 1:
                raise Conflict("会话版本冲突；草稿未提交")
            documents = SnapshotDocuments(db, turn["session"])
            for m in pending["messages"]:
                db.execute(
                    "INSERT INTO messages(id,session,parent,role,raw,model,display,snapshot,created,"
                    "retrieval_query,auxiliary,story_segments,ooc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        m["id"],
                        turn["session"],
                        m["parent"],
                        m["role"],
                        m["raw"],
                        m["model"],
                        m["display"],
                        documents.encode(m["snapshot"]),
                        time.time(),
                        m.get("retrieval_query", ""),
                        dump(m.get("auxiliary", [])),
                        dump(m.get("story_segments", {"raw": [], "display": []})),
                        m.get("ooc", ""),
                    ),
                )
            # A manual card edit creates a sibling version with mode=send.
            # Only an additional exchange counts toward the next breakpoint.
            self._update_cache_follow(
                db,
                turn["session"],
                last,
                advance=req.get("mode", "send") != "regenerate" and not pending.get("version_of"),
            )
            db.execute("UPDATE story_lore_admissions SET message_id=?,turn=NULL WHERE turn=?", (last, tid))
            for seq, item in enumerate(pending.get("story_trace", []), 1):
                db.execute(
                    "INSERT INTO story_trace VALUES (?,?,?,?,?)",
                    (turn["session"], last, seq, item["window_id"], dump(item["message"])),
                )
            if original := pending.get("version_of"):
                from tavern.storage.message_copy import copy_traces

                # A content-only version replays the request that produced its original.
                copy_traces(db, turn["session"], {original: last}, new_story=False)
                from tavern.media.storage import copy_media

                copy_media(db, turn["session"], turn["session"], {original: last})
            from tavern.media.storage import commit as commit_media

            commit_media(db, turn["session"], last, pending.get("media"))
            db.execute(
                "INSERT INTO changes VALUES (?,?,?,?,?,?)",
                (
                    uid(),
                    tid,
                    last,
                    documents.encode(pending["before"]),
                    documents.encode(after),
                    pending.get("reason", "回合提交"),
                ),
            )
            db.execute("UPDATE turns SET status='committed',pending=NULL WHERE id=?", (tid,))
            self.story_cache.finish(db, turn["session"], tid, "committed", snapshot=after)
            db.execute("DELETE FROM story_progress WHERE turn=?", (tid,))
            # The terminal event and authoritative state share one transaction.
            # An observer must never see committed state without its final event.
            db.execute(
                "INSERT INTO events(turn,kind,payload,created) VALUES (?,?,?,?)",
                (tid, "committed", dump({"message_id": last}), time.time()),
            )
        # A plain narrative commit has no media changes. Do not wake dispatch
        # or force every visible reply to reload its media jobs in that case.
        if pending.get("version_of") or (pending.get("media") or {}).get("plans"):
            self.notify_media(turn["session"])

    def backup(self, target):
        with self.connection() as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)

    def personas(self):
        with self.connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM personas ORDER BY name")]

    def persona(self, pid):
        with self.connection() as db:
            row = db.execute("SELECT * FROM personas WHERE id=?", (pid,)).fetchone()
        if not row:
            raise NotFound("用户角色不存在")
        return dict(row)

    def delete_persona(self, pid: str, expected_version: int | None = None) -> None:
        with self.connection() as db:
            deleted = db.execute(
                "DELETE FROM personas WHERE id=? AND (? IS NULL OR version=?)",
                (pid, expected_version, expected_version),
            )
            if deleted.rowcount != 1:
                if db.execute("SELECT 1 FROM personas WHERE id=?", (pid,)).fetchone():
                    raise Conflict("用户角色已被修改，请重新载入后确认是否删除")
                raise NotFound("用户角色不存在")

    def save_persona(self, pid, edit, *, db=None):
        if db is None:
            with self.connection() as connection:
                return self.save_persona(pid, edit, db=connection)
        if pid is None:
            pid = uid()
            db.execute("INSERT INTO personas VALUES (?,1,?,?)", (pid, edit.name, edit.description))
        else:
            result = db.execute(
                "UPDATE personas SET name=?,description=?,version=version+1 WHERE id=? AND version=?",
                (edit.name, edit.description, pid, edit.expected_version),
            )
            if result.rowcount != 1:
                raise Conflict("用户角色已被修改，请重新载入")
        return dict(db.execute("SELECT * FROM personas WHERE id=?", (pid,)).fetchone())
