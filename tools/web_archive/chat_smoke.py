"""Offline real-Chrome checks of the managed in-chat controls and send timing."""

from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from tools.prompt_recall.common import _context

EXT = Path(__file__).parent / "extension"
ENTRY = "[data-memory-private-entry]"
PRIVATE = "[data-memory-private]"
PREVIEW = "[data-memory-preview]"
HINT = "[data-memory-lock-hint]"
QUESTION = "When is the reading group?"
PACKET = _context({
    "source": "adapter:coding-chat:claude", "coverage": "later user correction from another chat",
    "messages": [
        {"role": "user", "text": "Before 4 pm", "timestamp": "2026-11-13T14:30:00Z"},
        {"role": "user", "text": "Now 5 pm", "timestamp": "2026-12-16T13:30:00Z"},
    ], "profile": [{"name": "layout", "value": "short lists"}],
}) + "\n\nCurrent user request:\n"
PROFILE = """
<aside><div><img src="https://lh3.googleusercontent.com/a/abcdefghijklmnopqrstuvwxyz">
<button id="profile" aria-label="Open profile menu" aria-haspopup="menu"
 aria-controls="menu" aria-expanded="false">Example User</button></div></aside>
<div id="menu" role="menu" aria-labelledby="profile" hidden>
  <div id="account" role="menuitem" aria-haspopup="menu" aria-controls="accounts" aria-expanded="false">
    <img alt="avatar">Example User</div></div>
<div id="accounts" role="menu" aria-labelledby="account" hidden>
  <div role="menuitem">test@example.invalid</div><div role="menuitem" aria-current="true">Personal</div></div>
<script>
profile.onclick=()=>{menu.hidden=false;profile.setAttribute('aria-expanded','true')};
account.onmouseenter=()=>{accounts.hidden=false;account.setAttribute('aria-expanded','true')};
</script>
"""
GEMINI = '<a role="button" href="https://accounts.google.com/" aria-label="Google Account: test@example.invalid">Test</a>'
HTML = """
<meta charset="utf-8">
<style>
body {font:16px system-ui}
main {width:min(88%,740px);margin:28px auto}
textarea {font:inherit;width:95%;padding:8px;min-height:48px}
.query-text,.whitespace-pre-wrap {white-space:pre-wrap}
</style>
<main><div id="timeline"></div><rich-textarea><textarea id="prompt-textarea"></textarea></rich-textarea>
<button data-testid="send-button">Send</button></main>
"""
# Keep shadow roots closed. The fixture saves references at creation only so
# tests can verify what the user sees and click real buttons at their centres.
HOST = """async ([gemini, packet, locale])=>{
const roots = new WeakMap(), attach = Element.prototype.attachShadow;
Element.prototype.attachShadow = function(opts) {
  const root = attach.call(this,opts);
  roots.set(this,root);
  return root;
};
window.panel = sel => roots.get(document.querySelector(sel));
const store = {continuous:true, language:locale}, listeners=[];
window.log = {calls:[], posted:0, sent:[], starts:0, warm:0};
window.packet = packet;
const expires = Math.ceil(Date.now()/1000)+120;
const field = document.querySelector('textarea');
field.addEventListener('input', ()=>{log.editAt=performance.now();});
function submit(e) {
  if (e.defaultPrevented || !e.isTrusted) return;
  e.preventDefault();
  log.sent.push(field.value);
  field.value='';
}
field.onkeydown=e=>{if (e.key==='Enter' && !e.shiftKey) submit(e)};
document.querySelector('[data-testid="send-button"]').onclick=submit;
const binding = {status:'binding', require_binding:['chatgpt','gemini']};
if (gemini) binding.gemini_digest=await memoryDigest('test@example.invalid');
else binding.chatgpt_digest='scope:'+await memoryDigest(JSON.stringify([
    memoryChatGPTIdentity(),JSON.stringify(['test@example.invalid','Personal'])]));
chrome.storage={local:{
  get:async()=>({...store}), set:async patch=>{
    Object.assign(store,patch);
    const changes=Object.fromEntries(Object.entries(patch).map(([key,newValue])=>[key,{newValue}]));
    for(const notify of listeners) notify(changes,'local');
  }}, onChanged:{addListener:fn=>listeners.push(fn)}};
chrome.runtime={
  sendMessage:async m=>{
    if(m.binding) return binding;
    if(m.badge) return null;
    if(m.webSync) return {status:'stopped'};
    if(m.warm) {log.warm++; log.warmDraft=m.draft; return {status:'warm',more:false};}
    if(!m.draft) return {status:'armed',warm:true,expires};
    log.calls.push(m.draft);
    log.delay=performance.now()-log.editAt;
    if(window.slow) await new Promise(resolve=>window.finish=resolve);
    if(m.draft.startsWith('Empty')) return {status:'empty'};
    return {status:'draft',text:window.packet + m.draft,expires};
  },
  connect:({name})=>{
    log.starts++;
    return {onMessage:{addListener(fn){fn({status:"ready",expires})}},
      onDisconnect:{addListener(){}},disconnect(){},postMessage(data){
        if(data.messages){log.posted++;log.last=data;}
      }};
  }
};
window.turn = (text) => {
  timeline.innerHTML = gemini ?
    '<user-query><div class=query-text></div></user-query><model-response><message-content>OK</message-content></model-response>' :
    '<div data-message-author-role=user data-message-id=q><div class=whitespace-pre-wrap></div></div>' +
    '<div data-message-author-role=assistant data-message-id=a><div class=markdown>OK</div></div>';
  timeline.querySelector('.query-text,.whitespace-pre-wrap').textContent=text;
};
}"""


