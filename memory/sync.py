"""Local-first cross-device Memory sync and transfer over portable ZIP bundles or shared folders."""
import base64
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import zipfile

from . import exchange
from .archive import (
    Archive, _META_FIELD_LIMITS, _SCHEMA, _canonical_session, _clean_meta_str,
    _has_meta_schema, _has_table, _key, _sanitize_meta_value, _supports_notes,
    _timestamp, _turn_digest, _turn_revoked,
)
from .coding import FILES as CODING_FILES
from .coding_hooks import safe
from .export import MAX_JSON_BYTES, _coding_store_id, _web_target, device_identity, export_zip
from .hot import _line
from .mcp import ExistingArchive
from .originals import ImportOriginals, ORIGINAL_LIMIT


def _read_zip_json(zf, name, *, required=True):
    try:
        info = zf.getinfo(name)
    except KeyError:
        if required:
            raise ValueError(f"Missing {name} in Memory sync bundle")
        return None
    if info.file_size > MAX_JSON_BYTES:
        raise ValueError(f"{name} exceeds 256 MiB limit")
    return json.loads(zf.read(name))


def _apply_tombstones(archive, db, doc, totals, *, apply, web_scope):
    """Revoke in this store only, including when its last conversation disappeared."""
    mids = set(doc.get("ids", []))
    scopes = doc.get("id_scopes", {})
    turns = {}
    if web_scope:
        web_project, allowed, partial = web_scope
    for t in doc.get("turns", []):
        if web_scope and t["source"] not in allowed:
            totals["tombstones_deferred"] += 1
            continue
        key = (t["source"], t["session"], t["role"], t["digest"])
        if not db.execute("SELECT 1 FROM revoked_turns WHERE source=? AND session=? AND role=? AND digest=?",
                          key).fetchone():
            turns[key] = web_project if web_scope else t.get("project")
    if turns:
        # A capture and a later history import may use different nodes for the
        # same turn. Include the source and canonical session, never text alone.
        sessions = {t[:3] for t in turns}
        stale = []
        for mid, project, source, external, role, body, pos, revision in db.execute("""
                SELECT m.id,c.project,c.source,c.external_id,m.role,m.body,m.pos,NULL FROM messages m
                JOIN conversations c ON c.cid=m.cid
                UNION ALL
                SELECT m.id,c.project,c.source,c.external_id,m.role,r.body,m.pos,r.revision
                FROM message_revisions r JOIN messages m ON m.id=r.mid JOIN conversations c ON c.cid=m.cid"""):
            if _supports_notes(source) and pos is not None and pos < 0:
                continue
            key = (source, _canonical_session(source, external), role)
            if key not in sessions:
                continue
            turn = (*key, _turn_digest(body))
            if turn not in turns or turns[turn] not in (None, project):
                continue
            if revision is None:
                mids.add(mid)
            else:
                stale.append((mid, revision))
        if apply and stale:
            db.executemany("DELETE FROM message_revisions WHERE mid=? AND revision=?", stale)
    applied = len(turns)
    for mid in mids:
        if db.execute("SELECT 1 FROM tombstones WHERE id=?", (mid,)).fetchone():
            continue
        local = db.execute("""SELECT c.project,c.source FROM messages m
            JOIN conversations c ON c.cid=m.cid WHERE m.id=?""", (mid,)).fetchone()
        scope = scopes.get(mid, {})
        project, source = scope.get("project"), scope.get("source")
        if web_scope:
            project = web_project
            # Legacy IDs lack provenance. Use the local message when present,
            # otherwise defer a partial account match until bindings return.
            source = source or (local["source"] if local else None)
            if not allowed or (source not in allowed if source else partial):
                totals["tombstones_deferred"] += 1
                continue
        if local and source and (project, source) != tuple(local):
            totals["tombstones_deferred"] += 1
            continue
        applied += 1
        if apply:
            if local:
                archive.revoke(mid, connection=db)
            else:
                db.execute("INSERT INTO tombstones(id,project,source) VALUES(?,?,?)", (mid, project, source))
    if apply:
        db.executemany("INSERT OR IGNORE INTO revoked_turns(source,session,role,digest,project) VALUES(?,?,?,?,?)",
                       ((*key, project) for key, project in turns.items()))
    return applied


