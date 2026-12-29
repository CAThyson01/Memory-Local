"""Idempotent schema migration, container resolution, and local history backfill."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3

from . import discovery, exchange
from .archive import (
    CURRENT_META_VERSION,
    Archive,
    _has_meta_schema,
    _has_table,
    _key,
)
from .mcp import ExistingArchive

_HASH_DIR = re.compile(r"[0-9a-f]{64}")
_BACKFILL_KEYS = (
    "checked",
    "synced",
    "conversations",
    "imported",
    "updated",
    "unchanged",
    "skipped",
    "originals",
    "errors",
)


def _authorized_web_db(web_dir: Path):
    if web_dir.is_symlink() or not web_dir.is_dir():
        return None
    permit_path = web_dir / "permit.json"
    db_path = web_dir / "personal.db"
    if (permit_path.is_symlink() or not permit_path.is_file()
            or db_path.is_symlink() or not db_path.is_file()):
        return None
    try:
        if db_path != db_path.resolve(strict=True):
            return None
        policy = json.loads(permit_path.read_bytes())
        if (not isinstance(policy, dict)
                or policy.get("mode") != "web-archive"
                or policy.get("continuous") is not True
                or policy.get("manage") is not True):
            return None
        if (not exchange.same_path(Path(policy["database"]), db_path)
                or not isinstance(policy.get("account"), str)
                or not isinstance(policy.get("project"), str)):
            return None
        sources = []
        digest = policy.get("gemini_digest")
        if isinstance(digest, str) and _HASH_DIR.fullmatch(digest):
            sources.append("web:gemini:" + policy["account"] + ":" + _key("gemini", digest))
        lock = web_dir / "chatgpt.sha256"
        if lock.is_file() and not lock.is_symlink():
            pin = lock.read_text("ascii")
            if re.fullmatch("scope:[0-9a-f]{64}", pin):
                sources.append("web:chatgpt:" + policy["account"] + ":" + _key("chatgpt", pin))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (db_path, policy["project"], sources) if sources else None


def _authorized_coding_dbs(coding_dir: Path) -> list[Path]:
    if coding_dir.is_symlink() or not coding_dir.is_dir():
        return []
    dbs: list[Path] = []
    for root in sorted(coding_dir.glob("*")):
        try:
            if (not _HASH_DIR.fullmatch(root.name)
                    or root.is_symlink()
                    or not root.is_dir()
                    or root != root.resolve(strict=True)):
                continue
            db_path = root / "personal.db"
            if (db_path.is_symlink()
                    or not db_path.is_file()
                    or db_path != db_path.resolve(strict=True)):
                continue
            if exchange.allowed_clients(root):
                dbs.append(db_path)
        except (OSError, ValueError):
            continue
    return dbs


def _standalone_vault_db(coding_home, coding_dir: Path) -> Path | None:
    if coding_home is None:
        candidate = exchange.home() / "personal.db"
    elif coding_dir.name == "coding":
        candidate = coding_dir.parent / "personal.db"
    else:
        return None
    try:
        if (candidate.is_symlink()
                or not candidate.is_file()
                or candidate != candidate.resolve(strict=True)):
            return None
    except OSError:
        return None
    return candidate


def _needs_migration(db: sqlite3.Connection) -> bool:
    return not (
        _has_meta_schema(db)
        and _has_table(db, "platform_containers")
        and _has_table(db, "message_meta")
    )


def _resolve_containers(db: sqlite3.Connection, scope, *, dry_run: bool = False) -> int:
    if not _has_meta_schema(db) or not _has_table(db, "platform_containers"):
        return 0
    where, params = scope
    rows = db.execute(
        f"""SELECT cm.cid, cm.container_id, cm.container_type, c.source
           FROM conversation_meta cm
           JOIN conversations c ON c.cid=cm.cid
           WHERE cm.container_id IS NOT NULL AND cm.container_id != ''
             AND (cm.container_name IS NULL OR cm.container_name = '') {where}
             AND EXISTS (SELECT 1 FROM messages m WHERE m.cid=c.cid AND m.active=1 AND m.injected=0)""",
        params,
    ).fetchall()
    resolved = 0
    for row in rows:
        source = row["source"]
        if not source:
            continue
        best = db.execute(
            """SELECT name, container_type
               FROM platform_containers
               WHERE container_id=? AND name!='' AND (source_prefix=? OR instr(?,source_prefix || ':')=1)
               ORDER BY length(source_prefix) DESC LIMIT 1""",
            (row["container_id"], source, source),
        ).fetchone()
        if best is None:
            continue
        resolved += 1
        if not dry_run:
            db.execute(
                """UPDATE conversation_meta
                   SET container_name=?,
                       container_type=COALESCE(NULLIF(container_type,''), ?)
                   WHERE cid=?""",
                (best["name"], best["container_type"], row["cid"]),
            )
    return resolved


def _count_legacy_unrecoverable(db: sqlite3.Connection, scope) -> int:
    where, params = scope
    if _has_meta_schema(db):
        where += " AND NOT EXISTS (SELECT 1 FROM conversation_meta cm WHERE cm.cid=c.cid AND cm.meta_version>=?)"
        params = (*params, CURRENT_META_VERSION)
    row = db.execute(
        f"""SELECT count(*) FROM conversations c
            WHERE EXISTS (SELECT 1 FROM messages m WHERE m.cid=c.cid AND m.active=1 AND m.injected=0) {where}""",
        params,
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _empty_coding_stats() -> dict[str, int]:
    return dict.fromkeys(_BACKFILL_KEYS, 0)


def _run_coding_backfill(coding_home, coding_dir: Path, *, dry_run: bool) -> dict[str, int]:
    if ((coding_home is not None and coding_dir.name != "coding")
            or not coding_dir.is_dir() or coding_dir.resolve() != coding_dir):
        return _empty_coding_stats()
    need_env_scope = (
        coding_home is not None
        and coding_dir.name == "coding"
        and not exchange.same_path(coding_dir, exchange.home() / "coding")
    )
    prev_env = os.environ.get("MEMORY_HOME")
    if need_env_scope:
        os.environ["MEMORY_HOME"] = str(coding_dir.parent)
    try:
        raw = discovery._sync_files(None, apply=not dry_run)
        return {k: int(raw.get(k, 0) or 0) for k in _BACKFILL_KEYS}
    finally:
        if need_env_scope:
            if prev_env is None:
                os.environ.pop("MEMORY_HOME", None)
            else:
                os.environ["MEMORY_HOME"] = prev_env


def _collect_stores(web_dir: Path, coding_home, coding_dir: Path, include_vault: bool):
    stores = []
    seen = set()

    def add(kind, db_path, project=None, sources=()):
        if db_path is None or db_path in seen:
            return
        seen.add(db_path)
        scope = ("", ())
        if project is not None:
            slots = ",".join("?" for _ in sources)
            scope = (f" AND c.project=? AND c.source IN ({slots})", (project, *sources))
        stores.append((kind, db_path, scope))

    web = _authorized_web_db(web_dir)
    if web:
        add("web", *web)
    for coding_db in _authorized_coding_dbs(coding_dir):
        add("coding", coding_db, "coding", exchange.coding_sources(coding_db.parent))
    if include_vault:
        add("vault", _standalone_vault_db(coding_home, coding_dir))
    return stores


def backfill_all(*, web_home=None, coding_home=None, dry_run: bool = False, include_vault=True) -> dict:
    """Migrate schemas, resolve containers, and backfill authorized local coding transcripts."""
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be a boolean")
    web_dir = (
        Path(web_home).expanduser().absolute()
        if web_home is not None
        else exchange.web_root()
    )
    coding_dir = (
        Path(coding_home).expanduser().absolute()
        if coding_home is not None
        else (exchange.home() / "coding")
    )

    migrated = 0
    containers_resolved = 0
    initial_paths = set()
    failed = set()

    for _, db_path, scope in _collect_stores(web_dir, coding_home, coding_dir, include_vault):
        initial_paths.add(db_path)
        try:
            with closing(ExistingArchive(db_path)._connect()) as ro_db:
                needs_mig = _needs_migration(ro_db)
                if dry_run:
                    containers_resolved += _resolve_containers(ro_db, scope, dry_run=True)
            if not dry_run:
                archive = Archive(db_path)
                with closing(archive._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    containers_resolved += _resolve_containers(db, scope)
            migrated += int(needs_mig)
        except (OSError, sqlite3.Error, ValueError):
            failed.add(db_path)

    coding_backfilled = _run_coding_backfill(coding_home, coding_dir, dry_run=dry_run)

    # Re-scan after coding backfill so newly created stores or newly inserted
    # rows are reflected accurately in store counts and legacy totals.
    final_stores = _collect_stores(web_dir, coding_home, coding_dir, include_vault)
    store_counts = {
        "checked": len(final_stores),
        "migrated": migrated,
        "web": sum(kind == "web" for kind, _, _ in final_stores),
        "coding": sum(kind == "coding" for kind, _, _ in final_stores),
        "vault": sum(kind == "vault" for kind, _, _ in final_stores),
    }
    unchanged_or_legacy = 0
    for _, db_path, scope in final_stores:
        try:
            if not dry_run and db_path not in initial_paths:
                # Ensure any newly created store also resolves any pending containers.
                archive = Archive(db_path)
                with closing(archive._connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    containers_resolved += _resolve_containers(db, scope)
            with closing(ExistingArchive(db_path)._connect()) as ro_db:
                unchanged_or_legacy += _count_legacy_unrecoverable(ro_db, scope)
        except (OSError, sqlite3.Error, ValueError):
            failed.add(db_path)
    store_counts["errors"] = len(failed)

    return {
        "dry_run": dry_run,
        "stores": store_counts,
        "containers_resolved": containers_resolved,
        "coding_backfilled": coding_backfilled,
        "unchanged_or_legacy": unchanged_or_legacy,
    }
