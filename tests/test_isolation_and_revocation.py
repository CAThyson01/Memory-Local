"""Regression tests for data isolation, source consistency, revocation, and workspace scope (01-04)."""
from contextlib import closing, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import unittest

from memory import coding, coding_hooks as hooks, exchange, history
from memory.archive import Archive
from tests import test_history
from tests.test_history import GPT
from tests.test_mcp import call, request, value
from tests.test_web_archive import GEMINI, ORIGIN, frame, host, snapshot
from tools.web_archive.manager import manage


class IsolationAndRevocationTests(unittest.TestCase):
    def setUp(self):
        test_history.History.setUp(self)
        self.other = self.base / "other"
        self.other.mkdir()

    def event(self, app, work, sid, prompt):
        data = dict(cwd=str(work), session_id=sid, hook_event_name="UserPromptSubmit",
                    prompt=prompt, turn_id="t")
        if app == "antigravity":
            data.update(conversationId=sid, lastUserInput=prompt, invocationNum=0)
        return hooks.handle(coding.folder(work), work, app, data)

    def save_turn(self, work, app, sid, prompt, reply, turn_id="t"):
        hooks.handle(coding.folder(work), work, app,
                     dict(cwd=str(work), session_id=sid, hook_event_name="UserPromptSubmit",
                          prompt=prompt, turn_id=turn_id))
        hooks.handle(coding.folder(work), work, app,
                     dict(cwd=str(work), session_id=sid, hook_event_name="Stop",
                          last_assistant_message=reply, turn_id=turn_id))

    def test_01_chatgpt_pre_binding_and_account_scope_isolation(self):
        self.permit.pin.unlink()
        permit_path = self.web / "permit.json"
        test_history.capture_legacy_chatgpt(self.web, snapshot("cedar_9421", "violet_251"))

        def coding_sees(token, query):
            return token in str(hooks.context(coding.folder(self.other), "demo", query))

        self.assertFalse(coding_sees("violet_251", "cedar_9421"))

        scope_a = "scope:" + "d" * 64
        out = BytesIO()
        host.serve(permit_path, ORIGIN, BytesIO(frame(dict(
            op="scope-chatgpt", profile="a" * 64, digest=scope_a))), out)
        self.assertEqual(json.loads(out.getvalue()[4:])["status"], "binding")

        # Pre-binding ChatGPT records must NOT become eligible for cross-client or cross-site recall.
        self.assertFalse(coding_sees("violet_251", "cedar_9421"))
        bound_a = host.Permit(permit_path, ORIGIN)
        gemini_reply = bound_a.recall(GEMINI, "cedar_9421", automatic=True, continuous=True,
                                      gemini_digest=bound_a.gemini_digest)
        self.assertEqual(gemini_reply["status"], "empty")

        # Pre-binding records remain inspectable locally in the manager as unbound/local-only.
        local_list = manage(bound_a, dict(action="history", site="chatgpt", query="cedar_9421", before=0))
        self.assertEqual(len(local_list["entries"]), 1)
        self.assertTrue(local_list["entries"][0].get("local_only"))

        # New captures AFTER binding belong to scope_a and participate in authorized recall.
        host.Writer(permit_path, ORIGIN, GPT + "2", continuous=True,
                    gemini_digest=scope_a).capture(snapshot("birch_7120", "indigo_408", url=GPT + "2"))
        self.assertTrue(coding_sees("indigo_408", "birch_7120"))
        gemini_hit = bound_a.recall(GEMINI, "birch_7120", automatic=True, continuous=True,
                                    gemini_digest=bound_a.gemini_digest)
        self.assertEqual(gemini_hit["status"], "draft")
        self.assertIn("indigo_408", gemini_hit["text"])

        # Switching to a different ChatGPT account/workspace scope must NOT inherit scope_a or unbound records.
        scope_b = "scope:" + "e" * 64
        (self.web / "chatgpt.sha256").write_text(scope_b, encoding="ascii")
        bound_b = host.Permit(permit_path, ORIGIN)
        self.assertFalse(coding_sees("indigo_408", "birch_7120"))
        self.assertFalse(coding_sees("violet_251", "cedar_9421"))
        self.assertEqual(
            bound_b.recall(GEMINI, "birch_7120", automatic=True, continuous=True,
                           gemini_digest=bound_b.gemini_digest)["status"],
            "empty")
        b_list = manage(bound_b, dict(action="history", site="chatgpt", query="birch_7120", before=0))
        self.assertEqual(b_list["entries"], [])

    def test_02_single_client_disconnect_is_consistent_across_all_read_paths(self):
        q_claude = "What is the color for project violet_318?"
        q_codex = "What is the color for project maple_604?"
        self.save_turn(self.work, "claude", "s1", "Project violet_318 color is aqua_492", "aqua_492")
        self.save_turn(self.work, "codex", "s2", "Project maple_604 color is coral_815", "coral_815")

        def web_recall(url, digest, query):
            return self.permit.recall(url, query, automatic=True, continuous=True, gemini_digest=digest)

        def listed(site):
            return manage(self.permit, dict(action="history", site=site, query="", before=0))["entries"]

        initial_gpt = web_recall(GPT, self.permit.chatgpt_digest, q_claude)
        initial_gem = web_recall(GEMINI, self.permit.gemini_digest, q_claude)
        self.assertEqual(len(listed("claude")), 1)
        self.assertEqual(len(listed("codex")), 1)
        self.assertIn("aqua_492", str(initial_gpt))
        self.assertIn("aqua_492", str(initial_gem))
        self.assertIn("aqua_492", str(self.event("codex", self.other, "other", q_claude)))

        # Open an active MCP CodingSession for codex in self.work before disconnecting claude.
        root = coding.folder(self.work)
        grant = exchange.permission(root, "codex")
        session = coding.CodingSession(root, "codex", grant)
        session.handle(request(0, "initialize", protocolVersion="2024-11-05"))
        session.handle(dict(jsonrpc="2.0", method="notifications/initialized"))
        pre_hits = value(session.handle(call(1, "search", query="aqua_492")))["hits"]
        self.assertGreaterEqual(len(pre_hits), 1)
        claude_mid = pre_hits[0]["id"]
        self.assertFalse(session.handle(call(2, "expand", id=claude_mid))["result"]["isError"])

        # Disconnect ONLY claude in self.work; codex/opencode/antigravity remain enabled.
        with redirect_stdout(StringIO()):
            coding.main(["disconnect", "claude", "--workspace", str(self.work)])

        # Manager, cross-project recall, web recall, preview check, and MCP search/expand all agree.
        self.assertEqual(len(listed("claude")), 0)
        self.assertEqual(len(listed("codex")), 1)
        self.assertNotIn("aqua_492", str(self.event("codex", self.other, "other", q_claude)))
        self.assertIn("coral_815", str(self.event("codex", self.other, "other", q_codex)))
        self.assertEqual(web_recall(GPT, self.permit.chatgpt_digest, q_claude)["status"], "empty")
        self.assertEqual(web_recall(GEMINI, self.permit.gemini_digest, q_claude)["status"], "empty")
        self.assertIn("coral_815", str(web_recall(GPT, self.permit.chatgpt_digest, q_codex)))
        for url, digest, preview in ((GPT, self.permit.chatgpt_digest, initial_gpt),
                                     (GEMINI, self.permit.gemini_digest, initial_gem)):
            with self.assertRaises(ValueError):
                self.permit.check_preview(url, digest, preview["versions"])
        self.assertEqual(value(session.handle(call(3, "search", query="aqua_492")))["hits"], [])
        self.assertTrue(session.handle(call(4, "expand", id=claude_mid))["result"]["isError"])
        self.assertGreaterEqual(len(value(session.handle(call(5, "search", query="coral_815")))["hits"]), 1)

        # Reconnecting claude with --auto (read/share without capture) restores access to preserved records.
        with redirect_stdout(StringIO()):
            coding.main(["connect", "claude", "--auto", "--workspace", str(self.work)])
        self.assertEqual(len(listed("claude")), 1)
        self.assertIn("aqua_492", str(self.event("codex", self.other, "other", q_claude)))
        # Capture remains off when only --auto is granted.
        self.save_turn(self.work, "claude", "s_nocap", "Project quartz_551 color is amber_112", "amber_112")
        self.assertNotIn("amber_112", str(self.event("codex", self.other, "other", "quartz_551")))

    def test_03_revoked_message_does_not_resurrect_across_live_and_import_paths(self):
        self.save_turn(self.work, "claude", "live", "original_517", "done")
        root = coding.folder(self.work)
        arc = Archive(root / "personal.db")
        with closing(arc._connect()) as db:
            mid = db.execute("SELECT id FROM messages WHERE role='user'").fetchone()[0]
        arc.revoke(mid, project="coding")
        self.assertIsNone(hooks.context(root, "new", "original_517"))

        same_session = self.file.with_suffix(".jsonl")
        same_session.write_text("\n".join(json.dumps(dict(
            type=role, sessionId="live", uuid=f"u-{role}", cwd=str(self.work),
            message=dict(role=role, content=text))) for role, text in [
                ("user", "original_517"), ("assistant", "done")]), encoding="utf8")

        # Both preview and apply must keep the revoked turn excluded.
        self.assertEqual(history.run("claude", [same_session], self.work, apply=False)["imported"], 0)
        self.assertEqual(history.run("claude", [same_session], self.work, apply=True)["imported"], 0)
        self.assertIsNone(hooks.context(root, "new", "original_517"))

        # A DIFFERENT session with the exact same prompt text must NOT be globally blocked.
        other_session = self.base / "other_session.jsonl"
        other_session.write_text("\n".join(json.dumps(dict(
            type=role, sessionId="other_live", uuid=f"o-{role}", cwd=str(self.work),
            message=dict(role=role, content=text))) for role, text in [
                ("user", "original_517"), ("assistant", "fresh_answer")]), encoding="utf8")
        self.assertEqual(history.run("claude", [other_session], self.work, apply=True)["imported"], 2)
        self.assertIn("fresh_answer", str(hooks.context(root, "new", "original_517")))

        # Earlier un-captured turn still imports while revoked live turn stays excluded.
        self.save_turn(self.work, "claude", "partial", "later_revoked_618", "kept_reply")
        with closing(arc._connect()) as db:
            mid2 = db.execute("SELECT id FROM messages WHERE body='later_revoked_618'").fetchone()[0]
        arc.revoke(mid2, project="coding")
        partial_file = self.base / "partial.jsonl"
        partial_file.write_text("\n".join(json.dumps(dict(
            type=role, sessionId="partial", uuid=f"p-{i}", cwd=str(self.work),
            message=dict(role=role, content=text))) for i, (role, text) in enumerate([
                ("user", "earlier_turn_309"), ("assistant", "earlier_reply"),
                ("user", "later_revoked_618"), ("assistant", "kept_reply")])), encoding="utf8")
        res = history.run("claude", [partial_file], self.work, apply=True)
        self.assertEqual(res["imported"], 2)
        self.assertIn("earlier_reply", str(hooks.context(root, "new", "earlier_turn_309")))
        self.assertIsNone(hooks.context(root, "new", "later_revoked_618"))

        # Web direction: revoke live ChatGPT turn, then import ChatGPT export for same conversation ID.
        permit_path = self.web / "permit.json"
        host.Writer(permit_path, ORIGIN, GPT, continuous=True,
                    gemini_digest=self.permit.chatgpt_digest).capture(
            snapshot("web_secret_901", "web_done"))
        web_arc = Archive(self.permit.database)
        with closing(web_arc._connect()) as db:
            wmid = db.execute("SELECT id FROM messages WHERE body='web_secret_901'").fetchone()[0]
        web_arc.revoke(wmid, project=self.permit.project)
        export = self.base / "gpt_export.json"
        export.write_text(json.dumps([dict(id="demo", current_node="a", mapping={
            "q": dict(parent=None, message=dict(author=dict(role="user"),
                                                content=dict(parts=["web_secret_901"]))),
            "a": dict(parent="q", message=dict(author=dict(role="assistant"),
                                               content=dict(parts=["web_done"]))),
        })]), encoding="utf8")
        self.assertEqual(history.run("chatgpt", [export], apply=True)["imported"], 0)
        self.assertEqual(
            self.permit.recall(GEMINI, "web_secret_901", automatic=True, continuous=True,
                               gemini_digest=self.permit.gemini_digest)["status"],
            "empty")

    def test_04_opencode_json_validates_workspace_for_preview_and_apply(self):
        def write_oc(info, text="sample_541"):
            path = self.base / "oc.json"
            path.write_text(json.dumps(dict(
                info=info,
                messages=[dict(info=dict(id="m", role="user"), parts=[dict(type="text", text=text)])]
            )), encoding="utf8")
            return path

        # Explicit other workspace must be rejected in both preview and apply.
        for bad_info in (
            dict(id="oc1", directory=str(self.other)),
            dict(id="oc2", location=dict(directory=str(self.other))),
            dict(id="oc3", directory=str(self.base / "missing_moved_project")),
            dict(id="oc4", directory="relative/path"),
            dict(id="oc5", directory=""),
        ):
            file = write_oc(bad_info)
            for apply in (False, True):
                with self.assertRaises(ValueError, msg=(bad_info, apply)):
                    history.run("opencode", [file], self.work, apply=apply)

        # Repository subdirectory (existing and deleted) inside a git repo matches its workspace root.
        (self.work / ".git").mkdir()
        sub = self.work / "packages" / "core"
        sub.mkdir(parents=True)
        for good_info in (
            dict(id="oc_root", directory=str(self.work)),
            dict(id="oc_sub", directory=str(sub)),
            dict(id="oc_del_sub", location=dict(directory=str(self.work / "removed_sub"))),
        ):
            file = write_oc(good_info, text="ok_" + good_info["id"])
            self.assertEqual(history.run("opencode", [file], self.work, apply=False)["imported"], 1)
            self.assertEqual(history.run("opencode", [file], self.work, apply=True)["imported"], 1)