def _merge_profiles(db, items, forgotten, totals, origins, *, apply):
    if not items and not forgotten:
        return
    # ExistingArchive is read-only during preview, including for older schemas.
    deleted = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_tombstones'").fetchone():
        deleted = {(p, k): ts for p, k, ts in db.execute(
            "SELECT project,name_key,through_ts FROM profile_tombstones")}
    if forgotten:
        existing = {(p, _key("profile", name)): (name, _timestamp(updated)) for p, name, updated
                    in db.execute("SELECT project,name,updated_at FROM profile_entries")}
        for marker in forgotten:
            project, key, through = marker["project"], marker["name_key"], marker["through_ts"]
            if deleted.get((project, key), -1) >= through:
                continue
            deleted[project, key] = through
            totals["tombstones_applied"] += 1
            if apply:
                db.execute("INSERT OR REPLACE INTO profile_tombstones VALUES (?,?,?)", (project, key, through))
                current = existing.get((project, key))
                if current and current[1] <= through:
                    db.execute("DELETE FROM profile_origins WHERE project=? AND name=?", (project, current[0]))
                    db.execute("DELETE FROM profile_entries WHERE project=? AND name=?", (project, current[0]))
    now = int(datetime.now(timezone.utc).timestamp())
    for project, item in items:
        name, value = item.get("name"), item.get("value")
        triggers = item.get("triggers", [])
        expires = item.get("expires_at")
        updated = item.get("updated_at")
        automatic = item.get("automatic")
        mid = item.get("origin_id")
        if _timestamp(updated) <= deleted.get((project, _key("profile", name)), -1):
            continue
        if (not safe(value) or (expires is not None and expires <= now)
                or (automatic and (project, mid, item.get("origin_source")) not in origins)):
            totals["profiles_skipped"] += 1
            continue
        previous = db.execute("""SELECT p.updated_at, o.mid FROM profile_entries p
            LEFT JOIN profile_origins o USING(project,name)
            WHERE p.project=? AND p.name=?""", (project, name)).fetchone()
        if previous:
            if (automatic and not previous["mid"]) or _timestamp(updated) <= _timestamp(previous["updated_at"]):
                continue
            totals["profiles_updated"] += 1
        else:
            totals["profiles_added"] += 1
        if apply:
            db.execute("INSERT OR REPLACE INTO profile_entries "
                       "(project,name,value,triggers,updated_at,expires_at) VALUES (?,?,?,?,?,?)",
                       (project, name, value, json.dumps(triggers), updated, expires))
            db.execute("DELETE FROM profile_origins WHERE project=? AND name=?", (project, name))
            if automatic:
                db.execute("INSERT INTO profile_origins(project,name,mid) VALUES(?,?,?)",
                           (project, name, mid))


