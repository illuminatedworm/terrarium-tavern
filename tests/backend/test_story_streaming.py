"""Real transport deltas remain provisional across story transaction boundaries."""

import asyncio
import json

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from tavern.application.api import create_app
from tavern.core.context_usage import ContextMeter
from tavern.core.models import SessionCreate, TurnRequest
from tavern.scripting.model_transport import ModelTransport
from tavern.storage.store import Conflict, Store
from tavern.story.activity import message_items, turn_items
from tests.backend.chatgpt_fixtures import completed, sse
from tests.backend.test_chatgpt_integration import connected_store
from tests.backend.test_story import (
    Model,
    Script,
    ScriptHost,
    current_text,
    handoff,
    native_reply,
    runtime,
    story_reply,
)
from tests.backend.test_story_alignment import game


def delta(text):
    return {"choices": [{"index": 0, "delta": {"content": text}}]}


def terminal(reason="stop"):
    return {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}


def story_events(text):
    return [delta(text), terminal()]


def opening():
    return WireStream(*tool_events("begin_story", {}))


def direct_call(text, index=0):
    return {
        "type": "custom_tool_call",
        "namespace": "tavern",
        "name": "write_story",
        "input": text,
        "status": "completed",
        "call_id": f"story_{index}",
        "id": f"ctc_{index}",
    }


def direct_game(tmp_path, *replies, enabled=True, unicode_story=False):
    store, _, _ = connected_store(tmp_path)
    doc = store.settings_document()
    doc.shared.openai_text_tools = enabled
    doc.shared.unicode_story_enabled = unicode_story
    doc.story.official_model.model = "gpt-6.3-astra"
    store.save_settings(doc)
    card = store.import_card(b'{"name":"room","first_mes":"Rain."}')
    session = store.new_session(SessionCreate(card_id=card["id"]))
    if unicode_story:
        with store.connection() as db:
            db.execute("UPDATE sessions SET unicode_story=1 WHERE id=?", (session["id"],))
        session = store.session(session["id"])
    sent = []

    def route(request):
        sent.append(json.loads(request.content))
        reply = replies[len(sent) - 1]
        if isinstance(reply, WireStream):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=reply)
        return sse(reply)

    store.chatgpt.http_transport = httpx.MockTransport(route)
    return store, runtime(store), session, sent


def story_turn(text):
    return opening(), WireStream(*story_events(text)), WireStream(terminal())


def tool_events(name="write_handoff", arguments=None):
    args = json.dumps(
        handoff("已确认的工具进度", through=None) if arguments is None else arguments, ensure_ascii=False
    )
    return [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 1, "id": "call-1", "function": {"name": name, "arguments": args[:5]}}
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "function": {"arguments": args[5:]}}]}}]},
        terminal("tool_calls"),
    ]


class Gate:
    def __init__(self):
        self.reached, self.release = asyncio.Event(), asyncio.Event()


class WireStream(httpx.AsyncByteStream):
    def __init__(self, *pieces):
        self.pieces, self.closed = pieces, False

    async def __aiter__(self):
        for piece in self.pieces:
            if isinstance(piece, Gate):
                piece.reached.set()
                await piece.release.wait()
            elif isinstance(piece, Exception):
                raise piece
            else:
                yield (
                    piece
                    if isinstance(piece, bytes)
                    else ("data: " + json.dumps(piece, ensure_ascii=False) + "\n\n").encode()
                )

    async def aclose(self):
        self.closed = True


def connect(store, service, *streams, api="chat_completions", mode="stream", status=200):
    settings = store.settings()
    settings.api_mode, settings.model_request_mode = api, mode
    bodies = []

    def route(request):
        body = json.loads(request.content)
        bodies.append(body)
        assert bool(body.get("stream")) is (mode == "stream")
        stream = streams[len(bodies) - 1]
        if isinstance(stream, httpx.Response):
            return stream
        return httpx.Response(status, headers={"content-type": "text/event-stream"}, stream=stream)

    provider = ModelTransport(
        settings, "fixture", http_client=httpx.AsyncClient(transport=httpx.MockTransport(route))
    )
    service.story.provider_factory = lambda: provider
    return provider, bodies


def submit(service, session, **kwargs):
    return service.story.submit(
        session["id"],
        TurnRequest(
            text="继续故事",
            expected_revision=session["revision"],
            operation_id=kwargs.pop("operation_id", "stream-test"),
            **kwargs,
        ),
    )["id"]


def replay(store, tid):
    text = ""
    for event in store.events(tid):
        if event["kind"] == "text":
            text += event["payload"]["text"]
        elif event["kind"] == "text_reset":
            text = event["payload"]["text"]
    return text


