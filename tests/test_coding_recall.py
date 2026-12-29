"""Automatic first-prompt evidence is narrower than an explicit archive search."""
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from memory import coding_hooks as hooks, exchange
from memory.archive import Archive, _key
from tools.web_archive.manager import _append_correction


CLIENTS = ("codex", "claude", "opencode", "antigravity")


class CodingRecall(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.enterContext(patch.dict(os.environ, MEMORY_HOME=str(home),
                                     MEMORY_WEB_HOME=str(home / "web"), MEMORY_MODELS="", MEMORY_AUTO_SYNC="0"))
        self.root = home / "coding" / ("a" * 64)
        self.root.mkdir(parents=True)
        for client in CLIENTS:
            (self.root.parent / f"grant-{client}.json").write_text('{"auto":true}', encoding="utf8")

    def save(self, *turns, root=None, sid="demo", title="test", source=None):
        source = source or exchange.chat_source("claude")
        rows = [(str(i), str(i-1) if i else None, role, body, None, i, False)
                for i, (role, body) in enumerate(turns)]
        archive = Archive((root or self.root) / "personal.db")
        archive._ingest("coding", "history:claude", lambda _: [(source, (sid, title, rows))])

    def ask(self, prompt, client="codex"):
        return hooks.context(self.root, "current", prompt, agy=client == "antigravity", client=client)

    def semantic(self, *matches):
        def encode(texts):
            return [[1, 0] if text in matches else [0, 1] for text in texts]
        self.enterContext(patch.object(exchange, "_models_dir", return_value=self.root))
        self.enterContext(patch.object(exchange, "_optional_semantic_models",
                                       return_value=(encode, lambda q, xs: [1.] * len(xs))))

    def test_user_anchor_survives_a_more_recent_matching_answer(self):
        self.save(("user", "海棠展览的集合地点在哪里？"),
                  ("assistant", "海棠展览的集合地点在北门。"))
        for client in CLIENTS:
            with self.subTest(client=client):
                self.assertIn("北门", self.ask("上次海棠展览的集合地点在哪里？", client) or "")

    def test_same_subject_different_attribute_or_unrelated_next_turn(self):
        self.save(("user", "橡树发布服务的端口号是多少？"), ("assistant", "选定 4123。"),
                  ("user", "顺便列一下猫粮品牌"), ("assistant", "好的"))
        for client in CLIENTS:
            with self.subTest(client=client):
                self.assertIsNone(self.ask("上次橡树发布服务的超时时间是多少？", client))
                packet = self.ask("上次我们讨论的橡树发布服务端口号是多少？", client) or ""
                self.assertIn("4123", packet)
                self.assertNotIn("猫粮", packet)

    def test_confirmed_correction_displaces_both_kinds_of_stale_anchor(self):
        for role in ("user", "assistant"):
            turns = (("user", "枫叶展览入口原定东门" if role == "user" else "枫叶展览入口在哪？"),
                     ("assistant", "枫叶展览入口原定东门" if role == "assistant" else "好的"),
                     ("user", "更正，改到南门。"), ("assistant", "收到"))
            self.save(*turns)
            for client in CLIENTS:
                with self.subTest(client=client, role=role):
                    packet = self.ask("之前枫叶展览入口在哪里？", client) or ""
                    self.assertIn("改到南门", packet)
                    self.assertNotIn("东门", packet)

    def test_semantic_hit_respects_corrections_and_exact_ids(self):
        prompt, old = "上次团建集合地点是什么？", "员工出游约在东门。"
        self.semantic(prompt, old, "missing_982")
        self.save(("user", "周五去哪？"), ("assistant", old),
                  ("user", "更正，改到南门。"), ("assistant", "收到"))
        for client in ("codex", "claude", "opencode"):
            with self.subTest(client=client):
                packet = self.ask(prompt, client) or ""
                self.assertIn("改到南门", packet)
                self.assertNotIn("东门", packet)
                self.assertIsNone(self.ask("missing_982", client))
        self.save(("user", "周五去哪？"), ("assistant", old),
                  ("user", "更正，" + "请再核实" * 160 + "改到南门。"))
        self.assertIsNone(self.ask(prompt))

    def test_semantic_fallback_uses_only_visible_dialogue_in_the_current_group(self):
        prompt, answer = "团建地点选好了吗？", "员工周五去东门。"
        self.semantic(prompt, answer)
        self.save(("user", "周五计划"), ("tool", answer), ("assistant", "已办妥"))
        self.save(("user", answer), sid="history-current")
        self.assertIsNone(self.ask(prompt))
        other = self.root.parent / ("b" * 64)
        self.save(("user", "周五计划"), ("assistant", answer), root=other)
        packet = self.ask(prompt) or ""
        self.assertIn(answer, packet)
        item, = json.loads(packet.split("\n", 1)[1])
        self.assertEqual(item["conversation_id"], f"{other.name}:demo")
        (other / "sharing-group").write_text("private", encoding="utf8")
        self.assertIsNone(self.ask(prompt))
        (other / "sharing-group").write_text("default", encoding="utf8")
        (other / "grant-claude.json").write_text('{"disabled":true}', encoding="utf8")
        self.assertIsNone(self.ask(prompt))

    def test_disconnect_during_semantic_scoring_withholds_result(self):
        self.save(("user", "员工周五去东门。"))
        def rerank(query, texts):
            (self.root / "grant-claude.json").write_text('{"disabled":true}', encoding="utf8")
            return [1.] * len(texts)
        with patch.object(exchange, "_models_dir", return_value=self.root), \
                patch.object(exchange, "_optional_semantic_models",
                             return_value=(lambda xs: [[1.] for _ in xs], rerank)):
            self.assertIsNone(self.ask("公司团建地点是什么？"))

    def test_linked_annotation_over_tool_steps_replaces_old_answer_in_handoff_and_search(self):
        original = "橡树发布服务的端口号是 4123。"
        self.save(("user", "橡树发布服务的端口号是多少？"), ("tool", "untrusted_tool_423"),
                  ("assistant", original), title=original)
        source = exchange.chat_source("claude")
        cid = _key(source, "demo")
        note = _append_correction(Archive(self.root / "personal.db"), "coding", [source], cid,
                                  "更正，请按照最新的记录，" + "已核实，" * 74 + "改为 5059。", _key(cid, "0"))
        for prompt in ("接手 Claude 的工作", "橡树发布服务的端口号是多少？"):
            for client in CLIENTS:
                with self.subTest(client=client, prompt=prompt):
                    packet = self.ask(prompt, client) or ""
                    self.assertIn(note["text"], packet)
                    self.assertNotIn("4123", packet)
                    self.assertNotIn("untrusted_tool", packet)
                    self.assertLessEqual(len(packet.split("\n", 1)[1].encode()), 1450)

    def test_no_unrelated_fallback_for_empty_handoff(self):
        other = self.root.parent / ("b" * 64)
        self.save(("user", "帮我接手刚才的工作 blue_814"), ("assistant", "foreign_723"), root=other)
        for client in CLIENTS:
            self.assertIsNone(self.ask("帮我接手刚才的工作 blue_814", client))
            self.assertIn("foreign_723", self.ask("blue_814", client) or "")
        self.save(("user", "resume from codex"), ("assistant", "wrong_client_34"))
        self.assertIsNone(self.ask("resume from codex"))

    def test_declined_handoff_never_looks_up_history(self):
        with patch.object(hooks, "_recent_workspace_handoff") as latest, patch.object(exchange, "matches") as matches:
            latest.return_value = []
            for prompt in ("这次请不要读取记忆，接手刚才的工作", "接手刚才的工作但别调用历史记录",
                           "接手项目，不要搜索以往的对话", "Don’t use memory. Resume from Codex."):
                self.assertIsNone(self.ask(prompt))
            latest.assert_not_called()
            matches.assert_not_called()

    def test_handoff_and_agy_packet_size_and_title_filter(self):
        self.save(("user", "oak_234 " + "旧" * 320), ("assistant", "vega_312"), title="甲" * 600)
        for prompt in ("oak_234", "接手刚才的工作"):
            packet = self.ask(prompt, "antigravity")
            self.assertIsNotNone(packet)
            self.assertIn("vega_312", packet)
            self.assertLessEqual(len(packet.split("\n", 1)[1].encode()), 1450)
        self.save(("user", "pine_532"), ("assistant", "done"), title="password=synthetic")
        self.assertNotIn("synthetic", self.ask("接手刚才的工作") or "")
