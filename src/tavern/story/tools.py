"""Typed tools over a turn draft; storage identities never become model arguments."""

import re
from heapq import nlargest
from typing import Annotated, Any, Literal

import jsonpatch
import jsonpointer
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from tavern.chatgpt.models import native_tool_names
from tavern.core.async_io import run_io
from tavern.core.channels import provider_channel
from tavern.core.history_refs import SOURCE_REFERENCE_LIMIT, message_at, message_ref, parse_span_ref
from tavern.core.model_view import state_for_model
from tavern.core.models import Settings
from tavern.core.ooc import with_ooc
from tavern.core.story_segments import MAX_SEGMENTS
from tavern.core.tokens import count_text
from tavern.media.config import SPECS as MEDIA_SPECS
from tavern.media.config import (
    LegacySpeechArguments,
    MediaConfig,
    enabled_tools,
    image_reference_limit,
    image_sizes,
)
from tavern.novel.tools import MAIN_SPECS
from tavern.scripting.calculation import (
    DICE_GRAMMAR,
    FORMULA,
    MAX_CHECKS,
    MAX_FORMULA,
    MAX_LABEL,
    ROLL_TOOLS,
    CalculationError,
    calculate,
    roll_dice,
)
from tavern.scripting.custom_tools import custom_tool
from tavern.scripting.protocols import tool_spec
from tavern.scripting.runtime import RuntimeRollbackError
from tavern.scripting.state_patch import InvalidStatePatch, InvalidStatePath, ProtectedStateField, stage
from tavern.story.argument_errors import ToolArgumentError
from tavern.story.config import StoryConfig
from tavern.story.content import CharacterRead, ContentEditor, ContentRevision, LoreRead, entry_view
from tavern.story.delivery import (
    ENCODED_STORY_DESCRIPTIONS,
    StoryFormat,
    decode_story_text,
)
from tavern.story.handoff import (
    HandoffError,
    HandoffWrite,
    apply_write,
    chapter_index,
    check_limits,
    require_coverage,
)
from tavern.story.lore import read_present_lore
from tavern.story.protocol import ToolError, TurnError, encoded, success
from tavern.story.read_guards import DraftReads, state_scope
from tavern.story.state import note_search_rows, note_view, rollover, rollover_start
from tavern.story.visuals import DESCRIPTION as VISUAL_DESCRIPTION
from tavern.story.visuals import PresentUI, successful_specs, validate_spec


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LegacyStory(Arguments):
    content: str = Field(
        min_length=1,
        description="New story segment to append, without repeating prior segments or process commentary. "
        "Must contain non-whitespace text and complete Markdown/HTML structures.",
    )

    @field_validator("content")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("正文不能为空白")
        return value


class Query(Arguments):
    query: str = Field(min_length=1, max_length=1000, description="Search text or retrieval clues.")


class LoreFullRead(Arguments):
    refs: list[Annotated[str, Field(pattern=r"^L[1-9]\d*$")]] = Field(
        min_length=1, description="One or more L handles from worldbook entries present in this context."
    )


class Calculation(Arguments):
    code: str = Field(
        min_length=1,
        max_length=8192,
        description="JavaScript expression or statements with an explicit return. 1–8192 Unicode characters.",
    )
    summary: bool = Field(
        default=False,
        description="Set true before a simulation to return only the program value and omit individual dice receipts.",
    )
    commentary: str = Field(
        default="",
        max_length=2000,
        description="Optional note for the player, displayed with this calculation in the activity log.",
    )


class DiceCheck(Arguments):
    label: str = Field(
        default="",
        max_length=MAX_LABEL,
        pattern=r"^[^:：\x00-\x1f\x7f]*$",
        description="Optional player-facing name without colons or control characters.",
    )
    formula: str = Field(
        min_length=1,
        max_length=MAX_FORMULA,
        pattern=rf"^{FORMULA}$",
        description="One Roll20 expression containing dice, e.g. 2d20kh1+3.",
    )

    @field_validator("formula")
    @classmethod
    def trim_spaces(cls, formula: str) -> str:
        # The Roll20 parser treats a space after the label as a syntax error.
        return formula.strip(" ")


class RollDice(Arguments):
    checks: list[DiceCheck] = Field(
        min_length=1,
        max_length=MAX_CHECKS,
        description="Checks in order. Each receives its own total and actual die faces.",
    )


class RetrievalQuery(Arguments):
    query: str = Field(
        max_length=1000,
        description="Replace next-turn retrieval clues; empty string clears this turn's clues.",
    )


class Search(Query):
    limit: int = Field(default=5, ge=1, le=10, description="Maximum number of matches.")


class Read(Arguments):
    ref: str = Field(
        min_length=1, max_length=80, description="Reference, note key, or character field to read."
    )


HISTORY_SPAN = 8


class HistoryRead(Read):
    ref: str = Field(
        min_length=1,
        max_length=80,
        description=f"H reference or closed span from search_history, retained context or handoff, e.g. H1 or H52-H58; at most {HISTORY_SPAN} messages per span, all in the current branch.",
    )


