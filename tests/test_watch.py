import json
from pathlib import Path
import tempfile
import unittest
from contextlib import closing

from memory.archive import Archive
from memory.shared import SharedMemory
from memory.watch import Watcher


def meta(session="one"):
    return (json.dumps(dict(type="session_meta", payload=dict(id=session))) + "\n").encode()


def turn(text, role="user", key=None):
    payload = dict(type="message", id=key, role=role,
                   content=[dict(type="input_text" if role == "user" else "output_text", text=text)])
    return (json.dumps(dict(type="response_item", payload=payload), ensure_ascii=False)+"\n").encode()


class WatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.logs = root / "logs"
        self.logs.mkdir()
        self.db = Archive(root / "home" / "personal.db")
        self.file = self.logs / "one.jsonl"
        self.w = self.watch()
        self.client = SharedMemory(self.db, "personal", "target")

    def watch(self):
        return Watcher(self.db, "personal", "example", self.logs)

    def add(self, data):
        with self.file.open("ab") as stream:
            stream.write(data)

    def test_resume_partial_utf8_and_no_replay(self):
        reply = turn("模型演化", "assistant")
        cut = reply.index("型".encode())+1
        self.add(meta()+turn("连续时间")+reply[:cut])
        first = self.w.scan()["files"][0]
        self.assertEqual(first["state"], "pending_tail")
        self.assertEqual(first["stats"]["imported"], 1)
        self.assertEqual(self.watch().scan()["files"][0]["state"], "pending_tail")
        self.add(reply[cut:])
        second = self.watch().scan()["files"][0]
        self.assertEqual(second["stats"]["imported"], 1)
        self.assertEqual(second["stats"]["unchanged"], 0)
        rows = self.client.read("one")["messages"]
        self.assertEqual([r["text"] for r in rows], ["连续时间", "模型演化"])
        self.assertEqual(rows[1]["parent"], rows[0]["node"])
        self.assertEqual(self.watch().scan()["files"], [])
        self.assertEqual(self.client.recall("连续时间如何变化")["hits"][0]["source"], "codex:example")

    def test_rewrite_missing_preserves_history(self):
        self.add(meta()+turn("original"))
        self.w.scan()
        for changed in (meta(), meta()+turn("different longer text")):
            self.file.write_bytes(changed)
            self.assertEqual(self.w.scan()["files"][0]["state"], "changed_prefix")
        self.file.unlink()
        self.assertEqual(self.w.scan()["files"][0]["state"], "missing")
        self.assertEqual(self.client.read("one")["messages"][0]["text"], "original")

    def test_bad_row_rolls_back_batch_not_sibling(self):
        self.add(meta()+turn("A"))
        self.w.scan()
        self.add(turn("B")+b"{not-json}\n")
        other = self.logs / "sub"
        other.mkdir()
        (other / "two.jsonl").write_bytes(meta("two")+turn("C"))
        self.assertEqual({i["state"] for i in self.w.scan()["files"]}, {"synced", "error"})
        self.assertEqual(self.client.read("one")["message_count"], 1)
        self.file.write_bytes(meta()+turn("A")+turn("B"))
        self.assertEqual(self.watch().scan()["files"][0]["stats"]["imported"], 1)
        self.assertEqual(self.client.read("one")["message_count"], 2)

    def test_revoked_and_replayed_ids(self):
        self.add(meta()+turn("A", key="user1"))
        self.w.scan()
        self.db.revoke(self.client.read("one")["messages"][0]["id"])
        self.add(turn("A", key="user1")+turn("B"))
        self.assertEqual(self.w.scan()["files"][0]["stats"]["revoked"], 1)
        self.assertEqual(self.client.read("one")["messages"][0]["text"], "B")

    def test_collision_does_not_overwrite(self):
        self.add(meta()+turn("A", key="same"))
        self.w.scan()
        (self.logs/"other.jsonl").write_bytes(meta()+turn("B", key="same"))
        self.assertEqual(self.w.scan()["files"][0]["state"], "error")
        self.assertEqual(self.client.read("one")["messages"][0]["text"], "A")
        with closing(self.db._connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM imports").fetchone()[0], 1)

    def test_bindings_separate_sources(self):
        self.add(meta()+turn("A"))
        self.w.scan()
        second = self.logs.parent / "other"
        second.mkdir()
        (second/"one.jsonl").write_bytes(meta()+turn("B"))
        with self.assertRaises(ValueError):
            Watcher(self.db, "personal", "example", second)
        Watcher(self.db, "personal", "second", second).scan()
        self.assertEqual(self.client.read("one")["status"], "ambiguous")
        for name, body in [("example", "A"), ("second", "B")]:
            self.assertEqual(self.client.read("one", source="codex:"+name)["messages"][0]["text"], body)

    def test_reject_home_and_parent(self):
        for path in (self.db.path.parent, self.logs.parent):
            with self.assertRaises(ValueError):
                Watcher(self.db, "personal", "bad", path)
