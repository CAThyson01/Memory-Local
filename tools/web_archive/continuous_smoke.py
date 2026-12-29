"""Windows Chrome for Testing, real extension and temporary per-user native host."""
import argparse
import os
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from memory.archive import Archive
from memory.shared import SharedMemory
from tools.web_archive.prepare import prepare
from tools.web_archive.register import register
from tools.web_archive.setup_windows import EXT, extension_id
from tools.web_archive.smoke import GPT, GEMINI, PAIRS


def public_editor(context, provider):
    chatgpt = provider == "chatgpt"
    url = "https://chatgpt.com/" if chatgpt else "https://gemini.google.com/app"
    question, answer = ("orchard", "evidence beta") if chatgpt else ("thermostat", "evidence alpha")
    page = context.new_page()
    context.unroute("https://**/*")
    context.set_offline(False)
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        print(provider, "public page", response.status, flush=True)
        page.wait_for_selector("textarea:visible, [contenteditable=true]:visible", timeout=120000)
        page.wait_for_timeout(2000)
    finally:
        context.set_offline(True)
    if page.url != url:
        raise RuntimeError("Unexpected destination")
    field = page.locator("textarea:visible, [contenteditable=true]:visible")
    if field.count() != 1 or field.evaluate("e => !!(e.value || e.innerText.trim())"):
        raise RuntimeError("Expected an empty guest editor")
    page.bring_to_front()
    field.click(timeout=5000)
    page.wait_for_function("document.hasFocus() && document.activeElement.matches('textarea,[contenteditable=true]')")
    async_state = """async () => {
      const [tab] = await chrome.tabs.query({active:true, currentWindow:true});
      const badge = await chrome.action.getBadgeText({tabId:tab.id});
      const [frame] = await chrome.scripting.executeScript({target:{tabId:tab.id},
        func: () => [document.readyState, !!globalThis.memoryLifecycle, !!globalThis.stopMemoryRecall,
          document.hasFocus(), document.activeElement.matches(globalThis.memorySelector || 'body')]});
      return [badge, frame.result];
    }"""
    options = next(p for p in context.pages if p.url.startswith("chrome-extension://"))
    print(provider, "before input", options.evaluate(async_state), flush=True)
    page.keyboard.insert_text(question)
    page.wait_for_timeout(5500)
    text = field.evaluate("e => e.value || e.innerText")
    if text.strip() != question or page.locator("[data-memory-preview]").count() != 1:
        print(provider, "after input", options.evaluate(async_state),
              question in text, text.count("[CTX_INJECT"), flush=True)
        raise AssertionError("Expected a separate preview and an unchanged question")
    print(provider, "public editor with installed extension OK", flush=True)
    page.close()


