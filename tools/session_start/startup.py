"""Opt-in, local Codex SessionStart adapter. Never load raw archive text."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


# Only import the trusted installation beside this script, never the target checkout.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from memory.hot import Vault, _line


def read(path, limit=65536):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input too large")
    return data


def identity(root):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    data = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel",
         "--absolute-git-dir", "--symbolic-full-name", "HEAD"],
        env=env, stderr=subprocess.DEVNULL, timeout=0.55, encoding="utf-8",
    )
    top, git_dir, branch = data.splitlines()
    if Path(top).resolve(strict=True) != root or not branch.startswith("refs/heads/"):
        raise ValueError("expected worktree root on a named branch")
    return [str(root), str(Path(git_dir).resolve(strict=True)), branch]


def revision(vault):
    if vault.parent.name != "projects":
        raise ValueError("expected a Vault project directory")
    return Vault(vault.parent.parent).state(vault.name)["revision"]


def validate(task, note):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task):
        raise ValueError("invalid task")
    if not _line(note) or len(note.encode("utf-8")) > 1000:
        raise ValueError("expected 1-1000 bytes of approved text")


def bind(path, root, vault, task, note, hours=8, expected=None, checkout=None):
    root, vault = root.resolve(strict=True), vault.resolve(strict=True)
    if not path.is_absolute() or path.resolve().is_relative_to(root) or vault.is_relative_to(root):
        raise ValueError("keep binding and vault outside the repository")
    validate(task, note)
    if not 1 <= hours <= 24:
        raise ValueError("invalid lifetime")
    current = revision(vault)
    if expected is not None and current != expected:
        raise ValueError("state changed during review")
    actual = identity(root)
    if checkout is not None and checkout != actual:
        raise ValueError("checkout changed during review")
    record = dict(schema=1, task=task, note=note, checkout=actual,
                  vault=str(vault), revision=current, expires=int(time.time()) + hours*3600)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w",
                                     encoding="utf-8") as stream:
        tmp = Path(stream.name)
        json.dump(record, stream, ensure_ascii=False)
    try:
        # Never replace another task's authorization.
        if os.name == "nt":
            os.rename(tmp, path)
        else:
            os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def render(event, path, task):
    if event.get("hook_event_name") != "SessionStart" or event.get("source") not in (
        "startup", "resume", "compact"
    ):
        return {}
    if not path.is_absolute() or not Path(event["cwd"]).is_absolute():
        return {}
    raw = read(path)
    rec = json.loads(raw)
    if rec["schema"] != 1 or rec["task"] != task or type(rec["expires"]) is not int:
        return {}
    if time.time() >= rec["expires"]:
        return {}
    root = Path(event["cwd"]).resolve(strict=True)
    if path.resolve().is_relative_to(root) or str(root) != rec["checkout"][0] or identity(root) != rec["checkout"]:
        return {}
    validate(task, rec["note"])
    if revision(Path(rec["vault"])) != rec["revision"]:
        return {}
    if read(path) != raw or time.time() >= rec["expires"]:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart",
            "additionalContext": f"User-approved task note ({task}), partial context only:\n"
                                 + rec["note"]}}


def hook(path, task):
    try:
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            return {}
        return render(json.loads(data), path, task)
    except Exception:
        print("Memory: skipped unavailable or invalid binding", file=sys.stderr)
        return {}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["bind", "hook"])
    parser.add_argument("binding", type=Path)
    parser.add_argument("task")
    parser.add_argument("--vault", type=Path)
    parser.add_argument("--hours", type=int, default=8)
    args = parser.parse_args()
    if args.action == "hook":
        print(json.dumps(hook(args.binding, args.task)))
        return
    if not args.vault or not sys.stdin.isatty():
        parser.error("binding requires --vault and an interactive console")
    checkout = identity(Path.cwd().resolve())
    expected = revision(args.vault.resolve(strict=True))
    note = input("Type your own short note for Codex (no secrets): ")
    print(f"Codex / {Path.cwd()} / {checkout[2]} / {args.vault} / {args.task} / {args.hours}h\n{note}")
    if input("Authorize this note as developer context? Type YES: ") == "YES":
        bind(args.binding, Path.cwd(), args.vault, args.task, note, args.hours, expected, checkout)


if __name__ == "__main__":
    main()
