"""One typed catalog for Card Author execution, provider schemas and previews."""

import asyncio
import copy
import json
import re
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal

import jsonpointer
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from tavern.character.card_workflow import validate_document, validation_report
from tavern.character.cards import card_root, card_view, diagnose
from tavern.character.editor_config import FIELD_PURPOSES, blank_card
from tavern.character.editor_document_tools import DocumentTools
from tavern.character.editor_documents import DocumentDirectory
from tavern.character.editor_files import read_document, read_text_file
from tavern.character.editor_guides import guide_text
from tavern.character.editor_images import IMAGE_FORMATS
from tavern.character.editor_personas import PERSONA_SPECS, PersonaTools, persona_tools
from tavern.character.editor_reads import after_patch, known, remember
from tavern.character.editor_worldbook import (
    is_worldbook,
    reject_worldbook,
    validate_worldbook_document,
    worldbook_report,
)
from tavern.chatgpt.models import native_tool_names
from tavern.core.async_io import run_io
from tavern.core.model_view import hidden_field
from tavern.core.tokens import count_text
from tavern.scripting.custom_tools import TEXT_EDITS, TEXT_END, custom_tool
from tavern.scripting.protocols import tool_spec
from tavern.storage.store import dump
from tavern.web.client import model_web_result
from tavern.web.tools import SPECS as WEB_SPECS

if TYPE_CHECKING:
    from tavern.core.models import Settings


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Card(Arguments):
    card_ref: str = Field(
        pattern=r"^C[1-9]\d*$",
        description="当前草稿编号，如 C1。",
    )


class Overview(Arguments):
    card_ref: str | None = Field(
        default=None,
        description="留空列所有引用。查路径时必填。",
    )
    path: str | None = Field(
        default=None,
        description="从文档根起的 JSON Pointer，列直接子项。",
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="从第 0 项起，默认 0，越界返回空页。",
    )
    limit: int | None = Field(
        default=40,
        ge=1,
        le=200,
        description="每页 1–200 项，默认 40。null 列出全部。",
    )


class TextFile(Arguments):
    path: str = Field(
        min_length=1,
        description="附件 F 编号或本任务用户提供的绝对路径。上限 32 MiB。",
    )
    offset: int = Field(
        default=1,
        ge=1,
        description="物理行号从 1 开始，默认 1。无固定上限，越界返回空页。",
    )
    limit: int = Field(
        default=200,
        ge=1,
        le=1000,
        description="每页 1–1000 行，默认 200。最多 20000 字符，单行超限报错。",
    )
    encoding: str | None = Field(
        default=None,
        min_length=1,
        description="如 gb18030。默认按 BOM 识别，否则严格用 UTF-8。",
    )


class DocumentFile(Arguments):
    path: str = Field(
        min_length=1,
        description="DOCX/XLSX 的 F 编号或本任务用户提供的绝对路径。最多 32 MiB，解压 128 MiB、4096 项，转换 30 秒、800 万字符。",
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="转换后 Markdown 的 Unicode 字符位置，从 0 开始，默认 0。无固定上限，越界返回空页。",
    )
    limit: int = Field(
        default=12000,
        ge=1,
        le=30000,
        description="每页 1–30000 个 Unicode 字符，默认 12000，可能跨段或表格。",
    )


class Read(Card):
    version: Literal["current", "round_start", "saved"] = Field(
        default="current",
        description="默认 current。round_start 取轮前版本，saved 取保存基准，均不给写入依据。",
    )
    path: str = Field(
        default="",
        description="从文档根起，如 /data/description。键中 ~ 和 / 写成 ~0 和 ~1。默认空串读整份文档。",
    )


class Search(Card):
    query: str = Field(
        default="",
        max_length=1000,
        description="按空格分词，所有词都须命中标题、关键词、用途或正文。默认空串浏览标题。",
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="从第 0 项起，默认 0，越界返回空页。",
    )
    limit: int = Field(
        default=40,
        ge=1,
        le=200,
        description="每页 1–200 条，默认 40。",
    )


Branch = Literal["all", "fields", "openings", "entries", "constants", "regex", "scripts", "extensions"]


class Directory(Card):
    branch: Branch = Field(
        default="all",
        description="默认 all。constants 只列生效的常驻叙事。",
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="从第 0 项起，默认 0，越界返回空页。",
    )
    limit: int | None = Field(
        default=40,
        ge=1,
        le=200,
        description="每页 1–200 项，默认 40。null 列出全部。",
    )


class FindDocuments(Arguments):
    query: str = Field(
        min_length=1,
        max_length=1000,
        description="单个字面子串，忽略大小写。",
    )
    card_refs: list[str] = Field(
        default_factory=list,
        description="默认搜本条消息的目标，未选目标时搜全部引用。",
    )
    branch: Branch = Field(default="all", description="默认 all。")
    offset: int = Field(
        default=0,
        ge=0,
        description="从第 0 项起，默认 0，越界返回空页。",
    )
    limit: int = Field(
        default=30,
        ge=1,
        le=200,
        description="每页 1–200 处，默认 30。",
    )


class ReadDocuments(Card):
    refs: list[str] = Field(
        default_factory=list,
        description="文档引用列表，可与 all_constants 合用。",
    )
    all_constants: bool = Field(
        default=False,
        description="一并读取全部常驻叙事。",
    )
    part: Literal["document", "body", "properties", "raw"] = Field(
        default="document",
        description="默认 document 取正文与常用属性。body 只取正文，properties 只取常用属性，raw 取整个原始对象。",
    )


class EditDocumentText(Card):
    ref: str = Field(description="目录或搜索返回的 N 编号或固定字段路径。")
    path: str | None = Field(
        default=None,
        description="相对文档的 JSON Pointer。默认取正文。",
    )
    old_text: str | None = Field(
        default=None,
        min_length=1,
        description="唯一匹配的连续原文。省略则替换全文。",
    )
    text: str = Field(description="替换内容，局部修改时只写改动段。")
    comment: str = Field(min_length=1, max_length=2000, description="给用户看的简短修改说明。")


