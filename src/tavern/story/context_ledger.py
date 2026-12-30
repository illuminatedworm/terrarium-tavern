"""Replay durable runtime frames and append only changes to their effective values."""

import copy
import json

from tavern.core.cache_policy import fingerprint
from tavern.scripting.native_response import REASONING_FIELDS, portable, prepare_messages
from tavern.scripting.request_context import response_origin
from tavern.story.handoff import render_written_current
from tavern.story.protocol import saved

# v13 separates opening a segment from receiving its text. A fresh baseline
# marks the point where opaque responses already saw the projected history.
STORY_TEXT_VERSION = 13
VERSION = STORY_TEXT_VERSION
CLEAR_TEXT = {
    "post": "<card_post_history_instructions>\n此前的角色后置要求已撤销。\n</card_post_history_instructions>",
    "turn_instruction": "此前的额外回合要求已撤销；遵守当前工具权限。",
    "regenerate_instruction": "此前的重生成要求已撤销。",
    "regenerate_reference": "此前的待重写回复参考已失效；不再作为本轮重写依据，也不作为已发生剧情或当前状态。",
    "turn_variable_instruction": "本轮未要求额外更新 MVU 变量。",
    "context_budget": "此前的窗口压力提醒已解除。",
}


class ContextLedger:
    def __init__(
        self, settings, fixed, tools, document, snapshot, records, input_id, history, *, removed_lore_reads=""
    ):
        self.origin = response_origin(settings)
        window = snapshot["story"]["window"]
        sources = {
            "fixed": fixed,
            "tools": tools,
            "document": document,
            "removed_lore": [r for r in snapshot.get("lore_injections", []) if r.get("manually_removed")],
        }
        # The model gets the decision, while a changed local window policy
        # still retires reminders and measurements tied to the old limits.
        if settings.context_strategy != "openai_compact":
            sources["window_policy"] = (settings.context_tokens, settings.story_config.pressure_ratio)
        if removed_lore_reads:
            sources["removed_lore_reads"] = removed_lore_reads
        signature = fingerprint(sources)
        previous = next(
            (m["_context_baseline"] for m in reversed(records) if m.get("_context_baseline")), None
        )
        observed = {}
        for message in records:
            if message.get("_context_baseline"):
                observed = dict(message["_context_baseline"].get("history", {}))
            observed.update(message.get("_history_observations", {}))
        self.reason = None
        if previous is None:
            self.reason = "legacy_context" if records else "initial_context"
        elif previous.get("version") != VERSION:
            self.reason = "context_version_changed"
        elif previous.get("origin") != self.origin:
            self.reason = "provider_or_model_changed"
        elif previous.get("signature") != signature:
            self.reason = "context_sources_changed"
        elif any(history[key] != observed[key] for key in history.keys() & observed.keys()):
            self.reason = "history_content_changed"
        self.epoch = (
            fingerprint([VERSION, signature, self.origin, window["id"], input_id, history])
            if self.reason
            else previous["epoch"]
        )
        # Changing local instructions or tools requires a new runtime baseline,
        # but does not invalidate an unchanged response from the same provider.
        # Keep a separate generation so a model switch A -> B -> A cannot revive
        # opaque A-state from before the switch. A newly withdrawn tool result
        # also invalidates opaque replies that could retain its original text.
        self.native_epoch = (
            previous.get("native_epoch", previous["epoch"])
            if previous
            and previous.get("origin") == self.origin
            and previous.get("removed_lore_reads", "") == removed_lore_reads
            else self.epoch
        )
        self.additions, self.invalidations = [], []
        self.seen, self.calls = {}, {}
        if self.reason:
            self.additions.append(
                {
                    "role": "system",
                    "content": "",
                    "_context_baseline": {
                        "version": VERSION,
                        "signature": signature,
                        "origin": self.origin,
                        "epoch": self.epoch,
                        "history": dict(history),
                        "native_epoch": self.native_epoch,
                        **({"removed_lore_reads": removed_lore_reads} if removed_lore_reads else {}),
                    },
                }
            )

    def replay(self, message):
        if message.get("_context_baseline") or message.get("_story_final"):
            return None
        if (
            message.get("role") == "assistant"
            and not message.get("content")
            and not message.get("tool_calls")
            and not message.get("_native_response", {}).get("items")
            and not any(message.get(key) for key in REASONING_FIELDS)
        ):
            # An empty native end is runtime evidence, not a fabricated blank
            # assistant message for the next provider request.
            return None
        frame = message.get("_runtime_context")
        if frame:
            if frame.get("epoch") != self.epoch:
                return None
            value = copy.deepcopy(frame["value"])
            if message["source"] == "roleplay_draft" and isinstance(value, dict):
                # Once the cumulative draft has been replayed, it covers the
                # same segments as the original replies. Normalize only the
                # effective value so the saved frame still proves that coverage.
                value["in_response"] = True
            self.seen[message["source"]] = value
            return copy.deepcopy(message)
        item = self.native_message(message)
        self.observe_tools(item)
        return {**item, "source": "agent_tools"}

    def native_message(self, message):
        has_native = any(k in message for k in (*REASONING_FIELDS, "_native_response"))
        reference = {
            "message_id": message.get("message_id"),
            "response_id": (message.get("_native_response") or {}).get("response_id"),
        }
        if has_native and message.get("_native_epoch", message.get("_context_epoch")) != self.native_epoch:
            self.invalidations.append({**reference, "reason": "native_context_changed"})
            return portable(message)
        items, invalid = prepare_messages([message], self.origin)
        self.invalidations.extend({**reference, **item} for item in invalid)
        return items[0]

    def observe_tools(self, message):
        for call in message.get("tool_calls", []):
            self.calls[call["id"]] = call["function"]
        if message.get("role") != "tool":
            return
        call = self.calls.get(message.get("tool_call_id"))
        if not call or call["name"] not in ("write_handoff", "write_plot"):
            return
        try:
            result, args = json.loads(message.get("content", "")), json.loads(call["arguments"])
        except (ValueError, TypeError):
            return
        # A proposal in tool arguments is not an effective memory until the
        # matching tool result confirms that the local draft accepted it.
        if saved(result):
            if call["name"] == "write_handoff":
                # The model wrote the complete current handoff itself. Chapter
                # operations are partial, so a changed ledger is still resent.
                self.seen["handoff"] = render_written_current(args["current"])
            else:
                previous = self.seen.get("plot", {})
                self.seen["plot"] = {
                    "enabled": True,
                    "text": args["content"],
                    "checkpoint": previous.get("checkpoint"),
                }

    def update(self, source, content, *, value=None):
        value = content if value is None else value
        if source in self.seen and self.seen[source] == value:
            return None
        if not content:
            if source not in self.seen or not self.seen[source]:
                return None
            content = CLEAR_TEXT[source]
        frame = {
            "role": "system",
            "content": content,
            "source": source,
            "_runtime_context": {"epoch": self.epoch, "value": copy.deepcopy(value)},
        }
        self.seen[source] = copy.deepcopy(value)
        self.additions.append(frame)
        return frame

    def audit(self):
        return {
            "version": VERSION,
            "epoch": self.epoch,
            "native_epoch": self.native_epoch,
            "rebuild_reason": self.reason,
            "native_replay_invalidations": self.invalidations,
            "updates": [
                {"source": m["source"], "value_sha256": fingerprint(m["_runtime_context"]["value"])}
                for m in self.additions
                if "_runtime_context" in m
            ],
        }
