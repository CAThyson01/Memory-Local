"""Windows robustness tests: Chinese paths, launch.cmd execution, SQLite concurrency, case-insensitive paths, and AV replace retries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from memory import coding_hooks, discovery, exchange
from memory.archive import Archive
from memory.mcp import ExistingArchive
from tools.web_archive import host, setup_windows as setup
from tools.web_archive.register import _validate


class WindowsRobustnessTests(unittest.TestCase):
    def test_chinese_username_and_spaces_launcher_executes_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "测试用户 资料" / "Memory 桌面"
            with patch.object(setup, "register"):
                ext = setup.install(root, "", False, ["chatgpt"])
            data = root / "data"
            _validate(data / setup.MANIFEST, "org.memory.archive", desktop=True)
            launcher = data / "launch.cmd"
            raw = launcher.read_bytes()
            self.assertIn(b"chcp 65001", raw)
            self.assertTrue((ext / "icons/icon128.png").is_file())
            if os.name == "nt":
                policy = json.loads((data / "permit.json").read_bytes())
                req = json.dumps({"op": "binding"}).encode("utf8")
                framed = struct.pack("=I", len(req)) + req
                proc = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(launcher), policy["origin"]],
                    cwd=root, input=framed, capture_output=True, timeout=20, check=True,
                )
                self.assertEqual(proc.stderr, b"")
                size = struct.unpack("=I", proc.stdout[:4])[0]
                reply = json.loads(proc.stdout[4:4 + size].decode("utf8"))
                self.assertEqual(reply["status"], "binding")

    def test_sqlite_concurrent_writers_and_readonly_readers_do_not_lock_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp).resolve() / "personal.db"
            archive = Archive(db_path)
            with closing(archive._connect()) as db:
                mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")

            def write_worker(idx):
                for j in range(15):
                    archive.set_profile("personal", f"k{idx}_{j}", f"value {idx} {j}", ["test"])
                return True

            def read_worker(_):
                reader = ExistingArchive(db_path)
                for _ in range(25):
                    with closing(reader._connect()) as db:
                        db.execute("SELECT count(*) FROM profile_entries").fetchone()
                return True

            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = [pool.submit(write_worker, i) for i in range(3)]
                futures += [pool.submit(read_worker, i) for i in range(3)]
                for fut in futures:
                    self.assertTrue(fut.result())

    @unittest.skipUnless(os.name == "nt", "Windows drive-letter casing test")
    def test_lowercase_drive_letter_paths_work_in_permit_and_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "MemoryCase"
            with patch.object(setup, "register"):
                setup.install(root, "user@example.invalid", True, ["gemini"])
            permit_path = root / "data/permit.json"
            policy = json.loads(permit_path.read_bytes())
            # Rewrite database path with lowercase drive letter
            db_str = policy["database"]
            policy["database"] = db_str[0].lower() + db_str[1:]
            permit_path.write_text(json.dumps(policy), encoding="utf8")
            lower_permit = Path(str(permit_path)[0].lower() + str(permit_path)[1:])
            loaded = host.Permit(lower_permit, policy["origin"])
            self.assertEqual(loaded.project, "personal")
            with patch.dict(os.environ, MEMORY_WEB_HOME=str(root / "data")):
                sources = list(exchange.web_sources(root / "data", "default"))
                self.assertEqual(len(sources), 1)

            # Lowercase drive letter in Antigravity transcriptPath
            fake_home = Path(tmp).resolve() / "home"
            logs = fake_home / ".gemini/antigravity/brain/conv123/.system_generated/logs"
            logs.mkdir(parents=True)
            tr = logs / "transcript_full.jsonl"
            tr.write_text(
                json.dumps({"type": "USER_INPUT", "status": "DONE", "source": "USER_EXPLICIT", "content": "hi"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "source": "MODEL", "content": "hello"}) + "\n",
                encoding="utf8",
            )
            tr_lower = str(tr)[0].lower() + str(tr)[1:]
            with patch.object(Path, "home", return_value=fake_home):
                prompt, reply = coding_hooks.agy_turn({"conversationId": "conv123", "transcriptPath": tr_lower})
            self.assertEqual((prompt, reply), ("hi", "hello"))

    def test_atomic_replace_retries_transient_windows_permission_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "stage.tmp"
            dst = Path(tmp) / "permit.json"
            src.write_text("new-content", encoding="utf8")
            dst.write_text("old-content", encoding="utf8")
            calls = {"n": 0}
            real_replace = Path.replace

            def flaky_replace(self_path, target):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("Simulated Windows Defender lock")
                return real_replace(self_path, target)

            with patch.object(Path, "replace", flaky_replace):
                host._atomic_replace(src, dst)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(dst.read_text(encoding="utf8"), "new-content")

    @unittest.skipUnless(os.name == "nt", "Windows LOCALAPPDATA OpenCode discovery")
    def test_windows_localappdata_opencode_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            work = base / "myproj"
            work.mkdir()
            local_app = base / "localapp"
            oc_db = local_app / "opencode/opencode.db"
            oc_db.parent.mkdir(parents=True)
            with closing(sqlite3.connect(oc_db)) as db, db:
                db.execute("CREATE TABLE session(id TEXT, parent_id TEXT, directory TEXT)")
                db.execute("INSERT INTO session VALUES('s1', NULL, ?)", (str(work),))
            with patch.object(Path, "home", return_value=base / "emptyhome"), \
                 patch.dict(os.environ, LOCALAPPDATA=str(local_app), XDG_DATA_HOME=str(base / "emptyxdg")):
                found = list(discovery.discover())
            self.assertTrue(any(p == "opencode" and exchange.same_path(w, work) for p, w, _ in found))


if __name__ == "__main__":
    unittest.main()
