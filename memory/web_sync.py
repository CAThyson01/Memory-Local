"""Automatic web history sync, legacy ChatGPT migration, and Downloads export detection."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import zipfile

from . import exchange
from .archive import (
    CURRENT_META_VERSION,
    Archive,
    _canonical_session,
    _has_meta_schema,
    _has_table,
    _key,
    _meta_columns,
    _timestamp,
    _turn_digest,
)
from .coding_hooks import safe
from .web_import import LIMIT as EXPORT_LIMIT, _gpt, _original

_CHATGPT_JSON_RE = re.compile(r"conversations(?:[-_]?\d+)?\.json", re.I)
_GEMINI_JSON_RE = re.compile(r"(?:MyActivity|我的活动|我的活動|conversations)(?:[-_]?\d+)?\.json", re.I)


def _check_sync_scope(permit):
    if not permit.continuous or permit.policy.get("manage") is not True:
        raise ValueError("Local management not authorized")
    if not (permit.chatgpt_digest or "").startswith("scope:"):
        raise ValueError("Lock the ChatGPT account and workspace before syncing history")
    permit.check()


def chatgpt_sync_state(permit) -> dict:
    """Return known timestamps and IDs missing v1 metadata for the locked account and workspace."""
    _check_sync_scope(permit)
    known: dict[str, float] = {}
    missing_candidates: list[tuple[int, str]] = []
    source = permit.web_source("chatgpt")
    with closing(Archive(permit.database)._connect()) as db:
        cols = _meta_columns(db)
        has_meta = _has_meta_schema(db)
        raw_id = "cm.raw_external_id" if "raw_external_id" in cols else "NULL"
        ver_col = "cm.meta_version" if has_meta else "0"
        cid_col = "cm.container_id" if has_meta else "NULL"
        cname_col = "cm.container_name" if has_meta else "NULL"
        for external, raw, snap, meta_ver, container_id, container_name, stamp in db.execute(
            f"""SELECT c.external_id, {raw_id}, cm.snapshot_ts,
                       {ver_col}, {cid_col}, {cname_col}, max(m.ts)
                FROM conversations c
                LEFT JOIN conversation_meta cm ON c.cid=cm.cid
                LEFT JOIN messages m ON m.cid=c.cid AND m.active=1 AND m.injected=0 AND m.pos>=0
                WHERE c.project=? AND c.source=? GROUP BY c.cid""",
            (permit.project, source),
        ):
            # Locally hashed history IDs cannot match the provider's list.
            key = raw or (external if not external.startswith("history-") else None)
            if not key:
                continue
            best_us = max(stamp or 0, snap or 0)
            known[key] = max(known.get(key, 0.0), best_us / 1_000_000)
            if has_meta and ((meta_ver or 0) < CURRENT_META_VERSION or (container_id and not container_name)):
                missing_candidates.append((best_us, key))
    missing_meta: list[str] = []
    seen: set[str] = set()
    for _, key in sorted(missing_candidates, key=lambda item: item[0], reverse=True):
        if key not in seen:
            seen.add(key)
            missing_meta.append(key)
            if len(missing_meta) >= 200:
                break
    permit.check()
    return {"known": known, "missing_meta": missing_meta}


def known_chatgpt_timestamps(permit) -> dict[str, float]:
    """Return timestamps for external IDs in the verified account and workspace."""
    return chatgpt_sync_state(permit)["known"]


def ingest_chatgpt_containers(permit, containers: list[dict]) -> dict:
    """Persist ChatGPT Project / Custom GPT container names for the locked workspace."""
    _check_sync_scope(permit)
    if not isinstance(containers, list) or len(containers) > 200:
        raise ValueError("Invalid ChatGPT containers list")
    archive = Archive(permit.database)
    source = permit.web_source("chatgpt")
    count = 0
    total_backfilled = 0
    with closing(archive._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for item in containers:
            if not isinstance(item, dict):
                raise ValueError("Invalid container item")
            container_id = item.get("container_id")
            name = item.get("name")
            if not isinstance(container_id, str) or not isinstance(name, str) or not name.strip():
                continue
            if not safe(name):
                continue
            container_type = item.get("container_type")
            if not isinstance(container_type, str) or not container_type.strip():
                container_type = "chatgpt_project" if container_id.startswith("g-p-") else "custom_gpt"
            desc = item.get("description")
            meta = {"description": desc} if isinstance(desc, str) and desc.strip() and safe(desc) else None
            res = archive.upsert_container(source, container_id, container_type, name, meta=meta, connection=db)
            count += 1
            total_backfilled += res["backfilled"]
        permit.check(db)
    return {"containers": count, "backfilled": total_backfilled}


def ingest_chatgpt_snapshot(permit, chat: dict) -> dict:
    """Ingest one ChatGPT mapping from a strictly locked, non-private session."""
    _check_sync_scope(permit)
    if (not isinstance(chat, dict) or not isinstance(chat.get("mapping"), dict)
            or any(chat.get(k) for k in ("is_private", "is_temporary", "is_temporary_chat"))
            or (chat.get("id") and chat.get("conversation_id") and chat["id"] != chat["conversation_id"])):
        raise ValueError("Invalid or private ChatGPT conversation payload")

    conv_meta: dict = {}
    external, title, messages = _gpt(chat, (None, {}, ""), meta_out=conv_meta)
    # Use the same packet validation as export imports before comparing to
    # live turns. Do not archive context sent alongside the user's question.
    for item in messages:
        if item["role"] == "user":
            item["text"] = _original(item["text"])
    title = title[:180] if safe(title) else "ChatGPT"
    if not external:
        raise ValueError("Missing ChatGPT conversation ID")

    conv_meta["raw_external_id"] = str(external)
    conv_meta["platform"] = "chatgpt"
    if conv_meta.get("container_id"):
        conv_meta["source_url"] = f"https://chatgpt.com/g/{conv_meta['container_id']}/c/{external}"
    else:
        conv_meta["source_url"] = f"https://chatgpt.com/c/{external}"
    if not safe(conv_meta.get("container_name") or ""):
        conv_meta["container_name"] = None

    source = permit.web_source("chatgpt")
    live_id = _key(source, str(external))
    key = "history-" + _key("chatgpt", str(external))
    cid = _key(source, key)
    session_key = _canonical_session(source, key)
    archive = Archive(permit.database)
    stats = dict(imported=0, updated=0, skipped=0, unchanged=0, conversation_id=str(external))

    def _collect_stamps(items):
        stamps = []
        for item in items:
            for field in ("updated_at", "timestamp"):
                val = item.get(field)
                if val is not None:
                    stamps.append(_timestamp(val))
        if chat.get("update_time") is not None:
            stamps.append(_timestamp(chat["update_time"]))
        return max(stamps) if stamps else None

    def prepare(db):
        has_revoked_turns = _has_table(db, "revoked_turns")
        has_meta = _has_table(db, "conversation_meta")
        msgs = list(messages)
        full_snap_ts = _collect_stamps(msgs)
        has_live = bool(db.execute("SELECT 1 FROM conversations WHERE cid=?", (live_id,)).fetchone())
        if has_live:
            first = db.execute(
                "SELECT role,body FROM messages WHERE cid=? AND active=1 AND pos>=0 AND role IN ('user','assistant') ORDER BY pos LIMIT 1",
                (live_id,),
            ).fetchone()
            cut = next((i for i, item in enumerate(msgs) if first and (item["role"], item["text"]) == tuple(first)), 0)
            stats["skipped"] += len(msgs) - cut
            msgs = msgs[:cut]
            live_meta_targets.append((live_id, full_snap_ts))
        replace_branch = not has_live
        snapshot_ts = _collect_stamps(msgs)

        active_rows = []
        stored_ts = None
        if replace_branch and db.execute("SELECT 1 FROM conversations WHERE cid=?", (cid,)).fetchone():
            active_rows = db.execute(
                "SELECT id,role,body,ts FROM messages WHERE cid=? AND active=1 AND pos>=0 ORDER BY pos", (cid,)
            ).fetchall()
            if has_meta:
                row = db.execute("SELECT snapshot_ts FROM conversation_meta WHERE cid=?", (cid,)).fetchone()
                if row and row[0] is not None:
                    stored_ts = row[0]
            if stored_ts is None:
                row_stamps = [r["ts"] for r in active_rows if r["ts"] is not None and r["ts"] >= 0]
                if row_stamps:
                    stored_ts = max(row_stamps)
            if stored_ts is not None and (snapshot_ts is None or snapshot_ts < stored_ts):
                stats["skipped"] += len(msgs)
                return

        previous = None
        entries = []
        incoming_ids = set()
        branch_changed = False
        for pos, item in enumerate(msgs):
            role, body = item["role"], item["text"]
            node = _key(str(item["id"]))
            mid = _key(cid, node)
            if role not in ("user", "assistant") or not safe(body):
                stats["skipped"] += 1
                previous = None
                continue
            is_tombstoned = bool(db.execute("SELECT 1 FROM tombstones WHERE id=?", (mid,)).fetchone())
            if not is_tombstoned and has_revoked_turns:
                digest = _turn_digest(body)
                is_tombstoned = bool(db.execute(
                    "SELECT 1 FROM revoked_turns WHERE source=? AND session=? AND role=? AND digest=?",
                    (source, session_key, role, digest),
                ).fetchone())
            if is_tombstoned:
                stats["unchanged"] += 1
                previous = node
                continue
            old_row = db.execute("SELECT body,active,pos FROM messages WHERE id=?", (mid,)).fetchone()
            incoming_ids.add(mid)
            stamp = item.get("timestamp")
            if stamp is not None:
                stamp = datetime.fromtimestamp(_timestamp(stamp) / 1e6, timezone.utc).isoformat()
            if old_row:
                if old_row["body"] != body:
                    stats["updated"] += 1
                    branch_changed = True
                    entries.append((node, previous, role, body, stamp, pos, False))
                else:
                    stats["unchanged"] += 1
                    if replace_branch and (not old_row["active"] or old_row["pos"] != pos):
                        branch_changed = True
                    if replace_branch:
                        entries.append((node, previous, role, body, stamp, pos, False))
            else:
                stats["imported"] += 1
                branch_changed = True
                entries.append((node, previous, role, body, stamp, pos, False))
            previous = node

        # A newer snapshot can drop the previous tail without changing any
        # retained text. Equal/unknown timestamps might be a partial response.
        if (replace_branch and snapshot_ts is not None and stored_ts is not None
                and snapshot_ts > stored_ts and any(r["id"] not in incoming_ids for r in active_rows)):
            branch_changed = True
        if entries and (branch_changed or not replace_branch):
            snapshots.append((source, (key, title, entries)))
            if replace_branch:
                branch_updates.append((cid, incoming_ids, snapshot_ts))
            else:
                meta_only.append((cid, snapshot_ts))
        else:
            meta_only.append((cid, snapshot_ts))

    def _upsert_meta(db, target_cid, snap_ts):
        eff_snap = snap_ts if snap_ts is not None else conv_meta.get("snapshot_ts")
        meta_kwargs = {k: v for k, v in conv_meta.items() if k not in ("snapshot_ts", "meta_version")}
        archive.upsert_conversation_meta(
            target_cid,
            source=source,
            snapshot_ts=eff_snap,
            meta_version=conv_meta.get("meta_version") or CURRENT_META_VERSION,
            connection=db,
            **meta_kwargs,
        )

    def finalize(db):
        if conv_meta.get("container_id") and conv_meta.get("container_name") and _has_table(db, "platform_containers"):
            archive.upsert_container(
                source,
                conv_meta["container_id"],
                conv_meta.get("container_type") or "chatgpt_project",
                conv_meta["container_name"],
                connection=db,
            )
        for target_cid, keep_ids, snap_ts in branch_updates:
            if keep_ids:
                placeholders = ",".join("?" for _ in keep_ids)
                db.execute(
                    f"UPDATE messages SET active=0 WHERE cid=? AND active=1 AND pos>=0 AND id NOT IN ({placeholders})",
                    (target_cid, *keep_ids),
                )
            _upsert_meta(db, target_cid, snap_ts)
        for target_cid, snap_ts in meta_only:
            if db.execute("SELECT 1 FROM conversations WHERE cid=?", (target_cid,)).fetchone():
                _upsert_meta(db, target_cid, snap_ts)
        for target_cid, snap_ts in live_meta_targets:
            if db.execute("SELECT 1 FROM conversations WHERE cid=?", (target_cid,)).fetchone():
                _upsert_meta(db, target_cid, snap_ts)
        permit.check(db)

    snapshots: list = []
    branch_updates: list = []
    meta_only: list = []
    live_meta_targets: list = []
    archive._ingest(
        permit.project,
        "web-sync:chatgpt",
        lambda _: snapshots,
        append=True,
        preflight=prepare,
        finalize=finalize,
        auto_profile=permit.policy.get("auto_profile") is True,
    )
    return stats


def legacy_chatgpt_stats(permit) -> dict:
    """Count pre-lock ChatGPT conversations currently quarantined under web:chatgpt:<account>."""
    legacy = "web:chatgpt:" + permit.account
    active = permit.web_source("chatgpt")
    bound = bool(permit.chatgpt_digest)
    scoped = bool(permit.chatgpt_digest and permit.chatgpt_digest.startswith("scope:"))
    if not bound or legacy == active:
        return dict(conversations=0, messages=0, bound=bound, scoped=scoped)
    with closing(Archive(permit.database)._connect()) as db:
        row = db.execute(
            """SELECT count(DISTINCT c.cid), count(m.id)
               FROM conversations c JOIN messages m ON m.cid=c.cid
               WHERE c.project=? AND c.source=? AND m.active=1 AND m.injected=0""",
            (permit.project, legacy),
        ).fetchone()
    return dict(conversations=row[0] or 0, messages=row[1] or 0, bound=bound, scoped=scoped)


def migrate_legacy_chatgpt(permit) -> dict:
    """Explicitly migrate pre-lock ChatGPT conversations into the current locked ChatGPT source.

    Requires explicit user confirmation in the caller so unbound records are never
    silently re-attributed without user approval. Preserves rich trees and originals
    and deactivates legacy copies to avoid duplicates in the UI.
    """
    _check_sync_scope(permit)
    legacy = "web:chatgpt:" + permit.account
    target_source = permit.web_source("chatgpt")
    if legacy == target_source:
        return dict(conversations=0, migrated=0, skipped=0)

    archive = Archive(permit.database)
    legacy_cids: list[str] = []
    snapshots: list = []
    rich_copies: list[tuple[str, str]] = []
    orig_copies: list[tuple[str, str, str, str]] = []
    conv_meta_copies: list[tuple[str, dict]] = []
    msg_meta_copies: list[tuple[str, str | None, dict | None]] = []
    container_copies: list[tuple[str, str, str, dict | None]] = []
    migrated_msgs = 0
    skipped_msgs = 0

    # Read and migrate under the same write transaction. A revocation or
    # incoming turn must not race the copy and subsequent deactivation.
    def prepare(db):
        nonlocal migrated_msgs, skipped_msgs
        has_rich = _has_table(db, "web_rich")
        has_orig = _has_table(db, "web_originals")
        has_msg_meta = _has_table(db, "message_meta")
        has_meta = _has_meta_schema(db)
        if _has_table(db, "platform_containers"):
            for crow in db.execute(
                "SELECT container_id, container_type, name, meta_json FROM platform_containers WHERE source_prefix=?",
                (legacy,),
            ):
                cmeta = None
                if crow["meta_json"]:
                    try:
                        cmeta = json.loads(crow["meta_json"])
                    except ValueError:
                        cmeta = None
                container_copies.append((crow["container_id"], crow["container_type"], crow["name"], cmeta))
        convs = db.execute(
            """SELECT DISTINCT c.cid, c.external_id, c.title
               FROM conversations c JOIN messages m ON m.cid=c.cid
               WHERE c.project=? AND c.source=? AND m.active=1 AND m.injected=0
               ORDER BY c.rowid ASC""",
            (permit.project, legacy),
        ).fetchall()
        for conv in convs:
            old_cid = conv["cid"]
            ext = conv["external_id"]
            new_cid = _key(target_source, ext)
            session = _canonical_session(target_source, ext)
            rows = db.execute(
                """SELECT id, node, parent, role, body, original_ts, pos, injected
                   FROM messages WHERE cid=? AND active=1 AND injected=0 ORDER BY pos ASC""",
                (old_cid,),
            ).fetchall()
            if not rows:
                continue
            entries = []
            for r in rows:
                new_mid = _key(new_cid, r["node"])
                if db.execute("SELECT 1 FROM tombstones WHERE id=?", (new_mid,)).fetchone():
                    skipped_msgs += 1
                    continue
                if db.execute("""SELECT 1 FROM revoked_turns
                                 WHERE source=? AND session=? AND role=? AND digest=?""",
                              (target_source, session, r["role"], _turn_digest(r["body"]))).fetchone():
                    skipped_msgs += 1
                    continue
                if db.execute("SELECT 1 FROM messages WHERE id=? OR (cid=? AND pos=? AND active=1)",
                              (new_mid, new_cid, r["pos"])).fetchone():
                    skipped_msgs += 1
                    continue
                entries.append((r["node"], r["parent"], r["role"], r["body"], r["original_ts"], r["pos"], False))
                migrated_msgs += 1
                if has_rich:
                    rc = db.execute("SELECT content FROM web_rich WHERE mid=?", (r["id"],)).fetchone()
                    if rc:
                        rich_copies.append((new_mid, rc[0]))
                if has_orig:
                    for og in db.execute("SELECT name, mime, digest FROM web_originals WHERE mid=?", (r["id"],)):
                        orig_copies.append((new_mid, og[0], og[1], og[2]))
                if has_msg_meta:
                    mm = db.execute("SELECT kind, meta_json FROM message_meta WHERE mid=?", (r["id"],)).fetchone()
                    if mm:
                        mm_dict = None
                        if mm["meta_json"]:
                            try:
                                mm_dict = json.loads(mm["meta_json"])
                            except ValueError:
                                mm_dict = None
                        msg_meta_copies.append((new_mid, mm["kind"], mm_dict))
            legacy_cids.append(old_cid)
            if entries:
                snapshots.append((target_source, (ext, conv["title"], entries)))
                if has_meta:
                    old_meta = archive.get_conversation_meta(old_cid, connection=db)
                    if old_meta:
                        conv_meta_copies.append((new_cid, old_meta))

    def finalize(db):
        if rich_copies:
            db.execute("CREATE TABLE IF NOT EXISTS web_rich(mid TEXT PRIMARY KEY, content TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO web_rich(mid, content) VALUES(?,?)",
                rich_copies,
            )
        if orig_copies:
            db.executemany(
                "INSERT OR IGNORE INTO web_originals(mid, name, mime, digest) VALUES(?,?,?,?)",
                orig_copies,
            )
        for cid_val, ctype, cname, cmeta in container_copies:
            archive.upsert_container(target_source, cid_val, ctype, cname, meta=cmeta, connection=db)
        for new_cid, old_meta in conv_meta_copies:
            archive.upsert_conversation_meta(
                new_cid,
                source=target_source,
                snapshot_ts=old_meta.get("snapshot_ts"),
                raw_external_id=old_meta.get("raw_external_id"),
                platform=old_meta.get("platform"),
                container_id=old_meta.get("container_id"),
                container_name=old_meta.get("container_name"),
                container_type=old_meta.get("container_type"),
                workspace_path=old_meta.get("workspace_path"),
                branch=old_meta.get("branch"),
                model=old_meta.get("model"),
                source_url=old_meta.get("source_url"),
                parent_external_id=old_meta.get("parent_external_id"),
                features=old_meta.get("features"),
                meta=old_meta.get("meta") or None,
                meta_version=old_meta.get("meta_version") or 0,
                connection=db,
            )
        if msg_meta_copies:
            archive.upsert_message_meta(msg_meta_copies, connection=db)
        db.executemany("UPDATE messages SET active=0 WHERE cid=? AND active=1",
                       ((cid,) for cid in legacy_cids))
        permit.check(db)

    archive._ingest(
        permit.project,
        "legacy-migration:chatgpt",
        lambda _: snapshots,
        append=True,
        preflight=prepare,
        finalize=finalize,
    )
    return dict(conversations=len(legacy_cids), migrated=migrated_msgs, skipped=skipped_msgs)


def downloads_dir() -> Path:
    if os.name == "nt":
        try:
            import ctypes
            from uuid import UUID
            # FOLDERID_Downloads = {374DE290-123F-4565-9164-39C4925E467B}
            guid = UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le
            buf = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(guid, 0, None, ctypes.byref(buf)) == 0 and buf.value:
                path = Path(buf.value)
                ctypes.windll.ole32.CoTaskMemFree(buf)
                if path.is_dir():
                    return path
        except Exception:
            pass
    return Path.home() / "Downloads"


def _classify_zip(path: Path) -> str | None:
    try:
        st = path.stat()
        if not 0 < st.st_size <= EXPORT_LIMIT:
            return None
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except (OSError, zipfile.BadZipFile, ValueError):
        return None
    has_gpt = any(_CHATGPT_JSON_RE.fullmatch(Path(n).name) for n in names)
    has_gem = any(
        _GEMINI_JSON_RE.fullmatch(Path(n).name)
        and ("/" not in n or re.search(r"gemini|bard", n, re.I))
        for n in names
    )
    # Distinguish Takeout Gemini exports (which contain MyActivity or gemini/bard paths) from ChatGPT exports
    if has_gem and any(re.search(r"gemini|bard|myactivity|我的活动|我的活動", n, re.I) for n in names):
        return "gemini"
    if has_gpt:
        # Exclude Memory's own sync bundles (which include manifest.json + tombstones.json)
        if "manifest.json" in names and "tombstones.json" in names:
            return None
        return "chatgpt"
    return None


def scan_downloads_exports(directory: Path | str | None = None, *, limit: int = 30) -> list[dict]:
    """Quickly scan recent Downloads ZIPs (central directory only) for ChatGPT/Gemini exports."""
    base = Path(directory).expanduser().resolve() if directory is not None else downloads_dir()
    if not base.is_dir():
        return []
    try:
        zips = sorted(
            (p for p in base.iterdir() if p.is_file() and p.suffix.lower() == ".zip" and not p.is_symlink()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:limit]
    except OSError:
        return []
    found = []
    for path in zips:
        platform = _classify_zip(path)
        if platform:
            st = path.stat()
            found.append({
                "platform": platform,
                "path": str(path),
                "name": path.name,
                "size": st.st_size,
                "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
            })
    return found


def import_detected_export(permit, file_path: Path | str, platform: str, *, downloads: Path | None = None) -> dict:
    """Import a verified ChatGPT/Gemini export ZIP discovered inside Downloads."""
    if platform not in ("chatgpt", "gemini"):
        raise ValueError("Unsupported web platform")
    if not permit.continuous or permit.policy.get("manage") is not True:
        raise ValueError("Local management not authorized")
    permit.check()
    base = (downloads or downloads_dir()).expanduser().resolve()
    target = Path(file_path).expanduser().resolve(strict=True)
    if target.is_symlink() or not target.is_file() or not target.is_relative_to(base):
        raise ValueError("Export file must reside in Downloads")
    if _classify_zip(target) != platform:
        raise ValueError("File does not match expected export format")
    from . import history
    prev = os.environ.get("MEMORY_WEB_HOME")
    os.environ["MEMORY_WEB_HOME"] = str(permit.database.parent)
    try:
        return history.run(platform, [target], apply=True)
    finally:
        if prev is None:
            os.environ.pop("MEMORY_WEB_HOME", None)
        else:
            os.environ["MEMORY_WEB_HOME"] = prev
