"""Bound derived data without deleting any story or recoverable transaction.

Plans are recomputed under SQLite's write lock before applying. Files are named
by known turn IDs and confined to runs/, never inferred from arbitrary payloads.
"""

import json
import stat
import time
from collections import defaultdict
from pathlib import Path

from tavern.storage.session_deletion import run_owner, runs_directory
from tavern.storage.store import Conflict, dump, sql_bytes
from tavern.storage.turn_events import DETAIL_BYTES, DETAIL_EVENT
from tavern.storage.turn_retry import RETRY_HEAD

# Preserve input_ready for a failed turn that the UI can still restart
# after a settings change. Rank the branch once, not once per failed turn.
_PROTECTED = f"""CASE
    WHEN t.status IN ('queued','running','awaiting_review') THEN 1
    WHEN t.status NOT IN ('error','cancelled','interrupted') THEN 0
    WHEN json_extract(t.request,'$.expected_revision')=s.revision THEN 1
    WHEN s.head IS NOT NULL AND t.rowid IN (
        SELECT rid FROM (
            SELECT rowid AS rid, row_number() OVER (PARTITION BY session ORDER BY created DESC,rowid DESC) AS n
            FROM turns
        ) WHERE n=1
    ) THEN s.head IS ({RETRY_HEAD})
    ELSE 0 END"""


def _files(root: Path):
    resolved = root.resolve()
    for path in root.rglob("*"):
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            # A download or debug archive can be published by renaming its
            # temporary file while a storage preview is enumerating it.
            continue
        if stat.S_ISREG(info.st_mode) and path.resolve().is_relative_to(resolved):
            yield path, info.st_size


def _debug_protected(db):
    protected = {
        row[0]
        for row in db.execute(
            f"SELECT t.id FROM turns t JOIN sessions s ON s.id=t.session WHERE {_PROTECTED}"
        )
    }
    protected.update(r[0] for r in db.execute("SELECT run FROM card_author_progress"))
    protected.update(
        r[0] for r in db.execute("SELECT id FROM card_edit_runs WHERE status IN ('queued','running')")
    )
    protected.update(r[0] for r in db.execute("SELECT id FROM novel_jobs WHERE status!='destroyed'"))
    protected.update(
        r[0]
        for r in db.execute(
            "SELECT id FROM advisor_runs WHERE progress IS NOT NULL OR status IN ('queued','running')"
        )
    )
    return protected


def _debug_plan(store, db, settings):
    from tavern.storage.request_debug import RequestDebugLog

    return RequestDebugLog(store.root, settings).plan(_debug_protected(db))


def clear_request_debug(store):
    """Remove failed-request evidence on demand, keeping running and recoverable owners."""
    from tavern.storage.request_debug import RequestDebugLog

    with store.connection() as db:
        # Hold the write lock so no owner leaves the protected set mid-deletion.
        db.execute("BEGIN IMMEDIATE")
        settings = store.settings_document(db=db).shared
        return RequestDebugLog(store.root, settings).clear(_debug_protected(db))


def _plan(store, db, now, settings):
    rows = db.execute(f"""SELECT t.id,t.status,t.created,({_PROTECTED}) AS protected,
        coalesce({sql_bytes("p.payload")},0) AS preview_bytes,
        {sql_bytes("t.draft")} AS draft_bytes,
        (SELECT coalesce(sum({DETAIL_BYTES}),0) FROM events WHERE turn=t.id) AS event_bytes,
        (SELECT coalesce(sum({sql_bytes("a.title")}+{sql_bytes("a.text")}),0)
         FROM story_lore_admissions a WHERE a.turn=t.id) AS admission_bytes
        FROM turns t JOIN sessions s ON s.id=t.session
        LEFT JOIN turn_previews p ON p.turn=t.id ORDER BY t.created""").fetchall()
    runs = runs_directory(store.root)
    run_groups = defaultdict(list)
    for path, size in _files(runs):
        owner = run_owner(path.relative_to(runs).parts[0])
        run_groups[owner].append((path, size))
    turns = []
    for row in rows:
        files = run_groups[row["id"]]
        size = sum(size for _, size in files)
        size += row["event_bytes"] + row["preview_bytes"] + row["admission_bytes"]
        if row["status"] == "committed":
            size += row["draft_bytes"]
        turns.append(
            {
                "id": row["id"],
                "created": row["created"],
                "protected": row["protected"],
                "bytes": size,
                "files": [path for path, _ in files],
            }
        )
    total = sum(t["bytes"] for t in turns)
    remaining, selected = total, []
    for turn in turns:
        expired = turn["created"] < now - settings.log_retention_days * 86400
        if (
            turn["bytes"]
            and not turn["protected"]
            and (expired or remaining > settings.log_max_mib * 1024**2)
        ):
            selected.append(turn)
            remaining -= turn["bytes"]
    cached = []
    for table in ("retrieval_indexes", "retrieval_vectors"):
        if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            cached.extend(
                {"table": table, "key": r["key"], "bytes": r["bytes"], "rowid": r["rowid"]}
                for r in db.execute(f"SELECT rowid,key,{sql_bytes('value')} AS bytes FROM {table}")
            )
    cache_total = sum(r["bytes"] for r in cached)
    # Collections record current references. Remove obsolete versions first;
    # current derived indexes can be rebuilt when quota requires eviction.
    references = set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='retrieval_collections'").fetchone():
        for r in db.execute(
            "SELECT keys FROM retrieval_collections WHERE session IN (SELECT id FROM sessions)"
        ):
            references.update(json.loads(r[0]))
    cache_remove, cache_remaining = [], cache_total
    for row in sorted(cached, key=lambda r: (r["key"] in references, r["rowid"])):
        if row["key"] not in references or cache_remaining > settings.retrieval_cache_max_mib * 1024**2:
            cache_remove.append(row)
            cache_remaining -= row["bytes"]
    return (
        selected,
        cache_remove,
        {
            "detail_bytes": total,
            "reclaimable_bytes": total - remaining,
            "protected_bytes": sum(t["bytes"] for t in turns if t["protected"]),
            "remaining_detail_bytes": remaining,
            "log_limit_bytes": settings.log_max_mib * 1024**2,
            "cache_bytes": cache_total,
            "reclaimable_cache_bytes": cache_total - cache_remaining,
            "turns_to_compact": len(selected),
            "cache_items_to_remove": len(cache_remove),
            "retention_days": settings.log_retention_days,
        },
    )


