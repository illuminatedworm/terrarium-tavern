"""Final SDK projections, persistent owner settings, and in-flight adapter changes."""

import asyncio
import copy
import json

import httpx
import pytest
from pydantic import ValidationError

from tavern.application.api import create_app
from tavern.character.card_author import CardAuthorService
from tavern.core.message_adapter import (
    APIS,
    MessageAdapterConfig,
    adapt_messages,
    bind_adapter,
    catalog,
    rule_for,
    runtime_messages,
)
from tavern.core.models import SessionCreate, Settings
from tavern.scripting.model_transport import ModelTransport
from tavern.scripting.protocols import native_messages
from tavern.storage.store import Conflict, Store
from tests.support.history_labels import strip_label
from tests.support.model_transport import request_payload


def config(**rules):
    return {"version": 1, "mappings": {"chat_completions": rules}}


def story(tmp_path):
    store = Store(tmp_path)
    card = store.import_card(b'{"name":"fixture","first_mes":"Opening"}')
    return store, store.new_session(SessionCreate(card_id=card["id"]))


def handoff_messages():
    return runtime_messages(
        [
            {"role": "system", "message_type": "root_system", "content": "Rules"},
            {"role": "system", "message_type": "handoff", "content": "V1"},
            {"role": "user", "content": "Continue"},
            {"role": "system", "message_type": "handoff", "content": "V2", "runtime_phase": "body"},
        ]
    )


def test_removed_call_notifications_are_purged_from_settings_and_catalog():
    original = {
        "mappings": {
            api: {
                "last_call_notice": {"role": "user", "wrap": True},
                "compat:last_call_notice:assistant": {"role": "assistant", "wrap": False},
                "call_budget": {"role": "system", "wrap": True},
                "handoff": {"role": "user", "wrap": False},
            }
            for api in APIS
        }
    }
    before = copy.deepcopy(original)
    cleaned = MessageAdapterConfig.model_validate(original).model_dump()
    assert cleaned["mappings"] == {api: {"handoff": {"role": "user", "wrap": False}} for api in APIS}
    assert original == before
    for lane in ("story", "card_author"):
        assert not {"call_budget", "last_call_notice"} & {item["id"] for item in catalog(lane)}


@pytest.mark.parametrize("kind", ["story", "editor"])
async def test_reopen_cleans_persisted_call_notification_mappings(tmp_path, kind):
    store, session = story(tmp_path)
    editor = CardAuthorService(store)
    try:
        owner = session["id"] if kind == "story" else editor.edits.create_conversation()["id"]
        lane = "story" if kind == "story" else "card_author"
        saved = {lane: config(last_call_notice={"role": "user", "wrap": True})}
        with store.connection() as db:
            db.execute(
                "UPDATE message_adapter_configs SET config=? WHERE owner_kind=? AND owner_id=?",
                (json.dumps(saved), kind, owner),
            )
        reopened = Store(store.root)
        result = reopened.message_adapter_settings(kind, owner)
        assert result["config"][lane]["mappings"] == {"chat_completions": {}}
        assert result["revision"] == 1
        assert "last_call_notice" not in str(result)
        assert reopened.message_adapter(kind, owner, lane)["config"] == result["config"][lane]
        with reopened.connection() as db:
            persisted = db.execute(
                "SELECT config FROM message_adapter_configs WHERE owner_kind=? AND owner_id=?", (kind, owner)
            ).fetchone()["config"]
        assert "last_call_notice" not in persisted
        assert Store(store.root).message_adapter_settings(kind, owner)["revision"] == 1
    finally:
        await editor.close()


