"""Temporary installation and native host checks. No real user registration."""
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from memory.archive import Archive
from tools.web_archive import setup_windows as setup
from tools.web_archive.register import _validate


class DesktopSetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "Memory Desktop"
        self.data = self.root / "data"
        self.permit = self.data / "permit.json"
        self.enterContext(patch.dict(os.environ, MEMORY_HOME=str(self.root.parent / "vault")))
        self.enterContext(patch.object(setup, "desktop_dir", return_value=self.root.parent / "Desktop"))
        if any(not str(p).isascii() for p in (self.root, sys.executable, setup.SOURCE)):
            self.skipTest("Source lab launcher needs ASCII paths")
        fake = patch.object(setup, "register")
        self.register = fake.start()
        self.addCleanup(fake.stop)

    def install(self, email="user@example.invalid"):
        return setup.install(self.root, email, True, ["gemini"])

    def test_desktop_copy_and_isolated_binding(self):
        extension = self.install()
        self.register.assert_called_once_with(self.data, desktop=True)
        _validate(self.data / setup.MANIFEST, "org.memory.archive", desktop=True)
        self.assertTrue((extension / "manifest.json").is_file())
        policy = json.loads(self.permit.read_bytes())
        self.assertEqual(policy["origin"], f"chrome-extension://{setup.extension_id(extension)}/")
        self.assertTrue(policy["auto_profile"] and policy["manage"])
        self.assertEqual(policy["profile_to"], ["gemini"])
        self.assertNotIn(b"@", self.permit.read_bytes())
        script = extension.parent / "host.py"
        self.assertIn(str(script), (self.data / "launch.cmd").read_text())
        request = json.dumps({"op": "binding"}).encode()
        reply = subprocess.run([sys.executable, "-I", "-B", str(script), str(self.permit), policy["origin"]],
                               cwd=self.root, input=struct.pack("=I", len(request)) + request,
                               capture_output=True, check=True, timeout=20)
        self.assertEqual(json.loads(reply.stdout[4:])["gemini_digest"], policy["gemini_digest"])

    def test_reinstall_preserves_database_and_binding_after_uninstall(self):
        extension = self.install()
        db = Archive(self.data / "personal.db")
        db.set_profile("personal", "style", "concise", [])
        self.assertEqual(setup.install(self.root, "USER@example.invalid", False, []), extension)
        self.assertFalse(json.loads(self.permit.read_bytes()).get("auto_profile"))
        with self.assertRaises(ValueError):
            self.install("another@example.invalid")
        setup.uninstall(self.root)
        self.register.assert_called_with(self.data, remove=True)
        self.assertFalse(self.permit.exists() or extension.exists())
        with self.assertRaises(ValueError):
            self.install("another@example.invalid")
        self.install()
        self.assertEqual(db.list_profile("personal")[0]["value"], "concise")

    def test_conflict_rolls_back_and_unknown_directories_are_untouched(self):
        self.register.side_effect = ValueError("occupied")
        with self.assertRaisesRegex(ValueError, "occupied"):
            self.install()
        self.assertFalse(self.data.exists() or (self.root / "app").exists())
        self.register.side_effect = None
        extension = self.install()
        permission = self.permit.read_bytes()
        self.register.side_effect = ValueError("occupied")
        with self.assertRaisesRegex(ValueError, "occupied"):
            setup.install(self.root, "user@example.invalid", False, ["chatgpt"])
        with self.assertRaisesRegex(ValueError, "occupied"):
            setup.uninstall(self.root)
        self.assertTrue(extension.is_dir())
        self.assertEqual(self.permit.read_bytes(), permission)
        with self.assertRaises(ValueError):
            setup.uninstall(self.root.parent)

    def test_failed_rollback_retains_the_locked_original_and_restores_other_files(self):
        self.install()
        previous = self.permit.read_bytes()
        version = self.root / "app/version.txt"
        version.write_text("0.5.0a14", encoding="ascii")
        rename = setup._rename_retry

        def locked(src, dst):
            if src.name == "old-permit.json":
                raise PermissionError("locked")
            rename(src, dst)

        self.register.side_effect = ValueError("occupied")
        with patch.object(setup, "_rename_retry", side_effect=locked), self.assertRaises(OSError) as error:
            setup.update_existing(self.root)
        backup, = self.root.glob(".memory-setup-*/old-permit.json")
        self.assertEqual(backup.read_bytes(), previous)
        self.assertIn(str(backup.parent), str(error.exception))
        self.assertEqual(version.read_text("ascii"), "0.5.0a14")
        self.assertTrue((self.data / "personal.db").is_file())

    def test_missing_or_corrupt_database_is_blocked_and_repairable(self):
        self.install()
        db_path = self.data / "personal.db"
        db_path.unlink()
        with self.assertRaisesRegex(ValueError, "personal.db"):
            self.install()
        # Explicit repair recreates a working empty archive.
        extension = setup.install(self.root, "user@example.invalid", True, ["gemini"], repair=True)
        self.assertTrue(db_path.is_file())
        policy = json.loads(self.permit.read_bytes())
        script = extension.parent / "host.py"
        request = json.dumps({"op": "binding"}).encode()
        reply = subprocess.run([sys.executable, "-I", "-B", str(script), str(self.permit), policy["origin"]],
                               cwd=self.root, input=struct.pack("=I", len(request)) + request,
                               capture_output=True, check=True, timeout=20)
        self.assertEqual(json.loads(reply.stdout[4:])["status"], "binding")
        # Corrupted database must fail integrity verification instead of succeeding.
        db_path.write_bytes(b"not a sqlite database")
        with self.assertRaisesRegex(ValueError, "personal.db"):
            self.install()

    def test_uninstall_can_disconnect_coding_tools_while_preserving_archives(self):
        from io import StringIO
        from contextlib import redirect_stdout
        from memory import coding, coding_hooks

        self.install()
        home = self.root.parent / "vault"
        work = self.root.parent / "repo"
        work.mkdir()
        with patch.dict(os.environ, MEMORY_HOME=str(home)):
            with redirect_stdout(StringIO()):
                coding.main(["connect", "codex", "--global", "--capture"])
                coding.main(["connect", "claude", "--capture", "--workspace", str(work)])
            root = coding.folder(work)
            coding_hooks.handle(root, work, "codex", dict(
                session_id="s1", cwd=str(work), hook_event_name="UserPromptSubmit", prompt="orchard_912"))
            coding_hooks.handle(root, work, "codex", dict(
                session_id="s1", cwd=str(work), hook_event_name="Stop", last_assistant_message="kept_value"))
            active = setup.active_coding_connections()
            self.assertEqual(active["global_clients"], ["codex"])
            self.assertEqual(active["workspaces"], 1)
            summary = setup.uninstall(self.root, disconnect_coding=True)
            self.assertEqual((summary["global_revoked"], summary["workspace_revoked"]), (1, 1))
            self.assertEqual(setup.active_coding_connections(), dict(global_clients=[], workspaces=0))
            with self.assertRaises((OSError, ValueError)):
                coding_hooks.handle(root, work, "codex", dict(
                    session_id="s2", cwd=str(work), hook_event_name="UserPromptSubmit", prompt="orchard_912"))
            with self.assertRaises(ValueError):
                coding_hooks.handle(root, work, "claude", dict(
                    session_id="s2", cwd=str(work), hook_event_name="UserPromptSubmit", prompt="orchard_912"))
            # Local coding archive file is preserved on disk.
            self.assertTrue((root / "personal.db").is_file())

    def test_custom_install_root_resolution_and_registry_detection(self):
        # Non-existent custom path stays as chosen.
        custom_new = self.root.parent / "MyCustomMemory"
        self.assertEqual(setup.resolve_install_root(custom_new), custom_new.resolve())
        # Existing non-empty directory gets a clean MemoryDesktop subfolder instead of touching unrelated files.
        parent_tools = self.root.parent / "MyTools"
        parent_tools.mkdir()
        (parent_tools / "unrelated.txt").write_text("keep", encoding="utf8")
        resolved = setup.resolve_install_root(parent_tools)
        self.assertEqual(resolved, (parent_tools / "MemoryDesktop").resolve())
        # Installing into that resolved custom directory works and re-resolving keeps the exact folder.
        ext = setup.install(resolved, "", False, ["chatgpt"])
        self.assertTrue((ext / "manifest.json").is_file())
        self.assertEqual(setup.resolve_install_root(resolved), resolved)
        self.assertEqual((parent_tools / "unrelated.txt").read_text(encoding="utf8"), "keep")
        # Invalid path characters are rejected cleanly.
        with self.assertRaises(ValueError):
            setup.resolve_install_root(str(self.root.parent / "bad%path"))

    def test_relocate_from_existing_copies_wal_database_and_preserves_old_backup(self):
        old_root = self.root
        setup.install(old_root, "user@example.invalid", True, ["gemini"])
        db = Archive(old_root / "data/personal.db")
        db.set_profile("personal", "风格", "大白话", [])
        (old_root / "data/chatgpt.sha256").write_text("scope:" + "c" * 64, encoding="ascii")

        new_root = self.root.parent / "MovedDrive" / "MemoryDesktop"
        setup.relocate_from_existing(old_root, new_root)
        # Reinstall into new_root with blank email preserves migrated Gemini binding & profile data!
        ext = setup.install(new_root, "", True, ["gemini"])
        self.assertTrue((ext / "manifest.json").is_file())
        self.assertEqual(Archive(new_root / "data/personal.db").list_profile("personal")[0]["value"], "大白话")
        self.assertEqual((new_root / "data/chatgpt.sha256").read_text(encoding="ascii"), "scope:" + "c" * 64)
        new_pol = json.loads((new_root / "data/permit.json").read_bytes())
        self.assertTrue(new_pol.get("gemini_digest"))
        # Old database stays intact as backup while old registration was removed.
        self.assertTrue((old_root / "data/personal.db").is_file())
        self.assertTrue((old_root / "data/disabled.json").is_file())
