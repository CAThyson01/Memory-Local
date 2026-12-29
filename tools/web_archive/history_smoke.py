"""Offline six-client import and original download in Chrome, with temporary stores."""
import base64
import json
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from memory.history import run
from tests.test_history import History
from .language_smoke import PAGE
from .manager import manage


def seed(case):
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    content = [dict(type="text", text="claude demo"),
               dict(type="image", filename="sample.png",
                    source=dict(type="base64", media_type="image/png", data=png)),
               dict(type="document", filename="demo.txt",
                    source=dict(type="base64", media_type="text/plain", data="Zm9v"))]
    sources = {
        "chatgpt": [dict(id="demo", title="GPT", current_node="m", mapping=dict(m=dict(
            parent=None, message=dict(author=dict(role="user"), content=dict(parts=["chatgpt demo"])))) )],
        "gemini": dict(id="demo", messages=[dict(role="user", text="gemini demo")]),
        "opencode": dict(info=dict(id="demo"), messages=[dict(info=dict(id="m", role="user"),
                         parts=[dict(type="text", text="opencode demo")])]),
        "claude": dict(sessionId="demo", type="user", message=dict(role="user", content=content)),
        "antigravity": dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                            conversationId="demo", content="antigravity demo"),
        "codex": [dict(type="session_meta", payload=dict(id="demo", cwd=str(case.work))),
                  dict(type="response_item", payload=dict(type="message", role="user",
                        content=[dict(type="input_text", text="codex demo")]))],
    }
    for site, data in sources.items():
        case.file.write_text("\n".join(map(json.dumps, data)) if site == "codex" else json.dumps(data))
        stats = run(site, [case.file], case.work, apply=True)
        assert stats["imported"] == 1, (site, stats)
        if site == "claude":
            assert stats["originals"] == 2
    return base64.b64decode(png)


def check(case, browser):
    png = seed(case)
    with browser.new_context(locale="en-US", offline=True) as context:
        page = context.new_page()
        page.expose_function("dispatch", lambda event: manage(case.permit, event))
        page.add_init_script("""
            window.chrome.storage = {
              local:{get:async()=>({continuous:true})}, onChanged:{addListener(){}}
            };
            window.chrome.runtime = {id:"demo", sendNativeMessage:async (_,event)=>
              event.op==="binding" ? {status:"binding"} : window.dispatch(event)};
        """)
        page.goto(PAGE)
        page.get_by_role("button", name="Conversations", exact=True).click()
        expect(page.locator(".item")).to_have_count(6)
        for name, client in [("ChatGPT", "chatgpt"), ("Gemini", "gemini"), ("Codex", "codex"),
                             ("Antigravity", "antigravity"), ("OpenCode", "opencode"), ("Claude Code", "claude")]:
            page.locator("#filters").get_by_role("button", name=name, exact=True).click()
            expect(page.locator(".item")).to_have_count(1)
            expect(page.locator("#detail")).to_contain_text(client + " demo")
        image = page.get_by_alt_text("sample.png")
        expect(image).to_be_visible()
        assert image.evaluate("async el => {await el.decode(); return el.naturalWidth}") == 1
        for name, expected in [("sample.png", png), ("demo.txt", b"foo")]:
            with page.expect_download() as download:
                page.locator(f'a[download="{name}"]').click()
            assert Path(download.value.path()).read_bytes() == expected


if __name__ == "__main__":
    fixture = History()
    try:
        fixture.setUp()
        with sync_playwright() as playwright:
            chrome = playwright.chromium.launch(channel="chrome", headless=True)
            check(fixture, chrome)
            chrome.close()
    finally:
        fixture.doCleanups()
    print("Six platform filters, image decode and byte-for-byte downloads passed.")