@pytest.mark.parametrize("api", APIS)
def test_configurable_message_defaults_follow_protocol_across_lanes(api):
    expected = "user" if api == "gemini" else "system"

    for lane in ("story", "card_author", "advisor"):
        user_defaults = set()
        if api == "anthropic" and lane == "story":
            user_defaults = {"roleplay_draft", "turn_commit", "reply_correction", "ending"}
        elif lane == "card_author":
            user_defaults = {
                "editor_overview",
                "editor_briefs",
                "editor_handoff",
                "editor_persona_attachments",
                "editor_persona_changes",
                "editor_files",
            }
        settings = Settings(api_mode=api)
        settings._adapter_lane = lane
        directory = catalog(lane)
        configurable = {
            item["id"]: "user" if item["id"] in user_defaults else expected
            for item in directory
            if item["configurable"]
        }
        types = [item["id"] for item in directory if item["id"] not in ("user", "assistant", "tool")]
        updated_type = next(item["id"] for item in directory if item["configurable"])
        rows = runtime_messages(
            [{"role": "system", "message_type": name, "content": name} for name in types]
            + [
                {"role": "user", "content": "Continue"},
                {
                    "role": "assistant",
                    "content": "Reply",
                    "tool_calls": [{"id": "read", "function": {"name": "read_state", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "read", "content": "Result"},
                {"role": "system", "message_type": updated_type, "content": "Updated context"},
            ],
            lane,
        )
        projected, _, _ = adapt_messages(rows, settings)
        assert all(
            row["role"] == configurable[row["message_type"]]
            for row in projected
            if row["message_type"] in configurable
        )
        assert next(row for row in projected if row["message_type"] == "root_system")["role"] == "system"
        assert [row["role"] for row in projected if row["message_type"] in ("user", "assistant", "tool")] == [
            "user",
            "assistant",
            "tool",
        ]
        assert all(
            item["defaults"][api]["role"] == configurable[item["id"]]
            for item in directory
            if item["configurable"]
        )
        if lane == "story":
            legacy = runtime_messages(
                [
                    {"role": "user", "content": "Status", "_novel_status": True},
                    {"role": "user", "content": "Report", "_novel_mail": 1},
                ],
                lane,
            )
            assert [row["message_type"] for row in legacy] == ["novel_status", "novel_research"]
            settings.message_adapter = MessageAdapterConfig.model_validate(
                {"mappings": {api: {"novel_research": {"role": "assistant", "wrap": False}}}}
            )
            custom, _, _ = adapt_messages(legacy, settings)
            assert [(row["role"], row["content"]) for row in custom] == [
                (expected, "Status"),
                ("assistant", "Report"),
            ]
        if api == "gemini":
            _, contents, _ = native_messages(projected, api)
            assert all(row["role"] in ("user", "model") for row in contents)


@pytest.mark.parametrize("api", APIS)
def test_note_list_defaults_are_wrapped_and_mapping_is_reversible(api):
    settings = Settings(api_mode=api)
    messages = runtime_messages(
        [
            {"role": "system", "source": "character", "content": "Character"},
            {
                "role": "system",
                "source": "note_list",
                "content": "<tavern_note_list>\n线索/钟楼\n</tavern_note_list>",
            },
            {"role": "user", "source": "input", "content": "Continue"},
        ],
        "story",
    )
    original = copy.deepcopy(messages)
    defaults, _, _ = adapt_messages(messages, settings)
    expected = "user" if api == "gemini" else "system"
    assert defaults[1]["role"] == expected
    assert defaults[1]["content"] == "<tavern_note_list>\n线索/钟楼\n</tavern_note_list>"
    assert defaults[1]["runtime_phase"] == "header"
    directory_type = next(t for t in catalog("story") if t["id"] == "note_list")
    assert directory_type["configurable"] and not directory_type["appendable"]
    assert directory_type["defaults"][api] == {"role": expected, "wrap": True}
    assert all(t["id"] != "note_list" for lane in ("card_author", "advisor") for t in catalog(lane))
    settings.message_adapter = MessageAdapterConfig.model_validate(
        {"mappings": {api: {"note_list": {"role": "user", "wrap": False}}}}
    )
    projected, _, _ = adapt_messages(messages, settings)
    assert projected[1]["role"] == "user"
    assert projected[1]["content"] == "线索/钟楼"
    assert [m["message_type"] for m in projected] == ["character", "note_list", "user"]
    assert messages == original


def test_story_existing_owner_and_new_owner_inherit_protocol_defaults(tmp_path):
    store, existing = story(tmp_path)
    reopened = Store(store.root)
    new = reopened.new_session(SessionCreate(card_id=existing["card"]))
    configs = [reopened.settings_document().story.model.message_adapter.model_dump()]
    configs.extend(
        reopened.message_adapter("story", owner["id"], "story")["config"] for owner in (existing, new)
    )
    for item in catalog("story"):
        if item["configurable"]:
            for adapter in configs:
                assert {api: rule_for(item["id"], adapter, api, "story") for api in APIS} == item["defaults"]


@pytest.mark.parametrize("api", ["chat_completions", "responses", "anthropic", "gemini"])
async def test_same_type_has_one_sdk_role_and_labels_are_reversible(api):
    settings = Settings(
        model="fixture",
        api_mode=api,
        message_adapter={"mappings": {api: {"handoff": {"role": "user", "wrap": False}}}},
    )
    original = handoff_messages()
    before = copy.deepcopy(original)
    provider = ModelTransport(
        settings,
        "local-fixture",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500))),
    )
    try:
        body = await request_payload(provider, original)
        rows = body.get("messages", body.get("input", body.get("contents")))
        text = json.dumps(rows)
        assert "V1" in text and "V2" in text and "tavern_memory" not in text
        assert all(
            row["role"] == "user" for row in rows if "V1" in json.dumps(row) or "V2" in json.dumps(row)
        )
        assert "message_type" not in json.dumps(body) and "runtime_content" not in json.dumps(body)
        assert original == before
        settings.message_adapter.mappings[api]["handoff"].wrap = True
        assert "<tavern_memory>" in json.dumps((await request_payload(provider, original)))
    finally:
        await provider.close()


