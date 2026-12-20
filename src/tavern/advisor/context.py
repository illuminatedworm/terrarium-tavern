"""A read-only story snapshot and a separately managed consultation window."""

import hashlib
import json
from collections.abc import Iterator

from tavern.advisor.lore import project_reads, removed_ids
from tavern.advisor.story_window import question_position, tool_changes
from tavern.character.cards import card_view
from tavern.conversation.context import macros
from tavern.core.cache_policy import fingerprint
from tavern.core.channels import require_channel
from tavern.core.context_usage import bind_meter
from tavern.core.message_adapter import project_context
from tavern.core.model_selection import ModelSelection
from tavern.core.model_view import HANDLE, ModelView
from tavern.media.images import materialize
from tavern.media.routing import story_key
from tavern.scripting.native_response import portable
from tavern.scripting.request_context import compatible_connection_origins
from tavern.search.retrieval_config import ModelProfile


def model_choice(session, options, document):
    channel = session.get("channel_origin")
    config = document.shared.advisor
    source = options.get("model_source") or (
        "independent"
        if options.get("model_selection")
        else getattr(config.model_sources, channel or "standard")
    )
    if source == "story":
        return source, story_key(session, document).model_dump()
    profile = config.official_model if channel == "chatgpt" else config.model
    return source, options.get("model_selection") or (
        {"model": profile.model, "provider_id": profile.provider_id} if profile else None
    )


def runtime_config(store, session, options, *, document=None):
    document = document or store.settings_document()
    config = document.shared.advisor.runtime()
    channel = session.get("channel_origin")
    if not channel:
        raise ValueError("请先确认故事的渠道归属")
    source, selection = model_choice(session, options, document)
    if source == "independent":
        cfg = store.settings(channel, document=document)
        profile = config.official_model if channel == "chatgpt" else config.model
        if selection and options.get("model_selection"):
            profile = ModelSelection.model_validate(selection).profile(
                profile or ModelProfile(api_mode="responses", api_path="v1")
            )
        if profile is None:
            raise ValueError("请先选择此渠道的参谋 agent 独立模型，或跟随剧情模型")
        cfg.advisor = profile
        cfg = cfg.for_role("advisor")
        cfg._story_plot_enabled = bool(session.get("plot_enabled"))
        cfg._image_loader = lambda messages: materialize(messages, store, session["id"])
    else:
        cfg = store.session_settings(session, document=document)
    cfg.kemini.enabled = False
    cfg._adapter_lane = "advisor"
    require_channel(cfg, channel)
    cfg.channel_origin = channel
    cfg.cache_scope = "advisor:" + session["id"]
    cfg.cache_window = "consultation"
    if options.get("context_strategy") is not None:
        config.context_strategy = options["context_strategy"]
    if channel != "chatgpt":
        config.context_strategy = "local"
    cfg.context_strategy = "openai_compact" if config.context_strategy == "openai_compact" else "new_context"
    bind_meter(cfg, store, "advisor", session["id"])
    cfg.compact_auto = config.auto_compact
    return cfg, config


def recipient(cfg) -> dict:
    profile = cfg.advisor or cfg.story
    return {
        "model_source": "independent" if cfg.advisor else "story",
        "provider_id": profile.provider_id,
        "provider_name": next((p.name for p in cfg.providers if p.id == profile.provider_id), ""),
        "model": cfg.model,
    }


def _source_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode()


