"""Selective, versioned personal data packages; imported stories own new identities."""

import hashlib
import io
import json
import re
import sqlite3
import time
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tavern.character.card_workflow import validate_document
from tavern.character.cards import card_view, diagnose
from tavern.character.lore_purpose import upgrade_lore_purposes
from tavern.character.resources import card_sessions
from tavern.character.worldbooks import REGISTRY, validate_book
from tavern.core.kemini import AuxiliaryPart
from tavern.core.message_adapter import MessageAdapterConfig
from tavern.core.models import PersonaEdit, WorldbookEdit
from tavern.core.ooc import story_of, with_ooc
from tavern.core.settings import SettingsDocument, migrate_settings
from tavern.core.story_segments import MAX_SEGMENTS, validate_segments
from tavern.media.storage import current_sequence
from tavern.search.retrieval_config import ModelProfile
from tavern.storage.legacy_lore import upgrade_card_record, upgrade_snapshot
from tavern.storage.legacy_story import OLD_SESSION_FIELDS, supported_package_story, upgrade_package_story
from tavern.storage.message_copy import copy_snapshot, copy_trace
from tavern.storage.snapshot_documents import SnapshotDocuments, read_document, unpack_history
from tavern.storage.store import Conflict, dump, insert_row, uid, write_blob
from tavern.storage.worldbooks import cards_defaults, write_defaults

MAX_UPLOAD = 256 * 1024 * 1024
MAX_UNPACKED = 512 * 1024 * 1024
MAX_DATASET = 64 * 1024 * 1024
MAX_FILES = 20000
FORMAT = "terrarium-tavern-personal-data"
PACKAGE_VERSION = 30
JSON_FIELDS = {
    "worldbooks": {"book"},
    "cards": {"resources", "document", "report"},
    "sessions": {
        "media_config",
        "model_selection",
        "persona_data",
        "card_data",
        "disabled_tools",
        "tool_result_options",
        "cache_breakpoint_follow",
    },
    "messages": {"snapshot", "auxiliary", "story_segments"},
    "story_trace": {"payload"},
    "message_adapter_configs": {"config"},
}


class ExportSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    settings: bool = True
    include_api_keys: bool = False
    include_novel_files: bool = True
    personas: list[str] = Field(default_factory=list)
    worldbooks: list[str] = Field(default_factory=list)
    cards: list[str] = Field(default_factory=list)
    sessions: list[str] = Field(default_factory=list)
    browser_preferences: dict = Field(default_factory=dict)


def browser_preferences(raw):
    """Only portable reading/layout preferences, never local navigation identities."""
    if not isinstance(raw, dict) or set(raw) - {"layout"}:
        raise ValueError("阅读偏好格式无效")
    layout = raw.get("layout", {})
    if not isinstance(layout, dict):
        raise ValueError("阅读偏好格式无效")
    limits = {
        "fontSize": (12, 40),
        "lineHeight": (1, 3),
        "readingWidth": (480, 2400),
        "rightWidth": (240, 800),
    }
    result = {}
    for key, value in layout.items():
        if key in limits:
            low, high = limits[key]
            if type(value) not in (int, float) or not low <= value <= high:
                raise ValueError("阅读偏好数值无效")
        elif key == "fontFamily":
            if value not in ("sans", "serif"):
                raise ValueError("阅读字体无效")
        elif key in ("leftCollapsed", "rightCollapsed", "glass"):
            if type(value) is not bool:
                raise ValueError("布局偏好格式无效")
        else:
            raise ValueError("未知阅读偏好")
        result[key] = value
    return {"layout": result} if result else {}


def decoded(table, row):
    result = dict(row)
    for field in JSON_FIELDS.get(table, ()):
        result[field] = json.loads(result[field])
    return result


def insert(db, table, row):
    # validate_row has already checked the column names against the target
    # SQLite schema once per table, before the write transaction starts.
    fields = JSON_FIELDS.get(table, ())
    insert_row(db, table, {k: dump(v) if k in fields else v for k, v in row.items()})


def imported_session(source, library, message_ids, created):
    # User text, field names and arbitrary extension data may equal a source
    # ID. Map only references owned by the runtime, never arbitrary JSON.
    row = dict(source)
    sid = uid()
    card = library["cards"].get(source["card"]) or uid()
    row.update(id=sid, card=card, head=message_ids.get(source["head"]), revision=0, created=created)
    row["card_data"] = {**source["card_data"], "id": card, "session_id": sid}
    persona = source["persona_data"]
    if persona.get("id") in library["personas"]:
        row["persona_data"] = {**persona, "id": library["personas"][persona["id"]]}
    if (selected := source.get("cache_breakpoint_message")) in message_ids:
        row["cache_breakpoint_message"] = message_ids[selected]
    follow = source.get("cache_breakpoint_follow", {})
    if (anchor := follow.get("anchor")) in message_ids:
        row["cache_breakpoint_follow"] = {**follow, "anchor": message_ids[anchor]}
    return row


def imported_message(message, sid, message_ids, worldbook_ids):
    snapshot = copy_snapshot(message["snapshot"], message_ids)
    if REGISTRY in snapshot:
        snapshot[REGISTRY] = [{**r, "id": worldbook_ids.get(r["id"], r["id"])} for r in snapshot[REGISTRY]]
    return {
        **message,
        "id": message_ids[message["id"]],
        "session": sid,
        "parent": message_ids.get(message["parent"]),
        "snapshot": snapshot,
    }


def hashes(card):
    dependencies = card.get("dependencies", {})
    return {
        card["original"],
        *card["resources"].values(),
        *dependencies.get("scripts", {}).values(),
        *(resource["hash"] for resource in dependencies.get("resources", {}).values()),
    }


