"""Foreground, opt-in Codex JSONL ingestion. No implicit home-directory discovery."""
from contextlib import closing
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
import time

from .archive import _codex_rows, _key
from .shared import _identifier


_TABLE = """
CREATE TABLE IF NOT EXISTS watch_bindings(
    source TEXT PRIMARY KEY, project TEXT NOT NULL, root_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watch_files(
    source TEXT, file_key TEXT, session TEXT NOT NULL, bytes_read INTEGER NOT NULL,
    lines INTEGER, previous TEXT, digest TEXT, synced_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(source,file_key), UNIQUE(source,session));
"""
_MAX_BATCH = 8 * 1024 * 1024


class Watcher:
    def __init__(self, archive, project, binding, directory):
        self.archive = archive
        self.project = _identifier(project)
        self.source = "codex:" + _identifier(binding)
        self.root = Path(directory).expanduser().resolve(strict=True)
        home = archive.path.parent.resolve()
        if not self.root.is_dir() or home.is_relative_to(self.root) or self.root.is_relative_to(home):
            raise ValueError("Select a dedicated log directory separate from the memory home")
        self.identity = self._identity()
        self.cache = {}
        with closing(archive._connect()) as db, db:
            db.executescript(_TABLE)
            db.execute("INSERT OR IGNORE INTO watch_bindings VALUES(?,?,?)",
                       (self.source, self.project, self.identity))
            row = db.execute("SELECT * FROM watch_bindings WHERE source=?", (self.source,)).fetchone()
            if (row["project"], row["root_hash"]) != (self.project, self.identity):
                raise ValueError("This binding belongs to another directory or collection")

    def _identity(self):
        stat = self.root.stat()
        return _key(str(self.root.resolve(strict=True)), stat.st_dev, stat.st_ino)

    def _files(self, directory):
        for child in directory.iterdir():
            if child.is_symlink() or child.resolve(strict=True) != child:
                continue
            if child.is_dir():
                yield from self._files(child)
            elif child.suffix.lower() == ".jsonl" and child.is_file():
                yield child

    def _sync(self, path, key, old):
        info = path.stat()
        stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if self.cache.get(key) == stamp:
            return {"state": "unchanged"}
        offset = old["bytes_read"] if old else 0
        count = old["lines"] if old else 0
        prefix = sha256()
        if info.st_nlink > 1 or path.resolve(strict=True) != path:
            raise ValueError("Links are not authorized")
        with path.open("rb") as stream:
            remaining = offset
            while remaining:
                block = stream.read(min(remaining, 1024 * 1024))
                if not block:
                    return {"state": "changed_prefix"}
                prefix.update(block)
                remaining -= len(block)
            if old and prefix.hexdigest() != old["digest"]:
                return {"state": "changed_prefix"}
            chunk = stream.read(_MAX_BATCH)
        if not chunk:
            self.cache[key] = stamp
            return {"state": "unchanged" if old else "waiting"}
        data = chunk[:chunk.rfind(b"\n")+1]
        if not data:
            return {"state": "oversize_line" if len(chunk) == _MAX_BATCH else "pending_tail"}
        prefix.update(data)
        end = offset + len(data)
        state = "synced" if end == info.st_size else (
            "backlog" if len(chunk) == _MAX_BATCH else "pending_tail")
        progress = {}

        def snapshots(stats):
            session, prev, entries = _codex_rows(io.BytesIO(data), stats,
                session=old["session"] if old else None, previous=old["previous"] if old else None,
                start=count+1)
            progress.update(session=session, previous=prev)
            return [(self.source, (session, path.stem, entries))]

        def checkpoint(db):
            # Verify the offset under the same SQLite write lock as message and FTS changes.
            current = db.execute("SELECT bytes_read FROM watch_files WHERE source=? AND file_key=?",
                                 (self.source, key)).fetchone()
            if (current[0] if current else 0) != offset:
                raise ValueError("Another writer advanced the log")
            db.execute("""INSERT INTO watch_files
                (source,file_key,session,bytes_read,lines,previous,digest) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(source,file_key) DO UPDATE SET bytes_read=excluded.bytes_read,
                lines=excluded.lines,previous=excluded.previous,digest=excluded.digest,
                synced_at=CURRENT_TIMESTAMP""",
                (self.source, key, progress["session"], end, count+data.count(b"\n"),
                 progress["previous"], prefix.hexdigest()))

        stats = self.archive._ingest(self.project, key, snapshots, append=True, finalize=checkpoint)
        if state == "synced":
            self.cache[key] = stamp
        return {"state": state, "stats": stats}

    def scan(self):
        if self.identity != self._identity():
            raise ValueError("Source directory changed. Check the binding.")
        registry = self.archive.path.parent / "outgoing.jsonl"
        if registry.exists():
            with registry.open(encoding="utf-8") as stream:
                self.archive.copy_hashes.update(json.loads(row)["digest"] for row in stream)
        with closing(self.archive._connect()) as db:
            prior = {r["file_key"]: r for r in db.execute(
                "SELECT * FROM watch_files WHERE source=?", (self.source,))}
        details = []
        for path in self._files(self.root):
            key = _key(str(path.relative_to(self.root)))
            old = prior.pop(key, None)
            try:
                result = self._sync(path, key, old)
            except (ValueError, TypeError, OverflowError, OSError, sqlite3.Error, RecursionError) as err:
                result = {"state": "error", "reason": type(err).__name__}
            if result["state"] != "unchanged":
                details.append(dict(file=key[:12], **result))
        for key in prior:
            self.cache.pop(key, None)
            details.append(dict(file=key[:12], state="missing"))
        return dict(source=self.source, files=details, remote_complete=None)


def run(watcher, interval, once):
    if not 1 <= interval <= 3600:
        raise ValueError("Use a polling interval of 1 to 3600 seconds")
    try:
        while True:
            report = watcher.scan()
            if once:
                return report
            if report["files"]:
                print(json.dumps(report), flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        return None
