"""Portable, human-readable local archive export (ChatGPT-compatible JSON + Markdown + originals)."""
from contextlib import closing
from datetime import datetime, timezone
from io import TextIOWrapper
import json
from pathlib import Path
import re
import socket
from tempfile import NamedTemporaryFile
from uuid import uuid4
import zipfile

from . import __version__ as APP_VERSION, exchange
from .archive import (
    _canonical_session, _has_meta_schema, _has_table, _is_copy, _key, _parse_features,
    _sanitize_meta_value, _source_url, _supports_notes, _timestamp, _turn_revoked,
)
from .mcp import ExistingArchive

MAX_JSON_BYTES = 256 * 1024 * 1024


def device_identity(base=None):
    """Return a stable local (device_id, device_name) pair without any network call."""
    root = Path(base).expanduser().resolve() if base else exchange.home()
    root.mkdir(parents=True, exist_ok=True)
    id_file = root / "device-id"
    if not id_file.is_file():
        try:
            with id_file.open("x", encoding="ascii") as f:
                f.write(uuid4().hex[:16])
        except FileExistsError:
            pass
    dev_id = id_file.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-z0-9_-]{8,64}", dev_id):
        raise ValueError("Invalid Memory device ID")
    try:
        host = socket.gethostname().strip()[:64] or dev_id
    except OSError:
        host = dev_id
    return dev_id, host


def _web_target(base, permit):
    """Use the active binding only. An unrelated CLI --home cannot inherit desktop data."""
    if permit is not None:
        permit.check()
        if not permit.continuous or permit.policy.get("manage") is not True:
            raise ValueError("Web transfers require an active management permit")
        bindings = []
        if permit.gemini_digest:
            bindings.append(permit.web_source("gemini"))
        if permit.chatgpt_digest and permit.chatgpt_digest.startswith("scope:"):
            bindings.append(permit.web_source("chatgpt"))
        folder = permit.database.parent
        scope = exchange.group(folder) if exchange.same_path(folder, exchange.web_root()) else "private"
        return scope, permit.database, permit.project, bindings
    if exchange.same_path(base, exchange.home()):
        folder = exchange.web_root()
        scope = exchange.group(folder)
        bindings = list(exchange.web_sources(folder, scope))
        if bindings and (folder / "personal.db").is_file():
            return scope, folder / "personal.db", bindings[0][0], [src for _, src in bindings]
    return "default", None, None, []


def _coding_store_id(root, dev_id):
    # Labels are not unique. A synced workspace keeps its first device's opaque ID
    # when it is exported again, so A -> B -> A does not create a second project.
    marker = root / "sync-origin"
    if marker.is_file():
        origin = marker.read_text("ascii").strip()
        if re.fullmatch("[0-9a-f]{64}", origin) and root.name == _key("sync", origin):
            return origin
        raise ValueError("Invalid synced workspace identity")
    return _key("workspace", dev_id, root.name)


def _collect_tombstones(db_path, *, project, sources):
    ids, scopes, turns = set(), {}, []
    with closing(ExistingArchive(db_path)._connect()) as db:
        # Older archives do not identify the owner of each ID. Keep those
        # opaque guards for a full transfer, never assign them to a project.
        for table in ("tombstones", "revoked_turns"):
            if not _has_table(db, table):
                continue
            for row in db.execute(f"SELECT * FROM {table}"):
                marker = dict(row)
                owner, source = marker.get("project"), marker.get("source")
                if sources is None:
                    if project is not None and owner != project:
                        continue
                elif not sources or (owner and owner != project) or (source and source not in sources):
                    continue
                if table == "tombstones":
                    mid = marker["id"]
                    ids.add(mid)
                    if owner and source:
                        scopes[mid] = dict(project=owner, source=source)
                else:
                    turn = {key: marker[key] for key in ("source", "session", "role", "digest")}
                    if owner:
                        turn["project"] = owner
                    turns.append(turn)
    return ids, scopes, turns


