"""SQLite schema initialization and upgrades for the application database."""

import json
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from tavern.core.settings import SettingsDocument, migrate_settings
from tavern.media.routing import StoryMediaSettings, upgrade_selection
from tavern.storage.legacy_lore import upgrade_stored_lore_purposes
from tavern.storage.legacy_story import (
    discard_unsupported_stories,
    inspect_sessions,
    rename_story_tables,
    upgrade_story_records,
)
from tavern.storage.library import initialize_library_indexes
from tavern.storage.turn_events import DETAIL_BYTES

if TYPE_CHECKING:
    from tavern.storage.store import Store

StagedCleanup = Callable[["Store", sqlite3.Connection], None]

# Persistent database format; bump together with docs/guides/maintenance.md.
SCHEMA_VERSION = 52
SETTINGS_VERSIONS = range(2, 31)
# Columns added to sessions after schema 1, in introduction order. Missing ones are
# appended on open; fresh databases get the original CREATE TABLE plus these.
SESSION_COLUMNS = {
    "update_variables": "INTEGER NOT NULL DEFAULT 0",
    "plot_enabled": "INTEGER NOT NULL DEFAULT 0",
    "model_selection": "TEXT NOT NULL DEFAULT '{}'",
    "channel_origin": "TEXT",
    "context_strategy": "TEXT NOT NULL DEFAULT 'new_context'",
    "compact_auto": "INTEGER NOT NULL DEFAULT 1",
    "title": "TEXT NOT NULL DEFAULT ''",
    "disabled_tools": "TEXT NOT NULL DEFAULT '[]'",
    "tool_result_options": "TEXT NOT NULL DEFAULT '{}'",
    "cache_breakpoint_auto": "INTEGER NOT NULL DEFAULT 1",
    "cache_breakpoint_message": "TEXT",
    "cache_breakpoint_follow": "TEXT NOT NULL DEFAULT '{}'",
    # Existing conversations stay ordinary; Kemini is chosen only at creation.
    "kemini": "INTEGER NOT NULL DEFAULT 0",
    # Old stories have no durable first-request fact; never infer it from prunable logs.
    "opening_locked": "INTEGER NOT NULL DEFAULT 1",
    "unicode_story": "INTEGER NOT NULL DEFAULT 0",
    "media_config": "TEXT NOT NULL DEFAULT '"
    + StoryMediaSettings().model_dump_json().replace("'", "''")
    + "'",
    "empty_window_id": "TEXT",
    "sealed_at": "REAL",
}
MESSAGE_COLUMNS = {
    "auxiliary": "TEXT NOT NULL DEFAULT '[]'",
    "story_segments": 'TEXT NOT NULL DEFAULT \'{"raw":[],"display":[]}\'',
    # The user's out-of-character text, kept apart from the story text card scripts process.
    "ooc": "TEXT NOT NULL DEFAULT ''",
}


def add_columns(db: sqlite3.Connection, table: str, columns: dict[str, str]) -> set[str]:
    present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    missing = [name for name in columns if name not in present]
    for name in missing:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {columns[name]}")
    return set(missing)


def _schema_version(row: sqlite3.Row | tuple | None) -> int:
    if row is None or not row[0].isdigit() or not 1 <= int(row[0]) <= SCHEMA_VERSION:
        raise ValueError(f"数据库版本不受支持；需要 schema 1–{SCHEMA_VERSION}")
    return int(row[0])


