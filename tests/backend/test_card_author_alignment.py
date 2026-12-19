"""Editor cache contracts through the real agent and offline HTTP transport."""

import copy
import json
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

from tavern.character.card_author import CardAuthorService
from tavern.character.editor_cache import DEFAULT_FOLLOW
from tavern.character.editor_context import EditorContext
from tavern.chatgpt.provider import ChatGPTProvider
from tavern.core.models import CardAuthorRequest, Settings
from tavern.scripting.model_transport import ModelTransport
from tavern.search.retrieval_config import Provider
from tavern.storage.backup import backup, restore
from tavern.storage.maintenance import cleanup
from tavern.storage.store import Store
from tests.backend.test_card_author import ToolLLM, import_fixture
from tests.backend.test_story_alignment import reply
from tests.support.model_transport import blocks, sse


def test_native_card_edit_keeps_exact_body_and_rejects_ambiguous_or_unfinished_writes():
    from pydantic import ValidationError

    from tavern.character.editor_tools import TextField
    from tavern.scripting.native_response import response_arguments

    def decode(raw):
        return TextField.model_validate_json(
            response_arguments({"type": "custom_tool_call", "name": "set_text_field", "input": raw})
        )

    header = '{"card_ref":"C1","path":"/data/description","comment":"修改展示"}'
    text = '  <script>const s = "{{user}}";</script>\r\n*** End Text\n' + r"/\d+\s*$/g" + "\n\n"
    assert decode(header + "\n" + text + "\n*** End Text\n").text == text
    assert decode(header + "\r\n" + text + "\r\n*** End Text").text == text
    assert decode(header + "\n\n*** End Text").text == ""
    for raw in (
        header,
        header + "\n*** End Text",
        header + "\n未完成",
        header + "\n正文\n*** End Text\n附言",
        header[:-1] + ',"card_ref":"C2"}\n正文\n*** End Text',
        header[:-1] + ',"text":"另一份原文"}\n正文\n*** End Text',
        header.replace("修改展示", r"\ud800") + "\n正文\n*** End Text",
        "[1]\n原文\n*** End Text",
    ):
        with pytest.raises(ValidationError):
            decode(raw)


class Editor:
    def __init__(self, tmp_path, monkeypatch, api, mode="runtime", *, official=False):
        self.store = Store(tmp_path)
        settings = self.store.settings_document()
        settings.story.model.api_mode = api
        settings.shared.card_author.api_mode = api
        settings.shared.providers[0].api_key = "editor-test-secret"
        settings.shared.providers[0].base_url = "https://fixture.test"
        settings.shared.network.api_proxy = False
        settings.shared.card_author.model = "editor-model"
        settings.shared.card_author.cache.mode = mode
        if official:
            settings.shared.providers.append(
                Provider(id="official", auth_mode="openai_api_key", api_key="editor-test-secret")
            )
            settings.shared.card_author.provider_id = "official"
            settings.shared.card_author.api_path = "v1"
            settings.shared.card_author.model = "gpt-6.1-sol"
        self.store.save_settings(settings)
        self.service = CardAuthorService(self.store)
        self.workspace = self.service.edits.create(import_fixture(self.store)["id"])
        self.requests, self.plans = [], []
        self.api = api

        async def factory(cfg, capture):
            plan = iter(self.plans.pop(0))

            def route(request):
                self.requests.append(request)
                payload = reply(api, next(plan))
                # Native Anthropic yields for tools with tool_use, not end_turn.
                if api == "anthropic" and any(p["type"] == "tool_use" for p in payload["content"]):
                    payload["stop_reason"] = "tool_use"
                return sse(api, payload)

            provider = ChatGPTProvider if official else ModelTransport
            return provider(
                cfg, cfg.api_key, capture, http_client=httpx.AsyncClient(transport=httpx.MockTransport(route))
            )

        monkeypatch.setattr("tavern.character.card_author.make_provider", factory)

    async def run(self, plan, text="编辑草稿"):
        self.plans.append(plan)
        ws = self.service.edits.conversation(self.workspace["id"])
        run = self.service.submit(
            ws["id"],
            CardAuthorRequest(text=text, expected_revision=ws["revision"], operation_id=str(len(ws["runs"]))),
        )
        await self.service.tasks[run["id"]]
        result = self.service.edits.run(run["id"])
        assert result["status"] == "completed", result["error"]
        return result

    def tool(self, index, name, args):
        parts = blocks(self.api, "正在编辑")
        parts.insert(
            1,
            {"type": "tool_use", "id": f"tool{index}", "name": name, "input": args}
            if self.api == "anthropic"
            else {
                "type": "function_call",
                "id": f"fc{index}",
                "call_id": f"tool{index}",
                "name": name,
                "arguments": json.dumps(args),
            },
        )
        return parts

    def wire(self, request):
        body = json.loads(request.content)
        return body["messages" if self.api == "anthropic" else "input"]


