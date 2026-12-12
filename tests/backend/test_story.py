"""Behavioral tests for story generation, native tool calls, and branch recovery."""

import asyncio
import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace

import httpx2 as sdk_httpx
import pytest
from httpx import ASGITransport, AsyncClient

from tavern.application.api import create_app
from tavern.application.service import StoryService
from tavern.core.models import SessionCreate, TurnRequest
from tavern.core.provider import make_provider
from tavern.storage.legacy_story import OLD_STORY_KEY
from tavern.storage.store import Store, dump
from tavern.story.context import compile_window, load_trace
from tavern.story.handoff import render_text
from tavern.story.lore import RetrievalLane
from tavern.story.state import note_view
from tavern.story.tools import RESULT_FIELDS, AgentTools, result_field
from tests.support.model_transport import request_payload

LAST = "H_LAST"  # Model resolves it to the last committed H from the request's status line.


def handoff(text, *, through=LAST):
    """Chaptered handoff arguments: a chapter through ``through`` (None: none) and one current point."""
    chapters = (
        [
            {
                "op": "add",
                "through": through,
                "title": "此前经过",
                "points": [{"text": text, "refs": [through]}],
            }
        ]
        if through
        else []
    )
    return {"chapters": chapters, "current": [{"text": text, "refs": ["H1"]}]}


def current_text(state):
    """Joined current-handoff point texts of a story state."""
    return "\n".join(p["text"] for p in state["handoff"]["current"])


def written(history, text, refs=("H1",)):
    """A stored handoff whose current part is ``text`` citing ``refs`` (empty text: empty handoff)."""
    from tavern.story.handoff import HandoffWrite, apply_write

    empty = {"chapters": [], "current": [], "revision": 0}
    if not text:
        return empty
    return apply_write(
        empty, HandoffWrite.model_validate({"current": [{"text": text, "refs": list(refs)}]}), history
    )


def prepared(request_text, text):
    """Summarize the requested batch without computing or repeating H references."""
    chapters = (
        [{"op": "add", "title": "此前经过", "points": [{"text": text}]}]
        if re.search(r"覆盖到 H\d+", request_text)
        else []
    )
    return {"chapters": chapters, "current": [{"text": text}]}


def last_committed(messages):
    text = "\n".join(str(m.get("content", "")) for m in messages)
    found = re.findall(r"原始历史 H1(?:-H(\d+))?", text)
    return f"H{found[-1] or 1}" if found else "H1"


class Model:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.last_tool_calls = []
        self.last_completion = None
        self.closed = False

    async def chat_complete(self, messages, **kwargs):
        from tavern.scripting.native_response import ResponseCompletion

        self.requests.append(copy.deepcopy({"messages": messages, **kwargs}))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        self.last_tool_calls = []
        if isinstance(response, dict):
            response = copy.deepcopy(response)
            if (
                kwargs.get("_submit_story")
                and response.get("content")
                and not response.pop("commentary", False)
            ):
                response.setdefault("calls", []).insert(
                    0, ("submit_story", {"content": response.pop("content")})
                )
            self.last_tool_calls = [
                SimpleNamespace(id=f"call{len(self.requests)}-{i}", name=name, arguments=json.dumps(args))
                for i, (name, args) in enumerate(response.get("calls", []))
            ]
            finish = response.get("finish_reason", "tool_calls" if self.last_tool_calls else "stop")
            self.last_completion = ResponseCompletion("end" if finish == "stop" else "tools", finish)
            return SimpleNamespace(content=response.get("content", ""), usage={}, finish_reason=finish)
        if isinstance(response, tuple):
            name, args = response
            arguments = json.dumps(args, ensure_ascii=False).replace(LAST, last_committed(messages))
            self.last_tool_calls = [
                SimpleNamespace(id=f"call{len(self.requests)}", name=name, arguments=arguments)
            ]
            self.last_completion = ResponseCompletion("tools", "tool_calls")
            return SimpleNamespace(content="", usage={}, finish_reason="tool_calls")
        self.last_completion = ResponseCompletion("end", "stop")
        if response and kwargs.get("_submit_story"):
            self.last_tool_calls = [
                SimpleNamespace(
                    id=f"story{len(self.requests)}",
                    name="submit_story",
                    arguments=json.dumps({"content": response}),
                )
            ]
        return SimpleNamespace(
            content="" if self.last_tool_calls else response, usage={}, finish_reason="stop"
        )

    async def close(self):
        self.closed = True


def native_reply(api, calls=(), text="", marker=""):
    if api == "chat_completions":
        return {
            "model": "fixture",
            "choices": [
                {
                    "finish_reason": "tool_calls" if calls else "stop",
                    "message": {
                        "content": text,
                        "reasoning_content": marker,
                        "tool_calls": [
                            {
                                "id": cid,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                            for cid, name, args in calls
                        ],
                    },
                }
            ],
        }
    if api == "gemini":
        parts = [{"text": marker, "thought": True}] if marker else []
        parts += [{"functionCall": {"id": cid, "name": name, "args": args}} for cid, name, args in calls]
        if text:
            parts.append({"text": text})
        return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]}
    if api == "anthropic":
        content = [{"type": "thinking", "thinking": marker, "signature": marker}] if marker else []
        content += [{"type": "tool_use", "id": cid, "name": name, "input": args} for cid, name, args in calls]
        if text:
            content.append({"type": "text", "text": text})
        return {
            "id": "msg_fixture",
            "model": "fixture",
            "content": content,
            "stop_reason": "tool_use" if calls else "end_turn",
            "usage": {},
        }
    output = (
        [{"type": "reasoning", "id": "rs_" + marker, "summary": [], "encrypted_content": marker}]
        if marker
        else []
    )
    output += [
        {
            "type": "function_call",
            "id": "fc_" + cid,
            "call_id": cid,
            "name": name,
            "arguments": json.dumps(args),
        }
        for cid, name, args in calls
    ]
    if text:
        output.append(
            {
                "type": "message",
                "id": "msg_fixture",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        )
    return {"id": "resp_fixture", "model": "fixture", "output": output, "status": "completed", "usage": {}}


def story_reply(api, text="正文", *, calls=()):
    reply = native_reply(api, [("story", "submit_story", {"content": text}), *calls])
    if api == "chat_completions":
        reply["choices"][0]["finish_reason"] = "stop"
    elif api == "anthropic":
        reply["stop_reason"] = "end_turn"
    return reply


def tool_exchanges(trace):
    # The opt-in experimental text transport is not a business operation.
    protocol_ids = {
        call["id"]
        for item in trace
        for call in item["message"].get("tool_calls", [])
        if call["function"]["name"] in ("kemini_emit_story", "submit_story")
    }
    return [
        item
        for item in trace
        if any(call["id"] not in protocol_ids for call in item["message"].get("tool_calls", []))
        or (item["message"]["role"] == "tool" and item["message"].get("tool_call_id") not in protocol_ids)
    ]


def test_tool_result_field_options(story):
    store, _ = story
    owner = SimpleNamespace(settings=store.settings())
    tools = AgentTools(owner)
    rows = [{"ref": "H1", "role": "user", "text": "旧港的船只出发"}]
    assert tools.search(rows, "旧港", 5, include_preview=False)["matches"] == [{"ref": "H1", "role": "user"}]
    assert tools.search(rows, "旧港", 5)["matches"][0]["preview"] == "旧港的船只出发"
    assert result_field({}, "recall_lore", "include_ref") is False
    assert result_field({}, "recall_lore", "include_title") is True
    assert result_field({}, "search_history", "include_preview") is True
    assert result_field({}, "read_history", "include_metadata") is True
    assert (
        result_field(
            {"tool_result_options": {"recall_lore": {"include_ref": True}}}, "recall_lore", "include_ref"
        )
        is True
    )
    assert set(RESULT_FIELDS["recall_lore"]) == {"include_ref", "include_title"}


class Script:
    """Mechanical IO double; actual MVU/Chromium covered by the compatibility suite."""

    def __init__(self, history, snapshot):
        self.mirror = {
            "messages": copy.deepcopy(history),
            "state": copy.deepcopy(snapshot["state"]),
            "scopes": copy.deepcopy(snapshot["scopes"]),
        }

    async def call(self, method, *args):
        if method == "snapshot":
            return copy.deepcopy(self.mirror)
        if method == "transform":
            return args[0]
        if method == "update":
            self.mirror = copy.deepcopy(args[0])
            return None
        if method == "process":
            return {**self.mirror, "text": args[0]}
        raise AssertionError(method)

    async def close(self):
        pass


class ScriptHost:
    async def open(self, document, history, snapshot, *args, **kwargs):
        return Script(history, snapshot)

    async def close(self):
        pass


@pytest.fixture
def story(tmp_path):
    store = Store(tmp_path)
    card = store.import_card(Path("samples/雾港来信.json").read_bytes())
    settings = store.settings()
    settings.story_config.auto_retrieval = False
    settings.retrieval.channels = ["keyword"]
    store.save_settings(settings)
    session = store.new_session(SessionCreate(card_id=card["id"]))
    return store, session


def runtime(store):
    service = StoryService(store)
    service.story.runtime = ScriptHost()

    return service


def visual_spec():
    return {
        "root": "scene",
        "state": {"selection": "overview", "detail": "本地显示"},
        "elements": {
            "scene": {
                "type": "Scene",
                "props": {
                    "title": "冻结图形",
                    "height": 280,
                    "selection": {"$state": "/selection"},
                    "items": [
                        {"kind": "label", "x": 50, "y": 50, "text": "完整图形尾标", "anchor": "middle"}
                    ],
                },
                "children": [],
            }
        },
    }


def test_visual_lookup_projects_only_graphs_without_loading_session(story, monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    from tavern.story.visuals import message_visuals

    store, session = story
    spec = visual_spec()
    unrelated = "UNRELATED_TOOL_FULL_TEXT" * 4096

    def call(name, identity, arguments):
        return {"id": identity, "function": {"name": name, "arguments": arguments}}

    records = [
        {
            "role": "assistant",
            "tool_calls": [
                call("read_lore_entry", "lore", unrelated),
                call("submit_story", "before", json.dumps({"content": unrelated})),
                call("present_ui", "reused", json.dumps({"spec": spec})),
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "lore",
            "content": json.dumps({"ok": True, "data": {"text": unrelated}}),
        },
        {"role": "tool", "tool_call_id": "reused", "content": '{"ok":true}'},
        {"role": "tool", "tool_call_id": "before", "content": '{"ok":true}'},
        {"role": "assistant", "tool_calls": [call("read_history", "reused", unrelated)]},
        {"role": "tool", "tool_call_id": "reused", "content": json.dumps({"ok": True, "data": unrelated})},
        {"role": "assistant", "tool_calls": [call("present_ui", "reused", "invalid")]},
        {"role": "tool", "tool_call_id": "reused", "content": '{"ok":false}'},
        {"role": "tool", "tool_call_id": "reused", "content": '{"ok":true}'},
        {
            "role": "assistant",
            "tool_calls": [call("submit_story", "reused", json.dumps({"content": unrelated}))],
        },
        {"role": "tool", "tool_call_id": "reused", "content": '{"ok":true}'},
    ]
    with store.connection() as db:
        db.executemany(
            "INSERT INTO story_trace VALUES (?,?,?,?,?)",
            [
                (session["id"], session["head"], seq, "window", json.dumps(record))
                for seq, record in enumerate(records, 1)
            ],
        )
    connect = store.connection

    @contextmanager
    def projected_connection():
        with connect() as db:

            def row_factory(cursor, row):
                assert not any(
                    isinstance(value, str) and "UNRELATED_TOOL_FULL_TEXT" in value for value in row
                )
                return sqlite3.Row(cursor, row)

            db.row_factory = row_factory
            yield db

    def forbidden_session(*args, **kwargs):
        pytest.fail("visual lookup must not load a full session")

    monkeypatch.setattr(store, "connection", projected_connection)
    monkeypatch.setattr(store, "session", forbidden_session)
    assert message_visuals(store, session["id"], [session["head"]]) == {
        session["head"]: {"specs": [spec], "order": ["story", "visual", "story"]}
    }


async def test_visuals_are_opt_in_and_follow_atomic_reply_versions(story):
    """A graph must never escape a failed turn or attach to another reply/version."""
    from tavern.storage.store import NotFound
    from tavern.storage.transfer import ExportSelection, export_package, import_package, read_package
    from tavern.story.tools import tool_definitions
    from tavern.story.visuals import message_visuals, successful_specs, validate_spec

    store, session = story
    spec = visual_spec()
    validate_spec(spec)
    paired = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "reused", "function": {"name": "present_ui", "arguments": json.dumps({"spec": spec})}}
            ],
        },
        {"role": "tool", "tool_call_id": "reused", "content": '{"ok":true}'},
        {
            "role": "assistant",
            "tool_calls": [{"id": "reused", "function": {"name": "present_ui", "arguments": "invalid"}}],
        },
        {"role": "tool", "tool_call_id": "reused", "content": '{"ok":false}'},
    ]
    assert successful_specs(paired) == [spec]
    bad = copy.deepcopy(spec)
    bad["elements"]["scene"]["props"]["selection"] = {"$state": "/stat_data/hp"}
    with pytest.raises(ValueError, match="Invalid visual spec"):
        validate_spec(bad)
    bad = copy.deepcopy(spec)
    bad["elements"]["scene"]["props"]["items"][0]["onclick"] = "fetch('/api/settings')"
    with pytest.raises(ValueError, match="Invalid visual spec"):
        validate_spec(bad)
    with store.connection() as db:
        db.execute(f"ALTER TABLE sessions ADD COLUMN agent_mode TEXT NOT NULL DEFAULT '{OLD_STORY_KEY}'")
        db.execute("UPDATE meta SET value='19' WHERE key='schema_version'")
        db.execute("UPDATE sessions SET disabled_tools='[\"read_note\"]' WHERE id=?", (session["id"],))
    store = Store(store.root)
    session = store.session(session["id"])
    assert set(session["disabled_tools"]) == {"read_note", "present_ui"}
    assert list(store.root.glob("before-upgrade-schema19-*.sqlite3"))
    settings = store.session_settings(session).for_role("story")
    assert "present_ui" not in {d["function"]["name"] for d in tool_definitions(session, settings=settings)}
    with store.connection() as db:
        db.execute("UPDATE sessions SET disabled_tools='[\"read_note\"]' WHERE id=?", (session["id"],))
    store = Store(store.root)
    session = store.session(session["id"])
    assert session["disabled_tools"] == ["read_note"]  # Reopening never resets the user's opt-in.
    settings.kemini.enabled = True
    assert "present_ui" not in {d["function"]["name"] for d in tool_definitions(session, settings=settings)}
    service = runtime(store)
    try:
        model = Model(("present_ui", {"spec": spec}), RuntimeError("fixture interruption"))
        failed, unchanged = await turn(service, session, model, operation_id="visual-failed")
        assert failed["status"] == "error" and unchanged["head"] == session["head"]
        assert message_visuals(store, unchanged["id"], [unchanged["head"]])[unchanged["head"]]["specs"] == []
        assert "完整图形尾标" in json.dumps(model.requests[-1]["messages"], ensure_ascii=False)
        result, current = await turn(
            service,
            unchanged,
            Model({"content": "图形随正文保存。" * 20, "commentary": True}),
            resume_turn_id=failed["id"],
            operation_id="visual-resume",
        )
        assert result["status"] == "committed", result["error"]
        original = current["head"]
        assert message_visuals(store, current["id"], [original])[original] == {
            "specs": [spec],
            "order": ["visual", "story"],
        }
        fork = store.fork_session(current["id"], original, current["revision"])
        assert message_visuals(store, fork["id"], [fork["head"]])[fork["head"]]["specs"] == [spec]
        with pytest.raises(NotFound):
            message_visuals(store, fork["id"], [original])
        result, replacement = await turn(
            service, current, Model("这版没有图形。"), mode="regenerate", operation_id="visual-replace"
        )
        assert result["status"] == "committed", result["error"]
        assert (
            message_visuals(store, replacement["id"], [replacement["head"]])[replacement["head"]]["specs"]
            == []
        )
        restored = store.switch_message_version(
            current["id"], replacement["head"], original, replacement["revision"]
        )
        assert message_visuals(store, restored["id"], [original])[original]["specs"] == [spec]
        package, blobs = read_package(
            export_package(store, ExportSelection(settings=False, sessions=[restored["id"]])), store
        )
        imported = import_package(store, package, blobs)
        cloned = store.session(imported["sessions"][0])
        assert "present_ui" not in cloned["disabled_tools"]
        assert message_visuals(store, cloned["id"], [cloned["head"]])[cloned["head"]]["specs"] == [spec]
        broken = copy.deepcopy(package)
        for trace in broken["sessions"][0]["story_trace"]:
            for call in trace["payload"].get("tool_calls", []):
                if call["function"]["name"] == "present_ui":
                    call["function"]["arguments"] = json.dumps({"spec": bad})
        with pytest.raises(ValueError, match="Invalid visual spec"):
            import_package(store, broken, blobs)
    finally:
        await service.close()


