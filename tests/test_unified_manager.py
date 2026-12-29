import base64
from contextlib import closing
import json
import unittest

from memory import coding, coding_hooks, exchange
from memory.archive import Archive
from tests import test_history
from tools.web_archive.manager import manage


class UnifiedManager(unittest.TestCase):
    setUp = test_history.History.setUp

    def call(self, action, **fields):
        return manage(self.permit, dict(action=action, **fields))

    def page(self, site="", before=0):
        return self.call("history", site=site, query="fixture", before=before)

    def seed(self, site, index, workspace):
        if site in coding.FILES:
            archive = Archive(coding.folder(workspace) / "personal.db")
            source, project = exchange.CHAT, "coding"
        else:
            archive = Archive(self.permit.database)
            source, project = self.permit.web_source(site), self.permit.project
        entries = [("turn", None, "assistant", f"fixture {site} {index}", None, 0, False)]
        snapshot = (source, (f"{site}-{index}", "demo", entries))
        archive._ingest(project, "history:" + site, lambda _: [snapshot], append=True)
        return archive

    def test_cross_store_paging_and_filters(self):
        sites = ["gemini", "chatgpt", *coding.FILES]
        for index in range(3):
            workspace = self.base / str(index)
            workspace.mkdir()
            for site in sites:
                for i in range(2):
                    self.seed(site, index * 2 + i, workspace)
        page = self.page()
        rows = page["entries"] + self.page(before=page["before"])["entries"]
        self.assertEqual(len(set(row["id"] for row in rows)), 36)
        for site in sites:
            self.assertEqual(len(self.page(site)["entries"]), 6)
        for row in rows:
            turn, = self.call("thread", id=row["id"], after=0)["entries"]
            self.assertEqual(turn["id"], row["match"])
            self.assertIn(row["site"], turn["text"])

    def test_live_turn_and_group_isolation(self):
        root = coding.folder(self.work)
        for event, data in [("UserPromptSubmit", dict(prompt="fixture prompt")),
                            ("Stop", dict(last_assistant_message="answer"))]:
            coding_hooks.handle(root, self.work, "claude", dict(session_id="live", cwd=str(self.work),
                                                               hook_event_name=event, **data))
        row, = self.page("claude")["entries"]
        self.assertEqual(row["count"], 2)
        (root / "sharing-group").write_text("private")
        self.assertEqual(self.page()["entries"], [])
        with self.assertRaises(ValueError):
            self.call("thread", id=row["id"], after=0)

    def test_original_rechecks_client_and_revoke(self):
        self.seed("codex", 1, self.work)
        archive = self.seed("opencode", 2, self.work)
        row, = self.page("opencode")["entries"]
        mid = row["match"]
        with closing(archive._connect()) as db, db:
            db.execute("INSERT INTO web_blobs VALUES(?,?)", ("digest", b"demo"))
            db.execute("INSERT INTO web_originals VALUES(?,?,?,?)",
                       (mid.partition(":")[2], "demo.txt", "text/plain", "digest"))
        turn, = self.call("thread", id=row["id"], after=0)["entries"]
        self.assertEqual(turn["originals"][0]["name"], "demo.txt")
        request = dict(id=mid, digest="digest", offset=0)
        self.assertEqual(base64.b64decode(self.call("original", **request)["data"]), b"demo")
        grant = archive.path.parent / "grant-opencode.json"
        grant.write_text(json.dumps({"disabled": True}))
        self.assertEqual([r["site"] for r in self.page()["entries"]], ["codex"])
        with self.assertRaises(ValueError):
            self.call("original", **request)
        with self.assertRaises(ValueError):
            self.call("revoke", id=mid)
        grant.unlink()
        self.call("revoke", id=mid)
        self.assertEqual(self.page("opencode")["entries"], [])

    def test_readable_titles_real_chat_dates_and_workspace_labels(self):
        from memory import history
        from tools.web_archive import host
        from tests.test_web_archive import ORIGIN, snapshot
        sample = self.base / "march.jsonl"
        sample.write_text("\n".join(json.dumps(dict(
            type=role, cwd=str(self.work), timestamp="2025-03-18T12:00:00Z",
            sessionId="7ae30d43-192d-0001", message=dict(role=role, content=text)))
            for role, text in [("user", "海棠计划的主题色是什么？"), ("assistant", "上次选定的是灰蓝色。")]),
            encoding="utf8")
        history.run("claude", [sample], self.work, apply=True)
        row, = self.call("history", site="claude", query="", before=0)["entries"]
        self.assertEqual(row["title"], "海棠计划的主题色是什么？")
        self.assertEqual(row["chat_at"], "2025-03-18T12:00:00Z")
        self.assertEqual(row["workspace"], self.work.name)

        # Read-only pre-migration audit lists unbound ChatGPT records without modifying DB.
        self.permit.pin.unlink()
        test_history.capture_legacy_chatgpt(self.web, snapshot("legacy_audit_123", "reply"))
        (self.web / "chatgpt.sha256").write_text("scope:" + "b" * 64, encoding="ascii")
        audit = host.audit_unbound(self.web / "permit.json", ORIGIN)
        self.assertTrue(audit["chatgpt_scoped"])
        self.assertEqual(audit["unbound_conversations"], 1)
