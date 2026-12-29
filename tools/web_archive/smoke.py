"""Isolated Chrome renderer + stub extension port + real native process. No remote pages."""
from contextlib import ExitStack
import argparse
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time

from playwright.sync_api import sync_playwright

from memory.archive import Archive
from memory.shared import SharedMemory
from tests.test_web_archive import GPT, GEMINI, ORIGIN, frame
from tools.web_archive import host
from tools.prompt_recall import gemini
from tools.prompt_recall.common import _context, original_question
from tools.prompt_recall.prepare import prepare

PORT = """
window.events = [];
window.chrome.runtime = {connect: () => ({
  onDisconnect: {addListener: f => window.disconnected = f},
  onMessage: {addListener: f => window.deliver = f},
  postMessage: e => events.push(e),
  disconnect: () => window.stopped = true
})};
"""
PAIRS = {
    GPT: """<div data-message-author-role="user" data-message-id="q{n}">
            <div class="whitespace-pre-wrap">{q}</div></div>
            <div data-message-author-role="assistant" data-message-id="a{n}">
            <div class="markdown">{a}</div></div>""",
    GEMINI: """<user-query><div class="query-text">{q}</div></user-query>
               <model-response><message-content>{a}</message-content></model-response>"""
}


CLOCK = ["让神经元有自己的时钟，即便没有输入，内部状态也一直在变。反例是恒温箱。",
         "先假设变化是线性的。", "更正：只是假设，尚未验证。", "收到。"]
NORMAL = ["如何跨月召回", "答案甲", "追问", "修正为乙"]