async def turn(service, session, model, **kwargs):
    service.story.provider_factory = (lambda: model) if model is not None else None
    request = TurnRequest(
        text="我答应明天在钟楼见面。",
        operation_id=kwargs.pop("operation_id", f"test-{session['revision']}"),
        expected_revision=session["revision"],
        **kwargs,
    )
    result = service.story.submit(session["id"], request)
    await service.story.tasks[result["id"]]
    return service.store.turn(result["id"]), service.store.session(session["id"])


async def test_tools_handoff_rollover_and_recovery(story):
    store, session = story
    service = runtime(store)
    model = Model(
        ("read_history", {"ref": "H2"}),
        (
            "write_note",
            {"key": "约定/钟楼", "content": "玩家约定明天见面", "kind": "fact", "sources": ["H2"]},
        ),
        ("new_context", {"handoff": handoff("正在约定明天钟楼见面，保持温和叙事。"), "keep_recent": 0}),
        ("search_history", {"query": "我答应明天"}),
        "她点头应下，钟声从远处传来。",
    )
    try:
        result, current = await turn(service, session, model)
        assert result["status"] == "committed", result["error"]
        assert len(current["messages"]) == 3
        assert current["messages"][-1]["raw"] == "她点头应下，钟声从远处传来。"
        state = current["snapshot"]["story"]
        assert state["window"]["number"] == 2 and state["window"]["start"] == 1
        assert state["notes"]["约定/钟楼"]["sources"][0]["message_id"] == current["messages"][1]["id"]
        after_rollover = model.requests[3]["messages"]
        assert not any(m.get("tool_calls") for m in after_rollover)
        assert not any(m["role"] == "tool" for m in after_rollover)
        assert any("正在约定明天钟楼" in m.get("content", "") for m in after_rollover)
        assert any(m["role"] == "user" and "我答应明天" in m["content"] for m in after_rollover)
        assert any(m["role"] == "tool" and "H2" in m["content"] for m in model.requests[-1]["messages"])
        for request in model.requests:
            assert request["messages"][0]["content"] == store.settings().story_system_prompt
            assert request["messages"][1]["content"].startswith("# 剧情工具协议")
            assert request["messages"][2]["role"] == "system"
            assert request["messages"][2]["content"].startswith("本次上下文窗口上限为")
            assert (
                sum(m.get("content", "").startswith("本次上下文窗口上限为") for m in request["messages"]) == 1
            )
        with store.connection() as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM story_trace WHERE json_extract(payload,'$.role')='tool'"
                ).fetchone()[0]
                == 5  # Four maintenance results and one accepted story delivery.
            )
        follow = Model("第二天如约而至。")
        result2, _ = await turn(service, current, follow)
        assert result2["status"] == "committed", result2["error"]
        names = [
            c["function"]["name"] for m in follow.requests[0]["messages"] for c in m.get("tool_calls", [])
        ]
        assert "write_note" not in names  # old-window tools are retained in the trace, not replayed
        assert "search_history" in names  # current-window native tool exchange survives a turn
        assert model.closed and follow.closed
    finally:
        await service.close()


async def test_failure_and_cancellation_never_commit_draft_memory(story, monkeypatch):
    store, session = story
    service = runtime(store)
    try:
        result, current = await turn(
            service,
            session,
            Model(
                ("write_handoff", handoff("不应该提交的交接笔记", through=None)),
                RuntimeError("model disconnected"),
            ),
        )
        assert result["status"] == "error"
        assert current["revision"] == 0 and current["snapshot"] == session["snapshot"]
        with store.connection() as db:
            assert db.execute("SELECT count(*) FROM story_trace").fetchone()[0] == 0
        waiting = asyncio.Event()

        class WaitingModel(Model):
            async def chat_complete(self, *args, **kwargs):
                waiting.set()
                await asyncio.Event().wait()

        service.story.provider_factory = lambda: WaitingModel()
        queued = service.story.submit(
            session["id"], TurnRequest(text="继续", operation_id="cancel-queued", expected_revision=0)
        )
        await service.story.cancel(queued["id"])
        assert store.turn_status(queued["id"]) == "cancelled"
        assert [event["kind"] for event in store.events(queued["id"])] == ["cancelled"]

        async def fail_preparation(sid):
            raise RuntimeError("preparation failed")

        with monkeypatch.context() as patch:
            patch.setattr(service.story.novel, "cancel_invalidated", fail_preparation)
            failed = service.story.submit(
                session["id"], TurnRequest(text="继续", operation_id="preparation", expected_revision=0)
            )
            await service.story.tasks[failed["id"]]
            assert store.turn_status(failed["id"]) == "error"
            assert store.events(failed["id"])[0]["payload"]["message"] == "preparation failed"

        pending = service.story.submit(
            session["id"], TurnRequest(text="继续", operation_id="cancel", expected_revision=0)
        )
        await waiting.wait()
        await service.story.cancel(pending["id"])
        assert store.turn(pending["id"])["status"] == "cancelled"
        assert store.session(session["id"])["snapshot"] == session["snapshot"]
    finally:
        await service.close()


async def test_mvu_tool_schema_stays_stable_and_runtime_rejects_unrequested_call(story):
    store, session = story
    service = runtime(store)
    operations = [{"op": "add", "path": "/energy", "value": 2}]
    try:
        model = Model(("patch_state", {"operations": operations, "comment": "未获授权"}), "正文")
        result, current = await turn(service, session, model, update_variables=False)
        assert result["status"] == "committed", result["error"]
        assert current["snapshot"]["state"] == session["snapshot"]["state"]
        names = {tool["function"]["name"] for tool in model.requests[0]["extra_body"]["tools"]}
        assert "patch_state" in names
        result_text = next(m["content"] for m in model.requests[1]["messages"] if m["role"] == "tool")
        assert "本轮未要求更新" in result_text
        assert not any(
            m["content"].startswith("本轮须至少成功调用一次 patch_state")
            for m in model.requests[0]["messages"]
            if isinstance(m.get("content"), str)
        )

        required = Model(
            {"content": "先交付的正文", "calls": [("read_state", {})]},
            ("patch_state", {"operations": operations, "comment": "能量变化"}),
            "",
        )
        result, current = await turn(service, current, required, update_variables=True)
        assert result["status"] == "committed", result["error"]
        assert len(required.requests) == 3
        assert {tool["function"]["name"] for tool in required.requests[0]["extra_body"]["tools"]} == names
        messages = required.requests[0]["messages"]
        input_index = max(
            i for i, m in enumerate(messages) if m["role"] == "user" and "我答应明天" in m["content"]
        )
        assert any(
            m["content"].startswith("本轮须至少成功调用一次 patch_state") for m in messages[input_index + 1 :]
        )
        assert current["messages"][-1]["raw"] == "先交付的正文"

        repeated = Model(
            ("read_state", {}),
            ("patch_state", {"operations": operations, "comment": "首次更新"}),
            ("patch_state", {"operations": operations, "comment": "重复更新"}),
            "重复后的正文",
        )
        result, _ = await turn(service, current, repeated, update_variables=True)
        assert result["status"] == "committed", result["error"]
        returns = [
            json.loads(m["content"]) for m in repeated.requests[-1]["messages"] if m["role"] == "tool"
        ][-2:]
        assert returns[0]["data"]["saved_to_draft"] is True
        assert returns[1]["data"]["saved_to_draft"] is True
    finally:
        await service.close()