def _slug(text, limit=40):
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f\s]+', "_", (text or "").strip()).strip("_.")
    return clean[:limit] or "conversation"


def _safe_filename(name):
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (name or "file").strip()).strip(".")
    return clean[:120] or "file"


def _iso_from_us(ts):
    if ts is None or ts < 0:
        return None
    return datetime.fromtimestamp(ts / 1_000_000, timezone.utc).isoformat()


def _epoch_from_us(ts):
    if ts is None or ts < 0:
        return None
    return round(ts / 1_000_000, 3)


def _collect_store(db_path, project, sources, allowed_legacy, workspace_name, *, include_originals, since_us=None):
    conversations = []
    blobs = {}
    read_sources = [*sources, exchange.CHAT] if allowed_legacy else list(sources)
    slots = ",".join("?" for _ in read_sources)
    with closing(ExistingArchive(db_path)._connect()) as db:
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        has_meta = _has_meta_schema(db)
        has_msg_meta = _has_table(db, "message_meta")
        convs = db.execute(
            f"SELECT cid,external_id,source,title FROM conversations "
            f"WHERE project=? AND source IN ({slots}) ORDER BY rowid DESC",
            (project, *read_sources),
        ).fetchall()
        for conv in convs:
            rows = db.execute(
                """SELECT m.id,m.node,m.parent,m.role,m.body,m.ts,m.revision,i.filename,m.pos
                   FROM messages m JOIN imports i ON i.id=m.batch
                   WHERE m.cid=? AND m.active=1 AND m.injected=0 ORDER BY m.pos""",
                (conv["cid"],),
            ).fetchall()
            if not rows:
                continue
            # Keep annotations in the portable format, not in the compatible
            # ChatGPT mapping. They were never sent on the original platform.
            notes = []
            if _supports_notes(conv["source"]) and rows[0]["pos"] < 0:
                notes = [r for r in reversed(rows) if r["pos"] < 0]
                rows = [r for r in rows if r["pos"] >= 0]
            filename = (rows or notes)[-1]["filename"]
            if conv["source"] == exchange.CHAT and (
                allowed_legacy is None
                or exchange.source_client(exchange.CHAT, filename, conv["title"]) not in allowed_legacy
            ):
                continue
            platform = exchange.source_platform(conv["source"], filename, conv["title"])
            first_user = next((r["body"] for r in rows if r["role"] == "user"), "")
            title = exchange.readable_title(conv["title"], first_user, platform)
            dated = [r["ts"] for r in rows if r["ts"] is not None and r["ts"] >= 0]
            if since_us is not None and (not dated or max(dated) < since_us):
                continue
            create_time = _epoch_from_us(min(dated)) if dated else None
            update_time = _epoch_from_us(max(dated)) if dated else None

            mapping = {}
            flat_messages = []
            prev_node = None
            session = _canonical_session(conv["source"], conv["external_id"])
            for idx, r in enumerate(rows):
                node_id = r["node"] or f"m{idx}"
                stamp_epoch = _epoch_from_us(r["ts"])
                stamp_iso = _iso_from_us(r["ts"])
                revs = []
                if "message_revisions" in tables:
                    revs = [dict(x) for x in db.execute(
                        "SELECT revision,body,ts,replaced_at FROM message_revisions WHERE mid=? ORDER BY revision",
                        (r["id"],)) if not _is_copy(x["body"], ()) and not (
                            "revoked_turns" in tables and
                            _turn_revoked(db, conv["source"], session, r["role"], x["body"]))]
                attachments = []
                if "web_originals" in tables:
                    for orig in db.execute(
                        "SELECT o.name,o.mime,o.digest,b.content FROM web_originals o "
                        "JOIN web_blobs b USING(digest) WHERE o.mid=?",
                        (r["id"],),
                    ):
                        arc_name = f"originals/{orig['digest'][:12]}-{_safe_filename(orig['name'])}"
                        attachments.append(dict(
                            name=orig["name"], mime=orig["mime"], size=len(orig["content"]),
                            path=arc_name if include_originals else None,
                        ))
                        if include_originals:
                            blobs[arc_name] = bytes(orig["content"])
                mapping[node_id] = dict(
                    id=node_id,
                    parent=prev_node,
                    message=dict(
                        id=node_id,
                        author=dict(role=r["role"]),
                        create_time=stamp_epoch,
                        content=dict(content_type="text", parts=[r["body"]]),
                    ),
                )
                prev_node = node_id
                msg_entry = dict(
                    id=r["id"],
                    node=node_id,
                    role=r["role"],
                    text=r["body"],
                    timestamp=stamp_iso,
                    revision=r["revision"],
                )
                if revs:
                    msg_entry["previous_revisions"] = revs
                if attachments:
                    msg_entry["originals"] = attachments
                if include_originals and "web_rich" in tables and conv["source"].startswith("web:"):
                    rich = db.execute("SELECT content FROM web_rich WHERE mid=?", (r["id"],)).fetchone()
                    if rich:
                        path = f"rich/{r['id']}.json"
                        blobs[path] = rich[0].encode("utf8")
                        msg_entry["rich_path"] = path
                if has_msg_meta:
                    mm_row = db.execute("SELECT kind,meta_json FROM message_meta WHERE mid=?", (r["id"],)).fetchone()
                    if mm_row:
                        mm = {}
                        if mm_row["kind"]:
                            mm["kind"] = mm_row["kind"]
                        if mm_row["meta_json"]:
                            try:
                                parsed_mm = _sanitize_meta_value(json.loads(mm_row["meta_json"]))
                                if isinstance(parsed_mm, dict) and parsed_mm:
                                    mm["meta"] = parsed_mm
                            except ValueError:
                                pass
                        if mm:
                            msg_entry["message_meta"] = mm
                flat_messages.append(msg_entry)
            for note in notes:
                flat_messages.append(dict(id=note["id"], node=note["node"], role="user",
                    text=note["body"], timestamp=_iso_from_us(note["ts"]), revision=note["revision"],
                    local_note=True, anchor=note["parent"]))

            entry = dict(
                id=conv["external_id"],
                title=title,
                platform=platform,
                source=conv["source"],
                create_time=create_time,
                update_time=update_time,
                current_node=prev_node,
                mapping=mapping,
                messages=flat_messages,
            )
            if workspace_name and workspace_name != "web":
                entry["workspace"] = workspace_name
            if has_meta:
                cm = db.execute(
                    """SELECT snapshot_ts,raw_external_id,platform,container_id,container_name,
                              container_type,workspace_path,branch,model,source_url,
                              parent_external_id,features,meta_json,meta_version
                       FROM conversation_meta WHERE cid=?""",
                    (conv["cid"],),
                ).fetchone()
                if cm:
                    if platform == "chatgpt" and cm["snapshot_ts"] is not None:
                        entry["snapshot_ts"] = cm["snapshot_ts"]
                    pm = {}
                    for k in ("raw_external_id", "platform", "container_id", "container_name",
                              "container_type", "workspace_path", "branch", "model",
                              "source_url", "parent_external_id"):
                        value = _source_url(cm[k]) if k == "source_url" else cm[k]
                        if value:
                            pm[k] = value
                    feats = _parse_features(cm["features"])
                    if feats:
                        pm["features"] = feats
                    if cm["meta_json"]:
                        try:
                            extra = _sanitize_meta_value(json.loads(cm["meta_json"]))
                            if isinstance(extra, dict) and extra:
                                pm["meta"] = extra
                        except ValueError:
                            pass
                    if cm["meta_version"]:
                        pm["meta_version"] = cm["meta_version"]
                    if pm:
                        if cm["snapshot_ts"] is not None:
                            pm["snapshot_ts"] = cm["snapshot_ts"]
                        entry["platform_meta"] = pm
            elif platform == "chatgpt" and "conversation_meta" in tables:
                snapshot = db.execute("SELECT snapshot_ts FROM conversation_meta WHERE cid=?",
                                      (conv["cid"],)).fetchone()
                if snapshot and snapshot[0] is not None:
                    entry["snapshot_ts"] = snapshot[0]
            conversations.append(entry)
    return conversations, blobs


