"""Tests for cross-device sync/transfer (ZIP & shared folder) and Windows Desktop shortcut support."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from memory import cli, coding, coding_hooks, exchange, export, sync
from memory.archive import Archive
from tests.test_mcp import request, value
from tests.test_web_archive import GEMINI, GPT, ORIGIN, host, snapshot
from tools.web_archive import setup_windows as setup
from tools.web_archive.host import Permit
from tools.web_archive.prepare import prepare


class CrossDeviceSyncAndShortcutTests(unittest.TestCase):
    def _make_device(self, root, name):
        home = root / f"{name}_home"
        web = root / f"{name}_web"
        work = root / f"{name}_work"
        work.mkdir(parents=True)
        prepare(web, "a" * 32, "home", "personal", continuous=True,
                manage=True, gemini_email="owner@example.invalid")
        (web / "chatgpt.sha256").write_text("scope:" + "b" * 64, encoding="ascii")
        permit = Permit(web / "permit.json", ORIGIN)
        with patch.dict(os.environ, MEMORY_HOME=str(home), MEMORY_WEB_HOME=str(web)):
            with redirect_stdout(StringIO()):
                coding.main(["connect", "codex", "claude", "--global", "--capture"])
        return home, web, work, permit

    def test_cross_device_zip_transfer_revocation_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home_a, web_a, work_a, permit_a = self._make_device(base, "devA")
            home_b, web_b, work_b, permit_b = self._make_device(base, "devB")

            # Seed Device A with web chat, personal profile, coding chat, and a revoked message.
            with patch.dict(os.environ, MEMORY_HOME=str(home_a), MEMORY_WEB_HOME=str(web_a)):
                host.Writer(web_a / "permit.json", ORIGIN, GPT, continuous=True,
                            gemini_digest=permit_a.chatgpt_digest).capture(
                    snapshot("Device A web decision: cedar_512 uses Rust", "Got it",
                             "Temporary note secret_drop_88", "Okay"))
                arc_a = Archive(web_a / "personal.db")
                arc_a.set_profile("personal", "回复风格", "先给结论，说大白话", [])
                # Revoke the 2nd user turn on Device A before exporting!
                rev_id = arc_a.search("secret_drop_88", project="personal")["hits"][0]["id"]
                arc_a.revoke(rev_id)

                root_a = coding.folder(work_a)
                coding_hooks.handle(root_a, work_a, "codex", dict(
                    cwd=str(work_a), session_id="sA", hook_event_name="UserPromptSubmit",
                    prompt="Backend API port is port_7741"))
                coding_hooks.handle(root_a, work_a, "codex", dict(
                    cwd=str(work_a), session_id="sA", hook_event_name="Stop",
                    last_assistant_message="Recorded port_7741"))

                bundle = base / "devA-sync.zip"
                manifest = export.export_zip(bundle, permit=permit_a)
                self.assertTrue(manifest["device_id"])
                self.assertGreaterEqual(manifest["counts"]["tombstones"], 1)
                with zipfile.ZipFile(bundle) as zf:
                    self.assertIn("tombstones.json", zf.namelist())

            # Import Device A's bundle onto Device B (preview first, then apply, then repeat).
            with patch.dict(os.environ, MEMORY_HOME=str(home_b), MEMORY_WEB_HOME=str(web_b)):
                preview = sync.import_sync_bundle(bundle, permit=permit_b, apply=False)
                self.assertTrue(preview["preview"])
                self.assertGreaterEqual(preview["imported"], 4)
                self.assertEqual(preview["profiles_added"], 1)

                applied = sync.import_sync_bundle(bundle, permit=permit_b, apply=True)
                self.assertFalse(applied["preview"])
                self.assertGreaterEqual(applied["imported"], 4)
                self.assertGreaterEqual(applied["tombstones_applied"], 1)

                # Idempotency: importing the same bundle again creates 0 duplicates.
                again = sync.import_sync_bundle(bundle, permit=permit_b, apply=True)
                self.assertEqual(again["imported"], 0)
                self.assertEqual(again["profiles_added"], 0)

                # Device B's unified MCP search sees BOTH Device A's web chat AND coding chat!
                root_b = coding.folder(work_b)
                root_b.mkdir(parents=True, exist_ok=True)
                Archive(root_b / "personal.db")
                grant = exchange.permission(root_b, "claude")
                session = coding.CodingSession(root_b, "claude", grant)
                session.handle(request(0, "initialize", protocolVersion="2024-11-05"))
                session.handle(dict(jsonrpc="2.0", method="notifications/initialized"))

                r_web = value(session.handle(request(1, "tools/call", name="memory_search",
                                                     arguments=dict(query="cedar_512"))))
                self.assertTrue(any("Rust" in h["text"] for h in r_web["hits"]))
                r_code = value(session.handle(request(2, "tools/call", name="memory_search",
                                                      arguments=dict(query="port_7741"))))
                self.assertTrue(any("port_7741" in h["text"] for h in r_code["hits"]))
                # Revoked message from Device A stays hidden on Device B!
                r_rev = value(session.handle(request(3, "tools/call", name="memory_search",
                                                     arguments=dict(query="secret_drop_88"))))
                self.assertEqual(r_rev["hits"], [])
                # Personal profile synced onto Device B!
                profiles_b = Archive(web_b / "personal.db").list_profile("personal")
                self.assertTrue(any(p["name"] == "回复风格" and "大白话" in p["value"] for p in profiles_b))

    def test_two_way_shared_folder_sync_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            shared = base / "OneDriveSync"
            home_a, web_a, work_a, permit_a = self._make_device(base, "pcA")
            home_b, web_b, work_b, permit_b = self._make_device(base, "pcB")

            with patch.dict(os.environ, MEMORY_HOME=str(home_a), MEMORY_WEB_HOME=str(web_a)):
                root_a = coding.folder(work_a)
                coding_hooks.handle(root_a, work_a, "codex", dict(
                    cwd=str(work_a), session_id="s1", hook_event_name="UserPromptSubmit",
                    prompt="Alpha machine token alpha_881"))
                coding_hooks.handle(root_a, work_a, "codex", dict(
                    cwd=str(work_a), session_id="s1", hook_event_name="Stop",
                    last_assistant_message="Saved alpha_881"))
                out_a = sync.sync_folder(shared, permit=permit_a)
                self.assertEqual(len(out_a["imported_devices"]), 0)

            with patch.dict(os.environ, MEMORY_HOME=str(home_b), MEMORY_WEB_HOME=str(web_b)):
                root_b = coding.folder(work_b)
                coding_hooks.handle(root_b, work_b, "claude", dict(
                    cwd=str(work_b), session_id="s2", hook_event_name="UserPromptSubmit",
                    prompt="Beta machine token beta_992"))
                coding_hooks.handle(root_b, work_b, "claude", dict(
                    cwd=str(work_b), session_id="s2", hook_event_name="Stop",
                    last_assistant_message="Saved beta_992"))
                out_b = sync.sync_folder(shared, permit=permit_b)
                self.assertEqual(len(out_b["imported_devices"]), 1)
                self.assertGreaterEqual(out_b["merged"]["imported"], 2)
                # Repeating folder sync when nothing changed imports 0 devices.
                out_b2 = sync.sync_folder(shared, permit=permit_b)
                self.assertEqual(len(out_b2["imported_devices"]), 0)

            # Device A syncs again and pulls Device B's beta_992!
            with patch.dict(os.environ, MEMORY_HOME=str(home_a), MEMORY_WEB_HOME=str(web_a)):
                out_a2 = sync.sync_folder(shared, permit=permit_a)
                self.assertEqual(len(out_a2["imported_devices"]), 1)
                hits = exchange.unified_search("default", coding.folder(work_a), query="beta_992")["hits"]
                self.assertTrue(any("beta_992" in h["text"] for h in hits))

            # Verify CLI `mem sync folder` works cleanly.
            cli_home = base / "cli_home"
            buf = StringIO()
            with patch("sys.argv", ["mem", "--home", str(cli_home), "sync", "folder", str(shared)]), \
                 patch.dict(os.environ, MEMORY_HOME=str(cli_home), MEMORY_WEB_HOME=str(base / "noweb")), \
                 redirect_stdout(buf):
                self.assertEqual(cli.main(), 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(len(parsed["imported_devices"]), 2)

    @unittest.skipUnless(os.name == "nt", "Windows Desktop shortcut test")
    def test_windows_desktop_shortcut_create_and_scoped_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            inst = base / "Memory Custom"
            fake_desktop = base / "Desktop"
            with patch.object(setup, "register"):
                setup.install(inst, "", False, ["chatgpt"])
            lnk = setup.create_desktop_shortcut(inst, desktop=fake_desktop)
            self.assertTrue(lnk.is_file())
            self.assertEqual(lnk.name, "Memory.lnk")
            self.assertTrue((inst / "data/open-app.cmd").is_file())
            # Unrelated install root must NOT remove this shortcut.
            other = base / "OtherInstall"
            other.mkdir()
            self.assertFalse(setup.remove_desktop_shortcut(other, desktop=fake_desktop))
            self.assertTrue(lnk.is_file())
            # Matching install root removes it cleanly.
            self.assertTrue(setup.remove_desktop_shortcut(inst, desktop=fake_desktop))
            self.assertFalse(lnk.exists())


if __name__ == "__main__":
    unittest.main()