def _merge_conversations(archive, db, conversations, zf, totals, *, apply, containers):
    media = ImportOriginals(db if (apply or _has_table(db, "web_blobs")) else None, apply)
    origins = set()
    for project, source, conv in conversations:
        ext_id = conv["id"]
        title = str(conv.get("title") or conv.get("platform") or "Synced conversation")[:160]
        cid = _key(source, ext_id)
        bound = db.execute("SELECT project FROM conversations WHERE cid=?", (cid,)).fetchone()
        if bound and bound[0] != project:
            raise ValueError("Conversation already bound to another project")
        session_key = _canonical_session(source, ext_id)
        snapshot = conv.get("snapshot_ts")
        newer = False
        messages = conv["messages"]
        if source.startswith("web:chatgpt:") and ext_id.startswith("history-"):
            current = (db.execute("SELECT snapshot_ts FROM conversation_meta WHERE cid=?", (cid,)).fetchone()
                       if _has_table(db, "conversation_meta") else None)
            if current and current[0] is not None and (snapshot is None or snapshot < current[0]):
                # A device may annotate an older snapshot without editing the branch.
                messages = [m for m in messages if m.get("local_note")]
                totals["unchanged"] += len(conv["messages"]) - len(messages)
            newer = snapshot is not None and (not current or current[0] is None or snapshot > current[0])
            if newer and any(m.get("role") not in ("user", "assistant") or not safe(m.get("text"))
                             for m in conv["messages"]):
                # Never replace an intact local branch with an incomplete one.
                totals["skipped"] += len(conv["messages"])
                continue
        entries = []
        revisions = []
        history = []
        msg_meta_items = []
        changed_mids = set()
        accepted_transcript = False
        prev_node = None
        source_pos = -1
        for msg in messages:
            note = msg.get("local_note", False)
            if note and not _supports_notes(source):
                raise ValueError("Unexpected annotation source")
            if not note:
                source_pos += 1
            pos = -1 if note else source_pos
            role = msg.get("role")
            body = msg.get("text")
            if role not in ("user", "assistant", "tool") or not safe(body):
                totals["skipped"] += 1
                continue
            node = str(msg.get("node") or msg.get("id") or f"m{pos}")
            mid = _key(cid, node)
            if (db.execute("SELECT 1 FROM tombstones WHERE id IN (?,?)", (mid, str(msg.get("id")))).fetchone()
                    or not note and _turn_revoked(db, source, session_key, role, body)):
                totals["unchanged"] += 1
                continue
            old = db.execute("SELECT body,active,revision,injected,pos FROM messages WHERE id=?", (mid,)).fetchone()
            if old and _supports_notes(source) and note != (old["pos"] is not None and old["pos"] < 0):
                raise ValueError("Mismatched note and transcript")
            rev = msg.get("revision", 1)
            if old and ((not old["active"] and not newer) or old["injected"] or
                        (rev < old["revision"] and not newer) or
                        (old["body"] != body and rev <= old["revision"] and not newer)):
                # A stale snapshot cannot restore a removed branch or rewrite a newer decision.
                totals["unchanged"] += 1
                continue
            if not note:
                accepted_transcript = True
                if role == "user":
                    origins.add((project, mid, source))
            if old and old["body"] == body:
                totals["unchanged"] += 1
            else:
                totals["updated" if old else "imported"] += 1
                if apply and old:
                    db.execute("DELETE FROM web_rich WHERE mid=?", (mid,))
            if newer or not old or old["body"] != body:
                entries.append((node, msg.get("anchor") if note else prev_node,
                                role, body, msg.get("timestamp"), pos, False))
                changed_mids.add(mid)
            mm = msg.get("message_meta")
            if isinstance(mm, dict) and mm:
                msg_meta_items.append((mid, mm.get("kind"), mm.get("meta")))
            if note:
                continue
            rich_path = msg.get("rich_path")
            if source.startswith("web:") and rich_path == f"rich/{mid}.json":
                info = zf.getinfo(rich_path)
                if info.file_size <= 450 * 1024:
                    content = zf.read(info).decode("utf8")
                    tree = json.loads(content)
                    if apply and isinstance(tree, list) and tree and "[CTX_INJECT" not in content:
                        db.execute("INSERT OR REPLACE INTO web_rich VALUES(?,?)", (mid, content))
            if rev > 1 and (not old or rev >= old["revision"]):
                revisions.append((rev, mid))
                for prior in msg.get("previous_revisions", []):
                    if (isinstance(prior, dict) and type(prior.get("revision")) is int
                            and 0 < prior["revision"] < rev and safe(prior.get("body"))
                            and not _turn_revoked(db, source, session_key, role, prior["body"])
                            and isinstance(prior.get("replaced_at"), str)):
                        ts = prior.get("ts")
                        history.append((mid, prior["revision"], prior["body"],
                                        ts if type(ts) is int and -1 <= ts < 2**63 else -1,
                                        prior["replaced_at"]))
            for orig in msg.get("originals") or []:
                arc_path = orig.get("path") if isinstance(orig, dict) else None
                if not isinstance(arc_path, str) or not arc_path.startswith("originals/") or ".." in arc_path:
                    continue
                info = zf.getinfo(arc_path)
                mime = str(orig.get("mime") or "application/octet-stream")
                data_url = f"data:{mime};base64," + base64.b64encode(zf.read(info)).decode("ascii")
                if media.add(mid, dict(name=str(orig.get("name") or Path(arc_path).name),
                                       data=data_url)) == "originals":
                    totals["originals"] += 1
            prev_node = node
        if entries:
            totals["conversations"] += 1
            if apply:
                if newer:
                    # This timestamp belongs to a complete imported branch.
                    # Preserve later local corrections added in the manager.
                    db.execute("UPDATE messages SET active=0 WHERE cid=? AND pos>=0 AND ts<=?", (cid, snapshot))
                    db.execute(
                        "INSERT INTO conversation_meta(cid,snapshot_ts) VALUES(?,?) "
                        "ON CONFLICT(cid) DO UPDATE SET snapshot_ts=max(coalesce(snapshot_ts,0), excluded.snapshot_ts)",
                        (cid, snapshot),
                    )
                archive._ingest(project, source, lambda _: [(source, (ext_id, title, entries))],
                                append=True, connection=db)
        if apply and revisions:
            db.executemany("UPDATE messages SET revision=max(revision,?) WHERE id=?", revisions)
            db.executemany("INSERT OR IGNORE INTO message_revisions(mid,revision,body,ts,replaced_at) "
                           "VALUES(?,?,?,?,?)", history)
        if apply:
            pm = conv.get("platform_meta")
            current = (db.execute("SELECT snapshot_ts FROM conversation_meta WHERE cid=?", (cid,)).fetchone()
                       if _has_table(db, "conversation_meta") else None)
            stamp = pm.get("snapshot_ts", snapshot) if isinstance(pm, dict) else snapshot
            meta_fresh = not current or current[0] is None or (stamp is not None and stamp >= current[0])
            if accepted_transcript and pm and _has_meta_schema(db):
                if meta_fresh:
                    # Only a successfully merged transcript can authorize a
                    # container, and only for its exact source and ID.
                    container = containers.get((source, pm.get("container_id")))
                    if container:
                        resolved = archive.upsert_container(
                            source, container["container_id"], container["container_type"], container["name"],
                            meta=container.get("meta"), updated_at=container.get("updated_at") or 0,
                            connection=db,
                        )
                        pm = dict(pm, container_name=resolved["name"])
                    archive.upsert_conversation_meta(
                        cid,
                        source=source,
                        snapshot_ts=stamp,
                        raw_external_id=pm.get("raw_external_id"),
                        platform=pm.get("platform"),
                        container_id=pm.get("container_id"),
                        container_name=pm.get("container_name"),
                        container_type=pm.get("container_type"),
                        workspace_path=pm.get("workspace_path"),
                        branch=pm.get("branch"),
                        model=pm.get("model"),
                        source_url=pm.get("source_url"),
                        parent_external_id=pm.get("parent_external_id"),
                        features=pm.get("features"),
                        meta=pm.get("meta"),
                        meta_version=pm.get("meta_version", 1),
                        connection=db,
                    )
            if msg_meta_items and _has_table(db, "message_meta"):
                eligible_msg_meta = (
                    msg_meta_items if meta_fresh
                    else [item for item in msg_meta_items if item[0] in changed_mids]
                )
                if eligible_msg_meta:
                    archive.upsert_message_meta(eligible_msg_meta, connection=db)
    return origins


