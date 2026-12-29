"""Read through active local grants. No replicas or network service."""
from contextlib import closing
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
import time

from .archive import (
    _SELECT,
    _SELECT_META,
    _STRUCTURAL_FIELDS,
    _VISIBLE,
    _has_meta_schema,
    _has_table,
    _key,
    _normalize,
    _original_position,
    _parse_features,
    _public,
    _timestamp,
)
from .mcp import ExistingArchive
from .shared import SharedMemory, _tokens, correction_parts, local_correction

CHAT = "adapter:coding-chat"
NOTES = "adapter:handoff"
GROUP = re.compile("[a-z0-9_-]{1,48}")
CLIENT_ID = re.compile("[a-z][a-z0-9_-]{0,47}")
PROJECT_PAUSES = "project-pauses.json"
IDENTIFIER = re.compile(r"(?<![a-z0-9_-])[a-z][a-z0-9]*(?:[_-][a-z0-9]+)+(?![a-z0-9_-])", re.I)
_STUB_TITLE = re.compile(r"^(?:codex|claude|antigravity|opencode|chatgpt|gemini)(?:\s+[0-9a-f-]{8,})?$", re.I)
_SELECT_WITH_FILE = """
SELECT m.id, m.body AS text, m.role, m.ts, m.node, m.parent, m.revision,m.pos<0 AS local_note,
       c.external_id AS conversation_id, c.title, c.source, c.project, i.filename
FROM messages m JOIN conversations c ON c.cid=m.cid JOIN imports i ON i.id=m.batch
"""
_SELECT_WITH_FILE_META = """
SELECT m.id, m.body AS text, m.role, m.ts, m.node, m.parent, m.revision,m.pos<0 AS local_note,
       c.external_id AS conversation_id, c.title, c.source, c.project, i.filename,
       cm.container_id, cm.container_name, cm.container_type, cm.workspace_path,
       cm.branch, cm.model, cm.source_url, cm.features
FROM messages m JOIN conversations c ON c.cid=m.cid JOIN imports i ON i.id=m.batch
LEFT JOIN conversation_meta cm ON cm.cid=c.cid
"""


def _normalize_filters(container=None, workspace=None, feature=None, branch=None, model=None):
    c_val = container.strip() if isinstance(container, str) and container.strip() else None
    w_val = workspace.strip() if isinstance(workspace, str) and workspace.strip() else None
    f_val = (feature.strip().lower().replace("-", "_").replace(" ", "_")
             if isinstance(feature, str) and feature.strip() else None)
    b_val = branch.strip() if isinstance(branch, str) and branch.strip() else None
    m_val = model.strip() if isinstance(model, str) and model.strip() else None
    return c_val, w_val, f_val, b_val, m_val


def _store_matches_workspace(ws_name, store_id, w_val):
    return bool(w_val and ws_name and store_id != "web" and w_val.casefold() in ws_name.casefold())


def _append_meta_filters(where, args, *, container=None, workspace=None, feature=None, branch=None, model=None):
    if container:
        where.append("(cm.container_id=? OR instr(lower(coalesce(cm.container_name,'')),lower(?))>0)")
        args.extend((container, container))
    if workspace:
        w_norm = workspace.replace("\\", "/")
        where.append("(instr(replace(lower(coalesce(cm.workspace_path,'')),char(92),'/'),lower(?))>0 "
                     "OR instr(lower(coalesce(cm.container_name,'')),lower(?))>0)")
        args.extend((w_norm, workspace))
    if feature:
        where.append("instr(coalesce(cm.features,''),?)>0")
        args.append(f",{feature},")
    if branch:
        where.append("(lower(coalesce(cm.branch,''))=lower(?) OR instr(lower(coalesce(cm.branch,'')),lower(?))>0)")
        args.extend((branch, branch))
    if model:
        where.append("instr(lower(coalesce(cm.model,'')),lower(?))>0")
        args.append(model)


def _attach_conv_meta(target, source_obj):
    if not source_obj:
        return
    keys = source_obj.keys()
    for field in _STRUCTURAL_FIELDS:
        if field in keys and source_obj[field]:
            target[field] = source_obj[field]
    if "parent_external_id" in keys and source_obj["parent_external_id"]:
        target["parent_external_id"] = source_obj["parent_external_id"]
    if "features" in keys:
        parsed = _parse_features(source_obj["features"])
        if parsed:
            target["features"] = parsed


def chat_source(client):
    return f"{CHAT}:{client}"


def source_client(source, filename="", title=""):
    if source and source.startswith(CHAT + ":"):
        return source[len(CHAT) + 1:]
    if source == CHAT:
        if filename == CHAT:
            return (title or "").partition(" ")[0]
        if (filename or "").startswith("history:"):
            return filename.removeprefix("history:")
    return ""


def source_platform(source, filename="", title=""):
    if not source:
        return ""
    if source.startswith("web:"):
        parts = source.split(":")
        return parts[1] if len(parts) >= 2 else ""
    if source == NOTES:
        return "handoff"
    client = source_client(source, filename, title)
    if client:
        return client
    if source in ("chatgpt", "gemini") or source.startswith(("chatgpt:", "gemini:")):
        return source.split(":", 1)[0]
    return source


def workspace_label(root):
    label_file = Path(root) / "workspace-name"
    try:
        if label_file.is_file():
            text = " ".join(label_file.read_text(encoding="utf8").split()).strip()
            if text:
                return text[:80]
    except OSError:
        pass
    return None


def readable_title(raw_title, first_user, platform=""):
    title = (raw_title or "").strip()
    if title and not _STUB_TITLE.fullmatch(title):
        return title
    if first_user:
        line = " ".join(first_user.split()).strip()
        if line:
            return line if len(line) <= 60 else line[:59] + "…"
    return title or platform


def allowed_clients(root):
    """Return every client with active automatic memory permission in this workspace."""
    try:
        if "capture_paused_us" in project_pauses(root):
            return set()
    except (ValueError, OSError):
        return set()
    files = {p.name: p for p in root.parent.glob("grant-*.json")}
    files.update({p.name: p for p in root.glob("grant-*.json")})
    allowed = set()
    for filename, path in files.items():
        name = filename.removeprefix("grant-").removesuffix(".json")
        if not CLIENT_ID.fullmatch(name):
            continue
        try:
            data = json.loads(path.read_bytes())
            if isinstance(data, dict) and not data.get("disabled") and data.get("auto"):
                allowed.add(name)
        except (OSError, ValueError, AttributeError):
            continue
    return allowed


def coding_sources(root, *, include_notes=True):
    sources = [NOTES] if include_notes else []
    sources.extend(chat_source(name) for name in sorted(allowed_clients(root)))
    return sources


