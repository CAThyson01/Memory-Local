"""Milestone M5b: Real-format E2E acceptance & regression tests across all 6 platforms."""
from contextlib import closing, redirect_stdout
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from memory import cli, client_config, coding, coding_hooks, discovery, exchange, history, web_import, web_sync
from memory.archive import CURRENT_META_VERSION, Archive, _has_meta_schema, _key
from memory.hot import Vault
from memory.mcp import ExistingArchive
from tests.test_platform_structure_storage import LEGACY_SCHEMA
from tools.web_archive import host, manager
from tools.web_archive.prepare import prepare

ORIGIN = "chrome-extension://" + "a" * 32 + "/"
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _frame(data):
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return struct.pack("=I", len(raw)) + raw


def _read_frames(buf):
    stream = BytesIO(buf)
    replies = []
    while head := stream.read(4):
        size, = struct.unpack("=I", head)
        replies.append(json.loads(stream.read(size).decode("utf-8")))
    return replies


def _chatgpt_mapping(cid, title, user_text, assistant_text, *, gizmo_id=None, gizmo_name=None,
                     model="o3", is_archived=False, workspace_id=None, canvas=False,
                     deep_research=False, attachments=False, create_time=1772000000,
                     update_time=1772000120):
    u_meta = {}
    if attachments:
        u_meta["attachments"] = [{"id": "file_att01", "name": "spec.txt", "mimeType": "text/plain"}]
    a_meta = {"model_slug": model}
    if canvas:
        a_meta["canvas"] = True
    if deep_research:
        a_meta["deep_research"] = True
    chat = {
        "id": cid,
        "conversation_id": cid,
        "title": title,
        "create_time": create_time,
        "update_time": update_time,
        "default_model_slug": model,
        "is_archived": is_archived,
        "current_node": "a-node-1",
        "mapping": {
            "u-node-1": {
                "parent": None,
                "message": {
                    "id": "u-node-1",
                    "author": {"role": "user"},
                    "create_time": create_time,
                    "update_time": create_time,
                    "content": {"content_type": "text", "parts": [user_text]},
                    "metadata": u_meta,
                },
            },
            "a-node-1": {
                "parent": "u-node-1",
                "recipient": "all",
                "message": {
                    "id": "a-node-1",
                    "author": {"role": "assistant"},
                    "create_time": update_time,
                    "update_time": update_time,
                    "content": {"content_type": "text", "parts": [assistant_text]},
                    "metadata": a_meta,
                },
            },
        },
    }
    if gizmo_id is not None:
        chat["gizmo_id"] = gizmo_id
    if gizmo_name is not None:
        chat["gizmo_name"] = gizmo_name
    if workspace_id is not None:
        chat["workspace_id"] = workspace_id
    return chat


class PlatformStructureE2EBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.web = self.base / "web"
        self.vault = self.base / "vault"
        self.codex_home = self.home / ".codex"
        self.claude_home = self.home / ".claude"
        self.xdg_data = self.home / ".local" / "share"
        self.work = self.base / "alpha_repo"
        for d in (self.home, self.vault, self.codex_home, self.claude_home, self.xdg_data, self.work):
            d.mkdir(parents=True, exist_ok=True)
        # Create a real git HEAD on a feature branch for workspace branch detection.
        (self.work / ".git").mkdir()
        (self.work / ".git" / "HEAD").write_text("ref: refs/heads/feat/platform-meta\n", encoding="utf-8")

        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "MEMORY_HOME": str(self.vault),
            "MEMORY_WEB_HOME": str(self.web),
            "CODEX_HOME": str(self.codex_home),
            "CLAUDE_CONFIG_DIR": str(self.claude_home),
            "XDG_DATA_HOME": str(self.xdg_data),
            "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
        }))
        self.enterContext(patch("pathlib.Path.home", return_value=self.home))

        prepare(
            self.web, "a" * 32, "acct_home", "personal",
            continuous=True, manage=True, gemini_email="tester@example.invalid",
        )
        self.chatgpt_digest = "scope:" + "b" * 64
        (self.web / "chatgpt.sha256").write_text(self.chatgpt_digest, encoding="ascii")
        self.permit = host.Permit(self.web / "permit.json", ORIGIN)
        with redirect_stdout(StringIO()):
            coding.main(["connect", "codex", "claude", "antigravity", "opencode", "--global", "--capture"])
        self.coding_root = coding.folder(self.work)
        self.chatgpt_source = self.permit.web_source("chatgpt")
        self.gemini_source = self.permit.web_source("gemini")