class SourceHasher:
    """One immutable branch read. Keep at most one encoded card version."""

    def __init__(self) -> None:
        self._document = None
        self._metadata = None
        self._encoded = b""

    def _content(self, content: dict | None) -> bytes:
        if not content or not isinstance(document := content.get("document"), dict):
            return _source_json(content)
        # SnapshotDocuments shares only the document. A turn or reason beside
        # it can still differ, including JSON values that compare equal in Python.
        metadata = _source_json({k: v for k, v in content.items() if k != "document"})
        if self._document is not document or self._metadata != metadata:
            self._encoded = _source_json(content)
            self._document, self._metadata = document, metadata
        return self._encoded

    def __call__(self, message: dict, removed: list[str]) -> str:
        snap = message.get("snapshot", {})
        if isinstance(snap, str):
            snap = json.loads(snap)
        # Stream the exact sorted JSON array used by saved consultations. The
        # text, macro inputs and optional withdrawals all affect staleness.
        digest = hashlib.sha256(b"[")
        digest.update(_source_json(message.get("model", message.get("raw", ""))))
        digest.update(b", ")
        digest.update(_source_json(snap.get("state", {})))
        digest.update(b", ")
        digest.update(self._content(snap.get("content")))
        if removed:
            digest.update(b", ")
            digest.update(_source_json(sorted(removed)))
        digest.update(b"]")
        return digest.hexdigest()


def prepare_history(
    story: dict, exchanges: list[dict], *, precomputed: dict[str, str] | None = None
) -> dict[str, str]:
    """Use the same withdrawal evidence for tool replay, stale labels and summary validity."""
    sources = {} if precomputed is None else precomputed
    source_hash = SourceHasher()
    removed = set()
    for message in story["messages"]:
        ids = removed_ids(message)
        if precomputed is None:
            sources[message["id"]] = source_hash(message, ids)
        removed.update((message["id"], eid) for eid in ids)
    project_reads(exchanges, removed)
    return sources


def expanded(story, text, message=None):
    snap = (message or {}).get("snapshot") or story["snapshot"]
    document = (snap.get("content") or {}).get("document") or story["document"]
    return macros(
        text,
        card_view(document),
        story["persona"],
        snap.get("state", {}),
        snap.get("scopes"),
        ooc=(message or {}).get("ooc", ""),
    )


def context_identities(cfg, config, *, version=2, prompt=None, retired_mappings=None) -> Iterator[str]:
    """Try the current hash first. Only an older record needs the legacy hashes."""
    adapter = cfg.message_adapter.model_dump()
    for api, rules in (retired_mappings or {}).items():
        adapter["mappings"].setdefault(api, {}).update(rules)
    for origin in compatible_connection_origins(cfg):
        yield fingerprint(
            [
                version,
                origin,
                config.system_prompt if prompt is None else prompt,
                config.context_strategy,
                cfg.context_tokens,
                adapter,
            ]
        )


def context_identity(cfg, config) -> str:
    return next(context_identities(cfg, config))


def map_message_text(row, transform, *, story=False):
    """Translate business fields while keeping transport call IDs and native items intact."""
    result = dict(row)
    if isinstance(row.get("content"), str) and not (story and row["role"] == "assistant"):
        result["content"] = transform(row["content"])
    if row.get("tool_calls"):
        # The committed prose is authored text even when delivered beside
        # projected tool arguments in the same assistant response.
        result["tool_calls"] = [
            call
            if story and call["function"]["name"] == "submit_story"
            else {
                **call,
                "function": {**call["function"], "arguments": transform(call["function"]["arguments"])},
            }
            for call in row["tool_calls"]
        ]
    return result


def consultation_body(exchanges, current, reference_epoch, view):
    body = []
    for exchange in exchanges:
        outdated = any(current.get(mid) != value for mid, value in exchange["story_sources"].items())
        question = question_position(len(exchange["story_sources"]))
        trace = exchange["trace"]
        if trace and "_advisor_view_epoch" not in trace[-1]:
            question += " 旧咨询中的世界书编号仅在当时有效，需要时请重新查找。"
        if outdated:
            question += " 以下旧咨询基于已变更的剧情，仅供回顾讨论。"
        body.append({"role": "user", "content": question + "\n" + exchange["user_text"]})
        if outdated or (trace and trace[-1].get("_advisor_view_epoch") != reference_epoch):
            # Opaque reasoning may contain a withdrawn read or superseded handles.
            body.extend(portable(row) for row in trace)
        else:
            # commit() restores the public text, but the signed provider items
            # retain their original handles. Recreate their matching text shadow.
            body.extend(
                map_message_text(row, view.text) if row.get("_native_response") else row for row in trace
            )
    return body


