import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from memory.archive import Archive
from memory.shared import SharedMemory
from tests.test_shared import messages
from tests.test_watch import meta, turn
from tools.prompt_recall import claude, common, gemini
from tools.prompt_recall.prepare import prepare
from tools.session_start.startup import identity
from tests.test_archive import chat


class PolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = Archive(self.root / "personal.db")
        self.reader = SharedMemory(self.db, "shared", "target", read_sources=["adapter:a"])
        for project, source, content in [("shared", "a", "public"), ("shared", "b", "different"),
                                         ("other", "c", "private")]:
            SharedMemory(self.db, project, source).capture("same", "Review", messages("Topic "+content, "end"))

    def test_budget_includes_notice_references_and_late_match(self):
        writer = SharedMemory(self.db, "shared", "a")
        for term, filler in (("跨月召回", "中文"), ("find_item", "long text ")):
            body = filler*500 + term + " " + filler*500
            for i in range(3):
                writer.capture(str(i), "demo", messages(body, "答"*500, "改为绿色"+"尾"*500, "好"*500))
            for expanded in (False, True):
                result = common._evidence(self.reader, term, "new", expanded, True)
                context = common._NOTICE + common._pack(result)
                self.assertLessEqual(common._estimate(context), 800 if expanded else 500)
                self.assertEqual(result["source"], writer.source)
                self.assertEqual(result["title"], "demo")
                rows = result["messages"]
                self.assertEqual(len(rows), 4 if expanded else 1)
                hit = rows[0]
                self.assertIn(term, hit["text"])
                self.assertTrue(hit["truncated"])
                self.assertEqual(hit["length"], len(body))
                self.assertEqual(hit["text"], body[hit["offset"]:hit["offset"]+len(hit["text"])])
                if expanded:
                    self.assertIn("改为绿色", rows[2]["text"])

    def test_late_correction_follows_contiguous_authorized_turns(self):
        writer = SharedMemory(self.db, "shared", "a")
        turns = messages("launch_274 银杉项目航班编号为 HX47", "收到",
                         "下一项", "已记录", "更正：银杉项目航班编号改为 HX52", "好",
                         "更正：银杉项目航班编号改为 HX63", "收到",
                         "更正：其他项目航班编号改为 HX99", "好",
                         "更正：银杉项目航班编号改为 HX77 可以吗？", "好",
                         "更正：银杉项目航班编号改为 HX88 如果延期", "好")
        writer.capture("late", "Late", turns)
        data = common._evidence(self.reader, "launch_274", None, True, True)
        self.assertEqual([r["text"] for r in data["messages"]], [turns[0]["text"], turns[6]["text"]])
        self.assertIn("later user correction", data["coverage"])
        self.assertLessEqual(common._estimate(common._context(data)), 800)
        self.assertNotIn("HX63", str(common._evidence(self.reader, "launch_274", None, True, False)))
        self.db.revoke(data["messages"][-1]["id"])
        self.assertIn("HX52", str(common._evidence(self.reader, "launch_274", None, True, True)))
        linked = writer.read("late")["messages"]
        self.db.revoke(linked[2]["id"])
        self.assertNotIn("HX52", str(common._evidence(self.reader, "launch_274", None, True, True)))

    def test_late_correction_english_and_budget(self):
        writer = SharedMemory(self.db, "shared", "a")
        turns = messages("route_822 the Silverfern flight label is OLD", "OK", "later", "ok",
                         "Correction: The Silverfern flight label is NEW", "ok")
        writer.capture("english", "Review", turns)
        data = common._evidence(self.reader, "route_822", None, True, True)
        self.assertEqual(data["messages"][-1]["text"], turns[4]["text"])
        turns.extend(messages("Correction: The Silverfern flight label is " + "x"*500))
        turns[-1]["id"] = "extra"
        writer.capture("english", "Review", turns)
        self.assertIsNone(common._evidence(self.reader, "route_822", None, True, True))

    def test_compact_excerpt_centers_on_the_complete_identifier(self):
        writer = SharedMemory(self.db, "shared", "a")
        body = "sample find_item_backup " + "甲"*300 + " find_item()"
        writer.capture("code", "code", messages(body))
        data = common._evidence(self.reader, "find_item sample", None, False)
        quote, = data["messages"]
        self.assertIn("find_item()", quote["text"])
        self.assertNotIn("find_item_backup", quote["text"])
        self.assertEqual(quote["text"], body[quote["offset"]:quote["offset"]+len(quote["text"])])

    def test_background_preserves_quote_and_follow_up_before_fitting_whole_entries(self):
        writer = SharedMemory(self.db, "shared", "a")
        writer.capture("fix", "Notes", messages("终端设置", "旧方案", "改用新版", "收到"))
        reader = SharedMemory(self.db, "shared", "target", read_sources=["adapter:a", "profile:shared"])
        small = dict(name="系统", value="Windows", updated_at="2026-12-20")
        large = dict(small, value="甲"*950)
        with patch.object(reader, "recall", side_effect=AssertionError):
            preview = common._evidence(reader, "@[Notes]", "new", True)
        self.assertNotIn("profile", preview)
        for expanded in (False, True):
            original = common._evidence(reader, "终端设置", "new", expanded, True)
            result = reader.recall("终端设置")
            with patch.object(reader, "recall", return_value=dict(result, profile=[large, small])):
                data = common._evidence(reader, "终端设置", "new", expanded, True)
            self.assertEqual(data, dict(original, profile=[small]))
            text = common._NOTICE + common._PROFILE_NOTICE + common._pack(data)
            self.assertLessEqual(common._estimate(text), 800 if expanded else 500)
            if expanded:
                self.assertIn("改用新版", text)

    def test_title_only_from_authorized_match(self):
        for binding, title in (("a", "评审"*50), ("b", "SECRET")):
            SharedMemory(self.db, "shared", binding).capture("plan", title, messages("决策依据"))
        result = common._evidence(self.reader, "决策依据", "new", False)
        self.assertEqual(result["title"], ("评审"*50)[:59] + "…")
        self.assertNotIn("SECRET", common._pack(result))
        self.assertEqual(result["messages"][0]["text"], "决策依据")

    def test_all_routes_apply_scope(self):
        for op, args in [("search", dict(query="Topic")), ("before_prompt", dict(prompt="Topic"))]:
            result = self.reader.request(dict(schema="memory.client/1", op=op, **args))
            self.assertEqual([i["text"] for i in result["hits"]], ["Topic public"])
        self.assertEqual(self.reader.read("@Review")["messages"][0]["text"], "Topic public")
        for row in self.db.search("Topic")["hits"]:
            req = dict(schema="memory.client/1", op="expand", id=row["id"])
            if row["source"] == "adapter:a":
                self.assertEqual(len(self.reader.request(req)["messages"]), 2)
            else:
                with self.assertRaises(ValueError):
                    self.reader.request(req)

    def test_host_blind_cannot_be_overridden_by_prompt(self):
        b = SharedMemory(self.db, "shared", "target", blind=True)
        self.assertEqual(b.before_prompt("@Review", mode="normal")["status"], "disabled")
        for op in ("read", "search", "expand"):
            with self.assertRaises(ValueError):
                b.request(dict(schema="memory.client/1", op=op, **{
                    "read": {"reference": "same"}, "search": {}, "expand": {"id": "m1"}}[op]))