@contextmanager
def fixture(browser, gemini=True, blank=False, *, path=None, session=None):
    language = "zh-CN" if gemini else "en"
    with browser.new_context(offline=True, service_workers="block", locale=language,
                             viewport={"width": 930, "height": 650}) as context:
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", lambda route: route.fulfill(
            content_type="text/html", body=(GEMINI if gemini else PROFILE) + HTML
        ) if route.request.resource_type == "document" else route.abort())
        url = "https://gemini.google.com/app" + ("" if blank else "/one") if gemini else "https://chatgpt.com/c/one"
        page.goto(url if path is None else ("https://gemini.google.com" if gemini else "https://chatgpt.com") + path)
        page.add_script_tag(path=EXT / "managed.js")
        page.evaluate(HOST, [gemini, PACKET, language])
        if session:
            page.evaluate("""session => {
              window.session = session;
              window.fetch = async path => ({ok:path === '/api/auth/session', json:async()=>window.session});
            }""", session)
        for script in ("composer", "auto", "observe", "continuous"):
            page.add_script_tag(path=EXT / (script + ".js"))
        expect(page.locator(ENTRY if gemini or session else HINT)).to_be_visible()
        yield page
        assert not errors, errors


def visible(page, selector):
    return page.evaluate("sel=>panel(sel).querySelector('div, section').innerText", selector)


def click(page, selector, child):
    x, y = page.evaluate("""([sel,child])=>{
      const el=panel(sel).querySelector(child);
      el.scrollIntoView({block:'nearest'});
      const rect=el.getBoundingClientRect();
      return [rect.x+rect.width/2,rect.y+rect.height/2];
    }""", [selector, child])
    page.mouse.click(x, y)


def check_private(browser):
    with fixture(browser, blank=True) as page:
        assert "开启私聊" in visible(page, ENTRY)
        click(page, ENTRY, "button")
        expect(page.locator(PRIVATE)).to_be_visible()
        page.locator("textarea").fill(QUESTION)
        page.locator("textarea").press("Enter")
        page.evaluate("history.pushState({},'', '/app/private');turn('Private question')")
        page.wait_for_timeout(2250)
        assert page.evaluate("!memoryAccount() && !log.calls.length && !log.starts && !log.posted")
        assert page.evaluate("log.sent") == [QUESTION]
        page.evaluate("history.pushState({},'', '/app');timeline.replaceChildren()")
        expect(page.locator(ENTRY)).to_be_visible()
        page.evaluate("history.pushState({},'', '/app/private')")
        expect(page.locator(PRIVATE)).to_be_visible()
        assert not page.evaluate("!!memoryAccount()")
    with fixture(browser) as page:
        page.locator("textarea").fill("Empty result?")
        page.wait_for_function("log.calls.length===1")
        assert "没有相关记忆" in visible(page, ENTRY)
        click(page, ENTRY, "button")
        expect(page.locator(PRIVATE)).to_be_visible()
        assert not page.evaluate("!!memoryAccount()")
    print("Private before typing, after no match, and across first-turn navigation OK")


