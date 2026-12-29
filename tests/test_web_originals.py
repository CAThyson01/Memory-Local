"""Original files are private to the local manager and live only with their user turn."""
import base64
from contextlib import closing
import hashlib
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from memory.archive import Archive
from tests.test_web_archive import frame, snapshot, ORIGIN, GPT, GEMINI
from tools.web_archive.host import Writer, serve


def original(raw, mid="m0", name="sample.txt"):
    return dict(id=mid, name=name, data="data:text/plain;base64," + base64.b64encode(raw).decode())


class Originals(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.archive = Archive(root / "personal.db")
        self.path = root / "permit.json"
        self.policy = dict(origin=ORIGIN, mode="web-archive", project="demo", account="lab",
                           database=str(self.archive.path), continuous=True, manage=True, gemini_digest="a"*64)
        self.grant()
        self.writer = Writer(self.path, ORIGIN, GPT, continuous=True)

    def grant(self, **changes):
        self.path.write_text(json.dumps(self.policy | changes), encoding="utf8")

    def request(self, action, **args):
        output = BytesIO()
        serve(self.path, ORIGIN, BytesIO(frame(dict(op="manage", action=action, **args))), output)
        self.assertLess(len(output.getvalue()), 1024 * 1024)
        return json.loads(output.getvalue()[4:])

    def thread(self):
        row, = self.request("history", query="", site="", before=0)["entries"]
        return self.request("thread", id=row["id"], after=0)["entries"]

    def size(self):
        with closing(self.archive._connect()) as db:
            return db.execute("SELECT coalesce(sum(length(content)),0) FROM web_blobs").fetchone()[0]

    def test_dedup_chunked_read_revoke_and_replay(self):
        raw = b"privateattachment" * 55000
        digest = hashlib.sha256(raw).hexdigest()
        event = snapshot("first", "answer", "second", "answer")
        self.writer.capture(dict(event, originals=[original(raw)]))
        self.writer.capture(dict(event, originals=[original(raw, "m2")]))
        self.writer.capture(event)
        first, reply, second, _ = self.thread()
        self.assertEqual(self.size(), len(raw))
        self.assertEqual(first["originals"], [dict(name="sample.txt", digest=digest, size=len(raw), mime="text/plain")])
        self.assertNotIn("originals", reply)
        self.assertEqual(self.archive.search("privateattachment")["hits"], [])
        self.assertNotIn("sample.txt", str(self.archive.search("first")))
        self.assertIsNone(first["rich"])
        offset, data = 0, bytearray()
        while True:
            result = self.request("original", id=first["id"], digest=digest, offset=offset)
            data.extend(base64.b64decode(result["data"]))
            offset = result["after"]
            if not offset:
                break
            self.assertEqual(offset, len(data))
        self.assertEqual(bytes(data), raw)
        self.request("revoke", id=first["id"])
        self.assertEqual(self.request("original", id=first["id"], digest=digest, offset=393216)["status"], "stopped")
        self.assertEqual(self.size(), len(raw))
        self.request("revoke", id=second["id"])
        self.writer.capture(dict(event, originals=[original(raw)]))
        self.assertEqual(self.size(), 0)

    def test_scope_and_invalid_requests(self):
        self.writer.capture(dict(snapshot("first", "answer"), originals=[original(b"xy")]))
        first, reply = self.thread()
        args = dict(id=first["id"], digest=first["originals"][0]["digest"], offset=0)
        for changes in (dict(id=reply["id"]), dict(offset=True), dict(offset=-1), dict(offset=2), dict(digest="")):
            self.assertEqual(self.request("original", **(args | changes))["status"], "stopped")
        for scope in (dict(account="other"), dict(project="other"), dict(manage=False)):
            self.grant(**scope)
            self.assertEqual(self.request("original", **args)["status"], "stopped")
        self.assertRaises(ValueError, Writer(self.path, ORIGIN, GPT, continuous=True).capture,
                          dict(snapshot("first", "answer"), originals=[original(b"xy")]))
        del self.policy["gemini_digest"]
        self.grant()
        self.assertRaises(ValueError, Writer(self.path, ORIGIN, GEMINI, continuous=True).capture,
                          dict(snapshot("first", "answer", url=GEMINI), originals=[original(b"xy")]))

    def test_quota_and_validation(self):
        event = snapshot("first", "answer")
        for item in (original(b"x", "m1"), original(b"x", "unknown"), original(b"x", name="../x.txt"),
                     original(b"x", name="evil.exe"), original(b"x") | {"data": "data:text/plain;base64,!!"},
                     original(b"x" * (1024 * 1024 + 1))):
            with self.assertRaises(ValueError):
                self.writer.capture(dict(event, originals=[item]))
        self.assertEqual(self.size(), 0)
        with patch("tools.web_archive.host.ORIGINAL_QUOTA", 2):
            self.writer.capture(dict(event, originals=[original(b"ab"), original(b"c", name="next.txt")]))
        self.assertEqual(self.size(), 2)
        self.assertEqual(len(self.thread()[0]["originals"]), 1)
