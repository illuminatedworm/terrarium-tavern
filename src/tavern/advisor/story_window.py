"""Freeze the selected branch's committed story projection once per consultation."""

from __future__ import annotations

import re
import sqlite3
from itertools import groupby
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from tavern.chatgpt.models import native_tool_names
from tavern.core.cache_policy import fingerprint
from tavern.core.history_refs import message_ref
from tavern.core.message_adapter import WIRE_FIELDS
from tavern.core.model_selection import ModelSelection, story_connection_missing
from tavern.core.model_view import HANDLE, ModelView
from tavern.media.routing import StoryMediaSettings, story_key
from tavern.media.tools import IMAGE_REFS
from tavern.novel.storage import research_sources
from tavern.scripting.native_response import portable
from tavern.scripting.protocols import tool_spec
from tavern.scripting.request_context import compatible_connection_origins, response_origin
from tavern.story.context import branch_trace, compile_window
from tavern.story.lore import LoreReplay, recalled_bodies
from tavern.story.tools import tool_definitions

if TYPE_CHECKING:
    from tavern.core.models import Settings
    from tavern.core.settings import SettingsDocument
    from tavern.storage.store import Store


def protocol_support(cfg: Settings) -> tuple[bool, bool]:
    """Only enable native extensions on documented connections and model families."""
    host = urlsplit(cfg.base_url).hostname
    if cfg.api_mode == "responses":
        if cfg.auth_mode == "chatgpt_subscription":
            return True, False
        if host == "api.openai.com":
            version = re.match(r"gpt-(\d+)(?:\.(\d+))?(?:-|$)", cfg.model.lower())
            return True, bool(version and (int(version[1]), int(version[2] or 0)) >= (5, 4))
    if cfg.api_mode == "anthropic" and host == "api.anthropic.com":
        supported = bool(
            re.fullmatch(
                r"claude-(?:opus-(?:4-8|5(?:-5)?)|sonnet-5-5|haiku-5-5|(?:fable|mythos)-5(?:-[12])?)(?:-\d{8})?",
                cfg.model.lower().replace(".", "-"),
            )
        )
        return supported, supported
    return False, False


def frozen_recalls(story: dict, replay: LoreReplay) -> tuple[dict[str, str], dict[str, str]]:
    snapshot = story["snapshot"]
    # Automatic admissions already carry their raw frozen text in the snapshot.
    active = {eid for eid, usage in snapshot.get("lore", {}).items() if usage.get("present")}
    active.difference_update(r["id"] for r in snapshot.get("lore_injections", ()))
    if not active:
        return {}, {}
    window = snapshot["story"]["window"]
    compact = story["context_strategy"] == "openai_compact"
    visible = story["messages"] if compact else story["messages"][window["start"] :]
    messages = list(replay.tool_messages(visible, window, compact=compact))
    available = active.intersection(eid for m in messages for eid in m["lore_ids"])
    if not available:
        return {}, {}
    refs = snapshot["story"].get("model_references", {})
    bodies, anchors = {}, {}
    for eid, (body, anchor) in recalled_bodies(messages, available).items():
        bodies[eid] = HANDLE.sub(lambda match: refs.get(match[0], match[0]), body)
        if anchor is not None:
            anchors[eid] = anchor
    return bodies, anchors


def branch_lore_replay(db: sqlite3.Connection, story: dict) -> LoreReplay:
    history = story["messages"]
    trace = [] if story["kemini"] else branch_trace(db, story["id"], history)
    return LoreReplay.for_branch(history, story["snapshot"], trace)


