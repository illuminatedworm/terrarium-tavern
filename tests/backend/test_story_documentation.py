"""Keep documented schemas, source descriptions and successful examples executable."""

import copy
import json
import re
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

from tavern.core.model_view import ModelView
from tavern.core.models import Settings, TurnRequest
from tavern.media.config import SPECS as MEDIA_SPECS
from tavern.novel.tools import MAIN_SPECS
from tavern.story.agent import StoryAgent
from tavern.story.protocol import success
from tavern.story.state import new_state
from tavern.story.tools import SPECS, AgentTools, tool_definitions
from tests.backend.test_story import Script
from tools.export_story_tools import ENTRY, EXAMPLES, NOTE_KEY, generated_documents


def test_generated_documents_and_catalog_match_source():
    for path, expected in generated_documents():
        assert path.read_text(encoding="utf-8") == expected, f"Run tools/export_story_tools.py: {path}"
    summary_path = Path(__file__).resolve().parents[2] / "docs/reference/story-tools-summary.md"
    summary = summary_path.read_text(encoding="utf-8")
    table = summary.split("## 完整工具列表", 1)[1].split("## 编辑参数补充", 1)[0]
    assert set(re.findall(r"^\| `([a-z_]+)` \|", table, re.M)) == set(SPECS)


@pytest.mark.parametrize(
    "name", [name for name in SPECS if name not in MAIN_SPECS and name not in MEDIA_SPECS]
)
async def test_documented_minimal_results_match_execution(name):
    settings = Settings()
    state = new_state()
    state["notes"][NOTE_KEY] = {
        "key": NOTE_KEY,
        "content": "明天去港口。",
        "kind": "plan",
        "status": "active",
        "revision": 1,
        "sources": [],
    }
    document = {
        "name": "向导",
        "description": "角色描述。",
        "character_book": {
            "entries": [
                {
                    "id": "port",
                    "comment": ENTRY["title"],
                    **{key: value for key, value in ENTRY.items() if key not in ("ref", "title")},
                }
            ]
        },
    }
    request = TurnRequest(
        operation_id="docs",
        expected_revision=0,
        text="我明天去港口。",
        allow_content_edit=True,
        update_variables=True,
    )
    history = [{"id": "opening", "role": "assistant", "raw": "向导收起地图，问你明天想去哪儿。"}]
    user_message = {"id": "input", "role": "user", "raw": request.text}
    owner = SimpleNamespace(
        document=document,
        session={"plot_enabled": True},
        state=state,
        snapshot={"state": {"stat_data": {"hp": 8}}, "scopes": {}},
        history=history,
        user_message=user_message,
        source_history=[*history, user_message],
        settings=settings,
        request=request,
        model_view=ModelView(document),
        tid="docs",
        output_id="draft-body",
        patch_state_done=False,
        story=None,
        must_rollover=False,
        preview=SimpleNamespace(replace=lambda text, **_: None),
        new_trace=[],
        definitions=tool_definitions({"policy_effective": "directed", "plot_enabled": True}),
    )

    async def retrieve(query, **options):
        assert query == "港口" and not options["include_ref"] and options["include_title"]
        return {
            "matches": [
                {
                    "ref": "L1",
                    "title": ENTRY["title"],
                    "text": "<lorebook>\n" + ENTRY["content"] + "\n</lorebook>",
                }
            ]
        }

    owner.lore_refs = MethodType(StoryAgent.lore_refs, owner)
    if name == "read_lore_full":
        owner.snapshot["lore_injections"] = [
            {"id": "port", "content": ENTRY["content"], "anchor_id": "input"}
        ]
    owner.retrieve = retrieve
    owner.script = Script(
        [*owner.source_history, {"id": owner.output_id, "role": "assistant", "raw": ""}], owner.snapshot
    )
    owner.receive_story = MethodType(StoryAgent.receive_story, owner)
    tools = AgentTools(owner)
    if name == "revise_content":
        await tools.execute("read_character", '{"ref":"description"}')
    if name in ("write_note", "archive_note"):
        await tools.execute("read_note", json.dumps({"key": NOTE_KEY}))
    arguments, expected = copy.deepcopy(EXAMPLES[name])
    # Tool parsing validates every documented top-level and nested parameter.
    result = await tools.execute(name, json.dumps(arguments, ensure_ascii=False))
    assert result == success(expected)
    if name == "write_note":
        assert state["notes"][NOTE_KEY]["sources"] == [{"message_id": user_message["id"]}]
    assert "revision" not in json.dumps(result)
