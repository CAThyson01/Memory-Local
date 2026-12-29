import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from memory.cli import execute, parser
from examples.custom_demo_agent import respond


class Integration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.call("init", "demo")
        (self.root / "projects/demo/STATE.md").write_text(
            "## objective\n- [goal] 注册设备\n## constraints\n- [ram] 512MB\n"
            "## observations\n- [test] Broker 结果\n## questions\n## next_steps\n"
            "## proposed_decisions\n- [idea] MQTT\n", encoding="utf-8")

    def call(self, *args):
        with patch("memory.cli.confirm"), patch("sys.stderr"):
            return execute(parser().parse_args(["--home", str(self.root), *map(str, args)]))

    def test_roundtrip(self):
        out = self.root / "packet.json"
        self.call("handoff", "demo", "--dest", "unregistered", "--json", "--out", out)
        incoming = self.root / "reply.json"
        incoming.write_text(json.dumps(respond(json.loads(out.read_text("utf-8")))), "utf-8")
        self.assertFalse(self.call("checkpoint", "demo", incoming)["applied"])
        self.assertTrue(self.call("checkpoint", "demo", incoming, "--apply")["applied"])
        with self.assertRaises(ValueError):
            self.call("checkpoint", "demo", incoming, "--apply")

    def test_strict_copy(self):
        self.call("qualify", "demo", "goal")
        args = ("handoff", "demo", "--dest", "kimi", "--mode", "strict_blind", "--copy")
        with self.assertRaises(ValueError):
            self.call(*args)
        self.call("qualify", "demo", "ram")
        with patch("memory.cli.clipboard") as clip:
            self.call(*args)
        text = clip.call_args.args[0]
        self.assertIn("512MB", text)
        self.assertNotIn("Broker", text)
        self.assertNotIn("MQTT", text)
        f = self.root / "chat.json"
        f.write_text(json.dumps([dict(id="c", mapping={"m":dict(message=dict(
            author=dict(role="user"), content=dict(parts=[text])))})]), encoding="utf-8")
        self.assertEqual(self.call("import", "demo", f)["injected"], 1)
        self.assertFalse(self.call("search","512MB")["hits"])

    def test_manual_selection(self):
        with patch("memory.cli.clipboard", return_value="测试待确认"):
            self.assertIn("测试待确认", self.call("ingest-clip", "demo")["diff"])
        self.assertNotIn("测试待确认", str(self.call("get-state", "demo")))
