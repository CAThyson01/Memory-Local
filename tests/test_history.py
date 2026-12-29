import json
from pathlib import Path
import os
from contextlib import redirect_stdout, closing
from io import StringIO
import tempfile
import unittest
from unittest.mock import patch

from memory import coding, coding_hooks, history
from memory.archive import Archive
from tools.web_archive.host import Permit
from tools.web_archive.manager import manage
from tools.web_archive.prepare import prepare
from tests.test_web_archive import ORIGIN, GPT


def capture_legacy_chatgpt(folder, turns):
    """Seed a pre-binding record using the original unmanaged identity policy."""
    from tools.web_archive.host import Writer
    path = folder / "permit.json"
    current = path.read_bytes()
    legacy = json.loads(current)
    legacy.pop("require_binding")
    try:
        path.write_text(json.dumps(legacy), encoding="utf8")
        Writer(path, ORIGIN, GPT, continuous=True).capture(turns)
    finally:
        path.write_bytes(current)


class History(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.web = self.base / "web"
        self.work = self.base / "repo"
        self.work.mkdir()
        self.enterContext(patch.dict(os.environ, MEMORY_HOME=str(self.base / "vault"),
                                     MEMORY_WEB_HOME=str(self.web)))
        prepare(self.web, "a"*32, "home", "demo", continuous=True,
                manage=True, gemini_email="test@example.invalid")
        (self.web / "chatgpt.sha256").write_text("scope:" + "a"*64)
        self.permit = Permit(self.web / "permit.json", ORIGIN)
        with redirect_stdout(StringIO()):
            coding.main(["connect", "codex", "claude", "opencode", "antigravity", "--global", "--capture"])
        self.file = self.base / "source.json"

    def ask(self, query):
        return str(coding_hooks.handle(coding.folder(self.work), self.work, "claude",
                   dict(session_id="new", cwd=str(self.work), hook_event_name="UserPromptSubmit",
                        prompt=query)))

    def test_preview_paging_and_revocation(self):
        items = [dict(id=str(n), title="topic", messages=[
            dict(role="user", text=f"cedar_{n}"), dict(role="model", text=f"violet_{n}")])
                 for n in range(24)]
        self.file.write_text(json.dumps(items))
        preview = history.run("gemini", [self.file])
        self.assertEqual(preview["imported"], 48)
        self.assertNotIn("violet_12", self.ask("cedar_12"))
        self.assertEqual(preview, history.run("gemini", [self.file], apply=True))
        self.assertIn("violet_12", self.ask("cedar_12"))
        def page(before=0):
            return manage(self.permit, dict(op="manage", action="history", site="gemini", query="", before=before))
        first = page()
        self.assertEqual(len(first["entries"]), 20)
        self.assertEqual(len(page(first["before"])["entries"]), 4)
        thread = manage(self.permit, dict(op="manage", action="thread", id=first["entries"][0]["id"], after=0))
        mid = thread["entries"][0]["id"]
        manage(self.permit, dict(op="manage", action="revoke", id=mid))
        self.assertEqual(history.run("gemini", [self.file], apply=True)["unchanged"], 48)
        with closing(Archive(self.permit.database)._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 47)

    def test_invalid_second_file_rolls_back(self):
        self.file.write_text(json.dumps(dict(id="1", messages=[dict(role="user", text="cedar_133")])))
        bad = self.base / "bad.json"
        bad.write_text("{")
        with self.assertRaises(ValueError):
            history.run("gemini", [self.file, bad], apply=True)
        self.assertEqual(history.run("gemini", [self.file])["imported"], 1)

    def test_coding_to_browser_filter_secret_and_repeat(self):
        data = [dict(type=r, sessionId="old", uuid=str(i), message=dict(role=r, content=t))
                for i, (r, t) in enumerate([("user", "flight_367"), ("assistant", "blue_297"),
                                            ("user", "password = sample")])]
        file = self.file.with_suffix(".jsonl")
        file.write_text("\n".join(map(json.dumps, data)))
        result = history.run("claude", [file, file], self.work, apply=True)
        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["unchanged"], 2)
        reply = self.permit.recall(GPT, "flight_367", gemini_digest=self.permit.chatgpt_digest)
        self.assertIn("blue_297", reply["text"])
        self.assertNotIn("password", reply["text"])
        with redirect_stdout(StringIO()):
            coding.main(["disconnect", "claude", "--workspace", str(self.work)])
        with self.assertRaises(ValueError):
            history.run("claude", [file], self.work, apply=True)

    def test_live_record_is_not_overwritten_or_duplicated(self):
        workspace = coding.folder(self.work)
        def hook(kind, **fields):
            coding_hooks.handle(workspace, self.work, "claude",
                                dict(session_id="live", cwd=str(self.work), hook_event_name=kind, **fields))
        hook("UserPromptSubmit", prompt="present_516")
        hook("Stop", last_assistant_message="fresh")
        items = [dict(type=r, sessionId="live", uuid=str(i), message=dict(role=r, content=t))
                 for i, (r, t) in enumerate([("user", "past_345"), ("assistant", "older"),
                                             ("user", "present_516"), ("assistant", "outdated")])]
        file = self.file.with_suffix(".jsonl")
        file.write_text("\n".join(map(json.dumps, items)))
        counts = history.run("claude", [file], self.work, apply=True)
        self.assertEqual((counts["imported"], counts["skipped"]), (2, 2))
        self.assertIn("older", self.ask("past_345"))
        self.assertIn("fresh", self.ask("present_516"))
        self.assertNotIn("outdated", self.ask("present_516"))

    def test_page_cannot_supply_file_paths(self):
        event = dict(op="manage", action="importHistory", language="en")
        with patch("memory.history_dialog.show") as show:
            with self.assertRaises(ValueError):
                manage(self.permit, dict(event, path="unknown"))
            show.assert_not_called()
            manage(self.permit, event)
            show.assert_called_once_with("en")

    def test_gemini_takeout_sensitive_container_name_is_omitted_on_import(self):
        export = self.base / "gemini_sensitive.json"
        export.write_text(json.dumps([{
            "header": "Gemini Apps",
            "title": "Prompted Explain caching",
            "time": "2026-01-01T00:00:00Z",
            "titleUrl": "https://gemini.google.com/u/1/gem/gem_bad/conv_1?pageId=none",
            "gem_id": "gem_[CTX_INJECT",
            "gem_name": "Gem sk-1234567890abcdef1234",
            "safeHtmlItem": [{"html": "<p>Use Redis.</p><script>alert(1)</script>"}],
            "subtitles": [{"name": "Sub [CTX_INJECT]"}, {"name": "Deep Research"}],
        }]), encoding="utf8")
        stats = history.run("gemini", [export], apply=True)
        self.assertEqual((stats["conversations"], stats["imported"]), (1, 2))
        with closing(Archive(self.web / "personal.db")._connect()) as db:
            row = db.execute("SELECT * FROM conversation_meta WHERE container_id=?", ("gem_bad",)).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["container_name"])
        dump = json.dumps(dict(row))
        self.assertNotIn("sk-1234", dump)
        self.assertNotIn("CTX_INJECT", dump)
