"""Offline Gemini multi-image upload checks with real browser file selection."""
from base64 import b64decode
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright


def check(page, folder):
    url = "https://gemini.google.com/app/demo"
    page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="""
        <main><uploader><input type=file multiple></uploader>
        <textarea>example</textarea><button aria-label="Send">Send</button></main>
    """) if r.request.url == url else r.abort())
    page.goto(url)
    page.evaluate("""() => {
      window.chrome.storage = {
        local:{get:async () => ({saveOriginals:true})},
        onChanged:{addListener:fn=>window.changeSetting=fn}
      };
      window.memorySelector = 'textarea';
      window.memoryComposer = () => document.querySelector('textarea').value;
      window.memoryAccount = () => ({digest:'test'});
    }""")
    page.add_script_tag(path=Path(__file__).parent / "extension" / "uploads.js")
    for name in ("red", "green", "blue", "twin"):
        encoded = page.evaluate("""color => {
          const canvas = document.createElement('canvas');
          const ctx = canvas.getContext('2d');
          ctx.fillStyle = color;
          ctx.fillRect(0,0,canvas.width,canvas.height);
          return canvas.toDataURL().split(',')[1];
        }""", "red" if name == "twin" else name)
        (folder / (name + ".png")).write_bytes(b64decode(encoded))

    def send(selected, visible, count, expected, pause=False):
        page.locator("input").set_input_files([folder / (name + ".png") for name in selected])
        page.evaluate("""async indexes => {
          document.querySelectorAll("gem-media-attachment").forEach(el => el.remove());
          for (const i of indexes) {
            const el = document.createElement('gem-media-attachment');
            const img = new Image();
            el.append(img);
            document.body.append(el);
            img.src = URL.createObjectURL(document.querySelector('input').files[i]);
            await img.decode();
          }
        }""", visible)
        page.get_by_role("button", name="Send").click()
        page.evaluate("""() => document.querySelectorAll("gem-media-attachment").forEach(el => {
          URL.revokeObjectURL(el.querySelector('img').src);
          el.remove();
        })""")
        if pause:
            page.evaluate("changeSetting({continuous:{newValue:false}},'local')")
        originals = page.evaluate("""async count => {
          const rich = Array.from({length:count},()=>({tag:'img',name:'preview'}));
          const data = {url:location.href,messages:[{id:'q',role:'user',text:'example',rich}]};
          await memoryUploads.collect(data, 1024*1024);
          return data.originals || [];
        }""", count)
        assert sorted(o["name"] for o in originals) == sorted(n + ".png" for n in expected)
        for item in originals:
            assert item["id"] == "q"
            assert b64decode(item["data"].split(",")[1]) == (folder / item["name"]).read_bytes()

    send(["red", "blue", "green"], [2, 0], 2, ["red", "green"])
    send(["blue", "red"], [1, 0], 1, [])
    send(["red", "twin", "blue"], [0, 2], 2, ["blue"])
    send(["red", "blue"], [0, 0], 2, [])
    send(["blue"], [0], 1, ["blue"])
    send(["green", "blue"], [1, 0], 2, [], pause=True)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        check(browser.new_page(offline=True, service_workers="block"), Path(tmp))
        browser.close()
    print("Offline Gemini image matching, ambiguity, removal, count and pause checks passed.")