def _dataset_bytes(package: dict) -> bytes:
    """Encode one database row at a time, enforcing the exact UTF-8 limit."""
    buffer = io.BytesIO()

    def append(data: bytes) -> None:
        if buffer.tell() + len(data) > MAX_DATASET:
            raise ValueError("数据清单超过 64 MiB，请分批导出")
        buffer.write(data)

    def encode(value) -> None:
        # Only envelopes containing cursor iterators need incremental encoding.
        # Keep authored records on the standard JSON encoder, including spacing,
        # escaping, arbitrary key names and nested data.
        if isinstance(value, Iterator):
            append(b"[")
            for index, row in enumerate(value):
                if index:
                    append(b", ")
                encode(row)
            append(b"]")
        elif isinstance(value, dict) and any(isinstance(v, Iterator) for v in value.values()):
            append(b"{")
            for index, (key, field) in enumerate(value.items()):
                if index:
                    append(b", ")
                append(dump(key).encode() + b": ")
                encode(field)
            append(b"}")
        else:
            append(dump(value).encode())

    # Release storage immediately even if the recursive encoder itself
    # survives until the next garbage collection.
    with buffer:
        encode(package)
        return buffer.getvalue()


def _story_records(db, sid: str, table: str):
    # Sort only small rowids via the session index. A direct ORDER BY rowid
    # on the filtered table can materialize every large snapshot in a temp tree.
    for row in db.execute(
        f"SELECT * FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE session=?) ORDER BY rowid",
        (sid,),
    ):
        yield decoded(table, row)


def _story_history(db, sid: str):
    """Allocate package-local numbers by first use, then stream each document once."""
    references: list[int | str] = []
    numbers: dict[int, int] = {}

    def messages():
        for item in _story_records(db, sid, "messages"):
            if content := item["snapshot"].get("content"):
                document = content["document"]
                if type(document) is int:
                    if document not in numbers:
                        references.append(document)
                        numbers[document] = len(references)
                    content["document"] = numbers[document]
                else:
                    # Legacy inline snapshots own their individual documents.
                    references.append(item["id"])
                    content["document"] = len(references)
            yield item

    def documents():
        for ref in references:
            if type(ref) is int:
                yield read_document(db, sid, ref)
            else:
                row = db.execute(
                    "SELECT snapshot FROM messages WHERE id=? AND session=?", (ref, sid)
                ).fetchone()
                yield json.loads(row[0])["content"]["document"]

    return messages(), documents()


class _Export:
    """One SQLite read snapshot and the resource inventory for its ZIP."""

    def __init__(self, store, db: sqlite3.Connection, selection: ExportSelection):
        self.store, self.db, self.selection = store, db, selection
        self.blobs = set()
        self.novel_files = {}
        self.source_hashes = {}

    def pin(self, card, siblings=None):
        card["dependencies"] = self.store.card_manifest(card, siblings=siblings)
        self.blobs.update(hashes(card))
        return card

    def session(self, row):
        from tavern.advisor.transfer import export_bundle as export_advisor
        from tavern.media.transfer import export_bundle as export_media
        from tavern.novel.transfer import export_bundle as export_novel

        db, sid = self.db, row["id"]
        if db.execute(
            "SELECT 1 FROM turns WHERE session=? AND status IN ('queued','running','awaiting_review')", (sid,)
        ).fetchone():
            raise Conflict("请先完成或取消所选对话的当前回合，再导出")
        session = decoded("sessions", row)
        session.pop("empty_window_id")
        session["media_sequence"] = current_sequence(db, sid)
        session["card_data"] = self.pin(session["card_data"])
        adapter = db.execute(
            "SELECT * FROM message_adapter_configs WHERE owner_kind='story' AND owner_id=?", (sid,)
        ).fetchone()
        messages, documents = _story_history(db, sid)
        # Field order matters here. Consuming messages establishes the document
        # numbers before the documents iterator is opened.
        return {
            "session": session,
            "media": export_media(db, sid, self.blobs),
            "advisor": export_advisor(db, sid),
            "novel": export_novel(
                self.store, db, sid, self.selection.include_novel_files, self.novel_files, self.source_hashes
            ),
            "messages": messages,
            "story_trace": _story_records(db, sid, "story_trace"),
            "lore_admissions": (
                dict(item)
                for item in db.execute(
                    "SELECT message_id,anchor_id,id,ref,title,text FROM story_lore_admissions WHERE rowid IN ("
                    "SELECT a.rowid FROM messages m JOIN story_lore_admissions a ON a.message_id=m.id "
                    "WHERE m.session=?) ORDER BY rowid",
                    (sid,),
                )
            ),
            "adapter": decoded("message_adapter_configs", adapter) if adapter else None,
            "documents": documents,
        }

    def selected_rows(self, table, selected):
        # Shelf order is reverse insertion order. Sort just rowids and
        # stream the matching rows in one query, regardless of selection size.
        if table in ("worldbooks", "cards"):
            keys = f"SELECT item.rowid FROM json_each(?) ids JOIN {table} item ON item.id=ids.value"
            params = (dump(selected),)
            if self.db.execute(f"SELECT count(*) FROM ({keys})", params).fetchone()[0] != len(selected):
                raise ValueError("选中的数据已被删除，请刷新后重试")
            yield from self.db.execute(
                f"SELECT * FROM {table} WHERE rowid IN ({keys}) ORDER BY rowid DESC", params
            )
            return

        # User personas follow selection order. Stories follow creation time.
        order = "ids.key" if table == "personas" else "item.created DESC,item.rowid DESC"
        rows = self.db.execute(
            f"SELECT item.rowid FROM json_each(?) ids JOIN {table} item ON item.id=ids.value ORDER BY {order}",
            (dump(selected),),
        ).fetchall()
        if len(rows) != len(selected):
            raise ValueError("选中的数据已被删除，请刷新后重试")
        for (rowid,) in rows:
            yield self.db.execute(f"SELECT * FROM {table} WHERE rowid=?", (rowid,)).fetchone()

    def records(self, table):
        selected = list(dict.fromkeys(getattr(self.selection, table)))
        if not selected:
            return
        rows = self.selected_rows(table, selected)
        if table == "sessions":
            for row in rows:
                yield self.session(row)
        elif table == "cards":
            if self.db.execute(
                "SELECT 1 FROM card_edit_runs r JOIN card_edits e ON r.workspace=e.id "
                "WHERE r.status IN ('queued','running') AND e.card IN (SELECT value FROM json_each(?)) LIMIT 1",
                (dump(selected),),
            ).fetchone():
                raise Conflict("请等待制卡 agent 任务完成后导出")
            siblings = card_sessions(self.db, selected)
            defaults = cards_defaults(self.store, selected, db=self.db)
            personas, books = set(self.selection.personas), set(self.selection.worldbooks)
            for row in rows:
                cid = row["id"]
                card = self.pin(decoded(table, row), siblings.get(cid, ()))
                current = defaults[cid]
                if current["version"]:
                    # Defaults travel only with the personas and books packed beside them.
                    persona = current["persona_id"]
                    card["defaults"] = {
                        "persona_id": persona if persona in personas else None,
                        "worldbook_ids": [wid for wid in current["worldbook_ids"] if wid in books],
                    }
                yield card
        else:
            for row in rows:
                yield decoded(table, row)

    def dataset(self) -> bytes:
        db, selection = self.db, self.selection
        package = {
            "format": FORMAT,
            "version": PACKAGE_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "includes_api_keys": selection.settings and selection.include_api_keys,
            "settings": None,
            "personas": self.records("personas"),
            "worldbooks": self.records("worldbooks"),
            "cards": self.records("cards"),
            "sessions": self.records("sessions"),
        }
        if selection.settings:
            document = SettingsDocument.model_validate_json(
                db.execute("SELECT value FROM meta WHERE key='settings'").fetchone()[0]
            )
            raw = document.model_dump()
            if not selection.include_api_keys:
                for provider in raw["shared"]["providers"]:
                    provider["api_key"] = ""
                for name in ("exa", "tavily"):
                    raw["shared"]["web"][name]["api_key"] = ""
            package["settings"] = {
                "document": raw,
                "browser": browser_preferences(selection.browser_preferences),
            }
        return _dataset_bytes(package)