def storage_report(store):
    with store.connection() as db:
        db.execute("BEGIN")
        now, settings = time.time(), store.settings_document(db=db).shared
        _, _, report = _plan(store, db, now, settings)
        report.update(_debug_plan(store, db, settings)[1])
        from tavern.advisor.storage import cleanup_plan

        report.update(cleanup_plan(db, settings, now)[1])
        from tavern.novel.storage import cleanup_plan as novel_cleanup_plan

        report.update(novel_cleanup_plan(db, settings, now)[1])
    report["directories"] = {
        name: sum(size for _, size in _files(store.root / name))
        for name in ("blobs", "runs", "dependencies", "models")
    }
    report["database_bytes"] = store.path.stat().st_size
    return report


def cleanup(store, *, vacuum=False):
    from tavern.conversation.work_records import LABELS

    files = []
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM advisor_runs WHERE status IN ('queued','running')").fetchone():
            raise Conflict("请先结束参谋 agent 咨询，再清理存储")
        if db.execute("SELECT 1 FROM card_edit_runs WHERE status IN ('queued','running')").fetchone():
            raise Conflict("请先结束制卡 agent 任务，再清理存储")
        if db.execute(
            "SELECT 1 FROM turns WHERE status IN ('queued','running','awaiting_review')"
        ).fetchone():
            raise Conflict("请先结束运行或待审核回合，再清理存储")
        if db.execute("SELECT 1 FROM context_operations WHERE status IN ('queued','running')").fetchone():
            raise Conflict("请先完成或取消上下文整理，再清理存储")
        now, settings = time.time(), store.settings_document(db=db).shared
        deadline = now - settings.log_retention_days * 86400
        # Keep provider usage for conversation totals while expiring completed
        # operation diagnostics. Resumable checkpoints are never cleanup targets.
        db.execute(
            """UPDATE context_operations SET payload=json_remove(payload,'$.replay','$.head','$.source_settings')
            WHERE status='completed' AND created<? AND (json_type(payload,'$.replay') IS NOT NULL
            OR json_type(payload,'$.head') IS NOT NULL OR json_type(payload,'$.source_settings') IS NOT NULL)""",
            (deadline,),
        )
        from tavern.storage.retrieval_cleanup import prune_orphan_retrieval, remove_keys

        prune_orphan_retrieval(db)
        selected, cached, report = _plan(store, db, now, settings)
        debug_files, debug_report = _debug_plan(store, db, settings)
        files.extend(debug_files)
        report.update(debug_report)
        from tavern.advisor.storage import cleanup_plan

        advisor_remove, advisor_report = cleanup_plan(db, settings, now)
        report.update(advisor_report)
        db.executemany("DELETE FROM advisor_runs WHERE id=?", [(rid,) for rid in advisor_remove])
        from tavern.novel.storage import EXPIRED_PROGRESS
        from tavern.novel.storage import cleanup_plan as novel_cleanup_plan

        novel_remove, novel_report = novel_cleanup_plan(db, settings, now)
        report.update(novel_report)
        if novel_remove:
            ids = dump(novel_remove)
            db.execute("DELETE FROM novel_trace WHERE job IN (SELECT value FROM json_each(?))", (ids,))
            db.execute(
                "UPDATE novel_jobs SET progress=? WHERE id IN (SELECT value FROM json_each(?))",
                (EXPIRED_PROGRESS, ids),
            )
        db.execute(
            "DELETE FROM novel_events WHERE created<? AND (job IS NULL OR job IN "
            "(SELECT id FROM novel_jobs WHERE status='destroyed'))",
            (deadline,),
        )
        for turn in selected:
            db.execute("DELETE FROM story_lore_admissions WHERE turn=?", (turn["id"],))
            db.execute("DELETE FROM events WHERE turn=? AND kind IN ('text','text_reset')", (turn["id"],))
            # Only selected turns need event summaries. Project the label before
            # reading it into Python so a model request never needs to be decoded here.
            events = db.execute(
                f"""SELECT seq,kind,coalesce(json_extract(payload,'$.purpose'),'runtime') AS purpose,
                CASE WHEN kind='input_ready' THEN substr(json_extract(payload,'$.message.raw'),1,180)
                    WHEN json_type(payload,'$.message')='text' THEN substr(json_extract(payload,'$.message'),1,180)
                    WHEN json_type(payload)!='object' THEN substr(payload,1,180)
                END AS message FROM events WHERE turn=? AND {DETAIL_EVENT}""",
                (turn["id"],),
            ).fetchall()
            for event in events:
                compact = {
                    "detail_expired": True,
                    "purpose": event["purpose"],
                    "message": event["message"] or LABELS.get(event["kind"], event["kind"]),
                }
                db.execute("UPDATE events SET payload=? WHERE seq=?", (dump(compact), event["seq"]))
            db.execute("DELETE FROM turn_previews WHERE turn=?", (turn["id"],))
            db.execute("UPDATE turns SET draft='' WHERE id=? AND status='committed'", (turn["id"],))
            files.extend(turn["files"])
        if cached:
            for table in ("retrieval_indexes", "retrieval_vectors"):
                remove_keys(db, table, (row["key"] for row in cached if row["table"] == table))
        # Editing conversations and undo versions are user data. Only detailed
        # diagnostics of saved, idle workspaces are subject to log retention.
        from tavern.character.editor_activity import PUBLIC_KINDS, compact_text_events

        compacted = compact_text_events(db, after=store.compacted_editor_seq)
        placeholders = ",".join("?" for _ in PUBLIC_KINDS)
        editor_events = db.execute(
            f"""WITH runs AS MATERIALIZED (
                SELECT id,created,workspace FROM card_edit_runs INDEXED BY card_edit_runs_summary
            ) SELECT e.seq,{sql_bytes("e.payload")} AS bytes,r.created,r.workspace
            FROM card_edit_events e JOIN runs r ON r.id=e.run
            WHERE e.kind NOT IN ({placeholders})
                AND NOT (e.kind='context_stats' AND json_type(e.payload,'$.usage') IS 'object')
            ORDER BY e.seq""",
            PUBLIC_KINDS,
        ).fetchall()
        # One potentially very large draft comparison per workspace, independent
        # of how many diagnostic records that workspace accumulated.
        total = sum(e["bytes"] for e in editor_events)
        limit = settings.log_max_mib * 1024**2
        workspaces = list(
            {event["workspace"] for event in editor_events if event["created"] < deadline or total > limit}
        )
        saved = {
            row[0]
            for row in db.execute(
                """SELECT w.id FROM json_each(?) ids JOIN card_author_conversations w ON w.id=ids.value
                WHERE NOT EXISTS(SELECT 1 FROM card_author_progress p WHERE p.workspace=w.id)
                AND NOT EXISTS(SELECT 1 FROM json_each(w.payload,'$.cards') a
                WHERE COALESCE(json_extract(a.value,'$.card'), json_extract(a.value,'$.worldbook')) IS NULL
                OR json_extract(a.value,'$.document') IS NOT json_extract(a.value,'$.base_document'))""",
                (dump(workspaces),),
            )
        }
        remove = []
        for event in editor_events:
            if event["workspace"] in saved and (event["created"] < deadline or total > limit):
                remove.append(event["seq"])
                total -= event["bytes"]
        if remove:
            db.execute(
                "DELETE FROM card_edit_events WHERE seq IN (SELECT value FROM json_each(?))", (dump(remove),)
            )
            # Removed diagnostics may have separated two text groups. Recheck
            # those boundaries next time, just as on a fresh application start.
            compacted = 0
    # Publish only after commit. This hint never decides what may be deleted.
    store.compacted_editor_seq = compacted
    runs = runs_directory(store.root)
    for path in files:
        if path.resolve().is_relative_to(runs) and not path.is_symlink():
            path.unlink(missing_ok=True)
    # Empty run directories are disposable; no recursive deletion is required.
    if runs.exists():
        for path in sorted(runs.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if path.is_dir() and not path.is_symlink() and path.resolve().is_relative_to(runs):
                try:
                    path.rmdir()
                except OSError:
                    pass
    if vacuum:
        with store.connection() as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("VACUUM")
            # VACUUM itself can fill a WAL the size of the database. The app
            # now keeps an idle connection open until shutdown.
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return report
