"""Offline Chrome E2E verification for draft restore (08), dismissal, disconnect, and manager UX."""
import json
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from memory.history import run
from tests.test_history import History
from tools.web_archive.host import Writer
from tools.web_archive.language_smoke import PAGE
from tools.web_archive.manager import manage

EXT = Path(__file__).parent / "extension"


def check_cancelled_send_and_edit_protection(browser):
    for url in ("https://chatgpt.com/", "https://gemini.google.com/app"):
        with browser.new_context(offline=True, service_workers="block") as ctx:
            page = ctx.new_page()
            page.route("**/*", lambda route: route.fulfill(
                content_type="text/html",
                body="<main><rich-textarea><textarea id='prompt-textarea'></textarea></rich-textarea></main>",
            ))
            page.goto(url)
            page.add_script_tag(path=EXT / "composer.js")
            field = page.locator("textarea")

            # Case 1: site cancels Enter -> original draft restored cleanly after grace window.
            field.fill("original question")
            assert page.evaluate("""() => {
              document.querySelector('textarea').addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });
              window.chrome.runtime = {connect: () => ({
                onDisconnect: {addListener(){}},
                onMessage: {addListener(fn){ fn({status: 'current'}); }},
                postMessage(){}, disconnect(){}
              })};
              return memoryComposer(location.href, 'original question',
                '[CTX_INJECT memory.client/1]\\n{"source":"adapter:coding-chat:claude","messages":[{"role":"user","text":"x"}]}\\n\\nCurrent user request:\\noriginal question',
                Math.ceil(Date.now()/1000)+100, {messages: {}});
            }""")
            panel = page.locator("[data-memory-preview]")
            expect(panel).to_be_visible()
            field.press("Enter")
            page.wait_for_timeout(600)
            assert field.input_value() == "original question", (url, field.input_value())
            assert panel.count() == 0

            # Case 2: user edits during the grace window -> rollback must NOT overwrite user edit.
            field.fill("second question")
            assert page.evaluate("""() => memoryComposer(location.href, 'second question',
              '[CTX_INJECT memory.client/1]\\n{"messages":[{"role":"user","text":"x"}]}\\n\\nCurrent user request:\\nsecond question',
              Math.ceil(Date.now()/1000)+100, {messages: {}})""")
            field.press("Enter")
            page.wait_for_timeout(80)
            field.type(" edited")
            page.wait_for_timeout(500)
            assert field.input_value().endswith(" edited"), (url, field.input_value())
    print("Cancelled send restore and user-edit protection OK")


def check_dismiss_stays_quiet(browser):
    with browser.new_context(offline=True, service_workers="block") as ctx:
        page = ctx.new_page()
        page.route("**/*", lambda route: route.fulfill(
            content_type="text/html",
            body="<textarea id='prompt-textarea'></textarea>",
        ))
        page.goto("https://chatgpt.com/")
        page.evaluate("""() => {
          window.lookups = 0;
          window.chrome.runtime = {
            connect: () => ({
              onDisconnect: {addListener(){}},
              onMessage: {addListener(fn){ fn({status: 'current'}); }},
              postMessage(){}, disconnect(){}
            }),
            sendMessage: async msg => {
              if (msg.badge) return null;
              if (!msg.draft) return {status: 'armed', expires: Math.floor(Date.now()/1000)+60};
              window.lookups++;
              return {
                status: 'draft',
                expires: Math.floor(Date.now()/1000)+60,
                versions: {messages: {}, profile: {}},
                text: '[CTX_INJECT memory.client/1]\\n{"source":"adapter:coding-chat:claude","messages":[{"role":"user","text":"灰蓝色"}]}\\n\\nCurrent user request:\\n' + msg.draft,
              };
            }
          };
        }""")
        page.add_script_tag(path=EXT / "composer.js")
        page.add_script_tag(path=EXT / "auto.js")
        field = page.locator("textarea")
        field.fill("海棠计划的主题色是什么")
        panel = page.locator("[data-memory-preview]")
        expect(panel).to_be_visible(timeout=5000)
        assert page.evaluate("window.lookups") == 1
        # Click "本次不用" (rightmost button in preview header).
        box = panel.bounding_box()
        page.mouse.click(box["x"] + box["width"] - 24, box["y"] + 16)
        expect(panel).to_have_count(0)
        # Adding a period and editing text must NOT trigger a second lookup or re-show preview.
        field.type("。")
        page.wait_for_timeout(2000)
        assert page.evaluate("window.lookups") == 1
        expect(panel).to_have_count(0)
        # Clearing draft and asking a fresh question works again.
        field.fill("")
        field.fill("海棠计划的字体是什么")
        expect(panel).to_be_visible(timeout=5000)
        assert page.evaluate("window.lookups") == 2
    print("Dismiss ('本次不用') persists across edits and resets on new draft OK")


