"""Refresh/check source descriptions and executable examples in the story tool docs."""

import argparse
import json
from pathlib import Path

from tavern.novel.service import DELIVERY_NOTICE, START_NOTICE
from tavern.novel.storage import MAX_LIVING, MAX_STARTS
from tavern.story.protocol import RECOVERY, success
from tavern.story.tools import SPECS

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_DOC = ROOT / "docs/reference/story-tools-examples.md"
REFERENCE = ROOT / "docs/reference/story-tools.md"
ERROR_MARKER = "## 错误码（由源码生成）"

# Small independent examples; backend tests execute these requests against a
# shared synthetic scene and compare actual result envelopes with these values.
NOTE_KEY = "计划/港口"
ENTRY = {
    "ref": "L1",
    "title": "港口",
    "content": "港口有一座灯塔。",
    "keys": ["港口"],
    "secondary_keys": [],
    "enabled": True,
}
NOTE_META = {"key": NOTE_KEY, "kind": "plan", "status": "active", "sources": []}
NOTICE = "正文完成后与本回合统一提交。"
EXAMPLES = {
    "generate_speech": (
        {"text": "明天在灯塔见。", "speaker": "向导", "delivery": "轻声"},
        {"saved_to_draft": True, "message": "已登记；正文接受并提交后开始生成，可在回复下查看进度"},
    ),
    "generate_image": (
        {"prompt": "雨中的港口灯塔", "references": ["I1"], "size": "1536x1024"},
        {"saved_to_draft": True, "message": "已登记；正文接受并提交后开始生成，可在回复下查看进度"},
    ),
    "view_image": (
        {"ref": "I1"},
        {"ref": "I1", "name": "人物参考", "message": "原图将在本批工具结果后提供"},
    ),
    "begin_story": (
        {},
        {
            "segment": 1,
            "message": "已开写第 1 段。下一次回复只写本段新增正文，不调用工具。接收后可继续使用工具。",
        },
    ),
    "present_ui": (
        {
            "spec": {
                "root": "map",
                "elements": {
                    "map": {
                        "type": "Scene",
                        "props": {
                            "title": "港口",
                            "height": 240,
                            "selection": {"$state": "/selection"},
                            "items": [
                                {"kind": "label", "x": 50, "y": 50, "text": "灯塔", "anchor": "middle"}
                            ],
                        },
                        "children": [],
                    }
                },
                "state": {"selection": "overview", "detail": ""},
            }
        },
        {
            "saved_to_draft": True,
            "message": "图形已接收，随本轮正文统一提交；界面操作仅改变本地显示或填写输入框。",
        },
    ),
    "find_lore_for_edit": (
        {"query": "港口"},
        {
            "matches": [{"ref": "L1", "title": "港口", "preview": "港口 港口 港口有一座灯塔。"}],
            "notice": "preview 仅用于定位；需要了解或核对目标完整内容时，使用 read_lore_entry。",
        },
    ),
    "read_lore_entry": ({"ref": "L1"}, ENTRY),
    "read_lore_full": ({"refs": ["L1"]}, {"entries": [{"ref": "L1", "text": ENTRY["content"]}]}),
    "recall_lore": (
        {"query": "港口"},
        {"matches": [{"ref": "L1", "title": "港口", "text": "<lorebook>\n港口有一座灯塔。\n</lorebook>"}]},
    ),
    "search_history": (
        {"query": "港口"},
        {
            "matches": [{"ref": "H2", "role": "user", "preview": "我明天去港口。"}],
            "notice": "使用 read 工具读取完整原文。",
        },
    ),
    "read_history": ({"ref": "H2"}, {"ref": "H2", "role": "user", "text": "我明天去港口。"}),
    "write_handoff": (
        {"current": [{"text": "明天去港口，相关笔记：计划/港口。"}]},
        {"saved_to_draft": True, "window": 1, "chapters": [], "notice": NOTICE},
    ),
    "new_context": (
        {},
        {
            "saved_to_draft": True,
            "window": 2,
            "chapters": [],
            "notice": NOTICE,
        },
    ),
    "search_notes": (
        {"query": "港口"},
        {"matches": [{**NOTE_META, "preview": "明天去港口。"}], "notice": "使用 read 工具读取完整原文。"},
    ),
    "read_note": ({"key": NOTE_KEY}, {**NOTE_META, "text": "明天去港口。"}),
    "write_note": (
        {"key": NOTE_KEY, "content": "用户表示明天去港口。", "kind": "fact", "sources": ["H2"]},
        {"key": NOTE_KEY, "saved_to_draft": True},
    ),
    "write_plot": (
        {
            "content": "## 核心\n- 守塔人为何藏起旧信？体验基调是轻松探秘，乐趣在于自己发现线索。\n"
            "## 锚点\n- 【一般收益】明早大退潮，通往灯塔岛的石道会露出水面两小时，步行上岛可省下高昂的包船费。\n"
            "- 【中性】旧信写于灯塔落成那天。\n"
            "## 各方动向\n- 守塔人想瞒住旧信的来历，正准备收起旧相册。\n"
            "## 当前阶段\n- 若玩家前往港口，可从码头的潮汐表得知通行时间。\n"
            "## 伏笔\n- 旧信上的火漆印也出现在落成典礼的照片里，尚未回收。"
        },
        {"saved_to_draft": True},
    ),
    "archive_note": ({"key": NOTE_KEY}, {"key": NOTE_KEY, "archived": True}),
    "read_state": ({}, {"path": "", "scope": "mvu", "text": '{"hp":8}'}),
    "patch_state": (
        {"operations": [], "comment": "本轮变量无变化"},
        {
            "saved_to_draft": True,
            "patch_state_completed": True,
            "notice": "已确认本轮变量无变化；未执行变量补丁或脚本回调。",
        },
    ),
    "revise_content": (
        {
            "operations": [{"op": "set_character", "field": "description", "value": "新的角色描述。"}],
            "comment": "用户要求调整描述",
        },
        {
            "saved_to_draft": True,
            "added_refs": [],
            "characters": [{"ref": "description", "text": "新的角色描述。"}],
            "entries": [],
            "removed_refs": [],
        },
    ),
    "read_character": ({"ref": "description"}, {"ref": "description", "exists": True, "text": "角色描述。"}),
    "set_retrieval_query": ({"query": ""}, {"saved_to_draft": True}),
    "roll_dice": (
        {"checks": [{"label": "固定修正", "formula": "1d1+2"}]},
        {
            "rolls": [
                {
                    "label": "固定修正",
                    "formula": "1d1+2",
                    "total": 3,
                    "pools": [{"sides": 1, "dice": [{"value": 1}], "total": 1}],
                }
            ]
        },
    ),
    "calculate": (
        {
            "code": "[2, 5, 8].reduce((sum, hit) => sum + Math.max(0, hit - 3), 0)",
            "commentary": "三段伤害分别扣除护甲，再合计。",
        },
        {"value": 7},
    ),
    "start_novel_research": (
        {"question": "查证人物早年经历", "background": "本局尚未遇见此人"},
        {
            "ref": "R1",
            "status": "running",
            "created": True,
            "notice": START_NOTICE,
        },
    ),
    "list_novel_research": (
        {},
        {"investigators": [], "slots_remaining": MAX_LIVING, "starts_remaining_this_turn": MAX_STARTS},
    ),
    "message_novel_research": (
        {"ref": "R1", "message": "请注明资料适用的年代"},
        {"ref": "R1", "status": "running"},
    ),
    "wait_novel_research": ({"ref": "R1", "timeout_seconds": 30}, {"ref": "R1", "status": "completed"}),
    "resume_novel_research": ({"ref": "R1"}, {"ref": "R1", "status": "running"}),
    "destroy_novel_research": ({"ref": "R1"}, {"ref": "R1", "status": "destroyed"}),
}

