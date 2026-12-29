"""Two synthetic machines. Never bind a browser or read a user's real archive."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from memory import exchange, export, history, sync
from memory.archive import Archive, _key
from tests.test_web_archive import ORIGIN
from tools.web_archive.host import Permit
from tools.web_archive.manager import manage
from tools.web_archive.prepare import prepare


class TransferRegressions(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(self.temp).resolve()
        self.bundle = self.base / "transfer.zip"
        self.shared = self.base / "shared"
        self.a = self.device("a")
        self.b = self.device("b")
        self.enterContext(self.use(self.a))

    def device(self, name, account="a"):
        home = self.base / name
        web = home / "web"
        prepare(web, "a" * 32, "home", "personal", continuous=True, manage=True,
                gemini_email=account + "@example.invalid")
        (web / "chatgpt.sha256").write_text("scope:" + account * 64, encoding="ascii")
        (home / "coding").mkdir()
        (home / "coding/grant-codex.json").write_text('{"auto":true}', encoding="utf8")
        return Permit(web / "permit.json", ORIGIN)

    @staticmethod
    def use(permit):
        return patch.dict(os.environ, MEMORY_HOME=str(permit.path.parent.parent),
                          MEMORY_WEB_HOME=str(permit.path.parent))

    @staticmethod
    def write(dbpath, source, body, *, project="personal", external="session", node="turn", auto=False):
        arc = Archive(dbpath)
        rows = [(node, None, "user", body, None, 0, False)]
        arc._ingest(project, source, lambda _: [(source, (external, "topic", rows))],
                    append=True, auto_profile=auto)
        return _key(_key(source, external), node)

    def code(self, key, body, *, label="repo", group="default"):
        root = exchange.home() / "coding" / _key(key)
        root.mkdir(exist_ok=True)
        (root / "workspace-name").write_text(label, encoding="utf8")
        (root / "sharing-group").write_text(group, encoding="utf8")
        path = root / "personal.db"
        mid = self.write(path, exchange.chat_source("codex"), body, project="coding")
        return Archive(path), mid

    @staticmethod
    def coding_bodies():
        return sorted(hit["text"] for root in exchange.projects("default")
                      for hit in Archive(root / "personal.db").search(project="coding")["hits"])

    def test_never_assign_foreign_or_unbound_web_history_to_current_account_or_codex(self):
        self.write(self.a.database, self.a.web_source("chatgpt"), "owner_854")
        self.write(self.a.database, self.a.web_source("gemini"), "Please reply in English.", auto=True)
        export.export_zip(self.bundle, permit=self.a)
        other = self.device("third", "c")
        with self.use(other):
            for apply in (False, True):
                result = sync.import_sync_bundle(self.bundle, permit=other, apply=apply)
                self.assertEqual((result["imported"], result["skipped"]), (0, 2))
            self.assertFalse(Archive(other.database).list_profile("personal"))
        offline = self.base / "cli"
        with patch.dict(os.environ, MEMORY_HOME=str(offline), MEMORY_WEB_HOME=str(offline / "none")):
            result = sync.import_sync_bundle(self.bundle, home=offline, apply=True)
            self.assertEqual(result["imported"], 0)
            self.assertFalse(list(offline.glob("coding/*/grant-*.json")))

    def test_export_excludes_legacy_web_data_and_respects_alternate_home(self):
        self.write(self.a.database, "web:chatgpt:home", "before_binding_456")
        self.write(self.a.database, self.a.web_source("chatgpt"), "after_binding_789")
        export.export_zip(self.bundle, permit=self.a)
        with ZipFile(self.bundle) as zf:
            self.assertNotIn(b"before_binding_456", zf.read("conversations.json"))
        result = export.export_zip(self.bundle, home=self.base / "unrelated")
        self.assertEqual(result["counts"]["messages"], 0)

    def test_notes_keep_their_identity_outside_the_exported_chat_branch(self):
        mid = self.write(self.a.database, self.a.web_source("chatgpt"), "Meet at the east entrance.")
        def request(permit, action, **kw):
            return manage(permit, dict(op="manage", action=action, **kw))
        row, = request(self.a, "history", site="chatgpt", query="", before=0)["entries"]
        ids = []
        for text in ("North entrance", "West entrance"):
            note = request(self.a, "correct", id=row["id"], text=text, anchor=mid)
            ids.append(note["correction"]["id"])
        export.export_zip(self.bundle, permit=self.a)
        with ZipFile(self.bundle) as zf:
            conv, = json.loads(zf.read("conversations.json"))
            self.assertEqual(len(conv["mapping"]), 1)
            self.assertEqual([e["id"] for e in conv["messages"] if e.get("local_note")], ids)
        with self.use(self.b):
            for _ in range(2):
                sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            thread = request(self.b, "thread", id=row["id"], after=0)["entries"]
            self.assertEqual([x["id"] for x in thread], [mid, *ids])
            self.assertEqual([x.get("anchor") for x in thread[1:]], [mid, mid])
        request(self.a, "revoke", id=ids[0])
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            thread = request(self.b, "thread", id=row["id"], after=0)["entries"]
            self.assertEqual([x["id"] for x in thread], [mid, ids[-1]])

    def test_merge_never_creates_an_override_that_defeats_global_disconnect(self):
        self.code("first", "remember_456")
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual(self.coding_bodies(), ["remember_456"])
            (exchange.home() / "coding/grant-codex.json").unlink()
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual(list(exchange.projects("default")), [])

    def test_same_named_repos_stay_separate_even_after_last_turn_is_revoked(self):
        first, mid = self.code("first", "first_345")
        self.code("second", "second_567")
        old = self.base / "old.zip"
        export.export_zip(old, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(old, permit=self.b, apply=True)
            self.assertEqual(self.coding_bodies(), ["first_345", "second_567"])
        first.revoke(mid)
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            sync.import_sync_bundle(old, permit=self.b, apply=True)
            self.assertEqual(self.coding_bodies(), ["second_567"])

    def test_repeated_folder_sync_does_not_echo_local_history(self):
        self.code("first", "from_first_111")
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            self.code("second", "from_second_222", label="another")
            sync.sync_folder(self.shared, permit=self.b)
            sync.sync_folder(self.shared, permit=self.b)
        sync.sync_folder(self.shared, permit=self.a)
        self.assertEqual(self.coding_bodies(), ["from_first_111", "from_second_222"])

    def test_forget_survives_round_trip_and_old_zip_but_not_newer_profile(self):
        a, b = Archive(self.a.database), Archive(self.b.database)
        a.set_profile("personal", "private-label", "cyan", [])
        export.export_zip(self.bundle, permit=self.a)
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            sync.sync_folder(self.shared, permit=self.b)
            self.assertTrue(b.forget_profile("personal", "private-label")["removed"])
            report = sync.sync_folder(self.shared, permit=self.b)
            removed = self.shared / report["exported_bundle"]
            with ZipFile(removed) as zf:
                self.assertNotIn(b"private-label", zf.read("tombstones.json"))
                self.assertNotIn(b"cyan", zf.read("tombstones.json"))
        preview = sync.import_sync_bundle(removed, permit=self.a, apply=False)
        self.assertEqual(len(a.list_profile("personal")), 1)
        self.assertEqual(preview["tombstones_applied"], 1)
        sync.sync_folder(self.shared, permit=self.a)
        self.assertEqual(a.list_profile("personal"), [])
        self.assertEqual(sync.import_sync_bundle(removed, permit=self.a, apply=True)["tombstones_applied"], 0)
        with self.use(self.b):
            sync.sync_folder(self.shared, permit=self.b)
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual(b.list_profile("personal"), [])
        a.set_profile("personal", "private-label", "amber", [])
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            sync.sync_folder(self.shared, permit=self.b)
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual([p["value"] for p in b.list_profile("personal")], ["amber"])

    def test_forgotten_automatic_profile_stays_forgotten_without_deleting_source(self):
        self.write(self.a.database, self.a.web_source("gemini"), "Please reply in English.", auto=True)
        export.export_zip(self.bundle, permit=self.a)
        arc = Archive(self.a.database)
        entry, = arc.list_profile("personal")
        arc.forget_profile("personal", entry["name"])
        deletion = self.base / "forget.zip"
        export.export_zip(deletion, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(deletion, permit=self.b, apply=True)
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual(Archive(self.b.database).list_profile("personal"), [])
            self.assertEqual(len(Archive(self.b.database).search("English")["hits"]), 1)

    def test_cli_profile_only_project_forget_is_scoped(self):
        a = Archive(exchange.home() / "personal.db")
        for project in ("study", "other"):
            a.set_profile(project, "color", "blue", [])
        export.export_zip(self.bundle)
        a.forget_profile("study", "color")
        a.forget_profile("other", "color")
        filtered, all_projects = self.base / "study.zip", self.base / "all.zip"
        export.export_zip(filtered, project="study")
        export.export_zip(all_projects)
        with self.use(self.b):
            b = Archive(exchange.home() / "personal.db")
            sync.import_sync_bundle(self.bundle, apply=True)
            sync.import_sync_bundle(filtered, apply=True)
            self.assertEqual(b.list_profile("study"), [])
            self.assertEqual(len(b.list_profile("other")), 1)
            sync.import_sync_bundle(all_projects, apply=True)
            self.assertEqual(b.list_profile("other"), [])

    def test_project_export_carries_only_its_own_withdrawals_even_after_relay(self):
        path = exchange.home() / "personal.db"
        mids = {p: self.write(path, "codex", p + "_body", project=p, external=p + "_session")
                for p in ("study", "other")}
        stale = self.base / "stale.zip"
        export.export_zip(stale)
        for mid in mids.values():
            Archive(path).revoke(mid)
        export.export_zip(self.bundle, project="study")
        with ZipFile(self.bundle) as zf:
            raw = zf.read("tombstones.json")
            self.assertEqual(json.loads(raw)["ids"], [mids["study"]])
            self.assertNotIn(b"other_session", raw)
            self.assertNotIn(mids["other"].encode(), raw)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, apply=True)
            relay = self.base / "relay.zip"
            export.export_zip(relay, project="study")
            with ZipFile(relay) as zf:
                self.assertEqual(json.loads(zf.read("tombstones.json"))["ids"], [mids["study"]])
            sync.import_sync_bundle(stale, apply=True)
            b = Archive(exchange.home() / "personal.db")
            self.assertEqual([h["text"] for h in b.search()["hits"]], ["other_body"])
            export.export_zip(relay, project="other")
            with ZipFile(relay) as zf:
                self.assertEqual(json.loads(zf.read("tombstones.json"))["ids"], [])

    def test_shared_gemini_binding_does_not_authorize_another_chatgpt_withdrawal(self):
        mids = {}
        for site in ("gemini", "chatgpt"):
            source = self.a.web_source(site)
            mids[site] = self.write(self.a.database, source, site + "_sample")
            self.write(self.b.database, source, site + "_sample")
            Archive(self.a.database).revoke(mids[site])
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            self.b.pin.write_text("scope:" + "e" * 64, encoding="ascii")
            other = Permit(self.b.path, ORIGIN)
            for apply in (False, True):
                result = sync.import_sync_bundle(self.bundle, permit=other, apply=apply)
                self.assertGreater(result["tombstones_deferred"], 0)
            b = Archive(self.b.database)
            self.assertEqual([h["text"] for h in b.search()["hits"]], ["chatgpt_sample"])
            self.b.pin.write_text("scope:" + "a" * 64, encoding="ascii")
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual(b.search()["hits"], [])
            self.b.pin.write_text("scope:" + "e" * 64, encoding="ascii")
            export.export_zip(self.bundle, permit=other)
            with ZipFile(self.bundle) as zf:
                raw = zf.read("tombstones.json")
                self.assertNotIn(mids["chatgpt"].encode(), raw)
                self.assertNotIn(self.a.web_source("chatgpt").encode(), raw)

    def test_legacy_unscoped_withdrawals_stay_in_full_transfers_and_prevent_restore(self):
        path = exchange.home() / "personal.db"
        mid = self.write(path, "codex", "old_579", project="study")
        stale = self.base / "stale.zip"
        export.export_zip(stale)
        arc = Archive(path)
        arc.revoke(mid)
        with closing(arc._connect()) as db, db:
            db.execute("ALTER TABLE tombstones DROP COLUMN source")
            db.execute("ALTER TABLE tombstones DROP COLUMN project")
            db.execute("ALTER TABLE revoked_turns DROP COLUMN project")
        export.export_zip(self.bundle, project="study")
        with ZipFile(self.bundle) as zf:
            self.assertNotIn(mid.encode(), zf.read("tombstones.json"))
        export.export_zip(self.bundle)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, apply=True)
            sync.import_sync_bundle(stale, apply=True)
            self.assertFalse(Archive(exchange.home() / "personal.db").search()["hits"])
        self.write(path, "codex", "old_579", project="study", node="alternate")
        self.assertFalse(arc.search()["hits"])

    def test_since_excludes_undated_conversation_and_its_automatic_profile(self):
        self.write(self.a.database, self.a.web_source("gemini"), "Please reply in English.", auto=True)
        result = export.export_zip(self.bundle, permit=self.a, since="2024-01-01T00:00:00Z")
        self.assertEqual((result["counts"]["messages"], result["counts"]["profile_entries"]), (0, 0))
        with ZipFile(self.bundle) as zf:
            self.assertNotIn(b"English", b"".join(zf.read(name) for name in zf.namelist()))

    def test_disabled_coding_source_during_export_preserves_last_backup(self):
        arc, _ = self.code("work", "revoked_during_export")
        self.bundle.write_bytes(b"previous")
        collect = export._collect_store
        def disconnect(*args, **kwargs):
            result = collect(*args, **kwargs)
            if args[0] == arc.path:
                (exchange.home() / "coding/grant-codex.json").unlink()
            return result
        with patch.object(export, "_collect_store", side_effect=disconnect):
            with self.assertRaises(ValueError):
                export.export_zip(self.bundle, permit=self.a)
        self.assertEqual(self.bundle.read_bytes(), b"previous")

    def test_revoke_only_snapshot_retried_after_web_account_returns(self):
        mid = self.write(self.a.database, self.a.web_source("chatgpt"), "withdraw_556")
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            sync.sync_folder(self.shared, permit=self.b)
        Archive(self.a.database).revoke(mid)
        sender = sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            # The previous client cached only file bytes, even when it could not
            # apply the deletion. Upgrades must not trust that stale receipt.
            name = sender["exported_bundle"]
            old = {name: sha256((self.shared / name).read_bytes()).hexdigest()}
            (exchange.home() / "sync-state.json").write_text(json.dumps(old), encoding="utf8")
            saved = self.b.path.read_bytes()
            self.b.path.write_text(json.dumps(dict(self.b.policy, gemini_digest="e" * 64)), encoding="utf8")
            self.b.pin.write_text("scope:" + "e" * 64, encoding="ascii")
            other = Permit(self.b.path, ORIGIN)
            blocked = sync.sync_folder(self.shared, permit=other)
            self.assertGreater(blocked["merged"]["tombstones_deferred"], 0)
            self.assertTrue(Archive(self.b.database).search("withdraw_556")["hits"])
            self.b.path.write_bytes(saved)
            self.b.pin.write_text("scope:" + "a" * 64, encoding="ascii")
            report = sync.sync_folder(self.shared, permit=self.b)
            self.assertFalse(Archive(self.b.database).search("withdraw_556")["hits"])
            with ZipFile(self.shared / report["exported_bundle"]) as zf:
                self.assertNotIn(b"withdraw_556", zf.read("conversations.json"))

    def test_pre_upgrade_preview_and_import_preserve_newer_independent_edit(self):
        a, b = Archive(self.a.database), Archive(self.b.database)
        a.set_profile("personal", "language", "Chinese", [])
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            with closing(b._connect()) as db, db:
                db.execute("DROP TABLE profile_tombstones")
            self.assertEqual(sync.import_sync_bundle(self.bundle, permit=self.b)["profiles_added"], 1)
            with closing(b._connect()) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='profile_tombstones'").fetchone())
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            b.set_profile("personal", "language", "English", [])
        a.forget_profile("personal", "language")
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual([p["value"] for p in b.list_profile("personal")], ["English"])

    def test_manual_deletion_is_not_applied_to_a_different_web_binding(self):
        a, b = Archive(self.a.database), Archive(self.b.database)
        b.set_profile("personal", "label", "unrelated", [])
        a.set_profile("personal", "label", "forget on A", [])
        a.forget_profile("personal", "label")
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            self.b.pin.write_text("scope:" + "f" * 64, encoding="ascii")
            other = Permit(self.b.path, ORIGIN)
            result = sync.import_sync_bundle(self.bundle, permit=other, apply=True)
            self.assertEqual(result["tombstones_deferred"], 1)
            self.assertEqual([p["value"] for p in b.list_profile("personal")], ["unrelated"])

    def test_auto_profile_and_original_are_removed_on_remote_revoke(self):
        mid = self.write(self.a.database, self.a.web_source("gemini"), "Please reply in English.", auto=True)
        arc = Archive(self.a.database)
        with closing(arc._connect()) as db, db:
            db.execute("INSERT INTO web_blobs VALUES ('abcd',?)", (b"sample",))
            db.execute("INSERT INTO web_originals VALUES (?,?,?,?)", (mid, "readme.txt", "text/plain", "abcd"))
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            res = sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual(res["originals"], 1)
            self.assertTrue(Archive(self.b.database).list_profile("personal")[0]["automatic"])
        arc.revoke(mid)
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            remote = Archive(self.b.database)
            self.assertFalse(remote.list_profile("personal"))
            with closing(remote._connect()) as db:
                for table in ("web_blobs", "web_originals", "messages", "messages_fts"):
                    self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)

    def test_bad_timestamp_rejected_before_any_write(self):
        self.write(self.a.database, self.a.web_source("chatgpt"), "sample_997")
        Archive(self.a.database).set_profile("personal", "style", "concise", [])
        export.export_zip(self.bundle, permit=self.a)
        broken = self.base / "broken.zip"
        with ZipFile(self.bundle) as src, ZipFile(broken, "w") as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == "conversations.json":
                    docs = json.loads(data)
                    docs[0]["messages"][0]["timestamp"] = "invalid"
                    data = json.dumps(docs)
                dst.writestr(name, data)
        with self.use(self.b):
            with self.assertRaises(ValueError):
                sync.import_sync_bundle(broken, permit=self.b, apply=True)
            self.assertFalse(Archive(self.b.database).list_profile("personal"))

    def test_cli_project_stays_in_its_archive_instead_of_codex(self):
        self.write(exchange.home() / "personal.db", "chatgpt:reader", "research_532", project="study")
        export.export_zip(self.bundle, home=exchange.home(), project="study")
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, home=exchange.home(), apply=True)
            arc = Archive(exchange.home() / "personal.db")
            self.assertEqual(len(arc.search("research_532", project="study")["hits"]), 1)
            self.assertFalse(self.coding_bodies())

    def test_remote_revocation_reaches_an_existing_replica_while_client_is_off(self):
        arc, mid = self.code("first", "temporary_821")
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            sync.sync_folder(self.shared, permit=self.b)
            grant = exchange.home() / "coding/grant-codex.json"
            grant.unlink()
        arc.revoke(mid)
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            sync.sync_folder(self.shared, permit=self.b)
            grant.write_text('{"auto":true}', encoding="utf8")
            self.assertEqual(self.coding_bodies(), [])

    def test_incoming_revocation_is_not_republished_in_own_folder_snapshot(self):
        arc, mid = self.code("first", "withdrawn_459")
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            sync.sync_folder(self.shared, permit=self.b)
        arc.revoke(mid)
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            report = sync.sync_folder(self.shared, permit=self.b)
            self.assertEqual(self.coding_bodies(), [])
            with ZipFile(self.shared / report["exported_bundle"]) as zf:
                self.assertNotIn(b"withdrawn_459", zf.read("conversations.json"))

    def test_newer_edit_and_revision_history_survive_old_snapshot(self):
        source = self.a.web_source("chatgpt")
        mid = self.write(self.a.database, source, "obsolete_930")
        old = self.base / "old.zip"
        export.export_zip(old, permit=self.a)
        self.write(self.a.database, source, "current_876")
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            sync.import_sync_bundle(old, permit=self.b, apply=True)
            with closing(Archive(self.b.database)._connect()) as db:
                self.assertEqual(db.execute("SELECT body FROM messages WHERE id=?", (mid,)).fetchone()[0],
                                 "current_876")
                self.assertEqual([r[0] for r in db.execute("SELECT body FROM message_revisions WHERE mid=?", (mid,))],
                                 ["obsolete_930"])

    def test_hidden_copy_is_not_transferred_as_a_previous_revision(self):
        source = self.a.web_source("chatgpt")
        arc = Archive(self.a.database)
        rows = [("turn", None, "user", "hidden_copy_987", None, 0, True)]
        arc._ingest("personal", source, lambda _: [(source, ("session", "topic", rows))])
        self.write(self.a.database, source, "visible_edit")
        export.export_zip(self.bundle, permit=self.a)
        with ZipFile(self.bundle) as zf:
            self.assertNotIn(b"hidden_copy_987", zf.read("conversations.json"))

    def test_revoke_alternate_node_removes_and_blocks_stale_revision(self):
        source = self.a.web_source("chatgpt")
        mid = self.write(self.a.database, source, "old_private_678")
        self.write(self.b.database, source, "old_private_678", node="alternate")
        self.write(self.b.database, source, "allowed_edit", node="alternate")
        stale = self.base / "stale.zip"
        with self.use(self.b):
            export.export_zip(stale, permit=self.b)
        Archive(self.a.database).revoke(mid)
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            for bundle in (self.bundle, stale):
                sync.import_sync_bundle(bundle, permit=self.b, apply=True)
                with closing(Archive(self.b.database)._connect()) as db:
                    self.assertIsNone(db.execute("SELECT 1 FROM message_revisions").fetchone())
                    self.assertEqual(db.execute("SELECT body FROM messages").fetchone()[0], "allowed_edit")

    def test_no_cross_group_fallback_and_failed_backup_preserves_previous_zip(self):
        self.code("private", "private_555", group="private")
        self.code("another", "another_777", group="custom")
        self.code("allowed", "public_999")
        res = export.export_zip(self.bundle, permit=self.a)
        self.assertEqual(res["counts"]["messages"], 1)
        previous = self.bundle.read_bytes()
        with patch.object(export, "_collect_store", side_effect=sqlite3.DatabaseError("offline")):
            with self.assertRaises(sqlite3.DatabaseError):
                export.export_zip(self.bundle, permit=self.a)
        self.assertEqual(self.bundle.read_bytes(), previous)
        with self.use(self.b):
            (self.b.path.parent / "sharing-group").write_text("custom", encoding="ascii")
            res = sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            self.assertEqual((res["imported"], res["skipped"]), (0, 1))
            self.assertFalse(self.coding_bodies())

    def test_disabled_source_recovers_when_granted_without_adding_to_user_grants(self):
        self.code("client", "choice_744")
        sync.sync_folder(self.shared, permit=self.a)
        with self.use(self.b):
            grant = exchange.home() / "coding/grant-codex.json"
            grant.unlink()
            report = sync.sync_folder(self.shared, permit=self.b)
            self.assertEqual(report["merged"]["skipped"], 1)
            self.assertFalse(list(exchange.home().glob("coding/*/personal.db")))
            grant.write_text('{"auto":true}', encoding="utf8")
            report = sync.sync_folder(self.shared, permit=self.b)
            self.assertEqual(report["merged"]["imported"], 1)
            self.assertEqual(self.coding_bodies(), ["choice_744"])
            self.assertFalse(list(exchange.home().glob("coding/*/grant-*.json")))

    def test_changed_chatgpt_branch_replaces_stale_answer_and_older_bundle_cannot_undo_it(self):
        def snapshot(leaf, stamp, dest):
            def node(role, text, parent=None):
                msg = dict(author=dict(role=role), content=dict(parts=[text]), update_time=stamp)
                return dict(parent=parent, message=msg)
            chat = dict(id="fork", current_node=leaf, update_time=stamp,
                        mapping=dict(q=node("user", "branch_test"),
                                     a=node("assistant", "former_621", "q"),
                                     b=node("assistant", "latest_423", "q")))
            source = self.base / "export.json"
            source.write_text(json.dumps([chat]), encoding="utf8")
            history.run("chatgpt", [source], apply=True)
            export.export_zip(dest, permit=self.a)
        old = self.base / "old.zip"
        snapshot("a", 1010, old)
        snapshot("b", 1020, self.bundle)
        with self.use(self.b):
            for file in (old, self.bundle, old):
                sync.import_sync_bundle(file, permit=self.b, apply=True)
            with closing(Archive(self.b.database)._connect()) as db:
                rows = db.execute("SELECT body FROM messages WHERE active=1 ORDER BY pos")
                self.assertEqual([r[0] for r in rows], ["branch_test", "latest_423"])

    def test_web_formula_content_survives_transfer_and_is_removed_on_revoke(self):
        mid = self.write(self.a.database, self.a.web_source("chatgpt"), "formula_128")
        content = [{"tag": "tex", "children": ["x^2"]}]
        with closing(Archive(self.a.database)._connect()) as db, db:
            db.execute("INSERT INTO web_rich VALUES (?,?)", (mid, json.dumps(content)))
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            with closing(Archive(self.b.database)._connect()) as db:
                rows = db.execute("SELECT content FROM web_rich WHERE mid=?", (mid,))
                self.assertEqual([json.loads(row[0]) for row in rows], [content])
        Archive(self.a.database).revoke(mid)
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            with closing(Archive(self.b.database)._connect()) as db:
                self.assertFalse(db.execute("SELECT 1 FROM web_rich").fetchone())

    def test_revoked_turn_already_saved_under_a_different_node_is_withdrawn(self):
        source = self.a.web_source("chatgpt")
        mid = self.write(self.a.database, source, "withdraw_211", external="same-session")
        self.write(self.b.database, source, "withdraw_211", external="same-session", node="alternate")
        self.write(self.b.database, source, "withdraw_211", external="other-session", node="alternate")
        Archive(self.a.database).revoke(mid)
        export.export_zip(self.bundle, permit=self.a)
        with self.use(self.b):
            sync.import_sync_bundle(self.bundle, permit=self.b, apply=True)
            hits = Archive(self.b.database).search("withdraw_211")["hits"]
            self.assertEqual([h["conversation_id"] for h in hits], ["other-session"])

    def test_older_zip_accepts_only_web_records_with_matching_provenance(self):
        self.write(self.a.database, self.a.web_source("chatgpt"), "allowed_189")
        export.export_zip(self.bundle, permit=self.a)
        old = self.base / "legacy.zip"
        with ZipFile(self.bundle) as src, ZipFile(old, "w") as dst:
            manifest = json.loads(src.read("manifest.json"))
            for key in ("web_bindings", "sharing_group"):
                manifest.pop(key)
            conv, = json.loads(src.read("conversations.json"))
            for key in ("store", "project"):
                conv.pop(key)
            items = [conv, dict(conv, id="unbound", source="web:chatgpt:home"),
                     dict(conv, id="unknown", platform="unsupported")]
            manifest["counts"].update(conversations=3, messages=3)
            dst.writestr("manifest.json", json.dumps(manifest))
            dst.writestr("conversations.json", json.dumps(items))
        with self.use(self.b):
            result = sync.import_sync_bundle(old, permit=self.b, apply=True)
            self.assertEqual((result["imported"], result["skipped"]), (1, 2))
            self.assertFalse(self.coding_bodies())

    def test_missing_referenced_attachment_is_a_bad_bundle_not_a_successful_import(self):
        mid = self.write(self.a.database, self.a.web_source("gemini"), "attachment_343")
        with closing(Archive(self.a.database)._connect()) as db, db:
            db.execute("INSERT INTO web_blobs VALUES ('1234',?)", (b"file body",))
            db.execute("INSERT INTO web_originals VALUES (?,?,?,?)", (mid, "note.txt", "text/plain", "1234"))
        export.export_zip(self.bundle, permit=self.a)
        broken = self.base / "broken.zip"
        with ZipFile(self.bundle) as src, ZipFile(broken, "w") as dst:
            for name in src.namelist():
                if not name.startswith("originals/"):
                    dst.writestr(name, src.read(name))
        with self.use(self.b):
            for apply in (False, True):
                with self.assertRaises(ValueError):
                    sync.import_sync_bundle(broken, permit=self.b, apply=apply)
            self.assertEqual(Archive(self.b.database).search("attachment_343")["hits"], [])