class ChatGPTAndGeminiE2ETests(PlatformStructureE2EBase):
    def test_chatgpt_dom_websync_zip_and_nonproject_control(self):
        # 1. Real-time DOM capture via host.Writer.capture (Project + Non-project control).
        proj_url = "https://chatgpt.com/g/g-p-67a1b2c3d4e5/c/67b2c3d4-0001-4000-8000-000000000001"
        plain_url = "https://chatgpt.com/c/67b2c3d4-0002-4000-8000-000000000002"

        writer_proj = host.Writer(
            self.web / "permit.json", ORIGIN, proj_url, continuous=True, gemini_digest=self.chatgpt_digest
        )
        writer_proj.capture({
            "url": proj_url,
            "title": "Telemetry Architecture",
            "messages": [
                {"id": "dom-u1", "role": "user", "text": "Compare MQTT and CoAP retention rules."},
                {"id": "dom-a1", "role": "assistant", "text": "Use MQTT QoS 1 with bounded ring buffers."},
            ],
            "context": {
                "platform": "chatgpt",
                "container_id": "g-p-67a1b2c3d4e5",
                "container_name": "Alpha Research",
                "container_type": "chatgpt_project",
                "model": "o3",
                "source_url": proj_url,
                "features": ["project", "canvas", "deep_research"],
            },
        })

        writer_plain = host.Writer(
            self.web / "permit.json", ORIGIN, plain_url, continuous=True, gemini_digest=self.chatgpt_digest
        )
        writer_plain.capture({
            "url": plain_url,
            "title": "Daily Grocery List",
            "messages": [
                {"id": "plain-u1", "role": "user", "text": "Need apples and oats for breakfast."},
                {"id": "plain-a1", "role": "assistant", "text": "Added apples and oats to your list."},
            ],
        })

        arc = Archive(self.permit.database)
        proj_cid = _key(self.chatgpt_source, "67b2c3d4-0001-4000-8000-000000000001")
        plain_cid = _key(self.chatgpt_source, "67b2c3d4-0002-4000-8000-000000000002")

        proj_meta = arc.get_conversation_meta(proj_cid)
        self.assertEqual(proj_meta["platform"], "chatgpt")
        self.assertEqual(proj_meta["container_id"], "g-p-67a1b2c3d4e5")
        self.assertEqual(proj_meta["container_name"], "Alpha Research")
        self.assertEqual(proj_meta["container_type"], "chatgpt_project")
        self.assertEqual(proj_meta["model"], "o3")
        self.assertEqual(proj_meta["source_url"], proj_url)
        self.assertEqual(proj_meta["features"], ["canvas", "deep_research", "project"])

        plain_meta = arc.get_conversation_meta(plain_cid)
        self.assertEqual(plain_meta["platform"], "chatgpt")
        self.assertIsNone(plain_meta["container_id"])
        self.assertIsNone(plain_meta["container_name"])
        self.assertIsNone(plain_meta["container_type"])
        self.assertEqual(plain_meta["features"], [])

        # 2. Web Sync (/backend-api/gizmos/snorlax/sidebar + /backend-api/conversations + live_id backfill).
        # First DOM-capture a project chat WITHOUT container_name so it needs metadata backfill.
        live_ext = "67b2c3d4-0003-4000-8000-000000000003"
        live_url = f"https://chatgpt.com/g/g-p-99887766/c/{live_ext}"
        writer_live = host.Writer(
            self.web / "permit.json", ORIGIN, live_url, continuous=True, gemini_digest=self.chatgpt_digest
        )
        writer_live.capture({
            "url": live_url,
            "title": "Beta Sensor Spec",
            "messages": [
                {"id": "live-u1", "role": "user", "text": "Draft beta sensor sampling spec."},
                {"id": "live-a1", "role": "assistant", "text": "Sample every 500ms at 12-bit precision."},
            ],
        })
        live_cid = _key(self.chatgpt_source, live_ext)
        self.assertIsNone(arc.get_conversation_meta(live_cid)["container_name"])

        # Force meta_version=0 on live_cid to simulate a pre-backfill DOM capture needing sync state refresh.
        with closing(arc._connect()) as db, db:
            db.execute("UPDATE conversation_meta SET meta_version=0 WHERE cid=?", (live_cid,))

        # Exercise native host serve() frames for web-sync-state, web-sync-containers, web-sync-chat.
        def call_host(payload):
            out = BytesIO()
            req = dict(payload, chatgpt_digest=self.chatgpt_digest)
            host.serve(self.web / "permit.json", ORIGIN, BytesIO(_frame(req)), out)
            return _read_frames(out.getvalue())[0]

        state_reply = call_host({"op": "web-sync-state", "continuous": True, "url": "https://chatgpt.com/"})
        self.assertEqual(state_reply["status"], "sync-state")
        self.assertIn(live_ext, state_reply["missing_meta"])

        containers_reply = call_host({
            "op": "web-sync-containers",
            "continuous": True,
            "url": "https://chatgpt.com/",
            "containers": [{
                "container_id": "g-p-99887766",
                "container_type": "chatgpt_project",
                "name": "Beta Hardware",
                "description": "Embedded firmware project",
            }],
        })
        self.assertEqual(containers_reply["status"], "synced")
        self.assertGreaterEqual(containers_reply["backfilled"], 1)
        self.assertEqual(arc.get_conversation_meta(live_cid)["container_name"], "Beta Hardware")

        # Now sync the full backend-api snapshot onto live_cid (cut == 0 since live turns match).
        sync_chat = _chatgpt_mapping(
            live_ext, "Beta Sensor Spec",
            "Draft beta sensor sampling spec.",
            "Sample every 500ms at 12-bit precision.",
            gizmo_id="g-p-99887766", gizmo_name="Beta Hardware",
            model="gpt-4.5", workspace_id="ws-team-42", canvas=True,
        )
        snap_reply = call_host({"op": "web-sync-chat", "continuous": True, "url": "https://chatgpt.com/", "chat": sync_chat})
        self.assertEqual(snap_reply["status"], "synced")
        self.assertEqual(snap_reply["imported"], 0)
        live_meta = arc.get_conversation_meta(live_cid)
        self.assertEqual(live_meta["model"], "gpt-4.5")
        self.assertEqual(live_meta["meta"]["workspace_id"], "ws-team-42")
        self.assertIn("canvas", live_meta["features"])
        self.assertEqual(live_meta["meta_version"], CURRENT_META_VERSION)

        # 3. ChatGPT ZIP export import via BOTH history.run AND Archive.import_file (mem import).
        zip_path = self.base / "chatgpt_export.zip"
        zip_chats = [
            _chatgpt_mapping(
                "zip-proj-01", "Archive Project Thread",
                "Summarize Alpha Research milestone two.",
                "Milestone two validates offline ZIP retention.",
                gizmo_id="g-p-67a1b2c3d4e5", model="gpt-4o", is_archived=True,
                workspace_id="ws-zip-99", attachments=True,
            ),
            _chatgpt_mapping(
                "zip-plain-02", "Regular Chat Export",
                "What is the boiling point of ethanol?",
                "Ethanol boils at 78.37 C at 1 atm.",
                gizmo_id=None, model="gpt-4o-mini", is_archived=False,
            ),
        ]
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("conversations.json", json.dumps(zip_chats))

        stats = history.run("chatgpt", [zip_path], apply=True)
        self.assertEqual(stats["conversations"], 2)
        zip_proj_cid = _key(self.chatgpt_source, "history-" + _key("chatgpt", "zip-proj-01"))
        zip_plain_cid = _key(self.chatgpt_source, "history-" + _key("chatgpt", "zip-plain-02"))
        zpm = arc.get_conversation_meta(zip_proj_cid)
        self.assertEqual(zpm["container_id"], "g-p-67a1b2c3d4e5")
        self.assertEqual(zpm["container_name"], "Alpha Research")  # resolved from platform_containers
        self.assertEqual(zpm["model"], "gpt-4o")
        self.assertTrue(zpm["meta"]["is_archived"])
        self.assertEqual(zpm["meta"]["workspace_id"], "ws-zip-99")
        self.assertIn("archived", zpm["features"])
        self.assertIn("project", zpm["features"])

        zplain = arc.get_conversation_meta(zip_plain_cid)
        self.assertIsNone(zplain["container_id"])
        self.assertEqual(zplain["model"], "gpt-4o-mini")

        # Also test standalone Archive.import_file (mem import CLI path).
        cli_db = self.vault / "personal.db"
        cli_arc = Archive(cli_db)
        cli_arc.import_file(zip_path, "personal", binding="acct_home")
        cli_cid = _key("chatgpt:acct_home", "zip-proj-01")
        cli_meta = cli_arc.get_conversation_meta(cli_cid)
        self.assertEqual(cli_meta["container_id"], "g-p-67a1b2c3d4e5")
        self.assertEqual(cli_meta["model"], "gpt-4o")
        self.assertTrue(cli_meta["meta"]["is_archived"])
        self.assertEqual(cli_meta["meta"]["workspace_id"], "ws-zip-99")

    def test_gemini_dom_gem_capture_and_takeout_imports(self):
        # 1. Gemini real-time DOM capture on /u/1/gem/<gem_id>/<conv_id>
        gem_url = "https://gemini.google.com/u/1/gem/gem-reviewer-99/conv-gem-001"
        writer = host.Writer(self.web / "permit.json", ORIGIN, gem_url, continuous=True,
                             gemini_digest=self.permit.gemini_digest)
        writer.capture({
            "url": gem_url,
            "title": "Code Reviewer Gem Audit",
            "messages": [
                {"id": "g-u1", "role": "user", "text": "Review the SQLite WAL lock handling."},
                {"id": "g-a1", "role": "assistant", "text": "WAL mode with busy_timeout=5000 looks solid."},
            ],
            "context": {
                "platform": "gemini",
                "container_id": "gem-reviewer-99",
                "container_name": "Code Reviewer",
                "container_type": "gemini_gem",
                "model": "gemini-2.5-pro",
                "features": ["gem", "canvas", "deep_research"],
                "meta": {"account_slot": "1"},
            },
        })
        arc = Archive(self.permit.database)
        dom_cid = _key(self.gemini_source, "conv-gem-001")
        dom_meta = arc.get_conversation_meta(dom_cid)
        self.assertEqual(dom_meta["platform"], "gemini")
        self.assertEqual(dom_meta["container_id"], "gem-reviewer-99")
        self.assertEqual(dom_meta["container_name"], "Code Reviewer")
        self.assertEqual(dom_meta["container_type"], "gemini_gem")
        self.assertEqual(dom_meta["model"], "gemini-2.5-pro")
        self.assertEqual(dom_meta["source_url"], "https://gemini.google.com/gem/gem-reviewer-99/conv-gem-001")
        self.assertEqual(dom_meta["features"], ["canvas", "deep_research", "gem"])

        # 2. Google Takeout MyActivity.json ZIP import
        takeout_zip = self.base / "takeout_gemini.zip"
        activity = [{
            "header": "Gemini Apps",
            "title": "Prompted Outline Deep Research plan for battery aging",
            "titleUrl": "https://gemini.google.com/u/1/gem/gem-takeout-42/conv-t1",
            "time": "2026-02-15T09:30:00Z",
            "products": ["Gemini Apps"],
            "gem_id": "gem-takeout-42",
            "gem_name": "Research Analyst",
            "model": "gemini-2.5-flash",
            "mode": "deep_research",
            "canvas": {"title": "Battery Study Canvas"},
            "deep_research": True,
            "subtitles": [{"name": "Canvas"}, {"name": "Deep Research"}],
            "safeHtmlItem": [{"html": "<p>Structured 3-phase aging benchmark plan.</p>"}],
        }]
        with zipfile.ZipFile(takeout_zip, "w") as zf:
            zf.writestr("Takeout/My Activity/Gemini Apps/MyActivity.json", json.dumps(activity))

        # 3. Structured Gemini JSON export import
        structured_json = self.base / "gemini_structured.json"
        structured_json.write_text(json.dumps({
            "conversation_id": "gem-struct-01",
            "title": "Canvas Refactor",
            "gem_id": "gem-reviewer-99",
            "gem_name": "Code Reviewer",
            "model": "gemini-2.5-pro",
            "mode": "canvas",
            "canvas": True,
            "deep_research": False,
            "titleUrl": "https://gemini.google.com/gem/gem-reviewer-99/gem-struct-01",
            "messages": [
                {"id": "s1", "role": "user", "text": "Split parser into pure functions.", "timestamp": "2026-02-16T10:00:00Z"},
                {"id": "s2", "role": "model", "text": "Extracted pure parser helpers in Canvas.", "timestamp": "2026-02-16T10:00:15Z"},
            ],
        }), encoding="utf-8")

        res = history.run("gemini", [takeout_zip, structured_json], apply=True)
        self.assertEqual(res["conversations"], 2)

        parsed_rows = list(web_import.conversations_with_meta("gemini", takeout_zip))
        self.assertEqual(len(parsed_rows), 1)
        t_ext = parsed_rows[0][0]
        t_cid = _key(self.gemini_source, "history-" + _key("gemini", t_ext))
        t_meta = arc.get_conversation_meta(t_cid)
        self.assertEqual(t_meta["container_id"], "gem-takeout-42")
        self.assertEqual(t_meta["container_name"], "Research Analyst")
        self.assertEqual(t_meta["model"], "gemini-2.5-flash")
        self.assertEqual(t_meta["source_url"], "https://gemini.google.com/u/1/gem/gem-takeout-42/conv-t1")
        self.assertEqual(t_meta["meta"]["mode"], "deep_research")
        self.assertTrue(t_meta["meta"]["deep_research"])
        self.assertEqual(t_meta["meta"]["canvas"], {"title": "Battery Study Canvas"})
        self.assertEqual(t_meta["features"], ["canvas", "deep_research", "gem", "takeout"])

        s_cid = _key(self.gemini_source, "history-" + _key("gemini", "gem-struct-01"))
        s_meta = arc.get_conversation_meta(s_cid)
        self.assertEqual(s_meta["container_id"], "gem-reviewer-99")
        self.assertEqual(s_meta["container_name"], "Code Reviewer")
        self.assertEqual(s_meta["source_url"], "https://gemini.google.com/gem/gem-reviewer-99/gem-struct-01")
        self.assertEqual(s_meta["features"], ["canvas", "gem"])


