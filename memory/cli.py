"""Explicit local operations. No automatic clipboard monitoring or delivery."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

from . import __version__, display
from .hot import STATE, Vault, _hash, _line
from .archive import Archive


def parser():
    p = argparse.ArgumentParser(prog="mem", description="Personal archive & portable project handoffs")
    p.add_argument("--version", action="version", version=f"Memory {__version__}")
    p.add_argument("--home", type=Path, default=Path(os.getenv("MEMORY_HOME", "~/.personal-memory")))
    sub = p.add_subparsers(dest="action", required=True)
    demo = sub.add_parser("demo", help="Try a cross-client lookup using disposable sample conversations")
    demo.add_argument("--lang", choices=("en", "zh"), default="en")

    def project(name, help):
        cmd = sub.add_parser(name, help=help)
        cmd.add_argument("project")
        return cmd

    project("init", "Create a local project")
    sub.add_parser("projects", help="List local projects and goals")
    profile = sub.add_parser("profile", help="Manage personal facts and preferences locally")
    profile.add_argument("--project", default="personal", help="Local collection (default personal)")
    actions = profile.add_subparsers(dest="operation", required=True)
    actions.add_parser("list", help="Show saved entries and expiration status")
    actions.add_parser("forget", help="Delete a named entry").add_argument("name")
    save = actions.add_parser("set", help="Save or replace one entry and its sharing conditions")
    save.add_argument("name")
    save.add_argument("value", help="One line, or - to read from stdin")
    conditions = save.add_mutually_exclusive_group(required=True)
    conditions.add_argument("--when", action="append", help="Match a phrase in the prompt (repeatable)")
    conditions.add_argument("--always", action="store_true", help="Use on every authorized normal prompt")
    save.add_argument("--days", type=int, help="Expire after this many days")
    project("show", "Read project notes and review IDs")
    project("done", "Remove a completed next step after review").add_argument("item")
    n = project("note", "Save your own notes. A goal creates a new project.")
    n.add_argument("--goal", dest="objective")
    n.add_argument("--replace-goal", action="store_true", help="Allow replacing an existing goal")
    for flag, field in [("constraint", "constraints"), ("observed", "observations"),
                        ("question", "questions"), ("next", "next_steps"),
                        ("idea", "proposed_decisions")]:
        n.add_argument("--" + flag, dest=field, action="append", metavar="TEXT",
                       help="Repeat to record multiple entries")
    project("get-state", "Show project entries, IDs and revision")
    q = project("qualify", "Review one entry for independent review")
    q.add_argument("item")
    q.add_argument("--remove", action="store_true")
    h = project("handoff", "Preview, then confirm one outgoing packet")
    h.add_argument("--dest", required=True)
    h.add_argument("--mode", choices=["continue", "strict_blind"], default="continue")
    h.add_argument("--json", action="store_true")
    h.add_argument("--lang", choices=["zh", "en"], default="zh", help="Text headings (default zh)")
    h.add_argument("--with-clip", action="store_true",
                   help="Include clipboard once as unverified text in a normal handoff")
    h.add_argument("--max-chars", type=int, default=12000)
    out = h.add_mutually_exclusive_group()
    out.add_argument("--preview", action="store_true", help="Inspect locally without approving or logging")
    out.add_argument("--copy", action="store_true")
    out.add_argument("--out", type=Path)
    for name in ("checkpoint", "ingest-clip"):
        cmd = project(name, "View a candidate diff, optionally confirm it")
        if name == "checkpoint":
            cmd.add_argument("file", help="UTF-8 JSON file or - for stdin")
        cmd.add_argument("--apply", action="store_true")
    i = project("import", "Index a personal ChatGPT JSON/ZIP or Codex JSONL")
    i.add_argument("file", type=Path)
    i.add_argument("--binding", help="Stable ChatGPT account and workspace alias for JSON or ZIP")
    bridge = project("bridge", "Serve a trusted local adapter over JSON lines (experimental)")
    bridge.add_argument("--binding", required=True, help="Unique local platform/account/workspace alias")
    bridge.add_argument("--read-source", action="append", help="Restrict reads to named sources. Repeatable.")
    bridge.add_argument("--blind", action="store_true", help="Disable all inbound history for this process")
    bridge.add_argument("--embedding-model", type=Path, help="Local Sentence Transformers directory or encoder.onnx")
    bridge.add_argument("--min-similarity", type=float, help="Model-specific cosine threshold (0, 1]")
    bridge.add_argument("--reranker", type=Path, help="Local single-logit cross-encoder directory or reranker.onnx")
    bridge.add_argument("--min-relevance", type=float, help="Minimum raw reranker score")
    watch = sub.add_parser("watch", help="Follow Codex JSONL files in a dedicated directory")
    watch.add_argument("directory", type=Path)
    watch.add_argument("--binding", required=True, help="Unique local alias for this account and folder")
    watch.add_argument("--project", default="personal", help="Local collection (default personal)")
    watch.add_argument("--interval", type=int, default=5)
    watch.add_argument("--once", action="store_true", help="Scan one batch per file and exit")
    s = sub.add_parser("search", help="Find active messages, optionally by timestamp or platform metadata")
    s.add_argument("query", nargs="?", default="")
    for flag in ("project", "source", "role", "after", "before", "cursor",
                 "container", "workspace", "feature", "branch", "model"):
        s.add_argument("--" + flag)
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--text", action="store_true", help="Show short excerpts instead of JSON")
    e = sub.add_parser("expand", help="Read nearby messages")
    e.add_argument("id")
    e.add_argument("--radius", type=int, default=3)
    e.add_argument("--text", action="store_true", help="Read the conversation instead of JSON")
    r = sub.add_parser("revoke", help="Hide a message and prevent reimport by ID")
    r.add_argument("id")
    ex = sub.add_parser("export", help="Export personal memories and conversations to a portable ZIP")
    ex.add_argument("out", type=Path, help="Destination .zip path")
    ex.add_argument("--project", help="Export only one project (default all)")
    ex.add_argument("--since", help="Only include conversations updated at or after this ISO UTC timestamp")
    ex.add_argument("--no-originals", action="store_true", help="Exclude binary attachment originals")
    sy = sub.add_parser("sync", help="Cross-device sync and transfer over portable ZIPs or a shared folder")
    sy_sub = sy.add_subparsers(dest="sync_op", required=True)
    sy_exp = sy_sub.add_parser("export", help="Export this device's sync bundle (.zip)")
    sy_exp.add_argument("out", type=Path, help="Destination .zip path")
    sy_exp.add_argument("--since", help="Only include conversations updated at or after this ISO UTC timestamp")
    sy_exp.add_argument("--no-originals", action="store_true")
    sy_imp = sy_sub.add_parser("import", help="Preview or merge another device's sync bundle (.zip)")
    sy_imp.add_argument("file", type=Path, help="Source .zip path")
    sy_imp.add_argument("--apply", action="store_true", help="Write merged records locally (default is preview only)")
    sy_dir = sy_sub.add_parser("folder", help="Two-way sync using a shared folder (OneDrive, Syncthing, USB, LAN)")
    sy_dir.add_argument("directory", type=Path, help="Shared sync folder path")
    sy_dir.add_argument("--no-originals", action="store_true")
    bf = sub.add_parser("backfill", help="Migrate schemas and backfill platform metadata across authorized stores")
    bf.add_argument("--json", action="store_true", help="Print structured JSON summary")
    bf.add_argument("--dry-run", action="store_true", help="Inspect pending backfill without writing changes")
    return p


def confirm(prompt):
    print(prompt + " [y/N] ", file=sys.stderr, end="", flush=True)
    if not sys.stdin.isatty() or input().strip().lower() != "y":
        raise ValueError("Not confirmed. Use an interactive terminal.")


def clipboard(value=None):
    try:
        import tkinter
    except ImportError as e:
        raise ValueError("Clipboard requires Tk. Use --out instead of --copy.") from e
    window = None
    try:
        window = tkinter.Tk()
        window.withdraw()
        if value is None:
            return window.clipboard_get()
        window.clipboard_clear()
        window.clipboard_append(value)
        window.update()
    except tkinter.TclError as e:
        raise ValueError("Clipboard unavailable. Check your desktop or use --out instead of --copy.") from e
    finally:
        if window is not None:
            window.destroy()


def with_clip(text, lang):
    raw = clipboard()
    if not raw.strip():
        raise ValueError("Clipboard is empty")
    heading = "Temporary selection (unverified)" if lang == "en" else "本次选区（未经核实）"
    lines = []
    for line in raw.replace("\r\n", "\n").split("\n"):
        line = line.expandtabs(4)
        if line.strip(" "):
            _line(line.strip(" "))
        lines.append("> " + line)
    return text + "\n## " + heading + "\n" + "\n".join(lines)


def _demo(lang):
    """Exercise the real archive and retrieval path without opening the user's vault."""
    from tempfile import TemporaryDirectory
    from .shared import SharedMemory

    def tr(en, zh):
        return zh if lang == "zh" else en

    first = tr("The Harbor booklet cover will be blue.", "海港手册的封面用蓝色。")
    update = tr("Correction: use moss green instead.", "更正，最终改用苔绿色。")
    question = tr("What color did we pick for the Harbor booklet cover?", "海港手册的封面最后选了什么颜色？")
    other = tr("When should I water basil?", "罗勒多久浇一次水？")
    with TemporaryDirectory() as folder:
        archive = Archive(Path(folder) / "sample.db")
        sender = SharedMemory(archive, "demo", "chatgpt")
        reader = SharedMemory(archive, "demo", "gemini", read_sources=[sender.source])
        sender.capture("booklet", tr("Harbor", "海港"), [
            {"id": "a", "role": "user", "text": first},
            {"id": "b", "role": "assistant", "text": tr("Understood.", "知道了。")},
            {"id": "c", "role": "user", "text": update},
        ])
        hits = reader.recall(question, include_follow_up=True)["hits"]
        if (not hits or hits[0]["text"] != first or hits[0].get("follow_up", {}).get("text") != update
                or reader.recall(other)["hits"]):
            raise ValueError(tr("Unexpected demo results.", "示例检索结果异常。"))
        hit = hits[0]
        archive.revoke(hit["id"], project="demo", allowed_sources=[sender.source])
        if reader.recall(question)["hits"]:
            raise ValueError(tr("Revoked excerpt still visible.", "撤销的片段仍可见。"))
        return "\n".join([
            tr("Offline demo · sample data only · no accounts connected", "离线演示 · 仅用示例数据 · 未连接账号"),
            "", "Gemini  " + question,
            tr("Found in ChatGPT  ", "找到 ChatGPT 原话  ") + hit["text"],
            tr("Later correction  ", "后续更正  ") + hit["follow_up"]["text"],
            "", "Gemini  " + other,
            tr("No match. No context added.", "没有相关记录，不附加记忆。"),
            tr("After revoking the original, the same lookup returns no match. Sample data removed.",
               "撤销原话后，再查封面已无匹配。示例数据已清理。"),
        ])


