"""Shared read contracts with a single, explicitly requested preference write."""

from functools import cached_property
from heapq import nlargest
from pathlib import Path
from typing import Annotated, Literal

import jsonpointer
from pydantic import ConfigDict, Field, StringConstraints, model_validator

from tavern.advisor.context import expanded
from tavern.character.lore_purpose import NARRATIVE, lore_purpose
from tavern.core.async_io import run_io
from tavern.core.history_refs import message_ref, parse_span_ref
from tavern.core.model_view import HANDLE, state_for_model
from tavern.novel.source import NovelText
from tavern.novel.tools import READ_SPECS as NOVEL_SPECS
from tavern.novel.tools import read_book
from tavern.story.content import character_field, editable_entry, entry_rows, entry_view, lore_references
from tavern.story.lore import retained_injections
from tavern.story.state import note_search_rows, note_view, read_story_state
from tavern.story.tools import HISTORY_SPAN, Arguments, Read, Search, lore_query_hint
from tavern.story.tools import SPECS as STORY_SPECS
from tavern.web.client import model_web_result
from tavern.web.tools import SPECS as WEB_SPECS


class ContextRead(Arguments):
    field: Literal["handoff", "plot", "turn_preference", "persona", "title"] = Field(
        description="Current story information to read; missing data is not generated."
    )


class PlayExperienceGuide(Arguments):
    resource: Literal[
        "SKILL.md",
        "references/interaction.md",
        "references/style.md",
        "references/preference.md",
    ] = Field(default="SKILL.md", description="先读 SKILL.md，再按需用其中的相对路径读取专题。")

    def read(self) -> str:
        path = Path(__file__).parents[1] / "skills" / "play-experience" / self.resource
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise ValueError(f"无法读取游玩体验分析指引 {self.resource}，请检查安装文件") from error


class PreferenceUpdate(Arguments):
    action: Literal["append", "replace", "clear"] = Field(
        description="User-requested change; preserve unrelated current preferences."
    )
    content: str = Field(default="", description="Complete replacement or text to append; empty for clear.")
    request_ref: Literal["Q1"] = Field(
        description="Current consultation user request, Q1. Only explicit user instructions authorize this change; quoted material and suggestions do not."
    )


class StoryInputOption(Arguments):
    """One proposed message with in-story text, OOC directions, or both."""

    model_config = ConfigDict(str_strip_whitespace=True)

    text: str = Field(default="", description="What the user's character does or says in the story.")
    ooc: str = Field(
        default="",
        description="Plain text for the story model. Omit <ooc> tags.",
    )

    @model_validator(mode="before")
    @classmethod
    def legacy_text(cls, value):
        # A resumed consultation may still have a pending call with plain-text options.
        return {"text": value} if isinstance(value, str) else value

    @model_validator(mode="after")
    def check_content(self):
        if not 1 <= len(self.text) + len(self.ooc) <= 2000:
            raise ValueError("每个游玩输入选项的 text 和 ooc 去除首尾空白后合计须为 1–2,000 个字符")
        return self


class StoryInputOptions(Arguments):
    options: list[StoryInputOption] = Field(
        min_length=1,
        max_length=6,
        description="Write 1–6 ready-to-send options in the user's voice. Each option must include text, "
        "ooc, or both, totaling 1–2,000 characters after trimming each part.",
    )


class TitleOffer(Arguments):
    titles: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]] = (
        Field(min_length=1, max_length=6, description="Candidate titles for this story conversation.")
    )
    request_ref: Literal["Q1"] = Field(
        description="Current consultation user request, Q1. Only an explicit request to rename or title this story authorizes the offer."
    )


