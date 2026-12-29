"""Local extension options only. Scope and storage always come from the permit."""
from contextlib import closing
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from uuid import uuid4

from memory import exchange
from memory.coding import FILES

from memory.archive import (
    Archive,
    _STRUCTURAL_FIELDS,
    _has_meta_schema,
    _has_table,
    _key,
    _normalize,
    _parse_features,
)

_STUB_TITLE = re.compile(r"^(?:codex|claude|antigravity|opencode|chatgpt|gemini)(?:\s+[0-9a-f-]{8,})?$", re.I)


def _display_title(raw_title, first_user, site):
    title = (raw_title or "").strip()
    if title and not _STUB_TITLE.fullmatch(title):
        return title
    if first_user:
        line = " ".join(first_user.split()).strip()
        if line:
            return line if len(line) <= 60 else line[:59] + "…"
    return title or site


def _workspace_label(path):
    label_file = path.parent / "workspace-name"
    try:
        if label_file.is_file():
            text = " ".join(label_file.read_text(encoding="utf8").split()).strip()
            if text:
                return text[:80]
    except OSError:
        pass
    return None


def _thread(archive, project, sources, cid, after):
    # Imported threads can exceed the live page limit. Pack the position and
    # Unicode character offset into one JavaScript-safe cursor. Never use a
    # row offset: revoking an earlier turn must not skip the next message.
    stride = 1 << 32
    notes = isinstance(after, str) and re.fullmatch(r"notes:([1-9][0-9]{0,15})", after)
    if not isinstance(cid, str) or (not notes and (type(after) is not int or not 0 <= after < 2**53)):
        raise ValueError("Invalid thread cursor")
    position, offset = divmod(after if not notes else 0, stride)
    entries = []
    remaining = 940 * 1024  # Leave room for Chrome's 1 MiB native reply envelope.
    slots = ",".join("?" for _ in sources)
    with closing(archive._connect()) as db:
        db.execute("BEGIN")
        rich = _has_table(db, "web_rich")
        has_msg_meta = _has_table(db, "message_meta")
        rows = () if notes else db.execute(f"""SELECT m.id,m.role,m.body,m.pos FROM messages m
            JOIN conversations c ON c.cid=m.cid
            WHERE c.project=? AND c.source IN ({slots}) AND m.cid=? AND m.active=1
            AND m.injected=0 AND m.pos>=? ORDER BY m.pos LIMIT 101""",
            (project, *sources, cid, position))
        for row in rows:
            pos = row["pos"]
            start = offset if pos == position else 0
            if len(entries) == 100:
                return entries, pos * stride
            tree = None
            if rich and not start:
                saved = db.execute("SELECT content FROM web_rich WHERE mid=?", (row["id"],)).fetchone()
                if saved:
                    tree = json.loads(saved[0])
            # Bound the text independently of any rich content (up to 450 KiB).
            # Long messages continue with the same id in the next reply.
            end = min(start + 75000, len(row["body"]))
            item = dict(id=row["id"], role=row["role"], text=row["body"][start:end], rich=tree)
            if not start and has_msg_meta:
                mm = db.execute("SELECT kind,meta_json FROM message_meta WHERE mid=?", (row["id"],)).fetchone()
                if mm:
                    step_meta = {}
                    if mm["kind"]:
                        step_meta["kind"] = mm["kind"]
                    if mm["meta_json"]:
                        try:
                            step_meta["meta"] = json.loads(mm["meta_json"])
                        except ValueError:
                            pass
                    if step_meta:
                        item["step_meta"] = step_meta
            if not start and row["role"] in ("user", "assistant"):
                files = db.execute("""SELECT name,mime,length(content) AS size,digest
                    FROM web_originals JOIN web_blobs USING(digest) WHERE mid=?""", (row["id"],))
                originals = [dict(file) for file in files]
                if originals:
                    item["originals"] = originals
            size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode()) + 1
            if size > remaining:
                if not entries:
                    raise ValueError("Oversized rich message")
                return entries, pos * stride + start
            remaining -= size
            entries.append(item)
            if end < len(row["body"]):
                return entries, pos * stride + end
        # Local annotations have their own sequence. They don't take slots in
        # the platform transcript or masquerade as an answer from that platform.
        start_note = -int(notes[1]) if notes else -1
        for row in db.execute(f"""SELECT m.id,m.body,m.pos,m.original_ts,a.id AS anchor
            FROM messages m JOIN conversations c ON c.cid=m.cid
            LEFT JOIN messages a ON a.cid=m.cid AND a.node=m.parent AND a.pos>=0
               AND a.active=1 AND a.injected=0
            WHERE c.project=? AND c.source IN ({slots}) AND m.cid=? AND m.active=1
            AND m.injected=0 AND m.pos<=? ORDER BY m.pos DESC LIMIT 101""",
            (project, *sources, cid, start_note)):
            item = dict(id=row["id"], role="user", text=row["body"], local_note=True,
                        timestamp=row["original_ts"], anchor=row["anchor"])
            size = len(json.dumps(item, ensure_ascii=False).encode()) + 1
            if len(entries) == 100 or size > remaining:
                if not entries:
                    raise ValueError("Oversized annotation")
                return entries, f"notes:{-row['pos']}"
            entries.append(item)
            remaining -= size
    return entries, 0


def _thread_meta(archive, project, sources, cid):
    slots = ",".join("?" for _ in sources)
    with closing(archive._connect()) as db:
        if not _has_meta_schema(db):
            return None
        row = db.execute(
            f"""SELECT cm.container_id,cm.container_name,cm.container_type,cm.workspace_path,
                       cm.branch,cm.model,cm.source_url,cm.parent_external_id,cm.features
                FROM conversations c
                JOIN conversation_meta cm ON cm.cid=c.cid
                WHERE c.project=? AND c.source IN ({slots}) AND c.cid=? LIMIT 1""",
            (project, *sources, cid),
        ).fetchone()
        if not row:
            return None
        meta = {}
        for field in (*_STRUCTURAL_FIELDS, "parent_external_id"):
            if row[field]:
                meta[field] = row[field]
        feats = _parse_features(row["features"])
        if feats:
            meta["features"] = feats
        return meta or None


