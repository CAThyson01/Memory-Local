import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from memory.archive import Archive
from memory.semantic import SemanticIndex
from memory.shared import SharedMemory, serve
from tests.test_archive import chat


def messages(*texts):
    return [dict(id=f"m{i}", role="user" if i % 2 == 0 else "assistant", text=text)
            for i, text in enumerate(texts)]


class SharedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Archive(self.root / "personal.db")
        self.a = SharedMemory(self.db, "personal", "alpha")
        self.b = SharedMemory(self.db, "personal", "beta")
        self.other = SharedMemory(self.db, "other", "gamma")

    def test_reference_and_long_text(self):
        data = chat(["最初需求", "x"*13000, "评审 memory.handoff/1 的限制"], "original")
        data["title"] = "架构评审"
        src = self.root / "test.json"
        src.write_text(json.dumps(data))
        self.db.import_file(src, "personal")
        page = self.b.before_prompt("重新审视", reference="@架构评审")
        self.assertEqual(page["message_count"], 3)
        self.assertIsNone(page["remote_complete"])
        pieces = []
        while True:
            pieces.extend(i["text"] for i in page["messages"])
            if not page["next_cursor"]:
                break
            page = self.b.read("https://chatgpt.com/c/original", cursor=page["next_cursor"])
        self.assertEqual("".join(pieces), "最初需求"+"x"*13000+"评审 memory.handoff/1 的限制")

    def test_profile_grant_is_explicit_and_separate_from_history(self):
        self.db.set_profile("personal", "系统", "Windows", ["终端", "Git"])
        self.db.set_profile("other", "系统", "private", [])
        self.a.capture("x", "plan", messages("终端设置"))
        for sources in (None, [self.a.source], ["profile:other"]):
            client = SharedMemory(self.db, "personal", "b", read_sources=sources)
            self.assertNotIn("profile", client.recall("终端设置"))
        reader = SharedMemory(self.db, "personal", "b", read_sources=["profile:personal"])
        with patch.object(reader, "_lexical", side_effect=AssertionError):
            result = reader.before_prompt("终端设置")
            self.assertEqual(result["hits"], [])
            self.assertEqual([p["value"] for p in result["profile"]], ["Windows"])
            self.assertNotIn("profile", reader.recall("github"))
            self.assertEqual(reader.recall("安装 git")["profile"], result["profile"])
        self.assertFalse(reader.request(dict(schema="memory.client/1", op="search",
                                             query="终端"))["hits"])
        with patch.object(self.db, "_connect", side_effect=AssertionError):
            self.assertEqual(reader.before_prompt("终端", mode="strict_blind")["hits"], [])
        with self.assertRaises(ValueError):
            reader.request(dict(schema="memory.client/1", op="profile", name="系统"))

    def test_profile_updates_expiry_and_priority(self):
        reader = SharedMemory(self.db, "personal", "b", read_sources=[self.a.source, "profile:personal"])
        self.a.capture("x", "plan", messages("数据库迁移"))
        self.db.set_profile("personal", "环境", "旧环境", ["数据库"])
        saved = self.db.set_profile("personal", "环境", "新环境", ["数据库"], days=1)
        for i in range(3):
            self.db.set_profile("personal", str(i), "default", [])
        result = reader.before_prompt("数据库迁移")
        self.assertEqual(result["hits"][0]["text"], "数据库迁移")
        self.assertEqual(len(result["profile"]), 3)
        self.assertEqual(result["profile"][0]["value"], "新环境")
        self.assertNotIn("profile", reader.before_prompt("@[plan]"))
        self.assertNotIn("profile", reader.before_prompt("  "))
        with patch("memory.shared.time.time", return_value=saved["expires_at"]):
            self.assertNotIn("新环境", str(reader.recall("数据库迁移")))
        self.db.forget_profile("personal", "环境")
        self.assertNotIn("新环境", str(reader.recall("数据库迁移")))

    def test_implicit_recall_without_explicit_reference(self):
        old = messages("讨论连续时间神经网络，把时间作为独立变量", "不要依赖输入事件")
        old[0]["timestamp"] = "2026-11-01T00:00:00Z"
        self.a.capture("old", "research", old)
        self.b.capture("new", "current", messages("连续时间神经网络"))
        self.other.capture("hidden", "private", messages("连续时间神经网络"))
        result = self.b.before_prompt("神经网络能否在连续时间上演化？", current_id="new")
        self.assertEqual([x["conversation_id"] for x in result["hits"]], ["old"])
        self.assertEqual(result["method"], "lexical")
        self.assertFalse(self.b.before_prompt("晚餐吃什么")["hits"])
        self.assertFalse(self.b.before_prompt("连续时间", reference="@research", mode="strict_blind")["hits"])

    def test_follow_up_is_scoped_bounded_and_opt_in(self):
        correction = "后来改为周五" + "甲"*500
        self.a.capture("x", "plan", messages("排练日期", "星期三", correction))
        self.b.capture("x", "plan", messages("排练日期", "星期三", "private"))
        reader = SharedMemory(self.db, "personal", "reader", read_sources=[self.a.source])
        self.assertNotIn("follow_up", reader.before_prompt("排练日期")["hits"][0])
        for prompt in ("排练日期", "星期三"):
            hit, = reader.request(dict(schema="memory.client/1", op="before_prompt",
                                       prompt=prompt, include_follow_up=True))["hits"]
            follow = hit["follow_up"]
            self.assertEqual(follow["text"], correction[:400])
            self.assertEqual(follow["length"], len(correction))
            self.assertEqual(follow["source"], self.a.source)
            self.assertEqual(follow["id"], reader.read("x")["messages"][2]["id"])
        self.assertEqual(reader.before_prompt("@plan", include_follow_up=True), reader.read("x"))
        with self.assertRaises(ValueError):
            reader.before_prompt("排练日期", include_follow_up="false")

    def test_follow_up_never_skips_hidden_or_revoked_messages(self):
        self.a.capture("x", "plan", messages("排练日期", "待定", "周五", "收到", "不能越过"))
        self.a.capture("y", "plan", messages("排练日期", "[CTX_INJECT test]", "不可见链"))
        self.db.revoke(self.b.read("x")["messages"][2]["id"])
        hits = self.b.before_prompt("排练日期", include_follow_up=True)["hits"]
        self.assertEqual(len(hits), 2)
        for hit in hits:
            self.assertNotIn("follow_up", hit)

    def test_semantic_follow_up_and_blind_mode(self):
        self.a.capture("x", "plan", messages("排练日期", "周三", "改为周五"))
        index = SemanticIndex(lambda texts: [[1, 0] if t in ("排练日期", "schedule")
                                              else [0, 1] for t in texts], 0.95)
        reader = SharedMemory(self.db, "personal", "reader", semantic=index)
        self.assertFalse(reader.before_prompt("schedule", mode="strict_blind",
                                              include_follow_up=True)["hits"])
        self.assertFalse(index.cache)
        hit, = reader.before_prompt("schedule", include_follow_up=True)["hits"]
        self.assertEqual(hit["follow_up"]["text"], "改为周五")
        self.db.revoke(hit["follow_up"]["id"])
        hit, = reader.before_prompt("schedule", include_follow_up=True)["hits"]
        self.assertNotIn("follow_up", hit)

    def test_ambiguous_and_scoped(self):
        for client in (self.a, self.b, self.other):
            client.capture("same", "Review", messages(client.source))
        result = self.b.read("@Review")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(len(result["choices"]), 2)
        self.assertEqual(self.b.read("same", source="adapter:alpha")["messages"][0]["text"], self.a.source)
        with self.assertRaises(ValueError):
            self.b.read("same", source="adapter:gamma")

    def test_replay_edit_and_revoke(self):
        data = messages("first", "second")
        self.a.capture("x", "Title", data)
        self.assertEqual(self.a.capture("x", "Title", data)["unchanged"], 2)
        page = self.b.read("x", budget=4)
        data[-1]["text"] = "edited"
        self.a.capture("x", "Title", data)
        with self.assertRaises(ValueError):
            self.b.read("x", cursor=page["next_cursor"])
        self.db.revoke(page["messages"][0]["id"])
        self.a.capture("x", "Title", data)
        self.assertEqual([r["text"] for r in self.b.read("x")["messages"]], ["edited"])

    def test_packet_is_not_evidence(self):
        self.a.capture("x", "T", messages('{"schema":"memory.handoff/1"}', "normal"))
        self.assertEqual(self.b.read("x")["message_count"], 1)

    def test_stdio_recovers_and_never_trusts_project(self):
        good = dict(schema="memory.client/1", op="capture", conversation_id="x",
                    title="hello", messages=messages("data"))
        requests = [good, dict(good, project="other"), dict(good, messages=messages("a")*2),
                    dict(schema="memory.client/1", op="search", project="other"),
                    dict(schema="memory.client/1", op="read", reference="@hello")]
        out = io.StringIO()
        serve(self.a, io.StringIO("bad\n"+"\n".join(map(json.dumps, requests))), out)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([x["ok"] for x in replies], [False, True, False, False, False, True])
        self.assertEqual(replies[-1]["data"]["messages"][0]["text"], "data")

    def test_bound_accounts_and_inline_references(self):
        src = self.root / "account.json"
        url = "https://chatgpt.com/c/shared"
        for alias in ("edu", "home"):
            data = chat([alias], "shared")
            data["title"] = "架构评审"
            src.write_text(json.dumps(data))
            self.db.import_file(src, "personal", binding=alias)
        same_title = chat(["wrong"], "other")
        same_title["title"] = "shared"
        src.write_text(json.dumps(same_title))
        self.db.import_file(src, "personal", binding="home")
        self.assertEqual(len(self.a.read(url)["choices"]), 2)
        client = SharedMemory(self.db, "personal", "test", read_sources=["chatgpt:home"])
        for prompt in ("请接着@架构评审，继续", "把 @[架构评审] 从头读完", "继续 " + url):
            result = client.before_prompt(prompt)
            self.assertEqual([m["text"] for m in result["messages"]], ["home"])
        self.assertEqual(client.before_prompt("联系 a@b.example")["method"], "lexical")
        self.assertEqual(client.before_prompt("@甲 和 @乙")["status"], "multiple_references")
        with self.assertRaises(ValueError):
            client.read(url, source="chatgpt:edu")
        with self.assertRaises(ValueError):
            self.db.import_file(src, "personal", binding="bad:alias")

    def test_url_never_matches_title_only(self):
        src = self.root / "account.json"
        data = chat(["false positive"], "other")
        data["title"] = "absent"
        src.write_text(json.dumps(data))
        self.db.import_file(src, "personal")
        with self.assertRaises(ValueError):
            self.b.before_prompt("看 https://chatgpt.com/c/absent 这次谈话")

    def test_short_lookup_and_unrelated_attribute(self):
        self.a.capture("device", "plan", messages("显示器支架固定在桌面，不能打孔。"))
        self.assertFalse(self.b.recall("显示器刷新率是多少")["hits"])
        for query in ("支架", "显示器", "显示器支架怎么固定"):
            hit, = self.b.recall(query)["hits"]
            self.assertEqual(hit["conversation_id"], "device")
        self.assertEqual(self.b.before_prompt("支架", mode="strict_blind")["hits"], [])

    def test_shared_classifier_does_not_confirm_an_unrelated_attribute(self):
        cases = [
            ("咖啡机每周清洗一次。", "咖啡机一次能出几杯？", "咖啡机怎么清洗？"),
            ("投影仪有一个备用遥控器。", "投影仪一个月用多少电？", "投影仪备用遥控器在哪？"),
            ("烘干机和一台风扇共用插座。", "烘干机一台售价多少钱？", "烘干机共用哪个插座？"),
            ("净水器需要每周更换一支滤芯。", "净水器一支水管有多长？", "净水器如何更换滤芯？"),
        ]
        for i, (body, _, _) in enumerate(cases):
            self.a.capture(str(i), "设备", messages(body))
        for i, (_, unrelated, related) in enumerate(cases):
            self.assertFalse(self.b.recall(unrelated)["hits"], unrelated)
            self.assertEqual(self.b.recall(related)["hits"][0]["conversation_id"], str(i))
        self.assertEqual(self.b.recall("一次")["hits"][0]["conversation_id"], "0")
        self.a.capture("mask", "用品", messages("一次性口罩"))
        self.assertEqual(self.b.recall("一次性口罩在哪里")["hits"][0]["score"], 4)

    def test_score_only_evidence_in_one_excerpt(self):
        unrelated = "缓存" + "甲"*800 + "队列" + "乙"*800 + "超时"
        self.a.capture("split", "split", messages(unrelated))
        query = "缓存队列超时"
        self.assertFalse(self.b.recall(query)["hits"])
        body = "缓存" + "ß"*795 + "缓存队列超时需要重试" + "终"*600
        self.a.capture("near", "near", messages(body))
        hit, = self.b.recall(query)["hits"]
        self.assertEqual(hit["conversation_id"], "near")
        self.assertEqual(hit["score"], 5)
        self.assertIn(query, hit["text"])
        self.assertEqual(hit["text"], body[hit["offset"]:hit["offset"]+400])
        self.assertEqual(hit["length"], len(body))

    def test_identifier_fragments_do_not_match_even_at_excerpt_edges(self):
        terms = ("find_item", "v1.2", "src/queue.py", "build-10")
        self.a.capture("wrong", "wrong", messages(
            "find_item_backup prefind_item v1.20 src/queue.pyc build-100",
            " " * 391 + "find_item_backup",
            " " * 199 + "xfind_item"))
        for term in terms:
            self.assertFalse(self.b.recall(term)["hits"], term)
        self.a.capture("right", "right", messages(
            "调用 find_item()，版本 v1.2，在 lib/src/queue.py:55 查看 build-10。"))
        for term in (*terms, "queue.py", "SRC\\QUEUE.PY"):
            hit, = self.b.recall(term)["hits"]
            self.assertEqual(hit["conversation_id"], "right")

    def test_word_boundaries_do_not_inflate_confidence(self):
        self.a.capture("other", "other", messages("catalog " + " "*389 + "bobcat " + " "*210 + "rabbit"))
        hit, = self.b.recall("cat rabbit")["hits"]
        self.assertEqual(hit["score"], 2)
        self.a.capture("code", "code", messages("在 src/queue.py 里查 find_item 函数"))
        self.assertEqual(self.b.recall("src/queue.py")["hits"][0]["conversation_id"], "code")
        self.assertEqual(self.b.recall("find_item")["hits"][0]["conversation_id"], "code")