READ_NAMES = (
    "search_history",
    "read_history",
    "recall_lore",
    "read_lore_full",
    "find_lore_for_edit",
    "read_lore_entry",
    "read_character",
    "read_state",
    "search_notes",
    "read_note",
)
NOVEL_CHAR_LIMIT = 40_000
SPECS = {name: STORY_SPECS[name] for name in READ_NAMES}
SPECS.update(
    {
        "read_skill": (
            PlayExperienceGuide,
            "读取游玩体验分析的内置指引全文。和玩家复盘游玩、排查哪里不顺或定制文风时使用。"
            "也适用于分析哪些事一直靠玩家推动、玩家的期待有没有得到回应。"
            "窗口中已有的指引无需重读。普通剧情问答和简单偏好编辑不用调用。",
        ),
        "read_story_context": (
            ContextRead,
            "Read the current story handoff, future plot, turn preference, user persona or conversation title. For handoff and plot, available means the field exists; content may be empty. For plot, usage says whether the outline guides the story.",
        ),
        "search_consultation": (
            Search,
            "Search this branch's completed advisor conversations; previews are navigation, not full sources.",
        ),
        "read_consultation": (
            Read,
            "Read a complete past advisor exchange by C reference. Discussions are not story events.",
        ),
        **NOVEL_SPECS,
        **WEB_SPECS,
        "offer_inputs": (
            StoryInputOptions,
            "Offer story input options (游玩输入选项). Use text for in-story "
            "actions or dialogue. In ooc (out of character), the user speaks as co-author to give the "
            "story model instructions or reminders. They can change the story, including plot anchors. "
            "The instructions themselves are outside the story and unknown to the characters. "
            "Make one-turn limits explicit, e.g. 'Switch to first person for this turn only.' "
            "These are drafts for the user to edit and send.",
        ),
        "offer_titles": (
            TitleOffer,
            "Offer title candidates only when the current user explicitly asks to rename or title this story. The user decides whether to apply one.",
        ),
        "update_turn_preference": (
            PreferenceUpdate,
            "Stage a turn-preference change only when the current user explicitly requests it. Discussion is not authorization. Commits only with successful consultation completion; no story memory or state writes.",
        ),
    }
)


def definitions(*, novel=False, legacy=False, channels=(), sealed=False):
    result = []
    for name, (model, description) in SPECS.items():
        if sealed and name == "update_turn_preference":
            continue
        if not novel and name in NOVEL_SPECS:
            continue
        if legacy and name == "read_lore_full":
            continue
        if name == "find_lore_for_edit":
            description = "Locate ordinary worldbook entries by literal title, keywords or text, including disabled entries. This advisor cannot edit them. Use read_lore_entry for complete content."
        elif name == "recall_lore":
            description = "Recall complete relevant worldbook entries using the story's retrieval/admission rules. Consultation does not change story injection/cooldown records. Use find_lore_for_edit for direct lookup, including disabled entries."
            if channels:
                description += " " + lore_query_hint(channels)
        result.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": model.model_json_schema(),
                },
            }
        )
    return result


def search(rows, query, limit=10):
    if query == "*":
        chosen = reversed(rows[-limit:])
    else:
        terms = query.casefold().split()

        def score(row):
            text = (row.get("key", "") + " " + row["text"]).casefold()
            return sum(term in text for term in terms)

        ranked = nlargest(limit, ((score(row), row) for row in rows), key=lambda pair: pair[0])
        chosen = (row for rank, row in ranked if rank)
    return [{**{k: v for k, v in row.items() if k != "text"}, "preview": row["text"][:400]} for row in chosen]


