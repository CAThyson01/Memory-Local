"""Regression tests for structural metadata at archive and transfer boundaries."""
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from memory import backfill, coding, exchange, export, sync
from memory.archive import Archive, _has_meta_schema, _key
from memory.mcp import ExistingArchive


class StructureIntegrity(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.base / "home"
        self.peer = self.base / "peer"
        self.zip = self.base / "transfer.zip"
        self.enterContext(patch.dict(os.environ, MEMORY_HOME=str(self.home),
                                     MEMORY_WEB_HOME=str(self.home / "web"),
                                     CODEX_HOME=str(self.base / "codex")))
        self.arc = Archive(self.home / "personal.db")

    def seed(self, external, *, arc=None, project="one", source="chatgpt", body="example",
             stamp=100, **meta):
        arc = arc or self.arc
        rows = [("node", None, "user", body, stamp, 0, False)]
        arc._ingest(project, "fixture", lambda _: [(source, (external, "topic", rows))])
        cid = _key(source, external)
        arc.upsert_conversation_meta(cid, source=source, **meta)
        return cid, _key(cid, "node")

    def test_source_case_rename_and_move(self):
        a, _ = self.seed("a", source="web:chatgpt:Alice:pin", container_id="same")
        b, _ = self.seed("b", source="web:chatgpt:alice:pin", container_id="same")
        self.arc.upsert_container("web:chatgpt:Alice", "same", "project", "First")
        self.arc.upsert_container("web:chatgpt:Alice", "same", "project", "Renamed")
        self.assertEqual(self.arc.get_conversation_meta(a)["container_name"], "Renamed")
        self.assertIsNone(self.arc.upsert_conversation_meta(b)["container_name"])
        moved = self.arc.upsert_conversation_meta(a, container_id="different")
        self.assertIsNone(moved["container_name"])
        self.assertIsNone(moved["container_type"])

    def test_export_contains_only_selected_visible_containers(self):
        for key, project, stamp in [("keep", "one", 100), ("old", "one", 10),
                                    ("other", "two", 100), ("revoked", "one", 100)]:
            self.arc.upsert_container("chatgpt", key, "project", "name-" + key)
            _, mid = self.seed(key, project=project, stamp=stamp, container_id=key)
            if key == "revoked":
                self.arc.revoke(mid)
        manifest = export.export_zip(self.zip, project="one", since="1970-01-01T00:01:00Z")
        self.assertEqual([c["container_id"] for c in manifest["containers"]], ["keep"])
        self.assertEqual(manifest["counts"]["conversations"], 1)
        with zipfile.ZipFile(self.zip) as zf:
            files = b"".join(zf.read(name) for name in zf.namelist())
        for key in ("old", "other", "revoked"):
            self.assertNotIn(("name-" + key).encode(), files)

    def test_unchanged_message_cannot_modify_another_project(self):
        self.seed("same", project="one", model="origin")
        export.export_zip(self.zip)
        dest = Archive(self.peer / "personal.db")
        cid, _ = self.seed("same", arc=dest, project="two", model="local")
        for apply in (False, True):
            with self.assertRaisesRegex(ValueError, "another project"):
                sync.import_sync_bundle(self.zip, home=self.peer, apply=apply)
        self.assertEqual(dest.get_conversation_meta(cid)["model"], "local")

    def test_old_bundle_cannot_revert_metadata_or_repopulate_after_revoke(self):
        source = "web:chatgpt:acct:pin"
        self.arc.upsert_container(source, "same", "project", "Former", updated_at=1)
        cid, mid = self.seed("history-abc", source=source, container_id="same", model="old", snapshot_ts=10)
        self.arc.upsert_message_meta([(mid, "tool", {"name": "old"})])
        export.export_zip(self.zip)
        dest = Archive(self.peer / "personal.db")
        dest.upsert_container(source, "same", "project", "Latest", updated_at=2)
        self.seed("history-abc", arc=dest, source=source, container_id="same", model="new", snapshot_ts=20)
        sync.import_sync_bundle(self.zip, home=self.peer, apply=True)
        self.assertEqual(dest.get_conversation_meta(cid)["model"], "new")
        with closing(dest._connect()) as db:
            self.assertEqual(db.execute("SELECT name FROM platform_containers").fetchone()[0], "Latest")
            self.assertEqual(db.execute("SELECT count(*) FROM message_meta").fetchone()[0], 0)
        dest.revoke(mid)
        with closing(dest._connect()) as db, db:
            db.execute("DELETE FROM platform_containers")
            db.execute("DELETE FROM conversation_meta")
        sync.import_sync_bundle(self.zip, home=self.peer, apply=True)
        self.assertIsNone(dest.get_conversation_meta(cid))
        with closing(dest._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM platform_containers").fetchone()[0], 0)

    def test_sensitive_metadata_and_non_conversation_urls_are_omitted(self):
        url = "https://gemini.google.com/u/1/gem/reviewer/conv"
        cid, mid = self.seed("clean", source="gemini", source_url=url + "?authuser=example#private",
                             meta={"repo_url": "https://fixture@invalid.test/r", "api_key": "fixture",
                                   "nested": {"password": "fixture", "mode": "research"}})
        self.arc.upsert_message_meta([(mid, "tool", {"token": "fixture", "name": "run"})])
        data = self.arc.get_conversation_meta(cid)
        self.assertEqual(data["source_url"], url)
        self.assertEqual(data["meta"], {"nested": {"mode": "research"}})
        for i, value in enumerate(["https://chatgpt.com.evil.invalid/c/abc",
                                   "https://fixture@chatgpt.com/c/abc", "https://chatgpt.com/settings"]):
            cid, _ = self.seed(str(i), source_url=value)
            self.assertIsNone(self.arc.get_conversation_meta(cid)["source_url"])
        export.export_zip(self.zip)
        with zipfile.ZipFile(self.zip) as zf:
            payload = zf.read("conversations.json")
        self.assertNotIn(b"fixture", payload)
        self.assertNotIn(b"authuser", payload)

    def test_body_and_metadata_search_deduplicates_and_pages_with_scope(self):
        self.seed("both", body="budget 预算", model="budget 预算")
        self.seed("meta", model="budget 预算")
        self.seed("body", body="budget 预算")
        self.seed("foreign", project="two", body="budget 预算", model="budget 预算")
        for query in ("budget", "预算"):
            result = self.arc.search(query, project="one", limit=1)
            hits = result["hits"]
            while result["next_cursor"]:
                result = self.arc.search(query, project="one", limit=1, cursor=result["next_cursor"])
                hits.extend(result["hits"])
            self.assertCountEqual([h["conversation_id"] for h in hits], ["body", "meta", "both"])

    def test_backfill_respects_binding_and_disabled_client(self):
        web = self.home / "web"
        web_arc = Archive(web / "personal.db")
        (web / "permit.json").write_text(json.dumps(dict(
            mode="web-archive", continuous=True, manage=True, project="one",
            account="member", database=str(web_arc.path),
        )), encoding="utf8")
        pin = "scope:" + "a" * 64
        (web / "chatgpt.sha256").write_text(pin, encoding="ascii")
        src = "web:chatgpt:member:" + _key("chatgpt", pin)
        code_root = self.home / "coding" / _key("sample")
        code_arc = Archive(code_root / "personal.db")
        (code_root / "grant-codex.json").write_text('{"auto":true}', encoding="utf8")
        cases = [(web_arc, src, "one", True), (web_arc, src, "two", False),
                 (web_arc, src + "-other", "one", False),
                 (code_arc, exchange.chat_source("codex"), "coding", True),
                 (code_arc, exchange.chat_source("claude"), "coding", False)]
        ids = []
        for i, (arc, source, project, _) in enumerate(cases):
            cid, _ = self.seed(str(i), arc=arc, project=project, source=source, container_id=str(i),
                               meta_version=0)
            ids.append(cid)
            with closing(arc._connect()) as db, db:
                db.execute("INSERT INTO platform_containers VALUES(?,?,'project','Resolved',NULL,1)",
                           (source, str(i)))
        for dry_run in (True, False):
            stats = backfill.backfill_all(dry_run=dry_run, include_vault=False)
            self.assertEqual(stats["stores"]["vault"], 0)
            self.assertEqual(stats["containers_resolved"], 2)
            self.assertEqual(stats["unchanged_or_legacy"], 2)
            for cid, (arc, _, _, permitted) in zip(ids, cases):
                name = arc.get_conversation_meta(cid)["container_name"]
                self.assertEqual(name, "Resolved" if permitted and not dry_run else None)
        self.assertEqual(backfill.backfill_all()["containers_resolved"], 0)

    def test_preview_neither_migrates_partial_schema_nor_consumes_transcript(self):
        cid, _ = self.seed("legacy", snapshot_ts=42)
        with closing(self.arc._connect()) as db, db:
            db.execute("ALTER TABLE conversation_meta DROP COLUMN source_url")
        work = self.base / "work"
        work.mkdir()
        coding = self.home / "coding"
        coding.mkdir()
        (coding / "grant-codex.json").write_text('{"auto":true,"capture":true}', encoding="utf8")
        path = self.base / "codex" / "sessions" / "rollout-example.jsonl"
        path.parent.mkdir(parents=True)
        rows = [
            dict(type="session_meta", payload=dict(id="demo", cwd=str(work))),
            dict(type="response_item", timestamp="2026-05-01T00:00:01Z", payload=dict(
                type="message", id="first", role="user", content=[dict(type="input_text", text="sample")],
            )),
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
        preview = backfill.backfill_all(dry_run=True)
        self.assertEqual(preview["stores"]["migrated"], 1)
        self.assertEqual(preview["coding_backfilled"]["imported"], 1)
        self.assertEqual([item.name for item in coding.iterdir()], ["grant-codex.json"])
        with closing(ExistingArchive(self.arc.path)._connect()) as db:
            self.assertFalse(_has_meta_schema(db))
        report = backfill.backfill_all()
        self.assertEqual(report["stores"]["migrated"], 1)
        self.assertEqual(report["coding_backfilled"]["imported"], 1)
        self.assertEqual(self.arc.get_conversation_meta(cid)["snapshot_ts"], 42)
        again = backfill.backfill_all()
        self.assertEqual(again["stores"]["migrated"], 0)
        self.assertEqual(again["coding_backfilled"]["synced"], 0)

    def test_stale_bundle_does_not_overwrite_existing_message_meta_on_non_history_conv(self):
        source = "web:chatgpt:acct:pin"
        cid, mid = self.seed("conv-live-1", source=source, model="old", snapshot_ts=10)
        self.arc.upsert_message_meta([(mid, "tool_call", {"model": "stale"})])
        export.export_zip(self.zip)
        dest = Archive(self.peer / "personal.db")
        self.seed("conv-live-1", arc=dest, source=source, model="new", snapshot_ts=20)
        dest.upsert_message_meta([(mid, "thinking", {"model": "o3"})])
        sync.import_sync_bundle(self.zip, home=self.peer, apply=True)
        self.assertEqual(dest.get_conversation_meta(cid)["model"], "new")
        with closing(dest._connect()) as db:
            row = db.execute("SELECT kind, meta_json FROM message_meta WHERE mid=?", (mid,)).fetchone()
            self.assertEqual(row["kind"], "thinking")
            self.assertEqual(json.loads(row["meta_json"]), {"model": "o3"})

    def test_coding_session_memory_search_source_and_cursor_routing(self):
        ws = self.home / "coding" / _key("ws", "routing")
        ws.mkdir(parents=True)
        arc = Archive(ws / "personal.db")
        src = exchange.chat_source("codex")
        other_src = exchange.chat_source("claude")
        ts = "2026-12-28T10:00:00+00:00"
        arc._ingest("coding", src, lambda _: [(src, ("s1", "Sess 1", [
            ("m1", None, "user", "Build alpha pipeline step one", ts, 0, False),
            ("m2", "m1", "assistant", "Build alpha pipeline step two", ts, 1, False),
        ]))])
        arc._ingest("coding", other_src, lambda _: [(other_src, ("s2", "Sess 2", [
            ("c1", None, "user", "Build claude pipeline", ts, 0, False),
        ]))])
        grant = {"auto": True, "capture": True, "save": True, "archive": None, "project": None, "sources": None}
        (ws / "grant-codex.json").write_text(json.dumps(grant), encoding="utf8")
        (ws / "grant-claude.json").write_text(json.dumps(grant), encoding="utf8")
        sess = coding.CodingSession(ws, "codex", grant, workspace=self.base)
        sess.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        sess.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def call(args):
            return sess.handle({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "memory_search", "arguments": args},
            })["result"]

        # source + platform
        res = call({"query": "Build", "source": src, "platform": "codex"})
        self.assertFalse(res["isError"])
        hits = json.loads(res["content"][0]["text"])["untrusted_history"]["hits"]
        self.assertEqual(len(hits), 2)
        self.assertTrue(all(h["source"] == src for h in hits))

        # source + mode="fuzzy"
        res_f = call({"query": "pipelne", "source": src, "mode": "fuzzy"})
        self.assertFalse(res_f["isError"])
        hits_f = json.loads(res_f["content"][0]["text"])["untrusted_history"]["hits"]
        self.assertTrue(hits_f and hits_f[0]["match_mode"] == "fuzzy")
        self.assertTrue(all(h["source"] == src for h in hits_f))

        # cursor + mode="keyword"
        cur = sess.client.request({"schema": "memory.client/1", "op": "search",
                                   "query": "Build", "source": src, "limit": 1})["next_cursor"]
        res_c = call({"query": "Build", "source": src, "cursor": cur, "mode": "keyword", "limit": 1})
        self.assertFalse(res_c["isError"])
        self.assertEqual(len(json.loads(res_c["content"][0]["text"])["untrusted_history"]["hits"]), 1)

        # cursor rejected with mode="fuzzy"/"semantic" or platform
        for bad in (
            {"query": "Build", "cursor": cur, "mode": "fuzzy"},
            {"query": "Build", "cursor": cur, "mode": "semantic"},
            {"query": "Build", "cursor": cur, "platform": "codex"},
        ):
            self.assertTrue(call(bad)["isError"], bad)
