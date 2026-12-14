"""Text editing and read evidence across real editor run/window boundaries."""

import copy
import json
from types import SimpleNamespace

import pytest

from tavern.character.card_author import CardAuthorService
from tavern.character.editor_reads import known
from tavern.character.editor_tools import EditorTools
from tavern.core.model_view import ModelView
from tavern.storage.store import Store, dump
from tests.backend.test_card_author import ToolLLM, fixture, import_fixture
from tests.backend.test_card_authoring import run


def text_call(path, text):
    return "set_text_field", {"card_ref": "C1", "path": path, "text": text, "comment": "修改正文"}


def tools_for(document=None):
    item = {"ref": "C1", "kind": "draft", "document": document or fixture()}
    owner = SimpleNamespace(
        working={"cards": [item]},
        request={},
        reads={},
        legacy=False,
        context=SimpleNamespace(view=ModelView(item["document"])),
        edits=SimpleNamespace(item=lambda working, ref: next(c for c in working["cards"] if c["ref"] == ref)),
        event=lambda *args: None,
    )
    return EditorTools(owner), item


async def read(tools, path=""):
    return await tools.execute("read_field", {"card_ref": "C1", "path": path})


async def test_worldbook_append_edit_copy_and_cross_card_move_preserve_identity():
    book = {
        "name": "同名",
        "character_book": {"entries": {"17": {"uid": 17, "comment": "旧港", "content": "原句"}}},
    }
    tools, card = tools_for(book)
    dest = {"ref": "C2", "kind": "reference", "worldbook": "internal", "document": copy.deepcopy(book)}
    tools.owner.working["cards"].append(dest)
    c = {"card_ref": "C1"}
    path = "/character_book/entries"
    await read(tools, path)
    for title in ("东港", "西港"):
        await tools.execute(
            "patch_draft",
            {
                **c,
                "comment": "追加",
                "operations": [
                    {"op": "add", "path": path + "/-", "value": {"comment": title, "content": title}}
                ],
            },
        )
    entries = card["document"]["character_book"]["entries"]
    assert [v["comment"] for v in entries.values()] == ["旧港", "东港", "西港"] and "-" not in entries
    node = (await tools.execute("list_documents", {**c, "branch": "entries"}))["documents"][0]["ref"]
    await tools.execute(
        "edit_document_text", {**c, "ref": node, "old_text": "原句", "text": "新句", "comment": "校对"}
    )
    assert card["document"]["character_book"]["entries"]["17"] == {
        "uid": 17,
        "comment": "旧港",
        "content": "新句",
    }
    args = {**c, "ref": node, "destination_card_ref": "C2", "comment": "搬运"}
    before = copy.deepcopy(tools.owner.working)
    with pytest.raises(ValueError, match="相同身份"):
        await tools.execute("transfer_document", {**args, "action": "move"})
    assert tools.owner.working == before
    copied = await tools.execute("transfer_document", {**args, "action": "copy"})
    assert len(dest["document"]["character_book"]["entries"]) == 2
    with pytest.raises(ValueError, match="完整读取"):
        await tools.execute(
            "transfer_document",
            {**args, "card_ref": "C2", "ref": copied["ref"], "destination_card_ref": "C1", "action": "move"},
        )
    await tools.execute("read_documents", {"card_ref": "C2", "refs": [copied["ref"]], "part": "raw"})
    await tools.execute(
        "transfer_document",
        {
            "card_ref": "C2",
            "ref": copied["ref"],
            "destination_card_ref": "C1",
            "action": "move",
            "comment": "移回",
        },
    )
    assert len(dest["document"]["character_book"]["entries"]) == 1
    assert len(card["document"]["character_book"]["entries"]) == 4