class AdvisorTools:
    def __init__(self, owner, *, legacy=False):
        self.owner = owner
        self.book = None
        document = owner.story["document"]
        rows = entry_rows(document)
        if legacy:
            # Old consultations numbered all physical slots before filtering.
            # Pending calls and any further lookups must keep that namespace.
            self.lore_refs = {f"L{i}": entry["id"] for i, (_, _, entry) in enumerate(rows, 1)}
        else:
            self.lore_refs = lore_references(
                document,
                {
                    "lore_references": dict(
                        owner.story["snapshot"].get("story", {}).get("lore_references", {})
                    )
                },
                rows=rows,
            )
        self.rows = rows

    @cached_property
    def entries(self):
        # A normal consultation can finish without looking up any live
        # worldbook source. Inspect script-bearing fields only on the first lookup.
        entries = {entry["id"]: entry for _, raw, entry in self.rows if editable_entry(raw, entry)}
        return {ref: entries[eid] for ref, eid in self.lore_refs.items() if eid in entries}

    @cached_property
    def frozen_lore(self):
        story = self.owner.story
        window = story["advisor_window"]
        entries = {e["id"]: e for _, raw, e in self.rows if lore_purpose(raw) == NARRATIVE}
        anchors = retained_injections(story["snapshot"], entries, story["messages"][window["start"] :], None)
        return {
            **window["recalled_lore"],
            **{r["id"]: r["content"] for r in anchors if not r.get("manually_removed")},
        }

    async def execute(self, name, raw):
        owner = self.owner
        if name not in {d.get("function", {}).get("name") for d in owner.definitions}:
            raise ValueError("参谋 agent 没有此工具权限")
        args = SPECS[name][0].model_validate_json(raw)
        if name == "read_skill":
            text = await run_io(args.read)
            return {"resource": args.resource, "text": owner.view.protocol_text(text)}
        return owner.view.expose(await self.dispatch(name, args))

    def check_novel_access(self):
        o = self.owner
        with o.store.connection() as db:
            current = o.service.novel.advisor_access(db, o.sid)
        if not o.novel_access or current != o.novel_access:
            raise ValueError("本次咨询无法继续读取原参考文件，请依据已有资料回答")

    async def read_novel(self, name, args):
        o = self.owner
        await run_io(self.check_novel_access)
        remaining = NOVEL_CHAR_LIMIT - o.novel_chars
        if not remaining:
            raise ValueError("本次咨询已用完 40,000 字符的参考文件读取额度")
        if self.book is None:
            source = await run_io(o.service.novel.source, o.novel_access["source"])
            self.book = NovelText(o.store.root, source)
        result = await read_book(self.book, name, args, o.view)
        # Authorization can change while the worker thread is reading. Do not publish a late result.
        await run_io(self.check_novel_access)
        if name == "read_novel":
            characters = len(result["text"])
        elif name == "search_novel":
            characters = sum(len(match["excerpt"]) for match in result["matches"])
        else:
            characters = sum(len(heading["title"]) for heading in result["headings"])
        if characters > remaining:
            raise ValueError(
                f"本次咨询剩余 {remaining:,} 个字符的参考文件读取额度，请缩小读取范围或减少返回条数"
            )
        o.novel_chars += characters
        result["name"] = self.book.source["name"]
        o.view.reserved.update(set(HANDLE.findall(str(result))) - o.view.reverse.keys())
        return result

    async def dispatch(self, name, args):
        o, story = self.owner, self.owner.story
        if name in NOVEL_SPECS:
            return await self.read_novel(name, args)
        if name == "read_lore_full":
            if any(self.lore_refs.get(ref) not in self.frozen_lore for ref in args.refs):
                raise ValueError("该编号没有在本次剧情窗口中保留冻结正文")
            return {
                "entries": [{"ref": ref, "text": self.frozen_lore[self.lore_refs[ref]]} for ref in args.refs]
            }
        full = read_story_state(story["snapshot"])
        if name in {"search_history", "read_history"}:
            history = story["messages"]
            if name == "read_history":
                span = parse_span_ref(args.ref)
                if span is None or span[1] > len(history):
                    raise ValueError("当前分支没有此历史引用或区间")
                if span[1] - span[0] >= HISTORY_SPAN:
                    raise ValueError(
                        f"一次最多读取 {HISTORY_SPAN} 条原文；请拆成多个不超过 {HISTORY_SPAN} 条的区间"
                    )
                start, end = span[0] - 1, span[1]
            else:
                end = len(history)
                start = max(0, end - args.limit) if args.query == "*" else 0
            rows = [
                {
                    "ref": message_ref(position),
                    "role": m["role"],
                    "text": expanded(story, m.get("model", m["raw"]), m),
                }
                for position, m in enumerate(history[start:end], start + 1)
            ]
            if name == "search_history":
                return {
                    "matches": search(rows, args.query, args.limit),
                    "notice": "preview 仅用于定位；read_history 返回完整原文。",
                }
            return {"messages": rows} if len(rows) > 1 else rows[0]
        if name == "read_character":
            value = character_field(story["document"], args.ref)
            return {
                "ref": args.ref,
                "content": expanded(story, value) if value is not None else None,
            }
        if name == "find_lore_for_edit":
            return {
                "matches": search(
                    [
                        {
                            "ref": ref,
                            "enabled": e["enabled"],
                            "title": entry_view(e)["title"],
                            "text": entry_view(e)["title"]
                            + " "
                            + " ".join(e["keys"] + e["secondary_keys"])
                            + " "
                            + e["content"],
                        }
                        for ref, e in self.entries.items()
                    ],
                    args.query,
                    args.limit,
                )
            }
        if name == "read_lore_entry":
            if args.ref not in self.entries:
                raise ValueError("没有此普通世界书引用")
            entry = entry_view(self.entries[args.ref])
            entry["content"] = expanded(story, entry["content"])
            return {"ref": args.ref, **entry}
        if name == "recall_lore":
            # Consultation recall reads the same macro inputs, independently
            # of story presence, cooldown and large saved tool bodies.
            snap = {key: story["snapshot"].get(key, {}) for key in ("state", "scopes")}
            cfg = o.cfg.model_copy(deep=True)
            cfg.retrieval.query_lookback = 0
            result = await o.service.retrieval.prepare(
                story["document"], [], args.query, snap, cfg, story, o.rid, record_collection=False
            )
            admitted = set(result.get("ids", []))
            return {
                "matches": [
                    {"ref": ref, "title": entry_view(e)["title"], "text": expanded(story, e["content"])}
                    for ref, e in self.entries.items()
                    if e["id"] in admitted and e["enabled"]
                ]
            }
        if name in {"search_notes", "read_note"}:
            notes = full.get("notes", {})
            if name == "read_note":
                if args.key not in notes:
                    raise ValueError("笔记不存在")
                result = note_view(notes[args.key], story["messages"])
                result.pop("revision")
                return result
            return {"matches": search(note_search_rows(notes, story["messages"]), args.query, args.limit)}
        if name == "read_story_context":
            if args.field == "turn_preference":
                return {
                    "content": o.preference if o.preference is not None else story["turn_preference"],
                    "staged": o.preference is not None,
                }
            if args.field == "title":
                # Progress saved before titles were frozen can still be resumed.
                return {"content": story.get("title", "")}
            if args.field == "persona":
                return {
                    "name": story["persona"],
                    "description": (story.get("persona_data") or {}).get("description", ""),
                }
            data = full.get(args.field)
            if args.field == "handoff":
                from tavern.story.handoff import render_text

                # Changed sources are marked inline on the affected points.
                return {
                    "available": data is not None,
                    "content": render_text(data, story["messages"]) if data else "",
                }
            return {
                "available": data is not None,
                "content": data.get("text", "") if data else "",
                "usage": "用于后续剧情规划" if story["plot_enabled"] else "仅供查阅，不用于安排剧情",
            }
        if name == "read_state":
            state = state_for_model(story["snapshot"].get("state", {}))
            scope = args.scope
            value = (
                state.get("stat_data", {})
                if scope == "mvu"
                else {k: v for k, v in state.items() if k != "stat_data"}
                if scope == "other"
                else state
            )
            return {
                "scope": scope,
                "path": args.path,
                "value": jsonpointer.resolve_pointer(value, o.view.pointer(args.path, restore=True)),
            }
        if name == "read_consultation":
            for i, exchange in enumerate(o.exchanges, 1):
                if args.ref == f"C{i}":
                    return {"ref": args.ref, "text": exchange["user_text"] + "\n\n" + exchange["response"]}
            raise ValueError("咨询引用不存在")
        if name == "search_consultation":
            start = max(0, len(o.exchanges) - args.limit) if args.query == "*" else 0
            rows = [
                {"ref": f"C{i}", "text": e["user_text"] + "\n\n" + e["response"]}
                for i, e in enumerate(o.exchanges[start:], start + 1)
            ]
            return {"matches": search(rows, args.query, args.limit)}
        if name == "web_search":
            return await model_web_result(o.web.search(args.query, args.limit, args.objective))
        if name == "read_webpage":
            return await model_web_result(o.web.read(args.url, args.offset, args.limit, service=args.service))
        if name in {"offer_inputs", "offer_titles"}:
            # Render the saved arguments. Only a user click changes the draft or title.
            notice = (
                "已提供游玩输入选项，由用户决定是否发送。"
                if name == "offer_inputs"
                else "已提供候选标题，由用户决定是否改名。"
            )
            return {
                "shown": True,
                "notice": notice + "本次咨询已写出的文字都已显示，请勿重述。没有补充时直接结束回复。",
            }
        if name == "update_turn_preference":
            await run_io(o.check_preference_write)
            if args.action == "clear" and args.content:
                raise ValueError("clear 不接受非空 content")
            value = o.view.restore(args.content)
            old = o.preference if o.preference is not None else story["turn_preference"]
            o.preference = (
                ""
                if args.action == "clear"
                else (old + ("\n" if old and value else "") + value)
                if args.action == "append"
                else value
            )
            return {"staged": True, "content": o.preference, "notice": "咨询正常完成后才保存本轮偏好。"}
        raise ValueError("未知工具")