def test_page(browser, url, root, archive, turns):
    def exchange(obj):
        process.stdin.write(frame(obj))
        process.stdin.flush()
        size, = struct.unpack("=I", process.stdout.read(4))
        reply = json.loads(process.stdout.read(size))
        assert reply["status"] in ("ready", "saved"), reply
        page.evaluate("msg => window.deliver(msg)", reply)

    permit = root / "permit.json"
    with ExitStack() as stack:
        process = stack.enter_context(subprocess.Popen(
            [sys.executable, "-I", "-B", host.__file__, str(permit), ORIGIN],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE))
        stack.callback(process.stdin.close)
        context = browser.new_context(service_workers="block", offline=True)
        stack.callback(context.close)
        page = context.new_page()
        pair = PAIRS[url]
        html = ('<!doctype html><meta charset="utf-8"><title>Demo</title><main>'
                '<textarea>UNSENT_DRAFT</textarea><button data-testid="stop-button">stop</button>'
                + pair.format(n=1, q=turns[0], a="partial") + '</main>')
        page.route("**/*", lambda r: r.fulfill(body=html, content_type="text/html")
                   if r.request.url == url else r.abort())
        page.goto(url)
        page.evaluate(PORT)
        page.add_script_tag(path=Path(__file__).parent / "extension" / "observe.js")
        exchange({"url": url})
        page.wait_for_timeout(2200)
        assert page.evaluate("events.every(e => e.status === 'waiting')")
        page.evaluate("""answer => {
          document.querySelector('.markdown, message-content').innerText = answer;
          document.querySelector('button').remove();
        }""", turns[1])
        for n in [1, 2]:
            page.wait_for_function("events.some(e => e.messages)", timeout=6000)
            event = page.evaluate("events.splice(0).find(e => e.messages)")
            assert len(event["messages"]) == 2*n
            assert all(s not in json.dumps(event) for s in ("UNSENT_DRAFT", "partial"))
            exchange(event)
            if n == 1:
                page.locator("main").evaluate("(el, pair) => el.insertAdjacentHTML('beforeend',pair)",
                                              pair.format(n=2, q=turns[2], a=turns[3]))
        packet = _context({"messages": [] if url == GEMINI else [
            {"role": "assistant", "text": "fixture evidence"}],
            "profile": [{"name": "layout", "value": "fixture preference"}]})
        delivered = packet + "\n\nCurrent user request:\nOnly my question"
        page.locator("main").evaluate("(el, html) => el.insertAdjacentHTML('beforeend', html)",
                                      pair.format(n=3, q="placeholder", a="answer"))
        field = page.locator(".whitespace-pre-wrap, .query-text").filter(has_text="placeholder")
        field.evaluate("el => el.id = 'folded-fixture'")
        field = page.locator("#folded-fixture")
        field.evaluate("(el, text) => { el.style.whiteSpace='pre-wrap'; el.textContent=text; }", delivered)
        if url == GEMINI:
            field.evaluate(r"""(el, text) => {
              el.style.setProperty('display','block','important');
              const label = document.createElement('h5');
              label.className = 'cdk-visually-hidden screen-reader-user-query-label';
              label.textContent = '你说 ' + text.slice(0, 100);
              el.replaceChildren(label);
              for (const line of text.split('\n')) {
                const p = document.createElement('p');
                p.className = 'query-text-line';
                p.append(line || document.createElement('br'));
                el.append(p);
              }
            }""", delivered)
        page.locator("summary").wait_for(timeout=4000)
        assert field.is_hidden() and "Only my question" in page.locator("main").inner_text()
        assert "fixture preference" not in page.locator("main").inner_text()
        assert page.locator("details div").is_hidden()
        if url == GEMINI:
            page.locator("summary").evaluate("""el => el.closest('user-query').addEventListener(
                'click', () => window.bubbleExpanded = true)""")
        page.locator("summary").click()
        assert page.locator("details div").inner_text() == delivered
        assert page.locator("details").evaluate("el=>el.open && !window.bubbleExpanded")
        page.locator("summary").click()
        assert "CTX_INJECT" not in page.locator("main").inner_text()
        page.wait_for_function("events.some(e => e.messages)", timeout=6000)
        assert page.evaluate("events.splice(0).find(e => e.messages).messages[4].text") == delivered
        # The display-only turns are outside the verified export fixture.
        # Acknowledge the UI event so the observer can process the next turn.
        page.evaluate("window.deliver({status:'saved'})")
        editor = '<textarea id="prompt-textarea"></textarea>' if url == GPT else (
            '<rich-textarea><textarea></textarea></rich-textarea>')
        page.locator("textarea").evaluate("(el, html) => el.outerHTML = html", editor)
        page.evaluate(r"""packet => {
          window.packet = packet;
          chrome.runtime.sendMessage = async msg => {
            if (msg.badge) { window.badge = msg.badge; return; }
            const expires = Math.floor(Date.now()/1000) + 60;
            return msg.draft ? {status:"draft", expires,
              text:window.packet + "\n\nCurrent user request:\n" + msg.draft} :
              {status:"armed", expires};
          };
        }""", packet)
        for script in ("composer.js", "auto.js"):
            page.add_script_tag(path=Path(__file__).parent / "extension" / script)
        draft = page.locator("textarea")
        preview = page.locator("[data-memory-preview]")
        draft.fill("A different follow-up")
        page.wait_for_function("window.badge === 'SEEN'", timeout=5000)
        assert not preview.count()
        updated = packet.replace("fixture preference", "updated preference")
        page.evaluate("packet => window.packet = packet", updated)
        draft.fill("What changed?")
        page.wait_for_function("window.badge === 'ADD'", timeout=5000)
        assert preview.count() == 1 and draft.input_value() == "What changed?"
        plain = _context({"messages": [{"role": "assistant", "text": "fixture evidence"}]})
        page.locator("main").evaluate("(el, html) => el.insertAdjacentHTML('beforeend', html)",
                                      pair.format(n=4, q="placeholder", a="answer"))
        page.locator(".whitespace-pre-wrap, .query-text").last.evaluate(
            "(el, text) => { el.style.whiteSpace='pre-wrap'; el.textContent=text; }",
            plain + "\n\nCurrent user request:\nNo profile")
        page.wait_for_function("document.querySelectorAll('summary').length === 2")
        assert page.evaluate(r"""packet => memoryAlreadyShown(location.href,
            packet + '\n\nCurrent user request:\nFollow up')""", plain)
        page.evaluate("history.pushState({}, '', 'another')")
        page.wait_for_function("window.stopped", timeout=3000)
        assert page.evaluate("!window.memoryAlreadyShown")
        assert field.is_visible() and not page.locator("details").count()
        if url == GEMINI:
            assert field.evaluate("el=>el.style.display==='block' && el.style.getPropertyPriority('display')==='important'")
        assert not page.evaluate("events.some(e => e.messages)")
    source = "web:" + ("chatgpt" if url == GPT else "gemini") + ":home"
    client = SharedMemory(archive, "demo", "independent", read_sources=[source])
    assert client.before_prompt(turns[0])["hits"][0]["source"] == source
    assert [m["text"] for m in client.read(url)["messages"]] == turns
    print(source, "OK")


