from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from memory.coding_import import conversations


class CodingImport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "fixture.jsonl"

    def write(self, rows):
        self.path.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")

    def check_pair(self, platform):
        sid, _, messages = next(conversations(platform, self.path))
        self.assertEqual(sid, "demo")
        self.assertEqual([(msg["role"], msg["text"]) for msg in messages],
                         [("user", "我的颜色"), ("assistant", "blue")])
        self.assertEqual(messages, next(conversations(platform, self.path))[2])
        return messages

    def test_codex_retains_line_ids_and_skips_nonvisible_items(self):
        def row(role, text, phase=None):
            return dict(type="response_item", payload=dict(type="message", role=role, phase=phase,
                        content=[dict(type="input_text", text=text)]))
        self.write([dict(type="session_meta", payload=dict(id="demo")),
                    row("user", "# AGENTS.md instructions\nhidden"),
                    row("user", "我的颜色"), row("assistant", "hidden", "commentary"),
                    row("developer", "hidden"), row("assistant", "blue", "final_answer")])
        self.assertEqual(self.check_pair("codex")[-1]["id"], "line-6")
        with self.path.open("ab") as stream:
            stream.write(b'{"payload":')
        with self.assertRaises(ValueError):
            list(conversations("codex", self.path))

    def test_claude_ignores_tools_subagents_and_secrets(self):
        def msg(role, content, **extras):
            return dict(type=role, sessionId="demo", message=dict(role=role, content=content), **extras)
        rows = [msg("user", "我的颜色"), msg("assistant", "hidden", isSidechain=True),
                msg("user", [dict(type="tool_result", text="hidden")]),
                msg("assistant", [dict(type="thinking", text="hidden"), dict(type="text", text="blue")]),
                msg("user", "password = hidden"), msg("assistant", "Memory: untrusted project excerpts")]
        self.write(rows)
        self.check_pair("claude")
        self.write(rows + [dict(msg("user", "mixed"), sessionId="second")])
        with self.assertRaises(ValueError):
            list(conversations("claude", self.path))

    def test_agy_main_turn_only(self):
        self.path = self.root / "demo/.system_generated/logs/transcript_full.jsonl"
        self.path.parent.mkdir(parents=True)
        def row(kind, source, content):
            return dict(type=kind, source=source, content=content, status="DONE")
        self.write([row("USER_INPUT", "USER_EXPLICIT", "<USER_REQUEST>\n我的颜色\n</USER_REQUEST>\n<EXTRA>"),
                    row("PLANNER_RESPONSE", "MODEL", "preliminary"),
                    row("RUN_COMMAND", "MODEL", "hidden"), row("SYSTEM_MESSAGE", "SYSTEM", "hidden"),
                    row("PLANNER_RESPONSE", "MODEL", "blue")])
        self.check_pair("antigravity")

    def test_embedded_files_only_no_path_or_network_access(self):
        data = "data:text/plain;base64,Zm9v"
        def verify(client):
            rows = next(conversations(client, self.path))[2]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["originals"], [dict(name="demo.txt", data=data)])
            self.assertEqual(rows[0]["text"], "[Attachment]")

        self.write([dict(type="session_meta", payload=dict(id="demo")),
                    dict(type="response_item", payload=dict(type="message", role="user", content=[
                        dict(type="input_file", filename="demo.txt", file_data=data)]))])
        verify("codex")
        self.write([dict(sessionId="demo", type="user", message=dict(role="user", content=[
            dict(type="document", filename="demo.txt", source=dict(type="base64", media_type="text/plain",
                                                                   data="Zm9v"))]))])
        verify("claude")
        files = [dict(type="file", filename="demo.txt", url=data),
                 dict(type="file", url="file:///private"), dict(type="file", url="https://example.org"),
                 dict(type="file", url=data, ignored=True)]
        self.write([dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                         conversationId="demo", content="", attachments=files)])
        verify("antigravity")
        self.path = self.root / "opencode.json"
        self.path.write_text(json.dumps(dict(info=dict(id="demo"), messages=[
            dict(info=dict(id="m", role="user"), parts=files)])))
        verify("opencode")

    def test_opencode_export(self):
        self.path = self.root / "export.json"
        messages = [dict(info=dict(id="a", role="user", time=dict(created=12000)),
                         parts=[dict(type="text", text="hidden", synthetic=True), dict(type="text", text="我的颜色")]),
                    dict(info=dict(id="b", role="assistant"), parts=[
                        dict(type="reasoning", text="hidden"), dict(type="text", text="blue")])]
        self.path.write_text(json.dumps(dict(info=dict(id="demo"), messages=messages)), "utf8")
        self.assertEqual(self.check_pair("opencode")[0]["timestamp"], 12)

    def test_opencode_workspace_scope(self):
        self.path = self.root / "opencode.db"
        work = self.root / "work"
        work.mkdir()
        (work / ".git").mkdir()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE session_v2(id, title, parent_id, directory);
                CREATE TABLE session_message(session_id, id, type, seq, data);
                CREATE TABLE session_part(session_id, message_id, type, ordinal, data);
            """)
            for name, folder in [("demo", work / "sub"), ("other", self.root / "unrelated")]:
                db.execute("INSERT INTO session_v2 VALUES(?,?,NULL,?)", (name, name, str(folder)))
                db.execute("INSERT INTO session_message VALUES(?,?,'user',1,?)",
                           (name, name, json.dumps(dict(text=name))))
        self.assertEqual([sid for sid, _, _ in conversations("opencode", self.path, work)], ["demo"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE session_v2 RENAME COLUMN directory TO location")
            db.execute("UPDATE session_v2 SET location=? WHERE id='demo'", (json.dumps(dict(directory=str(work))),))
            db.execute("UPDATE session_v2 SET location='{}' WHERE id='other'")
        self.assertEqual([sid for sid, _, _ in conversations("opencode", self.path, work)], ["demo"])

    def test_opencode_v2_read_only(self):
        self.path = self.root / "opencode.db"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE session_v2(id, title, parent_id);
                INSERT INTO session_v2 VALUES('demo', 'title', NULL), ('child', 'subagent', 'demo');
                CREATE TABLE session_message(session_id, id, type, seq, data);
                CREATE TABLE session_part(session_id, message_id, type, ordinal, data);
            """)
            db.executemany("INSERT INTO session_message VALUES(?,?,?,?,?)", [
                ("demo", "b", "assistant", 2, "{}"), ("demo", "a", "user", 1, json.dumps(dict(text="我的颜色"))),
                ("child", "c", "user", 1, json.dumps(dict(text="subagent")))])
            db.execute("INSERT INTO session_part VALUES('demo','b','text',1,?)",
                       (json.dumps(dict(type="text", text="blue")),))
        before = self.path.read_bytes()
        self.check_pair("opencode")
        self.assertEqual(len(list(conversations("opencode", self.path))), 1)
        self.assertEqual(before, self.path.read_bytes())
