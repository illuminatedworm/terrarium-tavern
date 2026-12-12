"""Review only actual variables and card content; commit every turn atomically."""

import json
from collections.abc import Iterator

from tavern.character.cards import card_view
from tavern.core.json_values import same_json
from tavern.core.model_view import state_for_model
from tavern.core.update_policy import normalize_policy


def review_snapshot(snapshot, document=None):
    variables = state_for_model(snapshot.get("state", {}))
    if variables.get("stat_data") == {}:
        variables.pop("stat_data")
    card = card_view((snapshot.get("content") or {}).get("document", document or {}))
    return {
        "variables": variables,
        "script_variables": {k: v for k, v in snapshot.get("scopes", {}).items() if v},
        "character": {k: v for k, v in card.items() if k != "character_book"},
        "lorebook": card.get("character_book") or {},
    }


def review_operations(before, after, path: str = "") -> Iterator[dict]:
    """Compare fixed paths in the two snapshots, as displayed by TurnReview.

    A generic patch can move entries or remove the same array index repeatedly.
    Such paths only make sense during patch application. Its list comparison
    also treats True and 1 as equal, which can skip a required review entirely.
    """
    if before is after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key, value in before.items():
            child = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key in after:
                yield from review_operations(value, after[key], child)
            else:
                yield {"op": "remove", "path": child}
        for key, value in after.items():
            if key not in before:
                child = path + "/" + key.replace("~", "~0").replace("/", "~1")
                yield {"op": "add", "path": child, "value": value}
    elif isinstance(before, list) and isinstance(after, list):
        for index, (old, new) in enumerate(zip(before, after)):
            yield from review_operations(old, new, f"{path}/{index}")
        for index in range(len(before) - 1, len(after) - 1, -1):
            yield {"op": "remove", "path": f"{path}/{index}"}
        for index in range(len(before), len(after)):
            yield {"op": "add", "path": f"{path}/{index}", "value": after[index]}
    elif not same_json(before, after):
        yield {"op": "replace", "path": path, "value": after}


def review_changes(before, after, document=None):
    old, new = review_snapshot(before, document), review_snapshot(after, document)
    labels = {
        "variables": "剧情变量",
        "script_variables": "脚本变量",
        "character": "角色设定",
        "lorebook": "世界书",
    }
    return [
        {
            "kind": key,
            "label": label,
            "before": old[key],
            "after": new[key],
            "operations": operations,
        }
        for key, label in labels.items()
        if (operations := list(review_operations(old[key], new[key])))
    ]


def finish_turn(store, tid, session, pending, snapshot, *, draft=None):
    """Review boundary for story turns and manual edits.

    Notes, retrieval bookkeeping and schema/cache maintenance are saved with the
    turn but cannot trigger review. Pending turns still commit or reject as one
    unit; no memory or narrative is saved early while a real edit awaits review.
    """
    if normalize_policy(session["policy_effective"]) != "review":
        store.commit_turn(tid, pending)
        return
    changes = review_changes(pending["before"], snapshot, session["card_data"]["document"])
    if changes:
        pending["review_changes"] = changes
        fields = {"status": "awaiting_review", "pending": json.dumps(pending, ensure_ascii=False)}
        if draft is not None:
            fields["draft"] = draft
        store.set_turn(
            tid,
            cache_snapshot=snapshot,
            review_event={"before": pending["before"], "after": snapshot, "changes": changes},
            **fields,
        )
    else:
        store.commit_turn(tid, pending)