def export_package(store, selection):
    if not (
        selection.settings
        or selection.personas
        or selection.worldbooks
        or selection.cards
        or selection.sessions
    ):
        raise ValueError("请至少选择一种数据")
    with store.connection() as db:
        db.execute("BEGIN")  # Consume every cursor inside one read snapshot.
        export = _Export(store, db, selection)
        dataset = export.dataset()
    novel_files = export.novel_files
    resources = export.blobs | novel_files.keys()
    if len(resources) + 1 > MAX_FILES:
        raise ValueError("数据包文件数量超过 20000 个，请分批导出")
    unpacked = len(dataset)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("dataset.json", dataset)
        del dataset
        for digest in sorted(resources):
            if not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise ValueError("角色资源标识无效")
            path = novel_files.get(digest, store.root / "blobs" / digest)
            if not path.is_file():
                raise ValueError("角色资源缺失，无法创建完整数据包")
            # Hash exactly the bytes written to the archive. Reading the whole
            # ZIP back here used to unpack all media into memory a second time.
            checksum = hashlib.sha256()
            with path.open("rb") as source, archive.open("blobs/" + digest, "w") as target:
                while chunk := source.read(1024 * 1024):
                    unpacked += len(chunk)
                    if unpacked > MAX_UNPACKED:
                        raise ValueError("数据包解压大小超过 512 MiB，请分批导出")
                    checksum.update(chunk)
                    target.write(chunk)
                    if output.tell() > MAX_UPLOAD:
                        raise ValueError("数据包超过 256 MiB，请分批导出")
            if checksum.hexdigest() != digest:
                raise ValueError("数据包资源校验失败，文件可能已损坏")
    result = output.getvalue()
    if len(result) > MAX_UPLOAD:
        raise ValueError("数据包超过 256 MiB，请分批导出")
    return result


def validate_row(schema, table, row, required):
    if not isinstance(row, dict) or not required <= set(row):
        raise ValueError("数据包记录不完整")
    columns = schema[table]
    if set(row) - set(columns):
        raise ValueError("数据包包含不支持的字段，请更新软件")
    for key, value in row.items():
        if key in JSON_FIELDS.get(table, ()):
            if not isinstance(value, (dict, list)):
                raise ValueError("数据包状态格式无效")
        elif value is None:
            if columns[key]["notnull"]:
                raise ValueError("数据包必填字段不能为空")
        else:
            kind = columns[key]["type"]
            if (
                (kind == "TEXT" and not isinstance(value, str))
                or (kind == "INTEGER" and type(value) is not int)
                or (kind == "REAL" and (type(value) not in (int, float) or not 0 <= value < 1e12))
            ):
                raise ValueError("数据包字段类型无效")


