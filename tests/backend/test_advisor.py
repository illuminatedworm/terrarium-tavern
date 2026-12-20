"""Advisor authorization, complete context, branch ownership and recovery."""

import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from tavern.advisor.runtime import ConsultationRequest
from tavern.application.api import create_app
from tavern.core.models import SessionCreate
from tavern.novel.source import import_file
from tavern.storage.store import Conflict, dump, uid
from tests.backend.test_card_author import ToolLLM, import_fixture


def setup(tmp_path):
    app = create_app(tmp_path)
    store = app.state.store
    card = import_fixture(store)
    session = store.new_session(SessionCreate(card_id=card["id"]))
    return app, store, session, app.state.advisor


async def ask(advisor, sid, provider, text="现在应该怎么办？", resume=None, **options):
    advisor.provider_factory = lambda: provider
    run = advisor.submit(
        sid,
        ConsultationRequest(
            text=text,
            expected_revision=advisor.data.get(sid)["revision"],
            operation_id=uid(),
            resume_run_id=resume,
            **options,
        ),
    )
    await advisor.tasks[run["id"]]
    return advisor.data.run(run["id"])


async def test_readonly_chat_and_complete_history(tmp_path, monkeypatch):
    import threading

    _, store, session, advisor = setup(tmp_path)
    before = copy.deepcopy(store.session(session["id"]))
    loop_thread, event = threading.get_ident(), advisor.data.event

    def observed(rid, kind, payload, *, db=None):
        assert threading.get_ident() != loop_thread
        if kind == "tool_finished":
            assert db is not None and db.in_transaction
            progress = json.loads(
                db.execute("SELECT progress FROM advisor_runs WHERE id=?", (rid,)).fetchone()[0]
            )
            assert progress["pending"] is None
            assert progress["trace"][-1]["tool_call_id"] == payload["call_id"]
        return event(rid, kind, payload, db=db)

    monkeypatch.setattr(advisor.data, "event", observed)
    provider = ToolLLM([("read_history", {"ref": "H1"})])
    result = await ask(advisor, session["id"], provider)
    assert result["status"] == "completed", result
    retry = ConsultationRequest(
        operation_id=result["operation"], expected_revision=0, text=result["request"]["text"]
    )
    assert advisor.submit(session["id"], retry)["id"] == result["id"]
    with pytest.raises(Conflict, match="operation_id"):
        advisor.submit(session["id"], retry.model_copy(update={"text": "另一个问题"}))
    after = store.session(session["id"])
    assert before["snapshot"] == after["snapshot"]
    assert before["messages"] == after["messages"]
    assert before["revision"] == after["revision"]
    assert len(advisor.public(session["id"])["exchanges"]) == 1
    text = dump(provider.call_log)
    assert "开场一" in text and "handoff" in text and "plot" in text
    assert session["id"] not in text and session["head"] not in text
    names = {d.name for d in provider.schemas[0]}
    assert not names & {"write_handoff", "write_note", "write_plot", "patch_state", "revise_content"}
    assert not names & {"novel_outline", "search_novel", "read_novel"}
    assert "search_notes" in names


