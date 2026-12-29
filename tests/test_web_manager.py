"""Project-scoped local management through the actual native message protocol."""
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest

from memory.archive import Archive
from tests.test_web_archive import frame, snapshot, ORIGIN, GPT, GEMINI
from tools.web_archive.host import Permit, serve, Writer


class WebManager(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.path = root / "permit.json"
        self.archive = Archive(root / "personal.db")
        self.policy = dict(mode="web-archive", origin=ORIGIN, continuous=True,
                           account="fixture", project="demo", database=str(self.archive.path),
                           manage=True, auto_profile=True, gemini_digest="a"*64)
        self.grant()

    def grant(self, **updates):
        self.path.write_text(json.dumps(self.policy | updates), encoding="utf8")

    def request(self, action, **options):
        output = BytesIO()
        serve(self.path, ORIGIN, BytesIO(frame(dict(op="manage", action=action, **options))), output)
        self.assertLess(len(output.getvalue()), 1024 * 1024)
        return json.loads(output.getvalue()[4:])

    def capture(self, url, *texts):
        digest = self.policy["gemini_digest"] if url == GEMINI else None
        writer = Writer(self.path, ORIGIN, url, continuous=True, gemini_digest=digest)
        writer.capture(snapshot(*texts, url=url))

    def test_correction_does_not_impersonate_or_block_native_conversations(self):
        for url, site in ((GPT, "chatgpt"), (GEMINI, "gemini")):
            with self.subTest(site=site):
                turns = ["银杉合唱团排练定在周二晚七点。", "三楼集合。"]
                self.capture(url, *turns)
                before, = self.request("history", site=site, query="", before=0)["entries"]
                cid = before["id"]
                correction = self.request("correct", id=cid, text="银杉合唱团排练改为周五晚八点半。")["correction"]
                after, = self.request("history", site=site, query="周五", before=0)["entries"]
                self.assertEqual((after["chat_at"], after["count"]), (before["chat_at"], 2))
                self.assertEqual((after["match"], after["notes"]), (correction["id"], 1))
                self.capture(url, *turns)
                for question, answer in [("怎么去？", "从北门走。"), ("带什么？", "带诗集。")]:
                    turns += [question, answer]
                    self.capture(url, *turns)
                records = self.request("thread", id=cid, after=0)["entries"]
                self.assertEqual([m["text"] for m in records if not m.get("local_note")], turns)
                note, = [m for m in records if m.get("local_note")]
                self.assertEqual(note["role"], "user")
                self.assertEqual(note["text"], correction["text"])
                self.assertEqual(self.request("revoke", id=note["id"])["status"], "managed")
                self.assertFalse(self.request("history", site=site, query="周五", before=0)["entries"])
                self.capture(url, *turns)
                self.assertEqual(len(self.request("thread", id=cid, after=0)["entries"]), 6)

    def test_project_picker_scopes_identical_names_and_ids_to_one_source(self):
        # A Gemini Gem and a ChatGPT project can share both a name and a raw id.
        cid = "g-p-rooms"
        for url, words, kind in [
            (f"https://chatgpt.com/g/{cid}/c/first", "maple", "chatgpt_project"),
            (f"https://gemini.google.com/gem/{cid}/second", "cedar", "gemini_gem"),
            ("https://chatgpt.com/g/g-p-rooms-other/c/third", "birch", "chatgpt_project"),
        ]:
            gem = "gemini" in url
            writer = Writer(self.path, ORIGIN, url, continuous=True,
                            gemini_digest=self.policy["gemini_digest"] if gem else None)
            chat = snapshot(words, "ok", url=url)
            chat["context"] = dict(platform="gemini" if gem else "chatgpt",
                                   container_type=kind, container_id=url.split("/")[4],
                                   container_name="Rooms")
            writer.capture(chat)
        result = self.request("history", site="", query="", before=0)
        options = result["facets"]["containers"]
        self.assertEqual(len({f["id"] for f in options}), 3)
        seen = set()
        for f in options:
            entries = self.request("history", site="", query="", container=f["id"], before=0)["entries"]
            self.assertEqual(len(entries), 1)
            seen.add(entries[0]["id"])
        self.assertEqual(len(seen), 3)

    def test_correction_follows_a_specific_answer_and_invalidates_preview(self):
        turns = ["海棠展览手册封面是什么颜色？", "用灰蓝色。", "纸张要多少？", "二百张。"]
        self.capture(GPT, *turns)
        row, = self.request("history", site="chatgpt", query="灰蓝", before=0)["entries"]
        permit = Permit(self.path, ORIGIN)
        def preview():
            return permit.recall(GEMINI, "上次海棠展览手册封面是什么颜色？", automatic=True,
                                 continuous=True, gemini_digest=self.policy["gemini_digest"])
        old = preview()
        self.assertIn("灰蓝色", old["text"])
        self.assertEqual(self.request("correct", id=row["id"], anchor="a"*64, text="wrong")["status"], "stopped")
        note = self.request("correct", id=row["id"], anchor=row["match"], text="最终选了靛青色。")["correction"]
        with self.assertRaises(ValueError):
            permit.check_preview(GEMINI, self.policy["gemini_digest"], old["versions"])
        self.capture(GPT, *turns, "什么时候交？", "周三。")
        result = preview()
        self.assertIn("靛青色", result["text"])
        self.assertIn('"local_note":true', result["text"])
        self.assertNotIn("已记录更正", result["text"])
        self.request("revoke", id=note["id"])
        with self.assertRaises(ValueError):
            permit.check_preview(GEMINI, self.policy["gemini_digest"], result["versions"])
        self.assertNotIn("靛青色", preview()["text"])

    def test_legacy_manager_pair_is_separated_without_touching_a_real_ack(self):
        from uuid import uuid4
        turns = ["更正：请在西门集合。", "已记录更正。"]
        self.capture(GPT, *turns)
        row, = self.request("history", site="chatgpt", query="", before=0)["entries"]
        with closing(self.archive._connect()) as db:
            source, ext, title = db.execute("SELECT source,external_id,title FROM conversations").fetchone()
            last = db.execute("SELECT node FROM messages WHERE pos=1").fetchone()[0]
        now = "2026-04-01T12:34:00.000001+00:00"
        uid = uuid4().hex
        legacy = [(uid, last, "user", "更正：改在北门集合。", now, 2, False),
                  (uuid4().hex, uid, "assistant", "已记录更正。", now, 3, False)]
        self.archive._ingest("demo", source, lambda _: [(source, (ext, title, legacy))], append=True)
        with closing(self.archive._connect()) as db:
            db.execute("PRAGMA user_version=0")
        self.capture(GPT, *turns, "下雨呢？", "室内。")
        self.capture(GPT, *turns, "下雨呢？", "室内。")
        messages = self.request("thread", id=row["id"], after=0)["entries"]
        self.assertEqual([m["text"] for m in messages if not m.get("local_note")], turns + ["下雨呢？", "室内。"])
        self.assertEqual([m["text"] for m in messages if m.get("local_note")], [legacy[0][3]])

    def test_requires_explicit_permission_and_fixed_scope(self):
        self.grant(manage=False)
        self.assertEqual(self.request("list"), {"status": "stopped"})
        self.grant()
        self.assertEqual(self.request("list", project="other"), {"status": "stopped"})
        self.assertEqual(self.request("history", site="other", query="", before=0), {"status": "stopped"})
        self.archive.set_profile("other", "language", "private", [])
        self.assertEqual(self.request("list")["entries"], [])
        self.capture(GEMINI, "orchard", "sample")
        row, = self.request("history", site="gemini", query="Orchard", before=0)["entries"]
        turns = self.request("thread", id=row["id"], after=0)["entries"]
        self.assertEqual(turns[0]["id"], row["match"])
        self.assertEqual([t["text"] for t in turns], ["orchard", "sample"])
        self.assertEqual(self.request("thread", id=row["id"], after=-1), {"status": "stopped"})
        self.grant(project="other")
        self.assertEqual(self.request("thread", id=row["id"], after=0)["entries"], [])
        self.grant(gemini_digest="b"*64)
        self.assertEqual(self.request("history", site="", query="", before=0)["entries"], [])
        self.assertEqual(self.request("thread", id=row["id"], after=0)["entries"], [])
        self.assertEqual(self.request("revoke", id=row["match"]), {"status": "stopped"})

    def test_capture_edit_conflict_forget_and_revoke(self):
        self.capture(GPT, "我常用 Windows 11", "请叫我小明")
        data = self.request("list")
        self.assertEqual(data["sharing"], [])
        self.assertTrue(data["automatic"])
        entry, = data["entries"]
        self.assertTrue(entry["automatic"])
        self.assertEqual(entry["value"], "Windows 11")
        self.assertEqual(entry["quote"], "我常用 Windows 11")
        fields = dict(name=entry["name"], revision=entry["updated_at"], value="Linux",
                      triggers=["终端"], days=7)
        self.assertEqual(self.request("save", **fields)["status"], "managed")
        self.assertEqual(self.request("save", **fields)["status"], "stopped")
        self.capture(GEMINI, "更正，我常用 macOS", "好的")
        manual, = self.request("list")["entries"]
        self.assertEqual(manual["value"], "Linux")
        self.assertFalse(manual["automatic"])
        self.assertIsNone(manual["quote"])
        self.assertEqual(self.request("forget", name=manual["name"], revision=manual["updated_at"])["status"],
                         "managed")
        self.capture(GPT, "我常用 Windows 11", "请叫我小明", "我偏好用中文回复", "好的")
        row, = self.request("history", site="chatgpt", query="中文", before=0)["entries"]
        self.assertEqual(row["count"], 4)
        self.assertEqual(self.request("revoke", id=row["match"])["status"], "managed")
        self.assertEqual(len(self.request("thread", id=row["id"], after=0)["entries"]), 3)
        self.assertEqual(self.request("list")["entries"], [])
        self.assertEqual(self.request("history", site="", query="中文", before=0)["entries"], [])

    def test_history_pagination_and_new_profile(self):
        fields = dict(name="写作", value="先给结论", revision=None, triggers=[], days=None)
        self.assertEqual(self.request("save", **fields)["status"], "managed")
        self.assertEqual(self.request("save", **fields)["status"], "stopped")
        for n in range(24):
            self.capture(GPT + str(n), f"turn {n}", "answer")
        first = self.request("history", site="", query="DEMO", before=0)
        second = self.request("history", site="", query="DEMO", before=first["before"])
        self.assertEqual(len(first["entries"]), 20)
        self.assertEqual(second["before"], 0)
        rows = first["entries"] + second["entries"]
        self.assertTrue(all(r["count"] == 2 and r["match"] is None for r in rows))
        self.assertRegex(rows[0]["updated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual([self.request("thread", id=r["id"], after=0)["entries"][0]["text"] for r in rows],
                         [f"turn {n}" for n in reversed(range(24))])

    def test_thread_pages_and_rich_continuation(self):
        texts = [f"turn {n}" for n in range(120)]
        texts[1] = "📐中文" * 26000
        self.capture(GPT, *texts)
        row, = self.request("history", site="", query="TURN", before=0)["entries"]
        self.assertEqual(row["count"], 120)
        first = self.request("thread", id=row["id"], after=0)
        self.assertEqual(first["entries"][0]["id"], row["match"])
        self.assertIsNone(first["entries"][0]["rich"])
        tree = [{"text": "a" * 420000}]
        with closing(self.archive._connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS web_rich(mid TEXT PRIMARY KEY,content TEXT NOT NULL)")
            for entry in first["entries"]:
                db.execute("INSERT INTO web_rich VALUES (?,?)", (entry["id"], json.dumps(tree)))
        turns, after = [], 0
        for _ in range(6):
            page = self.request("thread", id=row["id"], after=after)
            for turn in page["entries"]:
                if turns and turns[-1]["id"] == turn["id"]:
                    self.assertIsNone(turn["rich"])
                    turns[-1]["text"] += turn["text"]
                else:
                    turns.append(turn)
            after = page["after"]
            if not after:
                break
        self.assertEqual(after, 0)
        self.assertEqual([t["text"] for t in turns], texts)
        self.assertEqual([t["rich"] for t in turns[:2]], [tree, tree])
        self.assertEqual([t["role"] for t in turns], ["user", "assistant"] * 60)

    def test_project_pause_toggle_through_manager_preserves_client_grants(self):
        import os
        from unittest.mock import patch
        from memory import coding, exchange
        base = self.path.parent
        work = base / "demo-project"
        work.mkdir()
        with patch.dict(os.environ, MEMORY_HOME=str(base / "vault"), MEMORY_WEB_HOME=str(base)):
            root = coding.folder(work)
            root.mkdir(parents=True, exist_ok=True)
            (root / "workspace-name").write_text("Demo Project", encoding="utf8")
            exchange.write_grant(exchange.home() / "coding" / "grant-codex.json",
                                 dict(auto=True, capture=False, revision="r1"))
            Archive(root / "personal.db")
            status = self.request("codingStatus")
            proj, = status["projects"]
            self.assertEqual((proj["id"], proj["name"], proj["paused"], proj["active_clients"]),
                             (root.name, "Demo Project", False, ["codex"]))
            paused = self.request("toggleProjectPause", workspace_id=root.name, paused=True)
            self.assertTrue(paused["projects"][0]["paused"])
            self.assertEqual(paused["projects"][0]["active_clients"], [])
            resumed = self.request("toggleProjectPause", workspace_id=root.name, paused=False)
            self.assertFalse(resumed["projects"][0]["paused"])
            self.assertEqual(resumed["projects"][0]["active_clients"], ["codex"])
            self.assertFalse(exchange.permission(root, "codex")["capture"])

    def test_project_group_isolation_version_metadata_and_sync_container_backfill(self):
        import os
        from unittest.mock import patch
        from memory import __version__, coding, exchange
        base = self.path.parent
        work = base / "secret-repo"
        work.mkdir()
        with patch.dict(os.environ, MEMORY_HOME=str(base / "vault"), MEMORY_WEB_HOME=str(base)):
            root = coding.folder(work)
            root.mkdir(parents=True, exist_ok=True)
            (root / "workspace-name").write_text("Secret Repo", encoding="utf8")
            exchange.write_grant(exchange.home() / "coding" / "grant-codex.json",
                                 dict(auto=True, capture=True, revision="r1"))
            Archive(root / "personal.db")
            exchange.set_web_group(root, "team_alpha")

            status = self.request("codingStatus")
            self.assertEqual(status["app_version"], __version__)
            self.assertTrue(status["bundled_extension_version"])
            proj, = status["projects"]
            self.assertEqual(proj["group"], "team_alpha")
            self.assertEqual(proj["resume_group"], "team_alpha")

            # Isolate to private in-app; custom resume_group stays preserved.
            isolated = self.request("setProjectGroup", workspace_id=root.name, enabled=False)
            self.assertEqual(isolated["projects"][0]["group"], "private")
            self.assertEqual(isolated["projects"][0]["resume_group"], "team_alpha")
            self.assertEqual(exchange.group(root), "private")

            # Restore back to previous custom group.
            restored = self.request("setProjectGroup", workspace_id=root.name, enabled=True)
            self.assertEqual(restored["projects"][0]["group"], "team_alpha")
            self.assertEqual(exchange.group(root), "team_alpha")

            # Invalid workspace ID is rejected by the native protocol boundary.
            self.assertEqual(
                self.request("setProjectGroup", workspace_id="not-a-hash", enabled=False)["status"],
                "stopped",
            )

            # syncHistory automatically resolves pending container names from platform_containers.
            self.capture(GPT, "Container backfill check", "ok")
            web_source = Permit(self.path, ORIGIN).web_source("chatgpt")
            with closing(self.archive._connect()) as db, db:
                cid = db.execute("SELECT cid FROM conversations LIMIT 1").fetchone()[0]
                self.archive.upsert_conversation_meta(
                    cid, source=web_source, platform="chatgpt",
                    container_id="g-p-proj99", container_type="chatgpt_project", connection=db,
                )
                self.archive.upsert_container(
                    web_source, "g-p-proj99", "chatgpt_project", "Quantum Project",
                    connection=db,
                )
                db.execute("UPDATE conversation_meta SET container_name=NULL WHERE cid=?", (cid,))
            with patch("memory.discovery.sync_authorized_history",
                       return_value=dict(imported=0, unchanged=0, skipped=0, originals=0, errors=0)):
                sync_res = self.request("syncHistory")
            self.assertEqual(sync_res["synced"]["containers_resolved"], 1)
            meta = self.archive.get_conversation_meta(cid)
            self.assertEqual(meta["container_name"], "Quantum Project")

            # Bi-directional UI language persistence through native manager protocol.
            self.assertEqual(status["ui_language"], "auto")
            self.assertEqual(self.request("setUiLanguage", language="en")["ui_language"], "en")
            self.assertEqual(self.request("codingStatus")["ui_language"], "en")
            self.assertEqual((base / "ui-language").read_text(encoding="utf8"), "en")
            self.assertEqual(self.request("setUiLanguage", language="auto")["ui_language"], "auto")
            self.assertFalse((base / "ui-language").exists())
            self.assertEqual(self.request("setUiLanguage", language="fr")["status"], "stopped")