@pytest.mark.parametrize("api", ["anthropic", "responses"])
async def test_text_tool_native_schema_and_cross_turn_read_evidence(tmp_path, monkeypatch, api):
    editor = Editor(tmp_path, monkeypatch, api)

    async def execute(plan):
        editor.plans.append(plan)
        ws = editor.service.edits.get(editor.workspace["id"])
        result = editor.service.submit(
            ws["id"],
            CardAuthorRequest(
                text="修改世界书正文", expected_revision=ws["revision"], operation_id=str(len(ws["runs"]))
            ),
            legacy=False,
        )
        await editor.service.tasks[result["id"]]
        result = editor.service.edits.run(result["id"])
        assert result["status"] == "completed", result["error"]
        failures = [
            e
            for e in editor.service.edits.events(result["id"])
            if e["kind"] == "tool_finished" and e["payload"]["status"] == "error"
        ]
        assert not failures

    try:
        await execute(
            [
                editor.tool(1, "read_field", {"card_ref": "C1", "path": "/character_book"}),
                blocks(api, "已读取"),
            ]
        )
        evidence = editor.service.edits.context(editor.workspace["id"])["read_versions"]
        text = '他说："未知"。\n`Money` {{user}} \\n\n完整尾部'
        await execute(
            [
                editor.tool(
                    2,
                    "set_text_field",
                    {
                        "card_ref": "C1",
                        "path": "/character_book/entries/0/content",
                        "text": text,
                        "comment": "修改正文",
                    },
                ),
                blocks(api, "完成"),
            ]
        )
        body = json.loads(editor.requests[-1].content)
        schema = next(t for t in body["tools"] if t["name"] == "set_text_field")
        parameters = schema["input_schema" if api == "anthropic" else "parameters"]
        assert set(parameters["properties"]) == {"card_ref", "path", "text", "comment"}
        assert all(p["type"] == "string" for p in parameters["properties"].values())
        assert (
            editor.service.edits.get(editor.workspace["id"])["document"]["character_book"]["entries"][0][
                "content"
            ]
            == text
        )
        wire = json.dumps(body, ensure_ascii=False)
        assert "普通世界设定" in wire
        assert "read_versions" not in wire
        assert all(value not in wire for value in evidence["C1"].values())
    finally:
        await editor.service.close()