async def test_failed_model_request_resumes_complete_tool_exchanges_after_reopen(story):
    store, session = story
    service = runtime(store)
    try:
        failed, unchanged = await turn(
            service,
            session,
            Model(
                ("read_history", {"ref": "H2"}),
                ("write_note", {"key": "钟楼", "content": "明天赴约", "kind": "fact", "sources": ["H2"]}),
                RuntimeError("model disconnected"),
            ),
        )
        assert failed["status"] == "error"
        assert unchanged["revision"] == 0
        progress = store.story_progress(failed["id"])
        assert [item["message"]["role"] for item in tool_exchanges(progress["new_trace"])] == [
            "assistant",
            "tool",
            "assistant",
            "tool",
        ]
        assert progress["snapshot"]["story"]["notes"]["钟楼"]["content"] == "明天赴约"
    finally:
        await service.close()

    reopened = Store(store.root)
    service = runtime(reopened)
    try:
        model = Model("她在钟楼下答应了。")
        service.story.provider_factory = lambda: model
        resumed = service.story.submit(
            session["id"],
            TurnRequest(
                text=failed["request"]["text"],
                operation_id="resume-1",
                expected_revision=0,
                resume_turn_id=failed["id"],
            ),
        )
        await service.story.tasks[resumed["id"]]
        assert reopened.turn(resumed["id"])["status"] == "committed"
        assert len(model.requests) == 1
        sent = model.requests[0]["messages"]
        exchanges = [m for m in sent if m["role"] == "tool" or m.get("tool_calls")]
        assert [m["role"] for m in exchanges] == ["assistant", "tool", "assistant", "tool"]
        recorded = tool_exchanges(progress["new_trace"])
        assert exchanges[0]["tool_calls"][0] == recorded[0]["message"]["tool_calls"][0]
        assert exchanges[1]["content"] == recorded[1]["message"]["content"]
        assert exchanges[3]["content"] == recorded[3]["message"]["content"]
        current = reopened.session(session["id"])
        assert current["snapshot"]["story"]["notes"]["钟楼"]["content"] == "明天赴约"
        assert len(tool_exchanges(load_trace(reopened, session["id"], current["messages"]))) == 4
        from tavern.story.activity import turn_items

        assert [
            item["name"]
            for item in turn_items(reopened, session["id"], resumed["id"])
            if item["kind"] == "tool"
        ] == ["read_history", "write_note", "submit_story"]
    finally:
        await service.close()


async def test_failed_request_after_rollover_resumes_new_window_without_replaying_tool(story):
    store, session = story
    service = runtime(store)
    current_point = {"text": "双方约好在钟楼见面", "refs": ["H2", "H3", "H1-H3"]}
    proposal = {
        "chapters": [{"op": "add", "title": "开场", "points": [{"text": "开场剧情", "refs": ["H1"]}]}],
        "current": [current_point],
    }
    try:
        failed, unchanged = await turn(
            service,
            session,
            Model(
                ("submit_story", {"content": "她答应明天在钟楼见。"}),
                ("write_handoff", {"current": [current_point]}),
                ("new_context", {"handoff": proposal, "keep_recent": 0}),
                RuntimeError("model disconnected"),
            ),
        )
        assert failed["status"] == "error" and "model disconnected" in failed["error"]
        assert unchanged["snapshot"] == session["snapshot"]
        progress = store.story_progress(failed["id"])
        assert [
            json.loads(item["message"]["content"])["ok"]
            for item in progress["new_trace"]
            if item["message"]["role"] == "tool"
        ] == [True, True, True]
        input_id = progress["user"]["id"]
        reply_id = progress["output_id"]
        saved = progress["snapshot"]["story"]
        assert saved["window"]["start"] == 1
        assert saved["handoff"]["chapters"][0]["end"] == session["messages"][0]["id"]
        assert saved["handoff"]["current"][0]["refs"] == [
            {"start": input_id, "end": input_id},
            {"start": reply_id, "end": reply_id},
            {"start": session["messages"][0]["id"], "end": reply_id},
        ]
        model = Model("")
        service.story.provider_factory = lambda: model
        resumed = service.story.submit(
            session["id"],
            TurnRequest(
                text=failed["request"]["text"],
                operation_id="resume-rollover",
                expected_revision=0,
                resume_turn_id=failed["id"],
            ),
        )
        await service.story.tasks[resumed["id"]]
        assert store.turn(resumed["id"])["status"] == "committed"
        sent = model.requests[0]["messages"]
        assert not any(m.get("tool_calls") or m["role"] == "tool" for m in sent)
        rendered_point = "双方约好在钟楼见面 [H2, H3, H1-H3]"
        assert any(rendered_point in m.get("content", "") for m in sent)
        assert any(m["role"] == "user" and m["content"].startswith("[H2]\n") for m in sent)
        current = store.session(session["id"])
        assert current["messages"][1]["id"] == input_id
        assert current["head"] == reply_id
        assert current["snapshot"]["story"]["window"]["number"] == 2
        assert current["snapshot"]["story"]["handoff"] == saved["handoff"]
        assert render_text(saved["handoff"], current["messages"]).endswith(rendered_point)
        assert len(tool_exchanges(load_trace(store, session["id"], current["messages"]))) == 4
        fork = store.fork_session(current["id"], current["head"], current["revision"])
        assert fork["snapshot"]["story"]["handoff"]["current"][0]["refs"] == [
            {"start": fork["messages"][1]["id"], "end": fork["messages"][1]["id"]},
            {"start": fork["head"], "end": fork["head"]},
            {"start": fork["messages"][0]["id"], "end": fork["head"]},
        ]
    finally:
        await service.close()


async def test_repeated_failure_keeps_prior_tool_results_and_fresh_input_starts_over(story):
    store, session = story
    service = runtime(store)
    try:
        failed, _ = await turn(
            service, session, Model(("read_history", {"ref": "H2"}), RuntimeError("first failure"))
        )
        service.story.provider_factory = lambda: Model(
            ("write_note", {"key": "钟楼", "content": "明天赴约", "kind": "fact", "sources": ["H2"]}),
            RuntimeError("second failure"),
        )
        retried = service.story.submit(
            session["id"],
            TurnRequest(
                text=failed["request"]["text"],
                operation_id="resume-twice-1",
                expected_revision=0,
                resume_turn_id=failed["id"],
            ),
        )
        await service.story.tasks[retried["id"]]
        assert store.turn(retried["id"])["status"] == "error"
        retried_progress = store.story_progress(retried["id"])
        assert len(tool_exchanges(retried_progress["new_trace"])) == 4
        assert retried_progress["snapshot"]["story"]["notes"]["钟楼"]["content"] == "明天赴约"
        assert len(tool_exchanges(store.story_progress(failed["id"])["new_trace"])) == 2

        model = Model("她看向新的方向。")
        service.story.provider_factory = lambda: model
        fresh = service.story.submit(
            session["id"],
            TurnRequest(text="改成另一个行动。", operation_id="resume-edited", expected_revision=0),
        )
        await service.story.tasks[fresh["id"]]
        assert store.turn(fresh["id"])["status"] == "committed"
        assert not any(m.get("tool_calls") or m["role"] == "tool" for m in model.requests[0]["messages"])
        assert store.session(session["id"])["snapshot"]["story"]["notes"] == {}
    finally:
        await service.close()


async def test_fork_regeneration_and_delete(story):
    store, session = story
    service = runtime(store)
    try:
        result, first = await turn(
            service,
            session,
            Model(
                ("read_history", {"ref": "H2"}),
                ("write_note", {"key": "见面", "content": "钟楼见面", "kind": "fact", "sources": ["H2"]}),
                ("write_handoff", handoff("约定已达成", through=None)),
                "第一版正文",
            ),
        )
        assert result["status"] == "committed", result["error"]
        fork = store.fork_session(first["id"], first["head"], first["revision"])
        note = fork["snapshot"]["story"]["notes"]["见面"]
        assert note["sources"][0]["message_id"] == fork["messages"][1]["id"]
        assert note_view(note, fork["messages"])["sources"] == ["H2"]
        assert len(tool_exchanges(load_trace(store, fork["id"], fork["messages"]))) == 6
        result, regenerated = await turn(
            service, first, Model("第二版正文"), mode="regenerate", regenerate_note="保留钟楼约定，缩短正文。"
        )
        assert result["status"] == "committed", result["error"]
        assert not any(m["source"] == "turn_instruction" for m in result["preview"]["trace"])
        [instruction] = [m for m in result["preview"]["trace"] if m["source"] == "regenerate_instruction"]
        assert instruction["content"] == store.settings().regenerate_prompt + "\n保留钟楼约定，缩短正文。"
        assert regenerated["snapshot"]["story"]["notes"] == {}
        assert tool_exchanges(load_trace(store, first["id"], regenerated["messages"])) == []
        await service.delete_session(first["id"])
        assert len(tool_exchanges(load_trace(store, fork["id"], fork["messages"]))) == 6
        with store.connection() as db:
            assert (
                db.execute("SELECT count(*) FROM story_trace WHERE session=?", (first["id"],)).fetchone()[0]
                == 0
            )
    finally:
        await service.close()


async def test_budget_step_limit_and_invalid_tools_roll_back(story):
    store, session = story
    service = runtime(store)
    config = store.settings()
    config.story_config.max_steps = 2
    store.save_settings(config)
    try:
        model = Model(
            ("patch_state", {"operations": [], "comment": "unauthorized"}),
            ("new_context", {"handoff": handoff("不能重置本回合调用额度")}),
        )
        result, current = await turn(service, session, model)
        assert result["status"] == "error" and "上限" in result["error"]
        for request in model.requests:
            assert "最后一次模型请求" not in str(request["messages"])
            assert "tavern_call_budget" not in str(request["messages"])
        assert any(
            e["kind"] == "error" and e["payload"].get("error_code") == "BUDGET_EXHAUSTED"
            for e in store.events(result["id"])
        )
        assert "不允许" in json.dumps(model.requests[1]["messages"], ensure_ascii=False)
        assert current["revision"] == 0
        assert current["snapshot"] == session["snapshot"]
    finally:
        await service.close()


async def test_retrieval_lane_agent_priority_and_no_overlap():
    started, release = asyncio.Event(), asyncio.Event()
    order, active = [], 0

    class Engine:
        async def prepare(self, value):
            nonlocal active
            active += 1
            assert active == 1
            order.append(value)
            if value == "auto1":
                started.set()
                await release.wait()
            active -= 1
            return value

    lane = RetrievalLane(Engine())
    first = asyncio.create_task(lane.prepare("auto1"))
    await started.wait()
    second = asyncio.create_task(lane.prepare("auto2"))
    explicit = asyncio.create_task(lane.prepare("agent", source="agent"))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second, explicit)
    assert order == ["auto1", "agent", "auto2"]


