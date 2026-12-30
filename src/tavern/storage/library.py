"""Shelf and session list projections, including the actual source of each portrait."""

import json
import mimetypes
import sqlite3

from tavern.core.errors import NotFound


def _card_field(column: str, root: str, field: str) -> str:
    return f"""CASE WHEN coalesce(json_extract({column},'{root}.spec'),'')!=''
        AND json_type({column},'{root}.data')='object' THEN json_extract({column},'{root}.data.{field}')
        ELSE json_extract({column},'{root}.{field}') END"""


def _small(value: str) -> str:
    # Asset declarations can include embedded data. Store at most 4 KiB of
    # each list in the index and fall back to the complete original on overflow.
    return f"CASE WHEN length(CAST({value} AS BLOB))<=4096 THEN {value} END"


def _complete(value: str) -> str:
    return f"coalesce({_small(value)},{value})"


# The read expressions must match the schema indexes. Leave mutable session
# columns out so changing the head or revision never reindexes the frozen card.
DESCRIPTION = f"substr({_card_field('document', '$', 'description')},1,400)"
VARIABLES = "json_extract(report,'$.variables')"
CARD_ASSETS = f"json_quote({_card_field('document', '$', 'assets')})"
SESSION_ASSETS = f"json_quote({_card_field('card_data', '$.document', 'assets')})"
SESSION_NAME = "json_extract(card_data,'$.name')"
SESSION_CONTAINER = "json_extract(card_data,'$.container')"
SESSION_ORIGINAL = "json_extract(card_data,'$.original')"
SESSION_RESOURCES = "coalesce(json_extract(card_data,'$.resources'),'{}')"
CARD_IMAGE = f"container,original,resources,{_complete(CARD_ASSETS)} AS assets"
SESSION_IMAGE = (
    f"{SESSION_CONTAINER} AS container,{SESSION_ORIGINAL} AS original,"
    f"{_complete(SESSION_RESOURCES)} AS resources,{_complete(SESSION_ASSETS)} AS assets"
)


def initialize_library_indexes(db: sqlite3.Connection) -> None:
    db.execute(
        f"CREATE INDEX IF NOT EXISTS cards_shelf ON cards(id,{DESCRIPTION},{VARIABLES},{_small(CARD_ASSETS)})"
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS sessions_shelf ON sessions(id,{SESSION_NAME},{SESSION_CONTAINER},"
        f"{SESSION_ORIGINAL},{_small(SESSION_RESOURCES)},{_small(SESSION_ASSETS)})"
    )


def _image(row):
    if row["container"] == "png":
        return row["original"], "image/png"
    assets = json.loads(row["assets"] or "null")
    if not isinstance(assets, list):
        return None, None
    resources = json.loads(row["resources"] or "{}")
    for asset in assets:
        if (
            not isinstance(asset, dict)
            or asset.get("type") != "icon"
            or not isinstance(asset.get("uri"), str)
        ):
            continue
        path = asset["uri"].removeprefix("embeded://")
        mime = mimetypes.guess_type(path)[0]
        if path in resources and mime in ("image/png", "image/jpeg", "image/webp", "image/gif", "image/avif"):
            return resources[path], mime
    return None, None


def _summaries(rows):
    return [
        {key: row[key] for key in row.keys() if key not in ("container", "original", "resources", "assets")}
        | {"portrait": _image(row)[0]}
        for row in rows
    ]


def card_summaries(store):
    with store.connection() as db:
        return _summaries(
            db.execute(
                f"SELECT id,name,revision,{VARIABLES} AS variables,{DESCRIPTION} AS description,"
                f"{CARD_IMAGE} FROM cards INDEXED BY cards_shelf ORDER BY rowid DESC"
            )
        )


def session_summaries(store):
    with store.connection() as db:
        return _summaries(
            db.execute(
                "SELECT s.id,s.title,s.revision,s.persona,s.created,s.sealed_at,s.channel_origin,s.kemini,"
                f"coalesce(c.name,{SESSION_NAME}) AS name,{SESSION_IMAGE} "
                "FROM sessions s INDEXED BY sessions_shelf LEFT JOIN cards c ON c.id=s.card "
                "ORDER BY s.created DESC,s.rowid DESC"
            )
        )


def portrait(store, owner: str, *, session=False):
    query = (
        f"SELECT {SESSION_IMAGE} FROM sessions INDEXED BY sessions_shelf WHERE id=?"
        if session
        else f"SELECT {CARD_IMAGE} FROM cards INDEXED BY cards_shelf WHERE id=?"
    )
    with store.connection() as db:
        row = db.execute(query, (owner,)).fetchone()
    if row is None:
        raise NotFound("会话不存在" if session else "角色不存在")
    return _image(row)
