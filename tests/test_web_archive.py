"""Synthetic, offline browser-to-archive contract."""
from io import BytesIO
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from memory.archive import Archive
from memory.shared import SharedMemory
from tools.web_archive import host
from tools.web_archive.prepare import prepare

ORIGIN = "chrome-extension://" + "a"*32 + "/"
GPT = "https://chatgpt.com/c/demo"
GEMINI = "https://gemini.google.com/app/demo"


def frame(data):
    body = json.dumps(data).encode()
    return struct.pack("=I", len(body)) + body


def snapshot(*texts, url=GPT):
    return dict(title="Demo", url=url, messages=[
        dict(id=f"m{i}", role=("user", "assistant")[i % 2], text=t)
        for i, t in enumerate(texts)])


class BrowserArchive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.db = Archive(root / "personal.db")
        self.path = root / "permit.json"
        self.permit = dict(origin=ORIGIN, mode="web-archive", project="demo", account="home",
                           url=GPT, expires=int(time.time())+600, database=str(self.db.path))
        self.writer = self.open()
        self.reader = SharedMemory(self.db, "demo", "other", read_sources=["web:chatgpt:home"])
        self.first = snapshot("个人记忆自动召回", "保留证据")

    def open(self, **changes):
        self.path.write_text(json.dumps(self.permit | changes), encoding="utf8")
        return host.Writer(self.path, ORIGIN)

    def test_native_process_and_cross_client(self):
        data = frame({"url": GPT}) + frame(self.first)*2 + frame({"op": "read"})
        run = subprocess.run([sys.executable, "-I", "-B", host.__file__, str(self.path), ORIGIN],
                             input=data, capture_output=True, timeout=10, check=True)
        self.assertEqual(run.stderr, b"")
        out = BytesIO(run.stdout)
        statuses = []
        while head := out.read(4):
            statuses.append(json.loads(out.read(struct.unpack("=I", head)[0]))["status"])
        self.assertEqual(statuses, ["ready", "saved", "saved", "stopped"])
        self.assertEqual(self.reader.read(GPT)["message_count"], 2)
        hit, = self.reader.before_prompt("怎么实现自动召回")["hits"]
        result = self.reader.request(dict(schema="memory.client/1", op="expand", id=hit["id"]))
        self.assertEqual(result["messages"][1]["text"], "保留证据")

    def test_one_shot_draft_requires_separate_opposite_platform_grant(self):
        def request(url, prompt="怎么实现自动召回"):
            out = BytesIO()
            event = frame({"url": url, "draft": prompt})
            host.serve(self.path, ORIGIN, BytesIO(event * 2), out)
            return json.loads(out.getvalue()[4:])

        self.writer.capture(self.first)
        self.assertEqual(request(GEMINI), {"status": "stopped"})
        self.open(recall_to=[GEMINI, GPT])
        self.assertEqual(request(GEMINI+"2"), {"status": "stopped"})
        self.assertEqual(request(GPT), {"status": "empty"})
        self.assertEqual(request(GEMINI, "小麦育种"), {"status": "empty"})
        self.assertEqual(request(GEMINI, "@[missing] 自动召回"), {"status": "stopped"})
        self.db.set_profile("demo", "偏好", "PRIVATE", ["召回"])
        reply = request(GEMINI)
        self.assertEqual(reply["status"], "draft")
        self.assertIn("保留证据", reply["text"])
        self.assertNotIn("PRIVATE", reply["text"])
        self.assertEqual(request(GEMINI, reply["text"]), {"status": "stopped"})
        self.path.write_text(json.dumps(self.permit | {"url": GEMINI}), encoding="utf8")
        destination = host.Writer(self.path, ORIGIN)
        destination.capture(snapshot(reply["text"], "新回答", url=GEMINI))
        reader = SharedMemory(self.db, "demo", "other", read_sources=["web:gemini:home"])
        self.assertEqual([row["text"] for row in reader.read(GEMINI)["messages"]],
                         ["怎么实现自动召回", "新回答"])
        with self.assertRaises(ValueError):
            destination.capture(snapshot(reply["text"].replace("Current user request:", "Edited"),
                                         "新回答", url=GEMINI))
        self.open(account="other", recall_to=[GEMINI])
        self.assertEqual(request(GEMINI), {"status": "empty"})
        self.open(recall_to=[GEMINI])
        with patch("tools.prompt_recall.common.compose", side_effect=lambda *a, **kw: self.open()):
            self.assertEqual(request(GEMINI), {"status": "stopped"})

    def test_automatic_recall_rechecks_exact_destination_on_every_request(self):
        def request(**data):
            out = BytesIO()
            event = frame({"url": GEMINI, "auto": True} | data)
            host.serve(self.path, ORIGIN, BytesIO(event * 2), out)
            return json.loads(out.getvalue()[4:])

        self.writer.capture(self.first)
        draft = "怎么实现自动召回"
        for flag in [False, 1, "true"]:
            self.open(recall_to=[GEMINI], auto_recall=flag)
            self.assertEqual(request(), {"status": "stopped"})
            self.assertEqual(request(draft=draft), {"status": "stopped"})
        self.open(recall_to=[GEMINI], auto_recall=True)
        with patch("tools.prompt_recall.common.compose") as compose:
            self.assertEqual(request(), {"status": "armed", "expires": self.permit["expires"]})
            for invalid in ({"url": GPT}, {"url": GEMINI + "?x", "draft": draft},
                            {"auto": 1, "draft": draft}, {"draft": None}, {"extra": 1}):
                self.assertEqual(request(**invalid), {"status": "stopped"})
            compose.assert_not_called()
        self.assertIn("保留证据", request(draft=draft)["text"])
        self.open(recall_to=[GEMINI])
        self.assertEqual(request(draft=draft), {"status": "stopped"})

    def test_continuous_grant_is_explicit_scoped_and_revocable(self):
        def exchange(*events):
            out = BytesIO()
            host.serve(self.path, ORIGIN, BytesIO(b"".join(map(frame, events))), out)
            out.seek(0)
            replies = []
            while size := out.read(4):
                replies.append(json.loads(out.read(struct.unpack("=I", size)[0])))
            return replies

        capture = dict(url=GPT, continuous=True)
        armed = dict(url="https://gemini.google.com/app", auto=True, continuous=True)
        self.open(recall_to=[armed["url"]], auto_recall=True)
        for event in [capture, armed]:
            self.assertEqual(exchange(event), [{"status": "stopped"}])
        policy = dict(self.permit, continuous=True)
        self.path.write_text(json.dumps(policy), encoding="utf8")
        self.assertEqual(exchange(armed), [{"status": "stopped"}])
        del policy["url"], policy["expires"]
        self.path.write_text(json.dumps(policy), encoding="utf8")
        for event in [dict(url=GPT), dict(url=GEMINI, auto=True), dict(capture, continuous=1),
                      dict(capture, url=armed["url"]), dict(armed, url=GPT+"?private"),
                      dict(armed, url="https://chatgpt.com.example/c/demo")]:
            self.assertEqual(exchange(event), [{"status": "stopped"}])
        self.assertEqual(exchange(armed), [{"status": "armed", "expires": 2147483647}])
        for url in [GPT, GPT+"2"]:
            result = exchange(dict(capture, url=url), dict(self.first, url=url))
            self.assertEqual([r["status"] for r in result], ["ready", "saved"])
        request = dict(armed, url=GEMINI+"next", draft="怎么实现自动召回")
        for event in [request, dict(url=GEMINI, draft=request["draft"])]:
            self.assertIn("保留证据", exchange(event)[0]["text"])
        self.assertEqual(exchange(dict(request, url=GPT)), [{"status": "empty"}])
        writer = host.Writer(self.path, ORIGIN, GPT, continuous=True)
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            writer.capture(self.first)
        self.assertEqual(exchange(request), [{"status": "stopped"}])

    def test_gemini_binding_claims_and_source_separation(self):
        from hashlib import sha256

        def request(event):
            out = BytesIO()
            host.serve(self.path, ORIGIN, BytesIO(frame(event)), out)
            return json.loads(out.getvalue()[4:])

        probe = {"op": "binding"}
        self.assertEqual(request(probe), {"status": "stopped"})
        policy = dict(self.permit, continuous=True)
        del policy["url"], policy["expires"]
        self.path.write_text(json.dumps(policy), encoding="utf8")
        self.assertEqual(request(probe), {"status": "binding", "gemini_digest": None})
        numbered = "https://gemini.google.com/u/12/app/demo"
        digest = sha256(b"one@example.org").hexdigest()
        for event in (dict(url=numbered, continuous=True),
                      dict(url=GEMINI, continuous=True, gemini_digest=digest)):
            self.assertEqual(request(event), {"status": "stopped"})
        self.path.write_text(json.dumps(dict(policy, gemini_digest=digest)), encoding="utf8")
        self.assertEqual(request(probe), {"status": "binding", "gemini_digest": digest})
        for url in (GEMINI, numbered):
            for opts, status in ((dict(continuous=True), "ready"),
                                 (dict(continuous=True, auto=True), "armed"),
                                 (dict(continuous=True, auto=True, draft="orchard"), "empty"),
                                 (dict(draft="orchard"), "empty")):
                event = dict(url=url, **opts)
                for extra in ({}, {"gemini_digest": "a"*64}, {"gemini_digest": None}):
                    self.assertEqual(request(event | extra), {"status": "stopped"})
                self.assertEqual(request(dict(event, gemini_digest=digest))["status"], status)
        for url in (GPT, numbered+"?x", numbered.replace("12", "x"), numbered+"#frag"):
            self.assertEqual(request(dict(url=url, continuous=True, gemini_digest=digest)),
                             {"status": "stopped"})
        writer = host.Writer(self.path, ORIGIN, numbered, continuous=True, gemini_digest=digest)
        with self.assertRaises(ValueError):
            writer.capture(snapshot("orchard", "alpha", url=GEMINI))
        event = snapshot("orchard", "alpha", url=numbered)
        writer.capture(event)
        query = dict(url=GPT, draft="orchard")
        text = request(query)["text"]
        self.assertIn("orchard", text.split("Current user request:")[0])
        self.assertNotIn(digest, text)
        reader = SharedMemory(self.db, "demo", "other", read_sources=[writer.source])
        self.assertEqual(reader.before_prompt("参考 " + numbered), reader.read(GEMINI))
        linked = dict(url=GPT, draft="orchard " + numbered)
        self.assertIn("local branch preview", request(linked)["text"])
        self.assertEqual(request(dict(url=GPT, draft="orchard " + numbered + "missing")),
                         {"status": "stopped"})
        self.path.write_text(json.dumps(dict(policy, gemini_digest="a"*64)), encoding="utf8")
        self.assertEqual(request(query), {"status": "empty"})
        self.assertEqual(request(linked), {"status": "stopped"})
        with self.assertRaises(ValueError):
            writer.capture(event)

    def test_chatgpt_profile_pin_rechecks_capture_and_recall(self):
        policy = dict(self.permit, continuous=True, manage=True, gemini_digest="a"*64)
        del policy["url"], policy["expires"]
        self.path.write_text(json.dumps(policy), encoding="utf8")

        def request(event):
            out = BytesIO()
            host.serve(self.path, ORIGIN, BytesIO(frame(event)), out)
            return json.loads(out.getvalue()[4:])["status"]

        writer = host.Writer(self.path, ORIGIN, GPT, continuous=True)
        pin = "b"*64
        self.assertEqual(request(dict(op="pin-chatgpt", digest="bad")), "stopped")
        self.assertEqual(request(dict(op="pin-chatgpt", digest=pin)), "binding")
        self.assertEqual(request(dict(op="pin-chatgpt", digest="c"*64)), "stopped")
        with self.assertRaises(ValueError):
            writer.capture(self.first)
        for event in (dict(url=GPT, continuous=True), dict(url=GPT, auto=True, continuous=True),
                      dict(url=GPT, draft="hello")):
            for extra in ({}, {"chatgpt_digest":"c"*64}, {"gemini_digest":pin}):
                self.assertEqual(request(event | extra), "stopped")
            self.assertIn(request(dict(event, chatgpt_digest=pin)), {"ready", "armed", "empty"})
        self.assertEqual(request(dict(url=GEMINI, continuous=True, gemini_digest="a"*64)), "ready")

        scope = "scope:" + "d"*64
        upgrade = dict(op="scope-chatgpt", profile=pin, digest=scope)
        self.assertEqual(request(dict(upgrade, profile="c"*64)), "stopped")
        self.assertEqual(request(upgrade), "binding")
        self.assertEqual(request(upgrade), "stopped")
        for proof in (pin, "scope:" + "a"*64, scope):
            status = request(dict(url=GPT, continuous=True, chatgpt_digest=proof))
            self.assertEqual(status, "ready" if proof == scope else "stopped")

    def test_warm_port_is_scoped_and_rechecks_authorization(self):
        policy = dict(self.permit, continuous=True, manage=True, gemini_digest="a"*64)
        del policy["url"], policy["expires"]
        self.path.write_text(json.dumps(policy), encoding="utf8")
        event = dict(url=GEMINI, continuous=True, warm=True, gemini_digest="a"*64)

        def request(*events):
            out = BytesIO()
            host.serve(self.path, ORIGIN, BytesIO(b"".join(map(frame, events))), out)
            out.seek(0)
            replies = []
            while header := out.read(4):
                replies.append(json.loads(out.read(struct.unpack("=I", header)[0])))
            return replies

        self.assertEqual(request(event), [{"status":"stopped"}])
        policy["models"] = str(self.path.parent)
        self.path.write_text(json.dumps(policy), encoding="utf8")
        with patch.object(SharedMemory, "warm", autospec=True, return_value="partial") as warm:
            replies = request(event, dict(event, gemini_digest="b"*64))
            self.assertEqual(replies, [{"status":"warm", "more":True}, {"status":"stopped"}])
            warm.assert_called_once()
            self.assertEqual(warm.call_args.args[0].sources, ("web:chatgpt:home",))
            self.assertEqual(request(dict(event, draft="unexpected")), [{"status":"stopped"}])

    def test_live_cross_chat_correction_and_withdrawal(self):
        policy = dict(self.permit, continuous=True, gemini_digest="a"*64)
        del policy["url"], policy["expires"]
        self.path.write_text(json.dumps(policy), encoding="utf8")

        def save(chat, text, live=False):
            url = "https://chatgpt.com/c/" + chat
            writer = host.Writer(self.path, ORIGIN, url, continuous=True)
            event = snapshot(text, "收到", url=url)
            if live:
                event["correction"] = "m0"
            writer.capture(event)

        def recall():
            return permit.recall(GEMINI, "launch_274", gemini_digest=policy["gemini_digest"])

        permit = host.Permit(self.path, ORIGIN)
        old = "银杉合唱团排练定在周二晚七点。launch_274"
        save("old", old)
        prior = recall()
        save("history", "更正：银杉合唱团排练改为周一晚八点。")
        save("history", "更正：银杉合唱团排练改为周一晚八点。", True)
        permit.check_preview(GEMINI, policy["gemini_digest"], prior["versions"])
        self.assertNotIn("周一", recall()["text"])
        save("new", "更正：银杉合唱团排练改为周四晚八点。", True)
        with self.assertRaisesRegex(ValueError, "Changed conversation"):
            permit.check_preview(GEMINI, policy["gemini_digest"], prior["versions"])
        save("old", old)
        save("new", "更正：银杉合唱团排练改为周四晚八点。")
        save("other", "更正：合唱团排练改为周五晚八点。", True)
        save("maybe", "更正：银杉合唱团排练改为周日晚八点可以吗？", True)
        reply = recall()
        self.assertIn("周四", reply["text"])
        self.assertNotIn("周五", reply["text"])
        self.assertNotIn("周日", reply["text"])
        self.assertIn("another chat", reply["text"])
        permit.check_preview(GEMINI, policy["gemini_digest"], reply["versions"])
        self.db.revoke(self.reader.read("https://chatgpt.com/c/new")["messages"][0]["id"])
        with self.assertRaises(ValueError):
            permit.check_preview(GEMINI, policy["gemini_digest"], reply["versions"])
        self.assertNotIn("周四", recall()["text"])

    def test_quotation_monitor_tracks_revoke_and_follow_up_not_unrelated_writes(self):
        self.writer.capture(self.first)
        permit = self.open(recall_to=[GEMINI])
        reply = permit.recall(GEMINI, "怎么实现自动召回")
        versions = reply["versions"]
        self.assertEqual(len(versions["messages"]), 2)
        self.db.set_profile("demo", "layout", "table", [])
        permit.capture(self.first)
        permit.check_preview(GEMINI, None, versions)
        with self.assertRaises(ValueError):
            permit.check_preview(GPT, None, versions)
        with self.assertRaises(ValueError):
            permit.check_preview(GEMINI, None, dict(versions, messages=dict.fromkeys(versions["messages"], 2)))
        permit.capture(snapshot("个人记忆自动召回", "保留证据", "更正为暂缓", "收到"))
        with self.assertRaisesRegex(ValueError, "Changed conversation"):
            permit.check_preview(GEMINI, None, versions)
        updated = permit.recall(GEMINI, "怎么实现自动召回")
        self.assertIn("更正为暂缓", updated["text"])
        linked = permit.recall(GEMINI, GPT)
        self.db.revoke(self.reader.read(GPT)["messages"][1]["id"])
        for preview in (updated, linked):
            with self.assertRaisesRegex(ValueError, "Changed quotation"):
                permit.check_preview(GEMINI, None, preview["versions"])

    def test_web_profile_requires_explicit_destination_and_project(self):
        from tools.prompt_recall.common import _PROFILE_NOTICE, original_question
        policy = dict(self.permit, continuous=True, gemini_digest="a"*64)
        del policy["url"], policy["expires"]
        self.db.set_profile("demo", "shell", "PowerShell", ["terminal"])
        self.db.set_profile("other", "shell", "unrelated", [])
        question = "Which terminal?\nInclude an example."
        def grant(**options):
            self.path.write_text(json.dumps(policy | options), encoding="utf8")
            return host.Permit(self.path, ORIGIN)

        def recall(permit):
            return permit.recall(GEMINI, question, automatic=True, continuous=True,
                                 gemini_digest=policy["gemini_digest"])

        self.assertEqual(recall(grant()), {"status": "empty"})
        for invalid in ("gemini", ["other"], True):
            with self.assertRaises(ValueError):
                grant(profile_to=invalid)
        self.assertIn("PowerShell", grant(profile_to=["chatgpt"]).recall(GPT, question)["text"])
        permit = grant(profile_to=["gemini"])
        self.assertEqual(permit.recall(GPT, question), {"status": "empty"})
        with self.assertRaises(ValueError):
            permit.recall(GEMINI, question, gemini_digest="b"*64)
        preview = recall(permit)
        self.assertLessEqual(preview["expires"], int(time.time()) + 60)
        text = preview["text"]
        def check(**changes):
            event = dict(url=GEMINI, versions=preview["versions"], gemini_digest=policy["gemini_digest"])
            out = BytesIO()
            host.serve(self.path, ORIGIN, BytesIO(frame(event | changes) + frame({"op":"check"})), out)
            out.seek(0)
            return [json.loads(out.read(struct.unpack("=I", header)[0]))["status"]
                    for header in iter(lambda: out.read(4), b"")]
        self.assertEqual(check(), ["current", "current"])
        self.assertEqual(check(gemini_digest="b"*64), ["stopped"])
        self.assertEqual(check(url=GPT), ["stopped"])
        self.assertEqual(check(versions={}), ["stopped"])
        self.assertIn("PowerShell", text)
        self.assertNotIn("unrelated", text)
        self.assertEqual(original_question(text), question)
        with self.assertRaises(ValueError):
            original_question(text.replace(_PROFILE_NOTICE, ""))
        writer = host.Writer(self.path, ORIGIN, GEMINI, continuous=True, gemini_digest="a"*64)
        writer.capture(snapshot(text, "answer", url=GEMINI))
        reader = SharedMemory(self.db, "demo", "other", read_sources=[writer.source])
        self.assertEqual(reader.read(GEMINI)["messages"][0]["text"], question)
        self.db.set_profile("demo", "shell", "Bash", ["terminal"])
        self.assertEqual(check(), ["stopped"])
        preview = recall(permit)
        self.assertIn("Bash", recall(permit)["text"])
        self.db.forget_profile("demo", "shell")
        self.assertEqual(check(), ["stopped"])
        self.assertEqual(recall(permit), {"status": "empty"})
        self.db.set_profile("demo", "shell", "Bash", ["terminal"], days=1)
        deadline = self.db.list_profile("demo")[0]["expires_at"]
        with patch("time.time", return_value=deadline - 10):
            preview = recall(permit)
            self.assertEqual(preview["expires"], deadline)
            self.assertEqual(check(), ["current", "current"])
        with patch("time.time", return_value=deadline):
            self.assertEqual(check(), ["stopped"])

    def test_prepare_private_gemini_email(self):
        from hashlib import sha256
        folder = self.path.parent / "bound"
        if not all(str(p).isascii() for p in (folder, sys.executable, host.__file__)):
            self.skipTest("Launcher requires ASCII paths")
        args = (folder, "a"*32, "home", "demo")
        with self.assertRaises(ValueError):
            prepare(*args, url=GEMINI, gemini_email="one@example.org")
        with self.assertRaises(ValueError):
            prepare(*args, continuous=True, gemini_email="")
        with self.assertRaises(ValueError):
            prepare(*args, continuous=True, profile_to=["gemini"])
        with self.assertRaises(ValueError):
            prepare(*args, url=GPT, profile_to=["chatgpt"])
        prepare(*args, continuous=True, gemini_email=" ONE@Example.ORG ", profile_to=["gemini"])
        raw = (folder / "permit.json").read_text(encoding="utf8")
        self.assertEqual(json.loads(raw)["profile_to"], ["gemini"])
        self.assertNotIn("@", raw)
        self.assertEqual(json.loads(raw)["gemini_digest"], sha256(b"one@example.org").hexdigest())

    def test_prepare_continuous_grant_excludes_temporary_options(self):
        folder = self.path.parent / "continuous"
        if not all(str(p).isascii() for p in (folder, sys.executable, host.__file__)):
            self.skipTest("Windows lab launcher currently requires ASCII paths")
        args = (folder, "a"*32, "home", "demo")
        for options in [dict(url=GPT), dict(minutes=15), dict(require_export=True),
                        dict(recall_to=[GEMINI]), dict(auto_recall=True)]:
            with self.assertRaises(ValueError):
                prepare(*args, continuous=True, **options)
        prepare(*args, continuous=True)
        permit = host.Permit(folder / "permit.json", ORIGIN)
        self.assertTrue(permit.continuous)
        self.assertNotIn("expires", permit.policy)

    def test_prepare_requires_explicit_automatic_destination(self):
        folder = self.path.parent / "auto"
        if not all(str(p).isascii() for p in (folder, sys.executable, host.__file__)):
            self.skipTest("Windows lab launcher currently requires ASCII paths")
        args = (folder, "a"*32, "home", "demo", GPT, 5)
        with self.assertRaises(ValueError):
            prepare(*args, auto_recall=True)
        prepare(*args, recall_to=[GEMINI], auto_recall=True)
        policy = json.loads((folder / "permit.json").read_text(encoding="utf8"))
        self.assertIs(policy["auto_recall"], True)
        self.assertEqual(policy["recall_to"], [GEMINI])

    def test_local_lab_is_new_and_origin_locked(self):
        folder = self.path.parent / "isolated lab"
        if not str(folder).isascii() or not sys.executable.isascii() or not host.__file__.isascii():
            self.skipTest("Windows lab launcher currently requires ASCII paths")
        params = (folder, "a"*32, "home", "demo", GPT, 5)
        manifest = json.loads(prepare(*params).read_text(encoding="utf8"))
        self.assertEqual(manifest["allowed_origins"], [ORIGIN])
        with self.assertRaises(FileExistsError):
            prepare(*params)
        permit = folder / "permit.json"
        with self.assertRaises(ValueError):
            host.Writer(permit, ORIGIN.replace("aaaa", "bbbb"))
        self.assertEqual(host.Writer(permit, ORIGIN).capture(self.first)["imported"], 2)
        self.assertEqual(self.db.search()["hits"], [])
        if sys.platform == "win32":
            run = subprocess.run([manifest["path"], ORIGIN, "--parent-window=0"],
                                 input=frame({"url": GPT}), capture_output=True, timeout=10, check=True)
            self.assertEqual(json.loads(run.stdout[4:])["status"], "ready")

    def test_accounts_same_url_and_provider_filter(self):
        self.writer.capture(self.first)
        self.open(account="edu").capture(snapshot("school", "restricted"))
        self.open(url=GEMINI).capture(snapshot("different", "gemini", url=GEMINI))
        all_sources = SharedMemory(self.db, "demo", "reader")
        self.assertEqual(all_sources.read(GPT)["status"], "ambiguous")
        self.assertEqual(all_sources.before_prompt("参考 " + GEMINI)["messages"][1]["text"], "gemini")
        self.assertEqual(self.reader.read(GPT)["messages"][1]["text"], "保留证据")
        self.assertFalse(self.reader.recall("restricted")["hits"])
        with self.assertRaises(ValueError):
            self.reader.read(GEMINI)

    def test_two_open_connections_are_pinned_to_individual_urls(self):
        permit = dict(self.permit)
        del permit["url"]
        permit["urls"] = [GPT, GEMINI]
        self.path.write_text(json.dumps(permit))
        a, b = [host.Writer(self.path, ORIGIN, url) for url in permit["urls"]]
        with self.assertRaises(ValueError):
            host.Writer(self.path, ORIGIN, GPT+"2")
        with self.assertRaises(ValueError):
            a.capture(snapshot("wrong tab", "wrong account", url=GEMINI))
        a.capture(self.first)
        b.capture(snapshot("second tab", "different provider", url=GEMINI))
        scoped = SharedMemory(self.db, "demo", "client", read_sources=[a.source, b.source])
        self.assertEqual(scoped.read(GPT)["messages"][0]["text"], "个人记忆自动召回")
        self.assertEqual(scoped.read(GEMINI)["messages"][0]["text"], "second tab")
        self.path.write_text(json.dumps(permit | {"urls": [GPT]}))
        with self.assertRaises(ValueError):
            a.capture(self.first)
        with self.assertRaises(ValueError):
            b.capture(snapshot("second tab", "different provider", url=GEMINI))
        self.assertEqual(host.Writer(self.path, ORIGIN, GPT).capture(self.first)["unchanged"], 2)

    def test_url_grant_requires_distinct_exact_routes(self):
        for invalid in [{}, {"url": GPT, "urls": [GEMINI]}, {"urls": []},
                        {"urls": [GPT, GPT]}, {"urls": [GPT, "https://chatgpt.com/c/*"]},
                        {"urls": [GPT+str(i) for i in range(33)]}]:
            with self.assertRaises(ValueError):
                host.approved_urls(invalid)

    def test_stale_tab_edit_and_revoke(self):
        self.writer.capture(self.first)
        full = snapshot("个人记忆自动召回", "保留证据", "第二问", "第二答")
        self.writer.capture(full)
        for event in [self.first, snapshot("changed", "text", "第二问", "第二答")]:
            with self.assertRaises(ValueError):
                self.writer.capture(event)
        self.assertEqual(self.reader.read(GPT)["message_count"], 4)
        self.db.revoke(self.reader.read(GPT)["messages"][-1]["id"])
        self.assertEqual(self.writer.capture(full)["revoked"], 1)
        full["messages"][-1]["id"] = "replacement"
        with self.assertRaises(ValueError):
            self.writer.capture(full)
        self.assertEqual(self.reader.read(GPT)["message_count"], 3)

    def test_revoke_during_write_rolls_back(self):
        original = self.writer.check

        def remove(db=None):
            if db is not None:
                self.path.unlink()
            original(db)
        with patch.object(self.writer, "check", remove), self.assertRaises(OSError):
            self.writer.capture(self.first)
        with self.assertRaises(ValueError):
            self.reader.read(GPT)

    def test_refuse_malformed_or_unapproved_input(self):
        for event in [self.first | {"account": "wrong"}, self.first | {"url": GEMINI},
                      snapshot("prompt only"), snapshot("x", "[CTX_INJECT copy]")]:
            with self.assertRaises(ValueError):
                self.writer.capture(event)
        for change in [dict(expires=1), dict(mode="read"), dict(origin="untrusted"),
                       dict(url=GPT+"?token=x"), dict(url="https://example.org/c/demo")]:
            with self.assertRaises(ValueError):
                self.open(**change)
        for data in [b"x", struct.pack("=I", host.LIMIT+1), frame({"url": GEMINI}), frame(self.first)[:-1]]:
            self.open()
            output = BytesIO()
            host.serve(self.path, ORIGIN, BytesIO(data), output)
            self.assertEqual(json.loads(output.getvalue()[4:]), {"status": "stopped"})
        self.assertEqual(self.db.search()["hits"], [])

    def test_export_prefix_contract(self):
        source = self.path.parent / "conversations.json"

        def export(*texts, account="home", project="demo"):
            nodes = {f"m{i}": dict(parent=f"m{i-1}" if i else None,
                     message=dict(author=dict(role=("user", "assistant")[i % 2]),
                                  content=dict(parts=[body]))) for i, body in enumerate(texts)}
            source.write_text(json.dumps([dict(id="demo", mapping=nodes)]), encoding="utf8")
            self.db.import_file(source, project, binding=account)

        def reject(event, reason):
            output = BytesIO()
            host.serve(self.path, ORIGIN, BytesIO(frame({"url": GPT}) + frame(event)), output)
            offset = 4 + struct.unpack("=I", output.getvalue()[:4])[0]
            self.assertEqual(json.loads(output.getvalue()[offset+4:]),
                             {"status": "stopped", "reason": reason})

        writer = self.open(require_export=True)
        export("query", "answer", account="edu")
        reject(self.first, "missing")
        export("query", "answer", "next", "correction")
        full = snapshot("query", "answer", "next", "correction")
        reject(snapshot("query", "answer"), "short")
        reject(dict(full, messages=full["messages"][2:]), "conflict")
        reject(snapshot("query", "changed", "next", "correction"), "conflict")
        self.assertFalse(self.reader.recall("query")["hits"])
        more = snapshot("query", "answer", "next", "correction", "extra", "tail")
        self.assertEqual(writer.capture(more)["imported"], 6)
        reject(full, "short")
        export("query", "answer", "next", "correction", "extra", "edited")
        reject(more, "conflict")
        self.assertEqual(self.reader.read(GPT)["messages"][-1]["text"], "tail")
        hit, = self.db.search("edited", source="chatgpt:home")["hits"]
        self.db.revoke(hit["id"])
        reject(more, "conflict")

    def test_export_permit(self):
        folder = self.path.parent / "checked"
        args = (folder, "a"*32, "home", "demo")
        with self.assertRaises(ValueError):
            prepare(*args, [GPT, GEMINI], 5, require_export=True)
        with self.assertRaises(ValueError):
            self.open(require_export="false")
        if str(folder).isascii() and sys.executable.isascii() and host.__file__.isascii():
            prepare(*args, GPT, 5, require_export=True)
            self.assertTrue(host.Writer(folder / "permit.json", ORIGIN).require_export)

    def test_verified_pair_visibility_and_invalidation(self):
        from memory.semantic import SemanticIndex
        path = self.path.parent / "conversations.json"
        path.write_text(json.dumps([dict(id="demo", mapping={
            "m0": dict(parent=None, message=dict(author=dict(role="user"),
                                                content=dict(parts=["orchard"]))),
            "m1": dict(parent="m0", message=dict(author=dict(role="assistant"),
                                                content=dict(parts=["answer"])))
        })]), encoding="utf8")

        def load():
            self.db.import_file(path, "demo", binding="home")

        load()
        event = snapshot("orchard", "answer", "more", "latest")
        self.writer.capture(event)
        both = SharedMemory(self.db, "demo", "other",
                            read_sources=["chatgpt:home", "web:chatgpt:home"])
        self.assertEqual(both.read(GPT)["status"], "ambiguous")
        self.assertEqual(len(both.recall("orchard")["hits"]), 2)
        writer = self.open(require_export=True)
        writer.capture(event)
        self.assertEqual(both.read(GPT)["message_count"], 4)
        self.assertEqual(both.read(GPT, source="chatgpt:home")["message_count"], 2)
        hit, = both.recall("orchard")["hits"]
        self.assertEqual(hit["source"], writer.source)
        scoped = SharedMemory(self.db, "demo", "other", read_sources=["chatgpt:home"])
        self.assertEqual(scoped.read(GPT)["message_count"], 2)
        self.assertFalse(scoped.recall("latest")["hits"])
        self.assertEqual(scoped.recall("orchard")["hits"][0]["source"], "chatgpt:home")
        self.assertEqual(len(self.db.search("orchard")["hits"]), 2)
        encoded = []
        def encode(texts):
            encoded.extend(texts)
            return [[1.] for _ in texts]
        both.semantic = SemanticIndex(encode, 0.8)
        self.assertEqual(len(both.recall("fruit")["hits"]), 1)
        self.assertEqual(encoded.count("orchard"), 1)
        load()
        self.assertEqual(both.read(GPT)["status"], "ambiguous")
        writer.capture(event)
        self.assertEqual(both.read(GPT)["status"], "ok")
        self.db.revoke(hit["id"])
        self.assertEqual(both.read(GPT)["status"], "ambiguous")
        writer.capture(event)
        self.assertEqual(both.read(GPT)["status"], "ambiguous")

    def test_canonical_url_and_coding_fast_path_bypass_semantic_cold_start(self):
        from hashlib import sha256
        from memory import exchange
        from memory.archive import Archive

        digest = sha256(b"one@example.org").hexdigest()
        policy = dict(self.permit, continuous=True, gemini_digest=digest,
                      models=str(self.path.parent / "fake-models"))
        del policy["url"], policy["expires"]
        self.path.write_text(json.dumps(policy), encoding="utf8")

        gem_page = "https://gemini.google.com/u/1/app/5fa567eafa183912?pageId=none"
        self.assertEqual(host._canonical_url(gem_page, continuous=True),
                         "https://gemini.google.com/u/1/app/5fa567eafa183912")
        self.assertEqual(host._canonical_url("https://chatgpt.com/?temporary-chat=true", continuous=True),
                         "https://chatgpt.com/?temporary-chat=true")
        self.assertEqual(host._canonical_url(gem_page, continuous=False), gem_page)

        permit = host.Permit(self.path, ORIGIN)
        self.assertEqual(permit.verified_url(gem_page, digest),
                         "https://gemini.google.com/app/5fa567eafa183912")
        with self.assertRaises(ValueError):
            permit.verified_url("https://chatgpt.com/?temporary-chat=true", None)

        # Create a coding workspace with a strong lexical match and verify that
        # Permit.recall skips _web_index cold-start when coding beats web.
        proj_dir = self.path.parent / "coding-fast"
        proj_dir.mkdir()
        coding_db = Archive(proj_dir / "personal.db")
        writer_mem = SharedMemory(coding_db, "coding", "coding-chat")
        writer_mem.source = "adapter:coding-chat:antigravity"
        writer_mem.capture("t1", "Memory", [
            dict(id="m0", role="user", text="上次 Memory 项目的思考摘要修好了吗？"),
            dict(id="m1", role="assistant", text="已经修好了，Memory 项目的思考摘要已经回填 744 条并支持筛选。"),
        ])
        with (patch.object(exchange, "projects", return_value=[proj_dir]),
              patch.object(exchange, "coding_sources", return_value=["adapter:coding-chat:antigravity"]),
              patch.object(exchange, "group", return_value="default"),
              patch.object(exchange, "web_sources", return_value=[(permit.project, permit.web_source("gemini"))]),
              patch.object(host, "_web_index", side_effect=AssertionError("ONNX cold-start should be skipped"))):
            reply = permit.recall(gem_page, "上次 Memory 项目的思考摘要修好了吗？",
                                  automatic=True, continuous=True, gemini_digest=digest)
        self.assertEqual(reply["status"], "draft")
        self.assertIn("思考摘要已经回填", reply["text"])
        self.assertIn("coding", reply["versions"])

    def test_sensitive_container_name_scrubbed_and_trailing_question_url(self):
        from hashlib import sha256
        from memory.archive import _key

        gem_digest = sha256(b"gem@example.org").hexdigest()
        gpt_scope = "scope:" + sha256(b"gpt@example.org").hexdigest()
        self.path.with_name("chatgpt.sha256").write_text(gpt_scope, encoding="ascii")
        policy = dict(self.permit, continuous=True, manage=True, gemini_digest=gem_digest,
                      require_binding=["chatgpt", "gemini"])
        del policy["url"], policy["expires"]
        self.path.write_text(json.dumps(policy), encoding="utf8")

        permit = host.Permit(self.path, ORIGIN)
        trailing = "https://gemini.google.com/u/1/gem/gem_xyz/conv_99?"
        self.assertEqual(permit.verified_url(trailing, gem_digest),
                         "https://gemini.google.com/gem/gem_xyz/conv_99")
        self.assertEqual(host.destination(permit.verified_url(trailing, gem_digest)), "gemini")

        proj_url = "https://chatgpt.com/g/g-p-proj1/c/conv_ctx_sec"
        writer = host.Writer(self.path, ORIGIN, proj_url, continuous=True, gemini_digest=gpt_scope)
        writer.capture({
            "url": proj_url,
            "title": "Secret Project Name",
            "messages": [
                {"id": "u1", "role": "user", "text": "hello"},
                {"id": "a1", "role": "assistant", "text": "world"},
            ],
            "context": {
                "platform": "chatgpt",
                "container_id": "g-p-proj1",
                "container_name": "My sk-1234567890abcdef1234 project",
                "model": "gpt-4o token=mysecret123",
                "meta": {"note": "ghp_1234567890abcdefghij", "safe_key": "ok",
                         "repo_url": "https://user:pass@github.com/a/b"},
            },
        })
        meta = self.db.get_conversation_meta(_key(writer.source, "conv_ctx_sec"))
        self.assertIsNotNone(meta)
        self.assertEqual(meta["container_id"], "g-p-proj1")
        self.assertIsNone(meta["container_name"])
        dump = json.dumps(meta)
        for secret in ("sk-1234", "mysecret123", "ghp_", "user:pass"):
            self.assertNotIn(secret, dump)
