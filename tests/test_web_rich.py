"""Rich snapshots are display-only and follow the original message's lifetime."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from memory.archive import Archive
from memory.shared import SharedMemory
from tests.test_web_archive import GPT, ORIGIN, snapshot
from tools.prompt_recall.common import _context
from tools.web_archive.host import Writer


class WebRich(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.db = Archive(root / "personal.db")
        path = root / "permit.json"
        path.write_text(json.dumps(dict(origin=ORIGIN, mode="web-archive", project="demo",
                                       account="home", database=str(self.db.path), continuous=True)),
                        encoding="utf8")
        self.writer = Writer(path, ORIGIN, GPT, continuous=True)
        self.reader = SharedMemory(self.db, "demo", "other", read_sources=[self.writer.source])

    def stored(self):
        with closing(self.db._connect()) as db:
            return {mid: json.loads(content) for mid, content in db.execute("SELECT mid,content FROM web_rich")}

    def test_capture_plain_refresh_revoke_and_replay(self):
        event = snapshot("个人记忆自动召回", "保留证据")
        tree = [dict(tag="pre", children=["保留证据"]), dict(tag="file", name="orchard.pdf")]
        event["messages"][1]["rich"] = tree
        self.writer.capture(event)
        mid = self.db.search("保留证据")["hits"][0]["id"]
        self.assertEqual(self.stored(), {mid: tree})
        self.assertEqual(self.db.search("orchard")["hits"], [])
        self.assertEqual(self.reader.before_prompt("orchard")["hits"], [])
        self.assertNotIn("orchard", str(self.reader.before_prompt("怎么实现自动召回")))
        extended = snapshot("个人记忆自动召回", "保留证据", "下一问", "下一答")
        self.writer.capture(extended)
        self.assertEqual(self.stored(), {mid: tree})
        self.db.revoke(mid, project="demo", allowed_sources=[self.writer.source])
        self.assertEqual(self.stored(), {})
        extended["messages"][1]["rich"] = tree
        self.writer.capture(extended)
        self.assertEqual(self.stored(), {})
        self.assertEqual(self.db.search("保留证据")["hits"], [])

    def test_draft_keeps_only_original_question(self):
        draft = _context({"messages": [{"role": "user", "text": "orchard"}]})
        event = snapshot(draft + "\nCurrent user request:\n新问题", "新回答")
        event["messages"][0]["rich"] = [dict(tag="p", children=[draft])]
        tree = [dict(tag="strong", children=["新回答"])]
        event["messages"][1]["rich"] = tree
        self.writer.capture(event)
        self.assertEqual(self.stored(), {self.db.search("新回答")["hits"][0]["id"]: tree})
        self.assertEqual([m["text"] for m in self.reader.read(GPT)["messages"]], ["新问题", "新回答"])