class LocalPipeline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.home = self.root / "home"
        logs = self.root / "logs"
        logs.mkdir()
        (logs/"a.jsonl").write_bytes(meta()+turn("语义检索 benchmark ALLOWED"))
        self.git("init", "-q", "-b", "main", str(self.repo))
        self.git("-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                 "user.email=fixture@example.invalid", "commit", "-qm", "A", "--allow-empty")
        result = subprocess.run([sys.executable, "-B", "-m", "memory", "--home", str(self.home),
                                 "watch", str(logs), "--binding", "test", "--once"],
                                capture_output=True, check=True, timeout=10)
        self.assertEqual(json.loads(result.stdout)["files"][0]["state"], "synced")
        db = Archive(self.home/"personal.db")
        SharedMemory(db, "personal", "private").capture("s", "hidden", messages("语义检索 SECRET"))
        self.policy = self.root / "permit.json"
        self.event = dict(hook_event_name="UserPromptSubmit", session_id="fixture",
                          cwd=str(self.repo), prompt="比较语义检索性能")
        self.permit = dict(destination="claude-code", mode="normal", session_id="fixture",
                           expires=int(time.time())+300, database=str(db.path),
                           checkout=identity(self.repo), project="personal", sources=["codex:test"])

    def git(self, *args):
        # Preserve empty Git config values across Windows environment patches.
        subprocess.run(["git", *args], check=True, capture_output=True, env=os.environ.copy())

    def submit(self, script=claude, **changes):
        self.policy.write_text(json.dumps(self.permit), encoding="utf8")
        return self.run_hook(script, **changes)

    def run_hook(self, script, **changes):
        out = subprocess.run([sys.executable, "-I", "-B", script.__file__, str(self.policy)],
                             input=json.dumps(self.event | changes).encode(), capture_output=True,
                             cwd=self.repo, check=True, timeout=5)
        self.assertNotIn(b"SECRET", out.stdout+out.stderr)
        return json.loads(out.stdout)

    def test_profile_only_requires_project_grant_and_normal_mode(self):
        db = Archive(self.home / "personal.db")
        db.set_profile("personal", "系统", "Windows", ["终端"])
        self.event["prompt"] = "终端如何配置？"
        self.assertEqual(self.submit(), {})
        self.permit.update(sources=["profile:other"])
        self.assertEqual(self.submit(), {})
        self.permit.update(sources=["profile:personal"], mode="strict_blind")
        self.assertEqual(self.submit(), {})
        self.permit.update(mode="normal")
        context = self.submit()["hookSpecificOutput"]["additionalContext"]
        self.assertIn(common._PROFILE_NOTICE, context)
        data = json.loads(context.splitlines()[-1])
        self.assertEqual(data["messages"], [])
        self.assertEqual(data["profile"][0]["value"], "Windows")
        db.forget_profile("personal", "系统")
        self.assertEqual(self.submit(), {})

    def test_prepared_session_combines_chatgpt_correction_and_profile(self):
        self.seed_accounts()
        db = Archive(self.home / "personal.db")
        db.set_profile("personal", "环境", "本地运行", ["语义检索"])
        options = dict(home=self.home, checkout=self.repo, destination="gemini-cli",
                       binding="demo", session="fixture", follow_up=True,
                       sources=["chatgpt:home", "profile:personal"])
        with self.assertRaises(ValueError):
            prepare(self.repo / "permit.json", **options)
        with self.assertRaises(ValueError):
            prepare(self.policy, **(options | {"sources": ["profile:other"]}))
        prepare(self.policy, **options)
        with self.assertRaises(FileExistsError):
            prepare(self.policy, **options)
        self.event["hook_event_name"] = "BeforeAgent"
        self.assertEqual(self.run_hook(gemini, session_id="other"), {})
        for value in ("本地运行", "离线优先"):
            db.set_profile("personal", "环境", value, ["语义检索"])
            context = self.run_hook(gemini)["hookSpecificOutput"]["additionalContext"]
            data = json.loads(context.splitlines()[-1])
            self.assertEqual([p["value"] for p in data["profile"]], [value])
            self.assertEqual(data["source"], "chatgpt:home")
            self.assertIn("修正后采用蓝色", context)
            self.assertLessEqual(common._estimate(context), 800)

    def test_prompt_pipeline_and_scope(self):
        result = self.submit()["hookSpecificOutput"]
        self.assertEqual(result["hookEventName"], "UserPromptSubmit")
        self.assertIn("ALLOWED", result["additionalContext"])
        self.assertEqual(self.submit(session_id="other"), {})
        self.assertEqual(self.submit(prompt="晚饭吃什么"), {})
        self.assertEqual(self.submit(prompt="@file 语义检索"), {})
        self.git("-C", str(self.repo), "switch", "-qc", "other")
        self.assertEqual(self.submit(), {})

    def test_policy_failure_is_nonblocking(self):
        for key, value in (("mode", "strict_blind"), ("sources", []), ("expires", 1),
                           ("destination", "unknown"), ("database", str(self.root / "missing.db"))):
            old = self.permit[key]
            self.permit[key] = value
            self.assertEqual(self.submit(), {})
            self.permit[key] = old
        self.assertFalse((self.root/"missing.db").exists())

    def test_gemini_before_agent_chatgpt_export(self):
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps(chat(["语义检索 ORIGINAL"])), encoding="utf8")
        Archive(self.home / "personal.db").import_file(fixture, "personal")
        self.event.update(hook_event_name="BeforeAgent", timestamp="2026-12-19T00:00:00Z")
        self.assertEqual(self.submit(gemini), {})
        self.permit.update(destination="gemini-cli", binding="demo", sources=["chatgpt"])
        result = self.submit(gemini)["hookSpecificOutput"]
        self.assertIn("ORIGINAL", result["additionalContext"])
        self.assertNotIn("ALLOWED", result["additionalContext"])
        self.assertEqual(self.submit(gemini, session_id="wrong"), {})
        self.assertEqual(self.submit(gemini, prompt="今天吃什么"), {})
        self.assertIn("systemMessage", self.submit(gemini, hook_event_name="AfterAgent"))

    def seed_accounts(self):
        for account, answer in [("home", "修正后采用蓝色"), ("school", "SECRET")]:
            fixture = self.root / (account + ".json")
            fixture.write_text(json.dumps(dict(chat(["语义检索方案", answer, "尾"*2200]),
                                               title="Design review")), encoding="utf8")
            Archive(self.home / "personal.db").import_file(fixture, "personal", binding=account)
        self.permit.update(sources=["chatgpt:home"], expanded_context=True)

    def test_neighbor_recall_and_revoke(self):
        self.seed_accounts()
        context = self.submit()["hookSpecificOutput"]["additionalContext"]
        data = json.loads(context.split("\n")[-1])
        self.assertEqual([m["text"] for m in data["messages"]], ["语义检索方案", "修正后采用蓝色"])
        self.permit["expanded_context"] = False
        self.assertNotIn("修正后", self.submit()["hookSpecificOutput"]["additionalContext"])
        self.permit["expanded_context"] = True
        Archive(self.home / "personal.db").revoke(data["messages"][1]["id"])
        self.assertNotIn("修正后", self.submit()["hookSpecificOutput"]["additionalContext"])

    def test_web_follow_up_never_bridges_revoked_turn(self):
        from tests.test_web_archive import GPT, ORIGIN, snapshot
        from tools.web_archive.host import Writer
        policy = self.root / "web.json"
        policy.write_text(json.dumps(dict(mode="web-archive", origin=ORIGIN, account="home", url=GPT,
            project="personal", database=self.permit["database"], expires=self.permit["expires"])))
        Writer(policy, ORIGIN).capture(snapshot("跨月召回", "方案甲", "刚才有误", "修正为乙", "后续无关", "其他"))
        self.event.update(hook_event_name="BeforeAgent", prompt="怎么设计跨月召回")
        self.permit.update(destination="gemini-cli", binding="demo", sources=["web:chatgpt:home"],
                           expanded_context=True, include_follow_up=True)

        def exchange():
            payload = self.submit(gemini)["hookSpecificOutput"]["additionalContext"]
            return json.loads(payload.split("\n")[-1])["messages"]
        rows = exchange()
        self.assertEqual([m["text"] for m in rows], ["跨月召回", "方案甲", "刚才有误", "修正为乙"])
        self.event["prompt"] = "方案甲"
        self.assertEqual(exchange(), rows)
        Archive(self.home / "personal.db").revoke(rows[2]["id"])
        self.assertEqual(exchange(), rows[:2])
        self.permit["sources"] = ["web:chatgpt:school"]
        self.assertEqual(self.submit(gemini), {})

    def test_branch_switch_during_read(self):
        self.seed_accounts()
        self.policy.write_text(json.dumps(self.permit), encoding="utf8")
        original = SharedMemory.read

        def switch(client, *args, **kwargs):
            result = original(client, *args, **kwargs)
            self.git("-C", str(self.repo), "switch", "-qc", "switched")
            return result

        with patch.object(Path, "cwd", return_value=self.repo), patch.object(SharedMemory, "read", switch):
            self.assertEqual(claude.render(self.event | dict(prompt="@[c1]"), self.policy), {})
        self.assertNotEqual(identity(self.repo), self.permit["checkout"])

    def test_gemini_scoped_previews(self):
        self.seed_accounts()
        self.event.update(hook_event_name="BeforeAgent")
        self.permit.update(destination="gemini-cli", binding="demo")
        for ref in ("@[Design review]", "继续看 https://chatgpt.com/c/c1", "@[c1]"):
            context = self.submit(gemini, prompt=ref)["hookSpecificOutput"]["additionalContext"]
            data = json.loads(context.split("\n")[-1])
            self.assertTrue(data["more"])
            self.assertIsNone(data["remote_complete"])
            self.assertIn("修正后", context)
        for prompt in ("@file 语义检索", "/file 语义检索", "@[missing] 语义检索",
                       "@[c1] @[other] 语义检索", "@[语义检索"):
            self.assertEqual(self.submit(gemini, prompt=prompt), {})
        self.permit["sources"].append("chatgpt:school")
        self.assertEqual(self.submit(gemini, prompt="@[Design review] 语义检索"), {})

    def test_gemini_turns_and_replay(self):
        self.event.update(hook_event_name="AfterAgent", timestamp="2026-12-19T00:00:00Z",
                          prompt_response="a1", stop_hook_active=False)
        self.permit.update(destination="gemini-cli", mode="archive", binding="demo")
        del self.permit["sources"]
        self.assertEqual(self.submit(gemini), {})
        self.assertEqual(self.submit(gemini), {})
        self.assertEqual(self.submit(gemini, prompt="q2", prompt_response="a2",
                                     timestamp="2026-12-19T00:01:00Z"), {})
        for change in [dict(prompt="conflict"), dict(prompt="[CTX_INJECT copied]"),
                       dict(stop_hook_active=True), dict(session_id="mismatch")]:
            self.assertIn("systemMessage", self.submit(gemini, **change))
        db = Archive(self.home/"personal.db")
        reader = SharedMemory(db, "personal", "later", read_sources=["adapter:gemini-cli.demo"])
        page = reader.read("fixture")
        self.assertEqual([r["text"] for r in page["messages"]], [self.event["prompt"], "a1", "q2", "a2"])
        self.assertEqual(self.submit(gemini, hook_event_name="BeforeAgent"), {})
        self.permit.update(mode="normal", sources=["adapter:gemini-cli.demo"])
        self.assertEqual(self.submit(gemini, hook_event_name="BeforeAgent"), {})
