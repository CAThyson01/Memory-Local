"""Verify v0.5.0a19 seamless web recall, recency/check-memory, ONNX skip, proactive prompts, and explicit UI."""
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from memory import coding, coding_hooks as hooks, discovery, exchange, history_dialog
from memory.archive import Archive, _key
from tools.web_archive import host
from tools.web_archive.manager import _append_correction

ORIGIN = "chrome-extension://" + "a" * 32 + "/"
GPT = "https://chatgpt.com/"
GEMINI = "https://gemini.google.com/app"
ROOT = Path(__file__).resolve().parents[1]


class SeamlessWebRecallAndPrompts(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.web = self.home / "web"
        self.web.mkdir(parents=True)
        self.enterContext(patch.dict(
            os.environ,
            MEMORY_HOME=str(self.home),
            MEMORY_WEB_HOME=str(self.web),
            MEMORY_MODELS="",
            MEMORY_AUTO_SYNC="0",
        ))
        self.db_path = self.web / "personal.db"
        self.archive = Archive(self.db_path)
        self.pin = "scope:" + "c" * 64
        (self.web / "chatgpt.sha256").write_text(self.pin, encoding="ascii")
        self.policy = {
            "mode": "web-archive",
            "origin": ORIGIN,
            "continuous": True,
            "manage": True,
            "account": "home",
            "project": "personal",
            "database": str(self.db_path),
            "gemini_digest": "b" * 64,
            "profile_to": ["chatgpt", "gemini"],
            "models": str(self.home / "fake-models"),
        }
        self.permit_path = self.web / "permit.json"
        self.permit_path.write_text(json.dumps(self.policy), encoding="utf8")

        self.ws_a = self.home / "coding" / ("1" * 64)
        self.ws_a.mkdir(parents=True)
        (self.ws_a / "workspace-name").write_text("Memory", encoding="utf8")
        for client in ("antigravity", "codex", "claude", "opencode"):
            (self.ws_a.parent / f"grant-{client}.json").write_text(
                '{"auto":true,"capture":true,"save":true,"archive":null,"revision":"r1"}',
                encoding="utf8",
            )

    def save_coding(self, client, sid, turns, *, ws=None, title="chat"):
        ws = ws or self.ws_a
        source = exchange.chat_source(client)
        rows = [
            (f"m{i}", f"m{i-1}" if i else None, role, body, ts, i, False)
            for i, (role, body, ts) in enumerate(turns)
        ]
        Archive(ws / "personal.db")._ingest("coding", f"history:{client}", lambda _: [(source, (sid, title, rows))])

    def test_empty_opposite_web_db_skips_onnx_index(self):
        self.save_coding("antigravity", "s1", [
            ("user", "alpha_901 status?", "2026-12-29T10:00:00Z"),
            ("assistant", "alpha_901 is green.", "2026-12-29T10:00:05Z"),
        ])
        permit = host.Permit(self.permit_path, ORIGIN)
        with patch.object(host, "_web_index") as web_index:
            res = permit.recall(GPT, "alpha_901", automatic=True, continuous=True, gemini_digest=self.pin)
            web_index.assert_not_called()
        self.assertEqual(res["status"], "draft")
        self.assertIn("alpha_901 is green", res["text"])

        with patch.object(host, "_web_index") as web_index:
            empty = permit.recall(GPT, "completely unrelated question xyz", automatic=True,
                                  continuous=True, gemini_digest=self.pin)
            web_index.assert_not_called()
        self.assertEqual(empty, {"status": "empty"})

    def test_web_recency_handoff_check_memory_isolation_and_corrections(self):
        self.save_coding("codex", "c1", [
            ("user", "Fix codex bug?", "2026-12-28T09:00:00Z"),
            ("assistant", "Codex patch verified.", "2026-12-28T09:01:00Z"),
        ], title="Codex work")
        self.save_coding("antigravity", "a1", [
            ("user", "思考摘要和无感召回修好了吗？", "2026-12-29T11:35:00Z"),
            ("assistant", "已经全部修复并验证通过。", "2026-12-29T11:35:30Z"),
        ], title="Antigravity live")
        # Private workspace with an even newer turn must NEVER leak!
        ws_priv = self.home / "coding" / ("2" * 64)
        ws_priv.mkdir(parents=True)
        (ws_priv / "sharing-group").write_text("private", encoding="utf8")
        self.save_coding("antigravity", "p1", [
            ("user", "SECRET_PRIVATE_999", "2026-12-29T12:00:00Z"),
            ("assistant", "Private reply", "2026-12-29T12:00:05Z"),
        ], ws=ws_priv)
        self.archive.set_profile("personal", "os", "Windows 11", triggers=["environment"])

        permit = host.Permit(self.permit_path, ORIGIN)
        with patch.object(host, "_web_index") as web_index:
            # 1) Latest question returns today's Antigravity turn, never private workspace.
            latest = permit.recall(GPT, "我最新的问题是什么", automatic=True, continuous=True, gemini_digest=self.pin)
            self.assertEqual(latest["status"], "draft")
            self.assertIn("思考摘要和无感召回修好了吗", latest["text"])
            self.assertNotIn("SECRET_PRIVATE_999", latest["text"])
            self.assertEqual(latest["versions"]["coding"][1], "adapter:coding-chat:antigravity")
            permit.check_preview(GPT, self.pin, latest["versions"])

            # 2) Explicit platform targeting ("刚才在 Codex 聊了什么？") returns Codex, not Antigravity.
            codex_res = permit.recall(GPT, "刚才在 Codex 聊了什么？", automatic=True, continuous=True, gemini_digest=self.pin)
            self.assertEqual(codex_res["status"], "draft")
            self.assertIn("Codex patch verified", codex_res["text"])
            self.assertNotIn("思考摘要", codex_res["text"])

            # 3) Missing requested platform ("接手 OpenCode 的工作") returns empty, never broadens.
            empty_oc = permit.recall(GPT, "接手 OpenCode 的工作", automatic=True, continuous=True, gemini_digest=self.pin)
            self.assertEqual(empty_oc, {"status": "empty"})

            # 4) "check memory" returns newest cross-tool chat AND active profile entries.
            chk = permit.recall(GPT, "check memory", automatic=True, continuous=True, gemini_digest=self.pin)
            self.assertEqual(chk["status"], "draft")
            self.assertIn("思考摘要和无感召回修好了吗", chk["text"])
            self.assertIn("Windows 11", chk["text"])
            permit.check_preview(GPT, self.pin, chk["versions"])

            # 5) Opt-out strictly blocks recency lookup.
            opt = permit.recall(GPT, "不要用记忆，我最新的问题是什么", automatic=True, continuous=True, gemini_digest=self.pin)
            self.assertEqual(opt, {"status": "empty"})
            web_index.assert_not_called()

        # 6) Local correction replaces stale answer in web recency recall.
        source = exchange.chat_source("antigravity")
        cid = _key(source, "a1")
        _append_correction(Archive(self.ws_a / "personal.db"), "coding", [source], cid,
                           "更正：端口最终改为 9091。", _key(cid, "m1"))
        fixed = permit.recall(GPT, "我最新的问题是什么", automatic=True, continuous=True, gemini_digest=self.pin)
        self.assertEqual(fixed["status"], "draft")
        self.assertIn("9091", fixed["text"])
        self.assertNotIn("已经全部修复", fixed["text"])

        # 7) Disabling profile_to removes profile entries from check memory.
        self.policy["profile_to"] = []
        self.permit_path.write_text(json.dumps(self.policy), encoding="utf8")
        permit2 = host.Permit(self.permit_path, ORIGIN)
        chk2 = permit2.recall(GPT, "check memory", automatic=True, continuous=True, gemini_digest=self.pin)
        self.assertEqual(chk2["status"], "draft")
        self.assertNotIn("Windows 11", chk2["text"])

    def test_web_recency_triggers_fresh_coding_sync_when_enabled(self):
        self.save_coding("antigravity", "a1", [
            ("user", "hello", "2026-12-29T10:00:00Z"),
            ("assistant", "world", "2026-12-29T10:00:01Z"),
        ])
        permit = host.Permit(self.permit_path, ORIGIN)
        with patch.object(discovery, "auto_sync_enabled", return_value=True), \
             patch.object(discovery, "sync_fresh_history", return_value={"synced": 0}) as sync_mock:
            permit.recall(GPT, "我最新的问题是什么", automatic=True, continuous=True, gemini_digest=self.pin)
            sync_mock.assert_called_once()

    def test_proactive_multi_strategy_mcp_instructions_and_hook_guidance(self):
        self.save_coding("antigravity", "a1", [
            ("user", "oak_771 port is 5432", "2026-12-29T10:00:00Z"),
            ("assistant", "Confirmed 5432.", "2026-12-29T10:00:05Z"),
        ])
        grant = json.loads((self.ws_a.parent / "grant-codex.json").read_text(encoding="utf8"))
        session = coding.CodingSession(self.ws_a, "codex", grant)
        instr = session.instructions.lower()
        for token in (
            "proactively", "memory_latest", "memory_catalog", "memory_search",
            "keyword", "fuzzy", "semantic", "memory_get", "memory_expand", "memory_read",
            "container", "workspace", "feature", "branch", "model", "role", "after/before",
        ):
            self.assertIn(token, instr)
        search_desc = session.tools["memory_search"]["description"].lower()
        for token in ("keyword", "fuzzy", "semantic", "platform", "container", "workspace", "feature", "role"):
            self.assertIn(token, search_desc)

        for prompt in ("check memory", "我最新的问题是什么", "oak_771"):
            packet = hooks.context(self.ws_a, "cur", prompt, client="codex") or ""
            header = packet.split("\n", 1)[0]
            self.assertIn("Proactively call local Memory MCP tools", header)
            self.assertIn("memory_latest", header)
            self.assertIn("memory_catalog", header)
            self.assertIn("memory_search", header)
            self.assertIn("keyword|fuzzy|semantic", header)
            self.assertIn("memory_get", header)

    def test_explicit_json_zip_import_and_instant_send_ui_hooks(self):
        html = (ROOT / "tools/web_archive/extension/options.html").read_text(encoding="utf8")
        opts_js = (ROOT / "tools/web_archive/extension/options.js").read_text(encoding="utf8")
        worker_js = (ROOT / "tools/web_archive/extension/worker.js").read_text(encoding="utf8")
        setup_py = (ROOT / "tools/web_archive/setup_windows.py").read_text(encoding="utf8")

        self.assertIn('id="importHistorySettings"', html)
        self.assertIn('id="instantSendToggle"', html)
        self.assertIn("importHistorySettings", opts_js)
        self.assertIn("instantSendToggle", opts_js)
        self.assertIn("instantSend: true", worker_js)
        self.assertIn("Import History Files (JSON / ZIP)", setup_py)
        import inspect
        self.assertIn("parent", inspect.signature(history_dialog.show).parameters)