def _inspect_existing(
    root: Path, path: Path, *, clearing_stories: bool
) -> tuple[str, SettingsDocument] | None:
    """Validate and back up the same read-only snapshot before any upgrade."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        has_meta = db.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone()
        row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if has_meta else None
        version = _schema_version(row)
        session_columns = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
        if version < 26 and not clearing_stories:
            inspect_sessions(db, version, session_columns, root)
        saved = db.execute("SELECT value FROM meta WHERE key='settings'").fetchone()[0]
        raw = json.loads(saved)
        # Schema 1 predates the settings document version field.
        if version > 1 and raw.get("version") not in SETTINGS_VERSIONS:
            raise ValueError("设置版本与数据库版本不一致")
        settings = migrate_settings(raw)
        needs_settings_update = settings.model_dump() != raw
        if version < SCHEMA_VERSION or needs_settings_update or set(SESSION_COLUMNS) - session_columns:
            name = f"before-upgrade-schema{version}-settings{raw.get('version', 1)}-{uuid.uuid4().hex[:12]}"
            with closing(sqlite3.connect(root / f"{name}.sqlite3")) as backup_db:
                db.backup(backup_db)
    return (saved, settings) if needs_settings_update else None


def initialize_database(store: "Store", *, clear_staged_stories: StagedCleanup | None = None) -> None:
    # Validate and back up before creating directories, tables or journal files.
    clearing = clear_staged_stories is not None
    migrated = (
        _inspect_existing(store.root, store.path, clearing_stories=clearing) if store.path.exists() else None
    )
    (store.root / "blobs").mkdir(parents=True, exist_ok=True)
    _initialize_core_tables(store, clearing_stories=clearing)
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        _migrate_card_author_storage(db)
    _initialize_feature_tables(store)

    # An interrupted upgrade reruns the idempotent steps above before advancing the version.
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        # Another startup may have finished migrating while this one initialized tables.
        row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        previous_schema = _schema_version(row) if row is not None else None
        if migrated is not None:
            saved, settings = migrated
            result = db.execute(
                "UPDATE meta SET value=? WHERE key='settings' AND value=?",
                (settings.model_dump_json(), saved),
            )
            if not result.rowcount and previous_schema != SCHEMA_VERSION:
                raise ValueError("升级期间设置已变更，请重新启动以备份并升级最新数据")
            if result.rowcount:
                # migrate_settings upgrades slot 1 even if another slot is active.
                # A stopped consultation may need that original text after switching back.
                from tavern.advisor.config import SYSTEM
                from tavern.core.cache_policy import fingerprint
                from tavern.core.settings import LEGACY_ADVISOR_PROMPT_HASHES

                old = json.loads(saved).get("shared", {}).get("advisor", {}).get("system_prompt")
                if isinstance(old, dict):
                    old = old["options"][0]["text"]
                if (
                    old
                    and fingerprint(old) in LEGACY_ADVISOR_PROMPT_HASHES
                    and settings.shared.advisor.system_prompt.options[0].text == SYSTEM
                ):
                    # Keep the earliest verification input across successive upgrades.
                    db.execute(
                        "UPDATE advisor_runs SET progress=json_insert(progress,'$.previous_default_prompt',?) WHERE progress IS NOT NULL",
                        (old,),
                    )
        if previous_schema != SCHEMA_VERSION:
            if previous_schema is not None and previous_schema < 27:
                rename_story_tables(db)
            _initialize_story_tables(db)
        if clear_staged_stories is not None:
            # Only the offline command's disposable copy takes this path.
            # All ownership tables now exist. Delete together before old
            # snapshots need to be understood or linked to their sessions.
            clear_staged_stories(store, db)
            if db.execute("SELECT 1 FROM sessions LIMIT 1").fetchone():
                raise ValueError("副本仍有剧情对话，无法继续清理")
        if previous_schema != SCHEMA_VERSION:
            if previous_schema is not None:
                _migrate_data(db, previous_schema)
                if previous_schema < 43:
                    from tavern.storage.legacy_advisor import (
                        preserve_legacy_consultations,
                        upgrade_advisor_reads,
                    )

                    preserve_legacy_consultations(
                        db, store.root, migrated[0] if previous_schema < 41 and migrated else None
                    )
                    if previous_schema < 41:
                        db.execute("""UPDATE advisor_conversations SET options=json_remove(options,'$.recent_exchanges')
                            WHERE json_type(options,'$.recent_exchanges') IS NOT NULL""")
                    else:
                        upgrade_advisor_reads(db)
                if previous_schema < 48:
                    from tavern.storage.snapshot_documents import migrate_documents

                    # Older migrations need the inline originals, so intern documents last.
                    migrate_documents(db)
                    db.execute("DROP INDEX IF EXISTS messages_session")
            # Build only after the legacy rewrites. Replacing the cursor index
            # and publishing the new schema must succeed in one transaction.
            if previous_schema is None or previous_schema < 49:
                db.execute("DROP INDEX IF EXISTS events_turn")
                db.execute(f"CREATE INDEX events_turn ON events(turn,seq,{DETAIL_BYTES})")
            initialize_library_indexes(db)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version',?)", (str(SCHEMA_VERSION),))
    store.initialize_message_adapters()


def _initialize_core_tables(store: "Store", *, clearing_stories: bool) -> None:
    with store.connection() as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS context_token_samples(
                owner TEXT NOT NULL, lane TEXT NOT NULL, sequence INTEGER NOT NULL,
                payload TEXT NOT NULL, PRIMARY KEY(owner,lane));
            CREATE TABLE IF NOT EXISTS cards(id TEXT PRIMARY KEY,
                name TEXT NOT NULL, original TEXT NOT NULL, container TEXT NOT NULL,
                resources TEXT NOT NULL, permission INTEGER NOT NULL DEFAULT 0,
                document TEXT NOT NULL, report TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, card TEXT NOT NULL,
                head TEXT, revision INTEGER NOT NULL DEFAULT 0,
                persona TEXT NOT NULL, policy TEXT, created REAL NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                cache_breakpoint_auto INTEGER NOT NULL DEFAULT 1,
                cache_breakpoint_message TEXT,
                persona_data TEXT NOT NULL DEFAULT '{}', turn_preference TEXT NOT NULL DEFAULT '',
                card_data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY, session TEXT NOT NULL,
                parent TEXT, role TEXT NOT NULL, raw TEXT NOT NULL, model TEXT NOT NULL,
                display TEXT NOT NULL, snapshot TEXT NOT NULL, created REAL NOT NULL,
                retrieval_query TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS messages_timeline ON messages(session,created);
            CREATE TABLE IF NOT EXISTS turns(id TEXT PRIMARY KEY, session TEXT NOT NULL,
                operation TEXT NOT NULL, request TEXT NOT NULL, status TEXT NOT NULL,
                draft TEXT NOT NULL DEFAULT '', error TEXT, pending TEXT,
                created REAL NOT NULL, UNIQUE(session,operation));
            CREATE INDEX IF NOT EXISTS turns_recent ON turns(session,created);
            CREATE INDEX IF NOT EXISTS turns_active ON turns(session)
                WHERE status IN ('queued','running','awaiting_review');
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                turn TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS events_input ON events(turn) WHERE kind='input_ready';
            CREATE INDEX IF NOT EXISTS events_usage ON events(turn) WHERE kind='usage';
            CREATE TABLE IF NOT EXISTS changes(id TEXT PRIMARY KEY, turn TEXT NOT NULL,
                message TEXT NOT NULL, before_state TEXT NOT NULL, after_state TEXT NOT NULL,
                reason TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS changes_turn ON changes(turn);
            CREATE TABLE IF NOT EXISTS personas(id TEXT PRIMARY KEY, version INTEGER NOT NULL,
                name TEXT NOT NULL, description TEXT NOT NULL);
        """)
        db.execute(
            "INSERT OR IGNORE INTO meta VALUES ('settings',?)", (SettingsDocument().model_dump_json(),)
        )
        db.execute("""CREATE TABLE IF NOT EXISTS context_operations (
            id TEXT PRIMARY KEY, session TEXT NOT NULL, operation TEXT NOT NULL,
            kind TEXT NOT NULL, status TEXT NOT NULL, expected_revision INTEGER NOT NULL,
            payload TEXT NOT NULL DEFAULT '{}', error TEXT, created REAL NOT NULL,
            UNIQUE(session, operation))""")
        db.execute("CREATE INDEX IF NOT EXISTS context_recent ON context_operations(session,created)")
        db.execute("""CREATE INDEX IF NOT EXISTS context_active ON context_operations(session)
            WHERE status IN ('queued','running')""")
        added = add_columns(db, "sessions", SESSION_COLUMNS)
        add_columns(db, "messages", MESSAGE_COLUMNS)
        add_columns(db, "turns", {"draft_breaks": "TEXT NOT NULL DEFAULT '[]'"})
        if not clearing_stories and "title" in added:
            db.execute("""UPDATE sessions SET title=COALESCE(
                (SELECT name FROM cards WHERE cards.id=sessions.card),
                json_extract(card_data,'$.name'), '对话')""")
        if not clearing_stories and "cache_breakpoint_follow" in added:
            for session_row in db.execute("SELECT id,head FROM sessions").fetchall():
                store._update_cache_follow(db, session_row["id"], session_row["head"], reset=True)
        db.execute("""CREATE TABLE IF NOT EXISTS sent_cache_breakpoints (
            owner TEXT NOT NULL, scope TEXT NOT NULL, identity TEXT NOT NULL,
            prefix TEXT NOT NULL, value TEXT NOT NULL,
            PRIMARY KEY(owner, scope, identity, prefix))""")
        db.execute("""CREATE TABLE IF NOT EXISTS story_cache_stats (
            session TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
            payload TEXT NOT NULL)""")


