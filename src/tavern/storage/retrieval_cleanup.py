"""Remove deleted-session index references without evicting shared live indexes."""

import json
import sqlite3
from collections.abc import Iterable
from itertools import batched
from typing import Literal


def remove_keys(
    db: sqlite3.Connection, table: Literal["retrieval_indexes", "retrieval_vectors"], keys: Iterable[str]
) -> int:
    """Bound the JSON parameter even when many large collections expire at once."""
    return sum(
        db.execute(
            f"DELETE FROM {table} WHERE key IN (SELECT value FROM json_each(?))", (json.dumps(batch),)
        ).rowcount
        for batch in batched(keys, 2048)
    )


def prune_orphan_retrieval(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    result = {"collections": 0, "indexes": 0, "vectors": 0}
    if "retrieval_collections" not in tables:
        return result
    dead = db.execute(
        "SELECT session,keys FROM retrieval_collections WHERE session NOT IN (SELECT id FROM sessions)"
    ).fetchall()
    if not dead:
        return result
    orphan_keys = set()
    for _, keys in dead:
        orphan_keys.update(json.loads(keys))
    # Retain only candidates from the deleted stories. A surviving fork can
    # account for all of them without reading the rest of the library.
    if orphan_keys:
        for row in db.execute(
            "SELECT keys FROM retrieval_collections WHERE session IN (SELECT id FROM sessions)"
        ):
            orphan_keys.difference_update(json.loads(row[0]))
            if not orphan_keys:
                break
    for table, label in (("retrieval_indexes", "indexes"), ("retrieval_vectors", "vectors")):
        if table in tables:
            result[label] = remove_keys(db, table, orphan_keys)
    result["collections"] = db.execute(
        "DELETE FROM retrieval_collections WHERE session IN (SELECT value FROM json_each(?))",
        (json.dumps([sid for sid, _ in dead]),),
    ).rowcount
    return result