async def test_kemini_keeps_business_tool_progress_and_commits_only_clean_story(tmp_path):
    from tavern.storage.transfer import ExportSelection, export_package, import_package, read_package

    store, service, session = game(tmp_path, "chat_completions", kemini=True)
    settings = store.settings_document()
    settings.shared.kemini.normal_disclaimer_enabled = True
    settings.shared.kemini.filler_text = "填充末尾，不得省略"
    store.save_settings(settings)
    first = WireStream(delta("过程备注"), *tool_events())
    first_story = WireStream(
        delta("<think"),
        delta("ing>创作安排</thinking>第一段正文🙂<disclaimer>声明</disclaimer>"),
        terminal(),
    )
    provider, sent = connect(
        store,
        service,
        first,
        opening(),
        first_story,
        opening(),
        WireStream(*story_events("<Interleaving><thinking>续写安排</thinking>第二段正文</Interleaving>")),
        opening(),
        WireStream(*story_events("第三段正文")),
        opening(),
        WireStream(terminal()),
    )
    provider.settings.kemini.enabled = True  # Production providers take the Kemini conversation's settings.
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "committed", store.turn(tid)["error"]
        current = store.session(session["id"])
        message = current["messages"][-1]
        assert (
            message["raw"]
            == message["model"]
            == message["display"]
            == replay(store, tid)
            == "第一段正文🙂\n\n第二段正文\n\n第三段正文"
        )
        assert message["story_segments"] == {"raw": [7, 14], "display": [7, 14]}
        assert message["auxiliary"] == [
            {"kind": "thinking", "text": "创作安排"},
            {"kind": "disclaimer", "text": "声明"},
            {"kind": "thinking", "text": "续写安排"},
        ]
        assert current_text(current["snapshot"]["story"]) == "已确认的工具进度"
        assert any(m["role"] == "tool" for m in sent[1]["messages"])
        assert any("已接收 1/3 段" in m.get("content", "") for m in sent[3]["messages"])
        continuation = json.dumps(sent[3]["messages"], ensure_ascii=False)
        assert continuation.count("第一段正文🙂") == 1 and "创作安排" not in continuation
        assert any("已接收 3/3 段" in m.get("content", "") for m in sent[7]["messages"])
        assert any(m["role"] == "tool" and "STORY_LIMIT_REACHED" in m["content"] for m in sent[8]["messages"])
        assert all(
            not any(
                text in e["payload"]["text"]
                for text in ("过程备注", "创作安排", "声明", "续写安排", "第四段不接收")
            )
            for e in store.events(tid)
            if e["kind"] in ("text", "text_reset")
        )
        kemini = settings.shared.kemini
        prefix = [
            {"role": "user", "content": text}
            for text in (kemini.filler_text, kemini.clear_prompt, kemini.identity_prompt, kemini.info_prompt)
        ]
        assert sent[0]["messages"][:4] == sent[1]["messages"][:4] == prefix
        declarations = {t["function"]["name"]: t["function"] for t in sent[0]["tools"]}
        assert "kemini_emit_story" not in declarations
        assert "At most 3 accepted segments per turn" in declarations["begin_story"]["description"]
        assert all("每轮最多接收 3 段" in request["messages"][-1]["content"] for request in sent)
        quota_line = "## 本轮正文交付与结束\n\n本轮已接收 3 段，剩余 0 段。\n\n"
        assert [request["messages"][-1]["content"].count(quota_line) for request in sent] == [0] * 7 + [1, 1]
        assert all(request["tools"] == sent[0]["tools"] for request in sent[1:])
        assert all(m["role"] != "system" for m in sent[0]["messages"])
        assert any(
            e["kind"] == "story_assistant"
            and e["payload"]["content"] == "过程备注"
            and not e["payload"]["is_story"]
            for e in store.events(tid)
        )
        preview = store.turn(tid)["preview"]
        assert "begin_story" in str(preview["tools"]) and "kemini_emit_story" not in str(preview["tools"])
        assert all(
            row["cache_static"]
            for row in preview["trace"]
            if row["source"] in ("kemini_filler", "kemini_clear", "kemini_identity", "kemini_info")
        )
        sources = [row["source"] for row in preview["trace"]]
        assert sources[:5] == ["kemini_filler", "kemini_clear", "kemini_identity", "kemini_info", "rules"]
        assert (
            sources.index("input") < sources.index("kemini_acknowledgement") < sources.index("kemini_control")
        )
        assert not next(row for row in preview["trace"] if row["source"] == "kemini_acknowledgement")[
            "cache_static"
        ]
        assert any(
            e["kind"] == "kemini_auxiliary" and e["payload"]["items"] == message["auxiliary"]
            for e in store.events(tid)
        )
        assert Store(tmp_path).session(session["id"])["messages"][-1]["auxiliary"] == message["auxiliary"]
        archive = export_package(store, ExportSelection(settings=False, sessions=[session["id"]]))
        package, blobs = read_package(archive, store)
        restored = store.session(import_package(store, package, blobs)["sessions"][0])
        assert restored["kemini"]
        for key in ("raw", "display", "story_segments", "auxiliary"):
            assert restored["messages"][-1][key] == message[key]
        # A two-part split cannot locate a retained third-segment receipt.
        package["sessions"][0]["messages"][-1]["story_segments"] = {"raw": [7], "display": [7]}
        with pytest.raises(ValueError, match="段号无效"):
            import_package(store, package, blobs)

        next_provider, next_sent = connect(store, service, *story_turn("下一轮正文"))
        next_provider.settings.kemini.enabled = True
        next_tid = submit(service, current, operation_id="next-turn")
        await service.story.tasks[next_tid]
        assert store.turn(next_tid)["status"] == "committed", store.turn(next_tid)["error"]
        assert quota_line not in json.dumps(next_sent[0]["messages"], ensure_ascii=False)
        for request in (sent[7], next_sent[0]):
            history = json.dumps(request["messages"], ensure_ascii=False)
            assert all(history.count(part) == 1 for part in ("第一段正文🙂", "第二段正文", "第三段正文"))
            assert "创作安排" not in history and "续写安排" not in history
    finally:
        await service.close()


async def test_unicode_story_publishes_accepted_segments_and_replays_plaintext(tmp_path):
    app = create_app(tmp_path)
    store, service = app.state.store, app.state.service
    card = store.import_card(b'{"name":"fixture","first_mes":"Opening"}')
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        settings = (await client.get("/api/settings")).json()
        assert settings["shared"]["unicode_story_enabled"] is False
        enabled = await client.patch(
            "/api/settings/shared",
            json={
                "expected_revision": settings["revisions"]["shared"],
                "changes": {"unicode_story_enabled": True, "kemini.enabled": True},
            },
        )
        assert enabled.status_code == 200, enabled.text
        response = await client.post("/api/sessions", json={"card_id": card["id"], "kemini": True})
        assert response.status_code == 200, response.text
        session = response.json()
        tools_url = f"/api/sessions/{session['id']}/story/tools"
        assert not session["unicode_story"]
        response = await client.put(
            tools_url, json={"expected_revision": 0, "disabled_tools": ["present_ui"], "unicode_story": True}
        )
        assert response.status_code == 200, response.text
        session = response.json()
        first, last = "**夜雨。**\n月光🌙和⟦标记⟧。", "窗关上了。"
        opening = "<Interleaving><thinking>创作安排</thinking>**夜雨。**⟦000A 6708 "
        tail = "5149 1F319⟧和⟦27E6⟧标记⟦27E7⟧。</Interleaving>"
        encoded_first = opening + tail
        broken = "丢弃本段⟦591C⟧，后半段⟦96E8 D800 3002⟧"
        initial_gate, second_gate = Gate(), Gate()
        _, sent = connect(
            store,
            service,
            WireStream(*tool_events("begin_story", {})),
            WireStream(delta(opening), initial_gate, delta(tail), terminal()),
            WireStream(*tool_events("begin_story", {})),
            WireStream(second_gate, *story_events(broken)),
        )
        try:
            tid = submit(service, session)
            await asyncio.wait_for(initial_gate.reached.wait(), 5)
            assert replay(store, tid) == "" and store.turn(tid)["draft"] == ""
            initial_gate.release.set()
            await asyncio.wait_for(second_gate.reached.wait(), 5)
            assert replay(store, tid) == first
            second_gate.release.set()
            await service.story.tasks[tid]
            failed = store.turn(tid)
            assert failed["status"] == "error" and "第 2 个码点片段内第 2 个码点" in failed["error"]
            assert failed["draft"] == first and store.story_progress(tid)["awaiting_story"]
            assert len(sent) == 4
            assert [
                e["payload"]["content"]
                for e in store.events(tid)
                if e["kind"] == "story_response" and e["payload"]["content"]
            ] == [encoded_first, broken]
            _, retry = connect(store, service, WireStream(*story_events(last)), WireStream(terminal()))
            tid = submit(service, session, operation_id="continue-encoded", resume_turn_id=tid)
            await service.story.tasks[tid]
            result, current = store.turn(tid), store.session(session["id"])
            assert result["status"] == "committed", result["error"]
            reply = current["messages"][-1]
            assert (
                reply["raw"]
                == reply["model"]
                == reply["display"]
                == replay(store, tid)
                == first + "\n\n" + last
            )
            assert reply["auxiliary"] == [{"kind": "thinking", "text": "创作安排"}]
            assert "⟦" in json.dumps(sent[0]["tools"], ensure_ascii=False)
            assert len(retry) == 2
            for request in [*sent[2:], *retry]:
                messages = request["messages"]
                history = json.dumps(messages, ensure_ascii=False)
                assert [m["content"] for m in messages].count(first) == 1
                assert encoded_first not in history and broken not in history
            assert any("第 2 个码点片段内第 2 个码点" in m.get("content", "") for m in retry[0]["messages"])
            for items in (
                turn_items(store, session["id"], tid),
                message_items(store, current["id"], [reply["id"]])[reply["id"]],
            ):
                assert [i["details"]["content"] for i in items if i.get("is_story")] == [first, last]

            doc = store.settings_document()
            doc.shared.unicode_story_enabled = False
            store.save_settings(doc)
            assert store.session(session["id"])["unicode_story"]
            _, sent = connect(store, service, *story_turn("下一轮明文"))
            following = submit(service, current, operation_id="after-encoding")
            await service.story.tasks[following]
            result = store.turn(following)
            assert result["status"] == "committed", result["error"]
            assert "⟦" not in json.dumps(sent[0]["tools"], ensure_ascii=False)
            history = json.dumps(sent[0]["messages"], ensure_ascii=False)
            assert history.count(last) == 1 and encoded_first not in history and broken not in history
        finally:
            await service.close()


