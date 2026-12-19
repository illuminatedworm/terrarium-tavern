"""Resume old consultations without widening their scope or guessing their recipient."""

import json
from collections.abc import Iterator

from tavern.advisor.config import SYSTEM
from tavern.advisor.context import context_identities, expanded, model_choice, recipient, runtime_config
from tavern.character.cards import card_view, is_initvar, lore_entries
from tavern.core.cache_policy import fingerprint
from tavern.core.channels import provider_channel
from tavern.core.history_refs import message_ref
from tavern.story.handoff import render_text


def resume_identities(cfg, config, *, inherited: bool, prompt, mappings) -> Iterator[str]:
    # The previous default only verifies the saved run. The active prompt always
    # drives new requests, and a custom prompt must still match in full.
    if config.system_prompt != SYSTEM:
        prompt = None
    if inherited:
        return context_identities(cfg, config, prompt=prompt)
    return context_identities(cfg, config, version=1, prompt=prompt, retired_mappings=mappings)


def verified_recipient(store, db, rid, session, options, document) -> dict | None:
    """Only label an older stopped task when its saved connection can be verified."""
    row = db.execute(
        """SELECT json_extract(f.payload,'$.model_selection') AS selection,
                  json_type(f.payload,'$.advisor_window') AS inherited,
                  json_extract(progress,'$.identity') AS identity,
                  json_extract(progress,'$.previous_default_prompt') AS prompt,
                  json_extract(progress,'$.previous_adapter_mappings') AS mappings
           FROM advisor_runs r LEFT JOIN advisor_frozen_stories f ON f.run=r.id WHERE r.id=?""",
        (rid,),
    ).fetchone()
    frozen = {**session, "model_selection": row["selection"]}
    _, selection = model_choice(frozen, options, document)
    if not selection or not any(
        p.id == selection["provider_id"] and provider_channel(p) == session["channel_origin"]
        for p in document.shared.providers
    ):
        return None
    cfg, config = runtime_config(store, frozen, options, document=document)
    identities = resume_identities(
        cfg,
        config,
        inherited=bool(row["inherited"]),
        prompt=row["prompt"],
        mappings=json.loads(row["mappings"]) if row["mappings"] else None,
    )
    return recipient(cfg) if row["identity"] in identities else None


def legacy_window(story: dict, count: int | None) -> dict:
    """Use the old frozen materials, without introducing new traces, images or plot."""
    history = story["messages"]
    # The opening was a separate group, included only if fewer than count
    # complete user/assistant exchanges were available.
    starts = [i for i, m in enumerate(history) if m["role"] == "user"]
    start = len(history) if not count else starts[-count] if len(starts) >= count else 0
    card = card_view(story["document"])
    materials = []
    for field in (
        "name",
        "description",
        "personality",
        "scenario",
        "system_prompt",
        "post_history_instructions",
        "mes_example",
    ):
        if card.get(field):
            materials.append(
                f"<story_reference field='{field}'>\n{expanded(story, card[field])}\n</story_reference>"
            )
    materials.append(
        f"<user_character>\n用户：{story['persona']}\n{story['persona_data'].get('description', '')}\n</user_character>"
    )
    for entry in lore_entries(story["document"], "narrative", read_only=True):
        if entry["enabled"] and entry.get("constant") and not is_initvar(entry):
            materials.append("<lorebook>\n" + expanded(story, entry["content"]) + "\n</lorebook>")
    materials.append("<turn_preference>\n" + story["turn_preference"] + "\n</turn_preference>")
    snapshot = story["snapshot"]
    if story["context_strategy"] != "openai_compact":
        handoff = render_text(snapshot["story"]["handoff"], history)
        if handoff:
            materials.append("<handoff>\n" + handoff + "\n</handoff>")
    anchored = {}
    for record in snapshot.get("lore_injections", ()):
        if not record.get("manually_removed"):
            anchored.setdefault(record["anchor_id"], []).append(record["content"])
    for i, message in enumerate(history[start:], start + 1):
        for body in anchored.get(message["id"], ()):
            materials.append("<lorebook>\n" + body + "\n</lorebook>")
        materials.append(
            f"<story_history ref='{message_ref(i)}' role='{message['role']}'>\n"
            + expanded(story, message.get("model", message["raw"]), message)
            + "\n</story_history>"
        )
    return {
        "messages": [{"role": "user", "message_type": "user", "content": text} for text in materials],
        "references": {},
        "recalled_lore": {},
        "recall_anchors": {},
        "parallel_tool_calls": True,
        "same_origin": False,
        "mid_system": False,
        "inline_tools": False,
        "start": start,
        "end": len(history),
        "adjusted": 0,
        "cloud_originals": False,
        "generation": fingerprint(["legacy_advisor", count]),
    }
