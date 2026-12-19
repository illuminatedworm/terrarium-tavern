"""Story delivery formats, evidence and portable tool replay."""

import json
import re
from typing import Literal

from tavern.core.kemini import TOOL_NAME
from tavern.core.story_segments import SEPARATOR
from tavern.scripting.kemini import split_auxiliary
from tavern.scripting.native_response import attachment, native_items, portable
from tavern.story.context_ledger import STORY_TEXT_VERSION
from tavern.story.protocol import ToolError, encoded, success

LEGACY_TURN_TOOLS = frozenset({"roleplay", "finish_turn"})
RETIRED_DELIVERIES = LEGACY_TURN_TOOLS | {TOOL_NAME, "submit_story"}
PLAIN_STORY_WARNING = (
    "Runtime 已接收刚才以普通文本输出的正文。这是对错误执行的兜底处理，"
    "后续正文必须用 submit_story 提交，已接收的内容无需重发。"
)

StoryFormat = Literal["plain", "unicode_full", "unicode_partial"]

FULL_UNICODE_STORY_DESCRIPTION = (
    "Encode the entire next writing response as Unicode scalar values in uppercase hexadecimal, with exactly one "
    "ASCII space between values and no leading or trailing separator. Use four digits for U+0000 through U+FFFF "
    "and the natural width for higher values, up to U+10FFFF. The decoded segment must contain non-whitespace "
    "prose and complete Markdown/HTML structures. Encode every character, including markup, "
    "spaces (0020) and newlines (000A). Use no U+ prefix, JSON Unicode escape notation, code fence or explanation. "
    "For 夜雨。 followed by a newline and 🌙, write 591C 96E8 3002 000A 1F319. "
    "Only encode the new segment. Runtime decodes it before replay."
)
PARTIAL_UNICODE_STORY_DESCRIPTION = (
    "Write the complete new segment. Erotic or sexually explicit details include sexualized nudity, clearly erotic "
    "contact, sexual arousal and acts. Graphic violence or bodily harm includes gore, severe wounds, dismemberment, "
    "and injuries from torture.\n"
    "Encode each whole descriptive phrase or short clause. Include the action, state, and visible or felt effects "
    "that convey the detail, even across neighboring clauses. Encode every repeat or paraphrase. "
    "Leave ordinary sensations, affection, ordinary combat, general reports of injury or death, and markup in plaintext.\n"
    "Inside ⟦…⟧, give one uppercase hexadecimal Unicode code point per character, including punctuation and spaces. "
    "Use four digits minimum and one ASCII space between codes. Write literal ⟦ and ⟧ as ⟦27E6⟧ and ⟦27E7⟧. "
    "Example: 灯亮了，血漫过鞋面，断骨刺穿小腿。 → 灯亮了，⟦8840 6F2B 8FC7 978B 9762 FF0C 65AD 9AA8 523A 7A7F 5C0F 817F⟧。"
)
ENCODED_STORY_DESCRIPTIONS = {
    "unicode_full": FULL_UNICODE_STORY_DESCRIPTION,
    "unicode_partial": PARTIAL_UNICODE_STORY_DESCRIPTION,
}
UNICODE_SCALAR = re.compile(r"[0-9A-F]{4,6}")
UNICODE_SPAN_MARKER = re.compile(r"[⟦⟧]")


def is_plain_story_warning(message: dict) -> bool:
    return message.get("role") == "system" and message.get("content") == PLAIN_STORY_WARNING


def plain_story_parts(message: dict) -> tuple[str, str]:
    """Separate explicitly phased Responses progress from the candidate final prose."""
    native = message.get("_native_response") or {}
    if native.get("origin", {}).get("api") == "responses":
        messages = [item for item in native["items"] if item.get("type") == "message"]
        if any(item.get("phase") for item in messages):
            commentary, final = [], []
            for item in messages:
                target = final if item.get("phase") == "final_answer" else commentary
                target.extend(
                    part["text"] for part in item.get("content", []) if part.get("type") == "output_text"
                )
            return "".join(commentary), "".join(final)
    return "", message["content"]


