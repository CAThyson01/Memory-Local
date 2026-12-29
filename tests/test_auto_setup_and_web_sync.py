"""Tests for automatic coding client configuration, web history sync, legacy ChatGPT migration, and Downloads detection."""
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from memory.archive import Archive, _key
from memory.client_config import CLIENTS, configure_clients, migrate_client_configs
from memory import exchange
from memory.web_sync import (
    import_detected_export,
    ingest_chatgpt_snapshot,
    known_chatgpt_timestamps,
    legacy_chatgpt_stats,
    migrate_legacy_chatgpt,
    scan_downloads_exports,
)
from tools.web_archive import host, prepare, setup_windows


def _frame(obj):
    raw = json.dumps(obj).encode("utf-8")
    return struct.pack("=I", len(raw)) + raw


def _read_frame(buf):
    hdr = buf.read(4)
    size, = struct.unpack("=I", hdr)
    return json.loads(buf.read(size).decode("utf-8"))


def _make_chatgpt_payload(cid="chat-abc-123", title="Vector Clock Idea", user_text="Use ceramic indigo", reply_text="Agreed on ceramic indigo.", ts=1760000000):
    return {
        "id": cid,
        "title": title,
        "create_time": ts,
        "update_time": ts + 10,
        "current_node": "n2",
        "mapping": {
            "root": {"id": "root", "parent": None, "children": ["n1"], "message": None},
            "n1": {
                "id": "n1",
                "parent": "root",
                "children": ["n2"],
                "message": {
                    "id": "n1",
                    "author": {"role": "user"},
                    "create_time": ts,
                    "content": {"content_type": "text", "parts": [user_text]},
                    "recipient": "all",
                },
            },
            "n2": {
                "id": "n2",
                "parent": "n1",
                "children": [],
                "message": {
                    "id": "n2",
                    "author": {"role": "assistant"},
                    "create_time": ts + 5,
                    "content": {"content_type": "text", "parts": [reply_text]},
                    "recipient": "all",
                },
            },
        },
    }