def test_manager(settings, screenshot):
    from playwright.sync_api import expect

    def button(name):
        return settings.get_by_role("button", name=name, exact=True)

    settings.set_viewport_size({"width": 1440, "height": 900})
    settings.locator("#search").wait_for(timeout=10000)
    button("新增记忆").click()
    settings.locator("#name").fill("开发环境")
    settings.locator("#value").fill("PowerShell")
    settings.locator("#triggers").fill("终端，命令行")
    button("保存").click()
    expect(settings.locator("#detail h1")).to_have_text("开发环境")
    button("自动整理").click()
    expect(settings.locator("#items .item")).to_have_count(3)
    button("全部").click()
    expect(settings.locator("#items .item")).to_have_count(4)
    settings.locator("#items .item").filter(has_text="回复风格").click()
    expect(settings.locator("#detail blockquote")).to_have_text("我喜欢回答先说结论，然后再解释原因。")
    if screenshot:
        settings.screenshot(path=screenshot)
    button("编辑记忆").click()
    settings.locator("#value").fill("直接给结论")
    button("保存").click()
    expect(settings.locator("#detail .value")).to_have_text("直接给结论")
    expect(settings.locator("#detail blockquote")).to_have_count(0)
    settings.locator("#search").fill("直接给")
    expect(settings.locator("#items .item")).to_have_count(1)
    button("忘记").click()
    button("取消").click()
    button("忘记").click()
    button("确认删除").click()
    expect(settings.locator("#items .item")).to_have_count(0)
    button("对话记录").click()
    settings.locator("#search").fill("Windows 11")
    expect(settings.locator("#items .item")).to_have_count(1)
    expect(settings.locator(".turn")).to_have_count(6)
    hit = settings.locator(".turn.match")
    expect(hit).to_contain_text("我常用 Windows 11")
    hit.get_by_role("button", name="撤销消息").click()
    button("确认删除").click()
    expect(settings.locator("#items .item")).to_have_count(0)
    button("个人记忆").click()
    expect(settings.locator("#search")).to_have_value("直接给")
    settings.locator("#search").fill("")
    expect(settings.locator("#items .item")).to_have_count(2)
    settings.set_viewport_size({"width": 390, "height": 844})
    assert settings.evaluate("document.documentElement.scrollWidth <= innerWidth")
    settings.set_viewport_size({"width": 1440, "height": 900})
    button("授权设置").click()
    expect(settings.locator("#scope")).to_contain_text("自动整理已开启")
    print("Manager create, filter, edit, forget, search, revoke and mobile width OK", flush=True)


def first_connection(context, settings, folder, origin):
    """New managed archive, real settings buttons, offline site identities."""
    from playwright.sync_api import expect

    def permit():
        return json.loads((folder / "permit.json").read_bytes())

    settings.goto(origin + "/options.html")
    settings.locator("#library").wait_for()
    settings.locator("[data-tab=settings]").click()
    assert set(permit()["require_binding"]) == {"chatgpt", "gemini"}
    other = context.new_page()
    other.goto("https://gemini.google.com/app")
    settings.bring_to_front()
    settings.locator("#bindGemini:enabled").click()
    dialog = settings.locator("#linkAccount")
    expect(dialog).to_contain_text("wrong@example.invalid")
    dialog.locator("button[value=cancel]").click()
    expect(settings.locator("#bindGemini")).to_be_enabled()
    assert "gemini_digest" not in permit()
    expect(settings.locator("#linkIdentity")).to_be_empty()
    other.locator("a[role=button]").evaluate(
        "a => a.setAttribute('aria-label','Google Account: test@example.invalid')")
    settings.locator("#bindGemini").click()
    expect(dialog).to_contain_text("test@example.invalid")
    dialog.locator("button[value=link]").click()
    expect(settings.locator("#unbindGemini")).to_be_visible()
    assert permit().get("gemini_digest")
    settings.locator("#pause:enabled").click()
    expect(settings.locator("#enable")).to_be_visible()
    settings.locator("#bindGemini").click()
    expect(settings.locator("#binding")).to_have_text("Gemini 账号核对成功。")
    expect(settings.locator("#enable")).to_be_visible()
    page = context.new_page()
    page.goto("https://chatgpt.com/")
    page.evaluate("""() => document.body.insertAdjacentHTML('afterbegin',
      '<aside><div><img src="https://lh3.googleusercontent.com/a/abcdefghijklmnopqrstuvwxyz">' +
      '<button id="profile" aria-haspopup="menu" aria-label="Open profile menu" aria-controls="account" ' +
      'aria-expanded="true">Test User</button></div></aside>' +
      '<div role="menu" id="account" aria-labelledby="profile">' +
      '<div id="switch" role="menuitem" aria-expanded="true" aria-haspopup="menu" ' +
      'aria-controls="workspaces"><img alt="Avatar">Test User</div></div>' +
      '<div role="menu" id="workspaces" aria-labelledby="switch">' +
      '<div role="menuitem">school@example.invalid</div><div role="menuitem">Personal</div>' +
      '<div role="menuitem">home@example.invalid</div>' +
      '<div role="menuitem" aria-current="true">Personal</div></div>')""")
    settings.bring_to_front()
    settings.locator("#connectChatGPT:enabled").click()
    expect(dialog).to_contain_text("home@example.invalid · Personal")
    expect(dialog).not_to_contain_text("school@example.invalid")
    dialog.locator("button[value=link]").click()
    expect(settings.locator("#unbindChatGPT")).to_be_visible()
    expect(settings.locator("#enable")).to_be_visible()
    assert (folder / "chatgpt.sha256").read_text("ascii").startswith("scope:")
    assert b"@example.invalid" not in (folder / "permit.json").read_bytes()
    settings.locator("#enable").click()
    expect(settings.locator("#pause")).to_be_visible()
    print("First connection: cancel, Gemini verify, two ChatGPT accounts and pause preserved OK", flush=True)


