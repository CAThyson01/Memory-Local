import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from memory.cli import execute, parser


class ProfileCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def call(self, *args):
        return execute(parser().parse_args(["--home", str(self.root), *args]))

    def test_replace_expire_and_forget_in_one_collection(self):
        with patch("sys.stdin", io.StringIO("简短回复\n")):
            receipt = self.call("profile", "set", "风格", "-", "--always", "--days", "2")
        self.assertNotIn("简短回复", str(receipt))
        self.assertEqual(self.call("search", "简短回复")["hits"], [])
        item, = self.call("profile", "list")
        self.assertEqual(item["value"], "简短回复")
        self.assertFalse(item["expired"])
        self.assertEqual(item["triggers"], [])
        self.assertGreater(item["expires_at"], 0)
        with sqlite3.connect(self.root / "personal.db") as db:
            db.execute("UPDATE profile_entries SET expires_at=0")
        db.close()
        self.assertTrue(self.call("profile", "list")[0]["expired"])
        self.call("profile", "set", "风格", "列要点", "--when", "汇报", "--when", "总结")
        item, = self.call("profile", "list")
        self.assertIsNone(item["expires_at"])
        self.assertEqual(item["triggers"], ["汇报", "总结"])
        self.assertEqual(item["value"], "列要点")
        other = ("profile", "--project", "school")
        self.assertEqual(self.call(*other, "list"), [])
        self.call(*other, "set", "风格", "详细", "--always")
        self.assertTrue(self.call("profile", "forget", "风格")["removed"])
        self.assertFalse(self.call("profile", "forget", "风格")["removed"])
        self.assertEqual(self.call("profile", "list"), [])
        self.assertEqual(self.call(*other, "list")[0]["value"], "详细")

    def test_requires_explicit_conditions_and_rejects_invalid_updates(self):
        with patch("sys.stderr"):
            for args in ([], ["--always", "--when", "a"]):
                with self.assertRaises(SystemExit):
                    self.call("profile", "set", "x", "v", *args)
        for args in (["x"*33, "v", "--always"], ["x", "v"*161, "--always"],
                     ["x", "v", "--when", "a"*41], ["x", "v", "--when", ""],
                     ["x", "v", "--always", "--days", "0"], ["x", "v\nx", "--always"],
                     ["x", "[ctx_inject memory]", "--always"], ["x", "v"] + ["--when", "a"]*9):
            with self.assertRaises(ValueError):
                self.call("profile", "set", *args)
        self.assertEqual(self.call("profile", "list"), [])
