"""Desktop delivery checks with isolated data, client homes, shortcuts and registry."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import tomllib
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch

from memory import client_config
from memory.archive import Archive
from tools.web_archive import register, setup_windows as setup


class DesktopDelivery(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.home = base / "home"
        self.root = base / "Old Install"
        self.target = base / "New Install"
        self.vault = base / "vault"
        self.grants = self.vault / "coding"
        stack.enter_context(patch.dict(os.environ, MEMORY_HOME=str(self.vault)))
        stack.enter_context(patch.object(register, "winreg", None))
        self.reg = stack.enter_context(patch.object(setup, "register"))
        self._remove_shortcut = setup.remove_desktop_shortcut
        self.shortcut = stack.enter_context(patch.object(setup, "remove_desktop_shortcut"))

    def write(self, name, content):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf8")
        return path

    def configure(self, client, *, enabled=True):
        return client_config.configure_clients([client], home=self.home, install_root=self.root,
                                               enabled=enabled)[client]

    def test_opencode_does_not_overwrite_or_remove_unrelated_memory_plugin(self):
        original = 'export default {id:"my-memory", setup() {}}\n'
        plugin = self.write(".config/opencode/plugins/memory.js", original)
        config = self.home / ".config/opencode/opencode.json"
        self.assertTrue(self.configure("opencode").startswith("error:"))
        self.assertFalse(config.exists())
        self.assertEqual(self.configure("opencode", enabled=False), "skipped")
        self.assertEqual(plugin.read_text(encoding="utf8"), original)

    def test_claude_invalid_settings_leave_mcp_untouched(self):
        original = '{"mcpServers": {"other": {"command":"other"}}}\n'
        path = self.write(".claude.json", original)
        self.write(".claude/settings.json", "{")
        self.assertTrue(self.configure("claude").startswith("error:"))
        self.assertEqual(path.read_text(encoding="utf8"), original)

    def test_foreign_memory_local_servers_and_unsupported_shapes_are_preserved(self):
        for client, name, original in (
            ("codex", ".codex/config.toml", '[mcp_servers.memory_local]\ncommand = "my-memory"\n'),
            ("claude", ".claude.json", '{"mcpServers": {"memory_local":{"command":"their-memory"}}}'),
            ("antigravity", ".gemini/config/mcp_config.json", '{"mcpServers":["other"]}'),
            ("opencode", ".config/opencode/opencode.json", '{"mcp":{"servers":{"memory_local":{"url":"local"}}}}'),
        ):
            with self.subTest(client=client):
                path = self.write(name, original)
                self.assertTrue(self.configure(client).startswith("error:"))
                self.configure(client, enabled=False)
                self.assertEqual(path.read_text(encoding="utf8"), original)

    def test_codex_mixed_hooks_and_multiline_values_keep_their_meaning(self):
        original = ('instructions = """first\n\n\n\nsecond"""\n'
                    '[[hooks.Stop]]\n'
                    'hooks = [{ command = "mem-coding hook codex" }, { command = "other-tool" }]\n')
        path = self.write(".codex/config.toml", original)
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                result = self.configure("codex", enabled=enabled)
                new = path.read_text(encoding="utf8")
                if result.startswith("error:"):
                    self.assertEqual(new, original)
                parsed = tomllib.loads(new)
                self.assertEqual(parsed["instructions"], tomllib.loads(original)["instructions"])
                self.assertIn("other-tool", new)

    def test_client_import_fails_if_another_process_saves_a_newer_file(self):
        config = self.write(".claude.json", '{"custom":1}')
        latest = self.write(".claude/settings.json", '{"other":2}')
        apply = client_config._apply

        def client_update(changes, previous):
            config.write_text('{"custom":42}', encoding="utf8")
            return apply(changes, previous)

        with patch.object(client_config, "_apply", side_effect=client_update):
            self.assertTrue(self.configure("claude").startswith("error:"))
        self.assertEqual(json.loads(config.read_bytes()), {"custom": 42})
        self.assertEqual(json.loads(latest.read_bytes()), {"other": 2})

    def test_second_config_write_error_rolls_back_first_one(self):
        config = self.write(".claude.json", '{"custom":1}')
        old = config.read_bytes()
        settings = self.write(".claude/settings.json", '{"other":2}')
        original_write = client_config._atomic_write

        def locked(path, text):
            if path == settings:
                raise PermissionError("locked")
            original_write(path, text)

        with patch.object(client_config, "_atomic_write", side_effect=locked):
            self.assertTrue(self.configure("claude").startswith("error:"))
        self.assertEqual(config.read_bytes(), old)
        self.assertEqual(json.loads(settings.read_bytes()), {"other": 2})

    def test_packaged_hooks_use_installed_binary_with_non_ascii_and_spaces(self):
        folder = self.root / "工具 & 客户端"
        app = folder / "app/Memory.exe"
        app.parent.mkdir(parents=True)
        app.write_bytes(b"MZ")
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(app)):
            for _ in range(2):
                result = client_config.configure_clients(client_config.CLIENTS, home=self.home, install_root=folder)
                self.assertEqual(set(result.values()), {"configured"})
            toml = tomllib.loads((self.home / ".codex/config.toml").read_text(encoding="utf8"))
            self.assertEqual(toml["mcp_servers"]["memory_local"]["command"], app.as_posix())
            self.assertEqual(len(toml["hooks"]["Stop"]), 1)
            self.assertEqual(toml["hooks"]["Stop"][0]["hooks"][0]["command"],
                             f'"{app.as_posix()}" coding hook codex')
            plugin = self.home / ".config/opencode/plugins/memory.js"
            self.assertIn(json.dumps(app.as_posix()), plugin.read_text(encoding="utf8"))
            result = client_config.configure_clients(client_config.CLIENTS, home=self.home, enabled=False)
            self.assertEqual(set(result.values()), {"removed"})
            self.assertFalse(plugin.exists())

    def test_pending_binding_and_previous_disabled_choices_survive_upgrade(self):
        self.assertEqual(setup._setup_defaults(self.root), (False, [], set()))
        setup.install(self.root, "", False, ["chatgpt"])
        permit = self.root / "data/permit.json"
        policy = json.loads(permit.read_bytes())
        self.assertEqual(policy["require_binding"], ["chatgpt", "gemini"])
        self.assertEqual(policy["pending_gemini"], dict(auto_profile=False, share=False))
        self.assertEqual(setup._setup_defaults(self.root), (False, ["chatgpt"], set()))
        setup.install(self.root, "", True, ["gemini"])
        policy = json.loads(permit.read_bytes())
        self.assertEqual(policy["pending_gemini"], dict(auto_profile=True, share=True))
        self.assertEqual(setup._setup_defaults(self.root), (True, ["gemini"], set()))
        setup.relocate_from_existing(self.root, self.target)
        self.assertEqual(setup._setup_defaults(self.target), (True, ["gemini"], set()))

    def test_install_config_conflict_grants_only_successful_clients(self):
        self.write(".claude/settings.json", "{")
        issues = []
        setup.install(self.root, "", False, [], connect_coding=["codex", "claude"],
                      configure_clients_home=self.home, issues=issues)
        self.assertIn("claude", " ".join(issues))
        self.assertTrue((self.grants / "grant-codex.json").exists())
        self.assertFalse((self.grants / "grant-claude.json").exists())
        self.assertFalse((self.home / ".claude.json").exists())

    def test_quoted_cli_hooks_only_remove_exact_memory_commands(self):
        unrelated = 'echo mem-coding hook claude'
        entries = [{"hooks": [{"type": "command", "command": cmd} for cmd in (
            unrelated, '"C:/Old App/mem-coding.exe" hook claude')]}]
        path = self.write(".claude/settings.json", json.dumps({"hooks": {"Stop": entries}}))
        self.assertEqual(self.configure("claude", enabled=False), "removed")
        commands = json.loads(path.read_bytes())["hooks"]["Stop"][0]["hooks"]
        self.assertEqual([h["command"] for h in commands], [unrelated])

    def test_uninstall_reports_denied_grants_and_keeps_app_for_retry(self):
        setup.install(self.root, "", False, [])
        self.grants.mkdir(parents=True)
        grant = self.grants / "grant-codex.json"
        grant.write_text('{"auto":true}', encoding="utf8")
        unlink = Path.unlink

        def checked(path, *args, **kwargs):
            if path == grant:
                raise PermissionError("grant is locked")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", checked), self.assertRaises((OSError, ValueError)):
            setup.uninstall(self.root, disconnect_coding=True)
        self.assertTrue((self.root / "app").is_dir())
        self.assertTrue((self.root / "data/personal.db").is_file())
        setup.uninstall(self.root, disconnect_coding=True)
        self.assertFalse(grant.exists())

    def test_keep_coding_connections_preserves_executable_until_revocation(self):
        def copy_app(path):
            path.mkdir()
            (path / "Memory.exe").write_bytes(b"fake")
        with patch.object(setup, "copy_app", side_effect=copy_app):
            setup.install(self.root, "", False, [], connect_coding=["codex"],
                          configure_clients_home=self.home, sync_coding_history=False)
        config = tomllib.loads((self.home / ".codex/config.toml").read_text("utf8"))
        command = Path(config["mcp_servers"]["memory_local"]["command"])
        self.assertTrue(command.is_file())
        self.assertTrue(setup.uninstall(self.root)["runtime_retained"])
        self.assertTrue(command.is_file())
        self.assertTrue((self.grants / "grant-codex.json").exists())
        self.assertFalse((self.root / "data/permit.json").exists())
        self.assertFalse(setup.is_existing_install(self.root))
        with self.assertRaises(ValueError):
            setup.update_existing(self.root)
        self.assertFalse((self.root / "data/permit.json").exists())
        self.assertFalse(setup.uninstall(self.root, disconnect_coding=True)["runtime_retained"])
        self.assertFalse(command.exists())
        self.assertFalse((self.grants / "grant-codex.json").exists())
        self.assertTrue((self.root / "data/personal.db").is_file())

    def test_source_install_clients_run_from_installed_copy_after_move_without_path(self):
        import subprocess
        setup.install(self.root, "", False, [], connect_coding={"codex": "recall"},
                      configure_clients_home=self.home, sync_coding_history=False)
        setup.relocate_from_existing(self.root, self.target, configure_clients_home=self.home)
        config = tomllib.loads((self.home / ".codex/config.toml").read_text("utf8"))
        server = config["mcp_servers"]["memory_local"]
        self.assertTrue(any(Path(arg) == self.target / "app/memory/coding.py" for arg in server["args"]))
        request = dict(jsonrpc="2.0", id=1, method="initialize", params={"protocolVersion": "2024-11-05"})
        result = subprocess.run(
            [server["command"], *server["args"]], input=(json.dumps(request) + "\n").encode(),
            cwd=self.home, capture_output=True, timeout=15, check=True,
            env=dict(os.environ, PATH="", HOME=str(self.home), USERPROFILE=str(self.home),
                     MEMORY_WEB_HOME=str(self.target / "data")),
        )
        self.assertEqual(json.loads(result.stdout)["result"]["protocolVersion"], "2024-11-05")
        self.assertTrue(setup.uninstall(self.target)["runtime_retained"])
        self.assertTrue((self.target / "app/memory/coding.py").is_file())
        self.assertFalse(setup.uninstall(self.target, disconnect_coding=True)["runtime_retained"])
        self.assertTrue((self.target / "data/personal.db").is_file())

    @skipUnless(os.name == "nt", "Windows installed app removal")
    def test_running_uninstaller_waits_for_exit_and_removes_only_retired_app(self):
        from contextlib import chdir
        import shutil
        import subprocess
        root = self.root / "测试 & User's Folder"
        setup.install(root, "", False, [])
        app = root / "app"
        exe = app / "Memory.exe"
        shutil.copy2(Path(os.environ["SystemRoot"]) / "System32/sort.exe", exe)
        db = root / "data/personal.db"
        original = db.read_bytes()
        defer = setup._defer_runtime_removal
        cleanups = []
        with subprocess.Popen([str(exe)], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as held:
            def start_cleanup(owner, retired):
                with patch.object(os, "getpid", return_value=held.pid):
                    cleanups.append(defer(owner, retired))

            try:
                with chdir(app), patch.object(setup, "FROZEN", True), patch.object(sys, "executable", str(exe)), \
                        patch.object(setup, "_stop_installed_processes"), \
                        patch.object(setup, "_defer_runtime_removal", side_effect=start_cleanup):
                    self.assertEqual(setup.detect_installed_root(), root)
                    setup.uninstall(root)
                self.assertFalse(app.exists())
                self.assertEqual(len(list(root.glob(".memory-uninstall-*/Memory.exe"))), 1)
                self.assertIsNone(cleanups[0].poll())
            finally:
                held.communicate(b"example", timeout=10)
                for proc in cleanups:
                    self.assertEqual(proc.wait(timeout=15), 0)
        self.assertFalse(list(root.glob(".memory-uninstall-*")))
        self.assertEqual(db.read_bytes(), original)
        self.assertTrue((root / "data/disabled.json").is_file())

    @skipUnless(os.name == "nt", "Windows installed app removal")
    def test_uninstaller_restore_when_cleanup_cannot_start(self):
        setup.install(self.root, "", False, [])
        exe = self.root / "app/Memory.exe"
        exe.touch()
        self.reg.reset_mock()
        with patch.object(setup, "FROZEN", True), patch.object(sys, "executable", str(exe)), \
                patch.object(setup, "_defer_runtime_removal", side_effect=PermissionError("denied")), \
                self.assertRaises(PermissionError):
            setup.uninstall(self.root)
        self.reg.assert_not_called()
        self.assertTrue(exe.is_file())
        self.assertTrue((self.root / "data/permit.json").is_file())
        self.assertFalse(list(self.root.glob(".memory-uninstall-*")))

    def test_control_center_reports_sanitized_and_detailed_configuration_errors(self):
        for status in ("error", "error:private-path"):
            issues = []
            setup._report_config_errors({"codex": status, "claude": "configured"}, issues)
            self.assertIn("codex", issues[0])
            self.assertNotIn("private-path", issues[0])
            self.assertNotIn("claude", issues[0])

    def test_control_center_changes_operate_on_each_client_under_an_isolated_os_home(self):
        from memory import exchange
        from tools.web_archive.host import Permit
        from tools.web_archive.manager import manage

        setup.install(self.root, "", False, [])
        binary = self.root / "app/Memory.exe"
        binary.write_bytes(b"fake")
        policy = self.root / "data/permit.json"
        permit = Permit(policy, json.loads(policy.read_bytes())["origin"])
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, CODEX_HOME="", CLAUDE_CONFIG_DIR="",
                                     USERPROFILE=str(self.home), HOME=str(self.home)))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(exchange, "home", return_value=self.vault))
        self.enterContext(patch.object(exchange, "web_root", return_value=policy.parent))
        self.enterContext(patch("memory.web_sync.scan_downloads_exports", return_value=[]))
        os.environ.pop("MEMORY_HOME", None)
        files = {
            "codex": [".codex/config.toml"],
            "claude": [".claude.json", ".claude/settings.json"],
            "antigravity": [".gemini/config/mcp_config.json", ".gemini/config/hooks.json"],
            "opencode": [".config/opencode/opencode.json", ".config/opencode/plugins/memory.js"],
        }
        for client, paths in files.items():
            with self.subTest(client=client):
                def toggle(enabled):
                    return manage(permit, dict(action="toggleCoding", client=client, enabled=enabled, sync=False))
                self.assertEqual(toggle(True)["configured"][client], "configured")
                self.assertTrue((self.grants / f"grant-{client}.json").exists())
                for name in paths:
                    self.assertIn(binary.as_posix(), (self.home / name).read_text("utf8"))
                self.assertEqual(toggle(False)["configured"][client], "removed")
                saved = json.loads((self.grants / f"grant-{client}.json").read_bytes())
                self.assertTrue(saved["disabled"])
                with self.assertRaises(PermissionError):
                    exchange.permission(self.grants / "project", client)
                for name in paths:
                    if (self.home / name).exists():
                        self.assertNotIn(binary.as_posix(), (self.home / name).read_text("utf8"))

    def test_recall_only_install_upgrade_and_reconnect_do_not_start_capture(self):
        from memory import exchange
        from tools.web_archive.host import Permit
        from tools.web_archive.manager import manage

        modes = dict(codex="recall", claude="capture")
        for _ in range(2):
            setup.install(self.root, "", False, [], connect_coding=modes)
        folder = self.root / "data"
        self.enterContext(patch.dict(os.environ, MEMORY_WEB_HOME=str(folder)))
        permit = Permit(folder / "permit.json", json.loads((folder / "permit.json").read_bytes())["origin"])
        info = manage(permit, dict(action="codingStatus"))
        self.assertEqual(setup._sharing_status(info, lambda zh, en: en)[0], "Link account")
        self.assertEqual(info["clients"]["codex"]["mode"], "recall")
        self.assertEqual(info["clients"]["claude"]["mode"], "capture")
        self.assertFalse(info["profile_settings"]["chatgpt_bound"])
        grant = self.grants / "grant-codex.json"
        policy = json.loads(grant.read_bytes())
        policy.update(project="group-a", sources=["synthetic"])
        grant.write_text(json.dumps(policy), encoding="utf8")
        sync = self.enterContext(patch("memory.discovery.sync_authorized_history", return_value={}))
        def toggle(enabled, **extra):
            return manage(permit, dict(action="toggleCoding", client="codex", enabled=enabled, sync=True, **extra))
        self.assertEqual(toggle(False)["clients"]["codex"]["resume_mode"], "recall")
        self.assertEqual(toggle(True)["clients"]["codex"]["mode"], "recall")
        restored = exchange.permission(self.grants / "workspace", "codex")
        for field in ("auto", "capture", "save", "project", "sources"):
            self.assertEqual(restored[field], policy[field])
        sync.assert_not_called()
        self.assertEqual(toggle(True, mode="capture")["clients"]["codex"]["mode"], "capture")
        sync.assert_called_once_with(platforms=["codex"])
        self.assertEqual(toggle(True, mode="recall")["clients"]["codex"]["mode"], "recall")
        self.assertFalse(json.loads(grant.read_bytes())["save"])
        sync.assert_called_once()
        with self.assertRaises(ValueError):
            toggle(True, mode="invalid")
        with self.assertRaises(ValueError):
            toggle(False, mode="capture")
        grant.write_text("{", encoding="utf8")
        with self.assertRaises(ValueError):
            toggle(True, mode="capture")
        self.assertEqual(grant.read_text(encoding="utf8"), "{")

    def test_isolated_group_restore_survives_install_move(self):
        from memory import exchange
        setup.install(self.root, "", False, [])
        old = self.root / "data"
        exchange.set_web_group(old, "family")
        exchange.set_web_group(old, "private")
        setup.relocate_from_existing(self.root, self.target)
        self.assertEqual(exchange.group(self.target / "data"), "private")
        self.assertEqual(exchange.resume_group(self.target / "data"), "family")

    def test_browser_choices_keep_edge_visible_when_chrome_exists(self):
        chrome = self.write("Google/Chrome/Application/chrome.exe", "")
        edge = self.write("Microsoft/Edge/Application/msedge.exe", "")
        with patch.dict(os.environ, PROGRAMFILES=str(self.home), LOCALAPPDATA=str(self.home),
                        **{"PROGRAMFILES(X86)": str(self.home)}):
            self.assertEqual(setup._installed_browsers(), {"Chrome": chrome, "Edge": edge})

    def test_upgrade_respects_existing_read_only_client_policy(self):
        self.grants.mkdir(parents=True)
        grant = self.grants / "grant-codex.json"
        policy = dict(auto=False, capture=False, save=False, revision="read-only")
        grant.write_text(json.dumps(policy), encoding="utf8")
        issues = []
        setup.install(self.root, "", False, [], connect_coding=["codex"], configure_clients_home=self.home,
                      issues=issues)
        self.assertIn("codex", " ".join(issues))
        self.assertEqual(json.loads(grant.read_bytes()), policy)

    def test_relocation_refuses_another_archive_and_leaves_source_live(self):
        setup.install(self.root, "first@example.invalid", False, [])
        setup.install(self.target, "second@example.invalid", False, [])
        permits = [root / "data/permit.json" for root in (self.root, self.target)]
        before = [p.read_bytes() for p in permits]
        self.reg.reset_mock()
        with self.assertRaises(ValueError):
            setup.relocate_from_existing(self.root, self.target)
        self.reg.assert_not_called()
        self.shortcut.assert_not_called()
        self.assertEqual([p.read_bytes() for p in permits], before)

    def test_relocation_rejects_missing_database_without_disabling_source(self):
        setup.install(self.root, "", False, [])
        (self.root / "data/personal.db").unlink()
        self.reg.reset_mock()
        with self.assertRaisesRegex(ValueError, "personal.db"):
            setup.relocate_from_existing(self.root, self.target)
        self.reg.assert_not_called()
        self.shortcut.assert_not_called()
        self.assertTrue((self.root / "data/permit.json").exists())
        self.assertFalse((self.target / "data").exists())

    def test_relocation_cannot_nest_installations(self):
        setup.install(self.root, "", False, [])
        with self.assertRaises(ValueError):
            setup.relocate_from_existing(self.root, self.root / "app/nested")
        self.assertTrue((self.root / "data/permit.json").exists())
        self.assertTrue(Archive(self.root / "data/personal.db").path.is_file())

    def test_relocation_failure_keeps_source_registration_and_permissions(self):
        setup.install(self.root, "original@example.invalid", True, ["gemini"])
        original = self.root / "data/permit.json"
        before = original.read_bytes()
        self.reg.reset_mock()
        with self.assertRaises(ValueError):
            setup.relocate_from_existing(self.root, self.target, email="wrong@example.invalid")
        self.reg.assert_not_called()
        self.assertEqual(original.read_bytes(), before)
        self.reg.side_effect = PermissionError("registry locked")
        with self.assertRaises(PermissionError):
            setup.relocate_from_existing(self.root, self.target)
        self.reg.assert_called_once_with(self.target / "data", desktop=True, replace_from=self.root / "data")
        self.shortcut.assert_not_called()
        self.assertEqual(original.read_bytes(), before)
        self.assertFalse((self.target / "data").exists())
        self.assertFalse((self.target / "app").exists())

    def test_registration_moves_only_an_exact_selected_old_host(self):
        setup.install(self.root, "", False, [])
        setup.install(self.target, "", False, [])
        fake = MagicMock()
        fake.QueryInfoKey.return_value = (0, 1, 0)
        fake.QueryValueEx.return_value = (str(self.root / "data" / setup.MANIFEST), fake.REG_SZ)
        with patch.object(register, "winreg", fake):
            with self.assertRaises(ValueError):
                register.register(self.target / "data", desktop=True, replace_from=self.home / "data")
            fake.SetValueEx.assert_not_called()
            register.register(self.target / "data", desktop=True, replace_from=self.root / "data")
        self.assertEqual(fake.SetValueEx.call_count, 2)
        fake.DeleteKey.assert_not_called()

    @skipUnless(os.name == "nt", "Windows setup layout")
    def test_laptop_height_keeps_the_install_button_reachable(self):
        import tkinter as tk
        from tkinter import ttk
        from tools.web_archive import ui_style

        def cap_height(win, **kwargs):
            win.update_idletasks()
            win.attributes("-alpha", 0.0)
            win.geometry("1200x688+4000+4000")
            win.deiconify()

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        measurements = []
        initial_modes = []

        def measure(win):
            try:
                initial_modes.extend(w.current() for w in widgets(win)
                                     if isinstance(w, ttk.Combobox) and "Recall only" in w.cget("values"))
                canvas = next(w for w in widgets(win) if isinstance(w, tk.Canvas))
                button = next(w for w in widgets(win) if isinstance(w, tk.Button)
                              and w.cget("text") == "Install & Auto-Configure")
                canvas.yview_moveto(1)
                win.update_idletasks()
                bottom = button.winfo_rooty() - win.winfo_rooty() + button.winfo_height()
                measurements.append((button.winfo_ismapped(), bottom, win.winfo_height()))
            finally:
                win.destroy()

        with patch.object(setup, "detect_installed_root", return_value=self.root), \
                patch.object(setup, "_is_chinese", return_value=False), \
                patch.object(ui_style, "detect_dpi", return_value=120), \
                patch.object(ui_style, "center_and_lift", side_effect=cap_height):
            setup.wizard(False, _capture_screenshot=measure)
        self.assertEqual(len(measurements), 1)
        self.assertEqual(initial_modes, [0] * len(setup.TOOL_NAMES))
        visible, bottom, height = measurements[0]
        self.assertTrue(visible)
        self.assertGreater(bottom, 0)
        self.assertLessEqual(bottom, height)

    @skipUnless(os.name == "nt", "Windows shortcut")
    def test_shortcut_does_not_replace_an_existing_unrelated_target(self):
        desktop = self.home / "桌面"
        owner = self.root / "中文路径"
        lnk = setup.create_desktop_shortcut(owner, desktop=desktop)
        self.assertEqual(Path(setup._shell_link(lnk)), owner / "data/open-app.cmd")
        before = lnk.read_bytes()
        with self.assertRaises(FileExistsError):
            setup.create_desktop_shortcut(self.target, desktop=desktop)
        self.assertEqual(lnk.read_bytes(), before)
        # Read the actual temporary shortcut instead of the mock used by uninstall.
        self.assertTrue(self._remove_shortcut(owner, desktop=desktop))

    @skipUnless(os.name == "nt", "Windows shortcut")
    def test_packaged_shortcut_round_trips_unicode_and_preserves_an_invalid_link(self):
        desktop = self.home / "桌面 Å"
        owner = self.root / "跨语言 тест"
        exe = owner / "app/Memory.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
        lnk = setup.create_desktop_shortcut(owner, desktop=desktop)
        self.assertEqual(Path(setup._shell_link(lnk)), exe)
        self.assertEqual(setup.create_desktop_shortcut(owner, desktop=desktop), lnk)
        lnk.write_bytes(b"not a shell link")
        self.assertFalse(self._remove_shortcut(owner, desktop=desktop))
        with self.assertRaises(OSError):
            setup.create_desktop_shortcut(owner, desktop=desktop)
        self.assertEqual(lnk.read_bytes(), b"not a shell link")

    @skipUnless(os.name == "nt", "Windows single-file installer")
    def test_single_file_installer_builds_and_extracts_cleanly(self):
        from hashlib import sha256
        import subprocess
        from tools.web_archive.build_windows import build_installer
        bundle = self.home / "fake-bundle"
        (bundle / "_internal").mkdir(parents=True)
        (bundle / "Memory.exe").write_bytes(b"MZ-fake-memory")
        (bundle / "_internal/hello.txt").write_text("ok", encoding="utf8")
        out_exe = self.home / "Memory-Setup-Test.exe"
        built = build_installer(bundle, out_exe, workroot=self.home / "work")
        self.assertEqual(built, out_exe)
        self.assertTrue(out_exe.is_file())
        checksum = out_exe.with_suffix(".exe.sha256").read_text("ascii")
        self.assertEqual(checksum.split(), [sha256(out_exe.read_bytes()).hexdigest(), out_exe.name])
        extracted = self.home / "extracted"
        proc = subprocess.run([str(out_exe), "--extract-only", str(extracted)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((extracted / "Memory/Memory.exe").read_bytes(), b"MZ-fake-memory")
        self.assertEqual((extracted / "Memory/_internal/hello.txt").read_text(encoding="utf8"), "ok")
        # _stop_installed_processes on an empty or non-matching folder must never touch current process.
        self.assertEqual(setup._stop_installed_processes(extracted / "Memory"), 0)

    def test_in_place_update_preserves_db_bindings_require_binding_coding_and_onnx_models(self):
        from memory import __version__
        from memory.archive import Archive

        setup.install(self.root, "owner@example.invalid", True, ["gemini", "chatgpt"],
                      connect_coding={"codex": "capture"}, configure_clients_home=self.home,
                      sync_coding_history=False)
        db = Archive(self.root / "data/personal.db")
        db.set_profile("personal", "editor", "VS Code", [])
        (self.root / "app/version.txt").write_text("0.5.0a14", encoding="ascii")

        # Simulate existing local ONNX models and a require_binding entry.
        models_dir = self.root / "app/_internal/models"
        for rel in setup.MODEL_FILES:
            p = models_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"fake-onnx-" + rel.encode("ascii"))
        permit_path = self.root / "data/permit.json"
        pol = json.loads(permit_path.read_bytes())
        pol["models"] = str(models_dir)
        pol["require_binding"] = ["chatgpt"]
        permit_path.write_text(json.dumps(pol, indent=2), encoding="utf8")

        # 1) Lightweight ONNX runtime-only updater preserves models, DB, bindings, and require_binding.
        issues = []
        with patch.object(setup, "_source_has_models", return_value=False), \
                patch.object(setup, "_source_has_onnx_runtime", return_value=True):
            result = setup.update_existing(self.root, issues=issues, configure_clients_home=self.home,
                                           sync_coding_history=False)
        self.assertEqual(issues, [])
        self.assertEqual(result["previous_version"], "0.5.0a14")
        self.assertEqual(result["version"], __version__)
        self.assertTrue(result["semantic_kept"])
        self.assertEqual(setup.read_installed_version(self.root), __version__)
        self.assertTrue(setup.has_valid_models(self.root / "app/_internal/models"))
        updated_pol = json.loads(permit_path.read_bytes())
        self.assertEqual(updated_pol["gemini_digest"], pol["gemini_digest"])
        self.assertEqual(set(updated_pol.get("require_binding", [])), {"chatgpt", "gemini"})
        self.assertEqual(updated_pol.get("models"), str(models_dir))
        self.assertTrue(updated_pol.get("auto_profile"))
        self.assertEqual(Archive(self.root / "data/personal.db").list_profile("personal")[0]["value"], "VS Code")

        # 2) Updating an ONNX install with a Lite package warns explicitly instead of silently stripping models.
        lite_issues = []
        with patch.object(setup, "_source_has_models", return_value=False), \
                patch.object(setup, "_source_has_onnx_runtime", return_value=False):
            lite_res = setup.update_existing(self.root, issues=lite_issues, configure_clients_home=self.home,
                                             sync_coding_history=False)
        self.assertFalse(lite_res["semantic_kept"])
        self.assertTrue(setup.has_valid_models(models_dir))
        self.assertTrue(any("ONNX" in msg or "语义模型" in msg for msg in lite_issues))

    @skipUnless(os.name == "nt", "Windows setup layout")
    def test_wizard_detects_existing_install_and_shows_update_mode(self):
        import tkinter as tk
        from tools.web_archive import ui_style

        setup.install(self.root, "owner@example.invalid", True, ["gemini"])
        (self.root / "app/version.txt").write_text("0.5.0a14", encoding="ascii")

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        seen = []

        def inspect(win):
            try:
                buttons = [w.cget("text") for w in widgets(win) if isinstance(w, tk.Button)]
                seen.append((win.title(), buttons))
            finally:
                win.destroy()

        with patch.object(setup, "detect_installed_root", return_value=self.root), \
                patch.object(setup, "_is_chinese", return_value=False), \
                patch.object(ui_style, "detect_dpi", return_value=96), \
                patch.object(ui_style, "center_and_lift", side_effect=lambda w, **kw: (w.attributes("-alpha", 0.0), w.deiconify())):
            setup.wizard(False, _capture_screenshot=inspect)
        self.assertEqual(len(seen), 1)
        title, buttons = seen[0]
        self.assertEqual(title, "Memory · Update")
        self.assertIn("Update Now", buttons)
        self.assertIn("Change Folder / Options…", buttons)
        self.assertNotIn("Install & Auto-Configure", buttons)

    def test_version_parsing_and_release_asset_selection_and_sha256_verification(self):
        from hashlib import sha256
        from io import BytesIO

        self.assertTrue(setup.is_newer_version("v0.5.0a15", "0.5.0a14"))
        self.assertTrue(setup.is_newer_version("0.5.0", "0.5.0a15"))
        self.assertTrue(setup.is_newer_version("0.5.1", "0.5.0"))
        self.assertFalse(setup.is_newer_version("0.5.0a15", "0.5.0a15"))
        self.assertFalse(setup.is_newer_version("0.5.0a14", "0.5.0a15"))

        self.assertEqual(setup.GITHUB_REPO, "CAThyson01/Memory-Local")
        base = f"https://github.com/{setup.GITHUB_REPO}/releases/download/v9.9.9/"
        payload = b"MZ-real-update-bytes"
        good_sha = sha256(payload).hexdigest()
        release_json = json.dumps({
            "tag_name": "v9.9.9",
            "html_url": f"https://github.com/{setup.GITHUB_REPO}/releases/tag/v9.9.9",
            "body": "Faster updates",
            "assets": [
                {"name": "Memory-Setup-9.9.9-Lite.exe", "size": 100, "browser_download_url": base + "Memory-Setup-9.9.9-Lite.exe"},
                {"name": "Memory-Update-9.9.9-ONNX.exe", "size": len(payload), "browser_download_url": base + "Memory-Update-9.9.9-ONNX.exe"},
                {"name": "Memory-Update-9.9.9-ONNX.exe.sha256", "size": 90, "browser_download_url": base + "Memory-Update-9.9.9-ONNX.exe.sha256"},
                {"name": "Memory-Setup-9.9.9-Local-ONNX.exe", "size": 500, "browser_download_url": base + "Memory-Setup-9.9.9-Local-ONNX.exe"},
            ],
        }).encode("utf8")

        class FakeResp(BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.headers = {"Content-Length": str(len(data))}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(req, timeout=10):
            url = req.full_url
            if url.endswith("/releases/latest"):
                return FakeResp(release_json)
            if url.endswith(".sha256"):
                return FakeResp(f"{good_sha}  Memory-Update-9.9.9-ONNX.exe\n".encode("ascii"))
            return FakeResp(payload)

        onnx_info = setup.check_latest_release(use_onnx=True, opener=fake_open)
        self.assertTrue(onnx_info["has_update"])
        self.assertEqual(onnx_info["asset"]["name"], "Memory-Update-9.9.9-ONNX.exe")
        lite_info = setup.check_latest_release(use_onnx=False, opener=fake_open)
        self.assertEqual(lite_info["asset"]["name"], "Memory-Setup-9.9.9-Lite.exe")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            setup.download_update_asset(lite_info, self.home / "no-checksum", opener=self.fail)
        for raw in (b"", b"wrong", f"{good_sha}  different.exe\n".encode()):
            with self.subTest(checksum=raw), self.assertRaisesRegex(ValueError, "SHA-256"):
                setup.download_update_asset(onnx_info, self.home / "bad-checksum",
                                            opener=lambda req, timeout: FakeResp(raw))
        mismatched = dict(onnx_info, asset=dict(onnx_info["asset"], size=len(payload) + 1))
        with self.assertRaises(ValueError):
            setup.download_update_asset(mismatched, self.home / "truncated", opener=fake_open)
        self.assertFalse(list((self.home / "truncated").glob("*")))

        out = setup.download_update_asset(onnx_info, self.home / "dl", opener=fake_open)
        self.assertEqual(out.read_bytes(), payload)

        # Tampered payload must be rejected and cleaned up.
        def bad_open(req, timeout=10):
            if req.full_url.endswith(".sha256"):
                return FakeResp(f"{'0' * 64}  Memory-Update-9.9.9-ONNX.exe\n".encode("ascii"))
            return FakeResp(payload)

        with self.assertRaisesRegex(ValueError, "SHA-256"):
            setup.download_update_asset(onnx_info, self.home / "dl-bad", opener=bad_open)
        self.assertFalse(list((self.home / "dl-bad").glob("*")))

        # Untrusted download domain must be refused.
        evil = dict(onnx_info, asset=dict(onnx_info["asset"], url="https://evil.example/Memory-Update-9.9.9-ONNX.exe"))
        with self.assertRaises(ValueError):
            setup.download_update_asset(evil, self.home / "dl-evil", opener=fake_open)

    def test_release_check_falls_back_to_prereleases_on_404_and_handles_empty(self):
        from io import BytesIO
        import urllib.error

        class FakeResp(BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        base = f"https://github.com/{setup.GITHUB_REPO}/releases/download/v9.0.0a2/"
        list_json = json.dumps([
            {"tag_name": "v9.9.0", "draft": True, "assets": []},
            {"tag_name": "v9.0.0a1", "prerelease": True, "draft": False, "assets": []},
            {
                "tag_name": "v9.0.0a2",
                "prerelease": True,
                "draft": False,
                "html_url": f"https://github.com/{setup.GITHUB_REPO}/releases/tag/v9.0.0a2",
                "assets": [
                    {"name": "Memory-Update-9.0.0a2-ONNX.exe", "size": 42,
                     "browser_download_url": base + "Memory-Update-9.0.0a2-ONNX.exe"},
                ],
            },
        ]).encode("utf8")

        def prerelease_open(req, timeout=10):
            if req.full_url.endswith("/releases/latest"):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
            if "/releases?per_page=" in req.full_url:
                return FakeResp(list_json)
            raise AssertionError(req.full_url)

        info = setup.check_latest_release(use_onnx=True, opener=prerelease_open)
        self.assertEqual(info["latest"], "9.0.0a2")
        self.assertTrue(info["has_update"])
        self.assertEqual(info["asset"]["name"], "Memory-Update-9.0.0a2-ONNX.exe")

        def empty_open(req, timeout=10):
            self.assertTrue(req.full_url.startswith("https://api.github.com/repos/CAThyson01/Memory-Local/"))
            if req.full_url.endswith("/releases/latest"):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
            return FakeResp(b"[]")

        def missing_open(req, timeout=10):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        for opener in (empty_open, missing_open):
            for chinese, message in ((False, "No GitHub releases"), (True, "暂无可用")):
                with setup._use_ui_lang(chinese), self.assertRaisesRegex(ValueError, message):
                    setup.check_latest_release(use_onnx=False, opener=opener)

        # HTTP 403/429 API rate limit falls back cleanly to non-API github.com/releases/latest.
        class RedirectResp:
            def __init__(self, final_url, size=0):
                self._url = final_url
                self.headers = {"Content-Length": str(size)} if size else {}

            def geturl(self):
                return self._url

            def read(self, n=-1):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def rate_limited_open(req, timeout=10):
            url = req.full_url
            if url.startswith("https://api.github.com/"):
                raise urllib.error.HTTPError(url, 403, "rate limit exceeded", {}, None)
            if url == f"https://github.com/{setup.GITHUB_REPO}/releases/latest":
                return RedirectResp(f"https://github.com/{setup.GITHUB_REPO}/releases/tag/v9.8.7")
            if url == f"https://github.com/{setup.GITHUB_REPO}/releases/download/v9.8.7/Memory-Update-9.8.7-ONNX.exe.sha256":
                return RedirectResp(url, size=99)
            if url == f"https://github.com/{setup.GITHUB_REPO}/releases/download/v9.8.7/Memory-Update-9.8.7-ONNX.exe":
                return RedirectResp(url, size=52000000)
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        web_info = setup.check_latest_release(use_onnx=True, opener=rate_limited_open)
        self.assertTrue(web_info["has_update"])
        self.assertEqual(web_info["latest"], "9.8.7")
        self.assertEqual(web_info["asset"]["name"], "Memory-Update-9.8.7-ONNX.exe")
        self.assertEqual(web_info["asset"]["size"], 52000000)
        self.assertTrue(web_info["asset"]["sha256_url"].endswith(".sha256"))

    def test_ui_language_persistence_relocation_and_detached_dashboard_launch(self):
        setup.install(self.root, "", False, [])
        self.assertEqual(setup.read_ui_language(self.root), "auto")
        self.assertTrue(setup.save_ui_language(self.root, "en"))
        self.assertEqual(setup.read_ui_language(self.root), "en")
        self.assertFalse(setup._resolve_chinese(self.root))
        self.assertTrue(setup._resolve_chinese(self.root, "zh-CN"))
        with self.assertRaises(ValueError):
            setup.save_ui_language(self.root, "fr-FR")

        # Relocation preserves persisted UI language preference.
        setup.relocate_from_existing(self.root, self.target)
        self.assertEqual(setup.read_ui_language(self.target), "en")

        # Resetting back to auto removes ui-language file.
        self.assertTrue(setup.save_ui_language(self.target, "auto"))
        self.assertFalse((self.target / "data/ui-language").exists())

        # Detached frozen launch spawns installed app/Memory.exe rather than running in temp dir.
        fake_exe = self.target / "app/Memory.exe"
        fake_exe.parent.mkdir(parents=True, exist_ok=True)
        fake_exe.write_bytes(b"MZ")
        temp_exe = self.home / "temp-installer/Memory.exe"
        temp_exe.parent.mkdir(parents=True, exist_ok=True)
        temp_exe.write_bytes(b"MZ")
        with patch.object(setup, "FROZEN", True), \
                patch.object(setup.sys, "executable", str(temp_exe)), \
                patch.object(setup.subprocess, "Popen") as popen:
            launched = setup._launch_installed_dashboard(self.target, initial_status="Updated!", lang="en")
        self.assertTrue(launched)
        popen.assert_called_once()
        cmd = popen.call_args[0][0]
        self.assertEqual(cmd[:3], [str(fake_exe), "--open", str(self.target)])
        self.assertIn("--status", cmd)
        self.assertIn("Updated!", cmd)
        self.assertIn("--lang", cmd)
        self.assertIn("en", cmd)

    @skipUnless(os.name == "nt", "Windows setup layout")
    def test_onnx_update_full_options_keeps_semantic_toggle_and_lite_does_not_auto_downgrade(self):
        import tkinter as tk
        from tools.web_archive import ui_style

        setup.install(self.root, "owner@example.invalid", True, ["gemini"])
        models_dir = self.root / "app/_internal/models"
        for rel in setup.MODEL_FILES:
            p = models_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"fake-onnx")
        permit_path = self.root / "data/permit.json"
        pol = json.loads(permit_path.read_bytes())
        pol["models"] = str(models_dir)
        permit_path.write_text(json.dumps(pol, indent=2), encoding="utf8")

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        # 1) Full wizard via ONNX runtime-only updater still offers semantic search toggle.
        found_semantic = []

        def inspect_full(win):
            try:
                labels = [w.cget("text") for w in widgets(win) if isinstance(w, tk.Widget) and "text" in w.keys()]
                found_semantic.append(any("offline semantic search" in str(t).lower() for t in labels))
            finally:
                win.destroy()

        with patch.object(setup, "detect_installed_root", return_value=self.root), \
                patch.object(setup, "_is_chinese", return_value=False), \
                patch.object(setup, "_source_has_models", return_value=False), \
                patch.object(setup, "_source_has_onnx_runtime", return_value=True), \
                patch.object(ui_style, "detect_dpi", return_value=96), \
                patch.object(ui_style, "center_and_lift", side_effect=lambda w, **kw: (w.attributes("-alpha", 0.0), w.deiconify())):
            setup.wizard(False, force_full=True, _capture_screenshot=inspect_full)
        self.assertEqual(found_semantic, [True])

        # 2) Lite package with auto_update=True over ONNX install must NOT auto-run downgrade without user click,
        # whereas an ONNX-compatible updater with auto_update=True DOES auto-trigger update_existing.
        with patch.object(setup, "detect_installed_root", return_value=self.root), \
                patch.object(setup, "_is_chinese", return_value=False), \
                patch.object(setup, "_source_has_models", return_value=False), \
                patch.object(setup, "_source_has_onnx_runtime", return_value=False), \
                patch.object(setup, "update_existing") as upd_mock, \
                patch.object(ui_style, "detect_dpi", return_value=96), \
                patch.object(ui_style, "center_and_lift", side_effect=lambda w, **kw: (w.attributes("-alpha", 0.0), w.deiconify())):
            setup.wizard(False, auto_update=True, _capture_screenshot=lambda w: w.after(200, w.destroy))
        upd_mock.assert_not_called()

        with patch.object(setup, "detect_installed_root", return_value=self.root), \
                patch.object(setup, "_is_chinese", return_value=False), \
                patch.object(setup, "_source_has_models", return_value=False), \
                patch.object(setup, "_source_has_onnx_runtime", return_value=True), \
                patch.object(setup, "update_existing", return_value=dict(extension=str(self.root / "app"), previous_version="0.5.0a15")) as upd_mock, \
                patch.object(setup, "_launch_installed_dashboard"), \
                patch.object(ui_style, "detect_dpi", return_value=96), \
                patch.object(ui_style, "center_and_lift", side_effect=lambda w, **kw: (w.attributes("-alpha", 0.0), w.deiconify())):
            setup.wizard(False, auto_update=True, reopen_dashboard=True,
                         _capture_screenshot=lambda w: w.after(500, lambda: w.winfo_exists() and w.destroy()))
        upd_mock.assert_called_once()

    def test_active_ui_lang_overrides_backend_msg_and_history_dialog_language(self):
        from memory import history_dialog

        setup.install(self.root, "", False, [])
        setup.save_ui_language(self.root, "en")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MEMORY_LANG", None)
            with patch.object(setup, "_system_is_chinese", return_value=True), \
                    patch.object(setup, "detect_installed_root", return_value=self.root):
                self.assertFalse(setup._resolve_chinese(self.root))
                self.assertTrue(setup._resolve_chinese(self.root, "auto"))
                self.assertFalse(history_dialog._is_chinese_ui())
                self.assertTrue(history_dialog._is_chinese_ui("zh-CN"))
                with setup._use_ui_lang(False):
                    self.assertEqual(setup._msg("中文提示", "English message"), "English message")
                self.assertEqual(setup._msg("中文提示", "English message"), "中文提示")

    @skipUnless(os.name == "nt", "Windows GUI launcher shortcut")
    def test_gui_launcher_builds_and_shortcuts_upgrade_from_console_exe(self):
        from tools.web_archive.build_windows import build_gui_launcher

        desktop = self.home / "桌面 GUI"
        owner = self.root / "GUI App"
        exe = owner / "app/Memory.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        # Existing install shortcut pointing to Memory.exe
        lnk = setup.create_desktop_shortcut(owner, desktop=desktop)
        self.assertEqual(Path(setup._shell_link(lnk)), exe)

        # Build real MemoryGUI.exe via csc.exe; shortcut seamlessly migrates to MemoryGUI.exe
        gui_exe = build_gui_launcher(owner / "app/MemoryGUI.exe")
        self.assertTrue(gui_exe.is_file())
        lnk2 = setup.create_desktop_shortcut(owner, desktop=desktop)
        self.assertEqual(lnk2, lnk)
        self.assertEqual(Path(setup._shell_link(lnk2)), gui_exe)
        self.assertTrue(self._remove_shortcut(owner, desktop=desktop))