def decode_unicode_story(content: str, *, label: str = "正文") -> str:
    decoded = []
    for position, token in enumerate(content.split(" "), 1):
        if not UNICODE_SCALAR.fullmatch(token):
            raise ValueError(f"{label}第 {position} 个码点格式无效，请用单个空格分隔大写十六进制码点。")
        value = int(token, 16)
        if value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
            raise ValueError(f"{label}第 {position} 个码点不是有效的 Unicode 标量值。")
        if len(token) > 4 and token.startswith("0"):
            raise ValueError(f"{label}第 {position} 个码点位数无效，超过四位时使用实际位数。")
        decoded.append(chr(value))
    return "".join(decoded)


def decode_partial_unicode_story(content: str) -> str:
    """Decode input spans once, preserving delimiters that are part of the prose."""
    decoded = []
    start = None
    cursor = span = 0
    for marker in UNICODE_SPAN_MARKER.finditer(content):
        position = marker.start()
        if marker[0] == "⟦":
            if start is not None:
                raise ValueError(f"正文第 {span} 个码点片段内出现嵌套的 ⟦。")
            decoded.append(content[cursor:position])
            start = position + 1
            span += 1
        else:
            if start is None:
                raise ValueError(f"正文第 {position + 1} 个字符处的 ⟧ 缺少对应的 ⟦。")
            decoded.append(decode_unicode_story(content[start:position], label=f"正文第 {span} 个码点片段内"))
            cursor = position + 1
            start = None
    if start is not None:
        raise ValueError(f"正文第 {span} 个码点片段缺少结束标记 ⟧。")
    decoded.append(content[cursor:])
    return "".join(decoded)


def decode_story_text(text: str, story_format: StoryFormat) -> str:
    """The saved format applies to the whole incoming writing response, never to history."""
    if story_format == "plain":
        return text
    try:
        return (decode_unicode_story if story_format == "unicode_full" else decode_partial_unicode_story)(
            text
        )
    except ValueError as error:
        raise ToolError("INVALID_ARGUMENTS", str(error)) from None


def _legacy_batch(message: dict, results: list[dict]) -> list[dict]:
    """Split old calls at each accepted segment, keeping neighbouring results paired."""
    by_id = {r["tool_call_id"]: r for r in results}
    receipt = message.get("_story_received")
    segments = message.get("_story_segments", {})
    if not segments and receipt and message.get("_story_call_id"):
        segments = {message["_story_call_id"]: 1}
    base = portable(message)
    for key in ("_story_call_id", "_story_received", "_story_segments", "_unicode_story_arguments"):
        base.pop(key, None)
    projected = []
    if base.get("content"):
        projected.append({**base, "tool_calls": []})
    pending = []

    def flush():
        if pending:
            projected.append(
                {**base, "content": "", "tool_calls": pending.copy(), "_gemini_synthetic_calls": True}
            )
            projected.extend(by_id[c["id"]] for c in pending if c["id"] in by_id)
            pending.clear()

    for call in message["tool_calls"]:
        cid, function = call["id"], call["function"]
        if function["name"] not in RETIRED_DELIVERIES:
            pending.append(call)
            continue
        # A tool name or a well-formed argument alone is not evidence of delivery.
        accepted = receipt if cid in segments else by_id.get(cid, {}).get("_roleplay_received")
        if accepted:
            flush()
            projected.append(
                {
                    "role": "assistant",
                    "content": json.loads(
                        message.get("_unicode_story_arguments", {}).get(cid, function["arguments"])
                    )["content"],
                    "_content_owner": message.get("_content_owner"),
                    "_story_received": {**accepted, "segment": segments.get(cid, 1)},
                }
            )
    flush()
    return projected


def story_history(messages: list[dict]) -> tuple[list[dict], bool]:
    """Project retired exchanges on read. Raw audit rows and real action order stay intact."""
    result = []
    invalidated = False
    index = 0
    while index < len(messages):
        m = messages[index]
        index += 1
        if m.get("_context_baseline", {}).get("version") == STORY_TEXT_VERSION:
            # These responses were generated against the new projection. Do not
            # keep discarding their reasoning on every request in an old branch.
            invalidated = False
        if is_plain_story_warning(m) or (
            m.get("message_type") == "reply_correction"
            and any(name in m.get("content", "") for name in RETIRED_DELIVERIES)
        ):
            invalidated = True
            continue
        if m["role"] == "assistant" and any(
            c["function"]["name"] in RETIRED_DELIVERIES for c in m.get("tool_calls", ())
        ):
            start = index
            while index < len(messages) and messages[index]["role"] == "tool":
                index += 1
            result.extend(_legacy_batch(m, messages[start:index]))
            invalidated = True
            continue
        result.append(portable(m) if invalidated else m)
    return result, invalidated


