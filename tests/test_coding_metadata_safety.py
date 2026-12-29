"""Coding activity must stay with its project and must not bypass capture controls."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import patch

from memory import coding, coding_hooks, coding_import, history
from memory.archive import Archive


class CodingMetadataSafety(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, MEMORY_HOME=str(self.home / "vault"),
                                     MEMORY_WEB_HOME=str(self.home / "web"), MEMORY_AUTO_SYNC="0",
                                     CLAUDE_CONFIG_DIR=str(self.home / ".claude"), MEMORY_MODELS=""))
        self.work = self.home / "work"
        self.other = self.work / "nested"
        for project in (self.work, self.other):
            (project / ".git").mkdir(parents=True)
        with redirect_stdout(StringIO()):
            coding.main(["connect", "codex", "claude", "antigravity", "opencode",
                         "--capture", "--workspace", str(self.work)])
        self.root = coding.folder(self.work)
        self.archive = Archive(self.root / "personal.db")

    def write(self, rows, path=None):
        path = path or self.home / "test.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
        return path

    def hook(self, kind, **fields):
        event = dict(session_id="s", cwd=str(self.work), hook_event_name=kind)
        coding_hooks.handle(self.root, self.work, "opencode", {**event, **fields})

    def db_text(self):
        with closing(self.archive._connect()) as db:
            return "\n".join(db.iterdump())

    def test_codex_turn_boundaries_visible_summary_and_bounded_activity(self):
        def item(kind, **fields):
            return dict(type="response_item", payload=dict(type=kind, **fields))

        def text(value, **extra):
            return item("message", role="assistant", content=[dict(type="output_text", text=value)], **extra)

        log = self.write([
            dict(type="session_meta", payload=dict(id="s", cwd=str(self.work),
                 git=dict(repository_url="https://user:omitted@example.invalid/repo", branch="token=omitted"))),
            item("message", role="user", content=[dict(type="input_text", text="question")]),
            item("reasoning", text="omitted raw", encrypted_content="omitted cipher"),
            item("reasoning", summary=[dict(type="summary_text", text="public summary"),
                                       dict(type="summary_text", hidden=True, text="omitted hidden")]),
            item("function_call", name="edit", arguments=json.dumps(dict(path="src/file.py", Content="omitted body"))),
            item("function_call_output", output="omitted text" + ("x " * 4000) + "api_key=omitted"),
            item("function_call_output", output={"file": "omitted payload"}),
            item("function_call_output", output="C:\\Users\\omitted\\private.txt"),
            text("omitted analysis", channel="analysis"),
            dict(type="turn_context", payload=dict(cwd=str(self.other), model="omitted model")),
            text("omitted project"),
            dict(type="turn_context", payload=dict(cwd=str(self.work), model="known")),
            text("final"),
        ])
        history.run("codex", [log], self.work, apply=True)
        dump = self.db_text()
        self.assertNotIn("omitted", dump)
        for needle in ("known", "src/file.py", "public summary", "final"):
            self.assertIn(needle, dump)

    def test_opencode_live_ignores_other_projects_and_does_not_stage_private_fields(self):
        self.hook("UserPromptSubmit", prompt="omitted", directory=str(self.other))
        self.hook("UserPromptSubmit", prompt="omitted", cwd=str(self.other))
        self.hook("UserPromptSubmit", prompt="omitted", parentID="child")
        self.assertNotIn("omitted", self.db_text())
        self.hook("UserPromptSubmit", prompt="question", title="token=omitted", agent="api_key=omitted")
        self.assertNotIn("omitted", self.db_text())
        self.hook("Stop", last_assistant_message="final", projectID="password=omitted", tool_events=[
            dict(type="reasoning", text="omitted raw"),
            dict(type="reasoning", summary="public summary"),
            dict(type="tool", tool="edit", input=dict(file_path="abc.py", content="omitted source")),
            dict(type="tool_result", output="omitted log" + "x" * 6000),
            dict(type="tool_result", hidden=True, output="omitted hidden"),
            dict(type="tool", name="omitted hidden", ignored=True),
        ])
        dump = self.db_text()
        self.assertNotIn("omitted", dump)
        self.assertIn("abc.py", dump)
        self.assertIn("public summary", dump)

    def test_antigravity_refuses_conflicting_project_for_export_and_hook(self):
        home = self.home / ".gemini" / "antigravity-cli"
        log = self.write([
            dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE", content="question"),
            dict(type="PLANNER_RESPONSE", source="MODEL", status="DONE", content="omitted final"),
        ], home / "brain/s/.system_generated/logs/transcript.jsonl")
        with closing(sqlite3.connect(home / "conversation_summaries.db")) as db, db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris,summary_title)")
            db.execute("INSERT INTO conversation_summaries VALUES('s',?,'omitted title')",
                       (json.dumps([self.other.as_uri()]),))
        with self.assertRaisesRegex(ValueError, "another workspace"):
            list(coding_import.conversations("antigravity", log, self.work, include_activity=True))
        event = dict(conversationId="s", cwd=str(self.work), transcriptPath=str(log), lastUserInput="question")
        coding_hooks.handle(self.root, self.work, "antigravity", dict(event, hookEventName="PreInvocation", invocationNum=0))
        self.assertNotIn("question", self.db_text())
        coding_hooks.handle(self.root, self.work, "antigravity", dict(event, hookEventName="Stop", fullyIdle=True))
        self.assertNotIn("omitted", self.db_text())

    def test_catchup_matches_each_live_turn_once_and_respects_revocation(self):
        self.hook("UserPromptSubmit", prompt="repeat")
        self.hook("Stop", last_assistant_message="done", tool_events=[
            dict(type="tool", tool="read", input=dict(path="one.py"))])
        path = self.home / "opencode.json"
        def message(mid, role, text, parts=()):
            return dict(info=dict(id=mid, role=role), parts=[*parts, dict(type="text", text=text)])
        export = dict(info=dict(id="s", directory=str(self.work)), messages=[
            message("a", "user", "repeat"),
            message("b", "assistant", "done", [dict(type="tool", tool="read", input=dict(path="one.py"))]),
            message("c", "user", "different"),
            message("d", "assistant", "done"),
            message("e", "user", "repeat"),
            message("f", "assistant", "different result"),
        ])
        path.write_text(json.dumps(export), encoding="utf8")
        for apply in (False, True):
            counts = history.run("opencode", [path], self.work, apply=apply)
            self.assertEqual((counts["imported"], counts["skipped"]), (4, 3))
        with closing(self.archive._connect()) as db:
            rows = db.execute("SELECT id FROM messages WHERE role='tool'").fetchall()
            self.assertEqual(len(rows), 1)
        self.archive.revoke(rows[0][0])
        self.assertEqual(history.run("opencode", [path], self.work, apply=True)["imported"], 0)
        self.assertNotIn("one.py", self.db_text())

    def test_paused_turns_cannot_contribute_aggregate_metadata(self):
        path = self.write([
            dict(type="user", sessionId="s", cwd=str(self.work), timestamp=25,
                 message=dict(role="user", content="omitted prompt")),
            dict(type="assistant", sessionId="s", cwd=str(self.work), timestamp=26,
                 gitBranch="omitted-branch", slug="omitted-slug",
                 message=dict(role="assistant", model="omitted-model", content=[
                     dict(type="tool_use", name="omitted_tool", input=dict(path="omitted.py"))])),
            dict(type="user", sessionId="s", cwd=str(self.work), timestamp=35,
                 message=dict(role="user", content="accepted")),
        ])
        with patch.object(history, "_capture_gaps", return_value=[(20_000_000, 30_000_000)]):
            history.run("claude", [path], self.work, apply=True, require_capture=True)
        self.assertIn("accepted", self.db_text())
        self.assertNotIn("omitted", self.db_text())

    def test_long_correction_440_chars_preserved_in_hook_context(self):
        self.hook("UserPromptSubmit", prompt="What did we pick for falcon_772?")
        self.hook("Stop", last_assistant_message="Old value: alpha_1.")
        with closing(self.archive._connect()) as db:
            conv = db.execute("SELECT cid,source,external_id,title FROM conversations LIMIT 1").fetchone()
            first = db.execute("SELECT node FROM messages WHERE cid=? AND pos=0", (conv["cid"],)).fetchone()
        corr = ("Correction: for falcon_772 "
                + ("we standardized the deployment pipeline configuration " * 7)
                + "and the final endpoint is beta_999.")
        self.assertGreater(len(corr), 400)
        self.archive._ingest("coding", conv["source"],
                             lambda _: [(conv["source"], (conv["external_id"], conv["title"],
                                        [("note-1", first["node"], "user", corr, "2026-01-02T00:00:00+00:00", -1, False)]))],
                             append=True)
        reply = coding_hooks.handle(self.root, self.work, "codex", {
            "session_id": "s-440", "hook_event_name": "UserPromptSubmit",
            "prompt": "What did we pick for falcon_772?", "cwd": str(self.work),
        })
        self.assertIsNotNone(reply)
        self.assertIn("beta_999", reply["hookSpecificOutput"]["additionalContext"])

    def test_long_cjk_correction_282_chars_with_300_char_prompt_preserved(self):
        long_q = "请确定 cedar_888 的主题色代号。" + ("这里附上完整的设计评审记录与视觉规范背景说明用于归档。" * 12)
        self.assertGreater(len(long_q), 300)
        self.hook("UserPromptSubmit", prompt=long_q)
        self.hook("Stop", last_assistant_message="旧颜色：青铜色。")
        with closing(self.archive._connect()) as db:
            conv = db.execute("SELECT cid,source,external_id,title FROM conversations LIMIT 1").fetchone()
            first = db.execute("SELECT node FROM messages WHERE cid=? AND pos=0", (conv["cid"],)).fetchone()
        decision = ("沿用目前的安排，" * 34) + "最后确认改为丁香紫。"
        self.assertEqual(len(decision), 282)
        self.archive._ingest("coding", conv["source"],
                             lambda _: [(conv["source"], (conv["external_id"], conv["title"],
                                        [("note-cjk", first["node"], "user", decision, "2026-01-02T00:00:00+00:00", -1, False)]))],
                             append=True)
        reply = coding_hooks.handle(self.root, self.work, "codex", {
            "session_id": "s-cjk-282", "hook_event_name": "UserPromptSubmit",
            "prompt": "上次 cedar_888 选择的是什么？", "cwd": str(self.work),
        })
        self.assertIsNotNone(reply)
        ctx = reply["hookSpecificOutput"]["additionalContext"]
        self.assertIn(decision, ctx)
        self.assertIn("local_note", ctx)