def _validate_platform_meta(pm):
    if pm is None:
        return
    if not isinstance(pm, dict):
        raise ValueError("Invalid platform_meta")
    for field, limit in _META_FIELD_LIMITS.items():
        val = pm.get(field)
        if val is not None:
            _clean_meta_str(val, limit)
    feats = pm.get("features")
    if feats is not None:
        if not isinstance(feats, list) or not all(isinstance(f, str) and len(f) <= 32 and "[ctx_inject" not in f.casefold() for f in feats):
            raise ValueError("Invalid platform_meta features")
    if pm.get("meta") is not None:
        if not isinstance(pm["meta"], dict):
            raise ValueError("Invalid platform_meta extras")
        _sanitize_meta_value(pm["meta"])
    ver = pm.get("meta_version")
    if "meta_version" in pm and (type(ver) is not int or not 0 <= ver < 2**63):
        raise ValueError("Invalid platform_meta version")
    snap = pm.get("snapshot_ts")
    if snap is not None and (type(snap) is not int or not -2**63 <= snap < 2**63):
        raise ValueError("Invalid platform_meta snapshot")


def _validate_message_meta(mm):
    if mm is None:
        return
    if not isinstance(mm, dict):
        raise ValueError("Invalid message_meta")
    if mm.get("kind") is not None:
        _clean_meta_str(mm["kind"], 40)
    if mm.get("meta") is not None:
        if not isinstance(mm["meta"], dict):
            raise ValueError("Invalid message_meta extras")
        _sanitize_meta_value(mm["meta"])