def validate_story_sources(messages, traces=(), admissions=()):
    """Check imported immutable citations against every branch in linear tree time."""
    children = {}
    for message in messages.values():
        children.setdefault(message["parent"], []).append(message["id"])
    entered, exited, depths, rounds = {}, {}, {}, {}
    stack = [(mid, 1, False) for mid in children.get(None, [])]
    while stack:
        mid, depth, leaving = stack.pop()
        if leaving:
            exited[mid] = len(entered)
        else:
            entered[mid], depths[mid] = len(entered), depth
            message = messages[mid]
            rounds[mid] = rounds.get(message["parent"], 0) + (message["role"] == "user")
            if message["snapshot"]["story"].get("ending", {}).get("active"):
                from tavern.story.ending import MIN_ROUNDS

                if rounds[mid] - (message["role"] == "user") < MIN_ROUNDS:
                    raise ValueError("尾声节点未达到最低游玩轮数")
            stack.append((mid, depth, True))
            stack.extend((child, depth + 1, False) for child in children.get(mid, []))

    def position(source, owner, label="记忆"):
        if source not in entered or not entered[source] <= entered[owner] < exited[source]:
            raise ValueError(f"{label}来源不在所属剧情分支")
        return depths[source]

    def points(items, owner, span=None):
        for point in items:
            for ref in point["refs"]:
                first, last = position(ref["start"], owner), position(ref["end"], owner)
                if first > last or (span and not span[0] <= first <= last <= span[1]):
                    raise ValueError("交接要点的引用范围无效")

    admissions_by_reply = {}
    for record in admissions:
        owner, anchor = record["message_id"], record["anchor_id"]
        if owner not in messages or messages[owner]["role"] != "assistant":
            raise ValueError("世界书注入记录缺少所属回复")
        position(anchor, owner, "世界书注入")
        keys = admissions_by_reply.setdefault(owner, set())
        key = (anchor, record["id"])
        if key in keys:
            raise ValueError("世界书注入记录重复")
        keys.add(key)

    for mid, message in messages.items():
        state = message["snapshot"]["story"]
        for record in message["snapshot"].get("lore_injections", ()):
            position(record["anchor_id"], mid, "世界书注入")
            sources = record.get("source_ids", [])
            if not isinstance(sources, list) or not all(isinstance(source, str) for source in sources):
                raise ValueError("世界书注入来源无效")
            if record.get("manually_removed") and (
                record["anchor_id"],
                record["id"],
            ) in admissions_by_reply.get(mid, ()):
                raise ValueError("已手动移除的世界书注入与入选记录冲突")
        if not all(isinstance(value, str) for value in state.get("model_references", {}).values()):
            raise ValueError("对话模型引用无效")
        for note in state["notes"].values():
            for source in note["sources"]:
                position(source["message_id"], mid)
        through = 0
        for chapter in state["handoff"]["chapters"]:
            first, last = position(chapter["start"], mid), position(chapter["end"], mid)
            if first != through + 1 or last < first:
                raise ValueError("交接章节必须按当前分支连续覆盖")
            points(chapter["points"], mid, (first, last))
            through = last
        points(state["handoff"]["current"], mid)
    for trace in traces:
        payload = trace["payload"]
        baseline = payload.get("_context_baseline", {})
        frame = payload.get("_runtime_context", {})
        if (
            not isinstance(baseline, dict)
            or not isinstance(baseline.get("history", {}), dict)
            or not isinstance(payload.get("_history_observations", {}), dict)
            or not isinstance(frame, dict)
        ):
            raise ValueError("对话上下文记录格式无效")
        value = frame.get("value")
        if isinstance(value, dict) and "input_id" in value and not isinstance(value["input_id"], str):
            raise ValueError("对话上下文输入引用无效")
        for key in ("_story_received", "_roleplay_received"):
            if payload.get(key):
                receipt = payload[key]
                if not isinstance(receipt, dict) or not isinstance(receipt.get("input_id"), str):
                    raise ValueError("正文接收记录格式无效")
                # An intact split must locate each clean Kemini segment, even
                # for old submissions batched into one response. Whole-message
                # callbacks can remove all boundaries while retaining the audit.
                breaks = messages[trace["message_id"]]["story_segments"]["raw"]
                limit = len(breaks) + 1 if breaks else MAX_SEGMENTS
                segments = payload.get("_story_segments", {})
                if not isinstance(segments, dict) or any(
                    type(n) is not int or not 1 <= n <= limit
                    for n in (receipt.get("segment", 1), *segments.values())
                ):
                    raise ValueError("正文接收记录的段号无效")
                position(receipt["input_id"], trace["message_id"], "正文输入")
        if "_lore_anchors" in payload:
            anchors, ids = payload["_lore_anchors"], payload.get("lore_ids")
            if not (
                isinstance(anchors, dict)
                and isinstance(ids, list)
                and all(isinstance(eid, str) for eid in ids)
                and anchors.keys() <= set(ids)
                and all(isinstance(anchor, str) for anchor in anchors.values())
            ):
                raise ValueError("世界书展开来源无效")
            for anchor in anchors.values():
                position(anchor, trace["message_id"], "世界书展开")


def session_record(bundle, version):
    session = bundle["session"]
    if version >= 14:
        return session
    return {key: value for key, value in session.items() if key not in OLD_SESSION_FIELDS}