@pytest.mark.parametrize("api", ["anthropic", "responses"])
async def test_editor_argument_failure_guides_repair_and_survives_native_replay(tmp_path, monkeypatch, api):
    editor = Editor(tmp_path, monkeypatch, api)
    # Reproduce the double-encoded array with unescaped prose quotes. Neither
    # automatic JSON repair nor retrying the same input should write the draft.
    bad = editor.tool(
        1,
        "patch_draft",
        {
            "card_ref": "C1",
            "comment": "修改开场",
            "operations": '[{"op":"replace","path":"/first_mes","value":"他说"你好"。SECRET_SOURCE_123"}]',
        },
    )
    good = editor.tool(2, "set_opening", {"card_ref": "C1", "index": 0, "narrative": '他说："**你好**"。'})

    def results(wire):
        if api == "anthropic":
            return [
                part
                for message in wire
                for part in message.get("content", [])
                if isinstance(part, dict) and part.get("type") == "tool_result"
            ]
        return [item for item in wire if item.get("type") == "function_call_output"]

    try:
        run = await editor.run([bad, good, blocks(api, "完成")])
        requests = [json.loads(r.content) for r in editor.requests]
        failed = results(editor.wire(editor.requests[1]))[0]
        content = failed["content" if api == "anthropic" else "output"]
        error = json.loads(content)["error"]
        assert all(
            text in error for text in ("operations", "JSON 数组", "不要原样重试", "set_opening", "narrative")
        )
        assert "SECRET_SOURCE_123" not in error
        assert "input_value" not in error
        if api == "anthropic":
            assert failed["is_error"] is True
            assert "is_error" not in results(editor.wire(editor.requests[2]))[1]
        else:
            assert "is_error" not in failed
        assert "_tool_error" not in json.dumps(requests)
        card = editor.service.edits.conversation(editor.workspace["id"])["cards"][0]
        assert card["document"]["first_mes"] == '他说："**你好**"。'
        assert card["base_document"]["first_mes"] == "开场一"
        with editor.store.connection() as db:
            trace = json.loads(
                db.execute("SELECT payload FROM card_author_traces WHERE run=?", (run["id"],)).fetchone()[0]
            )
        returned = [m for m in trace if m["role"] == "tool"]
        assert returned[0]["_tool_error"] is True
        assert "_tool_error" not in returned[1]
        # Stored context must preserve the same result on a subsequent run.
        await editor.service.close()
        editor.service = CardAuthorService(Store(tmp_path))
        await editor.run([blocks(api, "后续回复")])
        assert results(editor.wire(editor.requests[-1]))[0] == failed
    finally:
        await editor.service.close()


@pytest.mark.parametrize("api", ["anthropic", "responses"])
@pytest.mark.parametrize("mode", ["runtime", "cloud"])
async def test_editor_native_prefix_identity_and_committed_replay(tmp_path, monkeypatch, api, mode):
    editor = Editor(tmp_path, monkeypatch, api, mode)
    first = editor.tool(
        1,
        "patch_draft",
        {
            "operations": [{"op": "replace", "path": "/name", "value": "更新后的角色名称"}],
            "comment": "修改名称",
        },
    )
    second = editor.tool(2, "validate_draft", {})
    final = blocks(api, "完成编辑")
    try:
        run = await editor.run([first, second, final])
        wires = [editor.wire(r) for r in editor.requests]
        for previous, current in zip(wires, wires[1:]):
            assert current[: len(previous)] == previous
        if api == "anthropic":
            assert wires[1][len(wires[0])]["content"] == first
            assert wires[2][len(wires[1])]["content"] == second
            assert all(
                json.loads(r.content)["system"] == json.loads(editor.requests[0].content)["system"]
                for r in editor.requests
            )
        else:
            assert wires[1][len(wires[0]) : len(wires[0]) + len(first)] == first
            assert wires[2][len(wires[1]) : len(wires[1]) + len(second)] == second
        # Changed overview follows the tool result; unchanged overview isn't repeated.
        assert "更新后的角色名称" in json.dumps(wires[1][-1], ensure_ascii=False)
        if api == "anthropic":
            assert "tool_result" in json.dumps(wires[1][-2])
        else:
            assert wires[1][-2]["type"] == "function_call_output"
        assert sum("当前草稿概览" in json.dumps(m, ensure_ascii=False) for m in wires[2]) == 2
        header = "x-claude-code-session-id" if api == "anthropic" else "session-id"
        sid = str(UUID(editor.workspace["id"]))
        assert all(r.headers[header] == sid for r in editor.requests)
        if api == "responses":
            assert "x-codex-turn-state" not in editor.requests[0].headers
            assert editor.requests[1].headers["x-codex-turn-state"] == "routing"
            assert json.loads(editor.requests[0].content)["prompt_cache_key"] == sid
        events = editor.service.edits.events(run["id"])
        assert len([e for e in events if e["kind"] == "provider_response"]) == 3
        assert all(
            e["payload"]["request_context"]["session_id"] == sid
            for e in events
            if e["kind"] == "provider_request"
        )
        # A new service instance resumes the committed prefix, without reviving turn routing.
        await editor.service.close()
        editor.service = CardAuthorService(Store(tmp_path))
        await editor.run([blocks(api, "第二轮完成")])
        resumed = editor.wire(editor.requests[-1])
        assert resumed[: len(wires[-1])] == wires[-1]
        if api == "anthropic":
            assert resumed[len(wires[-1])]["content"] == final
        else:
            assert resumed[len(wires[-1]) : len(wires[-1]) + len(final)] == final
        assert editor.requests[-1].headers[header] == sid
        assert "x-codex-turn-state" not in editor.requests[-1].headers
        carried = editor.service.edits.new_context(editor.workspace["id"], 1)
        editor.workspace = carried
        await editor.run([blocks(api, "新对话完成")])
        assert editor.requests[-1].headers[header] != sid
        assert "signed-opaque" not in json.dumps(editor.wire(editor.requests[-1]))
        assert "encrypted_content" not in json.dumps(editor.wire(editor.requests[-1]))
    finally:
        await editor.service.close()