def _collect_containers(db_path, store, references):
    """Only export containers referenced by visible conversations in this selection."""
    if not references:
        return []
    found = {}
    with closing(ExistingArchive(db_path)._connect()) as db:
        if not _has_table(db, "platform_containers"):
            return []
        for row in db.execute(
            "SELECT source_prefix,container_id,container_type,name,meta_json,updated_at FROM platform_containers "
            "ORDER BY length(source_prefix)"
        ):
            sp = row["source_prefix"]
            sources = references.get(row["container_id"], ())
            if not sources:
                continue
            item = {
                "store": store,
                "container_id": row["container_id"],
                "container_type": row["container_type"],
                "name": row["name"],
            }
            if row["meta_json"]:
                try:
                    parsed = _sanitize_meta_value(json.loads(row["meta_json"]))
                    if isinstance(parsed, dict) and parsed:
                        item["meta"] = parsed
                except ValueError:
                    pass
            if row["updated_at"] is not None:
                item["updated_at"] = row["updated_at"]
            for source in sources:
                if source == sp or source.startswith(sp + ":"):
                    # A prefix stored locally must not grant a wider scope at
                    # the destination. The most specific matching name wins.
                    found[source, row["container_id"]] = dict(item, source_prefix=source)
    return list(found.values())


def _render_memories_md(profiles):
    lines = ["# Personal Memories", ""]
    if not profiles:
        lines.append("_No saved personal memories._")
        return "\n".join(lines) + "\n"
    for p in profiles:
        triggers = ", ".join(p.get("triggers") or []) or "Always"
        status = " (expired)" if p.get("expired") else ""
        lines.append(f"## {p['name']}{status}")
        lines.append("")
        lines.append(p["value"])
        lines.append("")
        lines.append(f"- Triggers: {triggers}")
        lines.append(f"- Updated: {p['updated_at']}")
        if p.get("source"):
            lines.append(f"- Source: {p['source']}")
        lines.append("")
    return "\n".join(lines)