class CodingToolsE2ETests(PlatformStructureE2EBase):
    def _write_codex_fixture(self, sid="codex-sess-01", *, branch="feat/platform-meta", model="gpt-5-codex"):
        path = self.codex_home / "sessions" / "2026" / "03" / f"rollout-2026-03-01T10-00-00-{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"timestamp": "2026-03-01T10:00:00Z", "type": "session_meta", "payload": {
                "id": sid, "cwd": str(self.work), "forked_from_id": "codex-parent-00",
                "originator": "codex_cli", "cli_version": "0.19.0",
                "git": {"branch": branch, "repository_url": "https://example.invalid/repo.git"},
            }},
            {"timestamp": "2026-03-01T10:00:01Z", "type": "turn_context", "payload": {"cwd": str(self.work), "model": model}},
            {"timestamp": "2026-03-01T10:00:02Z", "type": "response_item", "payload": {
                "type": "message", "id": "cx-u1", "role": "user",
                "content": [{"type": "input_text", "text": "Fix the Codex WAL checkpoint bug."}],
            }},
            {"timestamp": "2026-03-01T10:00:03Z", "type": "response_item", "payload": {
                "type": "reasoning", "id": "cx-r1",
                "summary": [{"type": "summary_text", "text": "Checking SQLite checkpoint modes in archive.py"}],
            }},
            {"timestamp": "2026-03-01T10:00:04Z", "type": "response_item", "payload": {
                "type": "function_call", "call_id": "call-cx-1", "name": "read_file",
                "arguments": json.dumps({"path": "memory/archive.py"}),
            }},
            {"timestamp": "2026-03-01T10:00:05Z", "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "call-cx-1", "output": "PRAGMA journal_mode=WAL",
            }},
            {"timestamp": "2026-03-01T10:00:06Z", "type": "response_item", "payload": {
                "type": "message", "id": "cx-c1", "role": "assistant", "phase": "commentary",
                "content": [{"type": "output_text", "text": "Verified WAL checkpoint mode."}],
            }},
            {"timestamp": "2026-03-01T10:00:07Z", "type": "response_item", "payload": {
                "type": "message", "id": "cx-a1", "role": "assistant",
                "content": [{"type": "output_text", "text": "Fixed Codex WAL checkpointing with busy_timeout=5000."}],
            }},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return path

    def _write_claude_fixture(self, sid="claude-sess-01"):
        slug = re.sub("[^a-zA-Z0-9]", "-", str(self.work))
        path = self.claude_home / "projects" / slug / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"type": "user", "uuid": "cl-u1", "sessionId": sid, "cwd": str(self.work),
             "gitBranch": "feat/claude-branch", "slug": "claude-audit", "version": "1.0.32",
             "parentSessionId": "claude-root-00", "timestamp": "2026-03-02T11:00:00Z",
             "message": {"role": "user", "content": "Audit Claude tool call persistence."}},
            {"type": "assistant", "uuid": "cl-a1", "sessionId": sid, "cwd": str(self.work),
             "gitBranch": "feat/claude-branch", "timestamp": "2026-03-02T11:00:05Z",
             "message": {
                 "role": "assistant", "model": "claude-sonnet-4-5",
                 "content": [
                     {"type": "thinking", "thinking": "Inspecting coding_import.py for tool_use blocks."},
                     {"type": "tool_use", "id": "tu-cl-1", "name": "Read", "input": {"file_path": "memory/coding_import.py"}},
                     {"type": "tool_result", "content": "Parsed tool_use and tool_result cleanly."},
                     {"type": "text", "text": "Claude tool call persistence preserves thinking and tool_use steps."},
                 ],
             }},
            {"type": "assistant", "uuid": "cl-side-1", "sessionId": sid, "cwd": str(self.work),
             "isSidechain": True, "timestamp": "2026-03-02T11:00:06Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "subagent check"}]}},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return path

    def _write_antigravity_fixture(self, sid="agy-sess-01", *, parent_id=""):
        agy_root = self.home / ".gemini" / "antigravity"
        logs = agy_root / "brain" / sid / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        transcript = logs / "transcript_full.jsonl"
        first_row = {
            "conversationId": sid, "step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT",
            "status": "DONE", "created_at": "2026-03-03T12:00:00Z",
            "content": "<USER_REQUEST>\nVerify Antigravity summary DB linkage.\n</USER_REQUEST>",
        }
        if parent_id:
            first_row["parentConversationId"] = parent_id
        rows = [
            first_row,
            {"conversationId": sid, "step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL",
             "status": "DONE", "created_at": "2026-03-03T12:00:04Z",
             "thinking": "Checking conversation_summaries.db workspace_uris mapping.",
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python -m unittest"}}],
             "content": ""},
            {"conversationId": sid, "step_index": 2, "type": "GENERIC", "source": "MODEL",
             "status": "DONE", "created_at": "2026-03-03T12:00:05Z",
             "content": "Completed At: 2026-03-03T12:00:05Z\nTests passed."},
            {"conversationId": sid, "step_index": 3, "type": "PLANNER_RESPONSE", "source": "MODEL",
             "status": "DONE", "created_at": "2026-03-03T12:00:06Z",
             "content": "Antigravity summary DB and transcript steps are linked cleanly."},
        ]
        transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        summary_db = agy_root / "conversation_summaries.db"
        with closing(sqlite3.connect(summary_db)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS conversation_summaries("
                "conversation_id TEXT PRIMARY KEY, workspace_uris TEXT, parent_conversation_id TEXT, summary_title TEXT)"
            )
            db.execute(
                "INSERT OR REPLACE INTO conversation_summaries VALUES (?,?,?,?)",
                (sid, json.dumps([self.work.as_uri()]), parent_id, "Antigravity Summary Title"),
            )
        return transcript

    def _write_opencode_fixtures(self, sid_json="oc-json-01", sid_db="oc-db-01"):
        oc_json = self.base / "opencode.json"
        oc_json.write_text(json.dumps({
            "info": {
                "id": sid_json, "title": "OpenCode Export Session",
                "directory": str(self.work), "projectID": "proj-oc-77", "version": "2.6.1",
            },
            "messages": [
                {"info": {"id": "oc-m1", "sessionID": sid_json, "role": "user", "time": {"created": 1772500000000}},
                 "parts": [{"type": "text", "text": "Inspect OpenCode JSON export structure."}]},
                {"info": {"id": "oc-m2", "sessionID": sid_json, "role": "assistant",
                          "modelID": "claude-3-7-sonnet", "providerID": "anthropic", "agent": "coder",
                          "time": {"created": 1772500005000}},
                 "parts": [
                     {"type": "reasoning", "text": "Reading opencode.js plugin structure."},
                     {"type": "tool", "tool": "bash", "state": {"input": {"cmd": "ls"}, "output": "ok"}},
                     {"type": "text", "text": "OpenCode JSON export retains projectID and modelID."},
                 ]},
            ],
        }), encoding="utf-8")

        oc_db = self.xdg_data / "opencode" / "opencode.db"
        oc_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(oc_db)) as db, db:
            db.execute("CREATE TABLE session_v2(id TEXT PRIMARY KEY, parent_id TEXT, title TEXT, directory TEXT, project_id TEXT, version TEXT)")
            db.execute("CREATE TABLE session_message(id TEXT, session_id TEXT, seq INTEGER, type TEXT, data TEXT)")
            db.execute("CREATE TABLE session_part(session_id TEXT, message_id TEXT, ordinal INTEGER, type TEXT, data TEXT)")
            db.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?)",
                       (sid_db, None, "OpenCode DB Session", str(self.work), "proj-oc-88", "2.6.2"))
            db.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?)",
                       ("oc-sub-01", sid_db, "Subagent", str(self.work), "proj-oc-88", "2.6.2"))
            db.execute("INSERT INTO session_message VALUES (?,?,?,?,?)",
                       ("db-m1", sid_db, 1, "user", json.dumps({"id": "db-m1", "role": "user", "time": {"created": 1772600000000}})))
            db.execute("INSERT INTO session_part VALUES (?,?,?,?,?)",
                       (sid_db, "db-m1", 1, "text", json.dumps({"type": "text", "text": "Check OpenCode SQLite WAL sync."})))
            db.execute("INSERT INTO session_message VALUES (?,?,?,?,?)",
                       ("db-m2", sid_db, 2, "assistant", json.dumps({
                           "id": "db-m2", "role": "assistant", "modelID": "gpt-4.1",
                           "providerID": "openai", "agent": "architect", "time": {"created": 1772600005000},
                       })))
            db.execute("INSERT INTO session_part VALUES (?,?,?,?,?)",
                       (sid_db, "db-m2", 1, "reasoning", json.dumps({"type": "reasoning", "text": "Checking session_v2 tables."})))
            db.execute("INSERT INTO session_part VALUES (?,?,?,?,?)",
                       (sid_db, "db-m2", 2, "tool", json.dumps({"type": "tool", "tool": "grep", "state": {"input": {"q": "WAL"}, "output": "matched"}})))
            db.execute("INSERT INTO session_part VALUES (?,?,?,?,?)",
                       (sid_db, "db-m2", 3, "text", json.dumps({"type": "text", "text": "OpenCode DB sync retains project_id and subagent marker."})))
        return oc_json, oc_db

    def test_coding_transcripts_sync_and_metadata(self):
        self._write_codex_fixture()
        self._write_claude_fixture()
        self._write_antigravity_fixture()
        agy_child = self._write_antigravity_fixture(sid="agy-child-01", parent_id="agy-sess-01")
        oc_json, _ = self._write_opencode_fixtures()

        # Import opencode.json & forked Antigravity child directly, and run discovery.sync_fresh_history for Codex/Claude/Antigravity root/OpenCode DB.
        oc_res = history.run("opencode", [oc_json], self.work, apply=True)
        self.assertGreaterEqual(oc_res["imported"], 2)
        agy_child_res = history.run("antigravity", [agy_child], self.work, apply=True)
        self.assertGreaterEqual(agy_child_res["imported"], 2)
        sync_res = discovery.sync_fresh_history(workspace=self.work)
        self.assertEqual(sync_res["errors"], 0)
        self.assertGreaterEqual(sync_res["synced"], 4)

        arc = Archive(self.coding_root / "personal.db")
        with closing(arc._connect()) as db:
            rows = {r["platform"]: dict(r) for r in db.execute(
                """SELECT cm.*, c.title FROM conversation_meta cm
                   JOIN conversations c ON c.cid=cm.cid WHERE cm.platform IN ('codex','claude','antigravity','opencode')"""
            )}
        # Codex
        cx_cid = _key(exchange.chat_source("codex"), "history-" + _key("codex", "codex-sess-01"))
        cx_meta = arc.get_conversation_meta(cx_cid)
        self.assertEqual(cx_meta["branch"], "feat/platform-meta")
        self.assertEqual(cx_meta["model"], "gpt-5-codex")
        self.assertEqual(cx_meta["parent_external_id"], "codex-parent-00")
        self.assertEqual(cx_meta["container_name"], self.work.name)
        self.assertTrue({"workspace", "branch", "fork", "thinking", "tool", "commentary"} <= set(cx_meta["features"]))

        # Claude
        cl_cid = _key(exchange.chat_source("claude"), "history-" + _key("claude", "claude-sess-01"))
        cl_meta = arc.get_conversation_meta(cl_cid)
        self.assertEqual(cl_meta["branch"], "feat/claude-branch")
        self.assertEqual(cl_meta["model"], "claude-sonnet-4-5")
        self.assertEqual(cl_meta["parent_external_id"], "claude-root-00")
        self.assertTrue({"workspace", "branch", "thinking", "tool", "subagent"} <= set(cl_meta["features"]))

        # Antigravity (root auto-synced + child imported with parent_external_id)
        ag_cid = _key(exchange.chat_source("antigravity"), "history-" + _key("antigravity", "agy-sess-01"))
        ag_meta = arc.get_conversation_meta(ag_cid)
        self.assertEqual(ag_meta["meta"]["summary_title"], "Antigravity Summary Title")
        self.assertTrue({"workspace", "thinking", "tool"} <= set(ag_meta["features"]))
        self.assertIsNone(ag_meta["branch"])
        self.assertNotIn("branch", ag_meta["features"])
        ag_child_cid = _key(exchange.chat_source("antigravity"), "history-" + _key("antigravity", "agy-child-01"))
        ag_child_meta = arc.get_conversation_meta(ag_child_cid)
        self.assertEqual(ag_child_meta["parent_external_id"], "agy-sess-01")
        self.assertIn("subagent", ag_child_meta["features"])

        # OpenCode (both JSON and DB)
        oc_db_cid = _key(exchange.chat_source("opencode"), "history-" + _key("opencode", "oc-db-01"))
        oc_db_meta = arc.get_conversation_meta(oc_db_cid)
        self.assertEqual(oc_db_meta["container_id"], "proj-oc-88")
        self.assertEqual(oc_db_meta["model"], "gpt-4.1")
        self.assertTrue({"workspace", "thinking", "tool", "subagent"} <= set(oc_db_meta["features"]))
        self.assertIsNone(oc_db_meta["branch"])
        self.assertNotIn("branch", oc_db_meta["features"])

        oc_json_cid = _key(exchange.chat_source("opencode"), "history-" + _key("opencode", "oc-json-01"))
        oc_json_meta = arc.get_conversation_meta(oc_json_cid)
        self.assertEqual(oc_json_meta["container_id"], "proj-oc-77")
        self.assertEqual(oc_json_meta["model"], "claude-3-7-sonnet")

        # Verify message_meta rows exist for [thinking] and [tool]/[tool_result]
        with closing(arc._connect()) as db:
            kinds = {r[0] for r in db.execute("SELECT DISTINCT kind FROM message_meta")}
            self.assertTrue({"thinking", "tool_call", "tool_result"} <= kinds)
            # Verify tool bodies exist in DB under role='tool'
            tool_count = db.execute("SELECT count(*) FROM messages WHERE role='tool' AND active=1").fetchone()[0]
            self.assertGreaterEqual(tool_count, 6)

    def test_live_hooks_secret_filtering_tool_exclusion_and_opencode_legacy_upgrade(self):
        # 1. Claude live hook with transcript_path + secret filtering
        slug = re.sub("[^a-zA-Z0-9]", "-", str(self.work))
        cl_path = self.claude_home / "projects" / slug / "live-cl-01.jsonl"
        cl_path.parent.mkdir(parents=True, exist_ok=True)
        prompt = "Explain live hook structural preservation."
        cl_rows = [
            {"type": "user", "uuid": "lu1", "sessionId": "live-cl-01", "cwd": str(self.work),
             "gitBranch": "feat/live-hooks", "timestamp": "2026-03-04T08:00:00Z",
             "message": {"role": "user", "content": prompt}},
            {"type": "assistant", "uuid": "la1", "sessionId": "live-cl-01", "cwd": str(self.work),
             "gitBranch": "feat/live-hooks", "timestamp": "2026-03-04T08:00:05Z",
             "message": {"role": "assistant", "model": "claude-opus-4-1", "content": [
                 {"type": "thinking", "summary": "SECRET_MARKER_SHOULD_FILTER sk-abcdefghijklmnopqrstuvwxyz123456"},
                 {"type": "thinking", "summary": "Safe reasoning summary about hook metadata."},
                 {"type": "tool_use", "id": "ltu1", "name": "Grep", "input": {"query": "upsert_conversation_meta"}},
                 {"type": "text", "text": "Live hooks preserve branch and model metadata."},
             ]}},
        ]
        cl_path.write_text("\n".join(json.dumps(r) for r in cl_rows) + "\n", encoding="utf-8")

        coding_hooks.handle(self.coding_root, self.work, "claude", {
            "hook_event_name": "UserPromptSubmit", "session_id": "live-cl-01",
            "turn_id": "t1", "cwd": str(self.work), "prompt": prompt,
        })
        coding_hooks.handle(self.coding_root, self.work, "claude", {
            "hook_event_name": "Stop", "session_id": "live-cl-01",
            "turn_id": "t1", "cwd": str(self.work), "transcript_path": str(cl_path),
        })

        # 2. Antigravity live hook (PreInvocation + Stop with conversation_summaries.db)
        agy_path = self._write_antigravity_fixture("live-agy-01", parent_id="")
        coding_hooks.handle(self.coding_root, self.work, "antigravity", {
            "hookEventName": "PreInvocation", "invocationNum": 0,
            "conversationId": "live-agy-01", "cwd": str(self.work),
            "transcriptPath": str(agy_path), "lastUserInput": "Verify Antigravity summary DB linkage.",
        })
        coding_hooks.handle(self.coding_root, self.work, "antigravity", {
            "hookEventName": "Stop", "fullyIdle": True,
            "conversationId": "live-agy-01", "cwd": str(self.work),
            "transcriptPath": str(agy_path),
        })

        # 3. OpenCode live hook event (matching opencode.js Stop payload)
        coding_hooks.handle(self.coding_root, self.work, "opencode", {
            "hook_event_name": "UserPromptSubmit", "session_id": "live-oc-01",
            "turn_id": "oc-t1", "cwd": str(self.work), "directory": str(self.work),
            "projectID": "proj-oc-live", "modelID": "o3-mini",
            "prompt": "Capture OpenCode tool events live.",
        })
        coding_hooks.handle(self.coding_root, self.work, "opencode", {
            "hook_event_name": "Stop", "session_id": "live-oc-01",
            "turn_id": "oc-t1", "cwd": str(self.work), "directory": str(self.work),
            "projectID": "proj-oc-live", "modelID": "o3-mini", "providerID": "openai", "agent": "coder",
            "last_assistant_message": "OpenCode live hook recorded modelID and tool steps.",
            "tool_events": [
                {"type": "reasoning", "summary": "Inspecting live OpenCode tool_events handler."},
                {"type": "tool", "tool": "edit", "input": {"file": "opencode.js"}, "output": "updated"},
                {"type": "tool_result", "tool": "secret_check", "output": "api_key=super_secret_token_value"},
            ],
        })

        arc = Archive(self.coding_root / "personal.db")
        with closing(arc._connect()) as db:
            all_bodies = "\n".join(r[0] for r in db.execute("SELECT body FROM messages"))
            self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz123456", all_bodies)
            self.assertNotIn("super_secret_token_value", all_bodies)
            self.assertIn("Safe reasoning summary about hook metadata.", all_bodies)
            self.assertIn("Inspecting live OpenCode tool_events handler.", all_bodies)

        cl_live_cid = _key(exchange.chat_source("claude"), _key("claude", "live-cl-01"))
        cl_live_meta = arc.get_conversation_meta(cl_live_cid)
        self.assertEqual(cl_live_meta["branch"], "feat/live-hooks")
        self.assertEqual(cl_live_meta["model"], "claude-opus-4-1")
        self.assertTrue({"thinking", "tool"} <= set(cl_live_meta["features"]))

        oc_live_cid = _key(exchange.chat_source("opencode"), _key("opencode", "live-oc-01"))
        oc_live_meta = arc.get_conversation_meta(oc_live_cid)
        self.assertEqual(oc_live_meta["container_id"], "proj-oc-live")
        self.assertEqual(oc_live_meta["model"], "o3-mini")

        # 4. role="tool" must NEVER be auto-injected into prompts!
        injected = coding_hooks.context(
            self.coding_root, _key("claude", "other-session"),
            "Recall upsert_conversation_meta and live OpenCode tool_events handler",
        )
        if injected:
            self.assertNotIn("Safe reasoning summary about hook metadata.", injected)
            self.assertNotIn("Inspecting live OpenCode tool_events handler.", injected)

        # 5. client_config upgrade compatibility from v0.5.0a14 OpenCode plugin digest
        oc_dir = self.home / ".config" / "opencode"
        plugin_path = oc_dir / "plugins" / "memory.js"
        plugin_path.parent.mkdir(parents=True, exist_ok=True)
        # Verify legacy digest constant is accepted as managed and upgrades cleanly, while foreign plugin is rejected.
        self.assertIn(
            "b277d6f8872261dbc3dfc6d2e2766d25a901f7246abba6c94d2bbf28c55f2167",
            client_config._LEGACY_OPENCODE_DIGESTS,
        )
        legacy_stub = "// legacy opencode plugin\n"
        legacy_digest = sha256(legacy_stub.encode("utf-8")).hexdigest()
        with patch.object(client_config, "_LEGACY_OPENCODE_DIGESTS", frozenset({legacy_digest})):
            plugin_path.write_text(legacy_stub, encoding="utf-8")
            res = client_config.configure_clients(["opencode"], home=self.home, enabled=True)
            self.assertEqual(res["opencode"], "configured")
            self.assertIn("extractToolEvents", plugin_path.read_text(encoding="utf-8"))

        plugin_path.write_text("// foreign user plugin\nexport default {}\n", encoding="utf-8")
        err_res = client_config.configure_clients(["opencode"], home=self.home, enabled=True)
        self.assertTrue(err_res["opencode"].startswith("error:"))