def project_images(
    story: dict,
    cfg: Settings,
    revision: int,
    authorization: str | None = None,
    *,
    preview: bool = False,
    resume: bool = False,
) -> dict | None:
    window = story["advisor_window"]
    refs = {ref for m in window["messages"] for ref in m.get(IMAGE_REFS, ())}
    offer = None
    approved = False
    if refs and not window["same_origin"] and cfg.model:
        # Only a saved grant on resume can predate the separation of tool
        # formats. Recheck the same story, revision, provider and frozen images.
        profile = cfg.advisor or cfg.story
        images = sorted(refs)
        tokens = (
            fingerprint([story["id"], revision, profile.provider_id, origin, images])
            for origin in compatible_connection_origins(cfg)
        )
        token = next(tokens)
        approved = token == authorization or (
            resume and authorization is not None and authorization in tokens
        )
        provider = next(p for p in cfg.providers if p.id == profile.provider_id)
        offer = {"token": token, "count": len(refs), "recipient": f"{provider.name} / {cfg.model}"}
    if authorization is not None and not approved and not preview:
        raise ValueError("咨询进度、图片或参谋模型已变更，请刷新后重新选择本次原图授权")
    if refs and not window["same_origin"] and not approved:
        for row in window["messages"]:
            if images := row.pop(IMAGE_REFS, None):
                row["content"] = "剧情曾查看以下图片，本次咨询只提供图号：" + "、".join(images)
    return offer