async def test_prefix_debug_observes_tool_continuation_and_survives_provider_recreation(
    tmp_path, monkeypatch
):
    store, service, session = game(tmp_path, "chat_completions")
    settings = store.settings()
    settings.debug_story_prefix = True
    store.save_settings(settings)
    first = WireStream(*tool_events())
    connect(store, service, first, *story_turn("本轮正文"))
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "committed", store.turn(tid)["error"]
        reports = [event["payload"] for event in store.events(tid) if event["kind"] == "story_prefix_debug"]
        assert len(reports) == 4 and reports[0]["parameters"] == []
        parameters = {item["parameter"]: item for item in reports[1]["parameters"]}
        assert parameters["tools"]["status"] == "identical"
        assert parameters["messages"]["common_prefix_bytes"] > 100
        assert len(service.story.prefix_debug.requests) == 2
        session = store.session(session["id"])
        connect(store, service, *story_turn("下一轮正文"))
        next_tid = submit(service, session, operation_id="next-prefix-request")
        await service.story.tasks[next_tid]
        assert store.turn(next_tid)["status"] == "committed", store.turn(next_tid)["error"]
        report = next(e["payload"] for e in store.events(next_tid) if e["kind"] == "story_prefix_debug")
        assert report["parameters"] and "#4 → #5" in report["message"]
        assert len(service.story.prefix_debug.requests) == 2
        settings = store.settings()
        settings.debug_story_prefix = False
        store.save_settings(settings)
        session = store.session(session["id"])
        # Report delivery may still observe dispatches with prefix debugging off.
        monkeypatch.setattr(service.story.prefix_debug, "record", lambda _: pytest.fail("debug disabled"))
        connect(store, service, *story_turn("关闭后正文"))
        disabled = submit(service, session, operation_id="disabled-prefix-request")
        await service.story.tasks[disabled]
        assert store.turn(disabled)["status"] == "committed", store.turn(disabled)["error"]
        assert not service.story.prefix_debug.requests
        assert not any(e["kind"] == "story_prefix_debug" for e in store.events(disabled))
    finally:
        await service.close()
    assert not service.story.prefix_debug.requests