def test_managed_header_order_is_stable_across_mapping_changes_and_body_stays_put():
    messages = runtime_messages(
        [
            {"role": "system", "source": "rules", "content": "Rules"},
            {"role": "system", "source": "post", "content": "A"},
            {"role": "system", "source": "handoff", "content": "B"},
            {"role": "system", "source": "description", "content": "Character"},
            {"role": "user", "content": "Continue"},
            {"role": "system", "source": "handoff", "content": "B2", "runtime_phase": "body"},
        ]
    )
    settings = Settings(
        message_adapter=config(post={"role": "user", "wrap": True}, handoff={"role": "system", "wrap": True}),
    )
    first, reordered, _ = adapt_messages(messages, settings)
    assert [m["message_type"] for m in first[:4]] == [
        "root_system",
        "card_description",
        "handoff",
        "post",
    ]
    assert first[-1]["runtime_phase"] == "body" and first[-1]["content"].endswith("B2\n</tavern_memory>")
    settings.message_adapter = MessageAdapterConfig.model_validate(
        config(post={"role": "user", "wrap": False}, handoff={"role": "user", "wrap": False})
    )
    second, _, _ = adapt_messages(reordered, settings)
    assert [m["message_type"] for m in second[:4]] == [
        "root_system",
        "card_description",
        "post",
        "handoff",
    ]


def test_fixed_types_and_unknown_types_cannot_be_overridden():
    for name in ("root_system", "user", "tool", "assistant", "missing"):
        with pytest.raises((ValueError, ValidationError)):
            MessageAdapterConfig.model_validate(config(**{name: {"role": "user", "wrap": False}}))