def legacy_message_allowed(db, message_id, allowed):
    row = db.execute("""SELECT c.source,i.filename,c.title FROM messages m
        JOIN conversations c ON c.cid=m.cid JOIN imports i ON i.id=m.batch
        WHERE m.id=?""", (message_id,)).fetchone()
    return bool(row and source_client(row[0], row[1], row[2]) in allowed)


def identifiers(text):
    return {word.lower() for word in IDENTIFIER.findall(text) if any(c.isdigit() for c in word)}


def home():
    return Path(os.getenv("MEMORY_HOME", "~/.personal-memory")).expanduser().resolve()


def workspace_root(directory):
    return next((p for p in (directory, *directory.parents) if (p / ".git").exists()), directory)


def group(root):
    path = root / "sharing-group"
    value = path.read_text("utf8").strip() if path.exists() else "default"
    return value if GROUP.fullmatch(value) else "private"


def _replace_text(path, value):
    stage = NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(stage.name)
    try:
        with stage:
            stage.write(value.encode("utf8"))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def resume_group(root):
    """Restore only a known sharing group. Damaged settings stay isolated."""
    try:
        current = (root / "sharing-group").read_text("utf8").strip()
        if current != "private":
            return current if GROUP.fullmatch(current) else "private"
        previous = (root / "sharing-group.previous").read_text("utf8").strip()
        return previous if GROUP.fullmatch(previous) else "private"
    except FileNotFoundError:
        return "default"
    except (OSError, ValueError):
        return "private"


def set_web_group(root, name):
    if not isinstance(name, str) or not GROUP.fullmatch(name):
        raise ValueError("Invalid sharing group")
    if name == "private":
        current = group(root)
        if current != "private":
            _replace_text(root / "sharing-group.previous", current)
    _replace_text(root / "sharing-group", name)


def _capture_windows(old, paused):
    start = old.get("capture_paused_us")
    gaps = old.get("capture_gaps_us", [])
    now = time.time_ns() // 1000
    data = {}
    if paused:
        # Logs can round timestamps down to whole seconds.
        data["capture_paused_us"] = start if start is not None else now - now % 1_000_000
    elif start is not None:
        gaps = [*gaps, [min(start, now), max(start, now)]]
    if gaps:
        data["capture_gaps_us"] = gaps
    return data


def project_pauses(root):
    """A pause never creates, edits or removes the project's client grants."""
    path = root / PROJECT_PAUSES
    if path.is_symlink():
        raise ValueError("Linked project settings")
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if (not isinstance(data, dict) or not data or set(data) - {"capture_paused_us", "capture_gaps_us"}
            or type(data.get("capture_paused_us", 0)) is not int
            or not isinstance(data.get("capture_gaps_us", []), list)
            or any(not isinstance(gap, list) or len(gap) != 2 or any(type(t) is not int for t in gap)
                   or not 0 <= gap[0] <= gap[1] for gap in data.get("capture_gaps_us", []))):
        raise ValueError("Invalid project settings")
    return data


def set_project_pause(root, paused):
    old = project_pauses(root)
    if paused != ("capture_paused_us" in old):
        _replace_text(root / PROJECT_PAUSES, json.dumps(_capture_windows(old, paused)))


def write_grant(path, policy, *, keep_settings=False):
    """Keep capture pauses across renewals, including an inherited project grant."""
    previous = path
    if not path.exists() and re.fullmatch("[a-f0-9]{64}", path.parent.name):
        previous = path.parent.parent / path.name
    try:
        if previous.is_symlink():
            raise ValueError("Linked client grant")
        old = json.loads(previous.read_bytes())
        if not isinstance(old, dict):
            raise ValueError("Invalid grant")
    except FileNotFoundError:
        old = {}
    except ValueError:
        old = {"disabled": True}
    data = dict(old, **policy) if keep_settings and previous == path else dict(policy)
    data.pop("capture_paused_us", None)
    data.pop("capture_gaps_us", None)
    # Old disabled grants did not record when capture stopped.
    if old and (old.get("disabled") or not old.get("auto") or not old.get("capture")):
        old.setdefault("capture_paused_us", 0)
    data.update(_capture_windows(old, data.get("disabled") or not data.get("auto") or not data.get("capture")))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _replace_text(path, json.dumps(data))


def permission(root, name):
    """Local overrides, including an explicit disconnect, win over user defaults."""
    pauses = project_pauses(root)
    if "capture_paused_us" in pauses:
        raise ValueError("Paused workspace")
    file = "grant-" + name + ".json"
    path = root / file
    if not path.exists():
        path = root.parent / file
    data = json.loads(path.read_bytes())
    if not data or data.get("disabled"):
        if path.parent != root:
            raise PermissionError("Disabled global grant")
        raise ValueError("Disabled workspace")
    gaps = pauses.get("capture_gaps_us")
    if gaps:
        data["capture_gaps_us"] = [*data.get("capture_gaps_us", []), *gaps]
        # A pending turn from before the pause must not complete on resume.
        if data.get("revision"):
            data["revision"] = _key(data["revision"], str(gaps[-1][1]))
    return data


def projects(scope):
    if scope == "private":
        return
    for root in (home() / "coding").glob("*"):
        try:
            if (not re.fullmatch("[0-9a-f]{64}", root.name) or root.resolve() != root
                    or group(root) != scope or not (root / "personal.db").is_file()):
                continue
            if allowed_clients(root):
                yield root
        except (OSError, ValueError, AttributeError):
            continue


def web_root():
    if os.getenv("MEMORY_WEB_HOME"):
        return Path(os.environ["MEMORY_WEB_HOME"]).expanduser().resolve()
    if os.name == "nt" and "MEMORY_HOME" not in os.environ:
        import winreg
        for key in (
            r"Software\Google\Chrome\NativeMessagingHosts\org.memory.archive",
            r"Software\Microsoft\Edge\NativeMessagingHosts\org.memory.archive",
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as entry:
                    return Path(winreg.QueryValueEx(entry, "")[0]).resolve().parent
            except OSError:
                continue
    return home() / "web"


def same_path(left, right):
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(Path(right).resolve()))


