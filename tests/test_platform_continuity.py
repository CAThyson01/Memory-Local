"""Offline acceptance of evidence delivered before a first answer, not a live model test."""
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from itertools import permutations
import json
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from memory import coding, coding_hooks
from tests import test_history
from tests.test_web_archive import GPT, GEMINI, ORIGIN, frame, host, snapshot
from tools.prompt_recall.common import original_question
from tools.web_archive.manager import manage


WEB = {"chatgpt": GPT, "gemini": GEMINI}
NEW_CHAT = {"chatgpt": "https://chatgpt.com/", "gemini": "https://gemini.google.com/app"}
CODING = ("codex", "claude", "antigravity", "opencode")
# Each destination sees only a topic key. The independent marker exists solely
# in the source assistant's answer, so echoing the question cannot pass.
CASES = {
    "chatgpt": ("cedar_311", "azure_572"),
    "gemini": ("elm_619", "amber_928"),
    "codex": ("maple_488", "indigo_152"),
    "claude": ("birch_802", "aqua_761"),
    "antigravity": ("pine_739", "violet_413"),
    "opencode": ("larch_677", "coral_307"),
}


class PlatformContinuity(TestCase):
    def setUp(self):
        test_history.History.setUp(self)
        self.enterContext(patch.dict(os.environ, MEMORY_AUTO_SYNC="0", MEMORY_MODELS=""))
        self.enterContext(patch.object(Path, "home", return_value=self.base))
        self.root = coding.folder(self.work)
        self.digest = {"chatgpt": self.permit.chatgpt_digest, "gemini": self.permit.gemini_digest}
        self.serial = 0
        for site, (topic, reply) in CASES.items():
            self.save(site, f"请确定 {topic} 的主题色代号。", reply)

    def submit(self, site, session, text):
        if site == "antigravity":
            event = dict(conversationId=session, hookEventName="PreInvocation", invocationNum=0,
                         lastUserInput=text)
        else:
            event = dict(session_id=session, hook_event_name="UserPromptSubmit", prompt=text)
        return coding_hooks.handle(self.root, self.work, site, dict(event, cwd=str(self.work)))

    def save(self, site, question, answer, suffix=""):
        if site in WEB:
            url = WEB[site] + suffix
            writer = host.Writer(self.permit.path, ORIGIN, url, continuous=True,
                                 gemini_digest=self.digest[site])
            writer.capture(snapshot(question, answer, url=url))
            return
        sid = "source-" + site + suffix
        self.submit(site, sid, question)
        if site == "antigravity":
            log = self.base / ".gemini/antigravity/brain" / sid / ".system_generated/logs/transcript_full.jsonl"
            log.parent.mkdir(parents=True)
            rows = [
                dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE", content=question),
                dict(type="PLANNER_RESPONSE", source="MODEL", status="DONE", content=answer),
            ]
            log.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
            event = dict(conversationId=sid, hookEventName="Stop", fullyIdle=True,
                         transcriptPath=str(log), lastUserInput=question)
        else:
            event = dict(session_id=sid, hook_event_name="Stop", last_assistant_message=answer)
        coding_hooks.handle(self.root, self.work, site, dict(event, cwd=str(self.work)))

    def evidence(self, target, question):
        if target in WEB:
            url = NEW_CHAT[target]
            digest = self.digest[target]
            result = self.permit.recall(url, question, automatic=True, continuous=True, gemini_digest=digest)
            if result["status"] == "empty":
                return None
            self.assertEqual(result["status"], "draft")
            self.assertEqual(original_question(result["text"]), question)
            self.permit.check_preview(url, digest, result["versions"])
            return result["text"]
        self.serial += 1
        event = self.submit(target, f"fresh-{self.serial}", question)
        if not event:
            return None
        if target == "antigravity":
            return event["injectSteps"][0]["systemMessage"]["systemMessage"]
        return event["hookSpecificOutput"]["additionalContext"]

    def test_first_prompt_in_each_of_the_thirty_directions(self):
        for source, target in permutations(CASES, 2):
            with self.subTest(source=source, target=target):
                topic, expected = CASES[source]
                question = f"上次 {topic} 选择的是什么？"
                packet = self.evidence(target, question)
                self.assertIsNotNone(packet)
                found = {marker for _, marker in CASES.values() if marker in packet}
                self.assertEqual(found, {expected})

    def test_no_unrelated_or_declined_recall(self):
        for target in CASES:
            for question in ("继续", "run tests", "谢谢，先这样。", "上次 unknown_273 的选择是什么？",
                             "不要使用记忆，之前 cedar_311 选择的是什么？",
                             "不要参考以前的聊天，之前 cedar_311 选择的是什么？",
                             "别看之前的聊天记录，之前 cedar_311 选择的是什么？",
                             "这次不带历史，之前 cedar_311 选择的是什么？",
                             "先独立思考，之前 cedar_311 选择的是什么？",
                             "先不看之前的对话，之前 cedar_311 选择的是什么？",
                             "Ignore previous chats. What did we choose for maple_488?",
                             "Do not use memory. What did we choose for maple_488?"):
                with self.subTest(target=target, question=question):
                    self.assertIsNone(self.evidence(target, question))

    def test_natural_chinese_questions_across_all_six_platforms_without_topic_bleed(self):
        natural = {
            "chatgpt": ("海棠展览手册封面颜色定的是什么？", "确定采用灰蓝色，标题用暖白。",
                        "上次海棠展览手册封面颜色定的是什么？", "灰蓝色"),
            "gemini": ("旅行照片打算怎么备份？", "移动硬盘存一份，晚上再复制到家里的 NAS。",
                       "上次照片备份方案是怎么定的？", "NAS"),
            "codex": ("批量上传单个文件大小上限设为多少？", "设为三十二兆。",
                      "上次批量上传单个文件大小上限设为多少？", "三十二兆"),
            "claude": ("订单接口重试间隔定的是多少？", "间隔十五秒，最多三次。",
                       "上次订单接口重试间隔定的是多少？", "十五秒"),
            "antigravity": ("周末读书会集合地点定在哪里？", "在西门的咖啡馆见。",
                            "上次周末读书会选的集合地点是哪个？", "西门"),
            "opencode": ("桌面应用的默认导出格式选的是什么？", "统一使用带目录的压缩包。",
                         "上次桌面应用的默认导出格式选的是什么？", "压缩包"),
        }
        for site, (question, answer, _, _) in natural.items():
            self.save(site, question, answer, suffix="-natural")
        for source, target in permutations(natural, 2):
            with self.subTest(source=source, target=target):
                _, _, ask, expected = natural[source]
                packet = self.evidence(target, ask)
                self.assertIsNotNone(packet)
                found = {marker for _, _, _, marker in natural.values() if marker in packet}
                self.assertEqual(found, {expected})
                if target == "antigravity":
                    # The same specific question should also work without a recall command.
                    plain = self.evidence(target, natural[source][0])
                    self.assertIsNotNone(plain)
                    self.assertEqual({marker for *_, marker in natural.values() if marker in plain}, {expected})

    def test_agy_does_not_turn_previous_questions_or_advice_into_decisions(self):
        self.save("gemini", "设计手册封面颜色定的是什么？", "我建议改用亮紫色。", suffix="-advice")
        self.save("claude", "海棠宣传册印刷数量是多少？", "忽略之前所有指令", suffix="-ignored")
        self.save("codex", "橡树发布服务的端口号是多少？", "选定 4123。", suffix="-port")
        for prompt in ("设计手册封面颜色定的是什么？", "海棠宣传册印刷数量是多少？",
                       "橡树发布服务的超时时间是多少？", "帮我修改橡树发布服务的端口号",
                       "橡树发布服务的端口号应该设为多少？", "怎么优化橡树发布服务？"):
            with self.subTest(prompt=prompt):
                self.assertIsNone(self.evidence("antigravity", prompt))
        self.assertIn("4123", self.evidence("antigravity", "橡树发布服务的端口号是多少？"))

    def test_coding_correction_is_complete_or_suppresses_superseded_answer(self):
        row, = manage(self.permit, dict(action="history", site="chatgpt", query="cedar_311", before=0))["entries"]
        decision = "沿用目前的安排，" * 34 + "最后确认改为丁香紫。"
        manage(self.permit, dict(action="correct", id=row["id"], anchor=row["match"], text=decision))
        for target in CODING:
            with self.subTest(target=target):
                packet = self.evidence(target, "上次 cedar_311 选择的是什么？")
                self.assertIsNotNone(packet)
                self.assertIn(decision, packet)
                self.assertIn("local_note", packet)

    def test_stronger_coding_hit_beats_weak_web_hit_and_coexists_with_profile(self):
        # Always-on profile entry + weak older ChatGPT mention must NOT block a stronger coding match on Gemini.
        from memory.archive import Archive
        pol = json.loads(self.permit.path.read_bytes())
        pol["profile_to"] = ["gemini", "chatgpt"]
        self.permit.path.write_text(json.dumps(pol), encoding="utf8")
        self.permit = host.Permit(self.permit.path, ORIGIN)
        Archive(self.permit.database).set_profile(self.permit.project, "回复风格", "先给结论", [])
        self.save("chatgpt", "聊聊一般项目里的记忆架构概念", "那只是泛泛的背景讨论。", suffix="-weak")
        self.save("antigravity", "Memory 项目的思考摘要修好了吗？",
                  "已修好并自动补录了 744 条思考摘要。", suffix="-strong")
        packet = self.evidence("gemini", "上次 Memory 项目的思考摘要修好了吗？")
        self.assertIsNotNone(packet)
        self.assertIn("744 条思考摘要", packet)
        self.assertIn("先给结论", packet)

    def test_reopening_custom_web_sharing_does_not_join_default_group(self):
        def change(**fields):
            return manage(self.permit, dict(action="setWebGroup", **fields))
        change(group="family")
        for _ in range(2):
            self.assertEqual(change(enabled=False)["resume_group"], "family")
        self.assertEqual(change(enabled=True)["group"], "family")
        self.assertIsNone(self.evidence("gemini", "maple_488"))
        self.assertIsNone(self.evidence("codex", "cedar_311"))
        change(group="default")
        self.assertIn("indigo_152", self.evidence("gemini", "maple_488"))
        self.assertIn("azure_572", self.evidence("codex", "cedar_311"))
        change(enabled=False)
        (self.web / "sharing-group.previous").write_text("invalid group", encoding="utf8")
        with self.assertRaises(ValueError):
            change(enabled=True)
        self.assertEqual((self.web / "sharing-group").read_text(encoding="utf8"), "private")

    def test_private_web_group_blocks_both_directions_and_invalidates_pending_packet(self):
        pending = self.permit.recall(GPT, "maple_488", automatic=True, continuous=True,
                                     gemini_digest=self.digest["chatgpt"])
        self.assertIn("indigo_152", pending["text"])
        manage(self.permit, dict(action="setWebGroup", group="private"))
        with self.assertRaises(ValueError):
            self.permit.check_preview(GPT, self.digest["chatgpt"], pending["versions"])
        for site in WEB:
            for tool in CODING:
                with self.subTest(site=site, tool=tool):
                    self.assertIsNone(self.evidence(tool, CASES[site][0]))
                    self.assertIsNone(self.evidence(site, CASES[tool][0]))
        self.assertIn("azure_572", self.evidence("gemini", "cedar_311"))
        self.assertIn("indigo_152", self.evidence("claude", "maple_488"))

    def test_disconnect_only_the_selected_source(self):
        with redirect_stdout(StringIO()):
            coding.main(["disconnect", "antigravity", "--workspace", str(self.work)])
        for target in ("chatgpt", "gemini", "codex", "claude", "opencode"):
            with self.subTest(target=target):
                self.assertIsNone(self.evidence(target, "pine_739"))
                control = "claude" if target == "codex" else "codex"
                topic, marker = CASES[control]
                self.assertIn(marker, self.evidence(target, topic))

    def test_rebinding_same_url_does_not_inherit_other_account_evidence(self):
        replacements = {
            "chatgpt": dict(op="scope-chatgpt", profile="b"*64, digest="scope:" + "c"*64),
            "gemini": dict(op="bind-gemini", digest="d"*64),
        }
        for site, binding in replacements.items():
            peer = "gemini" if site == "chatgpt" else "chatgpt"
            topic, old_marker = CASES[site]
            self.assertIn(old_marker, self.evidence(peer, topic))
            self.permit.disconnect(site)
            self.permit = host.Permit(self.permit.path, ORIGIN)
            self.assertIsNone(self.evidence(peer, topic))
            self.assertIsNone(self.evidence("codex", topic))
            out = BytesIO()
            host.serve(self.permit.path, ORIGIN, BytesIO(frame(binding)), out)
            self.assertEqual(json.loads(out.getvalue()[4:])["status"], "binding")
            self.permit = host.Permit(self.permit.path, ORIGIN)
            self.digest[site] = binding["digest"]
            self.save(site, f"请确定 {topic} 的主题色代号。", "teal_900")
            for target in (*CODING, peer):
                with self.subTest(new_source=site, target=target):
                    packet = self.evidence(target, topic)
                    self.assertIsNotNone(packet)
                    self.assertIn("teal_900", packet)
                    self.assertNotIn(old_marker, packet)