def _initialize_story_tables(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS story_documents (
        session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        ref INTEGER NOT NULL CHECK(ref>0), digest TEXT NOT NULL, document TEXT NOT NULL,
        PRIMARY KEY(session,ref), UNIQUE(session,digest))""")
    db.execute("""CREATE TABLE IF NOT EXISTS turn_previews (
        turn TEXT PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
        payload TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS story_trace (
        session TEXT NOT NULL, message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        seq INTEGER NOT NULL, window_id TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(message_id, seq))""")
    db.execute("CREATE INDEX IF NOT EXISTS story_trace_branch ON story_trace(session,message_id,seq)")
    db.execute("""CREATE TABLE IF NOT EXISTS story_progress (
        turn TEXT PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
        payload TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS story_lore_admissions (
        turn TEXT REFERENCES turns(id) ON DELETE CASCADE,
        message_id TEXT REFERENCES messages(id) ON DELETE CASCADE,
        anchor_id TEXT NOT NULL, id TEXT NOT NULL, ref TEXT, title TEXT NOT NULL, text TEXT NOT NULL,
        CHECK ((turn IS NULL) != (message_id IS NULL)),
        UNIQUE(turn,anchor_id,id), UNIQUE(message_id,anchor_id,id))""")


def _migrate_card_author_storage(db: sqlite3.Connection) -> None:
    # Schema 6 renamed Card Editor storage to Card Author. Renaming in place keeps
    # rows, triggers and conversation identities; stored lane names follow.
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for suffix in ("conversations", "progress", "messages", "traces"):
        if f"card_editor_{suffix}" in tables:
            db.execute(f"ALTER TABLE card_editor_{suffix} RENAME TO card_author_{suffix}")
    db.execute("UPDATE sent_cache_breakpoints SET scope='card_author' WHERE scope='card_editor'")
    if "message_adapter_configs" in tables:
        for row in db.execute(
            "SELECT owner_id,config FROM message_adapter_configs WHERE owner_kind='editor' "
            "AND json_type(config,'$.card_editor') IS NOT NULL"
        ).fetchall():
            config = json.loads(row["config"])
            config["card_author"] = config.pop("card_editor")
            db.execute(
                "UPDATE message_adapter_configs SET config=? WHERE owner_kind='editor' AND owner_id=?",
                (json.dumps(config, ensure_ascii=False), row["owner_id"]),
            )


def _initialize_feature_tables(store: "Store") -> None:
    # These modules import Store helpers, so load them only after Store is defined.
    from tavern.advisor.storage import initialize as initialize_advisor
    from tavern.character.card_author_store import initialize_editor_tables
    from tavern.media.storage import initialize as initialize_media
    from tavern.novel.storage import initialize as initialize_novel
    from tavern.storage.worldbooks import initialize as initialize_worldbooks

    initialize_editor_tables(store)
    initialize_advisor(store)
    initialize_novel(store)
    initialize_worldbooks(store)
    initialize_media(store)


def _migrate_data(db: sqlite3.Connection, previous_schema: int) -> None:
    if previous_schema < 47:
        # The queue claims in updated,rowid order, including manually retried jobs.
        db.execute("DROP INDEX IF EXISTS media_jobs_queue")
        # story_trace_branch also covers session-wide cleanup and export.
        db.execute("DROP INDEX IF EXISTS story_trace_session")
    if previous_schema < 47 and any(
        row[1] == "media_sequence" for row in db.execute("PRAGMA table_info(sessions)")
    ):
        db.execute("""INSERT INTO media_sequences(session,media_sequence)
            SELECT id,media_sequence FROM sessions WHERE media_sequence<>0""")
        db.execute("ALTER TABLE sessions DROP COLUMN media_sequence")
    if previous_schema < 46 and any(row[1] == "preview" for row in db.execute("PRAGMA table_info(turns)")):
        # Preserve the exact JSON, including previews of interrupted turns. The copy,
        # column removal and version change commit together without decoding the history.
        db.execute(
            "INSERT INTO turn_previews(turn,payload) SELECT id,preview FROM turns WHERE preview IS NOT NULL"
        )
        db.execute("ALTER TABLE turns DROP COLUMN preview")
    if previous_schema == 31:
        # A failed first turn may still resume with its original empty window.
        # Its saved user snapshot predates any rollover during the attempt.
        db.execute("""UPDATE sessions SET empty_window_id=(
            SELECT json_extract(p.payload,'$.user.snapshot.story.window.id')
            FROM story_cache_stats c JOIN story_progress p ON p.turn=json_extract(c.payload,'$.job')
            JOIN turns t ON t.id=p.turn
            WHERE c.session=sessions.id AND json_extract(t.request,'$.expected_revision')=sessions.revision
        ) WHERE head IS NULL""")
    if previous_schema < 26:
        discard_unsupported_stories(db, previous_schema)
    if previous_schema < 27:
        upgrade_story_records(db)
    if previous_schema < 28:
        upgrade_stored_lore_purposes(db)
    if previous_schema < 40:
        from tavern.storage.lore_admissions import upgrade_admissions

        upgrade_admissions(db)
    if previous_schema < 38:
        document = SettingsDocument.model_validate_json(
            db.execute("SELECT value FROM meta WHERE key='settings'").fetchone()[0]
        )
        for session in db.execute("SELECT id,media_config,channel_origin,model_selection FROM sessions"):
            selection = upgrade_selection(json.loads(session["media_config"]), session, document)
            db.execute(
                "UPDATE sessions SET media_config=? WHERE id=?", (selection.model_dump_json(), session["id"])
            )
    elif previous_schema == 38:
        # Imports without media settings could inherit the pre-upgrade SQL DEFAULT.
        # Match that exact default so saved story overrides and voice tables survive.
        db.execute(
            "UPDATE sessions SET media_config=? WHERE json_type(media_config,'$.voice_tables') IS NULL "
            "AND quote(media_config)=(SELECT dflt_value FROM pragma_table_info('sessions') "
            "WHERE name='media_config')",
            (StoryMediaSettings().model_dump_json(),),
        )
    if previous_schema < 16:
        from tavern.core.context_usage import retire_estimated_pressure

        # Schema 15 samples calibrated local estimates. Their identities cannot
        # be backfilled into provider observations.
        db.execute("DELETE FROM context_token_samples")
        retire_estimated_pressure(db)
    if previous_schema < 18:
        # Old investigations retain their explicit manual lifetime. The
        # format bump keeps older runtimes from ignoring the new policy.
        db.execute(
            "UPDATE novel_jobs SET config=json_set(config,'$.auto_destroy',json('false')) "
            "WHERE json_type(config,'$.auto_destroy') IS NULL"
        )
    if previous_schema < 20:
        # Opt-in capability: preserve every existing tool choice and add
        # an explicit disabled entry, rather than hiding a default override.
        rows = db.execute("SELECT id,disabled_tools FROM sessions").fetchall()
        for row in rows:
            disabled = json.loads(row["disabled_tools"])
            if "present_ui" not in disabled:
                db.execute(
                    "UPDATE sessions SET disabled_tools=? WHERE id=?",
                    (json.dumps([*disabled, "present_ui"], ensure_ascii=False), row["id"]),
                )

    if previous_schema < 41:
        db.execute("""INSERT INTO advisor_frozen_stories(run,payload)
            SELECT id,json_extract(progress,'$.story') FROM advisor_runs
            WHERE progress IS NOT NULL AND json_type(progress,'$.story')='object'""")
        db.execute("""UPDATE advisor_runs SET
            progress=json_set(json_remove(progress,'$.story'),'$.story_revision',json_extract(progress,'$.story.revision'))
            WHERE progress IS NOT NULL AND json_type(progress,'$.story')='object'""")
    elif previous_schema < 47 and any(
        row[1] == "frozen_story" for row in db.execute("PRAGMA table_info(advisor_runs)")
    ):
        db.execute("""INSERT INTO advisor_frozen_stories(run,payload)
            SELECT id,frozen_story FROM advisor_runs WHERE frozen_story IS NOT NULL""")
        db.execute("ALTER TABLE advisor_runs DROP COLUMN frozen_story")