def web_sources(folder, scope):
    if scope == "private" or not same_path(folder, web_root()) or group(folder) != scope:
        return
    try:
        policy = json.loads((folder / "permit.json").read_bytes())
        if (policy["mode"] != "web-archive" or policy.get("continuous") is not True
                or policy.get("manage") is not True
                or os.path.normcase(str(Path(policy["database"]).resolve()))
                != os.path.normcase(str((folder / "personal.db").resolve()))):
            return
        account = policy["account"]
        digest = policy.get("gemini_digest")
        if digest and re.fullmatch("[0-9a-f]{64}", digest):
            yield policy["project"], "web:gemini:" + account + ":" + _key("gemini", digest)
        pin = (folder / "chatgpt.sha256").read_text("ascii")
        if re.fullmatch("scope:[0-9a-f]{64}", pin):
            yield policy["project"], "web:chatgpt:" + account + ":" + _key("chatgpt", pin)
    except (KeyError, TypeError, ValueError, OSError):
        return


def authorized_stores(scope, local=None):
    """Yield (store_id, db_path, project, sources, allowed_legacy, workspace_name)."""
    if local and (local / "personal.db").is_file():
        sources = coding_sources(local, include_notes=True)
        if sources:
            yield ("local", local / "personal.db", "coding", sources,
                   allowed_clients(local), workspace_label(local))
    if scope == "private":
        return
    web = web_root()
    grouped_web = {}
    for project, src in web_sources(web, scope):
        grouped_web.setdefault(project, []).append(src)
    for project, srcs in grouped_web.items():
        db_path = web / "personal.db"
        if db_path.is_file():
            yield ("web", db_path, project, srcs, None, "web")
    for root in projects(scope):
        if local and same_path(root, local):
            continue
        sources = coding_sources(root, include_notes=True)
        if sources:
            yield (root.name, root / "personal.db", "coding", sources,
                   allowed_clients(root), workspace_label(root))


def _models_dir():
    env = os.getenv("MEMORY_MODELS")
    if env:
        candidate = Path(env).expanduser().resolve()
        if (candidate / "embedding/encoder.onnx").is_file() and (candidate / "relevance/reranker.onnx").is_file():
            return candidate
    web = web_root()
    try:
        policy = json.loads((web / "permit.json").read_bytes())
        if "models" in policy:
            candidate = Path(policy["models"]).expanduser().resolve()
            if (candidate / "embedding/encoder.onnx").is_file() and (candidate / "relevance/reranker.onnx").is_file():
                return candidate
    except (OSError, ValueError, TypeError):
        pass
    return None


@lru_cache(maxsize=1)
def _optional_semantic_models(root_str):
    from .semantic import local_encoder, local_reranker
    root = Path(root_str)
    return local_encoder(root / "embedding/encoder.onnx"), local_reranker(root / "relevance/reranker.onnx")


def _semantic_index(models):
    from .semantic import SemanticIndex
    encoder, reranker = _optional_semantic_models(str(models))
    return SemanticIndex(encoder, 0.50, capacity=8192, scan_seconds=0.75,
                         reranker=reranker, min_relevance=-4.3, min_residual=-2.5)


def _scoped_id(store_id, raw_id):
    return raw_id if store_id == "local" else f"{store_id}:{raw_id}"


def _split_scoped_id(value):
    if isinstance(value, str) and ":" in value:
        prefix, _, rest = value.partition(":")
        if prefix == "web" or re.fullmatch("[0-9a-f]{64}", prefix):
            return prefix, rest
    return None, value


def _fuzzy_score(query, text):
    """Lightweight offline fuzzy score combining bigrams, words, and typo similarity."""
    q_norm = _normalize(query.strip())
    t_norm = _normalize(text)
    if not q_norm or not t_norm:
        return 0.0, 0
    if q_norm in t_norm:
        return 1.0, t_norm.find(q_norm)
    q_tokens = _tokens(q_norm)
    if not q_tokens:
        q_tokens = [c for c in q_norm if not c.isspace()]
    if not q_tokens:
        return 0.0, 0
    t_words = re.findall(r"[a-z0-9_][a-z0-9_+./-]*", t_norm)
    matched = 0.0
    first_pos = len(t_norm)
    for tok in q_tokens:
        pos = t_norm.find(tok)
        if pos >= 0:
            matched += 1.0
            first_pos = min(first_pos, pos)
            continue
        if len(tok) >= 4 and tok.isascii() and t_words:
            best = max((SequenceMatcher(None, tok, w).ratio() for w in t_words
                        if abs(len(w) - len(tok)) <= 2), default=0.0)
            if best >= 0.78:
                matched += best * 0.85
                for w in t_words:
                    if abs(len(w) - len(tok)) <= 2 and SequenceMatcher(None, tok, w).ratio() >= 0.78:
                        p = t_norm.find(w)
                        if p >= 0:
                            first_pos = min(first_pos, p)
                        break
    # Also score single-character overlap for short Chinese phrases when bigrams miss.
    ratio = matched / len(q_tokens)
    if ratio < 0.35:
        han = [c for c in q_norm if "\u4e00" <= c <= "\u9fff"]
        if len(han) >= 2:
            hits = [t_norm.find(c) for c in han]
            present = [p for p in hits if p >= 0]
            if len(present) / len(han) >= 0.75:
                ratio = max(ratio, 0.45 * (len(present) / len(han)))
                first_pos = min(first_pos, min(present))
    return ratio, (0 if first_pos == len(t_norm) else first_pos)


def _format_excerpt(text, pos, width=400):
    orig = _original_position(text, _normalize(text), pos)
    offset = max(0, orig - 100)
    snippet = text[offset:offset + width]
    return snippet, offset, len(text), len(text) > len(snippet)


def _platform_matches(platform_filter, source, filename, title):
    if not platform_filter:
        return True
    return source_platform(source, filename, title) == platform_filter