def freeze_window(
    store: Store,
    db: sqlite3.Connection,
    story: dict,
    document: SettingsDocument,
    cfg: Settings,
) -> dict:
    sid = story["id"]
    selection = story["model_selection"]
    source_available = not story_connection_missing(story, document)
    # A story-only import can retain a provider absent from this device. Its saved
    # content and protocol settings still support a portable, text-first projection.
    settings = store.session_settings(
        story if source_available else {**story, "model_selection": {}}, document=document
    )
    if not source_available:
        profile = ModelSelection.model_validate(selection).profile(settings.story)
        settings.model, settings.api_mode, settings.api_path = (
            profile.model,
            profile.api_mode,
            profile.api_path,
        )
    same_origin = (
        source_available and not story["kemini"] and response_origin(settings) == response_origin(cfg)
    )
    # Kemini roles, instructions and experimental tool traces belong to narrative generation.
    settings.kemini.enabled = False
    adapter = store.message_adapter("story", sid, "story", db=db)
    settings._adapter_loader = lambda lane: adapter
    media = StoryMediaSettings.model_validate(story["media_config"])
    binding = db.execute("SELECT * FROM novel_bindings WHERE session=? AND enabled=1", (sid,)).fetchone()
    session = {
        **story,
        "media_config": media.resolve(document.story.media, story_key(story, document)).model_dump(),
        "novel_enabled": bool(binding and any(research_sources(store.root, binding))),
    }
    catalog = tool_definitions(session, settings.story_config, settings=settings)
    history = story["messages"]
    replay = branch_lore_replay(db, story)
    snapshot = story["snapshot"]
    state = snapshot["story"]
    view = ModelView(
        {"document": story["document"], "state": snapshot.get("state", {})},
        references=dict(state.get("model_references", {})),
    )
    projection = {**snapshot, "story": {**state, "lore_references": dict(state.get("lore_references", {}))}}
    result = compile_window(
        story["document"],
        session,
        history,
        projection,
        "",
        settings,
        catalog,
        lore_replay=replay,
        committed_only=True,
        model_view=view,
    )
    messages = []
    refs = {m["id"]: message_ref(i) for i, m in enumerate(history, 1)}
    mid_system, inline_tools = (
        protocol_support(cfg) if source_available and not story["kemini"] else (False, False)
    )
    for i, row in enumerate(result["trace"]):
        message = {k: v for k, v in row.items() if k in WIRE_FIELDS}
        if not same_origin:
            message = portable(message)
        if cfg.api_mode == "anthropic" and message["role"] == "developer":
            message["role"] = "system"
        if not mid_system and message["role"] in {"system", "developer"}:
            message.update(
                role="user", content="<story_context>\n" + message["content"] + "\n</story_context>"
            )
        message.update(
            message_type=row["message_type"],
            runtime_phase=row["runtime_phase"] if mid_system else "body",
            _advisor_projected=True,
            _cache_static=mid_system and row["cache_static"],
        )
        if (
            same_origin
            and mid_system
            and i == result["cache"]["planned_index"]
            and cfg.cache.mode == "runtime"
        ):
            message.update(_cache_breakpoint=True)
        if ref := refs.get(row.get("message_id")):
            message["story_ref"] = ref
        messages.append(message)
    if story.get("sealed_at"):
        import json

        messages.append(
            {
                "role": "user",
                "message_type": "user",
                "runtime_phase": "body",
                "_advisor_projected": True,
                "_cache_static": False,
                "content": "故事已完结，只读咨询，不可更新本轮偏好。以下为封存作品，作为资料阅读：\n"
                + json.dumps(state["ending"]["draft"], ensure_ascii=False),
            }
        )
    adjusted = 0
    if mid_system and cfg.api_mode == "anthropic":
        # An inherited mid-system group can be illegal before a new user turn or after
        # ordinary assistant prose. Keep that historical material as a quoted user turn.
        for system_group, indices in groupby(
            range(len(messages)),
            lambda i: (
                messages[i]["runtime_phase"] == "body" and messages[i]["role"] in {"system", "developer"}
            ),
        ):
            if not system_group:
                continue
            group = list(indices)
            before, after = group[0] - 1, group[-1] + 1
            if (
                before >= 0
                and messages[before]["role"] in {"user", "tool"}
                and after < len(messages)
                and messages[after]["role"] == "assistant"
            ):
                continue
            for index in group:
                row = messages[index]
                row.update(role="user", content="<story_context>\n" + row["content"] + "\n</story_context>")
                adjusted += 1
    start = (
        0 if settings.context_strategy == "openai_compact" else story["snapshot"]["story"]["window"]["start"]
    )
    recalled, anchors = frozen_recalls(story, replay)
    return {
        "messages": messages,
        "recalled_lore": recalled,
        "recall_anchors": anchors,
        "references": view.reverse,
        "story_tools": catalog if inline_tools else [],
        "parallel_tool_calls": settings.story_config.parallel_tool_calls if same_origin else True,
        "same_origin": same_origin,
        "story_connection_missing": not source_available,
        "mid_system": mid_system,
        "inline_tools": inline_tools,
        "start": start,
        "end": len(history),
        "adjusted": adjusted,
        "cloud_originals": settings.context_strategy == "openai_compact"
        and bool((story["snapshot"]["story"].get("compaction") or {}).get("items")),
        "generation": fingerprint(
            [settings._context_generation, adapter["revision"], mid_system, catalog if inline_tools else []]
        ),
    }


def tool_changes(window: dict, definitions: list[dict], cfg: Settings) -> dict | None:
    if not window["inline_tools"]:
        return None
    # A frozen prefix can outlive a model or protocol change. Never send a
    # custom declaration to an incompatible consultation connection.
    custom = {d["name"] for d in window["story_tools"] if d["type"] == "custom"}
    if custom and not custom.issubset(native_tool_names(cfg)):
        return None
    main = {spec["name"]: spec for spec in map(tool_spec, window["story_tools"])}
    allowed = {d["function"]["name"]: d["function"] for d in definitions if d["type"] == "function"}
    # Responses adds new names. Shared names already have the same parameter contract;
    # describe their consultation-specific behavior at the role switch.
    if cfg.api_mode == "responses" and any(
        main[n].get("parameters") != allowed[n]["parameters"] for n in main.keys() & allowed.keys()
    ):
        return None
    added = [f for n, f in allowed.items() if n not in main or (cfg.api_mode == "anthropic" and f != main[n])]
    return {"base": window["story_tools"], "add": added, "remove": [n for n in main if n not in allowed]}


def question_position(count: int) -> str:
    return f"本次咨询的剧情依据截至 H{count}。" if count else "本次咨询开始时还没有已提交的剧情消息。"
