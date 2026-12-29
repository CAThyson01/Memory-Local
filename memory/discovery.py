"""Explicit discovery of local coding histories, scoped to their original projects."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import exchange, history
from .coding_import import EmptyTranscriptError, local_project as _workspace

ERRORS = (ValueError, OSError, sqlite3.Error, AttributeError, TypeError, KeyError, RuntimeError)
_LAST_FRESH_SYNC = 0.0


def _projects(path, platform):
    projects = set()
    with path.open("rb") as stream:
        for line in stream:
            if not line.strip() or platform == "codex" and b"session_meta" not in line:
                continue
            row = json.loads(line)
            if platform == "codex":
                if row.get("type") != "session_meta":
                    continue
                row = row["payload"]
            elif row.get("type") not in ("user", "assistant") or row.get("isSidechain"):
                continue
            try:
                projects.add(_workspace(row.get("cwd")))
            except ERRORS:
                continue
    return sorted(projects)


def _metadata(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=2.0)
    db.execute("PRAGMA busy_timeout=2000")
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _antigravity(directory):
    with closing(_metadata(directory / "conversation_summaries.db")) as db:
        for sid, locations in db.execute("SELECT conversation_id,workspace_uris FROM conversation_summaries "
                                         "WHERE coalesce(parent_conversation_id,'')=''"):
            try:
                if not sid or Path(sid).name != sid or sid == "..":
                    continue
                uri, = json.loads(locations)
                url = urlsplit(uri)
                if url.scheme != "file" or url.netloc or url.query or url.fragment:
                    continue
                logs = directory / "brain" / sid / ".system_generated" / "logs"
                path = logs / "transcript_full.jsonl"
                if not path.exists():
                    path = logs / "transcript.jsonl"
                if path.is_file():
                    # url2pathname already decodes escapes. Only the Windows drive
                    # separator needs decoding first, never the rest of the path.
                    url_path = re.sub(r"^/([a-z])%3a/", r"/\1:/", url.path, flags=re.I) if os.name == "nt" else url.path
                    yield _workspace(url2pathname(url_path)), path
            except ERRORS:
                continue


def _opencode(path):
    with closing(_metadata(path)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        table = "session_v2" if {"session_v2", "session_message", "session_part"} <= tables else "session"
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        field = "directory" if "directory" in columns else "location"
        for value, in db.execute(f"SELECT DISTINCT {field} FROM {table} WHERE parent_id IS NULL"):
            try:
                yield _workspace(json.loads(value)["directory"] if field == "location" else value), path
            except ERRORS:
                continue


def discover():
    """List only configured sources. No archive writes, network calls or broad home scan."""
    home = Path.home()
    codex = Path(os.getenv("CODEX_HOME") or home / ".codex")
    claude = Path(os.getenv("CLAUDE_CONFIG_DIR") or home / ".claude")
    data = Path(os.getenv("XDG_DATA_HOME") or home / ".local/share")
    for platform, base, pattern in (
        ("codex", codex, "sessions/**/rollout-*.jsonl"),
        ("codex", codex, "archived_sessions/**/rollout-*.jsonl"),
        ("claude", claude, "projects/*/*.jsonl"),
    ):
        for path in base.glob(pattern):
            try:
                if path.resolve(strict=True) == path:
                    for work in _projects(path, platform):
                        yield platform, work, path
            except ERRORS:
                continue
    opencode_paths = [data / "opencode/opencode.db"]
    if os.name == "nt" and os.getenv("LOCALAPPDATA"):
        win_oc = Path(os.environ["LOCALAPPDATA"]) / "opencode/opencode.db"
        if win_oc not in opencode_paths:
            opencode_paths.append(win_oc)
    for platform, base, reader in (
        ("antigravity", home / ".gemini/antigravity-cli", _antigravity),
        ("antigravity", home / ".gemini/antigravity", _antigravity),
        *(("opencode", oc_path, _opencode) for oc_path in opencode_paths),
    ):
        try:
            seen = set()
            for work, path in reader(base):
                if (work, path) not in seen and path.resolve(strict=True) == path:
                    seen.add((work, path))
                    yield platform, work, path
        except ERRORS:
            continue


def local_history_breakdown(selected=None):
    """Preview all four clients or apply selected items with per-project counts."""
    keys = ("conversations", "imported", "updated", "skipped", "unchanged", "originals", "omitted")
    totals = dict.fromkeys(keys, 0)
    plan = []
    by_group = {}
    errors = 0
    apply = selected is not None
    for platform, work, path in (selected if apply else discover()):
        try:
            if apply and platform in ("codex", "claude") and work not in _projects(path, platform):
                raise ValueError("Project changed")
            counts = history.run(platform, [path], work, apply=apply, respect_pauses=True)
        except ERRORS as exc:
            if isinstance(exc.__cause__, EmptyTranscriptError):
                continue
            errors += 1
            continue
        for key in keys:
            totals[key] += counts.get(key, 0)
        if counts["imported"] or counts.get("updated") or counts.get("originals"):
            plan.append((platform, work, path))
            bucket = by_group.setdefault((platform, work), dict.fromkeys(keys, 0))
            for key in keys:
                bucket[key] += counts.get(key, 0)
    return totals, plan, errors, by_group


def local_history(selected=None):
    """Preview all four clients or apply only the files and projects in that preview."""
    totals, plan, errors, _ = local_history_breakdown(selected)
    totals.pop("updated", None)
    return totals, plan, errors


def sync_authorized_history(platforms=None):
    """Recheck every capture-enabled source, including previously unchanged files."""
    return _sync_files(platforms, force=True)


def _watermark_path():
    return exchange.home() / "coding" / ".sync-watermarks.json"


def _load_watermarks():
    path = _watermark_path()
    try:
        if path.is_file():
            data = json.loads(path.read_bytes())
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def _save_watermarks(marks):
    path = _watermark_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        raw = json.dumps(marks, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as stage:
            stage.write(raw)
            tmp = Path(stage.name)
        try:
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        pass


def auto_sync_enabled():
    """Run transparent background fresh-sync for real user homes (and opt-in tests)."""
    return "MEMORY_HOME" not in os.environ or os.environ.get("MEMORY_AUTO_SYNC") == "1"


def _raw_sources(allowed=None):
    """Enumerate transcript files via fast metadata/glob without reading JSONL bodies."""
    home = Path.home()
    codex = Path(os.getenv("CODEX_HOME") or home / ".codex")
    claude = Path(os.getenv("CLAUDE_CONFIG_DIR") or home / ".claude")
    data = Path(os.getenv("XDG_DATA_HOME") or home / ".local/share")
    for platform, base, pattern in (
        ("codex", codex, "sessions/**/rollout-*.jsonl"),
        ("codex", codex, "archived_sessions/**/rollout-*.jsonl"),
        ("claude", claude, "projects/*/*.jsonl"),
    ):
        if allowed is not None and platform not in allowed:
            continue
        if not base.is_dir():
            continue
        for path in base.glob(pattern):
            try:
                if path.resolve(strict=True) == path:
                    yield platform, None, path
            except ERRORS:
                continue
    if allowed is None or "antigravity" in allowed:
        seen = set()
        for base in (home / ".gemini/antigravity-cli", home / ".gemini/antigravity"):
            try:
                for work, path in _antigravity(base):
                    if (work, path) not in seen and path.resolve(strict=True) == path:
                        seen.add((work, path))
                        yield "antigravity", work, path
            except ERRORS:
                continue
    if allowed is None or "opencode" in allowed:
        opencode_paths = [data / "opencode/opencode.db"]
        if os.name == "nt" and os.getenv("LOCALAPPDATA"):
            win_oc = Path(os.environ["LOCALAPPDATA"]) / "opencode/opencode.db"
            if win_oc not in opencode_paths:
                opencode_paths.append(win_oc)
        for oc_path in opencode_paths:
            try:
                if oc_path.is_file() and oc_path.resolve(strict=True) == oc_path:
                    yield "opencode", None, oc_path
            except ERRORS:
                continue


def _capture_scopes(platforms):
    """Invalidate completed reads when global or per-project capture grants change."""
    base = exchange.home() / "coding"
    allowed = set(platforms) if platforms is not None else set(history.FILES)
    grants = {name: [] for name in allowed}
    enabled = set()
    for pattern in ("grant-*.json", "*/grant-*.json"):
        for path in base.glob(pattern):
            name = path.stem.removeprefix("grant-")
            if name not in grants:
                continue
            try:
                raw = path.read_bytes()
                data = json.loads(raw)
                if (isinstance(data, dict) and not data.get("disabled")
                        and data.get("auto") is True and data.get("capture") is True):
                    enabled.add(name)
            except (ValueError, OSError):
                raw = b"unavailable"
            grants[name].append((path.parent.name, sha256(raw).hexdigest()))
    return {name: sha256(f"v3:{json.dumps(sorted(grants[name]))}".encode()).hexdigest() for name in enabled}


def _signature(platform, path, scope):
    stat = path.stat()
    signature = [scope, stat.st_mtime_ns, stat.st_size]
    if platform == "opencode":
        # SQLite's main file can remain untouched throughout a long session.
        try:
            wal = path.with_name(path.name + "-wal").stat()
            signature.extend((wal.st_mtime_ns, wal.st_size))
        except FileNotFoundError:
            pass
    return signature


def _sync_files(platforms, *, workspace=None, budget_seconds=None, force=False, apply=True):
    deadline = time.monotonic() + budget_seconds if budget_seconds else None
    scopes = _capture_scopes(platforms)
    target_ws = exchange.workspace_root(Path(workspace).expanduser().resolve()) if workspace else None
    marks = _load_watermarks()
    keys = ("conversations", "imported", "updated", "skipped", "unchanged", "originals", "omitted")
    counts = dict.fromkeys(keys, 0)
    counts.update(checked=0, synced=0, skipped_unchanged=0, errors=0, throttled=False)
    candidates = []
    for platform, work, path in _raw_sources(scopes):
        try:
            sig = _signature(platform, path, scopes[platform])
        except OSError:
            counts["errors"] += 1
            continue
        counts["checked"] += 1
        key = f"file|{platform}|{os.path.normcase(str(path))}"
        if work is not None:
            sig.append(os.path.normcase(str(work)))
        if not force and marks.get(key) == sig:
            counts["skipped_unchanged"] += 1
            continue
        prefer = work is not None and target_ws is not None and exchange.same_path(work, target_ws)
        candidates.append((not prefer, -sig[1], platform, work, path, key, sig))

    touched = set()
    changed = False
    for _, _, platform, work, path, key, sig in sorted(candidates, key=lambda item: item[:2]):
        if deadline and time.monotonic() >= deadline and counts["synced"]:
            break
        try:
            if work is not None:
                works = [work]
            elif platform == "opencode":
                works = sorted({w for w, _ in _opencode(path)})
            else:
                works = _projects(path, platform)
            if target_ws and len(works) > 1:
                works.sort(key=lambda w: not exchange.same_path(w, target_ws))
        except ERRORS:
            counts["errors"] += 1
            continue
        # A shared JSONL or SQLite file can span many projects. Persist only
        # successful work, so a timeout or a busy database cannot lose a project.
        prior = marks.get(key)
        done = set()
        if not force and isinstance(prior, dict) and prior.get("sig") == sig:
            done = {v for v in prior.get("done", []) if isinstance(v, str)}
        complete = True
        for w in works:
            if deadline and time.monotonic() >= deadline and counts["synced"]:
                complete = False
                break
            try:
                root = history.folder(w)
                if root.name in done:
                    continue
                if platform not in exchange.allowed_clients(root):
                    continue
                if exchange.permission(root, platform).get("capture") is not True:
                    continue
                row = history.run(platform, [path], w, apply=apply, require_capture=True)
            except ERRORS as exc:
                if isinstance(exc.__cause__, EmptyTranscriptError):
                    done.add(root.name)
                    continue
                counts["errors"] += 1
                complete = False
                continue
            for k in keys:
                counts[k] += row.get(k, 0)
            counts["synced"] += 1
            done.add(root.name)
            if row["imported"] or row["updated"] or row["originals"]:
                touched.add((platform, root.name))
        if complete or done:
            # Store the signature from BEFORE reading. A concurrent append is
            # intentionally picked up by the next pass.
            marks[key] = sig if complete else dict(sig=sig, done=sorted(done))
            changed = True
    if apply and changed:
        _save_watermarks(marks)
    counts["projects"] = len(touched)
    return counts


def sync_fresh_history(*, workspace=None, platforms=None, budget_seconds=None, min_interval=0.0):
    """Catch up modified transcripts, with a best-effort budget between projects."""
    global _LAST_FRESH_SYNC
    now = time.monotonic()
    if min_interval and _LAST_FRESH_SYNC and (now - _LAST_FRESH_SYNC) < min_interval:
        return dict(checked=0, synced=0, imported=0, updated=0, skipped_unchanged=0, throttled=True)
    _LAST_FRESH_SYNC = now
    return _sync_files(platforms, workspace=workspace, budget_seconds=budget_seconds)