class NoteRead(Arguments):
    key: str = Field(
        min_length=1,
        max_length=80,
        description="Exact existing note key, e.g. relationships/guide; accepts active or archived notes, not H/L references.",
    )


class Plot(Arguments):
    content: str = Field(
        min_length=1,
        max_length=64000,
        description="Complete updated author-level outline, built on the current one; future possibilities, not established story facts. Must contain non-whitespace text.",
    )


class NewContext(Arguments):
    handoff: HandoffWrite | None = Field(
        default=None,
        description="Omit or pass null to keep the current handoff. When given, it has write_handoff's format and current is the complete replacement.",
    )
    keep_recent: int = Field(
        default=2,
        ge=0,
        le=12,
        description="Committed dialogue messages to keep (0-12 inclusive, default 2). Count backward from the end of the original history range, then round up to whole exchanges. This turn's input and accepted story stay separately.",
    )


class Note(Arguments):
    key: str = Field(
        min_length=1,
        max_length=80,
        pattern=r"^[\w\-/ .\u4e00-\u9fff]+$",
        description="Meaningful, stable note key.",
    )
    content: str = Field(
        min_length=1,
        max_length=64000,
        description="Complete updated note text, built on the current note when the key exists; must contain non-whitespace text.",
    )
    kind: Literal["fact", "hypothesis", "plan"] = Field(
        description="fact: backed by H sources. hypothesis: uncertain. plan: a character's in-story intention, not an author outline."
    )
    sources: list[str] = Field(
        default_factory=list,
        max_length=SOURCE_REFERENCE_LIMIT,
        description="H references from this branch, including the current user input. Required for kind=fact.",
    )


class NoteKey(Arguments):
    key: str = Field(min_length=1, max_length=80, description="Existing note key.")


PATCH_GUIDANCE = (
    "JSON Patch operations, each with op and path. op is add, remove, replace, move, copy or test. "
    "add/replace/test need value (any JSON, including null); move/copy need from; remove needs only path. "
    "Paths are slash-separated JSON Pointers, not dot paths: escape ~ as ~0 and / as ~1 inside keys. "
    "Array indices start at 0; add with a final /- appends. An empty path targets the root. "
    "remove, replace, test and from need an existing target; add needs an existing parent."
)


class ValueOperation(Arguments):
    op: Literal["add", "replace", "test"] = Field(description="Operation that supplies a JSON value.")
    path: str = Field(description="Target JSON Pointer relative to stat_data.")
    value: Any = Field(description="JSON value, including null.")


class FromOperation(Arguments):
    op: Literal["move", "copy"] = Field(description="Operation that reads another location.")
    path: str = Field(description="Target JSON Pointer relative to stat_data.")
    from_: str = Field(alias="from", description="Source JSON Pointer relative to stat_data.")


class RemoveOperation(Arguments):
    op: Literal["remove"] = Field(description="Remove an existing value.")
    path: str = Field(description="Target JSON Pointer relative to stat_data.")


StateOperation = Annotated[ValueOperation | FromOperation | RemoveOperation, Field(discriminator="op")]


class StatePatch(Arguments):
    operations: list[StateOperation] = Field(
        max_length=100, description=PATCH_GUIDANCE + " Empty array means no changes."
    )
    comment: str = Field(
        min_length=1, max_length=2000, description="Brief user-facing comment about this operation."
    )


class StateRead(Arguments):
    path: str = Field(
        default="",
        max_length=200,
        description="JSON Pointer relative to the selected scope, e.g. /hp or /items/0/name. Escape ~ as ~0 and / as ~1 in keys. Empty reads the complete scope; missing paths return null.",
    )
    scope: Literal["mvu", "full", "other"] = Field(
        default="mvu",
        description="mvu reads stat_data, matching patch_state paths. full reads all model-visible runtime state, including stat_data. other reads that state with the top-level stat_data field excluded. Internal bookkeeping is hidden in every scope.",
    )

    @field_validator("scope", mode="before")
    @classmethod
    def legacy_scope(cls, value):
        return state_scope(value)


RESULT_FIELDS = {
    "recall_lore": {"include_ref": False, "include_title": True},
    "search_history": {"include_preview": True},
    "read_history": {"include_metadata": True},
    "search_notes": {"include_preview": True},
    "read_note": {"include_metadata": True},
    "read_state": {"include_metadata": True},
    "read_character": {"include_metadata": True},
}


def result_field(session, tool, field):
    return session.get("tool_result_options", {}).get(tool, {}).get(field, RESULT_FIELDS[tool][field])


