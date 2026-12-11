"""Keep frozen consultation reads tied to the exact story admission they used."""

import json


def removed_ids(message: dict) -> list[str]:
    # Removal always marks the anchor snapshot, even after the admission exits
    # the live window. Later snapshots can contain copies of the same marker.
    return [
        r["id"]
        for r in message["snapshot"].get("lore_injections", ())
        if r.get("manually_removed") and r["anchor_id"] == message["id"]
    ]


def bind_read_anchors(trace: list[dict], refs: dict, snapshot: dict, recalled: dict) -> None:
    """Keep provenance beside the audit result, never in its business text."""
    reads = {
        call["id"]
        for row in trace
        for call in row.get("tool_calls", ())
        if call["function"]["name"] == "read_lore_full"
    }
    if not reads:
        return
    origins = {**recalled, **{r["id"]: r["anchor_id"] for r in snapshot.get("lore_injections", ())}}
    for row in trace:
        if row.get("tool_call_id") in reads:
            anchors = {
                entry["ref"]: [origins[eid], eid]
                for entry in json.loads(row["content"]).get("entries", ())
                if (eid := refs.get(entry["ref"])) in origins
            }
            if anchors:
                row["_lore_anchors"] = anchors


def project_reads(exchanges: list[dict], removed: set[tuple[str, str]]) -> None:
    """Project the request's own decoded rows before replay or either compact path."""
    for exchange in exchanges:
        for row in exchange["trace"]:
            if not (anchors := row.pop("_lore_anchors", None)):
                continue
            excluded = {ref for ref, source in anchors.items() if tuple(source) in removed}
            if excluded:
                result = json.loads(row["content"])
                result["entries"] = [e for e in result["entries"] if e["ref"] not in excluded]
                result["notice"] = "此处已省略用户手动移除的世界书注入。"
                row["content"] = json.dumps(result, ensure_ascii=False)