def run(root, pw, chrome, public=False, bound=False, bundle=None, screenshot=None, *, onboard=False):
    name = "org.memory.fixture_" + uuid4().hex
    if bundle:
        shutil.copytree(bundle, root / "app")
        extension = root / "app" / "_internal" / EXT
    else:
        extension = root / "extension"
        shutil.copytree(Path(__file__).parent / "extension", extension)
    # Pregrant only the two fixture origins in this disposable copy. No browser
    # permission dialog can be clicked by the headless test.
    manifest = extension / "manifest.json"
    config = json.loads(manifest.read_text(encoding="utf8"))
    config["host_permissions"] = config["optional_host_permissions"]
    manifest.write_text(json.dumps(config), encoding="utf8")
    for filename in ("worker.js", "options.js"):
        path = extension / filename
        path.write_text(path.read_text(encoding="utf8").replace("org.memory.archive", name),
                        encoding="utf8")

    def launch():
        context = pw.chromium.launch_persistent_context(root / "profile", executable_path=chrome,
            headless=not public, locale="zh-CN", env=dict(os.environ), args=["--disable-background-networking",
                                f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
        context.set_offline(True)
        context.route("https://**/*", lambda r: r.fulfill(content_type="text/html",
            body='<meta charset="utf-8"><title>Demo</title><main></main>' +
            ('<textarea id="prompt-textarea"></textarea>' if r.request.url.startswith("https://chatgpt.com/")
             else '<div style="min-height:1px"><a role="button" href="https://accounts.google.com/" '
                  'aria-label="Google Account: wrong@example.invalid">Account</a></div>'
                  '<rich-textarea><textarea></textarea></rich-textarea>')))
        return context

    folder = root / "data"
    context = launch()
    worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
    origin = worker.url.rsplit("/", 1)[0]
    if bundle:
        assert extension_id(extension) == origin.split("/")[-1]
    # Use the same launch.cmd as the frozen setup wizard in the temporary folder.
    with patch.object(sys, "frozen", bool(bundle), create=True):
        original = prepare(folder, origin.split("/")[-1], "home", "demo", continuous=True,
                           gemini_email="test@example.invalid" if bound else None,
                           profile_to=["gemini"] if bound else None, manage=True, auto_profile=bound)
    if not onboard:
        # The upgrade path starts with an older permit that can still collect
        # unscoped GPT conversations before the first profile pin.
        policy = json.loads((folder / "permit.json").read_bytes())
        policy.pop("require_binding")
        (folder / "permit.json").write_text(json.dumps(policy), encoding="utf8")
    data = json.loads(original.read_text(encoding="utf8"))
    (folder / (name+".json")).write_text(json.dumps(dict(data, name=name)), encoding="utf8")
    archive = Archive(folder / "personal.db")
    reader = SharedMemory(archive, "demo", "check")

    def saved(page, term, url):
        until = time.monotonic() + 12
        while time.monotonic() < until:
            if reader.recall(term)["hits"]:
                assert reader.read(url)["messages"][0]["text"] == term
                return
            page.wait_for_timeout(250)
        raise AssertionError("Conversation was not archived: " + url)

    def recall(page, question, answer):
        page.bring_to_front()
        current_worker = (context.service_workers[0] if context.service_workers
                          else context.wait_for_event("serviceworker", timeout=10000))
        until = time.monotonic() + 12
        while not current_worker.evaluate("""async () => {
          const [tab] = await chrome.tabs.query({active:true, currentWindow:true});
          const [frame] = await chrome.scripting.executeScript({target:{tabId:tab.id},
            func: () => !!globalThis.stopMemoryRecall && !!globalThis.memoryAccount?.()});
          return frame.result;
        }"""):
            if time.monotonic() > until:
                raise AssertionError("Recall did not arm after account verification")
            page.wait_for_timeout(200)
        page.locator("textarea").fill(question)
        page.locator("[data-memory-preview]").wait_for(timeout=12000)
        assert page.locator("textarea").input_value() == question
        page.evaluate("""document.addEventListener('keydown', e => {
          e.preventDefault(); window.submitted = e.target.value;
        }, {once:true})""")
        page.locator("textarea").press("Enter")
        text = page.evaluate("submitted")
        assert text.count("[CTX_INJECT") == 1 and text.endswith(question) and answer in text

    with patch.object(sys, "frozen", bool(bundle), create=True):
        register(folder, name=name)
    try:
        settings = context.new_page()
        if onboard:
            return first_connection(context, settings, folder, origin)
        if bound:
            from tools.web_archive.host import Writer
            from tests.test_web_archive import snapshot
            url = "https://chatgpt.com/c/manager"
            writer = Writer(folder / "permit.json", origin + "/", url, continuous=True)
            writer.capture(snapshot("我常用 Windows 11", "收到", "我偏好用简体中文回复", "好的",
                                    "我喜欢回答先说结论，然后再解释原因。", "明白", url=url))
        settings.goto(origin + "/options.html")
        if bound:
            test_manager(settings, screenshot)
            archive.forget_profile("demo", "回复语言")
            archive.forget_profile("demo", "开发环境")
            archive.set_profile("demo", "layout", "compact tables", ["layout"])
        settings.locator("#enable").click()
        settings.locator("#pause:enabled").wait_for(timeout=8000)
        if bound:
            from playwright.sync_api import expect
            expect(settings.locator("#saveOriginals")).not_to_be_checked()
            settings.locator("#saveOriginals").check()
        page = context.new_page()
        page.goto("https://chatgpt.com/")
        if bound:
            # Real file selection, trusted Send and a provisional SPA address.
            sample = root / "local.txt"
            sample.write_bytes(b"private_fixture_not_for_recall" + b"x" * 410000)
            removed = root / "removed.txt"
            removed.write_bytes(b"cancelled")
            page.evaluate("""() => {
              const form = document.body.appendChild(document.createElement('form'));
              form.innerHTML = '<input type=file multiple><button type=button aria-label="local.txt">file</button>' +
                '<button type=button aria-label="Send">Send</button>';
              form.append(document.querySelector('textarea'));
            }""")
            page.wait_for_timeout(1000)
            page.locator("input[type=file]").set_input_files([sample, removed])
            page.locator("textarea").fill("thermostat")
            page.get_by_role("button", name="Send").click()
            page.evaluate("history.pushState({}, '', '/c/local-thread%3Atest')")
            page.locator("textarea").fill("")
        page.evaluate("url => history.pushState({}, '', url)", GPT)
        page.locator("main").evaluate("(e,html) => e.innerHTML=html",
            PAIRS[GPT].format(n=1, q="thermostat" + ('<span data-file-name="local.txt"></span>'
                                                     if bound else ""), a="evidence alpha") + (PAIRS[GPT].format(
                n=2, q="两种植物的浇水时间有什么区别？",
                a='<p>建议分开浇水。两种植物对水分的需求不同。</p>'
                  '<table><tr><th>植物</th><th>浇水时机</th></tr>'
                  '<tr><td>薄荷</td><td>表层土壤微干时</td></tr>'
                  '<tr><td>迷迭香</td><td>土壤干透后</td></tr></table>'
                  '<p>每盆用水量 <math><mi>V</mi><mo>=</mo><mfrac><mi>Q</mi><mi>n</mi></mfrac></math></p>'
                  '<pre><code>volume = total / pots</code></pre>'
                  '<img alt="样本" src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==">'
                  '<a download="plants.csv" href="data:text/csv;base64,YSxiCg==">plants.csv</a>')
                if bound else ""))
        saved(page, "thermostat", GPT)
        page.evaluate("history.pushState({}, '', '/c/slow')")
        page.wait_for_timeout(3500)
        assert len(reader.recall("thermostat")["hits"]) == 1
        print("ChatGPT SPA capture OK", flush=True)
        if bound:
            from playwright.sync_api import expect
            settings.bring_to_front()
            settings.locator('[data-tab="history"]').click()
            settings.locator("#search").fill("薄荷")
            expect(settings.locator(".turn.match table td")).to_have_count(4, timeout=10000)
            expect(settings.locator(".turn")).to_have_count(4)
            expect(settings.locator(".turn pre code")).to_have_text("volume = total / pots")
            expect(settings.locator(".turn math mfrac")).to_have_count(1)
            expect(settings.locator(".turn a[download='plants.csv']")).to_have_count(1)
            original = settings.locator(".original a[download]")
            expect(original).to_have_attribute("download", "local.txt", timeout=10000)
            with settings.expect_download() as download:
                original.click()
            assert download.value.path().read_bytes() == sample.read_bytes()
            # Substitute only the OS dialog. Exercise Chrome's real FileSystemWritableFileStream
            # in the isolated test profile's origin-private storage.
            settings.evaluate("""() => {
              window.showSaveFilePicker = async ({suggestedName}) => {
                const dir = await navigator.storage.getDirectory();
                return dir.getFileHandle(suggestedName,{create:true});
              };
            }""")
            save_as = settings.locator(".original").get_by_role("button", name="另存为")
            save_as.click()
            expect(save_as).to_be_enabled()
            saved_text = settings.evaluate("""async () => {
              const dir = await navigator.storage.getDirectory();
              const file = await dir.getFileHandle("local.txt");
              return (await file.getFile()).text();
            }""")
            assert saved_text.encode() == sample.read_bytes()
            assert not reader.recall("private_fixture_not_for_recall")["hits"]
            print("Confirmed upload, removed file exclusion and chunked download OK", flush=True)
            expect(settings.locator(".turn img")).to_have_js_property("naturalWidth", 1)
            settings.locator("#search").clear()
            expect(settings.locator("#items .item")).to_have_count(2)
            expect(settings.locator(".turn table")).to_be_visible()
            if screenshot:
                settings.screenshot(path=screenshot.with_name(screenshot.stem + "-history.png"))
            print("Rich conversation round trip OK", flush=True)
        other = context.new_page()
        base = "https://gemini.google.com" + ("/u/1" if bound else "") + "/app"
        other.goto(base)
        if bound:
            account = other.locator("a[role=button]")
            other.locator("textarea").fill("thermostat")
            other.wait_for_timeout(2700)
            assert not other.locator("[data-memory-preview]").count()
            other.locator("textarea").fill("")
            account.evaluate("a => a.setAttribute('aria-label','Google 账号: test@example.invalid')")
            other.wait_for_timeout(1300)
            other.locator("textarea").fill("thermostat")
            other.locator("[data-memory-preview]").wait_for(timeout=8000)
            account.evaluate("a => a.removeAttribute('aria-label')")
            other.locator("[data-memory-preview]").wait_for(state="detached", timeout=3000)
            other.locator("textarea").fill("")
            account.evaluate("a => a.setAttribute('aria-label','Google Account: test@example.invalid')")
            other.wait_for_timeout(1200)
            print("Wrong account and missing identity blocked, staged evidence discarded", flush=True)
            from memory import coding, coding_hooks
            work = root / "workspace"
            work.mkdir()
            coding.main(["connect", "codex", "--capture", "--workspace", str(work)])
            def hook(kind, **fields):
                return coding_hooks.handle(coding.folder(work), work, "codex",
                    dict(cwd=str(work), session_id="demo", hook_event_name=kind, **fields))
            hook("UserPromptSubmit", prompt="juniper_142")
            hook("Stop", last_assistant_message="lilac_834")
            recall(other, "juniper_142", "lilac_834")
            print("Coding to Gemini separate preview and submission OK", flush=True)
            recall(other, "layout", "compact tables")
            recall(other, "thermostat layout", "compact tables")
            assert "evidence alpha" in other.evaluate("submitted")
            print("Bound profile-only and combined recall OK", flush=True)
            for change in ("replace", "forget"):
                other.locator("textarea").fill("layout " + change)
                panel = other.locator("[data-memory-preview]")
                panel.wait_for(timeout=8000)
                # Cross the fail-closed heartbeat deadline before changing SQLite.
                other.wait_for_timeout(3100)
                assert panel.is_visible(), "Unchanged profile preview lost its monitor"
                if change == "replace":
                    archive.set_profile("demo", "layout", "numbered lists", ["layout"])
                else:
                    archive.forget_profile("demo", "layout")
                panel.wait_for(state="detached", timeout=4000)
                assert other.locator("textarea").input_value() == "layout " + change
                if change == "replace":
                    recall(other, "layout", "numbered lists")
            print("Profile replacement and deletion withdrew staged previews OK", flush=True)
        recall(other, "thermostat", "evidence alpha")
        other.evaluate("url => history.pushState({}, '', url)", base + "/demo")
        if bound:
            other.evaluate("""() => {
              document.querySelector('a[role=button]').hidden = true;
              document.body.insertAdjacentHTML('beforeend',
                '<sidenav-mavatar-footer hidden><a gem-open-account-menu href="https://accounts.google.com/" ' +
                'aria-label="Google Account: wrong@example.invalid"></a></sidenav-mavatar-footer>');
            }""")
        other.locator("main").evaluate("(e,html) => e.innerHTML=html",
            PAIRS[GEMINI].format(n=1, q="orchard", a="evidence beta"))
        if bound:
            other.wait_for_timeout(3400)
            assert not reader.recall("orchard")["hits"]
            other.locator("sidenav-mavatar-footer a").evaluate(
                "a => a.setAttribute('aria-label','Google Account: test@example.invalid')")
            other.wait_for_timeout(3200)
            assert not reader.recall("orchard")["hits"]
            other.locator("main").evaluate("(e,html) => e.innerHTML=html",
                PAIRS[GEMINI].format(n=1, q="orchard", a="evidence beta"))
            print("Conflicting header and sidebar identities blocked", flush=True)
        saved(other, "orchard", GEMINI)
        if bound:
            assert "evidence beta" in str(hook("UserPromptSubmit", prompt="orchard"))
            print("Gemini capture to coding context OK", flush=True)
        if bound:
            # Restore the approved identity before the native binding round trip.
            # The previous account's messages may still be on screen.
            account.evaluate("""async (a, html) => {
              const label = a.getAttribute('aria-label');
              a.setAttribute('aria-label', 'Google Account: wrong@example.invalid');
              document.querySelector('main').insertAdjacentHTML('beforeend', html);
              await new Promise(resolve => setTimeout(resolve, 0));
              a.setAttribute('aria-label', label);
            }""", PAIRS[GEMINI].format(n=2, q="rapidfixture", a="never"))
            other.wait_for_timeout(4500)
            assert not reader.recall("rapidfixture")["hits"], "Fast account switch leaked a turn"
            other.locator("main").evaluate("(e,html) => e.innerHTML=html",
                PAIRS[GEMINI].format(n=1, q="orchard", a="evidence beta") +
                PAIRS[GEMINI].format(n=2, q="freshtranscript", a="confirmed"))
            other.wait_for_timeout(4500)
            assert reader.read(GEMINI)["messages"][2]["text"] == "freshtranscript"
            assert not reader.recall("rapidfixture")["hits"]
            print("Fast account switch isolated and fresh transcript captured", flush=True)
            account.evaluate("a => a.setAttribute('aria-label','Google Account: wrong@example.invalid')")
            other.locator("main").evaluate("(e,html) => e.insertAdjacentHTML('beforeend',html)",
                PAIRS[GEMINI].format(n=3, q="forbiddenfixture", a="never"))
            other.wait_for_timeout(3500)
            assert not reader.recall("forbiddenfixture")["hits"]
            account.evaluate("a => a.setAttribute('aria-label','Google Account: test@example.invalid')")
            other.wait_for_timeout(3500)
            assert not reader.recall("forbiddenfixture")["hits"]
            print("Account change stopped capture OK", flush=True)
        print("Gemini recall and capture OK", flush=True)
        context.close()
        context = launch()
        page = context.new_page()
        page.goto("https://chatgpt.com/c/second")
        if bound and not public:
            settings = context.new_page()
            settings.goto(origin + "/options.html")
            settings.locator("#pause").click()
            settings.locator("#settings").wait_for(state="hidden", timeout=8000)
            settings.locator("[data-tab=settings]").click()
            page.evaluate("""() => document.body.insertAdjacentHTML('afterbegin',
              '<aside><div><img src="https://lh3.googleusercontent.com/a/abcdefghijklmnopqrstuvwxyz">' +
              '<button aria-haspopup="menu" aria-label="Open profile menu">Test User</button></div></aside>')""")
            settings.locator("#pinChatGPT:enabled").click()
            expect(settings.locator("#profileLock")).to_have_text("ChatGPT 资料已锁定")
            settings.locator("#enable").click()
            settings.locator("#pause:enabled").wait_for(timeout=8000)
            settings.close()
        recall(page, "orchard", "evidence beta")
        print("Reverse recall after browser restart OK", flush=True)
        page.locator("textarea").fill("orchard details")
        panel = page.locator("[data-memory-preview]")
        panel.wait_for(timeout=8000)
        if bound and not public:
            avatar = page.locator("aside div img")
            old = avatar.get_attribute("src")
            avatar.evaluate("el => el.src += 'changed'")
            panel.wait_for(state="detached", timeout=4000)
            page.locator("main").evaluate("(e,html) => e.innerHTML=html",
                PAIRS[GPT].format(n=1, q="wrongprofilefixture", a="never"))
            page.wait_for_timeout(3000)
            avatar.evaluate("(el,url) => el.src=url", old)
            page.wait_for_timeout(3500)
            assert not reader.recall("wrongprofilefixture")["hits"]
            page.locator("textarea").fill("orchard details")
            panel.wait_for(timeout=9000)
            print("ChatGPT profile change withdrew preview and quarantined transcript", flush=True)
        archive.revoke(reader.read(GEMINI)["messages"][1]["id"])
        panel.wait_for(state="detached", timeout=4000)
        assert page.locator("textarea").input_value() == "orchard details"
        print("Revoked quotation withdrawn without changing draft OK", flush=True)
        settings = context.new_page()
        settings.goto(origin + "/options.html")
        settings.locator("#pause").click()
        settings.locator("#enable:enabled").wait_for(timeout=5000)
        page.bring_to_front()
        page.locator("main").evaluate("(e,html) => e.innerHTML=html",
            PAIRS[GPT].format(n=1, q="pausedfixture", a="never during pause"))
        page.locator("textarea").fill("orchard")
        page.wait_for_timeout(3500)
        assert page.locator("textarea").input_value() == "orchard"
        assert not reader.recall("pausedfixture")["hits"]
        page.locator("main").evaluate("(e,html) => e.innerHTML=html",
            PAIRS[GPT].format(n=1, q="resumedfixture", a="resume"))
        settings.bring_to_front()
        settings.locator("#enable").click()
        saved(page, "resumedfixture", "https://chatgpt.com/c/second")
        assert not reader.recall("pausedfixture")["hits"]
        print("Pause and resume OK", flush=True)
        if bound and not public:
            settings.locator("#pause").click()
            settings.locator("#settings").wait_for(state="hidden", timeout=8000)
            settings.locator("[data-tab=settings]").click()
            page.evaluate("""() => {
              const button = document.querySelector('aside button');
              button.id = 'userMenu';
              button.setAttribute('aria-controls','account');
              button.setAttribute('aria-expanded','true');
              document.body.insertAdjacentHTML('beforeend',
                '<div role="menu" id="account" aria-labelledby="userMenu">' +
                '<div id="switch" role="menuitem" aria-expanded="true" aria-haspopup="menu" ' +
                'aria-controls="workspaces"><img alt="Avatar">Test User</div></div>' +
                '<div role="menu" id="workspaces" aria-labelledby="switch">' +
                '<div id="email" role="menuitem">user@example.invalid</div>' +
                '<div id="space" role="menuitem" aria-current="true">Personal</div></div>');
            }""")
            settings.locator("#scopeChatGPT:enabled").click()
            expect(settings.locator("#profileLock")).to_have_text("已锁定 ChatGPT 邮箱与工作区")
            settings.locator("#enable").click()
            settings.locator("#pause:enabled").wait_for(timeout=8000)
            page.bring_to_front()
            page.wait_for_timeout(2000)
            for field, wrong, correct in (("email", "other@example.invalid", "user@example.invalid"),
                                          ("space", "Another workspace", "Personal")):
                page.locator("textarea").fill("freshtranscript")
                panel.wait_for(timeout=9000)
                page.locator("#" + field).evaluate("(e,v) => e.textContent=v", wrong)
                panel.wait_for(state="detached", timeout=4000)
                page.locator("main").evaluate("(e,html) => e.insertAdjacentHTML('beforeend',html)",
                    PAIRS[GPT].format(n=2, q="forbiddenscope", a="never"))
                page.wait_for_timeout(3000)
                assert not reader.recall("forbiddenscope")["hits"]
                page.locator("#" + field).evaluate("(e,v) => e.textContent=v", correct)
                page.wait_for_timeout(2000)
                page.locator("textarea").fill("")
            assert not reader.recall("forbiddenscope")["hits"]
            print("Same avatar with changed email or workspace stayed isolated", flush=True)
        if public:
            page.close()
            for provider in ("chatgpt", "gemini"):
                public_editor(context, provider)
    finally:
        try:
            context.close()
        finally:
            register(folder, remove=True, name=name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", required=True, type=Path)
    parser.add_argument("--bundle", type=Path, help="Test a packaged Windows release in a temporary copy")
    parser.add_argument("--screenshot", type=Path, help="Save the synthetic manager page in bound mode")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--public", action="store_true", help="Also load the real guest homepages")
    scope.add_argument("--bound", action="store_true", help="Exercise account binding and switching")
    args = parser.parse_args()
    with sync_playwright() as pw:
        for onboard in ([True, False] if args.bound else [False]):
            with TemporaryDirectory() as tmp, patch.dict(
                    os.environ, MEMORY_HOME=str(Path(tmp) / "private"), MEMORY_WEB_HOME=str(Path(tmp) / "data")):
                run(Path(tmp).resolve(), pw, args.chrome.resolve(strict=True), args.public,
                    args.bound and not onboard, args.bundle, args.screenshot, onboard=onboard)
