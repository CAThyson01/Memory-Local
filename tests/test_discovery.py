from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from memory import coding, discovery


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = h = Path(temp.name).resolve()
        self.enterContext(patch.object(Path, "home", return_value=h))
        self.enterContext(patch.dict(os.environ, MEMORY_HOME=str(h / "vault"), CODEX_HOME="",
                                     XDG_DATA_HOME="", CLAUDE_CONFIG_DIR=""))
        self.repo = h / "test dir"
        self.repo.mkdir()
        for app in ("codex", "claude", "opencode", "antigravity"):
            self.grant(app, True)

    def grant(self, app, enabled):
        path = coding.folder(self.repo) / f"grant-{app}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"auto": enabled}))

    def write(self, path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(map(json.dumps, rows)))

    def test_detect_preview_apply_and_recheck_grants(self):
        cwd = str(self.repo)
        self.write(self.home / ".codex/sessions/2026/rollout-a.jsonl",
                   dict(type="session_meta", payload=dict(id="c", cwd=cwd)),
                   dict(type="response_item", payload=dict(type="message", role="user",
                        content=[dict(type="input_text", text="cedar walnut")])))
        self.write(self.home / ".claude/projects/demo/a.jsonl", dict(type="user", cwd=cwd, sessionId="a",
                   message=dict(role="user", content="purple willow")))
        agy = self.home / ".gemini/antigravity-cli"
        self.write(agy / "brain/ag/.system_generated/logs/transcript_full.jsonl",
                   dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE", content="blue iris"))
        with closing(sqlite3.connect(agy / "conversation_summaries.db")) as db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris,parent_conversation_id)")
            db.execute("INSERT INTO conversation_summaries VALUES ('ag',?,NULL)", (json.dumps([self.repo.as_uri()]),))
            db.commit()
        oc = self.home / ".local/share/opencode/opencode.db"
        oc.parent.mkdir(parents=True)
        with closing(sqlite3.connect(oc)) as db:
            db.executescript("""
                CREATE TABLE session(id,title,directory,parent_id);
                CREATE TABLE message(id,data,session_id,time_created);
                CREATE TABLE part(id,data,session_id,message_id);
                INSERT INTO message VALUES ('m','{"role":"user"}','oc',1);
                INSERT INTO part VALUES ('p','{"type":"text","text":"yellow oak"}','oc','m');
            """)
            db.execute("INSERT INTO session VALUES ('oc','test',?,NULL)", (cwd,))
            db.commit()
        stats, plan, errors = discovery.local_history()
        self.assertEqual((stats["imported"], len(plan), errors), (4, 4, 0))
        _, _, _, breakdown = discovery.local_history_breakdown()
        self.assertEqual(len(breakdown), 4)
        self.assertEqual(sum(v["imported"] for v in breakdown.values()), 4)
        self.assertFalse((coding.folder(self.repo) / "personal.db").exists())
        self.grant("claude", False)
        stats, _, errors = discovery.local_history(plan)
        self.assertEqual((stats["imported"], errors), (3, 1))
        self.assertEqual(discovery.local_history()[0]["imported"], 0)

    def test_skip_ambiguous_and_missing_metadata(self):
        self.write(self.home / ".codex/archived_sessions/rollout-b.jsonl",
                   dict(type="session_meta", payload=dict(id="d", cwd="relative")))
        self.write(self.home / ".claude/projects/project/ambiguous.jsonl", dict(type="user"))
        self.assertEqual(list(discovery.discover()), [])

    def test_fork_and_interleaved_sessions_are_scoped_by_workspace(self):
        from memory.coding_import import conversations
        other = self.home / "other"
        other.mkdir()
        def meta(sid, work, parent=None):
            return dict(type="session_meta", payload=dict(id=sid, cwd=str(work), forked_from_id=parent))
        def turn(text):
            return dict(type="response_item", payload=dict(type="message", role="user",
                        content=[dict(type="input_text", text=text)]))
        def claude(sid, work, text):
            return dict(type="user", sessionId=sid, cwd=str(work), message=dict(role="user", content=text))
        codex = self.home / ".codex/sessions/rollout-demo.jsonl"
        self.write(codex, meta("child", self.repo, "parent"), meta("parent", self.repo),
                   turn("fork"), meta("second", other), turn("foreign"), meta("third", self.repo),
                   turn("local"), meta("missing", "relative"), turn("unknown"))
        claude_file = self.home / ".claude/projects/demo/a.jsonl"
        self.write(claude_file, claude("child", self.repo, "fork"), claude("child", other, "foreign"),
                   claude("third", self.repo, "local"), claude("missing", "relative", "unknown"))
        found = list(discovery.discover())
        self.assertEqual(len(found), 4)
        for platform, work, path in found:
            actual = [(sid, item["text"]) for sid, _, rows in conversations(platform, path, work)
                      for item in rows]
            expected = [("child", "fork"), ("third", "local")] if work == self.repo else [
                ("second" if platform == "codex" else "child", "foreign")]
            self.assertEqual(actual, expected)

    def test_empty_metadata_only_codex_rollout_is_not_counted_as_sync_error(self):
        grant_path = coding.folder(self.repo) / "grant-codex.json"
        grant_path.write_text(json.dumps({"auto": True, "capture": True}))
        codex = self.home / ".codex/sessions/rollout-empty.jsonl"
        self.write(
            codex,
            dict(type="session_meta", payload=dict(id="empty-1", cwd=str(self.repo))),
            dict(type="response_item", payload=dict(type="compaction", encrypted_content="abc")),
            dict(type="event_msg", payload=dict(type="thread_settings_applied")),
        )
        totals, plan, errors = discovery.local_history()
        self.assertEqual((totals["imported"], len(plan), errors), (0, 0, 0))
        synced = discovery.sync_authorized_history(platforms=["codex"])
        self.assertEqual((synced["imported"], synced["errors"]), (0, 0))
        # Later appending a real turn to that same file is picked up cleanly.
        self.write(
            codex,
            dict(type="session_meta", payload=dict(id="empty-1", cwd=str(self.repo))),
            dict(type="response_item", payload=dict(
                type="message", role="user", id="u1",
                content=[dict(type="input_text", text="real turn after empty start")],
            )),
        )
        synced2 = discovery.sync_fresh_history(platforms=["codex"])
        self.assertEqual((synced2["imported"], synced2["errors"]), (1, 0))
