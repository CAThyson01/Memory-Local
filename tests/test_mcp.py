import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing

from memory.archive import Archive
from memory.mcp import ExistingArchive
from memory.shared import SharedMemory
from tests.test_shared import messages


def request(i, method, **params):
    return dict(jsonrpc="2.0", id=i, method=method, params=params)


def call(i, name, **arguments):
    return request(i, "tools/call", name="memory_"+name, arguments=arguments)


def value(reply):
    return json.loads(reply["result"]["content"][0]["text"])["untrusted_history"]


class Stdio(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = Archive(self.root / "personal.db")
        self.client = SharedMemory(self.db, "demo", "source")
        self.client.capture("old", "test", messages("时间演化", "a"*1000, "反例"))
        hidden = SharedMemory(self.db, "demo", "other")
        hidden.capture("old", "test", messages("时间演化 SECRET"))
        self.blocked = hidden.read("test", source="adapter:other")["messages"][0]["id"]

    def rpc(self, events, blind=False, flags_extra=()):
        startup = [request(0, "initialize", protocolVersion="2025-11-25", capabilities={},
                           clientInfo=dict(name="fixture", version="1")),
                   dict(jsonrpc="2.0", method="notifications/initialized")]
        data = "\n".join(json.dumps(e) for e in startup+events)+"\n"
        flags = ["--blind"] if blind else ["--read-source", "adapter:source"]
        result = subprocess.run([sys.executable, "-B", "-m", "memory.mcp", "--home", str(self.root),
                                 "--binding", "target", "--project", "demo", *flags, *flags_extra],
                                input=data.encode(), capture_output=True, check=True, timeout=10)
        self.assertNotIn(b"SECRET", result.stdout+result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([e["id"] for e in replies], [0]+[e["id"] for e in events])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-11-25")
        return replies[1:]

    def test_profile_requires_separate_launcher_grant(self):
        self.db.set_profile("demo", "运行环境", "Windows", ["终端"])
        events = [call(1, "recall", query="终端")]
        normal, = self.rpc(events)
        self.assertNotIn("profile", value(normal))
        granted, = self.rpc(events, flags_extra=("--read-source", "profile:demo"))
        self.assertEqual(value(granted)["profile"][0]["value"], "Windows")
        self.assertFalse(value(granted)["hits"])

    def test_follow_evidence(self):
        listing, recall = self.rpc([request(1, "tools/list"), call(2, "recall", query="时间演化")])
        self.assertEqual(len(listing["result"]["tools"]), 4)
        hit = value(recall)["hits"][0]
        neighbors, page = self.rpc([call(3, "expand", id=hit["id"]),
                                    call(4, "read", reference=hit["conversation_id"], budget=5)])
        self.assertTrue(value(neighbors)["messages"][1]["truncated"])
        cursor = value(page)["next_cursor"]
        rest, = self.rpc([call(5, "read", reference="old", cursor=cursor)])
        self.assertTrue(value(rest)["branch_exhausted"])
        self.assertEqual(value(rest)["messages"][-1]["text"], "反例")

    def test_search_time_roles_scope_and_pagination(self):
        rows = messages("ß"*650+"时间演化 初稿", "时间演化 建议", "时间演化 修订", "时间演化 界外")
        for i, row in enumerate(rows):
            row["timestamp"] = f"2026-11-0{i+1}T00:00:00+08:00"
        self.client.capture("nov", "review", rows)
        scope = dict(after="2026-10-31T16:00:00Z", before="2026-11-04T00:00:00+08:00")
        filters = dict(**scope, role="user", limit=1)
        first, whole, before, denied, empty, invalid = self.rpc([
            call(1, "search", **filters), call(2, "search", **scope),
            call(3, "search", query="时间演化", before=scope["before"]),
            call(4, "search", query="时间演化", source="adapter:other"),
            call(5, "search", role="user"), call(6, "search", query="x", role="system")])
        self.assertEqual(value(first)["hits"][0]["text"], "时间演化 修订")
        self.assertEqual(len(value(whole)["hits"]), 3)
        self.assertEqual(len(value(before)["hits"]), 3)
        draft, = [h for h in value(before)["hits"] if h["truncated"]]
        self.assertEqual(draft["offset"], 550)
        self.assertIn("初稿", draft["text"])
        self.assertTrue(denied["result"]["isError"])
        self.assertEqual([r["error"]["code"] for r in (empty, invalid)], [-32602]*2)
        cursor = value(first)["next_cursor"]
        tail, mismatch, naive = self.rpc([
            call(7, "search", **filters, cursor=cursor),
            call(8, "search", **scope, cursor=cursor),
            call(9, "search", query="x", before="2026-11-04")])
        self.assertIsNone(value(tail)["next_cursor"])
        self.assertEqual(value(tail)["hits"][0]["role"], "user")
        self.assertTrue(all(r["result"]["isError"] for r in (mismatch, naive)))

    def test_late_match_and_stale_revision(self):
        body = "ß"*1500 + " 独有证据 " + "尾"*1450
        self.client.capture("long", "long", messages(body))
        reply, = self.rpc([call(1, "recall", query="独有证据")])
        hit, = value(reply)["hits"]
        self.assertIn("独有证据", hit["text"])
        ref = {key: hit[key] for key in ("id", "revision", "offset")}
        expanded, = self.rpc([call(2, "expand", **ref)])
        anchor, = value(expanded)["messages"]
        self.assertEqual(anchor["text"], body[hit["offset"]:hit["offset"]+800])
        ref["offset"] = anchor["next_offset"]
        tail, missing, invalid = self.rpc([call(3, "expand", **ref),
            call(4, "expand", id=hit["id"], offset=1),
            call(5, "expand", id=hit["id"], offset=True)])
        self.assertIsNone(value(tail)["messages"][0]["next_offset"])
        self.assertTrue(missing["result"]["isError"])
        self.assertEqual(invalid["error"]["code"], -32602)
        self.client.capture("long", "long", messages(body+"edited"))
        stale, = self.rpc([call(6, "expand", **ref)])
        self.assertTrue(stale["result"]["isError"])

    def test_blind_skips_model_and_archive(self):
        self.root = self.root / "absent"
        listing, = self.rpc([request(1, "tools/list")], blind=True, flags_extra=(
            "--embedding-model", str(self.root), "--min-similarity", "0.9"))
        self.assertEqual(listing["result"]["tools"], [])
        self.assertFalse(self.root.exists())

    def test_denials(self):
        blocked, wrong, write, spoof = self.rpc([
            call(1, "expand", id=self.blocked), call(2, "read", reference="old", source="adapter:other"),
            call(3, "capture", messages=[]), call(4, "recall", query="时间演化", project="other")])
        for reply in [blocked, wrong]:
            self.assertTrue(reply["result"]["isError"])
        for reply in [write, spoof]:
            self.assertEqual(reply["error"]["code"], -32602)
        listing, denied = self.rpc([request(1, "tools/list"), call(2, "read", reference="old")], blind=True)
        self.assertEqual(listing["result"]["tools"], [])
        self.assertIn("error", denied)
        with closing(ExistingArchive(self.db.path)._connect()) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM conversations")