@pytest.mark.parametrize(
    "change", ["model", "credential", "reasoning", "draft", "history", "handles", "call_notifications"]
)
async def test_editor_rebuilds_stale_context(tmp_path, monkeypatch, change):
    editor = Editor(tmp_path, monkeypatch, "responses")
    try:
        await editor.run([blocks("responses", "旧回复")])
        before = editor.service.edits.context(editor.workspace["id"])
        text = "继续"
        expected = "provider_or_model_changed"
        if change in {"model", "credential"}:
            settings = editor.store.settings_document()
            if change == "model":
                settings.shared.card_author.model = "new-model"
            else:
                settings.shared.providers[0].api_key = "different-editor-secret"
            editor.store.save_settings(settings)
            if change == "model":
                # Composer model selections belong to the conversation, not the global default.
                with editor.store.connection() as db:
                    db.execute(
                        "UPDATE card_author_conversations SET model_selection=? WHERE id=?",
                        (
                            json.dumps({"provider_id": "default", "model": "new-model"}),
                            editor.workspace["id"],
                        ),
                    )
        elif change == "reasoning":
            settings = editor.store.settings_document()
            settings.shared.card_author.reasoning_effort = "high"
            editor.store.save_settings(settings)
            expected = None
        elif change == "draft":
            doc = copy.deepcopy(editor.workspace["document"])
            doc["description"] = "手工改写设定"
            editor.service.edits.update(editor.workspace["id"], doc, 0)
            expected = None
        elif change == "history":
            with editor.store.connection() as db:
                for i in range(7):
                    db.execute(
                        "INSERT INTO card_edit_runs VALUES (?,?,?,'{}','error','','',?)",
                        (f"failed{i}", editor.workspace["id"], f"failed{i}", 9999999999 + i),
                    )
            expected = "context_window_changed"
        elif change == "call_notifications":
            before["version"] = 3
            before["messages"].append(
                {
                    "role": "system",
                    "message_type": "last_call_notice",
                    "content": "本轮最后一次调用：只汇报结果和未完成项。",
                }
            )
            with editor.store.connection() as db:
                db.execute(
                    "UPDATE card_edit_contexts SET payload=? WHERE workspace=?",
                    (json.dumps(before), editor.workspace["id"]),
                )
            expected = "context_version_changed"
        else:
            # A literal handle in a new user request must not be restored to an old ID.
            doc = copy.deepcopy(editor.workspace["document"])
            doc["extensions"]["opaque"] = "12345678-1234-1234-1234-123456789abc"
            editor.service.edits.update(editor.workspace["id"], doc, 0)
            await editor.run([blocks("responses", "已读取新草稿")])
            text, expected = "保留字面量 @D1", "literal_handle_collision"
        run = await editor.run([blocks("responses", "已处理")], text)
        events = editor.service.edits.events(run["id"])
        if change == "reasoning":
            assert not any(e["kind"] == "context_baseline" for e in events)
            saved = editor.service.edits.context(editor.workspace["id"])
            assert saved["epoch"] == before["epoch"]
            assert saved["messages"][: len(before["messages"])] == before["messages"]
            assert editor.wire(editor.requests[-1])[: len(editor.wire(editor.requests[0]))] == editor.wire(
                editor.requests[0]
            )
            assert "encrypted_content" in json.dumps(editor.wire(editor.requests[-1]))
            assert json.loads(editor.requests[-1].content)["reasoning"]["effort"] == "high"
            return
        if change == "draft":
            assert not any(e["kind"] == "context_baseline" for e in events)
            saved = editor.service.edits.context(editor.workspace["id"])
            assert saved["epoch"] == before["epoch"]
            assert saved["messages"][: len(before["messages"])] == before["messages"]
            assert any(
                '"/description"' in m.get("content", "") and '"changes"' in m.get("content", "")
                for m in saved["messages"][len(before["messages"]) :]
            )
            return
        if change == "history":
            # Failed attempts no longer evict complete history after seven rows.
            assert not any(e["kind"] == "context_baseline" for e in events)
            assert editor.service.edits.context(editor.workspace["id"])["epoch"] == before["epoch"]
            return
        assert (
            next(e["payload"]["rebuild_reason"] for e in events if e["kind"] == "context_baseline")
            == expected
        )
        assert editor.service.edits.context(editor.workspace["id"])["epoch"] != before["epoch"]
        assert "encrypted_content" not in json.dumps(editor.wire(editor.requests[-1]))
        if change == "call_notifications":
            assert "last_call_notice" not in json.dumps(editor.wire(editor.requests[-1]))
            assert "本轮最后一次调用" not in json.dumps(editor.wire(editor.requests[-1]), ensure_ascii=False)
            saved = editor.service.edits.context(editor.workspace["id"])
            assert saved["version"] == 6 and "last_call_notice" not in str(saved["messages"])
    finally:
        await editor.service.close()