def execute(a):
    if a.action == "demo":
        return _demo(a.lang)
    root = a.home.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    v = Vault(root)
    name = a.action
    project = getattr(a, "project", None)
    registry = root / "outgoing.jsonl"
    if name == "projects":
        return display.projects(v)
    if name == "note":
        fields = {key: getattr(a, key) for key in STATE if getattr(a, key) is not None}
        if not fields or (a.replace_goal and not a.objective):
            raise ValueError("Supply a note field. Use --goal with --replace-goal.")
        result = v.note(project, fields, replace_goal=a.replace_goal)
        return ("Saved" if result["applied"] else "No changes") + f" · mem show {project}"
    if name == "show":
        return display.show(v.state(project))
    if name == "done":
        state = v.state(project)
        step = next((i for i in state["items"] if i["kind"] == "next_steps" and i["id"] == a.item), None)
        if not step:
            raise ValueError(f"Unknown next step. Run mem show {project} to find its ID.")
        print(step["text"], file=sys.stderr)
        confirm("Remove this next step?")
        v.finish(project, a.item, state["revision"])
        return f"Removed · mem show {project}"
    if name == "init":
        return dict(directory=str(root / "projects" / project), **v.init(project))
    if name == "get-state":
        return v.state(project)
    if name == "qualify":
        state = v.state(project)
        item = next((x for x in state["items"] if x["id"] == a.item), None)
        if not item:
            raise ValueError("Unknown item")
        print(item["text"], file=sys.stderr)
        confirm("Remove eligibility?" if a.remove else "Eligible for independent reviews?")
        return v.qualify(project, a.item, state["revision"], allow=not a.remove)
    if name in ("ingest-clip", "checkpoint"):
        if name == "ingest-clip":
            raw = clipboard()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                if raw.lstrip().startswith(("{", "[")):
                    raise ValueError("Invalid checkpoint JSON")
                data = dict(schema="memory.checkpoint/1", project_id=project,
                            base_revision=v.state(project)["revision"],
                            observations=[x.strip() for x in raw.splitlines() if x.strip()])
        else:
            if a.file == "-" and a.apply:
                raise ValueError("Review from a file to confirm interactively")
            raw = sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8-sig")
            data = json.loads(raw)
        result = v.checkpoint(project, data)
        if a.apply and result["diff"]:
            print(result["diff"], file=sys.stderr)
            confirm("Apply these changes?")
            return v.checkpoint(project, data, apply=True, expected_revision=result["revision"])
        return result
    if name == "handoff":
        if a.with_clip and (a.mode != "continue" or a.json):
            raise ValueError("--with-clip requires a normal plain-text handoff")
        view = v.preview(project, a.dest, a.mode, lang=a.lang)
        output = json.dumps(view["packet"], ensure_ascii=False, indent=2) if a.json else view["text"]
        if a.with_clip:
            output = with_clip(output, a.lang)
        if len(output) > a.max_chars:
            raise ValueError("Packet exceeds budget. Shorten the state or raise --max-chars.")
        print(f"Destination: {a.dest} | {a.mode} | {len(output)} chars", file=sys.stderr)
        if not a.preview:
            print(output, file=sys.stderr)
        if view["excluded"]:
            print("Excluded IDs:", *view["excluded"], file=sys.stderr)
        for warning in view["warnings"]:
            print("WARNING:", warning, file=sys.stderr)
        if a.preview:
            return output
        confirm("Release this exact preview locally?")
        if v.state(project)["revision"] != view["revision"]:
            raise ValueError("Project changed. Preview again.")
        entry = dict(packet_id=view["packet"]["packet_id"], dest=a.dest,
                     preview_hash=_hash(a.dest, view["packet"], output), status="approved",
                     digest=hashlib.sha256(output.strip().encode()).hexdigest())
        if a.copy:
            clipboard(output)
        elif a.out:
            with a.out.open("x", encoding="utf-8", newline="\n") as f:
                f.write(output)
        else:
            print(output, flush=True)
        try:
            with registry.open("a", encoding="utf-8") as f:
                print(json.dumps(entry), file=f)
        except OSError as e:
            raise ValueError("Output succeeded, but duplicate detection could not be recorded.") from e
        if a.copy or a.out:
            print("Copied to clipboard." if a.copy else f"Saved to {a.out}", file=sys.stderr)
        return None

    if name == "backfill":
        from .backfill import backfill_all
        default_home = Path(os.getenv("MEMORY_HOME", "~/.personal-memory")).expanduser().resolve()
        web_home = (root / "web") if (root != default_home and "MEMORY_WEB_HOME" not in os.environ) else None
        summary = backfill_all(web_home=web_home, coding_home=root / "coding", dry_run=a.dry_run)
        if a.json:
            return summary
        s = summary["stores"]
        cb = summary["coding_backfilled"]
        label = "Dry run" if summary["dry_run"] else "Backfill complete"
        return (
            f"{label}: {s['checked']} store(s) checked ({s['migrated']} migrated), "
            f"{summary['containers_resolved']} container(s) resolved, "
            f"{cb.get('imported', 0)} imported / {cb.get('updated', 0)} updated from local coding history, "
            f"{summary['unchanged_or_legacy']} legacy/unrecoverable conversation(s) untouched."
        )

    blind_bridge = name == "bridge" and a.blind
    hashes = set()
    if not blind_bridge and name in ("import", "bridge") and registry.exists():
        with registry.open(encoding="utf-8") as f:
            hashes = {json.loads(line)["digest"] for line in f}
    db = None if blind_bridge else Archive(root / "personal.db", copy_hashes=hashes)
    if name == "profile":
        from .shared import _identifier
        _identifier(project)
        if a.operation == "list":
            return db.list_profile(project)
        if a.operation == "forget":
            return db.forget_profile(project, a.name)
        value = input() if a.value == "-" else a.value
        return db.set_profile(project, a.name, value, a.when or [], a.days)
    if name == "watch":
        from .watch import Watcher, run
        return run(Watcher(db, project, a.binding, a.directory), a.interval, a.once)
    if name == "bridge":
        from .shared import SharedMemory, serve
        semantic = None
        if (a.embedding_model is None) != (a.min_similarity is None):
            raise ValueError("Use --embedding-model and --min-similarity together")
        if (a.reranker is None) != (a.min_relevance is None) or (a.reranker and not a.embedding_model):
            raise ValueError("Use --reranker and --min-relevance together with --embedding-model")
        if a.embedding_model and not a.blind:
            from .semantic import local_index
            semantic = local_index(a.embedding_model, a.min_similarity, a.reranker, a.min_relevance)
        if blind_bridge:
            # A blind reader never opens history. Explicit capture still needs
            # the archive and checks the outgoing registry in capture().
            class BlindBridge(SharedMemory):
                def capture(self, conversation_id, title, messages):
                    if self.archive is None:
                        self.archive = Archive(root / "personal.db")
                    return super().capture(conversation_id, title, messages)

            return serve(BlindBridge(None, project, a.binding, blind=True), sys.stdin, sys.stdout)
        return serve(SharedMemory(db, project, a.binding, read_sources=a.read_source,
                                  semantic=semantic), sys.stdin, sys.stdout)
    if name == "import":
        return db.import_file(a.file, project, binding=a.binding)
    if name == "search":
        result = db.search(**{k: val for k, val in vars(a).items() if k not in ("home", "action", "text")})
        return display.archive(result, a.query) if a.text else result
    if name == "expand":
        result = db.expand(a.id, radius=a.radius)
        return display.archive(result) if a.text else result
    if name == "export":
        from .export import export_zip
        return export_zip(a.out, home=root, project=a.project, include_originals=not a.no_originals, since=a.since)
    if name == "sync":
        from .export import export_zip
        from .sync import import_sync_bundle, sync_folder
        if a.sync_op == "export":
            return export_zip(a.out, home=root, include_originals=not a.no_originals, since=a.since)
        if a.sync_op == "import":
            return import_sync_bundle(a.file, home=root, apply=a.apply)
        return sync_folder(a.directory, home=root, include_originals=not a.no_originals)
    if name == "revoke":
        confirm("Revoke " + a.id + " from the local archive?")
        return db.revoke(a.id)


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        result = execute(parser().parse_args())
        if result is not None:
            print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, sqlite3.Error, EOFError, ImportError) as e:
        print(f"mem: {e}", file=sys.stderr)
        return 2