def _validate_payload(zf, conversations, profiles, tombstones, manifest=None):
    """Check all user-controlled metadata before touching any destination database."""
    if not isinstance(conversations, list) or not isinstance(profiles, list) or not isinstance(tombstones, dict):
        raise ValueError("Invalid Memory sync bundle payload")
    stores = tombstones.get("stores", {})
    if not isinstance(stores, dict):
        raise ValueError("Invalid Memory sync stores")
    for doc in [tombstones, *stores.values()]:
        if (not isinstance(doc, dict) or not isinstance(doc.get("ids", []), list)
                or not all(isinstance(i, str) and i for i in doc.get("ids", []))
                or not isinstance(doc.get("turns", []), list)
                or not all(isinstance(t, dict) and all(isinstance(t.get(k), str) for k in
                           ("source", "session", "role", "digest")) for t in doc.get("turns", []))):
            raise ValueError("Invalid Memory sync revocations")
        scopes = doc.get("id_scopes", {})
        if (not isinstance(scopes, dict) or not scopes.keys() <= set(doc.get("ids", []))
                or not all(isinstance(s, dict) and all(isinstance(s.get(k), str) and s[k]
                           for k in ("project", "source")) for s in scopes.values())
                or not all(t.get("project") is None or isinstance(t["project"], str)
                           for t in doc.get("turns", []))):
            raise ValueError("Invalid Memory sync revocation scope")
        if (not isinstance(doc.get("profiles", []), list) or not all(
                isinstance(t, dict) and isinstance(t.get("project"), str) and t["project"]
                and isinstance(t.get("name_key"), str) and re.fullmatch("[0-9a-f]{64}", t["name_key"])
                and type(t.get("through_ts")) is int and 0 <= t["through_ts"] < 253402300799000000
                for t in doc.get("profiles", []))):
            raise ValueError("Invalid forgotten profile metadata")
    if manifest is not None and "containers" in manifest:
        containers = manifest.get("containers")
        if not isinstance(containers, list):
            raise ValueError("Invalid Memory sync containers")
        for c in containers:
            if not isinstance(c, dict):
                raise ValueError("Invalid container entry")
            _clean_meta_str(c.get("source_prefix"), 180, required=True)
            _clean_meta_str(c.get("container_id"), 160, required=True)
            _clean_meta_str(c.get("container_type"), 40, required=True)
            _clean_meta_str(c.get("name"), 180, required=True)
            if c.get("store") is not None and not isinstance(c.get("store"), str):
                raise ValueError("Invalid container store")
            if c.get("meta") is not None:
                if not isinstance(c["meta"], dict):
                    raise ValueError("Invalid container meta")
                _sanitize_meta_value(c["meta"])
            upd = c.get("updated_at")
            if upd is not None and (type(upd) is not int or not -2**63 <= upd < 2**63):
                raise ValueError("Invalid container timestamp")
    for conv in conversations:
        if (not isinstance(conv, dict) or not isinstance(conv.get("id"), str) or not conv["id"]
                or not isinstance(conv.get("messages"), list)):
            raise ValueError("Invalid Memory sync conversation")
        _validate_platform_meta(conv.get("platform_meta"))
        stamp = conv.get("snapshot_ts")
        if stamp is not None and (type(stamp) is not int or not -2**63 <= stamp < 2**63):
            raise ValueError("Invalid conversation snapshot")
        pm_stamp = (conv.get("platform_meta") or {}).get("snapshot_ts")
        if pm_stamp is not None and ((stamp is not None and stamp != pm_stamp)
                                    or (stamp is None and str(conv.get("source", "")).startswith("web:chatgpt:"))):
            raise ValueError("Mismatched conversation snapshot")
        for msg in conv["messages"]:
            if (not isinstance(msg, dict) or type(msg.get("revision", 1)) is not int
                    or not 1 <= msg.get("revision", 1) < 2**63
                    or not isinstance(msg.get("originals", []), list)
                    or not isinstance(msg.get("previous_revisions", []), list)):
                raise ValueError("Invalid Memory sync message")
            _validate_message_meta(msg.get("message_meta"))
            if (type(msg.get("local_note", False)) is not bool or
                    (msg.get("local_note") and (msg.get("role") != "user" or
                     not isinstance(msg.get("text"), str) or not 1 <= len(msg["text"]) <= 512 or
                     not isinstance(msg.get("node"), str) or not re.fullmatch("[0-9a-f]{32}", msg["node"]) or
                     (msg.get("anchor") is not None and not isinstance(msg["anchor"], str)) or
                     msg.get("originals") or msg.get("rich_path")))):
                raise ValueError("Invalid local annotation")
            if msg.get("timestamp") is not None:
                if not -2**63 <= _timestamp(msg["timestamp"]) < 2**63:
                    raise ValueError("Invalid message timestamp")
            for original in msg.get("originals", []):
                name = original.get("path") if isinstance(original, dict) else None
                if name is None:  # Metadata-only export.
                    continue
                if (not isinstance(name, str) or not name.startswith("originals/") or ".." in name
                        or not 0 < zf.getinfo(name).file_size <= ORIGINAL_LIMIT):
                    raise ValueError("Invalid original in sync bundle")
            rich = msg.get("rich_path")
            if rich is not None and (not isinstance(rich, str) or not rich.startswith("rich/")
                                     or zf.getinfo(rich).file_size > 450 * 1024):
                raise ValueError("Invalid rich content in sync bundle")
    for item in profiles:
        if not isinstance(item, dict):
            raise ValueError("Invalid profile")
        triggers = item.get("triggers", [])
        expires = item.get("expires_at")
        if (not isinstance(triggers, list) or len(triggers) > 8 or not isinstance(item.get("updated_at"), str)
                or not all(isinstance(item.get(k, ""), str) for k in ("origin_id", "origin_source"))
                or (expires is not None and (type(expires) is not int or not 0 < expires < 2**63))):
            raise ValueError("Invalid profile metadata")
        _timestamp(item["updated_at"])
        for text, limit in [(item.get("name"), 32), (item.get("value"), 160), *((t, 40) for t in triggers)]:
            if len(_line(text)) > limit or "ctx_inject" in text.casefold():
                raise ValueError("Invalid profile text")


