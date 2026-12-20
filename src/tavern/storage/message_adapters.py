"""Adapter preferences have their own revision, independent of in-flight story commits."""

import json
import sqlite3
from collections.abc import Collection
from functools import lru_cache
from typing import Literal

from tavern.core.channels import profile_key
from tavern.core.errors import NotFound
from tavern.core.message_adapter import MessageAdapterConfig, catalog


def _default_config(document, kind, channel=None) -> str:
    if kind == "editor":
        lane, profile = "card_author", document.shared.card_author
    else:
        lane, profile = "story", getattr(document.story, profile_key("story", channel))
    # An unconfigured official channel must not inherit the standard profile.
    adapter = profile.message_adapter if profile else MessageAdapterConfig()
    return json.dumps({lane: adapter.model_dump()}, ensure_ascii=False)


class MessageAdapters:
    def initialize_message_adapters(self):
        with self.connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS message_adapter_configs(
                owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
                config TEXT NOT NULL, PRIMARY KEY(owner_kind,owner_id))""")
            db.executescript("""CREATE TRIGGER IF NOT EXISTS adapter_story_delete AFTER DELETE ON sessions BEGIN
                DELETE FROM message_adapter_configs WHERE owner_kind='story' AND owner_id=OLD.id; END;
                CREATE TRIGGER IF NOT EXISTS adapter_editor_delete AFTER DELETE ON card_author_conversations BEGIN
                DELETE FROM message_adapter_configs WHERE owner_kind='editor' AND owner_id=OLD.id; END;""")
            self.fill_message_adapters(db, "story")
            self.fill_message_adapters(db, "editor")

            # Most owners share the same protocol defaults. Cache only within
            # this opening, and keep each existing owner's revision independent.
            @lru_cache(maxsize=8)
            def normalized(raw: str) -> str | None:
                config = json.loads(raw)
                cleaned = {
                    lane: MessageAdapterConfig.model_validate(value).model_dump()
                    for lane, value in config.items()
                }
                return json.dumps(cleaned, ensure_ascii=False) if cleaned != config else None

            changes = []
            for row in db.execute("SELECT owner_kind,owner_id,revision,config FROM message_adapter_configs"):
                if (value := normalized(row["config"])) is not None:
                    changes.append((value, row["owner_kind"], row["owner_id"], row["revision"]))
            if changes:
                db.executemany(
                    """UPDATE message_adapter_configs SET config=?,revision=revision+1
                    WHERE owner_kind=? AND owner_id=? AND revision=?""",
                    changes,
                )

    def fill_message_adapters(
        self, db: sqlite3.Connection, kind: Literal["story", "editor"], owners: Collection[str] | None = None
    ) -> None:
        """Fill only missing adapters from the saved defaults in this transaction."""
        table = "sessions" if kind == "story" else "card_author_conversations"
        if owners is None:
            missing = f"""NOT EXISTS (SELECT 1 FROM message_adapter_configs
                WHERE owner_kind=? AND owner_id={table}.id)"""
            params = (kind,)
            # Reopening an up-to-date database needs no writer or runtime settings.
            if not db.execute(f"SELECT 1 FROM {table} WHERE {missing} LIMIT 1", params).fetchone():
                return
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
        else:
            if not owners:
                return
            missing, params = "id IN (SELECT value FROM json_each(?))", (json.dumps(list(owners)),)

        document = self.settings_document(db=db)
        if kind == "editor":
            expression = "?"
            defaults = (_default_config(document, kind),)
        else:
            expression = "CASE WHEN channel_origin='chatgpt' THEN ? ELSE ? END"
            defaults = (
                _default_config(document, kind, "chatgpt"),
                _default_config(document, kind, "standard"),
            )
        db.execute(
            "INSERT OR IGNORE INTO message_adapter_configs(owner_kind,owner_id,config) "
            f"SELECT ?,id,{expression} FROM {table} WHERE {missing}",
            (kind, *defaults, *params),
        )

    def create_message_adapter(self, db, kind, owner):
        self.fill_message_adapters(db, kind, [owner])

    def message_adapter_settings(self, kind, owner):
        if kind not in ("story", "editor"):
            raise ValueError("未知消息适配设置范围")
        with self.connection() as db:
            db.execute("BEGIN")
            table = "sessions" if kind == "story" else "card_author_conversations"
            row = db.execute(
                f"SELECT channel_origin,model_selection FROM {table} WHERE id=?", (owner,)
            ).fetchone()
            if row is None:
                raise NotFound("对话不存在")
            saved = db.execute(
                "SELECT * FROM message_adapter_configs WHERE owner_kind=? AND owner_id=?", (kind, owner)
            ).fetchone()
            if saved is None:
                raise ValueError("对话消息适配设置尚未初始化")
            config = json.loads(saved["config"])
            document = self.settings_document(db=db)
        if row["channel_origin"] == "chatgpt":
            api_mode = "responses"
        else:
            profile = document.story.model if kind == "story" else document.shared.card_author
            selection = json.loads(row["model_selection"])
            api_mode = (
                profile.for_provider(selection["provider_id"]).api_mode if selection else profile.api_mode
            )
        labels = {
            "story": "游玩",
            "card_author": "制卡 agent",
        }
        return {
            "config": config,
            "revision": saved["revision"],
            "lanes": [
                {
                    "id": lane,
                    "label": labels[lane],
                    "api_mode": api_mode,
                    "types": catalog(
                        lane,
                        list(
                            dict.fromkeys(
                                [
                                    name
                                    for rules in config[lane].get("mappings", {}).values()
                                    for name in rules
                                ]
                            )
                        ),
                    ),
                }
                for lane in config
            ],
        }

    def message_adapter(self, kind, owner, lane, *, db=None):
        if db is None:
            with self.connection() as connection:
                return self.message_adapter(kind, owner, lane, db=connection)
        row = db.execute(
            "SELECT config,revision FROM message_adapter_configs WHERE owner_kind=? AND owner_id=?",
            (kind, owner),
        ).fetchone()
        if row is None:
            raise NotFound("对话消息适配设置不存在")
        config = json.loads(row["config"])
        if lane not in config:
            raise ValueError("对话不包含此模型调用链")
        return {"config": config[lane], "revision": row["revision"]}

    def save_message_adapter(self, kind, owner, expected, config):
        from tavern.storage.store import Conflict

        current = self.message_adapter_settings(kind, owner)
        if set(config) != set(current["config"]):
            raise ValueError("消息适配调用链不匹配")
        validated = {
            lane: MessageAdapterConfig.model_validate(value).model_dump() for lane, value in config.items()
        }
        with self.connection() as db:
            result = db.execute(
                """UPDATE message_adapter_configs SET config=?,revision=revision+1
                WHERE owner_kind=? AND owner_id=? AND revision=?""",
                (json.dumps(validated, ensure_ascii=False), kind, owner, expected),
            )
            if result.rowcount != 1:
                raise Conflict("消息适配设置已改变，请重新载入")
        return self.message_adapter_settings(kind, owner)

    def copy_message_adapter(self, db, kind, previous, owner):
        db.execute(
            """INSERT INTO message_adapter_configs(owner_kind,owner_id,config)
            SELECT owner_kind,?,config FROM message_adapter_configs WHERE owner_kind=? AND owner_id=?
            ON CONFLICT(owner_kind,owner_id) DO UPDATE SET config=excluded.config,revision=0""",
            (owner, kind, previous),
        )