for _name in (
    "message_novel_research",
    "wait_novel_research",
    "resume_novel_research",
):
    EXAMPLES[_name][1]["notice"] = DELIVERY_NOTICE


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def descriptions():
    parts = [
        "# 剧情工具描述与调用示例",
        "",
        "按名称在[工具速查](story-tools-summary.md#完整工具列表)选择工具，可直接跳到本页的源码描述、请求与成功返回。参数约束与错误恢复见[完整协议](story-tools.md)。",
        "",
        "各示例独立使用同一虚构场景和默认返回选项。`H1` 是向导的开场白，"
        "`H2` 是用户的首条输入“我明天去港口。”，本轮接收的各段正文共用 `H3`。",
        "",
        "示例所用工具及剧情规划已开启，本轮已授权更新变量和修改设定，设定和笔记的当前全文已在上下文中。"
        "资料调查示例已配置可用来源，媒体示例已选好连接和人物参考图 I1。异步状态以实际任务为准。",
        "",
    ]
    assert set(EXAMPLES) == set(SPECS)
    for name, (_, description) in SPECS.items():
        arguments, result = EXAMPLES[name]
        parts.extend(
            [
                f"## `{name}`",
                "",
                "```text",
                description,
                "```",
                "",
                "请求：",
                "",
                "```json",
                encoded(arguments),
                "```",
                "",
                "成功返回：",
                "",
                "```json",
                encoded(success(result)),
                "```",
                "",
            ]
        )
    parts.extend(
        [
            "## 运行时追加的描述",
            "",
            "以下文本以一个空格追加在工具描述末尾；占位符发送前替换为配置值。",
            "",
            "| 工具 | 追加文本全文 | 条件 |",
            "|---|---|---|",
            "| `write_handoff` | `Limits: current {handoff_tokens} tokens, each chapter {chapter_tokens}, all chapters {chapters_total_tokens}.` | 当前交接、单章与章节总量上限。 |",
            "| `new_context` | `Limits: current {handoff_tokens} tokens, each chapter {chapter_tokens}, all chapters {chapters_total_tokens}.` | 同上，适用于换窗时提交的交接。 |",
            "| `write_note` | `Content limit: {note_tokens} tokens.` | 当前单条笔记上限。 |",
            "| `write_plot` | `Content limit: {plot_tokens} tokens.` | 当前剧情规划上限。 |",
            "| `recall_lore` | `Uses {channel_names} recall.` | 提供检索设置时追加；通道依次去重，映射为 keyword、BM25、semantic；多项使用逗号及最后的 ` and ` 连接。 |",
            "| `recall_lore` | `Reranking orders and filters candidates by relevance.` | 开启 reranker 时追加在上一句之后。 |",
            "",
        ]
    )
    return "\n".join(parts)


def errors():
    parts = [
        ERROR_MARKER,
        "",
        "`retryable=true` 表示处理 `next_action` 指出的原因后可再次调用。",
        "",
        "| code | 可修正重试 | 默认 next_action |",
        "|---|---|---|",
    ]
    parts.extend(
        f"| `{code}` | {'是' if retry else '否'} | {action} |" for code, (retry, action) in RECOVERY.items()
    )
    return "\n".join(parts) + "\n"


def generated_documents():
    yield EXAMPLES_DOC, descriptions()

    protocol = REFERENCE.read_text(encoding="utf-8").split(ERROR_MARKER, 1)[0].rstrip()
    yield REFERENCE, protocol + "\n\n" + errors()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Fail if committed documentation differs from source."
    )
    args = parser.parse_args()
    for path, expected in generated_documents():
        if args.check:
            if path.read_text(encoding="utf-8") != expected:
                raise SystemExit(f"工具文档需要更新：{path.relative_to(ROOT)}")
        else:
            path.write_text(expected, encoding="utf-8", newline="\n")
    print(f"已{'核对' if args.check else '更新'} {len(SPECS)} 个工具的描述、示例和错误码。")


if __name__ == "__main__":
    main()