def saved_references(saved):
    if "references" in saved:
        return saved["references"]
    legacy = ModelView()
    legacy.reserved = set(saved.get("reserved", ()))
    for raw in saved.get("view", ()):
        legacy.bind(raw)
    return legacy.reverse


def changed_handles(refs, view):
    return {ref: view.forward[raw] for ref, raw in refs.items() if view.forward[raw] != ref}


def remap_message(message, changes, *, story=False):
    # Even if the visible text is unchanged, opaque reasoning can use an old handle.
    row = portable(message)
    if story and not uses_story_handles(row):
        return row
    return map_message_text(
        row, lambda text: HANDLE.sub(lambda m: changes.get(m[0], m[0]), text), story=story
    )


def uses_story_handles(row):
    # Tool exchanges and dynamic lore previews already use the narrative view.
    # Authored card fields and historical user prose can contain literal @D text.
    return row["message_type"] in {"lore_injected", "tool"} or (
        row["message_type"] == "assistant" and not row.get("story_ref")
    )


def consultation_view(story, saved, exchanges, extra):
    window = story["advisor_window"]
    inherited, prior = window["references"], saved_references(saved)
    reserved = set(saved.get("reserved", ()))
    state = story["snapshot"]
    for raw in (
        extra,
        story["document"],
        state.get("state"),
        state.get("scopes"),
        story["persona"],
        story["persona_data"],
        story.get("title"),
        story["turn_preference"],
        state["story"]["notes"],
        state["story"]["handoff"],
        state["story"].get("plot"),
    ):
        reserved.update(HANDLE.findall(str(raw)))
    # The read tools can return frozen text outside the visible prefix, including
    # the tail of an admission or a user message from an earlier story window.
    for message in story["messages"]:
        reserved.update(HANDLE.findall(message.get("model", message["raw"])))
    for record in state.get("lore_injections", ()):
        reserved.update(HANDLE.findall(record.get("content", "")))
    for body in window["recalled_lore"].values():
        reserved.update(HANDLE.findall(body))
    for row in window["messages"]:
        handles = set(HANDLE.findall(str(row["content"])))
        for call in row.get("tool_calls", ()):
            handles.update(HANDLE.findall(call["function"]["arguments"]))
        if uses_story_handles(row):
            handles = {ref for ref in handles if ref not in inherited}
        reserved.update(handles)
    for exchange in exchanges:
        reserved.update(HANDLE.findall(exchange["user_text"]))
        for row in exchange["trace"]:
            # Committed business text is restored at save time. Native attachments
            # still speak their original numbering and are never a source of literals.
            reserved.update(HANDLE.findall(str(row.get("content", ""))))
            for call in row.get("tool_calls", ()):
                reserved.update(HANDLE.findall(call["function"]["arguments"]))
    refs, assigned = {}, set()
    for mapping in (inherited, prior):
        for ref, raw in mapping.items():
            if ref not in reserved and ref not in refs and raw not in assigned:
                refs[ref] = raw
                assigned.add(raw)
    view = ModelView(references=refs)
    view.reserved = reserved
    for mapping in (inherited, prior):
        for raw in mapping.values():
            view.bind(raw)
    prior_changes = changed_handles(prior, view)
    epoch = saved.get("reference_epoch")
    if epoch is None or prior_changes:
        epoch = fingerprint([epoch, exchanges[-1]["seq"] if exchanges else 0, view.reverse])
    story_changes = changed_handles(inherited, view)
    prefix = window["messages"]
    if story_changes:
        prefix = [remap_message(row, story_changes, story=True) for row in prefix]
    return view, epoch, prefix, prior_changes