def unified_search(scope, local=None, *, query="", mode="auto", platform=None,
                   source=None, role=None, after=None, before=None, limit=8,
                   container=None, workspace=None, feature=None, branch=None, model=None):
    """Multi-mode search across local + same-group coding + bound web archives."""
    if mode not in ("auto", "keyword", "fuzzy", "semantic"):
        raise ValueError("Unsupported search mode")
    if not 1 <= limit <= 20:
        raise ValueError("Limit must be 1..20")
    after_ts = _timestamp(after) if after is not None else None
    before_ts = _timestamp(before) if before is not None else None
    if after_ts is not None and before_ts is not None and after_ts >= before_ts:
        raise ValueError("Empty date range")
    source_val = source.strip() if isinstance(source, str) and source.strip() else None
    c_val, w_val, f_val, b_val, m_val = _normalize_filters(
        container=container, workspace=workspace, feature=feature, branch=branch, model=model,
    )

    stores = []
    for store_id, db_path, project, sources, allowed_legacy, ws_name in authorized_stores(scope, local):
        read_sources = [*sources, CHAT] if allowed_legacy else list(sources)
        if source_val:
            if source_val not in read_sources:
                continue
            read_sources = [source_val]
        stores.append((store_id, db_path, project, read_sources, allowed_legacy, ws_name))
    seen = {}
    hits = []
    semantic_status = None

    def add_hit(store_id, row, snippet, offset, length, truncated, score, match_mode, ws_name, plat):
        key = (store_id, row["id"])
        if key in seen:
            return
        seen[key] = True
        item = _public(row)
        item.update(
            id=_scoped_id(store_id, row["id"]),
            conversation_id=_scoped_id(store_id, row["conversation_id"]),
            platform=plat,
            text=snippet,
            offset=offset,
            length=length,
            truncated=truncated,
            match_mode=match_mode,
            score=round(float(score), 4),
        )
        if ws_name and store_id != "web":
            item["workspace"] = ws_name
        hits.append(item)

    # 1) Keyword / exact / time-filter search via Archive.search (fast indexed path)
    if mode in ("auto", "keyword") or not query.strip():
        for store_id, db_path, project, read_sources, allowed_legacy, ws_name in stores:
            ws_matched = _store_matches_workspace(ws_name, store_id, w_val)
            try:
                archive = ExistingArchive(db_path)
                res = archive.search(
                    query=query, project=project, after=after, before=before,
                    limit=min(limit * 2, 50), role=role, source=source_val,
                    allowed_sources=read_sources,
                    container=c_val, workspace=None if ws_matched else w_val,
                    feature=f_val, branch=b_val, model=m_val,
                )
                if not res["hits"]:
                    continue
                with closing(archive._connect()) as db:
                    for h in res["hits"]:
                        if source_val and h["source"] != source_val:
                            continue
                        fname = ""
                        if h["source"] == CHAT:
                            if allowed_legacy is None or not legacy_message_allowed(db, h["id"], allowed_legacy):
                                continue
                            meta = db.execute("SELECT i.filename FROM messages m JOIN imports i ON i.id=m.batch WHERE m.id=?", (h["id"],)).fetchone()
                            fname = meta[0] if meta else ""
                        plat = source_platform(h["source"], fname, h.get("title", ""))
                        if not _platform_matches(platform, h["source"], fname, h.get("title", "")):
                            continue
                        norm = _normalize(h["text"])
                        needle = _normalize(query.strip())
                        pos = max(0, norm.find(needle)) if needle else 0
                        snippet, offset, length, truncated = _format_excerpt(h["text"], pos)
                        # Store row dict compatible with _public by converting timestamp back via raw ts
                        ts_val = _timestamp(h["timestamp"]) if h["timestamp"] else -1
                        raw = dict(h, ts=ts_val)
                        raw.pop("timestamp", None)
                        add_hit(store_id, raw, snippet, offset, length, truncated,
                                1.0 - min(0.5, abs(float(h.get("score") or 0.0)) * 0.01),
                                "keyword", ws_name, plat)
            except (OSError, ValueError, sqlite3.Error):
                continue

    # 2) Fuzzy search across authorized stores when requested or when auto has room
    q_clean = query.strip()
    if q_clean and (mode == "fuzzy" or (mode == "auto" and len(hits) < limit)):
        fuzzy_candidates = []
        for store_id, db_path, project, read_sources, allowed_legacy, ws_name in stores:
            slots = ",".join("?" for _ in read_sources)
            ws_matched = _store_matches_workspace(ws_name, store_id, w_val)
            eff_ws = None if ws_matched else w_val
            need_meta_filter = any((c_val, eff_ws, f_val, b_val, m_val))
            where = ["c.project=?", f"c.source IN ({slots})", _VISIBLE]
            args = [project, *read_sources]
            if role:
                where.append("m.role=?")
                args.append(role)
            if after_ts is not None:
                where.append("m.ts>=?")
                args.append(after_ts)
            if before_ts is not None:
                where.append("m.ts<?")
                args.append(before_ts)
            if after_ts is not None or before_ts is not None:
                where.append("m.ts<>-1")
            try:
                archive = ExistingArchive(db_path)
                with closing(archive._connect()) as db:
                    has_meta = _has_meta_schema(db)
                    if not has_meta and need_meta_filter:
                        continue
                    if has_meta:
                        _append_meta_filters(
                            where, args, container=c_val, workspace=eff_ws,
                            feature=f_val, branch=b_val, model=m_val,
                        )
                    select_sql = _SELECT_WITH_FILE_META if has_meta else _SELECT_WITH_FILE
                    rows = db.execute(
                        select_sql + " WHERE " + " AND ".join(where) +
                        " ORDER BY m.ts DESC, m.rowid DESC LIMIT 2000",
                        args,
                    ).fetchall()
                for row in rows:
                    if (store_id, row["id"]) in seen:
                        continue
                    if source_val and row["source"] != source_val:
                        continue
                    if row["source"] == CHAT and (allowed_legacy is None or
                                                  source_client(CHAT, row["filename"], row["title"]) not in allowed_legacy):
                        continue
                    plat = source_platform(row["source"], row["filename"], row["title"])
                    if not _platform_matches(platform, row["source"], row["filename"], row["title"]):
                        continue
                    score, pos = _fuzzy_score(q_clean, row["text"])
                    if score < 0.45:
                        meta_parts = [row["title"] or ""]
                        if has_meta:
                            for k in ("container_name", "container_id", "workspace_path", "branch", "model"):
                                if row[k]:
                                    meta_parts.append(row[k])
                        if ws_name and store_id != "web":
                            meta_parts.append(ws_name)
                        meta_score, _ = _fuzzy_score(q_clean, " ".join(meta_parts))
                        if meta_score >= 0.45:
                            score, pos = meta_score * 0.95, 0
                    if score >= 0.45:
                        fuzzy_candidates.append((score, pos, store_id, row, ws_name, plat))
            except (OSError, ValueError, sqlite3.Error):
                continue
        fuzzy_candidates.sort(key=lambda x: (-x[0], -(x[3]["ts"] or -1)))
        for score, pos, store_id, row, ws_name, plat in fuzzy_candidates[:limit]:
            snippet, offset, length, truncated = _format_excerpt(row["text"], pos)
            clean_row = {k: row[k] for k in row.keys() if k != "filename"}
            add_hit(store_id, clean_row, snippet, offset, length, truncated, score, "fuzzy", ws_name, plat)

    # 3) On-demand local ONNX semantic search (explicit semantic mode, or auto when nothing matched)
    if q_clean and (mode == "semantic" or (mode == "auto" and not hits)):
        models = _models_dir()
        if models is None:
            semantic_status = "unavailable"
        else:
            try:
                index = _semantic_index(models)
                sem_candidates = []
                for store_id, db_path, project, read_sources, allowed_legacy, ws_name in stores:
                    slots = ",".join("?" for _ in read_sources)
                    ws_matched = _store_matches_workspace(ws_name, store_id, w_val)
                    eff_ws = None if ws_matched else w_val
                    need_meta_filter = any((c_val, eff_ws, f_val, b_val, m_val))
                    where = ["c.project=?", f"c.source IN ({slots})", _VISIBLE]
                    args = [project, *read_sources]
                    if role:
                        where.append("m.role=?")
                        args.append(role)
                    if after_ts is not None:
                        where.append("m.ts>=?")
                        args.append(after_ts)
                    if before_ts is not None:
                        where.append("m.ts<?")
                        args.append(before_ts)
                    if after_ts is not None or before_ts is not None:
                        where.append("m.ts<>-1")
                    archive = ExistingArchive(db_path)
                    with closing(archive._connect()) as db:
                        has_meta = _has_meta_schema(db)
                        if not has_meta and need_meta_filter:
                            continue
                        if has_meta:
                            _append_meta_filters(
                                where, args, container=c_val, workspace=eff_ws,
                                feature=f_val, branch=b_val, model=m_val,
                            )
                        select_sql = _SELECT_META if has_meta else _SELECT
                        rows = db.execute(
                            select_sql + " WHERE " + " AND ".join(where) + " ORDER BY m.rowid",
                            args,
                        )
                        status, ranked = index.rank(q_clean, rows)
                        rows.close()
                        semantic_status = status
                        refined = index.refine(q_clean, ranked)
                        for h in refined:
                            if source_val and h["source"] != source_val:
                                continue
                            if h["source"] == CHAT and (allowed_legacy is None or
                                                        not legacy_message_allowed(db, h["id"], allowed_legacy)):
                                continue
                            plat = source_platform(h["source"], "", h.get("title", ""))
                            if not _platform_matches(platform, h["source"], "", h.get("title", "")):
                                continue
                            sem_candidates.append((h.get("relevance", h.get("similarity", 0.0)),
                                                   store_id, h, ws_name, plat))
                sem_candidates.sort(key=lambda x: -x[0])
                for score, store_id, h, ws_name, plat in sem_candidates[:limit]:
                    ts_val = _timestamp(h["timestamp"]) if h.get("timestamp") else -1
                    raw = {k: h[k] for k in (
                        "id", "text", "role", "node", "parent", "revision",
                        "conversation_id", "title", "source", "project",
                        *_STRUCTURAL_FIELDS, "features",
                    ) if k in h}
                    raw["ts"] = ts_val
                    add_hit(store_id, raw, h["text"], h.get("offset", 0), h.get("length", len(h["text"])),
                            len(h["text"]) < h.get("length", len(h["text"])), score, "semantic", ws_name, plat)
            except Exception:
                semantic_status = "error"

    hits.sort(key=lambda h: (
        0 if h["match_mode"] == "keyword" else 1 if h["match_mode"] == "semantic" else 2,
        -h["score"],
        -(_timestamp(h["timestamp"]) if h.get("timestamp") else -1),
    ))
    result = dict(mode=mode, hits=hits[:limit])
    if semantic_status is not None:
        result["semantic_status"] = semantic_status
    return result