def validate_package(store, package, blobs):
    version = package.get("version")
    if package.get("format") != FORMAT or type(version) is not int or not 1 <= version <= PACKAGE_VERSION:
        raise ValueError("不支持的数据包格式或版本，请选择本软件导出的个人数据 ZIP")
    if type(package.get("includes_api_keys")) is not bool:
        raise ValueError("数据包密钥选项无效")
    if package["version"] < 4:
        # Older packages predate the worldbook library. Validation runs again on
        # import, so filling the missing list must stay idempotent.
        package.setdefault("worldbooks", [])
    for key in ("personas", "worldbooks", "cards", "sessions"):
        if not isinstance(package.get(key), list):
            raise ValueError("数据包清单无效")
    identities = set()
    novel_sources = {}
    with store.connection() as db:
        schema = {
            table: {column["name"]: dict(column) for column in db.execute(f"PRAGMA table_info({table})")}
            for table in ("personas", "story_lore_admissions", *JSON_FIELDS)
        }
        schema["sessions"].pop("empty_window_id")
        # The portable session still owns this field even though its hot counter
        # is now stored separately. validate_bundle also checks each job against it.
        schema["sessions"]["media_sequence"] = {"type": "INTEGER", "notnull": 1}

    def identity(value):
        if not isinstance(value, str) or not 1 <= len(value) <= 128 or value in identities:
            raise ValueError("数据包标识无效或重复")
        identities.add(value)

    def card(value, library=False):
        raw = {
            key: item for key, item in value.items() if key not in ("dependencies", "session_id", "defaults")
        }
        validate_row(
            schema,
            "cards",
            raw,
            {"id", "name", "original", "container", "resources", "document", "report", "permission"},
        )
        if library:
            identity(raw["id"])
        if package["version"] < 16:
            upgrade_card_record(raw)
        validate_document(raw["document"])
        if not card_view(raw["document"]).get("name") or raw["permission"] not in (0, 1):
            raise ValueError("角色卡名称或权限无效")
        dependencies = value.get("dependencies", {})
        if (
            not isinstance(raw["resources"], dict)
            or not isinstance(dependencies, dict)
            or not isinstance(dependencies.get("resources", {}), dict)
            or not isinstance(dependencies.get("scripts", {}), dict)
        ):
            raise ValueError("角色资源清单无效")
        try:
            required = hashes(value)
        except (KeyError, TypeError):
            raise ValueError("角色资源清单无效") from None
        if any(not isinstance(digest, str) or digest not in blobs for digest in required):
            raise ValueError("数据包缺少角色资源")
        if "defaults" in value:
            defaults = value["defaults"]
            books = defaults.get("worldbook_ids") if isinstance(defaults, dict) else None
            if (
                not library
                or set(defaults) != {"persona_id", "worldbook_ids"}
                or defaults["persona_id"] not in (None, *packed_personas)
                or not isinstance(books, list)
                or len(set(books)) != len(books)
                or not set(books) <= packed_worldbooks
            ):
                raise ValueError("角色卡默认项引用了数据包外的数据")

    try:
        packed_personas = {row["id"] for row in package["personas"]}
        packed_worldbooks = {row["id"] for row in package["worldbooks"]}
        preferences = package.get("settings")
        if preferences is not None:
            preferences["document"] = migrate_settings(preferences["document"]).model_dump()
            browser_preferences(preferences.get("browser", {}))
        if package["version"] < 23:
            from tavern.media.routing import upgrade_selection

            media_document = (
                SettingsDocument.model_validate(preferences["document"])
                if preferences
                else store.settings_document()
            )
            for bundle in package["sessions"]:
                session = bundle["session"]
                if "media_config" in session:
                    session["media_config"] = upgrade_selection(
                        session["media_config"], session, media_document
                    ).model_dump()
        for persona in package["personas"]:
            validate_row(schema, "personas", persona, {"id", "version", "name", "description"})
            PersonaEdit.model_validate({"name": persona["name"], "description": persona["description"]})
            identity(persona["id"])
        for book in package["worldbooks"]:
            validate_row(schema, "worldbooks", book, {"id", "name", "book", "revision", "created"})
            WorldbookEdit.model_validate({"name": book["name"], "book": book["book"]})
            if package["version"] < 16:
                upgrade_lore_purposes(book["book"])
            validate_book(book["name"], book["book"])
            identity(book["id"])
        for value in package["cards"]:
            card(value, True)
        for bundle in package["sessions"]:
            session = bundle["session"]
            if not supported_package_story(session, package["version"]):
                continue
            if package["version"] < 15:
                upgrade_package_story(bundle)
            # Older packages cannot establish whether a cleared consultation sent the opening.
            if package["version"] < 6:
                session["opening_locked"] = 1
            if type(session.get("opening_locked")) not in (bool, int) or session["opening_locked"] not in (
                0,
                1,
            ):
                raise ValueError("开场白编辑状态无效")
            from tavern.advisor.transfer import validate_bundle as validate_advisor

            if package["version"] < 27 and isinstance(bundle.get("advisor"), dict):
                options = bundle["advisor"].get("options")
                if isinstance(options, dict):
                    options.pop("recent_exchanges", None)
            validate_advisor(bundle.get("advisor"), session.get("channel_origin"))
            from tavern.novel.transfer import validate_bundle as validate_novel

            if bundle.get("novel") is not None and package["version"] < 7:
                raise ValueError("资料调查需要个人数据包格式 7 或以上")
            validate_novel(bundle.get("novel"), blobs, session.get("channel_origin"), novel_sources)
            validate_row(
                schema,
                "sessions",
                session_record(bundle, package["version"]),
                {
                    "id",
                    "card",
                    "head",
                    "persona",
                    "created",
                    "card_data",
                    "persona_data",
                },
            )
            identity(session["id"])
            card(session["card_data"])
            planning = session.get("plot_enabled", 0)
            if type(planning) not in (bool, int) or planning not in (0, 1):
                raise ValueError("剧情规划开关无效")
            if session.get("model_selection"):
                from tavern.core.model_selection import ModelSelection

                ModelSelection.model_validate(session["model_selection"]).profile(ModelProfile())
            if session.get("channel_origin") not in (None, "standard", "chatgpt"):
                raise ValueError("对话渠道无效")
            kemini = session.get("kemini", 0)
            if (
                type(kemini) not in (bool, int)
                or kemini not in (0, 1)
                or kemini
                and session.get("channel_origin") != "standard"
            ):
                raise ValueError("Kemini 实验对话标记无效")
            unicode_story = session.get("unicode_story", 0)
            if unicode_story not in (0, 1) or (unicode_story and package["version"] < 13):
                raise ValueError("Unicode 码点传输设置无效")
            if session.get("context_strategy", "new_context") not in ("new_context", "openai_compact"):
                raise ValueError("上下文模式无效")
            if (
                session.get("context_strategy") == "openai_compact"
                and session.get("channel_origin") != "chatgpt"
            ):
                raise ValueError("此渠道不能导入云端 compact 会话")
            if session.get("policy") not in (None, "automatic", "review", "directed", "evolving", "preview"):
                raise ValueError("对话更新策略无效")
            persona = session["persona_data"]
            if not isinstance(persona, dict) or (
                persona.get("id") is not None and not isinstance(persona["id"], str)
            ):
                raise ValueError("对话用户角色无效")
            messages = bundle["messages"]
            validated_documents = set()
            by_id = {}
            for message in messages:
                if package["version"] < 9:
                    message.setdefault("story_segments", {"raw": [], "display": []})
                if package["version"] < 11:
                    message.setdefault("ooc", "")
                required = {
                    "id",
                    "session",
                    "parent",
                    "role",
                    "raw",
                    "model",
                    "display",
                    "snapshot",
                    "created",
                    "auxiliary",
                    "story_segments",
                    "ooc",
                }
                validate_row(schema, "messages", message, required)
                # Without a separate field value, tags are part of the saved story
                # text. Older messages could contain identical literal markup.
                ooc = message["ooc"]
                if ooc:
                    if message["role"] != "user":
                        raise ValueError("只有用户消息可以包含场外发言")
                    model = message["model"]
                    if ooc != ooc.strip() or model != with_ooc(story_of(model, ooc), ooc):
                        raise ValueError("数据包的场外发言与模型消息不一致")
                validate_segments(message["story_segments"], message["raw"], message["display"])
                if message["story_segments"]["raw"] and message["role"] != "assistant":
                    raise ValueError("只有剧情回复可以包含多段正文")
                if not isinstance(message["auxiliary"], list):
                    raise ValueError("实验辅助记录必须是列表")
                message["auxiliary"] = [
                    AuxiliaryPart.model_validate(part).model_dump() for part in message["auxiliary"]
                ]
                identity(message["id"])
                if (
                    message["session"] != session["id"]
                    or message["role"] not in ("assistant", "user")
                    or not isinstance(message["snapshot"], dict)
                ):
                    raise ValueError("对话消息无效")
                snapshot = message["snapshot"]
                from tavern.story.state import read_story_state

                if not snapshot.get("story"):
                    raise ValueError("对话缺少 剧情状态")
                read_story_state(snapshot)
                if "ending" in snapshot["story"]:
                    from tavern.story.ending import Ending

                    if package["version"] < 30:
                        raise ValueError("旧数据包不能包含尾声资料")
                    ending = Ending.model_validate(snapshot["story"]["ending"])
                    if ending.draft and not ending.question and not ending.draft.complete():
                        raise ValueError("结局草稿不完整")
                    snapshot["story"]["ending"] = ending.model_dump()
                for key in ("state", "scopes"):
                    if not isinstance(snapshot.get(key, {}), dict):
                        raise ValueError("对话变量状态无效")
                if snapshot.get("content"):
                    if package["version"] < 16:
                        upgrade_snapshot(snapshot)
                    document = snapshot["content"]["document"]
                    # The decoder shares the same immutable version across all its owners.
                    if id(document) not in validated_documents:
                        validate_document(document)
                        validated_documents.add(id(document))
                for item in snapshot.get(REGISTRY, []):
                    if (
                        set(item) != {"id", "name", "revision", "entries"}
                        or not isinstance(item["id"], str)
                        or not isinstance(item["name"], str)
                        or type(item["revision"]) is not int
                        or not isinstance(item["entries"], list)
                        or not all(isinstance(eid, str) for eid in item["entries"])
                    ):
                        raise ValueError("对话挂载世界书记录无效")
                by_id[message["id"]] = message
            if session["head"] is not None and session["head"] not in by_id:
                raise ValueError("对话当前进度缺失")
            if (sealed := session.get("sealed_at")) is not None:
                from math import isfinite

                from tavern.story.ending import Ending

                owner = by_id.get(session["head"])
                if (
                    package["version"] < 30
                    or type(sealed) not in (float, int)
                    or not isfinite(sealed)
                    or sealed <= 0
                    or not owner
                    or owner["role"] != "assistant"
                ):
                    raise ValueError("完结时间或封存节点无效")
                ending = Ending.model_validate(owner["snapshot"]["story"].get("ending", {}))
                if not ending.active or ending.question or not ending.draft or not ending.draft.complete():
                    raise ValueError("已完结故事缺少完整作品")
            # Validate every branch in linear time, including inactive alternatives.
            done = set()
            for mid in by_id:
                seen, cursor = set(), mid
                while cursor is not None and cursor not in done:
                    if cursor in seen or cursor not in by_id:
                        raise ValueError("对话分支无效")
                    seen.add(cursor)
                    cursor = by_id[cursor]["parent"]
                done.update(seen)
            trace_keys = set()
            for trace in bundle.get("story_trace", []):
                validate_row(
                    schema,
                    "story_trace",
                    trace,
                    {"session", "message_id", "seq", "window_id", "payload"},
                )
                key = (trace["message_id"], trace["seq"])
                if (
                    trace["session"] != session["id"]
                    or trace["message_id"] not in by_id
                    or key in trace_keys
                    or not isinstance(trace["payload"], dict)
                ):
                    raise ValueError("对话上下文轨迹无效")
                trace_keys.add(key)
            admissions = bundle.get("lore_admissions", [] if package["version"] < 24 else None)
            if not isinstance(admissions, list):
                raise ValueError("世界书注入记录必须为列表")
            for record in admissions:
                validate_row(
                    schema,
                    "story_lore_admissions",
                    record,
                    {"message_id", "anchor_id", "id", "ref", "title", "text"},
                )
                if "turn" in record or (
                    record["ref"] is not None and not re.fullmatch(r"L[1-9]\d*", record["ref"])
                ):
                    raise ValueError("世界书注入记录编号或归属无效")
            validate_story_sources(by_id, bundle.get("story_trace", []), admissions)
            from tavern.media.transfer import validate_bundle as validate_media
            from tavern.story.visuals import successful_specs, validate_spec

            validate_media(bundle, by_id, blobs, identity)

            visual_records = {}
            for trace in bundle.get("story_trace", []):
                visual_records.setdefault(trace["message_id"], []).append(trace)
            for records in visual_records.values():
                specs = successful_specs(
                    row["payload"] for row in sorted(records, key=lambda row: row["seq"])
                )
                if len(specs) > 3:
                    raise ValueError("一条回复最多保存三份交互图形")
                for spec in specs:
                    if package["version"] < 10:
                        raise ValueError("交互图形需要个人数据包格式 10")
                    validate_spec(spec)
            for key, expected_type in (
                ("disabled_tools", list),
                ("tool_result_options", dict),
                ("cache_breakpoint_follow", dict),
            ):
                if key in session and not isinstance(session[key], expected_type):
                    raise ValueError("对话选项格式无效")
            follow = session.get("cache_breakpoint_follow", {})
            if (
                any(type(follow.get(k, 1)) is not int or follow.get(k, 1) < 1 for k in ("interval", "offset"))
                or (follow.get("anchor") is not None and not isinstance(follow["anchor"], str))
                or (
                    "anchor" in follow and (type(follow.get("progress")) is not int or follow["progress"] < 0)
                )
            ):
                raise ValueError("对话缓存断点跟进设置无效")
            if package["version"] < 10:
                disabled = session.setdefault("disabled_tools", [])
                if "present_ui" not in disabled:
                    disabled.append("present_ui")
            adapter = bundle.get("adapter")
            if adapter:
                validate_row(
                    schema,
                    "message_adapter_configs",
                    adapter,
                    {"owner_kind", "owner_id", "revision", "config"},
                )
                if (
                    adapter["owner_kind"] != "story"
                    or adapter["owner_id"] != session["id"]
                    or set(adapter["config"]) != {"story"}
                ):
                    raise ValueError("对话消息适配配置无效")
                adapter["config"] = {
                    "story": MessageAdapterConfig.model_validate(adapter["config"]["story"]).model_dump()
                }
    except ValidationError:
        raise ValueError("数据包包含无效设置或记录") from None
    except (KeyError, TypeError, AttributeError):
        raise ValueError("数据包记录不完整或格式无效") from None