class Transfer(Card):
    ref: str = Field(description="目录或搜索返回的 N 编号或固定字段路径。")
    destination_card_ref: str = Field(description="目标 C 编号。")
    action: Literal["copy", "move"] = Field(description="copy 原样复制，move 移走已读原件。")
    comment: str = Field(min_length=1, max_length=2000, description="给用户看的简短修改说明。")


class Operation(Arguments):
    op: Literal["add", "remove", "replace", "move", "copy", "test"] = Field(description="JSON Patch 操作。")
    path: str = Field(description="相对本批指定根的 JSON Pointer。数组从 0 起，/- 追加。")
    value: Any = Field(default=None, description="add、replace、test 必填，可为 null。")
    source: str | None = Field(default=None, alias="from", description="move、copy 必填，与 path 同一基准。")

    @model_validator(mode="after")
    def complete(self):
        if self.op in {"add", "replace", "test"} and "value" not in self.model_fields_set:
            raise ValueError("add/replace/test 必须提供 value，可为 null")
        if self.op in {"move", "copy"} and self.source is None:
            raise ValueError("move/copy 必须提供 from")
        return self


class Patch(Card):
    document_ref: str | None = Field(
        default=None,
        description="指定时，path 和 from 均相对此文档。否则从完整草稿根开始。",
    )
    operations: list[Operation] = Field(
        min_length=1,
        max_length=100,
        description="1–100 项操作，按顺序整批生效。",
    )
    comment: str = Field(min_length=1, max_length=2000, description="给用户看的简短修改说明。")


class TextField(Card):
    path: str = Field(
        min_length=1,
        description="现有文本的完整路径，如 /data/description。",
    )
    text: str = Field(description="完整新原文，空串清空。")
    comment: str = Field(min_length=1, max_length=2000, description="给用户看的简短修改说明。")


class DraftFields(Arguments):
    description: str | None = Field(default=None, description="核心设定。")
    personality: str | None = Field(default=None, description="性格与行为。")
    scenario: str | None = Field(default=None, description="共同情境。")
    first_mes: str | None = Field(default=None, description="默认开场。")
    alternate_greetings: list[str] | None = Field(default=None, max_length=50, description="独立的候选开场。")
    mes_example: str | None = Field(default=None, description="风格示例。")
    system_prompt: str | None = Field(default=None, description="角色系统要求。")
    post_history_instructions: str | None = Field(default=None, description="后置要求。")
    creator_notes: str | None = Field(default=None, description="给读者的备注。")
    tags: list[str] | None = Field(default=None, max_length=50, description="分类标签。")


class Create(Arguments):
    name: str = Field(min_length=1, description="新卡名称。")
    fields: DraftFields | None = Field(
        default=None,
        description="初始字段。省略则沿用模板或来源值。世界书随后用 patch_draft 添加。",
    )
    source_ref: str | None = Field(
        default=None,
        description="制作变体时复制的来源 C 编号。要覆盖的已有 fields 须先读来源原文。",
    )
    proposal_ref: str | None = Field(
        default=None,
        description="经用户确认的完整助手方案 H 编号。",
    )
    confirmation_ref: str = Field(description="本任务最新用户确认、直接制作或复制要求的 H 编号。")
    direct_instruction: bool = Field(
        default=False,
        description="只有明确要求直接制作或机械复制才为 true，此时不传 proposal_ref。",
    )


class Portrait(Card):
    file_ref: str | None = Field(
        pattern=r"^F[1-9]\d*$",
        description="已发送的 PNG、JPEG 或静态 WebP 图片 F 编号。null 移除头像。",
    )


class Revert(Card):
    comment: str = Field(min_length=1, max_length=2000, description="给用户看的简短修改说明。")


class Opening(Card):
    action: Literal["update", "add", "remove", "move"] = Field(default="update", description="默认 update。")
    index: int = Field(
        ge=0,
        description="必填，从 0 起，0 是默认开场。现有 N 篇，add 接受 0–N，其他操作 0–N−1。",
    )
    narrative: str | None = Field(
        default=None,
        description="新增或修改时必填完整开场，保留有效的内联初值。",
    )
    to_index: int | None = Field(
        default=None,
        ge=0,
        description="仅 move 必填，移动后的位置从 0 至 N−1，N 为当前篇数。",
    )


class Skill(Arguments):
    resource: Literal[
        "card-guide.md",
        "editing.md",
        "card-format.md",
        "worldbook.md",
        "variables.md",
        "runtime-guide.md",
        "story.md",
        "SKILL.md",
        "references/workflow.md",
        "references/status-display.md",
        "references/regex-display.md",
        "references/prompt-template.md",
    ] = Field(
        default="card-guide.md",
        description="完整指引文件名，默认 card-guide.md。已在窗口中的无需重读。",
    )


class Handoff(Arguments):
    content: str = Field(
        min_length=1,
        description="完整交接笔记，非空。上限见本轮额度。保留仍有效的要求、决定、进度、待办和必要编号。",
    )


class HistorySearch(Arguments):
    query: str = Field(
        min_length=1,
        max_length=1000,
        description="用空格分隔检索词，* 列最近消息。",
    )
    limit: int = Field(
        default=5,
        ge=1,
        le=20,
        description="最近 1–20 条，默认 5。",
    )


class HistoryRead(Arguments):
    ref: str = Field(
        pattern=r"^H[1-9]\d*$",
        description="本对话的 H 编号。返回消息全文、附件和关联工具目录，回读图片会补入原图。",
    )
    calls: list[int] = Field(
        default_factory=list,
        description="可选，按目录选择要读的完整工具交换编号，从 1 开始，最大为目录长度，越界报错。省略只取目录。",
    )


