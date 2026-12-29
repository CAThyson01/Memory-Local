"""Check canceled sends and rapid typing against offline ChatGPT/Gemini editor fixtures."""
from pathlib import Path

from playwright.sync_api import sync_playwright

EXT = Path(__file__).parent / "extension"
DRAFT = "Original question / 原问题"
PREFIX = "[CTX_INJECT memory.client/1]\nReference\n\nCurrent user request:\n"


def check_editor(browser, url, editable):
    tag = ('<div id="prompt-textarea" class="ql-editor" contenteditable="true"></div>' if editable
           else '<textarea id="prompt-textarea"></textarea>')
    with browser.new_context(offline=True, service_workers="block") as ctx:
        page = ctx.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=(
            '<main><rich-textarea>' + tag + '</rich-textarea></main><aside>Sidebar</aside>')))
        page.goto(url)
        page.add_script_tag(path=EXT / "composer.js")
        field = page.locator("#prompt-textarea")
        page.evaluate("""() => {
            const editor = document.getElementById('prompt-textarea');
            window.editorText = () => editor.value ?? editor.innerText;
            editor.addEventListener('keydown', event => {
              if (event.key !== 'Enter') return;
              event.preventDefault();
              window.capture = editorText();
              if (window.accepted) {
                if (editor.isContentEditable) editor.textContent = '';
                else editor.value = '';
              }
            });
        }""")
        failures = []
        for scenario in ("immediate-edit", "unrelated-busy", "switched-tab", "accepted", "plain"):
            page.evaluate("""mode => {
                window.accepted = mode === 'accepted';
                window.capture = null;
                document.querySelector('aside').ariaBusy = mode === 'unrelated-busy' ? 'true' : 'false';
            }""", scenario)
            field.fill(DRAFT)
            assert page.evaluate("""([draft,prefix]) => memoryComposer(location.href, draft, prefix+draft,
                                Math.ceil(Date.now()/1000)+60)""", [DRAFT, PREFIX])
            assert page.evaluate("editorText()") == DRAFT
            field.press("Enter")
            # Chromium inserts an extra visual line for an empty contenteditable block.
            sent = page.evaluate("window.capture")
            assert sent.startswith("[CTX_INJECT ") and sent.endswith(DRAFT)
            expected = "" if scenario == "accepted" else DRAFT
            if scenario == "immediate-edit":
                field.press_sequentially(" updated")
                expected += " updated"
            if scenario == "switched-tab":
                page.evaluate("document.dispatchEvent(new Event('visibilitychange', {bubbles:true}))")
            page.wait_for_timeout(500)
            actual = page.evaluate("editorText()")
            if actual != expected:
                failures.append((scenario, actual))
        print(url, "contenteditable" if editable else "textarea", "failures", failures, flush=True)
        return failures


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True, args=["--disable-background-networking"])
        try:
            errors = [failure for url in ("https://chatgpt.com/", "https://gemini.google.com/app")
                      for editable in (False, True) for failure in check_editor(browser, url, editable)]
            assert not errors, errors
        finally:
            browser.close()
