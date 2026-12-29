import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from memory.hot import Vault


class HotTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = Vault(Path(tmp.name))
        self.rev = self.v.init("edge")["revision"]
        self.path = Path(tmp.name) / "projects/edge/STATE.md"
        self.data = dict(schema="memory.checkpoint/1", project_id="edge",
                         base_revision=self.rev, objective="设备注册",
                         constraints=["512 MB", "离线运行"],
                         observations=["Broker 拒绝重连"],
                         questions=["如何消除重复请求？"],
                         proposed_decisions=["保留 MQTT C7"],
                         next_steps=["测试 C7"])

    def apply(self):
        return self.v.checkpoint("edge", self.data, True, self.rev)

    def blind(self):
        return self.v.preview("edge", "custom", "strict_blind")

    def approve(self):
        state = self.v.state("edge")
        for x in state["items"]:
            if x["kind"] in ("objective", "constraints", "observations", "questions"):
                state = self.v.qualify("edge", x["id"], state["revision"])
        return state

    def test_diff_no_commit_until_approved(self):
        candidate = self.v.checkpoint("edge", self.data)
        self.assertFalse(candidate["applied"])
        self.assertEqual(self.v.state("edge")["items"], [])
        self.assertIn("MQTT", candidate["diff"])
        updated = self.apply()
        self.assertEqual(candidate["diff"], updated["diff"])
        self.assertNotEqual(updated["revision"], self.rev)
        self.assertRaises(ValueError, self.apply)
        self.data["base_revision"] = self.rev = updated["revision"]
        self.assertFalse(self.apply()["applied"])
        regular = self.v.preview("edge", "custom", "continue")
        self.assertEqual(regular["packet"]["proposed_decisions"], self.data["proposed_decisions"])
        self.assertNotIn("accepted", regular["packet"])

    def test_safety_and_lint(self):
        self.apply()
        self.assertRaises(ValueError, self.blind)
        state = self.approve()
        self.assertRaises(ValueError, self.v.qualify, "edge", state["items"][-1]["id"],
                          state["revision"])
        preview = self.blind()
        self.assertIn("Broker", str(preview["warnings"]))
        for value in ("MQTT", "C7", "edge", "proposed_decisions"):
            self.assertNotIn(value, json.dumps(preview["packet"]))
            self.assertNotIn(value, preview["text"])
        self.assertEqual(len(preview["excluded"]), 2)
        self.v.qualify("edge", state["items"][0]["id"], state["revision"], allow=False)
        self.assertRaises(ValueError, self.blind)

    def test_decision_terms_never_in_packet(self):
        self.apply()
        dec = self.path.with_name("DECISIONS.md")
        with dec.open("a", encoding="utf-8") as file:
            file.write("- [d2] 重连协议 SENTINEL\n")
        self.approve()
        self.assertNotIn("SENTINEL", self.blind()["text"])
        self.assertNotIn("SENTINEL", self.v.preview("edge", "custom", "continue")["text"])

    def test_content_change_invalidates_eligibility(self):
        self.apply()
        state = self.approve()
        old = self.path.read_text(encoding="utf-8")
        self.path.write_text(old.replace("512 MB", "1 GB"), encoding="utf-8")
        self.assertRaises(ValueError, self.blind)
        self.assertRaises(ValueError, self.v.qualify, "edge", state["items"][0]["id"],
                          state["revision"])
        self.path.write_text(old.replace("Broker", "MQTT"), encoding="utf-8")
        self.assertNotIn("MQTT", self.blind()["text"])
        self.assertEqual(self.v.state("edge")["items"][3]["blind_safe"], False)

    def test_invalid_inputs(self):
        for name in ("../x", "CON", r"C:\tmp", "a/b", ""):
            self.assertRaises(ValueError, self.v.init, name)
        for patch in ({"project_id": "wrong"}, {"schema": "memory.checkpoint/2"},
                      {"accepted": ["invalid"]}, {"blind_safe": True},
                      {"observations": ["ok\n## accepted"]}, {"constraints": "string"},
                      {"objective": ""}, {"objective": "ok\u2028"}):
            self.assertRaises(ValueError, self.v.checkpoint, "edge", self.data | patch)
        self.assertRaises(ValueError, self.v.preview, "edge", "custom", "unknown")
        self.assertRaises(ValueError, self.v.preview, "edge", "custom", "continue")
        self.assertEqual(self.v.state("edge")["items"], [])

    def test_duplicate_id_and_concurrent_write(self):
        lock = self.path.with_name(".write.lock")
        lock.touch()
        self.assertRaises(ValueError, self.apply)
        lock.unlink()
        self.apply()
        with self.path.open("a", encoding="utf-8") as file:
            file.write("- [x] item one\n- [x] item two\n")
        self.assertRaises(ValueError, self.v.state, "edge")

    def test_update_objective(self):
        self.apply()
        state = self.approve()
        self.rev = state["revision"]
        self.data.update(base_revision=self.rev, objective="新目标")
        self.apply()
        self.assertRaises(ValueError, self.blind)
        self.assertEqual(self.v.state("edge")["items"][0]["text"], "新目标")
