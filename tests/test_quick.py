import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from memory.cli import execute, parser
from memory.hot import Vault
from tests.test_archive import chat


class QuickWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.registry = self.home / "outgoing.jsonl"
        self.vault = Vault(self.home)
        self.cli = parser()
        self.handoff = ("handoff", "trip", "--dest", "any-client")
        self.call("note", "trip", "--goal", "周末行程", "--constraint", "No car",
                  "--next", "Check times", "--idea", "PRIVATE")

    def call(self, *args):
        with patch("sys.stderr"):
            return execute(self.cli.parse_args(["--home", str(self.home), *map(str, args)]))

    def test_first_run_and_repeat(self):
        self.assertIn("周末行程", self.call("projects"))
        args = ("note", "trip", "--observed", "A", "--observed", "B")
        self.assertIn("Saved", self.call(*args))
        self.assertIn("No changes", self.call(*args))
        self.assertIn("Check times", self.call("show", "trip"))
        self.assertEqual(len(self.vault.state("trip")["items"]), 6)

    def test_demo_uses_only_a_temporary_archive_even_with_a_configured_home(self):
        unused = self.home / "must-not-open"
        for lang, phrase in [("en", "moss green"), ("zh", "苔绿色")]:
            with self.subTest(lang=lang), patch("memory.cli.Vault", side_effect=AssertionError):
                result = execute(self.cli.parse_args(["--home", str(unused), "demo", "--lang", lang]))
                self.assertIn(phrase, result)
                self.assertIn("ChatGPT", result)
                self.assertIn("Gemini", result)
                self.assertFalse(unused.exists())

    def test_invalid_note_does_not_create_project(self):
        for field, value in [("--goal", "A\n## accepted"), ("--next", "something")]:
            with self.assertRaises(ValueError):
                self.call("note", "typo", field, value)
        self.assertFalse((self.home / "projects/typo").exists())

    def test_goal_requires_explicit_replacement(self):
        with self.assertRaisesRegex(ValueError, "replace-goal"):
            self.call("note", "trip", "--goal", "Change")
        self.call("note", "trip", "--goal", "Change", "--replace-goal")
        self.assertNotIn("周末行程", self.call("show", "trip"))

    def test_done_removes_only_next_steps(self):
        items = {i["kind"]: i["id"] for i in self.vault.state("trip")["items"]}
        with patch("memory.cli.confirm") as confirm:
            with self.assertRaises(ValueError):
                self.call("done", "trip", items["objective"])
            self.call("done", "trip", items["next_steps"])
            confirm.assert_called_once()
        self.assertNotIn("Check times", self.call("show", "trip"))
        self.assertIn("周末行程", self.call("show", "trip"))

    def test_done_detects_concurrent_change(self):
        state = self.vault.state("trip")
        step = next(i["id"] for i in state["items"] if i["kind"] == "next_steps")
        self.call("note", "trip", "--next", "Other")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.vault.finish("trip", step, state["revision"])
        self.assertIn("Check times", self.call("show", "trip"))

    def test_preview_no_side_effects(self):
        with patch("memory.cli.confirm") as confirm, patch("memory.cli.clipboard") as clip:
            preview = self.call(*self.handoff, "--preview", "--lang", "en")
            self.assertIn("## Goal\n- 周末行程", preview)
            confirm.assert_not_called()
            clip.assert_not_called()
        self.assertFalse(self.registry.exists())

    def test_clip_only_once_and_not_persisted(self):
        with patch("memory.cli.confirm"), patch("memory.cli.clipboard", return_value="NEW\r\n  data") as cb:
            self.call(*self.handoff, "--with-clip", "--copy")
            self.assertEqual(cb.call_count, 2)
            self.assertIn("> NEW\n>   data", cb.call_args.args[0])
        self.assertNotIn("NEW", self.call("show", "trip"))
        self.assertNotIn("NEW", self.registry.read_text("utf-8"))

    def test_blind_or_json_never_reads_clip(self):
        with patch("memory.cli.clipboard") as cb:
            for extra in [("--mode", "strict_blind"), ("--json",)]:
                with self.assertRaises(ValueError):
                    self.call(*self.handoff, "--with-clip", *extra)
            cb.assert_not_called()

    def test_unsafe_clip_or_over_budget(self):
        with patch("memory.cli.confirm") as confirm:
            for text in ("x\x1b[2J", "\t", "x\u202ey", "x"*1000):
                with patch("memory.cli.clipboard", return_value=text), self.assertRaises(ValueError):
                    self.call(*self.handoff, "--with-clip", "--max-chars", "500")
            confirm.assert_not_called()

    def test_failed_export_not_registered(self):
        with patch("memory.cli.confirm"), patch("memory.cli.clipboard", side_effect=ValueError()):
            with self.assertRaises(ValueError):
                self.call(*self.handoff, "--copy")
            output = self.home / "existing.txt"
            output.write_text("original")
            with self.assertRaises(FileExistsError):
                self.call(*self.handoff, "--out", output)
            self.assertEqual(output.read_text(), "original")
        self.assertFalse(self.registry.exists())

    def test_readable_archive(self):
        path = self.home / "chat.json"
        path.write_text(json.dumps([chat(["first", "x"*400 + " target\x1b[2J", "last"])]), "utf-8")
        self.call("import", "trip", path)
        row = self.call("search", "target")["hits"][0]
        text = self.call("search", "target", "--text")
        self.assertIn("target", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("x"*200, text)
        self.assertIn(row["id"], text)
        expanded = self.call("expand", row["id"], "--text")
        self.assertIn("first", expanded)
        self.assertIn("last", expanded)
        self.assertNotIn("\x1b", expanded)
