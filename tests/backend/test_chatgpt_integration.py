import asyncio
import json
import zipfile

import httpx
import pytest

from tavern.application.api import create_app
from tavern.application.service import StoryService
from tavern.character.card_author import CardAuthorService
from tavern.chatgpt import API_ROOT
from tavern.chatgpt.errors import ChatGPTError
from tavern.core.models import CardAuthorRequest, SessionCreate, TurnRequest
from tavern.storage.backup import backup, restore
from tavern.storage.store import Store, uid
from tavern.storage.transfer import ExportSelection, export_package, read_package
from tests.backend.chatgpt_fixtures import (
    ACCESS,
    CLIENT,
    REFRESH,
    IdentityFixture,
    completed,
    seed_account,
    sse,
)


def connected_store(root):
    store = Store(root)
    identity = IdentityFixture()
    store._chatgpt_accounts = identity.service(root)
    account_id, _ = seed_account(store.chatgpt)
    doc = store.settings_document()
    provider = doc.shared.providers[0].model_copy(deep=True, update={"id": "official"})
    doc.shared.providers.append(provider)
    provider.auth_mode, provider.chatgpt_account_id, provider.use_proxy = (
        "chatgpt_subscription",
        account_id,
        False,
    )
    doc.shared.network.api_proxy = False
    doc.story.default_channel = "chatgpt"
    doc.story.official_model = doc.story.model.model_copy(deep=True)
    for profile, name in (
        (doc.story.official_model, "fixture-full"),
        (doc.shared.card_author, "fixture-editor"),
    ):
        profile.provider_id = provider.id
        profile.model = name
    doc.story.tools.auto_retrieval = False
    store.save_settings(doc)
    return store, identity, account_id


def story(store):
    """Seed an existing official story in local mode for handoff and mode-switch tests."""
    card = store.import_card(
        json.dumps({"name": "旅人", "first_mes": "你站在门前。", "description": "完整的人物设定"}).encode(),
    )
    session = store.new_session(SessionCreate(card_id=card["id"]))
    with store.connection() as db:
        db.execute("UPDATE sessions SET context_strategy='new_context' WHERE id=?", (session["id"],))
    return card, store.session(session["id"])


async def test_story_uses_subscription_and_commits_only_completed_rounds(tmp_path):
    store, _, _ = connected_store(tmp_path)
    _, session = story(store)
    calls = []
    fail = False

    def model(request):
        body = json.loads(request.content)
        calls.append(body)
        assert str(request.url) == API_ROOT + "/responses"
        assert body["stream"] is True and body["store"] is False
        assert not {"max_output_tokens", "temperature", "top_p", "metadata"} & body.keys()
        if fail:
            return sse(
                events=[
                    {"type": "response.output_text.delta", "delta": "未完成的剧情"},
                    {
                        "type": "response.failed",
                        "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded"}},
                    },
                ]
            )
        if len(calls) == 1:
            return sse(completed("", [("read_history", {"ref": "H1"})]))
        if len(calls) == 2:
            return sse(completed("", [("begin_story", {})]))
        if len(calls) == 3:
            return sse(completed("她推开门，完整的故事继续。"))
        return sse(completed(""))

    store.chatgpt.http_transport = httpx.MockTransport(model)
    runtime = StoryService(store)
    try:
        turn = runtime.story.submit(
            session["id"], TurnRequest(text="我走进门。", operation_id="success", expected_revision=0)
        )
        await runtime.story.tasks[turn["id"]]
        saved = store.turn(turn["id"])
        assert saved["status"] == "committed", saved.get("error")
        current = store.session(session["id"])
        assert current["messages"][-1]["raw"] == "她推开门，完整的故事继续。"
        assert all(body["model"] == "fixture-full" for body in calls)
        assert len(calls) == 4
        for body in calls:
            assert body["tool_choice"] == "auto"
            assert [item["role"] for item in body["input"][:3]] == ["developer"] * 3
            assert body["input"][0]["content"] == store.settings().story_system_prompt
            assert body["input"][1]["content"].startswith("# 剧情工具协议")
            assert body["input"][2]["content"].startswith("本次上下文窗口上限为")
            assert body["tools"][0]["type"] == "namespace"
            assert body["tools"][0]["name"] == "tavern"
            assert all("tools" not in item for item in body["input"])
        assert any(
            item.get("type") == "function_call_output" and item.get("namespace") == "tavern"
            for item in calls[1]["input"]
        )
        fail = True
        failed = runtime.story.submit(
            session["id"],
            TurnRequest(text="下一步。", operation_id="failure", expected_revision=current["revision"]),
        )
        await runtime.story.tasks[failed["id"]]
        assert store.turn(failed["id"])["status"] != "committed"
        assert store.session(session["id"])["head"] == current["head"]
        assert store.session(session["id"])["snapshot"] == current["snapshot"]
        assert "subscription_sharing_usage_limit_exceeded" in store.turn(failed["id"])["error"]
        error_records = [
            event["payload"]
            for event in store.events(failed["id"])
            if event["kind"] == "provider_response" and event["payload"].get("error")
        ]
        assert error_records[-1]["error"]["request_id"] == "fixture-request"
        assert error_records[-1]["error"]["code"] == "subscription_sharing_usage_limit_exceeded"
        assert ACCESS not in json.dumps(store.events(turn["id"]))
    finally:
        await runtime.close()