def _stores(permit):
    # A test/secondary native host must never expose the user's daily projects.
    folder = permit.database.parent
    if not exchange.same_path(folder, exchange.web_root()):
        return
    for root in exchange.projects(exchange.group(folder)):
        allowed = exchange.allowed_clients(root) & set(FILES)
        path = root / "personal.db"
        if allowed and not path.is_symlink() and exchange.same_path(path, path.resolve()):
            yield root.name + ":", path, allowed


def _client(source, filename, title):
    return exchange.source_client(source, filename, title)


def _project_key(source, cid, name, kind):
    # Native project IDs are local to one account and platform.
    return "project:" + _key(source, kind, cid or name) if cid or name else None


def _page(archive, project, sources, query, cursor, prefix="", clients=None, local_only=None, workspace=None,
          container=None, feature=None):
    # Compare UTC conversation time (falling back to capture time) across stores.
    slots = ",".join("?" for _ in sources)
    c_val = container.strip() if isinstance(container, str) and container.strip() else None
    f_val = (feature.strip().lower().replace("-", "_").replace(" ", "_")
             if isinstance(feature, str) and feature.strip() else None)
    if c_val and c_val.startswith("workspace:"):
        if not prefix or c_val != "workspace:" + prefix[:-1]:
            return
        c_val = None
    if prefix and c_val and c_val.startswith("project:"):
        return
    eff_container = None if c_val and workspace and c_val == workspace else c_val
    with closing(archive._connect()) as db:
        has_meta = _has_meta_schema(db)
        if not has_meta and (eff_container or f_val):
            return
        db.create_function("normalize", 1, _normalize)
        db.create_function("visible", 3, lambda s, f, t: not prefix or _client(s, f, t) in clients)
        if has_meta:
            extra_where = []
            extra_args = []
            if eff_container and eff_container.startswith("project:"):
                db.create_function("project_key", 4, _project_key, deterministic=True)
                extra_where.append("project_key(c.source,cm.container_id,cm.container_name,cm.container_type)=?")
                extra_args.append(eff_container)
            elif eff_container:
                extra_where.append("(cm.container_id=? OR cm.container_name=? OR cm.workspace_path=?)")
                extra_args.extend([eff_container] * 3)
            if f_val:
                extra_where.append("instr(coalesce(cm.features,''),?)>0")
                extra_args.append(f",{f_val},")
            filter_sql = (" AND " + " AND ".join(extra_where)) if extra_where else ""
            rows = db.execute(f"""WITH threads AS (
                SELECT c.cid,c.source,c.title,sum(m.pos>=0) AS turns,sum(m.pos<0) AS notes,
                    coalesce(max(CASE WHEN m.pos>=0 THEN m.batch END),max(m.batch)) AS batch,
                    max(CASE WHEN m.pos>=0 AND m.ts>=0 THEN m.ts END) AS msg_ts,
                    min(CASE WHEN m.role='user' AND m.pos>=0 THEN m.pos END) AS first_user_pos,
                    min(CASE WHEN ?<>'' AND instr(m.normalized,?) THEN m.pos END) AS hit,
                    cm.container_id,cm.container_name,cm.container_type,cm.workspace_path,
                    cm.branch,cm.model,cm.source_url,cm.features
                FROM messages m JOIN conversations c ON c.cid=m.cid
                LEFT JOIN conversation_meta cm ON cm.cid=c.cid
                WHERE c.project=? AND c.source IN ({slots}) AND m.active=1 AND m.injected=0{filter_sql}
                GROUP BY c.cid
                HAVING (?='' OR hit IS NOT NULL OR instr(normalize(c.title),?)
                    OR instr(normalize(coalesce(cm.container_name,'')),?)
                    OR instr(normalize(coalesce(cm.container_id,'')),?)
                    OR instr(normalize(coalesce(cm.branch,'')),?)
                    OR instr(normalize(coalesce(cm.model,'')),?)
                    OR instr(normalize(coalesce(cm.workspace_path,'')),?))),
                ranked AS (
                SELECT t.*,m.id AS matched,u.body AS first_user,i.filename,i.imported_at,
                    strftime('%Y-%m-%dT%H:%M:%SZ',i.imported_at) AS captured,
                    CASE WHEN t.msg_ts IS NOT NULL
                         THEN strftime('%Y-%m-%d %H:%M:%S',t.msg_ts/1000000.0,'unixepoch')
                         ELSE i.imported_at END AS sort_at,
                    CASE WHEN t.msg_ts IS NOT NULL
                         THEN strftime('%Y-%m-%dT%H:%M:%SZ',t.msg_ts/1000000.0,'unixepoch')
                         END AS chat_at
                FROM threads t JOIN imports i ON i.id=t.batch
                LEFT JOIN messages m ON m.cid=t.cid AND m.active=1 AND m.injected=0 AND m.pos=t.hit
                LEFT JOIN messages u ON u.cid=t.cid AND u.active=1 AND u.injected=0 AND u.pos=t.first_user_pos)
                SELECT * FROM ranked
                WHERE visible(source,filename,title) AND (sort_at,?,batch,cid)<(?,?,?,?)
                ORDER BY sort_at DESC,batch DESC,cid DESC LIMIT 21""",
                (query, query, project, *sources, *extra_args,
                 query, query, query, query, query, query, query, prefix, *cursor)).fetchall()
        else:
            rows = db.execute(f"""WITH threads AS (
                SELECT c.cid,c.source,c.title,sum(m.pos>=0) AS turns,sum(m.pos<0) AS notes,
                    coalesce(max(CASE WHEN m.pos>=0 THEN m.batch END),max(m.batch)) AS batch,
                    max(CASE WHEN m.pos>=0 AND m.ts>=0 THEN m.ts END) AS msg_ts,
                    min(CASE WHEN m.role='user' AND m.pos>=0 THEN m.pos END) AS first_user_pos,
                    min(CASE WHEN ?<>'' AND instr(m.normalized,?) THEN m.pos END) AS hit
                FROM messages m JOIN conversations c ON c.cid=m.cid
                WHERE c.project=? AND c.source IN ({slots}) AND m.active=1 AND m.injected=0
                GROUP BY c.cid
                HAVING (?='' OR hit IS NOT NULL OR instr(normalize(c.title),?))),
                ranked AS (
                SELECT t.*,m.id AS matched,u.body AS first_user,i.filename,i.imported_at,
                    strftime('%Y-%m-%dT%H:%M:%SZ',i.imported_at) AS captured,
                    CASE WHEN t.msg_ts IS NOT NULL
                         THEN strftime('%Y-%m-%d %H:%M:%S',t.msg_ts/1000000.0,'unixepoch')
                         ELSE i.imported_at END AS sort_at,
                    CASE WHEN t.msg_ts IS NOT NULL
                         THEN strftime('%Y-%m-%dT%H:%M:%SZ',t.msg_ts/1000000.0,'unixepoch')
                         END AS chat_at
                FROM threads t JOIN imports i ON i.id=t.batch
                LEFT JOIN messages m ON m.cid=t.cid AND m.active=1 AND m.injected=0 AND m.pos=t.hit
                LEFT JOIN messages u ON u.cid=t.cid AND u.active=1 AND u.injected=0 AND u.pos=t.first_user_pos)
                SELECT * FROM ranked
                WHERE visible(source,filename,title) AND (sort_at,?,batch,cid)<(?,?,?,?)
                ORDER BY sort_at DESC,batch DESC,cid DESC LIMIT 21""",
                (query, query, project, *sources, query, query, prefix, *cursor)).fetchall()
    for row in rows:
        key = (row["sort_at"], prefix, row["batch"], row["cid"])
        site = _client(row["source"], row["filename"], row["title"]) if prefix else row["source"].split(":")[1]
        entry = dict(id=prefix + row["cid"], title=_display_title(row["title"], row["first_user"], site),
                     count=row["turns"], notes=row["notes"], match=prefix + row["matched"] if row["matched"] else None,
                     updated_at=row["captured"], chat_at=row["chat_at"], site=site)
        if workspace:
            entry["workspace"] = workspace
        if local_only and row["source"] in local_only:
            entry["local_only"] = True
        if has_meta:
            for field in _STRUCTURAL_FIELDS:
                if row[field]:
                    entry[field] = row[field]
            feats = _parse_features(row["features"])
            if feats:
                entry["features"] = feats
        yield key, entry


