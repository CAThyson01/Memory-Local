"""Registration tests always use a fake registry, including on Windows."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tools.web_archive import register
from tools.web_archive.prepare import prepare


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        fake = MagicMock()
        patcher = patch.object(register, "winreg", fake)
        self.reg = patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve() / "lab"
        if not all(str(p).isascii() for p in (self.folder, sys.executable, register.__file__)):
            self.skipTest("Launcher requires ASCII paths")
        self.manifest = prepare(self.folder, "a"*32, "demo", "demo", "https://chatgpt.com/c/demo", 10)
        self.path = r"Software\Google\Chrome\NativeMessagingHosts\org.memory.archive"
        self.reg.QueryInfoKey.return_value = (0, 0, 0)

    def test_install_repeat_and_revoke(self):
        register.register(self.folder)
        self.reg.SetValueEx.assert_called_once_with(self.reg.CreateKeyEx.return_value, "", 0,
                                                   self.reg.REG_SZ, str(self.manifest))
        self.assertEqual(self.reg.CreateKeyEx.call_args.args[:2], (self.reg.HKEY_CURRENT_USER, self.path))
        self.reg.QueryInfoKey.return_value = (0, 1, 0)
        self.reg.QueryValueEx.return_value = (str(self.manifest), self.reg.REG_SZ)
        register.register(self.folder)
        self.reg.SetValueEx.assert_called_once()
        (self.folder / "permit.json").unlink()
        register.register(self.folder, remove=True)
        self.reg.DeleteKey.assert_called_once_with(self.reg.HKEY_CURRENT_USER, self.path)
        self.reg.OpenKey.side_effect = FileNotFoundError
        register.register(self.folder, remove=True)
        self.reg.DeleteKey.assert_called_once()

    def test_conflicts_never_overwrite_or_delete(self):
        self.reg.QueryInfoKey.return_value = (0, 1, 0)
        self.reg.QueryValueEx.return_value = ("another.json", self.reg.REG_SZ)
        for remove in (False, True):
            with self.assertRaises(ValueError):
                register.register(self.folder, remove=remove)
        self.reg.QueryValueEx.return_value = (str(self.manifest), self.reg.REG_SZ)
        for info in [(0, 2, 0), (1, 1, 0)]:
            self.reg.QueryInfoKey.return_value = info
            with self.assertRaises(ValueError):
                register.register(self.folder, remove=True)
        self.reg.SetValueEx.assert_not_called()
        self.reg.DeleteKey.assert_not_called()

    def test_tampered_manifest_and_launcher(self):
        original = json.loads(self.manifest.read_text(encoding="utf8"))
        for change in [dict(name="other"), dict(path="untrusted.cmd"), dict(allowed_origins=["*"]),
                       dict(allowed_origins=["chrome-extension://" + "b"*32 + "/"])]:
            self.manifest.write_text(json.dumps(original | change), encoding="utf8")
            with self.assertRaises(ValueError):
                register.register(self.folder)
        self.manifest.write_text(json.dumps(original), encoding="utf8")
        (self.folder / "launch.cmd").write_bytes(b"altered")
        with self.assertRaises(ValueError):
            register.register(self.folder)
        self.reg.CreateKeyEx.assert_not_called()

    def test_edge_and_chrome_registration(self):
        edge_path = r"Software\Microsoft\Edge\NativeMessagingHosts\org.memory.archive"
        register.register(self.folder, browsers=("chrome", "edge"))
        called_paths = [c.args[1] for c in self.reg.CreateKeyEx.call_args_list]
        self.assertEqual(called_paths, [self.path, edge_path])
        self.reg.QueryInfoKey.return_value = (0, 1, 0)
        self.reg.QueryValueEx.return_value = (str(self.manifest), self.reg.REG_SZ)
        register.register(self.folder, remove=True, browsers=("chrome", "edge"))
        deleted_paths = [c.args[1] for c in self.reg.DeleteKey.call_args_list]
        self.assertEqual(deleted_paths, [self.path, edge_path])