async def test_card_author_uses_its_configured_subscription_account(tmp_path):
    store, _, _ = connected_store(tmp_path)
    requests = []

    def model(request):
        body = json.loads(request.content)
        requests.append(body)
        return sse(completed("编辑建议完成。" if body["model"] == "fixture-editor" else "嵌套与正文回复。"))

    store.chatgpt.http_transport = httpx.MockTransport(model)
    editor = CardAuthorService(store)
    workspace = editor.edits.create_conversation()
    try:
        task = editor.submit(
            workspace["id"],
            CardAuthorRequest(
                text="请提供角色设定建议，不修改卡片。",
                expected_revision=workspace["revision"],
                operation_id=uid(),
            ),
            legacy=False,
        )
        await editor.tasks[task["id"]]
        result = editor.edits.run(task["id"])
        assert result["status"] == "completed", result.get("error")
        assert requests[0]["model"] == "fixture-editor" and requests[0]["tools"][0]["name"] == "tavern"
    finally:
        await editor.close()


async def test_card_author_native_edits_check_reads_and_resume_as_portable_calls(tmp_path):
    from tests.backend.test_card_author import import_fixture

    store, _, _ = connected_store(tmp_path)
    doc = store.settings_document()
    doc.shared.openai_text_tools = True
    doc.shared.card_author.model = "gpt-6.3-astra"
    store.save_settings(doc)
    editor = CardAuthorService(store)
    card = import_fixture(store)
    ws = editor.edits.create(card["id"])
    header = '{"card_ref":"C1","path":"/description","comment":"示例文本"}'
    malformed = header + "\n未知编号 @D9999，未收到结束标记"
    text = '<section data-name="{{user}}">\r\n旧句。\r\n</section>\n'
    replacement = r"她说：“早。” <code>/^\s*$/g</code>"
    change = '{"card_ref":"C1","ref":"/description","old_text":"旧句。","comment":"只改一句"}'
    handoff = '  {"保留":"这是笔记，不是参数"}\n\n下轮检查 C1。\n'

    def custom(index, name, raw):
        payload = completed("")
        payload["output"].append(
            {
                "type": "custom_tool_call",
                "namespace": "tavern",
                "id": f"item-{index}",
                "call_id": f"call-{index}",
                "status": "completed",
                "name": name,
                "input": raw,
            }
        )
        return sse(payload)

    replies = iter(
        [
            custom(1, "set_text_field", header + "\n未经读取\n*** End Text"),
            sse(completed("", [("read_field", {"card_ref": "C1", "path": "/description"})])),
            custom(2, "set_text_field", malformed),
            custom(3, "set_text_field", header + "\n" + text + "\n*** End Text\n"),
            custom(4, "edit_document_text", change + "\n" + replacement + "\n*** End Text"),
            custom(5, "write_handoff", handoff),
            sse(events=[{"type": "response.output_text.delta", "delta": "中断"}]),
            sse(completed("已修改草稿，等你审阅。")),
        ]
    )
    requests = []

    def route(request):
        requests.append(json.loads(request.content))
        return next(replies)

    store.chatgpt.http_transport = httpx.MockTransport(route)

    async def run(text, resume=None):
        task = editor.submit(
            ws["id"],
            CardAuthorRequest(
                text=text, expected_revision=ws["revision"], operation_id=uid(), resume_run_id=resume
            ),
            legacy=False,
        )
        await editor.tasks[task["id"]]
        return editor.edits.run(task["id"])

    try:
        first = await run("编辑设定")
        assert first["status"] == "error" and len(requests) == 7
        assert editor.edits.get(ws["id"])["document"] == card["document"]
        specs = requests[0]["tools"][0]["tools"]
        assert {s["name"] for s in specs if s["type"] == "custom"} == {
            "set_text_field",
            "edit_document_text",
            "new_context",
            "write_handoff",
        }
        assert not requests[0]["parallel_tool_calls"]
        native = requests[-1]["input"]
        results = {
            item["call_id"]: json.loads(item["output"])
            for item in native
            if item.get("type") == "custom_tool_call_output"
        }
        assert "完整读取" in results["call-1"]["error"]
        assert "*** End Text" in results["call-2"]["error"]
        assert all("error" not in results[f"call-{i}"] for i in (3, 4, 5))
        assert next(i["input"] for i in native if i.get("call_id") == "call-5") == handoff

        doc.shared.openai_text_tools = False
        store.save_settings(doc)
        resumed = await run("", first["id"])
        assert resumed["status"] == "completed", resumed["error"]
        assert not any(e["kind"] == "tool_started" for e in editor.edits.events(resumed["id"]))
        assert all(s["type"] == "function" for s in requests[-1]["tools"][0]["tools"])
        history = requests[-1]["input"]
        assert not any(i.get("type", "").startswith("custom_") for i in history)
        assert (
            json.loads(next(i["arguments"] for i in history if i.get("call_id") == "call-3"))["text"] == text
        )
        assert sum(i.get("type") == "function_call_output" for i in history) == 6
        current = editor.edits.conversation(ws["id"])
        trace = editor.edits.message_trace(ws["id"], editor.edits.messages(ws["id"])[-1])
        rejected = next(c for row in trace for c in row.get("tool_calls", []) if c["id"] == "call-2")
        assert json.loads(rejected["function"]["arguments"]) == {"input": malformed}
        assert current["state"]["handoff"] == handoff
        assert current["cards"][0]["document"]["description"] == text.replace("旧句。", replacement)
        assert store.card(card["id"])["document"] == card["document"]
    finally:
        await editor.close()