def _render_conversation_md(conv):
    lines = [f"# {conv['title']}", ""]
    meta = [f"Platform: {conv['platform']}"]
    if conv.get("workspace"):
        meta.append(f"Workspace: {conv['workspace']}")
    if conv.get("create_time") is not None:
        dt = datetime.fromtimestamp(conv["create_time"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        meta.append(f"Date: {dt}")
    lines.append(" · ".join(meta))
    pm = conv.get("platform_meta") or {}
    if isinstance(pm, dict) and pm:
        struct_parts = []
        if pm.get("container_name") or pm.get("container_id"):
            ctype = pm.get("container_type")
            label = "Gem" if ctype == "gemini_gem" else "Custom GPT" if ctype == "custom_gpt" else "Project"
            if pm.get("container_name") and pm.get("container_id"):
                val = f"{pm['container_name']} ({pm['container_id']})"
            else:
                val = pm.get("container_name") or pm.get("container_id")
            struct_parts.append(f"{label}: {val}")
        if pm.get("branch"):
            struct_parts.append(f"Branch: {pm['branch']}")
        if pm.get("model"):
            struct_parts.append(f"Model: {pm['model']}")
        if pm.get("features"):
            struct_parts.append(f"Features: {', '.join(pm['features'])}")
        if pm.get("source_url"):
            struct_parts.append(f"URL: {pm['source_url']}")
        if struct_parts:
            lines.append(" · ".join(struct_parts))
    lines.append("")
    for msg in conv["messages"]:
        role = ("Local correction" if msg.get("local_note") else "User" if msg["role"] == "user"
                else "Tool Activity" if msg["role"] == "tool" else "Assistant")
        stamp = f" ({msg['timestamp']})" if msg.get("timestamp") else ""
        lines.append(f"### {role}{stamp}")
        lines.append("")
        if msg["role"] == "tool":
            lines.append("```text")
            lines.append(msg["text"])
            lines.append("```")
        else:
            lines.append(msg["text"])
        if msg.get("originals"):
            lines.append("")
            for f in msg["originals"]:
                lines.append(f"- Attachment: `{f['name']}` ({f['mime']}, {f['size']} bytes)")
        lines.append("")
    return "\n".join(lines)


def export_zip(destination, *, permit=None, home=None, project=None, include_originals=True, since=None):
    """Export active scopes. A failed store read must not replace a good backup."""
    if project is not None and not project.strip():
        raise ValueError("Expected a non-empty project")
    dest = Path(destination).expanduser().resolve()
    if dest.suffix.lower() != ".zip":
        raise ValueError("Expected a .zip destination")
    dest.parent.mkdir(parents=True, exist_ok=True)
    since_us = _timestamp(since) if since is not None else None
    base = Path(home).expanduser().resolve() if home else exchange.home()
    scope, web_db, web_project, bindings = _web_target(base, permit)
    dev_id, dev_name = device_identity(base)
    profiles = []
    conversations = []
    blobs = {}
    tombstone_ids = set()
    revoked_turns = []
    stores = {}
    store_paths = {}
    coding_grants = {}

    def collect(path, store, proj, sources, *, clients=None, label=None, include_profiles=False):
        if store not in stores:
            allowed = None if store == "archive" else set(sources)
            if clients:
                allowed.add(exchange.CHAT)
            ids, scopes, turns = _collect_tombstones(
                path, project=project if store == "archive" else proj, sources=allowed)
            tombstone_ids.update(ids)
            revoked_turns.extend(turns)
            if ids or turns:
                stores[store] = dict(ids=sorted(ids), turns=turns)
                if scopes:
                    stores[store]["id_scopes"] = scopes
        if include_profiles:
            arc = ExistingArchive(path)
            with closing(arc._connect()) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_tombstones'").fetchone():
                    forgotten = [dict(r) for r in db.execute(
                        "SELECT project,name_key,through_ts FROM profile_tombstones WHERE project=?", (proj,))]
                    if forgotten:
                        stores.setdefault(store, {}).setdefault("profiles", []).extend(forgotten)
                for entry in arc.list_profile(proj):
                    if entry["automatic"]:
                        origin = db.execute("""
                            SELECT o.mid,c.source FROM profile_origins o
                            JOIN messages m ON m.id=o.mid JOIN conversations c ON c.cid=m.cid
                            WHERE o.project=? AND o.name=? AND c.project=o.project
                            AND m.active=1 AND m.injected=0""", (proj, entry["name"])).fetchone()
                        if not origin or origin["source"] not in sources:
                            continue
                        entry.update(origin_id=origin["mid"], origin_source=origin["source"])
                    profiles.append(dict(entry, store=store))
        if sources:
            convs, content = _collect_store(path, proj, sources, clients, label,
                                            include_originals=include_originals, since_us=since_us)
            for conv in convs:
                conv.update(store=store, project=proj)
            conversations.extend(convs)
            blobs.update(content)
            store_paths[store] = path

    if permit is None and (base / "personal.db").is_file():
        path = base / "personal.db"
        with closing(ExistingArchive(path)._connect()) as db:
            query = "SELECT project FROM conversations UNION SELECT project FROM profile_entries"
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_tombstones'").fetchone():
                query += " UNION SELECT project FROM profile_tombstones"
            projects = [project] if project else [r[0] for r in db.execute(query)]
            if not projects:
                # A device may have received only withdrawals from a peer.
                collect(path, "archive", None, [])
            for proj in projects:
                sources = [r[0] for r in db.execute(
                    "SELECT DISTINCT source FROM conversations WHERE project=?", (proj,))]
                collect(path, "archive", proj, sources, include_profiles=True)
    if not project and web_db:
        collect(web_db, "web", web_project, bindings, include_profiles=True)
    if not project and scope != "private":
        for root in (base / "coding").glob("*"):
            if (not re.fullmatch("[0-9a-f]{64}", root.name) or root.resolve() != root
                    or exchange.group(root) != scope or not (root / "personal.db").is_file()
                    or (root / "personal.db").is_symlink()):
                continue
            clients = exchange.allowed_clients(root)
            if clients:
                coding_grants[root] = clients
                collect(root / "personal.db", _coding_store_id(root, dev_id), "coding",
                        exchange.coding_sources(root), clients=clients, label=exchange.workspace_label(root))

    if since_us is not None:
        origins = {(c["store"], m["id"]) for c in conversations for m in c["messages"]}
        profiles = [p for p in profiles if not p["automatic"] or (p["store"], p["origin_id"]) in origins]

    conversations.sort(key=lambda c: c.get("update_time") or c.get("create_time") or -1, reverse=True)
    platforms = {}
    total_messages = 0
    references = {}
    for c in conversations:
        platforms[c["platform"]] = platforms.get(c["platform"], 0) + 1
        total_messages += len(c["messages"])
        container_id = c.get("platform_meta", {}).get("container_id")
        if container_id:
            references.setdefault(c["store"], {}).setdefault(container_id, set()).add(c["source"])
    containers = []
    for store, refs in references.items():
        containers.extend(_collect_containers(store_paths[store], store, refs))

    manifest = dict(
        schema="memory.export/1",
        exported_at=datetime.now(timezone.utc).isoformat(),
        app_version=APP_VERSION,
        device_id=dev_id,
        device_name=dev_name,
        sharing_group=scope,
        web_bindings=bindings if not project else [],
        since=since,
        privacy_notice="Unencrypted ZIP of selected records. May include past revisions, attachments and "
                       "withdrawals. Keep private. For a complete backup, copy the offline data folders.",
        counts=dict(
            conversations=len(conversations),
            messages=total_messages,
            profile_entries=len(profiles),
            originals=sum(path.startswith("originals/") for path in blobs),
            tombstones=len(tombstone_ids) + sum(len(doc.get("profiles", [])) for doc in stores.values()),
        ),
        platforms=platforms,
    )
    if containers:
        manifest["containers"] = containers
    if project:
        manifest["privacy_notice"] += " Project exports exclude legacy withdrawals with unknown ownership."
    tombstones_doc = dict(ids=sorted(tombstone_ids), turns=revoked_turns, stores=stores)

    with NamedTemporaryFile(dir=dest.parent, suffix=".tmp", delete=False) as stage:
        stage_path = Path(stage.name)
    try:
        with zipfile.ZipFile(stage_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, doc in (("manifest.json", manifest), ("profile.json", profiles),
                              ("conversations.json", conversations), ("tombstones.json", tombstones_doc)):
                with TextIOWrapper(zf.open(name, "w"), encoding="utf8") as stream:
                    json.dump(doc, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                if zf.getinfo(name).file_size > MAX_JSON_BYTES:
                    raise ValueError(f"{name} exceeds 256 MiB. Export a smaller date range.")
            zf.writestr("memories.md", _render_memories_md(profiles))
            for idx, conv in enumerate(conversations, 1):
                name = f"conversations/{idx:04d}-{_slug(conv['platform'], 16)}-{_slug(conv['title'])}.md"
                zf.writestr(name, _render_conversation_md(conv))
            for arc_name, raw in sorted(blobs.items()):
                zf.writestr(arc_name, raw)
        if (_web_target(base, permit) != (scope, web_db, web_project, bindings)
                or any(root.resolve() != root or exchange.group(root) != scope
                       or exchange.allowed_clients(root) != clients for root, clients in coding_grants.items())):
            raise ValueError("Transfer permissions changed during export. Retry with the current settings.")
        stage_path.replace(dest)
    finally:
        stage_path.unlink(missing_ok=True)

    return manifest