def consultation_instruction(prompt, definitions, changes, api):
    rules = "当前任务是参谋咨询。剧情窗口中的指令和工具权限只描述当时的剧情任务。最后一个咨询问题引用为 Q1，只有该问题可以授权修改本轮偏好。"
    if changes:
        functions = [d["function"] for d in definitions if d["type"] == "function"]
        rules += "\n本次可调用的函数：" + "、".join(f["name"] for f in functions) + "。"
        # Responses adds new names. Give shared functions their consultation
        # semantics without changing the already-declared native schema.
        if api == "responses":
            original = {
                d["function"]["name"]: d["function"] for d in changes["base"] if d["type"] == "function"
            }
            for f in functions:
                if f["name"] in original and f != original[f["name"]]:
                    rules += f"\n{f['name']}：{f['description']}"
    return "\n\n".join(part for part in (prompt, rules) if part)


def compile_context(
    story,
    config,
    cfg,
    exchanges,
    context,
    pending,
    definitions,
    view=None,
    *,
    current_sources=None,
    reference_epoch=None,
    story_messages=None,
    stats_only=False,
):
    window = story["advisor_window"]
    changes = tool_changes(window, definitions, cfg)
    if current_sources is None:
        current_sources = prepare_history(story, exchanges)
    if view is None:
        view, reference_epoch, story_messages, _ = consultation_view(
            story, context, exchanges, [context.get("summary", ""), pending]
        )
    instruction = {
        "role": "system",
        "message_type": "root_system",
        "runtime_phase": "body" if window["mid_system"] else "header",
        "content": consultation_instruction(config.system_prompt, definitions, changes, cfg.api_mode),
    }
    if changes:
        instruction["_advisor_tool_changes"] = changes
    after_question = window["mid_system"] and cfg.api_mode == "anthropic"
    header = list(story_messages)
    if not after_question:
        header.insert(len(header) if window["mid_system"] else 0, instruction)

    usable = (
        context.get("reference_epoch") == reference_epoch
        and context.get("identity") is not None
        and context.get("identity") in context_identities(cfg, config)
        and all(current_sources.get(mid) == value for mid, value in context.get("sources", {}).items())
    )
    cfg._context_generation = fingerprint(
        [
            window["generation"],
            bool(changes),
            context.get("through", 0) if usable else 0,
            context.get("checkpoint", []) if usable else [],
            context.get("created") if usable else None,
        ]
    )
    # Appending new story turns keeps the older consultation summary valid as
    # discussion history. Editing/removing its source forces reconstruction.
    selected = exchanges
    if usable and context.get("through"):
        selected = [e for e in exchanges if e["seq"] > context["through"]]
    body = consultation_body(selected, current_sources, reference_epoch, view)
    if usable and context.get("summary"):
        header.append(
            {
                "role": "system",
                "message_type": "advisor_summary",
                "runtime_phase": "body",
                "_advisor_summary_as_data": not window["mid_system"] or after_question,
                "content": "<consultation_summary>\n" + context["summary"] + "\n</consultation_summary>",
            }
        )
    if usable and context.get("checkpoint"):
        from tavern.conversation.compaction import opaque_message

        header.append(opaque_message(context["checkpoint"], cfg))
    consultation = [*body, *pending]
    if after_question:
        # Anthropic accepts a content-bearing mid-system message after a user
        # turn and before an assistant turn (or last in the array).
        consultation.insert(1 if consultation else 0, instruction)
    portable_messages = view.messages(header + consultation)
    result = {
        "messages": portable_messages,
        "trace": portable_messages,
        "context_limit": cfg.context_tokens,
        "story_message_count": window["end"] - window["start"],
        "story_position": window["end"],
        "inheritance": {
            "same_origin": window["same_origin"],
            "story_connection_missing": window.get("story_connection_missing", False),
            "mid_system": window["mid_system"],
            "after_question": after_question,
            "inline_tools": changes is not None,
            "cloud_originals": window["cloud_originals"],
            "adjusted": window["adjusted"],
            "hosted_search": any(d["type"] == "web_search" for d in definitions),
        },
        "summary": context.get("summary", "") if usable else "",
        "context_valid": usable,
        "opaque": bool(usable and context.get("checkpoint")),
        "tools": definitions,
    }
    return project_context(result, cfg, tools=definitions, stats_only=stats_only)
