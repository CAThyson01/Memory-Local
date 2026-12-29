"""Background history catch-up must respect capture permission and retry incomplete files."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from unittest import TestCase
from unittest.mock import patch

from memory import coding, coding_hooks, discovery, exchange, history
from tests import test_history
from tests.test_web_archive import GEMINI
from tools.prompt_recall.common import original_question


class CatchUpTests(TestCase):
    def setUp(self):
        test_history.History.setUp(self)
        self.home = self.base / "fake-home"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, CODEX_HOME="", CLAUDE_CONFIG_DIR="", XDG_DATA_HOME="",
                                     LOCALAPPDATA=str(self.home / "local")))
        self.enterContext(patch.object(discovery, "_LAST_FRESH_SYNC", 0.0))
        self.other = self.base / "other"
        self.other.mkdir()
        self.log = self.home / ".claude/projects/example/a.jsonl"
        self.log.parent.mkdir(parents=True)
        self.write_log(self.work)

    def write_log(self, *workspaces):
        self.log.write_text("".join(json.dumps(dict(type="user", cwd=str(w), sessionId="main",
            message=dict(role="user", content=f"bluebell_{w.name}_33"))) + "\n" for w in workspaces),
            encoding="utf8")

    def test_recall_permission_cannot_silently_capture_or_upgrade_a_project(self):
        self.write_log(self.work, self.other)
        root = coding.folder(self.work)
        root.mkdir(parents=True)
        grant = root / "grant-claude.json"
        grant.write_text(json.dumps(dict(auto=True, capture=False)))
        discovery.sync_authorized_history(["claude"])
        discovery.sync_fresh_history()
        self.assertFalse((root / "personal.db").exists())
        self.assertTrue((coding.folder(self.other) / "personal.db").is_file())
        grant.write_text(json.dumps(dict(auto=True, capture=True)))
        self.assertEqual(discovery.sync_fresh_history()["imported"], 1)

    def test_failed_write_is_retried_without_a_transcript_edit(self):
        with patch.object(history, "run", side_effect=ValueError("busy")):
            self.assertEqual(discovery.sync_fresh_history()["synced"], 0)
        self.assertEqual(discovery.sync_fresh_history()["imported"], 1)
        self.assertEqual(discovery.sync_fresh_history()["synced"], 0)

    def test_batch_sync_does_not_mark_a_concurrent_append_as_consumed(self):
        run = history.run
        def append(*args, **kwargs):
            counts = run(*args, **kwargs)
            if kwargs.get("apply"):
                self.write_log(self.work, self.other)
            return counts
        with patch.object(history, "run", side_effect=append):
            discovery.sync_authorized_history(["claude"])
        self.assertEqual(discovery.sync_fresh_history()["imported"], 1)

    def test_partial_multi_project_budget_resumes_the_rest(self):
        self.write_log(self.work, self.other)
        run = history.run
        now = 20
        def advance(*args, **kwargs):
            nonlocal now
            now += 2
            return run(*args, **kwargs)
        with patch.object(discovery.time, "monotonic", side_effect=lambda: now), \
                patch.object(history, "run", side_effect=advance):
            for _ in range(2):
                self.assertEqual(discovery.sync_fresh_history(budget_seconds=1)["imported"], 1)
        self.assertEqual(discovery.sync_fresh_history()["synced"], 0)

    def test_open_code_wal_is_part_of_the_watermark(self):
        path = self.home / ".local/share/opencode/opencode.db"
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA wal_autocheckpoint=0;
                CREATE TABLE session(id,title,directory,parent_id);
                CREATE TABLE message(id,data,session_id,time_created);
                CREATE TABLE part(id,data,session_id,message_id);
            """)
            db.execute("INSERT INTO session VALUES ('session','demo',?,NULL)", (str(self.work),))
            for n in range(2):
                db.execute("INSERT INTO message VALUES (?,?,'session',?)", (str(n), '{"role":"user"}', n+1))
                db.execute("INSERT INTO part VALUES (?,?, 'session',?)",
                           (str(n), json.dumps(dict(type="text", text=f"updated choice {n}")), str(n)))
                db.commit()
                self.assertEqual(discovery.sync_fresh_history(platforms=["opencode"])["imported"], 1)

    def test_handoff_never_guesses_an_unrelated_project(self):
        discovery.sync_fresh_history()
        self.assertIsNone(coding_hooks.context(coding.folder(self.other), "new", "帮我接手刚才的工作", client="codex"))
        self.assertIn("bluebell_repo_33", coding_hooks.context(
            coding.folder(self.work), "new", "续接上个工具的工作", client="codex") or "")
        self.assertIn("bluebell_repo_33", coding_hooks.context(
            coding.folder(self.other), "new", "上次讨论的 bluebell_repo_33 是什么？", client="codex") or "")
        self.assertIsNone(coding_hooks.context(
            coding.folder(self.other), "new", "上次讨论的 bluebell_repo_3 是什么？", client="codex"))

    def test_plain_or_refused_prompt_does_not_trigger_history_scan(self):
        with patch.dict(os.environ, MEMORY_AUTO_SYNC="1"), patch.object(discovery, "sync_fresh_history") as sync:
            for text in ["继续", "run tests", "不要用记忆，接手上个工作"]:
                coding_hooks.handle(coding.folder(self.work), self.work, "codex",
                    dict(session_id="new", cwd=str(self.work), hook_event_name="UserPromptSubmit", prompt=text))
            sync.assert_not_called()

    def test_tool_steps_are_searchable_but_never_quoted_in_automatic_replies(self):
        def row(n, role, content):
            return dict(type=role, cwd=str(self.work), sessionId="demo", uuid=str(n),
                        message=dict(role=role, content=content))
        steps = [row(0, "user", "What did we decide about bluebell_511?")]
        for n in range(1, 32):
            steps.append(row(n, "assistant", [dict(type="tool_use", id=f"tool{n}",
                         name="Read", input={"file_path": "internal_tool_342"})]))
        steps.append(row(32, "assistant", "final_value_440"))
        self.log.write_text("\n".join(map(json.dumps, steps)), encoding="utf8")
        self.assertEqual(discovery.sync_fresh_history()["imported"], 33)
        self.assertTrue(exchange.unified_search("default", query="internal_tool_342", role="tool")["hits"])
        web = self.permit.recall(GEMINI, "bluebell_511", automatic=True, continuous=True,
                                 gemini_digest=self.permit.gemini_digest)
        code = coding_hooks.context(coding.folder(self.other), "new", "bluebell_511", client="codex")
        for text in (web["text"], code):
            self.assertNotIn("internal_tool_342", text)
            self.assertIn("final_value_440", text)
        self.assertEqual(original_question(web["text"]), "bluebell_511")
        self.permit.check_preview(GEMINI, self.permit.gemini_digest, web["versions"])

    def test_optional_semantic_fallback_does_not_quote_tools_or_the_current_transcript(self):
        root = coding.folder(self.work)
        for role, session in (("tool", "elsewhere"), ("user", "history-current")):
            hit = dict(id="m", conversation_id=session, platform="claude", role=role,
                       title="test", text="never_auto_559", timestamp=None)
            with patch.object(exchange, "_models_dir", return_value=self.home), \
                    patch.object(exchange, "unified_search", return_value={"hits": [hit]}):
                self.assertIsNone(coding_hooks.context(root, "current", "prior sketch details", client="claude"))