# Insertion order is the API order; keep it aligned with StoryTools.vue groups.
SPECS = {
    "find_lore_for_edit": (
        Search,
        "Find worldbook entries to edit. For background while writing, use recall_lore instead.\n"
        "Matches literal text in titles, keywords and content, including disabled entries; query=* lists entries. "
        "Returns L handles with short previews for locating targets; use read_lore_entry to see an entry in full. "
        "Script and variable-rule entries are not listed.",
    ),
    "read_lore_entry": (
        LoreRead,
        "Read one worldbook entry in full by L handle: title, content, keys, secondary_keys and enabled. "
        "Script, variable-rule and initialization entries are protected and cannot be read.",
    ),
    "recall_lore": (
        Query,
        "Look up worldbook background for the story. To find entries to edit, use find_lore_for_edit.\n"
        "Write a short, self-contained query in the worldbook's language. Each match has an L handle "
        "and either a preview of its opening or its complete text. Use read_lore_full for details beyond a preview. "
        "Entries already in this context are left out, and entry conditions, cooldowns or relevance limits may leave no matches. "
        "Only complete current text counts as evidence for editing.",
    ),
    "read_lore_full": (
        LoreFullRead,
        "Read the complete frozen story text of one or more admitted worldbook entries by L handle. "
        "Use only when details beyond a preview are needed. Returns entries in requested order.",
    ),
    "revise_content": (
        ContentRevision,
        "Edit character settings and worldbook entries with semantic actions: set_character, add_lore, update_lore "
        "and remove_lore. Use these actions, not JSON Patch or storage IDs.\n"
        "Only for turns whose instructions authorize content edits; authorization from earlier turns does not "
        "carry over, and calls without it are REJECTED.\n"
        "Omitted properties stay unchanged, and a failed batch changes nothing. Success returns the final contents of "
        "each changed target, which count as current for later edits. Script-bearing targets and execution settings "
        "are protected.",
    ),
    "search_history": (
        Search,
        "Search this branch's dialogue by literal text. Use short fragments; query=* lists recent messages. "
        "Returns H references with optional previews; use read_history for the full text. Earlier tool calls are not searchable.",
    ),
    "read_history": (
        HistoryRead,
        "Read original dialogue in full by H reference (H12) or closed span (H12-H18), including the current user input. "
        "A span returns every message in order.",
    ),
    "search_notes": (
        Search,
        "Search active notes by literal text in keys or content; query=* lists notes. Returns keys with optional previews. "
        "Note contents are not automatically injected; use read_note for the full text.",
    ),
    "read_note": (
        NoteRead,
        "Read a note in full by key, including archived notes. Metadata may include kind and H sources.",
    ),
    "write_note": (
        Note,
        "Create a note or fully replace one by key. Updates are cumulative: start from the note's current text, keep "
        "information that is still valid, and record how things happened and changed, not just the current state. "
        "Attribute claims to whoever made them, keep uncertainty visible, and "
        "treat retracted information as no longer valid.\n"
        "kind: fact needs H sources from this branch; hypothesis marks uncertainty; plan records a character's own "
        "intentions inside the story. Author-level outlines belong in write_plot.\n"
        "Writing to an archived key reactivates it.",
    ),
    "archive_note": (
        NoteKey,
        "Archive a note that is no longer relevant. It drops out of normal searches but stays readable by key; "
        "nothing is deleted. Writing to the same key reactivates it.",
    ),
    "write_plot": (
        Plot,
        "Create or fully replace this branch's author-level outline. Build on <tavern_plot> or your later "
        "successful write, preserving its structure and all still-valid material. Keep each anchor (锚点) and its "
        "severity (冷酷度) unchanged until fulfilled or the user asks out of character to change it.\n"
        "Other plans are revisable possibilities. Keep the outline separate from established events, character "
        "knowledge and decisions reserved for the user.",
    ),
    "write_handoff": (
        HandoffWrite,
        "Update the handoff in this window. Use the latest <tavern_memory> or your later successful write. "
        "Recheck points flagged for changed sources.\n"
        "- Append chapters for lasting events, relationship changes, promises, debts, secrets and who knows them, "
        "and recurring people, items or places. One-off details remain available via read_history.\n"
        "- For add, give a title and points. Omit through to cover unarchived history through the last committed "
        "message. Set through only to split chapters deliberately. Use revise for corrections and merge the oldest "
        "adjacent chapters near the total limit.\n"
        "- Replace current in full with the scene, relationships, constraints, unresolved issues and tone. Keep events "
        "in chapters and detailed notes and the plot outline in their own records.\n"
        "- Refs are optional for precise lookup. Chapter refs stay within their chapter. Current may cite any H "
        "readable with read_history, including this turn's input and accepted story.",
    ),
    "new_context": (
        NewContext,
        "Call alone to switch windows. A mixed batch is rejected in full. Earlier tool calls leave the window, "
        "and the turn continues with its remaining call budget.\n"
        "- Switch only on a runtime context notice. On a budget reminder, plan to switch at a natural break. "
        "On a forced-rollover notice, switch now.\n"
        "- Count keep_recent backward from the LAST committed H in the original history range (原始历史), rounding "
        "up to whole exchanges. This turn's user input and accepted story stay separately and use none of that count. "
        "With history H1-H9, input H10 and accepted story H11, keep_recent=2 keeps H8-H9 plus H10-H11. "
        "The last departing message is H7.\n"
        "- If chapters cover everything leaving, use just keep_recent. Otherwise add a chapter for the uncovered "
        "lasting events and changes. Give its title and points and omit through so the runtime sets the endpoint. "
        "Chapter refs must stay inside that chapter.\n"
        "- When supplying handoff, include current in full, covering the scene, relationships, constraints, open "
        "issues and tone. Refs are optional. Current may cite any H readable with read_history, including this "
        "turn's accepted story. Keep full notes and the plot outline separate.",
    ),
    "read_state": (
        StateRead,
        "Read runtime variables by JSON Pointer.\n"
        "- scope=mvu (default): the MVU variables (stat_data), with the same paths as patch_state, e.g. /hp.\n"
        "- scope=full: all visible runtime state, including stat_data.\n"
        "- scope=other: everything except stat_data.\n"
        'An empty path reads the whole scope. To refresh all MVU variables before patching, use path="" and scope="mvu".',
    ),
    "patch_state": (
        StatePatch,
        "Apply MVU JSON Patch only with this turn's authorization. When variable updates are authorized, submit "
        "at least one successful patch this turn (validation failures may be corrected and retried and do not count "
        "as success). If nothing changed, submit operations=[]. An empty patch needs no prior read.\n"
        "Paths are relative to stat_data (e.g. /hp). Follow the latest <mvu_rules>, match values to the final story "
        "and cite story evidence in comment. Keep MVU blocks out of the prose.",
    ),
    "read_character": (
        CharacterRead,
        "Read one character setting in full: name, description, personality, scenario, mes_example, system_prompt "
        "or post_history_instructions. Missing fields return null; script-bearing fields are protected.",
    ),
    "set_retrieval_query": (
        RetrievalQuery,
        "Set clues for next turn's automatic worldbook lookup: the scenes, people, places or unresolved issues likely "
        "to matter, with anticipated events marked as anticipated. The last successful call this turn wins; "
        'query="" clears this turn\'s clues without touching earlier turns. Clues never appear in the story.',
    ),
    "roll_dice": (
        RollDice,
        "Roll one or more checks in order. Follow the applicable game rules. Returns totals, actual faces "
        "and kept/dropped dice. Use Roll20 notation: arithmetic, kh/kl/dh/dl, r/ro, !/!!/!p, "
        "success counts (8d10>8 counts 8 or higher). Use calculate for programs and bulk simulations. "
        f"Limits: 1–{MAX_CHECKS} checks, {MAX_LABEL} characters per label, {MAX_FORMULA} ASCII characters per formula, "
        "1–1000000 sides per numbered die, 256 individual dice including rerolls across the call, 32 KiB result.",
    ),
    "calculate": (
        Calculation,
        "Compute a JSON value in fresh, isolated JavaScript with Math.random() and roll(formula). "
        "Prefer roll_dice for ordinary checks. Supply all program inputs in code. "
        "For roll('4d6kh3').total + 3, the runtime records actual dice and kept/dropped results. "
        "Roll20 syntax supports arithmetic, kh/kl/dh/dl, r/ro, !/!!/!p and success counts (8d10>8 counts 8 or higher). "
        "Follow any applicable rules when choosing rolls. Summary mode is for bulk statistics. "
        "Limits per call: 1200 ms in JavaScript, 16 MiB guest heap, 32 KiB JSON result, "
        "256 individual dice in detail or 20000 in summary, 1–1000000 sides per numbered die, "
        "1–256 UTF-16 code units per formula (inclusive).",
    ),
}