def _merge_store(path, doc, items, profiles, zf, totals, permit, *, apply, containers, web_scope):
    # The dry run uses a read-only connection, or an empty in-memory schema.
    if apply:
        archive = Archive(path)
        connection = archive._connect()
    elif path.is_file():
        archive = ExistingArchive(path)
        connection = archive._connect()
    else:
        archive = None
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript(_SCHEMA)
    with closing(connection) as db, db:
        if apply:
            db.execute("BEGIN IMMEDIATE")
        totals["tombstones_applied"] += _apply_tombstones(archive, db, doc, totals, apply=apply, web_scope=web_scope)
        origins = _merge_conversations(archive, db, items, zf, totals, apply=apply, containers=containers)
        _merge_profiles(db, profiles, doc.get("profiles", []), totals, origins, apply=apply)
        if permit is not None:
            permit.check()


def _merge_bundle(zf, base, permit, *, apply):
    manifest = _read_zip_json(zf, "manifest.json")
    if not isinstance(manifest, dict) or manifest.get("schema") != "memory.export/1":
        raise ValueError("Unsupported Memory sync bundle schema")
    profiles = _read_zip_json(zf, "profile.json", required=False) or []
    conversations = _read_zip_json(zf, "conversations.json")
    tombstones = _read_zip_json(zf, "tombstones.json", required=False) or {}
    _validate_payload(zf, conversations, profiles, tombstones, manifest=manifest)
    device = str(manifest.get("device_id") or "external")
    totals = dict(preview=not apply, source_device=str(manifest.get("device_name") or device),
                  source_device_id=device, exported_at=str(manifest.get("exported_at") or ""),
                  conversations=0, imported=0, updated=0, unchanged=0, skipped=0,
                  profiles_added=0, profiles_updated=0, profiles_skipped=0,
                  tombstones_applied=0, tombstones_deferred=0, originals=0)
    scope, web_db, web_project, bindings = _web_target(base, permit)
    same_group = scope == manifest.get("sharing_group", "default")
    stores = tombstones.get("stores", {})
    # Older bundles have flat revocations with no per-project identity. Never
    # apply them to unrelated coding stores just because two node IDs coincide.
    origins = manifest.get("web_bindings", [])
    if not isinstance(origins, list) or not all(isinstance(x, str) for x in origins):
        raise ValueError("Invalid web bindings")
    matched_sources = set(bindings).intersection(origins or bindings)
    same_bindings = set(origins) == set(bindings)
    active_web = web_db and same_group and (not origins or bool(matched_sources))
    targets = {}
    if active_web:
        targets["web"] = web_db
    if permit is None:
        targets["archive"] = base / "personal.db"
    coding = base / "coding"
    local = {}
    if same_group and scope != "private" and (base / "device-id").is_file():
        local_id, _ = device_identity(base)
        for root in coding.glob("*"):
            if re.fullmatch("[0-9a-f]{64}", root.name) and root.resolve() == root:
                local[_coding_store_id(root, local_id)] = root

    def coding_target(store, *, revoke=False):
        if not same_group or scope == "private" or not re.fullmatch("[0-9a-f]{64}", store):
            return
        root = local.get(store, coding / _key("sync", store))
        if (root.resolve() != root or (root.exists() and exchange.group(root) != scope)
                or (root / "personal.db").is_symlink()):
            return
        if not (revoke and store in local) and not exchange.allowed_clients(root):
            return
        return root

    for store in stores:
        root = coding_target(store, revoke=True)
        if root:
            targets[store] = root / "personal.db"
    for store, doc in stores.items():
        if store not in targets:
            totals["tombstones_deferred"] += sum(len(doc.get(k, [])) for k in ("ids", "turns", "profiles"))
    by_store = {}
    labels = {}
    for conv in conversations:
        platform = str(conv.get("platform") or "").lower()
        source = str(conv.get("source") or "")
        store = str(conv.get("store") or "")
        project = None
        if store == "archive":
            if permit is None and source:
                project = conv.get("project")
        elif platform in ("chatgpt", "gemini"):
            # A web record never becomes coding history, even without a browser.
            if (active_web and source in matched_sources and exchange.source_platform(source) == platform
                    and store in ("", "web")):
                store, project = "web", web_project
        elif platform in CODING_FILES or platform == "handoff":
            label = str(conv.get("workspace") or "").strip()
            store = store or _key("legacy", device, label)
            root = coding_target(store)
            expected = exchange.NOTES if platform == "handoff" else exchange.chat_source(platform)
            if (root and expected in exchange.coding_sources(root)
                    and (source == expected or (source == exchange.CHAT and platform in CODING_FILES))):
                targets[store] = root / "personal.db"
                project, source = "coding", expected
                labels[store] = label
        if not isinstance(project, str) or not project:
            totals["skipped"] += len(conv["messages"])
            continue
        by_store.setdefault(store, []).append((project, source, conv))
    by_profile = {}
    for item in profiles:
        store = str(item.get("store") or "web")
        if store == "archive" and permit is None:
            project = item.get("project")
        elif store == "web" and active_web and (item.get("automatic") or same_bindings):
            project = web_project
        else:
            project = None
        if isinstance(project, str) and project:
            by_profile.setdefault(store, []).append((project, item))
        else:
            totals["profiles_skipped"] += 1

    by_container = {}
    for c in manifest.get("containers", []):
        if c.get("store") in by_store:
            by_container.setdefault(c["store"], {})[c["source_prefix"], c["container_id"]] = c

    for store, path in targets.items():
        items = by_store.get(store, [])
        profiles = by_profile.get(store, [])
        store_containers = by_container.get(store, {})
        doc = stores.get(store, {})
        if doc.get("profiles") and store != "archive":
            # Profile names are shared within a personal archive. A deletion
            # from another account must not remove an unrelated namesake.
            forgotten = [dict(t, project=web_project) for t in doc["profiles"]
                         if store == "web" and same_bindings]
            totals["tombstones_deferred"] += len(doc["profiles"]) - len(forgotten)
            doc = dict(doc, profiles=forgotten)
        if store == "web" and "stores" not in tombstones and items:
            doc = dict(ids=tombstones.get("ids", []),
                       turns=[t for t in tombstones.get("turns", []) if t["source"] in bindings])
        if not (items or profiles or doc):
            continue
        if apply and store not in ("web", "archive") and store not in local:
            root = path.parent
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            (root / "sync-origin").write_text(store, encoding="ascii")
            if scope != "default":
                (root / "sharing-group").write_text(scope, encoding="ascii")
            if labels.get(store):
                (root / "workspace-name").write_text(labels[store][:80], encoding="utf8")
        web_scope = None
        if store == "web":
            web_scope = (web_project, matched_sources, bool(origins) and not same_bindings)
        _merge_store(path, doc, items, profiles, zf, totals, permit, apply=apply,
                     containers=store_containers, web_scope=web_scope)
    return totals