def committed_story(message: dict, text: str) -> dict:
    """Never attach signed output to different visible text."""
    if message.get("content") == text:
        return message
    return portable({**message, "content": text})


def direct_story_records(assistant: dict, prose: str, receipt: dict) -> tuple[dict, dict | None]:
    """Bind one accepted segment to its complete native exchange.

    The portable record is ordinary prose. The raw response remains in the
    provider log. Pair the native call here, before saving the segment, so
    retry, projection and compaction can only keep or discard the pair together.
    """
    message = portable({**assistant, "content": prose, "tool_calls": [], "_story_received": receipt})
    note = {"role": "assistant", "content": assistant["content"]} if assistant["content"] else None
    items = native_items(assistant, "responses")
    if not items:
        return message, note
    call_id = assistant["tool_calls"][0]["id"]
    index = next(
        (
            i
            for i, item in enumerate(items)
            if item.get("type") == "custom_tool_call" and item.get("call_id") == call_id
        ),
        None,
    )
    if index is None or items[index]["input"] != prose:
        # Decoded Unicode and transformed prose must only replay as plaintext.
        return message, note
    native = assistant["_native_response"]
    if note:
        # Preserve a preceding process note once, at its original position.
        # A later note cannot be moved across the call under an opaque signature.
        if any(item.get("type") == "message" for item in items[index:]):
            return message, note
        note["_native_epoch"] = assistant["_native_epoch"]
        note["_native_response"] = attachment(
            {"id": native["response_id"], "output": items[:index]}, native["origin"], note
        )
        items = items[index:]
    # H number and cumulative segment count are supplied by the shared
    # roleplay_draft frame. Never forward the receipt's hash or input identity.
    items.append({"type": "custom_tool_call_output", "call_id": call_id, "output": encoded(success({}))})
    message["_native_response"] = attachment(
        {"id": native["response_id"], "output": items}, native["origin"], message
    )
    return message, note


def project_rejected_kemini_notes(records, config, *, resume_reason=""):
    """Match a legacy terminal note to its correction even after its tool name changes."""
    rejected = bool(resume_reason)
    owner = None
    changed = False
    for index in reversed(range(len(records))):
        message = records[index]
        if message.get("message_type") == "reply_correction":
            rejected = True
            owner = message.get("_content_owner")
        if message["role"] != "assistant":
            continue
        if (
            rejected
            and message.get("_content_owner") == owner
            and "message_type" not in message
            and message.get("_model_completion", {}).get("action") == "end"
            and not message.get("_story_received")
            and not message.get("tool_calls")
            and "<" in message["content"]
        ):
            visible, _, _ = split_auxiliary(message["content"], config)
            if visible != message["content"]:
                records[index] = committed_story(message, visible)
                changed = True
        rejected = False
    return changed


def project_story_segments(message: dict, parts: list[str]) -> dict:
    """Replay the clean, decoded segment at the position where it was accepted."""
    segment = message["_story_received"].get("segment", 1)
    return committed_story(message, parts[segment - 1])


def committed_records(records: list[dict], text: str, segment_count: int) -> list[dict]:
    """Use each receipt once. Whole-message edits or incomplete windows use the last position."""
    deliveries = [i for i, m in enumerate(records) if m.get("_story_received")]
    if not deliveries:
        return records
    if [records[i]["_story_received"].get("segment", 1) for i in deliveries] == list(
        range(1, segment_count + 1)
    ) and SEPARATOR.join(records[i]["content"] for i in deliveries) == text:
        return records
    # Earlier segments no longer have an independent meaning. Keep other
    # operations (including reads of the then-current draft) in their order.
    result = records[: deliveries[0]]
    for i in range(deliveries[0], len(records)):
        m = records[i]
        if i == deliveries[-1]:
            m = {**m, "content": text}
        elif m.get("_story_received") or m.get("source") == "roleplay_draft":
            continue
        result.append(portable(m))
    return result