SPECS.update(MAIN_SPECS)
SPECS.update(MEDIA_SPECS)
SPECS["begin_story"] = (
    Arguments,
    "Start one new story segment. Call alone with {}. After success, write only the new story text in the "
    "next response, with no tool calls. Wait for the receipt before using more tools. Usually write the "
    f"whole reply in one segment. At most {MAX_SEGMENTS} accepted segments per turn. "
    "Never repeat or change accepted prose. Other tools may run before, between or after segments.",
)
SPECS["present_ui"] = (PresentUI, VISUAL_DESCRIPTION)

# A transport for one accepted segment, never an independently executable
# business tool. It occupies the same catalog slot as the staged opening.
DIRECT_STORY_DESCRIPTION = (
    "Deliver one complete new story segment as raw text. Call alone. Do not wrap it in JSON, "
    "add a preface or repeat earlier segments. Preserve paragraph breaks and complete Markdown or HTML. "
    f"Usually deliver the entire reply at once. At most {MAX_SEGMENTS} accepted segments per turn. "
    "Wait for the receipt before using other tools or ending the turn."
)


def new_story_format(session: dict, settings: Settings | None) -> StoryFormat:
    document = settings._settings_source if settings is not None else None
    if session.get("unicode_story") and document and document.shared.unicode_story_enabled:
        return "unicode_partial"
    return "plain"