@pytest.mark.parametrize(
    "api,role,accepted",
    [
        ("anthropic", "system", True),
        ("anthropic", "system", False),
        ("anthropic", "developer", True),
        ("anthropic", "developer", False),
        ("gemini", "system", None),
        ("gemini", "developer", None),
    ],
)
async def test_native_protocol_preserves_selected_roles_and_checks_genai_schema(api, role, accepted):
    settings = Settings(
        api_mode=api,
        model="fixture",
        base_url="https://fixture.test",
        use_proxy=False,
        message_adapter={"mappings": {api: {"handoff": {"role": role, "wrap": False}}}},
    )
    original = handoff_messages()
    if api == "gemini":
        from tavern.core.message_adapter import project_context

        original[1]["title"] = "初始状态"
        original[-1]["title"] = "更新状态"
        original = project_context({"trace": original}, settings)["runtime_messages"]
    before = copy.deepcopy(original)
    requests = []

    def route(request):
        requests.append(json.loads(request.content))
        if not accepted:
            return httpx.Response(400, json={"error": {"message": "fixture rejects selected role"}})
        payload = (
            {"model": "fixture", "stop_reason": "end_turn", "content": [{"type": "text", "text": "done"}]}
            if api == "anthropic"
            else {
                "modelVersion": "fixture",
                "candidates": [
                    {"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": "done"}]}}
                ],
            }
        )
        return httpx.Response(200, json=payload)

    provider = ModelTransport(
        settings, "local-fixture", http_client=httpx.AsyncClient(transport=httpx.MockTransport(route))
    )
    try:
        if api == "gemini":
            with pytest.raises(ValueError, match="正文仅支持 user / model") as error:
                await provider.chat_complete(original)
            title = "更新状态" if role == "system" else "初始状态"
            assert f"新一轮消息中的「交接笔记 · {title}」使用了不受支持的 role={role}" in str(error.value)
            assert "位置" not in str(error.value)
            assert requests == []
            assert original == before
            assert settings.message_adapter.mappings[api]["handoff"].role == role
            return
        if accepted:
            assert (await provider.chat_complete(original)).content == "done"
        else:
            with pytest.raises(httpx.HTTPStatusError) as error:
                await provider.chat_complete(original)
            assert error.value.response.status_code == 400
            assert error.value.response.json()["error"]["message"] == "fixture rejects selected role"
        assert len(requests) == 1
        rows = requests[0]["messages" if api == "anthropic" else "contents"]
        content_key = "content" if api == "anthropic" else "parts"
        assert [row["role"] for row in rows] == (["user", role] if role == "system" else [role, "user", role])
        expected_parts = [{"type": "text", "text": "V2"}] if api == "anthropic" else [{"text": "V2"}]
        assert rows[-1][content_key] == expected_parts
        if role == "developer":
            assert "V1" in json.dumps(rows[0])
        else:
            assert "V1" in json.dumps(requests[0]["system" if api == "anthropic" else "systemInstruction"])
        assert original == before
        assert settings.message_adapter.mappings[api]["handoff"].role == role
    finally:
        await provider.close()


def test_missing_adapters_are_backfilled_by_channel_without_replacing_existing_owners(tmp_path, monkeypatch):
    from tavern.character.card_author_store import EditorStore

    store, original = story(tmp_path)
    saved = {"story": config(handoff={"role": "assistant", "wrap": True})}
    store.save_message_adapter("story", original["id"], 0, saved)
    standard = store.new_session(SessionCreate(card_id=original["card"]))
    official = store.new_session(SessionCreate(card_id=original["card"], channel_origin="chatgpt"))
    editor = EditorStore(store).create_conversation()
    with store.connection() as db:
        db.execute("DELETE FROM message_adapter_configs WHERE owner_id<>?", (original["id"],))
    document = store.settings_document()
    document.story.model.message_adapter = MessageAdapterConfig.model_validate(
        config(handoff={"role": "user", "wrap": False})
    )
    document.story.official_model = None
    store.save_settings(document)
    reads = []
    load = store.settings_document

    def read(*, db=None):
        reads.append(db)
        return load(db=db)

    monkeypatch.setattr(store, "settings_document", read)
    store.initialize_message_adapters()
    assert len(reads) <= 2
    assert store.message_adapter("story", original["id"], "story") == {
        "revision": 1,
        "config": saved["story"],
    }
    assert (
        store.message_adapter("story", standard["id"], "story")["config"]
        == document.story.model.message_adapter.model_dump()
    )
    assert (
        store.message_adapter("story", official["id"], "story")["config"]
        == MessageAdapterConfig().model_dump()
    )
    assert (
        store.message_adapter("editor", editor["id"], "card_author")["config"]
        == document.shared.card_author.message_adapter.model_dump()
    )