class DisplayAssertion(Arguments):
    sample_index: int = Field(
        default=0,
        ge=0,
        description="从 0 至样例数，默认 0 验证开场，1 验证首个样例。",
    )
    selector: str = Field(min_length=1, description="必须唯一匹配的 CSS 选择器。")
    text: str = Field(description="初始 textContent 全文，去首尾空白。")
    after_text: str | None = Field(
        default=None,
        description="应用 state_patch 并重建后的预期文字。",
    )


class Probe(Card):
    index: int = Field(
        default=0,
        ge=0,
        description="开场从 0 至 N−1，N 为开场数。默认 0，只测这一篇。",
    )
    samples: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="可选，至多 10 个正则样例。",
    )
    display_assertions: list[DisplayAssertion] = Field(
        default_factory=list,
        max_length=30,
        description="可选，至多 30 个 DOM 断言。省略不验证渲染。",
    )
    state_patch: list[Operation] = Field(
        default_factory=list,
        max_length=100,
        description="相对 stat_data 的临时补丁，最多 100 项。使用 after_text 时必填。",
    )


SPECS = {
    "list_documents": (
        Directory,
        "按分支浏览文档目录。开场标题从 1 起，正文用 read_documents 取。",
    ),
    "search_documents": (
        FindDocuments,
        "跨卡搜索原文。按 next_offset 续查。overridden_by 指向覆盖该命中的生效字段。",
    ),
    "read_documents": (
        ReadDocuments,
        "按引用完整读取一篇或多篇。只读取实际需要的部分。",
    ),
    "edit_document_text": (
        EditDocumentText,
        "按引用修改已读的当前原文。局部改动用 old_text。",
    ),
    "transfer_document": (
        Transfer,
        "跨草稿搬运文档，保留未知字段。集合追加，覆盖固定字段须先读目标。移动同时修改两份草稿，来源须完整读取 raw。",
    ),
    "read_text_file": (
        TextFile,
        "按完整行读本地文本。按 next_offset 续读，同一文件保持不变。外部片段仅供参考。",
    ),
    "read_document": (
        DocumentFile,
        "分页读取外部 Office 文档。按 next_offset 续读。使用公式缓存，不执行宏、不重算、不识图。",
    ),
    "set_text_field": (
        TextField,
        "按完整路径替换已读文本。局部改动用 edit_document_text。",
    ),
    "overview": (
        Overview,
        "查看草稿字段、类型、规模和路径，不授予修改依据。",
    ),
    "read_field": (
        Read,
        "按路径完整读取选定值或旧版本。尽量选择最小相关范围。",
    ),
    "search_entries": (
        Search,
        "在一本世界书中按多词筛选，返回定位摘要。",
    ),
    "create_draft": (
        Create,
        "根据已确认方案或直接制作要求创建角色卡草稿，返回新 C 编号。修改已有卡沿用原编号。",
    ),
    "set_portrait": (
        Portrait,
        "仅按明确要求设置或移除头像。CHARX 不支持。",
    ),
    "patch_draft": (
        Patch,
        "修改结构。覆盖已有值须先读当前值。新增缺失键或向数组追加无需读父对象。用 character_book/entries/- 追加条目，省略新 ID。",
    ),
    "revert_draft": (
        Revert,
        "恢复本任务开始时的整份草稿和头像。本轮新建的草稿会移除，其他草稿不变。",
    ),
    "set_opening": (
        Opening,
        "增删、排序或整篇更换开场，已有开场先读原文。局部润色用 edit_document_text。",
    ),
    "validate_draft": (
        Card,
        "检查结构、完整性和静态兼容性。提示仅供核对，不证明运行效果。",
    ),
    "test_draft": (
        Probe,
        "本地验证单个开场的初始化、脚本和正则，不调用模型。相同文本用 same_as 引用。展示断言见 references/regex-display.md。",
    ),
    "read_skill": (
        Skill,
        "读取一份内置指引。",
    ),
    "write_handoff": (
        Handoff,
        "替换交接笔记。已确认的方案另行保留。",
    ),
    "new_context": (
        Handoff,
        "单独调用。保存交接并换窗，保留当前要求、最近两轮交流和确认方案。继续任务，额度不重置，修改前重读。",
    ),
    "search_history": (
        HistorySearch,
        "搜索本制卡对话的消息与附件名。已丢弃的要求仅供查阅。",
    ),
    "read_history": (
        HistoryRead,
        "回读历史或本轮已配对的操作。旧结果不能证明已读当前草稿。",
    ),
    **PERSONA_SPECS,
    **WEB_SPECS,
}


# Tools for card-only parts, checked once in ``execute``: a library worldbook draft
# is only a name and entries, so these reject it before running.
CARD_ONLY = {
    "set_opening": "开场",
    "set_portrait": "头像",
    "test_draft": "开场，无法做本地开场验证",
}


WRITE_TOOLS = {
    "create_draft",
    "patch_draft",
    "set_text_field",
    "edit_document_text",
    "transfer_document",
    "set_opening",
    "set_portrait",
    "revert_draft",
    "create_persona",
    "update_persona",
}


def _omit_schema_titles(node: dict) -> None:
    # Strip Pydantic labels, never keys inside properties or user values.
    node.pop("title", None)
    for group in ("$defs", "properties"):
        for child in node.get(group, {}).values():
            _omit_schema_titles(child)
    for child in node.get("anyOf", ()):
        _omit_schema_titles(child)
    if "items" in node:
        _omit_schema_titles(node["items"])