async def test_document_handles_follow_openings_and_only_full_target_read_allows_local_edit():
    document = fixture()
    document["alternate_greetings"] = ["留灯。只改这句。", "另一个开场"]
    text = "潮水。" * 3000 + "第七枚铜铃"
    document["character_book"]["entries"][0]["content"] = text
    tools, card = tools_for(document)
    c = {"card_ref": "C1"}
    found = await tools.execute("search_documents", {"query": "铜铃"})
    assert found["total"] == 1 and "铜铃" in found["matches"][0]["preview"]
    result = await tools.execute("read_documents", {**c, "all_constants": True, "part": "body"})
    assert [d["body"] for d in result["documents"]] == [text]
    nodes = (await tools.execute("list_documents", {**c, "branch": "openings", "limit": None}))["documents"]
    second = nodes[1]["ref"]
    await tools.execute("read_documents", {**c, "refs": [second], "part": "properties"})
    args = {**c, "ref": second, "old_text": "只改这句", "text": "等潮来", "comment": "改最后一句"}
    with pytest.raises(ValueError, match="完整读取"):
        await tools.execute("edit_document_text", args)
    await tools.execute("read_documents", {**c, "refs": [second], "part": "body"})
    await tools.execute("set_opening", {**c, "index": 0, "action": "add", "narrative": "新开场"})
    read_back = await tools.execute("read_documents", {**c, "refs": [second]})
    assert read_back["documents"][0]["title"] == "开场 3"
    await tools.execute("edit_document_text", args)
    assert card["document"]["alternate_greetings"] == ["开场一", "留灯。等潮来。", "另一个开场"]


@pytest.mark.parametrize("wrapped", [False, True])
async def test_text_field_preserves_long_literal_text_and_unrelated_data(wrapped):
    document = fixture()
    opaque = "0123456789abcdef0123456789abcdef"
    document["extensions"][opaque] = {"a/b~c": '原文 "引用" ' + opaque, "source_hash": "private-version"}
    if wrapped:
        document = {"spec": "chara_card_v2", "spec_version": "2.0", "data": document}
    tools, item = tools_for(document)
    before = copy.deepcopy(document)
    prefix = "/data" if wrapped else ""
    path = prefix + "/character_book/entries/0/content"
    await read(tools, path)
    text = ('他说："未知"。\n`stat_data` {{user}} \\n 原样保留\n' * 1000) + "完整尾部"
    await tools.execute(*text_call(path, text))
    expected = copy.deepcopy(before)
    (expected["data"] if wrapped else expected)["character_book"]["entries"][0]["content"] = text
    assert item["document"] == expected
    await tools.execute(*text_call(path, ""))
    assert (item["document"]["data"] if wrapped else item["document"])["character_book"]["entries"][0][
        "content"
    ] == ""
    # The new entry point uses the same reversible paths and text mapping.
    actual = prefix + "/extensions/" + opaque + "/a~1b~0c"
    projected = tools.view.pointer(actual)
    result = await read(tools, projected)
    assert opaque not in dump(result)
    await tools.execute(*text_call(projected, result["text"] + " 新内容"))
    current = item["document"]["data"] if wrapped else item["document"]
    assert current["extensions"][opaque] == {
        "a/b~c": '原文 "引用" ' + opaque + " 新内容",
        "source_hash": "private-version",
    }
    with pytest.raises(ValueError, match="未知资料短编号"):
        await tools.execute(*text_call(projected, "@D999999"))


async def test_text_field_rejects_unread_nontext_missing_hidden_and_stale_values():
    tools, item = tools_for()
    before = copy.deepcopy(item["document"])
    with pytest.raises(ValueError, match="完整读取"):
        await tools.execute(*text_call("/description", "不应写入"))
    await read(tools)
    for path in ("/extensions", "/missing", "/extensions/source_hash"):
        with pytest.raises((ValueError, LookupError)):
            await tools.execute(*text_call(path, "不应写入"))
        assert item["document"] == before
    item["document"]["description"] = "外部更新"
    with pytest.raises(ValueError, match="完整读取"):
        await tools.execute(*text_call("/description", "不能覆盖外部更新"))
    # A sibling version is still valid even though the root version changed.
    await tools.execute(*text_call("/character_book/entries/0/comment", "新标题"))
    assert item["document"]["description"] == "外部更新"


async def test_removing_read_array_element_does_not_authorize_unseen_successor():
    tools, item = tools_for()
    path = "/character_book/entries/0"
    await read(tools, path)
    original = copy.deepcopy(item["document"])
    remove = {"op": "remove", "path": path}
    with pytest.raises(ValueError, match="完整读取"):
        await tools.execute(
            "patch_draft",
            {
                "card_ref": "C1",
                "comment": "删除后误覆盖未读条目",
                "operations": [remove, {"op": "add", "path": path + "/extensions", "value": {}}],
            },
        )
    assert item["document"] == original
    await tools.execute(
        "patch_draft",
        {
            "card_ref": "C1",
            "comment": "删除已读条目",
            "operations": [remove],
        },
    )
    assert item["document"]["character_book"]["entries"][0]["comment"] == "变量规则"
    with pytest.raises(ValueError, match="完整读取"):
        await tools.execute(*text_call("/character_book/entries/0/content", "不能写入未读条目"))


