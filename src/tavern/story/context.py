"""Compile complete source context for local windows or official server compaction."""

import copy
import json
from itertools import pairwise

from tavern.character.cards import card_view, is_initvar, lore_entries, lore_title
from tavern.conversation.cache_breakpoint import prepare_context
from tavern.conversation.context import (
    lore_text,
    macros,
    wrap_card_field,
    wrap_lorebook,
)
from tavern.conversation.regeneration import regeneration_reference
from tavern.conversation.variable_rules import collect_variable_rules, variable_rules_message
from tavern.core.cache_policy import fingerprint
from tavern.core.context_usage import context_tokens
from tavern.core.history_refs import labeled, message_ref, span_ref
from tavern.core.message_adapter import adapt_messages, project_context, runtime_messages
from tavern.core.story_segments import MAX_SEGMENTS, split_segments
from tavern.scripting.native_response import portable
from tavern.story.config import tool_protocol
from tavern.story.content_history import content_history
from tavern.story.context_ledger import ContextLedger
from tavern.story.delivery import (
    committed_records,
    project_rejected_kemini_notes,
    project_story_segments,
    story_history,
)
from tavern.story.handoff import render_chapters, render_current
from tavern.story.lore import LoreReplay, injection_references, retained_injections, runtime_lore_entry
from tavern.story.plot import plan_message, plan_value
from tavern.story.protocol import encoded, succeeded
from tavern.story.state import story_state


def load_trace(store, sid, history):
    with store.connection() as db:
        return branch_trace(db, sid, history)


def branch_trace(db, sid, history):
    # Keep the indexed message/sequence order and decode one row at a time.
    # The compiler needs the restored message, not a second copy of every JSON string.
    rows = db.execute(
        "SELECT message_id,seq,window_id,payload FROM story_trace WHERE session=? "
        "AND message_id IN (SELECT value FROM json_each(?)) ORDER BY message_id,seq",
        (sid, json.dumps([m["id"] for m in history])),
    )
    result = []
    for mid, seq, window, raw in rows:
        message = json.loads(raw)
        if "_archive_content" in message:
            message["content"] = message.pop("_archive_content")
        result.append(
            {"session": sid, "message_id": mid, "seq": seq, "window_id": window, "message": message}
        )
    return result


def _opening_visible(messages: list[dict], segment: int) -> bool:
    # A successful begin_story is always a standalone, adjacent call/result
    # pair. A failed call or an earlier segment cannot authorize this one.
    for result, message in pairwise(reversed(messages)):
        if message.get("_story_received"):
            break
        calls = message.get("tool_calls", ())
        if (
            len(calls) == 1
            and calls[0]["function"]["name"] == "begin_story"
            and result["role"] == "tool"
            and result["tool_call_id"] == calls[0]["id"]
        ):
            receipt = json.loads(result["content"])
            if succeeded(receipt) and receipt["data"]["segment"] == segment:
                return True
    return False


def _story_receipt(position: int, count: int, *, awaiting_story: bool = False) -> str:
    status = f"本轮正文 {message_ref(position)} 已接收 {count}/{MAX_SEGMENTS} 段。"
    return status if awaiting_story else status + "已回到工具阶段。"


