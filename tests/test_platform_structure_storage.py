"""Tests for M1: Unified storage schema, migration, metadata APIs, search filters, import & export/sync."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from memory import coding, coding_hooks, export, sync
from memory.archive import (
    CURRENT_META_VERSION,
    Archive,
    _has_meta_schema,
    _has_table,
    _key,
    _meta_columns,
    _migrate_schema,
)
from memory.mcp import ExistingArchive
from tests.test_web_archive import GPT, ORIGIN, host, snapshot
from tools.web_archive.host import Permit
from tools.web_archive.prepare import prepare


LEGACY_SCHEMA = """
CREATE TABLE imports(
    id INTEGER PRIMARY KEY, filename TEXT, project TEXT, stats TEXT,
    imported_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE conversations(
    cid TEXT PRIMARY KEY, source TEXT, external_id TEXT, project TEXT, title TEXT);
CREATE TABLE messages(
    id TEXT UNIQUE NOT NULL, cid TEXT NOT NULL, node TEXT, parent TEXT, role TEXT,
    body TEXT, normalized TEXT, ts INTEGER, original_ts TEXT, pos INTEGER,
    active INTEGER, injected INTEGER, revision INTEGER, batch INTEGER);
CREATE INDEX by_conv ON messages(cid,active,pos);
CREATE INDEX by_date ON messages(active,injected,ts,id);
CREATE VIRTUAL TABLE messages_fts USING fts5(body,grams);
CREATE TABLE web_blobs(digest TEXT PRIMARY KEY, content BLOB NOT NULL);
CREATE TABLE web_originals(
    mid TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(mid,name));
CREATE TABLE web_rich(mid TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE tombstones(id TEXT PRIMARY KEY, revoked_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE revoked_turns(
    source TEXT NOT NULL, session TEXT NOT NULL, role TEXT NOT NULL, digest TEXT NOT NULL,
    revoked_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(source,session,role,digest));
CREATE TABLE message_revisions(
    mid TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL, ts INTEGER,
    replaced_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(mid,revision));
CREATE TABLE conversation_meta(
    cid TEXT PRIMARY KEY, snapshot_ts INTEGER);
CREATE TABLE profile_entries(
    project TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, triggers TEXT NOT NULL,
    updated_at TEXT NOT NULL, expires_at INTEGER, PRIMARY KEY(project,name));
CREATE TABLE profile_origins(
    project TEXT NOT NULL, name TEXT NOT NULL, mid TEXT NOT NULL, PRIMARY KEY(project,name));
CREATE TABLE profile_tombstones(
    project TEXT NOT NULL, name_key TEXT NOT NULL, through_ts INTEGER NOT NULL, PRIMARY KEY(project,name_key));
"""


def _make_chatgpt_chat(cid, *, title="Chat", text="Hello world", gizmo_id=None, gizmo_name=None,
                       model="gpt-4o", is_archived=False, canvas=False, deep_research=False,
                       code=False, attachments=False, update_time=1797436900):
    msg_meta = {}
    if canvas:
        msg_meta["canvas"] = True
    if deep_research:
        msg_meta["deep_research"] = True
    if attachments:
        msg_meta["attachments"] = [{"name": "spec.pdf"}]
    parts = [text]
    mapping = {
        "u1": {
            "parent": None,
            "message": {
                "author": {"role": "user"},
                "create_time": 1797436800,
                "content": {"parts": parts},
                "metadata": msg_meta,
            },
        },
        "a1": {
            "parent": "u1",
            "recipient": "python" if code else "all",
            "message": {
                "author": {"role": "assistant"},
                "create_time": 1797436810,
                "content": {"content_type": "code" if code else "text", "parts": ["Assistant reply"]},
                "metadata": {"model_slug": model},
            },
        },
    }
    chat = {
        "conversation_id": cid,
        "title": title,
        "create_time": 1797436800,
        "update_time": update_time,
        "default_model_slug": model,
        "is_archived": is_archived,
        "current_node": "a1",
        "mapping": mapping,
    }
    if gizmo_id:
        chat["gizmo_id"] = gizmo_id
    if gizmo_name:
        chat["gizmo_name"] = gizmo_name
    return chat


class PlatformStructureStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_schema_migration_idempotency_and_readonly_existing_archive(self):
        db_path = self.root / "legacy.db"
        cid = _key("web:chatgpt:acct", "conv-old")
        mid = _key(cid, "n1")
        with closing(sqlite3.connect(db_path)) as db, db:
            db.executescript(LEGACY_SCHEMA)
            db.execute("INSERT INTO imports(id,filename,project) VALUES (1,'legacy','personal')")
            db.execute("INSERT INTO conversations VALUES (?,?,?,?,?)",
                       (cid, "web:chatgpt:acct", "conv-old", "personal", "Legacy Title"))
            db.execute(
                "INSERT INTO messages(id,cid,node,parent,role,body,normalized,ts,original_ts,pos,active,injected,revision,batch) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, cid, "n1", None, "user", "legacy message body", "legacy message body",
                 1700000000000000, "2023-11-14T22:13:20+00:00", 0, 1, 0, 1, 1),
            )
            db.execute("INSERT INTO messages_fts(rowid,body,grams) VALUES (1,'legacy message body','')")
            db.execute("INSERT INTO conversation_meta(cid,snapshot_ts) VALUES (?,?)", (cid, 1700000000000000))

        # Before upgrade: ExistingArchive read-only helpers detect pre-upgrade schema cleanly.
        existing = ExistingArchive(db_path)
        with closing(existing._connect()) as db:
            self.assertEqual(_meta_columns(db), {"cid", "snapshot_ts"})
            self.assertFalse(_has_meta_schema(db))
            self.assertFalse(_has_table(db, "platform_containers"))
            self.assertFalse(_has_table(db, "message_meta"))

        # Search, expand, and get_conversation_meta must work on pre-upgrade read-only DB.
        res = existing.search("legacy")
        self.assertEqual(len(res["hits"]), 1)
        self.assertNotIn("container_id", res["hits"][0])
        self.assertEqual(existing.search("legacy", container="g-p-1")["hits"], [])
        self.assertEqual(existing.search("legacy", feature="project")["hits"], [])
        exp = existing.expand(mid)
        self.assertEqual(len(exp["messages"]), 1)
        meta_pre = existing.get_conversation_meta(cid)
        self.assertEqual(meta_pre["snapshot_ts"], 1700000000000000)
        self.assertEqual(meta_pre["meta_version"], 0)
        pre_convs, _ = export._collect_store(db_path, "personal", ["web:chatgpt:acct"], None, "web", include_originals=False)
        self.assertEqual(len(pre_convs), 1)
        self.assertEqual(pre_convs[0]["snapshot_ts"], 1700000000000000)
        self.assertEqual(export._collect_containers(db_path, "web", ["web:chatgpt:acct"]), [])

        # Upgrade via Archive(db_path) and re-run _migrate_schema idempotently.
        arc = Archive(db_path)
        self.assertEqual(CURRENT_META_VERSION, 1)
        with closing(arc._connect()) as db:
            self.assertTrue(_has_meta_schema(db))
            self.assertTrue(_has_table(db, "platform_containers"))
            self.assertTrue(_has_table(db, "message_meta"))
            indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertTrue({
                "idx_conv_meta_platform",
                "idx_conv_meta_container",
                "idx_conv_meta_container_name",
                "idx_conv_meta_workspace",
                "idx_conv_meta_branch",
            } <= indexes)
            _migrate_schema(db)
            self.assertTrue(_has_meta_schema(db))

        # Existing legacy row preserved intact.
        self.assertEqual(arc.search("legacy")["hits"][0]["id"], mid)
        self.assertEqual(arc.get_conversation_meta(cid)["snapshot_ts"], 1700000000000000)

    def test_container_resolution_isolation_merge_and_sanitization(self):
        arc = Archive(self.root / "personal.db")
        s_alice = "web:chatgpt:alice:scopeA"
        s_alice2 = "web:chatgpt:alice2:scopeB"
        s_bob = "web:chatgpt:bob:scopeC"

        # Seed three conversations across different accounts sharing same container_id string.
        def snaps(_):
            yield s_alice, ("ext-a", "Alpha Talk", [("k1", None, "user", "hello alpha", "2026-01-01T00:00:00Z", 0, False)])
            yield s_alice2, ("ext-a2", "Alice2 Talk", [("k2", None, "user", "hello alice2", "2026-01-01T00:00:00Z", 0, False)])
            yield s_bob, ("ext-b", "Bob Talk", [("k3", None, "user", "hello bob", "2026-01-01T00:00:00Z", 0, False)])

        arc._ingest("personal", "test", snaps)
        cid_a = _key(s_alice, "ext-a")
        cid_a2 = _key(s_alice2, "ext-a2")
        cid_b = _key(s_bob, "ext-b")

        # Upsert metadata with container_id but without container_name yet.
        arc.upsert_conversation_meta(
            cid_a, source=s_alice, platform="chatgpt", container_id="g-p-100",
            container_type="chatgpt_project", features=["project", "Canvas"],
            meta={"gizmo_id": "g-p-100", "keep": "v1"}, snapshot_ts=100,
        )
        arc.upsert_conversation_meta(cid_a2, source=s_alice2, platform="chatgpt", container_id="g-p-100")
        arc.upsert_conversation_meta(cid_b, source=s_bob, platform="chatgpt", container_id="g-p-100")

        # Upsert container under alice prefix: must ONLY backfill alice, NOT alice2 or bob!
        res = arc.upsert_container(
            "web:chatgpt:alice", "g-p-100", "chatgpt_project", "Alpha\tResearch\u202e",
            meta={"description": "Project workspace"},
        )
        self.assertEqual(res["name"], "Alpha Research")
        self.assertEqual(res["backfilled"], 1)
        self.assertEqual(arc.get_conversation_meta(cid_a)["container_name"], "Alpha Research")
        self.assertIsNone(arc.get_conversation_meta(cid_a2)["container_name"])
        self.assertIsNone(arc.get_conversation_meta(cid_b)["container_name"])

        # Subsequent conversation under alice with container_id auto-resolves container_name.
        arc._ingest("personal", "test2", lambda _: [
            (s_alice, ("ext-a3", "Followup", [("k4", None, "user", "second chat", "2026-01-02T00:00:00Z", 0, False)]))
        ])
        cid_a3 = _key(s_alice, "ext-a3")
        resolved = arc.upsert_conversation_meta(cid_a3, source=s_alice, platform="chatgpt", container_id="g-p-100")
        self.assertEqual(resolved["container_name"], "Alpha Research")
        self.assertEqual(resolved["container_type"], "chatgpt_project")

        # Merge semantics: preserve max(snapshot_ts), non-empty fields, union features, shallow-merge meta_json.
        merged = arc.upsert_conversation_meta(
            cid_a, platform="chatgpt", snapshot_ts=50, model="o3",
            features=["deep-research"], meta={"extra": 42}, meta_version=2,
        )
        self.assertEqual(merged["snapshot_ts"], 100)
        self.assertEqual(merged["container_name"], "Alpha Research")
        self.assertEqual(merged["model"], "o3")
        self.assertEqual(merged["features"], ["canvas", "deep_research", "project"])
        self.assertEqual(merged["meta"], {"gizmo_id": "g-p-100", "keep": "v1", "extra": 42})
        self.assertEqual(merged["meta_version"], 2)

        # Size limit enforcement (<= 8 KiB for conversation_meta).
        big_meta = {f"k{i}": "x" * 600 for i in range(25)}
        bounded = arc.upsert_conversation_meta(cid_a, meta=big_meta)
        with closing(arc._connect()) as db:
            raw_json = db.execute("SELECT meta_json FROM conversation_meta WHERE cid=?", (cid_a,)).fetchone()[0]
            self.assertLessEqual(len(raw_json.encode("utf-8")), 8192)
        self.assertIsInstance(bounded["meta"], dict)

        # Security: reject [CTX_INJECT markers in string fields, features, meta, and containers.
        with self.assertRaises(ValueError):
            arc.upsert_conversation_meta(cid_a, container_name="bad [CTX_INJECT id=1]")
        with self.assertRaises(ValueError):
            arc.upsert_conversation_meta(cid_a, features=["[ctx_inject"])
        with self.assertRaises(ValueError):
            arc.upsert_conversation_meta(cid_a, meta={"note": "hello [CTX_INJECT]"})
        with self.assertRaises(ValueError):
            arc.upsert_container("web:chatgpt:alice", "g-p-1", "chatgpt_project", "[CTX_INJECT x]")

    def test_message_meta_and_revoke_cleanup(self):
        arc = Archive(self.root / "personal.db")
        src = "adapter:coding-chat:codex"
        arc._ingest("coding", "hook", lambda _: [
            (src, ("s1", "Session 1", [
                ("n1", None, "user", "Run tests", "2026-01-01T00:00:00Z", 0, False),
                ("n2", "n1", "tool", "[thinking] Analyzing failure", "2026-01-01T00:00:01Z", 1, False),
            ]))
        ])
        cid = _key(src, "s1")
        mid_user = arc.message_id(cid, "n1")
        mid_tool = arc.message_id(cid, "n2")
        missing_mid = arc.message_id(cid, "does-not-exist")

        written = arc.upsert_message_meta([
            (mid_tool, "thinking", {"model": "o3", "step": 1}),
            (mid_user, None, None),  # empty -> skipped
            (missing_mid, "tool_call", {"tool": "run"}),  # orphan -> skipped
        ])
        self.assertEqual(written, 1)

        # Shallow merge + 4 KiB bound on message_meta.
        arc.upsert_message_meta([(mid_tool, None, {"tool": "pytest", "big": "y" * 5000})])
        with closing(arc._connect()) as db:
            row = db.execute("SELECT kind, meta_json FROM message_meta WHERE mid=?", (mid_tool,)).fetchone()
            self.assertEqual(row["kind"], "thinking")
            self.assertLessEqual(len(row["meta_json"].encode("utf-8")), 4096)
            self.assertIsNone(db.execute("SELECT 1 FROM message_meta WHERE mid=?", (missing_mid,)).fetchone())

        # Revoking message removes message_meta row cleanly.
        arc.revoke(mid_tool)
        with closing(arc._connect()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM message_meta WHERE mid=?", (mid_tool,)).fetchone())

    def test_search_filters_metadata_query_matching_and_pagination(self):
        arc = Archive(self.root / "personal.db")
        src_gpt = "web:chatgpt:u1:s1"
        src_codex = "adapter:coding-chat:codex"
        arc._ingest("personal", "seed", lambda _: [
            (src_gpt, ("c1", "General Discussion", [
                ("m1", None, "user", "Let us benchmark latency numbers", "2026-01-01T00:00:00Z", 0, False),
                ("m2", "m1", "assistant", "Latency benchmark finished", "2026-01-01T00:01:00Z", 1, False),
                ("m3", "m2", "user", "Another turn in project", "2026-01-01T00:02:00Z", 2, False),
            ])),
            (src_gpt, ("c2", "Plain Chat", [
                ("m4", None, "user", "Unrelated lunch chat", "2026-01-01T00:03:00Z", 0, False),
            ])),
            (src_codex, ("c3", "Repo Work", [
                ("m5", None, "user", "Fix build script", "2026-01-01T00:04:00Z", 0, False),
            ])),
        ])
        cid1, cid2, cid3 = _key(src_gpt, "c1"), _key(src_gpt, "c2"), _key(src_codex, "c3")
        arc.upsert_conversation_meta(
            cid1, source=src_gpt, platform="chatgpt", container_id="g-p-alpha",
            container_name="Alpha Research", container_type="chatgpt_project",
            model="gpt-4o", features=["project", "deep_research"],
        )
        arc.upsert_conversation_meta(
            cid2, source=src_gpt, platform="chatgpt", model="gpt-4o-mini",
        )
        arc.upsert_conversation_meta(
            cid3, source=src_codex, platform="codex", workspace_path=r"D:\work\MemoryRepo",
            container_name="MemoryRepo", container_type="workspace", branch="feat/platform-meta",
            model="o3", features=["workspace", "branch", "tool"],
        )

        # Structural filters.
        by_cid = arc.search(container="g-p-alpha")["hits"]
        self.assertEqual(len(by_cid), 3)
        self.assertEqual(by_cid[0]["container_name"], "Alpha Research")
        self.assertEqual(by_cid[0]["features"], ["deep_research", "project"])

        by_cname = arc.search(container="alpha")["hits"]
        self.assertEqual(len(by_cname), 3)

        by_ws = arc.search(workspace="D:\\work\\MemoryRepo")["hits"]
        self.assertEqual(len(by_ws), 1)
        self.assertEqual(by_ws[0]["branch"], "feat/platform-meta")

        by_feat = arc.search(feature="deep_research")["hits"]
        self.assertEqual(len(by_feat), 3)
        self.assertEqual(arc.search(feature="proj")["hits"], [])  # exact token match, no partial token false positive

        by_branch = arc.search(branch="feat/platform-meta")["hits"]
        self.assertEqual(len(by_branch), 1)

        by_model = arc.search(model="o3")["hits"]
        self.assertEqual(len(by_model), 1)
        self.assertEqual(by_model[0]["model"], "o3")

        # Full-text query matching against structural metadata even when not in message body.
        meta_q = arc.search("Alpha Research")["hits"]
        self.assertEqual(len(meta_q), 3)
        branch_q = arc.search("platform-meta")["hits"]
        self.assertEqual(len(branch_q), 1)
        ws_q = arc.search("MemoryRepo")["hits"]
        self.assertEqual(len(ws_q), 1)

        # Non-project conversation omits structural fields cleanly when null.
        plain = arc.search("lunch")["hits"][0]
        self.assertEqual(plain["model"], "gpt-4o-mini")
        self.assertNotIn("container_id", plain)
        self.assertNotIn("features", plain)

        # Cursor pagination with structural filter & fingerprint mismatch guard.
        p1 = arc.search(container="Alpha Research", limit=2)
        self.assertEqual(len(p1["hits"]), 2)
        self.assertIsNotNone(p1["next_cursor"])
        p2 = arc.search(container="Alpha Research", limit=2, cursor=p1["next_cursor"])
        self.assertEqual(len(p2["hits"]), 1)
        self.assertIsNone(p2["next_cursor"])
        with self.assertRaises(ValueError):
            arc.search(container="Other", limit=2, cursor=p1["next_cursor"])

        # Archive.expand surfaces structural metadata.
        exp = arc.expand(by_cid[0]["id"], radius=1)
        self.assertEqual(exp["messages"][0]["container_id"], "g-p-alpha")

    def test_import_file_extracts_chatgpt_and_codex_metadata(self):
        arc = Archive(self.root / "personal.db")

        # 1) ChatGPT ZIP with Project + Custom GPT + plain conversation.
        proj_chat = _make_chatgpt_chat(
            "gpt-proj-1", title="Project Chat", gizmo_id="g-p-proj9", gizmo_name="Atlas Project",
            model="o3", is_archived=True, canvas=True, deep_research=True, code=True, attachments=True,
        )
        custom_chat = _make_chatgpt_chat(
            "gpt-cust-1", title="Custom GPT Chat", gizmo_id="g-helper1", model="gpt-4o",
        )
        zip_path = self.root / "chatgpt-export.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("conversations-000.json", json.dumps([proj_chat, custom_chat]))

        res_zip = arc.import_file(zip_path, "personal")
        self.assertEqual(res_zip["conversations"], 2)
        meta_proj = arc.get_conversation_meta(_key("chatgpt", "gpt-proj-1"))
        self.assertEqual(meta_proj["platform"], "chatgpt")
        self.assertEqual(meta_proj["container_id"], "g-p-proj9")
        self.assertEqual(meta_proj["container_name"], "Atlas Project")
        self.assertEqual(meta_proj["container_type"], "chatgpt_project")
        self.assertEqual(meta_proj["model"], "o3")
        self.assertEqual(meta_proj["meta_version"], 1)
        self.assertTrue({"project", "archived", "canvas", "deep_research", "code", "attachments"} <= set(meta_proj["features"]))

        meta_cust = arc.get_conversation_meta(_key("chatgpt", "gpt-cust-1"))
        self.assertEqual(meta_cust["container_type"], "custom_gpt")
        self.assertIn("custom_gpt", meta_cust["features"])

        # 2) Codex JSONL with session_meta, turn_context, reasoning, tool call, commentary.
        codex_path = self.root / "rollout-sample.jsonl"
        rows = [
            {
                "type": "session_meta",
                "payload": {
                    "id": "codex-sess-1",
                    "cwd": r"D:\repos\Memory",
                    "forked_from_id": "codex-parent-0",
                    "originator": "codex_cli_rs",
                    "cli_version": "0.10.0",
                    "model_provider": "openai",
                    "git": {"branch": "feat/storage", "repository_url": "https://example.invalid/repo.git"},
                },
            },
            {"type": "turn_context", "payload": {"model": "gpt-5-codex"}},
            {"type": "response_item", "payload": {"type": "reasoning", "summary": []}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "edit_file"}},
            {
                "type": "response_item",
                "timestamp": "2026-12-20T10:00:00Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Implement schema"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-20T10:00:05Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "Working on it"}],
                },
            },
        ]
        codex_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf8")
        arc.import_file(codex_path, "personal")
        meta_codex = arc.get_conversation_meta(_key("codex", "codex-sess-1"))
        self.assertEqual(meta_codex["platform"], "codex")
        self.assertEqual(meta_codex["workspace_path"], r"D:\repos\Memory")
        self.assertEqual(meta_codex["container_name"], "Memory")
        self.assertEqual(meta_codex["container_type"], "workspace")
        self.assertEqual(meta_codex["branch"], "feat/platform-meta" if False else "feat/storage")
        self.assertEqual(meta_codex["model"], "gpt-5-codex")
        self.assertEqual(meta_codex["parent_external_id"], "codex-parent-0")
        self.assertEqual(set(meta_codex["features"]), {"workspace", "branch", "fork", "thinking", "tool", "commentary"})
        self.assertEqual(meta_codex["meta"]["tool_names"], ["edit_file"])

        # Searchable via Archive.search filters.
        self.assertEqual(len(arc.search(feature="fork")["hits"]), 2)
        self.assertEqual(len(arc.search(container="Atlas Project")["hits"]), 2)

    def test_export_sync_roundtrip_dry_run_and_validation(self):
        home_a = self.root / "home_a"
        web_a = self.root / "web_a"
        work_a = self.root / "work_a"
        work_a.mkdir()
        prepare(web_a, "a" * 32, "home", "personal", continuous=True, manage=True, gemini_email="u@example.invalid")
        (web_a / "chatgpt.sha256").write_text("scope:" + "b" * 64, encoding="ascii")
        permit_a = Permit(web_a / "permit.json", ORIGIN)

        home_b = self.root / "home_b"
        web_b = self.root / "web_b"
        prepare(web_b, "a" * 32, "home", "personal", continuous=True, manage=True, gemini_email="u@example.invalid")
        (web_b / "chatgpt.sha256").write_text("scope:" + "b" * 64, encoding="ascii")
        permit_b = Permit(web_b / "permit.json", ORIGIN)

        with patch.dict(os.environ, MEMORY_HOME=str(home_a), MEMORY_WEB_HOME=str(web_a)):
            with redirect_stdout(StringIO()):
                coding.main(["connect", "codex", "--global", "--capture"])
            host.Writer(web_a / "permit.json", ORIGIN, GPT, continuous=True,
                        gemini_digest=permit_a.chatgpt_digest).capture(
                snapshot("Project Orion kickoff", "Ready for Orion"))
            arc_web = Archive(web_a / "personal.db")
            gpt_src = permit_a.web_source("chatgpt")
            with closing(arc_web._connect()) as db:
                cid_gpt = db.execute("SELECT cid FROM conversations WHERE source=?", (gpt_src,)).fetchone()[0]
                mid_gpt = db.execute("SELECT id FROM messages WHERE cid=? AND role='assistant'", (cid_gpt,)).fetchone()[0]
            arc_web.upsert_container(gpt_src, "g-p-orion", "chatgpt_project", "Orion Project")
            arc_web.upsert_conversation_meta(
                cid_gpt, source=gpt_src, platform="chatgpt", container_id="g-p-orion",
                container_type="chatgpt_project", model="o3",
                source_url="https://chatgpt.com/g/g-p-orion/c/demo",
                features=["project", "canvas"], meta={"gizmo_id": "g-p-orion"},
            )
            arc_web.upsert_message_meta([(mid_gpt, "canvas", {"artifact_title": "Orion.md"})])

            root_a = coding.folder(work_a)
            coding_hooks.handle(root_a, work_a, "codex", dict(
                cwd=str(work_a), session_id="sess-orion", hook_event_name="UserPromptSubmit",
                prompt="Check Orion workspace"))
            coding_hooks.handle(root_a, work_a, "codex", dict(
                cwd=str(work_a), session_id="sess-orion", hook_event_name="Stop",
                last_assistant_message="Checked Orion workspace"))
            arc_code = Archive(root_a / "personal.db")
            with closing(arc_code._connect()) as db:
                cid_code = db.execute("SELECT cid FROM conversations WHERE source='adapter:coding-chat:codex'").fetchone()[0]
            arc_code.upsert_conversation_meta(
                cid_code, source="adapter:coding-chat:codex", platform="codex",
                workspace_path=str(work_a), container_name="work_a", container_type="workspace",
                branch="main", model="gpt-5-codex", features=["workspace", "branch"],
            )

            bundle = self.root / "export.zip"
            manifest = export.export_zip(bundle, permit=permit_a)
            self.assertIn("containers", manifest)
            self.assertEqual(manifest["containers"][0]["name"], "Orion Project")

            with zipfile.ZipFile(bundle) as zf:
                convs = json.loads(zf.read("conversations.json").decode("utf8"))
                gpt_conv = next(c for c in convs if c["platform"] == "chatgpt")
                self.assertEqual(gpt_conv["platform_meta"]["container_name"], "Orion Project")
                self.assertEqual(gpt_conv["platform_meta"]["features"], ["canvas", "project"])
                asst_msg = next(m for m in gpt_conv["messages"] if m["role"] == "assistant")
                self.assertEqual(asst_msg["message_meta"], {"kind": "canvas", "meta": {"artifact_title": "Orion.md"}})
                md_files = [n for n in zf.namelist() if n.startswith("conversations/") and n.endswith(".md")]
                md_text = "\n".join(zf.read(n).decode("utf8") for n in md_files)
                self.assertIn("Project: Orion Project (g-p-orion)", md_text)
                self.assertIn("Branch: main", md_text)
                self.assertIn("Model: o3", md_text)
                self.assertIn("Features: canvas, project", md_text)

        # Pre-upgrade destination DB dry-run (apply=False) via ExistingArchive must succeed without writes/errors.
        (web_b / "personal.db").unlink(missing_ok=True)
        with closing(sqlite3.connect(web_b / "personal.db")) as db, db:
            db.executescript(LEGACY_SCHEMA)
        with patch.dict(os.environ, MEMORY_HOME=str(home_b), MEMORY_WEB_HOME=str(web_b)):
            with redirect_stdout(StringIO()):
                coding.main(["connect", "codex", "--global", "--capture"])
            preview = sync.import_sync_bundle(bundle, permit=permit_b, apply=False)
            self.assertTrue(preview["preview"])
            self.assertGreaterEqual(preview["imported"], 4)
            # Confirm dry-run did not mutate pre-upgrade DB schema.
            with closing(ExistingArchive(web_b / "personal.db")._connect()) as db:
                self.assertFalse(_has_meta_schema(db))

            # Apply sync onto Device B and verify round-trip of conversation_meta, containers, and message_meta.
            applied = sync.import_sync_bundle(bundle, permit=permit_b, apply=True)
            self.assertFalse(applied["preview"])
            arc_web_b = Archive(web_b / "personal.db")
            self.assertEqual(arc_web_b.search(container="Orion Project")["hits"][0]["model"], "o3")
            with closing(arc_web_b._connect()) as db:
                c_row = db.execute("SELECT name FROM platform_containers WHERE container_id='g-p-orion'").fetchone()
                self.assertEqual(c_row["name"], "Orion Project")
                mm_row = db.execute("SELECT kind, meta_json FROM message_meta").fetchone()
                self.assertEqual(mm_row["kind"], "canvas")
                self.assertIn("Orion.md", mm_row["meta_json"])

            # Confirm coding store on Device B received branch/workspace/model metadata too.
            synced_coding_dbs = list((home_b / "coding").glob("*/personal.db"))
            self.assertEqual(len(synced_coding_dbs), 1)
            arc_code_b = Archive(synced_coding_dbs[0])
            code_hits_b = arc_code_b.search(branch="main", model="gpt-5-codex")["hits"]
            self.assertEqual(len(code_hits_b), 2)
            self.assertEqual(code_hits_b[0]["container_name"], "work_a")

            # Idempotent re-sync adds 0 duplicates and preserves metadata.
            again = sync.import_sync_bundle(bundle, permit=permit_b, apply=True)
            self.assertEqual(again["imported"], 0)
            self.assertEqual(arc_web_b.get_conversation_meta(cid_gpt)["container_name"], "Orion Project")

            # Tampered bundle with injection marker in platform_meta / message_meta / containers is rejected.
            bad_bundle = self.root / "bad.zip"
            with zipfile.ZipFile(bundle) as src, zipfile.ZipFile(bad_bundle, "w") as dst:
                for name in src.namelist():
                    data = src.read(name)
                    if name == "conversations.json":
                        docs = json.loads(data)
                        docs[0]["platform_meta"]["container_name"] = "Evil [CTX_INJECT id=x]"
                        data = json.dumps(docs).encode("utf8")
                    dst.writestr(name, data)
            with self.assertRaises(ValueError):
                sync.import_sync_bundle(bad_bundle, permit=permit_b, apply=False)


if __name__ == "__main__":
    unittest.main()