def import_sync_bundle(zip_path, *, permit=None, home=None, apply=False):
    """Preview or merge a trusted personal ZIP, retaining each source's original scope."""
    bundle = Path(zip_path).expanduser().resolve(strict=True)
    base = Path(home).expanduser().resolve() if home else exchange.home()
    try:
        with zipfile.ZipFile(bundle, "r") as zf:
            return _merge_bundle(zf, base, permit, apply=apply)
    except (zipfile.BadZipFile, KeyError, OverflowError, RecursionError) as exc:
        raise ValueError("Invalid Memory sync bundle") from exc


def sync_folder(folder, *, permit=None, home=None, include_originals=True):
    """Merge peers first so the outgoing snapshot never republishes an incoming revocation."""
    target_dir = Path(folder).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    if not target_dir.is_dir():
        raise ValueError("Sync target must be a directory")
    base = Path(home).expanduser().resolve() if home else exchange.home()
    dev_id, dev_name = device_identity(base)
    own_bundle = target_dir / f"memory-sync-{dev_id}.zip"

    state_path = base / "sync-state.json"
    state = {}
    try:
        if state_path.is_file():
            state = json.loads(state_path.read_bytes())
            if not isinstance(state, dict):
                state = {}
    except (OSError, ValueError):
        state = {}

    imported_devices = []
    scope, web_db, web_project, bindings = _web_target(base, permit)
    # File bytes alone are not a receipt. A previous sync may have had a
    # different account, group or destination, including pre-upgrade receipts.
    destination = _key(scope, str(web_db), web_project, sorted(bindings), permit is None)
    merged = dict(conversations=0, imported=0, updated=0, unchanged=0, skipped=0,
                  profiles_added=0, profiles_updated=0, profiles_skipped=0, tombstones_applied=0,
                  tombstones_deferred=0, originals=0)
    for candidate in sorted(target_dir.glob("memory-sync-*.zip")):
        if candidate.name == own_bundle.name or not candidate.is_file() or candidate.is_symlink():
            continue
        digest = sha256()
        with candidate.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        sig = _key(destination, digest.hexdigest())
        if state.get(candidate.name) == sig:
            continue
        res = import_sync_bundle(candidate, permit=permit, home=home, apply=True)
        if not res["skipped"] and not res["profiles_skipped"] and not res["tombstones_deferred"]:
            state[candidate.name] = sig
        imported_devices.append(dict(
            file=candidate.name,
            device=res["source_device"],
            imported=res["imported"],
            updated=res["updated"],
            profiles_added=res["profiles_added"],
        ))
        for k in merged:
            merged[k] += res.get(k, 0)

    exported = export_zip(own_bundle, permit=permit, home=home, include_originals=include_originals)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf8")
    return dict(
        device_id=dev_id,
        device_name=dev_name,
        folder=str(target_dir),
        exported_bundle=own_bundle.name,
        exported_counts=exported["counts"],
        imported_devices=imported_devices,
        merged=merged,
    )