def read_package(content, store=None):
    if len(content) > MAX_UPLOAD:
        raise ValueError("数据包超过 256 MiB，请分批导入")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
            names = [item.filename for item in infos]
            if (
                len(infos) > MAX_FILES
                or sum(item.file_size for item in infos) > MAX_UNPACKED
                or len(set(names)) != len(names)
                or "dataset.json" not in names
            ):
                raise ValueError("数据包清单无效或解压大小超过 512 MiB")
            if any(
                name != "dataset.json" and not re.fullmatch(r"blobs/[a-f0-9]{64}", name) for name in names
            ):
                raise ValueError("数据包包含不支持的文件路径")
            if archive.getinfo("dataset.json").file_size > MAX_DATASET:
                raise ValueError("数据清单过大，请分批导入")
            package = json.loads(archive.read("dataset.json"))
            blobs = {name[6:]: archive.read(name) for name in names if name.startswith("blobs/")}
            if any(hashlib.sha256(data).hexdigest() != digest for digest, data in blobs.items()):
                raise ValueError("数据包资源校验失败，文件可能已损坏")
    except (
        zipfile.BadZipFile,
        UnicodeError,
        json.JSONDecodeError,
        RuntimeError,
        NotImplementedError,
        EOFError,
        zlib.error,
    ):
        raise ValueError("无法读取数据包，请选择完整的个人数据 ZIP") from None
    if not isinstance(package, dict):
        raise ValueError("数据包清单无效")
    # Version 29 introduced package-local document numbers. Later formats
    # still need them resolved before either preview or import validates cards.
    version = package.get("version")
    if type(version) is int and 29 <= version <= PACKAGE_VERSION:
        if not isinstance(package.get("sessions"), list):
            raise ValueError("数据包对话清单无效")
        for bundle in package["sessions"]:
            unpack_history(bundle)
    if store:
        validate_package(store, package, blobs)
    return package, blobs


