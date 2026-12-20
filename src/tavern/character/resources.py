"""Delete card-owned files only when no surviving card or story needs them."""

import json
import re
import sqlite3
from collections.abc import Collection, Iterator
from itertools import chain


def references(card, manifest):
    blobs = {card.get("original"), *card.get("resources", {}).values()}
    blobs.update(resource.get("hash") for resource in manifest.get("resources", {}).values())
    blobs.update(manifest.get("scripts", {}).values())
    return blobs, set(manifest.get("scripts", {}))


def card_sessions(db: sqlite3.Connection, cards: Collection[str] | None = None) -> dict[str, list[str]]:
    """Group manifests in the same newest-first order as a single shelf lookup."""
    where = "" if cards is None else "WHERE card IN (SELECT value FROM json_each(?))"
    result: dict[str, list[str]] = {}
    for card, sid in db.execute(
        f"SELECT card,id FROM sessions {where} ORDER BY created DESC,rowid DESC",
        () if cards is None else (json.dumps(list(cards)),),
    ):
        result.setdefault(card, []).append(sid)
    return result


def _stored_sources(db, table, value, root, where="", params=()) -> Iterator[dict]:
    # All expressions are fixed below. A snapshot can contain three copies
    # of the same large worldbook. Only transfer the ownership fields to Python.
    paths = ",".join(
        f"'{root}.{key}'" for key in ("id", "session_id", "original", "resources", "dependencies")
    )
    for row in db.execute(f"SELECT json_extract({value},{paths}) FROM {table} {where}", params):
        identity, session, original, resources, dependencies = json.loads(row[0])
        yield {
            "id": identity,
            "session_id": session,
            "original": original,
            "resources": resources or {},
            "dependencies": dependencies or {"resources": {}, "scripts": {}},
        }


def _survivors(db) -> Iterator[dict]:
    for row in db.execute("SELECT original,resources,id FROM cards"):
        yield {**dict(row), "resources": json.loads(row["resources"])}
    yield from _stored_sources(db, "sessions", "card_data", "$", "WHERE card_data IS NOT NULL")
    for table, path in (
        ("card_author_conversations", "$.cards"),
        ("card_author_progress", "$.working.cards"),
        ("card_author_progress", "$.base.cards"),
    ):
        yield from _stored_sources(
            db, f"{table} c, json_each(c.payload,'{path}') item", "item.value", "$.source"
        )
    yield from _stored_sources(db, "card_edit_versions", "snapshot", "$.source", "WHERE snapshot IS NOT NULL")


def draft_assets(db, wid: str, cards: list[dict], ref: str | None = None) -> tuple[set, set]:
    """Collect every affected undo version before removing its database row."""
    where = "WHERE workspace=? AND snapshot IS NOT NULL" + (" AND ref=?" if ref else "")
    snapshots = _stored_sources(
        db, "card_edit_versions", "snapshot", "$.source", where, (wid, ref) if ref else (wid,)
    )
    blobs, scripts = set(), set()
    for source in chain((card["source"] for card in cards), snapshots):
        current, keys = references(source, source.get("dependencies", {}))
        blobs.update(current)
        scripts.update(keys)
    return blobs, scripts


def prune_card_assets(store, card, manifest, extra_blobs=()):
    candidates, sources = references(card, manifest)
    candidates.update(extra_blobs)
    path = store.card_manifest_path(card)
    if path.is_file():
        path.unlink()
    prune_assets(store, candidates, sources)


def prune_assets(store, candidates: set, sources: set) -> None:
    candidates.discard(None)
    if not candidates and not sources:
        return
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if candidates:
            candidates.difference_update(
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT blob FROM media_assets WHERE blob IN (SELECT value FROM json_each(?))",
                    (json.dumps(list(candidates)),),
                )
            )
        if not candidates and not sources:
            return
        checked = set()
        siblings = None
        for survivor in _survivors(db):
            # The live manifest is shared by many drafts, while each snapshot
            # owns an independent set of pinned dependencies.
            blobs, scripts = references(survivor, survivor.get("dependencies", {}))
            candidates.difference_update(blobs)
            sources.difference_update(scripts)
            if not candidates and not sources:
                return
            key = (survivor.get("session_id"), survivor.get("id"))
            if not any(key) or key in checked:
                continue
            checked.add(key)
            if siblings is None and not key[0]:
                siblings = card_sessions(db)
            related = siblings.get(key[1], ()) if siblings else ()
            manifest = store.card_manifest(survivor, siblings=related)
            blobs, scripts = references(survivor, manifest)
            candidates.difference_update(blobs)
            sources.difference_update(scripts)
            if not candidates and not sources:
                return
        blob_root = (store.root / "blobs").resolve()
        for digest in candidates:
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                continue
            blob = blob_root / digest
            if blob.resolve().parent == blob_root and blob.is_file():
                blob.unlink()
        dependency_root = (store.root / "dependencies").resolve()
        for digest in sources:
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                continue
            for name in (f"{digest}.js", f"{digest}-build.json"):
                artifact = dependency_root / name
                if artifact.resolve().parent == dependency_root and artifact.is_file():
                    artifact.unlink()
