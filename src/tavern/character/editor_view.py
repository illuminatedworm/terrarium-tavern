"""Read-only projection for the Card Author workspace in the browser."""

import json
import sqlite3

from tavern.core.json_values import same_json


def reader_cards(cards):
    for card in cards:
        # The form edits document, and reviews against base_document.
        # Source metadata is still needed for portraits, resources and export.
        card["source"].pop("document", None)
        if same_json(card["base_document"], card["document"]):
            del card["base_document"]


def reader_runs(db: sqlite3.Connection, wid: str, pending: dict | None) -> list[dict]:
    # The chronological index would visit each full request/response to
    # retrieve status and error. Sort only the small covering index instead.
    rows = [
        dict(row)
        for row in db.execute(
            "SELECT id,status,error FROM card_edit_runs INDEXED BY card_edit_runs_summary "
            "WHERE workspace=? ORDER BY created,rowid",
            (wid,),
        )
    ]
    if pending:
        for row in rows:
            if row["id"] == pending["run"]:
                request = json.loads(
                    db.execute("SELECT request FROM card_edit_runs WHERE id=?", (row["id"],)).fetchone()[0]
                )
                row["request"] = {
                    key: request[key] for key in ("target_refs", "skill", "persona_access") if key in request
                }
                break
    return rows