def test_global_defaults_are_snapshotted_and_forks_and_reopen_are_independent(tmp_path):
    store, old = story(tmp_path)
    document = store.settings_document()
    document.story.model.message_adapter = MessageAdapterConfig.model_validate(
        config(handoff={"role": "user", "wrap": False})
    )
    store.save_settings(document)
    new = store.new_session(SessionCreate(card_id=old["card"]))
    assert store.message_adapter("story", old["id"], "story")["config"]["mappings"] == {}
    assert (
        store.message_adapter("story", new["id"], "story")["config"]["mappings"]["chat_completions"][
            "handoff"
        ]["role"]
        == "user"
    )
    saved = store.message_adapter_settings("story", old["id"])
    saved["config"]["story"] = config(handoff={"role": "assistant", "wrap": True})
    store.save_message_adapter("story", old["id"], 0, saved["config"])
    assert store.session(old["id"])["revision"] == 0
    fork = store.fork_session(old["id"], old["head"], 0)
    assert store.message_adapter("story", fork["id"], "story")["config"] == saved["config"]["story"]
    saved["config"]["story"] = config(handoff={"role": "user", "wrap": False})
    store.save_message_adapter("story", fork["id"], 0, saved["config"])
    assert (
        Store(store.root).message_adapter("story", old["id"], "story")["config"]["mappings"][
            "chat_completions"
        ]["handoff"]["role"]
        == "assistant"
    )
    with pytest.raises(Conflict):
        store.save_message_adapter("story", old["id"], 0, saved["config"])


