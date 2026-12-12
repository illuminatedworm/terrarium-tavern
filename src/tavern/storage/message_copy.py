"""Message identity rewrites shared by story forks and latest-reply versions.

A fork copies a committed prefix into a new story. A content-only version (a
conversation card edit or card interaction) copies the latest reply beside the
original. Citations and replayed request traces follow the new message IDs.
"""

import copy
import json

from tavern.storage.lore_admissions import copy_reply_admissions
from tavern.story.state import remap_sources


def remap_snapshot(snapshot, ids):
    remap_sources(snapshot, ids)
    for record in snapshot.get("lore_injections", []):
        record["anchor_id"] = ids.get(record["anchor_id"], record["anchor_id"])
        if "source_ids" in record:
            record["source_ids"] = [ids.get(mid, mid) for mid in record["source_ids"]]


def copy_snapshot(snapshot: dict, ids: dict[str, str]) -> dict:
    """Copy only the parts remap_snapshot mutates. Other data stays read-only."""
    result = {**snapshot, "story": copy.deepcopy(snapshot["story"])}
    if "lore_injections" in snapshot:
        result["lore_injections"] = [dict(record) for record in snapshot["lore_injections"]]
    remap_snapshot(result, ids)
    return result


def copy_trace(payload: dict, ids: dict[str, str], *, new_story: bool) -> dict:
    """Rewrite runtime receipts only. Tool arguments, results and dialogue are immutable."""
    result = dict(payload)
    if "_lore_anchors" in payload:
        result["_lore_anchors"] = {
            eid: ids.get(anchor, anchor) for eid, anchor in payload["_lore_anchors"].items()
        }
    if new_story:
        result.pop("_novel_mail", None)  # The report copies without its source mailbox receipt.
    for key in ("_story_received", "_roleplay_received"):
        if receipt := payload.get(key):
            mid = receipt["input_id"]
            result[key] = {**receipt, "input_id": ids.get(mid, mid)}
    frame = payload.get("_runtime_context", {})
    value = frame.get("value")
    if isinstance(value, dict) and "input_id" in value:
        mid = value["input_id"]
        result["_runtime_context"] = {**frame, "value": {**value, "input_id": ids.get(mid, mid)}}

    def observations(history):
        return {ids.get(mid, mid): observed for mid, observed in history.items()}

    if "_history_observations" in payload:
        result["_history_observations"] = observations(payload["_history_observations"])
    baseline = payload.get("_context_baseline", {})
    if "history" in baseline:
        result["_context_baseline"] = {**baseline, "history": observations(baseline["history"])}
    return result


def copy_traces(db, session, ids, *, new_story):
    """Give each copied message the request trace recorded for its original."""
    for original, copied in ids.items():
        copy_reply_admissions(db, original, copied, ids)
        for row in db.execute(
            "SELECT seq,window_id,payload FROM story_trace WHERE message_id=?", (original,)
        ):
            payload = copy_trace(json.loads(row["payload"]), ids, new_story=new_story)
            db.execute(
                "INSERT INTO story_trace VALUES (?,?,?,?,?)",
                (session, copied, row["seq"], row["window_id"], json.dumps(payload, ensure_ascii=False)),
            )