async def test_catalog_probe_and_local_api_do_not_leak_credentials(tmp_path):
    app = create_app(tmp_path)
    # Install synthetic credentials in the very same manager used by all registered routes.
    identity = IdentityFixture()
    accounts = app.state.store.chatgpt
    accounts.http_transport, accounts.browser_open = httpx.MockTransport(identity), identity.browser
    account_id, _ = seed_account(accounts)
    store = app.state.store
    doc = store.settings_document()
    provider = doc.shared.providers[0].model_copy(deep=True, update={"id": "official"})
    doc.shared.providers.append(provider)
    provider.auth_mode, provider.chatgpt_account_id, provider.use_proxy = (
        "chatgpt_subscription",
        account_id,
        False,
    )
    doc.shared.network.api_proxy = False
    doc.story.official_model = doc.story.model.model_copy(
        update={"provider_id": "official", "model": "fixture"}
    )
    doc.shared.advisor.official_model = doc.story.official_model.model_copy(update={"model": "consult"})
    doc.story.default_channel = "chatgpt"
    store.save_settings(doc)
    identity.catalog = [
        {"slug": "z-last-alphabetically", "display_name": "首选模型", "visibility": "list"},
        {"slug": "hidden", "display_name": "隐藏", "visibility": "hide"},
        {"slug": "a-first-alphabetically", "display_name": "第二模型", "visibility": "list"},
    ]

    async def route(request):
        if str(request.url) == API_ROOT + "/responses":
            body = json.loads(request.content)
            assert body["input"][3]["role"] == "developer"
            return sse(completed("TAVERN_MID_42"))
        return await identity(request)

    accounts.http_transport = httpx.MockTransport(route)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as api:
        assert (
            await api.post(
                "/api/auth/chatgpt/login",
                json={"provider_id": "official"},
                headers={"sec-fetch-site": "cross-site"},
            )
        ).status_code == 403
        public = (await api.get("/api/auth/chatgpt/accounts")).json()
        assert public["accounts"][0]["plan_enabled"] is True
        before = (await api.get("/api/settings")).json()
        catalog = await api.post(
            "/api/settings/models",
            json={"provider_id": "official", "api_mode": "anthropic", "api_path": "untrusted"},
        )
        assert catalog.status_code == 200, catalog.text
        assert catalog.json()["models"] == ["z-last-alphabetically", "a-first-alphabetically"]
        assert catalog.json()["model_details"][0]["display_name"] == "首选模型"
        assert (
            await api.get("/api/settings/models", params={"provider_id": "official"})
        ).json() == catalog.json()
        probe = await api.post("/api/settings/probe?role=story", json={})
        assert probe.status_code == 200, probe.text
        assert probe.json()["capability"] == "accepted"
        # A connected SIWC profile must be compared with its live grant, not a
        # credentials-free settings projection, when recording a consultation probe.
        advisor = await api.post("/api/settings/probe?role=advisor&channel=chatgpt", json={})
        assert advisor.status_code == 200, advisor.text
        assert store.settings_document().shared.advisor.official_model.capability == "accepted"
        editor = (await api.post("/api/settings/edit-sessions", json={})).json()
        for value in (public, before, editor, probe.json(), advisor.json(), catalog.json()):
            assert all(
                secret not in json.dumps(value)
                for secret in (ACCESS, REFRESH, CLIENT, "fixture-id-token-only")
            )
        assert (await api.delete(f"/api/auth/chatgpt/accounts/{account_id}")).status_code == 400
        assert (await api.post(f"/api/auth/chatgpt/accounts/{account_id}/logout", json={})).status_code == 200
        assert (await api.get("/api/settings/models", params={"provider_id": "official"})).json()[
            "models"
        ] == []
        assert (await api.post("/api/settings/probe?role=story", json={})).json()[
            "code"
        ] == "sign_in_required"
    await accounts.close()