@lru_cache
def _catalog() -> dict[str, dict]:
    result = {}
    for name, (model, description) in SPECS.items():
        schema = model.model_json_schema()
        _omit_schema_titles(schema)
        result[name] = {
            "type": "function",
            "function": {"name": name, "description": description, "parameters": schema},
        }
    return result


def _native_definition(function: dict) -> dict:
    name, description = function["name"], function["description"]
    if name in TEXT_EDITS:
        fields = function["parameters"]["properties"]
        comment = fields["comment"]
        target, optional = '"path":"/data/description"', ""
        if name == "edit_document_text":
            target = '"ref":"N1"'
            optional = "ref 也可用固定字段路径。可选 path 相对文档，old_text 须唯一匹配，省略则替换全文。"
        description += (
            f'首行 JSON 必填项如 {{"card_ref":"C1",{target},"comment":"修改说明"}}。'
            f"comment 限 {comment['minLength']}–{comment['maxLength']} 字。{optional}"
            f"下一行起直接写替换原文，无需转义，清空时写空行。最后另起一行写 {TEXT_END}，分隔换行不计入原文。"
        )
    else:
        description += "直接输入完整非空交接原文，上限见本轮额度。"
    return custom_tool(name, description)


def tool_definitions(persona_access: str = "off", *, settings: "Settings | None" = None) -> list[dict]:
    allowed = persona_tools(persona_access)
    native = native_tool_names(settings) if settings is not None else set()
    return [
        _native_definition(d["function"]) if name in native else copy.deepcopy(d)
        for name, d in _catalog().items()
        if name not in PERSONA_SPECS or name in allowed
    ]


def argument_error(name, error):
    """Explain rejected arguments without echoing user text or Pydantic input reprs."""
    lines = [f"{name} 参数校验失败，工具尚未执行。"]
    for issue in error.errors(include_input=False, include_context=False, include_url=False):
        field = ".".join(str(part) for part in issue["loc"]) or "参数根对象"
        hint = {
            "missing": "缺少必填字段，请按工具定义补充。",
            "extra_forbidden": "未知字段，请移除并使用工具定义中的字段名。",
            "list_type": "必须是 JSON 数组，直接传 [...]，不要传包含数组文本的字符串。",
            "model_type": "必须是 JSON 对象，直接传 {...}，不要传包含对象文本的字符串。",
            "string_type": "必须是字符串。",
        }.get(issue["type"], issue["msg"])
        lines.append(f"{field}：{hint}")
        if name == "patch_draft" and issue["loc"] == ("operations",) and issue["type"] == "list_type":
            lines.append(
                '结构示例（路径和值需换成实际目标）："operations": [{"op": "replace", "path": "/data/description", "value": "完整新正文"}]。不要给整个数组加引号，也不要手工拼接内层 JSON。'
            )
            lines.append("如果只修改开场正文，优先使用 set_opening，提供 card_ref、index 和完整 narrative。")
            lines.append(
                "如果修改世界书正文、标题或其他已有文本字段，使用 set_text_field，提供 card_ref、path、完整 text 和 comment，无需补丁数组。"
            )
    lines.append("按上述原因修正后再调用；不要原样重试。")
    return "\n".join(lines)


def overview_metadata(value: Any, *, worldbook: bool = False) -> dict[str, str | int]:
    metadata: dict[str, str | int] = {"type": type(value).__name__}
    if worldbook:
        metadata["entry_count"] = len(value.get("entries", ())) if value is not None else 0
    elif isinstance(value, str):
        metadata["character_count"] = len(value)
    elif isinstance(value, list):
        metadata["item_count"] = len(value)
    elif isinstance(value, dict):
        metadata["field_count"] = sum(not hidden_field(key) for key in value)
    return metadata


def report(document):
    validation = validation_report(document)
    data = card_view(document)
    compatibility = diagnose(document)
    # A URL in notes can contain private query parameters. Diagnostics only
    # need the count; authors can inspect a selected rule or script in full.
    compatibility["url_count"] = len(compatibility.pop("external_dependencies"))
    return {
        "valid": validation["valid"],
        "errors": validation["errors"],
        "warnings": validation["warnings"],
        "completeness": [
            f"{FIELD_PURPOSES[k]}尚未填写"
            for k in ("description", "first_mes", "mes_example")
            if not data.get(k, "").strip()
        ],
        "compatibility": compatibility,
        "runtime_tested": False,
    }


def item_report(item):
    return worldbook_report(item["document"]) if is_worldbook(item) else report(item["document"])