async def test_official_editor_native_handoff_matches_forced_preview_and_excludes_web(tmp_path, monkeypatch):
    from tavern.application.api import create_app
    from tavern.core.context_usage import ContextMeter

    app = create_app(tmp_path)
    store, service = app.state.store, app.state.editor
    doc = store.settings_document()
    doc.shared.providers.append(Provider(id="official", auth_mode="openai_api_key", api_key="fixture"))
    doc.shared.openai_text_tools = True
    doc.shared.card_author.provider_id = "official"
    doc.shared.card_author.model = "gpt-6.1-sol"
    doc.shared.card_author.api_mode = "responses"
    doc.shared.card_author.api_path = "v1"
    store.save_settings(doc)
    ws = service.edits.create_conversation()
    base = "/api/card-author/conversations/" + ws["id"]
    wire = []
    note = "待办\n保留灯塔与雾。"

    async def factory(cfg, capture):
        def route(request):
            wire.append(json.loads(request.content))
            handoff = {
                "type": "custom_tool_call",
                "id": "ctc",
                "call_id": "handoff",
                "name": "new_context",
                "input": note,
            }
            return sse("responses", reply("responses", [handoff] if len(wire) == 1 else None))

        return ChatGPTProvider(
            cfg, cfg.api_key, capture, http_client=httpx.AsyncClient(transport=httpx.MockTransport(route))
        )

    monkeypatch.setattr("tavern.character.card_author.make_provider", factory)
    usage = ContextMeter.usage

    def pressure(meter, current, lane):
        observed = usage(meter, current, lane)
        if not wire:
            observed.update(tokens=doc.shared.card_author.context_tokens, pending=False, coverage="exact")
        return observed

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            catalog = (await client.get(base + "/tools")).raise_for_status().json()
            assert {d["name"] for d in catalog if d["type"] == "custom"} == {"write_handoff", "new_context"}
            stats = (await client.post(base + "/stats", json={"model": "gpt-6.3-astra"})).json()
            assert set(stats["native_text_tools"]) == {
                "set_text_field",
                "edit_document_text",
                "write_handoff",
                "new_context",
            }
            monkeypatch.setattr(ContextMeter, "usage", pressure)
            preview = (await client.post(base + "/preview", json={"text": "整理"})).json()
            assert [t["name"] for t in preview["tools"]] == ["new_context"]
            assert (await client.post(base + "/stats", json={})).json()["native_text_tools"] == [
                "new_context"
            ]
        job = service.submit(
            ws["id"], CardAuthorRequest(text="整理", expected_revision=0, operation_id="test"), legacy=False
        )
        await service.tasks[job["id"]]
        result = service.edits.run(job["id"])
        assert result["status"] == "completed", result.get("error")
        assert len(wire) == 2
        assert wire[0]["tools"] == preview["tools"]
        assert wire[0]["tool_choice"] == {
            "type": "allowed_tools",
            "mode": "required",
            "tools": [{"type": "custom", "name": "new_context"}],
        }
        assert wire[1]["tools"][-1]["type"] == "web_search"
        assert not any(i.get("type") == "custom_tool_call" for i in wire[1]["input"])
        assert any(note in i.get("content", "") for i in wire[1]["input"])
        state = service.edits.conversation(ws["id"])["state"]
        assert state["window"] == 1 and state["handoff"] == note
    finally:
        await service.close()
        await app.state.service.close()