def test_settings_backups_exports_and_release_filters_exclude_oauth_material(tmp_path):
    from tools.package_release import publishable

    store, _, account_id = connected_store(tmp_path / "source")
    with store.chatgpt.vault.locked():
        host_id = store.chatgpt.vault.load()["host_id"]
    archive = tmp_path / "backup.zip"
    backup(store, archive)
    exported = export_package(store, ExportSelection(include_api_keys=True))
    package, _ = read_package(exported, store)
    secrets = (ACCESS, REFRESH, CLIENT, "fixture-id-token-only", host_id)
    assert all(secret not in json.dumps(package) for secret in secrets)
    with zipfile.ZipFile(archive) as zipped:
        assert not any(".chatgpt" in name for name in zipped.namelist())
        raw = b"".join(zipped.read(name) for name in zipped.namelist())
        assert all(secret.encode() not in raw for secret in secrets)
    restored = restore(archive, tmp_path / "restored")
    assert restored.settings().chatgpt_account_id == account_id
    assert restored.chatgpt.public()["accounts"] == []
    with pytest.raises(ChatGPTError, match="account_missing"):
        restored.chatgpt.require_account(account_id)
    from pathlib import Path

    assert not publishable(Path("src/tavern/.chatgpt/accounts.json"))
    assert not publishable(Path("src/tavern/.chatgpt/accounts.dat"))
    assert publishable(Path("src/tavern/chatgpt/service.py"))


async def test_operation_snapshot_cannot_silently_take_new_authorization(tmp_path):
    from tavern.core.provider import make_provider

    store, _, account_id = connected_store(tmp_path)
    snapshot = store.settings()
    generation = snapshot._auth_generation
    seed_account(store.chatgpt, account_id=account_id)
    assert store.settings()._auth_generation != generation
    for role in ("story", "card_author"):
        config = snapshot.for_role(role)
        assert config._auth_generation == generation
        with pytest.raises(ChatGPTError, match="sign_in_required"):
            await make_provider(config)


async def test_account_bound_in_another_window_during_logout_cannot_be_deleted(tmp_path):
    app = create_app(tmp_path)
    store, identity = app.state.store, IdentityFixture()
    config = store.settings_document()
    config.shared.network.api_proxy = False
    store.save_settings(config)
    account_id, _ = seed_account(store.chatgpt)
    revoking, release = asyncio.Event(), asyncio.Event()

    async def route(request):
        if request.url.path.endswith("/revoke"):
            revoking.set()
            await release.wait()
        return await identity(request)

    store.chatgpt.http_transport = httpx.MockTransport(route)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        deleting = asyncio.create_task(client.delete(f"/api/auth/chatgpt/accounts/{account_id}"))
        await asyncio.wait_for(revoking.wait(), 3)
        config.shared.providers.append(
            config.shared.providers[0].model_copy(
                update={
                    "id": "official",
                    "auth_mode": "chatgpt_subscription",
                    "chatgpt_account_id": account_id,
                }
            )
        )
        store.save_settings(config)
        release.set()
        response = await asyncio.wait_for(deleting, 3)
    assert response.status_code == 400 and "保留注册记录" in response.json()["detail"]
    assert store.chatgpt._read(account_id)["tokens"] is None
    assert store.chatgpt.public()["accounts"][0]["status"] == "signed_out"