def unified_get(scope, record_id, local=None, *, offset=0):
    """Fetch a single message (with revision history) or conversation overview by ID."""
    if not isinstance(record_id, str) or not record_id.strip():
        raise ValueError("Invalid record ID")
    if type(offset) is not int or offset < 0:
        raise ValueError("Invalid offset")
    target_store, raw_id = _split_scoped_id(record_id.strip())
    for store_id, db_path, project, sources, allowed_legacy, ws_name in authorized_stores(scope, local):
        if target_store is not None and store_id != target_store:
            continue
        read_sources = [*sources, CHAT] if allowed_legacy else list(sources)
        slots = ",".join("?" for _ in read_sources)
        try:
            archive = ExistingArchive(db_path)
            with closing(archive._connect()) as db:
                has_meta = _has_meta_schema(db)
                has_msg_meta = _has_table(db, "message_meta")
                select_sql = _SELECT_WITH_FILE_META if has_meta else _SELECT_WITH_FILE
                row = db.execute(
                    select_sql + f" WHERE c.project=? AND c.source IN ({slots}) "
                    "AND m.active=1 AND m.injected=0 AND m.id=?",
                    (project, *read_sources, raw_id),
                ).fetchone()
                if row:
                    if row["source"] == CHAT and (allowed_legacy is None or
                                                  source_client(CHAT, row["filename"], row["title"]) not in allowed_legacy):
                        continue
                    plat = source_platform(row["source"], row["filename"], row["title"])
                    clean = {k: row[k] for k in row.keys() if k != "filename"}
                    item = _public(clean)
                    full = item["text"]
                    if offset and offset >= len(full):
                        raise ValueError("Offset out of range")
                    end = min(offset + 4000, len(full))
                    item.update(
                        kind="message",
                        id=_scoped_id(store_id, raw_id),
                        conversation_id=_scoped_id(store_id, item["conversation_id"]),
                        platform=plat,
                        text=full[offset:end],
                        offset=offset,
                        length=len(full),
                        truncated=offset > 0 or end < len(full),
                        next_offset=end if end < len(full) else None,
                    )
                    if ws_name and store_id != "web":
                        item["workspace"] = ws_name
                    if has_msg_meta:
                        mm = db.execute("SELECT kind,meta_json FROM message_meta WHERE mid=?", (raw_id,)).fetchone()
                        if mm:
                            mm_dict = {}
                            if mm["kind"]:
                                mm_dict["kind"] = mm["kind"]
                            if mm["meta_json"]:
                                try:
                                    mm_dict["meta"] = json.loads(mm["meta_json"])
                                except ValueError:
                                    pass
                            if mm_dict:
                                item["message_meta"] = mm_dict
                    if _has_table(db, "message_revisions"):
                        revs = db.execute(
                            "SELECT revision,body,replaced_at FROM message_revisions WHERE mid=? ORDER BY revision",
                            (raw_id,)).fetchall()
                        if revs:
                            item["previous_revisions"] = [dict(r) for r in revs]
                    if _has_table(db, "web_originals"):
                        files = db.execute(
                            "SELECT name,mime,length(content) AS size FROM web_originals JOIN web_blobs USING(digest) WHERE mid=?",
                            (raw_id,)).fetchall()
                        if files:
                            item["originals"] = [dict(f) for f in files]
                    return item

                conv = db.execute(
                    f"""SELECT c.cid,c.external_id,c.source,c.title FROM conversations c
                        WHERE c.project=? AND c.source IN ({slots})
                        AND (c.cid=? OR c.external_id=?) LIMIT 1""",
                    (project, *read_sources, raw_id, raw_id),
                ).fetchone()
                if conv:
                    msgs = db.execute(
                        select_sql + " WHERE m.cid=? AND m.active=1 AND m.injected=0 AND m.pos>=0 "
                        "ORDER BY m.pos",
                        (conv["cid"],),
                    ).fetchall()
                    if not msgs:
                        continue
                    if conv["source"] == CHAT and (allowed_legacy is None or
                                                   source_client(CHAT, msgs[-1]["filename"], conv["title"]) not in allowed_legacy):
                        continue
                    plat = source_platform(conv["source"], msgs[-1]["filename"], conv["title"])
                    first_user = next((m["text"] for m in msgs if m["role"] == "user"), "")
                    sample = [_public({k: m[k] for k in m.keys() if k != "filename"}) for m in msgs[:4]]
                    for s in sample:
                        s["id"] = _scoped_id(store_id, s["id"])
                        s["text"] = s["text"][:400]
                    info = dict(
                        kind="conversation",
                        id=_scoped_id(store_id, conv["external_id"]),
                        title=readable_title(conv["title"], first_user, plat),
                        platform=plat,
                        message_count=len(msgs),
                        sample_messages=sample,
                    )
                    if ws_name and store_id != "web":
                        info["workspace"] = ws_name
                    if has_meta:
                        conv_meta = archive.get_conversation_meta(conv["cid"], connection=db)
                        _attach_conv_meta(info, conv_meta)
                    return info
        except ValueError:
            raise
        except (OSError, sqlite3.Error):
            continue
    raise ValueError("Record unavailable")


