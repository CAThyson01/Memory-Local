"""Opt-in public editor check. Disposable Chrome, synthetic archive, no submission."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from playwright.sync_api import sync_playwright

from memory.archive import Archive
from tests.test_web_archive import GPT, GEMINI, ORIGIN, snapshot
from tools.web_archive.host import Permit, Writer


PAGES = {"chatgpt": ("https://chatgpt.com/", GEMINI),
         "gemini": ("https://gemini.google.com/app", GPT)}
EXT = Path(__file__).parent / "extension"
QUESTION = "How does the thermostat example work?"


def check(browser, provider, root):
    url, source = PAGES[provider]
    db = Archive(root / "personal.db")
    path = root / "permit.json"
    path.write_text(json.dumps(dict(mode="web-archive", account="fixture", project="demo",
        origin=ORIGIN, urls=[source], recall_to=[url], auto_recall=True,
        expires=int(time.time())+240, database=str(db.path))), encoding="utf8")
    Writer(path, ORIGIN).capture(snapshot("thermostat example", "synthetic answer",
        "correction: unverified", "acknowledged", url=source))
    context = browser.new_context(service_workers="block")
    try:
        page = context.new_page()
        response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        print(provider, browser.version, response.status, flush=True)
        if not response.ok:
            raise RuntimeError(f"Public page unavailable (HTTP {response.status})")
        page.wait_for_selector("textarea:visible, [contenteditable=true]:visible", timeout=120000)
        page.wait_for_timeout(1800)
        if page.url != url:
            raise RuntimeError("Unexpected destination")
        # Disable network before interacting with the page. Never use account data.
        context.set_offline(True)
        page.evaluate((EXT / "composer.js").read_text(encoding="utf8"))
        field = page.locator(page.evaluate("memorySelector")).filter(visible=True)
        if field.count() != 1 or field.evaluate("e => !!(e.value || e.innerText.trim())"):
            raise RuntimeError("Expected one empty supported editor")

        def relay(msg):
            if msg.get("url") == url and set(msg) == {"url", "versions"}:
                Permit(path, ORIGIN).check_preview(url, None, msg["versions"])
                return {"status": "current"}
            if msg.get("url") != url or msg.get("auto") is not True:
                return None
            if "badge" in msg:
                return None
            if "draft" in msg and msg["draft"] != QUESTION:
                return None
            return Permit(path, ORIGIN).recall(url, msg.get("draft"), automatic=True)

        page.expose_function("fixtureRelay", relay)
        page.evaluate("""() => {
          window.results = [];
          document.addEventListener("submit", e => {e.preventDefault(); results.push("SUBMIT");}, true);
          window.chrome.runtime = {connect: () => ({
            onDisconnect:{addListener(){}}, onMessage:{addListener(fn){window.checked=fn;}},
            postMessage: data => fixtureRelay(data).then(window.checked), disconnect(){}
          }), sendMessage: async msg => {
            const reply = await fixtureRelay(msg);
            results.push(msg.badge || reply?.status || "ERR");
            return reply;
          }};
        }""")
        page.evaluate((EXT / "auto.js").read_text(encoding="utf8"))
        page.wait_for_function("results.includes('armed')", timeout=5000)
        page.bring_to_front()
        field.click(timeout=5000)
        page.wait_for_function("document.hasFocus() && document.activeElement.matches(memorySelector)",
                               timeout=8000)
        page.keyboard.insert_text(QUESTION)
        page.wait_for_timeout(4000)
        results = page.evaluate("results")
        text = field.evaluate("e => e.value || e.innerText")
        if (results != ["armed", "draft", "ADD"] or text.strip() != QUESTION
                or page.locator("[data-memory-preview]").count() != 1):
            state = field.evaluate("""e => [document.hasFocus(), document.activeElement === e,
                e.localName, document.visibilityState, !!window.stopMemoryRecall]""")
            raise AssertionError(f"Editor did not retain evidence, statuses {results}, "
                                 f"focus, active, tag, visibility, armed {state}, question={QUESTION in text}")
        # An editor can replace a DOM-only edit on the next framework update.
        page.keyboard.insert_text("!")
        page.wait_for_timeout(2100)
        updated = field.evaluate("e => e.value || e.innerText")
        if updated.strip() != QUESTION + "!" or page.locator("[data-memory-preview]").count():
            raise AssertionError("Draft or caret did not survive continued editing")
        print(provider, "automatic draft retained after continued editing, no submission", flush=True)
    finally:
        context.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=PAGES)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        chrome = pw.chromium.launch(channel="chrome", headless=False)
        try:
            check(chrome, args.provider, Path(tmp).resolve())
        finally:
            chrome.close()
