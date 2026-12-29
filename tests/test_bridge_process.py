import io
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from memory import cli, semantic
from memory.archive import Archive
from memory.shared import SharedMemory
from tests.test_shared import messages


class LocalBridge(unittest.TestCase):
    def test_resident_model_refreshes_only_changed_evidence(self):
        with tempfile.TemporaryDirectory() as home:
            db = Archive(Path(home) / "personal.db")
            writer = SharedMemory(db, "personal", "writer")
            writer.capture("a", "trip", messages("单车"))
            writer.capture("b", "food", messages("苹果"))
            encoded = []

            def encode(texts):
                encoded.extend(texts)
                return [[1, 0] if t in ("单车", "自行车", "bike") else [0, 1] for t in texts]

            def requests():
                # Change the archive between lines of the same running bridge.
                query = dict(schema="memory.client/1", op="before_prompt", prompt="bike")
                yield json.dumps(query)
                yield json.dumps(query)
                with patch.object(Archive, "_connect", side_effect=AssertionError):
                    yield json.dumps(dict(query, mode="strict_blind"))
                writer.capture("a", "trip", messages("自行车"))
                yield json.dumps(query)
                db.revoke(writer.read("trip")["messages"][0]["id"])
                yield json.dumps(query)

            args = cli.parser().parse_args([
                "--home", home, "bridge", "personal", "--binding", "reader",
                "--read-source", "adapter:writer", "--embedding-model", home,
                "--min-similarity", "0.9", "--reranker", home, "--min-relevance", "0"])
            (Path(home) / "modules.json").touch()
            (Path(home) / "model.safetensors").touch()
            self.addCleanup(semantic._load.cache_clear)
            # Keep the fake loaders in this interpreter. The offline smoke test
            # exercises a spawned child with real model files.
            output = io.StringIO()
            with ThreadPoolExecutor(1) as pool, \
                    patch("concurrent.futures.ProcessPoolExecutor", return_value=pool) as spawn, \
                    patch("memory.semantic.os"), \
                    patch("memory.semantic.local_encoder", return_value=encode) as load, \
                    patch("memory.semantic.local_reranker", return_value=lambda q, texts: [1]*len(texts)) as rank, \
                    patch.object(sys, "stdin", requests()), patch.object(sys, "stdout", output):
                cli.execute(args)
            spawn.assert_called_once()
            load.assert_called_once_with(Path(home).resolve())
            rank.assert_called_once_with(Path(home).resolve())
            replies = [json.loads(line)["data"] for line in output.getvalue().splitlines()]
            self.assertEqual(replies.pop(2), {"status": "disabled", "hits": []})
            self.assertTrue(all(r["semantic_status"] == "ok" for r in replies))
            self.assertEqual([[h["text"] for h in r["hits"]] for r in replies],
                             [["单车"], ["单车"], ["自行车"], []])
            self.assertCountEqual(encoded, ["bike"]*4 + ["单车", "苹果", "自行车"])

    def test_blind_bridge_opens_archive_only_for_capture(self):
        with tempfile.TemporaryDirectory() as home:
            registry = Path(home) / "outgoing.jsonl"
            registry.write_text("invalid", encoding="utf-8")
            args = cli.parser().parse_args([
                "--home", home, "bridge", "personal", "--binding", "writer", "--blind",
                "--embedding-model", home, "--min-similarity", "0.9",
                "--reranker", home, "--min-relevance", "0"])

            def requests():
                query = dict(schema="memory.client/1", op="before_prompt", prompt="@trip")
                yield json.dumps(query)
                self.assertFalse((Path(home) / "personal.db").exists())
                registry.write_text("", encoding="utf-8")
                yield json.dumps(dict(schema="memory.client/1", op="capture", conversation_id="a",
                                      title="trip", messages=messages("单车")))
                yield json.dumps(query)

            output = io.StringIO()
            with patch.object(sys, "stdin", requests()), patch.object(sys, "stdout", output):
                cli.execute(args)
            first, capture, last = [json.loads(s)["data"] for s in output.getvalue().splitlines()]
            self.assertEqual(first, {"status": "disabled", "hits": []})
            self.assertEqual(capture["imported"], 1)
            self.assertEqual(last, first)

    def test_two_separate_clients(self):
        with tempfile.TemporaryDirectory() as home:
            def exchange(binding, events):
                lines = [json.dumps({"schema": "memory.client/1", **e}) for e in events]
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "memory", "--home", home,
                     "bridge", "personal", "--binding", binding],
                    input="\n".join(lines) + "\n", text=True, encoding="utf-8",
                    capture_output=True, check=True, timeout=10)
                replies = [json.loads(line) for line in result.stdout.splitlines()]
                self.assertEqual(len(replies), len(events))
                self.assertTrue(all(r["ok"] for r in replies), replies)
                return [r["data"] for r in replies]

            exchange("example-a", [dict(op="capture", conversation_id="c1", title="Time model",
                                       messages=[dict(id="m1", role="user", text="连续时间演化",
                                                      timestamp="2026-10-03T08:15:00Z")])])
            auto, explicit, blind = exchange("example-b", [
                dict(op="before_prompt", prompt="模型如何在连续时间中更新？"),
                dict(op="before_prompt", prompt="@[Time model] 接着讨论"),
                dict(op="before_prompt", prompt="@[Time model]", mode="strict_blind")])
            self.assertEqual(auto["hits"][0]["source"], "adapter:example-a")
            self.assertEqual(explicit["messages"][0]["text"], "连续时间演化")
            self.assertTrue(explicit["branch_exhausted"])
            self.assertFalse(blind["hits"])