async def test_official_editor_cache_follow_marks_committed_turns_on_wire(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch, "responses", official=True)
    edits, wid = editor.service.edits, editor.workspace["id"]

    def planned(run):
        return [
            event["payload"]["cache"].get("message_id")
            for event in edits.events(run["id"])
            if event["kind"] == "provider_request"
        ]

    async def finish(text):
        return await editor.run([blocks("responses", text)], text)

    try:
        assert edits.conversation(wid)["cache_follow"] == {
            "mode": "auto",
            "interval": 1,
            "offset": 1,
            "baseline": 0,
            "reply_ref": None,
        }
        first = await finish("第一轮")
        assert planned(first) == [None]
        assert planned(await finish("第二轮")) == ["H2"]
        ws = edits.conversation(wid)
        edits.set_cache_follow(wid, ws["revision"], "auto", 2, 1, None)
        third = await editor.run(
            [
                editor.tool(1, "read_field", {"card_ref": "C1", "path": "/description"}),
                blocks("responses", "完成"),
            ]
        )
        assert planned(third) == ["H4", "H4"]
        for request in editor.requests[-2:]:
            mark = next(
                item
                for item in editor.wire(request)
                if isinstance(item.get("content"), list)
                and any("prompt_cache_breakpoint" in block for block in item["content"])
                and item["content"][-1].get("text", "").endswith("H4")
            )
            assert mark["role"] == "developer"
            assert mark["content"][-1]["prompt_cache_breakpoint"] == {"mode": "explicit"}
        assert planned(await finish("第四轮")) == ["H4"]
        assert planned(await finish("第五轮")) == ["H8"]
        ws = edits.conversation(wid)
        with pytest.raises(ValueError, match="已完成"):
            edits.set_cache_follow(wid, ws["revision"], "manual", 2, 1, "H1")
        edits.set_cache_follow(wid, ws["revision"], "manual", 2, 1, "H2")
        assert planned(await finish("第六轮")) == ["H2"]
        rollover = await editor.run(
            [editor.tool(2, "new_context", {"content": "保持创作方向"}), blocks("responses", "换窗完成")]
        )
        assert planned(rollover) == ["H2", None]
    finally:
        await editor.service.close()


def test_editor_rollover_uses_observed_input_and_preserves_reasoning():
    cfg = Settings()
    cfg.context_tokens = 12000
    usage = {"tokens": None, "coverage": "unavailable", "pending": False, "overflow": False}
    cfg._context_meter = SimpleNamespace(usage=lambda *_: usage)
    owner = SimpleNamespace(
        cfg=cfg,
        definitions=[{"function": {"name": "new_context"}}, {"function": {"name": "read_skill"}}],
        cache_follow=DEFAULT_FOLLOW,
        edits=SimpleNamespace(messages=lambda wid: []),
        tools=SimpleNamespace(overview=lambda: {"cards": []}),
        wid="context",
        rid="run",
        working={"cards": [], "state": {}},
        current_refs=[],
        trace=[],
        pending_calls=None,
        reads={},
        request={},
    )
    context = EditorContext(None, owner)
    reasoning = '我会保留完整原文，核对工具结果。"下一步"\n' * 300
    context.messages.append({"role": "assistant", "content": "已读取", "reasoning_content": reasoning})
    messages = context.prepare()
    assert not context.must_rollover
    assert "pressure" not in context.frames
    assert messages[1]["reasoning_content"] == reasoning
    # Appending unmeasured reasoning preserves the original observation state.
    context.messages[1]["reasoning_content"] = reasoning * 5
    messages = context.prepare()
    assert not context.must_rollover
    assert messages[1]["reasoning_content"] == reasoning * 5
    usage.update(tokens=12000, coverage="exact")
    messages = context.prepare()
    assert context.must_rollover
    assert context.request_tools() == [{"function": {"name": "new_context"}}]
    assert messages[1]["reasoning_content"] == reasoning * 5