@pytest.mark.parametrize("kind", ["story", "editor"])
async def test_next_sdk_call_uses_live_adapter_while_current_request_keeps_snapshot(tmp_path, kind):
    store, session = story(tmp_path)
    editor = CardAuthorService(store)
    try:
        owner = session["id"] if kind == "story" else editor.edits.create_conversation()["id"]
        lane = "story" if kind == "story" else "card_author"
        cfg = Settings(model="fixture", base_url="https://fixture.test", use_proxy=False)
        cfg._adapter_lane = lane
        bind_adapter(cfg, store, kind, owner)
        received, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def route(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                received.set()
                await release.wait()
            return httpx.Response(
                200,
                json={
                    "id": "fixture",
                    "model": "fixture",
                    "choices": [
                        {"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            )

        provider = ModelTransport(
            cfg, "local-fixture", http_client=httpx.AsyncClient(transport=httpx.MockTransport(route))
        )
        try:
            task = asyncio.create_task(provider.chat_complete(handoff_messages()))
            await asyncio.wait_for(received.wait(), 5)
            current = store.message_adapter_settings(kind, owner)
            current["config"][lane] = config(handoff={"role": "user", "wrap": False})
            store.save_message_adapter(kind, owner, 0, current["config"])
            release.set()
            await task
            await provider.chat_complete(handoff_messages())
            assert requests[0]["messages"][-1]["role"] == "system"
            assert requests[1]["messages"][-1] == {"role": "user", "content": "V2"}
        finally:
            release.set()
            await provider.close()
    finally:
        await editor.close()


async def test_owner_api_allows_running_turn_and_preserves_story_revision(tmp_path):
    app = create_app(tmp_path)
    store = app.state.store
    card = store.import_card(b'{"name":"fixture","first_mes":"Opening"}')
    session = store.new_session(SessionCreate(card_id=card["id"]))
    with store.connection() as db:
        db.execute(
            "INSERT INTO turns(id,session,operation,request,status,created) VALUES ('active',?,'active','{}','running',0)",
            (session["id"],),
        )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver"
        ) as client:
            path = f"/api/sessions/{session['id']}/message-adapter"
            old = (await client.get(path)).json()
            old["config"]["story"] = config(handoff={"role": "user", "wrap": False})
            saved = await client.put(path, json={"expected_adapter_revision": 0, "config": old["config"]})
            assert saved.status_code == 200 and saved.json()["revision"] == 1
            assert store.session(session["id"])["revision"] == 0
            assert (
                await client.put(path, json={"expected_adapter_revision": 0, "config": old["config"]})
            ).status_code == 409
    finally:
        await app.state.editor.close()
        await app.state.service.close()


async def test_story_tool_continuation_refreshes_adapter_and_commits_without_revision_conflict(tmp_path):
    from tavern.core.models import TurnRequest
    from tests.backend.test_story import runtime, story_reply

    store, session = story(tmp_path)
    document = store.settings_document()
    document.shared.providers[0].api_key = "local-fixture"
    document.shared.providers[0].base_url = "https://fixture.test"
    document.shared.network.api_proxy = False
    document.story.model.model = "fixture"
    document.story.tools.auto_retrieval = False
    store.save_settings(document)
    service = runtime(store)
    received, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def route(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            received.set()
            await release.wait()
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "read", "type": "function", "function": {"name": "read_state", "arguments": "{}"}}
                ],
            }
        else:
            message = story_reply("chat_completions", len(requests) - 2, "Narrative")["choices"][0]["message"]
        return httpx.Response(
            200,
            json={
                "id": "fixture",
                "model": "fixture",
                "choices": [
                    {"message": message, "finish_reason": "tool_calls" if len(requests) == 1 else "stop"}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    def factory():
        cfg = bind_adapter(store.settings().for_role("story"), store, "story", session["id"])
        return ModelTransport(
            cfg, "local-fixture", http_client=httpx.AsyncClient(transport=httpx.MockTransport(route))
        )

    service.story.provider_factory = factory
    try:
        turn = service.story.submit(
            session["id"], TurnRequest(text="Continue", operation_id="hot-adapter", expected_revision=0)
        )
        await asyncio.wait_for(received.wait(), 5)
        current = store.message_adapter_settings("story", session["id"])
        current["config"]["story"] = config(context_status={"role": "user", "wrap": True})
        store.save_message_adapter("story", session["id"], 0, current["config"])
        release.set()
        await service.story.tasks[turn["id"]]
        assert store.turn(turn["id"])["status"] == "committed", store.turn(turn["id"])["error"]
        assert store.session(session["id"])["revision"] == 1
        statuses = [
            [m for m in request["messages"] if "当前用户输入引用 H2" in m.get("content", "")]
            for request in requests
        ]
        assert len(statuses[0]) == len(statuses[1]) == 1
        assert statuses[0][0]["role"] == "system"
        assert all(
            m["role"] == "user" and m["content"].startswith("<tavern_context_status>") for m in statuses[1]
        )
        assert [m["tool_call_id"] for m in requests[1]["messages"] if m["role"] == "tool"] == ["read"]
    finally:
        release.set()
        await service.close()


def test_assistant_history_and_native_replay_preserve_original_text():
    from tavern.scripting.native_response import attachment, message_digest
    from tavern.scripting.protocols import openai_messages, response_input
    from tests.backend.test_card_context_blocks import compile_card

    text = "[H12]\n屏幕上的代号。\n[H13]\n她输入密码，门开了。"
    history = [
        {"id": "opening", "role": "assistant", "raw": "开场"},
        {"id": "user", "role": "user", "raw": "检查终端"},
        {"id": "reply", "role": "assistant", "raw": text},
    ]
    # A literal label is part of the story, never omitted from attachment validation.
    assert message_digest({"content": text}) != message_digest({"content": strip_label(text)})
    compiled = compile_card({"name": "测试"}, history)
    story = {m["message_id"]: m for m in compiled["trace"] if m.get("message_id")}
    assert story["opening"]["content"] == "开场"
    assert story["user"]["content"] == "[H2]\n检查终端"
    assert story["reply"]["content"] == text
    message = {"role": "assistant", "content": story["reply"]["content"]}
    assert openai_messages([message])[0]["content"] == text
    for api in ("anthropic", "responses"):
        items = (
            [
                {"type": "thinking", "thinking": "reasoning", "signature": "signed"},
                {"type": "text", "text": text},
            ]
            if api == "anthropic"
            else [
                {"type": "reasoning", "id": "reason", "encrypted_content": "encrypted"},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                },
            ]
        )
        payload = {"content" if api == "anthropic" else "output": items}
        native = {**message, "_native_response": attachment(payload, {"api": api}, message)}
        replayed = (
            native_messages([native], api)[1][0]["content"]
            if api == "anthropic"
            else response_input([native])
        )
        assert replayed == items
    parts = [{"text": text}, {"text": "signed text", "thoughtSignature": "signed"}]
    gemini = {**message, "reasoning_details": [{"provider": "gemini", "parts": parts}]}
    assert native_messages([gemini], "gemini")[1] == [{"role": "model", "parts": parts}]
