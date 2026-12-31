"""Production story transport + real browser: previews, replay, isolation and retry."""

import argparse
import asyncio
import io
import json
import socket
import tempfile
from pathlib import Path
from threading import Event, Thread

import httpx
import uvicorn
from playwright.async_api import async_playwright, expect

from tavern.application.api import create_app
from tavern.core.models import SessionCreate
from tavern.desktop_browser import system_browser
from tavern.novel.source import import_file
from tavern.scripting.model_transport import ModelTransport
from tavern.storage.store import uid
from tests.backend.test_story import visual_spec
from tests.backend.test_story_streaming import (
    delta,
    story_events,
    terminal,
    tool_events,
)


class BrowserStream(httpx.AsyncByteStream):
    def __init__(self, *pieces):
        self.pieces, self.closed = pieces, False
        self.started = Event()

    async def __aiter__(self):
        self.started.set()
        for piece in self.pieces:
            if isinstance(piece, Event):
                await asyncio.to_thread(piece.wait)
            elif isinstance(piece, Exception):
                raise piece
            else:
                yield ("data: " + json.dumps(piece, ensure_ascii=False) + "\n\n").encode()

    async def aclose(self):
        self.closed = True


async def main(single_viewport=False, report_activity_only=False):
    output = Path(".cache/story-streaming")
    output.mkdir(parents=True, exist_ok=True)
    gates = [Event() for _ in range(5)]
    with tempfile.TemporaryDirectory(prefix="tavern-story-stream-") as root:
        app = create_app(root)
        store = app.state.store
        card = store.import_card(
            json.dumps(
                {
                    "name": "流式预览角色",
                    "first_mes": "开场：旧港的钟声响了。",
                    "character_book": {
                        "entries": [
                            {
                                "id": "port",
                                "keys": ["旧港"],
                                "comment": "港务处",
                                "content": "港务处午后开门。",
                                "enabled": True,
                            }
                        ]
                    },
                }
            ).encode()
        )
        cfg = store.settings_document()
        cfg.story.model.model = "fixture"
        cfg.story.retrieval.channels = ["keyword"]
        cfg.shared.providers[0].api_key = "fixture"
        cfg.shared.model_request_mode = "stream"
        store.save_settings(cfg)
        session = store.new_session(SessionCreate(card_id=card["id"]))
        with store.connection() as db:
            db.execute("UPDATE sessions SET disabled_tools='[]' WHERE id=?", (session["id"],))
        other = store.new_session(SessionCreate(card_id=card["id"]))
        research = app.state.service.story.novel
        source = uid()
        metadata = import_file(store.root, source, io.BytesIO("钟声来自旧港。".encode()), "原著.txt")
        research.data.bind(session["id"], 0, source, metadata)
        research.data.configure(session["id"], 1, enabled=True)
        job_id, _ = research.data.create(
            session["id"],
            "fixture-report",
            1,
            "",
            "钟声来自哪里？",
            "",
            research.snapshot_config(session["id"]),
        )
        job = research.data.job(job_id)
        job["status"] = "completed"
        research.data.save(job, mail={"kind": "report", "content": "钟声来自旧港。", "operation": "report"})
        store.update_session(session["id"], 0, title="流式正文测试")
        store.update_session(other["id"], 0, title="另一个故事")

        def opening():
            return BrowserStream(*tool_events("begin_story", {}))

        resumed = BrowserStream(gates[4], *story_events("续接后写完第三段。"))
        streams = [
            BrowserStream(gates[0], *tool_events()),
            BrowserStream(*tool_events("roll_dice", {"checks": [{"label": "潜行", "formula": "2d1kh1+3"}]})),
            opening(),
            BrowserStream(gates[1], delta("第一段正在生成。"), gates[2], delta("这是第二段。"), terminal()),
            BrowserStream(terminal()),
            opening(),
            BrowserStream(*story_events("第二轮已接收的第一段。\n\n---")),
            BrowserStream(*tool_events("present_ui", {"spec": visual_spec()})),
            opening(),
            BrowserStream(*story_events("第二轮续写的第二段。")),
            opening(),
            BrowserStream(gates[3], delta("第三段的残片"), RuntimeError("第三段连接中断")),
            resumed,
            BrowserStream(terminal()),
            opening(),
            BrowserStream(*story_events("第三轮的新回复")),
            BrowserStream(terminal()),
        ]
        bodies = []

        async def route(request):
            bodies.append(json.loads(request.content))
            assert bodies[-1]["stream"] is True
            # MockTransport bypasses HTTPcore's real body-sent notification.
            if trace := request.extensions.get("trace"):
                await trace("http11.send_request_body.complete", {})
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=streams[len(bodies) - 1]
            )

        def provider():
            settings = store.settings()
            return ModelTransport(
                settings, "fixture", http_client=httpx.AsyncClient(transport=httpx.MockTransport(route))
            )

        app.state.service.story.provider_factory = provider
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{sock.getsockname()[1]}"
        ready = Event()

        class ReadyServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets)
                ready.set()

        server = ReadyServer(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        try:
            assert await asyncio.to_thread(ready.wait, 5), "Acceptance server did not start"
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(**system_browser().launch_options)
                context = await browser.new_context(viewport={"width": 1920, "height": 1080})
                page = await context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                try:
                    # Both tabs share Chromium's HTTP/1.1 connections to the local server.
                    background = await context.new_page()
                    await background.goto(address)
                    await expect(
                        background.locator(".session-open").filter(has_text="流式正文测试")
                    ).to_be_visible()
                    await page.goto(address)
                    await page.evaluate("id => localStorage.setItem('tavern-session', id)", session["id"])
                    await page.reload()
                    send = page.get_by_role("button", name="发送", exact=True)
                    await expect(send).to_be_visible()
                    await page.get_by_role("textbox", name="用户输入", exact=True).fill("我前往旧港。")
                    await send.click()
                    runtime = page.locator(".agent-runtime-activity")
                    await expect(runtime).to_contain_text("R1 · 资料调查报告已送达")
                    await expect(runtime).to_contain_text("主模型请求已发出")
                    injections = page.locator(".lore-injection-records")
                    await injections.locator(":scope > summary").click(timeout=3000)
                    await injections.locator(".lore-injection-item > summary").click(timeout=3000)
                    await expect(injections.locator("pre")).to_contain_text("港务处午后开门。", timeout=3000)
                    await background.close()
                    assert await runtime.locator("summary, code").count() == 0
                    await expect(page.locator(".draft")).to_have_count(0)
                    await page.screenshot(path=str(output / "report-dispatched.png"))
                    assert store.session(session["id"])["head"] == session["head"]
                    gates[0].set()
                    await expect(page.locator(".activity-name")).to_contain_text(
                        ["write_handoff", "roll_dice", "begin_story"]
                    )
                    roll = page.locator(".agent-activity").filter(
                        has=page.locator(".activity-name", has_text="roll_dice")
                    )
                    await expect(roll.locator(".activity-preview")).to_have_text("潜行 4")
                    await expect(page.locator(".draft")).to_have_count(0)
                    gates[1].set()
                    await expect(page.locator(".draft")).to_contain_text("第一段正在生成。")
                    await expect(page.locator(".message .badge").last).to_have_text("本轮预览 · 未提交")
                    await page.reload()
                    await expect(runtime).to_contain_text("主模型请求已发出")
                    await expect(page.locator(".draft .prose")).to_have_text("第一段正在生成。")
                    # Reload replaces the live event with a compact activity.
                    # Expanding must fetch its paired receipt, never redraw.
                    await roll.locator(":scope > summary").click()
                    receipt = roll.get_by_role("region", name="工具返回")
                    await expect(receipt).to_contain_text("2d1kh1+3 = 4")
                    await expect(receipt).to_contain_text("1（弃）")
                    await receipt.locator("summary").click()
                    await expect(receipt.locator("details pre")).to_contain_text('"dropped": true')
                    await roll.locator(":scope > summary").click()
                    assert store.session(session["id"])["head"] == session["head"]
                    await page.get_by_role("button", name="折叠左侧栏", exact=True).click()
                    await page.get_by_role("button", name="折叠右侧栏", exact=True).click()
                    viewports = (
                        [(1920, 1080, "desktop")]
                        if single_viewport
                        else [
                            (2560, 1440, "large"),
                            (1920, 1080, "desktop"),
                            (360, 792, "mobile-dpr3-equivalent"),
                            (960, 540, "zoom-equivalent"),
                        ]
                    )
                    for width, height, name in viewports:
                        await page.set_viewport_size({"width": width, "height": height})
                        await expect(page.locator(".draft")).to_be_visible()
                        await expect(runtime).to_contain_text("主模型请求已发出")
                        assert await page.evaluate(
                            "document.documentElement.scrollWidth <= innerWidth && "
                            "document.documentElement.scrollHeight <= innerHeight"
                        )
                        await page.screenshot(path=str(output / f"{name}.png"))
                    await page.set_viewport_size({"width": 1920, "height": 1080})
                    await page.get_by_role("button", name="展开左侧栏", exact=True).click()
                    await page.locator(".session-open").filter(has_text="另一个故事").click()
                    await expect(page.locator(".session-row.active")).to_contain_text("另一个故事")
                    await expect(page.locator(".draft")).to_have_count(0)
                    await expect(runtime).to_have_count(0)
                    completed = Event()
                    pending = next(task for task in app.state.service.story.tasks.values() if not task.done())
                    pending.get_loop().call_soon_threadsafe(
                        pending.add_done_callback, lambda task: completed.set()
                    )
                    gates[2].set()
                    assert await asyncio.to_thread(completed.wait, 5), "Story finalization did not finish"
                    await expect(page.locator(".session-row.active")).to_contain_text("另一个故事")
                    await expect(page.locator(".message.assistant")).to_have_count(1)
                    await page.locator(".session-open").filter(has_text="流式正文测试").click()
                    await expect(page.locator(".message.assistant").last).to_contain_text(
                        "第一段正在生成。这是第二段。"
                    )
                    await expect(page.locator(".draft")).to_have_count(0)
                    await expect(
                        page.locator(".agent-message-activity .agent-runtime-activity")
                    ).to_contain_text("主模型请求已发出")
                    if report_activity_only:
                        assert all(stream.closed for stream in streams[:5])
                        assert not errors, errors
                        print(
                            "Novel report dispatch, pending reload, selected-session isolation and durable activity passed."
                        )
                        return
                    await page.get_by_role("textbox", name="用户输入", exact=True).fill("第二轮")
                    await send.click()
                    await expect(page.locator(".draft")).to_contain_text("第二轮续写的第二段。")
                    await expect(page.locator(".draft .story-segment-divider")).to_have_count(1)
                    await expect(page.locator(".draft .prose hr")).to_have_count(1)
                    graphic = page.locator(".draft .story-visual")
                    await expect(graphic).to_contain_text("完整图形尾标")
                    await expect(graphic).to_contain_text("预览 · 尚未提交")
                    assert len(store.session(session["id"])["messages"]) == 3
                    assert await page.locator(".draft > .prose, .draft > .story-visuals").evaluate_all(
                        "nodes => nodes.map(n => n.classList.contains('story-visuals') ? 'visual' : 'story')"
                    ) == ["story", "visual", "story"]
                    gates[3].set()
                    retry = page.locator(".story").get_by_role("button", name="重新生成", exact=True)
                    await expect(retry).to_be_enabled()
                    await expect(page.locator(".message .badge").last).to_have_text("未提交草稿")
                    assert len(store.session(session["id"])["messages"]) == 3
                    await page.reload()
                    await expect(page.locator(".draft")).to_contain_text("第二轮已接收的第一段。")
                    await expect(page.locator(".draft")).to_contain_text("第二轮续写的第二段。")
                    await expect(page.locator(".draft .story-segment-divider")).to_have_count(1)
                    await expect(graphic).to_contain_text("完整图形尾标")
                    await page.screenshot(path=str(output / "story-segments.png"))
                    failed = store.session(session["id"])["turns"][0]["id"]
                    assert "第三段" in store.turn(failed)["error"]
                    composer = page.get_by_role("textbox", name="用户输入", exact=True)
                    await composer.fill("下一轮的新发言")
                    await send.click()
                    await expect(page.locator(".composer-notice")).to_contain_text("请先选择如何完成上一轮")
                    async with page.expect_request(
                        lambda request: request.method == "POST" and request.url.endswith("/turns")
                    ) as submitted:
                        await page.get_by_role("button", name="继续本轮", exact=True).click()
                    request = (await submitted.value).post_data_json
                    assert request["resume_turn_id"] == failed and request["text"] == "第二轮"
                    await expect(page.locator(".composer-notice")).to_contain_text("正在继续上一轮")
                    await expect(composer).to_have_value("下一轮的新发言")
                    assert len(store.session(session["id"])["messages"]) == 3
                    assert await asyncio.to_thread(resumed.started.wait, 5), "Continuation did not start"
                    assert "下一轮的新发言" not in json.dumps(
                        bodies[streams.index(resumed)], ensure_ascii=False
                    )
                    await expect(graphic).to_have_count(1)
                    await expect(graphic).to_contain_text("完整图形尾标")
                    gates[4].set()
                    await expect(page.locator(".message.assistant").last).to_contain_text("第三轮的新回复")
                    await expect(send).to_be_visible()
                    await expect(page.locator(".draft")).to_have_count(0)
                    await expect(composer).to_have_value("")
                    assert "第三段的残片" not in json.dumps(
                        bodies[streams.index(resumed)], ensure_ascii=False
                    )
                    history = store.session(session["id"])["messages"]
                    assert [message["raw"] for message in history[-4:]] == [
                        "第二轮",
                        "第二轮已接收的第一段。\n\n---\n\n第二轮续写的第二段。\n\n续接后写完第三段。",
                        "下一轮的新发言",
                        "第三轮的新回复",
                    ]
                    assert len(bodies) == len(streams)
                    await expect(page.locator(".message.assistant .story-segment-divider")).to_have_count(2)
                    await expect(page.locator(".message.assistant .story-visual")).to_have_count(1)
                    assert "下一轮的新发言" in json.dumps(bodies[-3], ensure_ascii=False)
                    assert all(stream.closed for stream in streams)

                    # An epilogue is committed over the same head. Verify SSE refresh,
                    # confirmation and the offline copy without another narrative round.
                    from tests.backend.test_story import Model
                    from tests.browser.browser_history_navigation import seed

                    sid, _, _ = seed(store, card["id"], 10)
                    await page.evaluate("id => localStorage.setItem('tavern-session', id)", sid)
                    await page.reload()
                    await page.get_by_role("button", name="走向结局", exact=True).click()
                    dialog = page.get_by_role("dialog")
                    await dialog.get_by_label("结局期待").fill("旧港来信")
                    await dialog.get_by_role("button", name="走向结局", exact=True).click()
                    await expect(dialog).to_have_count(0)
                    app.state.service.story.provider_factory = lambda: Model(
                        {"content": "<场外>好，写封信。</场外>"}
                    )
                    await page.get_by_role("button", name="场外发言", exact=True).click()
                    await page.get_by_role("textbox", name="场外发言", exact=True).fill("想读来信")
                    await send.click()
                    await expect(page.locator(".ending-exchange")).to_contain_text("好，写封信。")
                    app.state.service.story.provider_factory = lambda: Model(
                        {"content": "<历程>初到旧港</历程><继续撰写/>"},
                        {
                            "content": "<篇章1>信中写着 <script>旧港</script></篇章1><后记>下次见。</后记><交稿/>"
                        },
                    )
                    await page.locator(".ending-bar button").last.click()
                    await dialog.get_by_role("button", name="撰写结局", exact=True).click()
                    await expect(dialog.locator("article")).to_contain_text("信中写着")
                    note = dialog.get_by_role("textbox", name="商议修改")
                    await note.fill("先不改稿，和我道个别吧。")
                    await dialog.locator(".expectations > summary").click()
                    await dialog.get_by_label("结局期待").fill("保留旧港来信")
                    await dialog.get_by_role("button", name="保存期待和额度").click()
                    await expect(dialog.locator(".unsaved")).to_have_count(0)
                    await expect(note).to_have_value("先不改稿，和我道个别吧。")
                    app.state.service.story.provider_factory = lambda: Model(
                        {"content": "<场外>旧港再会。</场外>"}
                    )
                    await dialog.get_by_role("button", name="商议修改", exact=True).click()
                    await expect(dialog.get_by_text("旧港再会。", exact=True)).to_be_visible()
                    await dialog.get_by_role("button", name="让故事落幕", exact=True).click()
                    await dialog.get_by_role("button", name="确认让故事落幕", exact=True).click()
                    await expect(page.locator(".ending-bar")).to_contain_text("已完结")
                    await expect(composer).to_have_count(0)
                    await page.reload()
                    await page.locator(".ending-bar button").last.click()
                    async with page.expect_download() as download:
                        await dialog.get_by_role("button", name="导出离线 HTML").click()
                    html = (await (await download.value).path()).read_text(encoding="utf-8")
                    assert "&lt;script&gt;旧港&lt;/script&gt;" in html and "想读来信" not in html
                    assert "初到旧港" in html and "下次见。" in html
                    assert not errors, errors
                    print(
                        f"Story previews, reload, session isolation, continuation before next input and {len(viewports)} viewport(s) passed."
                    )
                except Exception:
                    await page.screenshot(path=str(output / "failure.png"), full_page=True)
                    (output / "failure-aria.txt").write_text(
                        await page.locator("body").aria_snapshot(), encoding="utf-8"
                    )
                    raise
                finally:
                    await browser.close()
        finally:
            for gate in gates:
                gate.set()
            server.should_exit = True
            await asyncio.to_thread(thread.join, 10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--single-viewport", action="store_true", help="Check only desktop when no layout changed."
    )
    parser.add_argument(
        "--report-activity-only", action="store_true", help="Stop after report dispatch and history checks."
    )
    args = parser.parse_args()
    asyncio.run(main(args.single_viewport, args.report_activity_only))
