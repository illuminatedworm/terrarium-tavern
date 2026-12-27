"""Story creation, real card IO, notes, rollover, and responsive UI."""

import asyncio
import socket
import tempfile
from pathlib import Path
from threading import Thread

import uvicorn
from playwright.async_api import async_playwright, expect

from tavern.application.api import create_app
from tavern.desktop_browser import system_browser
from tests.backend.test_card_author import ToolLLM
from tests.backend.test_story import Model, handoff


async def main():
    output = Path(".cache/story-ui")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as data:
        app = create_app(data)
        store = app.state.store
        card = store.import_card(Path("samples/雾港来信.json").read_bytes())
        settings = store.settings_document()
        settings.story.model.model = "fixture"
        settings.shared.providers[0].api_key = "fixture-local-only"
        settings.story.tools.auto_retrieval = False
        store.save_settings(settings)
        app.state.service.story.provider_factory = lambda: Model(
            ("read_history", {"ref": "H2"}),
            ("read_history", {"reason": "核对编辑后的H2内容"}),
            (
                "write_note",
                {"key": "约定/钟楼", "content": "玩家答应明天见面", "kind": "fact", "sources": ["H2"]},
            ),
            ("new_context", {"handoff": handoff("约定明天钟楼见面，继续当前对话。"), "keep_recent": 0}),
            "她点头应下，钟声从远处传来。",
        )
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.05)
            assert server.started
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(**system_browser().launch_options)
                page = await browser.new_page(viewport={"width": 1440, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                await page.goto(address)
                # The session list is the default panel; clicking its active tab would collapse it.
                await page.get_by_role("button", name="开始新故事", exact=True).click()
                await page.get_by_role("button", name=f"选择角色卡 {card['name']}").click()
                await page.get_by_role("button", name="下一步：挂载世界书", exact=True).click()
                await page.get_by_role("button", name="进入故事", exact=True).click()
                await page.locator(".story").wait_for()
                await expect(page.locator(".story-heading")).to_contain_text(card["name"])
                await expect(page.locator(".cache-breakpoint-fallback")).to_contain_text("计划断点")
                follow = page.locator(".cache-breakpoint-fallback .cache-breakpoint-dot")
                await follow.click()
                await expect(follow).to_have_attribute("aria-label", "开启缓存断点自动跟进")
                await follow.click()
                await expect(follow).to_have_attribute("aria-label", "关闭缓存断点自动跟进")
                await page.get_by_placeholder("说些什么，或描述你的行动…").fill("我答应明天在钟楼见面。")
                await page.get_by_role("button", name="发送", exact=True).click()
                await page.locator(".message.assistant").nth(1).wait_for(timeout=30000)
                await page.get_by_role("button", name="发送", exact=True).wait_for()
                await expect(page.locator(".message.assistant").nth(1)).to_contain_text("她点头应下")
                assert "工作过程" not in await page.locator(".message.assistant").nth(1).inner_text()
                activity = page.locator(".agent-message-activity")
                expected_tools = ["read_history", "read_history", "write_note", "new_context", "begin_story"]
                await expect(activity.locator(".activity-name")).to_have_text(expected_tools)
                assert await activity.locator("details[open]").count() == 0
                assert await page.evaluate("""() => {
                    const activity = document.querySelector('.agent-message-activity');
                    const user = document.querySelector('.message.user');
                    const reply = document.querySelectorAll('.message.assistant')[1];
                    return !!(user.compareDocumentPosition(activity) & Node.DOCUMENT_POSITION_FOLLOWING)
                        && !!(activity.compareDocumentPosition(reply) & Node.DOCUMENT_POSITION_FOLLOWING);
                }""")
                read_call = (
                    activity.locator(".agent-activity")
                    .filter(has=page.locator(".activity-name", has_text="read_history"))
                    .first
                )
                await read_call.locator("summary").click()
                await expect(read_call.get_by_role("region", name="调用参数")).to_contain_text("H2")
                await expect(read_call.get_by_role("region", name="工具返回")).to_contain_text(
                    "我答应明天在钟楼见面"
                )
                await read_call.locator("summary").press("Enter")
                await expect(read_call).not_to_have_attribute("open", "")
                # Error state must share the disclosure layout, including at
                # high DPI and equivalent 200% browser zoom, without the global
                # error banner's horizontal flex layout squeezing its header.
                saved_browser_state = await page.context.storage_state()
                for width, height, scale, label in [
                    (2560, 1440, 1, "2560"),
                    (1920, 1080, 1, "1920"),
                    (360, 792, 3, "mobile"),
                    (960, 540, 2, "zoom200"),
                ]:
                    context = await browser.new_context(
                        viewport={"width": width, "height": height},
                        device_scale_factor=scale,
                        storage_state=saved_browser_state,
                    )
                    try:
                        detail_page = await context.new_page()
                        await detail_page.goto(address)
                        calls = detail_page.locator(".agent-activity").filter(
                            has=detail_page.locator(".activity-name", has_text="read_history")
                        )
                        for call in [calls.first, calls.last]:
                            # Keyboard activation remains available when the
                            # jump-to-latest overlay crosses this narrow view.
                            await call.locator("summary").press("Enter")
                            await expect(call.get_by_role("region", name="调用参数")).to_contain_text("H2")
                            await call.locator("summary").press("Tab")
                        await expect(calls.last.get_by_role("region", name="工具返回")).to_contain_text(
                            "缺少必填参数 ref"
                        )
                        layout = await calls.evaluate_all("""elements => elements.map(el => {
                            const properties = ['display', 'padding', 'margin', 'borderWidth', 'borderRadius',
                                'font', 'gap', 'whiteSpace', 'overflowWrap', 'maxHeight'];
                            const style = node => Object.fromEntries(properties.map(k => [k, getComputedStyle(node)[k]]));
                            const header = el.querySelector('summary'), details = el.querySelector('.activity-details');
                            const a = header.getBoundingClientRect(), b = details.getBoundingClientRect();
                            return {root:style(el), header:style(header), details:style(details),
                                heading:style(el.querySelector('h3')), text:style(el.querySelector('pre')),
                                headerHeight:a.height, width:el.getBoundingClientRect().width,
                                vertical:b.top >= a.bottom - 1};
                        })""")
                        assert len(layout) == 2 and all(item["vertical"] for item in layout), (label, layout)
                        assert layout[0] == layout[1], (label, layout)
                        assert await detail_page.evaluate(
                            "document.documentElement.scrollWidth <= innerWidth"
                        )
                        await calls.last.scroll_into_view_if_needed()
                        await detail_page.screenshot(path=str(output / f"tool-error-{label}.png"))
                        if label == "1920":
                            await calls.first.screenshot(path=str(output / "tool-normal-reference.png"))
                            await calls.last.screenshot(path=str(output / "tool-error-detail.png"))
                    finally:
                        await context.close()
                await page.reload()
                await expect(page.locator(".activity-name")).to_have_text(expected_tools)
                assert await page.locator(".agent-message-activity details[open]").count() == 0
                await page.get_by_role("button", name="Agent 工作记录", exact=True).click()
                await expect(page.locator(".work-toolbar h2")).to_contain_text("Debug")
                assert await page.locator(".work-turn[open]").count() == 0
                await page.locator(".work-turn > summary").click()
                tool_event = page.locator(".work-event").filter(has_text="剧情工具调用").first
                await tool_event.locator(":scope > summary").click()
                await tool_event.get_by_role("button", name="原始 JSON", exact=True).click()
                await expect(tool_event.locator(".work-raw-json")).to_contain_text("read_history")
                await page.get_by_role("button", name="对话", exact=True).click()
                if not await page.get_by_role("tab", name="场景", exact=True).is_visible():
                    await page.get_by_role("button", name="展开右侧栏", exact=True).click()
                await page.get_by_role("tab", name="工具", exact=True).click()
                tools = page.get_by_role("region", name="剧情工具")

                def tool_item(title: str):
                    return tools.locator(".tool-item").filter(
                        has=page.get_by_label(f"启用 {title}", exact=True)
                    )

                search_toggle = tools.get_by_label("启用 召回设定", exact=True)
                await expect(search_toggle).to_be_checked()
                await tool_item("召回设定").locator(".tool-name").click()
                ref_toggle = tools.get_by_label("recall_lore 返回已在场条目目录", exact=True)
                title_toggle = tools.get_by_label("recall_lore 返回标题", exact=True)
                await expect(ref_toggle).to_have_attribute("aria-pressed", "false")
                await expect(title_toggle).to_have_attribute("aria-pressed", "true")
                await ref_toggle.click()
                await expect(ref_toggle).to_have_attribute("aria-pressed", "true")
                await expect(ref_toggle).to_be_enabled()
                await title_toggle.click()
                await expect(title_toggle).to_have_attribute("aria-pressed", "false")
                await expect(title_toggle).to_be_enabled()
                await search_toggle.uncheck()
                await expect(search_toggle).not_to_be_checked()
                await expect(search_toggle).to_be_enabled()
                state_read = tools.get_by_label("启用 读取变量", exact=True)
                character_read = tools.get_by_label("启用 读取角色", exact=True)
                # This card starts without MVU variables. Enable both tools before testing
                # that disabling reads leaves the separately saved write permission intact.
                state_write = tools.get_by_label("启用 修改变量", exact=True)
                update_variables = page.get_by_label("本轮更新变量", exact=True)
                await expect(state_read).not_to_be_checked()
                await expect(state_write).not_to_be_checked()
                await expect(update_variables).to_be_disabled()
                await state_read.check()
                await expect(state_read).to_be_enabled()
                await state_write.check()
                await expect(update_variables).to_be_enabled()
                await update_variables.check()
                await expect(update_variables).to_be_enabled()
                await state_read.uncheck()
                await expect(state_read).to_be_enabled()
                await expect(update_variables).to_be_enabled()
                await expect(update_variables).to_be_checked()
                patch_card = tool_item("修改变量")
                await expect(patch_card).not_to_contain_text("本轮未授权")
                await character_read.uncheck()
                await expect(character_read).to_be_enabled()
                revise_card = tool_item("修改设定")
                await revise_card.locator(".tool-name").click()
                await page.get_by_label("本轮允许修改设定", exact=True).check()
                await expect(revise_card).to_contain_text("当前上下文已有目标的完整最新内容时可直接修改")
                entry_read = tools.get_by_label("启用 读取设定条目", exact=True)
                await entry_read.uncheck()
                await expect(entry_read).to_be_enabled()
                await page.get_by_label("本轮允许修改设定", exact=True).check()
                await expect(revise_card).not_to_contain_text("本轮未授权")
                await expect(revise_card).to_contain_text("新增普通世界书条目无需读取")
                await tool_item("召回设定").get_by_role("button", name="查看发送给模型的定义").click()
                await expect(tools).to_contain_text("Uses keyword and BM25 recall.")
                await expect(tools).to_contain_text("Search text or retrieval clues")
                await page.screenshot(path=str(output / "tools-desktop.png"))
                await page.get_by_role("tab", name="场景", exact=True).click()
                await page.get_by_role("tab", name="工具", exact=True).click()
                await expect(search_toggle).not_to_be_checked()
                await tool_item("召回设定").locator(".tool-name").click()
                await expect(ref_toggle).to_have_attribute("aria-pressed", "true")
                await expect(title_toggle).to_have_attribute("aria-pressed", "false")
                await page.get_by_role("button", name="折叠左侧栏", exact=True).click()
                await page.set_viewport_size({"width": 390, "height": 844})
                if not await search_toggle.is_visible():
                    await page.get_by_role("button", name="展开右侧栏", exact=True).click()
                await tool_item("召回设定").get_by_role("button", name="查看发送给模型的定义").click()
                await page.screenshot(path=str(output / "tools-mobile.png"))
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                # The review shortcut must keep the player's question and wait for an explicit send.
                review = ToolLLM([("read_skill", {})])
                app.state.advisor.provider_factory = lambda: review
                await page.get_by_role("tab", name="参谋", exact=True).click()
                question = page.get_by_label("咨询参谋 agent", exact=True)
                await question.fill("想聊聊钟楼那一段。")
                shortcut = page.get_by_role("button", name="复盘游玩体验", exact=True)
                await shortcut.click()
                quick = page.get_by_role("button", name="快捷提问", exact=True)
                menu = page.get_by_role("dialog", name="快捷提问")
                await quick.click()
                await menu.get_by_role("button", name="复盘游玩体验").click()
                await expect(question).to_be_focused()
                draft = await question.input_value()
                assert draft.count("复盘") == 1 and draft.endswith("想聊聊钟楼那一段。")
                assert not review.call_log
                await page.screenshot(path=str(output / "advisor-mobile.png"))
                await page.get_by_role("button", name="发送咨询", exact=True).click()
                await expect(page.locator(".advisor-user-message")).to_have_text(draft)
                await page.locator(".advisor-tool-record summary").click()
                await expect(page.locator(".advisor-tool-record pre")).to_contain_text("play-experience")
                await question.fill("想试试看守的反应。")
                await quick.click()
                await menu.get_by_role("button", name="修改本轮偏好").click()
                await quick.click()
                await menu.get_by_role("button", name="构思下一步").click()
                followup = await question.input_value()
                assert "游玩输入选项" in followup and "本轮偏好" not in followup
                assert followup.endswith("想试试看守的反应。")
                await expect(menu).to_be_hidden()
                await page.set_viewport_size({"width": 1440, "height": 900})
                await quick.click()
                await expect(menu).to_be_in_viewport(ratio=1)
                await page.screenshot(path=str(output / "advisor-questions.png"))
                await page.keyboard.press("Escape")
                await expect(quick).to_be_focused()
                await page.get_by_role("tab", name="工具", exact=True).click()
                await page.get_by_role("button", name="展开左侧栏", exact=True).click()
                # Tool changes advance the revision while the scene sidebar is hidden.
                note_reads = []

                def observe_notes(request):
                    if request.method == "GET" and request.url.endswith("/story"):
                        note_reads.append(request.url)

                page.on("request", observe_notes)
                await state_read.check()
                await expect(state_read).to_be_enabled()
                await expect(update_variables).to_be_enabled()
                await update_variables.uncheck()
                await expect(update_variables).to_be_enabled()
                await character_read.check()
                await expect(character_read).to_be_enabled()
                await entry_read.check()
                await expect(entry_read).to_be_enabled()
                await page.get_by_label("本轮允许修改设定", exact=True).uncheck()
                await search_toggle.check()
                await expect(search_toggle).to_be_checked()
                await expect(search_toggle).to_be_enabled()
                assert not note_reads
                await page.get_by_role("tab", name="场景", exact=True).click()
                notes = page.get_by_role("region", name="窗口与笔记")
                await expect(notes.locator(".window-number")).to_have_text("2")
                await expect(notes.locator("summary").filter(has_text="约定/钟楼")).to_contain_text(
                    "有据事实"
                )
                await expect(page.get_by_role("button", name="重新生成记忆", exact=True)).to_have_count(0)
                await page.screenshot(path=str(output / "desktop.png"))
                handoff_view = notes.get_by_role("region", name="交接笔记（handoff）", exact=True)
                await expect(handoff_view.locator("textarea")).to_have_count(0)
                await expect(handoff_view).to_contain_text("约定明天钟楼见面")
                assert note_reads
                page.remove_listener("request", observe_notes)
                await expect(notes.locator(".stepper output")).to_have_text("2")
                await notes.get_by_role("button", name="换新窗口", exact=True).click()
                await expect(notes.locator(".window-number")).to_have_text("3")
                modal = page.get_by_role("dialog")
                for entry in ("窗口与笔记", "变量与记忆"):
                    await page.get_by_role("button", name=entry, exact=True).click()
                    await expect(
                        modal.get_by_role("region", name="交接笔记（handoff）", exact=True)
                    ).to_contain_text("约定明天钟楼见面")
                    if entry == "窗口与笔记":
                        await modal.get_by_role("button", name="关闭", exact=True).click()
                await page.set_viewport_size({"width": 390, "height": 844})
                await page.screenshot(path=str(output / "mobile.png"))
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                await modal.get_by_role("button", name="关闭", exact=True).click()
                await page.set_viewport_size({"width": 1440, "height": 900})
                await page.get_by_role("button", name="设置", exact=True).click()
                modal = page.get_by_role("dialog", name="设置")
                await modal.get_by_role("button", name="游玩 工具与记忆", exact=True).click()
                await expect(modal.get_by_label("每次发送或继续的模型调用上限", exact=True)).to_have_value(
                    "24"
                )
                await page.screenshot(path=str(output / "settings.png"))
                await modal.get_by_role("button", name="关闭", exact=True).click()
                app.state.service.story.provider_factory = lambda: Model(
                    ("read_note", {"key": "约定/钟楼"}), "她再次确认明天见面的约定。"
                )
                await page.get_by_placeholder("说些什么，或描述你的行动…").fill("我们再确认一次明天的约定。")
                await page.get_by_role("button", name="发送", exact=True).click()
                await expect(page.locator(".message.assistant")).to_have_count(3)
                await page.get_by_role("button", name="上下文", exact=True).click()
                await expect(page.get_by_role("heading", name="上下文预览")).to_be_visible()
                history = page.locator(".context-group.context-history")
                # Runtime updates can separate history groups; preserve their
                # chronological message order when checking native tool pairs.
                entries = history.locator(".context-entry")
                await expect(entries.locator(".badge")).to_have_text(
                    ["user", "assistant", "user", "assistant", "tool", "assistant", "tool", "assistant"]
                )
                await entries.nth(3).locator("summary").click()
                await expect(entries.nth(3).locator("pre")).to_contain_text("read_note")
                await expect(entries.nth(3).locator("pre")).to_contain_text("约定/钟楼")
                await entries.nth(4).locator("summary").click()
                await expect(entries.nth(4).locator("pre")).to_contain_text("玩家答应明天见面")
                assert await entries.locator(".context-entry-position").all_text_contents() != ["位置 "] * 7
                await page.screenshot(path=str(output / "context-preview.png"))
                await page.get_by_role("dialog").get_by_role("button", name="关闭", exact=True).click()
                await page.get_by_role("button", name="Agent 工作记录", exact=True).click()
                await expect(page.locator(".work-turn-preview")).to_have_text(
                    [
                        "我答应明天在钟楼见面。",
                        "我们再确认一次明天的约定。",
                    ]
                )
                # Changing authorization must start fresh instead of silently
                # resuming tools accepted under the earlier permissions.
                await page.get_by_role("button", name="对话", exact=True).click()
                app.state.service.story.provider_factory = lambda: Model(
                    ("write_note", {"key": "discarded", "content": "DO_NOT_RESUME", "kind": "plan"}),
                    RuntimeError("fixture retry failure"),
                )
                await page.get_by_placeholder("说些什么，或描述你的行动…").fill("调整授权后重试。")
                await page.get_by_role("button", name="发送", exact=True).click()
                await expect(page.get_by_text("本次生成失败，正文与状态未提交。", exact=True)).to_be_visible()
                with store.connection() as db:
                    failed_id = db.execute("SELECT id FROM turns ORDER BY rowid DESC LIMIT 1").fetchone()[0]
                assert store.turn(failed_id)["resumable"]
                fresh = Model("按新的授权重新开始。")
                app.state.service.story.provider_factory = lambda: fresh
                await page.get_by_label("本轮允许修改设定", exact=True).check()
                if await page.locator(".regenerate-toggle").get_attribute("aria-expanded") != "true":
                    await page.locator(".regenerate-toggle").click()
                async with page.expect_request(
                    lambda request: request.method == "POST" and request.url.endswith("/turns")
                ) as submitted:
                    await (
                        page.locator(".regenerate-bar")
                        .get_by_role("button", name="重新生成", exact=True)
                        .click()
                    )
                retry = (await submitted.value).post_data_json
                assert retry["resume_turn_id"] is None and retry["allow_content_edit"] is True
                await expect(page.locator(".message.assistant").last).to_contain_text("按新的授权重新开始。")
                assert "DO_NOT_RESUME" not in str(fresh.requests)
                assert (
                    "discarded"
                    not in store.session(store.turn(failed_id)["session"])["snapshot"]["story"]["notes"]
                )
                assert not errors, errors
                await browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=15)


if __name__ == "__main__":
    asyncio.run(main())
