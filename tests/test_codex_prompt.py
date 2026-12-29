import json
from pathlib import Path
import tempfile
import unittest

from memory.archive import Archive
from memory.semantic import SemanticIndex
from tests.test_archive import chat
from tools.prompt_recall.codex import compose
from tools.prompt_recall.common import _estimate


class CodexPromptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = Archive(self.home / "personal.db")
        export = self.home / "chat.json"
        for binding, text in [("demo", "单车反例"), ("other", "单车私密记录")]:
            export.write_text(json.dumps([chat([text, "假设", "更正：未验证"])]), encoding="utf-8")
            self.db.import_file(export, "personal", binding=binding)
        self.db.set_profile("personal", "格式", "先给结论", ["单车"])
        self.sources = ["chatgpt:demo"]

    def render(self, prompt, **kwargs):
        return compose(prompt, home=self.home, sources=self.sources, **kwargs)

    def test_source_and_budget(self):
        self.assertEqual(self.render("种植番茄"), "种植番茄")
        text = self.render("单车反例")
        self.assertIn("单车反例", text.split("Current user request:")[0])
        self.assertNotIn("先给结论", text)
        self.sources.append("profile:personal")
        text = self.render("单车反例", follow_up=True)
        self.assertNotIn("私密记录", text)
        self.assertIn("先给结论", text)
        self.assertIn("更正：未验证", text)
        self.assertTrue(text.endswith("Current user request:\n单车反例"))
        self.assertLessEqual(_estimate(text.split("\n\nCurrent user request:")[0]), 800)

    def test_invalid_or_unresolved_request(self):
        for prompt in ("", "[CTX_INJECT memory.client/1]", "@[c1]", "x"*4001):
            with self.assertRaises(ValueError):
                self.render(prompt)
        with self.assertRaises(ValueError):
            self.render("@[missing] 单车反例", expanded=True)
        self.sources.clear()
        with self.assertRaises(ValueError):
            self.render("单车反例")

    def test_rejected_reply_retries_only_visible_qualified_parent(self):
        def encode(texts):
            return [{"bicycle": [1, 0], "假设": [1, 0], "单车反例": [4, 3],
                     "更正：未验证": [0, 1]}[t] for t in texts]

        index = SemanticIndex(encode, .7, min_relevance=.5,
                              reranker=lambda q, texts: [int(t == "单车反例") for t in texts])
        text = self.render("bicycle", semantic=index, follow_up=True)
        self.assertIn("更正：未验证", text)
        data = json.loads(next(line for line in text.splitlines() if line.startswith("{")))
        self.assertEqual(data["messages"][0]["text"], "单车反例")
        index.threshold = .9
        self.assertEqual(self.render("bicycle", semantic=index), "bicycle")
        index.threshold = .7
        self.db.revoke(data["anchor"])
        self.assertEqual(self.render("bicycle", semantic=index), "bicycle")
