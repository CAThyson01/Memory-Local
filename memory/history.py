"""Explicit, local history import into the active recall stores."""
import argparse
from collections import Counter
from contextlib import closing, nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import zipfile

from . import exchange
from .archive import Archive, _canonical_session, _clean_meta_str, _has_meta_schema, _key, _timestamp, _turn_digest
from .coding import FILES, folder
from .coding_hooks import safe
from .mcp import ExistingArchive
from .originals import ImportOriginals

WEB = ("chatgpt", "gemini")
_CONV_META_KEYS = (
    "snapshot_ts", "raw_external_id", "platform", "container_id", "container_name",
    "container_type", "workspace_path", "branch", "model", "source_url",
    "parent_external_id", "features",
)


def _prepare_conv_meta(conv_meta, snapshot_ts, *, paused=False):
    if not isinstance(conv_meta, dict):
        return {}
    if paused:
        # Aggregates can include tool names, branches or labels drawn only from withheld turns.
        return {key: conv_meta[key] for key in ("platform", "container_name", "container_type", "workspace_path")
                if conv_meta.get(key)}
    kwargs = {}
    for k in _CONV_META_KEYS:
        if k in conv_meta and conv_meta[k] is not None:
            kwargs[k] = conv_meta[k]
    meta_extra = conv_meta.get("meta")
    if meta_extra is None and "meta_json" in conv_meta:
        raw_mj = conv_meta["meta_json"]
        if isinstance(raw_mj, dict):
            meta_extra = raw_mj
        elif isinstance(raw_mj, str) and raw_mj.strip():
            try:
                loaded = json.loads(raw_mj)
                if isinstance(loaded, dict):
                    meta_extra = loaded
            except ValueError:
                meta_extra = None
    if isinstance(meta_extra, dict) and meta_extra:
        kwargs["meta"] = dict(meta_extra)
    if snapshot_ts is not None:
        old_ts = kwargs.get("snapshot_ts")
        kwargs["snapshot_ts"] = max(old_ts, snapshot_ts) if isinstance(old_ts, int) else snapshot_ts
    return kwargs


def _map_message_meta(conv_meta, id_to_mid, node_to_mid):
    if not isinstance(conv_meta, dict):
        return []
    raw_items = conv_meta.get("message_meta")
    if not isinstance(raw_items, (list, tuple)):
        return []
    mapped = []
    for entry in raw_items:
        if not isinstance(entry, (list, tuple)) or len(entry) != 3:
            continue
        raw_id, kind, m_meta = entry
        key_str = str(raw_id)
        mid = id_to_mid.get(key_str) or node_to_mid.get(key_str)
        if mid:
            mapped.append((mid, kind, m_meta))
    return mapped


def destination(platform, workspace, *, require_capture=False):
    if platform in WEB:
        root = exchange.web_root()
        policy = json.loads((root / "permit.json").read_bytes())
        path = root / "personal.db"
        if (policy["mode"] != "web-archive" or policy.get("continuous") is not True
                or policy.get("manage") is not True
                or path.is_symlink()
                or os.path.normcase(str(Path(policy["database"]).resolve())) != os.path.normcase(str(path.resolve()))
                or os.path.normcase(str(path.resolve(strict=True))) != os.path.normcase(str(path))):
            raise ValueError("Enable managed web memory first.")
        source = "web:" + platform + ":" + policy["account"]
        if platform == "gemini":
            digest = policy.get("gemini_digest", "")
            if not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Bind the Gemini account first.")
            source += ":" + _key("gemini", digest)
        elif platform == "chatgpt":
            pin_path = root / "chatgpt.sha256"
            if pin_path.exists():
                pin = pin_path.read_text("ascii")
                if not re.fullmatch("(?:scope:)?[0-9a-f]{64}", pin):
                    raise ValueError("Invalid ChatGPT profile lock.")
                source += ":" + _key("chatgpt", pin)
        return path, policy["project"], source
    if platform not in FILES or not workspace:
        raise ValueError("Select a coding workspace.")
    work = Path(workspace).expanduser().resolve(strict=True)
    if not work.is_dir():
        raise ValueError("Select a directory.")
    root = folder(exchange.workspace_root(work))
    try:
        grant = exchange.permission(root, platform)
    except (OSError, ValueError):
        raise ValueError("Connect this client to the project first.") from None
    if not grant.get("auto"):
        raise ValueError("Enable automatic memory for this client first.")
    if require_capture and grant.get("capture") is not True:
        raise ValueError("Automatic import requires conversation capture permission.")
    return root / "personal.db", "coding", exchange.chat_source(platform)