def _store_facets(archive, project, sources, container_counts, feature_counts,
                  prefix="", clients=None, workspace=None):
    slots = ",".join("?" for _ in sources)
    with closing(archive._connect()) as db:
        has_meta = _has_meta_schema(db)
        if not has_meta and not workspace:
            return
        db.create_function("visible", 3, lambda s, f, t: not prefix or _client(s, f, t) in clients)
        if has_meta:
            rows = db.execute(
                f"""WITH active_c AS (
                    SELECT c.cid,c.source,c.title,max(m.batch) AS batch
                    FROM messages m JOIN conversations c ON c.cid=m.cid
                    WHERE c.project=? AND c.source IN ({slots}) AND m.active=1 AND m.injected=0
                    GROUP BY c.cid)
                    SELECT a.source,a.title,i.filename,
                           cm.container_id,cm.container_name,cm.container_type,cm.features
                    FROM active_c a JOIN imports i ON i.id=a.batch
                    LEFT JOIN conversation_meta cm ON cm.cid=a.cid
                    WHERE visible(a.source,i.filename,a.title)""",
                (project, *sources),
            ).fetchall()
        else:
            rows = db.execute(
                f"""WITH active_c AS (
                    SELECT c.cid,c.source,c.title,max(m.batch) AS batch
                    FROM messages m JOIN conversations c ON c.cid=m.cid
                    WHERE c.project=? AND c.source IN ({slots}) AND m.active=1 AND m.injected=0
                    GROUP BY c.cid)
                    SELECT a.source,a.title,i.filename
                    FROM active_c a JOIN imports i ON i.id=a.batch
                    WHERE visible(a.source,i.filename,a.title)""",
                (project, *sources),
            ).fetchall()
    for row in rows:
        cid = row["container_id"] if has_meta else None
        cname = row["container_name"] if has_meta else None
        ctype = row["container_type"] if has_meta else None
        if prefix:
            c_key, c_label = "workspace:" + prefix[:-1], workspace or cname or cid
            ctype, platform = "workspace", ""
        else:
            c_key, c_label = _project_key(row["source"], cid, cname, ctype), cname or cid
            platform = row["source"].split(":")[1]
        if c_key and c_label:
            slot = container_counts.setdefault(c_key, dict(id=c_key, name=c_label, type=ctype,
                                                          platform=platform, count=0))
            slot["count"] += 1
        if has_meta:
            for feat in _parse_features(row["features"]):
                feature_counts[feat] = feature_counts.get(feat, 0) + 1


