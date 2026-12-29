"""Preview one scoped prompt or pipe it to a new read-only Codex CLI task."""
import argparse
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

from memory.semantic import local_index
from tools.prompt_recall.common import compose


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--project", default="personal")
    parser.add_argument("--read-source", action="append", required=True)
    parser.add_argument("--expanded", action="store_true")
    parser.add_argument("--follow-up", action="store_true")
    parser.add_argument("--embedding-model", type=Path)
    parser.add_argument("--min-similarity", type=float)
    parser.add_argument("--reranker", type=Path)
    parser.add_argument("--min-relevance", type=float)
    parser.add_argument("--run", action="store_true",
                        help="Send the assembled prompt to codex exec using your active configuration")
    a = parser.parse_args()
    if (a.embedding_model is None) != (a.min_similarity is None):
        parser.error("Use --embedding-model with --min-similarity")
    if (a.reranker is None) != (a.min_relevance is None) or (a.reranker and not a.embedding_model):
        parser.error("Use --reranker with --min-relevance and --embedding-model")
    try:
        index = (local_index(a.embedding_model, a.min_similarity, a.reranker, a.min_relevance)
                 if a.embedding_model else None)
        if sys.stdin.isatty():
            print("Question: ", end="", file=sys.stderr, flush=True)
            prompt = input()
        else:
            prompt = sys.stdin.buffer.read(16001).decode("utf-8")
        text = compose(prompt, home=a.home, project=a.project, sources=a.read_source,
                       expanded=a.expanded, follow_up=a.follow_up, semantic=index)
        if not a.run:
            sys.stdout.buffer.write(text.encode("utf-8"))
            return 0
        exe = shutil.which("codex")
        if not exe:
            raise ValueError("Codex CLI unavailable")
        return subprocess.run([exe, "exec", "--ephemeral", "--sandbox", "read-only", "-"],
                              input=text.encode("utf-8")).returncode
    except (OSError, EOFError, sqlite3.Error, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
