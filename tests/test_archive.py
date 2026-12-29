import json
import tempfile
import unittest
import zipfile
from hashlib import sha256
from pathlib import Path

from memory.archive import Archive


def chat(lines, name="c1"):
    mapping = {}
    parent = None
    for i, body in enumerate(lines):
        key = f"m{i}"
        mapping[key] = {
            "parent": parent,
            "message": {
                "author": {"role": "assistant" if i % 2 else "user"},
                "create_time": 1797436800 + i,
                "content": {"parts": [body]},
            },
        }
        parent = key
    return {"conversation_id": name, "mapping": mapping, "current_node": parent}


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.archive = Archive(self.directory / "personal.db")
        self.src = self.directory / "conversations.json"

    def load(self, *chats, project="edge"):
        self.src.write_text(json.dumps(chats), encoding="utf8")
        return self.archive.import_file(self.src, project)

    def test_branches_reimport_and_revoke(self):
        data = chat(["设备串口", "采用 CoAP", "采用 MQTT"])
        data["current_node"] = "m1"
        data["mapping"]["m2"]["parent"] = "m0"
        self.load(data)
        self.assertEqual(self.load(data)["unchanged"], 3)
        self.assertFalse(self.archive.search("MQTT")["hits"])
        mid = self.archive.search("COAP")["hits"][0]["id"]
        self.assertEqual(len(self.archive.expand(mid)["messages"]), 2)
        self.archive.revoke(mid)
        self.assertEqual(self.load(data)["revoked"], 1)
        self.assertEqual(self.archive.search("CoAP")["hits"], [])
        with self.assertRaises(ValueError):
            self.archive.expand(mid)

    def test_filters_and_revision(self):
        data = chat(["串口", "C++", "src\\main.rs:42 foo_bar", "fooXbar", "连串接口"])
        self.load(data)
        for query in ["串口", "C++", "foo_bar", "src/main.rs"]:
            self.assertEqual(len(self.archive.search(query)["hits"]), 1)
        self.assertEqual(self.archive.search("串口", role="assistant")["hits"], [])
        self.assertEqual(self.archive.search(project="other")["hits"], [])
        data["mapping"]["m0"]["message"]["content"]["parts"] = ["修改"]
        self.assertEqual(self.load(data)["updated"], 1)
        self.assertEqual(self.archive.search("修改")["hits"][0]["revision"], 2)
        self.assertFalse(self.archive.search("串口")["hits"])
        with self.assertRaises(ValueError):
            self.load(data, project="other")

    def test_hidden_markers(self):
        a = Archive(self.directory / "personal.db", [sha256(b"private").hexdigest()])
        self.src.write_text(json.dumps([chat(["[CTX_INJECT id=x] hello", "private", "visible"])]))
        a.import_file(self.src, "project")
        rows = a.search()["hits"]
        self.assertEqual([x["text"] for x in rows], ["visible"])
        self.assertEqual(len(a.expand(rows[0]["id"])["messages"]), 1)

    def test_cursor(self):
        self.load(chat(["test 串口"]*9))
        for query in ("", "test", "串口"):
            expected = [r["id"] for r in self.archive.search(query)["hits"]]
            actual, cursor = [], None
            while True:
                page = self.archive.search(query, limit=2, cursor=cursor)
                actual.extend(r["id"] for r in page["hits"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
                self.assertLess(len(actual), 10)
            self.assertEqual(len(expected), 9)
            self.assertEqual(actual, expected)

    def test_atomic_zip(self):
        path = self.directory / "export.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("conversations-000.json", json.dumps([chat(["test"])]))
            z.writestr("conversations-001.json", "[{}]")
        with self.assertRaises(ValueError):
            self.archive.import_file(path, "edge")
        self.assertFalse(self.archive.search()["hits"])

    def test_codex(self):
        path = self.directory / "codex.jsonl"
        events = [{"type": "session_meta", "payload": {"id": "test"}}]
        for ts in ("2026-12-16T15:30:00Z", "2026-12-17T00:00:00+08:00"):
            events.append({"type": "response_item", "timestamp": ts, "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "hello"}]}})
        path.write_text("\n".join(map(json.dumps, events))+"\n{", encoding="utf8")
        self.assertTrue(self.archive.import_file(path, "edge")["pending_tail"])
        self.assertEqual(self.archive.import_file(path, "edge")["unchanged"], 2)
        hits = self.archive.search(after="2026-12-16T23:30:00+08:00",
                                   before="2026-12-17T00:00:00+08:00")["hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["timestamp"], "2026-12-16T15:30:00+00:00")
