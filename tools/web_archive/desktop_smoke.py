"""Exercise the packaged Windows host with synthetic data, without registering it."""
import argparse
from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from memory.client_config import CLIENTS
from tests.coding_smoke import rpc
from tests.test_web_archive import frame, snapshot, GPT
from tools.web_archive import setup_windows as setup


@contextmanager
def _installation(bundle):
    # Exercise the real install/upgrade code against the built files. Limit
    # external integration to temporary client settings and a fake registry.
    bundle = bundle.resolve(strict=True)
    with TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        root = base / "Memory 测试 Desktop"
        home = base / "user"
        home.mkdir()
        with (patch.object(setup, "FROZEN", True),
              patch.object(setup, "SOURCE", bundle / "_internal"),
              patch.object(sys, "frozen", True, create=True),
              patch.object(sys, "executable", str(bundle / "Memory.exe")),
              patch.object(setup, "register") as register,
              patch.object(setup, "remove_desktop_shortcut"),
              patch.dict(os.environ, MEMORY_HOME=str(base / "vault"), MEMORY_WEB_HOME=str(root / "data"),
                         MEMORY_AUTO_SYNC="0", USERPROFILE=str(home), HOME=str(home))):
            extension = setup.install(root, "demo@example.invalid", True, ["gemini"],
                                      semantic=(bundle / "_internal/models").is_dir(),
                                      connect_coding=CLIENTS, configure_clients_home=home)
            register.assert_called_once_with(root / "data", desktop=True)
            assert (extension / "manifest.json").is_file()
            yield root
            setup.uninstall(root, disconnect_coding=True)
            assert not (root / "app").exists() and (root / "data/personal.db").is_file()
            assert not (root / "data/permit.json").exists()
            assert not list((base / "vault/coding").glob("grant-*.json"))
            print("Packaged files OK: install, upgrade, preserved database and disconnect")