def tool_definitions(
    session,
    config=None,
    *,
    settings=None,
    catalog=False,
    story_format: StoryFormat | None = None,
    staged_delivery: bool = False,
):
    # Only tool settings and related features determine the model's catalog.
    # Per-turn authorization belongs to execution, keeping cached prefixes stable.
    config = config or StoryConfig()
    names = set(SPECS)
    media = MediaConfig.model_validate(session.get("media_config", {}))
    if not catalog and not session.get("novel_enabled"):
        names.difference_update(MAIN_SPECS)
    if session.get("context_strategy") == "openai_compact":
        names.difference_update({"new_context", "write_handoff"})
    if not catalog:
        names.difference_update(session.get("disabled_tools", []))
        if "calculate" not in names:
            names.discard("roll_dice")
        names.difference_update(MEDIA_SPECS)
        names.update(enabled_tools(media))
        # This capability has one player-facing switch, not two conflicting ones.
        if session.get("plot_enabled", False):
            names.add("write_plot")
        else:
            names.discard("write_plot")
    names.add("begin_story")
    names.add("read_lore_full")
    kemini = settings is not None and settings.kemini.enabled
    native = native_tool_names(settings) if settings is not None else set()
    direct = not staged_delivery and "write_story" in native
    if story_format is None:
        story_format = new_story_format(session, settings)
    if kemini:
        names.discard("present_ui")
    limits = {
        "write_handoff": f" Limits: current {config.handoff_tokens} tokens, each chapter {config.chapter_tokens}, all chapters {config.chapters_total_tokens}.",
        "new_context": f" Limits: current {config.handoff_tokens} tokens, each chapter {config.chapter_tokens}, all chapters {config.chapters_total_tokens}.",
        "write_note": f" Content limit: {config.note_tokens} tokens.",
        "write_plot": f" Content limit: {config.plot_tokens} tokens.",
    }
    if settings is not None:
        mechanisms = {
            "keyword": "keyword",
            "bm25": "BM25",
            "embedding": "semantic",
        }
        channels = list(dict.fromkeys(settings.retrieval.channels))
        labels = [mechanisms[c] for c in channels]
        channel_names = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
        mechanism = " Uses " + channel_names + " recall."
        if settings.local_models.reranker_enabled:
            mechanism += " Reranking orders and filters candidates by relevance."
        limits["recall_lore"] = mechanism
    if story_format != "plain":
        limits["begin_story"] = " " + ENCODED_STORY_DESCRIPTIONS[story_format]
    if kemini:
        limits["begin_story"] = limits.get("begin_story", "") + (
            " Encode the complete Interleaving output, including tags and auxiliary sections."
            if story_format == "unicode_full"
            else " Include the requested Interleaving tags and auxiliary sections in the writing response."
        )
    result = []
    for name, (model, description) in SPECS.items():
        if name not in names:
            continue
        if direct and name == "begin_story":
            result.append(custom_tool("write_story", DIRECT_STORY_DESCRIPTION + limits.get(name, "")))
            continue
        if direct and name == "present_ui":
            description = description.replace("begin_story", "write_story")
        if name == "roll_dice" and name in native:
            result.append(
                custom_tool(
                    name,
                    description + " Send one formula per line, optionally with a label and colon. "
                    "Example of two checks:\nStealth:2d20kh1+3\nWatch:1d20+2",
                    grammar=DICE_GRAMMAR,
                )
            )
            continue
        parameters = model.model_json_schema()
        if name == "generate_image":
            fields = parameters["properties"]
            fields["size"]["enum"] = list(image_sizes(media.image))
            limit = image_reference_limit(media.image)
            fields["references"].update(
                maxItems=limit,
                description=f"Optional authorized I references, at most {limit}; default none.",
            )
        description += limits.get(name, "")
        if name == "write_plot" and name in native:
            # Keep the same Plot validation and budget after decoding the native text input.
            content = parameters["properties"]["content"]
            result.append(
                custom_tool(
                    name,
                    f"{description} Pass the complete outline as raw text without a JSON wrapper. "
                    f"Use {content['minLength']}–{content['maxLength']} Unicode characters inclusive, "
                    "including at least one non-whitespace character.",
                )
            )
            continue
        function = {"name": name, "description": description, "parameters": parameters}
        if name == "begin_story" and settings is not None and provider_channel(settings) == "chatgpt":
            # An empty object is fully specified. Other tools allow omitted optional fields.
            parameters["required"] = []
            function["strict"] = True
        result.append({"type": "function", "function": function})
    return result