def check_managed_context(browser):
    with fixture(browser, path="/u/1/gem/review/thread?pageId=none") as page:
        page.evaluate("""() => {
          document.body.insertAdjacentHTML('beforeend', '<side-navigation-content>' +
            '<a href="/u/1/gem/reviewer">Wrong Gem</a><a href="/u/2/gem/review">Wrong slot</a>' +
            '<a href="/u/1/gem/review">Review</a></side-navigation-content>');
          turn('Original question');
          timeline.querySelector('.query-text').setAttribute('data-test-id', 'gem-name');
        }""")
        page.wait_for_function("log.posted === 1", timeout=6000)
        saved = page.evaluate("log.last")
        assert saved["context"]["container_name"] == "Review"
        assert saved["context"]["source_url"] == "https://gemini.google.com/gem/review/thread"
        assert saved["messages"][0]["text"] == "Original question"
        page.evaluate("""() => {
          history.replaceState({}, '', '/u/1/gem/review/thread');
          timeline.insertAdjacentHTML('beforeend',
            '<user-query><div class=query-text>Another question</div></user-query>' +
            '<model-response><message-content>Answer</message-content></model-response>');
        }""")
        page.wait_for_function("log.last.messages.length === 4", timeout=6000)
        click(page, ENTRY, "button")
        expect(page.locator(PRIVATE)).to_be_visible()
        page.evaluate("history.pushState({},'', '/app/thread?pageId=none')")
        page.wait_for_timeout(600)
        expect(page.locator(PRIVATE)).to_be_visible()
        assert not page.evaluate("!!memoryAccount()")
    session = {"account": {"structure": "personal", "id": "home"}, "user": {"email": "test@example.invalid"}}
    with fixture(browser, gemini=False, path="/g/g-p-one/c/thread?model=o3", session=session) as page:
        page.evaluate("""() => {
          document.querySelector('aside').insertAdjacentHTML('beforeend',
            '<a href="/g/g-p-one-more/project">Wrong project</a><a href="/g/g-p-one/project">One</a>');
          turn('Exact wording');
        }""")
        page.wait_for_function("log.posted === 1", timeout=6000)
        saved = page.evaluate("log.last")
        assert saved["context"]["container_name"] == "One" and saved["context"]["model"] == "o3"
        assert saved["messages"][0]["text"] == "Exact wording"
        page.evaluate("history.pushState({}, '', '/?temporary-chat=true'); turn('Private text')")
        expect(page.locator(ENTRY)).to_have_count(0)
        page.evaluate("history.pushState({}, '', '/c/next')")
        expect(page.locator(ENTRY)).to_be_visible()
        page.wait_for_timeout(2400)
        assert page.evaluate("log.posted") == 1
        page.locator("textarea").fill(QUESTION)
        expect(page.locator(PREVIEW)).to_be_visible()
        page.evaluate("""() => {
          session.account = {id:'edu',structure:'workspace'};
          return chrome.storage.local.set({scopeChange:'another-tab'});
        }""")
        expect(page.locator(HINT)).to_be_visible()
        expect(page.locator(PREVIEW)).to_have_count(0)
        assert not page.evaluate("!!memoryAccount()")
        page.locator("textarea").press("Enter")
        assert page.evaluate("log.sent") == [QUESTION]
    print("Gem pageId, precise project links, unchanged messages and same-avatar workspace switch OK")


def check_fold(browser):
    with fixture(browser) as page:
        page.evaluate("turn(packet+'Original question')")
        summary = page.locator("summary").first
        expect(summary).to_be_visible()
        summary.click()
        expect(page.locator("#timeline")).to_contain_text("Now 5 pm")
        assert "CTX_INJECT" not in page.locator("#timeline").inner_text()
        page.locator("summary").last.click()
        assert "CTX_INJECT" in page.locator("#timeline").inner_text()
        page.evaluate("chrome.storage.local.set({continuous:false})")
        for state in ("pause", "resume", "private"):
            if state == "resume":
                page.evaluate("chrome.storage.local.set({continuous:true})")
                expect(page.locator(ENTRY)).to_be_visible()
            if state == "private":
                click(page, ENTRY, "button")
                expect(page.locator(PRIVATE)).to_be_visible()
            page.wait_for_function("!timeline.innerText.includes('CTX_INJECT')")
            page.evaluate("turn(packet+'Reopened question')")
            expect(page.locator("summary").first).to_be_visible()
            text = page.locator("#timeline").inner_text()
            assert "Reopened question" in text and "CTX_INJECT" not in text and "Now 5 pm" not in text
        page.wait_for_timeout(2100)
        assert not page.evaluate("log.posted")
    print("Original question remains folded during pause, reopen, resume and private mode OK")


