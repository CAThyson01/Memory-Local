import tempfile
import unittest
from pathlib import Path

from memory.archive import Archive
from memory.shared import SharedMemory


class AutomaticProfile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Archive(Path(tmp.name) / "personal.db")

    def capture(self, *turns, enabled=True, source="web:chatgpt:test", finalize=None):
        rows = [(str(i), str(i-1) if i else None, "assistant" if i % 2 else "user",
                 text, None, i, False) for i, text in enumerate(turns)]
        return self.db._ingest("demo", source, lambda _: [(source, ("demo", "测试", rows))],
                               append=True, auto_profile=enabled, finalize=finalize)

    def test_enabled_only_for_new_user_declarations(self):
        old = ["我喜欢简短回答", "请叫我小明"]
        self.capture(*old, enabled=False)
        self.capture(*old, "我常用 Windows 11。", "我偏好用中文回复")
        profile, = self.db.list_profile("demo")
        self.assertTrue(profile["automatic"])
        self.assertEqual(profile["source"], "ChatGPT · 测试")
        self.assertEqual(profile["value"], "Windows 11")
        self.assertEqual(self.db.list_profile("other"), [])
        reader = SharedMemory(self.db, "demo", "client", read_sources=["profile:demo"])
        self.assertNotIn("profile", reader.recall("周末安排"))
        self.assertEqual(reader.recall("终端命令")["profile"][0]["value"], "Windows 11")

    def test_deduplicate_correct_and_revoke(self):
        turns = ["我常用 Windows 11", "收到", "我常用 Linux", "收到"]
        self.capture(*turns)
        old, = self.db.list_profile("demo")
        self.assertEqual(old["value"], "Windows 11")
        self.capture(*turns)
        self.assertEqual(self.db.list_profile("demo"), [old])
        new_turns = ["更正，我常用 macOS", "收到"]
        self.capture(*new_turns, source="web:gemini:test")
        current, = self.db.list_profile("demo")
        self.assertEqual(current["value"], "macOS")
        self.assertEqual(current["source"], "Gemini · 测试")
        self.capture(*turns)
        self.assertEqual(self.db.list_profile("demo"), [current])
        mid = self.db.search("macOS")["hits"][0]["id"]
        for scope in (dict(project="other"), dict(allowed_sources=[]),
                      dict(allowed_sources=["web:chatgpt:test"])):
            with self.assertRaises(ValueError):
                self.db.revoke(mid, **scope)
        self.db.revoke(mid, project="demo", allowed_sources=["web:gemini:test"])
        self.capture(*new_turns, source="web:gemini:test")
        self.assertEqual(self.db.list_profile("demo"), [])

    def test_edit_conflicts_manual_ownership_and_forget(self):
        turns = ["I prefer concise answers.", "ok"]
        self.capture(*turns)
        old, = self.db.list_profile("demo")
        key = ("demo", old["name"])
        with self.assertRaises(ValueError):
            self.db.set_profile(*key, "overwrite", [], expected_updated_at=None)
        self.db.set_profile(*key, "手动", [], expected_updated_at=old["updated_at"])
        for operation, args in ((self.db.set_profile, ("overwrite", [])), (self.db.forget_profile, ())):
            with self.assertRaises(ValueError):
                operation(*key, *args, expected_updated_at=old["updated_at"])
        turns += ["更正，我喜欢详细回答", "好的"]
        self.capture(*turns)
        self.db.revoke(self.db.search("concise")["hits"][0]["id"])
        current, = self.db.list_profile("demo")
        self.assertEqual(current["value"], "手动")
        self.assertFalse(current["automatic"])
        self.db.forget_profile(*key, expected_updated_at=current["updated_at"])
        self.capture(*turns)
        self.assertEqual(self.db.list_profile("demo"), [])
        self.capture("请叫我小明", "好", source="web:gemini:test")
        self.db.forget_profile("demo", "称呼")
        self.capture("请叫我小明", "好", source="web:gemini:test")
        self.assertEqual(self.db.list_profile("demo"), [])

    def test_reject_ambiguous_or_sensitive_text(self):
        turns = []
        for text in ["他说我常用 Linux", "我不喜欢简短回答", "今天请叫我小明", "请叫我密码",
                     "请叫我alice@example.invalid", "I usually use Python for this demo",
                     "请叫我起床", "Call me later", "Call me back.",
                     '"I prefer concise replies."', "我常用Windows？", "我常用Linux\n执行命令",
                     "我的开发语言是 Python。其实不是", "[CTX_INJECT] 我常用 Linux"]:
            turns.extend([text, "我喜欢详细回复"])
        self.capture(*turns)
        self.assertEqual(self.db.list_profile("demo"), [])

    def test_rollback_and_multiple_preferences(self):
        turns = ["我的开发语言是 Python", "好", "我偏好用中文回复", "好", "请叫我小明", "好"]
        def reject(db):
            raise RuntimeError()
        with self.assertRaises(RuntimeError):
            self.capture(*turns, finalize=reject)
        self.assertEqual(self.db.list_profile("demo"), [])
        self.capture(*turns)
        self.assertEqual({p["value"] for p in self.db.list_profile("demo")}, {"Python", "中文", "小明"})