@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
async def test_native_wire_and_atomic_handoff_on_invalid_arguments(story, monkeypatch, api_mode):
    for variable in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy"):
        monkeypatch.delenv(variable, raising=False)  # Only local MockTransport is used.
    store, session = story
    service = runtime(store)
    settings = store.settings().for_role("story")
    settings.model, settings.api_key, settings.use_proxy = "test-model", "test-key", False
    settings.api_mode = api_mode
    provider = await make_provider(settings)
    calls = []

    def transport(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if api_mode == "responses":
            if len(calls) == 1:
                output = [
                    {
                        "type": "function_call",
                        "id": "fc_x",
                        "call_id": "x",
                        "name": "new_context",
                        "arguments": '{"handoff":"handoff", "keep_recent":99}',
                        "status": "completed",
                    }
                ]
            elif len(calls) == 2:
                output = story_reply("responses")["output"]
            else:
                output = native_reply("responses")["output"]
            return sdk_httpx.Response(
                200,
                json={
                    "id": "resp_x",
                    "object": "response",
                    "created_at": 1,
                    "model": "test-model",
                    "status": "completed",
                    "output": output,
                    "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
                },
            )
        if len(calls) == 1:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "x",
                        "type": "function",
                        "function": {
                            "name": "new_context",
                            "arguments": '{"handoff":"handoff", "keep_recent":99}',
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message, finish = story_reply("chat_completions")["choices"][0]["message"], "stop"
        return sdk_httpx.Response(
            200,
            json={
                "id": "reply",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
            },
        )

    await provider._client._client.aclose()
    provider._client._client = sdk_httpx.AsyncClient(
        transport=sdk_httpx.MockTransport(transport), trust_env=False
    )
    try:
        result, current = await turn(service, session, provider)
        assert result["status"] == "committed", result["error"]
        assert calls[0]["tools"] and calls[0]["parallel_tool_calls"] is True
        if api_mode == "responses":
            assert any(m.get("call_id") == "x" and "error" in m.get("output", "") for m in calls[1]["input"])
        else:
            assert any(m.get("tool_call_id") == "x" and "error" in m["content"] for m in calls[1]["messages"])
        assert current["snapshot"]["story"]["window"]["number"] == 1
        assert not current_text(current["snapshot"]["story"])
    finally:
        await service.close()


async def test_empty_provider_error_keeps_diagnostic_type(story):
    store, session = story
    service = runtime(store)
    try:
        failed, _ = await turn(service, session, Model(TimeoutError()))
        assert failed["status"] == "error" and failed["error"] == "TimeoutError"
        error = next(e["payload"] for e in store.events(failed["id"]) if e["kind"] == "error")
        assert error["error_type"] == "TimeoutError"
    finally:
        await service.close()


async def test_story_api_preview_and_recovery(story):
    from tavern.storage.story_cache import story_cache_window
    from tavern.story.handoff import HandoffWrite, apply_write

    store, session = story
    app = create_app(store.root)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            preview = await client.post(f"/api/sessions/{session['id']}/preview", json={"text": "继续"})
            assert preview.status_code == 200
            stats = await client.post(
                f"/api/sessions/{session['id']}/preview?stats_only=true", json={"text": "继续"}
            )
            assert stats.json() == {
                key: preview.json()[key]
                for key in (
                    "context_limit",
                    "context_usage",
                    "cache",
                    "cache_usage",
                    "cache_usage_expires_at",
                )
            }
            requested = await client.post(
                f"/api/sessions/{session['id']}/preview",
                json={"text": "继续", "update_variables": True, "local_estimate": True},
            )
            assert requested.status_code == 200
            # The local reference is opt-in for the context panel only; the
            # provider observation is never replaced or filled by it.
            assert "local_estimate" not in preview.json()
            assert requested.json()["local_estimate"]["tokens"] > 0
            assert requested.json()["context_usage"]["tokens"] is None
            trace = requested.json()["trace"]
            assert all("local_tokens" in item for item in trace)
            input_index = next(i for i, item in enumerate(trace) if item["source"] == "input")
            assert trace[input_index + 1]["source"] == "turn_variable_instruction"
            assert trace[-1]["source"] == "context_status"
            assert not any(item["source"] == "handoff" for item in trace)  # Empty handoff has no frame.
            assert {tool["function"]["name"] for tool in requested.json()["tools"]} == {
                tool["function"]["name"] for tool in preview.json()["tools"]
            }
            exported = await client.post(
                f"/api/sessions/{session['id']}/messages-preview", json={"text": "继续"}
            )
            assert exported.status_code == 200
            assert exported.json() == preview.json()["messages"]
            assert {"role": "user", "content": "[H2]\n继续"} in exported.json()
            removed = await client.put(
                f"/api/sessions/{session['id']}/story/context",
                json={"content": "## 当前交接\n- 用户正文", "expected_revision": 0},
            )
            assert removed.status_code in (404, 405)
            endpoint = f"/api/sessions/{session['id']}/story/new-context"
            assert (
                await client.post(endpoint, json={"expected_revision": 0, "content": "不能写入交接"})
            ).status_code == 422
            uncovered = await client.post(endpoint, json={"keep_recent": 0, "expected_revision": 0})
            assert uncovered.status_code == 400
            assert "H1" in uncovered.text and "Agent" in uncovered.text
            assert store.session(session["id"])["revision"] == 0
            # The manual operation only reuses the stored model-written handoff.
            snapshot = copy.deepcopy(session["snapshot"])
            original = apply_write(
                snapshot["story"]["handoff"],
                HandoffWrite.model_validate(handoff("已保存交接", through="H1")),
                session["messages"],
            )
            snapshot["story"]["handoff"] = original
            with store.connection() as db:
                db.execute(
                    "UPDATE messages SET snapshot=? WHERE id=?", (json.dumps(snapshot), session["head"])
                )
            current = store.session(session["id"])
            tid, _ = store.create_turn(
                session["id"],
                TurnRequest(operation_id="busy-window", expected_revision=current["revision"], text="继续"),
            )
            assert (
                await client.post(endpoint, json={"expected_revision": current["revision"]})
            ).status_code == 409
            sid = session["id"]
            settings = store.session_settings(current).for_role("story")
            window = story_cache_window(current["snapshot"], settings.context_strategy)
            store.story_cache.begin(sid, tid, settings, current["snapshot"])
            usage = {"prompt_tokens": 100, "cached_tokens": 60}
            store.event(tid, "usage", {"usage": usage}, cache=(sid, window))
            store.set_turn(tid, status="cancelled")
            before = (await client.post(f"/api/sessions/{sid}/preview", json={})).json()
            assert before["cache_usage"] == usage
            assert before["cache_usage_expires_at"] is not None
            result = await client.post(
                endpoint, json={"keep_recent": 0, "expected_revision": current["revision"]}
            )
            assert result.status_code == 200
            assert result.json()["snapshot"]["story"]["window"]["start"] == 1
            assert result.json()["snapshot"]["story"]["handoff"] == original
            after = (await client.post(f"/api/sessions/{sid}/preview", json={})).json()
            assert after["cache_usage"] is None and after["cache_usage_expires_at"] is None
            view = (await client.get(f"/api/sessions/{session['id']}/story")).json()
            assert view["handoff"] == {"text": render_text(original, current["messages"])}
            assert (
                await client.post(endpoint, json={"expected_revision": current["revision"]})
            ).status_code == 409
    finally:
        await app.state.service.close()


def test_notes_and_runtime_metadata_are_not_implicitly_in_context(story):
    store, session = story
    snapshot = copy.deepcopy(session["snapshot"])
    snapshot["story"]["notes"]["secret-note"] = {"content": "只能通过工具读取的长笔记"}
    snapshot["state"] = {"initialized_lorebooks": {"opaque-identity": "ledger-only"}}
    result = compile_window(
        store.session_card(session["id"])["document"],
        session,
        session["messages"],
        snapshot,
        "继续",
        store.settings().for_role("story"),
        [],
    )
    wire = json.dumps(result["messages"], ensure_ascii=False)
    for hidden in (
        "只能通过工具读取",
        "ledger-only",
        "opaque-identity",
        session["id"],
        session["head"],
    ):
        assert hidden not in wire


def test_cloud_checkpoint_survives_directory_and_ineffective_variable_changes():
    from tavern.conversation.compaction import completed_context, hashes
    from tavern.core.models import Settings
    from tavern.scripting.request_context import response_origin
    from tavern.story.state import story_state

    cfg = Settings(model="fixture", api_mode="responses", context_strategy="openai_compact")
    session = {"id": "directory", "revision": 0, "persona": "玩家"}
    snapshot = {"state": {"place": 1, "unreferenced": 0}, "scopes": {}}
    state = story_state(snapshot)
    document = {"name": "向导", "description": "固定位置 {{getvar::place}}"}
    records = []
    history = [
        {"id": "old-user", "role": "user", "raw": "此前输入"},
        {"id": "old-reply", "role": "assistant", "raw": "此前正文"},
    ]
    user_input = ""

    def compile_current():
        return compile_window(document, session, history, snapshot, user_input, cfg, [], continuation=records)

    first = compile_current()
    completed = completed_context(first)
    assert len(completed["_compact_body"]) == 2
    records.extend(first["context_additions"])
    state["compaction"] = {
        "version": 1,
        "origin": response_origin(cfg),
        "signature": first["_compact_signature"],
        "covered": hashes(completed["_compact_body"]),
        "items": [{"type": "compaction", "encrypted_content": "old-directory"}],
    }
    user_input = "继续"
    restored = compile_current()
    assert restored["compaction_opaque"]
    assert any(row["source"] == "note_list" for row in restored["context_additions"])
    records.extend(restored["context_additions"])
    assert compile_current()["messages"] == restored["messages"]

    state["notes"]["线索"] = {"content": "笔记正文不自动注入", "status": "active"}
    snapshot["state"].update(place="1", unreferenced=999)
    added = compile_current()
    assert added["compaction_opaque"] and not added["_compact_stale"]
    assert added["messages"][: len(restored["messages"])] == restored["messages"]
    directory = next(row for row in added["context_additions"] if row["source"] == "note_list")
    assert "线索" in directory["content"] and "取代此前目录" in directory["content"]
    assert "笔记正文不自动注入" not in json.dumps(added["messages"], ensure_ascii=False)
    records.extend(added["context_additions"])
    state["notes"]["线索"]["status"] = "archived"
    archived = compile_current()
    assert archived["compaction_opaque"]
    assert archived["messages"][: len(added["messages"])] == added["messages"]
    assert "当前没有有效笔记" in archived["context_additions"][-1]["content"]
    records.extend(archived["context_additions"])

    snapshot["state"]["place"] = 2
    before = copy.deepcopy(snapshot)
    changed = compile_current()
    assert changed["_compact_stale"] and not changed["compaction_opaque"]
    assert "固定位置 2" in json.dumps(changed["messages"], ensure_ascii=False)
    assert snapshot == before, "compilation/preview must not rebuild or change the saved state"


async def test_real_index_tool_lore_shares_presence_and_cooldown_without_duplicate_injection(tmp_path):
    from tavern.core.message_adapter import unwrapped
    from tavern.story.lore_records import message_lore_previews

    store = Store(tmp_path)
    document = {
        "name": "向导",
        "first_mes": "钟楼的门开了。",
        "description": "你是向导。",
        "character_book": {
            "entries": [
                {
                    "id": "tower",
                    "keys": ["钟楼"],
                    "content": "钟楼每晚九点关门。",
                    "comment": "钟楼",
                    "enabled": True,
                },
                {
                    "id": "port",
                    "keys": ["旧港"],
                    "content": "旧港的船只明晨出发。",
                    "comment": "旧港",
                    "enabled": True,
                },
            ]
        },
    }
    card = store.import_card(json.dumps(document, ensure_ascii=False).encode())
    settings = store.settings()
    settings.retrieval.channels = ["keyword"]
    store.save_settings(settings)
    session = store.new_session(SessionCreate(card_id=card["id"]))
    service = runtime(store)
    try:
        model = Model(
            ("recall_lore", {"query": "旧港"}),
            ("recall_lore", {"query": "钟楼"}),
            ("recall_lore", {"query": "旧港"}),
            "向导指向旧港。",
        )
        result, current = await turn(service, session, model)
        assert result["status"] == "committed", result["error"]
        requests = [r["messages"] for r in model.requests]
        assert any(
            "<card_description>\n你是向导。\n</card_description>" in m.get("content", "") for m in requests[0]
        )
        tower_injection = (
            '<lorebook>\n{"source":"runtime_lore_injection","ref":"L1",'
            '"title":"钟楼","text":"钟楼每晚九点关门。"}\n</lorebook>'
        )
        assert sum(m.get("content") == tower_injection for m in requests[0]) == 1
        assert not any(
            "旧港的船只明晨出发。" in m.get("content", "")
            for messages in requests
            for m in messages
            if m["role"] == "system"
        )
        tool_results = [json.loads(m["content"]) for m in requests[-1] if m["role"] == "tool"]
        assert (
            tool_results[0]["data"]["matches"][0]["text"] == "<lorebook>\n旧港的船只明晨出发。\n</lorebook>"
        )
        assert set(tool_results[0]["data"]) == {"matches"}
        assert set(tool_results[0]["data"]["matches"][0]) == {"ref", "title", "text"}
        assert tool_results[0]["data"]["matches"][0]["title"] == "旧港"
        assert tool_results[2]["data"]["matches"] == []
        assert sum(m.get("content") == tower_injection for m in requests[2]) == 1
        records = current["snapshot"]["lore_injections"]
        assert len(records) == 1 and records[0]["title"] == "钟楼"
        assert records[0]["anchor_id"] == session["head"]
        displayed = message_lore_previews(
            store, current["id"], current["head"], session["head"], payload=True
        )
        assert displayed == [
            {"id": records[0]["id"], "payload": json.loads(unwrapped(tower_injection, "lorebook"))}
        ]
        assert current["snapshot"]["lore"]["port"]["present"] is True
        trace = load_trace(store, session["id"], current["messages"])
        recalled = [r["message"] for r in trace if r["message"].get("lore_ids")]
        assert len(recalled) == 1 and recalled[0]["lore_ids"] == ["port"]
        assert all("lore_ids" not in m for messages in requests for m in messages)
        retrievals = [e["payload"] for e in store.events(result["id"]) if e["kind"] == "retrieval"]
        assert [r["source"] for r in retrievals] == ["auto", "agent", "agent", "agent"]
        assert all(not r["injected"] for r in retrievals[1:])
        assert retrievals[1]["query"] == "旧港"

        async def follow(text, model):
            service.story.provider_factory = lambda: model
            result = service.story.submit(
                session["id"],
                TurnRequest(
                    text=text,
                    operation_id=f"follow-{current['revision']}",
                    expected_revision=current["revision"],
                ),
            )
            await service.story.tasks[result["id"]]
            result = store.turn(result["id"])
            assert result["status"] == "committed", result["error"]
            return store.session(session["id"])

        # The next automatic query must reuse the tool body still in history.
        model = Model(("recall_lore", {"query": "旧港"}), "船只仍在旧港。")
        current = await follow("我走进旧港。", model)
        messages = model.requests[-1]["messages"]
        assert not any(
            "旧港的船只明晨出发。" in m.get("content", "") for m in messages if m["role"] == "system"
        )
        outputs = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        assert sum(bool(r["data"].get("matches")) for r in outputs) == 1
        assert outputs[-1]["data"]["matches"] == []
        assert current["snapshot"]["lore"]["port"]["present"] is True

        # Exiting the native exchange starts cooldown, including the same-request
        # exclusion even with cooldown=0 and a direct mention.
        model = Model(
            (
                "new_context",
                {
                    "keep_recent": 0,
                    "handoff": {
                        "chapters": [
                            {"op": "add", "title": "抵达旧港", "points": [{"text": "向导带玩家前往旧港。"}]}
                        ],
                        "current": [{"text": "玩家在旧港等候。"}],
                    },
                },
            ),
            ("recall_lore", {"query": "旧港"}),
            "向导继续等候。",
        )
        current = await follow("我在旧港等候。", model)
        assert current["snapshot"]["lore"]["port"] == {"present": False, "removed_at": 3}
        assert current["snapshot"]["lore_injections"] == []
        outputs = [json.loads(m["content"]) for m in model.requests[-1]["messages"] if m["role"] == "tool"]
        assert outputs[-1]["data"]["matches"] == []

        model = Model("新一轮的旧港钟声响起。")
        current = await follow("我查看旧港的船只。", model)
        assert current["snapshot"]["lore"]["port"]["present"] is True
        assert [r["id"] for r in current["snapshot"]["lore_injections"]] == ["port"]
        port_injection = (
            '<lorebook>\n{"source":"runtime_lore_injection","ref":"L2",'
            '"title":"旧港","text":"旧港的船只明晨出发。"}\n</lorebook>'
        )
        assert sum(m.get("content") == port_injection for m in model.requests[0]["messages"]) == 1
    finally:
        await service.close()


async def test_real_card_runtime_uses_agent_mvu_tool_and_preview_review(tmp_path):
    store = Store(tmp_path)
    document = json.loads(Path("samples/星航状态卡.json").read_bytes())
    document["data"]["extensions"]["tavern_helper"]["scripts"].append(
        {
            "id": "message-counter",
            "enabled": True,
            "content": """
        eventOn('MESSAGE_RECEIVED', async () => {
            await Promise.resolve();
            const data = getVariables({type:'chat'});
            data.message_callbacks = (data.message_callbacks || 0) + 1;
            data.energy_at_message = data.stat_data.能量;
            replaceVariables(data, {type:'chat'});
        });
        """,
        }
    )
    card = store.import_card(json.dumps(document, ensure_ascii=False).encode())
    with store.connection() as db:
        db.execute("UPDATE cards SET permission=1 WHERE id=?", (card["id"],))
    settings = store.settings()
    settings.story_config.auto_retrieval = False
    store.save_settings(settings)
    session = store.new_session(SessionCreate(card_id=card["id"], policy="preview"))
    service = StoryService(store)

    model = Model(
        ("read_state", {}),
        (
            "patch_state",
            {"operations": [{"op": "replace", "path": "/能量", "value": 4}], "comment": "本轮变化"},
        ),
        ("write_handoff", handoff("目前能量为4", through=None)),
        "洛伊带你来到观测窗。",
    )
    try:
        session = await service.story.initialize_session(session["id"])
        result, pending = await turn(service, session, model, update_variables=True)
        assert result["status"] == "awaiting_review", result["error"]
        assert pending["head"] == session["head"]
        tid = result["id"]
        draft = result["pending"]
        events = {event["kind"]: event["payload"] for event in store.events(tid)}
        review = events["awaiting_review"]
        for snapshot in (
            draft["before"],
            *(m["snapshot"] for m in draft["messages"]),
            events["input_ready"]["message"]["snapshot"],
            review["before"],
            review["after"],
        ):
            snapshot[OLD_STORY_KEY] = snapshot.pop("story")
        trace = draft.pop("story_trace")
        draft[f"{OLD_STORY_KEY}_trace"] = trace
        frame = trace[-1]["message"]
        frame[f"_{OLD_STORY_KEY}_final"] = frame.pop("_story_final")
        with store.connection() as db:
            db.execute("UPDATE turns SET pending=? WHERE id=?", (dump(draft), tid))
            db.executemany(
                "UPDATE events SET payload=? WHERE turn=? AND kind=?",
                [(dump(events[kind]), tid, kind) for kind in ("input_ready", "awaiting_review")],
            )
            db.execute("UPDATE meta SET value='26' WHERE key='schema_version'")
        reopened = Store(tmp_path)
        events = {event["kind"]: event["payload"] for event in reopened.events(tid)}
        assert events["awaiting_review"]["before"]["story"] == session["snapshot"]["story"]
        assert events["input_ready"]["message"]["snapshot"]["story"] == session["snapshot"]["story"]
        assert reopened.review_turn(tid, True)["status"] == "committed"
        current = reopened.session(session["id"])
        assert load_trace(reopened, session["id"], current["messages"])[-1]["message"]["_story_final"]
        assert current["snapshot"]["state"]["stat_data"]["能量"] == 4
        assert current["snapshot"]["state"]["message_callbacks"] == 1
        assert current["snapshot"]["state"]["energy_at_message"] == 4
        assert "能量" in json.dumps(model.requests[1]["messages"], ensure_ascii=False)
        assert "initialized_lorebooks" not in json.dumps(model.requests[1]["messages"], ensure_ascii=False)
        assert len(current["messages"]) == 3
    finally:
        await service.close()


async def test_real_mvu_state_survives_failed_request_resume(tmp_path):
    store = Store(tmp_path)
    card = store.import_card(Path("samples/星航状态卡.json").read_bytes())
    with store.connection() as db:
        db.execute("UPDATE cards SET permission=1 WHERE id=?", (card["id"],))
    settings = store.settings()
    settings.story_config.auto_retrieval = False
    store.save_settings(settings)
    session = store.new_session(SessionCreate(card_id=card["id"], policy="preview"))
    service = StoryService(store)
    try:
        session = await service.story.initialize_session(session["id"])
        failed, unchanged = await turn(
            service,
            session,
            Model(
                {"content": "洛伊带你来到观测窗。", "calls": [("read_history", {"ref": "H3"})]},
                ("read_state", {}),
                (
                    "patch_state",
                    {"operations": [{"op": "replace", "path": "/能量", "value": 4}], "comment": "本轮变化"},
                ),
                (
                    "write_note",
                    {
                        "key": "本轮场景",
                        "content": "洛伊带用户来到观测窗。",
                        "kind": "fact",
                        "sources": ["H3"],
                    },
                ),
                ("new_context", {"handoff": handoff("目前能量为4"), "keep_recent": 0}),
                RuntimeError("model disconnected"),
            ),
            update_variables=True,
        )
        assert failed["status"] == "error"
        assert unchanged["snapshot"]["state"]["stat_data"]["能量"] != 4
        assert store.story_progress(failed["id"])["patch_state_done"] is True
        progress = store.story_progress(failed["id"])
        delivered = next(
            row["message"]["_story_received"]
            for row in progress["new_trace"]
            if row["message"].get("_story_received")
        )
        assert delivered["input_id"] == progress["user"]["id"]
        assert progress["snapshot"]["story"]["notes"]["本轮场景"]["sources"] == [
            {"message_id": progress["output_id"]}
        ]
        assert store.story_progress(failed["id"])["story"]["content"] == "洛伊带你来到观测窗。"
        model = Model(
            ("read_note", {"key": "本轮场景"}),
            "",
        )
        service.story.provider_factory = lambda: model
        resumed = service.story.submit(
            session["id"],
            TurnRequest(
                text=failed["request"]["text"],
                operation_id="resume-mvu",
                expected_revision=0,
                update_variables=True,
                resume_turn_id=failed["id"],
            ),
        )
        await service.story.tasks[resumed["id"]]
        assert store.turn(resumed["id"])["status"] == "awaiting_review"
        assert any(
            "<roleplay_draft>\n洛伊带你来到观测窗。" in m.get("content", "")
            for m in model.requests[0]["messages"]
        )
        service.store.review_turn(resumed["id"], True)
        current = store.session(session["id"])
        assert current["snapshot"]["state"]["stat_data"]["能量"] == 4
        assert current["messages"][-1]["raw"] == "洛伊带你来到观测窗。"
        assert current["snapshot"]["story"]["notes"]["本轮场景"]["sources"] == [
            {"message_id": current["head"]}
        ]
        assert any('"sources":["H3"]' in m.get("content", "") for m in model.requests[-1]["messages"])
        from tavern.story.tools import tool_definitions

        document = store.session_card(current["id"])["document"]
        settings = store.session_settings(current).for_role("story")
        definitions = tool_definitions(
            current,
            settings.story_config,
            settings=settings,
        )
        replayed = compile_window(
            document,
            current,
            current["messages"],
            current["snapshot"],
            "继续",
            settings,
            definitions,
            trace=load_trace(store, current["id"], current["messages"]),
        )
        assert replayed["context_ledger"]["rebuild_reason"] is None
        # The retained draft frame already carries the complete story after
        # rollover; the committed history must not add a second prose copy.
        assert (
            "\n".join(m.get("content", "") for m in replayed["messages"]).count("洛伊带你来到观测窗。") == 1
        )
        fork = store.fork_session(current["id"], current["head"], current["revision"])
        assert fork["snapshot"]["story"]["notes"]["本轮场景"]["sources"] == [{"message_id": fork["head"]}]
    finally:
        await service.close()


async def test_recalled_lore_preview_then_full_read_reach_model(tmp_path):
    store = Store(tmp_path)
    identities = [f"{i:032x}" for i in range(1, 11)]
    opening = "loreword " * 13
    assert len(opening) == 117
    tail = " loreword" * 2500 + "ENDMARK"
    content = opening + identities[-1] + tail
    document = {
        "name": "向导",
        "first_mes": "开场。",
        "extensions": {"references": identities[:9]},
        "character_book": {
            "entries": [
                {"id": "long", "keys": ["loreword"], "content": content, "comment": "长条目", "enabled": True}
            ]
        },
    }
    card = store.import_card(json.dumps(document, ensure_ascii=False).encode())
    settings = store.settings()
    settings.retrieval.channels = ["keyword"]
    settings.story_config.auto_retrieval = False
    store.save_settings(settings)
    session = store.new_session(SessionCreate(card_id=card["id"]))
    service = runtime(store)
    model = Model(("recall_lore", {"query": "loreword"}), "继续。")
    try:
        result, current = await turn(service, session, model)
        assert result["status"] == "committed", result["error"]
        tool_result = next(
            json.loads(m["content"]) for m in model.requests[1]["messages"] if m["role"] == "tool"
        )
        assert tool_result["data"]["matches"] == [
            {"ref": "L1", "title": "长条目", "preview": f"<lorebook>\n{opening}\n</lorebook>"}
        ]
        assert "ENDMARK" not in json.dumps(model.requests[1]["messages"])
        fork = store.fork_session(current["id"], current["head"], current["revision"])
        reader = Model(("read_lore_full", {"refs": ["L1"]}), "读到了。")
        result, _ = await turn(service, fork, reader)
        assert result["status"] == "committed", result["error"]
        assert "ENDMARK" not in json.dumps(reader.requests[0]["messages"])
        full = [json.loads(m["content"]) for m in reader.requests[1]["messages"] if m["role"] == "tool"][-1]
        assert full["data"]["entries"] == [{"ref": "L1", "text": opening + "@D10" + tail}]
    finally:
        await service.close()


async def test_long_history_is_complete_and_fact_sources_need_only_be_valid(story):
    from tavern.core.ooc import ooc_block
    from tavern.story.agent import StoryAgent

    store, session = story
    settings = store.settings().for_role("story")
    user = {"id": "pending-input", "role": "user", "raw": "", "ooc": "场外约束 {{char}}"}
    req = TurnRequest(ooc=user["ooc"], operation_id="paging", expected_revision=0)
    tid, _ = store.create_turn(session["id"], req)
    owner = StoryAgent(
        store,
        tid,
        store.session_card(session["id"])["document"],
        session,
        session["messages"],
        copy.deepcopy(session["snapshot"]),
        req,
        None,
        settings,
        user,
        None,
        output_id="pending-output",
    )
    text = "*精确原文不可丢失。*" * 300
    owner.source_history[0]["raw"] = text
    assert await owner.tools.execute("read_history", '{"ref":"H1"}') == {
        "ok": True,
        "data": {"ref": "H1", "role": owner.source_history[0]["role"], "text": text},
    }
    assert await owner.tools.execute("read_history", '{"ref":"H2"}') == {
        "ok": True,
        "data": {"ref": "H2", "role": "user", "text": ooc_block(user["ooc"])},
    }
    found = await owner.tools.execute("search_history", '{"query":"场外约束"}')
    assert [match["ref"] for match in found["data"]["matches"]] == ["H2"]
    latest = await owner.tools.execute("search_history", '{"query":"*","limit":1}')
    assert [match["ref"] for match in latest["data"]["matches"]] == ["H2"]
    with pytest.raises(ValueError, match="没有此历史引用"):
        await owner.tools.execute("read_history", '{"ref":"T1.1"}')
    await owner.tools.execute(
        "write_note", json.dumps({"key": "事实", "content": "未读", "kind": "fact", "sources": ["H2"]})
    )
    note = copy.deepcopy(owner.state["notes"]["事实"])
    assert note["sources"][0]["message_id"] == user["id"]
    for sources in ([], ["H0"], ["H999"], ["T1.1"]):
        with pytest.raises(ValueError):
            await owner.tools.execute(
                "write_note",
                json.dumps({"key": "事实", "content": "无效", "kind": "fact", "sources": sources}),
            )
        assert owner.state["notes"]["事实"] == note


async def test_submit_story_appends_across_resume_and_rollover_with_one_history_reference(story):
    from tavern.core.story_segments import join_segments, validate_segments
    from tavern.storage.transfer import ExportSelection, export_package, read_package
    from tavern.story.activity import message_items

    store, session = story
    service = runtime(store)

    class DisplayScript(Script):
        async def call(self, method, *args):
            if method == "transform" and args[2] == 2:
                return (
                    f"【{args[0]}】"
                    if args[3] == "display"
                    else args[0].replace("第一段🙂。\n\n第二段。", "整篇模型变换。")
                )
            return await super().call(method, *args)

    async def open_script(document, history, snapshot, *args, **kwargs):
        return DisplayScript(history, snapshot)

    service.story.runtime.open = open_script

    class ReusedIds(Model):
        async def chat_complete(self, messages, **kwargs):
            response = await super().chat_complete(messages, **kwargs)
            for call in self.last_tool_calls:
                call.id = "reused"
            return response

    first = ReusedIds(
        ("read_state", {}),
        {
            "content": "先核对资料。",
            "commentary": True,
            "calls": [("submit_story", {"content": "第一段🙂。"})],
        },
        ("read_history", {"ref": "H3"}),
        ("write_note", {"key": "事实", "content": "第一段的事实", "kind": "fact", "sources": ["H3"]}),
        ("submit_story", {"content": "第二段。"}),
        RuntimeError("connection lost after story receipt"),
    )
    try:
        failed, unchanged = await turn(service, session, first)
        assert failed["status"] == "error" and unchanged["head"] == session["head"]
        assert failed["draft"] == "第一段🙂。\n\n第二段。"
        assert failed["draft_breaks"] == [6]
        receipt = next(
            json.loads(m["content"])
            for m in first.requests[2]["messages"]
            if m["role"] == "tool" and json.loads(m["content"]).get("data", {}).get("saved_to_draft")
        )
        assert receipt["ok"] is True
        assert receipt["data"]["saved_to_draft"] is True
        assert receipt["data"]["ref"] == "H3"
        assert any('"text":"第一段🙂。"' in m.get("content", "") for m in first.requests[3]["messages"])
        resumed_model = Model(
            ("new_context", {"handoff": handoff("开场前情"), "keep_recent": 0}),
            {
                "calls": [
                    ("submit_story", {"content": "第三段。"}),
                    ("read_history", {"ref": "H3"}),
                    ("submit_story", {"content": "第四段不接收。"}),
                ]
            },
            {"content": "本轮正文已输出完毕，我现在直接结束回复。", "commentary": True},
        )
        resumed, current = await turn(
            service, session, resumed_model, operation_id="submit-resume", resume_turn_id=failed["id"]
        )
        assert resumed["status"] == "committed", resumed["error"]
        output = current["messages"][-1]
        raw, _ = join_segments(["第一段🙂。", "第二段。", "第三段。"])
        display = f"【{raw}】"
        assert output["raw"] == raw and output["display"] == display
        assert output["model"] == "整篇模型变换。\n\n第三段。"
        assert output["story_segments"] == {"raw": [], "display": []}
        assert output["id"] == store.story_progress(failed["id"])["output_id"]
        assert output["ref"] == "H3" and len(current["messages"]) == 3
        assert note_view(current["snapshot"]["story"]["notes"]["事实"], current["messages"])["sources"] == [
            "H3"
        ]
        # A rollover must carry the whole accepted prefix, not merely the last segment.
        assert failed["draft"] in json.dumps(
            resumed_model.requests[1]["messages"], ensure_ascii=False
        ).replace("\\n", "\n")
        errors = [
            json.loads(m["content"]) for m in resumed_model.requests[2]["messages"] if m["role"] == "tool"
        ]
        assert errors[-1]["error"]["code"] == "STORY_LIMIT_REACHED"
        assert errors[-2]["data"]["text"] == raw
        # Final model text is replayed once even when only the last delivery survives the window.
        compiled = compile_window(
            store.session_card(session["id"])["document"],
            current,
            current["messages"],
            current["snapshot"],
            "继续",
            store.settings(),
            [],
            trace=load_trace(store, session["id"], current["messages"]),
        )
        delivered = [
            json.loads(c["function"]["arguments"])["content"]
            for m in compiled["messages"]
            for c in m.get("tool_calls", [])
            if c["function"]["name"] == "submit_story"
        ]
        assert delivered == [output["model"], "第四段不接收。"]
        fork = store.fork_session(current["id"], current["head"], current["revision"])
        assert fork["messages"][-1]["story_segments"] == output["story_segments"]
        assert note_view(fork["snapshot"]["story"]["notes"]["事实"], fork["messages"])["sources"] == ["H3"]
        package, _ = read_package(
            export_package(store, ExportSelection(settings=False, sessions=[fork["id"]])), store
        )
        packed = package["sessions"][0]["messages"][-1]
        assert packed["story_segments"] == output["story_segments"]
        with pytest.raises(ValueError, match="分段边界"):
            validate_segments({"raw": [1], "display": [1]}, "🙂\n\n后文", "🙂\n\n后文")
        items = message_items(store, current["id"], [current["head"]])[current["head"]]
        notes = [i for i in items if i["kind"] == "assistant"]
        assert [i["details"]["content"] for i in notes] == [
            "先核对资料。",
            "本轮正文已输出完毕，我现在直接结束回复。",
        ]
        assert all(not i["is_story"] for i in notes)
        # A normal textual ending cannot silently become the next story.
        missing, after_missing = await turn(
            service, current, Model({"content": "只有备注。", "commentary": True})
        )
        assert missing["status"] == "error" and "submit_story" in missing["error"]
        assert after_missing["head"] == current["head"] and missing["draft"] == ""
    finally:
        await service.close()


async def test_plain_story_fallback_survives_required_work_and_follows_the_committed_branch(story):
    from tavern.story.state import rollover

    warning = (
        "Runtime 已接收刚才以普通文本输出的正文。这是对错误执行的兜底处理，"
        "后续正文必须用 submit_story 提交，已接收的内容无需重发。"
    )
    store, session = story
    service = runtime(store)
    prose = "雾" * 99 + "\n🌙"
    first = Model({"content": prose, "commentary": True})
    try:
        short = Model({"content": "只有备注。 " * 19 + "只是备注", "commentary": True})
        missing, unchanged = await turn(service, session, short, operation_id="plain-story-short")
        assert missing["status"] == "error" and "submit_story" in missing["error"]
        assert missing["draft"] == "" and unchanged["head"] == session["head"]

        failed, unchanged = await turn(service, session, first, update_variables=True)
        assert failed["status"] == "error" and "patch_state" in failed["error"]
        assert len(first.requests) == 1 and unchanged["head"] == session["head"]
        assert failed["draft"] == prose and failed["resumable"]

        resumed = Model(
            ("new_context", {"keep_recent": 2}),
            ("patch_state", {"operations": [], "comment": "变量无变化"}),
            "灯灭了。",
        )
        result, current = await turn(
            service,
            unchanged,
            resumed,
            update_variables=True,
            resume_turn_id=failed["id"],
            operation_id="plain-story-resume",
        )
        assert result["status"] == "committed", result["error"]
        assert current["messages"][-1]["raw"] == prose + "\n\n灯灭了。"
        for request in resumed.requests:
            contents = [m.get("content") for m in request["messages"]]
            assert contents.count(warning) == 1 and sum(content.count(prose) for content in contents) == 1

        before = store.fork_session(current["id"], session["head"], current["revision"])
        after = store.fork_session(current["id"], current["head"], current["revision"])
        for branch, expected in ((before, 0), (after, 1)):
            history, snapshot = branch["messages"], branch["snapshot"]
            rollover(snapshot["story"], history, None, 0)
            settings = store.settings()
            for strategy in ("new_context", "openai_compact"):
                settings.context_strategy = strategy
                compiled = compile_window(
                    store.session_card(branch["id"])["document"],
                    branch,
                    history,
                    snapshot,
                    "继续",
                    settings,
                    [],
                    trace=load_trace(store, branch["id"], history),
                )
                assert [m.get("content") for m in compiled["messages"]].count(warning) == expected
    finally:
        await service.close()


async def test_empty_story_can_continue_after_detaching_history(story):
    store, session = story
    session = store.update_session(session["id"], 0, head=None)
    service = runtime(store)
    try:
        result, current = await turn(service, session, Model("全新的故事开始。"))
        assert result["status"] == "committed", result["error"]
        assert len(current["messages"]) == 2
        assert current["messages"][0]["parent"] is None
    finally:
        await service.close()


@pytest.mark.parametrize("channels", [["keyword"], ["bm25"], ["embedding"], ["keyword", "bm25", "embedding"]])
@pytest.mark.parametrize("rerank", [False, True])
def test_lore_tool_description_matches_enabled_retrieval(story, channels, rerank):
    from tavern.story.tools import tool_definitions

    store, session = story
    settings = store.settings()
    settings.retrieval.channels = channels
    settings.local_models.reranker_enabled = rerank
    definitions = tool_definitions(
        session,
        settings.story_config,
        settings=settings,
    )
    description = next(
        t["function"]["description"] for t in definitions if t["function"]["name"] == "recall_lore"
    )
    for channel, marker in (("keyword", "keyword"), ("bm25", "BM25"), ("embedding", "semantic")):
        assert (marker in description) == (channel in channels)
    assert ("Reranking orders" in description) == rerank
    assert "Previous-turn retrieval clues" not in description


async def test_empty_note_and_history_search_results_are_minimal(story):
    store, session = story
    service = runtime(store)
    model = Model(
        ("search_notes", {"query": "不存在的笔记"}),
        ("search_history", {"query": "绝不匹配的历史文本"}),
        "继续正文",
    )
    try:
        result, _ = await turn(service, session, model)
        assert result["status"] == "committed", result["error"]
        results = [json.loads(m["content"]) for m in model.requests[-1]["messages"] if m["role"] == "tool"]
        assert results == [{"ok": True, "data": {"matches": []}}] * 2
    finally:
        await service.close()


@pytest.mark.parametrize("status", ["active", "archived"])
async def test_note_update_and_reactivation_require_visible_version_after_rollover(story, status):
    from tavern.story.agent import StoryAgent
    from tavern.story.state import rollover

    store, session = story
    req = TurnRequest(text="继续", operation_id="note-read", expected_revision=0)
    tid, _ = store.create_turn(session["id"], req)
    owner = StoryAgent(
        store,
        tid,
        store.session_card(session["id"])["document"],
        session,
        session["messages"],
        copy.deepcopy(session["snapshot"]),
        req,
        None,
        store.settings().for_role("story"),
        {"id": "input", "role": "user", "raw": "继续"},
        None,
        output_id="pending-output",
    )
    old = {
        "key": "线索",
        "content": "保留旧线索和未决事项",
        "kind": "hypothesis",
        "status": status,
        "revision": 1,
        "sources": [],
    }
    owner.state["notes"]["线索"] = copy.deepcopy(old)

    async def call(name, **args):
        return await owner.tools.execute(name, json.dumps(args, ensure_ascii=False))

    with pytest.raises(ValueError, match="read_note"):
        await call("write_note", key="线索", content=old["content"] + "，新增猜想", kind="hypothesis")
    await call("read_note", key="线索")
    await call("write_note", key="线索", content=old["content"] + "，新增猜想", kind="hypothesis")
    assert owner.state["notes"]["线索"]["revision"] == 2
    assert owner.state["notes"]["线索"]["status"] == "active"
    await call("write_note", key="线索", content=old["content"] + "，再次修订", kind="hypothesis")
    rollover(owner.state, owner.history, written(owner.history, "保留交接"), 0)
    with pytest.raises(ValueError, match="read_note"):
        await call("write_note", key="线索", content=old["content"] + "，修正猜想", kind="hypothesis")
    await call("read_note", key="线索")
    await call("write_note", key="线索", content=old["content"] + "，修正猜想", kind="hypothesis")
    assert owner.state["notes"]["线索"]["revision"] == 4


async def test_repeated_regeneration_updates_notes_from_same_saved_baseline(story):
    store, session = story
    service = runtime(store)
    try:
        result, base = await turn(
            service,
            session,
            Model(
                ("write_note", {"key": "线索", "content": "旧线索", "kind": "hypothesis"}),
                ("write_note", {"key": "待办", "content": "旧待办", "kind": "plan"}),
                ("write_handoff", handoff("旧交接", through=None)),
                "前一回合",
            ),
        )
        assert result["status"] == "committed", result["error"]
        baseline = copy.deepcopy(base["snapshot"]["story"])
        current = base
        versions = []
        for index in range(3):
            model = Model(
                ("read_note", {"key": "线索"}),
                ("write_note", {"key": "线索", "content": f"旧线索，加候选{index}", "kind": "hypothesis"}),
                ("archive_note", {"key": "待办"}),
                ("write_handoff", handoff(f"旧交接，加候选{index}", through=None)),
                f"正文候选{index}",
            )
            result, current = await turn(service, current, model, mode="send" if index == 0 else "regenerate")
            assert result["status"] == "committed", result["error"]
            versions.append(current)
            state = current["snapshot"]["story"]
            assert state["notes"]["线索"]["revision"] == 2
            assert state["notes"]["待办"]["revision"] == 2
            assert state["handoff"]["revision"] == 2
            assert current["messages"][-2]["snapshot"]["story"] == baseline
            read_result = json.loads(
                next(m["content"] for m in reversed(model.requests[1]["messages"]) if m["role"] == "tool")
            )
            assert read_result["data"]["text"] == "旧线索"
            assert "旧交接" in json.dumps(model.requests[0]["messages"], ensure_ascii=False)
            assert f"候选{index - 1}" not in json.dumps(model.requests[0]["messages"], ensure_ascii=False)
        for version in versions:
            current = store.update_session(current["id"], current["revision"], head=version["head"])
            assert current["snapshot"]["story"] == version["snapshot"]["story"]
    finally:
        await service.close()


def test_tool_references_stay_stable_when_documents_are_reordered(story):
    from tavern.story.agent import StoryAgent

    store, session = story
    document = {
        "name": "角色",
        "description": "literal @D1",
        "character_book": {
            "entries": [
                {"id": "a" * 32, "keys": ["一"], "content": "一"},
                {"id": "b" * 32, "keys": ["二"], "content": "二"},
            ]
        },
    }
    req = TurnRequest(text="当前输入", operation_id="refs", expected_revision=0)
    tid, _ = store.create_turn(session["id"], req)
    snapshot = copy.deepcopy(session["snapshot"])

    def agent(doc):
        return StoryAgent(
            store,
            tid,
            doc,
            session,
            session["messages"],
            snapshot,
            req,
            None,
            store.settings().for_role("story"),
            {"id": "input", "role": "user", "raw": "输入"},
            None,
            output_id="pending-output",
        )

    first = agent(document)
    handle = first.model_view.forward["a" * 32]
    assert handle != "@D1"
    assert first.lore_refs()["L1"] == "a" * 32
    changed = copy.deepcopy(document)
    changed["character_book"]["entries"].reverse()
    second = agent(changed)
    assert second.model_view.restore(handle) == "a" * 32
    assert second.lore_refs()["L1"] == "a" * 32


async def test_prompt_tags_and_tool_contracts_reach_model(story):
    from tavern.story.config import STORY_PROMPT
    from tavern.story.tools import SPECS

    store, session = story
    settings = store.settings()
    settings.story_config.handoff_tokens = 1536
    settings.story_config.note_tokens = 3072
    store.save_settings(settings)
    service = runtime(store)
    model = Model(("write_handoff", handoff("约定仍待兑现", through=None)), "她点头。")
    try:
        result, _ = await turn(service, session, model, update_variables=False, allow_content_edit=False)
        assert result["status"] == "committed", result["error"]
        wire = model.requests[-1]
        assert wire["messages"][0]["content"] == STORY_PROMPT
        assert "剧情工具协议" in wire["messages"][1]["content"]
        assert wire["messages"][2]["content"].startswith("本次上下文窗口上限为")
        assert all(name not in STORY_PROMPT for name in SPECS)
        assert any(
            m.get("content", "").startswith("<user_character>\n用户：")
            and m["content"].endswith("\n</user_character>")
            for m in wire["messages"]
        )
        # The successful write is already visible in its tool exchange; do not
        # require a duplicate runtime handoff frame in the same window.
        assert not any(m.get("content", "").startswith("<tavern_memory>") for m in wire["messages"])
        assert "约定仍待兑现" in json.dumps(wire["messages"], ensure_ascii=False)
        assert not any(
            "约定仍待兑现" in m.get("content", "") for m in wire["messages"] if m["role"] == "system"
        )
        assert any("当前用户输入引用 H2" in m.get("content", "") for m in wire["messages"])
        definitions = {t["function"]["name"]: t["function"] for t in wire["extra_body"]["tools"]}
        from tavern.novel.tools import MAIN_SPECS

        assert set(definitions) == set(SPECS) - {"write_plot"} - set(MAIN_SPECS) - set(
            session["disabled_tools"]
        )
        assert (
            "When variable updates are authorized, submit at least one successful patch this turn"
            in definitions["patch_state"]["description"]
        )
        assert (
            "validation failures may be corrected and retried and do not count as success"
            in definitions["patch_state"]["description"]
        )
        assert not any(
            m.get("content", "").startswith("本轮须至少成功调用一次 patch_state") for m in wire["messages"]
        )
        assert "1536 tokens" in definitions["new_context"]["description"]
        assert "3072 tokens" in definitions["write_note"]["description"]
        assert "Call alone" in definitions["new_context"]["description"]
        assert set(definitions["new_context"]["parameters"]["properties"]) == {"handoff", "keep_recent"}
        assert "handoff" not in definitions["new_context"]["parameters"].get("required", [])
        assert "current" in definitions["write_handoff"]["parameters"]["properties"]
        assert "offset" not in definitions["read_history"]["parameters"]["properties"]
        assert "Note contents are not automatically injected" in definitions["search_notes"]["description"]
    finally:
        await service.close()


def test_constant_and_retained_lore_have_same_tag_without_mutating_storage(story):
    store, session = story
    document = {
        "name": "向导",
        "character_book": {
            "entries": [
                {"id": "constant", "content": "常驻背景", "constant": True, "enabled": True},
                {"id": "retained", "content": '动态背景\n"下一句"'},
                {"id": "disabled", "content": "已停用", "enabled": False},
            ]
        },
    }
    snapshot = copy.deepcopy(session["snapshot"])
    snapshot["lore_injections"] = [
        {"id": eid, "content": body, "title": "背景", "anchor_id": session["head"]}
        for eid, body in (("retained", '动态背景\n"下一句"'), ("disabled", "已停用"), ("unmounted", "已卸载"))
    ]
    compiled = compile_window(document, session, session["messages"], snapshot, "继续", store.settings(), [])
    lore = [m for m in compiled["trace"] if m["source"].startswith("lore:")]
    assert {m["content"] for m in lore} == {
        "<lorebook>\n常驻背景\n</lorebook>",
        '<lorebook>\n{"source":"runtime_lore_injection","ref":"L2","text":"动态背景\\n\\"下一句\\""}\n</lorebook>',
    }
    assert [row["id"] for row in compiled["next_lore_injections"]] == ["retained"]
    assert len(snapshot["lore_injections"]) == 3


def test_story_window_places_current_input_before_dynamic_context(story):
    store, session = story
    snapshot = copy.deepcopy(session["snapshot"])
    snapshot["lore_injections"] = [
        {"id": "current", "content": "本轮背景", "title": "背景", "anchor_id": "current-input"},
        {"id": "second", "content": "补充背景", "title": "背景二", "anchor_id": "current-input"},
    ]
    compiled = compile_window(
        {
            "name": "向导",
            "post_history_instructions": "作者补充",
            "character_book": {
                "entries": [{"id": "current", "content": "本轮背景"}, {"id": "second", "content": "补充背景"}]
            },
        },
        session,
        session["messages"],
        snapshot,
        "继续",
        store.settings(),
        [],
        input_id="current-input",
        require_state_patch=True,
        instruction="本轮重写要求",
    )
    sources = [item["source"] for item in compiled["trace"]]
    last_history = max(i for i, source in enumerate(sources) if source == "history")
    assert sources[last_history + 1 :] == [
        "lore:current",
        "lore:second",
        "input",
        "turn_variable_instruction",
        "mvu_rules",
        "post",
        "turn_instruction",
        "regenerate_instruction",
        "context_status",
    ]


@pytest.mark.parametrize(
    "window_number, notes, expected",
    [
        (1, {}, "有效 0 条，已归档 0 条"),
        (2, {"old": {"status": "archived", "content": "不可自动注入的归档内容"}}, "有效 0 条，已归档 1 条"),
        (3, {"old": {"status": "archived"}, "new": {"status": "active"}}, "有效 1 条，已归档 1 条"),
    ],
)
def test_explicit_window_and_memory_inventory(story, window_number, notes, expected):
    store, session = story
    snapshot = copy.deepcopy(session["snapshot"])
    snapshot["story"]["window"]["number"] = window_number
    snapshot["story"]["notes"] = notes
    result = compile_window(
        store.session_card(session["id"])["document"],
        session,
        session["messages"],
        snapshot,
        "继续",
        store.settings(),
        [],
    )
    status = next(m["content"] for m in result["trace"] if m["source"] == "context_status")
    assert expected in status
    assert f"当前第 {window_number} 个" in status
    assert "总计" not in status and "还可调用模型" not in status
    assert "无需搜索" not in status and "尚未换窗" not in status
    assert "不可自动注入的归档内容" not in str(result["messages"])
    assert [m["position"] for m in result["trace"]] == list(range(len(result["messages"])))


def test_pressure_notice_changes_only_with_actionable_state(story, monkeypatch):
    store, session = story
    settings = store.settings().for_role("story")
    settings.story_config.pressure_ratio = 0.7
    settings.context_tokens = 20000
    settings.reply_tokens = 128
    document = {"name": "向导", "description": "背景。" * 1000}
    snapshot = copy.deepcopy(session["snapshot"])
    args = (document, session, [], snapshot, "继续", settings, [])
    probe = compile_window(*args, input_id="current-input")
    assert not probe["rollover_required"]
    measured = [14400]
    monkeypatch.setattr("tavern.story.context.context_tokens", lambda *_: measured[0])
    continuation = []

    def compile_current():
        result = compile_window(*args, input_id="current-input", continuation=continuation)
        continuation.extend(result["context_additions"])
        return result

    def read_result(call_id, text):
        continuation.extend(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "read_state", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps({"text": text}, ensure_ascii=False),
                },
            ]
        )

    pressure = compile_current()
    assert not pressure["rollover_required"]
    read_result("short-read", "读取状态")
    continued = compile_current()
    assert pressure["messages"] == continued["messages"][: len(pressure["messages"])]
    assert not continued["context_additions"]

    complete_text = "完整资料。" * 2000 + "必须保留的结尾"
    read_result("long-read", complete_text)
    measured[0] = 20100
    overflow = compile_current()
    assert overflow["rollover_required"]
    assert continued["messages"] == overflow["messages"][: len(continued["messages"])]
    notices = [m for m in overflow["trace"] if m["source"] == "context_budget"]
    assert len(notices) == 2 and "强制换窗" in notices[-1]["content"]
    assert complete_text in next(
        m["content"] for m in overflow["messages"] if m.get("tool_call_id") == "long-read"
    )

    settings.context_tokens = 60000
    measured[0] = None
    cleared = compile_current()
    assert not cleared["rollover_required"]
    # Capacity is now declared in the fixed window header. Updating it rebuilds
    # that prefix and retires obsolete warnings, while retaining tool exchanges.
    assert cleared["context_ledger"]["rebuild_reason"] == "context_sources_changed"
    assert f"{settings.context_tokens} tokens" in cleared["messages"][2]["content"]
    assert not any(m["source"] == "context_budget" for m in cleared["trace"])
    assert complete_text in next(
        m["content"] for m in cleared["messages"] if m.get("tool_call_id") == "long-read"
    )
    assert compile_current()["messages"] == cleared["messages"]

    settings.context_tokens = 20000
    measured[0] = 14400
    pressure_again = compile_current()
    assert not pressure_again["rollover_required"]
    assert pressure_again["context_ledger"]["rebuild_reason"] == "context_sources_changed"
    notices = [m for m in pressure_again["context_additions"] if m.get("source") == "context_budget"]
    assert len(notices) == 1 and "窗口水位提醒" in notices[0]["content"]
    assert compile_current()["messages"] == pressure_again["messages"]