def check_preview(browser):
    with fixture(browser, gemini=False) as page:
        page.evaluate("turn(packet+'Original question')")
        assert "hover" in visible(page, HINT)
        page.locator("#profile").click()
        assert not page.evaluate("!!memoryAccount()") and "CTX_INJECT" not in page.locator("#timeline").inner_text()
        page.locator("#account").hover()
        expect(page.locator(ENTRY)).to_be_visible()
        assert page.evaluate("!!memoryAccount()")
        page.evaluate("""() => {
          timeline.replaceChildren();
          packet=packet.replace('"text":"Now 5 pm"','"local_note":true,"text":"Now 5 pm"');
        }""")
        field = page.locator("textarea")
        field.fill(QUESTION)
        expect(page.locator(PREVIEW)).to_be_visible()
        assert "Claude Code" in visible(page, PREVIEW)
        click(page, PREVIEW, "header button")
        text = visible(page, PREVIEW)
        assert "Local correction" in text and "2026" in text and "short lists" in text
        assert text.index("Now 5 pm") < text.index("Before 4 pm") and "CTX_INJECT" not in text
        click(page, PREVIEW, "summary")
        assert "CTX_INJECT" in visible(page, PREVIEW)
        assert field.input_value() == QUESTION
        for width in (930, 380):
            page.set_viewport_size({"width": width, "height": 650})
            page.wait_for_timeout(80)
            panel, box = page.locator(PREVIEW).bounding_box(), field.bounding_box()
            assert panel["y"] >= box["y"] + box["height"] or panel["y"] + panel["height"] <= box["y"]
        click(page, PREVIEW, "header button:last-child")
        field.press_sequentially(" and venue")
        page.wait_for_timeout(420)
        assert page.evaluate("log.calls") == [QUESTION]
        field.press("Enter")
        assert page.evaluate("log.sent") == [QUESTION + " and venue"]
        field.press_sequentially("Another question?")
        expect(page.locator(PREVIEW)).to_be_visible()
        assert page.evaluate("log.calls") == [QUESTION, "Another question?"]
    print("Strict two-step unlock, private preview, narrow layout, skip and reset OK")


def check_fast_send(browser):
    with fixture(browser, blank=True) as page:
        field = page.locator("textarea")
        field.press_sequentially(QUESTION)
        preview = page.locator(PREVIEW)
        expect(preview).to_be_visible()
        delay = page.evaluate("log.delay")
        assert delay < 500 and page.evaluate("log.calls") == [QUESTION]
        assert page.evaluate("log.warm===1 && !log.warmDraft && !log.sent.length")
        click(page, PREVIEW, "header button")
        text = visible(page, PREVIEW)
        assert "后续更正" in text and text.index("Now 5 pm") < text.index("Before 4 pm")
        field.press("Enter")
        assert page.evaluate("log.sent") == [PACKET + QUESTION]
        page.evaluate("window.slow=true")
        field.fill("Another question?")
        page.wait_for_function("!!window.finish")
        assert "查找中" in visible(page, ENTRY)
        field.fill("Intermediate question?")
        page.wait_for_timeout(120)
        field.fill("Final question?")
        page.wait_for_timeout(120)
        assert page.evaluate("log.calls") == [QUESTION, "Another question?"]
        page.evaluate("window.slow=false;finish()")
        expect(preview).to_be_visible()
        assert page.evaluate("log.calls") == [QUESTION, "Another question?", "Final question?"]
        click(page, PREVIEW, "footer button")
        expect(page.locator(PRIVATE)).to_be_visible()
        assert not page.evaluate("!!memoryAccount()")
    for keyboard in (False, True):
        with fixture(browser) as page:
            page.evaluate("window.slow=true")
            field = page.locator("textarea")
            field.fill(QUESTION)
            page.wait_for_function("!!window.finish")
            if keyboard:
                field.press("Enter")
            else:
                page.locator('[data-testid="send-button"]').click()
            assert "不附带" in visible(page, ENTRY)
            page.evaluate("finish()")
            page.wait_for_timeout(400)
            assert page.evaluate("log.sent") == [QUESTION] and page.evaluate("log.calls") == [QUESTION]
            assert field.input_value() == "" and not page.locator(PREVIEW).count()
    print(f"First lookup after {delay:.0f} ms, coalescing, click/Enter before reply and no resubmit OK")