def check_manager_ux(browser):
    fixture = History()
    fixture.setUp()
    try:
        # The settings exercise must never scan the developer's own chat logs.
        sync = fixture.enterContext(patch("memory.discovery.sync_authorized_history", return_value={}))
        for i in range(24):
            q = "请帮我整理出行计划。" if i % 2 else "请帮我整理测试计划。"
            a = "先确定日期，再核对同行人数。" if i % 2 else "先检查本地备份和恢复流程。"
            if i == 20:
                q, a = "海棠计划的主题色是什么？", "上次选定的是灰蓝色。"
            f = fixture.base / f"{i}.jsonl"
            content_a = ([{"type": "thinking", "thinking": "核对历史设计文档确认封面配色。"},
                          {"type": "tool_use", "id": f"tu{i}", "name": "Read", "input": {"path": "design.md"}},
                          {"type": "text", "text": a}] if i == 20 else a)
            rows = []
            for r, t in [("user", q), ("assistant", content_a)]:
                rec = dict(
                    type=r, cwd=str(fixture.work), timestamp="2025-03-18T12:00:00Z",
                    sessionId=f"7ae30d43-192d-{i}", message=dict(role=r, content=t),
                )
                if i == 20:
                    rec["gitBranch"] = "feat/haitang-ui"
                    if r == "assistant":
                        rec["message"]["model"] = "claude-sonnet-4-5"
                rows.append(rec)
            f.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf8")
            run("claude", [f], fixture.work, apply=True)

        def dispatch(ev):
            if ev["op"] == "binding":
                return dict(status="binding", gemini_digest="d" * 64)
            if ev.get("action") == "importHistory":
                raise ValueError("test failure")
            return manage(fixture.permit, ev)

        with browser.new_context(locale="zh-CN", offline=True, viewport=dict(width=1280, height=800)) as ctx:
            p = ctx.new_page()
            errors = []
            p.on("pageerror", lambda e: errors.append(str(e)))
            p.expose_function("dispatch", dispatch)
            p.add_init_script("""
                window.__uxCopied = "";
                try {
                  Object.defineProperty(navigator, "clipboard", {
                    configurable: true,
                    value: { writeText: async text => { window.__uxCopied = String(text); } }
                  });
                } catch {}
                window.chrome.storage = {local: {get: async () => ({continuous: true})}, onChanged: {addListener(){}}};
                window.chrome.runtime = {id: 'abcdefghijklmnopabcdefghijklmnop',
                  sendNativeMessage: (_, ev) => window.fail ? Promise.reject(Error()) : window.dispatch(ev)};
            """)
            p.goto(PAGE)
            btn = lambda name: p.get_by_role("button", name=name, exact=True)

            # Empty mobile profile shows actionable content instead of blank sidebar.
            p.set_viewport_size(dict(width=390, height=844))
            expect(p.locator(".mobile-empty")).to_be_visible()
            assert p.evaluate("document.documentElement.scrollWidth <= innerWidth")
            p.set_viewport_size(dict(width=1280, height=800))

            # Conversations show meaningful titles, real dates ("更早", NOT "今天"), and workspace label.
            btn("对话记录").click()
            expect(p.locator("#items .item")).to_have_count(20)
            titles = p.locator("#items .item-title").all_inner_texts()
            assert len(set(titles)) >= 2, titles
            assert "claude 7ae30d43" not in titles[0].lower(), titles[0]
            expect(p.locator("#items .group").first).to_have_text("更早")
            expect(p.locator("#items .item-sub").first).to_contain_text(fixture.work.name)

            # Pagination + selection survive tab switching without resetting to page 1.
            btn("加载更多").click()
            expect(p.locator("#items .item")).to_have_count(24)
            p.locator("#items .item").nth(22).click()
            picked_title = p.locator("#heading").inner_text()
            btn("个人记忆").click()
            btn("对话记录").click()
            expect(p.locator("#items .item")).to_have_count(24)
            expect(p.locator("#heading")).to_have_text(picked_title)

            # Search state survives tab switch and returns with match intact, plus thinking summaries + filters.
            p.locator("#search").fill("海棠")
            expect(p.locator("#items .item")).to_have_count(1)
            expect(p.locator(".thinking-step summary")).to_contain_text("思考摘要")
            expect(p.locator(".thread-filters")).to_contain_text("思考摘要 (1)")
            expect(p.locator(".thread-filters")).to_contain_text("操作记录 (1)")
            expect(p.locator(".detail-meta-strip")).to_be_visible()
            expect(p.locator(".detail-meta-strip")).to_contain_text("feat/haitang-ui")
            expect(p.locator(".detail-meta-strip")).to_contain_text("claude-sonnet-4-5")
            btn("复制交接").click()
            expect(p.locator("#handoff")).to_be_visible()
            assert not p.evaluate("window.__uxCopied")
            draft = p.locator("#handoffText").input_value()
            assert str(fixture.work) not in draft and "design.md" not in draft
            btn("取消").click()
            expect(p.locator("#handoff")).not_to_be_visible()
            assert not p.evaluate("window.__uxCopied")
            btn("复制交接").click()
            p.locator("#handoffText").fill(draft.replace("灰蓝色", "湖蓝色"))
            btn("复制内容").click()
            copied = p.evaluate("window.__uxCopied")
            assert "湖蓝色" in copied and "灰蓝色" not in copied, copied
            assert "feat/haitang-ui" in copied and "claude-sonnet-4-5" in copied, copied
            assert "思考摘要" in copied and "操作记录" in copied, copied

            btn("个人记忆").click()
            btn("对话记录").click()
            expect(p.locator("#search")).to_have_value("海棠")
            expect(p.locator("#items .item")).to_have_count(1)

            # Verify Project/Workspace & Feature facet bar filtering and responsiveness.
            p.locator("#search").fill("")
            expect(p.locator("#historyFacetBar")).to_be_visible()
            expect(p.locator("#containerFilter")).to_be_visible()
            expect(p.locator("#featureFilter")).to_be_visible()
            p.locator("#featureFilter").select_option("thinking")
            expect(p.locator("#items .item")).to_have_count(1)
            p.locator("#featureFilter").select_option("")
            expect(p.locator("#items .item")).to_have_count(20)

            # Add a ChatGPT Project chat and verify switching container filter between Project & Workspace.
            proj_url = "https://chatgpt.com/g/g-p-alpha-ux/c/ux-proj-01"
            Writer(fixture.web / "permit.json", "chrome-extension://" + "a" * 32 + "/",
                   proj_url, continuous=True, gemini_digest="scope:" + "a" * 64).capture({
                "url": proj_url,
                "title": "UX Project Alpha",
                "messages": [
                    {"id": "uxu1", "role": "user", "text": "Verify project filter chip."},
                    {"id": "uxa1", "role": "assistant", "text": "Project filter chip active."},
                ],
                "context": {
                    "platform": "chatgpt", "container_id": "g-p-alpha-ux",
                    "container_name": "Alpha UX Project", "container_type": "chatgpt_project",
                    "model": "o3", "features": ["project", "canvas"],
                },
            })
            p.locator("#refresh").click()
            p.locator("#containerFilter").select_option(label="Alpha UX Project · ChatGPT (1)")
            expect(p.locator("#items .item")).to_have_count(1)
            expect(p.locator("#detail .detail-meta-strip")).to_contain_text("Alpha UX Project")
            for w in (720, 390):
                p.set_viewport_size(dict(width=w, height=800))
                assert p.evaluate("document.documentElement.scrollWidth <= innerWidth")
            p.set_viewport_size(dict(width=1280, height=800))
            p.locator("#containerFilter").select_option("")
            p.locator("#search").fill("海棠")
            expect(p.locator("#items .item")).to_have_count(1)

            # Save a conversation turn directly into Personal Memories, and Settings immediately shows 1 条.
            p.locator(".turn").first.get_by_role("button", name="存为个人记忆").click()
            p.locator("#name").fill("海棠颜色")
            btn("保存").click()
            btn("授权设置").click()
            expect(p.locator("#statProfiles")).to_have_text("1 条")
            btn("个人记忆").click()
            expect(p.locator("#items .item")).to_have_count(1)
            expect(p.locator("#detail h1")).to_have_text("海棠颜色")

            # Record an in-thread correction directly from Conversations toolbar -> shown as My local note.
            btn("对话记录").click()
            btn("记录更正").click()
            p.locator("#correctText").fill("海棠主题色改为靛青色")
            btn("保存更正").click()
            expect(p.locator("#detail .local-note")).to_contain_text("我的本地备注")
            expect(p.locator("#detail .local-note")).to_contain_text("靛青色")
            p.locator(".turn.assistant").get_by_role("button", name="更正这条消息").click()
            expect(p.locator("#correctAnchor")).to_contain_text("灰蓝色")
            p.locator("#correctText").fill("最终确认用墨绿。")
            btn("保存更正").click()
            expect(p.locator("#detail .local-note")).to_have_count(2)
            btn("查看原话").click()
            expect(p.locator(".turn.assistant")).to_be_focused()
            btn("查看最新更正").click()
            expect(p.locator(".local-note").last).to_be_focused()
            expect(p.locator(".local-note").last).to_contain_text("墨绿")

            # Verify brand icon renders, Status Overview & Connected Tools cards appear, and project pause works.
            assert p.locator(".brand-icon").evaluate("img => img.complete && img.naturalWidth > 0")
            btn("授权设置").click()
            expect(p.locator("#projectPauses")).to_be_visible()
            p.locator("#projectPauses").get_by_role("button", name="暂停本项目").click()
            expect(p.locator("#projectPauses").get_by_role("button", name="恢复本项目")).to_be_visible()
            btn("对话记录").click()
            expect(p.locator("#items .item")).to_have_count(0)
            expect(p.locator("#detail")).not_to_contain_text("海棠")
            p.locator("#detail").get_by_role("button", name="清除筛选").click()
            expect(p.locator("#items .item")).to_have_count(1)
            expect(p.locator("#detail .detail-meta-strip")).to_contain_text("Alpha UX Project")
            btn("授权设置").click()
            p.locator("#projectPauses").get_by_role("button", name="恢复本项目").click()
            expect(p.locator("#projectPauses").get_by_role("button", name="暂停本项目")).to_be_visible()
            expect(p.locator("#statusGrid")).to_be_visible()
            expect(p.locator("#statWeb")).to_contain_text("段")
            expect(p.locator("#statGroup")).to_contain_text("默认组")
            expect(p.locator("#bindGemini")).to_be_visible()
            expect(p.locator("#connectChatGPT")).to_be_visible()
            expect(p.locator("#codingTools .tool-card")).to_have_count(4)
            first_card = p.locator("#codingTools .tool-card").first
            first_card.get_by_role("button", name="仅召回").click()
            expect(first_card.locator(".pill")).to_have_text("仅召回")
            first_card.get_by_role("button", name="断开连接").click()
            first_card.get_by_role("button", name="恢复仅召回").click()
            expect(first_card.locator(".pill")).to_have_text("仅召回")
            sync.assert_not_called()
            first_card.get_by_role("button", name="保存并同步").click()
            expect(first_card.locator(".pill")).to_have_text("保存并同步")
            sync.assert_called_once_with(platforms=["codex"])
            expect(p.locator("#webSharingToggle")).to_be_enabled()
            expect(p.locator("#shareChatGPTToggle")).to_be_enabled()
            expect(p.locator("#cliDetails")).to_be_visible()
            expect(p.locator("#repairClients")).to_be_enabled()
            expect(p.locator("#syncHistory")).to_be_enabled()
            expect(p.locator("#exportArchive")).to_be_enabled()

            # Import error at 840px width is clearly visible with Retry action.
            p.set_viewport_size(dict(width=840, height=760))
            btn("对话记录").click()
            btn("导入历史").click()
            expect(p.locator("#error")).to_be_visible()
            expect(p.locator("#error").get_by_role("button", name="重试")).to_be_visible()

            # Disconnected host NEVER shows green "采集中" in the footer.
            btn("授权设置").click()
            p.evaluate("window.fail = true")
            btn("重新连接").click()
            expect(p.locator("#binding")).to_contain_text("无法核验")
            expect(p.locator("#state")).to_have_text("未连接")
            assert not p.locator("#state").evaluate("el => el.classList.contains('on')")
            assert not errors, errors
        print("Manager UX (disconnect state, real dates, titles, tab state, save-to-memory, 840px error, mobile empty) OK")
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        try:
            check_cancelled_send_and_edit_protection(browser)
            check_dismiss_stays_quiet(browser)
            check_manager_ux(browser)
        finally:
            browser.close()