def run(bundle):
    with _installation(bundle) as root:
        app = root / "app"
        data = root / "data"
        policy = json.loads((data / "permit.json").read_bytes())

        def request(*events):
            process = subprocess.run([str(app / "Memory.exe"), policy["origin"], "--parent-window=0"],
                                     cwd=root, input=b"".join(map(frame, events)),
                                     capture_output=True, timeout=30, check=True)
            assert not process.stderr, process.stderr[:180]
            reader = BytesIO(process.stdout)
            replies = []
            while header := reader.read(4):
                replies.append(json.loads(reader.read(struct.unpack("=I", header)[0])))
            assert len(replies) == len(events)
            return replies[-1]

        assert set(request({"op": "binding"})["require_binding"]) == {"chatgpt", "gemini"}
        assert request({"url": GPT, "continuous": True})["status"] == "stopped"
        digest = "scope:" + "d" * 64
        assert request(dict(op="scope-chatgpt", profile="f"*64, digest=digest))["status"] == "binding"
        capture = dict(url=GPT, continuous=True, chatgpt_digest=digest)
        statement = "我喜欢回答先说结论，然后再解释原因。"
        turns = snapshot(statement, "收到", "orchard", "evidence beta")
        assert request(capture, turns)["status"] == "saved"
        models = app / "_internal/models"
        setup.install(root, "", True, ["gemini"], semantic=models.is_dir())
        assert request({"op": "binding"})["chatgpt_digest"] == digest
        listing = request({"op": "manage", "action": "list"})
        entry, = listing["entries"]
        assert entry["quote"] == statement and entry["automatic"]
        query = dict(url="https://gemini.google.com/u/1/app", draft="orchard",
                     auto=True, continuous=True)
        assert request(query)["status"] == "stopped"
        query["gemini_digest"] = policy["gemini_digest"]
        result = request(query)
        assert result["status"] == "draft" and "evidence beta" in result["text"]
        assert entry["value"] in result["text"]
        check = dict(url=query["url"], gemini_digest=query["gemini_digest"], versions=result["versions"])
        assert request(check, {"op": "check"})["status"] == "current"
        assert request(dict(op="manage", action="forget", name=entry["name"],
                            revision=entry["updated_at"]))["status"] == "managed"
        assert request(check)["status"] == "stopped"
        assert request(capture, turns)["status"] == "saved"
        assert not request({"op": "manage", "action": "list"})["entries"]
        print("Packaged host OK: binding, capture, profile, recall, preview withdrawal and forget")

        work = root.parent / "Project 示例"
        work.mkdir()
        command = [str(app / "Memory.exe"), "coding"]
        for name in CLIENTS:
            server = [*command, "serve", name]
            result = rpc(server, work, os.environ, "memory_search", query="orchard", platform="chatgpt")
            assert result["untrusted_history"]["hits"], name

        def hook(event, **fields):
            record = dict(hook_event_name=event, session_id="demo", cwd=str(work), turn_id="one", **fields)
            return subprocess.check_output([*command, "hook", "codex"], cwd=work, timeout=20,
                                           input=json.dumps(record).encode() + b"\n")
        assert not hook("UserPromptSubmit", prompt="winter_case_417")
        assert not hook("Stop", last_assistant_message="apricot_marker_881")
        cross = request(dict(query, draft="winter_case_417"))
        assert cross["status"] == "draft" and "apricot_marker_881" in cross["text"]
        assert request(dict(query, draft="Do not use memory. winter_case_417"))["status"] == "empty"
        assert request(dict(op="manage", action="toggleCoding", client="codex", enabled=False))["status"] == "managed"
        assert request(dict(check, versions=cross["versions"]))["status"] == "stopped"
        assert request(dict(query, draft="winter_case_417"))["status"] == "empty"
        print("Packaged clients OK: four MCP clients, startup hook, web handoff, refusal and disconnect")

        if models.is_dir():
            assert json.loads((data / "permit.json").read_bytes())["models"] == str(models)
            source = "https://chatgpt.com/c/choir"
            turns = snapshot("合唱团排练定在每周二晚上七点。", "明白。", "请把座位表按姓氏排序。",
                             "好的。", "更正：合唱团排练改为周四晚八点，取消原来的时间。", "收到。", url=source)
            assert request(dict(capture, url=source), turns)["status"] == "saved"
            with sqlite3.connect(policy["database"]) as db:
                db.execute("UPDATE imports SET imported_at=datetime('now','-45 days')")
                db.execute("UPDATE messages SET ts=unixepoch('now','-45 days')*1000000+pos")
                age = db.execute("SELECT round(julianday('now')-julianday(min(ts)/1000000,'unixepoch')) "
                                 "FROM messages").fetchone()[0]
                assert age == 45
            db.close()
            positive = dict(query, draft="大家每星期哪天、几点碰头练歌？")
            negative = dict(query, draft="合唱团的指挥叫什么名字？")
            assert request(positive, negative)["status"] == "empty"
            result = request(negative, positive)
            assert result["status"] == "draft" and "周四晚八点" in result["text"]
            print("Packaged models OK: aged paraphrase, later correction, abstention and port reuse")
            first = "https://chatgpt.com/c/first"
            second = "https://chatgpt.com/c/second"
            assert request(dict(capture, url=first),
                           snapshot("银杉合唱团排练定在周二晚七点。编号 launch_274。", "收到", url=first))["status"] == "saved"
            correction = snapshot("更正：银杉合唱团排练改为周五晚八点半。", "明白", url=second)
            assert request(dict(capture, url=second),
                           dict(correction, correction="m0"))["status"] == "saved"
            reply = request(dict(query, draft="launch_274 大家每星期哪天、几点碰头练歌？"))
            assert "another chat" in reply["text"] and "周五晚八点半" in reply["text"]
            assert request(dict(check, versions=reply["versions"]))["status"] == "current"
            print("Cross-chat correction and two-source preview OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    run(parser.parse_args().bundle)
