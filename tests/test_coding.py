from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from memory import coding
from memory.archive import Archive
from memory.shared import SharedMemory
from tests.coding_smoke import smoke
from tests.test_mcp import request, call, value
from tests.test_shared import messages


class Coding(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.work = self.base / "sample"
        self.work.mkdir()
        self.enterContext(patch.dict(os.environ, MEMORY_HOME=str(self.base / "private")))

    def cli(self, *args):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
            coding.main([*args, "--workspace", str(self.work)])
            return out.getvalue()

    def session(self, name, *flags):
        self.cli("connect", name, *flags)
        root = coding.folder(self.work)
        grant = json.loads((root / f"grant-{name}.json").read_bytes())
        session = coding.CodingSession(root, name, grant)
        session.handle(request(0, "initialize", protocolVersion="2024-11-05"))
        session.handle(dict(jsonrpc="2.0", method="notifications/initialized"))
        return session

    def event(self, name, prompt=None, **fields):
        event = dict(session_id="demo", cwd=str(self.work), hook_event_name="Stop")
        if prompt is not None:
            event.update(hook_event_name="UserPromptSubmit", prompt=prompt)
        event.update(fields)
        return coding.coding_hooks.handle(coding.folder(self.work), self.work, name, event)

    def test_capture_first_prompt_and_followup(self):
        clock = self.enterContext(patch("memory.coding_hooks.datetime"))
        clock.now.return_value = datetime.now(timezone.utc)
        self.cli("connect", "codex", "--capture", "--install")
        hook = json.loads((self.work / ".codex/hooks.json").read_bytes())
        self.assertEqual(set(hook["hooks"]), {"UserPromptSubmit", "Stop"})
        self.assertIsNone(self.event("codex", "orchard_alpha milestone", turn_id="1"))
        self.event("codex", turn_id="wrong", last_assistant_message="unpaired")
        self.event("codex", turn_id="1", last_assistant_message="turquoise_8274")
        self.event("codex", turn_id="1", last_assistant_message="duplicate")
        self.assertIsNone(self.event("codex", "orchard_alpha milestone revised", turn_id="2"))
        self.event("codex", turn_id="2", last_assistant_message="emerald")
        reader = self.session("claude", "--auto")
        hit = self.event("claude", "orchard_alpha milestone")["hookSpecificOutput"]
        self.assertIn("emerald", hit["additionalContext"])
        self.assertNotIn("prompt", hit)
        self.assertIsNone(self.event("claude", "unrelated_satellite"))
        hits = value(reader.handle(call(1, "search", query="turquoise_8274")))["hits"]
        chat = value(reader.handle(call(2, "read", reference=hits[0]["conversation_id"])))
        self.assertEqual([m["text"] for m in chat["messages"]],
                         ["orchard_alpha milestone", "turquoise_8274", "orchard_alpha milestone revised", "emerald"])
        legacy = self.session("reader")
        self.assertFalse(value(legacy.handle(call(3, "search", query="turquoise_8274")))["hits"])
        self.cli("connect", "antigravity", "--auto", "--install")
        agy = dict(hookEventName="PreInvocation", invocationNum=0, conversationId="demo",
                   lastUserInput="orchard_alpha milestone")
        self.assertIn("emerald", str(self.event("antigravity", **agy)["injectSteps"]))
        agy["invocationNum"] = 1
        self.assertIsNone(self.event("antigravity", **agy))

    def test_agy_silent_by_default_and_one_relevant_fact(self):
        self.cli("connect", "antigravity", "codex", "--capture")
        def ask(text):
            return self.event("antigravity", conversationId="other", invocationNum=0,
                              lastUserInput=text)

        with patch("memory.coding_hooks.exchange.matches") as search:
            for text in ("继续", "现在怎么样了", "帮我修复这个问题", "上次我们是怎么做的？",
                         "run tests", "hello", "fix this bug", "帮我改一下 README.md",
                         "不要使用记忆，上次海棠计划的主题色是什么？", "fix module_123",
                         "Can you fix module_123?", "Do not use memory. What is module_123?",
                         "What is the label for demo_123 and demo_456?"):
                self.assertIsNone(ask(text), text)
            search.assert_not_called()

        for i, (prompt, reply) in enumerate([
            ("海棠计划的主题色为深蓝", "I recommend replacing the whole website."),
            ("unrelated_next task", "Some unrelated answer"),
            ("Project juniper_123 has trail color violet_987", "violet_987"),
            ("new question", "project bogus_123 has incorrect answer")]):
            self.event("codex", prompt, turn_id=str(i))
            self.event("codex", turn_id=str(i), last_assistant_message=reply)
        result = ask("之前海棠计划的主题色是什么？")
        self.assertIn("深蓝", str(result))
        self.assertNotIn("recommend", str(result))
        self.assertNotIn("unrelated_next", str(result))
        self.assertIsNone(ask("之前海棠计划的部署端口是什么？"))
        self.assertIsNone(ask("What is the label for bogus_123?"))
        self.assertIsNone(ask("What is the deployment port for project juniper_123?"))
        response = ask("What is the trail color for project juniper_123?")
        raw = response["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertEqual(len(json.loads(raw.split("\n", 1)[1])), 1)
        self.assertIn("violet_987", raw)

    def test_skipped_turns_and_no_implicit_capture(self):
        reader = self.session("claude", "--auto")
        self.event("claude", "hidden_label")
        self.event("claude", last_assistant_message="hidden_label")
        self.cli("connect", "opencode", "--capture")
        self.event("opencode", "hidden_label", agent_id="subagent")
        self.event("opencode", last_assistant_message="hidden_label")
        self.event("opencode", "hidden_label")
        self.event("opencode", "password = hidden_label")
        self.event("opencode", last_assistant_message="hidden_label")
        self.event("opencode", "hidden_label", cwd=str(self.base))
        self.event("opencode", last_assistant_message="hidden_label")
        self.event("opencode", "hidden_label")
        self.cli("connect", "opencode", "--capture")
        self.event("opencode", last_assistant_message="hidden_label")
        self.assertFalse(value(reader.handle(call(1, "search", query="hidden_label")))["hits"])

    def test_agy_pairs_only_current_user_and_final_model_text(self):
        self.enterContext(patch.object(Path, "home", return_value=self.base))
        self.cli("connect", "antigravity", "--capture", "--install")
        self.assertIn("Stop", json.loads((self.work / ".agents/hooks.json").read_bytes())["memory_local"])
        path = self.base / ".gemini/antigravity-cli/brain/demo/.system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("", encoding="utf8")
        full = path.with_name("transcript_full.jsonl")
        data = dict(conversationId="demo", lastUserInput="orchard_alpha", transcriptPath=str(path))
        def submit():
            return self.event("antigravity", hookEventName="PreInvocation", invocationNum=0, **data)
        def stop(**extra):
            return self.event("antigravity", hookEventName="Stop", fullyIdle=True, **dict(data, **extra))
        def append(prompt, answer):
            with full.open("a", encoding="utf8") as f:
                for source, kind, content in [
                    ("USER_EXPLICIT", "USER_INPUT", "<USER_REQUEST>\n" + prompt + "\n</USER_REQUEST>"),
                    ("MODEL", "PLANNER_RESPONSE", "hidden_plan"),
                    ("MODEL", "RUN_COMMAND", "hidden_log"),
                    ("MODEL", "PLANNER_RESPONSE", answer)]:
                    print(json.dumps(dict(source=source, type=kind, status="DONE", content=content)), file=f)
        for prompt, answer in [("orchard_alpha", "blue_821"), ("revision_132", "red_902")]:
            data["lastUserInput"] = prompt
            self.assertIsNone(submit())
            append(prompt, answer)
            stop()
            stop()
        for fields in [dict(transcriptPath=str(self.work / "untrusted.jsonl")), dict(error="failed"), {}]:
            data["lastUserInput"] = "mismatch" if not fields else "revision_132"
            submit()
            stop(**fields)
        reader = self.session("opencode", "--auto")
        hits = value(reader.handle(call(1, "search", query="blue_821")))["hits"]
        chat = value(reader.handle(call(2, "read", reference=hits[0]["conversation_id"])))
        self.assertEqual([m["text"] for m in chat["messages"]],
                         ["orchard_alpha", "blue_821", "revision_132", "red_902"])
        self.assertIn("red_902", str(self.event("opencode", "revision_132")))

    def test_web_and_other_projects_default_group_and_revocation(self):
        from tools.web_archive.host import Permit
        from tests.test_web_archive import ORIGIN, GPT, GEMINI
        web = self.base / "web"
        self.enterContext(patch.dict(os.environ, MEMORY_WEB_HOME=str(web)))
        archive = Archive(web / "personal.db")
        pin, digest = "scope:" + "a"*64, "b"*64
        permit = web / "permit.json"
        permit.write_text(json.dumps(dict(mode="web-archive", account="demo", project="web",
            continuous=True, manage=True, database=str(archive.path), gemini_digest=digest, origin=ORIGIN)))
        (web / "chatgpt.sha256").write_text(pin)
        browser = Permit(permit, ORIGIN)
        self.cli("connect", "codex", "--capture")
        self.event("codex", "Project cedar_9462 trail color")
        self.event("codex", last_assistant_message="lilac_7586")
        self.event("codex", "Project hazel_9845 trail color")
        self.event("codex", last_assistant_message="amber_4378")
        prompt = "What is the trail color of project cedar_9462?"
        for url, proof, site in [(GPT, pin, "chatgpt"), (GEMINI, digest, "gemini")]:
            reply = browser.recall(url, prompt, gemini_digest=proof)
            self.assertIn("lilac_7586", reply["text"])
            self.assertNotIn("hazel_9845", reply["text"])
            browser.check_preview(url, proof, reply["versions"])
            source = browser.web_source(site)
            archive._ingest("web", source, lambda _: [(source, ("demo", "test", [
                ("a", None, "user", site + "_6192", None, 0, False),
                ("b", "a", "assistant", "blue_3021", None, 1, False)]))])
            self.assertIn("blue_3021", str(self.event("codex", site + "_6192", session_id="new")))
        self.assertIsNone(self.event("codex", prompt.replace("cedar_9462", "oak_7321"), session_id="new"))
        first = self.work
        self.work = self.base / "another"
        self.work.mkdir()
        self.cli("connect", "claude", "--auto")
        self.assertIn("lilac_7586", str(self.event("claude", prompt)))
        self.cli("connect", "claude", "--auto", "--group", "office")
        self.assertIsNone(self.event("claude", prompt))
        self.assertIsNone(self.event("claude", "chatgpt_6192"))
        self.cli("web-group", "office")
        self.assertIn("blue_3021", str(self.event("claude", "chatgpt_6192")))
        with self.assertRaises(ValueError):
            browser.check_preview(GEMINI, digest, reply["versions"])
        self.cli("web-group", "default")
        self.work = first
        self.cli("disconnect", "codex")
        with self.assertRaises(ValueError):
            browser.check_preview(GEMINI, digest, reply["versions"])
        self.assertEqual(browser.recall(GPT, prompt, gemini_digest=pin)["status"], "empty")

    def test_legacy_agy_hook_from_host_directory(self):
        import io
        self.enterContext(patch.object(Path, "home", return_value=self.base))
        self.cli("connect", "antigravity", "--capture")
        log = self.base / ".gemini/antigravity-cli/brain/demo/.system_generated/logs/transcript_full.jsonl"
        log.parent.mkdir(parents=True)
        def fire(**event):
            raw = json.dumps(dict(conversationId="demo", workspacePaths=[self.work.as_posix()],
                                  transcriptPath=str(log), **event)).encode()
            with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))):
                coding.coding_hooks.run(self.base, "antigravity", coding.folder)
        first = json.dumps(dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                               content="<USER_REQUEST>\nproject_821\n</USER_REQUEST>\n<OTHER>ignored</OTHER>"))
        log.write_text(first, "utf8")
        fire(invocationNum=0)
        log.write_text(first + "\n" + json.dumps(dict(type="PLANNER_RESPONSE", source="MODEL",
                                                    status="DONE", content="violet_456")), "utf8")
        fire(fullyIdle=True, error="")
        self.cli("connect", "claude", "--auto")
        self.assertIn("violet_456", str(self.event("claude", "project_821")))

    def test_legacy_claude_reply_is_scoped_and_plain_text(self):
        import re
        self.enterContext(patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.base)))
        file = self.base / "projects" / re.sub("[^a-zA-Z0-9]", "-", str(self.work)) / "demo.jsonl"
        file.parent.mkdir(parents=True)
        event = dict(session_id="demo", cwd=str(self.work), transcript_path=str(file))
        records = [dict(type=role, sessionId="demo", cwd=str(self.work), message=dict(role=role, content=body))
                   for role, body in [("user", "probe"), ("assistant", [
                       dict(type="thinking", text="hidden"), dict(type="text", text="visible")])]]
        file.write_text("\n".join(map(json.dumps, records)), encoding="utf8")
        self.assertEqual(coding.coding_hooks.claude_reply(event, "probe"), "visible")
        self.assertIsNone(coding.coding_hooks.claude_reply(event, "different"))
        self.assertIsNone(coding.coding_hooks.claude_reply(dict(event, session_id="other"), "probe"))

    def test_global_nested_directory_respects_repository_disconnect(self):
        (self.work / ".git").mkdir()
        nested = self.work / "sub"
        nested.mkdir()
        self.cli("connect", "codex", "--global", "--capture")
        with patch.object(Path, "cwd", return_value=nested), redirect_stdout(StringIO()):
            coding.main(["disconnect", "codex"])
        with self.assertRaises(ValueError):
            self.event("codex", "project_839")

    def test_global_grant_workspace_override_and_revocation(self):
        self.cli("connect", "codex", "--global", "--capture")
        self.event("codex", "juniper_421")
        self.event("codex", last_assistant_message="blue_753")
        first = self.work
        self.work = self.base / "another"
        self.work.mkdir()
        self.assertIn("blue_753", str(self.event("codex", "juniper_421")))
        self.cli("disconnect", "codex")
        with self.assertRaises(ValueError):
            self.event("codex", "juniper_421")
        self.work = first
        self.assertIn("blue_753", str(self.event("codex", "juniper_421", session_id="second")))
        self.cli("disconnect", "codex", "--global")
        with self.assertRaises(OSError):
            self.event("codex", "juniper_421")
        self.assertFalse(list(coding.exchange.projects("default")))

    def test_stdio(self):
        smoke([sys.executable, "-I", "-B", str(Path(coding.__file__).resolve())], absolute=True)

    def test_readonly_revocation_and_separate_workspaces(self):
        save = call(1, "handoff", note="orchard_alpha")
        reader = self.session("reader")
        self.assertIn("error", reader.handle(save))
        writer = self.session("writer", "--allow-save")
        self.assertIn("error", writer.handle(call(2, "handoff", note="x"*1025)))
        self.assertFalse(writer.handle(save)["result"]["isError"])
        latest = request(3, "tools/call", name="memory_latest")
        self.assertEqual(value(reader.handle(latest))[0]["note"], "orchard_alpha")
        self.cli("disconnect", "writer")
        self.assertTrue(writer.handle(save)["result"]["isError"])
        self.cli("connect", "writer")
        self.assertTrue(writer.handle(save)["result"]["isError"])
        self.work = self.base / "other"
        self.work.mkdir()
        self.assertEqual(value(self.session("reader").handle(latest)), [])

    def test_archive_grant_cannot_be_widened(self):
        path = self.base / "existing.db"
        db = Archive(path)
        for project, source, suffix in [("demo", "one", "visible"), ("demo", "two", "hidden"),
                                        ("other", "one", "hidden")]:
            SharedMemory(db, project, source).capture(project, "title", messages("orchard_alpha " + suffix))
        query = call(1, "archive_recall", query="orchard_alpha")
        self.assertIn("error", self.session("agent").handle(query))
        client = self.session("agent", "--read-archive", str(path), "--project", "demo",
                              "--read-source", "adapter:one")
        result = str(value(client.handle(query)))
        self.assertIn("visible", result)
        self.assertNotIn("hidden", result)
        self.assertNotIn("visible", str(value(client.handle(call(2, "recall", query="orchard_alpha")))))
        self.assertIn("error", client.handle(call(3, "archive_recall", query="alpha", source="adapter:two")))

    def test_portability_and_config_preservation(self):
        for key in ("../escape", "bad:name", "X"):
            with self.assertRaises(SystemExit):
                self.cli("connect", key)
        path = self.work / "opencode.jsonc"
        path.write_text("// keep", encoding="utf8")
        self.cli("connect", "opencode", "--install", "--opencode-v1")
        self.assertEqual(path.read_text("utf8"), "// keep")
        self.assertFalse((self.work / "opencode.json").exists())
        fragment = coding.folder(self.work) / "opencode.fragment.json"
        self.assertEqual(json.loads(fragment.read_bytes())["mcp"]["memory_local"]["command"],
                         ["mem-coding", "serve", "opencode"])
        self.assertEqual(json.loads(self.cli("connect", "another-tool")),
                         dict(command="mem-coding", args=["serve", "another-tool"]))