class EditorTools(DocumentTools, PersonaTools):
    def __init__(self, owner):
        self.owner = owner
        self.directory = getattr(owner.context, "directory", None) or DocumentDirectory(owner)
        self.summaries = {}

    @property
    def view(self):
        return self.owner.context.view

    def card(self, ref):
        return self.owner.edits.item(self.owner.working, ref)

    def card_summary(self, item: dict) -> dict:
        document = item["document"]
        return self.view.expose(
            {
                "ref": item["ref"],
                "name": card_view(document)["name"],
                "kind": item["kind"],
                **(
                    {"type": "worldbook"}
                    if is_worldbook(item)
                    else {
                        "portrait": item.get("source", {}).get("container") == "png",
                        "format": document.get("spec", "legacy"),
                    }
                ),
                "root": card_root(document),
                **self.summary(item),
            }
        )

    def overview(self, ref=None):
        items = [self.card(ref)] if ref else self.owner.working["cards"]
        result = []
        for item in items:
            document = item["document"]
            data = card_view(document)
            prefix = card_root(document)
            row = {
                **self.card_summary(item),
                "fields": [
                    {
                        "path": self.view.pointer(prefix + "/" + jsonpointer.escape(key)),
                        "purpose": FIELD_PURPOSES.get(key, "保留的扩展字段"),
                        **overview_metadata(value, worldbook=(key == "character_book")),
                    }
                    for key, value in data.items()
                    if not hidden_field(key)
                ],
            }
            result.append(row)
        return self.view.expose({"cards": result})

    def source_message(self, ref, role=None):
        matches = self.owner.edits.messages(self.owner.wid, files=self.owner.files, ref=ref)
        message = matches[0] if matches else None
        if message is None or role and message["role"] != role:
            raise ValueError("需要本对话中正确角色的有效 H 引用")
        return message

    def require_read(self, ref, path, *, document=None):
        if self.owner.legacy and len(self.owner.working["cards"]) == 1 and not is_worldbook(self.card(ref)):
            return
        if document is None:
            document = self.card(ref)["document"]
        if not known(self.owner.reads, ref, document, path):
            raise ValueError(
                f"修改前请先完整读取 {ref} 的 {path or '根对象'}；当前上下文中没有该字段有效的完整版本，请用 read_field 读取 current。"
            )

    async def execute(self, name, raw):
        if name not in SPECS or (
            name in WEB_SPECS and name not in {tool_spec(d).get("name") for d in self.owner.definitions}
        ):
            raise ValueError("工具不可用")
        if name in PERSONA_SPECS and name not in persona_tools(
            self.owner.request.get("persona_access", "off")
        ):
            raise ValueError(
                "本轮未开放此用户角色库操作。请按本轮权限工作，引用快照可用 read_persona_reference。"
            )
        args = json.loads(raw) if isinstance(raw, str) else copy.deepcopy(raw)
        if (
            name in TEXT_EDITS
            and set(args) == {"input"}
            and any(d.get("type") == "custom" and d["name"] == name for d in self.owner.definitions)
        ):
            raise ValueError(
                f"{name} 输入格式错误，未修改草稿。首行只写一个 JSON 对象，各字段只写一次且不含 text。"
                f"下一行起写替换原文，末尾另起一行写 {TEXT_END}。清空时仍须保留空的原文行。"
            )
        model = SPECS[name][0]
        if (
            self.owner.legacy
            and issubclass(model, Card)
            and "card_ref" not in args
            and len(self.owner.working["cards"]) == 1
        ):
            args["card_ref"] = self.owner.working["cards"][0]["ref"]
        try:
            parsed = model.model_validate(args)
        except ValidationError as error:
            raise ValueError(argument_error(name, error)) from None
        targets = self.owner.request.get("target_refs", []) if isinstance(parsed, Card) else []
        if targets and name in WRITE_TOOLS:
            # Copying reads the source. Moving changes both drafts. New cards
            # in this task have no selectable target until after creation.
            writes = [parsed.card_ref]
            if isinstance(parsed, Transfer):
                writes = [parsed.destination_card_ref] + (
                    [parsed.card_ref] if parsed.action == "move" else []
                )
            existing = {c["ref"] for c in self.owner.base["cards"]}
            if (set(writes) & existing) - set(targets):
                raise ValueError(
                    "只能修改本轮指定的已有目标。其他引用仅供参考，跨卡移动须同时获准修改两张卡。"
                )
        if name in CARD_ONLY:
            reject_worldbook(self.card(parsed.card_ref), CARD_ONLY[name])
        result = await (self.overview_call(parsed) if name == "overview" else getattr(self, name)(parsed))
        if name == "read_skill":
            return result  # Packaged tool/field names are protocol vocabulary, not card identities.
        # Sandbox source and state keys are authored data, not card identities.
        return self.view.expose(result, authored=name == "test_draft")

    async def overview_call(self, args):
        if args.path is None:
            return self.overview(args.card_ref)
        if args.card_ref is None:
            raise ValueError("查看字段路径时请提供卡片编号")
        pointer = self.view.pointer(args.path, restore=True)
        if any(hidden_field(part) for part in jsonpointer.JsonPointer(pointer).parts):
            raise ValueError("该字段由程序维护，无需读取或回写")
        result = {"card_ref": args.card_ref, "path": args.path, "metadata_only": True}
        document = self.card(args.card_ref)["document"]
        book_path = card_root(document) + "/character_book"
        try:
            value = jsonpointer.resolve_pointer(document, pointer)
        except jsonpointer.JsonPointerException:
            return {**result, "exists": False}
        children = (
            value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
        )
        result.update(exists=True, fields=[], **overview_metadata(value, worldbook=(pointer == book_path)))
        node_paths = {n.path: n for n in self.directory.index(self.card(args.card_ref)).values()}
        total = 0
        for key, child in children:
            if hidden_field(str(key)):
                continue
            total += 1
            if total <= args.offset or (args.limit is not None and total > args.offset + args.limit):
                continue
            child_path = pointer + "/" + jsonpointer.escape(str(key))
            field = {
                "path": self.view.pointer(child_path),
                **overview_metadata(child, worldbook=(child_path == book_path)),
            }
            if isinstance(child, dict) and isinstance(child.get("scriptName"), str):
                field["name"] = child["scriptName"]
            if child_path in node_paths:
                node = node_paths[child_path]
                field.update(ref=self.public_ref(node), title=node.title)
            result["fields"].append(field)
        end = args.offset + len(result["fields"])
        result.update(total=total, next_offset=end if end < total else None)
        return result

    async def web_search(self, args):
        # Sources in prior tool results may contain reversible opaque-token handles.
        return await model_web_result(
            self.owner.web.search(
                self.view.restore(args.query), args.limit, self.view.restore(args.objective)
            )
        )

    async def read_webpage(self, args):
        return await model_web_result(
            self.owner.web.read(self.view.restore(args.url), args.offset, args.limit, service=args.service)
        )

    async def read_text_file(self, args):
        result = await asyncio.to_thread(
            read_text_file, await run_io(self.file_path, args.path), args.offset, args.limit, args.encoding
        )
        result["path"] = args.path
        return result

    async def read_document(self, args):
        result = await read_document(await run_io(self.file_path, args.path), args.offset, args.limit)
        result["path"] = args.path
        return result

    def file_path(self, path):
        if path.startswith("F") and path[1:].isdigit():
            from tavern.character.editor_attachments import attachment_path

            item = next((f for f in self.owner.files if f["ref"] == path), None)
            if item is None:
                raise ValueError("文件引用不存在或已移除，请查看当前文件列表。")
            if item["extension"] in IMAGE_FORMATS:
                raise ValueError(
                    "图片随所属用户消息直接提供，不使用文本或文档读取工具；换窗后可用 read_history 回读所属消息恢复图片。"
                )
            return str(attachment_path(self.owner.store, self.owner.wid, item))
        source = self.view.restore(path)
        # Match the whole path as supplied, not just a prefix of a longer
        # filename. Card text, history from another task and tool output do
        # not confer access. Keep paths with spaces usable via quotes.
        quoted = [a + source + b for a, b in (('"', '"'), ("'", "'"), ("“", "”"), ("`", "`"), ("「", "」"))]
        for ref in reversed(self.owner.current_refs):
            text = self.source_message(ref, "user")["content"]
            if any(q in text for q in quoted) or re.search(
                r"(?:^|[\s：:])" + re.escape(source) + r"(?=$|[，。；！？、\r\n])", text, re.MULTILINE
            ):
                return source
        raise ValueError("只可读取本任务用户原文中的完整绝对路径。请用户用引号括住路径或上传附件。")

    async def read_field(self, args):
        pointer = self.view.pointer(args.path, restore=True)
        if any(hidden_field(p) for p in jsonpointer.JsonPointer(pointer).parts):
            return {"text": "该字段由程序维护，无需读取或回写。"}
        item = self.card(args.card_ref)
        if (
            args.version == "saved"
            and item.get("base_revision") is None
            and "card" in item
            and not is_worldbook(item)
        ):
            raise ValueError("新卡尚未保存，没有 saved 版本。读取当前草稿用 current，复制来源请用原卡编号。")
        document = (
            self.owner.edits.item(self.owner.base, args.card_ref)["document"]
            if args.version == "round_start"
            else item["base_document"]
            if args.version == "saved"
            else item["document"]
        )
        try:
            source = jsonpointer.resolve_pointer(document, pointer)
        except jsonpointer.JsonPointerException:
            # jsonpointer's missing-key error can include the entire parent object.
            raise ValueError(f"字段路径 {args.path} 不存在，请用 overview 核对") from None
        value = self.view.expose(source)
        if args.version == "current":
            remember(self.owner.reads, args.card_ref, document, pointer)
        return {
            "card_ref": args.card_ref,
            "path": args.path,
            "version": args.version,
            "text": value if isinstance(value, str) else dump(value),
        }

    async def search_entries(self, args):
        terms = args.query.casefold().split()
        matches, total = [], 0
        for n in self.directory.index(self.card(args.card_ref)).values():
            if n.branch != "entries":
                continue
            text = self.view.text(n.text or "")
            if terms:
                fields = {**n.value, **n.value.get("extensions", {})}
                terms_text = " ".join(
                    str(x)
                    for x in (
                        n.title,
                        fields.get("keys", fields.get("key", [])),
                        fields.get("secondary_keys", fields.get("keysecondary", [])),
                        n.labels["purpose"],
                        text,
                    )
                ).casefold()
                if not all(t in terms_text for t in terms):
                    continue
            if args.offset <= total < args.offset + args.limit:
                start = max(0, max((text.casefold().find(t) for t in terms), default=0) - 50)
                matches.append(
                    {
                        "path": self.view.pointer(n.path),
                        "ref": n.ref,
                        "title": n.title,
                        "content_chars": len(n.text or ""),
                        "preview": text[start : start + 180]
                        if terms
                        else (text[:80] if n.labels.get("untitled") else ""),
                    }
                )
            total += 1
        end = args.offset + len(matches)
        return {
            "entries": matches,
            "total": total,
            "next_offset": end if end < total else None,
            "preview_only": True,
        }

    async def create_draft(self, args):
        confirmation = await run_io(self.source_message, args.confirmation_ref, "user")
        if (
            not self.owner.current_refs
            or args.confirmation_ref != self.owner.current_refs[-1]
            or confirmation.get("discarded")
        ):
            raise ValueError("制作需要本轮最新用户要求或确认的 H 编号，不能使用旧任务授权")
        proposal = (
            await run_io(self.source_message, args.proposal_ref, "assistant") if args.proposal_ref else None
        )
        if proposal and args.direct_instruction:
            raise ValueError("已有确认方案时只传 proposal_ref，不要同时声明直接制作")
        if not proposal and not args.direct_instruction:
            raise ValueError(
                "先提出制卡方案，用户确认后提供方案和确认的 H 引用；明确直接制作或机械复制才能使用 direct_instruction"
            )
        if proposal and proposal["seq"] >= confirmation["seq"]:
            raise ValueError("确认必须晚于方案")
        source = self.card(args.source_ref) if args.source_ref else None
        if source and is_worldbook(source):
            raise ValueError("世界书草稿不能作为角色卡草稿的复制来源")
        document = copy.deepcopy(source["document"]) if source else blank_card(args.name)
        data = card_view(document)
        data["name"] = self.view.restore(args.name)
        fields = args.fields.model_dump(exclude_none=True) if args.fields else {}
        if source:
            for key in fields:
                if key in data:
                    self.require_read(source["ref"], card_root(document) + "/" + key)
        data.update(self.view.restore(fields))
        validate_document(document)
        ref = await run_io(self.owner.edits.reserve_ref, self.owner.wid)
        item = {
            "ref": ref,
            "card": None,
            "kind": "draft",
            "source": copy.deepcopy(source["source"]) if source else {},
            "base_revision": None,
            "base_document": blank_card(data["name"]),
            "document": document,
            "brief": (f"方案原文（{proposal['ref']}）：\n{proposal['content']}\n\n" if proposal else "")
            + f"用户要求/确认原文（{confirmation['ref']}）：\n{confirmation['content']}",
        }
        self.owner.working["cards"].append(item)
        shown = {}
        if not source:
            # The author knows the supplied prose. Show the actual remaining
            # template values once so full initial read evidence is justified.
            if fields:
                defaults = {k: v for k, v in data.items() if k != "name" and k not in fields}
                shown["template_defaults"] = {**document, "data": defaults}
            else:
                shown["document"] = document
            remember(self.owner.reads, ref, document, "")
        else:
            prefix = card_root(document) + "/"
            for key in ("name", *fields):
                remember(self.owner.reads, ref, document, prefix + key)
        self.owner.event("draft_change", {"card_ref": ref, "reason": "创建草稿"})
        return {"card_ref": ref, "saved_to_library": False, **shown}

    async def set_portrait(self, args):
        from tavern.character.editor_images import apply_portrait, portrait_png

        item = self.card(args.card_ref)
        digest = None
        if args.file_ref:
            file = next((f for f in self.owner.files if f["ref"] == args.file_ref), None)
            if file is None:
                raise ValueError("文件引用不存在或已移除，请查看当前文件列表。")
            digest = await asyncio.to_thread(portrait_png, self.owner.store, self.owner.wid, file)
        apply_portrait(item, digest)
        self.owner.event(
            "draft_change", {"card_ref": args.card_ref, "reason": "设置头像" if digest else "移除头像"}
        )
        return {"card_ref": args.card_ref, "portrait": bool(digest), "saved_to_library": False}

    async def revert_draft(self, args):
        current = self.card(args.card_ref)
        old = next((c for c in self.owner.base["cards"] if c["ref"] == args.card_ref), None)
        if old:
            self.owner.working["cards"][self.owner.working["cards"].index(current)] = copy.deepcopy(old)
        else:
            self.owner.working["cards"].remove(current)
        self.owner.reads.pop(args.card_ref, None)
        return {
            "card_ref": args.card_ref,
            "restored_round_start": bool(old),
            "removed_new_draft": old is None,
        }

    async def set_text_field(self, args):
        pointer = self.view.pointer(args.path, restore=True)
        if any(hidden_field(part) for part in jsonpointer.JsonPointer(pointer).parts):
            raise ValueError("指纹和哈希由程序维护，不接受模型修改")
        try:
            value = jsonpointer.resolve_pointer(self.card(args.card_ref)["document"], pointer)
        except jsonpointer.JsonPointerException:
            raise ValueError(
                "目标文本字段不存在；请用 overview 或 read_field 确认路径，新增字段使用 patch_draft"
            ) from None
        if not isinstance(value, str):
            raise ValueError("set_text_field 只能替换已有字符串字段；结构修改请使用 patch_draft")
        return await self.patch_draft(
            Patch(
                card_ref=args.card_ref,
                comment=args.comment,
                operations=[Operation(op="replace", path=args.path, value=args.text)],
            )
        )

    async def patch_draft(self, args):
        operations = [op.model_dump(by_alias=True, exclude_unset=True) for op in args.operations]
        if args.document_ref is not None:
            root = self.view.pointer(self.document_node(args.card_ref, args.document_ref).path)
            for op in operations:
                for k in ("path", "from"):
                    if k in op:
                        jsonpointer.JsonPointer(op[k])
                        op[k] = root + op[k]
        return self.apply_operations(args.card_ref, self.view.operations(operations), args.comment)

    def apply_operations(self, ref, operations, comment):
        item = self.card(ref)

        def check(document, op):
            if "from" in op:
                self.require_read(ref, op["from"], document=document)
            path = op["path"]
            if op["op"] in {"add", "copy", "move"} and path:
                parent_path, _, key = path.rpartition("/")
                parent = jsonpointer.resolve_pointer(document, parent_path, default=None)
                # Check the live patch copy: earlier operations can move a different
                # value into this path before the add is applied.
                if isinstance(parent, dict):
                    if jsonpointer.unescape(key) in parent:
                        self.require_read(ref, path, document=document)
                    return
                if isinstance(parent, list) and key == "-":
                    return
                if not isinstance(parent, (dict, list)):
                    raise ValueError("add 的父路径须为对象或数组；请先创建缺失的父字段")
                path = parent_path
            self.require_read(ref, path, document=document)

        applied = []
        changed = self.view.patch_original(item["document"], operations, check=check, applied=applied)
        (validate_worldbook_document if is_worldbook(item) else validate_document)(changed)
        pinned = {}
        nodes = self.directory.index(item)
        if all(op["op"] == "replace" and not isinstance(op["value"], (dict, list)) for op in applied):
            pinned = {n.path: n.ref for n in nodes.values() if n.ref.startswith("N")}
        before = item["document"]
        item.update(document=changed, kind="draft")
        self.directory.index(item, pinned)
        after_patch(self.owner.reads, ref, before, changed, applied)
        self.owner.event("draft_change", {"card_ref": ref, "reason": comment})
        return {"card_ref": ref, "accepted": True}

    async def set_opening(self, args):
        item = self.card(args.card_ref)
        changed = copy.deepcopy(item["document"])
        data = card_view(changed)
        prefix = card_root(changed)
        greetings = [data.get("first_mes", ""), *data.get("alternate_greetings", [])]
        if args.action != "add" and not 0 <= args.index < len(greetings):
            raise ValueError("开场编号不存在，index 从 0 开始")

        def opening_path(index):
            return prefix + ("/first_mes" if index == 0 else f"/alternate_greetings/{index - 1}")

        if args.action in {"update", "remove", "move"}:
            self.require_read(args.card_ref, opening_path(args.index))
        by_path = {n.path: n.ref for n in self.directory.index(item).values() if n.branch == "openings"}
        handles = [by_path.get(opening_path(i)) for i in range(len(greetings))]
        if args.action in {"add", "update"}:
            if args.narrative is None:
                raise ValueError("新增或修改开场需要完整 narrative")
            narrative = self.view.restore(args.narrative)
            if args.action == "add":
                if args.index > len(greetings):
                    raise ValueError("插入位置超过开场数量")
                greetings.insert(args.index, narrative)
                handles.insert(args.index, None)
            else:
                greetings[args.index] = narrative
        elif args.action == "remove":
            if len(greetings) == 1:
                raise ValueError("必须保留一个默认开场；可把正文设为空")
            greetings.pop(args.index)
            handles.pop(args.index)
        else:
            if args.to_index is None or args.to_index >= len(greetings):
                raise ValueError("需要有效的目标开场编号")
            greetings.insert(args.to_index, greetings.pop(args.index))
            handles.insert(args.to_index, handles.pop(args.index))
        if args.action != "update" or not args.index or "first_mes" in data:
            data["first_mes"] = greetings[0]
        if len(greetings) > 1 or "alternate_greetings" in data:
            data["alternate_greetings"] = greetings[1:]
        validate_document(changed)
        item.update(document=changed, kind="draft")
        self.directory.index(item, {opening_path(i): handle for i, handle in enumerate(handles) if handle})
        if args.action in {"add", "update"}:
            remember(self.owner.reads, args.card_ref, changed, opening_path(args.index))
        return {"card_ref": args.card_ref, "accepted": True, "opening_count": len(greetings)}

    async def validate_draft(self, args):
        item = self.card(args.card_ref)
        return {"card_ref": args.card_ref, **item_report(item)}

    async def test_draft(self, args):
        from tavern.character.editor_sandbox import test_card

        result = await test_card(
            self.owner.store,
            self.card(args.card_ref),
            args.index,
            self.view.restore(args.samples),
            self.view.restore([a.model_dump() for a in args.display_assertions]),
            self.view.restore([op.model_dump(by_alias=True, exclude_unset=True) for op in args.state_patch]),
        )
        # Keep one complete copy of each distinct text. The UI probe retains
        # its existing shape. References here only point within this sample.
        for check in result["checks"]:
            if check["check"] != "regex":
                continue
            seen = {check["source"]: "source"}
            for key, text in check["observed"].items():
                if text in seen:
                    check["observed"][key] = {"same_as": seen[text]}
                else:
                    seen[text] = key
        return result

    async def read_skill(self, args):
        return {"resource": args.resource, "text": self.view.protocol_text(guide_text(args.resource))}

    async def write_handoff(self, args):
        limit = self.owner.cfg.card_author_config.handoff_tokens
        size = count_text(args.content, self.owner.cfg)
        if not args.content.strip() or size > limit:
            raise ValueError(f"交接笔记须非空，最多 {limit} tokens，当前 {size}。原笔记已保留。")
        self.owner.working["state"]["handoff"] = self.view.restore(args.content)
        return {"accepted": True, "tokens": size}

    async def new_context(self, args):
        await self.write_handoff(args)
        self.owner.rolled = True
        return {"accepted": True, "message": "交接笔记已保存，继续本轮任务"}

    async def search_history(self, args):
        from tavern.character.editor_attachments import file_metadata

        messages = await run_io(self.owner.edits.messages, self.owner.wid, search=(args.query, args.limit))
        return {
            "matches": [
                {
                    "ref": m["ref"],
                    "role": m["role"],
                    "preview": self.view.text(m["content"])[:240],
                    "discarded": bool(m.get("discarded")),
                    "attachments": file_metadata(m.get("attachments", [])),
                }
                for m in messages
            ],
            "preview_only": True,
        }

    async def read_history(self, args):
        message = await run_io(self.source_message, args.ref)
        from tavern.character.editor_attachments import file_metadata

        # Before commit, the paired results only exist in recoverable progress.
        # Inspect in order because a provider may reuse call IDs across batches.
        trace = (
            self.owner.trace
            if args.ref in self.owner.current_refs
            else await run_io(self.owner.edits.message_trace, self.owner.wid, message)
        )
        directory, exchanges, calls = [], [], {}
        requested = set(args.calls)
        for row in trace:
            for call in row.get("tool_calls", []):
                calls[call["id"]] = call["function"]
            if row.get("role") != "tool":
                continue
            paired = calls.pop(row.get("tool_call_id"), None)
            if paired is None:
                continue
            number = len(directory) + 1
            entry = {"number": number, "tool": paired["name"]}
            if row.get("_tool_error"):
                entry["failed"] = True
            if paired["name"] == "read_history" and not row.get("_tool_error"):
                # Link to the source, never nest serialized copies of past traces.
                entry["history_ref"] = json.loads(paired["arguments"]).get("ref")
            directory.append(entry)
            if number in requested:
                item = {**entry, "arguments": paired["arguments"]}
                if "history_ref" not in entry:
                    item["result"] = row["content"]
                else:
                    item["notice"] = "用 history_ref 回读原消息和工具目录。"
                exchanges.append(item)
        if any(i < 1 or i > len(directory) for i in requested):
            raise ValueError(f"该消息有 {len(directory)} 个已配对工具结果，请先省略 calls 查看目录")
        return {
            "ref": args.ref,
            "role": message["role"],
            "discarded": bool(message.get("discarded")),
            "text": message["content"],
            "targets": message.get("target_labels", []),
            "selected_skill": message.get("skill"),
            "tools": directory,
            "tool_exchanges": exchanges,
            "attachments": file_metadata(message.get("attachments", [])),
        }