def check_pace_and_privacy(browser):
    with fixture(browser, blank=True) as page:
        field = page.locator("textarea")
        field.press_sequentially("Example time?", delay=340)
        expect(page.locator(PREVIEW)).to_be_visible()
        assert page.evaluate("log.calls") == ["Example time?"]
    for private in (True, False):
        with fixture(browser) as page:
            page.evaluate("window.slow=true")
            field = page.locator("textarea")
            field.fill(QUESTION)
            page.wait_for_function("!!window.finish")
            field.fill("Question queued behind the first?")
            page.wait_for_timeout(100)
            if private:
                click(page, ENTRY, "button")
                expect(page.locator(PRIVATE)).to_be_visible()
            else:
                page.evaluate("chrome.storage.local.set({continuous:false})")
            page.evaluate("finish()")
            field.fill("Private question?")
            page.wait_for_timeout(450)
            assert not page.evaluate("!!memoryAccount() || log.posted || log.sent.length")
            assert page.evaluate("log.calls") == [QUESTION]
            assert not page.locator(PREVIEW).count() and field.input_value() == "Private question?"
    print("Slow typing issues one lookup, pause and private mode discard pending replies and queued edits OK")


def check_instant_send(browser):
    # Real ChatGPT/Gemini submit handlers accept sendButton.click() after the
    # extension prepends memory on an immediate Enter keystroke.
    with fixture(browser, blank=True) as page:
        page.evaluate("""() => {
          chrome.storage.local.set({instantSend: true});
          const btn = document.querySelector('[data-testid="send-button"]');
          const field = document.querySelector('textarea');
          btn.onclick = e => {
            if (e.defaultPrevented) return;
            e.preventDefault();
            log.sent.push(field.value);
            field.value = '';
          };
        }""")
        page.wait_for_timeout(40)
        field = page.locator("textarea")
        # 1) Immediate Enter right after fill (0 ms pause) seamlessly attaches memory!
        field.fill(QUESTION)
        field.press("Enter")
        page.wait_for_function("log.sent.length === 1")
        assert page.evaluate("log.sent") == [PACKET + QUESTION]
        assert "已附带" in visible(page, ENTRY)
        # 2) Trailing punctuation preserves an already-staged preview without a second lookup.
        base = "When is the reading group"
        field.fill(base)
        expect(page.locator(PREVIEW)).to_be_visible()
        calls_before = page.evaluate("log.calls.length")
        field.press_sequentially("?")
        page.wait_for_timeout(200)
        assert page.evaluate("log.calls.length") == calls_before
        expect(page.locator(PREVIEW)).to_be_visible()
        field.press("Enter")
        page.wait_for_function("log.sent.length === 2")
        assert page.evaluate("log.sent[1]") == PACKET + base + "?"
        # 3) Slow host (>650ms) times out cleanly and sends original text untouched.
        page.evaluate("window.slow = true")
        field.fill("Slow question")
        field.press("Enter")
        page.wait_for_function("log.sent.length === 3", timeout=2500)
        assert page.evaluate("log.sent[2]") == "Slow question"
        page.evaluate("window.slow = false; finish && finish()")
    print("Seamless instant-send on immediate Enter, trailing punctuation preservation, and timeout fallback OK")


if __name__ == "__main__":
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome", headless=True, args=["--disable-background-networking"])
        try:
            check_private(chrome)
            check_managed_context(chrome)
            check_fold(chrome)
            check_preview(chrome)
            check_fast_send(chrome)
            check_pace_and_privacy(chrome)
            check_instant_send(chrome)
        finally:
            chrome.close()