def preview(package):
    return {
        "created_at": package.get("created_at"),
        "includes_api_keys": bool(package.get("includes_api_keys")),
        "settings": package.get("settings") is not None,
        "personas": [{"id": row["id"], "name": row["name"]} for row in package["personas"]],
        "worldbooks": [{"id": row["id"], "name": row["name"]} for row in package["worldbooks"]],
        "cards": [{"id": row["id"], "name": row["name"]} for row in package["cards"]],
        "sessions": [
            {
                "id": item["session"]["id"],
                "name": item["session"].get("title") or "对话",
                "messages": len(item["messages"]),
            }
            for item in package["sessions"]
            if supported_package_story(item["session"], package["version"])
        ],
        "skipped_sessions": [
            item["session"].get("title") or "对话"
            for item in package["sessions"]
            if not supported_package_story(item["session"], package["version"])
        ],
    }


@contextmanager
def import_transaction(store):
    with store.bulk_write() as db:
        written = []
        try:
            yield db, written
            # Handle commit failures here too, before the connection releases
            # any write lock that SQLite still holds.
            db.commit()
        except BaseException:
            # SQLITE_FULL/IOERR can roll back and release the lock before raising.
            # Once unlocked, another writer may already own these blobs: retain
            # possible orphans rather than deleting a successful import's data.
            if db.in_transaction:
                for path in reversed(written):
                    path.unlink(missing_ok=True)
            raise