async def test_editor_context_commits_atomically_and_survives_cleanup_backup(tmp_path):
    store = Store(tmp_path / "source")
    service = CardAuthorService(store)
    ws = service.edits.create(import_fixture(store)["id"])

    async def run(provider, text):
        service.provider_factory = lambda: provider
        current = service.edits.get(ws["id"])
        result = service.submit(
            ws["id"], CardAuthorRequest(text=text, operation_id=text, expected_revision=current["revision"])
        )
        await service.tasks[result["id"]]
        return service.edits.run(result["id"])

    try:
        assert (await run(ToolLLM([]), "完成一轮"))["status"] == "completed"
        saved = service.edits.context(ws["id"])

        class Failure(ToolLLM):
            async def chat(self, messages, **kwargs):
                if self.call_count:
                    raise ValueError("故意失败")
                async for chunk in super().chat(messages, **kwargs):
                    yield chunk

        failed = await run(
            Failure(
                [
                    (
                        "patch_draft",
                        {
                            "operations": [{"op": "replace", "path": "/name", "value": "不应提交"}],
                            "comment": "测试",
                        },
                    )
                ]
            ),
            "失败一轮",
        )
        assert failed["status"] == "error"
        assert service.edits.context(ws["id"]) == saved
        assert service.edits.get(ws["id"])["document"] == ws["document"]
        with store.connection() as db:
            db.execute("UPDATE card_edit_runs SET created=0")
        cleanup(store)
        assert service.edits.context(ws["id"]) == saved
        backup(store, tmp_path / "backup.zip")
        restored = CardAuthorService(restore(tmp_path / "backup.zip", tmp_path / "restored"))
        assert restored.edits.context(ws["id"]) == saved
        restored.edits.discard(ws["id"], 0)
        restored.edits.delete(ws["id"], 1)
        assert restored.edits.context(ws["id"]) is None
        await restored.close()
    finally:
        await service.close()


async def test_editor_preserves_short_handles_and_opaque_responses_across_runs(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch, "responses")
    opaque = "12345678-1234-1234-1234-123456789abc"
    doc = copy.deepcopy(editor.workspace["document"])
    doc["extensions"]["opaque"] = opaque
    editor.service.edits.update(editor.workspace["id"], doc, 0)
    first = editor.tool(1, "read_field", {"path": "/extensions/opaque"})
    first[0]["encrypted_content"] = opaque
    try:
        await editor.run([first, blocks("responses", "已读 @D1")])
        saved = editor.service.edits.context(editor.workspace["id"])
        assert saved["view"]["reverse"]["@D1"] == opaque
        assert editor.service.edits.get(editor.workspace["id"])["runs"][-1]["response"].endswith(opaque)
        patch = editor.tool(
            2,
            "patch_draft",
            {
                "operations": [{"op": "replace", "path": "/description", "value": "引用 @D1"}],
                "comment": "引用资料",
            },
        )
        await editor.run([patch, blocks("responses", "已改")])
        assert editor.service.edits.get(editor.workspace["id"])["document"]["description"] == "引用 " + opaque
        wire = editor.wire(editor.requests[-1])
        assert any(item.get("encrypted_content") == opaque for item in wire)
        assert any(
            item.get("type") == "function_call" and item.get("arguments") == patch[1]["arguments"]
            for item in wire
        )
    finally:
        await editor.service.close()
