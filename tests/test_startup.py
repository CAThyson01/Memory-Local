import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.session_start import startup


class SessionStart(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "工作树"
        self.record = self.base / "binding.json"
        startup.Vault(self.base).init("edge")
        self.project = self.base / "projects" / "edge"
        self.state = self.project / "STATE.md"
        self.decisions = self.project / "DECISIONS.md"
        with self.state.open("ab") as f:
            f.write(b"- [a] PRIVATE\n")
        with self.decisions.open("ab") as f:
            f.write(b"- [b] SECRET\n")
        self.git("init", "-q", "-b", "main", str(self.repo))
        self.git("-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                 "user.email=fixture@example.invalid", "commit", "-qm", "A", "--allow-empty")
        self.event = dict(hook_event_name="SessionStart", cwd=str(self.repo), source="startup")
        self.bind("标记A")

    def git(self, *args):
        # Windows can drop empty Git config values after patch.dict(os.environ).
        subprocess.run(["git", *args], check=True, capture_output=True, env=os.environ.copy())

    def bind(self, note):
        startup.bind(self.record, self.repo, self.project, "demo", note)

    def run_hook(self, data=None):
        result = subprocess.run([sys.executable, "-I", startup.__file__, "hook",
                                 str(self.record), "demo"], input=data or json.dumps(self.event).encode(),
                                capture_output=True, check=True, timeout=3)
        self.assertNotIn(b"PRIVATE", result.stdout + result.stderr)
        self.assertNotIn(b"SECRET", result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_lifecycle(self):
        for source in ("startup", "resume", "compact"):
            self.event["source"] = source
            out = self.run_hook()["hookSpecificOutput"]
            self.assertEqual(out["hookEventName"], "SessionStart")
            self.assertTrue(out["additionalContext"].endswith("标记A"))

    def test_refresh(self):
        self.state.write_bytes(self.state.read_bytes().replace(b"PRIVATE", b"NEW"))
        self.assertEqual(self.run_hook(), {})
        self.record.unlink()
        self.bind("标记B")
        self.assertTrue(self.run_hook()["hookSpecificOutput"]["additionalContext"].endswith("标记B"))
        self.decisions.write_bytes(b"C")
        self.assertEqual(self.run_hook(), {})

    def test_other_worktree(self):
        other = self.base / "other"
        self.git("-C", str(self.repo), "worktree", "add", "-q", "-b", "other", str(other))
        self.event["cwd"] = str(other)
        self.assertEqual(self.run_hook(), {})

    def test_branch(self):
        self.git("-C", str(self.repo), "switch", "-qc", "new")
        self.assertEqual(self.run_hook(), {})

    def test_invalid(self):
        self.assertEqual(self.run_hook(b"bad"), {})
        self.record.write_bytes(b"{")
        self.assertEqual(self.run_hook(), {})
        self.record.unlink()
        self.assertEqual(self.run_hook(), {})

    def test_wrong_task_and_expiry(self):
        self.assertEqual(startup.render(self.event, self.record, "other"), {})
        with patch("tools.session_start.startup.time.time", return_value=10**11):
            self.assertEqual(startup.render(self.event, self.record, "demo"), {})

    def test_no_replacement(self):
        with self.assertRaises(FileExistsError):
            self.bind("different")
        with self.assertRaises(ValueError):
            self.bind("字"*334)

    def test_other_events(self):
        for key, value in (("source", "fork"), ("hook_event_name", "Stop"), ("cwd", ".")):
            self.assertEqual(startup.render({**self.event, key:value}, self.record, "demo"), {})

    def test_timeout(self):
        with patch("tools.session_start.startup.subprocess.check_output", side_effect=subprocess.TimeoutExpired("git", .55)), \
             patch("tools.session_start.startup.sys.stdin") as stream:
            stream.buffer.read.return_value = json.dumps(self.event).encode()
            self.assertEqual(startup.hook(self.record, "demo"), {})


    def test_approval_change(self):
        (self.project / ".blind.json").write_text('{"a":"changed"}')
        self.assertEqual(self.run_hook(), {})

    def test_state_changes_during_review(self):
        self.record.unlink()
        old = startup.revision(self.project)
        with self.state.open("ab") as f:
            f.write(b"- [extra] update\n")
        with self.assertRaisesRegex(ValueError, "changed during review"):
            startup.bind(self.record, self.repo, self.project, "demo", "test", expected=old)
        self.assertFalse(self.record.exists())

    def test_checkout_changes_during_review(self):
        self.record.unlink()
        before = startup.identity(self.repo)
        self.git("-C", str(self.repo), "switch", "-qc", "changed")
        with self.assertRaisesRegex(ValueError, "checkout changed"):
            startup.bind(self.record, self.repo, self.project, "demo", "test", checkout=before)
        self.assertFalse(self.record.exists())