async def test_previews_and_historical_versions_do_not_grant_current_read_evidence():
    tools, item = tools_for()
    item["document"]["creator_notes"] = "https://example.invalid/private?token=private-query"
    item["document"]["character_book"]["entries"][0]["extensions"] = {"content": "实际生效"}
    tools.owner.base = copy.deepcopy(tools.owner.working)
    item["base_document"] = copy.deepcopy(item["document"])
    report = await tools.execute("validate_draft", {"card_ref": "C1"})
    assert "private-query" not in str(report) and report["compatibility"]["url_count"] == 1
    hits = await tools.execute("search_documents", {"query": "普通世界设定"})
    assert hits["matches"][0]["overridden_by"] == "/character_book/entries/0/extensions/content"
    await tools.execute("overview", {"card_ref": "C1"})
    await tools.execute("search_entries", {"card_ref": "C1", "query": "人物"})
    for version in ("saved", "round_start"):
        await tools.execute("read_field", {"card_ref": "C1", "path": "", "version": version})
    with pytest.raises(ValueError, match="完整读取"):
        await tools.execute(*text_call("/character_book/entries/0/content", "不得视为已读"))


async def test_completed_reads_and_writes_survive_next_run_and_service_restart(tmp_path):
    store = Store(tmp_path)
    editor = CardAuthorService(store)
    wid = editor.edits.create(import_fixture(store)["id"])["id"]
    try:
        first = await run(
            editor,
            wid,
            ToolLLM(
                [
                    ("read_field", {"card_ref": "C1", "path": "/character_book"}),
                    text_call("/character_book/entries/0/content", "第一轮正文"),
                ]
            ),
        )
        assert first["status"] == "completed"
        saved = editor.edits.context(wid)
        await editor.close()
        editor = CardAuthorService(Store(tmp_path))
        provider = ToolLLM(
            [
                (
                    "patch_draft",
                    {
                        "card_ref": "C1",
                        "comment": "下一轮直接编辑已知版本",
                        "operations": [
                            {
                                "op": "replace",
                                "path": "/character_book/entries/0/content",
                                "value": "第二轮正文",
                            },
                            {
                                "op": "replace",
                                "path": "/character_book/entries/0/comment",
                                "value": "第二轮标题",
                            },
                        ],
                    },
                )
            ]
        )
        second = await run(editor, wid, provider)
        assert second["status"] == "completed"
        assert not any(e["payload"].get("status") == "error" for e in editor.edits.events(second["id"]))
        entry = editor.edits.get(wid)["document"]["character_book"]["entries"][0]
        assert (entry["content"], entry["comment"]) == ("第二轮正文", "第二轮标题")
        outbound = dump(provider.call_log)
        assert "普通世界设定" in outbound
        carried = [
            json.loads(call["function"]["arguments"])
            for message in provider.call_log[0]
            for call in message.get("tool_calls", [])
            if call["function"]["name"] == "set_text_field"
        ]
        assert carried[0]["text"] == "第一轮正文"
        assert "read_versions" not in outbound
        assert all(digest not in outbound for digest in saved["read_versions"]["C1"].values())
    finally:
        await editor.close()