def unified_expand(scope, message_id, local=None, *, radius=3, offset=0, revision=None):
    """Expand neighbors for a message ID across any authorized store."""
    target_store, raw_id = _split_scoped_id(message_id)
    for store_id, db_path, project, sources, allowed_legacy, ws_name in authorized_stores(scope, local):
        if target_store is not None and store_id != target_store:
            continue
        read_sources = [*sources, CHAT] if allowed_legacy else list(sources)
        try:
            archive = ExistingArchive(db_path)
            result = archive.expand(raw_id, radius=radius, project=project, allowed_sources=read_sources)
            if allowed_legacy is not None:
                with closing(archive._connect()) as db:
                    for msg in result["messages"]:
                        if msg["source"] == CHAT and not legacy_message_allowed(db, msg["id"], allowed_legacy):
                            raise ValueError("Message unavailable")
            with closing(archive._connect()) as db:
                has_msg_meta = _has_table(db, "message_meta")
                msg_meta_map = {}
                if has_msg_meta and result["messages"]:
                    mids = [m["id"] for m in result["messages"]]
                    slots_m = ",".join("?" for _ in mids)
                    for mm in db.execute(f"SELECT mid,kind,meta_json FROM message_meta WHERE mid IN ({slots_m})", mids):
                        entry = {}
                        if mm["kind"]:
                            entry["kind"] = mm["kind"]
                        if mm["meta_json"]:
                            try:
                                entry["meta"] = json.loads(mm["meta_json"])
                            except ValueError:
                                pass
                        if entry:
                            msg_meta_map[mm["mid"]] = entry
            for msg in result["messages"]:
                raw_mid = msg["id"]
                anchor = raw_mid == raw_id
                if anchor and revision is not None and revision != msg["revision"]:
                    raise ValueError("Message changed")
                start = offset if anchor else 0
                size = len(msg["text"])
                if start >= size and start:
                    raise ValueError("Invalid offset")
                end = min(start + 800, size)
                msg.update(
                    id=_scoped_id(store_id, raw_mid),
                    conversation_id=_scoped_id(store_id, msg["conversation_id"]),
                    platform=source_platform(msg["source"], "", msg.get("title", "")),
                    text=msg["text"][start:end],
                    offset=start,
                    length=size,
                    truncated=start > 0 or end < size,
                    next_offset=end if end < size else None,
                )
                if raw_mid in msg_meta_map:
                    msg["message_meta"] = msg_meta_map[raw_mid]
                if ws_name and store_id != "web":
                    msg["workspace"] = ws_name
            result["id"] = _scoped_id(store_id, raw_id)
            return result
        except ValueError as err:
            if str(err) in ("Message changed", "Invalid offset"):
                raise
            continue
        except (OSError, sqlite3.Error):
            continue
    raise ValueError("Message unavailable")


def unified_read(scope, reference, local=None, *, source=None, cursor=None, budget=6000):
    """Read a conversation by title, scoped/bare ID, or URL across authorized stores."""
    target_store, raw_ref = _split_scoped_id(reference)
    matches_found = []
    for store_id, db_path, project, sources, allowed_legacy, ws_name in authorized_stores(scope, local):
        if target_store is not None and store_id != target_store:
            continue
        read_sources = [*sources, CHAT] if allowed_legacy else list(sources)
        try:
            client = SharedMemory(ExistingArchive(db_path), project, "unified-reader", read_sources=read_sources)
            page = client.read(raw_ref, source=source, cursor=cursor, budget=budget)
            if page["status"] == "ok":
                if allowed_legacy is not None and page["messages"] and page["messages"][0]["source"] == CHAT:
                    with closing(client.archive._connect()) as db:
                        if not legacy_message_allowed(db, page["messages"][0]["id"], allowed_legacy):
                            continue
                for msg in page["messages"]:
                    msg["id"] = _scoped_id(store_id, msg["id"])
                    msg["conversation_id"] = _scoped_id(store_id, msg["conversation_id"])
                    msg["platform"] = source_platform(msg["source"], "", msg.get("title", ""))
                    if ws_name and store_id != "web":
                        msg["workspace"] = ws_name
                if page["messages"]:
                    _attach_conv_meta(page, page["messages"][0])
                if ws_name and store_id != "web":
                    page["workspace"] = ws_name
                matches_found.append((store_id, page))
            elif page["status"] == "ambiguous":
                for ch in page["choices"]:
                    ch["conversation_id"] = _scoped_id(store_id, ch["conversation_id"])
                return page
        except ValueError:
            continue
        except (OSError, sqlite3.Error):
            continue
    if not matches_found:
        raise ValueError("No accessible conversation matches this reference")
    if len(matches_found) > 1:
        return dict(status="ambiguous", choices=[
            dict(source=p["messages"][0]["source"], conversation_id=p["messages"][0]["conversation_id"],
                 platform=p["messages"][0]["platform"])
            for _, p in matches_found
        ])
    return matches_found[0][1]