class ClientConfigTests(unittest.TestCase):
    def test_surgical_configure_migrate_and_remove_all_four_clients(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            install_root = root / "Apps" / "Memory New"
            (install_root / "app").mkdir(parents=True)
            (install_root / "app" / "Memory.exe").write_bytes(b"MZ")

            # Seed pre-existing configs with unrelated servers/hooks AND old MemoryDesktop paths
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex/config.toml").write_text(
                '[mcp_servers.browse]\ncommand = "browse.exe"\nargs = ["mcp"]\n\n'
                '[features]\nmemories = true\n\n'
                '[mcp_servers.memory_local]\ncommand = "C:/Old/MemoryDesktop/bin/mem-coding.exe"\nargs = ["serve", "codex"]\n\n'
                '[[hooks.UserPromptSubmit]]\nhooks = [{ type = "command", command = "C:/Old/MemoryDesktop/bin/mem-coding.exe hook codex", timeout = 5 }]\n\n'
                '[[hooks.UserPromptSubmit]]\nhooks = [{ type = "command", command = "other-tool hook", timeout = 5 }]\n\n'
                '[[hooks.Stop]]\nhooks = [{ type = "command", command = "C:/Old/MemoryDesktop/bin/mem-coding.exe hook codex", timeout = 5 }]\n',
                encoding="utf-8",
            )
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".claude.json").write_text(
                json.dumps({"mcpServers": {"browse": {"command": "browse.exe"}, "memory_local": {"command": "C:/Old/mem-coding.exe"}}}),
                encoding="utf-8",
            )
            (fake_home / ".claude/settings.json").write_text(
                json.dumps({
                    "model": "sonnet",
                    "hooks": {
                        "UserPromptSubmit": [
                            {"hooks": [{"type": "command", "command": "C:/Old/mem-coding.exe hook claude", "timeout": 5}]},
                            {"hooks": [{"type": "command", "command": "opencode-console.exe hook claude-code", "timeout": 30}]},
                        ],
                        "Stop": [{"hooks": [{"type": "command", "command": "C:/Old/mem-coding.exe hook claude", "timeout": 5}]}],
                    },
                }),
                encoding="utf-8",
            )
            (fake_home / ".gemini/config").mkdir(parents=True)
            (fake_home / ".gemini/config/mcp_config.json").write_text(
                json.dumps({"mcpServers": {"other": {"command": "x"}, "memory_local": {"command": "C:/Old/mem-coding.exe"}}}),
                encoding="utf-8",
            )
            (fake_home / ".gemini/config/hooks.json").write_text(
                json.dumps({"other_hook": {"Stop": []}, "memory_local": {"PreInvocation": [], "Stop": []}}),
                encoding="utf-8",
            )
            (fake_home / ".config/opencode").mkdir(parents=True)
            (fake_home / ".config/opencode/opencode.json").write_text(
                json.dumps({"mcp": {"servers": {"browse": {"type": "local", "command": ["browse"]}, "memory_local": {"type": "local", "command": ["C:/Old/mem-coding.exe"]}}}}),
                encoding="utf-8",
            )

            # Migrate updates all 4 cleanly to the new Memory.exe path (with spaces quoted for hooks)
            res = migrate_client_configs(install_root, home=fake_home)
            self.assertEqual(res, {c: "configured" for c in CLIENTS})

            codex_text = (fake_home / ".codex/config.toml").read_text(encoding="utf-8")
            self.assertIn('[mcp_servers.browse]', codex_text)
            self.assertIn('other-tool hook', codex_text)
            self.assertNotIn('C:/Old/MemoryDesktop', codex_text)
            self.assertIn('Memory New/app/Memory.exe', codex_text)
            self.assertIn('["coding", "serve", "codex"]', codex_text)
            self.assertIn('coding hook codex', codex_text)

            claude_mcp = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
            self.assertIn("browse", claude_mcp["mcpServers"])
            self.assertEqual(claude_mcp["mcpServers"]["memory_local"]["args"], ["coding", "serve", "claude"])

            claude_settings = json.loads((fake_home / ".claude/settings.json").read_text(encoding="utf-8"))
            self.assertEqual(claude_settings["model"], "sonnet")
            ups = claude_settings["hooks"]["UserPromptSubmit"]
            self.assertEqual(len(ups), 2)
            self.assertTrue(any("opencode-console.exe" in json.dumps(e) for e in ups))
            self.assertTrue(any("coding hook claude" in json.dumps(e) for e in ups))

            agy_mcp = json.loads((fake_home / ".gemini/config/mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("other", agy_mcp["mcpServers"])
            self.assertEqual(agy_mcp["mcpServers"]["memory_local"]["args"], ["coding", "serve", "antigravity"])
            agy_hooks = json.loads((fake_home / ".gemini/config/hooks.json").read_text(encoding="utf-8"))
            self.assertIn("other_hook", agy_hooks)
            self.assertIn("coding hook antigravity", agy_hooks["memory_local"]["PreInvocation"][0]["command"])

            oc_cfg = json.loads((fake_home / ".config/opencode/opencode.json").read_text(encoding="utf-8"))
            self.assertIn("browse", oc_cfg["mcp"]["servers"])
            self.assertEqual(oc_cfg["mcp"]["servers"]["memory_local"]["command"][1:], ["coding", "serve", "opencode"])
            self.assertTrue((fake_home / ".config/opencode/plugins/memory.js").is_file())

            # Remove strips ONLY Memory entries while keeping everything else intact
            rem = configure_clients(CLIENTS, install_root=install_root, home=fake_home, enabled=False)
            self.assertEqual(rem, {c: "removed" for c in CLIENTS})
            codex_after = (fake_home / ".codex/config.toml").read_text(encoding="utf-8")
            self.assertIn('[mcp_servers.browse]', codex_after)
            self.assertIn('other-tool hook', codex_after)
            self.assertNotIn('memory_local', codex_after)
            self.assertNotIn('coding hook codex', codex_after)
            claude_after = json.loads((fake_home / ".claude/settings.json").read_text(encoding="utf-8"))
            self.assertEqual(len(claude_after["hooks"]["UserPromptSubmit"]), 1)
            self.assertIn("opencode-console.exe", json.dumps(claude_after["hooks"]["UserPromptSubmit"]))
            self.assertFalse((fake_home / ".config/opencode/plugins/memory.js").exists())

    def test_migrate_skips_unconfigured_clients(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            install_root = root / "Mem"
            (install_root / "app").mkdir(parents=True)
            (install_root / "app/Memory.exe").write_bytes(b"MZ")
            res = migrate_client_configs(install_root, home=fake_home)
            self.assertEqual(res, {c: "skipped" for c in CLIENTS})
            self.assertFalse((fake_home / ".codex").exists())


class WebSyncAndLegacyMigrationTests(unittest.TestCase):
    def _make_permit(self, tmp):
        ext_id = "a" * 32
        # CI temp directories may use a short Windows name or a macOS /var alias.
        # The native host only accepts canonical paths, just like the installer.
        data = Path(tmp).resolve() / "web"
        prepare.prepare(data, ext_id, "home", "personal", continuous=True, manage=True)
        scope_digest = "scope:" + hashlib.sha256(b"acct-scope").hexdigest()
        (data / "chatgpt.sha256").write_text(scope_digest, encoding="ascii")
        origin = f"chrome-extension://{ext_id}/"
        return data, origin, scope_digest, host.Permit(data / "permit.json", origin)

    def test_chatgpt_snapshot_sync_and_host_protocol(self):
        with TemporaryDirectory() as tmp:
            data, origin, digest, permit = self._make_permit(tmp)
            payload = _make_chatgpt_payload()

            # 1. Native host web-sync-state starts empty
            out = io.BytesIO()
            host.serve(data / "permit.json", origin,
                       io.BytesIO(_frame({"op": "web-sync-state", "url": "https://chatgpt.com/", "continuous": True, "chatgpt_digest": digest})),
                       out)
            out.seek(0)
            st = _read_frame(out)
            self.assertEqual(st["status"], "sync-state")
            self.assertEqual(st["known"], {})

            # 2. Native host web-sync-chat ingests into locked source
            out2 = io.BytesIO()
            host.serve(data / "permit.json", origin,
                       io.BytesIO(_frame({"op": "web-sync-chat", "url": "https://chatgpt.com/", "continuous": True, "chatgpt_digest": digest, "chat": payload})),
                       out2)
            out2.seek(0)
            synced = _read_frame(out2)
            self.assertEqual(synced["status"], "synced")
            self.assertEqual(synced["imported"], 2)

            # 3. Mismatched digest is rejected cleanly
            out_bad = io.BytesIO()
            host.serve(data / "permit.json", origin,
                       io.BytesIO(_frame({"op": "web-sync-chat", "url": "https://chatgpt.com/", "continuous": True, "chatgpt_digest": "scope:" + "0" * 64, "chat": payload})),
                       out_bad)
            out_bad.seek(0)
            self.assertEqual(_read_frame(out_bad)["status"], "stopped")

            # 4. known_chatgpt_timestamps now reports chat-abc-123 and re-ingest imports 0 new
            known = known_chatgpt_timestamps(permit)
            self.assertIn("chat-abc-123", known)
            again = ingest_chatgpt_snapshot(permit, payload)
            self.assertEqual(again["imported"], 0)
            self.assertEqual(again["unchanged"], 2)

    def test_legacy_chatgpt_migration_makes_chats_visible_to_coding_search(self):
        with TemporaryDirectory() as tmp:
            data, origin, digest, permit = self._make_permit(tmp)
            arch = Archive(permit.database)
            # Seed pre-lock legacy ChatGPT conversation under web:chatgpt:home WITH web_rich & web_originals
            arch._ingest(
                "personal",
                "legacy-import",
                lambda _: [("web:chatgpt:home", ("legacy-1", "Legacy Design", [
                    ("u1", None, "user", "We chose neon cobalt for legacy test", "2026-01-01T00:00:00+00:00", 0, False),
                    ("a1", "u1", "assistant", "Saved neon cobalt choice.", "2026-01-01T00:00:05+00:00", 1, False),
                ]))],
            )
            old_cid = _key("web:chatgpt:home", "legacy-1")
            old_u1 = _key(old_cid, "u1")
            old_a1 = _key(old_cid, "a1")
            blob_digest = hashlib.sha256(b"demo-img").hexdigest()
            with closing(arch._connect()) as db, db:
                db.execute("INSERT INTO web_rich(mid, content) VALUES(?,?)", (old_a1, json.dumps([{"type": "p", "text": "Saved neon cobalt choice."}])))
                db.execute("INSERT INTO web_blobs(digest, content) VALUES(?,?)", (blob_digest, b"demo-img"))
                db.execute("INSERT INTO web_originals(mid, name, mime, digest) VALUES(?,?,?,?)", (old_u1, "pic.png", "image/png", blob_digest))
            stats_before = legacy_chatgpt_stats(permit)
            self.assertEqual(stats_before["conversations"], 1)
            self.assertEqual(stats_before["messages"], 2)
            self.assertTrue(stats_before["scoped"])

            with patch.dict(os.environ, {"MEMORY_WEB_HOME": str(data), "MEMORY_HOME": str(Path(tmp) / "mem")}):
                # Before migration, unified_search cannot see legacy web:chatgpt:home
                before_hits = exchange.unified_search("default", query="neon cobalt")
                self.assertEqual(before_hits["hits"], [])

                # Explicit migration moves it into locked source and preserves web_rich + web_originals
                mig = migrate_legacy_chatgpt(permit)
                self.assertEqual(mig["conversations"], 1)
                self.assertEqual(mig["migrated"], 2)
                self.assertEqual(legacy_chatgpt_stats(permit)["conversations"], 0)
                new_cid = _key(permit.web_source("chatgpt"), "legacy-1")
                with closing(arch._connect()) as db:
                    self.assertIsNotNone(db.execute("SELECT content FROM web_rich WHERE mid=?", (_key(new_cid, "a1"),)).fetchone())
                    self.assertIsNotNone(db.execute("SELECT name FROM web_originals WHERE mid=?", (_key(new_cid, "u1"),)).fetchone())

                # Now unified_search sees it immediately with zero duplicates
                after_hits = exchange.unified_search("default", query="neon cobalt")
                self.assertEqual(len(after_hits["hits"]), 2)

    def test_downloads_scan_and_auto_import(self):
        with TemporaryDirectory() as tmp:
            data, origin, digest, permit = self._make_permit(tmp)
            dl = Path(tmp).resolve() / "Downloads"
            dl.mkdir()
            # 1. ChatGPT export ZIP
            gpt_zip = dl / "chatgpt-export.zip"
            with zipfile.ZipFile(gpt_zip, "w") as zf:
                zf.writestr("conversations.json", json.dumps([_make_chatgpt_payload(cid="dl-gpt-1", user_text="Download auto test")]))
            # 2. Gemini Takeout ZIP
            gem_zip = dl / "takeout-gemini.zip"
            with zipfile.ZipFile(gem_zip, "w") as zf:
                zf.writestr("Takeout/My Activity/Gemini Apps/MyActivity.json", json.dumps([
                    {"header": "Gemini Apps", "title": "Prompted Hello Gemini", "time": "2026-05-01T10:00:00Z", "description": "Hi from Gemini"}
                ]))
            # 3. Memory sync bundle (must NOT be misclassified as ChatGPT export)
            sync_zip = dl / "memory-sync.zip"
            with zipfile.ZipFile(sync_zip, "w") as zf:
                zf.writestr("manifest.json", "{}")
                zf.writestr("tombstones.json", "[]")
                zf.writestr("conversations.json", "[]")

            detected = scan_downloads_exports(dl)
            platforms = {item["name"]: item["platform"] for item in detected}
            self.assertEqual(platforms, {"chatgpt-export.zip": "chatgpt", "takeout-gemini.zip": "gemini"})

            res = import_detected_export(permit, gpt_zip, "chatgpt", downloads=dl)
            self.assertEqual(res["imported"], 2)

            # Reject files outside Downloads
            outside = Path(tmp) / "outside.zip"
            with zipfile.ZipFile(outside, "w") as zf:
                zf.writestr("conversations.json", "[]")
            with self.assertRaises(ValueError):
                import_detected_export(permit, outside, "chatgpt", downloads=dl)

    def test_relocate_updates_coding_client_configs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_dir = root / "OldMem"
            new_dir = root / "NewMem"
            fake_home = root / "home"
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex/config.toml").write_text(
                '[mcp_servers.memory_local]\ncommand = "C:/Old/mem-coding.exe"\nargs = ["serve", "codex"]\n',
                encoding="utf-8",
            )
            old_dir.mkdir()
            (old_dir / ".memory-desktop").write_text("1", encoding="utf-8")
            (old_dir / "data").mkdir()
            Archive(old_dir / "data/personal.db")

            with patch.dict(os.environ, MEMORY_HOME=str(root / "vault")), \
                    patch.object(setup_windows, "register"), patch.object(setup_windows, "remove_desktop_shortcut"):
                setup_windows.relocate_from_existing(old_dir, new_dir, configure_clients_home=fake_home)

            updated = (fake_home / ".codex/config.toml").read_text(encoding="utf-8")
            self.assertIn("NewMem/app/memory/coding.py", updated)
            self.assertNotIn("C:/Old/mem-coding.exe", updated)

    def test_in_app_settings_apis_and_hidpi_assets(self):
        from tools.web_archive.manager import manage
        from tools.web_archive import ui_style
        with TemporaryDirectory() as tmp:
            data, origin, digest, permit = self._make_permit(tmp)
            with patch.dict(os.environ, {"MEMORY_WEB_HOME": str(data), "MEMORY_HOME": str(Path(tmp) / "mem")}):
                # Toggle sharing group via in-app API (no CLI required)
                priv = manage(permit, {"action": "setWebGroup", "group": "private"})
                self.assertEqual(priv["group"], "private")
                self.assertEqual((data / "sharing-group").read_text(encoding="utf8"), "private")
                pub = manage(permit, {"action": "setWebGroup", "group": "default"})
                self.assertEqual(pub["group"], "default")

                # ChatGPT profile sharing works immediately without Gemini binding
                s1 = manage(permit, {"action": "updateProfileSettings", "profile_to": ["chatgpt"]})
                self.assertEqual(s1["sharing"], ["chatgpt"])
                # Gemini auto_profile requires Gemini binding
                with self.assertRaises(ValueError):
                    manage(host.Permit(data / "permit.json", origin),
                           {"action": "updateProfileSettings", "auto_profile": True})

                # The desktop installer's selected defaults apply on first binding.
                # Binding by itself cannot grant profile access to either site.
                policy = json.loads((data / "permit.json").read_bytes())
                policy["pending_gemini"] = {"auto_profile": True, "share": True}
                (data / "permit.json").write_text(json.dumps(policy), encoding="utf8")
                gem_digest = "d" * 64
                out = io.BytesIO()
                host.serve(data / "permit.json", origin,
                           io.BytesIO(_frame({"op": "bind-gemini", "digest": gem_digest})), out)
                out.seek(0)
                self.assertEqual(_read_frame(out)["gemini_digest"], gem_digest)
                bound_permit = host.Permit(data / "permit.json", origin)
                self.assertTrue(bound_permit.policy.get("auto_profile"))
                self.assertEqual(set(bound_permit.profile_to), {"chatgpt", "gemini"})

                # Now user can turn auto_profile off directly in the app
                s2 = manage(bound_permit, {"action": "updateProfileSettings", "auto_profile": False, "profile_to": ["gemini"]})
                self.assertFalse(s2["automatic"])
                self.assertEqual(s2["sharing"], ["gemini"])

        # Verify HiDPI manifest and multi-resolution icons exist
        repo = Path(__file__).resolve().parents[1]
        manifest_xml = (repo / "tools/web_archive/memory.manifest").read_text(encoding="utf-8")
        self.assertIn("PerMonitorV2", manifest_xml)
        for sz in (16, 24, 32, 48, 128, 256):
            self.assertTrue((repo / f"tools/web_archive/extension/icons/icon{sz}.png").is_file())
        ico, png = ui_style.find_icon_assets(repo)
        self.assertIsNotNone(ico)
        self.assertIsNotNone(png)
        ext_manifest = json.loads((repo / "tools/web_archive/extension/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(ext_manifest["action"]["default_icon"]["24"], "icons/icon24.png")
        self.assertEqual(ext_manifest["icons"]["256"], "icons/icon256.png")

    def test_universal_seamless_handoff_from_antigravity_to_codex(self):
        from memory import coding, coding_hooks, discovery
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            fake_home = base / "home"
            mem_home = base / "mem"
            work = base / "proj"
            work.mkdir()
            (work / ".git").mkdir()

            # Create an Antigravity conversation summary + live transcript on disk
            sid = "agy-live-handoff-01"
            agy_root = fake_home / ".gemini/antigravity"
            logs = agy_root / "brain" / sid / ".system_generated/logs"
            logs.mkdir(parents=True)
            sum_db = agy_root / "conversation_summaries.db"
            # Encode drive colon as %3A just like Antigravity Desktop on Windows (file:///d%3A/...)
            raw_uri = work.resolve().as_uri()
            encoded_uri = raw_uri[:9] + "%3A" + raw_uri[10:] if (os.name == "nt" and len(raw_uri) > 10 and raw_uri[9] == ":") else raw_uri
            with closing(sqlite3.connect(sum_db)) as db, db:
                db.execute("CREATE TABLE conversation_summaries(conversation_id TEXT, parent_conversation_id TEXT, workspace_uris TEXT)")
                db.execute("INSERT INTO conversation_summaries VALUES(?, '', ?)", (sid, json.dumps([encoded_uri])))
            transcript = logs / "transcript_full.jsonl"
            t1_rows = [
                {"conversationId": sid, "step_index": 1, "status": "DONE", "type": "USER_INPUT", "source": "USER_EXPLICIT",
                 "content": "<USER_REQUEST>\ninitial_prompt_turn1\n</USER_REQUEST>", "created_at": "2026-12-27T01:00:00Z"},
                {"conversationId": sid, "step_index": 2, "status": "DONE", "type": "PLANNER_RESPONSE", "source": "MODEL",
                 "content": "initial_reply_turn1", "created_at": "2026-12-27T01:00:05Z"},
                {"conversationId": sid, "step_index": 3, "status": "DONE", "type": "USER_INPUT", "source": "USER_EXPLICIT",
                 "content": "<USER_REQUEST>\nPlease fix widget_alpha_77\n</USER_REQUEST>", "created_at": "2026-12-27T01:02:00Z"},
                {"conversationId": sid, "step_index": 4, "status": "DONE", "type": "PLANNER_RESPONSE", "source": "MODEL",
                 "content": "", "tool_calls": [{"name": "edit_file", "args": {"Path": "widget.py"}}], "created_at": "2026-12-27T01:02:05Z"},
                {"conversationId": sid, "step_index": 5, "status": "DONE", "type": "PLANNER_RESPONSE", "source": "MODEL",
                 "content": "Fixed widget_alpha_77 and verified tests.", "created_at": "2026-12-27T01:02:10Z"},
            ]
            transcript.write_text("\n".join(json.dumps(r) for r in t1_rows) + "\n", encoding="utf-8")

            env = {
                "MEMORY_HOME": str(mem_home),
                "MEMORY_WEB_HOME": str(base / "web"),
                "MEMORY_AUTO_SYNC": "1",
                "CODEX_HOME": str(fake_home / ".codex"),
                "CLAUDE_CONFIG_DIR": str(fake_home / ".claude"),
                "XDG_DATA_HOME": str(fake_home / ".local/share"),
                "LOCALAPPDATA": str(fake_home / "AppData/Local"),
            }
            with patch.dict(os.environ, env), patch.object(Path, "home", return_value=fake_home):
                discovery._LAST_FRESH_SYNC = 0.0
                # Enable global grants for antigravity and codex (same as Memory installer default)
                coding_dir = mem_home / "coding"
                coding_dir.mkdir(parents=True)
                for c in ("antigravity", "codex"):
                    (coding_dir / f"grant-{c}.json").write_text(
                        json.dumps({"save": True, "auto": True, "capture": True, "archive": None, "project": None, "sources": None, "revision": "r1"}),
                        encoding="utf-8",
                    )
                ws_root = coding.folder(work.resolve())
                # Simulate live Antigravity Stop hook capturing ONLY Turn 1 (previously this truncated Turns 2+!)
                coding_hooks.handle(ws_root, work.resolve(), "antigravity", {
                    "conversationId": sid, "hookEventName": "PreInvocation", "invocationNum": 0,
                    "cwd": str(work.resolve()), "lastUserInput": "initial_prompt_turn1",
                })
                coding_hooks.handle(ws_root, work.resolve(), "antigravity", {
                    "conversationId": sid, "hookEventName": "Stop", "fullyIdle": True,
                    "cwd": str(work.resolve()), "lastUserInput": "initial_prompt_turn1",
                    "transcriptPath": str(transcript),
                })

                # Now user switches directly into Codex and says "接手刚才的工作" — zero manual sync clicks!
                discovery._LAST_FRESH_SYNC = 0.0
                hook_reply = coding_hooks.handle(ws_root, work.resolve(), "codex", {
                    "session_id": "codex-takeover-1", "hook_event_name": "UserPromptSubmit",
                    "turn_id": "t1", "cwd": str(work.resolve()), "prompt": "帮我接手刚才的工作",
                })
                self.assertIsNotNone(hook_reply)
                injected = hook_reply["hookSpecificOutput"]["additionalContext"]
                self.assertIn("widget_alpha_77", injected)
                self.assertIn("antigravity", injected)

                # Opt-out and bare generic "继续" must stay quiet
                self.assertIsNone(coding_hooks.context(ws_root, "codex-s", "不要查记忆，接手吧", client="codex"))
                self.assertIsNone(coding_hooks.context(ws_root, "codex-s", "继续", client="codex"))

                # Second watermark check skips the unchanged file immediately
                fast = discovery.sync_fresh_history(workspace=work.resolve(), min_interval=0.0)
                self.assertEqual(fast["synced"], 0)
                self.assertGreaterEqual(fast["skipped_unchanged"], 1)

                # Now Antigravity appends a NEW Turn 3 on disk; Codex calls MCP memory_latest and gets it automatically!
                t2_rows = t1_rows + [
                    {"conversationId": sid, "step_index": 6, "status": "DONE", "type": "USER_INPUT", "source": "USER_EXPLICIT",
                     "content": "<USER_REQUEST>\nSwitch icon to ceramic_indigo_v3\n</USER_REQUEST>", "created_at": "2026-12-27T01:05:00Z"},
                    {"conversationId": sid, "step_index": 7, "status": "DONE", "type": "PLANNER_RESPONSE", "source": "MODEL",
                     "content": "Switched icon to ceramic_indigo_v3 cleanly.", "created_at": "2026-12-27T01:05:10Z"},
                ]
                transcript.write_text("\n".join(json.dumps(r) for r in t2_rows) + "\n", encoding="utf-8")
                discovery._LAST_FRESH_SYNC = 0.0
                grant = exchange.permission(ws_root, "codex")
                sess = coding.CodingSession(ws_root, "codex", grant, workspace=work.resolve())
                res = sess.invoke("memory_latest", {})
                self.assertFalse(res["isError"])
                payload = json.loads(res["content"][0]["text"])
                recent = payload["untrusted_recent_conversations"]
                self.assertTrue(any("ceramic_indigo_v3" in (c.get("last_assistant") or "") for c in recent), recent)

                # Universal seamless handoff also works INTO Antigravity (e.g. Codex -> Antigravity)
                # and supports natural phrases like "继续上次的工作" / "continue where we left off".
                coding_hooks.handle(ws_root, work.resolve(), "codex", {
                    "session_id": "codex-work-2", "hook_event_name": "UserPromptSubmit",
                    "turn_id": "t2", "cwd": str(work.resolve()), "prompt": "Implement updater_v2_88",
                })
                coding_hooks.handle(ws_root, work.resolve(), "codex", {
                    "session_id": "codex-work-2", "hook_event_name": "Stop",
                    "turn_id": "t2", "cwd": str(work.resolve()), "last_assistant_message": "Done updater_v2_88 cleanly.",
                })
                for prompt in ("帮我接手刚才的工作", "继续上次的工作", "continue where we left off", "resume from codex"):
                    agy_takeover = coding_hooks.handle(ws_root, work.resolve(), "antigravity", {
                        "conversationId": "agy-fresh-takeover", "hookEventName": "PreInvocation",
                        "invocationNum": 0, "cwd": str(work.resolve()), "lastUserInput": prompt,
                    })
                    self.assertIsNotNone(agy_takeover, prompt)
                    msg = agy_takeover["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertIn("updater_v2_88", msg, prompt)
                    self.assertIn("codex", msg, prompt)

                # Opt-out and bare generic prompts still stay strictly silent on Antigravity too.
                for quiet in ("继续", "continue", "run tests", "不要查记忆，接手吧", "Do not use memory, continue where we left off"):
                    self.assertIsNone(coding_hooks.handle(ws_root, work.resolve(), "antigravity", {
                        "conversationId": "agy-quiet", "hookEventName": "PreInvocation",
                        "invocationNum": 0, "cwd": str(work.resolve()), "lastUserInput": quiet,
                    }), quiet)

    def test_explicit_cross_platform_handoff_targets_named_web_or_coding_source_with_isolation(self):
        from memory import coding_hooks
        from memory.archive import _key
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            mem_home = base / "home"
            web_dir = mem_home / "web"
            ws_root = mem_home / "coding" / ("a" * 64)
            ws_empty = mem_home / "coding" / ("b" * 64)
            ws_priv = mem_home / "coding" / ("c" * 64)
            for d in (web_dir, ws_root, ws_empty, ws_priv):
                d.mkdir(parents=True)
            (ws_priv / "sharing-group").write_text("private", encoding="utf8")

            pin = "scope:" + "a" * 64
            gpt_src = "web:chatgpt:home:" + _key("chatgpt", pin)
            web_db = web_dir / "personal.db"
            Archive(web_db)._ingest("personal", gpt_src, lambda _: [(
                gpt_src,
                ("gpt-design-1", "Neuron Clock Design", [
                    ("u1", None, "user", "Let us design a neuron with its own clock.", "2026-12-28T10:00:00+00:00", 0, False),
                    ("a1", "u1", "assistant", "Use continuous decay rate tau_99ms.", "2026-12-28T10:00:05+00:00", 1, False),
                ]),
            )])
            (web_dir / "chatgpt.sha256").write_text(pin, encoding="ascii")
            (web_dir / "permit.json").write_text(json.dumps({
                "mode": "web-archive", "continuous": True, "manage": True,
                "project": "personal", "account": "home", "database": str(web_db),
            }), encoding="utf8")

            # Workspace has older Codex session and newer Claude session.
            carch = Archive(ws_root / "personal.db")
            carch._ingest("coding", "adapter:coding-chat:codex", lambda _: [(
                "adapter:coding-chat:codex",
                ("codex-s1", "Codex parser", [
                    ("cu1", None, "user", "Refactor parser", "2026-12-28T09:00:00+00:00", 0, False),
                    ("ca1", "cu1", "assistant", "Parser refactored with token_stream_v4.", "2026-12-28T09:00:10+00:00", 1, False),
                ]),
            )])
            carch._ingest("coding", "adapter:coding-chat:claude", lambda _: [(
                "adapter:coding-chat:claude",
                ("claude-s1", "Claude CSS", [
                    ("lu1", None, "user", "Tweak CSS padding", "2026-12-28T11:00:00+00:00", 0, False),
                    ("la1", "lu1", "assistant", "Padding set to 8px.", "2026-12-28T11:00:10+00:00", 1, False),
                ]),
            )])
            for cli in ("codex", "claude", "antigravity"):
                (mem_home / "coding" / f"grant-{cli}.json").write_text(
                    json.dumps({"auto": True, "capture": True, "save": True}), encoding="utf8"
                )

            with patch.dict(os.environ, {"MEMORY_HOME": str(mem_home), "MEMORY_WEB_HOME": str(web_dir)}):
                # 1) Explicit ChatGPT handoff fetches authorized ChatGPT chat even when coding chats exist.
                gpt_out = coding_hooks.context(ws_root, "agy-1", "resume from chatgpt", agy=True, client="antigravity")
                self.assertIsNotNone(gpt_out)
                self.assertIn("tau_99ms", gpt_out)
                self.assertIn('"platform": "chatgpt"', gpt_out)

                # 2) Works even in a fresh workspace with zero local coding history.
                gpt_zh = coding_hooks.context(ws_empty, "agy-2", "接上刚才 ChatGPT 的讨论", agy=True, client="antigravity")
                self.assertIsNotNone(gpt_zh)
                self.assertIn("tau_99ms", gpt_zh)

                # 3) Explicit Codex handoff selects Codex ahead of a newer Claude session.
                for phrase in ("resume from codex", "把 Codex 的工作交接给 Antigravity"):
                    cdx_out = coding_hooks.context(ws_root, "agy-3", phrase, agy=True, client="antigravity")
                    self.assertIsNotNone(cdx_out, phrase)
                    items = json.loads(cdx_out.split("\n", 1)[1])
                    self.assertEqual([i["platform"] for i in items], ["codex"], phrase)
                    self.assertIn("token_stream_v4", cdx_out, phrase)

                # 4) Private workspace isolation blocks ChatGPT web handoff completely.
                self.assertIsNone(coding_hooks.context(ws_priv, "agy-4", "resume from chatgpt", agy=True, client="antigravity"))

                # 5) Explicit opt-out blocks cross-platform handoff completely.
                self.assertIsNone(coding_hooks.context(ws_root, "agy-5", "不要用记忆，接上刚才 ChatGPT 的讨论", agy=True, client="antigravity"))


if __name__ == "__main__":
    unittest.main()