@pytest.mark.parametrize("invalidation", ["rollover", "model", "draft", "old_context", "revert"])
async def test_removed_or_rebuilt_context_requires_fresh_read(tmp_path, invalidation):
    store = Store(tmp_path)
    editor = CardAuthorService(store)
    wid = editor.edits.create(import_fixture(store)["id"])["id"]
    try:
        await run(editor, wid, ToolLLM([("read_field", {"card_ref": "C1", "path": "/description"})]))
        prefix = []
        if invalidation == "rollover":
            prefix = [("new_context", {"content": "保留修改目标，换窗后继续。"})]
        elif invalidation == "revert":
            prefix = [
                text_call("/description", "临时更改"),
                ("revert_draft", {"card_ref": "C1", "comment": "撤销"}),
            ]
        elif invalidation == "model":
            settings = store.settings_document()
            settings.shared.card_author.model = "different-model"
            store.save_settings(settings)
        else:
            # Simulate an externally edited draft or a pre-upgrade context record.
            with store.connection() as db:
                if invalidation == "draft":
                    ws = editor.edits.load(db, wid)
                    ws["cards"][0]["document"]["description"] = "人工修改"
                    editor.edits.write(db, ws, increment=True)
                else:
                    saved = editor.edits.context(wid)
                    saved.pop("read_versions")
                    db.execute(
                        "UPDATE card_edit_contexts SET payload=? WHERE workspace=?", (dump(saved), wid)
                    )
        provider = ToolLLM(
            [
                *prefix,
                text_call("/description", "首次不应通过"),
                ("read_field", {"card_ref": "C1", "path": "/description"}),
                text_call("/description", "重新读取后通过"),
            ]
        )
        result = await run(editor, wid, provider)
        assert result["status"] == "completed", result["error"]
        results = [
            e["payload"]
            for e in editor.edits.events(result["id"])
            if e["kind"] == "tool_finished" and e["payload"]["tool"] == "set_text_field"
        ]
        assert [r["status"] for r in results[-2:]] == ["error", "completed"]
        assert "完整读取" in results[-2]["detail"]
    finally:
        await editor.close()


async def test_read_versions_resume_after_transport_failure(tmp_path):
    store = Store(tmp_path)
    editor = CardAuthorService(store)
    wid = editor.edits.create(import_fixture(store)["id"])["id"]

    class Failure(ToolLLM):
        async def chat(self, messages, **kwargs):
            if self.call_count == 2:
                raise ValueError("offline fixture failure")
            async for chunk in super().chat(messages, **kwargs):
                yield chunk

    try:
        failed = await run(
            editor,
            wid,
            Failure(
                [
                    ("read_field", {"card_ref": "C1", "path": "/description"}),
                    text_call("/description", "中断前版本"),
                ]
            ),
        )
        assert failed["status"] == "error"
        await editor.close()
        editor = CardAuthorService(Store(tmp_path))
        resumed = await run(
            editor, wid, ToolLLM([text_call("/description", "续接版本")]), "", resume=failed["id"]
        )
        assert resumed["status"] == "completed", resumed["error"]
        assert editor.edits.get(wid)["document"]["description"] == "续接版本"
    finally:
        await editor.close()


async def test_failed_atomic_patch_preserves_document_and_read_versions():
    tools, item = tools_for()
    await read(tools)
    before, reads = copy.deepcopy(item["document"]), copy.deepcopy(tools.owner.reads)
    with pytest.raises(Exception):
        await tools.execute(
            "patch_draft",
            {
                "card_ref": "C1",
                "comment": "失败批次",
                "operations": [
                    {"op": "replace", "path": "/description", "value": "不能部分写入"},
                    {"op": "test", "path": "/name", "value": "错误名称"},
                ],
            },
        )
    assert item["document"] == before and tools.owner.reads == reads
    assert known(reads, "C1", item["document"], "/description")


async def test_history_after_rollover_can_select_current_results_without_recursive_replay():
    tools, _ = tools_for()
    owner = tools.owner
    owner.current_refs = ["H1"]
    owner.wid = "workspace"
    owner.files = []
    owner.edits.messages = lambda *a, **k: [{"ref": "H1", "role": "user", "content": "核对本轮"}]

    def pair(name, args, result):
        return [
            {
                "role": "assistant",
                "tool_calls": [{"id": "reused", "function": {"name": name, "arguments": dump(args)}}],
            },
            {"role": "tool", "tool_call_id": "reused", "content": dump(result)},
        ]

    owner.trace = pair("read_field", {"card_ref": "C1"}, {"text": "完整原文尾部"})
    owner.trace.extend(pair("new_context", {"content": "继续"}, {"accepted": True}))
    first = await tools.execute("read_history", {"ref": "H1", "calls": [1]})
    assert "完整原文尾部" in first["tool_exchanges"][0]["result"]
    owner.trace.extend(pair("read_history", {"ref": "H1", "calls": [1]}, first))
    nested = await tools.execute("read_history", {"ref": "H1", "calls": [3]})
    assert "完整原文尾部" not in dump(nested)
    assert nested["tool_exchanges"][0]["history_ref"] == "H1"
    assert not owner.reads