def _conversation_rows(db, project, sources, has_meta):
    """Stream the full directory. Apply visibility and filters before any limit."""
    slots = ",".join("?" for _ in sources)
    fields = (",cm.container_id,cm.container_name,cm.container_type,cm.workspace_path,"
              "cm.branch,cm.model,cm.source_url,cm.features,cm.parent_external_id") if has_meta else ""
    join = "LEFT JOIN conversation_meta cm ON cm.cid=t.cid" if has_meta else ""
    # Local corrections are annotations, not the first user message or a new chat date.
    return db.execute(f"""WITH threads AS (
        SELECT c.cid,c.external_id,c.source,c.title,count(*) AS turns,max(m.batch) AS batch,
               max(CASE WHEN m.ts>=0 THEN m.ts END) AS msg_ts,
               min(CASE WHEN m.role='user' THEN m.pos END) AS first_user_pos
        FROM messages m JOIN conversations c ON c.cid=m.cid
        WHERE c.project=? AND c.source IN ({slots}) AND m.active=1 AND m.injected=0 AND m.pos>=0
        GROUP BY c.cid)
        SELECT t.*,substr(u.body,1,512) AS first_user,i.filename,i.imported_at{fields}
        FROM threads t JOIN imports i ON i.id=t.batch
        LEFT JOIN messages u ON u.cid=t.cid AND u.active=1 AND u.injected=0 AND u.pos=t.first_user_pos
        {join}
        ORDER BY coalesce(t.msg_ts, -1) DESC, t.batch DESC""", (project, *sources))


