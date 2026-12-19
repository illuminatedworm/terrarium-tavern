"""Preserve the scope and verification inputs of stopped pre-window consultations."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from tavern.core.message_adapter import RETIRED_ADVISOR_MAPPINGS


def upgrade_advisor_reads(db: sqlite3.Connection) -> None:
    """Backfill pre-43 read receipts from their original committed message versions."""
    from tavern.advisor.lore import bind_read_anchors
    from tavern.story.content import lore_references

    # A deleted admission still has its original ID and anchor in the snapshot.
    # Never match by body text, which can be identical across different entries.
    rows = db.execute(
        """SELECT e.seq,e.trace,m.snapshot,m.session FROM advisor_exchanges e
           JOIN messages m ON m.id=e.story_head AND m.session=e.session
           WHERE instr(e.trace,'"read_lore_full"')>0 AND json_array_length(m.snapshot,'$.lore_injections')>0"""
    )
    for row in rows:
        snapshot = json.loads(row["snapshot"])
        refs = snapshot["story"].get("lore_references", {})
        if {r["id"] for r in snapshot["lore_injections"]}.difference(refs.values()):
            # Early snapshots may not have allocated the L handles yet.
            document = (snapshot.get("content") or {}).get("document") or json.loads(
                db.execute(
                    "SELECT json_extract(card_data,'$.document') FROM sessions WHERE id=?", (row["session"],)
                ).fetchone()[0]
            )
            refs = lore_references(document, snapshot["story"])
        trace = json.loads(row["trace"])
        bind_read_anchors(trace, refs, snapshot, {})
        if any("_lore_anchors" in item for item in trace):
            db.execute(
                "UPDATE advisor_exchanges SET trace=? WHERE seq=?",
                (json.dumps(trace, ensure_ascii=False), row["seq"]),
            )


def preserve_legacy_consultations(db: sqlite3.Connection, root: Path, old_settings: str | None) -> None:
    runs = {
        row["id"]: row
        for row in db.execute(
            """SELECT r.id,r.session,s.channel_origin,json_extract(r.progress,'$.identity') AS identity
               FROM advisor_runs r JOIN sessions s ON s.id=r.session
               LEFT JOIN advisor_frozen_stories f ON f.run=r.id
               WHERE r.progress IS NOT NULL AND json_type(f.payload,'$.advisor_window') IS NULL"""
        )
    }
    if not runs:
        return

    def story_ranges(source):
        return dict(
            source.execute(
                "SELECT session,json_extract(options,'$.recent_exchanges') FROM advisor_conversations "
                "WHERE json_type(options,'$.recent_exchanges')='integer'"
            )
        )

    def preserve(settings, selected, ranges):
        advisor = json.loads(settings).get("shared", {}).get("advisor", {})
        # A per-story zero explicitly excluded history. Copy the effective setting
        # onto this request only, before removing the old conversation option.
        db.executemany(
            "UPDATE advisor_runs SET request=json_set(request,'$.legacy_recent_exchanges',?) WHERE id=?",
            [(ranges.get(runs[rid]["session"], advisor.get("recent_exchanges", 6)), rid) for rid in selected],
        )
        for key, channel in (("model", "standard"), ("official_model", "chatgpt")):
            adapter = (advisor.get(key) or {}).get("message_adapter", {})
            retired = {}
            for api, rules in adapter.get("mappings", {}).items():
                removed = {
                    name: rule
                    for name, rule in rules.items()
                    if (name.split(":")[1] if name.startswith("compat:") else name)
                    in RETIRED_ADVISOR_MAPPINGS
                }
                if removed:
                    retired[api] = removed
            if retired:
                db.executemany(
                    "UPDATE advisor_runs SET progress=json_set(progress,'$.previous_adapter_mappings',json(?)) WHERE id=?",
                    [
                        (json.dumps(retired), rid)
                        for rid in selected
                        if runs[rid]["channel_origin"] == channel
                    ],
                )

    if old_settings is not None:
        preserve(old_settings, runs, story_ranges(db))
        return
    # Schemas 41/42 discarded the old range. If there is no matching backup,
    # report the unknown scope and never expand it to the entire story.
    db.executemany(
        "UPDATE advisor_runs SET request=json_set(request,'$.legacy_recent_exchanges',NULL) WHERE id=?",
        [(rid,) for rid in runs],
    )
    for path in sorted(
        root.glob("before-upgrade-schema*-settings*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True
    ):
        version = path.name.removeprefix("before-upgrade-schema").partition("-settings")[0]
        if not version.isdigit() or not 4 <= int(version) < 41:
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as backup:
                matched = [
                    rid
                    for rid, sid, identity in backup.execute(
                        "SELECT id,session,json_extract(progress,'$.identity') FROM advisor_runs "
                        "WHERE id IN (SELECT value FROM json_each(?)) AND progress IS NOT NULL",
                        (json.dumps(list(runs)),),
                    )
                    if runs[rid]["session"] == sid and runs[rid]["identity"] == identity
                ]
                if matched:
                    saved = backup.execute("SELECT value FROM meta WHERE key='settings'").fetchone()[0]
                    ranges = story_ranges(backup)
        except sqlite3.DatabaseError:
            # An unreadable historical backup is not proof of identity. Resume
            # still verifies the full original hash before accepting any work.
            continue
        if matched:
            preserve(saved, matched, ranges)
        for rid in matched:
            del runs[rid]
        if not runs:
            break
