"""Exercise the actual launch commands of a source-only desktop install."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest

from memory import client_config
from tests.coding_smoke import rpc
from tools.web_archive.setup_windows import copy_app


class SourceInstall(unittest.TestCase):
    def test_desktop_connections_work_without_pip_or_path(self):
        with TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root, work, home = base / "My 程序 & tools", base / "repo", base / "home"
            work.mkdir()
            home.mkdir()
            copy_app(root / "app")
            env = dict(os.environ, MEMORY_HOME=str(base / "private"), MEMORY_WEB_HOME=str(base / "web"),
                       MEMORY_AUTO_SYNC="0", PATH="", USERPROFILE=str(home), HOME=str(home))
            command = [sys.executable, "-I", "-B", str(root / "app/memory/coding.py")]
            names = client_config.CLIENTS
            subprocess.run([*command, "connect", *names, "--global", "--capture", "--allow-save"],
                           cwd=work, env=env, check=True, capture_output=True, timeout=20)
            for _ in range(2):
                status = client_config.configure_clients(names, install_root=root, home=home)
                self.assertEqual(set(status.values()), {"configured"})

            def config(path):
                return json.loads((home / path).read_bytes())

            codex = tomllib.loads((home / ".codex/config.toml").read_text("utf8"))
            self.assertEqual(len(codex["hooks"]["Stop"]), 1)
            servers = [
                codex["mcp_servers"]["memory_local"],
                config(".claude.json")["mcpServers"]["memory_local"],
                config(".gemini/config/mcp_config.json")["mcpServers"]["memory_local"],
            ]
            commands = [[server["command"], *server["args"]] for server in servers]
            commands.append(config(".config/opencode/opencode.json")["mcp"]["servers"]["memory_local"]["command"])
            for launch in commands:
                self.assertTrue(Path(launch[0]).is_absolute())
                self.assertEqual(launch[1:3], ["-I", "-B"])
                self.assertIn("untrusted_history", rpc(launch, work, env, "memory_catalog"))

            def hook(command_text, **fields):
                event = {"cwd": str(work), "session_id": "source-test", **fields}
                return subprocess.check_output(command_text, shell=True, cwd=work, env=env, timeout=20,
                                               input=json.dumps(event).encode())

            for kind, payload in [
                ("UserPromptSubmit", dict(prompt="The selected cover for source_demo_247?")),
                ("Stop", dict(last_assistant_message="Moss green")),
            ]:
                hook(codex["hooks"][kind][0]["hooks"][0]["command"], hook_event_name=kind, **payload)
            claude = config(".claude/settings.json")["hooks"]["UserPromptSubmit"][0]["hooks"][0]
            packet = hook(claude["command"], hook_event_name="UserPromptSubmit", prompt="source_demo_247")
            self.assertIn("Moss green", json.loads(packet)["hookSpecificOutput"]["additionalContext"])
            plugin = home / ".config/opencode/plugins/memory.js"
            self.assertTrue(client_config._managed_plugin(plugin.read_bytes()))
            result = client_config.configure_clients(names, install_root=root, home=home, enabled=False)
            self.assertEqual(set(result.values()), {"removed"})
            self.assertFalse(plugin.exists())

    def test_unrelated_python_invocations_are_not_managed(self):
        for other in ('python -I -B "/other/coding.py" hook claude',
                      'python -I -B "/test/app/memory/coding.py" hook claude && other',
                      'python "/test/app/memory/coding.py" hook claude'):
            self.assertFalse(client_config._is_memory_hook(other, "claude"))

    def test_project_source_install_uses_absolute_hooks(self):
        with TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            work = base / "project"
            work.mkdir()
            env = dict(os.environ, PATH="", MEMORY_HOME=str(base / "private"),
                       MEMORY_WEB_HOME=str(base / "web"), MEMORY_AUTO_SYNC="0")
            command = [sys.executable, "-I", "-B", str(Path(client_config.__file__).with_name("coding.py"))]
            subprocess.run([*command, "connect", "claude", "opencode", "--install", "--absolute", "--capture"],
                           cwd=work, env=env, check=True, capture_output=True, timeout=20)
            config = json.loads((work / ".claude/settings.local.json").read_bytes())
            self.assertIn("coding.py", config["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"])
            self.assertIn("coding.py", (work / ".opencode/plugins/memory.js").read_text("utf8"))
