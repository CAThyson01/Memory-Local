"""Run python -m tools.semantic_smoke with the semantic extra. No downloaded weights."""
import os
import json
import subprocess
import sys
from pathlib import Path
import tempfile

from memory.archive import Archive
from memory.semantic import local_encoder, SemanticIndex
from memory.shared import SharedMemory


def main():
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    from sentence_transformers import SentenceTransformer
    try:
        from sentence_transformers.sentence_transformer.modules import WordEmbeddings, Pooling
        from sentence_transformers.sentence_transformer.modules.tokenizer import WhitespaceTokenizer
    except ImportError:
        from sentence_transformers.models import WordEmbeddings, Pooling
        from sentence_transformers.models.tokenizer import WhitespaceTokenizer
    import numpy as np
    tokenizer = WhitespaceTokenizer(["pad", "bicycle", "bike", "carrot"])
    vectors = np.array([[0, 0], [1, 0], [1, 0], [0, 1]], dtype="float32")
    model = SentenceTransformer(modules=[WordEmbeddings(tokenizer, vectors), Pooling(2)], device="cpu")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        model.save_pretrained(str(root / "fixture"))
        archive = Archive(root / "personal.db")
        SharedMemory(archive, "test", "a").capture("one", "demo", [
            dict(id="1", role="user", text="bicycle")])
        client = SharedMemory(archive, "test", "b",
                              semantic=SemanticIndex(local_encoder(root / "fixture"), 0.9))
        result = client.before_prompt("bike")
        if [r["text"] for r in result["hits"]] != ["bicycle"] or client.before_prompt("carrot")["hits"]:
            raise RuntimeError(result)
        print("Offline save/load and bridge ranking passed with synthetic word embeddings.")
        from tests.test_mcp import request, call, value
        events = [request(0, "initialize", protocolVersion="2025-11-25"),
                  dict(jsonrpc="2.0", method="notifications/initialized"),
                  call(1, "recall", query="bike"), call(2, "recall", query="carrot")]
        data = "".join(json.dumps(e)+"\n" for e in events)
        result = subprocess.run([sys.executable, "-B", "-m", "memory.mcp", "--home", str(root),
                                 "--project", "test", "--binding", "b", "--read-source", "adapter:a",
                                 "--embedding-model", str(root / "fixture"), "--min-similarity", "0.9"],
                                input=data.encode(), capture_output=True, check=True, timeout=120)
        _, positive, negative = map(json.loads, result.stdout.splitlines())
        if (value(positive)["method"] != "hybrid" or value(positive)["hits"][0]["text"] != "bicycle"
                or value(negative)["hits"]):
            raise RuntimeError("MCP ranking failed")
        print("Offline MCP hybrid retrieval and negative control passed.")


if __name__ == "__main__":
    main()
