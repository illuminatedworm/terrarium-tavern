"""Cross-channel isolation, snapshot conflicts, compaction and portable storage."""

import asyncio
import copy
import json
import time
from pathlib import Path

import pytest

from tavern.advisor.config import SYSTEM
from tavern.advisor.context import runtime_config
from tavern.advisor.runtime import AdvisorService, ConsultationRequest, OptionsRequest
from tavern.core.model_selection import ModelSelection
from tavern.search.retrieval_config import ModelConnection, ModelProfile, Provider
from tavern.storage.backup import backup, restore
from tavern.storage.maintenance import cleanup
from tavern.storage.store import Conflict, Store, dump, uid
from tavern.storage.transfer import ExportSelection, export_package, import_package, read_package
from tests.backend.test_advisor import Failure, ask, setup
from tests.backend.test_card_author import ToolLLM
from tests.support.model_transport import ScriptedLLM


def test_independent_models_but_immutable_channel(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    settings = store.settings_document()
    settings.shared.providers += [
        Provider(id="independent", name="独立供应商"),
        Provider(id="official", name="官方", auth_mode="chatgpt_subscription"),
    ]
    settings.shared.advisor.model_sources.standard = "independent"
    settings.shared.advisor.model = ModelProfile(provider_id="independent", model="different-model")
    settings.shared.advisor.model.api_mode = "gemini"
    settings.shared.advisor.model.api_path = "proxy/v1beta"
    settings.shared.advisor.model.provider_connections["default"] = ModelConnection(
        api_mode="responses", api_path="other/v2", model="other-model"
    )
    settings.shared.advisor.official_model = ModelProfile(provider_id="official", model="official-model")
    store.save_settings(settings)
    cfg, _ = runtime_config(store, session, {})
    assert cfg.model == "different-model"
    with pytest.raises(ValueError, match="渠道"):
        advisor.options(
            session["id"],
            OptionsRequest(
                expected_revision=0,
                model_selection=ModelSelection(provider_id="official", model="official-model"),
            ),
        )
    with pytest.raises(ValueError, match="官方"):
        advisor.options(session["id"], OptionsRequest(expected_revision=0, context_strategy="openai_compact"))
    selected = advisor.options(
        session["id"],
        OptionsRequest(
            expected_revision=0, model_selection=ModelSelection(provider_id="default", model="my-model")
        ),
    )
    assert selected["effective"]["model_selection"]["provider_models"] == {"independent": "different-model"}
    cfg, _ = runtime_config(store, session, selected["options"])
    assert (cfg.model, cfg.api_mode, cfg.api_path) == ("my-model", "responses", "other/v2")
    selected = advisor.options(
        session["id"],
        OptionsRequest(
            expected_revision=1,
            model_selection=ModelSelection(provider_id="independent", model="different-model"),
        ),
    )
    assert selected["effective"]["model_selection"]["provider_models"] == {"default": "my-model"}
    cfg, _ = runtime_config(store, session, selected["options"])
    assert (cfg.model, cfg.api_mode, cfg.api_path) == ("different-model", "gemini", "proxy/v1beta")


async def test_frozen_native_story_catalog_does_not_grant_writes_or_block_advisor_resume(tmp_path):
    import httpx

    from tavern.chatgpt.provider import ChatGPTProvider
    from tavern.core.models import SessionCreate
    from tests.backend.chatgpt_fixtures import completed, sse

    _, store, original, advisor = setup(tmp_path)
    doc = store.settings_document()
    doc.shared.providers.append(Provider(id="official", auth_mode="openai_api_key", api_key="fixture"))
    doc.story.official_model = ModelProfile(
        provider_id="official", model="gpt-5.4", api_mode="responses", api_path="v1"
    )
    doc.shared.openai_text_tools = True
    store.save_settings(doc)
    session = store.new_session(SessionCreate(card_id=original["card"], channel_origin="chatgpt"))
    sid = session["id"]
    with store.connection() as db:
        db.execute("UPDATE sessions SET plot_enabled=1 WHERE id=?", (sid,))
    wire = []

    def route(request):
        wire.append(json.loads(request.content))
        if len(wire) == 1:
            # GPT-5.4 can echo an added function's own name as its namespace.
            reply = completed("", [("read_story_context", {"field": "plot"})])
            reply["output"][0]["namespace"] = "read_story_context"
            return sse(reply)
        if len(wire) == 2:
            attempt = {
                "type": "custom_tool_call",
                "id": "ctc",
                "call_id": "test",
                "name": "write_plot",
                "input": "参谋不得写入剧情大纲",
            }
            return sse({**completed(""), "output": [attempt]})
        return sse(completed("咨询完成"))

    def provider():
        cfg, _ = runtime_config(store, store.session(sid), {})
        return ChatGPTProvider(
            cfg, cfg.api_key, http_client=httpx.AsyncClient(transport=httpx.MockTransport(route))
        )

    failed = await ask(advisor, sid, provider())
    assert failed["resumable"] and "invalid_tool_call" in failed["error"]
    assert any(t["type"] == "custom" and t["name"] == "write_plot" for t in wire[0]["tools"])
    added = next(t for t in wire[0]["input"] if t.get("type") == "additional_tools")
    assert "read_story_context" in {t["name"] for t in added["tools"]}
    assert len(wire) == 2
    call = next(t for t in wire[1]["input"] if t.get("name") == "read_story_context")
    assert call["namespace"] == call["name"]
    receipt = next(t for t in wire[1]["input"] if t.get("type") == "function_call_output")
    assert receipt["call_id"] == call["call_id"] and "error" not in json.loads(receipt["output"])
    doc.shared.openai_text_tools = False
    store.save_settings(doc)
    resumed = await ask(advisor, sid, provider(), "", failed["id"])
    assert resumed["status"] == "completed", resumed["error"]
    assert not any(t["type"] == "custom" or t.get("name") == "write_plot" for t in wire[-1]["tools"])
    assert not any(t.get("type") == "additional_tools" or t.get("namespace") for t in wire[-1]["input"])
    assert sum(t.get("type") == "function_call_output" for t in wire[-1]["input"]) == 1
    assert store.session(sid)["snapshot"] == session["snapshot"]


async def test_native_format_upgrade_keeps_consultation_and_cache_bound_to_original_recipient(tmp_path):
    from tavern.core.cache_policy import fingerprint
    from tavern.core.models import SessionCreate
    from tavern.scripting.request_context import connection_origin
    from tavern.storage.story_cache import story_cache_window

    _, store, original, advisor = setup(tmp_path)
    doc = store.settings_document()
    doc.shared.providers.append(Provider(id="official", auth_mode="openai_api_key", api_key="fixture"))
    doc.story.official_model = ModelProfile(
        provider_id="official", model="gpt-6.3-astra", api_mode="responses", api_path="v1"
    )
    doc.shared.openai_text_tools = True
    store.save_settings(doc)
    session = store.new_session(SessionCreate(card_id=original["card"], channel_origin="chatgpt"))
    sid, snapshot = session["id"], session["snapshot"]
    cfg, config = runtime_config(store, session, {})
    stopped = await ask(advisor, sid, Failure([("read_story_context", {"field": "plot"})]))
    assert stopped["resumable"]
    story = store.session_settings(sid)
    window = story_cache_window(snapshot, story.context_strategy)
    usage = {"prompt_tokens": 100, "cached_tokens": 75}
    store.story_cache.begin(sid, "first", story, snapshot)
    # Early native-tool builds included the wire format in both durable hashes.
    origin = {**connection_origin(cfg), "tool_format": "flat-text-v2"}
    old = fingerprint(
        [
            2,
            origin,
            config.system_prompt,
            config.context_strategy,
            cfg.context_tokens,
            cfg.message_adapter.model_dump(),
        ]
    )
    with store.connection() as db:
        store.story_cache.record(db, sid, "first", window, usage)
        store.story_cache.finish(db, sid, "first", "committed")
        db.execute(
            "UPDATE story_cache_stats SET payload=json_set(payload,'$.origin',?) WHERE session=?",
            (fingerprint(origin), sid),
        )
        db.execute(
            "UPDATE advisor_runs SET progress=json_set(progress,'$.identity',?) WHERE id=?",
            (old, stopped["id"]),
        )

    doc.shared.openai_text_tools = False
    store.save_settings(doc)
    current = store.session_settings(sid)
    assert store.story_cache.read(sid, current, snapshot)[0] == usage
    store.story_cache.begin(sid, "next", current, snapshot)
    assert store.story_cache.read(sid, current, snapshot)[0] == usage
    with store.connection() as db:
        store.story_cache.finish(db, sid, "next", "cancelled")

    doc.shared.providers[-1].api_key = "another-recipient"
    store.save_settings(doc)
    assert store.story_cache.read(sid, store.session_settings(sid), snapshot)[0] is None
    with pytest.raises(Conflict, match="配置已改变"):
        await ask(advisor, sid, ToolLLM([]), "", stopped["id"])
    doc.shared.providers[-1].api_key = "fixture"
    store.save_settings(doc)
    resumed = await ask(advisor, sid, ToolLLM([]), "", stopped["id"])
    assert resumed["status"] == "completed", resumed["error"]
    assert not any(e["kind"] == "tool_started" for e in advisor.data.events(resumed["id"]))


class ConcurrentEdit(ToolLLM):
    def __init__(self, store, sid):
        super().__init__(
            [("update_turn_preference", {"action": "replace", "content": "模型提案", "request_ref": "Q1"})]
        )
        self.store, self.sid = store, sid

    async def chat(self, messages, **kwargs):
        if self.call_count:
            current = self.store.session(self.sid)
            self.store.update_session(self.sid, current["revision"], turn_preference="用户最新手动修改")
        async for chunk in super().chat(messages, **kwargs):
            yield chunk


async def test_concurrent_manual_edit_cannot_be_overwritten_at_commit(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    result = await ask(advisor, session["id"], ConcurrentEdit(store, session["id"]), "替换偏好")
    assert result["status"] == "error"
    assert store.session(session["id"])["turn_preference"] == "用户最新手动修改"
    assert not advisor.data.get(session["id"])["exchanges"]
    with pytest.raises(Conflict, match="故事已改变"):
        await ask(advisor, session["id"], ToolLLM([]), "", result["id"])


async def test_cancel_before_start_and_reopen_preserves_progress(tmp_path, monkeypatch):
    import threading

    _, store, session, advisor = setup(tmp_path)
    sid = session["id"]
    # A bundled prompt upgrade on reopen must not strand a stopped consultation.
    settings = store.settings_document()
    old = (Path(__file__).parents[1] / "fixtures" / "advisor_prompt_before_gui.txt").read_text("utf-8")
    settings.shared.advisor.system_prompt.options[0].text = old
    store.save_settings(settings)
    with store.connection() as db:
        db.execute(
            "UPDATE sessions SET model_selection=? WHERE id=?",
            (dump({"provider_id": "default", "model": "original"}), sid),
        )
    advisor.provider_factory = lambda: ToolLLM([])
    request = ConsultationRequest(text="讨论", expected_revision=0, operation_id=uid())
    run = advisor.submit(session["id"], request)
    assert advisor.submit(session["id"], request)["id"] == run["id"]
    # The host stops producers directly before draining their SSE observers.
    task = advisor.tasks[run["id"]]
    loop, thread, stopping = asyncio.get_running_loop(), threading.get_ident(), asyncio.Event()
    fail = advisor.fail

    def stopped(*args):
        assert threading.get_ident() != thread
        loop.call_soon_threadsafe(stopping.set)
        fail(*args)

    monkeypatch.setattr(advisor, "fail", stopped)
    with store.connection() as writer:
        writer.execute("BEGIN IMMEDIATE")
        task.cancel()
        await asyncio.wait_for(stopping.wait(), 1)
        assert not task.done()
    await asyncio.gather(task, return_exceptions=True)
    assert [event["kind"] for event in advisor.data.events(run["id"])] == ["cancelled"]
    assert advisor.data.run(run["id"])["resumable"]
    # The bundled slot still upgrades while the user has another prompt selected.
    settings.shared.advisor.system_prompt.options[1].text = "自定义咨询规则"
    settings.shared.advisor.system_prompt.active = 2
    store.save_settings(settings)
    with store.connection() as db:
        db.execute("UPDATE meta SET value='43' WHERE key='schema_version'")
    reopened = Store(tmp_path)
    reopened.recover()
    advisor = AdvisorService(reopened, None)
    with reopened.connection() as db:
        # Readers through schema 43 assume every saved offer is a string.
        assert int(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]) > 43
        db.execute(
            "UPDATE sessions SET model_selection=? WHERE id=?",
            (dump({"provider_id": "default", "model": "next"}), sid),
        )
    state = advisor.public(sid, reader=True)
    assert state["effective"]["model_selection"]["model"] == "next"
    recipient = state["run"]["request"]["recipient"]
    assert recipient["model"] == "original" and recipient["provider_id"] == "default"
    settings = reopened.settings_document()
    assert settings.shared.advisor.system_prompt.current == "自定义咨询规则"
    with pytest.raises(Conflict, match="参谋 agent 配置已改变"):
        await ask(advisor, sid, ToolLLM([]), "", run["id"])
    settings.shared.advisor.system_prompt.active = 1
    reopened.save_settings(settings)
    provider = ToolLLM([])
    resumed = await ask(advisor, sid, provider, "", run["id"])
    assert resumed["status"] == "completed" and resumed["request"]["recipient"] == recipient
    assert any(SYSTEM in message["content"] for message in provider.call_log[0])


async def test_upgrade_preserves_pending_preference_identity_and_literal_handles(tmp_path):
    from tavern.character.cards import card_view
    from tavern.core.cache_policy import fingerprint
    from tavern.scripting.request_context import response_origin

    _, store, session, old = setup(tmp_path)
    sid, story_value, requested = session["id"], uid(), uid()
    settings = store.settings_document()
    settings.shared.advisor.model_sources.standard = "independent"
    settings.shared.advisor.model = ModelProfile(provider_id="default", model="original")
    settings.shared.advisor.system_prompt.options[0].text = "原咨询规则"
    store.save_settings(settings)
    cfg, config = runtime_config(store, session, {})
    raw = settings.model_dump()
    raw["version"] = 27
    profile = raw["shared"]["advisor"]
    profile.pop("model_sources")
    profile["recent_exchanges"] = 6
    adapter = profile["model"]["message_adapter"]
    adapter["mappings"]["chat_completions"] = {"advisor_story": {"role": "user", "wrap": True}}
    identity = fingerprint(
        [1, response_origin(cfg), config.system_prompt, config.context_strategy, cfg.context_tokens, adapter]
    )
    pending = {
        "role": "assistant",
        "content": "已记录",
        "tool_calls": [
            {
                "id": "pending-call",
                "type": "function",
                "function": {
                    "name": "update_turn_preference",
                    "arguments": dump({"action": "replace", "content": "@D1", "request_ref": "Q1"}),
                },
            },
            {
                "id": "read-old-slot",
                "type": "function",
                "function": {"name": "read_lore_entry", "arguments": dump({"ref": "L2"})},
            },
        ],
    }
    with store.connection() as db:
        snapshot = session["snapshot"]
        snapshot["state"]["example"] = story_value
        db.execute("UPDATE messages SET snapshot=? WHERE id=?", (dump(snapshot), session["head"]))
        story = old.data.frozen_story(db, sid)
        entries = card_view(story["document"])["character_book"]["entries"]
        entries.insert(0, entries.pop(1))  # The old L2 followed an MVU-only slot.
        for key in (
            "media_config",
            "model_selection",
            "kemini",
            "unicode_story",
            "disabled_tools",
            "cache_breakpoint_auto",
            "cache_breakpoint_message",
            "cache_breakpoint_follow",
        ):
            del story[key]
        progress = {
            "story": story,
            "identity": identity,
            "view": [requested],
            "reserved": [],
            "pending": pending,
            "trace": [pending],
            "preference": None,
            "context": {},
            "model_completed": False,
        }
        db.execute("UPDATE meta SET value=? WHERE key='settings'", (dump(raw),))
        db.execute("UPDATE meta SET value='40' WHERE key='schema_version'")
        db.execute(
            "INSERT INTO advisor_conversations(session,options) VALUES (?,?)",
            (sid, dump({"recent_exchanges": 0})),
        )
        db.execute(
            "INSERT INTO advisor_runs(id,session,operation,request,status,created,progress) VALUES ('old',?,'first',?,'cancelled',1,?)",
            (sid, dump({"text": "请把偏好改为 " + requested}), dump(progress)),
        )

    migrated = Store(tmp_path)
    advisor = AdvisorService(migrated, None)
    resumed = ToolLLM([])
    result = await ask(advisor, sid, resumed, text="", resume="old")
    assert result["status"] == "completed", result
    assert "开场一" not in dump(resumed.call_log)
    assert json.loads(resumed.call_log[0][-1]["content"])["content"] == "普通世界设定"
    assert migrated.session(sid)["turn_preference"] == requested
    trace = advisor.public(sid)["exchanges"][0]["trace"]
    assert json.loads(trace[0]["tool_calls"][0]["function"]["arguments"])["content"] == requested
    provider = ToolLLM(
        [("update_turn_preference", {"action": "replace", "content": "@D1", "request_ref": "Q1"})]
    )
    result = await ask(advisor, sid, provider, "将偏好原样设置为 @D1")
    assert result["status"] == "completed" and migrated.session(sid)["turn_preference"] == "@D1"
    assert "开场一" in dump(provider.call_log[0])


async def test_local_compaction_keeps_recent_originals_and_story_intact(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    settings = store.settings_document()
    settings.shared.advisor.keep_recent = 1
    store.save_settings(settings)
    for index in range(3):
        result = await ask(advisor, session["id"], ToolLLM([]), f"问题{index}")
        assert result["status"] == "completed"
    before = copy.deepcopy(store.session(session["id"]))
    model = ScriptedLLM(["咨询摘要：问题0、问题1讨论了不同可能，尚未发生。"])
    advisor.provider_factory = lambda: model
    run = advisor.submit(
        session["id"], ConsultationRequest(expected_revision=3, operation_id=uid(), compact=True)
    )
    await advisor.tasks[run["id"]]
    assert advisor.data.run(run["id"])["status"] == "completed", advisor.data.run(run["id"])
    state = advisor.data.get(session["id"])
    assert "咨询摘要" in state["context"]["summary"]
    assert len(state["exchanges"]) == 3
    preview = advisor.preview(session["id"])
    assert preview["context_valid"]
    assert "问题2" in dump(preview["messages"])
    assert before["snapshot"] == store.session(session["id"])["snapshot"]
    assert all(
        any(text in dump(model.call_log) for text in (e["user_text"],)) for e in state["exchanges"][:2]
    )
    with store.connection() as db:
        db.execute(
            "UPDATE messages SET model='改写后的开场',raw='改写后的开场' WHERE id=?", (session["head"],)
        )
    preview = advisor.preview(session["id"])
    assert not preview["context_valid"] and not preview["summary"]
    assert "问题0" in dump(preview["messages"])


async def test_only_full_backup_preserves_disposable_consultation(tmp_path):
    _, store, session, advisor = setup(tmp_path / "source")
    await ask(advisor, session["id"], ToolLLM([]), "需要保存的咨询")
    archived = export_package(store, ExportSelection(settings=False, sessions=[session["id"]]))
    target = Store(tmp_path / "target")
    result = import_package(target, *read_package(archived, target))
    from tavern.advisor.storage import AdvisorStore

    restored = AdvisorStore(target).get(result["sessions"][0])
    assert not restored["exchanges"] and not restored["context"]
    with store.connection() as db:
        db.execute("UPDATE advisor_runs SET created=?", (time.time() - 30 * 86400,))
    cleanup(store)
    assert advisor.public(session["id"])["exchanges"][0]["user_text"] == "需要保存的咨询"
    failed = await ask(advisor, session["id"], Failure([("read_history", {"ref": "H1"})]))
    destination = tmp_path / "backup.zip"
    backup(store, destination)
    recovered = restore(destination, tmp_path / "restore")
    assert AdvisorStore(recovered).run(failed["id"])["resumable"]
    # Stopped consultation progress no longer blocks exporting the story.
    export_package(store, ExportSelection(settings=False, sessions=[session["id"]]))


async def test_clear_removes_all_consultation_state_and_rejects_stale_requests(tmp_path):
    app, store, session, advisor = setup(tmp_path)
    sid = session["id"]
    advisor.options(sid, OptionsRequest(expected_revision=0, model_source="story"))
    completed = await ask(
        advisor,
        sid,
        ToolLLM(
            [
                (
                    "update_turn_preference",
                    {
                        "action": "replace",
                        "content": "保留已保存偏好",
                        "request_ref": "Q1",
                    },
                )
            ]
        ),
        "保存偏好",
    )
    other = store.fork_session(sid, session["head"], store.session(sid)["revision"])
    await ask(advisor, other["id"], ToolLLM([]), "另一个故事的咨询")
    failed = await ask(
        advisor,
        sid,
        Failure(
            [
                (
                    "update_turn_preference",
                    {
                        "action": "replace",
                        "content": "不能复活的草稿",
                        "request_ref": "Q1",
                    },
                )
            ]
        ),
        "替换偏好",
    )
    with store.connection() as db:
        db.execute(
            "UPDATE advisor_conversations SET context=? WHERE session=?",
            (dump({"summary": "旧摘要", "opaque": "旧密文"}), sid),
        )
    before = copy.deepcopy(store.session(sid))
    revision = advisor.data.get(sid)["revision"]
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        response = await client.post(
            f"/api/sessions/{sid}/advisor/clear", json={"expected_revision": revision}
        )
        assert response.status_code == 200, response.text
        assert response.json()["options"]["model_source"] == "story"
        stale = await client.post(f"/api/sessions/{sid}/advisor/clear", json={"expected_revision": revision})
        assert stale.status_code == 409
    state = advisor.data.get(sid)
    assert not state["exchanges"] and not state["context"] and state["run"] is None
    assert state["revision"] == revision + 1
    assert store.session(sid) == before
    assert len(advisor.data.get(other["id"])["exchanges"]) == 1
    with store.connection() as db:
        assert (
            db.execute("SELECT count(*) FROM advisor_conversations WHERE session=?", (sid,)).fetchone()[0]
            == 1
        )
        assert not db.execute(
            "SELECT 1 FROM advisor_events WHERE run IN (?,?)", (completed["id"], failed["id"])
        ).fetchone()
    with pytest.raises(Conflict, match="对话已改变"):
        advisor.submit(
            sid, ConsultationRequest(text="旧标签页请求", expected_revision=revision, operation_id=uid())
        )
    with pytest.raises(Conflict, match="只能继续最新进度"):
        await ask(advisor, sid, ToolLLM([]), "", failed["id"])
    result = await ask(advisor, sid, ToolLLM([]), "新的咨询")
    assert result["status"] == "completed"
    assert len(advisor.data.get(sid)["exchanges"]) == 1


async def test_clear_requires_stopping_active_run_and_cannot_restore_progress(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    sid = session["id"]
    advisor.provider_factory = lambda: ToolLLM([])
    run = advisor.submit(sid, ConsultationRequest(text="讨论", expected_revision=0, operation_id=uid()))
    with pytest.raises(Conflict, match="请先停止"):
        advisor.data.clear(sid, 0)
    await advisor.cancel(run["id"])
    advisor.data.clear(sid, 0)
    reopened = Store(tmp_path)
    reopened.recover()
    from tavern.advisor.storage import AdvisorStore

    state = AdvisorStore(reopened).get(sid)
    assert state["run"] is None and not state["exchanges"] and not state["context"]
