"""Author outlines are optional, branch-local drafts, never story facts."""

import asyncio
import copy
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from tavern.application.api import create_app
from tavern.conversation.compaction import hashes
from tavern.core.message_adapter import AdapterRule
from tavern.core.models import SessionCreate, Settings, TurnRequest
from tavern.scripting.request_context import response_origin
from tavern.storage.store import Store, dump
from tavern.storage.transfer import import_package
from tavern.story.activity import tool_item
from tavern.story.context import compile_window, load_trace
from tavern.story.state import story_state
from tavern.story.tools import tool_definitions
from tests.backend import test_story
from tests.backend.test_data_transfer import package
from tests.backend.test_story import Model, handoff, runtime, turn

story = test_story.story


def test_legacy_database_is_backed_up_before_additive_plot_migration(story):
    store, session = story
    original = copy.deepcopy(session["snapshot"])
    original["story"].pop("plot", None)
    raw = store.settings_document().model_dump()
    raw["version"] = 18
    for owner, key in (
        (raw["shared"]["advisor"], "system_prompt"),
        (raw["shared"]["card_author_config"], "system_prompt"),
    ):
        owner[key] = owner[key]["options"][0]["text"]
    raw["story"]["tools"].pop("plot_tokens")
    raw["story"]["system_prompt"] = Path("tests/fixtures/story_prompt_before_plot.txt").read_text(
        encoding="utf-8"
    )
    with store.connection() as db:
        db.execute("ALTER TABLE sessions DROP COLUMN plot_enabled")
        db.execute("UPDATE messages SET snapshot=? WHERE id=?", (dump(original), session["head"]))
        db.execute("UPDATE meta SET value=? WHERE key='settings'", (dump(raw),))
    reopened = Store(store.root)
    assert not reopened.session(session["id"])["plot_enabled"]
    assert reopened.session(session["id"])["snapshot"] == original
    assert reopened.settings_document().story.tools.plot_tokens == Settings().story_config.plot_tokens
    backups = list(store.root.glob("before-upgrade-*.sqlite3"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as db:
        assert "plot_enabled" not in {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
        assert json.loads(db.execute("SELECT value FROM meta WHERE key='settings'").fetchone()[0]) == raw
    Store(store.root)
    assert list(store.root.glob("before-upgrade-*.sqlite3")) == backups


def test_plot_activity_hides_spoilers_until_expanded():
    item = tool_item("p", 1, "write_plot", '{"content":"SPOILER_OUTLINE"}')
    assert item["summary"] == "包含未来剧情，展开查看"
    assert "SPOILER_OUTLINE" in item["details"]["arguments"]


def enable(store, session, text=""):
    snapshot = copy.deepcopy(session["snapshot"])
    story_state(snapshot)["plot"] = {"text": text, "revision": int(bool(text))}
    with store.connection() as db:
        db.execute("UPDATE sessions SET plot_enabled=1 WHERE id=?", (session["id"],))
        db.execute("UPDATE messages SET snapshot=? WHERE id=?", (dump(snapshot), session["head"]))
    return store.session(session["id"])


def outlines(messages):
    return [m["content"] for m in messages if m.get("content", "").startswith("<tavern_plot>\n")]


async def test_optional_plot_initial_gate_success_observation_and_no_per_turn_write(story):
    store, session = story
    assert session["plot_enabled"] is False
    service = runtime(store)
    try:
        disabled = Model(("write_plot", {"content": "UNAUTHORIZED_OUTLINE"}), "关闭时的正文")
        result, session = await turn(service, session, disabled)
        assert result["status"] == "committed", result["error"]
        assert not session["snapshot"]["story"]["plot"]["text"]
        assert "write_plot" not in {
            t["function"]["name"] for t in disabled.requests[0]["extra_body"]["tools"]
        }
        assert any('"PERMISSION_DENIED"' in m.get("content", "") for m in disabled.requests[-1]["messages"])

        session = enable(store, session)
        model = Model(
            "先交付正文，等待大纲完成",
            ("write_plot", {"content": "近期港口交锋；远期依选择揭露旧信。"}),
            ("read_state", {}),
            "",
        )
        result, session = await turn(service, session, model)
        assert result["status"] == "committed", result["error"]
        assert session["messages"][-1]["raw"] == "先交付正文，等待大纲完成"
        assert session["snapshot"]["story"]["plot"] == {
            "text": "近期港口交锋；远期依选择揭露旧信。",
            "revision": 1,
        }
        assert len(model.requests) == 5
        assert (
            len(outlines(model.requests[-1]["messages"])) == 1
        )  # initial empty frame; accepted tool carries the update
        assert not session["snapshot"]["story"]["notes"]
        follow = Model("接着写，无需每轮重写大纲。")
        result, current = await turn(service, session, follow)
        assert result["status"] == "committed", result["error"]
        assert current["snapshot"]["story"]["plot"] == session["snapshot"]["story"]["plot"]
    finally:
        await service.close()


async def test_failed_empty_and_oversized_plot_leave_current_draft_intact(story):
    store, session = story
    session = enable(store, session, "既有大纲")
    config = store.settings_document()
    config.story.tools.plot_tokens = 128
    store.save_settings(config)
    service = runtime(store)
    try:
        model = Model(
            ("write_plot", {"content": "   "}), ("write_plot", {"content": "长大纲" * 1000}), "正文"
        )
        result, current = await turn(service, session, model)
        assert result["status"] == "committed", result["error"]
        errors = [
            e["payload"]["result"]["error"]["code"]
            for e in store.events(result["id"])
            if e["kind"] == "story_tool" and "error" in e["payload"]["result"]
        ]
        assert errors == ["CONTENT_LIMIT", "CONTENT_LIMIT"]
        assert current["snapshot"]["story"]["plot"] == session["snapshot"]["story"]["plot"]
    finally:
        await service.close()


async def test_subscription_text_plot_survives_wrong_call_type_and_resume(tmp_path):
    from tests.backend.chatgpt_fixtures import completed, sse
    from tests.backend.test_chatgpt_integration import connected_store

    store, _, _ = connected_store(tmp_path)
    doc = store.settings_document()
    doc.story.official_model.model = "gpt-5.4"  # Text arguments, staged story delivery.
    doc.shared.openai_text_tools = True
    store.save_settings(doc)
    card = store.import_card(b'{"name":"fixture","first_mes":"Opening"}')
    session = enable(store, store.new_session(SessionCreate(card_id=card["id"])))
    service = runtime(store)
    outline = '  {"content":"这也是大纲原文"}\r\n# 锚点\n路径 C:\\port\\map 🌙\n'
    call = {
        "type": "custom_tool_call",
        "namespace": "tavern",
        "name": "write_plot",
        "id": "ctc_plot",
        "call_id": "call-0",
        "status": "completed",
        "input": outline,
    }
    key = {"output_index": 0, "item_id": call["id"]}
    # Only the parameter stream contains the full text. The terminal
    # projection must not erase it or publish it as assistant prose.
    sparse = {**call, "input": ""}
    events = [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**sparse, "status": "in_progress"},
        },
        {"type": "response.custom_tool_call_input.delta", **key, "delta": outline[:12]},
        {"type": "response.custom_tool_call_input.delta", **key, "delta": outline[12:]},
        {"type": "response.custom_tool_call_input.done", **key, "input": outline},
        {"type": "response.output_item.done", "output_index": 0, "item": sparse},
        {"type": "response.completed", "response": {**completed(""), "output": [sparse]}},
    ]
    wire = []
    responses = iter(
        [
            sse(events=events),
            sse(completed("", [("write_plot", {"content": "不允许的函数形式"})])),
            sse(completed("", [("begin_story", {})])),
            sse(completed("她进了书房。")),
            sse(completed("完成")),
        ]
    )

    def route(request):
        wire.append(json.loads(request.content))
        return next(responses)

    store.chatgpt.http_transport = httpx.MockTransport(route)
    try:
        failed, unchanged = await turn(service, session, None)
        assert failed["status"] == "error" and "invalid_tool_call" in failed["error"]
        assert unchanged["snapshot"]["story"]["plot"]["text"] == ""
        saved, current = await turn(
            service, unchanged, None, resume_turn_id=failed["id"], operation_id="resume"
        )
        assert saved["status"] == "committed", saved["error"]
        assert current["snapshot"]["story"]["plot"] == {"text": outline, "revision": 1}
        assert current["messages"][-1]["raw"] == "她进了书房。"
        declaration = next(t for t in wire[0]["tools"][0]["tools"] if t["name"] == "write_plot")
        assert declaration["type"] == "custom" and declaration["format"] == {"type": "text"}
        for request in wire[1:]:
            items = request["input"]
            assert items.count(call) == 1
            receipt = items[items.index(call) + 1]
            assert receipt["type"] == "custom_tool_call_output" and receipt["call_id"] == "call-0"
            assert "namespace" not in receipt and json.loads(receipt["output"])["data"]["saved_to_draft"]
            assert all(outline not in m.get("content", "") for m in items)
        # begin_story reused the same call ID in a later batch.
        assert wire[-2]["input"][-1]["type"] == "function_call_output"
    finally:
        await service.close()


async def test_plot_failure_reopen_resume_and_rollover(story):
    store, session = story
    session = enable(store, session)
    service = runtime(store)
    try:
        result, unchanged = await turn(
            service,
            session,
            Model(
                ("write_plot", {"content": "独立保存的未来大纲"}),
                ("new_context", {"handoff": handoff("当前在港口。"), "keep_recent": 0}),
                RuntimeError("disconnected"),
            ),
        )
        assert result["status"] == "error"
        assert unchanged["snapshot"] == session["snapshot"]
        assert store.story_progress(result["id"])["snapshot"]["story"]["plot"]["text"] == "独立保存的未来大纲"
    finally:
        await service.close()
    reopened = Store(store.root)
    service = runtime(reopened)
    try:
        model = Model("恢复后的正文")
        service.story.provider_factory = lambda: model
        resumed = service.story.submit(
            session["id"],
            TurnRequest(
                text=result["request"]["text"],
                operation_id="resume-plot",
                expected_revision=session["revision"],
                resume_turn_id=result["id"],
            ),
        )
        await service.story.tasks[resumed["id"]]
        assert reopened.turn(resumed["id"])["status"] == "committed"
        assert len(model.requests) == 3
        assert any("独立保存的未来大纲" in text for text in outlines(model.requests[0]["messages"]))
        assert not any(m.get("tool_calls") for m in model.requests[0]["messages"])
        assert reopened.session(session["id"])["snapshot"]["story"]["plot"]["revision"] == 1
    finally:
        await service.close()


async def test_cancelling_after_plot_write_does_not_commit(story):
    store, session = story
    session = enable(store, session, "已提交的大纲")
    service = runtime(store)
    waiting = asyncio.Event()

    class WaitingModel(Model):
        async def chat_complete(self, *args, **kwargs):
            if self.requests:
                waiting.set()
                await asyncio.Event().wait()
            return await super().chat_complete(*args, **kwargs)

    try:
        service.story.provider_factory = lambda: WaitingModel(("write_plot", {"content": "取消的草稿"}))
        pending = service.story.submit(
            session["id"], TurnRequest(text="继续", operation_id="cancel-plot", expected_revision=0)
        )
        await asyncio.wait_for(waiting.wait(), timeout=10)
        await service.story.cancel(pending["id"])
        assert store.turn(pending["id"])["status"] == "cancelled"
        assert store.session(session["id"])["snapshot"] == session["snapshot"]
    finally:
        await service.close()


@pytest.mark.parametrize("accept", [True, False])
async def test_plot_follows_whole_turn_review(story, accept):
    store, session = story
    session = enable(store, session, "审核前大纲")
    with store.connection() as db:
        db.execute("UPDATE sessions SET policy='review' WHERE id=?", (session["id"],))
    service = runtime(store)
    try:
        result, current = await turn(
            service,
            session,
            Model(
                ("write_plot", {"content": "待审核大纲"}),
                ("read_character", {"ref": "description"}),
                (
                    "revise_content",
                    {
                        "operations": [{"op": "set_character", "field": "description", "value": "新描述"}],
                        "comment": "调整角色",
                    },
                ),
                "待审核正文",
            ),
            allow_content_edit=True,
        )
        assert result["status"] == "awaiting_review", result["error"]
        assert current["snapshot"] == session["snapshot"]
        service.store.review_turn(result["id"], accept)
        current = store.session(session["id"])
        assert current["snapshot"]["story"]["plot"]["text"] == ("待审核大纲" if accept else "审核前大纲")
        if not accept:
            assert store.story_progress(result["id"]) is None
    finally:
        await service.close()


async def test_plot_regeneration_fork_export_and_legacy_import(story, tmp_path):
    store, session = story
    session = enable(store, session, "生成前大纲")
    service = runtime(store)
    try:
        result, first = await turn(service, session, Model(("write_plot", {"content": "候选甲"}), "正文甲"))
        assert result["status"] == "committed", result["error"]
        model = Model(("write_plot", {"content": "候选乙"}), "正文乙")
        result, second = await turn(service, first, model, mode="regenerate")
        assert result["status"] == "committed", result["error"]
        assert "生成前大纲" in str(model.requests[0]["messages"])
        assert "候选甲" not in str(model.requests[0]["messages"])
        assert second["snapshot"]["story"]["plot"]["revision"] == 2
        fork = store.fork_session(second["id"], first["head"], second["revision"])
        assert fork["plot_enabled"] and fork["snapshot"]["story"]["plot"]["text"] == "候选甲"
        with store.connection() as db:
            db.execute("UPDATE sessions SET plot_enabled=0 WHERE id=?", (fork["id"],))
        assert store.session(second["id"])["plot_enabled"]

        payload, blobs = package(store, settings=False, sessions=[second["id"]])
        target = Store(tmp_path / "imported")
        imported = import_package(target, payload, blobs)
        restored = target.session(imported["sessions"][0])
        assert restored["plot_enabled"]
        assert restored["snapshot"]["story"]["plot"] == second["snapshot"]["story"]["plot"]
        payload["sessions"][0]["session"].pop("plot_enabled")
        for message in payload["sessions"][0]["messages"]:
            message["snapshot"]["story"].pop("plot", None)
        imported = import_package(target, payload, blobs)
        legacy = target.session(imported["sessions"][0])
        assert not legacy["plot_enabled"]
        assert story_state(legacy["snapshot"])["plot"] == {"text": "", "revision": 0}
    finally:
        await service.close()


async def test_plot_api_edits_pause_clear_catalog_and_conflicts(story, monkeypatch):
    store, session = story
    app = create_app(store.root)
    path = f"/api/sessions/{session['id']}/story"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # Opening these side panels and updating an outline must not expand every frozen card.
            with monkeypatch.context() as patch:
                patch.setattr(app.state.store, "session", lambda *a, **kw: pytest.fail("loaded full history"))
                state = (await client.get(path)).json()
                assert (await client.get(path + "/tools")).is_success
                response = await client.put(
                    path + "/plot?changes_only=true",
                    json={"expected_revision": 0, "enabled": True, "content": "玩家大纲"},
                )
            assert not state["plot_enabled"] and state["plot"] == {"text": "", "revision": 0}
            assert state["plot_tokens"] == store.settings().story_config.plot_tokens
            assert response.status_code == 200, response.text
            current = response.json()
            assert current == {
                "id": session["id"],
                "revision": 1,
                "plot_enabled": True,
                "plot": {"text": "玩家大纲", "revision": 1},
            }
            catalog = (await client.get(path + "/tools")).json()["tools"]
            tool = next(t for t in catalog if t["name"] == "write_plot")
            assert tool["enabled"] and tool["available"] and tool["controlled_by"] == "plot_enabled"
            assert (
                await client.put(
                    path + "/tools",
                    json={"expected_revision": current["revision"], "disabled_tools": ["write_plot"]},
                )
            ).status_code == 400
            assert (
                await client.put(path + "/plot", json={"expected_revision": 0, "content": "覆盖竞争"})
            ).status_code == 409
            paused = await client.put(
                path + "/plot", json={"expected_revision": current["revision"], "enabled": False}
            )
            assert paused.status_code == 200, paused.text
            current = paused.json()
            assert not current["plot_enabled"] and current["snapshot"]["story"]["plot"]["text"] == "玩家大纲"
            edited = await client.put(
                path + "/plot", json={"expected_revision": current["revision"], "content": "暂停时编辑"}
            )
            assert edited.status_code == 200, edited.text
            current = edited.json()
            cleared = await client.put(
                path + "/plot",
                json={"expected_revision": current["revision"], "enabled": True, "content": "  "},
            )
            assert cleared.status_code == 200, cleared.text
            current = cleared.json()
            assert current["snapshot"]["story"]["plot"] == {"text": "", "revision": 3}
            config = store.settings_document()
            config.story.tools.plot_tokens = 128
            store.save_settings(config)
            excessive = await client.put(
                path + "/plot", json={"expected_revision": current["revision"], "content": "长大纲" * 1000}
            )
            assert excessive.status_code == 400
            assert store.session(session["id"])["revision"] == current["revision"]
            for status in ("queued", "running", "awaiting_review"):
                tid, _ = store.create_turn(
                    session["id"],
                    TurnRequest(text="继续", operation_id=status, expected_revision=current["revision"]),
                )
                store.set_turn(tid, status=status)
                denied = await client.put(
                    path + "/plot", json={"expected_revision": current["revision"], "enabled": False}
                )
                assert denied.status_code == 409
                store.set_turn(tid, status="cancelled")
            with store.connection() as db:
                db.execute(
                    "INSERT INTO context_operations(id,session,operation,kind,status,expected_revision,created) VALUES (?,?,?,?,?,?,0)",
                    ("context", session["id"], "context", "compact", "running", current["revision"]),
                )
            assert (
                await client.put(
                    path + "/plot", json={"expected_revision": current["revision"], "enabled": False}
                )
            ).status_code == 409
    finally:
        await app.state.service.close()


async def test_empty_story_can_enable_plot_but_cannot_save_text(story):
    store, session = story
    card = store.import_card(json.dumps({"name": "Blank"}).encode())
    empty = store.new_session(SessionCreate(card_id=card["id"]))
    empty = store.update_session(empty["id"], empty["revision"], head=None)
    app = create_app(store.root)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            path = f"/api/sessions/{empty['id']}/story/plot"
            assert not empty["head"]
            response = await client.put(path, json={"expected_revision": empty["revision"], "enabled": True})
            assert response.status_code == 200 and response.json()["plot_enabled"]
            assert (
                await client.put(
                    path, json={"expected_revision": response.json()["revision"], "content": "尚无节点"}
                )
            ).status_code == 400
    finally:
        await app.state.service.close()


def context_fixture(*, compact=False):
    settings = Settings(
        model="fixture", api_mode="responses", context_strategy="openai_compact" if compact else "new_context"
    )
    session = {"id": "test-plot", "revision": 0, "persona": "玩家", "messages": [], "plot_enabled": True}
    snapshot = {"state": {}, "scopes": {}}
    story_state(snapshot)["plot"] = {"text": "完整大纲的尾部_MARKER", "revision": 42}
    records = []

    def compile_current(*, writing=False):
        tools = tool_definitions(session, settings.story_config)
        return compile_window(
            {},
            session,
            [],
            snapshot,
            "继续",
            settings,
            tools,
            input_id="input",
            continuation=records,
            write_ending=writing,
        )

    return SimpleNamespace(
        settings=settings, session=session, snapshot=snapshot, records=records, compile=compile_current
    )


def test_plot_frames_follow_edits_disable_clear_and_do_not_expose_metadata():
    ctx = context_fixture()
    first = ctx.compile()
    grades = ("重大损失", "一般损失", "中性", "一般收益", "重大收益")
    protocol = next(m["content"] for m in first["trace"] if m.get("source") == "tool_protocol")
    assert all(grade in protocol for grade in grades)
    ctx.records.extend(first["context_additions"])
    assert ctx.compile()["messages"] == first["messages"]
    for text in ("新大纲", "完整大纲的尾部_MARKER", ""):
        ctx.snapshot["story"]["plot"]["text"] = text
        current = ctx.compile()
        additions = [m for m in current["context_additions"] if m.get("source") == "plot"]
        assert len(additions) == 1
        assert text in additions[0]["content"]
        ctx.records.extend(current["context_additions"])
    assert "本轮结束前成功调用 write_plot" in outlines(current["messages"])[-1]
    outline = "【一般收益】退潮时可步行登岛，省下包船费。"
    ctx.snapshot["story"]["plot"]["text"] = outline
    ctx.session["plot_enabled"] = False
    paused = ctx.compile()
    assert "此前大纲已失效" in outlines(paused["messages"])[-1]
    assert outline not in str(paused["messages"])
    paused_protocol = next(m["content"] for m in paused["trace"] if m.get("source") == "tool_protocol")
    assert "已关闭" not in paused_protocol and not any(grade in paused_protocol for grade in grades)
    ctx.records.extend(paused["context_additions"])
    ctx.session["plot_enabled"] = True
    opened = ctx.compile()
    assert outline in outlines(opened["messages"])[-1]
    for forbidden in ('"revision"', '"checkpoint"', ctx.snapshot["story"]["window"]["id"]):
        assert forbidden not in json.dumps(opened["messages"])


def test_cloud_checkpoint_restores_complete_current_plot_once_per_checkpoint():
    ctx = context_fixture(compact=True)
    first = ctx.compile()
    ctx.records.extend(first["context_additions"])
    checkpoint = {
        "version": 1,
        "origin": response_origin(ctx.settings),
        "signature": first["_compact_signature"],
        "covered": hashes(first["_compact_body"]),
        "items": [{"type": "compaction", "encrypted_content": "opaque-old-outline"}],
    }
    ctx.snapshot["story"]["compaction"] = checkpoint
    after = ctx.compile()
    assert after["compaction_opaque"]
    assert len(outlines(after["messages"])) == 1
    assert "完整大纲的尾部_MARKER" in outlines(after["messages"])[0]
    assert any(m.get("source") == "plot" for m in after["context_additions"])
    ctx.records.extend(after["context_additions"])
    repeated = ctx.compile()
    assert repeated["messages"] == after["messages"]
    assert not any(m.get("source") == "plot" for m in repeated["context_additions"])
    ctx.snapshot["story"]["plot"]["text"] = "压缩后玩家新大纲_MARKER"
    edited = ctx.compile()
    assert edited["compaction_opaque"]
    assert "压缩后玩家新大纲_MARKER" in outlines(edited["messages"])[-1]
    ctx.records.extend(edited["context_additions"])
    ctx.settings.model = "different-model"
    switched = ctx.compile()
    assert not switched["compaction_opaque"]
    assert "压缩后玩家新大纲_MARKER" in outlines(switched["messages"])[-1]


@pytest.mark.parametrize("api", ["chat_completions", "responses", "anthropic", "gemini"])
def test_long_plot_remains_complete_and_supports_message_adaptation(api):
    ctx = context_fixture()
    ctx.settings.api_mode = api
    text = "长阶段构思，包含人物动机和条件。" * 3000 + "FULL_TAIL"
    ctx.snapshot["story"]["plot"]["text"] = text
    ctx.settings.story_config.plot_tokens = 128  # lowering write limits cannot truncate stored text
    ctx.settings.message_adapter.mappings[api] = {"plot": AdapterRule(role="user", wrap=False)}
    ctx.settings._adapter_lane = "story"
    result = ctx.compile()
    plot = next(m for m in result["trace"] if m["source"] == "plot")
    assert plot["role"] == "user" and plot["content"].endswith(text)
    assert "<tavern_plot>" not in plot["content"]
    assert plot["content"] in [m["content"] for m in result["messages"]]


async def test_player_changes_replace_old_effective_plot_after_real_trace_replay(story):
    store, session = story
    session = enable(store, session, "原大纲")
    service = runtime(store)
    try:
        result, current = await turn(
            service, session, Model(("write_plot", {"content": "模型旧大纲"}), "正文")
        )
        assert result["status"] == "committed"
        current = enable(store, current, "玩家新大纲")
        compiled = compile_window(
            store.session_card(current["id"])["document"],
            current,
            current["messages"],
            current["snapshot"],
            "继续",
            store.settings().for_role("story"),
            tool_definitions(current),
            trace=load_trace(store, current["id"], current["messages"]),
        )
        assert "玩家新大纲" in outlines(compiled["messages"])[-1]
        assert compiled["messages"][-1]["role"] == "system"
        assert "模型旧大纲" in str(
            compiled["messages"]
        )  # historical tool arguments are retained, not retroactively changed
    finally:
        await service.close()


async def test_context_mode_conversion_preserves_plot_without_writing_or_replanning(tmp_path):
    from tests.backend.test_channels_compaction import operate
    from tests.backend.test_chatgpt_integration import connected_store
    from tests.backend.test_chatgpt_integration import story as official_story

    store, _, _ = connected_store(tmp_path)
    _, session = official_story(store)
    session = enable(store, session, "当前阶段大纲；尚未发生的伏笔。")
    original = copy.deepcopy(session["snapshot"]["story"]["plot"])
    service = runtime(store)

    def unexpected_provider(_):
        raise AssertionError("Short mode conversion must not request a model or replan")

    service.context_operations.provider_factory = unexpected_provider
    try:
        for operation in ("enable_compact", "enable_local"):
            result, session = await operate(service, session, operation)
            assert not result["usage"]
            assert session["plot_enabled"] and session["snapshot"]["story"]["plot"] == original
            settings = store.session_settings(session).for_role("story")
            tools = tool_definitions(session)
            compiled = compile_window(
                store.session_card(session["id"])["document"],
                session,
                session["messages"],
                session["snapshot"],
                "继续",
                settings,
                tools,
                trace=load_trace(store, session["id"], session["messages"]),
            )
            assert original["text"] in outlines(compiled["messages"])[-1]
    finally:
        await service.close()


async def test_epilogue_discussion_draft_recovery_and_branch_seal(story):
    from tavern.storage.endings import change
    from tavern.storage.store import Conflict
    from tavern.story.ending import EndingEdit

    store, session = story
    service = runtime(store)
    sid = session["id"]

    def edit(action, **options):
        change(store, sid, EndingEdit(expected_revision=session["revision"], action=action, **options))
        return store.session(sid)

    try:
        with pytest.raises(ValueError, match="10 轮"):
            edit("enter")
        for _ in range(10):
            ordinary = Model("海边见。")
            result, session = await turn(service, session, ordinary)
            assert result["status"] == "committed", result["error"]
        head = session["head"]
        assert "尾声专用" not in str(ordinary.requests)
        session = edit("enter", wishes="留白")
        chat = Model({"content": "<场外>好，留下一封信。</场外><约定>来信</约定><筹备>记得钟楼</筹备>"})
        result, session = await turn(service, session, chat, text="", ooc="想看一封信", update_variables=True)
        assert result["status"] == "committed", result["error"]
        assert head == session["head"] and len(session["messages"]) == 21
        assert chat.requests[0]["extra_body"]["tools"] == ordinary.requests[0]["extra_body"]["tools"]
        assert "尾声专用" in str(chat.requests[0]["messages"])
        assert session["snapshot"]["story"]["ending"]["wishes"] == "来信"
        play = Model("明天见。", {"content": "<场外>还有心愿吗？</场外><邀请落幕/>"})
        result, session = await turn(service, session, play)
        assert result["status"] == "committed", result["error"]
        assert "记得钟楼" in str(play.requests[0]["messages"])
        assert session["snapshot"]["story"]["ending"]["invitation"] == "shown"
        head = session["head"]
        writing = dict(text="", write_ending=True)
        unsolicited = Model({"content": "<约定>改成自传</约定><场外>换个写法。</场外>"})
        result, session = await turn(service, session, unsolicited, operation_id="unsolicited", **writing)
        assert "请按最新约定撰写结局。" in str(unsolicited.requests[0]["messages"])
        assert result["status"] == "error" and "玩家的场外发言" in result["error"]
        assert session["snapshot"]["story"]["ending"]["wishes"] == "来信"

        # Both required sections exist, but the model has not handed in the work.
        result, session = await turn(
            service,
            session,
            Model(
                {"content": "<历程>在钟楼相约。</历程><篇章1>一封信</篇章1><继续撰写/>"},
                {"content": "<场外>要后记吗？</场外>"},
            ),
            **writing,
        )
        assert result["status"] == "committed", result["error"]
        paused = session["snapshot"]["story"]["ending"]
        assert paused["question"] and paused["exchanges"][-1] == {"player": "", "reply": "要后记吗？"}
        with pytest.raises(Conflict, match="完成并审阅"):
            edit("seal")
        result, session = await turn(
            service, session, Model({"content": "<后记>再见。</后记><交稿/>"}), ooc="要", **writing
        )
        assert result["status"] == "committed", result["error"]

        # A revision starts in review. A resumed, unfinished replacement must not
        # inherit the previous manuscript's eligibility to seal.
        result, session = await turn(
            service,
            session,
            Model({"content": "<篇章1>家书</篇章1><继续撰写/>"}, RuntimeError("离线")),
            ooc="改为家书",
            **writing,
        )
        assert result["status"] == "error" and result["resumable"], result
        assert session["snapshot"]["story"]["ending"]["draft"]["chapters"] == ["一封信"]
        resume = Model({"content": "<场外>还保留后记吗？</场外>"})
        result, session = await turn(
            service,
            session,
            resume,
            resume_turn_id=result["id"],
            operation_id="resume",
            ooc="改为家书",
            **writing,
        )
        assert result["status"] == "committed", result["error"]
        with pytest.raises(Conflict, match="完成并审阅"):
            edit("seal")
        result, session = await turn(
            service, session, Model({"content": "<后记>再见。</后记><交稿/>"}), ooc="保留后记", **writing
        )
        assert result["status"] == "committed", result["error"]
        assert session["head"] == head
        assert session["snapshot"]["story"]["ending"]["draft"] == {
            "history": "在钟楼相约。",
            "chapters": ["家书"],
            "farewell": "再见。",
        }
        session = edit("seal")
        assert session["sealed_at"]
        with pytest.raises(Conflict, match="已完结"):
            edit("leave")
        with pytest.raises(Conflict, match="已完结"):
            await turn(service, session, Model("不能续写"))
        fork = store.fork_session(sid, head, session["revision"])
        assert not fork["sealed_at"] and fork["snapshot"]["story"]["ending"]["draft"] is None
        assert fork["snapshot"]["story"]["ending"]["notes"] == "记得钟楼"
        change(store, fork["id"], EndingEdit(expected_revision=0, action="leave"))
        fork = store.session(fork["id"])
        normal = Model("普通续写")
        result, fork = await turn(service, fork, normal, text="", ooc="继续")
        assert result["status"] == "committed" and fork["messages"][-1]["raw"] == "普通续写"
        assert "尾声已撤销" in str(normal.requests)
        payload, blobs = package(store, sessions=[sid])
        imported = import_package(store, payload, blobs)["sessions"][0]
        restored = store.session(imported)
        assert restored["sealed_at"] == session["sealed_at"]
        assert restored["snapshot"]["story"]["ending"] == session["snapshot"]["story"]["ending"]
    finally:
        await service.close()


def test_epilogue_checkpoint_restores_paused_manuscript_without_changing_protocol():
    from tavern.story.ending import Ending, receive

    ctx = context_fixture(compact=True)
    ctx.snapshot["story"]["version"] = 4
    ordinary = ctx.compile()
    state = ctx.snapshot["story"]
    assert "尾声专用工具协议补丁" not in str(ordinary["messages"])
    args = dict(writing=True, story=False, player="最后一封信", discussion=True)
    partial, more = receive(Ending(active=True).model_dump(), "<历程>回顾尾标</历程><继续撰写/>", **args)
    assert more and not partial["exchanges"]
    paused, more = receive(partial, "<场外>是否留白？</场外>", **args)
    assert paused["question"] and not more
    with pytest.raises(ValueError, match="至少一篇"):
        receive(paused, "<后记>再见</后记><交稿/>", **args)
    state["ending"] = paused
    first = ctx.compile(writing=True)
    assert first["_compact_signature"] == ordinary["_compact_signature"]
    assert first["tools"] == ordinary["tools"]
    assert "是否留白" in str(first["messages"])
    ctx.records.extend(first["context_additions"])
    state["compaction"] = {
        "version": 1,
        "origin": response_origin(ctx.settings),
        "signature": first["_compact_signature"],
        "covered": hashes(first["_compact_body"]),
        "items": [{"type": "compaction", "encrypted_content": "opaque-manuscript"}],
    }
    after = ctx.compile(writing=True)
    assert after["compaction_opaque"]
    frames = [m["content"] for m in after["context_additions"] if m.get("source") == "ending"]
    assert len(frames) == 1 and "回顾尾标" in frames[0] and "是否留白" in frames[0]
    ctx.records.extend(after["context_additions"])
    assert not ctx.compile(writing=True)["context_additions"]
    args["player"] = "留白"
    draft, more = receive(paused, "<篇章1>来信</篇章1><后记>保重</后记><交稿/>", **args)
    assert not draft["question"] and not more
    assert draft["draft"]["history"] == "回顾尾标" and paused["draft"]["chapters"] == []
    state["ending"] = Ending().model_dump()
    assert "尾声已撤销" in str(ctx.compile()["messages"])


def test_legacy_ending_checkpoint_cannot_authorize_wishes_or_seal_a_question():
    from tavern.story.ending import Ending, prepare_writing

    original = Ending(active=True, wishes="留白").model_dump()
    instruction = "请按最新约定撰写结局。"
    # The old worker stopped after saving the final reply, before local commit.
    # It treated the default instruction as speech and both sections as delivery.
    working = {
        **original,
        "wishes": "写明结局",
        "source": "discussion",
        "draft": {"history": "历程", "chapters": ["上篇"], "farewell": ""},
        "exchanges": [{"player": instruction, "reply": "下篇写谁？"}],
    }
    progress = {
        "user": {"ooc": instruction},
        "ending_only": True,
        "new_trace": [
            {
                "message": {
                    "_ending": True,
                    "content": "<约定>写明结局</约定><历程>历程</历程><篇章1>上篇</篇章1><继续撰写/>",
                }
            },
            {"message": {"_ending": True, "content": "<场外>下篇写谁？</场外>"}},
        ],
    }
    assert not prepare_writing(original, working, progress, player="")
    assert working["question"] and working["draft"]["chapters"] == ["上篇"]
    assert working["wishes"] == "留白" and working["source"] == "player"
    assert working["exchanges"] == [{"player": "", "reply": "下篇写谁？"}]