def compile_window(
    document,
    session,
    history,
    snapshot,
    user_input,
    settings,
    tools,
    *,
    trace=(),
    continuation=(),
    input_id="pending",
    source_history: list[dict] | None = None,
    instruction="",
    force_rollover=False,
    require_state_patch=False,
    variable_rules=None,
    allow_content_edit=False,
    regenerate_reply="",
    story=None,
    awaiting_story=False,
    replay_all=False,
    model_view=None,
    lore_replay: LoreReplay | None = None,
    stats_only=False,
    committed_only=False,
    write_ending=False,
):
    state = story_state(snapshot)
    from tavern.core.kemini import TURN_SOURCES, prefix_frames, turn_frames

    compact = settings.context_strategy == "openai_compact"
    window = state["window"]
    compaction = state.get("compaction") or {}
    # Leave the encrypted items out: a usable checkpoint is itself a request
    # block, so describe() already fingerprints them once per compilation.
    settings._context_generation = fingerprint(
        [window["id"], {key: value for key, value in compaction.items() if key != "items"}]
    )
    card = card_view(document)
    complete_source = compact or replay_all
    visible = history if complete_source else history[window["start"] :]
    turn_instructions = {
        "turn_instruction": (
            "本轮允许修改设定（角色和世界书）。"
            if allow_content_edit
            else "本轮不得修改设定（角色和世界书）。"
            if require_state_patch
            else ""
        ),
        "regenerate_instruction": instruction,
        "regenerate_reference": regeneration_reference(
            macros(
                regenerate_reply, card, session["persona"], snapshot.get("state", {}), snapshot.get("scopes")
            )
        ),
    }

    def expand(value, ooc=""):
        return macros(
            value, card, session["persona"], snapshot.get("state", {}), snapshot.get("scopes"), ooc=ooc
        )

    def lore_block(entry, content):
        return wrap_lorebook(lore_text(entry, content, settings.lore_injection_title, expand))

    # Anchored records keep frozen content; an opted-in title comes from the current entry.
    narrative_lore = {e["id"]: e for e in lore_entries(document, "narrative", read_only=True)}
    if lore_replay is None:
        lore_replay = LoreReplay.for_branch(history, snapshot, trace)
    # Live turns already retained these anchors. Previews and maintenance use
    # the same selection without changing the branch's presence or cooldown.
    injections = retained_injections(snapshot, narrative_lore, visible, input_id)
    records_by_anchor = {}
    for record in injections:
        if not record.get("manually_removed"):
            records_by_anchor.setdefault(record["anchor_id"], []).append(record)
    if records_by_anchor:
        model_view, ref_by_id = injection_references(document, snapshot, model_view)

    # This absolute prefix is outside all application ordering and history
    # offsets; no runtime rules or worldbook entries can split its four blocks.
    items = prefix_frames(settings.kemini)

    def add(role, content, source, **metadata):
        if content:
            items.append({"role": role, "content": content, "source": source, **metadata})

    add("system", settings.story_system_prompt, "rules")
    protocol = tool_protocol(
        settings.story_config,
        compact=compact,
        plot_enabled=session.get("plot_enabled", False),
        direct_story=any(t.get("name") == "write_story" for t in tools or ()),
    )
    if session.get("novel_enabled"):
        from tavern.novel.config import MAIN_PROTOCOL

        protocol += "\n\n" + MAIN_PROTOCOL
    add(
        "system",
        protocol,
        "tool_protocol",
    )
    # Keep the window policy in the fixed prefix, once per compiled window;
    # live token counts belong in append-only pressure notices below.
    if not compact:
        add(
            "system",
            "仅在收到窗口提醒后安排换窗。收到强制换窗要求时，先换窗再继续本轮。",
            "context_policy",
        )
    if session.get("turn_preference"):
        add("system", settings.preference_prompt + "\n" + session["turn_preference"], "session_preference")
    constants = [
        e for e in narrative_lore.values() if e["enabled"] and e.get("constant") and not is_initvar(e)
    ]
    for entry in constants:
        role = entry.get("role", "system")
        role = {0: "system", 1: "user", 2: "assistant"}.get(role, role)
        add(
            role,
            lore_block(entry, expand(entry["content"])),
            "lore:" + entry["id"],
            lore_ids=[entry["id"]],
            lore_region="constant",
        )
    for field in ("system_prompt", "description", "personality", "scenario"):
        add("system", expand(wrap_card_field(field, card.get(field, ""))), field)
    add(
        "system",
        "<user_character>\n用户："
        + session["persona"]
        + "\n"
        + session.get("persona_data", {}).get("description", "")
        + "\n</user_character>",
        "persona",
    )
    add("system", expand(wrap_card_field("mes_example", card.get("mes_example", ""))), "examples")
    handoff = state["handoff"]
    fixed_count = len(items)
    history_text = {m["id"]: expand(m.get("model", m["raw"]), m.get("ooc", "")) for m in visible}
    by_owner = {}
    for item in lore_replay.trace:
        message = item["message"]
        if item["message_id"] in history_text and (
            complete_source or window.get("replay_history") or item["window_id"] == window["id"]
        ):
            if item["window_id"] != window["id"]:
                # Only complete-source or rebuilt windows include older exchanges.
                # Attachments from those windows are not current provider state.
                message = portable(message)
            by_owner.setdefault(item["message_id"], []).append(message)

    # Filter a single chronological sequence so native state after a retired
    # exchange cannot resurrect broad source reads through another turn.
    # Unsent recall suffixes belong to the durable exchange used by read_lore_full.
    # Keep them out of all replay/preview rows, including compact maintenance.
    def replay_record(message, owner):
        row = {**message, "_content_owner": owner}
        row.pop("_lore_tails", None)
        row.pop("_lore_anchors", None)
        return row

    records = [
        replay_record(message, owner["id"]) for owner in visible for message in by_owner.get(owner["id"], [])
    ]
    records.extend(replay_record(message, None) for message in continuation)
    if settings.kemini.enabled:
        project_rejected_kemini_notes(records, settings.kemini)
    records, _ = story_history(records)
    if story is not None and settings.kemini.enabled:
        parts = split_segments(story["content"], story["breaks"])
        records = [
            project_story_segments(message, parts)
            if message.get("_story_received", {}).get("input_id") == input_id
            else message
            for message in records
        ]
    # Conversion and the advisor's cloud snapshot use portable originals.
    # Live Responses turns still need the original ordered output (including
    # encrypted reasoning) beside their tool results, even before the first compact.
    records, _ = content_history(records, portable_all=replay_all or (compact and committed_only))
    by_owner, continuation = {}, []
    for message in records:
        owner = message.pop("_content_owner")
        if owner is None:
            continuation.append(message)
        else:
            by_owner.setdefault(owner, []).append(message)

    for message in visible:
        records = by_owner.get(message["id"], [])
        text = history_text[message["id"]]
        breaks = message.get("story_segments", {}).get("raw", [])
        if breaks and text == message["raw"] and settings.kemini.enabled:
            # Saved offsets still locate the clean prose. If the model text was
            # changed by callbacks or macros, let committed_records replay it whole.
            parts = split_segments(text, breaks)
            records = [
                project_story_segments(record, parts) if record.get("_story_received") else record
                for record in records
            ]
        by_owner[message["id"]] = committed_records(
            records,
            text,
            len(breaks) + 1,
        )
    records = [m for message in visible for m in by_owner.get(message["id"], [])] + list(continuation)
    ledger = ContextLedger(
        settings,
        items,
        tools,
        document,
        {**snapshot, "lore_injections": injections},
        records,
        input_id,
        {mid: fingerprint(text) for mid, text in history_text.items()},
        removed_lore_reads=lore_replay.removed_signature,
    )

    def replay(message):
        source = message.get("source")
        # Older versions persisted Kemini request requirements as append frames.
        # Keep those audit rows, but never replay them into a later request.
        if (committed_only or session.get("sealed_at")) and source == "ending":
            return
        if source in TURN_SOURCES:
            return
        if complete_source and source in (
            "handoff",
            "handoff_chapters",
            "context_budget",
            "context_policy",
            "context_status",
        ):
            return
        # Sent turn requirements stay in place. Their effective value is updated
        # or revoked below; filtering history would break the shared prefix.
        item = ledger.replay(message)
        if item is not None:
            if compact and (native := item.get("_native_response")):
                # Only project_compact may insert a validated checkpoint. Its
                # source response may also carry a call needed by the next result.
                if any(part.get("type") == "compaction" for part in native["items"]):
                    item = portable(item)
                else:
                    # The ordered output already contains the encrypted reasoning.
                    item.pop("reasoning", None)
            items.append(item)
        return item

    def update(source, content, **kwargs):
        frame = ledger.update(source, content, **kwargs)
        if frame is not None:
            items.append(frame)
        return frame

    def anchored(message_id):
        for record in records_by_anchor.get(message_id, ()):
            eid = record["id"]
            entry = narrative_lore[eid]
            payload = runtime_lore_entry(
                ref_by_id[eid],
                record["content"],
                model_view,
                settings.lore_preview_chars,
                title=expand(lore_title(entry)) if settings.lore_injection_title else "",
            )
            add(
                "system",
                wrap_lorebook(encoded(payload)),
                "lore:" + eid,
                lore_ids=[eid],
                anchor_id=message_id,
                lore_preview="preview" in payload,
                title=record["title"],
            )

    # Boundaries belong to source exchanges, not SDK roles (lore may be mapped
    # to user). Include anchored lore before its user and all tool continuations.
    replay_starts = [{"offset": 0, "history_start": 0 if complete_source else window["start"]}]
    for history_index, message in enumerate(visible, 0 if complete_source else window["start"]):
        if message["role"] == "user" and len(items) > fixed_count:
            replay_starts.append({"offset": len(items) - fixed_count, "history_start": history_index})
        anchored(message["id"])
        # Keep every exchange in its original order, including tools after the
        # story. Its accepted response carries the final saved text exactly once.
        records = by_owner.get(message["id"], [])
        received = None
        for record in records:
            if record.get("source") == "roleplay_draft":
                # A short receipt is part of the measured prefix, never the
                # next turn's live draft. Do not replay recovery instructions
                # or a copy of the prose from before callbacks.
                frame = record["_runtime_context"]
                value = frame["value"]
                if (
                    received
                    and frame.get("epoch") == ledger.epoch
                    and isinstance(value, dict)
                    and value.get("in_response")
                    and value.get("awaiting_story") is False
                    and value.get("input_id") == received["input_id"]
                    and value.get("segment_count") == received.get("segment", 1)
                ):
                    add("system", _story_receipt(history_index + 1, value["segment_count"]), "roleplay_draft")
                continue
            if replay(record) is not None and record.get("_story_received"):
                received = record["_story_received"]
        if not received:
            add(
                message["role"],
                # User labels help navigation; assistant prose stays unlabelled.
                labeled(history_index + 1, history_text[message["id"]])
                if message["role"] == "user"
                else history_text[message["id"]],
                "history",
                message_id=message["id"],
            )
        else:
            # A text boundary can carry every provider's cache marker without
            # inventing a field on function_call arguments or repeating prose.
            # Name the finished reply instead of "this turn": the marker sits right
            # before the next input and must not read as an order for that turn.
            add(
                "system",
                f"以上回合已完成，正文为 {message_ref(history_index + 1)}。",
                "turn_commit",
                message_id=message["id"],
            )
        final = next((m for m in records if m.get("_story_final")), None)
        if not complete_source and final and items and items[-1].get("message_id") == message["id"]:
            items[-1].update(
                {
                    k: copy.deepcopy(final[k])
                    for k in (
                        "_native_response",
                        "_response_origin",
                        "_response_digest",
                        "reasoning_content",
                        "reasoning_details",
                        "reasoning",
                        "_context_epoch",
                        "_native_epoch",
                    )
                    if k in final
                }
            )
            items[-1] = ledger.native_message(items[-1])
    # Maintenance also compiles with no pending input. Its fresh directory and
    # other dynamic frames still belong after history, not inside the saved
    # coverage: the next user input will precede those frames.
    completed_offset = len(items) - fixed_count
    if (user_input or continuation or input_id != "pending") and completed_offset:
        replay_starts.append({"offset": completed_offset, "history_start": len(history)})
    anchored(input_id)
    add(
        "user",
        user_input and labeled(len(history) + 1, user_input),
        "input",
        message_id=input_id,
    )
    replayed_continuation = []
    for message in continuation:
        if (replayed := replay(message)) is not None:
            replayed_continuation.append(replayed)
    covered_segments = set()
    for message in replayed_continuation:
        if message.get("_story_received", {}).get("input_id") == input_id:
            covered_segments.add(message["_story_received"].get("segment", 1))
        value = message.get("_runtime_context", {}).get("value")
        if (
            message.get("source") == "roleplay_draft"
            and isinstance(value, dict)
            and value.get("input_id") == input_id
            and not value.get("in_response")
        ):
            covered_segments.update(range(1, value.get("segment_count", 1) + 1))
    segment_count = len(story["breaks"]) + 1 if story is not None else 0
    request_tail = turn_frames(settings.kemini, story_limit_reached=segment_count == MAX_SEGMENTS)
    story_in_context = set(range(1, segment_count + 1)) <= covered_segments
    # The tool result itself opens the segment. Inserting a second, temporary
    # instruction here would break the next turn's prefix before the prose.
    remind_opening = awaiting_story and not _opening_visible(replayed_continuation, segment_count + 1)
    if remind_opening or not story_in_context or (story is not None and not awaiting_story):
        status_lines = []
        if story is not None:
            status_lines.append(
                _story_receipt(len(history) + 2, segment_count, awaiting_story=awaiting_story)
            )
        if not story_in_context:
            status_lines.append("<roleplay_draft>\n" + story["content"] + "\n</roleplay_draft>")
        if remind_opening:
            status_lines.append(
                f"已开写第 {segment_count + 1} 段。本次只写这一段新增正文，不重复前文，不调用工具。"
                "如须强制换窗，先换窗，之后继续写这一段。"
            )
        update(
            "roleplay_draft",
            "\n".join(status_lines),
            value={
                "input_id": input_id,
                "content_hash": fingerprint(story["content"]) if story else "",
                "in_response": story_in_context,
                "awaiting_story": awaiting_story,
                "segment_count": segment_count,
            },
        )
    update(
        "turn_variable_instruction",
        "本轮须至少成功调用一次 patch_state 更新 MVU 变量，无变化提交 []。" if require_state_patch else "",
        value={"required": True, "input_id": input_id} if require_state_patch else False,
    )
    if require_state_patch:
        # Actual turns supply a durable, frozen snapshot. Read-only previews
        # collect the same rules without marking them as already injected.
        rules = (
            collect_variable_rules(
                document, session["persona"], snapshot.get("state", {}), snapshot.get("scopes")
            )
            if variable_rules is None
            else variable_rules
        )
        update("mvu_rules", variable_rules_message(rules), value=rules)
    update(
        "post",
        expand(wrap_card_field("post_history_instructions", card.get("post_history_instructions", ""))),
    )
    for source, content in turn_instructions.items():
        update(source, content)
    planning = plan_value(state, session.get("plot_enabled", False), compact=compact)
    # Initial empty defaults need no frame; retained content and observed
    # versions still need explicit updates when cleared or disabled.
    if planning["enabled"] or state["plot"]["text"] or "plot" in ledger.seen:
        update("plot", plan_message(planning), value=planning)
    if complete_source or window["number"] >= 2:
        # The directory is live state, not a fixed rule: adding or archiving a
        # note must preserve the previous request prefix and cloud checkpoint.
        # Reassert it once after compaction, just like the current outline.
        note_keys = "\n".join(
            key for key, note in state["notes"].items() if note.get("status", "active") == "active"
        )
        update(
            "note_list",
            "<tavern_note_list>\n当前有效笔记目录（取代此前目录；正文仍须按需读取）：\n"
            + (note_keys or "当前没有有效笔记。")
            + "\n</tavern_note_list>",
            value={"keys": note_keys, "checkpoint": planning["checkpoint"]},
        )
    if not complete_source:
        # Chapters and the current handoff are separate frames: a mid-window
        # current update does not resend the whole chapter ledger.
        chapters = render_chapters(handoff, history)
        if chapters or "handoff_chapters" in ledger.seen:
            update(
                "handoff_chapters",
                "<tavern_memory>\nhandoff 章节（按时间首尾相接；[H…] 为原文位置，可用 read_history 回读；"
                "C 编号供 write_handoff/new_context 修订或合并）：\n"
                + (chapters or "当前没有章节；此前版本不再有效。")
                + "\n</tavern_memory>",
                value=chapters,
            )
        current = render_current(handoff, source_history if source_history is not None else history)
        if current or "handoff" in ledger.seen:
            update(
                "handoff",
                "<tavern_memory>\n当前有效 handoff（取代此前版本；后续以最新记忆更新或成功写入的工具记录为准）：\n"
                + (current or "当前 handoff 为空；此前版本不再作为当前记忆。")
                + "\n</tavern_memory>",
                value=current,
            )
    ending = state.get("ending")
    if (
        not committed_only
        and not session.get("sealed_at")
        and ((ending and ending["active"]) or "ending" in ledger.seen)
    ):
        from tavern.story.ending import supplement

        # The fixed protocol and tool definitions never change. Reassert after a
        # checkpoint, and explicitly revoke when the player leaves the epilogue.
        # The running manuscript is already present in this task's assistant
        # replies. Re-send it only when rebuilding the window or checkpoint.
        key = [fingerprint(input_id), planning["checkpoint"]] if write_ending else None
        if not write_ending or ledger.seen.get("ending") != key:
            patch = supplement(ending or {}, write_ending)
            update("ending", patch, value=key or [fingerprint(patch), planning["checkpoint"]])
    if committed_only:
        # The side conversation branches after complete exchanges. Include current
        # committed memory updates, never the next turn's input or runtime orders.
        end = fixed_count + completed_offset
        rows = items[:end] + [
            row
            for row in items[end:]
            if row.get("source") in {"post", "plot", "handoff", "handoff_chapters", "note_list"}
        ]
        for row in rows[fixed_count:]:
            row["runtime_phase"] = "body"
        adapted, _, _ = adapt_messages(runtime_messages(rows), settings, managed=True)
        return prepare_context({"trace": adapted, "messages": adapted}, session, history, snapshot, settings)
    available = settings.context_tokens
    allowed_fields = {
        "_media_image_refs",
        "role",
        "content",
        "tool_calls",
        "tool_call_id",
        "name",
        "reasoning_content",
        "reasoning_details",
        "reasoning",
        "_native_response",
        "_response_origin",
        "_response_digest",
        "_tool_error",
        "_gemini_synthetic_calls",
    }

    def mark_body():
        # Role remapping must not let anchored lore join/reorder the fixed
        # prefix: replay offsets are defined by the original exchange order.
        for item in [*items[fixed_count:], *request_tail]:
            item["runtime_phase"] = "body"

    def wire():
        mark_body()
        typed = runtime_messages([*items, *request_tail], getattr(settings, "_adapter_lane", "story"))
        adapted, _, _ = adapt_messages(typed, settings, managed=True)
        return [{k: v for k, v in m.items() if k in allowed_fields} for m in adapted]

    active_notes = sum(note.get("status", "active") == "active" for note in state["notes"].values())
    archived_notes = len(state["notes"]) - active_notes
    memory_status = f"长期笔记：有效 {active_notes} 条，已归档 {archived_notes} 条。"
    history_status = f"原始历史 {span_ref(1, len(history))}" if history else "尚无原始历史"
    visible_status = (
        f"当前保留 {message_ref(window['start'] + 1)} 起的正文" if visible else "当前窗口没有已完成的历史正文"
    )
    status = f"{history_status}；当前用户输入引用 {message_ref(len(history) + 1)}；{visible_status}。\n{memory_status}"
    if not complete_source:
        update("context_status", status)
    tokens = None if complete_source else context_tokens(wire(), settings, tools)
    rollover_required = not complete_source and (
        force_rollover or tokens is not None and tokens >= settings.context_tokens
    )
    if not complete_source and (
        rollover_required
        or tokens is not None
        and tokens >= settings.context_tokens * settings.story_config.pressure_ratio
    ):
        # A notice cannot change an already measured input. Keep its original
        # observation text stable until the actionable pressure state changes.
        value = {
            "level": "rollover" if rollover_required else "pressure",
            "context_tokens": settings.context_tokens,
            "reply_tokens": settings.reply_tokens,
        }
        content = (
            "强制换窗：现在只能单独调用 new_context。可省略 handoff 沿用现有交接，"
            "仅实际退出的历史须有章节覆盖。换窗后继续本轮。"
            if rollover_required
            else "窗口水位提醒：仍可使用工具和回复，请在合适的时机交接换窗。"
        )
        if tokens is not None:
            content += f"上次输入 {tokens}/{settings.context_tokens} tokens（{tokens / settings.context_tokens:.1%}），不含新增内容。"
        content += f"本轮回复上限 {settings.reply_tokens} tokens。"
        update("context_budget", content, value=value)
    elif not complete_source:
        update("context_budget", "")
    mark_body()
    rows = [*items, *request_tail]
    result = {
        "trace": [{**m, "position": i} for i, m in enumerate(rows)],
        "available_tokens": available,
        "rollover_required": rollover_required,
        "context_limit": settings.context_tokens,
        "budget": available,
        "diagnostics": [],
        "tools": tools,
        "window": {k: v for k, v in window.items() if k != "id"},
        "daily_context_budget": available,
        "window_message_count": len(visible) + bool(user_input),
    }
    if not stats_only:
        result["next_lore_injections"] = copy.deepcopy(injections)
        result["context_ledger"] = ledger.audit()
        result["context_additions"] = copy.deepcopy(ledger.additions)
    project_context(result, settings, tools=tools, managed=True, stats_only=stats_only)
    if complete_source and not stats_only:
        result.update(_replay_starts=replay_starts, _replay_complete=completed_offset)
    if compact:
        from tavern.conversation.compaction import project_compact

        return project_compact(result, state, settings, tools, fixed_count, stats_only=stats_only)
    if replay_all and not stats_only:
        from tavern.conversation.compaction import canonical

        complete = [canonical(message) for message in result["messages"]]
        result.update(_replay_header=complete[:fixed_count], _replay_body=complete[fixed_count:])
    return result if replay_all else prepare_context(result, session, history, snapshot, settings)