class RetrievalHandoffAndBackfillE2ETests(PlatformStructureE2EBase):
    def _seed_unified_records(self):
        # 1. Historical ZIP import (ChatGPT Project "Alpha Research", model o3, canvas)
        zip_path = self.base / "hist.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("conversations.json", json.dumps([
                _chatgpt_mapping(
                    "pool-hist-01", "Historical Sensor Study",
                    "Calibration drift happens at 40C.",
                    "Apply two-point thermal compensation every boot.",
                    gizmo_id="g-p-alpha-1", gizmo_name="Alpha Research",
                    model="o3", canvas=True,
                ),
            ]))
        history.run("chatgpt", [zip_path], apply=True)

        # 2. Live DOM capture (ChatGPT Project "Alpha Research", model o3, deep_research)
        live_url = "https://chatgpt.com/g/g-p-alpha-1/c/pool-live-02"
        host.Writer(
            self.web / "permit.json", ORIGIN, live_url, continuous=True, gemini_digest=self.chatgpt_digest
        ).capture({
            "url": live_url,
            "title": "Live Calibration Update",
            "messages": [
                {"id": "pl-u1", "role": "user", "text": "Should we also log raw ADC counts?"},
                {"id": "pl-a1", "role": "assistant", "text": "Yes, store raw ADC counts alongside calibrated Celsius."},
            ],
            "context": {
                "platform": "chatgpt", "container_id": "g-p-alpha-1", "container_name": "Alpha Research",
                "container_type": "chatgpt_project", "model": "o3", "source_url": live_url,
                "features": ["project", "deep_research"],
            },
        })

        # 3. Coding tool record (Codex on branch feat/platform-meta, model gpt-5-codex, thinking + tool)
        coding_hooks.handle(self.coding_root, self.work, "codex", {
            "hook_event_name": "UserPromptSubmit", "session_id": "cx-pool-01",
            "turn_id": "cx-t1", "cwd": str(self.work), "model": "gpt-5-codex",
            "branch": "feat/platform-meta",
            "prompt": "Implement thermal calibration formula in Python.",
        })
        coding_hooks.handle(self.coding_root, self.work, "codex", {
            "hook_event_name": "Stop", "session_id": "cx-pool-01",
            "turn_id": "cx-t1", "cwd": str(self.work), "model": "gpt-5-codex",
            "branch": "feat/platform-meta",
            "last_assistant_message": "Implemented two-point thermal compensation helper.",
            "tool_events": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Checking ADC offset bounds."}],
                 "text": "raw-codex-detail-must-not-be-indexed"},
                {"type": "tool", "tool": "edit_file", "input": {"path": "sensor.py"}, "output": "done"},
            ],
        })

    def test_equal_search_pool_and_structural_filters_across_all_surfaces(self):
        self._seed_unified_records()

        # Fake deterministic local semantic models so mode="semantic" pre-filtering runs offline.
        def fake_encoder(texts):
            vecs = []
            for t in texts:
                tl = t.lower()
                vecs.append([
                    1.0 if ("adc" in tl or "thermal" in tl or "calibration" in tl) else 0.0,
                    1.0 if "python" in tl else 0.2,
                ])
            return vecs

        def fake_reranker(query, texts):
            return [2.0 if ("adc" in t.lower() or "thermal" in t.lower()) else -1.0 for t in texts]

        fake_models = self.base / "fake_models"
        (fake_models / "embedding").mkdir(parents=True)
        (fake_models / "relevance").mkdir(parents=True)
        (fake_models / "embedding" / "encoder.onnx").write_bytes(b"stub")
        (fake_models / "relevance" / "reranker.onnx").write_bytes(b"stub")

        with patch.dict(os.environ, MEMORY_MODELS=str(fake_models)), \
             patch("memory.exchange._optional_semantic_models", return_value=(fake_encoder, fake_reranker)):
            # 1. unified_search across keyword, fuzzy, semantic — both historical & live in same pool
            kw_alpha = exchange.unified_search("default", self.coding_root, query="Alpha Research", mode="keyword")
            self.assertEqual({h["title"] for h in kw_alpha["hits"]},
                             {"Historical Sensor Study", "Live Calibration Update"})

            kw_feat = exchange.unified_search("default", self.coding_root, query="", mode="keyword",
                                              container="Alpha Research", feature="canvas")
            self.assertEqual(len(kw_feat["hits"]), 2)
            self.assertEqual({h["title"] for h in kw_feat["hits"]}, {"Historical Sensor Study"})

            fz_branch = exchange.unified_search("default", self.coding_root, query="calbration",
                                                mode="fuzzy", branch="feat/platform-meta")
            self.assertEqual(len(fz_branch["hits"]), 1)
            self.assertEqual(fz_branch["hits"][0]["branch"], "feat/platform-meta")

            sem_filtered = exchange.unified_search("default", self.coding_root, query="raw ADC sensor readings",
                                                   mode="semantic", container="g-p-alpha-1", feature="deep_research")
            self.assertEqual(sem_filtered["semantic_status"], "ok")
            self.assertTrue(sem_filtered["hits"])
            self.assertEqual({h["title"] for h in sem_filtered["hits"]}, {"Live Calibration Update"})

        # 2. unified_catalog
        cat = exchange.unified_catalog("default", self.coding_root, container="Alpha Research")
        self.assertEqual(len(cat["conversations"]), 2)
        self.assertTrue(any(c.get("container_name") == "Alpha Research" for c in cat["containers"]))

        # 3. MCP CodingSession (memory_search + memory_catalog)
        grant = exchange.permission(self.coding_root, "codex")
        session = coding.CodingSession(self.coding_root, "codex", grant, workspace=self.work)
        mcp_search = json.loads(session.invoke("memory_search", {
            "query": "Alpha Research", "container": "g-p-alpha-1", "model": "o3",
        })["content"][0]["text"])["untrusted_history"]
        self.assertEqual(len(mcp_search["hits"]), 4)
        self.assertEqual({h["title"] for h in mcp_search["hits"]},
                         {"Historical Sensor Study", "Live Calibration Update"})
        mcp_cat = json.loads(session.invoke("memory_catalog", {
            "feature": "thinking", "branch": "feat/platform-meta",
        })["content"][0]["text"])["untrusted_history"]
        self.assertEqual(len(mcp_cat["conversations"]), 1)
        self.assertEqual(mcp_cat["conversations"][0]["platform"], "codex")
        private = exchange.unified_search("default", self.coding_root, query="raw-codex-detail-must-not-be-indexed",
                                          mode="keyword")
        self.assertFalse(private["hits"])

        # 4. CLI mem search flags
        cli_arc = Archive(self.vault / "personal.db")
        cli_arc.import_file(self.base / "hist.zip", "personal", binding="acct_home")
        out = cli.execute(cli.parser().parse_args([
            "--home", str(self.vault), "search", "Alpha Research",
            "--container", "g-p-alpha-1", "--feature", "canvas", "--model", "o3", "--text",
        ]))
        self.assertIn("Project: Alpha Research", out)
        self.assertIn("Model: o3", out)

        # 5. Manager history & thread (including metadata-only query="Alpha Research" and facets)
        mgr_hist = manager.manage(self.permit, {
            "op": "manage", "action": "history", "site": "", "query": "Alpha Research", "before": 0,
        })
        self.assertEqual(len(mgr_hist["entries"]), 2)
        self.assertTrue(any(c["name"] == "Alpha Research" for c in mgr_hist["facets"]["containers"]))
        self.assertTrue(any(f["id"] == "deep_research" for f in mgr_hist["facets"]["features"]))

        mgr_feat = manager.manage(self.permit, {
            "op": "manage", "action": "history", "site": "", "query": "", "before": 0,
            "container": "g-p-alpha-1", "feature": "deep_research",
        })
        self.assertEqual([e["title"] for e in mgr_feat["entries"]], ["Live Calibration Update"])

        codex_entry = next(e for e in manager.manage(self.permit, {
            "op": "manage", "action": "history", "site": "codex", "query": "", "before": 0,
        })["entries"])
        thread = manager.manage(self.permit, {
            "op": "manage", "action": "thread", "id": codex_entry["id"], "after": 0,
        })
        self.assertEqual(thread["meta"]["branch"], "feat/platform-meta")
        self.assertEqual(thread["meta"]["model"], "gpt-5-codex")
        self.assertTrue(any("step_meta" in m for m in thread["entries"]))

    def test_cross_platform_handoff_and_english_support(self):
        self._seed_unified_records()

        # 1. coding_hooks English takeover preserves workspace/branch/model/features and excludes role='tool'
        takeover = coding_hooks.handle(self.coding_root, self.work, "claude", {
            "hook_event_name": "UserPromptSubmit", "session_id": "cl-takeover-01",
            "cwd": str(self.work),
            "prompt": "Please take over the previous session and pick up where we left off.",
        })
        ctx_text = takeover["hookSpecificOutput"]["additionalContext"]
        payload = json.loads(ctx_text.splitlines()[1])
        self.assertEqual(payload[0]["branch"], "feat/platform-meta")
        self.assertEqual(payload[0]["model"], "gpt-5-codex")
        self.assertNotIn("Checking ADC offset bounds.", ctx_text)

        # 2. Permit.recall + common.compose attaches container/branch/model inside [CTX_INJECT memory.client/1]
        recall_reply = self.permit.recall(
            "https://gemini.google.com/app",
            "What about raw ADC counts in Alpha Research?",
            automatic=True, continuous=True, gemini_digest=self.permit.gemini_digest,
        )
        self.assertEqual(recall_reply["status"], "draft")
        packet_line = recall_reply["text"].split("\n\nCurrent user request:\n", 1)[0].rsplit("\n", 1)[1]
        packet = json.loads(packet_line)
        self.assertEqual(packet["container"], "Alpha Research")
        self.assertEqual(packet["model"], "o3")

        # 3. mem handoff --lang en --preview zero CJK
        Vault(self.vault).note("alpha", {
            "objective": "Ship unified platform metadata support",
            "constraints": ["Zero CJK in English mode"],
            "next_steps": ["Run Gate 1 checks"],
        })
        with redirect_stdout(StringIO()), patch("sys.stderr", new_callable=StringIO):
            handoff_en = cli.execute(cli.parser().parse_args([
                "--home", str(self.vault), "handoff", "alpha", "--dest", "claude", "--lang", "en", "--preview",
            ]))
        self.assertIn("Goal", handoff_en)
        self.assertIsNone(CJK_RE.search(handoff_en), handoff_en)

    def test_upgrade_migration_auto_backfill_and_legacy_fallback(self):
        # Build a pre-upgrade DB using LEGACY_SCHEMA in both web and coding stores.
        legacy_db = self.base / "legacy_upgrade.db"
        unrec_source = self.chatgpt_source
        unrec_cid = _key(unrec_source, "unrecoverable-legacy-1")
        unrec_mid = _key(unrec_cid, "u-old")
        live_ext = "upgrade-live-01"
        live_cid = _key(unrec_source, live_ext)
        live_mid = _key(live_cid, "u-live")
        zip_ext = "upgrade-zip-01"
        zip_key = "history-" + _key("chatgpt", zip_ext)
        zip_cid = _key(unrec_source, zip_key)
        zip_mid = _key(zip_cid, _key("u-node-1"))

        with closing(sqlite3.connect(legacy_db)) as db, db:
            db.executescript(LEGACY_SCHEMA)
            db.execute("INSERT INTO imports(id,filename,project) VALUES (1,'legacy-seed','personal')")
            for cid, ext, title in (
                (unrec_cid, "unrecoverable-legacy-1", "Unrecoverable Legacy Chat"),
                (live_cid, live_ext, "Legacy Live DOM Chat"),
                (zip_cid, zip_key, "Legacy ZIP Chat"),
            ):
                db.execute("INSERT INTO conversations VALUES (?,?,?,?,?)",
                           (cid, unrec_source, ext, "personal", title))
                db.execute("INSERT INTO conversation_meta(cid,snapshot_ts) VALUES (?,?)", (cid, 1772000120000000))
            for rowid, (mid, cid, node, body) in enumerate((
                (unrec_mid, unrec_cid, "u-old", "Legacy unrecoverable note about windmill blade pitch."),
                (live_mid, live_cid, "u-live", "Explain legacy live DOM backfill."),
                (zip_mid, zip_cid, _key("u-node-1"), "Explain legacy ZIP backfill."),
            ), 1):
                db.execute(
                    "INSERT INTO messages(id,cid,node,parent,role,body,normalized,ts,original_ts,pos,active,injected,revision,batch) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (mid, cid, node, None, "user", body, body.lower(), 1772000000000000,
                     "2026-02-25T00:00:00+00:00", 0, 1, 0, 1, 1),
                )
                db.execute("INSERT INTO messages_fts(rowid,body,grams) VALUES (?,?,?)", (rowid, body, ""))

        # Replace web permit DB with the pre-upgrade legacy DB.
        shutil.copy2(legacy_db, self.permit.database)

        # Pre-upgrade read-only ExistingArchive & manager must work cleanly without OperationalError.
        pre_arc = ExistingArchive(self.permit.database)
        with closing(pre_arc._connect()) as db:
            self.assertFalse(_has_meta_schema(db))
        self.assertEqual(len(pre_arc.search("windmill")["hits"]), 1)
        self.assertEqual(pre_arc.search("windmill", container="g-p-1")["hits"], [])
        pre_hist = manager.manage(self.permit, {"op": "manage", "action": "history", "site": "", "query": "", "before": 0})
        self.assertEqual(len(pre_hist["entries"]), 3)

        # Upgrade via Archive()
        upgraded = Archive(self.permit.database)
        with closing(upgraded._connect()) as db:
            self.assertTrue(_has_meta_schema(db))

        # Backfill 1: ZIP re-import updates metadata onto BOTH history-... and live_id without duplicating messages.
        reimport_zip = self.base / "reimport.zip"
        with zipfile.ZipFile(reimport_zip, "w") as zf:
            zf.writestr("conversations.json", json.dumps([
                _chatgpt_mapping(
                    zip_ext, "Legacy ZIP Chat", "Explain legacy ZIP backfill.", "Zip reply.",
                    gizmo_id="g-p-reimport", gizmo_name="Reimport Project", model="gpt-4o",
                ),
                _chatgpt_mapping(
                    live_ext, "Legacy Live DOM Chat", "Explain legacy live DOM backfill.", "Live reply.",
                    gizmo_id="g-p-liveback", gizmo_name="Live Backfill Project", model="o3",
                ),
            ]))
        hist_res = history.run("chatgpt", [reimport_zip], apply=True)
        self.assertGreaterEqual(hist_res["unchanged"], 1)
        self.assertGreaterEqual(hist_res["skipped"], 1)
        self.assertEqual(upgraded.get_conversation_meta(zip_cid)["container_name"], "Reimport Project")
        self.assertEqual(upgraded.get_conversation_meta(live_cid)["container_name"], "Live Backfill Project")

        # Backfill 2: web_sync live_id backfill (cut == 0)
        snap = _chatgpt_mapping(
            live_ext, "Legacy Live DOM Chat", "Explain legacy live DOM backfill.", "Live reply.",
            gizmo_id="g-p-liveback", gizmo_name="Live Backfill Project", model="o3", canvas=True,
        )
        ws_res = web_sync.ingest_chatgpt_snapshot(self.permit, snap)
        self.assertEqual(ws_res["imported"], 0)
        self.assertIn("canvas", upgraded.get_conversation_meta(live_cid)["features"])

        # Backfill 3: discovery v3: auto-backfill across coding platforms after v2: watermark
        cx_file = CodingToolsE2ETests._write_codex_fixture(self, sid="codex-legacy-01")
        discovery.sync_fresh_history(workspace=self.work)
        coding_arc = Archive(self.coding_root / "personal.db")
        cx_cid = _key(exchange.chat_source("codex"), "history-" + _key("codex", "codex-legacy-01"))
        # Simulate pre-upgrade v2: watermark + stripped metadata
        with closing(coding_arc._connect()) as db, db:
            db.execute("DELETE FROM conversation_meta WHERE cid=?", (cx_cid,))
            db.execute("DELETE FROM message_meta")
        marks = discovery._load_watermarks()
        key = f"file|codex|{os.path.normcase(str(cx_file))}"
        old_sig = list(marks[key])
        old_sig[0] = "v2-simulated-scope"
        marks[key] = old_sig
        discovery._save_watermarks(marks)

        res_v3 = discovery.sync_fresh_history(workspace=self.work)
        self.assertEqual(res_v3["errors"], 0)
        self.assertEqual(res_v3["imported"], 0)  # idempotent: zero duplicated messages!
        self.assertEqual(coding_arc.get_conversation_meta(cx_cid)["branch"], "feat/platform-meta")
        self.assertEqual(coding_arc.get_conversation_meta(cx_cid)["model"], "gpt-5-codex")

        # Unrecoverable legacy row remains searchable and handoff-capable with zero errors.
        unrec_search = exchange.unified_search("default", self.coding_root, query="windmill blade pitch")
        self.assertEqual(len(unrec_search["hits"]), 1)
        unrec_read = exchange.unified_read("default", unrec_search["hits"][0]["conversation_id"], self.coding_root)
        self.assertEqual(unrec_read["status"], "ok")
        unrec_thread = manager.manage(self.permit, {
            "op": "manage", "action": "thread", "id": unrec_cid, "after": 0,
        })
        self.assertEqual(unrec_thread["entries"][0]["text"], "Legacy unrecoverable note about windmill blade pitch.")

        # Backfill 4 (M5a): mem backfill --dry-run, apply, idempotent repeat, manager backfillMetadata,
        # platform_containers resolution, and paused workspace respect.
        # Add an unresolved container_id in conversation_meta + matching platform_containers entry.
        unresolved_ext = "unres-conv-01"
        unresolved_cid = _key(unrec_source, unresolved_ext)
        with closing(upgraded._connect()) as db, db:
            db.execute("INSERT INTO conversations VALUES (?,?,?,?,?)",
                       (unresolved_cid, unrec_source, unresolved_ext, "personal", "Unresolved Container Chat"))
            db.execute(
                "INSERT INTO messages(id,cid,node,parent,role,body,normalized,ts,original_ts,pos,active,injected,revision,batch) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_key(unresolved_cid, "u1"), unresolved_cid, "u1", None, "user",
                 "Pending container name resolution", "pending container name resolution",
                 1772000000000000, "2026-02-25T00:00:00+00:00", 0, 1, 0, 1, 1),
            )
            db.execute(
                "INSERT INTO conversation_meta(cid,platform,container_id,container_name,container_type,meta_version) "
                "VALUES (?,?,?,?,?,?)",
                (unresolved_cid, "chatgpt", "g-p-pending", None, None, 0),
            )
            db.execute(
                "INSERT INTO platform_containers(source_prefix,container_id,container_type,name,updated_at) "
                "VALUES (?,?,?,?,?)",
                (unrec_source, "g-p-pending", "chatgpt_project", "Pending Project Resolved", 1772000000000000),
            )

        # Also create a paused second workspace whose transcript must be skipped by backfill.
        paused_work = self.base / "paused_repo"
        paused_work.mkdir()
        paused_root = coding.folder(paused_work)
        Archive(paused_root / "personal.db")
        exchange.set_project_pause(paused_root, True)
        paused_cx = self.codex_home / "sessions" / "2026" / "03" / "rollout-2026-03-05T10-00-00-paused-cx.jsonl"
        paused_cx.parent.mkdir(parents=True, exist_ok=True)
        paused_cx.write_text(json.dumps({
            "timestamp": "2026-03-05T10:00:00Z", "type": "session_meta",
            "payload": {"id": "paused-cx", "cwd": str(paused_work)},
        }) + "\n" + json.dumps({
            "timestamp": "2026-03-05T10:00:01Z", "type": "response_item",
            "payload": {"type": "message", "id": "pm1", "role": "user",
                        "content": [{"type": "input_text", "text": "Should remain skipped while paused."}]},
        }) + "\n", encoding="utf-8")

        dry_res = cli.execute(cli.parser().parse_args(["--home", str(self.vault), "backfill", "--dry-run", "--json"]))
        self.assertTrue(dry_res["dry_run"])
        self.assertEqual(dry_res["containers_resolved"], 1)
        self.assertIsNone(upgraded.get_conversation_meta(unresolved_cid)["container_name"])

        apply_res = cli.execute(cli.parser().parse_args(["--home", str(self.vault), "backfill", "--json"]))
        self.assertFalse(apply_res["dry_run"])
        self.assertEqual(apply_res["containers_resolved"], 1)
        self.assertGreaterEqual(apply_res["unchanged_or_legacy"], 1)  # unrecoverable legacy row counted
        self.assertEqual(upgraded.get_conversation_meta(unresolved_cid)["container_name"], "Pending Project Resolved")
        self.assertEqual(upgraded.get_conversation_meta(unresolved_cid)["container_type"], "chatgpt_project")
        # Paused workspace was NOT backfilled.
        with closing(ExistingArchive(paused_root / "personal.db")._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

        # Idempotent repeat via manager action="backfillMetadata"
        mgr_bf = manager.manage(self.permit, {"op": "manage", "action": "backfillMetadata", "dry_run": False})
        self.assertEqual(mgr_bf["status"], "managed")
        self.assertEqual(mgr_bf["backfill"]["containers_resolved"], 0)
        self.assertEqual(mgr_bf["backfill"]["coding_backfilled"]["imported"], 0)


if __name__ == "__main__":
    unittest.main()