def _capture_gaps(root, platform):
    grant = exchange.permission(root, platform)
    gaps = list(grant.get("capture_gaps_us", []))
    if "capture_paused_us" in grant:
        gaps.append([grant["capture_paused_us"], sys.maxsize])
    return gaps


def _paused_items(messages, gaps):
    """Check individual turns, never the file mtime of a resumed conversation."""
    excluded = set()
    blocked_turn = False
    for item in messages:
        stamp = item.get("timestamp")
        when = _timestamp(stamp) if stamp is not None else None
        blocked = when is None or any(start <= when <= end for start, end in gaps)
        if item["role"] == "user":
            blocked_turn = blocked
        if blocked or blocked_turn:
            excluded.add(item["id"])
    return excluded


def _missing_coding_messages(messages, live_rows, revoked):
    """Match recorded turns once. A common reply like 'Done' is not a turn identifier."""
    live_users = Counter()
    live_pairs = Counter()
    live_tools = Counter()
    last_prompt = {}
    for cid, role, body in live_rows:
        if role == "user":
            live_users[body] += 1
            last_prompt[cid] = body
        elif role == "assistant":
            live_pairs[(last_prompt.pop(cid, None), body)] += 1
        elif role == "tool":
            live_tools[body] += 1
    counts = Counter(item["text"] for item in messages if item["role"] == "user")
    kept = []
    skip_reply = matched_turn = False
    withdrawn = False
    for i, item in enumerate(messages):
        role, text = item["role"], item["text"]
        if role == "user":
            skip_reply = matched_turn = False
            withdrawn = bool(revoked and ("user", _turn_digest(text)) in revoked)
            if live_users[text]:
                j = i + 1
                while j < len(messages) and messages[j]["role"] == "tool":
                    j += 1
                reply = messages[j]["text"] if j < len(messages) and messages[j]["role"] == "assistant" else None
                if counts[text] == 1 or live_pairs[(text, reply)] > 0:
                    live_users[text] -= 1
                    live_pairs[(text, reply)] -= 1
                    skip_reply = matched_turn = True
                    continue
        elif role == "assistant":
            if skip_reply or (withdrawn and live_pairs[(None, text)]):
                skip_reply = False
                continue
        elif role == "tool" and (withdrawn or (matched_turn and live_tools[text])):
            if live_tools[text]:
                live_tools[text] -= 1
            continue
        kept.append(item)
    return kept