async def test_forced_rollover_vetoes_reply_and_mutations_then_resumes(story, monkeypatch):
    store, session = story
    settings = store.settings()
    settings.story.context_tokens = 16000
    settings.story.reply_tokens = 1024
    store.save_settings(settings)
    large = "旧场景细节。" * 6000
    # The real observation lifecycle is covered in test_domain; this fixture
    # drives the tool veto contract with an explicit previous measurement.
    monkeypatch.setattr(
        "tavern.story.context.context_tokens",
        lambda messages, *_: 16000 if any(large in (m.get("content") or "") for m in messages) else None,
    )
    with store.connection() as db:
        db.execute("UPDATE messages SET raw=?,model=? WHERE id=?", (large, large, session["head"]))
    session = store.session(session["id"])
    service = runtime(store)
    model = Model(
        ("write_handoff", handoff("这个操作也必须被否决", through=None)),
        ("new_context", {"handoff": handoff("换窗参数错误"), "keep_recent": 99}),
        ("new_context", {"handoff": handoff("新交接保留必要经历"), "keep_recent": 0}),
        "换窗后继续回应玩家。",
    )
    try:
        premature = Model("这条正文必须被否决")
        failed, _ = await turn(service, session, premature)
        assert failed["status"] == "error" and len(premature.requests) == 1
        assert store.story_progress(failed["id"])["story"] is None
        service.story.provider_factory = lambda: model
        resumed = service.story.submit(
            session["id"],
            TurnRequest(
                text=failed["request"]["text"],
                operation_id="rollover-resume",
                expected_revision=0,
                resume_turn_id=failed["id"],
            ),
        )
        await service.story.tasks[resumed["id"]]
        result, current = store.turn(resumed["id"]), store.session(session["id"])
        assert result["status"] == "committed", result["error"]
        assert current["messages"][-1]["raw"] == "换窗后继续回应玩家。"
        assert current_text(current["snapshot"]["story"]) == "新交接保留必要经历"
        assert current["snapshot"]["story"]["window"]["number"] == 2
        for request in [premature.requests[0], *model.requests[:3]]:
            assert request["extra_body"]["tool_choice"]["function"]["name"] == "new_context"
            assert request["extra_body"]["parallel_tool_calls"] is False
        assert model.requests[-1]["extra_body"]["tool_choice"] == "auto"
        assert model.requests[-1]["extra_body"]["parallel_tool_calls"] is True
        assert large in str(model.requests[0]["messages"])
        assert large not in str(model.requests[-1]["messages"])
        assert "我答应明天在钟楼见面" in str(model.requests[-1]["messages"])
        assert "已否决且未执行" in str(model.requests[1]["messages"])
        assert "这个操作也必须被否决" not in str(
            [m for m in model.requests[1]["messages"] if m["role"] == "system"]
        )
        assert not any(
            e["kind"] == "text" and e["payload"].get("text") == "这条正文必须被否决"
            for e in store.events(result["id"])
        )
    finally:
        await service.close()