def unified_catalog(scope, local=None, *, query="", platform=None, after=None, before=None, limit=15,
                    container=None, workspace=None, feature=None, branch=None, model=None):
    """Compact memory directory listing available conversations and platform totals."""
    if not 1 <= limit <= 50:
        raise ValueError("Limit must be 1..50")
    after_ts = _timestamp(after) if after is not None else None
    before_ts = _timestamp(before) if before is not None else None
    if after_ts is not None and before_ts is not None and after_ts >= before_ts:
        raise ValueError("Empty date range")
    c_val, w_val, f_val, b_val, m_val = _normalize_filters(
        container=container, workspace=workspace, feature=feature, branch=branch, model=model,
    )
    q_norm = _normalize(query.strip())
    entries = []
    platform_counts = {}
    container_counts = {}
    for store_id, db_path, project, sources, allowed_legacy, ws_name in authorized_stores(scope, local):
        read_sources = [*sources, CHAT] if allowed_legacy else list(sources)
        ws_matched = _store_matches_workspace(ws_name, store_id, w_val)
        eff_ws = None if ws_matched else w_val
        need_meta_filter = any((c_val, eff_ws, f_val, b_val, m_val))
        try:
            archive = ExistingArchive(db_path)
            with closing(archive._connect()) as db:
                has_meta = _has_meta_schema(db)
                for row in _conversation_rows(db, project, read_sources, has_meta):
                    if row["source"] == CHAT and (allowed_legacy is None or
                                                  source_client(CHAT, row["filename"], row["title"]) not in allowed_legacy):
                        continue
                    plat = source_platform(row["source"], row["filename"], row["title"])
                    platform_counts[plat] = platform_counts.get(plat, 0) + 1
                    if has_meta and (row["container_id"] or row["container_name"]):
                        c_key = (plat, row["container_id"] or "", row["container_name"] or "", row["container_type"] or "")
                        container_counts[c_key] = container_counts.get(c_key, 0) + 1
                    if platform and plat != platform:
                        continue
                    if need_meta_filter and not has_meta:
                        continue
                    if has_meta:
                        if c_val:
                            cid_m = (row["container_id"] or "") == c_val
                            cname_m = c_val.casefold() in (row["container_name"] or "").casefold()
                            if not (cid_m or cname_m):
                                continue
                        if eff_ws:
                            w_norm = eff_ws.replace("\\", "/").casefold()
                            w_path = (row["workspace_path"] or "").replace("\\", "/").casefold()
                            c_name = (row["container_name"] or "").casefold()
                            if w_norm not in w_path and eff_ws.casefold() not in c_name:
                                continue
                        if f_val and f",{f_val}," not in (row["features"] or ""):
                            continue
                        if b_val and b_val.casefold() not in (row["branch"] or "").casefold():
                            continue
                        if m_val and m_val.casefold() not in (row["model"] or "").casefold():
                            continue
                    msg_ts = row["msg_ts"]
                    if after_ts is not None and (msg_ts is None or msg_ts < after_ts):
                        continue
                    if before_ts is not None and (msg_ts is None or msg_ts >= before_ts):
                        continue
                    title = readable_title(row["title"], row["first_user"], plat)
                    preview = " ".join((row["first_user"] or "").split())[:100]
                    if q_norm:
                        haystack = [title, preview]
                        if has_meta:
                            haystack.extend(row[k] or "" for k in ("container_name", "container_id", "branch", "workspace_path", "model"))
                        if ws_name and store_id != "web":
                            haystack.append(ws_name)
                        if not any(q_norm in _normalize(part) for part in haystack if part):
                            continue
                    chat_at = (datetime.fromtimestamp(msg_ts / 1_000_000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                               if msg_ts is not None else None)
                    sort_key = (chat_at or row["imported_at"].replace(" ", "T") + "Z")
                    item = dict(
                        conversation_id=_scoped_id(store_id, row["external_id"]),
                        title=title,
                        platform=plat,
                        turns=row["turns"],
                        chat_at=chat_at,
                    )
                    if preview and preview != title:
                        item["preview"] = preview
                    if ws_name and store_id != "web":
                        item["workspace"] = ws_name
                    if has_meta:
                        _attach_conv_meta(item, row)
                    entries.append((sort_key, item))
                    if len(entries) >= limit * 2:
                        entries.sort(key=lambda pair: pair[0], reverse=True)
                        del entries[limit:]
        except (OSError, ValueError, sqlite3.Error):
            continue
    entries.sort(key=lambda pair: pair[0], reverse=True)
    containers = []
    for (plat, cid, cname, ctype), count in sorted(container_counts.items(), key=lambda x: (-x[1], x[0])):
        c_item = dict(platform=plat, count=count)
        if cid:
            c_item["container_id"] = cid
        if cname:
            c_item["container_name"] = cname
        if ctype:
            c_item["container_type"] = ctype
        containers.append(c_item)
        if len(containers) >= 50:
            break
    return dict(platforms=platform_counts, containers=containers, conversations=[item for _, item in entries[:limit]])


def recent_conversations(scope, local=None, *, limit=5, exclude_session=None,
                         prefer_other_client=None, local_only=False, platform=None, for_handoff=False):
    """Return the most recent active conversations with their true LATEST user/assistant turns."""
    limit = max(1, min(int(limit), 20))
    entries = []
    for store_id, db_path, project, sources, allowed_legacy, ws_name in authorized_stores(scope, local):
        if local_only and store_id != "local":
            continue
        if platform in ("chatgpt", "gemini") and store_id != "web":
            continue
        read_sources = [*sources, CHAT] if allowed_legacy else list(sources)
        if not read_sources:
            continue
        try:
            archive = ExistingArchive(db_path)
            with closing(archive._connect()) as db:
                has_meta = _has_meta_schema(db)
                accepted = 0
                if for_handoff:
                    reader = SharedMemory(archive, project, "coding-chat", read_sources=read_sources)
                for row in _conversation_rows(db, project, read_sources, has_meta):
                    if accepted >= limit * 3:
                        break
                    if row["source"] == NOTES:
                        continue
                    if row["source"] == CHAT and (allowed_legacy is None or
                                                  source_client(CHAT, row["filename"], row["title"]) not in allowed_legacy):
                        continue
                    ext = row["external_id"]
                    if exclude_session and store_id == "local" and ext in (exclude_session, "history-" + exclude_session):
                        continue
                    plat = source_platform(row["source"], row["filename"], row["title"])
                    if platform and plat != platform:
                        continue
                    tail_rows = db.execute(
                        """SELECT id,revision,role,body FROM messages
                           WHERE cid=? AND active=1 AND injected=0 AND pos>=0 AND role IN ('user','assistant')
                           ORDER BY pos DESC LIMIT 8""",
                        (row["cid"],),
                    ).fetchall()
                    last_user = next((r["body"] for r in tail_rows if r["role"] == "user"), None)
                    last_asst = next((r["body"] for r in tail_rows if r["role"] == "assistant"), None)
                    if not last_user and not last_asst:
                        continue
                    msg_ts = row["msg_ts"]
                    chat_at = (datetime.fromtimestamp(msg_ts / 1_000_000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                               if msg_ts is not None else None)
                    sort_ts = chat_at or (row["imported_at"].replace(" ", "T") + "Z")
                    # Prioritize local workspace first, and other clients ahead of the caller's own older sessions.
                    local_rank = 1 if store_id == "local" else 0
                    other_rank = 1 if (prefer_other_client and plat != prefer_other_client) else 0
                    item = dict(
                        conversation_id=_scoped_id(store_id, ext),
                        platform=plat,
                        title=readable_title(row["title"], row["first_user"], plat),
                        turns=row["turns"],
                        chat_at=chat_at,
                    )
                    if ws_name and store_id != "web":
                        item["workspace"] = ws_name
                    if has_meta:
                        _attach_conv_meta(item, row)
                    if for_handoff:
                        # The last assistant can precede an unfinished user turn.
                        # Use only a linked reply and its own local annotations.
                        anchor = dict(tail_rows[0], source=row["source"])
                        pair = reader.dialogue_window(anchor, radius=1)
                        if anchor["role"] == "user":
                            pair = [m for m in pair if m["id"] == anchor["id"]]
                            last_asst = None
                        last_user = next((m["text"] for m in pair if m["role"] == "user"), None)
                        note = local_correction(db, reader, anchor, pair)
                        if note or correction_parts(last_user):
                            item.pop("title", None)
                            item["correction"] = note["text"] if note else last_user
                            if note:
                                item["local_note"] = True
                            last_user = last_asst = None
                    if last_user:
                        item["last_user"] = last_user[:300]
                    if last_asst:
                        item["last_assistant"] = last_asst[:400]
                    entries.append(((local_rank, sort_ts, other_rank), item))
                    accepted += 1
        except (OSError, ValueError, sqlite3.Error):
            continue
    entries.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in entries[:limit]]


def matches(prompt, scope, local=None, session=None, client=None, *, user_only=False, semantic=None):
    """Rank authorized dialogue anchors before expanding a reply."""
    def candidates():
        if local:
            yield "local", local, "coding", coding_sources(local, include_notes=True), allowed_clients(local)
            web = web_root()
            for project, source in web_sources(web, scope):
                yield "web", web, project, [source], None
        for root in projects(scope):
            if root != local:
                yield root.name, root, "coding", coding_sources(root, include_notes=True), allowed_clients(root)

    wanted = identifiers(prompt)
    ranked = []
    for store_id, root, project, sources, allowed in candidates():
        if not sources:
            continue
        try:
            archive = ExistingArchive(root / "personal.db")
            read_sources = [*sources, CHAT] if allowed else list(sources)
            reader = SharedMemory(archive, project, "coding-chat", read_sources=read_sources, semantic=semantic)
            if root == local and client:
                reader.source = chat_source(client)
            result = reader.recall(prompt, current_id=session if root == local else None, user_only=user_only)
            for hit in result["hits"]:
                if semantic is not None:
                    if "similarity" not in hit:
                        continue
                    hit = dict(hit, score=hit.get("relevance", hit["similarity"]))
                if session and root == local and hit["conversation_id"] in (session, "history-" + session):
                    continue
                if hit["source"] == CHAT and allowed is not None:
                    with closing(archive._connect()) as db:
                        if not legacy_message_allowed(db, hit["id"], allowed):
                            continue
                if wanted and not wanted.intersection(identifiers(hit["text"])):
                    continue
                hit = dict(hit, store_id=store_id)
                ranked.append((reader, hit))
        except (OSError, ValueError, sqlite3.Error):
            continue
    if semantic is not None and ranked:
        # Model inference can outlive a file-based grant. Check the current
        # readers again after scoring all stores, including account bindings.
        if local and (group(local) != scope or (client and client not in allowed_clients(local))):
            return []
        current = set()
        legacy = {}
        for sid, _, project, sources, clients in candidates():
            current.update((sid, project, src) for src in sources)
            if clients:
                legacy[sid] = clients
        visible = []
        for reader, hit in ranked:
            sid = hit["store_id"]
            if (sid, reader.project, hit["source"]) in current:
                visible.append((reader, hit))
            elif hit["source"] == CHAT and sid in legacy:
                with closing(reader.archive._connect()) as db:
                    if legacy_message_allowed(db, hit["id"], legacy[sid]):
                        visible.append((reader, hit))
        ranked = visible
    return sorted(ranked, key=lambda pair: pair[1]["score"], reverse=True)[:3]