async def test_play_experience_guides_are_scoped_complete_and_replayed(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    sid = session["id"]
    root = Path(__file__).parents[2] / "src/tavern/skills/play-experience"
    guides = {p.relative_to(root).as_posix(): p.read_text("utf-8") for p in root.rglob("*.md")}
    entry = guides.pop("SKILL.md")
    assert guides and all(f"]({name})" in entry for name in guides)
    review = ToolLLM(
        [
            ("read_skill", {}),
            *(("read_skill", {"resource": name}) for name in guides),
            ("read_skill", {"resource": "../card-authoring/card-guide.md"}),
        ]
    )
    result = await ask(advisor, sid, review, "和我一起复盘游玩体验。")
    assert result["status"] == "completed", result
    assert "read_skill" in {tool.name for tool in review.schemas[0]}
    expected = {"SKILL.md": entry, **guides}
    first = dump(review.call_log[0])
    assert all(text.splitlines()[0] not in first for text in guides.values())
    assert "name: play-experience" not in first
    followup = ToolLLM([])
    result = await ask(advisor, sid, followup, "那一段其实是我在圆场，先别保存。")
    assert result["status"] == "completed", result
    for messages in (review.call_log[-1], followup.call_log[0]):
        returned = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        assert "error" in returned.pop()
        assert {r["resource"]: r["text"] for r in returned} == expected
    assert store.session(sid)["revision"] == session["revision"]


async def test_advisor_novel_revocation_rejects_an_inflight_excerpt(tmp_path, monkeypatch):
    from tavern.advisor import tools

    app, _, session, advisor = setup(tmp_path)
    sid = session["id"]
    root = f"/api/sessions/{sid}/novel"
    marker = uid()
    original = f"已授权证据 {marker}。".ljust(160, "甲") + "撤权后不可见"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:

        async def upload(text, revision):
            response = await client.post(
                root + "/source",
                params={"filename": "原著.txt", "expected_revision": revision},
                headers={"Content-Type": "application/octet-stream"},
                content=text.encode(),
            )
            assert response.status_code == 200, response.text
            return response.json()

        async def authorize(enabled, revision):
            response = await client.patch(
                root + "/advisor", json={"enabled": enabled, "expected_revision": revision}
            )
            assert response.status_code == 200, response.text
            return response.json()

        binding = await upload(original, 0)
        assert not binding["advisor_enabled"]
        assert "read_novel" not in {d["function"]["name"] for d in advisor.preview(sid)["tools"]}
        binding = await authorize(True, binding["revision"])
        assert binding["advisor_enabled"] and not binding["enabled"]
        assert {"novel_outline", "search_novel", "read_novel"} <= {
            d["function"]["name"] for d in advisor.preview(sid)["tools"]
        }
        read_book = tools.read_book

        async def revoke_during_read(book, name, args, view):
            nonlocal binding
            result = await read_book(book, name, args, view)
            if args.start == 160:
                binding = await authorize(False, binding["revision"])
                binding = await authorize(True, binding["revision"])
            return result

        monkeypatch.setattr(tools, "read_book", revoke_during_read)
        provider = ToolLLM([("read_novel", {"length": 60}), ("read_novel", {"start": 160, "length": 20})])
        run = await ask(advisor, sid, provider)
        assert run["status"] == "completed", run
        sent = dump(provider.call_log)
        assert "已授权证据 @D" in sent
        assert "参考文件授权已关闭或文件已更换" in sent
        assert marker not in sent and binding["source"]["id"] not in sent and "撤权后不可见" not in sent
        replaced = await upload("新版原著", binding["revision"])
        assert not replaced["advisor_enabled"]

    provider = ToolLLM([])
    run = await ask(advisor, sid, provider)
    assert run["status"] == "completed", run
    assert "read_novel" not in {d.name for d in provider.schemas[0]}
    assert "已授权证据" in dump(provider.call_log)


async def test_advisor_novel_character_budget_survives_resume(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    sid, source = session["id"], uid()
    metadata = import_file(store.root, source, io.BytesIO(("A" + "甲" * 60_000).encode()), "原著.txt")
    advisor.novel.bind(sid, 0, source, metadata)
    advisor.novel.configure_advisor(sid, 1, True)

    class InterruptOnce(ToolLLM):
        interrupted = False

        async def chat(self, messages, **kwargs):
            if self.call_count == 2 and not self.interrupted:
                self.interrupted = True
                raise RuntimeError("暂时断开")
            async for chunk in super().chat(messages, **kwargs):
                yield chunk

    provider = InterruptOnce(
        [
            ("search_novel", {"query": "A"}),
            ("read_novel", {"length": 20_000}),
            ("read_novel", {"start": 20_000, "length": 20_000}),
            ("read_novel", {"start": 20_000, "length": 19_899}),
            ("read_novel", {"start": 40_000, "length": 1}),
        ]
    )
    run = await ask(advisor, sid, provider)
    assert run["status"] == "error" and run["resumable"], run
    run = await ask(advisor, sid, provider, text="", resume=run["id"])
    assert run["status"] == "completed", run
    trace = advisor.public(sid)["exchanges"][0]["trace"]
    results = [json.loads(m["content"]) for m in trace if m["role"] == "tool"]
    # At the start of a file only the 100 characters after the match exist.
    assert results[0]["matches"][0]["excerpt"] == "A" + "甲" * 100
    assert len(results[1]["text"]) == 20_000
    assert "剩余 19,899" in results[2]["error"]
    assert len(results[3]["text"]) == 19_899
    assert "已用完 40,000" in results[4]["error"]


async def test_history_spans_return_complete_messages_and_enforce_the_shared_limit():
    from tavern.advisor.tools import AdvisorTools, definitions
    from tavern.core.model_view import ModelView

    messages = [
        {
            "id": uid(),
            "role": "assistant" if index % 2 == 0 else "user",
            "raw": f"原文 {index + 1}：" + "完整剧情" * 600 + "保留尾部",
        }
        for index in range(9)
    ]
    story = {
        "document": {},
        "persona": "用户",
        "snapshot": {},
        "messages": messages,
    }
    before = copy.deepcopy(story)
    tools = AdvisorTools(SimpleNamespace(story=story, definitions=definitions(), view=ModelView(story)))
    result = await tools.execute("read_history", '{"ref":"H1-H8"}')
    assert result == {
        "messages": [
            {"ref": f"H{index + 1}", "role": message["role"], "text": message["raw"]}
            for index, message in enumerate(messages[:8])
        ]
    }
    assert await tools.execute("read_history", '{"ref":"H1"}') == result["messages"][0]
    with pytest.raises(ValueError, match="最多读取 8 条"):
        await tools.execute("read_history", '{"ref":"H1-H9"}')
    with pytest.raises(ValueError, match="没有此历史引用或区间"):
        await tools.execute("read_history", '{"ref":"H8-H10"}')
    assert story == before


async def test_story_reads_validate_versions_without_mutating_the_snapshot():
    from tavern.advisor.tools import AdvisorTools, ContextRead
    from tavern.story.content import CharacterRead
    from tavern.story.state import new_state

    story = {
        "document": {"name": "Guide", "description": "<script>private()</script>"},
        "persona": "User",
        "snapshot": {"story": new_state()},
        "messages": [],
        "turn_preference": "",
        "context_strategy": "new_context",
    }
    tools = AdvisorTools(SimpleNamespace(story=story))
    with pytest.raises(ValueError, match="执行脚本"):
        await tools.dispatch("read_character", CharacterRead(ref="description"))
    assert (await tools.dispatch("read_character", CharacterRead(ref="personality")))["content"] is None
    args = ContextRead(field="handoff")
    assert await tools.dispatch("read_story_context", args) == {"available": True, "content": ""}
    state = story["snapshot"]["story"]
    state["handoff"]["current"] = [{"text": "旧交接完整保留", "kind": "fact", "refs": []}]
    saved = copy.deepcopy(story["snapshot"])
    assert "旧交接完整保留" in (await tools.dispatch("read_story_context", args))["content"]
    assert story["snapshot"] == saved

    state.update(version=1, handoff={"text": "旧格式", "revision": 0, "stale": False})
    with pytest.raises(ValueError, match="格式版本 1 不受支持"):
        await tools.dispatch("read_story_context", args)


async def test_preference_commits_and_respects_latest_revision(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    provider = ToolLLM(
        [("update_turn_preference", {"action": "append", "content": "多写对话", "request_ref": "Q1"})]
    )
    result = await ask(advisor, session["id"], provider, "把多写对话加入本轮偏好")
    assert result["status"] == "completed", result
    assert store.session(session["id"])["turn_preference"] == "多写对话"
    assert store.session(session["id"])["messages"] == session["messages"]
    completed = advisor.data.events(result["id"], reader=True)[-1]
    assert completed["payload"]["story_update"] == {
        "id": session["id"],
        "revision": session["revision"] + 1,
        "turn_preference": "多写对话",
    }


async def test_offers_are_visible_calls_without_story_writes(tmp_path):
    app, store, session, advisor = setup(tmp_path)
    provider = ToolLLM(
        [
            ("read_story_context", {"field": "title"}),
            ("offer_titles", {"titles": [" 雨夜来客 "], "request_ref": "Q1"}),
            ("offer_inputs", {"options": [{"text": " ", "ooc": "\n"}]}),
        ]
    )
    result = await ask(advisor, session["id"], provider, "给对话起几个标题")
    assert result["status"] == "completed", result
    after = store.session(session["id"])
    assert (after["title"], after["revision"]) == (session["title"], session["revision"])
    trace = advisor.public(session["id"])["exchanges"][0]["trace"]
    assert session["title"] in trace[1]["content"]
    assert "error" not in trace[3]["content"] and "error" in trace[5]["content"]

    # Prose beside tool calls stays in the reply; only the native end completes
    # it, and that last response may be empty once a reply exists.
    class ProseBesideTools(ToolLLM):
        async def chat(self, messages, **kwargs):
            async for _ in super().chat(messages, **kwargs):
                yield "可以先推门。" if self.native else ""

    options = [
        {"text": "推门进去", "ooc": "这轮切到船长视角。"},
        {"text": "留在门外"},
        {"ooc": "跳到第二天。"},
    ]
    provider = ProseBesideTools([("offer_inputs", {"options": options})])
    result = await ask(advisor, session["id"], provider, "下一步？")
    assert (result["status"], provider.call_count) == ("completed", 2), result
    assert advisor.public(session["id"])["exchanges"][1]["response"] == "可以先推门。"
    base = f"/api/sessions/{session['id']}/advisor"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        reader = (await client.get(base, params={"reader": True})).json()
        first, second = reader["exchanges"]
        call, output = second["offer_trace"]
        assert json.loads(call["tool_calls"][0]["function"]["arguments"])["options"] == options
        assert json.loads(output["content"])["shown"] is True
        assert first["tool_count"] == 3 and not first["stale"]
        assert first["offer_trace"] == [
            {
                key: m[key]
                for key in (
                    ("role", "tool_calls")
                    if m["role"] == "assistant"
                    else ("role", "tool_call_id", "content")
                )
            }
            for m in trace[2:6]
        ]
        assert (await client.get(f"{base}/exchanges/{first['seq']}/trace")).json() == trace
        with store.connection() as db:
            db.execute("UPDATE messages SET model=model || ' changed' WHERE id=?", (session["head"],))
        delta = (await client.get(base, params={"reader": True, "after": first["seq"]})).json()
        assert delta["stale"] == [first["seq"]] and delta["exchanges"] == [{**second, "stale": True}]
        advisor.data.clear(session["id"], reader["revision"])
        cleared = (await client.get(base, params={"reader": True, "after": second["seq"]})).json()
        assert cleared["after"] == 0 and cleared["exchanges"] == []


class Failure(ToolLLM):
    async def chat(self, messages, **kwargs):
        if self.call_count:
            raise RuntimeError("断线")
        async for chunk in super().chat(messages, **kwargs):
            yield chunk


async def test_failed_preference_is_staged_and_resume_is_exactly_once(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    failed = await ask(
        advisor,
        session["id"],
        Failure([("update_turn_preference", {"action": "append", "content": "悬念", "request_ref": "Q1"})]),
        "加入偏好：悬念",
    )
    assert failed["resumable"]
    assert store.session(session["id"])["turn_preference"] == ""
    # A failure publishing the completion event must roll back both writes.
    with store.connection() as db:
        db.execute(
            """CREATE TRIGGER fail_completion BEFORE INSERT ON advisor_events WHEN NEW.kind='completed'
               BEGIN SELECT RAISE(ABORT, 'event write failed'); END"""
        )
    stopped = await ask(advisor, session["id"], ToolLLM([]), "", failed["id"])
    assert stopped["status"] == "error" and stopped["resumable"]
    assert store.session(session["id"])["turn_preference"] == ""
    assert not advisor.data.get(session["id"])["exchanges"]
    with store.connection() as db:
        db.execute("DROP TRIGGER fail_completion")
    completed = await ask(advisor, session["id"], ToolLLM([]), "", stopped["id"])
    assert completed["status"] == "completed", completed
    assert store.session(session["id"])["turn_preference"] == "悬念"
    assert len(advisor.public(session["id"])["exchanges"]) == 1


async def test_discard_never_applies_staged_preference(tmp_path):
    app, store, session, advisor = setup(tmp_path)
    await ask(
        advisor,
        session["id"],
        Failure(
            [("update_turn_preference", {"action": "replace", "content": "旧提案", "request_ref": "Q1"})]
        ),
        "替换偏好",
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        response = await client.post(
            f"/api/sessions/{session['id']}/advisor/discard",
            json={
                "expected_revision": advisor.data.get(session["id"])["revision"],
            },
        )
        assert response.status_code == 200, response.text
    assert store.session(session["id"])["turn_preference"] == ""
    assert not advisor.public(session["id"])["run"]["resumable"]


async def test_runtime_denies_unlisted_writes(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    provider = ToolLLM([("write_plot", {"content": "被修改"}), ("patch_state", {"operations": []})])
    result = await ask(advisor, session["id"], provider)
    assert result["status"] == "completed"
    assert "没有此工具权限" in dump(provider.call_log)
    assert store.session(session["id"])["snapshot"] == session["snapshot"]


async def test_consultation_inherits_committed_prefix_then_rebases_on_new_story(tmp_path):
    from tavern.advisor.context import runtime_config
    from tavern.core.message_adapter import adapt_messages
    from tavern.scripting.model_transport import ModelTransport
    from tavern.scripting.protocols import response_input
    from tests.backend.test_story import Model, runtime, turn

    _, store, current, advisor = setup(tmp_path)
    settings = store.settings_document()
    settings.story.model.model = "gpt-5.4"
    settings.story.model.api_mode = "responses"
    settings.story.tools.auto_retrieval = False
    store.save_settings(settings)
    sid = current["id"]
    # A real document handle and literal story prose can share the same spelling.
    with store.connection() as db:
        db.execute(
            "UPDATE messages SET snapshot=json_set(snapshot,'$.state.identity',?) WHERE id=?",
            (uid(), current["head"]),
        )
    service = runtime(store)
    cfg, _ = runtime_config(store, current, {})
    transport = ModelTransport(cfg, "fixture")
    transport.operation_purpose = "advisor"
    try:
        story_model = Model("第一段正文")
        result, current = await turn(service, current, story_model)
        assert result["status"] == "committed", result["error"]
        preview = advisor.preview(sid)
        adapted, _, _ = adapt_messages(preview["runtime_messages"], cfg)
        body = transport._body(adapted, preview["tools"], False, None, {}, {})
        main_input = response_input(story_model.requests[0]["messages"])
        assert body["input"][: len(main_input)] == main_input
        assert "begin_story" in {f["name"] for f in body["tools"]}
        additions = next(i for i in body["input"] if i.get("type") == "additional_tools")
        assert "offer_inputs" in {f["name"] for f in additions["tools"]}
        assert (await ask(advisor, sid, ToolLLM([]), "第一次旁问"))["status"] == "completed"
        next_model = Model("Second committed reply @D1.")
        result, current = await turn(service, current, next_model)
        assert result["status"] == "committed" and "第一次旁问" not in dump(next_model.requests)
        assert "@D1" in current["snapshot"]["story"]["model_references"]
        consulting = ToolLLM([])
        assert (await ask(advisor, sid, consulting, "再看现在"))["status"] == "completed"
        sent = dump(consulting.call_log[-1])
        assert (
            sent.index("Second committed reply @D1.")
            < sent.index("截至 H3")
            < sent.index("第一次旁问")
            < sent.index("截至 H5")
            < sent.index("再看现在")
        )
    finally:
        await transport.close()
        await service.close()


@pytest.mark.parametrize("native_inline", [True, False])
async def test_advisor_sends_authorized_tools_at_supported_anthropic_boundary(tmp_path, native_inline):
    import httpx

    from tavern.advisor.context import runtime_config
    from tavern.scripting.model_transport import ModelTransport

    _, store, session, advisor = setup(tmp_path)
    settings = store.settings_document()
    settings.shared.providers[0].base_url = (
        "https://api.anthropic.com" if native_inline else "https://relay.example"
    )
    settings.story.model.api_mode = "anthropic"
    settings.story.model.model = "claude-opus-4-8"
    settings.shared.model_request_mode = "non_stream"
    store.save_settings(settings)
    cfg, _ = runtime_config(store, session, {})
    requests = []

    def respond(request):
        requests.append((request.headers, json.loads(request.content)))
        return httpx.Response(
            200,
            json={
                "role": "assistant",
                "content": [{"type": "text", "text": "本次咨询回答"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1400, "output_tokens": 8},
            },
        )

    provider = ModelTransport(
        cfg, "fixture", http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    result = await ask(advisor, session["id"], provider, "此时的剧情依据")
    assert result["status"] == "completed", result
    headers, body = requests[0]
    offered = {f["name"] for f in body["tools"]}
    if native_inline:
        assert headers["anthropic-beta"] == "inline-tools-2026-09-15"
        assert "begin_story" in offered and "offer_inputs" not in offered
        assert body["messages"][-2]["role"] == "user"
        assert "此时的剧情依据" in dump(body["messages"][-2])
        boundary = body["messages"][-1]
        assert boundary["role"] == "system"
        assert "offer_inputs" in {
            b["tool"]["definition"]["name"] for b in boundary["content"] if b["type"] == "tool_addition"
        }
        assert "begin_story" in {
            b["tool"]["name"] for b in boundary["content"] if b["type"] == "tool_removal"
        }
    else:
        assert "anthropic-beta" not in headers
        assert "offer_inputs" in offered and "begin_story" not in offered
        assert "参谋 agent" in dump(body["system"])
        assert all(m["role"] in {"user", "assistant"} for m in body["messages"])


def test_shared_story_document_keeps_existing_consultation_source_hashes():
    import hashlib

    from tavern.advisor.context import prepare_history

    document = {"name": "共享的设定", "extra": {"z": True, "a": ["原文", 0]}}
    messages, expected = [], {}
    for mid, reason in enumerate((1, 1, True, "修改"), 1):
        content = {"reason": reason, "document": document, "by": "测试"}
        state = {"地点": str(mid)}
        snapshot = {"state": state, "content": content}
        values = ["相同的正文", state, content]
        if mid == 2:
            snapshot["lore_injections"] = [
                {"id": key, "anchor_id": str(mid), "manually_removed": True} for key in ("z", "a")
            ]
            values.append(["a", "z"])
        messages.append({"id": str(mid), "snapshot": snapshot, "model": values[0]})
        # Older consultations stored a digest of the complete canonical array.
        expected[str(mid)] = hashlib.sha256(
            json.dumps(values, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
    assert prepare_history({"messages": messages}, []) == expected
    document["name"] = "下一次读取"
    assert prepare_history({"messages": messages}, []) != expected


async def test_long_source_reaches_final_request_without_ids(tmp_path):
    from tests.backend.test_lore_removal import seed

    app = create_app(tmp_path)
    store, advisor = app.state.store, app.state.advisor
    session = seed(store)
    text = "世界资料" * 10000 + "尾部必须完整"
    snapshot = session["snapshot"]
    frozen = "开场时的世界书" * 80 + "注入时的结尾"
    snapshot["lore_injections"][0]["content"] = frozen
    with store.connection() as db:
        db.execute(
            "UPDATE messages SET raw=?,model=?,snapshot=? WHERE id=?",
            (text, text, dump(snapshot), session["head"]),
        )
    provider = ToolLLM([("read_history", {"ref": "H1"}), ("read_lore_full", {"refs": ["L1"]})])
    result = await ask(advisor, session["id"], provider)
    assert result["status"] == "completed", result
    assert text in dump(provider.call_log[-1])
    assert "注入时的结尾" not in dump(provider.call_log[0])
    assert json.loads(provider.call_log[-1][-1]["content"])["entries"] == [{"ref": "L1", "text": frozen}]
    sid = session["id"]
    store.remove_lore_injection(sid, session["head"], "e", session["revision"])
    audit = advisor.public(sid)["exchanges"][0]
    assert audit["stale"] and frozen in dump(audit["trace"])
    assert "注入时的结尾" not in dump(advisor.preview(sid)["messages"])
    followup = ToolLLM([])
    assert (await ask(advisor, sid, followup))["status"] == "completed"
    assert "注入时的结尾" not in dump(followup.call_log)
    assert not advisor.public(sid, reader=True)["exchanges"][-1]["stale"]


async def test_image_replay_requires_a_grant_for_the_actual_consultation_recipient(tmp_path):
    import base64
    from uuid import UUID

    from PIL import Image

    from tavern.media.storage import add_asset
    from tavern.search.retrieval_config import ModelProfile, Provider
    from tests.backend.test_story import Model, runtime, turn
    from tests.backend.test_story_tools import media_story

    _, store, session, advisor = setup(tmp_path)
    session = media_story(store, session)
    sid = session["id"]
    settings = store.settings_document()
    settings.shared.providers.append(Provider(id="original", name="原剧情"))
    settings.story.tools.auto_retrieval = False
    store.save_settings(settings)
    picture = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(picture, format="PNG")
    data = picture.getvalue()
    url = "data:image/png;base64," + base64.b64encode(data).decode()
    with store.connection() as db:
        db.execute(
            "UPDATE sessions SET model_selection=? WHERE id=?",
            (dump({"provider_id": "original", "model": "story"}), sid),
        )
        add_asset(store, db, sid, data=data, kind="image", mime="image/png", name="参考图", selected=True)
    service = runtime(store)
    try:
        narrative = Model(("view_image", {"ref": "I1"}), "查看了图片。")
        run, _ = await turn(service, store.session(sid), narrative)
        assert run["status"] == "committed", run["error"]
        same = ToolLLM([])
        assert (await ask(advisor, sid, same))["status"] == "completed"
        assert url in dump(same.call_log)
        assert same.request_context.cache_key == str(UUID(sid))
        assert same.request_context.session_id != same.request_context.cache_key
        settings.shared.providers.pop()
        settings.shared.advisor.model_sources.standard = "independent"
        settings.shared.advisor.model = ModelProfile(provider_id="default", model="独立模型")
        store.save_settings(settings)
        reader = store.session(sid, view="reader")
        assert reader["story_connection_missing"] and reader["model_selection"]["provider_id"] == "original"
        with pytest.raises(ValueError, match="不存在的提供商"):
            store.session_settings(reader)
        offer = advisor.preview(sid, stats_only=True)["image_share"]
        assert offer["count"] == 1
        other = ToolLLM([])
        assert (await ask(advisor, sid, other))["status"] == "completed"
        assert url not in dump(other.call_log) and "I1" in dump(other.call_log)
        offer = advisor.preview(sid, stats_only=True)["image_share"]
        approved = ToolLLM([])
        assert (await ask(advisor, sid, approved, image_authorization=offer["token"]))[
            "status"
        ] == "completed"
        assert url in dump(approved.call_log)
        offer = advisor.preview(sid, stats_only=True)["image_share"]
        settings.shared.advisor.model.model = "另一接收模型"
        store.save_settings(settings)
        with pytest.raises(ValueError, match="图片或参谋模型已变更"):
            await ask(advisor, sid, ToolLLM([]), image_authorization=offer["token"])
    finally:
        await service.close()


async def test_branch_and_delete_lifecycle(tmp_path):
    _, store, session, advisor = setup(tmp_path)
    await ask(advisor, session["id"], ToolLLM([]))
    fork = store.fork_session(session["id"], session["head"], session["revision"])
    assert not advisor.public(fork["id"])["exchanges"]
    await ask(advisor, fork["id"], ToolLLM([]), "分支独立问题")
    assert len(advisor.public(session["id"])["exchanges"]) == 1
    store.delete_session(fork["id"])
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM advisor_exchanges WHERE session=?", (fork["id"],)).fetchone()


async def test_api_exposes_readonly_preview_and_settings(tmp_path):
    app, _, session, advisor = setup(tmp_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(f"/api/sessions/{session['id']}/advisor")
        assert response.status_code == 200
        result = (await client.get("/api/settings")).json()
        assert response.json()["effective"]["model_source"] == "story"
        assert any(p["path"] == "advisor.system_prompt" for p in result["prompt_definitions"])
        assert (await client.get(f"/api/sessions/{session['id']}/advisor/preview")).status_code == 200
    assert advisor.data.get(session["id"])["revision"] == 0
