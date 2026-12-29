"""Exercise draft insertion on isolated synthetic Chrome pages without network access."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


SCRIPT = Path(__file__).parent / "extension" / "composer.js"
PREFIX = "[CTX_INJECT memory.client/1]\n反例 <b>文本</b>\n\nCurrent user request:\n"


def check(page, url, html, selector):
    page.route("**/*", lambda route: route.fulfill(
        content_type="text/html", body=f'<meta charset="utf-8"><form>{html}<button>Send</button></form>'))
    page.goto(url)
    page.evaluate("""() => {
      window.events = [];
      for (const name of ['input', 'submit', 'click', 'keydown'])
        document.addEventListener(name, e => events.push(name));
    }""")

    def call(expected=None):
        page.add_script_tag(path=SCRIPT)
        return page.evaluate("args => memoryComposer(...args)",
                             [url, expected, PREFIX + expected if expected else None])

    field = page.locator(selector)
    assert call() is None
    field.fill("请继续")
    assert call() == "请继续"
    field.fill("问题已改")
    assert call("请继续") is False
    assert call() == "问题已改"
    field.evaluate("(el) => el.style.visibility = 'hidden'")
    assert call() is None
    field.evaluate("(el) => el.style.visibility = ''")
    page.evaluate("""() => {
      const form = document.querySelector('form');
      document.body.append(form.cloneNode(true));
    }""")
    assert call("问题已改") is False
    page.evaluate("document.querySelector('form:last-of-type').remove()")
    page.evaluate("history.pushState({}, '', '#changed')")
    assert call("问题已改") is False
    page.evaluate("url => history.replaceState({}, '', url)", url)
    page.evaluate("events.length = 0")
    assert call("问题已改") is True
    result = field.evaluate("""el => el.value ?? [...el.childNodes].map(p => p.textContent).join("\\n")""")
    assert result == PREFIX + "问题已改", repr(result)
    assert page.locator("b").count() == 0
    assert call() is None
    events = page.evaluate("events")
    assert events and set(events) == {"input"}, events
    print(url, "OK")


def check_auto(page):
    page.route("**/*", lambda route: route.fulfill(content_type="text/html",
        body='<textarea id="mobile-composer-prompt" data-mobile-composer-prompt></textarea>'))
    page.goto("https://chatgpt.com/")
    page.evaluate("""() => {
      window.calls = [];
      window.chrome.runtime = {sendMessage: async msg => {
        if (!msg.draft) return {status:'armed', expires:Math.floor(Date.now()/1000)+30};
        calls.push(msg.draft);
        return new Promise(resolve => window.finish = () => resolve({status:'draft',
          expires:Math.floor(Date.now()/1000)+30, text:'[CTX_INJECT test] ' + msg.draft}));
      }};
    }""")
    page.add_script_tag(path=SCRIPT)
    page.add_script_tag(path=SCRIPT.with_name("auto.js"))
    field = page.locator("textarea")
    field.fill("first draft")
    page.wait_for_function("calls.length === 1", timeout=5000)
    field.fill("changed draft")
    page.evaluate("finish()")
    assert field.input_value() == "changed draft"
    page.wait_for_function("calls.length === 2", timeout=5000)
    page.evaluate("history.pushState({}, '', '/c/other'); finish()")
    page.wait_for_function("!window.stopMemoryRecall", timeout=3000)
    assert field.input_value() == "changed draft"
    assert page.evaluate("calls") == ["first draft", "changed draft"]
    print("Automatic recall dropped late replies after edit and navigation")


def check_gemini_managed_edits(page):
    # The live rich editor sometimes handles the trusted beforeinput itself.
    # There is then no browser input event even though the draft has changed.
    page.route("**/*", lambda route: route.fulfill(content_type="text/html",
        body='<rich-textarea><div class="ql-editor" contenteditable="true"></div></rich-textarea>'))
    page.goto("https://gemini.google.com/app")
    page.evaluate("""() => {
      window.calls = [];
      window.chrome.runtime = {sendMessage: async msg => {
        if (!msg.draft) return {status:'armed', expires:Math.floor(Date.now()/1000)+60};
        calls.push(msg.draft);
        return {status:'draft', expires:Math.floor(Date.now()/1000)+60,
                text:'[CTX_INJECT fixture]\\nCurrent user request:\\n'+msg.draft};
      }};
      const editor = document.querySelector('.ql-editor');
      editor.addEventListener('beforeinput', e => {
        if (e.data === 'native') return;
        e.preventDefault();
        if (e.data !== 'cancel') editor.textContent = e.data;
      });
    }""")
    page.add_script_tag(path=SCRIPT)
    page.add_script_tag(path=SCRIPT.with_name("auto.js"))
    field = page.locator(".ql-editor")
    field.click()
    page.keyboard.insert_text("first question")
    panel = page.locator("[data-memory-preview]")
    panel.wait_for(timeout=4500)
    assert field.inner_text() == "first question"
    page.keyboard.insert_text("next question")
    panel.wait_for(state="detached", timeout=1000)
    page.wait_for_function("calls.length === 2", timeout=4500)
    page.keyboard.insert_text("cancel")
    page.wait_for_timeout(1700)
    assert page.evaluate("calls") == ["first question", "next question"]
    page.evaluate("""document.querySelector('.ql-editor').dispatchEvent(
        new InputEvent('beforeinput', {bubbles:true, data:'synthetic', inputType:'insertText'}))""")
    page.wait_for_timeout(1700)
    assert page.evaluate("calls.length") == 2
    field.press("Control+a")
    page.keyboard.insert_text("native")
    page.wait_for_timeout(1800)
    assert page.evaluate("calls") == ["first question", "next question", "native"]
    print("Gemini handled edits, cancellation, synthetic event rejection and single lookup OK")


def check_preview(page):
    page.route("**/*", lambda route: route.fulfill(content_type="text/html",
        body='<textarea id="prompt-textarea"></textarea><button data-testid="send-button">Send</button>'))
    page.goto("https://chatgpt.com/")
    page.add_script_tag(path=SCRIPT)
    field = page.locator("textarea")
    field.fill("original question")
    def stage():
        assert page.evaluate("""prefix => memoryComposer(location.href, 'original question',
            prefix+'original question', Math.floor(Date.now()/1000)+30)""", PREFIX)
        assert field.input_value() == "original question"
        assert "CTX_INJECT" not in page.locator("body").inner_text()
    stage()
    panel = page.locator("[data-memory-preview]")
    bounds = panel.bounding_box()
    page.mouse.click(bounds["x"] + 20, bounds["y"] + 16)
    assert panel.bounding_box()["height"] > bounds["height"]
    bounds = panel.bounding_box()
    page.mouse.click(bounds["x"] + bounds["width"] - 20, bounds["y"] + 16)
    assert not panel.count() and field.input_value() == "original question"
    stage()
    page.evaluate("document.dispatchEvent(new Event('visibilitychange', {bubbles:true}))")
    assert not panel.count() and field.input_value() == "original question"
    # A site rerender can remove or hide the panel without editing the draft.
    # Send immediately, before the periodic preview check runs.
    for change in ("e.remove()", "e.style.opacity='0'", "e.style.right='-100vw'",
                   "e.style.pointerEvents='none'"):
        stage()
        panel.evaluate("e => " + change)
        page.locator("button").click()
        assert field.input_value() == "original question", change
        assert not panel.count()
    stage()
    panel.evaluate("e => e.hidden = true")
    field.press("Enter")
    assert field.input_value().strip() == "original question" and not panel.count()
    field.fill("original question")
    stage()
    field.press("Shift+Enter")
    assert "CTX_INJECT" not in field.input_value() and not panel.count()
    field.fill("original question")
    stage()
    field.evaluate("e => { const copy=e.cloneNode(true); copy.value=e.value; e.replaceWith(copy); }")
    page.wait_for_timeout(600)
    assert panel.count() == 1
    page.locator("button").evaluate("e => e.click()")
    assert field.input_value() == "original question"
    page.locator("button").click()
    assert field.input_value() == PREFIX + "original question"
    field.fill("original question")
    page.evaluate("""() => {
      const form=document.body.appendChild(document.createElement('form'));
      form.append(document.querySelector('textarea'));
      const button=document.querySelector('button');
      button.removeAttribute('data-testid');
      button.type='button';
      button.setAttribute('aria-label','发送');
    }""")
    stage()
    page.locator("button").click()
    assert field.input_value() == "original question"
    page.evaluate("document.querySelector('form').append(document.querySelector('button'))")
    page.locator("button").click()
    assert field.input_value() == PREFIX + "original question"
    # A cancelled send can leave the same live composer on the next project.
    page.evaluate("history.pushState({}, '', '/g/g-p-other/c/new')")
    expect(field).to_have_value("original question", timeout=1200)
    print("Preview, cancel, edit, synthetic event rejection and scoped native click OK")


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True, args=["--disable-background-networking"])
        print("Chrome", browser.version)
        for url, html, selector in [
            ("https://chatgpt.com/", '<textarea id="prompt-textarea"></textarea>', "#prompt-textarea"),
            ("https://chatgpt.com/c/demo",
             '<div id="prompt-textarea" contenteditable="true"><p><br></p></div>', "#prompt-textarea"),
            ("https://gemini.google.com/app",
             '<rich-textarea><div class="ql-editor" contenteditable="true"></div></rich-textarea>', ".ql-editor"),
            ("https://gemini.google.com/app/demo",
             "<rich-textarea><textarea></textarea></rich-textarea>", "textarea"),
        ]:
            context = browser.new_context(service_workers="block", offline=True)
            check(context.new_page(), url, html, selector)
            context.close()
        context = browser.new_context(service_workers="block", offline=True)
        check_auto(context.new_page())
        check_gemini_managed_edits(context.new_page())
        check_preview(context.new_page())
        context.close()
        browser.close()
