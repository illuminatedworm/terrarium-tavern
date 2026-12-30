"""Branch-local model-authored memory; no extraction or summarization jobs."""

import uuid

from tavern.core.history_refs import message_positions, message_ref

# v4 uses immutable source identities and pre-turn snapshots. Earlier stories are rejected.
# v5 adds optional ending materials. v4 has no epilogue to migrate.
VERSION = 5


def new_state():
    return {
        "version": VERSION,
        "window": {"id": uuid.uuid4().hex, "number": 1, "start": 0},
        "handoff": {"chapters": [], "current": [], "revision": 0},
        "notes": {},
        "plot": {"text": "", "revision": 0},
    }


def story_state(snapshot):
    if "story" not in snapshot:
        snapshot["story"] = new_state()
    state = snapshot["story"]
    if state.get("version") == 4 and "ending" not in state:
        state["version"] = VERSION
    if state.get("version") != VERSION:
        raise ValueError(f"剧情状态格式版本 {state.get('version')} 不受支持；此对话来自旧版本，请新建对话")
    state.setdefault("plot", {"text": "", "revision": 0})
    return state


def read_story_state(snapshot):
    """Read-only nested data. Install missing top-level defaults on a shallow copy only."""
    state = snapshot.get("story")
    return story_state({"story": dict(state)}) if state is not None else {}


def note_view(note, history, *, pending_reply_id=None, positions=None):
    result = {k: note[k] for k in ("key", "content", "kind", "status", "revision")}
    sources, pending_source = [], False
    for source in note.get("sources", ()):
        mid = source["message_id"]
        if pending_reply_id is not None and mid == pending_reply_id:
            # A withdrawn draft keeps its reserved identity, but cannot become
            # readable history or authorize new references through a shared map.
            pending_source = True
            sources.append(message_ref(len(history) + 1))
        else:
            if positions is None:
                positions = message_positions(history)
            sources.append(message_ref(positions[mid]))
    result["sources"] = sources
    if pending_source:
        result["notice"] = (
            f"来源 {message_ref(len(history) + 1)} 的正文已撤回，暂不可读取或用于新的笔记引用；"
            "笔记原文与来源引用保留，请在重新交付正文后核对。"
        )
    return result


def note_search_rows(notes: dict, history: list[dict], *, pending_reply_id: str | None = None) -> list[dict]:
    """Resolve H references once per search, keeping archived notes out of the list."""
    positions = message_positions(history) if notes else {}
    rows = []
    for note in notes.values():
        if note["status"] != "active":
            continue
        row = note_view(note, history, positions=positions, pending_reply_id=pending_reply_id)
        row["text"] = row.pop("content")
        row.pop("revision")
        rows.append(row)
    return rows


def rollover_start(state, history, keep_recent):
    """First retained 0-based position; whole user/assistant exchanges stay together."""
    start = max(state["window"]["start"], len(history) - keep_recent)
    if 0 < start < len(history) and history[start]["role"] == "assistant":
        start -= 1
    return start


def rollover(state, history, handoff, keep_recent):
    """Switch after coverage checks; None keeps memory and its source revision intact."""
    start = rollover_start(state, history, keep_recent)
    if handoff is not None:
        state["handoff"] = {**handoff, "revision": state["handoff"]["revision"] + 1}
    state["window"] = {"id": uuid.uuid4().hex, "number": state["window"]["number"] + 1, "start": start}


def remap_sources(snapshot, ids):
    state = snapshot.get("story")
    if state:
        from tavern.story.handoff import remap_handoff

        remap_handoff(state["handoff"], ids)
        for ref, value in state.get("model_references", {}).items():
            state["model_references"][ref] = ids.get(value, value)
        for note in state["notes"].values():
            for source in note.get("sources", []):
                source["message_id"] = ids.get(source["message_id"], source["message_id"])