class AgentTools:
    def __init__(self, owner, *, replay_speech_voice: bool = False):
        self.owner = owner
        self.replay_speech_voice = replay_speech_voice
        self.reads = DraftReads(owner)
        self.content = ContentEditor(owner, self.reads)

    def cap_text(self, content, maximum, label):
        if not content.strip() or count_text(content, self.owner.settings) > maximum:
            raise ToolError("CONTENT_LIMIT", f"{label}不能为空，且须在 {maximum} tokens 内；请自行精简")

    def read(self, text, *, wrap=str, **metadata):
        return {**metadata, "text": wrap(text)}

    def archive(self, start=0, end=None):
        return [
            {"ref": message_ref(position), "role": m["role"], "text": with_ooc(m["raw"], m.get("ooc", ""))}
            for position, m in enumerate(self.owner.source_history[start:end], start + 1)
        ]

    def search(self, rows, query, limit, *, include_preview=True):
        query = query.casefold()
        terms = set(re.findall(r"\w+", query))

        def score(row):
            text = (row.get("key", "") + " " + row["text"]).casefold()
            return sum(term in text for term in terms) + 2 * (query in text)

        if query == "*":
            # A Markdown asterisk in an old message is not a stronger match
            # than the newest message for the "list recent" operation.
            chosen = reversed(rows[-limit:])
        else:
            ranked = nlargest(limit, ((score(row), i, row) for i, row in enumerate(rows)))
            chosen = (row for rank, _, row in ranked if rank)
        results = []
        for row in chosen:
            item = {k: v for k, v in row.items() if k != "text"}
            if include_preview:
                text = row["text"]
                folded = text.casefold() if terms else ""
                at = max(0, min((pos for t in terms if (pos := folded.find(t)) >= 0), default=0) - 80)
                item["preview"] = text[at : at + 400]
            results.append(item)
        return {"matches": results, **({"notice": "使用 read 工具读取完整原文。"} if results else {})}

    async def execute(self, name, arguments: str):
        data = await self._execute(name, arguments)
        return success(self.owner.model_view.expose(data, authored=name in ROLL_TOOLS))

    async def resume_submission(self, arguments: str) -> tuple[dict, str]:
        """Only an unfinished response saved under the previous contract can use this path."""
        try:
            args = LegacyStory.model_validate_json(arguments)
        except ValidationError as error:
            raise ToolArgumentError("submit_story", LegacyStory, error) from None
        text = decode_story_text(args.content, self.owner.story_format)
        return await self.owner.receive_story(text), text

    async def _execute(self, name, arguments):
        owner = self.owner
        if name not in SPECS:
            raise ToolError("UNKNOWN_TOOL", f"工具不存在：{name}；请使用本轮提供的工具名称")
        allowed = {tool_spec(t)["name"] for t in owner.definitions}
        if name not in allowed:
            raise ToolError("PERMISSION_DENIED", "当前模式或授权不允许此工具")
        if name == "patch_state":
            if not owner.request.update_variables:
                raise ToolError("PERMISSION_DENIED", "本轮未要求更新 MVU 变量，不允许调用 patch_state")
        if name == "revise_content" and not owner.request.allow_content_edit:
            raise ToolError("PERMISSION_DENIED", "本轮未授权修改设定，不允许调用 revise_content")
        model = SPECS[name][0]
        if self.replay_speech_voice and name == "generate_speech":
            model = LegacySpeechArguments
        try:
            args = model.model_validate_json(arguments)
        except ValidationError as error:
            raise ToolArgumentError(name, model, error) from None
        if name in ROLL_TOOLS:
            try:
                if name == "roll_dice":
                    return await roll_dice([check.model_dump() for check in args.checks])
                return await calculate(args.code, args.summary)
            except CalculationError as error:
                raise ToolError("INVALID_ARGUMENTS", owner.model_view.text(str(error))) from None
        state = owner.state
        if name in MEDIA_SPECS:
            return await run_io(owner.media.execute, name, args)
        if name == "present_ui":
            if len(successful_specs(item["message"] for item in owner.new_trace)) >= 3:
                raise ToolError("CONTENT_LIMIT", "本轮已接收三份图形；保留已有产物，完成正文后结束。")
            try:
                validate_spec(args.spec)
            except ValueError as error:
                raise ToolError("INVALID_ARGUMENTS", str(error)) from None
            return {
                "saved_to_draft": True,
                "message": "图形已接收，随本轮正文统一提交；界面操作仅改变本地显示或填写输入框。",
            }
        if name == "begin_story":
            count = len(owner.story["breaks"]) + 1 if owner.story is not None else 0
            if count >= MAX_SEGMENTS:
                raise ToolError("STORY_LIMIT_REACHED", f"本轮已接收 {MAX_SEGMENTS} 段正文，不能再追加。")
            # Even a native stop with a call must leave the next response pending.
            owner.awaiting_story = True
            owner.model_completed = False
            message = f"已开写第 {count + 1} 段。下一次回复只写本段新增正文，不调用工具。"
            if provider_channel(owner.settings) == "chatgpt":
                # Put this at the opening, without changing a cached prefix.
                # A Responses model can otherwise write the story as a progress
                # note and close the same response with just the end signal.
                message += (
                    "只发一条最终回答（final_answer），内容仅为正文原文。不要发 commentary，不要附加“完成”。"
                    "等收到正文接收回执后再收尾或使用工具。"
                )
            else:
                message += "接收后可继续使用工具。"
            return {"segment": count + 1, "message": message}
        if name in MAIN_SPECS:
            if owner.novel is None:
                raise ToolError("PERMISSION_DENIED", "资料调查服务不可用")
            return await owner.novel.execute(owner, name, args)
        if name == "find_lore_for_edit":
            rows = [
                {
                    "ref": row["ref"],
                    "title": row["title"],
                    "text": row["title"]
                    + " "
                    + " ".join(row["keys"] + row["secondary_keys"])
                    + " "
                    + row["content"],
                }
                for row in self.content.rows()
            ]
            result = self.search(rows, args.query, args.limit)
            result["notice"] = "preview 仅用于定位；需要了解或核对目标完整内容时，使用 read_lore_entry。"
            return owner.model_view.expose(result)
        if name == "read_lore_entry":
            _, raw, entry = self.content.resolve(args.ref)
            result = owner.model_view.expose({"ref": args.ref, **entry_view(entry)})
            self.reads.read_entry(args.ref, raw)
            return result
        if name == "recall_lore":
            return await owner.retrieve(
                args.query,
                source="agent",
                include_ref=result_field(owner.session, name, "include_ref"),
                include_title=result_field(owner.session, name, "include_title"),
            )
        if name == "read_lore_full":
            return read_present_lore(owner, args.refs)
        if name == "search_history":
            start = max(0, len(owner.source_history) - args.limit) if args.query == "*" else 0
            return self.search(
                self.archive(start),
                args.query,
                args.limit,
                include_preview=result_field(owner.session, name, "include_preview"),
            )
        if name == "read_history":
            span = parse_span_ref(args.ref)
            if span is None or span[1] > len(owner.source_history):
                raise ToolError("INVALID_REFERENCE", "当前分支没有此历史引用或区间")
            if span[1] - span[0] >= HISTORY_SPAN:
                raise ToolError(
                    "INVALID_ARGUMENTS",
                    f"一次最多读取 {HISTORY_SPAN} 条原文；请拆成多个不超过 {HISTORY_SPAN} 条的区间",
                )
            include = result_field(owner.session, name, "include_metadata")
            # Every message of a span is complete and in branch order; the
            # user's metadata switch applies to each, as to a single read.
            selected = [
                self.read(row["text"], **({"ref": row["ref"], "role": row["role"]} if include else {}))
                for row in self.archive(span[0] - 1, span[1])
            ]
            if any(tool_spec(t)["name"] in ("view_image", "generate_image") for t in owner.definitions):
                sources = owner.source_history[span[0] - 1 : span[1]]
                images = await run_io(owner.media.historical_images, [m["id"] for m in sources])
                for item, source in zip(selected, sources, strict=True):
                    if source["id"] in images:
                        item["images"] = images[source["id"]]
            return {"messages": selected} if span[0] < span[1] else selected[0]
        if name in ("write_handoff", "new_context"):
            history = owner.history
            archive_through = (
                rollover_start(state, history, args.keep_recent) if name == "new_context" else len(history)
            )
            write = args.handoff if name == "new_context" else args
            handoff = state["handoff"]
            try:
                if write is not None:
                    handoff = apply_write(
                        handoff,
                        write,
                        history,
                        archive_through=archive_through,
                        source_history=owner.source_history,
                    )
                    check_limits(handoff, owner.source_history, owner.settings.story_config, owner.settings)
                if name == "new_context":
                    require_coverage(handoff, history, archive_through)
            except HandoffError as error:
                raise ToolError(error.code, str(error)) from error
            if name == "new_context":
                rollover(state, history, handoff if write is not None else None, args.keep_recent)
                owner.rolled = True
            else:
                state["handoff"] = {**handoff, "revision": state["handoff"]["revision"] + 1}
            return {
                "saved_to_draft": True,
                "window": state["window"]["number"],
                # Current C numbering, so a later call in this window can revise or merge.
                "chapters": chapter_index(handoff, history),
                "notice": "正文完成后与本回合统一提交。",
            }
        if name == "write_plot":
            self.cap_text(args.content, owner.settings.story_config.plot_tokens, "剧情规划")
            state["plot"] = {"text": args.content, "revision": state.get("plot", {}).get("revision", 0) + 1}
            return {"saved_to_draft": True}
        if name == "search_notes":
            rows = note_search_rows(
                state["notes"],
                owner.source_history,
                pending_reply_id=owner.output_id if owner.story is None else None,
            )
            return self.search(
                rows,
                args.query,
                args.limit,
                include_preview=result_field(owner.session, name, "include_preview"),
            )
        if name == "read_note":
            note = state["notes"].get(args.key)
            if note is None:
                raise ToolError("INVALID_REFERENCE", "笔记 key 不存在")
            meta = note_view(
                note,
                owner.source_history,
                pending_reply_id=owner.output_id if owner.story is None else None,
            )
            meta.pop("revision")
            notice = meta.pop("notice", None)
            self.reads.read_note(args.key)
            return self.read(
                meta.pop("content"),
                **(meta if result_field(owner.session, name, "include_metadata") else {}),
                # A withdrawn source affects interpretation even when optional
                # note metadata is hidden.
                **({"notice": notice} if notice else {}),
            )
        if name == "write_note":
            self.cap_text(args.content, owner.settings.story_config.note_tokens, "笔记")
            self.reads.require_note(args.key)
            old = state["notes"].get(args.key, {})
            if args.kind == "fact" and not args.sources:
                raise ToolError(
                    "INVALID_ARGUMENTS",
                    "fact 必须提供当前分支有效的 H 原文依据；尚未确立的内容请用 hypothesis/plan",
                )
            sources = []
            for ref in dict.fromkeys(args.sources):
                source = message_at(owner.source_history, ref)
                if source is None:
                    raise ToolError(
                        "INVALID_REFERENCE", "sources 包含当前分支无效的历史引用；请使用有效的 H 引用"
                    )
                sources.append({"message_id": source["id"]})
            state["notes"][args.key] = {
                "key": args.key,
                "content": args.content,
                "kind": args.kind,
                "status": "active",
                "revision": old.get("revision", 0) + 1,
                "sources": sources,
            }
            # The full replacement is already present in the model's tool call.
            self.reads.read_note(args.key)
            return {"key": args.key, "saved_to_draft": True}
        if name == "archive_note":
            if args.key not in state["notes"]:
                raise ToolError("INVALID_REFERENCE", "笔记 key 不存在")
            self.reads.require_note(args.key)
            state["notes"][args.key]["status"] = "archived"
            state["notes"][args.key]["revision"] += 1
            return {"key": args.key, "archived": True}
        if name == "read_state":
            try:
                path = owner.model_view.pointer(args.path, restore=True)
            except jsonpointer.JsonPointerException as error:
                raise ToolError("INVALID_PATH", str(error)) from None
            projected = state_for_model(owner.snapshot["state"])
            if args.scope == "mvu":
                root = projected.get("stat_data", {})
            elif args.scope == "other":
                root = {key: value for key, value in projected.items() if key != "stat_data"}
            else:
                root = projected
            value = jsonpointer.resolve_pointer(root, path, default=None)
            result = self.read(
                encoded(owner.model_view.expose(value)),
                **(
                    {"path": args.path, "scope": args.scope}
                    if result_field(owner.session, name, "include_metadata")
                    else {}
                ),
            )
            if path == "" and args.scope == "mvu" or args.scope == "full" and path in ("", "/stat_data"):
                self.reads.read_state()
            return result
        if name == "patch_state":
            if args.operations:
                self.reads.require_state()
                try:
                    operations = owner.model_view.operations(
                        [op.model_dump(by_alias=True) for op in args.operations]
                    )
                    # Validate the projected operations before applying them to MVU.
                    # orchestration. It preserves hidden parent metadata and maps
                    # visible array indices before any MVU callback can execute.
                    operations, _ = stage(owner.snapshot["state"].get("stat_data", {}), operations)
                except ProtectedStateField as error:
                    raise ToolError(
                        "PROTECTED_TARGET",
                        str(error),
                        next_action="仅修改读取得到的业务变量，内部字段由程序维护。",
                    ) from None
                except (
                    jsonpointer.JsonPointerException,
                    jsonpatch.JsonPatchConflict,
                    InvalidStatePath,
                ) as error:
                    raise ToolError("INVALID_PATH", str(error)) from None
                except (jsonpatch.InvalidJsonPatch, KeyError, TypeError) as error:
                    raise ToolError("INVALID_ARGUMENTS", str(error)) from None
                except jsonpatch.JsonPatchTestFailed:
                    # The library exception embeds complete compared values,
                    # including metadata the model was deliberately not shown.
                    raise ToolError(
                        "PATCH_VALIDATION_FAILED", "补丁的 test 条件未满足；请核对当前变量和预期值。"
                    ) from None
                except (jsonpatch.JsonPatchException, InvalidStatePatch) as error:
                    raise ToolError("PATCH_VALIDATION_FAILED", str(error)) from None
                before = await owner.script.call("snapshot")
                try:
                    result = await owner.script.call("process", "", operations, "", False)
                except RuntimeRollbackError as error:
                    raise TurnError(
                        "SCRIPT_RESTORE_FAILED", "变量工具失败且运行时恢复失败，停止回合；草稿未提交"
                    ) from error
                except Exception as error:
                    try:
                        await owner.script.call("update", before)
                    except Exception as restore_error:
                        raise TurnError(
                            "SCRIPT_RESTORE_FAILED", "变量工具失败且运行时恢复失败，停止回合；草稿未提交"
                        ) from restore_error
                    # Script exceptions can contain snapshots of private runtime
                    # fields. Keep the diagnostic out of the model tool result.
                    raise ToolError(
                        "PATCH_VALIDATION_FAILED", "MVU 或脚本校验失败；本次变量补丁已回滚。"
                    ) from error
                if result.get("loreModified"):
                    # Include callback changes in the same tool checkpoint as
                    # the variable patch, so a later resume never replays them.
                    owner.apply_script_lore(before["lore"], result)
                owner.snapshot["state"], owner.snapshot["scopes"] = result["state"], result["scopes"]
            owner.patch_state_done = True
            return {
                "saved_to_draft": True,
                "patch_state_completed": True,
                "notice": "变量已通过 MVU 校验。"
                if args.operations
                else "已确认本轮变量无变化；未执行变量补丁或脚本回调。",
            }
        if name == "read_character":
            value = self.content.character(args.ref)
            result = owner.model_view.expose(
                {
                    "text": value,
                    **(
                        {"ref": args.ref, "exists": value is not None}
                        if result_field(owner.session, name, "include_metadata")
                        else {}
                    ),
                }
            )
            self.reads.read_character(args.ref)
            return result
        if name == "revise_content":
            return self.content.revise(args)
        if name == "set_retrieval_query":
            owner.retrieval_query = args.query
            return {"saved_to_draft": True}
        raise ToolError("UNKNOWN_TOOL", "未知工具")
