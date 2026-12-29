"""Personal text archive. Each import is an atomic source snapshot."""
import base64
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import zipfile

from .hot import _line


_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS imports(
    id INTEGER PRIMARY KEY, filename TEXT, project TEXT, stats TEXT,
    imported_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS conversations(
    cid TEXT PRIMARY KEY, source TEXT, external_id TEXT, project TEXT, title TEXT);
CREATE TABLE IF NOT EXISTS messages(
    id TEXT UNIQUE NOT NULL, cid TEXT NOT NULL, node TEXT, parent TEXT, role TEXT,
    body TEXT, normalized TEXT, ts INTEGER, original_ts TEXT, pos INTEGER,
    active INTEGER, injected INTEGER, revision INTEGER, batch INTEGER);
CREATE INDEX IF NOT EXISTS by_conv ON messages(cid,active,pos);
CREATE INDEX IF NOT EXISTS by_date ON messages(active,injected,ts,id);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(body,grams);
CREATE TABLE IF NOT EXISTS web_blobs(digest TEXT PRIMARY KEY, content BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS web_originals(
    mid TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(mid,name));
CREATE INDEX IF NOT EXISTS original_digest ON web_originals(digest);
CREATE TRIGGER IF NOT EXISTS release_web_blob AFTER DELETE ON web_originals
BEGIN
    DELETE FROM web_blobs WHERE digest=OLD.digest AND NOT EXISTS
        (SELECT 1 FROM web_originals WHERE digest=OLD.digest);
END;
CREATE TABLE IF NOT EXISTS web_rich(mid TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tombstones(
    id TEXT PRIMARY KEY, revoked_at TEXT DEFAULT CURRENT_TIMESTAMP, project TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS revoked_turns(
    source TEXT NOT NULL, session TEXT NOT NULL, role TEXT NOT NULL, digest TEXT NOT NULL,
    revoked_at TEXT DEFAULT CURRENT_TIMESTAMP, project TEXT, PRIMARY KEY(source,session,role,digest));
CREATE TABLE IF NOT EXISTS message_revisions(
    mid TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL, ts INTEGER,
    replaced_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(mid,revision));
CREATE TABLE IF NOT EXISTS conversation_meta(
    cid TEXT PRIMARY KEY, snapshot_ts INTEGER, raw_external_id TEXT, platform TEXT,
    container_id TEXT, container_name TEXT, container_type TEXT, workspace_path TEXT,
    branch TEXT, model TEXT, source_url TEXT, parent_external_id TEXT,
    features TEXT, meta_json TEXT, meta_version INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS platform_containers(
    source_prefix TEXT NOT NULL, container_id TEXT NOT NULL, container_type TEXT NOT NULL,
    name TEXT NOT NULL, meta_json TEXT, updated_at INTEGER,
    PRIMARY KEY(source_prefix, container_id));
CREATE TABLE IF NOT EXISTS message_meta(
    mid TEXT PRIMARY KEY, kind TEXT, meta_json TEXT);
CREATE TABLE IF NOT EXISTS profile_entries(
    project TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, triggers TEXT NOT NULL,
    updated_at TEXT NOT NULL, expires_at INTEGER, PRIMARY KEY(project,name));
CREATE TABLE IF NOT EXISTS profile_origins(
    project TEXT NOT NULL, name TEXT NOT NULL, mid TEXT NOT NULL, PRIMARY KEY(project,name));
CREATE TABLE IF NOT EXISTS profile_tombstones(
    project TEXT NOT NULL, name_key TEXT NOT NULL, through_ts INTEGER NOT NULL, PRIMARY KEY(project,name_key));
"""
_HAN = re.compile(r'[一-鿿]+')
_COPY = re.compile(r'\[CTX_INJECT\b', re.I)


def _is_copy(body, hashes):
    text = body.strip()
    if _COPY.search(text) or sha256(text.encode()).hexdigest() in hashes:
        return True
    # A discussion of the protocol is not itself a delivered packet.
    if text.startswith("{") and "memory.handoff/1" in text:
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return False
        return isinstance(obj, dict) and obj.get("schema") == "memory.handoff/1"
    return False


_SELECT = """
SELECT m.id, m.body AS text, m.role, m.ts, m.node, m.parent, m.revision, m.pos<0 AS local_note,
       c.external_id AS conversation_id, c.title, c.source, c.project
FROM messages m JOIN conversations c ON c.cid=m.cid
"""
_SELECT_META = """
SELECT m.id, m.body AS text, m.role, m.ts, m.node, m.parent, m.revision, m.pos<0 AS local_note,
       c.external_id AS conversation_id, c.title, c.source, c.project,
       cm.container_id, cm.container_name, cm.container_type, cm.workspace_path,
       cm.branch, cm.model, cm.source_url, cm.features
FROM messages m JOIN conversations c ON c.cid=m.cid
LEFT JOIN conversation_meta cm ON cm.cid=c.cid
"""
_VISIBLE = "m.active=1 AND m.injected=0"

CURRENT_META_VERSION = 1
_META_MIGRATION_COLS = (
    ("snapshot_ts", "INTEGER"),
    ("raw_external_id", "TEXT"),
    ("platform", "TEXT"),
    ("container_id", "TEXT"),
    ("container_name", "TEXT"),
    ("container_type", "TEXT"),
    ("workspace_path", "TEXT"),
    ("branch", "TEXT"),
    ("model", "TEXT"),
    ("source_url", "TEXT"),
    ("parent_external_id", "TEXT"),
    ("features", "TEXT"),
    ("meta_json", "TEXT"),
    ("meta_version", "INTEGER DEFAULT 0"),
)
_META_REQUIRED_COLS = {col for col, _ in _META_MIGRATION_COLS}
_META_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_conv_meta_platform ON conversation_meta(platform);
CREATE INDEX IF NOT EXISTS idx_conv_meta_container ON conversation_meta(container_type, container_id);
CREATE INDEX IF NOT EXISTS idx_conv_meta_container_id ON conversation_meta(container_id);
CREATE INDEX IF NOT EXISTS idx_conv_meta_container_name ON conversation_meta(container_name);
CREATE INDEX IF NOT EXISTS idx_conv_meta_workspace ON conversation_meta(workspace_path);
CREATE INDEX IF NOT EXISTS idx_conv_meta_branch ON conversation_meta(branch);
CREATE TABLE IF NOT EXISTS platform_containers(
    source_prefix TEXT NOT NULL, container_id TEXT NOT NULL, container_type TEXT NOT NULL,
    name TEXT NOT NULL, meta_json TEXT, updated_at INTEGER,
    PRIMARY KEY(source_prefix, container_id));
CREATE INDEX IF NOT EXISTS idx_platform_container_id ON platform_containers(container_id);
CREATE TABLE IF NOT EXISTS message_meta(
    mid TEXT PRIMARY KEY, kind TEXT, meta_json TEXT);
"""
_BAD_META_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_FEATURE_TOKEN = re.compile(r"[a-z0-9_]{1,32}")
_STRUCTURAL_FIELDS = (
    "container_id", "container_name", "container_type",
    "workspace_path", "branch", "model", "source_url",
)
_META_FIELD_LIMITS = {
    "raw_external_id": 160,
    "platform": 40,
    "container_id": 160,
    "container_name": 180,
    "container_type": 40,
    "workspace_path": 512,
    "branch": 160,
    "model": 120,
    "source_url": 512,
    "parent_external_id": 160,
}


def _has_table(db, name: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _meta_columns(db) -> set[str]:
    return {r[1] for r in db.execute("PRAGMA table_info(conversation_meta)")}


def _has_meta_schema(db) -> bool:
    return _META_REQUIRED_COLS <= _meta_columns(db)


def _migrate_schema(db):
    # Deletions outlive the message that identifies its project and account.
    # Leave pre-upgrade markers unscoped rather than guessing their origin.
    scopes = (("tombstones", "project"), ("tombstones", "source"), ("revoked_turns", "project"))
    if not _has_meta_schema(db) or any(
            col not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")} for table, col in scopes):
        # Recheck after taking the lock. A second writer may have just upgraded
        # this archive. Readers should never see a partially upgraded table.
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS conversation_meta(cid TEXT PRIMARY KEY, snapshot_ts INTEGER)")
            cols = _meta_columns(db)
            for col, col_type in _META_MIGRATION_COLS:
                if col not in cols:
                    db.execute(f"ALTER TABLE conversation_meta ADD COLUMN {col} {col_type}")
            for table, col in scopes:
                if col not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    db.executescript(_META_INDEXES_SQL)


def _source_url(value):
    """Keep only provider conversation routes, without account queries or fragments."""
    if not isinstance(value, str):
        return None
    path = value.partition("?")[0].partition("#")[0]
    if re.fullmatch(r"https://(?:chatgpt\.com/(?:g/[\w-]{1,160}/)?c|"
                    r"gemini\.google\.com/(?:u/[0-9]{1,3}/)?(?:app|gem/[\w-]{1,160}))/[\w-]{1,160}",
                    path, re.ASCII):
        return path
    return None


def _clean_meta_str(value, limit: int, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise ValueError("Missing required metadata value")
        return None
    if not isinstance(value, str):
        raise ValueError("Metadata value must be a string")
    if "[ctx_inject" in value.casefold():
        raise ValueError("Invalid metadata injection marker")
    cleaned = _BAD_META_CHARS.sub(" ", value).strip()
    from .coding_hooks import SENSITIVE
    if SENSITIVE.search(cleaned) or re.search(r"://[^/\s]*@", cleaned):
        if required:
            raise ValueError("Sensitive metadata value")
        return None
    if not cleaned:
        if required:
            raise ValueError("Metadata value cannot be empty")
        return None
    return cleaned[:limit]


def _sanitize_meta_value(val, *, depth: int = 0):
    if depth > 4:
        return None
    if val is None or isinstance(val, bool) or isinstance(val, int):
        return val
    if isinstance(val, float):
        if val != val or val in (float("inf"), float("-inf")):
            return None
        return val
    if isinstance(val, str):
        return _clean_meta_str(val, 512)
    if isinstance(val, (list, tuple)):
        out = []
        for item in val[:32]:
            clean = _sanitize_meta_value(item, depth=depth + 1)
            if clean is not None:
                out.append(clean)
        return out
    if isinstance(val, dict):
        from .coding_hooks import SENSITIVE
        out = {}
        for k, v in list(val.items())[:40]:
            if not isinstance(k, str):
                continue
            ck = _clean_meta_str(k, 64)
            if not ck or SENSITIVE.search(ck + "=") or ck.casefold() in ("repo_url", "repository_url"):
                continue
            cv = _sanitize_meta_value(v, depth=depth + 1)
            if ck.casefold() in ("title_url", "source_url"):
                cv = _source_url(cv)
            if cv is not None:
                out[ck] = cv
        return out
    return _clean_meta_str(str(val), 512)


def _merge_meta_json(existing_json: str | None, new_meta: dict | None, *, max_bytes: int) -> str | None:
    merged = {}
    if existing_json:
        try:
            loaded = json.loads(existing_json)
            if isinstance(loaded, dict):
                merged.update(loaded)
        except ValueError:
            pass
    if new_meta is not None:
        if not isinstance(new_meta, dict):
            raise ValueError("Metadata extras must be a dict")
        cleaned = _sanitize_meta_value(new_meta)
        if isinstance(cleaned, dict):
            merged.update(cleaned)
    if not merged:
        return None
    encoded = json.dumps(merged, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    while len(encoded.encode("utf-8")) > max_bytes and merged:
        longest_key = max(merged, key=lambda k: len(json.dumps(merged[k], ensure_ascii=False)))
        merged.pop(longest_key)
        encoded = json.dumps(merged, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return encoded if merged else None


def _normalize_features(features) -> str | None:
    if features is None:
        return None
    if isinstance(features, str):
        raw = [part for part in features.split(",")]
    elif isinstance(features, (list, tuple, set)):
        raw = list(features)
    else:
        raise ValueError("Features must be a sequence or string")
    tokens = set()
    for item in raw:
        if item is None:
            continue
        if not isinstance(item, str):
            raise ValueError("Feature token must be a string")
        if "[ctx_inject" in item.casefold():
            raise ValueError("Invalid feature marker")
        tok = _BAD_META_CHARS.sub("", item).strip().lower().replace("-", "_").replace(" ", "_")
        if tok and _FEATURE_TOKEN.fullmatch(tok):
            tokens.add(tok)
    return f",{','.join(sorted(tokens))}," if tokens else None


def _parse_features(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [tok for tok in value.split(",") if tok]
    if isinstance(value, (list, tuple, set)):
        return [tok for tok in value if isinstance(tok, str) and tok]
    return []


def _key(*parts):
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _canonical_session(source, external_id):
    if external_id.startswith("history-"):
        return external_id.removeprefix("history-")
    if source.startswith("web:"):
        parts = source.split(":")
        if len(parts) >= 2:
            return _key(parts[1], external_id)
    if source in ("chatgpt", "gemini") or source.startswith(("chatgpt:", "gemini:")):
        return _key(source.split(":", 1)[0], external_id)
    return external_id


def _turn_digest(body):
    return _key(body.strip())


def _turn_revoked(db, source, session, role, body):
    legacy = "adapter:coding-chat" if source.startswith("adapter:coding-chat:") else source
    return db.execute("""SELECT 1 FROM revoked_turns WHERE source IN (?,?) AND session=?
                         AND role=? AND digest=?""",
                      (source, legacy, session, role, _turn_digest(body))).fetchone() is not None


def _normalize(text):
    return text.casefold().replace(chr(92), '/')


def _original_position(text, normalized, position):
    """Map a normalized match to its original Unicode code point offset."""
    if len(normalized) == len(text):
        return position
    for i, char in enumerate(text):
        position -= len(char.casefold())
        if position < 0:
            return i
    return len(text)


def _grams(text):
    return " ".join(w[i:i+2] for w in _HAN.findall(text) for i in range(len(w)-1))


def _timestamp(value):
    if isinstance(value, (int, float)):
        return round(value * 1_000_000)
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        raise ValueError("Timestamp requires a UTC offset or Z")
    return round(dt.timestamp() * 1_000_000)


def _supports_notes(source):
    # The standalone ChatGPT export reader numbers ancestors backwards from
    # the leaf. Only the managed web and coding adapters own a note sequence.
    return source.startswith(("web:", "adapter:coding-chat"))


def _public(row):
    result = dict(row)
    if "source_url" in result:
        result["source_url"] = _source_url(result["source_url"])
    if result.pop("local_note", False) and ("source" not in result or _supports_notes(result["source"])):
        result["local_note"] = True
    for key in _STRUCTURAL_FIELDS:
        if key in result and (result[key] is None or result[key] == ""):
            result.pop(key, None)
    if "features" in result:
        parsed = _parse_features(result["features"])
        if parsed:
            result["features"] = parsed
        else:
            result.pop("features", None)
    ts = result.pop('ts')
    result['timestamp'] = (datetime.fromtimestamp(ts / 1_000_000, timezone.utc).isoformat()
                           if ts != -1 else None)
    return result


def _safe_import_str(value):
    if not isinstance(value, str):
        return None
    if "[ctx_inject" in value.casefold():
        return None
    cleaned = _BAD_META_CHARS.sub(" ", value).strip()
    return cleaned or None


def _chatgpt(chat, stats, *, meta_out=None):
    cid = chat.get("conversation_id") or chat.get("id")
    nodes = chat.get("mapping")
    if not cid or not isinstance(nodes, dict) or not nodes:
        raise ValueError('Missing ChatGPT conversation ID or mapping')
    leaf = chat.get("current_node")
    if not leaf:
        leaves = set(nodes) - {n.get("parent") for n in nodes.values()}
        if len(leaves) != 1:
            raise ValueError("Ambiguous ChatGPT branch")
        leaf = leaves.pop()
    active = {}
    while leaf:
        if leaf in active or leaf not in nodes:
            raise ValueError("Broken ChatGPT branch")
        active[leaf] = -len(active)
        leaf = nodes[leaf].get("parent")
    entries = []
    features = set()
    model = _safe_import_str(chat.get("default_model_slug"))
    for key, node in nodes.items():
        msg = node.get("message") or {}
        role = (msg.get("author") or {}).get("role")
        meta = msg.get("metadata") or {}
        if meta_out is not None:
            if not model and isinstance(meta.get("model_slug"), str):
                model = _safe_import_str(meta.get("model_slug"))
            if meta.get("attachments"):
                features.add("attachments")
            if meta.get("canvas") or msg.get("recipient") == "canmore":
                features.add("canvas")
            if meta.get("deep_research") or msg.get("recipient") == "research":
                features.add("deep_research")
            if msg.get("recipient") == "python":
                features.add("code")
        if role not in ("user", "assistant") or meta.get("is_visually_hidden_from_conversation"):
            continue
        content = msg.get("content") or {}
        ctype = content.get("content_type")
        if meta_out is not None:
            if ctype in ("code", "execution_output"):
                features.add("code")
            elif ctype == "canvas":
                features.add("canvas")
        parts = content.get("parts", [content.get("text")])
        if meta_out is not None and isinstance(parts, list):
            for p in parts:
                if isinstance(p, dict) and p.get("content_type") in (
                        "image_asset_pointer", "real_time_user_audio_video_asset_pointer", "file"):
                    features.add("attachments")
        lines = [part for part in parts if isinstance(part, str)]
        stats['unsupported_parts'] += len(parts) - len(lines)
        body = "\n".join(lines)
        if body.strip():
            stamp = msg.get("create_time")
            entries.append((key, node.get("parent"), role, body,
                            stamp if stamp is not None else chat.get('create_time'),
                            active.get(key), bool(meta.get("injected_context"))))
    if meta_out is not None:
        gizmo_id = _safe_import_str(chat.get("gizmo_id"))
        template_id = _safe_import_str(chat.get("conversation_template_id"))
        container_id = gizmo_id or template_id
        gizmo_type = _safe_import_str(chat.get("gizmo_type"))
        container_type = None
        if container_id:
            if container_id.startswith("g-p-") or gizmo_type == "snorlax":
                container_type = "chatgpt_project"
                features.add("project")
            else:
                container_type = "custom_gpt"
                features.add("custom_gpt")
        gizmo_obj = chat.get("gizmo") if isinstance(chat.get("gizmo"), dict) else {}
        display_obj = gizmo_obj.get("display") if isinstance(gizmo_obj.get("display"), dict) else {}
        container_name = (_safe_import_str(chat.get("gizmo_name"))
                          or _safe_import_str(chat.get("project_name"))
                          or _safe_import_str(display_obj.get("name")))
        is_archived = bool(chat.get("is_archived"))
        if is_archived:
            features.add("archived")
        workspace_id = _safe_import_str(chat.get("workspace_id"))
        extras = {}
        if gizmo_id:
            extras["gizmo_id"] = gizmo_id
        if gizmo_type:
            extras["gizmo_type"] = gizmo_type
        if template_id:
            extras["conversation_template_id"] = template_id
        if workspace_id:
            extras["workspace_id"] = workspace_id
        if model:
            extras["default_model_slug"] = model
        if is_archived:
            extras["is_archived"] = True
        snap_ts = None
        if chat.get("update_time") is not None:
            try:
                snap_ts = _timestamp(chat["update_time"])
            except (ValueError, TypeError):
                snap_ts = None
        meta_out.clear()
        meta_out.update(
            raw_external_id=_safe_import_str(str(cid)),
            platform="chatgpt",
            snapshot_ts=snap_ts,
            container_id=container_id,
            container_name=container_name,
            container_type=container_type,
            model=model,
            features=sorted(features),
            meta=extras or None,
        )
    return str(cid), chat.get('title') or '', entries


def _codex_rows(stream, stats, *, session=None, previous=None, start=1, media=None, meta_out=None):
    entries = []
    features = set()
    extras = {}
    tool_names = []
    workspace_path = None
    branch = None
    model = None
    parent_external_id = None
    for line_no, line in enumerate(stream, start):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if line.endswith(b'\n'):
                raise ValueError(f"Invalid JSONL at line {line_no}") from None
            stats['pending_tail'] = True
            break
        payload = row.get('payload') or {}
        if row.get('type') == 'session_meta':
            if session and session != payload.get('id'):
                raise ValueError("Multiple Codex session IDs in one file")
            session = payload.get('id')
            if meta_out is not None and isinstance(payload, dict):
                cwd = _safe_import_str(payload.get("cwd"))
                if cwd:
                    workspace_path = cwd
                git = payload.get("git")
                if isinstance(git, dict):
                    branch = _safe_import_str(git.get("branch")) or branch
                    commit_hash = _safe_import_str(git.get("commit_hash"))
                    if commit_hash:
                        extras["commit_hash"] = commit_hash
                forked = _safe_import_str(payload.get("forked_from_id"))
                if forked:
                    parent_external_id = forked
                    extras["forked_from_id"] = forked
                    features.add("fork")
                for k_src, k_dst in (("originator", "originator"), ("cli_version", "cli_version"),
                                     ("model_provider", "model_provider"), ("source", "source_mode")):
                    val = _safe_import_str(payload.get(k_src))
                    if val:
                        extras[k_dst] = val
                m_val = _safe_import_str(payload.get("model"))
                if m_val:
                    model = m_val
        elif row.get('type') == 'turn_context' and meta_out is not None and isinstance(payload, dict):
            m_val = _safe_import_str(payload.get("model"))
            if m_val:
                model = m_val
            if not workspace_path:
                cwd = _safe_import_str(payload.get("cwd"))
                if cwd:
                    workspace_path = cwd
        if row.get('type') != 'response_item':
            continue
        if meta_out is not None and isinstance(payload, dict):
            ptype = payload.get('type')
            if ptype == 'reasoning':
                features.add('thinking')
            elif ptype in ('function_call', 'custom_tool_call', 'local_shell_call', 'web_search_call'):
                features.add('tool')
                tname = _safe_import_str(payload.get('name'))
                if tname and tname not in tool_names and len(tool_names) < 20:
                    tool_names.append(tname[:48])
        if payload.get('type') != 'message':
            continue
        if meta_out is not None:
            if payload.get('phase') == 'commentary':
                features.add('commentary')
            m_val = _safe_import_str(payload.get('model'))
            if m_val:
                model = m_val
        role = payload.get('role')
        if role not in ('user', 'assistant'):
            continue
        parts = payload.get('content') or []
        if meta_out is not None and isinstance(parts, list):
            if any(isinstance(p, dict) and p.get('type') in ('input_image', 'input_file') for p in parts):
                features.add('attachments')
        texts = [p['text'] for p in parts if isinstance(p, dict)
                 and p.get('type') in ('input_text', 'output_text') and isinstance(p.get('text'), str)]
        stats['unsupported_parts'] += len(parts) - len(texts)
        body = '\n'.join(texts)
        if media is not None:
            if payload.get("phase") == "commentary":
                continue
            embedded = [p for p in parts if isinstance(p, dict)
                        and p.get("type") in ("input_image", "input_file")
                        and str(p.get("image_url") or p.get("file_data")).startswith("data:")]
            if embedded:
                media[line_no] = embedded
                if not body.strip():
                    body = "[Attachment]"
        if not body.strip():
            continue
        key = payload.get('id') or f'line-{line_no}'
        if not payload.get('id'):
            stats['weak_ids'] += 1
        injected = body.lstrip().startswith(('<environment_context>', '# AGENTS.md instructions'))
        entries.append((key, previous, role, body, row.get('timestamp'), line_no, injected))
        previous = key
    if not session:
        raise ValueError("Expected Codex session_meta with id")
    if meta_out is not None:
        container_name = None
        container_type = None
        if workspace_path:
            features.add("workspace")
            container_type = "workspace"
            norm_ws = workspace_path.replace("\\", "/").rstrip("/")
            container_name = norm_ws.rsplit("/", 1)[-1] if "/" in norm_ws else norm_ws
        if branch:
            features.add("branch")
        if tool_names:
            extras["tool_names"] = tool_names
        meta_out.clear()
        meta_out.update(
            raw_external_id=_safe_import_str(str(session)),
            platform="codex",
            workspace_path=workspace_path,
            container_name=container_name,
            container_type=container_type,
            branch=branch,
            model=model,
            parent_external_id=parent_external_id,
            features=sorted(features),
            meta=extras or None,
        )
    return str(session), previous, entries


def _codex(path, stats, *, meta_out=None):
    with path.open('rb') as stream:
        session, _, entries = _codex_rows(stream, stats, meta_out=meta_out)
    return session, path.stem, entries


def _snapshots(path, stats, *, include_meta=False):
    if path.suffix.lower() == '.jsonl':
        meta = {} if include_meta else None
        external, title, entries = _codex(path, stats, meta_out=meta)
        yield 'codex', ((external, title, entries, meta) if include_meta else (external, title, entries))
        return
    if path.suffix.lower() == '.zip':
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist()
                     if re.fullmatch(r'conversations(?:[-_]?[0-9]+)?\.json', Path(n).name)]
            if not names or sum(z.getinfo(n).file_size for n in names) > 256 * 1024**2:
                raise ValueError("No conversations JSON or ZIP exceeds 256 MiB unpacked")
            for name in names:
                yield from _parse_json(json.loads(z.read(name)), stats, include_meta=include_meta)
    else:
        yield from _parse_json(json.loads(path.read_bytes()), stats, include_meta=include_meta)


def _parse_json(data, stats, *, include_meta=False):
    if isinstance(data, dict):
        data = data.get('conversations', [data])
    if not isinstance(data, list):
        raise ValueError('Expected a ChatGPT conversation list')
    for chat in data:
        meta = {} if include_meta else None
        external, title, entries = _chatgpt(chat, stats, meta_out=meta)
        yield 'chatgpt', ((external, title, entries, meta) if include_meta else (external, title, entries))


def _separate_legacy_corrections(db):
    """v0.5.0a13 appended a synthetic user/assistant pair to the source timeline.

    For these adapters nonnegative positions belong to the transcript. Negative positions
    are a separate, locally authored sequence, newest first. Keep stable IDs for
    recall, tombstones and transfers. Never classify on acknowledgement text alone.
    """
    if db.execute("PRAGMA user_version").fetchone()[0]:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        pairs = db.execute("""SELECT u.cid,u.id,a.id FROM messages a
            JOIN messages u ON u.cid=a.cid AND u.pos=a.pos-1 AND u.batch=a.batch
            JOIN conversations c ON c.cid=a.cid JOIN imports i ON i.id=a.batch
            WHERE a.role='assistant' AND a.body IN ('已记录更正。','Correction recorded.')
              AND a.active=1 AND a.pos>0 AND u.active=1 AND u.role='user'
              AND i.filename=c.source AND a.parent=u.node AND a.original_ts=u.original_ts
              AND a.ts>=0 AND a.revision=1 AND u.revision=1
              AND length(a.node)=32 AND length(u.node)=32 AND a.node<>u.node
              AND substr(a.node,13,1)='4' AND substr(u.node,13,1)='4'
              AND a.node NOT GLOB '*[^0-9a-f]*' AND u.node NOT GLOB '*[^0-9a-f]*'
              AND (u.body GLOB '更正*' OR u.body GLOB '纠正*' OR u.body GLOB '修正*'
                   OR u.body LIKE 'correction%' OR u.body LIKE 'update%' OR u.body LIKE 'actually%')
              AND (c.source GLOB 'web:*' OR c.source GLOB 'adapter:coding-chat*')
              AND (SELECT count(*) FROM messages b WHERE b.cid=a.cid AND b.batch=a.batch)=2
            ORDER BY a.rowid""").fetchall()
        for cid, uid, aid in pairs:
            # Live coding sessions may already have continued after this pair.
            db.execute("""UPDATE messages SET parent=(SELECT parent FROM messages WHERE id=?)
                          WHERE cid=? AND parent=(SELECT node FROM messages WHERE id=?)""",
                       (uid, cid, aid))
            db.execute("UPDATE messages SET parent=NULL,pos=? WHERE id=?", (_next_note(db, cid), uid))
            db.execute("UPDATE messages SET active=0,pos=-1 WHERE id=?", (aid,))
        db.execute("PRAGMA user_version=1")


def _next_note(db, cid):
    return db.execute("SELECT coalesce(min(pos),0)-1 FROM messages WHERE cid=? AND active=1 AND pos<0",
                      (cid,)).fetchone()[0]


class Archive:
    def __init__(self, path: Path, copy_hashes=()):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.copy_hashes = set(copy_hashes)
        with closing(self._connect()) as db:
            try:
                db.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            db.executescript(_SCHEMA)
            _migrate_schema(db)
            _separate_legacy_corrections(db)

    @staticmethod
    def message_id(cid: str, node_or_key: str) -> str:
        return _key(cid, node_or_key)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5.0)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        return db

    @staticmethod
    def _edit_profile(db, project, name, expected):
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT updated_at FROM profile_entries WHERE project=? AND name=?",
                         (project, name)).fetchone()
        current = row[0] if row else None
        if expected is not ... and current != expected:
            raise ValueError("Profile changed. Refresh before editing.")
        # A manual edit takes ownership, even if the text has not changed.
        db.execute("DELETE FROM profile_origins WHERE project=? AND name=?", (project, name))
        return _timestamp(current) if current is not None else None

    def set_profile(self, project, name, value, triggers, days=None, *, expected_updated_at=...):
        """Store an explicit user preference, separate from searchable chat history."""
        if not isinstance(triggers, list) or len(triggers) > 8:
            raise ValueError("Expected at most eight trigger phrases")
        for text, limit in [(name, 32), (value, 160), *((t, 40) for t in triggers)]:
            if len(_line(text)) > limit or "ctx_inject" in text.casefold():
                raise ValueError(f"Expected up to {limit} characters without injection markers")
        if days is not None and (type(days) is not int or days < 1):
            raise ValueError("Expected a positive number of days")
        now = datetime.now(timezone.utc)
        expires = int(now.timestamp()) + days*86400 if days else None
        if expires and expires > 2**63 - 1:
            raise ValueError("Expiration exceeds the supported range")
        with closing(self._connect()) as db, db:
            current = self._edit_profile(db, project, name, expected_updated_at)
            # Recreating a key must produce a newer revision, even on a coarse
            # system clock or after a deletion synced from another device.
            deleted = db.execute("SELECT through_ts FROM profile_tombstones WHERE project=? AND name_key=?",
                                 (project, _key("profile", name))).fetchone()
            latest = max(current or 0, deleted[0] if deleted else 0)
            if _timestamp(now.isoformat()) <= latest:
                now = datetime.fromtimestamp((latest + 1) / 1_000_000, timezone.utc)
            db.execute("INSERT OR REPLACE INTO profile_entries "
                       "(project,name,value,triggers,updated_at,expires_at) VALUES (?,?,?,?,?,?)",
                       (project, name, value, json.dumps(triggers), now.isoformat(), expires))
        return dict(saved=True, name=name, expires_at=expires)

    def list_profile(self, project):
        now = int(datetime.now(timezone.utc).timestamp())
        with closing(self._connect()) as db:
            rows = db.execute("""SELECT p.*, o.mid IS NOT NULL AS automatic,
                            CASE WHEN o.mid IS NOT NULL THEN
                            (CASE WHEN c.source LIKE 'web:gemini:%' THEN 'Gemini' ELSE 'ChatGPT' END)
                            || ' · ' || substr(c.title,1,48) END AS source
                            FROM profile_entries p LEFT JOIN profile_origins o USING(project,name)
                            LEFT JOIN messages m ON o.mid=m.id
                            LEFT JOIN conversations c ON c.cid=m.cid AND c.project=p.project
                            WHERE p.project=? ORDER BY p.name""", (project,))
            return [dict(row, triggers=json.loads(row["triggers"]), automatic=bool(row["automatic"]),
                         expired=row["expires_at"] is not None and row["expires_at"] <= now)
                    for row in rows]

    def forget_profile(self, project, name, *, expected_updated_at=...):
        with closing(self._connect()) as db, db:
            current = self._edit_profile(db, project, name, expected_updated_at)
            if current is not None:
                # Preserve just a key and the last forgotten revision, never the
                # label or value. A later independent edit must survive old ZIPs.
                db.execute("""INSERT INTO profile_tombstones VALUES (?,?,?)
                              ON CONFLICT(project,name_key) DO UPDATE SET
                              through_ts=max(through_ts,excluded.through_ts)""",
                           (project, _key("profile", name), current))
                db.execute("DELETE FROM profile_entries WHERE project=? AND name=?", (project, name))
        return dict(removed=current is not None)

    def upsert_container(self, source_prefix: str, container_id: str, container_type: str, name: str,
                         *, meta: dict | None = None, updated_at: int | None = None, connection=None) -> dict:
        clean_prefix = _clean_meta_str(source_prefix, 180, required=True)
        clean_id = _clean_meta_str(container_id, 160, required=True)
        clean_type = _clean_meta_str(container_type, 40, required=True)
        clean_name = _clean_meta_str(name, 180, required=True)
        now_us = updated_at if updated_at is not None else round(datetime.now(timezone.utc).timestamp() * 1_000_000)
        with (closing(self._connect()) if connection is None else nullcontext(connection)) as db, (
                db if connection is None else nullcontext()):
            if connection is None:
                db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT name,meta_json,updated_at FROM platform_containers WHERE source_prefix=? AND container_id=?",
                (clean_prefix, clean_id),
            ).fetchone()
            if (updated_at is not None and existing and existing["updated_at"] is not None
                    and updated_at <= existing["updated_at"]):
                return {"container_id": clean_id, "name": existing["name"], "backfilled": 0}
            meta_json = _merge_meta_json(existing["meta_json"] if existing else None, meta, max_bytes=8192)
            db.execute(
                """INSERT INTO platform_containers(source_prefix,container_id,container_type,name,meta_json,updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(source_prefix,container_id) DO UPDATE SET
                   container_type=excluded.container_type,
                   name=excluded.name,
                   meta_json=COALESCE(excluded.meta_json, platform_containers.meta_json),
                   updated_at=excluded.updated_at""",
                (clean_prefix, clean_id, clean_type, clean_name, meta_json, now_us),
            )
            previous = existing["name"] if existing and existing["name"] != clean_name else None
            cur = db.execute(
                """UPDATE conversation_meta
                   SET container_name=?,container_type=coalesce(nullif(container_type,''),?)
                   WHERE container_id=? AND (container_name IS NULL OR container_name='' OR container_name=?)
                     AND EXISTS (SELECT 1 FROM conversations c WHERE c.cid=conversation_meta.cid
                                 AND (c.source=? OR instr(c.source,? || ':')=1))""",
                (clean_name, clean_type, clean_id, previous, clean_prefix, clean_prefix),
            )
            backfilled = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        return {"container_id": clean_id, "name": clean_name, "backfilled": backfilled}

    def upsert_conversation_meta(self, cid: str, *, source: str | None = None, snapshot_ts: int | None = None,
                                 raw_external_id: str | None = None, platform: str | None = None,
                                 container_id: str | None = None, container_name: str | None = None,
                                 container_type: str | None = None, workspace_path: str | None = None,
                                 branch: str | None = None, model: str | None = None,
                                 source_url: str | None = None, parent_external_id: str | None = None,
                                 features: list[str] | tuple[str, ...] | set[str] | None = None,
                                 meta: dict | None = None, meta_version: int = CURRENT_META_VERSION,
                                 connection=None) -> dict:
        clean_cid = _clean_meta_str(cid, 160, required=True)
        if snapshot_ts is not None and (type(snapshot_ts) is not int or not -2**63 <= snapshot_ts < 2**63):
            raise ValueError("Invalid snapshot_ts")
        if type(meta_version) is not int or not 0 <= meta_version < 2**63:
            raise ValueError("Invalid meta_version")
        clean_source = _clean_meta_str(source, 180)
        incoming = {
            "raw_external_id": _clean_meta_str(raw_external_id, _META_FIELD_LIMITS["raw_external_id"]),
            "platform": _clean_meta_str(platform, _META_FIELD_LIMITS["platform"]),
            "container_id": _clean_meta_str(container_id, _META_FIELD_LIMITS["container_id"]),
            "container_name": _clean_meta_str(container_name, _META_FIELD_LIMITS["container_name"]),
            "container_type": _clean_meta_str(container_type, _META_FIELD_LIMITS["container_type"]),
            "workspace_path": _clean_meta_str(workspace_path, _META_FIELD_LIMITS["workspace_path"]),
            "branch": _clean_meta_str(branch, _META_FIELD_LIMITS["branch"]),
            "model": _clean_meta_str(model, _META_FIELD_LIMITS["model"]),
            "source_url": _source_url(_clean_meta_str(source_url, _META_FIELD_LIMITS["source_url"])),
            "parent_external_id": _clean_meta_str(parent_external_id, _META_FIELD_LIMITS["parent_external_id"]),
        }
        in_features = _parse_features(_normalize_features(features))
        with (closing(self._connect()) if connection is None else nullcontext(connection)) as db, (
                db if connection is None else nullcontext()):
            if connection is None:
                db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM conversation_meta WHERE cid=?", (clean_cid,)).fetchone()
            moved = bool(existing and incoming["container_id"] and incoming["container_id"] != existing["container_id"])
            eff_container_id = incoming["container_id"] or (existing["container_id"] if existing else None)
            eff_container_name = incoming["container_name"] or (existing["container_name"] if existing and not moved else None)
            if eff_container_id and not eff_container_name:
                src_row = db.execute("SELECT source FROM conversations WHERE cid=?", (clean_cid,)).fetchone()
                clean_source = src_row["source"] if src_row else clean_source
                if clean_source:
                    c_row = db.execute(
                        """SELECT name, container_type FROM platform_containers
                           WHERE container_id=?
                             AND (source_prefix=? OR instr(?,source_prefix || ':')=1)
                           ORDER BY length(source_prefix) DESC LIMIT 1""",
                        (eff_container_id, clean_source, clean_source),
                    ).fetchone()
                    if c_row:
                        incoming["container_name"] = c_row["name"]
                        if not incoming["container_type"] and not (existing and not moved and existing["container_type"]):
                            incoming["container_type"] = c_row["container_type"]

            merged_fields = {}
            for k in _META_FIELD_LIMITS:
                old_val = existing[k] if existing and k in existing.keys() else None
                if moved and k in ("container_name", "container_type", "source_url"):
                    old_val = None
                merged_fields[k] = incoming[k] if incoming[k] is not None else old_val

            old_snap = existing["snapshot_ts"] if existing else None
            if snapshot_ts is not None and old_snap is not None:
                merged_snap = max(old_snap, snapshot_ts)
            else:
                merged_snap = snapshot_ts if snapshot_ts is not None else old_snap

            old_features = _parse_features(existing["features"]) if existing else []
            merged_features_str = _normalize_features(set(old_features) | set(in_features))
            merged_meta_json = _merge_meta_json(existing["meta_json"] if existing else None, meta, max_bytes=8192)
            old_ver = existing["meta_version"] if existing and existing["meta_version"] is not None else 0
            merged_ver = max(old_ver, meta_version)

            db.execute(
                """INSERT INTO conversation_meta(
                       cid, snapshot_ts, raw_external_id, platform, container_id, container_name,
                       container_type, workspace_path, branch, model, source_url,
                       parent_external_id, features, meta_json, meta_version
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(cid) DO UPDATE SET
                       snapshot_ts=excluded.snapshot_ts,
                       raw_external_id=excluded.raw_external_id,
                       platform=excluded.platform,
                       container_id=excluded.container_id,
                       container_name=excluded.container_name,
                       container_type=excluded.container_type,
                       workspace_path=excluded.workspace_path,
                       branch=excluded.branch,
                       model=excluded.model,
                       source_url=excluded.source_url,
                       parent_external_id=excluded.parent_external_id,
                       features=excluded.features,
                       meta_json=excluded.meta_json,
                       meta_version=excluded.meta_version""",
                (
                    clean_cid, merged_snap,
                    merged_fields["raw_external_id"], merged_fields["platform"],
                    merged_fields["container_id"], merged_fields["container_name"],
                    merged_fields["container_type"], merged_fields["workspace_path"],
                    merged_fields["branch"], merged_fields["model"],
                    merged_fields["source_url"], merged_fields["parent_external_id"],
                    merged_features_str, merged_meta_json, merged_ver,
                ),
            )
        return {
            "cid": clean_cid,
            "snapshot_ts": merged_snap,
            **merged_fields,
            "features": _parse_features(merged_features_str),
            "meta": json.loads(merged_meta_json) if merged_meta_json else {},
            "meta_version": merged_ver,
        }

    def upsert_message_meta(self, items: list[tuple[str, str | None, dict | None]], *, connection=None) -> int:
        if not items:
            return 0
        written = 0
        with (closing(self._connect()) if connection is None else nullcontext(connection)) as db, (
                db if connection is None else nullcontext()):
            if connection is None:
                db.execute("BEGIN IMMEDIATE")
            for mid, kind, meta in items:
                clean_mid = _clean_meta_str(mid, 160, required=True)
                clean_kind = _clean_meta_str(kind, 40)
                if clean_kind is None and not meta:
                    continue
                if not db.execute("SELECT 1 FROM messages WHERE id=?", (clean_mid,)).fetchone():
                    continue
                existing = db.execute("SELECT kind, meta_json FROM message_meta WHERE mid=?", (clean_mid,)).fetchone()
                merged_json = _merge_meta_json(existing["meta_json"] if existing else None, meta, max_bytes=4096)
                merged_kind = clean_kind or (existing["kind"] if existing else None)
                if merged_kind is None and merged_json is None:
                    continue
                db.execute(
                    "INSERT OR REPLACE INTO message_meta(mid, kind, meta_json) VALUES (?,?,?)",
                    (clean_mid, merged_kind, merged_json),
                )
                written += 1
        return written

    def get_conversation_meta(self, cid: str, *, connection=None) -> dict | None:
        clean_cid = _clean_meta_str(cid, 160, required=True)
        with (closing(self._connect()) if connection is None else nullcontext(connection)) as db:
            if not _has_table(db, "conversation_meta"):
                return None
            row = db.execute("SELECT * FROM conversation_meta WHERE cid=?", (clean_cid,)).fetchone()
            if not row:
                return None
            if not _has_meta_schema(db):
                return {
                    "cid": row["cid"],
                    "snapshot_ts": row["snapshot_ts"],
                    "raw_external_id": row["raw_external_id"] if "raw_external_id" in row.keys() else None,
                    "platform": None,
                    "container_id": None,
                    "container_name": None,
                    "container_type": None,
                    "workspace_path": None,
                    "branch": None,
                    "model": None,
                    "source_url": None,
                    "parent_external_id": None,
                    "features": [],
                    "meta": {},
                    "meta_version": 0,
                }
            return {
                "cid": row["cid"],
                "snapshot_ts": row["snapshot_ts"],
                "raw_external_id": row["raw_external_id"],
                "platform": row["platform"],
                "container_id": row["container_id"],
                "container_name": row["container_name"],
                "container_type": row["container_type"],
                "workspace_path": row["workspace_path"],
                "branch": row["branch"],
                "model": row["model"],
                "source_url": _source_url(row["source_url"]),
                "parent_external_id": row["parent_external_id"],
                "features": _parse_features(row["features"]),
                "meta": json.loads(row["meta_json"]) if row["meta_json"] else {},
                "meta_version": row["meta_version"] or 0,
            }

    def import_file(self, path: Path, project: str, *, binding=None) -> dict:
        path = Path(path)
        if binding is not None:
            if not isinstance(binding, str) or not re.fullmatch(r"[\w.-]{1,160}", binding):
                raise ValueError("Invalid ChatGPT account alias")
            if path.suffix.lower() == ".jsonl":
                raise ValueError("Use watch for account-bound Codex logs")

        def snapshots(stats):
            for source, snapshot in _snapshots(path, stats, include_meta=True):
                yield (source if binding is None else source + ":" + binding), snapshot

        return self._ingest(project, path.name, snapshots)

    def _ingest(self, project, filename, snapshots_for, *, append=False, finalize=None, preflight=None,
                auto_profile=False, connection=None):
        stats = dict(conversations=0, imported=0, updated=0, unchanged=0,
                     unsupported_parts=0, weak_ids=0, pending_tail=False, revoked=0, injected=0)
        # A multi-conversation import uses a single outer transaction but keeps
        # each conversation's batch cursor distinct for management pagination.
        with (closing(self._connect()) if connection is None else nullcontext(connection)) as db, (
                db if connection is None else nullcontext()):
            batch = db.execute('INSERT INTO imports(filename,project) VALUES (?,?)',
                                 (filename, project)).lastrowid
            if preflight is not None:
                preflight(db)
            revoked = {r[0] for r in db.execute("SELECT id FROM tombstones")}
            revoked_turns = {tuple(r) for r in db.execute(
                "SELECT source,session,role,digest FROM revoked_turns")}
            snapshots = iter(snapshots_for(stats))
            while True:
                try:
                    source, snap = next(snapshots)
                    if len(snap) == 4:
                        external, title, entries, conv_meta = snap
                    else:
                        external, title, entries = snap
                        conv_meta = None
                except StopIteration:
                    break
                except (AttributeError, TypeError, KeyError, zipfile.BadZipFile) as err:
                    raise ValueError("Malformed conversation or archive") from err
                cid = _key(source, external)
                session_key = _canonical_session(source, external)
                old = db.execute('SELECT project FROM conversations WHERE cid=?', (cid,)).fetchone()
                if old and old[0] != project:
                    raise ValueError("Conversation already bound to another project")
                db.execute("""INSERT INTO conversations VALUES (?,?,?,?,?)
                           ON CONFLICT(cid) DO UPDATE SET title=excluded.title""",
                           (cid, source, external, project, title))
                stats['conversations'] += 1
                supports_notes = _supports_notes(source)
                if not append:
                    db.execute('UPDATE messages SET active=0 WHERE cid=? AND (NOT ? OR pos>=0)', (cid, supports_notes))
                for key, parent, role, body, timestamp, pos, marked in entries:
                    mid = _key(cid, key)
                    if mid in revoked:
                        stats['revoked'] += 1
                        continue
                    old = db.execute('SELECT rowid,body,revision,injected,ts,pos FROM messages WHERE id=?',
                                     (mid,)).fetchone()
                    note = supports_notes and pos is not None and pos < 0
                    if old and supports_notes and note != (old["pos"] is not None and old["pos"] < 0):
                        raise ValueError("A local note cannot replace a source message")
                    if note:
                        pos = old["pos"] if old else _next_note(db, cid)
                    elif not old:
                        digest = _turn_digest(body)
                        turn_sources = (source, "adapter:coding-chat") if source.startswith("adapter:coding-chat:") else (source,)
                        if any((s, session_key, role, digest) in revoked_turns for s in turn_sources):
                            stats['revoked'] += 1
                            continue
                    injected = bool(marked or _is_copy(body, self.copy_hashes))
                    stats['injected'] += int(injected)
                    ts = _timestamp(timestamp) if timestamp is not None else -1
                    changed = not old or old['body'] != body
                    if not changed and old['injected'] and not injected:
                        # Losing the local packet registry must not resurface a known copy.
                        injected = True
                        stats['injected'] += 1
                    rev = old['revision'] + int(changed) if old else 1
                    if old and changed:
                        if not old["injected"]:
                            db.execute("""INSERT OR IGNORE INTO message_revisions(mid,revision,body,ts)
                                          VALUES(?,?,?,?)""", (mid, old['revision'], old['body'], old['ts']))
                        db.execute('DELETE FROM messages_fts WHERE rowid=?', (old['rowid'],))
                    stats['imported' if not old else 'updated' if changed else 'unchanged'] += 1
                    rid = db.execute("""INSERT OR REPLACE INTO messages
                        (rowid,id,cid,node,parent,role,body,normalized,ts,original_ts,pos,active,
                         injected,revision,batch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (old['rowid'] if old else None, mid, cid, key, parent, role, body,
                         _normalize(body), ts, timestamp, pos, pos is not None, injected, rev, batch)).lastrowid
                    if changed:
                        db.execute('INSERT INTO messages_fts(rowid,body,grams) VALUES(?,?,?)',
                                   (rid, body, _grams(body)))
                    if (auto_profile is True and append and not old and not injected and pos is not None and not note
                            and role == "user" and source.startswith(("web:gemini:", "web:chatgpt:"))):
                        from .auto_profile import maintain
                        maintain(db, project, mid, body)
                if conv_meta and _has_meta_schema(db):
                    msg_meta = conv_meta.get("message_meta")
                    meta_kwargs = {k: v for k, v in conv_meta.items() if k != "message_meta"}
                    self.upsert_conversation_meta(cid, source=source, connection=db, **meta_kwargs)
                    if msg_meta:
                        self.upsert_message_meta(msg_meta, connection=db)
            if finalize is not None:
                finalize(db)
            db.execute('UPDATE imports SET stats=? WHERE id=?', (json.dumps(stats), batch))
        return stats

    def search(self, query='', project=None, after=None, before=None, limit=10, cursor=None,
               role=None, source=None, *, allowed_sources=None,
               container=None, workspace=None, feature=None, branch=None, model=None):
        if not 1 <= limit <= 100:
            raise ValueError('Limit must be 1..100')
        query = _normalize(query.strip())
        c_val = container.strip() if isinstance(container, str) and container.strip() else None
        w_val = workspace.strip() if isinstance(workspace, str) and workspace.strip() else None
        f_val = (feature.strip().lower().replace("-", "_").replace(" ", "_")
                 if isinstance(feature, str) and feature.strip() else None)
        b_val = branch.strip() if isinstance(branch, str) and branch.strip() else None
        m_val = model.strip() if isinstance(model, str) and model.strip() else None
        has_struct_filter = any((c_val, w_val, f_val, b_val, m_val))

        with closing(self._connect()) as db:
            has_meta = _has_meta_schema(db)
            conditions = [_VISIBLE]
            args = []
            join = ''
            join_args = []
            rank = '0.0'
            if allowed_sources is not None:
                conditions.append("c.source IN (" + ",".join("?" for _ in allowed_sources) + ")")
                args.extend(allowed_sources)
            if has_meta:
                meta_cond = (
                    "SELECT c.cid FROM conversations c LEFT JOIN conversation_meta cm ON cm.cid=c.cid WHERE "
                    "instr(lower(coalesce(cm.container_name,'')),?)>0 "
                    "OR instr(lower(coalesce(cm.container_id,'')),?)>0 "
                    "OR instr(replace(lower(coalesce(cm.workspace_path,'')),char(92),'/'),?)>0 "
                    "OR instr(lower(coalesce(cm.branch,'')),?)>0 "
                    "OR instr(lower(coalesce(cm.model,'')),?)>0 "
                    "OR instr(lower(coalesce(c.title,'')),?)>0"
                )
                meta_args = [query, query, query.replace("\\", "/"), query, query, query]
                if re.fullmatch(r'[一-鿿]{2,}|[a-z0-9]+', query):
                    han = _HAN.fullmatch(query)
                    match = 'grams:"' + _grams(query) + '"' if han else 'body:"' + query + '"'
                    # A LEFT JOIN on the virtual table reruns MATCH per message.
                    # Find body hits once and add metadata-only hits per conversation.
                    verify = "AND instr(body.normalized,?)>0" if han else ""
                    body_join = "JOIN messages body ON body.rowid=f.rowid" if han else ""
                    join = f""" JOIN (
                        WITH matches AS (
                            SELECT f.rowid AS rid,f.rank AS score FROM messages_fts f {body_join}
                            WHERE messages_fts MATCH ? {verify}
                        )
                        SELECT rid,score FROM matches
                        UNION ALL
                        SELECT rowid,0.0 FROM messages WHERE cid IN ({meta_cond})
                          AND rowid NOT IN (SELECT rid FROM matches)
                    ) fts ON fts.rid=m.rowid """
                    join_args = [match, *([query] if han else []), *meta_args]
                    rank = 'fts.score'
                elif query:
                    conditions.append(f'(instr(m.normalized,?)>0 OR m.cid IN ({meta_cond}))')
                    args.extend([query, *meta_args])
                if c_val:
                    conditions.append("(cm.container_id=? OR instr(lower(coalesce(cm.container_name,'')),lower(?))>0)")
                    args.extend((c_val, c_val))
                if w_val:
                    w_norm = w_val.replace("\\", "/")
                    conditions.append("(instr(replace(lower(coalesce(cm.workspace_path,'')),char(92),'/'),lower(?))>0 "
                                      "OR instr(lower(coalesce(cm.container_name,'')),lower(?))>0)")
                    args.extend((w_norm, w_val))
                if f_val:
                    conditions.append("instr(coalesce(cm.features,''),?)>0")
                    args.append(f",{f_val},")
                if b_val:
                    conditions.append("(lower(coalesce(cm.branch,''))=lower(?) OR instr(lower(coalesce(cm.branch,'')),lower(?))>0)")
                    args.extend((b_val, b_val))
                if m_val:
                    conditions.append("instr(lower(coalesce(cm.model,'')),lower(?))>0")
                    args.append(m_val)
            else:
                if re.fullmatch(r'[一-鿿]{2,}|[a-z0-9]+', query):
                    han = _HAN.fullmatch(query)
                    match = 'grams:"' + _grams(query) + '"' if han else 'body:"' + query + '"'
                    join = ' JOIN messages_fts ON messages_fts.rowid=m.rowid '
                    conditions.append('messages_fts MATCH ?')
                    args.append(match)
                    rank = 'messages_fts.rank'
                    if han:
                        conditions.append("instr(m.normalized,?)>0")
                        args.append(query)
                elif query:
                    conditions.append("instr(m.normalized,?)>0")
                    args.append(query)
                if has_struct_filter:
                    # Include filters in fingerprint even on pre-upgrade DBs, then return empty hits.
                    conditions.append("0")
                    args.extend([v for v in (c_val, w_val, f_val, b_val, m_val) if v is not None])
            if after is not None or before is not None:
                conditions.append("m.ts<>-1")
            for term, val in [('c.project=?', project), ('c.source=?', source), ('m.role=?', role),
                              ('m.ts>=?', after), ('m.ts<?', before)]:
                if val is not None:
                    conditions.append(term)
                    args.append(_timestamp(val) if term.startswith('m.ts') else val)
            fingerprint = _key(conditions, [*join_args, *args])
            if cursor:
                try:
                    fp, score, ts, ident = json.loads(base64.urlsafe_b64decode(cursor))
                    if fp != fingerprint:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise ValueError('Invalid or mismatched cursor') from None
                conditions.append(f'({rank},-m.ts,m.id)>(?,?,?)')
                args.extend((score, -ts, ident))
            if not has_meta and has_struct_filter:
                return dict(hits=[], next_cursor=None)
            base_select = _SELECT_META if has_meta else _SELECT
            sql = (base_select.replace('SELECT ', f'SELECT {rank} AS score, ') + join
                   + ' WHERE ' + ' AND '.join(conditions) + ' ORDER BY score,m.ts DESC,m.id LIMIT ?')
            rows = db.execute(sql, [*join_args, *args, limit+1]).fetchall()
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit-1]
            mark = [fingerprint, last['score'], last['ts'], last['id']]
            next_cursor = base64.urlsafe_b64encode(json.dumps(mark).encode()).decode()
        return dict(hits=[_public(r) for r in rows[:limit]], next_cursor=next_cursor)

    def expand(self, message_id, radius=3, *, project=None, allowed_sources=None):
        if not 0 <= radius <= 50:
            raise ValueError('Radius must be 0..50')
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            has_meta = _has_meta_schema(db)
            where = ["m.id=?", _VISIBLE]
            args = [message_id]
            if project is not None:
                where.append("c.project=?")
                args.append(project)
            if allowed_sources is not None:
                where.append("c.source IN (" + ",".join("?" for _ in allowed_sources) + ")")
                args.extend(allowed_sources)
            anchor = db.execute("SELECT m.cid,m.pos FROM messages m JOIN conversations c "
                                "ON m.cid=c.cid WHERE " + " AND ".join(where), args).fetchone()
            if not anchor:
                raise ValueError('Message unavailable')
            base_select = _SELECT_META if has_meta else _SELECT
            sql = base_select + ' WHERE '+_VISIBLE+' AND m.cid=? AND m.pos'
            prev = db.execute(sql+'<? ORDER BY m.pos DESC LIMIT ?', (*anchor, radius)).fetchall()
            tail = db.execute(sql+'>=? ORDER BY m.pos LIMIT ?', (*anchor, radius+1)).fetchall()
        return dict(id=message_id, messages=[_public(r) for r in prev[::-1]+tail])

    def revoke(self, message_id, *, project=None, allowed_sources=None, connection=None):
        with (closing(self._connect()) if connection is None else nullcontext(connection)) as db, (
                db if connection is None else nullcontext()):
            if connection is None:
                db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT m.rowid,c.project,c.source,c.external_id,m.role,m.body,m.pos
                                FROM messages m JOIN conversations c ON m.cid=c.cid WHERE m.id=?""",
                             (message_id,)).fetchone()
            if (not row or (project is not None and row["project"] != project)
                    or (allowed_sources is not None and row["source"] not in allowed_sources)):
                raise ValueError('Message unavailable')
            db.execute("""DELETE FROM profile_entries WHERE (project,name) IN
                          (SELECT project,name FROM profile_origins WHERE mid=?)""", (message_id,))
            db.execute("DELETE FROM profile_origins WHERE mid=?", (message_id,))
            db.execute('INSERT INTO tombstones(id,project,source) VALUES(?,?,?)',
                       (message_id, row["project"], row["source"]))
            if row["pos"] is None or row["pos"] >= 0 or not _supports_notes(row["source"]):
                db.execute("""INSERT OR IGNORE INTO revoked_turns(source,session,role,digest,project)
                              VALUES(?,?,?,?,?)""",
                           (row["source"], _canonical_session(row["source"], row["external_id"]),
                            row["role"], _turn_digest(row["body"]), row["project"]))
            db.execute('DELETE FROM message_revisions WHERE mid=?', (message_id,))
            db.execute('DELETE FROM messages_fts WHERE rowid=?', (row[0],))
            db.execute('DELETE FROM web_originals WHERE mid=?', (message_id,))
            db.execute('DELETE FROM web_rich WHERE mid=?', (message_id,))
            if _has_table(db, "message_meta"):
                db.execute('DELETE FROM message_meta WHERE mid=?', (message_id,))
            db.execute('DELETE FROM messages WHERE id=?', (message_id,))
        return dict(revoked=message_id)
