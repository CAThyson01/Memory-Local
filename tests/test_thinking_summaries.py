"""Tests for extracting, searching, isolating, and backfilling thinking summaries across coding tools."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import patch

from memory import coding, coding_hooks, coding_import, discovery, exchange, history
from memory.archive import Archive
from memory.shared import SharedMemory


class ThinkingSummariesTests(TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = home
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.enterContext(patch.dict(
            os.environ,
            MEMORY_HOME=str(home / "vault"),
            MEMORY_WEB_HOME=str(home / "web"),
            MEMORY_AUTO_SYNC="0",
            MEMORY_MODELS="",
            CODEX_HOME="",
            CLAUDE_CONFIG_DIR="",
            XDG_DATA_HOME="",
            LOCALAPPDATA=str(home / "local"),
        ))
        self.work = home / "workspace"
        (self.work / ".git").mkdir(parents=True)
        self.root = coding.folder(self.work)
        with redirect_stdout(StringIO()):
            coding.main(["connect", "codex", "claude", "antigravity", "opencode",
                         "--global", "--capture", "--workspace", str(self.work)])

    def test_codex_extracts_reasoning_summary_without_encrypted_blob(self):
        log = self.home / ".codex/sessions/rollout-think.jsonl"
        log.parent.mkdir(parents=True)
        rows = [
            {"type": "session_meta", "payload": {"id": "codex-think-1", "cwd": str(self.work)}},
            {"type": "response_item", "timestamp": "2026-12-28T07:45:00Z", "payload": {
                "type": "message", "role": "user", "id": "u1",
                "content": [{"type": "input_text", "text": "优化跨平台召回"}],
            }},
            {"type": "response_item", "timestamp": "2026-12-28T07:45:05Z", "payload": {
                "type": "reasoning", "id": "rs_1",
                "summary": [
                    {"type": "summary_text", "text": "**检查 Antigravity 过滤条件**"},
                    {"type": "summary_text", "text": "**保留普通指令安静表现**"},
                ],
                "encrypted_content": "CIPHERTEXT_SECRET_BLOB_SHOULD_NEVER_BE_SAVED",
            }},
            {"type": "response_item", "timestamp": "2026-12-28T07:45:06Z", "payload": {
                "type": "reasoning", "id": "rs_empty", "summary": [],
                "encrypted_content": "ANOTHER_CIPHERTEXT_BLOB",
            }},
            {"type": "response_item", "timestamp": "2026-12-28T07:45:07Z", "payload": {
                "type": "reasoning", "id": "rs_secret",
                "summary": [{"type": "summary_text", "text": "api_key = sk-1234567890abcdef"}],
            }},
            {"type": "response_item", "timestamp": "2026-12-28T07:45:10Z", "payload": {
                "type": "message", "role": "assistant", "id": "a1",
                "content": [{"type": "output_text", "text": "已修复六端首答接续问题。"}],
            }},
        ]
        log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf8")

        convs = list(coding_import.conversations("codex", log, workspace=self.work, include_activity=True))
        self.assertEqual(len(convs), 1)
        msgs = convs[0][2]
        self.assertEqual([m["role"] for m in msgs], ["user", "tool", "assistant"])
        self.assertIn("[thinking]", msgs[1]["text"])
        self.assertIn("检查 Antigravity 过滤条件", msgs[1]["text"])
        self.assertIn("保留普通指令安静表现", msgs[1]["text"])
        self.assertNotIn("CIPHERTEXT_SECRET_BLOB", json.dumps(msgs))
        self.assertNotIn("sk-1234567890abcdef", json.dumps(msgs))

        # Without include_activity, reasoning is omitted cleanly.
        plain = list(coding_import.conversations("codex", log, workspace=self.work, include_activity=False))[0][2]
        self.assertEqual([m["role"] for m in plain], ["user", "assistant"])

    def test_antigravity_claude_and_opencode_extract_thinking_in_order(self):
        # 1. Antigravity
        agy_log = self.home / "agy_transcript_full.jsonl"
        agy_rows = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "step_index": 1,
             "created_at": "2026-12-28T08:00:00Z", "content": "<USER_REQUEST>\n检查构建脚本\n</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 2,
             "created_at": "2026-12-28T08:00:02Z", "thinking": "先核对打包脚本里的路径参数。",
             "tool_calls": [{"name": "read_file", "args": {"Path": "build.py"}}]},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 3,
             "created_at": "2026-12-28T08:00:05Z", "thinking": "确认没问题后给出最终结论。",
             "content": "构建脚本检查通过。"},
        ]
        agy_log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in agy_rows), encoding="utf8")
        agy_msgs = list(coding_import.conversations("antigravity", agy_log, include_activity=True))[0][2]
        self.assertEqual([m["role"] for m in agy_msgs], ["user", "tool", "tool", "tool", "assistant"])
        self.assertEqual(agy_msgs[1]["text"], "[thinking] 先核对打包脚本里的路径参数。")
        self.assertTrue(agy_msgs[2]["text"].startswith("[tool] read_file"))
        self.assertEqual(agy_msgs[3]["text"], "[thinking] 确认没问题后给出最终结论。")
        self.assertEqual(agy_msgs[4]["text"], "构建脚本检查通过。")

        # 2. Claude Code
        claude_log = self.home / "claude.jsonl"
        claude_rows = [
            {"type": "user", "sessionId": "cl-1", "cwd": str(self.work), "uuid": "cu1",
             "timestamp": "2026-12-28T08:01:00Z", "message": {"role": "user", "content": "清理缓存方案"}},
            {"type": "assistant", "sessionId": "cl-1", "cwd": str(self.work), "uuid": "ca1",
             "timestamp": "2026-12-28T08:01:05Z", "message": {"role": "assistant", "content": [
                 {"type": "thinking", "thinking": "先统计各目录体积，再优先清理安全缓存。", "signature": "SIG_IGNORE"},
                 {"type": "text", "text": "建议先清理着色器与模型缓存。"},
             ]}},
        ]
        claude_log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in claude_rows), encoding="utf8")
        cl_msgs = list(coding_import.conversations("claude", claude_log, workspace=self.work, include_activity=True))[0][2]
        self.assertEqual([m["role"] for m in cl_msgs], ["user", "tool", "assistant"])
        self.assertEqual(cl_msgs[1]["text"], "[thinking] 先统计各目录体积，再优先清理安全缓存。")
        self.assertNotIn("SIG_IGNORE", json.dumps(cl_msgs))

        # 3. OpenCode JSON
        oc_log = self.home / "opencode.json"
        oc_export = {
            "info": {"id": "oc-1", "title": "Check dir", "directory": str(self.work)},
            "messages": [
                {"info": {"id": "m1", "role": "user", "time": {"created": 1700000001000}},
                 "parts": [{"type": "text", "text": "看看目录是不是空的"}]},
                {"info": {"id": "m2", "role": "assistant", "time": {"created": 1700000002000}},
                 "parts": [
                     {"type": "reasoning", "text": "Need to verify directory listing safely.",
                      "time": {"created": 1700000001500}},
                     {"type": "text", "text": "目录为空。"},
                 ]},
            ],
        }
        oc_log.write_text(json.dumps(oc_export, ensure_ascii=False), encoding="utf8")
        oc_msgs = list(coding_import.conversations("opencode", oc_log, workspace=self.work, include_activity=True))[0][2]
        self.assertEqual([m["role"] for m in oc_msgs], ["user", "tool", "assistant"])
        self.assertEqual(oc_msgs[1]["text"], "[thinking] Need to verify directory listing safely.")

    def test_thinking_is_searchable_via_mcp_never_auto_recalled_and_backfills_in_order(self):
        agy_log = self.home / ".gemini/antigravity/brain/conv-bf/.system_generated/logs/transcript_full.jsonl"
        agy_log.parent.mkdir(parents=True)
        # First import WITHOUT thinking (simulating older archive prior to thinking support).
        initial_rows = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "step_index": 1,
             "created_at": "2026-12-28T08:00:00Z", "content": "海棠封面颜色是什么？"},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 2,
             "created_at": "2026-12-28T08:00:03Z", "content": "确定使用灰蓝色。"},
        ]
        agy_log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in initial_rows), encoding="utf8")
        res1 = history.run("antigravity", [agy_log], self.work, apply=True)
        self.assertEqual(res1["imported"], 2)

        # Now add thinking summary to step 2 (simulating parser backfill on existing transcript).
        initial_rows[1]["thinking"] = "独自思考关键词 thinking_only_marker_9918 用于核对设计。"
        agy_log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in initial_rows), encoding="utf8")
        res2 = history.run("antigravity", [agy_log], self.work, apply=True)
        self.assertEqual((res2["imported"], res2["updated"], res2["unchanged"]), (1, 0, 2))

        # Order must be exact: user (pos=0) -> thinking (pos=1) -> assistant (pos=2), with unbroken parent links!
        with closing(sqlite3.connect(self.root / "personal.db")) as db:
            rows = db.execute(
                "SELECT role, body, pos, revision FROM messages WHERE active=1 ORDER BY pos"
            ).fetchall()
        self.assertEqual([r[0] for r in rows], ["user", "tool", "assistant"])
        self.assertEqual([r[2] for r in rows], [0, 1, 2])
        self.assertEqual([r[3] for r in rows], [1, 1, 1])  # Existing user/assistant revisions NOT bumped!

        # Thinking MUST be searchable via unified_search (MCP), but NEVER leaked into auto-recall!
        found = exchange.unified_search("default", local=self.root, query="thinking_only_marker_9918")
        self.assertEqual(len(found["hits"]), 1)
        self.assertEqual(found["hits"][0]["role"], "tool")
        self.assertIn("[thinking]", found["hits"][0]["text"])

        # Auto-recall on the thinking-only marker MUST return None!
        self.assertIsNone(coding_hooks.context(self.root, "fresh", "thinking_only_marker_9918", client="codex"))
        # While normal question recall STILL finds the assistant reply cleanly across the inserted tool step!
        ctx = coding_hooks.context(self.root, "fresh", "上次海棠封面颜色是什么？", agy=True, client="antigravity")
        self.assertIsNotNone(ctx)
        self.assertIn("灰蓝色", ctx)
        self.assertNotIn("thinking_only_marker_9918", ctx)