def run(platform, paths, workspace=None, *, apply=False, include_activity=True,
        require_capture=False, respect_pauses=False):
    if platform in WEB:
        from . import web_import as imp
    else:
        from . import coding_import as imp
    reader = getattr(imp, "conversations_with_meta", None)
    use_meta = reader is not None
    if not use_meta:
        reader = imp.conversations
    path, project, source = destination(platform, workspace, require_capture=require_capture)
    # Only an explicit file selection may restore history from a capture pause.
    protected = platform not in WEB and (require_capture or respect_pauses)
    gaps = _capture_gaps(path.parent, platform) if protected else []
    result = dict(conversations=0, imported=0, updated=0, skipped=0, unchanged=0, originals=0, omitted=0)
    seen = {}

    def snapshots(db):
        media = ImportOriginals(db, apply)
        has_revoked_turns = bool(db and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='revoked_turns'").fetchone())
        has_meta = bool(db and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_meta'").fetchone())
        for file in paths:
            rows = (reader(platform, Path(file)) if platform in WEB
                    else reader(platform, Path(file), workspace=workspace, include_activity=include_activity))
            for row in rows:
                if use_meta:
                    external, title, messages, conv_meta = row
                else:
                    external, title, messages = row
                    conv_meta = None
                if not external:
                    raise ValueError("Missing session identifier.")
                paused = _paused_items(messages, gaps) if gaps else set()
                all_paused = bool(paused) and len(paused) >= len(messages)
                if paused:
                    # Session titles can be generated from a withheld prompt.
                    title = platform
                live = str(external) if platform in WEB else _key(platform, str(external))
                key = "history-" + _key(platform, str(external))
                cid = _key(source, key)
                session_key = _canonical_session(source, key)
                turn_sources = (source, exchange.CHAT) if source.startswith(exchange.CHAT + ":") else (source,)
                revoked = set()
                if has_revoked_turns:
                    slots = ",".join("?" for _ in turn_sources)
                    revoked = {tuple(r) for r in db.execute(
                        f"SELECT role,digest FROM revoked_turns WHERE source IN ({slots}) AND session=?",
                        (*turn_sources, session_key))}
                if revoked and platform not in WEB:
                    title = platform
                # Live hooks use different message IDs. Keep only the historical
                # prefix preceding the first matching live turn, never replace it.
                live_ids = [_key(source, live)]
                if platform not in WEB:
                    live_ids.append(_key(exchange.CHAT, live))
                existing_live = [lid for lid in live_ids if db and db.execute(
                    "SELECT 1 FROM messages WHERE cid=? AND pos>=0 LIMIT 1", (lid,)).fetchone()]
                live_id = existing_live[0] if existing_live else None
                if live_id:
                    if platform in WEB:
                        first = db.execute("SELECT role,body FROM messages WHERE cid=? AND active=1 AND pos>=0 "
                                           "AND role IN ('user','assistant') ORDER BY pos LIMIT 1", (live_id,)).fetchone()
                        cut = next((i for i, item in enumerate(messages)
                                    if first and (item["role"], item["text"]) == tuple(first)), 0)
                        result["skipped"] += len(messages) - cut
                        messages = messages[:cut]
                    else:
                        # For coding transcripts, deduplicate only turns already captured by live hooks
                        # so later missed turns and tool activity steps are still imported cleanly.
                        slots = ",".join("?" for _ in existing_live)
                        live_rows = db.execute(
                            f"SELECT cid,role,body FROM messages WHERE cid IN ({slots}) AND active=1 AND pos>=0 "
                            "ORDER BY cid,pos", existing_live)
                        kept = _missing_coding_messages(messages, live_rows, revoked)
                        result["skipped"] += len(messages) - len(kept)
                        messages = kept
                replace_branch = platform == "chatgpt" and not live_id
                snapshot_ts = None
                if replace_branch:
                    stamps = []
                    for item in messages:
                        for field in ("updated_at", "timestamp"):
                            val = item.get(field)
                            if val is not None:
                                stamps.append(_timestamp(val))
                    if stamps:
                        snapshot_ts = max(stamps)
                    if db and db.execute("SELECT 1 FROM messages WHERE cid=? AND pos>=0 LIMIT 1", (cid,)).fetchone():
                        active_rows = db.execute(
                            "SELECT id,role,body,ts FROM messages WHERE cid=? AND active=1 AND pos>=0 ORDER BY pos",
                            (cid,)).fetchall()
                        stored_ts = None
                        if has_meta:
                            meta_row = db.execute(
                                "SELECT snapshot_ts FROM conversation_meta WHERE cid=?", (cid,)).fetchone()
                            if meta_row and meta_row[0] is not None:
                                stored_ts = meta_row[0]
                        if stored_ts is None:
                            row_stamps = [r["ts"] for r in active_rows if r["ts"] is not None and r["ts"] >= 0]
                            if row_stamps:
                                stored_ts = max(row_stamps)
                        if snapshot_ts is not None and stored_ts is not None and snapshot_ts < stored_ts:
                            result["skipped"] += len(messages)
                            continue
                        incoming_pairs = [
                            (_key(cid, _key(str(item["id"]))), item["role"], item["text"])
                            for item in messages if item["role"] in ("user", "assistant") and safe(item["text"])
                        ]
                        active_pairs = [(r["id"], r["role"], r["body"]) for r in active_rows]
                        if (active_pairs and len(incoming_pairs) < len(active_pairs)
                                and active_pairs[:len(incoming_pairs)] == incoming_pairs
                                and (snapshot_ts is None or stored_ts is None or snapshot_ts <= stored_ts)):
                            result["unchanged"] += len(incoming_pairs)
                            continue
                previous = None
                entries = []
                reposition = []
                branch_changed = False
                incoming_ids = set()
                id_to_mid = {}
                node_to_mid = {}
                for pos, item in enumerate(messages):
                    if item["id"] in paused:
                        result["skipped"] += 1
                        previous = None
                        continue
                    role, body = item["role"], item["text"]
                    node = _key(str(item["id"]))
                    mid = Archive.message_id(cid, node)
                    if role not in ("user", "assistant", "tool") or not safe(body):
                        result["skipped"] += 1
                        previous = None
                        continue
                    is_tombstoned = bool(db and db.execute(
                        "SELECT 1 FROM tombstones WHERE id=?", (mid,)).fetchone())
                    if not is_tombstoned and revoked:
                        is_tombstoned = (role, _turn_digest(body)) in revoked
                    old_row = (db.execute("SELECT body,active,pos,parent FROM messages WHERE id=? AND pos>=0", (mid,)).fetchone()
                               if db and mid not in seen else None)
                    exists_msg = mid in seen or bool(old_row)
                    originals = item.get("originals", [])
                    if originals and not is_tombstoned and (not exists_msg or (seen[mid] == _key(role, body) if mid in seen else db.execute(
                            """SELECT 1 FROM messages WHERE id=? AND active=1 AND pos>=0 AND injected=0
                               AND body=? AND role=?""", (mid, body, role)).fetchone())):
                        for original in originals:
                            counter = media.add(mid, original)
                            if counter:
                                result[counter] += 1
                    if is_tombstoned:
                        result["unchanged"] += 1
                        previous = node
                        continue
                    incoming_ids.add(mid)
                    id_to_mid[str(item["id"])] = mid
                    node_to_mid[node] = mid
                    stamp = item.get("timestamp")
                    if stamp is not None:
                        stamp = datetime.fromtimestamp(_timestamp(stamp) / 1e6, timezone.utc).isoformat()
                    if exists_msg:
                        changed_body = (old_row is not None and old_row["body"] != body) or (
                            mid in seen and seen[mid] != _key(role, body))
                        reactivated = replace_branch and old_row is not None and (
                            not old_row["active"] or old_row["pos"] != pos)
                        if changed_body:
                            result["updated"] += 1
                            seen[mid] = _key(role, body)
                            branch_changed = True
                            entries.append((node, previous, role, body, stamp, pos, False))
                        else:
                            result["unchanged"] += 1
                            if reactivated:
                                branch_changed = True
                            if replace_branch:
                                entries.append((node, previous, role, body, stamp, pos, False))
                            elif old_row is not None and (old_row["pos"] != pos or old_row["parent"] != previous):
                                reposition.append((node, previous, role, body, stamp, pos, False))
                        previous = node
                        continue
                    seen[mid] = _key(role, body)
                    branch_changed = True
                    result["imported"] += 1
                    entries.append((node, previous, role, body, stamp, pos, False))
                    previous = node
                if replace_branch and db and not branch_changed:
                    active_ids = {r[0] for r in db.execute(
                        "SELECT id FROM messages WHERE cid=? AND active=1 AND pos>=0", (cid,))}
                    if active_ids != incoming_ids:
                        branch_changed = True
                mapped_msg_meta = _map_message_meta(conv_meta, id_to_mid, node_to_mid)
                withheld = bool(paused or (revoked and platform not in WEB))
                if withheld:
                    # A model or label may be inherited from an earlier, excluded step.
                    mapped_msg_meta = [(mid, kind, None) for mid, kind, _ in mapped_msg_meta]
                meta_kwargs = {} if all_paused else _prepare_conv_meta(conv_meta, snapshot_ts, paused=withheld)
                if entries and branch_changed:
                    if reposition and not replace_branch:
                        entries = sorted([*entries, *reposition], key=lambda item: item[5])
                    result["conversations"] += 1
                    label = title[:180] if safe(title) else platform
                    meta_targets = [cid, *existing_live]
                    yield (source, (key, label, entries)), replace_branch, cid, snapshot_ts, meta_targets, meta_kwargs, mapped_msg_meta
                else:
                    existing_conv = bool(db and db.execute(
                        "SELECT 1 FROM conversations WHERE cid=?", (cid,)).fetchone())
                    meta_targets = ([cid] if existing_conv else []) + existing_live
                    if meta_targets and (meta_kwargs or mapped_msg_meta):
                        yield None, False, cid, snapshot_ts, meta_targets, meta_kwargs, mapped_msg_meta

    try:
        if apply:
            archive = Archive(path)
            if platform not in WEB and workspace:
                work_root = exchange.workspace_root(Path(workspace).expanduser().resolve(strict=True))
                if work_root.name and not (path.parent / "workspace-name").exists():
                    (path.parent / "workspace-name").write_text(work_root.name[:120], encoding="utf8")
            with closing(archive._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                for snapshot, replace_branch, cid, snapshot_ts, meta_targets, meta_kwargs, msg_meta in snapshots(db):
                    if snapshot is not None:
                        archive._ingest(project, "history:" + platform, lambda _: [snapshot],
                                        append=not replace_branch, connection=db)
                    if meta_kwargs and _has_meta_schema(db):
                        c_id = meta_kwargs.get("container_id")
                        c_name = _clean_meta_str(meta_kwargs.get("container_name"), 180)
                        c_type = meta_kwargs.get("container_type")
                        if c_id and c_name and c_type:
                            archive.upsert_container(source, c_id, c_type, c_name, connection=db)
                        for target_cid in meta_targets:
                            archive.upsert_conversation_meta(target_cid, source=source, connection=db, **meta_kwargs)
                    elif snapshot is not None and snapshot_ts is not None:
                        db.execute("""INSERT INTO conversation_meta(cid,snapshot_ts) VALUES(?,?)
                                      ON CONFLICT(cid) DO UPDATE SET snapshot_ts=max(coalesce(snapshot_ts,-1),excluded.snapshot_ts)""",
                                   (cid, snapshot_ts))
                    if msg_meta and _has_meta_schema(db):
                        archive.upsert_message_meta(msg_meta, connection=db)
                if destination(platform, workspace, require_capture=require_capture) != (path, project, source):
                    raise ValueError("Destination changed.")
                if protected and _capture_gaps(path.parent, platform) != gaps:
                    raise ValueError("Capture permissions changed.")
        else:
            with closing(ExistingArchive(path)._connect()) if path.exists() else nullcontext() as db:
                for _ in snapshots(db):
                    pass
        return result
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError, OSError,
            sqlite3.Error, zipfile.BadZipFile, RecursionError) as exc:
        raise ValueError("Check the export format, local permissions and workspace.") from exc


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=[*WEB, *FILES], nargs="?")
    parser.add_argument("files", type=Path, nargs="*")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--apply", action="store_true", help="Write selected history. Default is preview only.")
    args = parser.parse_args()
    if not args.platform:
        from .history_dialog import show
        return show()
    if not args.files:
        parser.error("Select at least one export file.")
    try:
        stats = run(args.platform, args.files, args.workspace, apply=args.apply)
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        parser.error(str(exc) if type(exc) is ValueError else "Check local archive and permissions.")
    print(json.dumps(dict(preview=not args.apply, **stats)))


if __name__ == "__main__":
    main()