def _history(permit, archive, sources, site, query, before, local_only=None,
             container=None, feature=None):
    if site not in ("", *sources, *FILES) or not isinstance(query, str) or len(query) > 160:
        raise ValueError("Invalid search")
    if container is not None and (not isinstance(container, str) or len(container) > 160):
        raise ValueError("Invalid container filter")
    if feature is not None and (not isinstance(feature, str) or len(feature) > 40):
        raise ValueError("Invalid feature filter")
    if type(before) is int and before == 0:
        before = ["~", "", 0, ""]
    if (not isinstance(before, list) or len(before) != 4 or type(before[2]) is not int
            or not 0 <= before[2] < 2**53 or any(not isinstance(before[i], str)
            or len(before[i]) > 80 for i in (0, 1, 3))):
        raise ValueError("Invalid history cursor")
    query = _normalize(query.strip())
    rows = []
    container_counts = {}
    feature_counts = {}
    if not site or site in sources:
        allowed = sources[site] if site else [s for group in sources.values() for s in group]
        rows.extend(_page(archive, permit.project, allowed, query, before, local_only=local_only,
                          container=container, feature=feature))
        _store_facets(archive, permit.project, allowed, container_counts, feature_counts)
    if site not in sources:
        for prefix, path, clients in _stores(permit):
            if site and site not in clients:
                continue
            target_clients = {site} if site else clients
            coding_src = [exchange.chat_source(c) for c in sorted(target_clients)] + [exchange.CHAT]
            ws = _workspace_label(path)
            try:
                ext_arc = exchange.ExistingArchive(path)
                rows.extend(_page(ext_arc, "coding", coding_src,
                                  query, before, prefix, target_clients,
                                  workspace=ws, container=container, feature=feature))
                _store_facets(ext_arc, "coding", coding_src, container_counts, feature_counts,
                              prefix, target_clients, workspace=ws)
            except (OSError, sqlite3.Error, ValueError):
                continue  # An unavailable project should not hide other histories.
    rows.sort(key=lambda item: item[0], reverse=True)
    containers = sorted(container_counts.values(),
                        key=lambda c: (-c["count"], c["name"].casefold(), c["id"]))[:200]
    features = [
        dict(id=feat, count=count)
        for feat, count in sorted(feature_counts.items(), key=lambda x: (-x[1], x[0]))[:24]
    ]
    return dict(before=list(rows[19][0]) if len(rows) > 20 else 0,
                entries=[row for _, row in rows[:20]],
                facets=dict(containers=containers, features=features))


def _route(permit, identifier, thread):
    # Resolve opaque prefixes only through currently permitted local projects.
    prefix, _, key = identifier.partition(":")
    for tag, path, clients in _stores(permit):
        if tag != prefix + ":":
            continue
        coding_src = [exchange.chat_source(c) for c in sorted(clients)] + [exchange.CHAT]
        slots = ",".join("?" for _ in coding_src)
        archive = exchange.ExistingArchive(path)
        with closing(archive._connect()) as db:
            row = db.execute(f"""SELECT c.source,i.filename,c.title FROM messages m
                JOIN conversations c ON m.cid=c.cid JOIN imports i ON i.id=m.batch
                WHERE c.project='coding' AND c.source IN ({slots}) AND m.active=1 AND m.injected=0 AND """
                + ("c.cid=?" if thread else "m.id=?") + " ORDER BY m.batch DESC LIMIT 1",
                (*coding_src, key)).fetchone()
            if row and _client(*row) in clients:
                return tag, archive, key, [row[0]]
    raise ValueError("Coding history unavailable")


def _read_client_grant(path):
    if path.is_symlink():
        raise ValueError("Linked client grant")
    try:
        policy = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(policy, dict) or not policy or any(
            type(policy.get(flag, False)) is not bool for flag in ("disabled", "auto", "save", "capture")):
        raise ValueError("Invalid client grant")
    return policy


def _client_mode(policy):
    if not policy or (policy.get("disabled") and "auto" not in policy):
        return None
    if not policy.get("auto"):
        return "manual"
    return "capture" if policy.get("capture") else "recall"


def _client_status(path):
    try:
        policy = _read_client_grant(path)
    except (OSError, ValueError):
        return dict(enabled=False, capture=False, mode="unknown", resume_mode=None)
    resume = _client_mode(policy)
    mode = "off" if policy.get("disabled") or not resume else resume
    return dict(enabled=mode != "off", capture=mode == "capture", mode=mode, resume_mode=resume,
                manual_save=bool(policy.get("save") and mode in ("recall", "manual")))


def _read_data_ui_language(data_dir):
    try:
        lang_file = Path(data_dir) / "ui-language"
        if lang_file.is_file() and not lang_file.is_symlink():
            val = lang_file.read_text(encoding="utf8").strip()
            if val in ("zh-CN", "en"):
                return val
    except OSError:
        pass
    return "auto"


def _enable_dialog_hidpi():
    try:
        from tools.web_archive.ui_style import enable_hidpi, hide_console_window
        hide_console_window()
        enable_hidpi()
    except Exception:
        pass


