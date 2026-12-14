"""Private environment data never participates in editor instructions."""

import json

from httpx import ASGITransport, AsyncClient, MockTransport

from tavern.application.api import create_app
from tavern.character.card_author import CardAuthorService
from tavern.chatgpt.provider import ChatGPTProvider
from tavern.core.models import CardAuthorRequest
from tavern.search.retrieval_config import Provider
from tavern.storage.store import Store, dump
from tests.backend.test_card_author import ToolLLM
from tests.backend.test_card_authoring import run
from tests.backend.test_story_alignment import reply
from tests.support.model_transport import blocks, sse


async def test_old_environment_is_private_on_preview_rebuild_and_rollover(tmp_path):
    app = create_app(tmp_path)
    editor = app.state.editor
    wid = editor.edits.create_conversation()["id"]
    snapshot = {"system": "private-host", "local_time": "2026-10-15 19:30:45", "utc_offset": "UTC+8"}
    try:
        with editor.store.connection() as db:
            ws = editor.edits.load(db, wid)
            ws["environment"] = snapshot
            editor.edits.write(db, ws, increment=False)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            preview = await client.post(
                f"/api/card-author/conversations/{wid}/preview", json={"text": "讨论"}
            )
            preview.raise_for_status()
            assert "private-host" not in preview.text
        provider = ToolLLM([("new_context", {"content": "保持方向"})])
        assert (await run(editor, wid, provider))["status"] == "completed"
        assert all(x not in dump(provider.call_log) for x in snapshot.values())
        assert editor.edits.conversation(wid)["environment"] == snapshot
    finally:
        await editor.close()
        await app.state.service.close()


async def test_discard_keeps_history_without_reactivating_user_instructions(tmp_path):
    editor = CardAuthorService(Store(tmp_path))
    wid = editor.edits.create_conversation()["id"]
    editor.provider_factory = lambda: ToolLLM([])
    try:
        first = editor.submit(
            wid,
            CardAuthorRequest(text="作废的制卡要求", operation_id="one", expected_revision=0),
            legacy=False,
        )
        await editor.cancel(first["id"])
        editor.edits.discard(wid, 0)
        model = ToolLLM([("read_history", {"ref": "H1"})])
        assert (await run(editor, wid, model, "查看历史"))["status"] == "completed"
        assert "作废的制卡要求" not in dump(model.call_log[0])
        receipt = next(m for m in model.call_log[1] if m["role"] == "tool")
        assert json.loads(receipt["content"])["discarded"]
        assert "作废的制卡要求" in receipt["content"]
        assert "environment" not in editor.edits.conversation(wid)
    finally:
        await editor.close()


async def test_official_cloud_editor_shares_only_the_stable_opening_prefix(tmp_path, monkeypatch):
    store = Store(tmp_path)
    settings = store.settings_document()
    settings.shared.providers.append(Provider(id="official", auth_mode="openai_api_key", api_key="test"))
    profile = settings.shared.card_author
    profile.provider_id, profile.model = "official", "gpt-6.1-sol"
    profile.api_mode, profile.api_path = "responses", "v1"
    store.save_settings(settings)
    editor = CardAuthorService(store)
    bodies = []

    def route(request):
        bodies.append(json.loads(request.content))
        return sse("responses", reply("responses", blocks("responses", "完成")))

    async def factory(cfg, capture):
        return ChatGPTProvider(
            cfg, cfg.api_key, capture, http_client=AsyncClient(transport=MockTransport(route))
        )

    monkeypatch.setattr("tavern.character.card_author.make_provider", factory)
    try:
        for i in (1, 2):
            ws = editor.edits.create_conversation()
            task = editor.submit(
                ws["id"],
                CardAuthorRequest(text=f"开始 {i}", operation_id="first", expected_revision=ws["revision"]),
            )
            await editor.tasks[task["id"]]
            assert editor.edits.run(task["id"])["status"] == "completed"
            first, user = bodies[-1]["input"][:2]
            assert (first["role"], user["role"]) == ("developer", "user")
            assert "操作系统：" not in dump(bodies[-1])
            assert "prompt_cache_options" not in bodies[-1]
        a, b = bodies
        assert a["input"][0] == b["input"][0] and a["tools"] == b["tools"]
        assert a["prompt_cache_key"] == b["prompt_cache_key"]
    finally:
        await editor.close()