def import_package(store, package, blobs, restore_settings=False, expected_revisions=None):
    validate_package(store, package, blobs)
    library = {key: {row["id"]: uid() for row in package[key]} for key in ("personas", "worldbooks", "cards")}
    story_bundles = [
        b for b in package["sessions"] if supported_package_story(b["session"], package["version"])
    ]
    novel_source_ids = {}
    card_blobs = set().union(
        *(hashes(card) for card in [*package["cards"], *[b["session"]["card_data"] for b in story_bundles]])
    )
    for bundle in story_bundles:
        card_blobs.update(a["blob"] for a in bundle.get("media", {}).get("assets", []))
    result = {
        "personas": [],
        "worldbooks": [],
        "cards": [],
        "sessions": [],
        "settings_restored": False,
        "browser_preferences": {},
    }
    try:
        with import_transaction(store) as (db, written):
            if restore_settings:
                if not package.get("settings"):
                    raise ValueError("数据包未包含个人设置")
                if (
                    db.execute(
                        "SELECT 1 FROM turns WHERE status IN ('queued','running','awaiting_review')"
                    ).fetchone()
                    or db.execute(
                        "SELECT 1 FROM card_edit_runs WHERE status IN ('queued','running')"
                    ).fetchone()
                    or db.execute(
                        "SELECT 1 FROM advisor_runs WHERE status IN ('queued','running')"
                    ).fetchone()
                    or db.execute(
                        "SELECT 1 FROM context_operations WHERE status IN ('queued','running')"
                    ).fetchone()
                ):
                    raise Conflict("请先完成或取消运行中的任务，再恢复个人设置")
                current = SettingsDocument.model_validate_json(
                    db.execute("SELECT value FROM meta WHERE key='settings'").fetchone()[0]
                )
                if expected_revisions != current.revisions:
                    raise Conflict("个人设置已改变，请重新预览后导入")
                incoming = migrate_settings(package["settings"]["document"])
                if not package.get("includes_api_keys"):
                    # Preserve local secrets only for the exact same provider identity and endpoint.
                    keys = {(p.id, p.base_url, p.auth_mode): p.api_key for p in current.shared.providers}
                    for provider in incoming.shared.providers:
                        provider.api_key = keys.get((provider.id, provider.base_url, provider.auth_mode), "")
                    for name in ("exa", "tavily"):
                        getattr(incoming.shared.web, name).api_key = getattr(current.shared.web, name).api_key
                incoming.revisions = {scope: revision + 1 for scope, revision in current.revisions.items()}
                for _, _, profile in incoming.profiles():
                    profile.capability, profile.capability_key = "unknown", ""
                for config in (incoming.shared.advisor, incoming.story.novel_research):
                    for profile in (config.model, config.official_model):
                        if profile is not None:
                            profile.capability, profile.capability_key = "unknown", ""
                store.write_settings(db, current, incoming, restoring=True)
                result.update(
                    settings_restored=True,
                    browser_preferences=browser_preferences(package["settings"].get("browser", {})),
                )
            for digest in card_blobs:
                data = blobs[digest]
                path = store.root / "blobs" / digest
                if path.exists():
                    with path.open("rb") as file:
                        if hashlib.file_digest(file, "sha256").hexdigest() != digest:
                            raise ValueError("本地资源校验失败")
                else:
                    write_blob(path, data)
                    written.append(path)
            for persona in package["personas"]:
                row = {**persona, "id": library["personas"][persona["id"]], "version": 1}
                insert(db, "personas", row)
                result["personas"].append(row["id"])
            # The display lists show newest first, so write each group from bottom to top.
            for book in reversed(package["worldbooks"]):
                # Keep the packed revision: imported mount records compare against it.
                row = {**book, "id": library["worldbooks"][book["id"]]}
                insert(db, "worldbooks", row)
                result["worldbooks"].append(row["id"])
            for card in reversed(package["cards"]):
                row = dict(card)
                dependencies = row.pop("dependencies", {})
                defaults = row.pop("defaults", None)
                row.pop("session_id", None)
                row.update(id=library["cards"][row["id"]], revision=0, report=diagnose(row["document"]))
                insert(db, "cards", row)
                if defaults:
                    write_defaults(
                        db,
                        row["id"],
                        library["personas"].get(defaults["persona_id"]),
                        [library["worldbooks"][wid] for wid in defaults["worldbook_ids"]],
                        1,
                    )
                path = store.card_manifest_path(row)
                path.parent.mkdir(exist_ok=True)
                written.append(path)
                path.write_text(dump(dependencies), encoding="utf-8")
                result["cards"].append(row["id"])
            # One timestamp per batch lets rowid determine the order within it.
            imported_at = time.time()
            missing_adapters = []
            for bundle in reversed(story_bundles):
                source = session_record(bundle, package["version"])
                message_ids = {m["id"]: uid() for m in bundle["messages"]}
                row = imported_session(source, library, message_ids, imported_at)
                media_sequence = row.pop("media_sequence", 0)
                insert(db, "sessions", row)
                if media_sequence:
                    db.execute(
                        "INSERT INTO media_sequences(session,media_sequence) VALUES (?,?)",
                        (row["id"], media_sequence),
                    )
                documents = SnapshotDocuments(db, row["id"])
                for message in bundle["messages"]:
                    copied = imported_message(message, row["id"], message_ids, library["worldbooks"])
                    copied["snapshot"] = documents.pack(copied["snapshot"])
                    insert(db, "messages", copied)
                for trace in bundle.get("story_trace", []):
                    cloned = {
                        **trace,
                        "session": row["id"],
                        "message_id": message_ids[trace["message_id"]],
                        "payload": copy_trace(trace["payload"], message_ids, new_story=True),
                    }
                    insert(db, "story_trace", cloned)
                db.executemany(
                    "INSERT INTO story_lore_admissions(message_id,anchor_id,id,ref,title,text) VALUES (?,?,?,?,?,?)",
                    (
                        (
                            message_ids[r["message_id"]],
                            message_ids[r["anchor_id"]],
                            r["id"],
                            r["ref"],
                            r["title"],
                            r["text"],
                        )
                        for r in bundle.get("lore_admissions", [])
                    ),
                )
                adapter = bundle.get("adapter")
                from tavern.advisor.transfer import import_bundle as import_advisor

                import_advisor(db, row["id"], bundle.get("advisor"))
                from tavern.novel.transfer import import_bundle as import_novel

                import_novel(store, db, row["id"], bundle.get("novel"), blobs, written, novel_source_ids)
                from tavern.media.transfer import import_bundle as import_media

                media = bundle.get("media", {})
                if media.get("assets") or media.get("jobs"):
                    media_ids = {
                        item["id"]: uid() for table in ("assets", "jobs") for item in media.get(table, [])
                    }
                    import_media(db, row["id"], media, message_ids | media_ids)
                if adapter:
                    insert(db, "message_adapter_configs", {**adapter, "owner_id": row["id"], "revision": 0})
                else:
                    missing_adapters.append(row["id"])
                result["sessions"].append(row["id"])
            store.fill_message_adapters(db, "story", missing_adapters)
    except sqlite3.IntegrityError:
        raise ValueError("数据包记录不完整或存在冲突，未导入任何数据") from None
    for key in ("worldbooks", "cards", "sessions"):
        result[key].reverse()
    return result