def _bundled_extension_version():
    candidates = [Path(__file__).resolve().parent / "extension/manifest.json"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.insert(0, Path(meipass) / "tools/web_archive/extension/manifest.json")
    for path in candidates:
        try:
            if path.is_file() and not path.is_symlink():
                ver = json.loads(path.read_bytes()).get("version")
                if isinstance(ver, str) and ver.strip():
                    return ver.strip()
        except (OSError, ValueError, AttributeError):
            continue
    return None


def _resolve_authorized_containers(permit):
    resolved = 0
    try:
        from memory import backfill
        for db_path in (permit.database, *backfill._authorized_coding_dbs(exchange.home() / "coding")):
            try:
                arch = Archive(db_path)
                with closing(arch._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    resolved += backfill._resolve_containers(db, ("", ()))
            except (OSError, sqlite3.Error, ValueError):
                continue
    except (OSError, sqlite3.Error, ValueError):
        pass
    return resolved


def _coding_status(permit):
    base = exchange.home() / "coding"
    clients = {name: dict(_client_status(base / f"grant-{name}.json"), project_enabled=0, project_disabled=0)
               for name in FILES}
    workspaces = 0
    coding_conversations = 0
    coding_messages = 0
    scope = exchange.group(permit.database.parent)
    project_items = []
    if base.is_dir():
        for root in sorted(base.glob("*")):
            if not re.fullmatch("[0-9a-f]{64}", root.name) or root.resolve() != root or not root.is_dir():
                continue
            local_grants = 0
            for grant in root.glob("grant-*.json"):
                name = grant.stem.removeprefix("grant-")
                if name not in clients:
                    continue
                try:
                    local = _read_client_grant(grant)
                    if local:
                        local_grants += 1
                        clients[name]["project_disabled" if local.get("disabled") else "project_enabled"] += 1
                except (OSError, ValueError):
                    continue
            has_db = (root / "personal.db").is_file()
            try:
                pauses = exchange.project_pauses(root)
                paused = "capture_paused_us" in pauses
            except (OSError, ValueError):
                paused = True
            if has_db or local_grants or paused:
                project_items.append(dict(
                    id=root.name,
                    name=_workspace_label(root / "personal.db") or root.name[:12],
                    group=exchange.group(root),
                    resume_group=exchange.resume_group(root),
                    paused=paused,
                    active_clients=sorted(exchange.allowed_clients(root) & set(FILES)),
                ))
    for _, path, allowed_clients in _stores(permit):
        workspaces += 1
        coding_src = [exchange.chat_source(c) for c in sorted(allowed_clients)] + [exchange.CHAT]
        slots = ",".join("?" for _ in coding_src)
        try:
            with closing(exchange.ExistingArchive(path)._connect()) as db:
                row = db.execute(
                    f"""SELECT count(DISTINCT m.cid), count(m.id) FROM messages m
                        JOIN conversations c ON c.cid=m.cid
                        WHERE c.project='coding' AND c.source IN ({slots})
                        AND m.active=1 AND m.injected=0""",
                    coding_src,
                ).fetchone()
                if row:
                    coding_conversations += row[0] or 0
                    coding_messages += row[1] or 0
        except (OSError, sqlite3.Error, ValueError):
            continue
    web_conversations = 0
    web_messages = 0
    profiles = 0
    try:
        legacy_gpt = "web:chatgpt:" + permit.account if permit.chatgpt_digest else None
        web_srcs = [permit.web_source("chatgpt"), permit.web_source("gemini")]
        if legacy_gpt and legacy_gpt not in web_srcs:
            web_srcs.append(legacy_gpt)
        slots = ",".join("?" for _ in web_srcs)
        with closing(Archive(permit.database)._connect()) as db:
            row = db.execute(
                f"""SELECT count(DISTINCT m.cid), count(m.id) FROM messages m
                    JOIN conversations c ON c.cid=m.cid
                    WHERE c.project=? AND c.source IN ({slots})
                    AND m.active=1 AND m.injected=0""",
                (permit.project, *web_srcs),
            ).fetchone()
            if row:
                web_conversations, web_messages = row[0] or 0, row[1] or 0
            p_row = db.execute(
                "SELECT count(*) FROM profile_entries WHERE project=?", (permit.project,)
            ).fetchone()
            if p_row:
                profiles = p_row[0] or 0
    except (OSError, sqlite3.Error, ValueError):
        pass
    from memory.client_config import cli_spec
    try:
        cli_prefix = cli_spec(permit.database.parent.parent)["prefix"]
    except ValueError:
        cli_prefix = "mem-coding"
    if os.name == "nt" and cli_prefix.startswith('"'):
        cli_prefix = "& " + cli_prefix  # PowerShell requires & before a quoted command.
    from memory import __version__
    from memory.web_sync import legacy_chatgpt_stats, scan_downloads_exports
    legacy_info = legacy_chatgpt_stats(permit)
    detected_exports = [] if "MEMORY_HOME" in os.environ else scan_downloads_exports()
    return dict(
        app_version=__version__,
        bundled_extension_version=_bundled_extension_version(),
        ui_language=_read_data_ui_language(permit.database.parent),
        clients=clients,
        projects=project_items,
        workspaces=workspaces,
        group=scope,
        resume_group=exchange.resume_group(permit.database.parent),
        cli_prefix=cli_prefix,
        legacy_chatgpt=legacy_info,
        detected_exports=detected_exports,
        profile_settings=dict(
            auto_profile=bool(permit.policy.get("auto_profile")),
            profile_to=list(permit.profile_to),
            chatgpt_bound=bool((permit.chatgpt_digest or "").startswith("scope:")),
            chatgpt_profile=bool(permit.chatgpt_digest),
            gemini_bound=bool(permit.gemini_digest),
        ),
        stats=dict(
            web_conversations=web_conversations,
            web_messages=web_messages,
            coding_conversations=coding_conversations,
            coding_messages=coding_messages,
            profiles=profiles,
        ),
    )


def _append_correction(archive, project, sources, cid, text, anchor=None):
    clean = " ".join(str(text or "").split()).strip()
    if not 1 <= len(clean) <= 500 or "[ctx_inject" in clean.casefold():
        raise ValueError("Invalid correction text")
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", clean))
    if not re.match(r"^(?:更正|纠正|修正|correction|update|actually)", clean, re.I):
        clean = ("更正：" if has_cjk else "Correction: ") + clean
    slots = ",".join("?" for _ in sources)
    with closing(archive._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        conv = db.execute(
            f"SELECT source,external_id,title FROM conversations WHERE cid=? AND project=? AND source IN ({slots})",
            (cid, project, *sources),
        ).fetchone()
        if not conv:
            raise ValueError("Conversation unavailable")
        original = db.execute(
            "SELECT node FROM messages WHERE cid=? AND active=1 AND injected=0 AND pos>=0 AND role IN ('user','assistant') "
            "AND (? IS NULL OR id=?) LIMIT 1", (cid, anchor, anchor)).fetchone()
        if not original:
            raise ValueError("Conversation unavailable")
        now = datetime.now(timezone.utc).isoformat()
        uid = uuid4().hex
        entries = [(uid, original["node"] if anchor else None, "user", clean, now, -1, False)]
        archive._ingest(project, conv["source"],
                        lambda _: [(conv["source"], (conv["external_id"], conv["title"], entries))],
                        append=True, connection=db)
    return dict(id=_key(cid, uid), text=clean, timestamp=now)


def _configure(permit, clients, enabled):
    if not clients or "MEMORY_HOME" in os.environ:
        return {}
    from memory.client_config import configure_clients
    try:
        result = configure_clients(clients, install_root=permit.database.parent.parent, enabled=enabled)
    except (OSError, ValueError):
        result = {}
    # A filesystem error may include a private path. Return only outcome codes.
    return {name: result[name] if result.get(name) in ("configured", "removed", "skipped") else "error"
            for name in clients}


def manage(permit, event):
    if not permit.continuous or permit.policy.get("manage") is not True:
        raise ValueError("Local management not authorized")
    permit.check()
    project = permit.project
    legacy_chatgpt = "web:chatgpt:" + permit.account if permit.chatgpt_digest else None
    site_sources = {
        "chatgpt": [permit.web_source("chatgpt")] + ([legacy_chatgpt] if legacy_chatgpt else []),
        "gemini": [permit.web_source("gemini")],
    }
    local_only = {legacy_chatgpt} if legacy_chatgpt else set()
    allowed_sources = [s for group in site_sources.values() for s in group]
    archive = Archive(permit.database)
    action = event["action"]
    fields = set(event) - {"op", "action"}
    result = {"status": "managed"}
    prefix = ""
    key = event.get("id")
    if action in ("thread", "original", "revoke", "correct") and isinstance(key, str) and ":" in key:
        prefix, archive, key, allowed_sources = _route(permit, key, action in ("thread", "correct"))
        project = "coding"
    if action == "importHistory" and fields == {"language"} and event["language"] in ("zh-CN", "en"):
        from memory.history_dialog import show
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        # Only a local file picker can supply paths, never a browser message.
        show(event["language"])
    elif action == "codingStatus" and not fields:
        if exchange.same_path(permit.database.parent, exchange.web_root()):
            result.update(_coding_status(permit))
        else:
            result.update(clients={name: dict(enabled=False, capture=False) for name in FILES},
                          workspaces=0, group=exchange.group(permit.database.parent))
    elif action == "toggleCoding" and fields <= {"client", "enabled", "sync", "mode"} and {"client", "enabled"} <= fields:
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        client_name = event["client"]
        enabled = event["enabled"]
        if (not isinstance(client_name, str) or client_name not in FILES or type(enabled) is not bool
                or type(event.get("sync", False)) is not bool
                or ("mode" in fields and (not enabled or event["mode"] not in ("recall", "capture")))):
            raise ValueError("Invalid coding toggle")
        base = exchange.home() / "coding"
        grant_path = base / f"grant-{client_name}.json"
        policy = _read_client_grant(grant_path)
        if enabled:
            previous = _client_mode(policy)
            mode = event.get("mode", previous or ("recall" if policy else "capture"))
            result["configured"] = _configure(permit, [client_name], True)
            if result["configured"] and result["configured"][client_name] != "configured":
                result.update(_coding_status(permit))
                return result
            permit.check()
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Reconnecting restores the prior grant, including CLI read scopes
            # and separate manual-save permission. Only a mode change edits it.
            if not policy:
                policy = dict(archive=None, project=None, sources=None)
            if mode != previous:
                policy.update(auto=True, capture=mode == "capture", save=mode == "capture")
            policy.pop("disabled", None)
            policy["revision"] = uuid4().hex
            exchange.write_grant(grant_path, policy)
            if mode == "capture" and event.get("sync") is True:
                from memory.discovery import sync_authorized_history
                result["synced"] = sync_authorized_history(platforms=[client_name])
        else:
            if policy and not policy.get("disabled"):
                exchange.write_grant(grant_path, dict(policy, disabled=True, revision=uuid4().hex))
            result["configured"] = _configure(permit, [client_name], False)
        result.update(_coding_status(permit))
    elif action == "toggleProjectPause" and fields == {"workspace_id", "paused"}:
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        wid = event["workspace_id"]
        paused = event["paused"]
        if not isinstance(wid, str) or not re.fullmatch("[0-9a-f]{64}", wid) or type(paused) is not bool:
            raise ValueError("Invalid project pause request")
        root = exchange.home() / "coding" / wid
        if root.is_symlink() or not root.is_dir() or not exchange.same_path(root, root.resolve(strict=True)):
            raise ValueError("Workspace unavailable")
        exchange.set_project_pause(root, paused)
        result.update(_coding_status(permit))
    elif action == "setUiLanguage" and fields == {"language"}:
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        lang_val = event["language"]
        if lang_val not in ("auto", "zh-CN", "en"):
            raise ValueError("Invalid UI language")
        lang_file = permit.database.parent / "ui-language"
        if lang_file.is_symlink():
            raise ValueError("Invalid UI language path")
        if lang_val == "auto":
            lang_file.unlink(missing_ok=True)
        else:
            exchange._replace_text(lang_file, lang_val)
        result["ui_language"] = lang_val
    elif action == "setProjectGroup" and fields in ({"workspace_id", "enabled"}, {"workspace_id", "group"}):
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        wid = event["workspace_id"]
        if not isinstance(wid, str) or not re.fullmatch("[0-9a-f]{64}", wid):
            raise ValueError("Invalid project group request")
        root = exchange.home() / "coding" / wid
        if root.is_symlink() or not root.is_dir() or not exchange.same_path(root, root.resolve(strict=True)):
            raise ValueError("Workspace unavailable")
        if "enabled" in fields:
            if type(event["enabled"]) is not bool:
                raise ValueError("Invalid project sharing toggle")
            group_name = exchange.resume_group(root) if event["enabled"] else "private"
            if event["enabled"] and group_name == "private":
                raise ValueError("Missing previous group")
        else:
            group_name = event["group"]
        if not isinstance(group_name, str) or not exchange.GROUP.fullmatch(group_name):
            raise ValueError("Invalid sharing group")
        exchange.set_web_group(root, group_name)
        result.update(_coding_status(permit))
    elif action == "repairClients" and not fields:
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        status_now = _coding_status(permit)
        active_clients = [k for k, v in status_now["clients"].items() if v.get("enabled")]
        result["configured"] = _configure(permit, active_clients, True)
        result.update(_coding_status(permit))
    elif action == "migrateLegacyChatGPT" and not fields:
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        from memory.web_sync import migrate_legacy_chatgpt
        result["migrated"] = migrate_legacy_chatgpt(permit)
        result.update(_coding_status(permit))
    elif action == "importDetectedExport" and fields == {"path", "platform"}:
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        from memory.web_sync import import_detected_export
        result["imported"] = import_detected_export(permit, event["path"], event["platform"])
        result.update(_coding_status(permit))
    elif action == "setWebGroup" and fields in ({"group"}, {"enabled"}):
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        folder = permit.database.parent
        if "enabled" in fields:
            if type(event["enabled"]) is not bool:
                raise ValueError("Invalid sharing toggle")
            group_name = exchange.resume_group(folder) if event["enabled"] else "private"
            if event["enabled"] and group_name == "private":
                raise ValueError("Missing previous group")
        else:
            group_name = event["group"]
        if not isinstance(group_name, str) or not exchange.GROUP.fullmatch(group_name):
            raise ValueError("Invalid sharing group")
        exchange.set_web_group(folder, group_name)
        result.update(_coding_status(permit))
    elif action == "updateProfileSettings" and fields and fields <= {"auto_profile", "profile_to"}:
        from tools.web_archive.host import Permit, _atomic_replace
        updated = dict(permit.policy)
        if "auto_profile" in event:
            val = event["auto_profile"]
            if type(val) is not bool:
                raise ValueError("Invalid auto_profile")
            if val and not permit.gemini_digest:
                raise ValueError("Connect Gemini first to enable automatic profile maintenance")
            updated["auto_profile"] = val
        if "profile_to" in event:
            targets = event["profile_to"]
            if not isinstance(targets, list) or any(t not in ("chatgpt", "gemini") for t in targets):
                raise ValueError("Invalid profile sharing targets")
            clean_targets = list(dict.fromkeys(targets))
            if "gemini" in clean_targets and not permit.gemini_digest:
                raise ValueError("Connect Gemini first to share profile with Gemini")
            updated["profile_to"] = clean_targets
        raw = json.dumps(updated, indent=2).encode("utf8")
        if len(raw) > 8192:
            raise ValueError("Oversize permit")
        with NamedTemporaryFile(dir=permit.path.parent, delete=False) as stage:
            stage.write(raw)
        try:
            permit.check()
            _atomic_replace(stage.name, permit.path)
        finally:
            Path(stage.name).unlink(missing_ok=True)
        refreshed = Permit(permit.path, permit.policy["origin"])
        result.update(
            automatic=refreshed.policy.get("auto_profile") is True,
            sharing=refreshed.profile_to,
            bound=bool(refreshed.gemini_digest),
        )
        if exchange.same_path(refreshed.database.parent, exchange.web_root()):
            result.update(_coding_status(refreshed))
    elif action == "syncHistory" and not fields:
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        from memory.discovery import sync_authorized_history
        synced = sync_authorized_history()
        synced["containers_resolved"] = _resolve_authorized_containers(permit)
        result["synced"] = synced
    elif action == "backfillMetadata" and fields <= {"dry_run"}:
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        dry_run = event.get("dry_run", False)
        if type(dry_run) is not bool:
            raise ValueError("Invalid backfill request")
        from memory.backfill import backfill_all
        result["backfill"] = backfill_all(
            web_home=permit.database.parent,
            coding_home=exchange.home() / "coding",
            dry_run=dry_run,
            include_vault=False,
        )
        if not dry_run:
            result.update(_coding_status(permit))
    elif action == "exportArchive" and fields == {"language"} and event["language"] in ("zh-CN", "en"):
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        _enable_dialog_hidpi()
        import tkinter as tk
        from tkinter import filedialog
        from memory.export import export_zip
        stamp = datetime.now().strftime("%Y%m%d")
        root_win = tk.Tk()
        root_win.withdraw()
        try:
            root_win.attributes("-topmost", True)
            root_win.lift()
            root_win.focus_force()
            chosen = filedialog.asksaveasfilename(
                parent=root_win,
                title="导出 Memory 备份" if event["language"] == "zh-CN" else "Export Memory backup",
                defaultextension=".zip",
                initialfile=f"memory-export-{stamp}.zip",
                filetypes=[("ZIP archive", "*.zip")],
            )
        finally:
            root_win.destroy()
        if chosen:
            manifest = export_zip(chosen, permit=permit)
            result.update(exported=True, counts=manifest["counts"])
        else:
            result.update(exported=False)
    elif action == "importSync" and fields == {"language"} and event["language"] in ("zh-CN", "en"):
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        _enable_dialog_hidpi()
        import tkinter as tk
        from tkinter import filedialog
        from memory.sync import import_sync_bundle
        root_win = tk.Tk()
        root_win.withdraw()
        try:
            root_win.attributes("-topmost", True)
            root_win.lift()
            root_win.focus_force()
            chosen = filedialog.askopenfilename(
                parent=root_win,
                title="选择其他设备的 Memory 备份/同步包" if event["language"] == "zh-CN" else "Select a Memory sync bundle from another device",
                filetypes=[("Memory ZIP", "*.zip")],
            )
        finally:
            root_win.destroy()
        if chosen:
            summary = import_sync_bundle(chosen, permit=permit, apply=True)
            result.update(imported=True, summary=summary)
        else:
            result.update(imported=False)
    elif action == "syncFolder" and fields == {"language"} and event["language"] in ("zh-CN", "en"):
        if not exchange.same_path(permit.database.parent, exchange.web_root()):
            raise ValueError("Archive mismatch")
        _enable_dialog_hidpi()
        import tkinter as tk
        from tkinter import filedialog
        from memory.sync import sync_folder
        root_win = tk.Tk()
        root_win.withdraw()
        try:
            root_win.attributes("-topmost", True)
            root_win.lift()
            root_win.focus_force()
            chosen = filedialog.askdirectory(
                parent=root_win,
                title="选择共享同步文件夹（如 OneDrive / Syncthing / U 盘）" if event["language"] == "zh-CN" else "Select shared sync folder (e.g. OneDrive, Syncthing, USB)",
                mustexist=False,
            )
        finally:
            root_win.destroy()
        if chosen:
            summary = sync_folder(chosen, permit=permit)
            result.update(synced=True, summary=summary)
        else:
            result.update(synced=False)
    elif action == "correct" and fields in ({"id", "text"}, {"id", "text", "anchor"}):
        if prefix:
            archive = Archive(archive.path)
        anchor = event.get("anchor")
        if anchor is not None:
            if not isinstance(anchor, str) or not anchor.startswith(prefix):
                raise ValueError("Invalid note reference")
            anchor = anchor[len(prefix):]
        entry = _append_correction(archive, project, allowed_sources, key, event["text"], anchor)
        entry["id"] = prefix + entry["id"]
        result["correction"] = entry
    elif action == "list" and not fields:
        entries = archive.list_profile(project)
        slots = ",".join("?" for _ in allowed_sources)
        with closing(archive._connect()) as db:
            quotes = {(r["name"], r["updated_at"]): r["body"] for r in db.execute(f"""
                SELECT p.name,p.updated_at,m.body FROM profile_entries p
                JOIN profile_origins o USING(project,name) JOIN messages m ON m.id=o.mid
                JOIN conversations c ON c.cid=m.cid
                WHERE p.project=? AND c.project=? AND c.source IN ({slots})
                AND m.active=1 AND m.injected=0 AND m.role='user'""", (project, project, *allowed_sources))}
        for entry in entries:
            entry["quote"] = quotes.get((entry["name"], entry["updated_at"]))
        result.update(project=project, bound=bool(permit.gemini_digest),
                      automatic=permit.policy.get("auto_profile") is True,
                      sharing=permit.profile_to, entries=[e for e in entries if not e["automatic"] or e["quote"]])
    elif action in ("save", "forget"):
        name, revision = event["name"], event["revision"]
        if not isinstance(name, str) or (revision is not None and not isinstance(revision, str)):
            raise ValueError("Invalid edit")
        if action == "save" and fields == {"name", "revision", "value", "triggers", "days"}:
            archive.set_profile(project, name, event["value"], event["triggers"], event["days"],
                                expected_updated_at=revision)
        elif action == "forget" and fields == {"name", "revision"} and revision:
            archive.forget_profile(project, name, expected_updated_at=revision)
        else:
            raise ValueError("Invalid profile operation")
    elif action == "history" and {"site", "query", "before"} <= fields <= {"site", "query", "before", "container", "feature"}:
        result.update(_history(permit, archive, site_sources, event["site"], event["query"],
                               event["before"], local_only=local_only,
                               container=event.get("container"), feature=event.get("feature")))
    elif action == "thread" and fields == {"id", "after"}:
        entries, after = _thread(archive, project, allowed_sources, key, event["after"])
        for entry in entries:
            entry["id"] = prefix + entry["id"]
            if entry.get("anchor"):
                entry["anchor"] = prefix + entry["anchor"]
        meta = _thread_meta(archive, project, allowed_sources, key)
        result.update(entries=entries, after=after)
        if meta:
            result["meta"] = meta
    elif action == "original" and fields == {"id", "digest", "offset"}:
        mid, digest, offset = key, event["digest"], event["offset"]
        if (not isinstance(mid, str) or not isinstance(digest, str)
                or type(offset) is not int or not 0 <= offset < 1024 * 1024):
            raise ValueError("Invalid original request")
        # Recheck the live relationship on every chunk, even for shared blobs.
        slots = ",".join("?" for _ in allowed_sources)
        with closing(archive._connect()) as db:
            row = db.execute(f"""SELECT substr(b.content,?,?),length(b.content)
                FROM web_originals o JOIN web_blobs b USING(digest)
                JOIN messages m ON m.id=o.mid JOIN conversations c ON c.cid=m.cid
                WHERE o.mid=? AND o.digest=? AND c.project=? AND c.source IN ({slots})
                AND m.role IN ('user','assistant') AND m.active=1 AND m.injected=0""",
                (offset + 1, 384 * 1024, mid, digest, project, *allowed_sources)).fetchone()
        if not row or offset >= row[1]:
            raise ValueError("Original unavailable")
        end = offset + len(row[0])
        result.update(data=base64.b64encode(row[0]).decode("ascii"), after=end if end < row[1] else 0)
    elif action == "revoke" and fields == {"id"}:
        if prefix:
            archive = Archive(archive.path)
        archive.revoke(key, project=project, allowed_sources=allowed_sources)
    else:
        raise ValueError("Unsupported manager request")
    return result
