"""Immutable, session-local card revisions for story snapshots.

Only the storage boundary sees an integer at content.document. Each message keeps
its own other fields, including the reason and turn that established the revision.
Runtime readers never substitute today's shelf card for a missing frozen version.
"""

import hashlib
import json
import sqlite3

from tavern.character.cards import card_view


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def read_document(db: sqlite3.Connection, sid: str, ref: int) -> dict:
    """Resolve a single version without retaining it across streamed records."""
    row = db.execute("SELECT document FROM story_documents WHERE session=? AND ref=?", (sid, ref)).fetchone()
    if row is None:
        raise ValueError("剧情快照引用的角色文档缺失，无法恢复此版本")
    return json.loads(row[0])


class SnapshotDocuments:
    """One read snapshot or write transaction. Never share a cache across sessions."""

    def __init__(self, db: sqlite3.Connection, sid: str):
        self.db = db
        self.sid = sid
        self._loaded: dict[int, dict] = {}
        self._names: dict[int, dict] = {}
        self._saved: dict[int, tuple[dict, int]] = {}

    def save(self, document: dict) -> int:
        # A turn can save the very same object as message and before/after state.
        # Only reuse object identity inside this synchronous write, retaining the
        # object so its identity cannot be recycled during a large import.
        if saved := self._saved.get(id(document)):
            return saved[1]
        if not isinstance(document, dict):
            raise ValueError("剧情快照中的角色文档格式无效")
        raw = _encode(document)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        row = self.db.execute(
            "SELECT ref FROM story_documents WHERE session=? AND digest=?", (self.sid, digest)
        ).fetchone()
        if row is None:
            # Preserve key order for authored JSON. The caller already owns the writer lock.
            ref = self.db.execute(
                "INSERT INTO story_documents(session,ref,digest,document) "
                "SELECT ?,coalesce(max(ref),0)+1,?,? FROM story_documents WHERE session=? RETURNING ref",
                (self.sid, digest, raw, self.sid),
            ).fetchone()[0]
        else:
            ref = row[0]
        self._saved[id(document)] = (document, ref)
        return ref

    def pack(self, snapshot: dict) -> dict:
        content = snapshot.get("content")
        if not content:
            return snapshot
        return {**snapshot, "content": {**content, "document": self.save(content["document"])}}

    def encode(self, snapshot: dict) -> str:
        return _encode(self.pack(snapshot))

    def read(self, ref: int) -> dict:
        """Read-only within this operation. Head snapshots get their own mutable copy."""
        if ref not in self._loaded:
            self._loaded[ref] = read_document(self.db, self.sid, ref)
        return self._loaded[ref]

    def resolve(self, snapshot: dict) -> dict:
        content = snapshot.get("content")
        if content and type(ref := content.get("document")) is int:
            content["document"] = self.read(ref)
        return snapshot

    def decode(self, raw: str) -> dict:
        return self.resolve(json.loads(raw))

    def display(self, value: int | str, *, scripts: bool) -> dict:
        """A script frame needs its frozen assets. Other messages only need the names."""
        if isinstance(value, int):
            if scripts:
                return self.read(value)
            if value in self._names:
                return self._names[value]
            document = self.read(value)
        else:
            # Inline records can still occur while upgrading an older database.
            document = json.loads(value)
            if scripts:
                return document
        card = card_view(document)
        names = {key: card[key] for key in ("name", "nickname") if key in card}
        if isinstance(value, int):
            self._names[value] = names
            self._loaded.pop(value)
        return names


def migrate_documents(db: sqlite3.Connection) -> None:
    """Rewrite each original once, including change history, under the schema transaction."""
    for table, owner, fields in (
        ("messages", "session", ("snapshot",)),
        ("changes", "(SELECT session FROM turns WHERE id=changes.turn)", ("before_state", "after_state")),
    ):
        # Fetch one row at a time so a large book is never held once per floor.
        last = 0
        while row := db.execute(
            f"SELECT rowid,{owner},{','.join(fields)} FROM {table} WHERE rowid>? ORDER BY rowid LIMIT 1",
            (last,),
        ).fetchone():
            last, sid, *originals = row
            docs = SnapshotDocuments(db, sid)
            for field, raw in zip(fields, originals, strict=True):
                snapshot = json.loads(raw)
                document = (snapshot.get("content") or {}).get("document")
                if isinstance(document, dict):
                    db.execute(f"UPDATE {table} SET {field}=? WHERE rowid=?", (docs.encode(snapshot), last))


def pack_history(bundle: dict, *, advisor: bool = False) -> dict:
    """Self-contained document numbers, independent of SQLite and of other stories.

    The read transaction resolves a version to a single read-only object. Allocate
    its number on first use, without hashing or serializing the book at every floor.
    """
    documents: list[dict] = []
    numbers: dict[int, int] = {}

    def number(document: dict) -> int:
        if id(document) not in numbers:
            documents.append(document)
            numbers[id(document)] = len(documents)
        return numbers[id(document)]

    def pack(snapshot: dict) -> dict:
        content = snapshot.get("content")
        if not content:
            return snapshot
        return {**snapshot, "content": {**content, "document": number(content["document"])}}

    messages = [{**m, "snapshot": pack(m["snapshot"])} for m in bundle["messages"]]
    result = {**bundle, "messages": messages, "documents": documents}
    if advisor:
        result["snapshot"] = pack(bundle["snapshot"])
        result["document"] = number(bundle["document"])
    return result


def unpack_history(bundle: dict, *, advisor: bool = False) -> None:
    """Resolve only the known envelope positions. Integers in authored content stay untouched."""
    if not isinstance(bundle, dict) or not isinstance(bundle.get("messages"), list):
        raise ValueError("对话消息清单无效")
    documents = bundle.pop("documents", None)
    if not isinstance(documents, list) or not all(isinstance(d, dict) for d in documents):
        raise ValueError("对话角色文档清单无效")
    used = set()

    def lookup(ref: int) -> dict:
        if type(ref) is not int or not 1 <= ref <= len(documents):
            raise ValueError("剧情快照引用了无效的角色文档版本")
        used.add(ref)
        return documents[ref - 1]

    def unpack(snapshot: dict) -> None:
        if not isinstance(snapshot, dict):
            raise ValueError("对话消息快照无效")
        content = snapshot.get("content")
        if content is not None and not isinstance(content, dict):
            raise ValueError("对话快照设定无效")
        if content:
            content["document"] = lookup(content.get("document"))

    for message in bundle["messages"]:
        if not isinstance(message, dict):
            raise ValueError("对话消息无效")
        unpack(message.get("snapshot"))
    if advisor:
        unpack(bundle.get("snapshot"))
        bundle["document"] = lookup(bundle.get("document"))
    if len(used) != len(documents):
        raise ValueError("对话包含未被引用的角色文档版本")
