"""Regression tests for branch updates, opt-out/generic prompt filtering, and corrections (05-07)."""
from contextlib import closing
import json
import unittest

from memory import coding, coding_hooks as hooks, history
from memory.archive import Archive
from tests import test_history
from tests.test_history import GPT
from tests.test_web_archive import GEMINI


class RecallAndBranchesTests(unittest.TestCase):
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

    def save_turn(self, work, sid, prompt, reply, turn_id="t"):
        hooks.handle(coding.folder(work), work, "claude",
                     dict(cwd=str(work), session_id=sid, hook_event_name="UserPromptSubmit",
                          prompt=prompt, turn_id=turn_id))
        hooks.handle(coding.folder(work), work, "claude",
                     dict(cwd=str(work), session_id=sid, hook_event_name="Stop",
                          last_assistant_message=reply, turn_id=turn_id))

    def web_recall(self, url, query):
        digest = self.permit.chatgpt_digest if url == GPT else self.permit.gemini_digest
        return self.permit.recall(url, query, automatic=True, continuous=True, gemini_digest=digest)

    def test_05_chatgpt_edited_reply_branch_switch_and_stale_export_guard(self):
        def node(role, body, parent=None, create_time=None, update_time=None):
            msg = dict(author=dict(role=role), content=dict(parts=[body]))
            if create_time is not None:
                msg["create_time"] = create_time
            if update_time is not None:
                msg["update_time"] = update_time
            return dict(parent=parent, message=msg)

        def write_and_import(leaf, answer, *, update_time=None, extra_nodes=None):
            mapping = {
                "q": node("user", "key_456", create_time=1000),
                "a": node("assistant", answer, "q", create_time=1001, update_time=update_time),
                "b": node("assistant", "branch_B", "q", create_time=1002),
            }
            if extra_nodes:
                mapping.update(extra_nodes)
            chat = dict(id="c", current_node=leaf, mapping=mapping)
            if update_time is not None:
                chat["update_time"] = update_time
            self.file.write_text(json.dumps([chat]), encoding="utf8")
            return history.run("chatgpt", [self.file], apply=True)

        first = write_and_import("a", "old_label", update_time=1010)
        self.assertEqual(first["imported"], 2)

        # Editing the same node must update the active message and preserve the old revision.
        edited = write_and_import("a", "new_label", update_time=1020)
        self.assertEqual(edited["unchanged"], 1)
        self.assertEqual(edited.get("updated"), 1)
        with closing(Archive(self.permit.database)._connect()) as db:
            revs = db.execute("SELECT revision,body FROM message_revisions").fetchall()
            self.assertEqual([tuple(r) for r in revs], [(1, "old_label")])
            active = db.execute(
                "SELECT pos,body,revision FROM messages WHERE role='assistant' AND active=1").fetchall()
            self.assertEqual([tuple(r) for r in active], [(1, "new_label", 2)])

        # Switching to branch B must deactivate branch A so only B is active at pos 1.
        write_and_import("b", "new_label", update_time=1030)
        with closing(Archive(self.permit.database)._connect()) as db:
            active = db.execute(
                "SELECT pos,body FROM messages WHERE role='assistant' AND active=1").fetchall()
            self.assertEqual([tuple(r) for r in active], [(1, "branch_B")])
        recalled = str(self.event("claude", self.work, "new", "key_456"))
        self.assertIn("branch_B", recalled)
        self.assertNotIn("old_label", recalled)
        self.assertNotIn("new_label", recalled)

        # An older export (earlier update_time) must NOT overwrite the newer branch B.
        write_and_import("a", "stale_old_label", update_time=1005)
        with closing(Archive(self.permit.database)._connect()) as db:
            active = db.execute(
                "SELECT pos,body FROM messages WHERE role='assistant' AND active=1").fetchall()
            self.assertEqual([tuple(r) for r in active], [(1, "branch_B")])

        # Grow branch B by one turn, then import an undated shorter prefix: must NOT truncate!
        write_and_import("a2", "new_label", update_time=1040, extra_nodes={
            "q2": node("user", "follow_question_789", "b", create_time=1035),
            "a2": node("assistant", "follow_answer_789", "q2", create_time=1036),
        })
        write_and_import("b", "new_label")
        with closing(Archive(self.permit.database)._connect()) as db:
            bodies = [r[0] for r in db.execute(
                "SELECT body FROM messages WHERE active=1 ORDER BY pos").fetchall()]
            self.assertEqual(bodies, ["key_456", "branch_B", "follow_question_789", "follow_answer_789"])

    def test_06_generic_prompts_and_explicit_opt_out_across_all_six_clients(self):
        self.save_turn(self.work, "s1", "帮我修复这个问题，然后继续做吧。", "answer_old_1")
        self.save_turn(self.work, "s2", "run tests and fix this bug", "answer_old_2")
        self.save_turn(self.work, "s3", "上次我们在 violet_318 项目里选的是橙色。", "answer_old_3")
        self.save_turn(self.work, "s4", "We chose teal as the color for cedar_812.", "teal")
        Archive(self.permit.database).set_profile(self.permit.project, "style", "concise", [])
        policy = json.loads((self.web / "permit.json").read_bytes())
        policy["profile_to"] = ["chatgpt", "gemini"]
        (self.web / "permit.json").write_text(json.dumps(policy), encoding="utf8")
        from tools.web_archive.host import Permit
        from tests.test_web_archive import ORIGIN
        self.permit = Permit(self.web / "permit.json", ORIGIN)

        generic = ["继续", "帮我修复这个问题", "run tests", "fix this bug"]
        opt_out = [
            "不要使用记忆，violet_318 项目上次选的是什么？",
            "Do not use memory. What color did we choose for cedar_812?",
            "别引用历史，查一下 violet_318",
        ]
        positive = [
            "上次我们在 violet_318 项目里选的是什么？",
            "What color did we choose for cedar_812?",
        ]

        def check_app(app, query):
            if app == "chatgpt":
                return "versions" in self.web_recall(GPT, query)
            if app == "gemini":
                return "versions" in self.web_recall(GEMINI, query)
            return bool(self.event(app, self.other, "new", query))

        for app in ("codex", "claude", "opencode", "antigravity", "chatgpt", "gemini"):
            for q in generic:
                self.assertFalse(check_app(app, q), (app, q))
            for q in opt_out:
                self.assertFalse(check_app(app, q), (app, q))
            for q in positive:
                self.assertTrue(check_app(app, q), (app, q))

        # Cross-month paraphrases from every recall benchmark suite must NEVER be gated out.
        from memory.shared import skip_automatic_recall
        from tests import recall_benchmark as bench
        paraphrases = (
            [q for _, q in bench.CASES]
            + [q for _, q in bench.HOLDOUT]
            + [q for _, _, q, _ in bench.CORRECTIONS]
            + [q for _, _, q, _ in bench.REVIEW]
            + [q for _, q, _ in bench.PAIRED]
            + [q for _, q, _ in bench.CONVERSION]
        )
        for q in paraphrases:
            self.assertFalse(skip_automatic_recall(q), q)

    def test_07_later_corrections_with_colors_new_identifiers_and_foreign_guard(self):
        cases = [
            ("1", "海棠计划的主题色定为橙色", "更正，改成蓝色，橙色不用了。",
             "之前海棠计划的主题色是什么？", "蓝色"),
            ("2", "项目 cedar_727 的交付编号是 ticket_318", "更正，编号改为 ticket_921。",
             "项目 cedar_727 的交付编号是什么？", "ticket_921"),
            ("3", "Project oak_401 release code is rel_104", "Correction: release code changed to rel_889.",
             "What is the release code for project oak_401?", "rel_889"),
        ]
        for key, early, late, query, expected in cases:
            self.save_turn(self.work, "s" + key, early, "好", turn_id="t1")
            self.save_turn(self.work, "s" + key, late, "收到", turn_id="t2")
            for app in ("codex", "antigravity", "chatgpt", "gemini"):
                res = (self.event(app, self.other, "new", query) if app in ("codex", "antigravity")
                       else self.web_recall(GPT if app == "chatgpt" else GEMINI, query))
                self.assertIn(expected, str(res), (key, app, res))

        # Intervening unrelated turn before correction in the same session.
        self.save_turn(self.work, "s4", "项目 pine_512 的交付编号是 ticket_111", "好", turn_id="t1")
        self.save_turn(self.work, "s4", "顺便看一下构建日志", "好的", turn_id="t2")
        self.save_turn(self.work, "s4", "更正：项目 pine_512 的交付编号改为 ticket_777。", "收到", turn_id="t3")
        for app in ("codex", "antigravity", "chatgpt", "gemini"):
            q = "项目 pine_512 的交付编号是什么？"
            res = (self.event(app, self.other, "new", q) if app in ("codex", "antigravity")
                   else self.web_recall(GPT if app == "chatgpt" else GEMINI, q))
            self.assertIn("ticket_777", str(res), (app, res))

        # A correction naming a DIFFERENT project must NOT bleed into cedar_727 or birch_611.
        self.save_turn(self.work, "s5", "项目 birch_611 的交付编号是 ticket_200", "好", turn_id="t1")
        self.save_turn(self.work, "s5", "更正：项目 hazel_999 的交付编号改为 ticket_555。", "收到", turn_id="t2")
        for app in ("codex", "antigravity", "chatgpt", "gemini"):
            q = "项目 birch_611 的交付编号是什么？"
            res = (self.event(app, self.other, "new", q) if app in ("codex", "antigravity")
                   else self.web_recall(GPT if app == "chatgpt" else GEMINI, q))
            self.assertNotIn("ticket_555", str(res), (app, res))

        # Uncertain question follow-up must NOT be treated as a confirmed correction.
        self.save_turn(self.work, "s6", "项目 willow_808 的交付编号是 ticket_204", "好", turn_id="t1")
        self.save_turn(self.work, "s6", "更正：编号改为 ticket_999 可以吗？", "待定", turn_id="t2")
        for app in ("antigravity", "chatgpt", "gemini"):
            q = "项目 willow_808 的交付编号是什么？"
            res = (self.event(app, self.other, "new", q) if app == "antigravity"
                   else self.web_recall(GPT if app == "chatgpt" else GEMINI, q))
            self.assertNotIn("ticket_999", str(res), (app, res))
