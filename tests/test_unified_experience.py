"""Tests for unified multi-mode search, MCP tools, natural corrections, export, bind/unbind, and auto-sync."""
from contextlib import closing, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
import zipfile

from memory import auto_profile, cli, coding, coding_hooks as hooks, discovery, exchange, export, history, shared
from memory.archive import Archive
from tests import test_history
from tests.test_history import GPT
from tests.test_mcp import call, request, value
from tests.test_web_archive import GEMINI, ORIGIN, frame, host, snapshot
from tools.web_archive import setup_windows as setup
from tools.web_archive.manager import manage


class UnifiedExperienceTests(unittest.TestCase):
    def setUp(self):
        test_history.History.setUp(self)
        self.other = self.base / "other"
        self.other.mkdir()

    def save_coding(self, work, app, sid, prompt, reply, turn_id="t"):
        hooks.handle(coding.folder(work), work, app,
                     dict(cwd=str(work), session_id=sid, hook_event_name="UserPromptSubmit",
                          prompt=prompt, turn_id=turn_id))
        hooks.handle(coding.folder(work), work, app,
                     dict(cwd=str(work), session_id=sid, hook_event_name="Stop",
                          last_assistant_message=reply, turn_id=turn_id))

    def mcp_session(self, work, name="claude"):
        root = coding.folder(work)
        grant = exchange.permission(root, name)
        session = coding.CodingSession(root, name, grant)
        session.handle(request(0, "initialize", protocolVersion="2024-11-05"))
        session.handle(dict(jsonrpc="2.0", method="notifications/initialized"))
        return session

    def test_old_conversations_and_local_corrections_keep_their_real_position(self):
        root = coding.folder(self.work)
        arc = Archive(root / "personal.db")
        source = exchange.chat_source("codex")
        def records(_):
            for i in range(213):
                title = "Early decision" if i == 0 else f"Recent {i}"
                stamp = "2025-01-02T00:00:00Z" if not i else "2026-01-02T00:00:00Z"
                yield source, (f"turn-{i}", title, [
                    ("user", None, "user", f"original prompt {i}", stamp, 0, False),
                    ("reply", "user", "assistant", f"reply {i}", stamp, 1, False),
                ])
        arc._ingest("coding", source, records)
        def early():
            return exchange.unified_catalog("default", root, query="Early decision", platform="codex")
        self.assertEqual(early()["platforms"]["codex"], 213)
        old, = early()["conversations"]
        row, = manage(self.permit, dict(action="history", site="codex", query="Early decision", before=0))["entries"]
        manage(self.permit, dict(action="correct", id=row["id"], text="Revised in December."))
        self.assertEqual(early()["conversations"], [old])
        latest = exchange.recent_conversations("default", root, limit=1)[0]
        self.assertNotEqual(latest["conversation_id"], old["conversation_id"])
        info = exchange.unified_get("default", old["conversation_id"], root)
        self.assertEqual(info["message_count"], 2)
        self.assertEqual(info["sample_messages"][0]["text"], "original prompt 0")
        full = exchange.unified_read("default", old["conversation_id"], root)
        self.assertTrue(full["messages"][-1]["local_note"])
        self.assertEqual(full["messages"][0]["text"], "original prompt 0")

    def test_unified_mcp_search_modes_catalog_get_and_isolation(self):
        # 1) Seed Web ChatGPT (strictly scoped) + Web Gemini (bound) + Coding (local & other workspace).
        permit_path = self.web / "permit.json"
        host.Writer(permit_path, ORIGIN, GPT, continuous=True,
                    gemini_digest=self.permit.chatgpt_digest).capture(
            snapshot("Let each neuron keep an internal clock during silent intervals", "Interesting idea"))
        host.Writer(permit_path, ORIGIN, GEMINI, continuous=True,
                    gemini_digest=self.permit.gemini_digest).capture(
            snapshot("海棠计划的主题色是灰蓝色", "收到", url=GEMINI))
        self.save_coding(self.work, "codex", "s_codex", "Project maple_410 uses PostgreSQL", "noted")
        self.save_coding(self.other, "claude", "s_other", "Project oak_820 deploy port is 9042", "ok")

        session = self.mcp_session(self.work, "claude")
        tool_names = {t["name"] for t in session.handle(request(1, "tools/list"))["result"]["tools"]}
        self.assertTrue({"memory_search", "memory_get", "memory_catalog", "memory_expand", "memory_read"} <= tool_names)

        # 2) Lightweight catalog spans ChatGPT, Gemini, Codex, and other-workspace Claude.
        catalog = value(session.handle(request(2, "tools/call", name="memory_catalog", arguments={})))
        self.assertTrue({"chatgpt", "gemini", "codex", "claude"} <= set(catalog["platforms"]))
        self.assertGreaterEqual(len(catalog["conversations"]), 4)

        # 3) Keyword search across web & coding + platform filter.
        kw = value(session.handle(request(3, "tools/call", name="memory_search",
                                          arguments=dict(query="PostgreSQL", mode="keyword"))))
        self.assertTrue(any("maple_410" in h["text"] and h["platform"] == "codex" for h in kw["hits"]))

        gpt_only = value(session.handle(request(4, "tools/call", name="memory_search",
                                                arguments=dict(query="neuron", platform="chatgpt"))))
        self.assertEqual(len(gpt_only["hits"]), 1)
        self.assertEqual(gpt_only["hits"][0]["platform"], "chatgpt")
        web_mid = gpt_only["hits"][0]["id"]
        self.assertTrue(web_mid.startswith("web:"))

        # 4) Fuzzy search matches misspelled English ("neruon") and non-contiguous Chinese ("海棠主题").
        fuzzy_en = value(session.handle(request(5, "tools/call", name="memory_search",
                                                arguments=dict(query="neruon clock", mode="fuzzy"))))
        self.assertTrue(any("neuron" in h["text"] for h in fuzzy_en["hits"]))
        fuzzy_zh = value(session.handle(request(6, "tools/call", name="memory_search",
                                                arguments=dict(query="海棠主题", mode="fuzzy"))))
        self.assertTrue(any("灰蓝色" in h["text"] for h in fuzzy_zh["hits"]))

        # 5) Record ID lookup via memory_get (cross-store web message + conversation) & memory_expand.
        got = value(session.handle(request(7, "tools/call", name="memory_get", arguments=dict(id=web_mid))))
        self.assertEqual(got["kind"], "message")
        self.assertEqual(got["platform"], "chatgpt")
        self.assertIn("internal clock", got["text"])

        expanded = value(session.handle(call(8, "expand", id=web_mid, radius=1)))
        self.assertEqual(len(expanded["messages"]), 2)
        self.assertEqual(expanded["messages"][1]["text"], "Interesting idea")

        # 6) Time-range query across unified stores.
        timed = value(session.handle(request(9, "tools/call", name="memory_search",
                                             arguments=dict(after="2020-01-01T00:00:00Z", before="2035-01-01T00:00:00Z"))))
        self.assertTrue(any("maple_410" in h["text"] for h in timed["hits"]))

        # 7) Switching workspace to private IMMEDIATELY blocks web & other-workspace access.
        (coding.folder(self.work) / "sharing-group").write_text("private", encoding="utf8")
        priv_catalog = value(session.handle(request(10, "tools/call", name="memory_catalog", arguments={})))
        self.assertNotIn("chatgpt", priv_catalog["platforms"])
        self.assertNotIn("gemini", priv_catalog["platforms"])
        self.assertTrue(session.handle(request(11, "tools/call", name="memory_get",
                                               arguments=dict(id=web_mid)))["result"]["isError"])

    def test_natural_corrections_and_auto_profile_recognition(self):
        # Natural Chinese & English corrections without rigid "更正：" prefix.
        cases = [
            ("c1", "海棠计划的主题色定为橙色", "算了，还是用蓝色吧。", "之前海棠计划的主题色是什么？", "蓝色"),
            ("c2", "项目 cedar_727 的交付编号是 ticket_318", "不用 ticket_318 了，换成 ticket_921。",
             "项目 cedar_727 的交付编号是什么？", "ticket_921"),
            ("c3", "Project oak_401 release code is rel_104", "Actually, let's switch to rel_889 instead.",
             "What is the release code for project oak_401?", "rel_889"),
            ("c4", "Project pine_210 database is MySQL", "Never mind, changed to PostgreSQL.",
             "What database does project pine_210 use?", "PostgreSQL"),
        ]
        for key, early, late, query, expected in cases:
            self.save_coding(self.work, "claude", key, early, "好", turn_id="t1")
            self.save_coding(self.work, "claude", key, late, "收到", turn_id="t2")
            res = hooks.handle(coding.folder(self.other), self.other, "codex",
                               dict(cwd=str(self.other), session_id="new", hook_event_name="UserPromptSubmit",
                                    prompt=query))
            self.assertIn(expected, str(res), (key, res))

        # Uncertain / hypothetical phrasing must NOT be accepted as confirmed correction.
        self.assertIsNone(shared.correction_parts("如果改成蓝色会怎样？"))
        self.assertIsNone(shared.correction_parts("Could we switch to rel_999?"))

        # Expanded auto_profile extraction (tools, plain-language style, English, updates).
        arc = Archive(self.base / "prof.db")
        with closing(arc._connect()) as db, db:
            auto_profile.maintain(db, "demo", "m1", "我常用 VS Code")
            auto_profile.maintain(db, "demo", "m2", "以后别用黑话，说大白话。")
            auto_profile.maintain(db, "demo", "m3", "Please reply in English.")
            auto_profile.maintain(db, "demo", "m4", "其实，我常用 Cursor")
            auto_profile.maintain(db, "demo", "m5", "如果我常用 Linux 呢？")
        items = {e["name"]: e["value"] for e in arc.list_profile("demo")}
        self.assertEqual(items["常用工具"], "Cursor")
        self.assertEqual(items["回复风格"], "说大白话，不用黑话")
        self.assertEqual(items["回复语言"], "English")
        self.assertNotIn("操作系统", items)

    def test_in_thread_correction_and_chatgpt_style_zip_export(self):
        # Capture web chat + coding chat + personal profile + original attachment.
        permit_path = self.web / "permit.json"
        host.Writer(permit_path, ORIGIN, GPT, continuous=True,
                    gemini_digest=self.permit.chatgpt_digest).capture(
            snapshot("项目 cedar_501 颜色为橙色", "收到"))
        Archive(self.permit.database).set_profile(self.permit.project, "回复风格", "说大白话", [])
        self.save_coding(self.work, "codex", "s_exp", "Project spruce_333 uses SQLite", "confirmed")

        # Record a confirmed correction directly on the web conversation via manager.
        row, = manage(self.permit, dict(action="history", site="chatgpt", query="cedar_501", before=0))["entries"]
        res = manage(self.permit, dict(action="correct", id=row["id"], text="cedar_501 颜色改为青绿色"))
        self.assertIn("青绿色", res["correction"]["text"])
        recalled = self.permit.recall(GEMINI, "项目 cedar_501 颜色是什么？", automatic=True,
                                      continuous=True, gemini_digest=self.permit.gemini_digest)
        self.assertIn("青绿色", recalled["text"])

        # Export full portable ZIP and verify ChatGPT-compatible JSON, Markdown, and manifest.
        out_zip = self.base / "backup.zip"
        manifest = export.export_zip(out_zip, permit=self.permit)
        self.assertEqual(manifest["schema"], "memory.export/1")
        self.assertEqual(manifest["counts"]["profile_entries"], 1)
        self.assertGreaterEqual(manifest["counts"]["conversations"], 2)
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            self.assertTrue({"manifest.json", "profile.json", "conversations.json", "memories.md"} <= names)
            self.assertTrue(any(n.startswith("conversations/") and n.endswith(".md") for n in names))
            convs = json.loads(zf.read("conversations.json").decode("utf8"))
            self.assertTrue(all("mapping" in c and "current_node" in c and "messages" in c for c in convs))
            self.assertIn("说大白话", zf.read("memories.md").decode("utf8"))
            # Verify exported conversations.json is compatible with ChatGPT parser.
            from memory.web_import import _gpt
            parsed = _gpt(convs[0], (None, {}, ""))
            self.assertTrue(parsed[2])

        # Verify CLI `mem export` works end-to-end.
        cli_zip = self.base / "cli-backup.zip"
        args = cli.parser().parse_args(["--home", str(self.base / "vault"), "export", str(cli_zip)])
        cli_res = cli.execute(args)
        self.assertTrue(cli_zip.is_file())
        self.assertGreaterEqual(cli_res["counts"]["conversations"], 1)

    def test_ui_bind_unbind_toggle_coding_auto_sync_and_optional_email_setup(self):
        permit_path = self.web / "permit.json"
        def serve_op(ev):
            out = BytesIO()
            host.serve(permit_path, ORIGIN, BytesIO(frame(ev)), out)
            return json.loads(out.getvalue()[4:])

        # Unbind Gemini and ChatGPT, then rebind Gemini with a new digest via UI ops.
        res = serve_op({"op": "unbind-gemini"})
        self.assertEqual(res["status"], "binding")
        self.assertIsNone(res["gemini_digest"])
        self.assertEqual(serve_op({"op": "unbind-chatgpt"})["status"], "binding")
        self.assertFalse((self.web / "chatgpt.sha256").exists())

        new_digest = "c" * 64
        rebound = serve_op({"op": "bind-gemini", "digest": new_digest})
        self.assertEqual(rebound["gemini_digest"], new_digest)

        # Refresh permit and test codingStatus + toggleCoding + automatic history sync!
        self.permit = host.Permit(permit_path, ORIGIN)
        fake_home = self.base / "userhome"
        codex_log = fake_home / ".codex/sessions/2026/rollout-demo.jsonl"
        codex_log.parent.mkdir(parents=True)
        codex_log.write_text("\n".join(map(json.dumps, [
            dict(type="session_meta", payload=dict(id="auto-hist", cwd=str(self.work))),
            dict(type="response_item", timestamp="2025-03-17T08:00:00Z", payload=dict(type="message", role="user",
                 content=[dict(type="input_text", text="Auto synced codex history juniper_771")])),
            dict(type="response_item", timestamp="2025-03-17T08:01:00Z", payload=dict(type="message", role="assistant",
                 content=[dict(type="output_text", text="synced_token_994")])),
        ])), encoding="utf8")

        with patch.object(Path, "home", return_value=fake_home), patch.dict(
                os.environ, CODEX_HOME="", CLAUDE_CONFIG_DIR="", XDG_DATA_HOME=""):
            off = manage(self.permit, dict(action="toggleCoding", client="codex", enabled=False))
            self.assertFalse(off["clients"]["codex"]["enabled"])
            on = manage(self.permit, dict(action="toggleCoding", client="codex", enabled=True, sync=True))
            self.assertTrue(on["clients"]["codex"]["enabled"])
            self.assertEqual(on["synced"]["imported"], 2)
            # Imported history is IMMEDIATELY in the unified recall pool for Gemini!
            hit = self.permit.recall(GEMINI, "juniper_771", automatic=True, continuous=True,
                                     gemini_digest=new_digest)
            self.assertIn("synced_token_994", hit["text"])

        # Windows setup allows blank Gemini email and one-click coding grants.
        desktop = self.base / "DesktopApp"
        if all(str(p).isascii() for p in (desktop, sys.executable, setup.SOURCE)):
            with patch.object(setup, "register"):
                ext_dir = setup.install(desktop, "", False, [], connect_coding=["codex", "claude"])
            self.assertTrue((ext_dir / "icons/icon128.png").is_file())
            pol = json.loads((desktop / "data/permit.json").read_bytes())
            self.assertNotIn("gemini_digest", pol)
            self.assertTrue((exchange.home() / "coding/grant-codex.json").is_file())

        # Frozen coding hook installation is supported (no longer refused).
        frozen_work = self.base / "frozen_repo"
        frozen_work.mkdir()
        with patch.object(sys, "frozen", True, create=True), redirect_stdout(StringIO()):
            coding.main(["connect", "codex", "--capture", "--install", "--workspace", str(frozen_work)])
        hooks_json = json.loads((frozen_work / ".codex/hooks.json").read_bytes())
        self.assertIn("coding hook codex", hooks_json["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"])

    def test_full_local_activity_recorded_searchable_and_excluded_from_auto_recall(self):
        # 1) Antigravity transcript with tool_calls, GENERIC tool output, and a secret that MUST stay redacted.
        agy_file = self.base / "conv_agy/.system_generated/logs/transcript_full.jsonl"
        agy_file.parent.mkdir(parents=True)
        agy_file.write_text("\n".join(map(json.dumps, [
            dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE", step_index=1,
                 content="<USER_REQUEST>\nFix Windows install path\n</USER_REQUEST>"),
            # Repeated step_index retry (as emitted by Antigravity on retries/compaction) must deduplicate cleanly.
            dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE", step_index=1,
                 content="<USER_REQUEST>\nFix Windows install path\n</USER_REQUEST>"),
            dict(type="PLANNER_RESPONSE", source="MODEL", status="DONE", step_index=2,
                 tool_calls=[dict(name="edit_file", args=dict(Path="tools/web_archive/setup_windows.py",
                                                              Replacement="resolve_install_root_901"))]),
            dict(type="GENERIC", source="MODEL", status="DONE", step_index=3,
                 content="Created At: 2026-12-26T10:00:00Z\nCompleted At: 2026-12-26T10:00:01Z\nMade 1 replacement in setup_windows.py"),
            dict(type="GENERIC", source="MODEL", status="DONE", step_index=4,
                 content="password = leaked_secret_do_not_store"),
            dict(type="PLANNER_RESPONSE", source="MODEL", status="DONE", step_index=5,
                 content="Done adding custom install path."),
        ])), encoding="utf8")
        agy_stats = history.run("antigravity", [agy_file], self.work, apply=True)
        self.assertEqual(agy_stats["imported"], 4)  # user + tool_call + tool_result + assistant (secret dropped)

        # 2) Codex transcript with commentary + function_call + function_call_output.
        codex_file = self.base / "rollout-act.jsonl"
        codex_file.write_text("\n".join(map(json.dumps, [
            dict(type="session_meta", payload=dict(id="cx_act", cwd=str(self.work))),
            dict(type="response_item", payload=dict(type="message", role="user",
                 content=[dict(type="input_text", text="Run benchmark")])),
            dict(type="response_item", payload=dict(type="message", role="assistant", phase="commentary",
                 content=[dict(type="output_text", text="Checking disk_bench_442 now")])),
            dict(type="response_item", payload=dict(type="function_call", call_id="c1", name="shell",
                 arguments=json.dumps(dict(cmd="python -m tests.disk_benchmark")))),
            dict(type="response_item", payload=dict(type="function_call_output", call_id="c1",
                 output="p95_ms: 21.4 under_200ms: true")),
            dict(type="response_item", payload=dict(type="message", role="assistant", phase="final_answer",
                 content=[dict(type="output_text", text="Benchmark passed.")])),
        ])), encoding="utf8")
        cx_stats = history.run("codex", [codex_file], self.work, apply=True)
        self.assertEqual(cx_stats["imported"], 5)

        # 3) Claude Code transcript with tool_use + tool_result.
        claude_file = self.base / "claude-act.jsonl"
        claude_file.write_text("\n".join(map(json.dumps, [
            dict(type="user", sessionId="cl_act", cwd=str(self.work), uuid="u1",
                 message=dict(role="user", content="Verify register.py")),
            dict(type="assistant", sessionId="cl_act", cwd=str(self.work), uuid="a1",
                 message=dict(role="assistant", content=[
                     dict(type="tool_use", id="tu1", name="Read", input=dict(file_path="tools/web_archive/register.py")),
                     dict(type="text", text="Checked Edge registration."),
                 ])),
            dict(type="user", sessionId="cl_act", cwd=str(self.work), uuid="u2", toolUseResult=True,
                 message=dict(role="user", content=[
                     dict(type="tool_result", content="BROWSER_KEYS_EDGE_773 verified"),
                 ])),
        ])), encoding="utf8")
        cl_stats = history.run("claude", [claude_file], self.work, apply=True)
        self.assertEqual(cl_stats["imported"], 4)

        # 4) OpenCode JSON with finish=tool-calls and tool part.
        oc_file = self.base / "oc-act.json"
        oc_file.write_text(json.dumps(dict(
            info=dict(id="oc_act", title="OpenCode test", directory=str(self.work)),
            messages=[
                dict(info=dict(id="m1", role="user"), parts=[dict(type="text", text="Check export")]),
                dict(info=dict(id="m2", role="assistant", finish="tool-calls"), parts=[
                    dict(type="tool", tool="bash", state=dict(input=dict(command="mem export out.zip"), output="EXPORT_OK_559"))]),
                dict(info=dict(id="m3", role="assistant"), parts=[dict(type="text", text="Export works.")]),
            ],
        )), encoding="utf8")
        oc_stats = history.run("opencode", [oc_file], self.work, apply=True)
        self.assertEqual(oc_stats["imported"], 3)

        # 5) Explicit MCP search accurately finds EVERY local tool action across all 4 clients,
        #    while secrets are never stored and automatic prompt recall stays clean (no tool noise).
        session = self.mcp_session(self.work, "codex")
        for needle, expected_plat in (
            ("resolve_install_root_901", "antigravity"),
            ("disk_bench_442", "codex"),
            ("BROWSER_KEYS_EDGE_773", "claude"),
            ("EXPORT_OK_559", "opencode"),
        ):
            res = value(session.handle(request(10, "tools/call", name="memory_search",
                                               arguments=dict(query=needle, role="tool"))))
            self.assertTrue(any(h["platform"] == expected_plat and h["role"] == "tool" for h in res["hits"]),
                            f"Missing {needle} in {res}")

        leaked = value(session.handle(request(11, "tools/call", name="memory_search",
                                              arguments=dict(query="leaked_secret_do_not_store"))))
        self.assertEqual(leaked["hits"], [])

        # Automatic prompt recall MUST NOT inject raw tool-only steps into prompts.
        auto_out = hooks.handle(coding.folder(self.work), self.work, "claude", dict(
            cwd=str(self.work), session_id="fresh_auto", hook_event_name="UserPromptSubmit",
            prompt="resolve_install_root_901"))
        self.assertIsNone(auto_out)