async def test_preview_is_visible_before_completion_and_commit_is_atomic(tmp_path):
    store, service, session = game(tmp_path, "chat_completions")
    gate = Gate()
    usage = {"usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}}
    stream = WireStream(delta("尚未完成的"), terminal(), gate, delta("正文。"), usage)
    provider, bodies = connect(store, service, opening(), stream, WireStream(terminal()))
    try:
        tid = submit(service, session)
        await asyncio.wait_for(gate.reached.wait(), 5)
        assert store.turn(tid)["status"] == "running"
        assert store.turn(tid)["draft"] == replay(store, tid) == "尚未完成的"
        assert store.session(session["id"])["head"] == session["head"]
        assert not any(
            item["message"].get("_story_received") for item in store.story_progress(tid)["new_trace"]
        )
        gate.release.set()
        await service.story.tasks[tid]
        result, current = store.turn(tid), store.session(session["id"])
        assert result["status"] == "committed", result["error"]
        assert result["draft"] == replay(store, tid) == "尚未完成的正文。"
        assert current["messages"][-1]["raw"] == result["draft"]
        assert len(current["messages"]) == len(session["messages"]) + 2
        assert len(bodies) == len(provider.usage_history) == 3
        assistants = [m for m in bodies[-1]["messages"] if m["role"] == "assistant"]
        assert assistants[-2]["tool_calls"][0]["function"]["name"] == "begin_story"
        assert assistants[-1]["content"] == result["draft"] and "tool_calls" not in assistants[-1]
        assert provider.usage_history[1]["total_tokens"] == 16
        assert stream.closed and provider.http.is_closed
        with pytest.raises(Conflict):
            store.write_turn_draft(tid, "过期回调")
        assert replay(store, tid) == result["draft"]
    finally:
        await service.close()


@pytest.mark.parametrize(
    "tail",
    [
        [],
        [httpx.ReadError("fixture disconnect")],
        [{"error": {"message": "fixture upstream error"}}],
        [b"data: {broken\n\n"],
        [terminal("length")],
    ],
    ids=["eof", "read_error", "error_event", "invalid_json", "length"],
)
async def test_interface_failure_never_commits_partial_text_or_tools(tmp_path, tail):
    store, service, session = game(tmp_path, "chat_completions")
    stream = WireStream(delta("未完成片段"), *tail)
    provider, bodies = connect(store, service, opening(), stream)
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        result, current = store.turn(tid), store.session(session["id"])
        assert result["status"] == "error", result
        assert result["pending"] is None
        assert result["draft"] == replay(store, tid) == ""
        assert current["head"] == session["head"] and current["snapshot"] == session["snapshot"]
        assert len(bodies) == 2  # No silent retry of a paid, partially received request.
        assert [e["payload"]["name"] for e in store.events(tid) if e["kind"] == "story_tool_started"] == [
            "begin_story"
        ]
        assert stream.closed and provider.http.is_closed
    finally:
        await service.close()


async def test_cancelled_preview_and_resume_after_restart_do_not_replay_partial_output(tmp_path):
    store, service, session = game(tmp_path, "chat_completions")
    gate = Gate()
    stream = WireStream(delta("取消前的残片"), delta("待合并的尾部"), gate)
    provider, _ = connect(store, service, opening(), stream)
    tid = submit(service, session)
    try:
        await asyncio.wait_for(gate.reached.wait(), 5)
        assert replay(store, tid).startswith("取消前的残片")
        await service.story.cancel(tid)
        assert store.turn(tid)["status"] == "cancelled"
        assert store.turn(tid)["draft"] == replay(store, tid) == ""
        assert store.story_progress(tid)["awaiting_story"]
        assert stream.closed and provider.http.is_closed
        assert [e["payload"]["name"] for e in store.events(tid) if e["kind"] == "story_tool_started"] == [
            "begin_story"
        ]
    finally:
        await service.close()
    # Reopen the interrupted turn as schema 45 stored it. Its request preview
    # must survive the upgrade without sitting on the row updated by every delta.
    preview = store.turn(tid)["preview"]
    assert preview and "preview" not in store.turn(tid, reader=True)
    with store.connection() as db:
        db.execute("ALTER TABLE turns ADD COLUMN preview TEXT")
        db.execute("UPDATE turns SET preview=(SELECT payload FROM turn_previews WHERE turn=turns.id)")
        db.execute("DROP TABLE turn_previews")
        db.execute("UPDATE meta SET value='45' WHERE key='schema_version'")
    reopened = Store(tmp_path)
    assert reopened.turn(tid)["preview"] == preview
    with reopened.connection() as db:
        assert "preview" not in {row["name"] for row in db.execute("PRAGMA table_info(turns)")}
    resumed_service = runtime(reopened)
    complete = WireStream(delta("重新"), delta("生成的"), delta("完整"), delta("正文"), terminal())
    _, sent = connect(reopened, resumed_service, complete, WireStream(terminal()))
    try:
        resumed = submit(resumed_service, session, operation_id="resumed", resume_turn_id=tid)
        await resumed_service.story.tasks[resumed]
        assert reopened.turn(resumed)["status"] == "committed"
        assert "取消前的残片" not in json.dumps(sent, ensure_ascii=False)
        assert len(sent) == 2 and "已开写第 1 段" in str(sent[0]["messages"])
        assert reopened.session(session["id"])["messages"][-1]["raw"] == "重新生成的完整正文"
        assert replay(reopened, resumed) == "重新生成的完整正文"
        chunks = [e["payload"]["text"] for e in reopened.events(resumed) if e["kind"] == "text"]
        assert chunks == ["重新", "生成的完整正文"]
    finally:
        await resumed_service.close()


async def test_story_and_tools_keep_running_until_native_end(tmp_path):
    store, service, session = game(tmp_path, "chat_completions")
    tool_gate, next_gate, final_gate = Gate(), Gate(), Gate()
    first = WireStream(
        *tool_events()[:1],
        tool_gate,
        *tool_events()[1:],
        {"usage": {"prompt_tokens": 120}},
    )
    second = WireStream(
        next_gate, *tool_events("read_history", {"ref": "H3"}), {"usage": {"prompt_tokens": 152}}
    )
    _, sent = connect(
        store,
        service,
        opening(),
        WireStream(*story_events("唯一正文")),
        first,
        second,
        WireStream(final_gate, terminal()),
    )

    def context_events(tid, after=0):
        return [e for e in store.events(tid, after, reader=True) if "context_input" in e["payload"]]

    try:
        tid = submit(service, session)
        await asyncio.wait_for(tool_gate.reached.wait(), 5)
        assert store.turn(tid)["draft"] == "唯一正文"
        assert len(context_events(tid)) == 2
        assert store.story_progress(tid)["story"]["content"] == "唯一正文"
        tool_gate.release.set()
        await asyncio.wait_for(next_gate.reached.wait(), 5)
        [first_sample] = context_events(tid)[2:]
        assert first_sample["payload"] == {
            "context_input": {
                "request_number": 3,
                "tokens": 120,
                "context_limit": store.settings().context_tokens,
                "input_scope": "request",
                "delta": None,
            }
        }
        assert store.turn(tid)["draft"] == replay(store, tid) == "唯一正文"
        assert any(
            e["kind"] == "story_tool" and e["payload"].get("name") == "begin_story" for e in store.events(tid)
        )
        assert store.session(session["id"])["snapshot"] == session["snapshot"]
        assert current_text(store.story_progress(tid)["snapshot"]["story"]) == "已确认的工具进度"
        next_gate.release.set()
        await asyncio.wait_for(final_gate.reached.wait(), 5)
        [second_sample] = context_events(tid, first_sample["seq"])
        assert second_sample["payload"]["context_input"] == {
            **first_sample["payload"]["context_input"],
            "request_number": 4,
            "tokens": 152,
            "delta": 32,
        }
        final_gate.release.set()
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "committed", store.turn(tid)["error"]
        assert store.turn(tid)["draft"] == replay(store, tid) == "唯一正文"
        assert store.session(session["id"])["messages"][-1]["raw"] == "唯一正文"
        assert any(m["role"] == "tool" for m in sent[1]["messages"])
        assert len(sent) == 5
        [final_sample] = context_events(tid, second_sample["seq"])
        assert final_sample["payload"]["context_input"] == {
            **first_sample["payload"]["context_input"],
            "request_number": 5,
            "tokens": None,
        }
        work = store.work_events(session["id"], tid)["items"]
        assert [row["description"] for row in work if row["kind"] == "usage"] == [
            "第 1 次请求 · 暂无实测",
            "第 2 次请求 · 暂无实测",
            "第 3 次请求 · 实测输入 120 tokens",
            "第 4 次请求 · 实测输入 152 tokens（较上次 +32）",
            "第 5 次请求 · 暂无实测",
        ]
        assert [e["payload"]["name"] for e in store.events(tid) if e["kind"] == "story_tool"] == [
            "begin_story",
            "write_handoff",
            "read_history",
        ]
    finally:
        await service.close()


async def test_cancel_during_cache_retry_measurement_keeps_billed_requests_once(tmp_path, monkeypatch):
    import threading

    store, service, session = game(tmp_path, "chat_completions")
    provider, sent = connect(
        store,
        service,
        WireStream(*tool_events(), {"usage": {"prompt_tokens": 120}}),
        httpx.Response(400, json={"error": {"message": "unsupported cache_control"}}),
        WireStream(*story_events("未提交"), {"usage": {"prompt_tokens": 152}}),
    )
    provider.settings.cache.mode = "runtime"
    provider.settings.cache.preset = "custom"
    monkeypatch.setattr("tavern.scripting.model_transport.DISABLED", {})
    finish = ContextMeter.finish
    loop = asyncio.get_running_loop()
    loop_thread, event = threading.get_ident(), store.event

    def observed(tid, kind, payload, **kwargs):
        assert threading.get_ident() != loop_thread
        return event(tid, kind, payload, **kwargs)

    monkeypatch.setattr(store, "event", observed)

    def cancel_during_finish(meter, current, lane, sequence, usage, response):
        if sequence == 3:
            loop.call_soon_threadsafe(service.story.tasks[tid].cancel)
        return finish(meter, current, lane, sequence, usage, response)

    monkeypatch.setattr(ContextMeter, "finish", cancel_during_finish)
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert len(sent) == 3
        assert store.turn_status(tid) == "cancelled"
        assert store.session(session["id"])["head"] == session["head"]
        usages = [e["payload"] for e in store.events(tid) if e["kind"] == "usage"]
        assert [item["usage"]["raw_usage"]["prompt_tokens"] for item in usages] == [120, 152]
        assert [
            (sample["request_number"], sample["tokens"], sample["delta"])
            for item in usages
            if (sample := item.get("context_input"))
        ] == [(1, 120, None), (3, 152, None)]
    finally:
        await service.close()


async def test_preview_matches_the_effort_used_to_send_the_story(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    store, service = app.state.store, app.state.service
    service.story.runtime = ScriptHost()
    document = store.settings_document()
    document.story.model.model = "fixture"
    document.story.model.reasoning_effort = "high"
    document.story.tools.auto_retrieval = False
    document.shared.providers[0].api_key = "fixture"
    document.shared.model_request_mode = "non_stream"
    store.save_settings(document)
    card = store.import_card(b'{"name":"fixture","first_mes":"Opening"}')
    session = store.new_session(SessionCreate(card_id=card["id"]))

    steps = iter(range(3))

    def reply(request):
        assert json.loads(request.content)["reasoning_effort"] == "low"
        return httpx.Response(
            200, json={**story_reply("chat_completions", next(steps)), "usage": {"prompt_tokens": 100}}
        )

    async def provider(settings, capture, *, request_context):
        return ModelTransport(
            settings,
            settings.api_key,
            capture,
            request_context=request_context,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(reply)),
        )

    monkeypatch.setattr("tavern.story.agent.make_provider", provider)
    try:
        tid = submit(service, session, reasoning_effort="low")
        await service.story.tasks[tid]
        assert store.turn_status(tid) == "committed", store.turn(tid)["error"]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            url = f"/api/sessions/{session['id']}/preview?stats_only=true"
            selected = (await client.post(url, json={"reasoning_effort": "low"})).json()
            inherited = (await client.post(url, json={})).json()
            assert selected["context_usage"]["tokens"] == 100
            assert inherited["context_usage"]["unavailable_reason"] == "source_changed"
    finally:
        await service.close()


async def test_missing_work_stops_and_explicit_resume_keeps_story(tmp_path):
    store, service, session = game(tmp_path, "chat_completions")
    _, sent = connect(
        store,
        service,
        *story_turn("尚未更新变量的正文"),
    )
    try:
        tid = submit(service, session, update_variables=True)
        await service.story.tasks[tid]
        assert store.turn(tid)["draft"] == replay(store, tid) == "尚未更新变量的正文"
        assert len(sent) == 3
        assert store.turn(tid)["status"] == "error"
        assert "patch_state" in store.turn(tid)["error"]
        assert store.session(session["id"])["head"] == session["head"]
        model = Model(("patch_state", {"operations": [], "comment": "本轮变量无变化"}), "")
        service.story.provider_factory = lambda: model
        resumed = submit(
            service, session, operation_id="resume-work", resume_turn_id=tid, update_variables=True
        )
        await service.story.tasks[resumed]
        assert store.turn(resumed)["status"] == "committed", store.turn(resumed)["error"]
        assert len(model.requests) == 2
        assert store.session(session["id"])["messages"][-1]["raw"] == "尚未更新变量的正文"
    finally:
        await service.close()


async def test_responses_only_preview_final_prose_and_replace_with_authoritative_text(tmp_path):
    store, service, session = game(tmp_path, "responses")
    response = native_reply("responses", text="完整权威正文")
    final = response["output"][0]
    final["phase"] = "final_answer"
    note = {
        **final,
        "id": "note",
        "phase": "commentary",
        "content": [{"type": "output_text", "text": "过程备注"}],
    }
    response["output"].insert(0, note)
    stream = WireStream(
        {"type": "response.output_item.added", "output_index": 0, "item": note},
        {"type": "response.output_text.delta", "output_index": 0, "delta": "过程备注"},
        {"type": "response.output_item.added", "output_index": 1, "item": {**final, "content": []}},
        {"type": "response.output_text.delta", "output_index": 1, "delta": "临时显示"},
        {"type": "response.completed", "response": response},
    )
    connect(
        store,
        service,
        WireStream({"type": "response.completed", "response": story_reply("responses", 0)}),
        stream,
        WireStream({"type": "response.completed", "response": native_reply("responses", text="收尾完成。")}),
        api="responses",
    )
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "committed", store.turn(tid)["error"]
        drafts = [e["payload"]["text"] for e in store.events(tid) if e["kind"] in ("text", "text_reset")]
        assert "临时显示" in drafts and all("过程备注" not in part for part in drafts)
        assert store.turn(tid)["draft"] == replay(store, tid) == "完整权威正文"
    finally:
        await service.close()


async def test_direct_delivery_previews_only_its_input_and_replays_one_native_pair(tmp_path):
    gate = Gate()
    text = "风起了。\n\n**下雨了。**\n"
    call = direct_call(text)
    note = {**completed("过程记录")["output"][0], "phase": "commentary"}
    reason = {"type": "reasoning", "id": "r1", "encrypted_content": "opaque"}
    stream = WireStream(
        {"type": "response.output_item.done", "output_index": 0, "item": note},
        {"type": "response.output_text.delta", "output_index": 0, "delta": "过程记录"},
        {"type": "response.output_item.done", "output_index": 1, "item": reason},
        {
            "type": "response.output_item.added",
            "output_index": 2,
            "item": {**call, "status": "in_progress", "input": ""},
        },
        {
            "type": "response.custom_tool_call_input.delta",
            "output_index": 2,
            "item_id": call["id"],
            "delta": "临时正文",
        },
        gate,
        {"type": "response.output_item.done", "output_index": 2, "item": call},
        {"type": "response.completed", "response": completed("")},
    )
    store, service, session, sent = direct_game(tmp_path, stream, completed("完成"))
    try:
        tid = submit(service, session)
        await asyncio.wait_for(gate.reached.wait(), 5)
        assert replay(store, tid) == "临时正文" and store.session(session["id"])["head"] == session["head"]
        gate.release.set()
        await service.story.tasks[tid]
        result = store.turn(tid)
        assert result["status"] == "committed", result["error"]
        current = store.session(session["id"])
        assert current["messages"][-1]["raw"] == replay(store, tid) == text
        assert len(sent) == 2 and "begin_story" not in str(sent[0])
        tail = sent[1]["input"][len(sent[0]["input"]) :]
        assert tail[:3] == [note, reason, call]
        assert tail[3]["type"] == "custom_tool_call_output" and tail[3]["call_id"] == call["call_id"]
        assert sum("已接收 1/3" in str(i) for i in tail) == 1
        assert not any(i.get("content") == text for i in tail)
        items = message_items(store, session["id"], [current["head"]])[current["head"]]
        assert sum(bool(i.get("is_story")) for i in items) == 1
    finally:
        gate.release.set()
        await service.close()


async def test_native_dice_resume_as_json_preserves_the_published_rolls(tmp_path, monkeypatch):
    from tavern.scripting.calculation import roll_dice

    call = {**direct_call("潜行: 2d1kh1+3\r\n警觉：1d1+2\n8d1>=1+1d1\n"), "name": "roll_dice"}
    store, service, session, sent = direct_game(
        tmp_path,
        {**completed(""), "output": [call]},
        completed("", [("begin_story", {})]),
        completed("骰点已定。"),
        completed("完成"),
    )
    published = []
    draws = []
    event = store.event

    async def draw(checks):
        draws.append(checks)
        return await roll_dice(checks)

    def disconnect(tid, kind, payload, **kwargs):
        result = event(tid, kind, payload, **kwargs)
        if kind == "story_tool" and payload["name"] == "roll_dice":
            published.append(payload["result"])
            raise ConnectionError("cut after publication")
        return result

    monkeypatch.setattr("tavern.story.tools.roll_dice", draw)
    monkeypatch.setattr(store, "event", disconnect)
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "error" and replay(store, tid) == ""
        spec = next(t for t in sent[0]["tools"][0]["tools"] if t["name"] == "roll_dice")
        assert spec["type"] == "custom" and spec["format"]["syntax"] == "regex"
        rolls = published[0]["data"]["rolls"]
        assert [(r["label"], r["total"]) for r in rolls] == [("潜行", 4), ("警觉", 3), ("", 9)]
        assert sum(d.get("dropped", False) for d in rolls[0]["pools"][0]["dice"]) == 1
        summary = "潜行 4 · 警觉 3 · 8d1>=1+1d1 9"
        assert turn_items(store, session["id"], tid, summary=True)[0]["summary"] == summary

        doc = store.settings_document()
        doc.shared.openai_text_tools = False
        store.save_settings(doc)
        resumed = submit(service, session, operation_id="resume", resume_turn_id=tid)
        await service.story.tasks[resumed]
        assert store.turn(resumed)["status"] == "committed", store.turn(resumed)["error"]
        assert len(draws) == len(published) == 1
        exchange = [i for i in sent[1]["input"] if i.get("call_id") == call["call_id"]]
        assert [i["type"] for i in exchange] == ["function_call", "function_call_output"]
        checks = json.loads(exchange[0]["arguments"])["checks"]
        assert checks[0] == {"label": "潜行", "formula": " 2d1kh1+3"}
        assert json.loads(exchange[1]["output"]) == published[0]
        head = store.session(session["id"])["head"]
        assert message_items(store, session["id"], [head])[head][0]["summary"] == summary
    finally:
        await service.close()


async def test_direct_mixed_batch_never_executes_and_resume_can_use_staged_delivery(tmp_path):
    first = {**completed(""), "output": [direct_call("先前的正文。🌙")]}
    mixed = completed("", [("write_note", {"key": "x", "kind": "plan", "content": "不应执行"})])
    mixed["output"].insert(0, direct_call("不要采纳", 1))
    store, service, session, sent = direct_game(
        tmp_path,
        first,
        mixed,
        completed("", [("begin_story", {})]),
        completed("新的第二段。"),
        completed("完成"),
    )
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        failed = store.turn(tid)
        assert failed["status"] == "error" and "单独交付" in failed["error"]
        assert failed["draft"] == "先前的正文。🌙"
        assert "不要采纳" not in str(store.story_progress(tid)["new_trace"])
        doc = store.settings_document()
        doc.shared.openai_text_tools = False
        store.save_settings(doc)
        resumed = submit(service, session, operation_id="resume", resume_turn_id=tid)
        await service.story.tasks[resumed]
        assert store.turn(resumed)["status"] == "committed", store.turn(resumed)["error"]
        current = store.session(session["id"])
        assert current["messages"][-1]["raw"] == "先前的正文。🌙\n\n新的第二段。"
        assert current["messages"][-1]["story_segments"]["raw"] == [8]
        assert not current["snapshot"]["story"]["notes"]
        assert "write_story" not in str(sent[2]) and "不应执行" not in str(sent[2])
        assert sum(i.get("content") == "先前的正文。🌙" for i in sent[2]["input"]) == 1
    finally:
        await service.close()


async def test_pending_opening_keeps_staged_delivery_when_experiment_is_enabled(tmp_path):
    store, service, session, sent = direct_game(
        tmp_path,
        completed("", [("begin_story", {})]),
        WireStream(httpx.ReadError("cut")),
        completed("已开写的正文。"),
        completed("完成"),
        enabled=False,
    )
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.story_progress(tid)["awaiting_story"]
        doc = store.settings_document()
        doc.shared.openai_text_tools = True
        store.save_settings(doc)
        resumed = submit(service, session, operation_id="resume", resume_turn_id=tid)
        await service.story.tasks[resumed]
        assert store.turn(resumed)["status"] == "committed", store.turn(resumed)["error"]
        assert "write_story" not in str(sent[2]) and "begin_story" in str(sent[2])
        assert store.session(session["id"])["messages"][-1]["raw"] == "已开写的正文。"
    finally:
        await service.close()


async def test_staged_final_end_signal_beside_commentary_keeps_the_open_segment_for_resume(tmp_path):
    note = {**completed("误发到过程备注的段落。")["output"][0], "phase": "commentary", "id": "note"}
    final = {**completed("完成")["output"][0], "phase": "final_answer"}
    encoded = {**completed(" ⟦5B8C 6210⟧\n")["output"][0], "phase": "final_answer"}
    store, service, session, sent = direct_game(
        tmp_path,
        completed("", [("begin_story", {})]),
        {**completed(""), "output": [note, final]},
        {**completed(""), "output": [note, encoded]},
        # A legitimate standalone two-character segment must still work.
        {**completed(""), "output": [final]},
        completed("完成"),
        enabled=False,
        unicode_story=True,
    )
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        first = store.turn(tid)
        assert len(sent) == 2 and "final_answer" in str(sent[1]["input"])
        assert first["status"] == "error" and "收尾词" in first["error"]
        assert replay(store, tid) == "" and store.story_progress(tid)["awaiting_story"]
        assert store.session(session["id"])["head"] == session["head"]
        retry = submit(service, session, operation_id="retry", resume_turn_id=tid)
        await service.story.tasks[retry]
        assert store.turn(retry)["status"] == "error" and "收尾词" in store.turn(retry)["error"]
        assert replay(store, retry) == "" and store.story_progress(retry)["awaiting_story"]
        assert store.session(session["id"])["head"] == session["head"]
        resumed = submit(service, session, operation_id="resume", resume_turn_id=retry)
        await service.story.tasks[resumed]
        assert store.turn(resumed)["status"] == "committed", store.turn(resumed)["error"]
        assert len(sent) == 5 and all("误发到过程备注的段落" not in str(r["input"]) for r in sent[2:])
        assert sum(i.get("name") == "begin_story" for i in sent[-1]["input"]) == 1
        assert store.session(session["id"])["messages"][-1]["raw"] == "完成"
    finally:
        await service.close()


async def test_direct_unicode_rejects_broken_segment_and_replays_only_decoded_text(tmp_path):
    bad = {**completed(""), "output": [direct_call("不完整⟦D800⟧")]}
    good = {**completed(""), "output": [direct_call("雨夜⟦1F319⟧")]}
    store, service, session, sent = direct_game(tmp_path, bad, good, completed("完成"), unicode_story=True)
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "error" and replay(store, tid) == ""
        resumed = submit(service, session, operation_id="resume", resume_turn_id=tid)
        await service.story.tasks[resumed]
        assert store.turn(resumed)["status"] == "committed", store.turn(resumed)["error"]
        assert replay(store, resumed) == "雨夜🌙"
        assert not any(
            i.get("type") in ("custom_tool_call", "custom_tool_call_output") for i in sent[-1]["input"]
        )
        assert sum(i.get("content") == "雨夜🌙" for i in sent[-1]["input"]) == 1
    finally:
        await service.close()


async def test_interrupted_direct_input_is_provisional_and_three_accepted_segments_keep_one_identity(
    tmp_path,
):
    first, second, last = ("雨。", "风。", "晴。")
    call = direct_call("", 1)
    broken = WireStream(
        {"type": "response.output_item.added", "output_index": 0, "item": {**call, "status": "in_progress"}},
        {
            "type": "response.custom_tool_call_input.delta",
            "output_index": 0,
            "item_id": call["id"],
            "delta": "被中断的第二段",
        },
        httpx.ReadError("lost connection"),
    )
    store, service, session, sent = direct_game(
        tmp_path,
        {**completed(""), "output": [direct_call(first)]},
        broken,
        {**completed(""), "output": [direct_call(second, 1)]},
        {**completed(""), "output": [direct_call(last, 2)]},
        completed("完成"),
    )
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "error" and replay(store, tid) == first
        assert any("被中断" in event["payload"].get("text", "") for event in store.events(tid))
        progress = store.story_progress(tid)
        assert "被中断" not in str(progress["continuation"])
        resumed = submit(service, session, operation_id="resume", resume_turn_id=tid)
        await service.story.tasks[resumed]
        assert store.turn(resumed)["status"] == "committed", store.turn(resumed)["error"]
        msg = store.session(session["id"])["messages"][-1]
        assert msg["id"] == progress["output_id"] and msg["story_segments"]["raw"] == [2, 6]
        assert msg["raw"] == replay(store, resumed) == "\n\n".join((first, second, last))
        assert [i["input"] for i in sent[-1]["input"] if i.get("name") == "write_story"] == [
            first,
            second,
            last,
        ]
        assert "已接收 3/3" in str(sent[-1]["input"])
    finally:
        await service.close()


@pytest.mark.parametrize("accept", [False, True])
async def test_final_script_processing_and_review_still_gate_persistence(tmp_path, accept):
    store, service, session = game(tmp_path, "chat_completions")
    session = store.update_session(session["id"], session["revision"], policy="review")

    class ProcessingScript(Script):
        async def call(self, method, *args):
            result = await super().call(method, *args)
            if method == "process":
                result["state"] = {"stat_data": {"energy": 4}}
                result["text"] = "脚本处理后的正文"
            return result

    class ProcessingHost(ScriptHost):
        async def open(self, document, history, snapshot, *args, **kwargs):
            return ProcessingScript(history, snapshot)

    service.story.runtime = ProcessingHost()
    _, requests = connect(
        store,
        service,
        opening(),
        WireStream(*story_events("模型原始正文第一段")),
        *story_turn("模型原始正文第二段"),
    )
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "awaiting_review", store.turn(tid)["error"]
        assert len(requests) == 5
        assert store.turn(tid)["draft"] == replay(store, tid) == "脚本处理后的正文"
        assert store.turn(tid)["draft_breaks"] == []
        assert store.session(session["id"])["snapshot"] == session["snapshot"]
        service.store.review_turn(tid, accept)
        result, current = store.turn(tid), store.session(session["id"])
        if accept:
            assert result["status"] == "committed"
            assert current["messages"][-1]["raw"] == "脚本处理后的正文"
            assert current["messages"][-1]["story_segments"] == {"raw": [], "display": []}
            assert current["snapshot"]["state"]["stat_data"]["energy"] == 4
        else:
            assert result["status"] == "cancelled" and not result["resumable"]
            assert result["draft"] == replay(store, tid) == ""
            assert current["head"] == session["head"] and current["snapshot"] == session["snapshot"]
    finally:
        await service.close()


async def test_failed_preview_restore_closes_model_without_masking_error(tmp_path, monkeypatch):
    store, service, session = game(tmp_path, "chat_completions")
    accepted = "已接收的正文"
    first = WireStream(*story_events(accepted))
    second = WireStream(delta("后续残片"), RuntimeError("fixture model disconnected"))
    provider, _ = connect(store, service, opening(), first, opening(), second)
    write_draft = store.write_turn_draft

    def fail_restore(tid, text, *, replace=False, breaks=None):
        if replace and text == accepted:
            raise OSError("fixture preview write failed")
        return write_draft(tid, text, replace=replace, breaks=breaks)

    monkeypatch.setattr(store, "write_turn_draft", fail_restore)
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        result = store.turn(tid)
        assert result["status"] == "error"
        assert "fixture model disconnected" in result["error"]
        assert "fixture preview write failed" in result["error"]
        assert first.closed and second.closed and provider.http.is_closed
        assert store.story_progress(tid)["story"]["content"] == accepted
        assert store.session(session["id"])["head"] == session["head"]
    finally:
        await service.close()


@pytest.mark.parametrize("status,unreadable", [(401, False), (429, False), (503, True)])
async def test_http_errors_close_responses_without_retry_or_preview(tmp_path, status, unreadable):
    store, service, session = game(tmp_path, "chat_completions")
    stream = WireStream(httpx.ReadError("error body interrupted") if unreadable else b'{"error":"fixture"}')
    provider, bodies = connect(store, service, stream, status=status)
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        assert store.turn(tid)["status"] == "error"
        assert store.turn(tid)["draft"] == replay(store, tid) == ""
        assert len(bodies) == 1
        assert stream.closed and provider.http.is_closed
        assert store.session(session["id"])["head"] == session["head"]
    finally:
        await service.close()


@pytest.mark.parametrize("repeat_failure", [False, True])
async def test_script_failure_after_complete_stream_does_not_save_story(tmp_path, repeat_failure):
    store, service, session = game(tmp_path, "chat_completions")

    class BrokenScript(Script):
        async def call(self, method, *args):
            if method == "process":
                raise RuntimeError("fixture script failed")
            return await super().call(method, *args)

    class BrokenHost(ScriptHost):
        async def open(self, document, history, snapshot, *args, **kwargs):
            return BrokenScript(history, snapshot)

    service.story.runtime = BrokenHost()
    note = {"key": "本轮场景", "content": "正文中的场景", "kind": "fact", "sources": ["H3"]}
    _, requests = connect(
        store,
        service,
        WireStream(*tool_events("read_history", {"ref": "H999"})),
        opening(),
        WireStream(*story_events("模型完整正文")),
        WireStream(*tool_events("write_note", note)[:-1], terminal()),
    )
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        result = store.turn(tid)
        assert result["status"] == "error" and result["pending"] is None
        assert result["draft"] == replay(store, tid) == "模型完整正文"
        assert store.session(session["id"])["snapshot"] == session["snapshot"]
        progress = store.story_progress(tid)
        output_id = progress["output_id"]
        assert progress["model_completed"]
        if repeat_failure:
            tid = submit(service, session, operation_id="callback-retry", resume_turn_id=tid)
            await service.story.tasks[tid]
            assert store.turn(tid)["status"] == "error"
            progress = store.story_progress(tid)
            assert progress["story"]["content"] == "模型完整正文" and progress["model_completed"]
            assert progress["output_id"] == output_id
        service.story.runtime = ScriptHost()
        service.story.provider_factory = None
        settings = store.settings_document()
        settings.story.model.model = ""
        settings.shared.providers[0].api_key = ""
        store.save_settings(settings)
        resumed = submit(service, session, operation_id="callback-resume", resume_turn_id=tid)
        await service.story.tasks[resumed]
        assert store.turn(resumed)["status"] == "committed", store.turn(resumed)["error"]
        current = store.session(session["id"])
        assert current["messages"][-1]["raw"] == "模型完整正文"
        assert current["messages"][-1]["id"] == output_id
        assert current["snapshot"]["story"]["notes"][note["key"]]["sources"] == [{"message_id": output_id}]
        assert len(requests) == 4
    finally:
        await service.close()


async def test_terminal_tool_call_with_incomplete_arguments_is_never_executed(tmp_path):
    store, service, session = game(tmp_path, "chat_completions")
    connect(store, service, WireStream(delta("工具前的临时文字"), *tool_events()[:1], terminal("tool_calls")))
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        result = store.turn(tid)
        assert result["status"] == "error" and "JSON" in result["error"]
        assert result["draft"] == replay(store, tid) == ""
        assert store.story_progress(tid)["story"] is None
        assert not any(e["kind"] == "story_tool_started" for e in store.events(tid))
        assert store.session(session["id"])["snapshot"] == session["snapshot"]
    finally:
        await service.close()


async def test_empty_successful_stream_is_not_a_story_reply(tmp_path):
    store, service, session = game(tmp_path, "chat_completions")
    settings = store.settings()
    settings.story_config.max_steps = 1
    store.save_settings(settings)
    _, requests = connect(store, service, WireStream(terminal()))
    try:
        tid = submit(service, session)
        await service.story.tasks[tid]
        result = store.turn(tid)
        assert result["status"] == "error" and "begin_story" in result["error"]
        assert len(requests) == 1
        assert result["draft"] == ""
        assert store.session(session["id"])["head"] == session["head"]
    finally:
        await service.close()


async def test_total_deadline_stops_a_stream_that_keeps_running_after_stop_reason(tmp_path, monkeypatch):
    store, service, session = game(tmp_path, "chat_completions")
    gate = Gate()
    stream = WireStream(*story_events("尚未完整接收的正文"), gate)
    provider, requests = connect(store, service, opening(), stream)
    timeouts, original = [], asyncio.timeout

    def capture_timeout(seconds):
        timeout = original(seconds)
        if seconds is None:
            timeouts.append(timeout)
        return timeout

    monkeypatch.setattr(asyncio, "timeout", capture_timeout)
    try:
        tid = submit(service, session)
        await asyncio.wait_for(gate.reached.wait(), 5)
        # No real sleep: advance the existing turn's deadline to this loop tick.
        timeouts[0].reschedule(asyncio.get_running_loop().time())
        await service.story.tasks[tid]
        result = store.turn(tid)
        assert result["status"] == "error" and result["resumable"]
        assert len(requests) == 2 and stream.closed and provider.http.is_closed
        assert any(e["payload"].get("error_code") == "TIME_BUDGET_EXHAUSTED" for e in store.events(tid))
        assert store.story_progress(tid)["story"] is None
        assert store.session(session["id"])["head"] == session["head"]
        assert [e["payload"]["name"] for e in store.events(tid) if e["kind"] == "story_tool_started"] == [
            "begin_story"
        ]
    finally:
        await service.close()