async def test_provider_sends_complete_request_without_preflight_estimate(story, monkeypatch):
    import tavern.core.provider as provider_module

    store, _ = story
    settings = store.settings().for_role("story")
    settings.model, settings.api_key, settings.use_proxy = "test-model", "local", False
    settings.base_url = "http://127.0.0.1:9999/v1"
    settings.context_tokens, settings.reply_tokens = 8192, 1024
    requests = []

    def transport(request):
        requests.append(json.loads(request.content))
        return provider_module.httpx.Response(
            200,
            json={
                "id": "reply",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 1, "total_tokens": 101},
            },
        )

    original_client = provider_module.httpx.AsyncClient

    class MockClient(original_client):
        def __init__(self, **kwargs):
            kwargs["transport"] = provider_module.httpx.MockTransport(transport)
            super().__init__(**kwargs)

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", MockClient)
    captured = []
    provider = await make_provider(settings, captured.append)
    try:
        assert await provider._recover_from_overflow([], None) is None
        messages = [{"role": "user", "content": "history " * 12000}]
        response = await provider.chat_complete(messages)
        assert response.content == "ok"
        assert requests[0]["messages"] == messages
    finally:
        await provider.close()


async def test_responses_forced_rollover_tool_choice_matches_protocol(story):
    store, _ = story
    settings = store.settings().for_role("story")
    settings.api_mode, settings.model, settings.api_key = "responses", "test-model", "local"
    settings.kemini.enabled = True
    provider = await make_provider(settings)
    try:
        assert await provider._recover_from_overflow([], None) is None
        payload = await request_payload(
            provider,
            [{"role": "user", "content": "继续"}],
            extra_body={
                "tool_choice": {"type": "function", "function": {"name": "new_context"}},
                "parallel_tool_calls": False,
            },
        )
        assert payload["tool_choice"] == {"type": "function", "name": "new_context"}
        assert payload["parallel_tool_calls"] is False
        tools = [{"type": "function", "function": {"name": "new_context", "parameters": {"type": "object"}}}]
        provider.operation_purpose = "narrative"
        assert (
            provider._begin_kemini(
                tools,
                {
                    "_story_story": True,
                    "extra_body": {"tool_choice": {"type": "function", "function": {"name": "new_context"}}},
                },
            )
            == tools
        )
        assert provider._kemini is None
    finally:
        await provider.close()
