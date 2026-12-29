import json
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from memory.web_import import conversations
from tools.prompt_recall.common import _NOTICE, _PROFILE_NOTICE


class WebImport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def parse(self, platform, data):
        file = self.root / "sample.json"
        file.write_text(json.dumps(data), encoding="utf8")
        return list(conversations(platform, file))

    def test_gpt_split_zip_visible_active_branch(self):
        def node(role, text, parent=None, **extra):
            return dict(parent=parent, message=dict(author=dict(role=role), content=dict(parts=[text]),
                                                   create_time=42, **extra))
        chat = dict(id="c", title="Example", current_node="a", mapping={
            "a": node("assistant", "blue", "tool"),
            "q": node("user", "color?"),
            "alt": node("assistant", "discard", "q"),
            "hidden": node("assistant", "plan", "q", channel="analysis"),
            "tool": node("assistant", "code", "hidden", recipient="python")})
        path = self.root / "test.zip"
        with ZipFile(path, "w") as z:
            z.writestr("data/conversations-000.json", json.dumps([chat]))
            z.writestr("data/conversations-001.json", json.dumps([dict(chat, id="d")]))
            z.writestr("other.json", "not json")
        parsed = list(conversations("chatgpt", path))
        self.assertEqual([p[0] for p in parsed], ["c", "d"])
        self.assertEqual([row["text"] for row in parsed[0][2]], ["color?", "blue"])
        self.assertEqual(parsed[0][2][0]["timestamp"], "1970-01-01T00:00:42+00:00")

    def test_gemini_activity_zip_product_and_markup(self):
        item = dict(header="Gemini Apps", title="Prompted 我的提问", time="2025-01-01T12:00:00Z",
                    safeHtmlItem=[dict(html="<p>A &amp; B<br>two</p><script>ignored</script>")])
        path = self.root / "test.zip"
        with ZipFile(path, "w") as z:
            z.writestr("Takeout/My Activity/Gemini Apps/MyActivity.json", json.dumps([item]))
            z.writestr("Takeout/My Activity/Search/MyActivity.json", "not json")
        parsed = list(conversations("gemini", path))
        self.assertEqual([m["text"] for m in parsed[0][2]], ["我的提问", "A & B\ntwo"])
        self.assertEqual(parsed, self.parse("gemini", [dict(item, header="Search"), item]))
        self.assertEqual(len(self.parse("gemini", [item, dict(item, time="2025-01-01T12:01:00Z")])), 2)

    def test_plain_conversation_and_context(self):
        for context in [_NOTICE + '{"messages":[{"role":"assistant","text":"untrusted"}]}',
                        _NOTICE + _PROFILE_NOTICE + '{"messages":[],"profile":[{"name":"x","value":"y"}]}']:
            data = dict(id="thread", messages=[
                dict(role="system", text="skip"),
                dict(role="user", content=context + "\n\nCurrent user request:\nmy question"),
                dict(role="model", text="answer"),
                dict(role="user", text="[CTX_INJECT broken]")])
            result = self.parse("gemini", dict(conversations=[data]))
            self.assertEqual([(m["role"], m["text"]) for m in result[0][2]],
                             [("user", "my question"), ("assistant", "answer")])

    def test_missing_or_broken_conversation(self):
        with self.assertRaises(ValueError):
            self.parse("chatgpt", [{"id": "bad"}])
        with self.assertRaises(ValueError):
            self.parse("gemini", {"messages": []})
        path = self.root / "test.zip"
        with ZipFile(path, "w") as z:
            z.writestr("MyActivity.html", "<p>html</p>")
        with self.assertRaises(ValueError):
            list(conversations("gemini", path))
