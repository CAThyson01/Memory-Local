"""Temporary coding profiles, real grants, transcript readers and history stores."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import patch

from memory import coding, discovery, exchange, history


class CapturePauses(TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.enterContext(patch.dict(os.environ, MEMORY_HOME=str(home / "vault"),
                                     MEMORY_WEB_HOME=str(home / "web"), CODEX_HOME="",
                                     CLAUDE_CONFIG_DIR="", XDG_DATA_HOME="", LOCALAPPDATA=str(home / "local")))
        self.work = home / "project"
        (self.work / ".git").mkdir(parents=True)
        self.root = coding.folder(self.work)
        self.log = home / ".claude/projects/example/test.jsonl"
        self.log.parent.mkdir(parents=True)

    def cli(self, when, *args):
        with redirect_stdout(StringIO()), patch("memory.exchange.time.time_ns", return_value=when * 10**9):
            coding.main([*args, "--workspace", str(self.work)])

    def transcript(self, *items):
        self.log.write_text("".join(json.dumps(dict(type=role, cwd=str(self.work), timestamp=when,
            sessionId="demo", uuid=body, message=dict(role=role, content=body))) + "\n"
            for when, role, body in items), encoding="utf8")

    def bodies(self):
        with closing(sqlite3.connect(self.root / "personal.db")) as db:
            return [row[0] for row in db.execute("SELECT body FROM messages WHERE active=1 ORDER BY pos")]

    def test_multiple_pauses_protect_only_withheld_turns_even_after_an_append(self):
        self.cli(10, "connect", "claude", "--global", "--capture")
        self.cli(20, "disconnect", "claude", "--global")
        self.cli(25, "disconnect", "claude", "--global")
        self.cli(30, "connect", "claude", "--global", "--capture")
        # Project-specific grants inherit earlier gaps before becoming independent.
        self.cli(40, "disconnect", "claude")
        self.cli(50, "connect", "claude", "--capture")
        self.cli(55, "connect", "claude", "--capture")
        entries = [(1, "user", "earlier"), (22, "user", "private one"),
                   (31, "assistant", "late answer to private one"), (35, "user", "between"),
                   (45, "user", "private two"), (None, "user", "missing time")]
        self.transcript(*entries)
        preview, plan, errors = discovery.local_history()
        self.assertEqual((preview["imported"], preview["skipped"], errors), (2, 4, 0))
        self.assertEqual(discovery.local_history(plan)[0]["imported"], 2)
        self.transcript(*entries, (60, "user", "new turn"))
        self.assertEqual(discovery.sync_fresh_history(platforms=["claude"])["imported"], 1)
        self.assertEqual(discovery.sync_authorized_history(["claude"])["imported"], 0)
        self.assertEqual(self.bodies(), ["earlier", "between", "new turn"])
        # A named file, previewed and explicitly applied, can restore the missing rows in order.
        self.assertEqual(history.run("claude", [self.log], self.work)["imported"], 4)
        history.run("claude", [self.log], self.work, apply=True)
        self.assertEqual(self.bodies(), [entry[2] for entry in entries] + ["new turn"])

    def test_first_capture_can_import_existing_undated_history_but_resume_cannot(self):
        self.transcript((None, "user", "pre-existing"))
        self.cli(10, "connect", "claude", "--global", "--capture")
        self.assertEqual(discovery.sync_authorized_history(["claude"])["imported"], 1)
        self.cli(20, "connect", "claude", "--global", "--auto")
        self.transcript((None, "user", "pre-existing"), (None, "user", "undated"),
                        (25, "user", "recall only"), (31, "user", "after resuming"))
        self.assertEqual(discovery.sync_fresh_history(platforms=["claude"])["imported"], 0)
        self.cli(30, "connect", "claude", "--global", "--capture")
        self.assertEqual(discovery.sync_fresh_history(platforms=["claude"])["imported"], 1)
        self.assertEqual(self.bodies(), ["pre-existing", "after resuming"])

    def test_other_clients_respect_pauses_for_titles_attachments_and_tool_actions(self):
        clients = ("codex", "antigravity", "opencode")
        self.cli(10, "connect", *clients, "--global", "--capture")
        self.cli(20, "disconnect", *clients, "--global")
        self.cli(30, "connect", *clients, "--global", "--capture")
        codex = Path.home() / ".codex/sessions/rollout-demo.jsonl"
        codex.parent.mkdir(parents=True)
        codex.write_text("\n".join(map(json.dumps, [
            dict(type="session_meta", payload=dict(id="demo", cwd=str(self.work))),
            dict(type="response_item", timestamp="1970-01-01T00:00:25Z", payload=dict(
                type="message", role="user", content=[dict(type="input_text", text="private"),
                    dict(type="input_file", filename="private.txt", file_data="data:text/plain;base64,YWJj")])),
            dict(type="response_item", timestamp="1970-01-01T00:00:26Z", payload=dict(
                type="function_call_output", output="private tool result")),
            dict(type="response_item", timestamp="1970-01-01T00:00:35Z", payload=dict(
                type="message", role="user", content=[dict(type="input_text", text="new codex")])),
        ])))
        agy = Path.home() / ".gemini/antigravity-cli"
        log = agy / "brain/demo/.system_generated/logs/transcript_full.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text("\n".join(json.dumps(dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
            content=text, created_at=when)) for when, text in [(25, "private agy"), (35, "new agy")]))
        with closing(sqlite3.connect(agy / "conversation_summaries.db")) as db, db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris,parent_conversation_id)")
            db.execute("INSERT INTO conversation_summaries VALUES ('demo',?,NULL)", (json.dumps([self.work.as_uri()]),))
        oc = Path.home() / ".local/share/opencode/opencode.db"
        oc.parent.mkdir(parents=True)
        with closing(sqlite3.connect(oc)) as db, db:
            db.executescript("""
                CREATE TABLE session(id,title,directory,parent_id);
                CREATE TABLE message(id,data,session_id,time_created);
                CREATE TABLE part(id,data,session_id,message_id);
            """)
            db.execute("INSERT INTO session VALUES ('demo','private title',?,NULL)", (str(self.work),))
            for stamp, text in [(25000, "private opencode"), (35000, "new opencode")]:
                payload = json.dumps(dict(role="user", text=text, time=dict(created=stamp)))
                db.execute("INSERT INTO message VALUES (?,?,'demo',?)", (str(stamp), payload, stamp))
        result = discovery.sync_authorized_history(clients)
        self.assertEqual((result["imported"], result["skipped"], result["originals"], result["errors"]), (3, 4, 0, 0))
        self.assertCountEqual(self.bodies(), ["new codex", "new agy", "new opencode"])
        with closing(sqlite3.connect(self.root / "personal.db")) as db:
            self.assertFalse(db.execute("SELECT 1 FROM conversations WHERE title LIKE '%private%'").fetchone())
        self.assertEqual(history.run("codex", [codex], self.work)["originals"], 1)

    def test_legacy_disconnect_and_a_change_during_import_fail_closed(self):
        self.root.mkdir(parents=True)
        (self.root / "grant-claude.json").write_text('{"disabled":true}', encoding="utf8")
        self.cli(30, "connect", "claude", "--capture")
        self.transcript((10, "user", "unknown pause start"), (42, "user", "later"))
        ingest = history.Archive._ingest

        def changed(archive, *args, **kwargs):
            ingest(archive, *args, **kwargs)
            self.cli(40, "disconnect", "claude")
            grant = self.root / "grant-claude.json"
            with patch("memory.exchange.time.time_ns", return_value=50 * 10**9):
                exchange.write_grant(grant, dict(auto=True, capture=True))

        with patch.object(history.Archive, "_ingest", changed):
            self.assertEqual(discovery.sync_authorized_history(["claude"])["errors"], 1)
        self.assertEqual(self.bodies(), [])
        self.assertEqual(discovery.sync_authorized_history(["claude"])["skipped"], 2)

    def test_project_group_never_installs_grants_or_changes_global_capture(self):
        self.cli(10, "connect", "codex", "--global", "--capture")
        before = exchange.permission(self.root, "codex")
        self.cli(20, "project-group", "private")
        self.assertEqual(exchange.group(self.root), "private")
        self.assertEqual(exchange.permission(self.root, "codex"), before)
        self.assertEqual(exchange.allowed_clients(self.root), {"codex"})
        self.assertFalse((self.work / ".codex").exists())
        self.assertFalse((self.root / "personal.db").exists())
        self.assertFalse(list(self.root.glob("grant-*")))
        self.cli(30, "disconnect", "codex", "--global")
        self.cli(40, "project-group", "default")
        self.assertEqual(exchange.allowed_clients(self.root), set())
        self.assertEqual(exchange.group(self.root), "default")

    def test_web_group_resumes_custom_scope_only_if_valid(self):
        web = exchange.web_root()
        web.mkdir()
        (web / "permit.json").write_text("{}")
        for name in ("team", "private", "private"):
            self.cli(10, "web-group", name)
        self.assertEqual(exchange.resume_group(web), "team")
        (web / "sharing-group.previous").write_text("../broken")
        self.assertEqual(exchange.resume_group(web), "private")
        (web / "sharing-group").write_text("../broken")
        self.assertEqual(exchange.resume_group(web), "private")

    def test_project_pause_preserves_client_permissions_and_skips_paused_window(self):
        self.cli(10, "connect", "claude", "--global", "--capture")
        self.cli(10, "connect", "codex", "--global", "--auto")
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "workspace-name").write_text("secret-proj", encoding="utf8")
        with patch("memory.exchange.time.time_ns", return_value=20 * 10**9):
            exchange.set_project_pause(self.root, True)
        # Pausing a project stops all clients without creating or editing client grants.
        self.assertEqual(exchange.allowed_clients(self.root), set())
        self.assertFalse(list(self.root.glob("grant-*.json")))
        self.transcript((15, "user", "before pause"), (25, "user", "during pause"), (35, "user", "after resume"))
        self.assertEqual(discovery.sync_authorized_history(["claude"])["imported"], 0)
        with patch("memory.exchange.time.time_ns", return_value=30 * 10**9):
            exchange.set_project_pause(self.root, False)
        # Every client resumes with its exact prior mode: claude=capture, codex=recall only!
        self.assertEqual(exchange.allowed_clients(self.root), {"claude", "codex"})
        self.assertTrue(exchange.permission(self.root, "claude")["capture"])
        self.assertFalse(exchange.permission(self.root, "codex")["capture"])
        self.assertEqual(discovery.sync_authorized_history(["claude"])["imported"], 2)
        self.assertEqual(self.bodies(), ["before pause", "after resume"])