def test_gemini_prompt(root, archive):
    repo = root / "checkout"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                    "user.email=fixture@example.invalid", "commit", "-qm", "demo", "--allow-empty"], check=True)
    policy = root / "read.json"
    archive.set_profile("demo", "工作环境", "离线使用", ["召回"])
    prepare(policy, home=root, checkout=repo, destination="gemini-cli", binding="fixture",
            session="new", project="demo", minutes=2, follow_up=True,
            sources=["web:chatgpt:home", "chatgpt:home", "profile:demo"])
    event = dict(hook_event_name="BeforeAgent", session_id="new", cwd=str(repo), prompt="怎么做跨月召回")
    result = subprocess.run([sys.executable, "-I", "-B", gemini.__file__, str(policy)],
        input=json.dumps(event).encode(), cwd=repo, capture_output=True, timeout=10, check=True)
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    payload = json.loads(context.split("\n")[-1])
    assert payload["source"] == "web:chatgpt:home"
    assert [m["text"] for m in payload["messages"]] == ["如何跨月召回", "答案甲", "追问", "修正为乙"]
    assert [item["value"] for item in payload["profile"]] == ["离线使用"]
    print("ChatGPT fixture -> Gemini CLI BeforeAgent with follow-up and profile OK")


def test_draft(browser, root, target, source, models):
    def native(name, event):
        assert name == "org.memory.archive"
        if "versions" in event:
            assert event["url"] == target
            host.Permit(root / "permit.json", ORIGIN).check_preview(target, None, event["versions"])
            return {"status": "current"}
        assert event in ({"url": target, "draft": prompt}, {"url": target, "auto": True},
                         {"url": target, "auto": True, "draft": prompt})
        # Optional test dependencies can live on PYTHONPATH in the developer environment.
        cmd = ([sys.executable, "-B", "-m", "tools.web_archive.host"] if models else
               [sys.executable, "-I", "-B", host.__file__])
        run = subprocess.run([*cmd, str(root / "permit.json"), ORIGIN],
                             input=frame(event), capture_output=True, check=True, timeout=45)
        return json.loads(run.stdout[4:])

    prompt = ("两次观测相隔很久时，网络怎样保留这段空白期里的变化？" if models else "怎么做跨月召回")
    context = browser.new_context(service_workers="block", offline=True)
    page = context.new_page()
    html = ('<div id="prompt-textarea" contenteditable="true"><p><br></p></div>' if source == "gemini"
            else '<rich-textarea><div class="ql-editor" contenteditable="true"></div></rich-textarea>')
    page.route("**/*", lambda r: r.fulfill(body=html, content_type="text/html")
               if r.request.url == target else r.abort())
    page.goto(target)
    page.locator("[contenteditable]").fill(prompt)
    page.expose_function("native", native)
    page.evaluate("""() => {
      window.badges = [];
      const noop = {addListener() {}};
      chrome.storage = {local: {async get() {return {};}}, onChanged:noop};
      chrome.permissions = {onRemoved:noop};
      chrome.commands = {onCommand: {addListener(f) {window.command = f;}}};
      chrome.action = {onClicked: noop, async setBadgeText({text}) {badges.push(text);}};
      chrome.tabs = {onUpdated: noop};
      chrome.runtime = {onStartup: noop, onInstalled: noop, onConnect: noop, sendNativeMessage: native,
        connect: () => ({onDisconnect:noop, onMessage:{addListener(fn){window.checked=fn;}},
          postMessage: data => native("org.memory.archive", data).then(window.checked),
          disconnect(){}}),
        onMessage: {addListener(fn) {window.receive = fn;}},
        sendMessage: msg => new Promise(resolve => receive(msg, {
          tab: {id:1, url:location.href}, frameId:0, url:location.href
        }, resolve))};
      chrome.scripting = {async executeScript(s) {
        if (s.files) return [{documentId: 'demo'}];
        return [{result: s.func(...s.args)}];
      }};
    }""")
    for script in ("composer.js", "worker.js"):
        page.add_script_tag(path=Path(__file__).parent / "extension" / script)
    page.evaluate("""() => {
      document.addEventListener('keydown', event => {
        if (event.key === 'Enter') {
          event.preventDefault();
          window.submitted = event.target.innerText;
        }
      });
    }""")
    page.evaluate("command('recall-draft', {url:location.href, id:1})")
    assert page.evaluate("badges.at(-1)") == "ADD", page.evaluate("badges")
    field = page.locator("[contenteditable]")
    assert field.inner_text() == prompt and page.locator("[data-memory-preview]").count() == 1
    field.press("Enter")
    text = page.evaluate("submitted")
    payload = json.loads(next(line for line in text.splitlines() if line.startswith("{")))
    assert payload["source"] == "web:" + source + ":home"
    assert [m["text"] for m in payload["messages"]] == (CLOCK if models else NORMAL)
    assert original_question(text) == prompt
    field.fill("")
    auto = Path(__file__).parent / "extension" / "auto.js"
    page.add_script_tag(path=auto)
    page.wait_for_function("badges.at(-1) === 'AUTO'", timeout=5000)
    for _ in range(2):
        field.fill("unfinished")
        field.fill(prompt)
        page.wait_for_function("badges.at(-1) === 'ADD'", timeout=25000)
        assert field.inner_text() == prompt
        assert page.locator("[data-memory-preview]").count() == 1
        field.press("Enter")
        assert original_question(page.evaluate("submitted")) == prompt
        assert source in page.evaluate("submitted")
        field.fill("")
        page.evaluate("badges.length = 0")
    page.add_script_tag(path=auto)
    page.wait_for_function("badges.at(-1) === 'OFF'", timeout=3000)
    field.fill(prompt)
    page.wait_for_timeout(1700)
    assert field.inner_text() == prompt and page.evaluate("badges.at(-1)") == "OFF"
    context.close()
    print(source, "->", target, "draft with follow-up OK")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", type=Path)
    models = parser.parse_args().models
    turns = CLOCK if models else NORMAL
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        root = Path(tmp).resolve()
        archive = Archive(root / "personal.db")
        baseline = root / "conversations.json"
        baseline.write_text(json.dumps([dict(id="demo", mapping={
            "q1": dict(parent=None, message=dict(author=dict(role="user"),
                                                content=dict(parts=[turns[0]]))),
            "a1": dict(parent="q1", message=dict(author=dict(role="assistant"),
                                                content=dict(parts=[turns[1]])))
        })]), encoding="utf8")
        archive.import_file(baseline, "demo", binding="home")
        browser = pw.chromium.launch(channel="chrome", headless=True, args=["--disable-background-networking"])
        print("Chrome", browser.version)
        try:
            for url in PAIRS:
                (root / "permit.json").write_text(json.dumps(dict(mode="web-archive", project="demo",
                    account="home", urls=[url], origin=ORIGIN, expires=int(time.time())+180,
                    require_export=url == GPT, database=str(archive.path))), encoding="utf8")
                test_page(browser, url, root, archive, turns)
            targets = ["https://gemini.google.com/app", "https://chatgpt.com/"]
            policy = dict(mode="web-archive", project="demo", account="home", urls=list(PAIRS),
                          origin=ORIGIN, expires=int(time.time())+180, database=str(archive.path),
                          recall_to=targets, auto_recall=True)
            if models:
                policy["models"] = str(models.resolve(strict=True))
            (root / "permit.json").write_text(json.dumps(policy), encoding="utf8")
            for target, source in zip(targets, ["chatgpt", "gemini"]):
                test_draft(browser, root, target, source, models)
        finally:
            browser.close()
        reader = SharedMemory(archive, "demo", "both")
        assert reader.read(GPT)["message_count"] == 4
        assert len(reader.recall(turns[0])["hits"]) == 2  # one per provider
        if not models:
            test_gemini_prompt(root, archive)


if __name__ == "__main__":
    main()
