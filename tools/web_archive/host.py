"""Chrome native host. Archive streams and separately authorized one-shot drafts."""
import hashlib
from datetime import datetime, timezone
from functools import lru_cache
import json
import os
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import struct
import sys
import threading
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from memory.originals import ORIGINAL_LIMIT, ORIGINAL_QUOTA, decode
from memory.archive import Archive, _clean_meta_str, _is_copy, _key
from memory.shared import _identifier, follow_up_allowed, is_memory_opt_out, skip_automatic_recall
from memory import exchange

LIMIT = 2 * 1024 * 1024
ROUTES = {
    "chatgpt": (
        re.compile(r"https://chatgpt\.com/c/([a-zA-Z0-9_-]{1,160})"),
        re.compile(r"https://chatgpt\.com/g/[a-zA-Z0-9_-]{1,160}/c/([a-zA-Z0-9_-]{1,160})"),
    ),
    "gemini": (
        re.compile(r"https://gemini\.google\.com/app/([a-zA-Z0-9_-]{1,160})"),
        re.compile(r"https://gemini\.google\.com/gem/[a-zA-Z0-9_-]{1,160}/([a-zA-Z0-9_-]{1,160})"),
    ),
}


def _canonical_url(url, *, continuous=False):
    if not isinstance(url, str) or "?" not in url or not continuous:
        return url
    from urllib.parse import parse_qsl, urlsplit
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.fragment:
        return url
    if parts.netloc == "gemini.google.com":
        allowed = {"pageId", "hl", "pli", "authuser"}
    elif parts.netloc == "chatgpt.com":
        allowed = {"model", "hints", "oai-dm", "src"}
    else:
        return url
    keys = [k for k, _ in parse_qsl(parts.query, keep_blank_values=True)]
    if all(k in allowed for k in keys):
        return f"https://{parts.netloc}{parts.path}"
    return url


def route(url):
    for provider, patterns in ROUTES.items():
        for pattern in (patterns if isinstance(patterns, tuple) else (patterns,)):
            match = re.fullmatch(pattern, url)
            if match:
                return provider, match[1]
    raise ValueError("Unsupported address")


def profile_destinations(permit):
    targets = permit.get("profile_to", [])
    if (not isinstance(targets, list) or any(t not in ("gemini", "chatgpt") for t in targets)
            or (targets and permit.get("continuous") is not True)
            or ("gemini" in targets and not permit.get("gemini_digest"))):
        raise ValueError("Profile sharing requires continuous mode and a binding for Gemini")
    return targets


def approved_urls(permit):
    if ("url" in permit) == ("urls" in permit):
        raise ValueError("Expected a single URL or a list of exact URLs")
    urls = permit["urls"] if "urls" in permit else [permit["url"]]
    if not isinstance(urls, list) or not 1 <= len(urls) <= 32:
        raise ValueError("Expected 1 to 32 URLs")
    for url in urls:
        route(url)
    if len(set(urls)) != len(urls):
        raise ValueError("Duplicate URL")
    return urls


class SnapshotRejected(ValueError):
    """Only fixed reason codes may cross the native messaging boundary."""


def record_verified_pair(db, web, exported, size):
    # Older writers can also modify this database. Invalidate on either
    # conversation changing, including reimports and individual revocations.
    db.execute("CREATE TABLE IF NOT EXISTS verified_web_pairs("
               "web TEXT PRIMARY KEY, exported TEXT UNIQUE NOT NULL)")
    for action, row in (("INSERT", "NEW"), ("DELETE", "OLD"), ("UPDATE", "OLD")):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS invalidate_web_{action} "
                   f"AFTER {action} ON messages BEGIN DELETE FROM verified_web_pairs "
                   f"WHERE web={row}.cid OR exported={row}.cid; END")
    # A revoked web position is skipped during ingest. Never prefer a
    # truncated web copy over the export.
    db.execute("DELETE FROM verified_web_pairs WHERE web=?", (web,))
    visible = db.execute("SELECT count(*) FROM messages WHERE cid=? AND active=1 AND injected=0",
                         (web,)).fetchone()[0]
    if visible == size:
        db.execute("INSERT INTO verified_web_pairs VALUES(?,?)", (web, exported))


def check_export(db, project, source, external, entries):
    cid = _key(source, external)
    rows = db.execute(
        "SELECT m.node,m.role,m.body,m.injected FROM messages m "
        "JOIN conversations c ON c.cid=m.cid WHERE c.cid=? AND c.project=? "
        "AND c.source=? AND m.active=1 ORDER BY m.pos", (cid, project, source))
    count = 0
    for count, (node, role, body, injected) in enumerate(rows, 1):
        if count > len(entries):
            raise SnapshotRejected("short")
        entry = entries[count-1]
        if injected or (node, role, body) != (entry[0], entry[2], entry[3]):
            raise SnapshotRejected("conflict")
    if not count:
        raise SnapshotRejected("missing")
    # A revoked export ID must not reappear as a new web tail.
    for entry in entries[count:]:
        mid = _key(cid, entry[0])
        if db.execute("SELECT 1 FROM tombstones WHERE id=?", (mid,)).fetchone():
            raise SnapshotRejected("conflict")
        if db.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone():
            raise SnapshotRejected("conflict")


def destination(url):
    if url == "https://chatgpt.com/" or re.fullmatch(
            r"https://chatgpt\.com/g/(?:[a-zA-Z0-9_-]{1,160}/project|g-[a-zA-Z0-9_-]{1,160})", url):
        return "chatgpt"
    if url == "https://gemini.google.com/app" or re.fullmatch(
            r"https://gemini\.google\.com/gem/[a-zA-Z0-9_-]{1,160}", url):
        return "gemini"
    return route(url)[0]


@lru_cache(maxsize=1)
def _web_models(root):
    # The dedicated native recall port is single-threaded. Keep one model pair
    # per host, not a separate model process for every browser tab.
    from memory.semantic import local_encoder, local_reranker

    @lru_cache(maxsize=1)
    def encoder():
        return local_encoder(root / "embedding/encoder.onnx")

    @lru_cache(maxsize=1)
    def reranker():
        return local_reranker(root / "relevance/reranker.onnx")

    return encoder, reranker


@lru_cache(maxsize=2)
def _web_index(root, database, project, source=None):
    from memory.semantic import SemanticIndex
    encoder, reranker = _web_models(root)
    return SemanticIndex(lambda texts: encoder()(texts), .50, capacity=32768, scan_seconds=.75,
                         reranker=lambda query, texts: reranker()(query, texts),
                         min_relevance=-4.3, min_residual=-2.5)


def _same_path(left, right):
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _atomic_replace(src, dst):
    """Retry atomic file replacement on transient Windows sharing/AV locks."""
    for delay in (0.025, 0.05, 0.1, 0.15, 0.25):
        try:
            Path(src).replace(dst)
            return
        except PermissionError:
            time.sleep(delay)
    Path(src).replace(dst)


_SYNC_LOCK = threading.Lock()
_SYNC_ACTIVE = False
_WEB_RECENCY_INTENT = re.compile(
    r"(?:(?:我|我们|咱们)?(?:最新|最近|刚才|刚刚|上一次|上次)(?:在\s*[a-z0-9\u4e00-\u9fff _-]{1,18}\s*)?"
    r"(?:提|问|发|聊|说|做|讨论|处理)(?:过|出)?的?"
    r"(?:问题|内容|对话|聊天|事|工作|任务|进度|进展|是什么|是啥)"
    r"|(?:最新|最近|刚才|刚刚)(?:在\s*[a-z0-9\u4e00-\u9fff _-]{1,18}\s*)?(?:聊了|说了|做了|问了|提了|改了)(?:什么|啥)"
    r"|^(?:请|帮我)?(?:看看|查一下|查看|告诉我)?(?:我|我们|咱们)?(?:最新|最近|刚才|刚刚)的?"
    r"(?:问题|进展|进度|对话|聊天记录|记录|记忆)(?:是什么|是啥)?[?？!！。\s]*$"
    r"|(?:我们|咱们)(?:刚才|刚刚|最近|上次)聊到哪"
    r"|\b(?:what(?:'s| is| was)|show|tell me)\s+(?:my\s+|our\s+)?(?:latest|most recent|last)\s+"
    r"(?:question|prompt|message|chat|conversation|topic|progress|update)\b"
    r"|\bwhat\s+did\s+(?:we|i)\s+(?:just|recently|last)\s+(?:ask|talk about|discuss|work on|chat about)\b"
    r"|\b(?:my|our)\s+(?:latest|most recent|last)\s+(?:question|prompt|chat|conversation|progress)\b)",
    re.I,
)
_WEB_CHECK_MEMORY_INTENT = re.compile(
    r"(?:^(?:请|帮我)?(?:检查|测试|核对|查看|看看)(?:一下)?(?:我的)?(?:本地|本机|跨平台)?(?:记忆|memory|记忆库|记忆状态|跨平台记忆)[?？!！。\s]*$"
    r"|(?:你能|你可以|能不能|有没有)(?:看到|读取|访问|收到)(?:我的)?(?:本地|本机|跨平台|最新|全部)?(?:记忆|聊天记录|对话记录)"
    r"|^(?:please\s+)?(?:check|test|verify|inspect|show)\s+(?:my\s+)?(?:local\s+)?memor(?:y|ies)(?:\s+status)?[.!?]*$"
    r"|\bcan\s+you\s+(?:see|read|access)\s+my\s+(?:local\s+)?memor(?:y|ies)\b)",
    re.I,
)


def _web_recency_intent(prompt, provider):
    """Return (kind, target_platform) for web recency/handoff/check-memory prompts."""
    if not isinstance(prompt, str) or not prompt.strip() or is_memory_opt_out(prompt):
        return None, None
    from memory.coding_hooks import _requested_handoff_platform, is_handoff_prompt
    target = _requested_handoff_platform(prompt, client=provider)
    if target == provider:
        target = None
    if _WEB_CHECK_MEMORY_INTENT.search(prompt.strip()):
        return "check", target
    if is_handoff_prompt(prompt):
        return "handoff", target
    if _WEB_RECENCY_INTENT.search(prompt.strip()):
        return "recent", target
    return None, None


class Permit:
    def __init__(self, path, origin):
        if not path.is_absolute() or path.is_symlink() or not _same_path(path.resolve(strict=True), path):
            raise ValueError("Expected absolute permit path")
        self.path = path.resolve(strict=True)
        self.raw = self.read()
        permit = json.loads(self.raw)
        if (permit["mode"] != "web-archive" or permit["origin"] != origin
                or not re.fullmatch(r"chrome-extension://[a-p]{32}/", origin)):
            raise ValueError("Scope mismatch")
        self.continuous = permit.get("continuous") is True
        self.gemini_digest = permit.get("gemini_digest")
        if "gemini_digest" in permit and (not self.continuous or not isinstance(self.gemini_digest, str)
                                          or not re.fullmatch("[0-9a-f]{64}", self.gemini_digest)):
            raise ValueError("Invalid Gemini binding")
        if self.continuous:
            if {"url", "urls", "recall_to", "auto_recall", "require_export", "expires"} & permit.keys():
                raise ValueError("Mixed grant modes")
            self.urls = []
            self.expires = 2147483647  # Wire sentinel. The permit file controls revocation.
        else:
            self.urls = approved_urls(permit)
            self.expires = permit["expires"]
        self.policy = permit
        self.require_binding = permit.get("require_binding", [])
        if (not isinstance(self.require_binding, list)
                or any(site not in ROUTES for site in self.require_binding)):
            raise ValueError("Invalid binding policy")
        if permit.get("auto_profile") is True and not self.gemini_digest:
            raise ValueError("Automatic profile updates require Gemini binding")
        self.profile_to = profile_destinations(permit)
        self.account = _identifier(permit["account"])
        self.project = _identifier(permit["project"])
        self.database = Path(permit["database"])
        if (not self.database.is_absolute() or self.database.is_symlink()
                or not _same_path(self.database.resolve(strict=True), self.database)
                or self.database.name != "personal.db" or not self.database.is_file()):
            raise ValueError("Invalid database")
        self.database = self.database.resolve(strict=True)
        self.pin = path.with_name("chatgpt.sha256")
        self.chatgpt_digest = self.read_pin()
        self.check()

    def read_pin(self):
        try:
            with self.pin.open(encoding="ascii") as stream:
                digest = stream.read(71)
        except FileNotFoundError:
            return None
        if not re.fullmatch("(?:scope:)?[0-9a-f]{64}", digest):
            raise ValueError("Invalid ChatGPT profile lock")
        return digest

    def read(self):
        with self.path.open("rb") as f:
            raw = f.read(8193)
        if len(raw) > 8192:
            raise ValueError("Oversize permit")
        return raw

    def check(self, db=None):
        if not self.continuous and (type(self.expires) is not int
                                    or not time.time() < self.expires <= time.time()+86400):
            raise ValueError("Expired permit")
        if (self.read() != self.raw or self.read_pin() != self.chatgpt_digest or self.path.resolve(strict=True) != self.path
                or self.database.resolve(strict=True) != self.database):
            raise ValueError("Expired or changed permit")

    def verified_url(self, url, digest):
        url = _canonical_url(url, continuous=self.continuous)
        if self.gemini_digest:
            url = re.sub(r"^https://gemini\.google\.com/u/[0-9]+/(app|gem)(?=/|$)",
                         r"https://gemini.google.com/\1", url)
        site = destination(url)
        expected = self.gemini_digest if site == "gemini" else self.chatgpt_digest
        if expected != digest or (not expected and site in self.require_binding):
            raise ValueError("Account mismatch")
        return url

    def _update_binding(self, policy):
        from tempfile import NamedTemporaryFile
        raw = json.dumps(policy, indent=2).encode("utf8")
        if len(raw) > 8192:
            raise ValueError("Oversize permit")
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as stage:
            stage.write(raw)
        try:
            self.check()
            _atomic_replace(stage.name, self.path)
        finally:
            Path(stage.name).unlink(missing_ok=True)

    def disconnect(self, site):
        # Never fall back to pre-binding collection or unscoped history on
        # disconnect. A new account needs its own explicit profile consent.
        updated = dict(self.policy, require_binding=sorted(set(self.require_binding) | {site}),
                       profile_to=[p for p in self.profile_to if p != site])
        if site == "gemini":
            updated.pop("gemini_digest", None)
            updated.pop("pending_gemini", None)
            updated.pop("auto_profile", None)
        self._update_binding(updated)
        if site == "chatgpt":
            self.pin.unlink(missing_ok=True)

    def _can_read_site(self, site):
        return site not in self.require_binding or bool(
            self.gemini_digest if site == "gemini" else self.chatgpt_digest)

    def _has_web_messages(self, site):
        if not self._can_read_site(site):
            return False
        from memory.mcp import ExistingArchive
        source = self.web_source(site)
        try:
            with closing(ExistingArchive(self.database)._connect()) as db:
                row = db.execute(
                    """SELECT 1 FROM messages m JOIN conversations c ON c.cid=m.cid
                       WHERE c.project=? AND c.source=? AND m.active=1 AND m.injected=0 LIMIT 1""",
                    (self.project, source),
                ).fetchone()
                return row is not None
        except (OSError, ValueError, sqlite3.Error):
            return False

    def _sync_coding_if_due(self, provider, *, blocking=False, budget_seconds=0.35, min_interval=8.0):
        global _SYNC_ACTIVE
        if not self.continuous or self.sharing_scope(provider) == "private":
            return
        from memory.discovery import auto_sync_enabled, sync_fresh_history
        if not auto_sync_enabled():
            return
        if blocking:
            try:
                sync_fresh_history(budget_seconds=budget_seconds, min_interval=min_interval)
            except Exception:
                pass
            return
        with _SYNC_LOCK:
            if _SYNC_ACTIVE:
                return
            _SYNC_ACTIVE = True

        def _bg():
            global _SYNC_ACTIVE
            try:
                sync_fresh_history(budget_seconds=budget_seconds, min_interval=min_interval)
            except Exception:
                pass
            finally:
                with _SYNC_LOCK:
                    _SYNC_ACTIVE = False

        threading.Thread(target=_bg, daemon=True, name="memory-web-sync").start()

    def _profile_entries_for_web(self, provider, prompt, *, include_any=False):
        if provider not in self.profile_to:
            return []
        from memory.mcp import ExistingArchive
        from memory.shared import SharedMemory
        try:
            archive = ExistingArchive(self.database)
            with closing(archive._connect()) as db:
                if include_any:
                    now = int(time.time())
                    rows = db.execute(
                        """SELECT name,value,updated_at,triggers FROM profile_entries
                           WHERE project=? AND (expires_at IS NULL OR expires_at>?)
                           ORDER BY CASE WHEN triggers='[]' OR triggers='' THEN 0 ELSE 1 END,
                                    updated_at DESC LIMIT 3""",
                        (self.project, now),
                    ).fetchall()
                    return [dict(name=r["name"], value=r["value"], updated_at=r["updated_at"]) for r in rows]
                reader = SharedMemory(archive, self.project, "web-" + provider,
                                      read_sources=["profile:" + self.project])
                box = {}
                reader._add_profile(db, prompt.strip().casefold(), box)
                return box.get("profile") or []
        except (OSError, ValueError, sqlite3.Error):
            return []

    def _recall_recent(self, provider, prompt, *, kind="recent", target_platform=None):
        """Return (packet_text, coding_meta) for the newest authorized cross-tool chat."""
        from memory.archive import _has_meta_schema, _public
        from memory.coding_hooks import safe
        from memory.mcp import ExistingArchive
        from memory.shared import SharedMemory, correction_parts, local_correction
        from tools.prompt_recall.common import _NOTICE, _PROFILE_NOTICE, _context, _estimate, _pack

        other = "gemini" if provider == "chatgpt" else "chatgpt"
        scope = self.sharing_scope(provider)
        allow_coding = (scope != "private"
                        and target_platform in (None, "antigravity", "codex", "claude", "opencode"))
        allow_web = (self._has_web_messages(other) and target_platform in (None, other))
        if allow_coding:
            self._sync_coding_if_due(provider, blocking=True, budget_seconds=0.35, min_interval=6.0)

        stores = []
        if allow_coding:
            for root in exchange.projects(scope):
                allowed = exchange.allowed_clients(root)
                srcs = [exchange.chat_source(c) for c in sorted(allowed)
                        if target_platform is None or c == target_platform]
                if allowed:
                    srcs.append(exchange.CHAT)
                if srcs:
                    stores.append((root.name, root / "personal.db", "coding", srcs, allowed,
                                   exchange.workspace_label(root)))
        if allow_web:
            stores.append(("web", self.database, self.project, [self.web_source(other)], None, None))

        candidates = []
        for store_id, db_path, project, srcs, allowed_legacy, ws_name in stores:
            slots = ",".join("?" for _ in srcs)
            try:
                archive = ExistingArchive(db_path)
                with closing(archive._connect()) as db:
                    rows = db.execute(
                        f"""SELECT c.cid, c.external_id, c.source, c.title,
                                   max(CASE WHEN m.ts>=0 THEN m.ts END) AS msg_ts,
                                   max(m.rowid) AS max_rowid,
                                   max(m.batch) AS max_batch
                            FROM messages m JOIN conversations c ON c.cid=m.cid
                            WHERE c.project=? AND c.source IN ({slots})
                              AND m.active=1 AND m.injected=0 AND m.pos>=0
                              AND m.role IN ('user','assistant')
                            GROUP BY c.cid
                            ORDER BY coalesce(msg_ts, -1) DESC, max_rowid DESC
                            LIMIT 4""",
                        (project, *srcs),
                    ).fetchall()
                    for row in rows:
                        fname = ""
                        if row["source"] == exchange.CHAT:
                            imp = db.execute("SELECT filename FROM imports WHERE id=?",
                                             (row["max_batch"],)).fetchone()
                            fname = imp["filename"] if imp else ""
                            if (allowed_legacy is None
                                    or exchange.source_client(exchange.CHAT, fname, row["title"]) not in allowed_legacy):
                                continue
                        plat = exchange.source_platform(row["source"], fname, row["title"])
                        if target_platform and plat != target_platform:
                            continue
                        imp_row = db.execute("SELECT imported_at FROM imports WHERE id=?",
                                             (row["max_batch"],)).fetchone()
                        imp_ts = imp_row["imported_at"] if imp_row else ""
                        sort_key = (row["msg_ts"] if row["msg_ts"] is not None else -1, imp_ts, row["max_rowid"])
                        candidates.append((sort_key, store_id, db_path, project, srcs, ws_name, dict(row), plat))
            except (OSError, ValueError, sqlite3.Error):
                continue

        candidates.sort(key=lambda item: item[0], reverse=True)
        profile_entries = self._profile_entries_for_web(provider, prompt, include_any=(kind == "check"))

        for _, store_id, db_path, project, srcs, ws_name, conv, plat in candidates:
            try:
                archive = ExistingArchive(db_path)
                reader = SharedMemory(archive, project, "web-" + provider, read_sources=srcs)
                with closing(archive._connect()) as db:
                    tail_rows = db.execute(
                        """SELECT m.id, m.body AS text, m.role, m.ts, m.node, m.parent, m.revision,
                                  m.pos<0 AS local_note, c.external_id AS conversation_id, c.title,
                                  c.source, c.project
                           FROM messages m JOIN conversations c ON c.cid=m.cid
                           WHERE m.cid=? AND m.active=1 AND m.injected=0 AND m.pos>=0
                             AND m.role IN ('user','assistant')
                           ORDER BY m.pos DESC LIMIT 6""",
                        (conv["cid"],),
                    ).fetchall()
                    if not tail_rows:
                        continue
                    anchor = _public(tail_rows[0])
                    pair = reader.dialogue_window(anchor, radius=1)
                    if anchor["role"] == "user":
                        pair = [m for m in pair if m["id"] == anchor["id"]]
                    note = local_correction(db, reader, anchor, pair)
                    chosen_msgs = None
                    coverage = "most recent authorized conversation"
                    if note and safe(note["text"]) and len(note["text"]) <= 450:
                        chosen_msgs = [note]
                        coverage = "most recent authorized conversation (local correction)"
                    else:
                        last_user = next((m for m in pair if m["role"] == "user"), None)
                        if last_user and correction_parts(last_user["text"]):
                            if not safe(last_user["text"]) or len(last_user["text"]) > 450:
                                continue
                            chosen_msgs = [last_user]
                            coverage = "most recent authorized conversation (later user correction)"
                        else:
                            chosen_msgs = [m for m in pair if m["role"] in ("user", "assistant")]
                            if not chosen_msgs or not all(safe(m["text"]) for m in chosen_msgs):
                                continue
                    meta = archive.get_conversation_meta(conv["cid"], connection=db) if _has_meta_schema(db) else None
                first_user = next((m["text"] for m in chosen_msgs if m["role"] == "user"), "")
                title = exchange.readable_title(conv["title"], first_user, plat)
                base = dict(coverage=coverage, source=conv["source"], conversation_id=conv["external_id"])
                if title and safe(title) and title != conv["external_id"]:
                    base["title"] = title if len(title) <= 60 else title[:59] + "…"
                c_name = (meta.get("container_name") if meta else None) or ws_name or ""
                if isinstance(c_name, str) and c_name.strip() and safe(c_name.strip()):
                    base["container"] = c_name.strip()[:60]
                if meta and meta.get("branch") and safe(meta["branch"]):
                    base["branch"] = meta["branch"][:40]
                if meta and meta.get("model") and safe(meta["model"]):
                    base["model"] = meta["model"][:40]
                data = None
                for size in (400, 260, 180, 110, 72):
                    msgs_out = []
                    for m in chosen_msgs:
                        full_text = m["text"]
                        snippet = full_text[:size]
                        item = dict(
                            id=m["id"], role=m["role"], revision=m["revision"],
                            timestamp=m["timestamp"], text=snippet,
                            offset=0, length=len(full_text), truncated=len(snippet) < len(full_text),
                        )
                        if m.get("local_note"):
                            item["local_note"] = True
                        msgs_out.append(item)
                    cand = dict(base, messages=msgs_out)
                    if profile_entries:
                        cand_p = dict(cand, profile=profile_entries)
                        if len(_pack(cand_p)) <= 3500 and _estimate(_NOTICE + _PROFILE_NOTICE + _pack(cand_p)) <= 800:
                            data = cand_p
                            break
                    if len(_pack(cand)) <= 3500 and _estimate(_NOTICE + _pack(cand)) <= 800:
                        data = cand
                        break
                if not data:
                    continue
                packet = _context(data)
                if not packet:
                    continue
                coding_meta = [store_id, conv["source"]] if store_id != "web" else None
                return packet + "\n\nCurrent user request:\n" + prompt, coding_meta
            except (OSError, ValueError, sqlite3.Error):
                continue

        if profile_entries and target_platform is None:
            data = dict(messages=[], profile=profile_entries)
            packet = _context(data)
            if packet:
                return packet + "\n\nCurrent user request:\n" + prompt, None
        return None, None

    def web_source(self, provider):
        source = "web:" + provider + ":" + self.account
        if provider == "gemini" and self.gemini_digest:
            # Keep the actual account lookup digest out of outgoing source labels.
            source += ":" + _key("gemini", self.gemini_digest)
        elif provider == "chatgpt" and self.chatgpt_digest:
            source += ":" + _key("chatgpt", self.chatgpt_digest)
        return source

    def sharing_scope(self, provider):
        folder = self.database.parent
        scope = exchange.group(folder)
        if (self.project, self.web_source(provider)) in exchange.web_sources(folder, scope):
            return scope
        return "private"

    def check_preview(self, url, digest, versions, *, initial=False):
        """Validate the quoted revisions and latest turn without fetching any bodies."""
        from memory.mcp import ExistingArchive
        self.check()
        provider = destination(self.verified_url(url, digest))
        if not self.continuous and url not in self.policy.get("recall_to", []):
            raise ValueError("Destination not approved")
        profile, messages = versions["profile"], versions["messages"]
        if (not isinstance(profile, dict) or len(profile) > 3 or (profile and provider not in self.profile_to)
                or not isinstance(messages, dict) or len(messages) > 32 or not (profile or messages)):
            raise ValueError("Invalid preview check")
        expires = self.expires
        database, project = self.database, self.project
        other = "gemini" if provider == "chatgpt" else "chatgpt"
        if messages and "coding" not in versions and not self._can_read_site(other):
            raise ValueError("Source disconnected")
        source = self.web_source(other)
        coding_allowed = None
        if "coding" in versions:
            key, source = versions["coding"]
            root = next((p for p in exchange.projects(self.sharing_scope(provider)) if p.name == key), None)
            allowed_sources = set(exchange.coding_sources(root)) if root else set()
            if not root or (source not in allowed_sources and source != exchange.CHAT):
                raise ValueError("Sharing no longer authorized")
            if source == exchange.CHAT:
                coding_allowed = exchange.allowed_clients(root)
            database, project = root / "personal.db", "coding"
        with closing(ExistingArchive(database)._connect()) as db:
            db.execute("BEGIN")
            if messages:
                slots = ",".join("?" for _ in messages)
                rows = db.execute(f"""SELECT m.cid,m.id,m.revision FROM messages m
                    JOIN conversations c ON c.cid=m.cid WHERE c.project=? AND c.source=?
                    AND m.active=1 AND m.injected=0 AND m.id IN ({slots})""",
                    (project, source, *messages)).fetchall()
                if coding_allowed is not None and any(
                        not exchange.legacy_message_allowed(db, r["id"], coding_allowed) for r in rows):
                    raise ValueError("Sharing no longer authorized")
                cids = sorted({r["cid"] for r in rows})
                if (len(cids) > 2 or (len(cids) == 2 and len(messages) != 2)
                        or {r["id"]: r["revision"] for r in rows} != messages):
                    raise ValueError("Changed quotation")
                # A correction can arrive as a new turn without editing any quote.
                tails = [list(db.execute("""SELECT id,revision FROM messages WHERE cid=?
                    AND active=1 AND injected=0 ORDER BY pos DESC LIMIT 1""", (cid,)).fetchone())
                         for cid in cids]
                # An annotation is deliberately outside the transcript tail.
                for cid in cids:
                    note = db.execute("""SELECT id FROM messages WHERE cid=? AND pos<0
                        AND active=1 AND injected=0 ORDER BY pos LIMIT 1""", (cid,)).fetchone()
                    tails.append(note[0] if note else None)
                # Newly observed corrections can also arrive in a third chat.
                latest = db.execute("""SELECT m.id FROM messages m JOIN conversations c ON c.cid=m.cid
                    WHERE m.active=1 AND m.injected=0 AND m.ts>=0 AND m.role='user'
                      AND c.project=? AND c.source=? ORDER BY m.ts DESC LIMIT 1""",
                                    (project, source)).fetchone()
                tails.append(latest[0] if latest else None)
                if initial:
                    versions["tail"] = tails
                elif versions["tail"] != tails:
                    raise ValueError("Changed conversation")
        if profile:
            with closing(ExistingArchive(self.database)._connect()) as pdb:
                pdb.execute("BEGIN")
                for name, revision in profile.items():
                    row = pdb.execute("SELECT updated_at, expires_at FROM profile_entries "
                                      "WHERE project=? AND name=?", (self.project, name)).fetchone()
                    if not row or row["updated_at"] != revision:
                        raise ValueError("Changed profile")
                    if row["expires_at"] is not None:
                        expires = min(expires, row["expires_at"])
        if expires <= time.time():
            raise ValueError("Expired profile")
        return expires

    def warm(self, url, digest):
        from memory.mcp import ExistingArchive
        from memory.shared import SharedMemory
        self.check()
        provider = destination(self.verified_url(url, digest))
        if not self.continuous or "models" not in self.policy:
            raise ValueError("No continuous semantic permission")
        other = "gemini" if provider == "chatgpt" else "chatgpt"
        if not self._can_read_site(other):
            raise ValueError("Source disconnected")
        self._sync_coding_if_due(provider, blocking=False, budget_seconds=0.35, min_interval=10.0)
        source = self.web_source(other)
        root = Path(self.policy["models"])
        index = _web_index(root, self.database, self.project, source)
        reader = SharedMemory(ExistingArchive(self.database), self.project, "web-" + provider,
                              read_sources=[source], semantic=index)
        status = reader.warm(seconds=.65)
        self.check()
        if len(index.cache) >= 256:
            # Amortize the larger model only for an active, nontrivial archive.
            _web_models(root)[1]()
            self.check()
        return {"status": "warm", "more": status == "partial"}

    def recall(self, url, prompt=None, *, automatic=False, continuous=False, gemini_digest=None):
        self.check()
        targets = self.policy.get("recall_to")
        if not self.continuous and (not isinstance(targets, list) or url not in targets):
            raise ValueError("Destination not approved")
        provider = destination(self.verified_url(url, gemini_digest))
        if automatic:
            if continuous is not self.continuous or not (continuous or self.policy.get("auto_recall") is True):
                raise ValueError("Automatic recall not approved")
            if prompt is None:
                result = {"status": "armed", "expires": self.expires}
                if continuous and "models" in self.policy:
                    result["warm"] = True
                return result
        if prompt is not None and (is_memory_opt_out(prompt) or (automatic and skip_automatic_recall(prompt))):
            return {"status": "empty"}
        from tools.prompt_recall.common import compose
        other = "gemini" if provider == "chatgpt" else "chatgpt"
        from memory.shared import _CONVERSATION_PREFIX, _best_excerpt, _ID_TOKEN, _lexical_terms, _term_pattern
        explicit_ref = "@[" in prompt or re.search(_CONVERSATION_PREFIX, prompt) is not None
        has_web_msgs = self._has_web_messages(other)
        sources = [self.web_source(other)] if (self._can_read_site(other) and (has_web_msgs or explicit_ref)) else []
        if provider in self.profile_to:
            sources.append("profile:" + self.project)
        has_models = "models" in self.policy and has_web_msgs
        allow_coding = (self.continuous and not prompt.lstrip().startswith(("/", "@"))
                        and not explicit_ref)
        coding = None
        text = prompt
        recency_kind, recency_target = (
            _web_recency_intent(prompt, provider)
            if (self.continuous and not prompt.lstrip().startswith(("/", "@"))
                and "@[" not in prompt and not re.search(_CONVERSATION_PREFIX, prompt))
            else (None, None)
        )
        if recency_kind is not None:
            recent_text, recent_coding = self._recall_recent(
                provider, prompt, kind=recency_kind, target_platform=recency_target)
            if recent_text:
                text = recent_text
                coding = recent_coding
            elif recency_target is not None or recency_kind == "check":
                return {"status": "empty"}
        # Fast path: when a coding workspace already has a strong lexical match
        # that clearly beats any lexical web hit, avoid paying a multi-second
        # ONNX cold-start just to discard the weaker web result.
        fast_coding_hits = (exchange.matches(prompt, self.sharing_scope(provider))
                            if (allow_coding and text == prompt) else [])
        if text == prompt and has_models and fast_coding_hits and fast_coding_hits[0][1].get("score", 0) >= 5:
            lex_text = compose(prompt, home=self.database.parent, project=self.project, sources=sources,
                               binding="web-" + provider, follow_up=True, semantic=None) if sources else prompt
            lex_payload = (json.loads(lex_text.split("\n\nCurrent user request:\n", 1)[0].rsplit("\n", 1)[1])
                           if lex_text != prompt else None)
            lex_msgs = (lex_payload or {}).get("messages") or []
            lex_score = 0
            if lex_msgs:
                terms = _lexical_terms(prompt)
                latin = [t for t in terms if re.fullmatch("[a-z0-9]+", t)]
                symbols = [t for t in terms if re.search(r"[_+./-]", t)]
                words = {t: _term_pattern(t) for t in latin + symbols}
                numbered = {t for t in symbols if _ID_TOKEN.fullmatch(t) and any(c.isdigit() for c in t)}
                weighted = [(t, 3 if t in numbered else 2 if t in words else 1) for t in terms]
                lex_score = max((_best_excerpt(m["text"], weighted, words, 1, {})[0] for m in lex_msgs), default=0)
            if fast_coding_hits[0][1].get("score", 0) > lex_score:
                text = lex_text
            else:
                index = _web_index(Path(self.policy["models"]), self.database, self.project, sources[0])
                text = compose(prompt, home=self.database.parent, project=self.project, sources=sources,
                               binding="web-" + provider, follow_up=True, semantic=index) if sources else prompt
        elif text == prompt:
            index = _web_index(Path(self.policy["models"]), self.database, self.project, sources[0]) if has_models else None
            text = compose(prompt, home=self.database.parent, project=self.project, sources=sources,
                           binding="web-" + provider, follow_up=True, semantic=index) if sources else prompt
        if allow_coding and fast_coding_hits:
            wanted = exchange.identifiers(prompt)
            web_payload = None
            if text != prompt:
                web_payload = json.loads(text.split("\n\nCurrent user request:\n", 1)[0].rsplit("\n", 1)[1])
                if wanted and web_payload.get("messages") and not any(
                        wanted & exchange.identifiers(m["text"]) for m in web_payload["messages"]):
                    web_payload["messages"] = []
                    if not web_payload.get("profile"):
                        text = prompt
                        web_payload = None
            web_msgs = (web_payload or {}).get("messages") or []
            web_profile = (web_payload or {}).get("profile") or None
            web_score = 0
            web_ts = ""
            if web_msgs:
                terms = _lexical_terms(prompt)
                latin = [t for t in terms if re.fullmatch("[a-z0-9]+", t)]
                symbols = [t for t in terms if re.search(r"[_+./-]", t)]
                words = {t: _term_pattern(t) for t in latin + symbols}
                numbered = {t for t in symbols if _ID_TOKEN.fullmatch(t) and any(c.isdigit() for c in t)}
                weighted = [(t, 3 if t in numbered else 2 if t in words else 1) for t in terms]
                web_score = max((_best_excerpt(m["text"], weighted, words, 1, {})[0] for m in web_msgs), default=0)
                web_ts = max(((m.get("timestamp") or "") for m in web_msgs), default="")
            # Always check coding tools when web has no message hit (including
            # profile-only packets) OR when a coding hit is stronger/fresher
            # than a weak web match across a large web archive.
            from tools.prompt_recall.common import _matched, _context
            from memory.coding_hooks import safe
            for reader, hit in fast_coding_hits:
                hit_score = hit.get("score", 0)
                hit_ts = hit.get("timestamp") or ""
                if web_msgs and not (hit_score > web_score or (hit_score == web_score and hit_ts > web_ts)):
                    break
                data = _matched(reader, prompt, hit, True, True, 800)
                if not data or not all(safe(m["text"]) for m in data["messages"]):
                    continue
                # Keep a later unrelated task out of the quoted question and answer,
                # while preserving confirmed corrections (including new replacement IDs).
                anchor_ids = exchange.identifiers(data["messages"][0]["text"])
                for i, msg in enumerate(data["messages"]):
                    if i and msg["role"] == "user" and not follow_up_allowed(
                            msg["text"], wanted, anchor_ids, require_correction=False):
                        data["messages"] = data["messages"][:i]
                        break
                if web_profile:
                    data["profile"] = web_profile
                packet = _context(data)
                if packet:
                    text = packet + "\n\nCurrent user request:\n" + prompt
                    coding = [reader.archive.path.parent.name, hit["source"]]
                    break
        if allow_coding and recency_kind is None:
            self._sync_coding_if_due(provider, blocking=False, budget_seconds=0.35, min_interval=15.0)
        self.check()
        if text == prompt:
            return {"status": "empty"}
        expires = min(self.expires, int(time.time()) + 60)
        result = {"status": "draft", "text": text, "expires": expires}
        packet = json.loads(text.split("\n\nCurrent user request:\n", 1)[0].rsplit("\n", 1)[1])
        versions = dict(profile={e["name"]: e["updated_at"] for e in packet.get("profile", [])},
                        messages={m["id"]: m["revision"] for m in packet["messages"]})
        if coding:
            versions["coding"] = coding
        result["expires"] = min(expires, self.check_preview(url, gemini_digest, versions, initial=True))
        result["versions"] = versions
        return result


def _store_originals(db, cid, users, originals):
    if not isinstance(originals, list) or not 1 <= len(originals) <= 8:
        raise ValueError("Invalid original list")
    # Running inside the existing write transaction prevents quota races.
    used = db.execute("SELECT coalesce(sum(length(content)),0) FROM web_blobs").fetchone()[0]
    remaining = ORIGINAL_LIMIT
    for file in originals:
        if not isinstance(file, dict) or set(file) != {"id", "name", "data"}:
            raise ValueError("Invalid original")
        node, name, data = file["id"], file["name"], file["data"]
        if not isinstance(node, str) or node not in users:
            raise ValueError("Invalid original metadata")
        mime, raw = decode(name, data)
        remaining -= len(raw)
        if not raw or remaining < 0:
            raise ValueError("Invalid original size")
        mid = _key(cid, node)
        if not db.execute("""SELECT 1 FROM messages WHERE id=? AND cid=? AND role='user'
                             AND active=1 AND injected=0""", (mid, cid)).fetchone():
            continue
        prior = db.execute("""SELECT name,length(content) FROM web_originals JOIN web_blobs USING(digest)
                              WHERE mid=?""", (mid,)).fetchall()
        if (len(prior) >= 8 or any(row[0] == name for row in prior)
                or sum(row[1] for row in prior) + len(raw) > ORIGINAL_LIMIT):
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if not db.execute("SELECT 1 FROM web_blobs WHERE digest=?", (digest,)).fetchone():
            if used + len(raw) > ORIGINAL_QUOTA:
                continue
            db.execute("INSERT INTO web_blobs VALUES(?,?)", (digest, raw))
            used += len(raw)
        db.execute("INSERT INTO web_originals VALUES(?,?,?,?)", (mid, name, mime, digest))


class Writer(Permit):
    def __init__(self, path, origin, requested=None, *, continuous=False, gemini_digest=None):
        super().__init__(path, origin)
        if requested is None and len(self.urls) == 1:
            requested = self.urls[0]
        if continuous is not self.continuous or (not continuous and requested not in self.urls):
            raise ValueError("Page not approved")
        self.url = requested
        verified = self.verified_url(self.url, gemini_digest)
        provider, self.external = route(verified)
        self.verified = verified
        self.provider = provider
        self.require_export = self.policy.get("require_export", False)
        if type(self.require_export) is not bool or (self.require_export and provider != "chatgpt"):
            raise ValueError("Invalid export policy")
        self.source = self.web_source(provider)

    def capture(self, event):
        self.check()
        if set(event) - {"originals", "correction", "context"} != {"url", "messages", "title"} or event["url"] != self.url:
            raise ValueError("Wrong scope")
        ctx = event.get("context")
        if ctx is not None:
            allowed_ctx = {
                "platform", "raw_external_id", "container_id", "container_name", "container_type",
                "workspace_path", "branch", "model", "source_url", "parent_external_id",
                "features", "meta",
            }
            if not isinstance(ctx, dict) or not (set(ctx) <= allowed_ctx):
                raise ValueError("Invalid context")
            if "platform" in ctx and ctx["platform"] != self.provider:
                raise ValueError("Context platform mismatch")
            if "source_url" in ctx and ctx["source_url"] is not None:
                surl = ctx["source_url"]
                prefix = "https://gemini.google.com/" if self.provider == "gemini" else "https://chatgpt.com/"
                if not isinstance(surl, str) or not surl.startswith(prefix):
                    raise ValueError("Invalid context source_url")
            if "features" in ctx and ctx["features"] is not None:
                if (not isinstance(ctx["features"], (list, tuple))
                        or not all(isinstance(f, str) for f in ctx["features"])):
                    raise ValueError("Invalid context features")
            if "meta" in ctx and ctx["meta"] is not None and not isinstance(ctx["meta"], dict):
                raise ValueError("Invalid context meta")
        title, messages = event["title"], event["messages"]
        if not isinstance(title, str) or not title.strip() or len(title) > 240 or not title.isprintable():
            raise ValueError("Invalid title")
        if not isinstance(messages, list) or not 2 <= len(messages) <= 4000 or len(messages) % 2:
            raise ValueError("Incomplete pairs")
        entries, seen, previous = [], set(), None
        rich = {}
        registry = self.database.parent / "outgoing.jsonl"
        hashes = set()
        if registry.exists():
            with registry.open(encoding="utf8") as f:
                hashes.update(json.loads(line)["digest"] for line in f)
        for pos, item in enumerate(messages):
            node = _identifier(item["id"])
            role, text = item["role"], item["text"]
            if role == "user" and not self.require_export and isinstance(text, str) and text.startswith("[CTX_INJECT"):
                from tools.prompt_recall.common import original_question
                text = original_question(text)
            if (set(item) - {"rich"} != {"id", "role", "text"} or node in seen
                    or role != ("user", "assistant")[pos % 2]
                    or not isinstance(text, str) or not text.strip() or _is_copy(text, hashes)):
                raise ValueError("Unsupported message")
            if "rich" in item and text == item["text"]:
                if not isinstance(item["rich"], list) or not item["rich"]:
                    raise ValueError("Invalid rich content")
                content = json.dumps(item["rich"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                if len(content.encode()) <= 450 * 1024 and "[CTX_INJECT" not in content:
                    rich[node] = content
            entries.append((node, previous, role, text, None, pos, False))
            previous = node
            seen.add(node)

        cid = _key(self.source, self.external)
        if "correction" in event:
            from tools.prompt_recall.common import _CORRECTION
            node, parent, role, body, _, pos, marked = entries[-2]
            if not self.continuous or event["correction"] != node or not _CORRECTION.match(body.strip()):
                raise ValueError("Invalid live correction")
            observed = datetime.now(timezone.utc).isoformat()
            entries[-2] = (node, parent, role, body, observed, pos, marked)

        def validate_prefix(db):
            if self.require_export:
                check_export(db, self.project, self.source.removeprefix("web:"), self.external, entries)
            # The import already owns SQLite's write lock. A stale tab cannot
            # erase the tail or replace a revoked message with a different ID.
            old = db.execute("SELECT pos,node,role,body,original_ts FROM messages "
                             "WHERE cid=? AND (pos IS NULL OR pos>=0)", (cid,))
            for pos, node, role, text, timestamp in old:
                if (pos is None or pos >= len(entries)
                        or (node, role, text) != (entries[pos][0], *entries[pos][2:4])):
                    raise SnapshotRejected("short" if pos is not None and pos >= len(entries) else "conflict")
                # Keep first observation stable, including an unknown time for
                # historical snapshots. Replaying a page cannot promote a turn.
                entries[pos] = (*entries[pos][:4], timestamp, *entries[pos][5:])
            # Preserve positions even when message rows are later revoked.
            db.execute("CREATE TABLE IF NOT EXISTS web_positions("
                       "cid TEXT, pos INTEGER, mid TEXT, PRIMARY KEY(cid,pos))")
            slots = db.execute("SELECT pos,mid FROM web_positions WHERE cid=?", (cid,))
            for pos, mid in slots:
                if pos >= len(entries) or mid != _key(cid, entries[pos][0]):
                    raise SnapshotRejected("short" if pos >= len(entries) else "conflict")
            db.executemany("INSERT OR IGNORE INTO web_positions VALUES(?,?,?)",
                           ((cid, pos, _key(cid, e[0])) for pos, e in enumerate(entries)))

        archive = Archive(self.database, hashes)

        def finalize(db):
            if "originals" in event:
                if (not self.continuous or self.policy.get("manage") is not True
                        or (self.source.startswith("web:gemini:") and not self.gemini_digest)):
                    raise ValueError("Originals not authorized")
                _store_originals(db, cid, {e[0] for e in entries if e[2] == "user"}, event["originals"])
            # Replayed snapshots must never restore revoked assets.
            db.executemany("""INSERT OR REPLACE INTO web_rich(mid,content)
                              SELECT id,? FROM messages WHERE id=? AND cid=? AND active=1 AND injected=0""",
                           ((content, _key(cid, node), cid) for node, content in rich.items()))
            url_container_id = None
            url_container_type = None
            if self.provider == "chatgpt":
                m = re.fullmatch(r"https://chatgpt\.com/g/([a-zA-Z0-9_-]{1,160})/c/[a-zA-Z0-9_-]{1,160}", self.verified)
                if m:
                    url_container_id = m[1]
                    url_container_type = "chatgpt_project" if url_container_id.startswith("g-p-") else "custom_gpt"
            else:
                m = re.fullmatch(r"https://gemini\.google\.com/gem/([a-zA-Z0-9_-]{1,160})/[a-zA-Z0-9_-]{1,160}", self.verified)
                if m:
                    url_container_id = m[1]
                    url_container_type = "gemini_gem"
            cdict = ctx if isinstance(ctx, dict) else {}
            eff_cid = cdict.get("container_id") or url_container_id
            eff_ctype = cdict.get("container_type") or url_container_type
            eff_cname = cdict.get("container_name")
            if eff_cid and not eff_ctype:
                if self.provider == "gemini":
                    eff_ctype = "gemini_gem"
                else:
                    eff_ctype = "chatgpt_project" if str(eff_cid).startswith("g-p-") else "custom_gpt"
            feats = set(cdict.get("features") or ())
            if eff_ctype == "chatgpt_project":
                feats.add("project")
            elif eff_ctype == "custom_gpt":
                feats.add("custom_gpt")
            elif eff_ctype == "gemini_gem":
                feats.add("gem")
            if "originals" in event:
                feats.add("attachments")
            safe_cname = _clean_meta_str(eff_cname, 180) if eff_cname is not None else None
            if eff_cid and eff_ctype and safe_cname:
                archive.upsert_container(
                    self.source, eff_cid, eff_ctype, safe_cname, connection=db,
                )
            archive.upsert_conversation_meta(
                cid,
                source=self.source,
                raw_external_id=str(self.external),
                platform=self.provider,
                container_id=eff_cid,
                container_name=safe_cname,
                container_type=eff_ctype,
                workspace_path=cdict.get("workspace_path"),
                branch=cdict.get("branch"),
                model=cdict.get("model"),
                source_url=cdict.get("source_url") or self.verified,
                parent_external_id=cdict.get("parent_external_id"),
                features=sorted(feats) if feats else None,
                meta=cdict.get("meta"),
                meta_version=1,
                connection=db,
            )
            if self.require_export:
                record_verified_pair(db, cid, _key(self.source.removeprefix("web:"), self.external),
                                     len(entries))
            self.check(db)

        return archive._ingest(
            self.project, self.source, lambda _: [(self.source, (self.external, title, entries))],
            append=True, preflight=validate_prefix, finalize=finalize,
            auto_profile=self.policy.get("auto_profile") is True)


def serve(path, origin, incoming, outgoing):
    writer = None
    monitor = None
    while header := incoming.read(4):
        try:
            size, = struct.unpack("=I", header)
            if not 0 < size <= LIMIT:
                raise ValueError("Frame limit")
            body = incoming.read(size)
            if len(body) != size:
                raise ValueError("Incomplete frame")
            event = json.loads(body.decode("utf8"))
            digest = None
            if writer is None and isinstance(event, dict) and "url" in event and (
                    "gemini_digest" in event or "chatgpt_digest" in event):
                # Numbered Gemini paths are normalized only after the permit
                # has been checked. Select the field here, validate the URL there.
                field = "gemini_digest" if event["url"].startswith("https://gemini.google.com/") else "chatgpt_digest"
                digest = event.pop(field)
                if not isinstance(digest, str):
                    raise ValueError("Invalid account claim")
            continuous = False
            if writer is None and isinstance(event, dict) and "continuous" in event:
                if event.pop("continuous") is not True or ("draft" in event and "auto" not in event):
                    raise ValueError("Invalid continuous request")
                continuous = True
            if monitor is not None:
                if event != {"op": "check"} or continuous or digest is not None:
                    raise ValueError("Invalid preview check")
                monitor.check_preview(*selection)
                result = {"status": "current"}
            elif writer is None and not continuous and isinstance(event, dict) and set(event) == {"url", "versions"}:
                monitor = Permit(path, origin)
                selection = (event["url"], digest, event["versions"])
                monitor.check_preview(*selection)
                result = {"status": "current"}
            elif writer is None and isinstance(event, dict) and event.get("op") == "manage" and not continuous:
                from tools.web_archive.manager import manage
                result = manage(Permit(path, origin), event)
            elif (writer is None and isinstance(event, dict) and event.get("op") == "bind-gemini"
                  and set(event) == {"op", "digest"} and not continuous):
                permit = Permit(path, origin)
                if (not permit.continuous or permit.policy.get("manage") is not True
                        or not isinstance(event["digest"], str)
                        or permit.gemini_digest not in (None, event["digest"])
                        or not re.fullmatch("[0-9a-f]{64}", event["digest"])):
                    raise ValueError("Invalid Gemini binding request")
                updated = dict(permit.policy, gemini_digest=event["digest"])
                pending = updated.pop("pending_gemini", {})
                if pending.get("auto_profile") is True:
                    updated["auto_profile"] = True
                if pending.get("share") is True and "gemini" not in permit.profile_to:
                    updated["profile_to"] = [*permit.profile_to, "gemini"]
                permit._update_binding(updated)
                result = {"status": "binding", "gemini_digest": event["digest"]}
                if permit.chatgpt_digest:
                    result["chatgpt_digest"] = permit.chatgpt_digest
            elif (writer is None and event in ({"op": "unbind-gemini"}, {"op": "unbind-chatgpt"})
                  and not continuous):
                permit = Permit(path, origin)
                if not permit.continuous or permit.policy.get("manage") is not True:
                    raise ValueError("Local management not authorized")
                site = event["op"].removeprefix("unbind-")
                permit.disconnect(site)
                result = {"status": "binding", "gemini_digest": permit.gemini_digest if site == "chatgpt" else None}
                if site == "gemini" and permit.chatgpt_digest:
                    result["chatgpt_digest"] = permit.chatgpt_digest
            elif (writer is None and isinstance(event, dict) and event.get("op") == "scope-chatgpt"
                  and set(event) == {"op", "digest", "profile"} and not continuous):
                from tempfile import NamedTemporaryFile
                permit = Permit(path, origin)
                if (not permit.continuous or permit.policy.get("manage") is not True
                        or not re.fullmatch("[0-9a-f]{64}", event["profile"])
                        or not re.fullmatch("scope:[0-9a-f]{64}", event["digest"])
                        or permit.chatgpt_digest not in (None, event["profile"])):
                    raise ValueError("Invalid ChatGPT scope")
                # A legacy pin can be tightened only for the same visible profile.
                if permit.chatgpt_digest:
                    with NamedTemporaryFile(dir=path.parent, delete=False) as stage:
                        stage.write(event["digest"].encode("ascii"))
                    try:
                        permit.check()
                        _atomic_replace(stage.name, permit.pin)
                    finally:
                        Path(stage.name).unlink(missing_ok=True)
                else:
                    with permit.pin.open("x", encoding="ascii") as stream:
                        stream.write(event["digest"])
                result = {"status": "binding", "chatgpt_digest": event["digest"]}
            elif writer is None and isinstance(event, dict) and set(event) == {"op", "digest"} and not continuous:
                permit = Permit(path, origin)
                if (event["op"] != "pin-chatgpt" or not permit.continuous or
                        permit.policy.get("manage") is not True or not re.fullmatch("[0-9a-f]{64}", event["digest"])):
                    raise ValueError("Invalid profile lock request")
                # Exclusive creation prevents another profile replacing an existing lock.
                with permit.pin.open("x", encoding="ascii") as stream:
                    stream.write(event["digest"])
                result = {"status": "binding", "chatgpt_digest": event["digest"]}
            elif writer is None and event == {"op": "binding"} and not continuous:
                permit = Permit(path, origin)
                if not permit.continuous:
                    raise ValueError("Continuous mode required")
                result = {"status": "binding", "gemini_digest": permit.gemini_digest}
                if permit.require_binding:
                    result["require_binding"] = permit.require_binding
                if permit.chatgpt_digest:
                    result["chatgpt_digest"] = permit.chatgpt_digest
            elif (writer is None and continuous and isinstance(event, dict)
                  and event.get("op") == "web-sync-state" and set(event) == {"op", "url"}):
                from memory.web_sync import chatgpt_sync_state
                permit = Permit(path, origin)
                if (not permit.continuous or permit.policy.get("manage") is not True
                        or not (permit.chatgpt_digest or "").startswith("scope:")):
                    raise ValueError("Web sync requires a verified account and workspace")
                if destination(permit.verified_url(event["url"], digest)) != "chatgpt":
                    raise ValueError("Unsupported sync site")
                sync_state = chatgpt_sync_state(permit)
                result = {
                    "status": "sync-state",
                    "known": sync_state["known"],
                    "missing_meta": sync_state["missing_meta"],
                }
            elif (writer is None and continuous and isinstance(event, dict)
                  and event.get("op") == "web-sync-containers" and set(event) == {"op", "url", "containers"}):
                from memory.web_sync import ingest_chatgpt_containers
                permit = Permit(path, origin)
                if (not permit.continuous or permit.policy.get("manage") is not True
                        or not (permit.chatgpt_digest or "").startswith("scope:")):
                    raise ValueError("Web sync requires a verified account and workspace")
                if destination(permit.verified_url(event["url"], digest)) != "chatgpt":
                    raise ValueError("Unsupported sync site")
                stats = ingest_chatgpt_containers(permit, event["containers"])
                result = {"status": "synced", **stats}
            elif (writer is None and continuous and isinstance(event, dict)
                  and event.get("op") == "web-sync-chat" and set(event) == {"op", "url", "chat"}):
                from memory.web_sync import ingest_chatgpt_snapshot
                permit = Permit(path, origin)
                if (not permit.continuous or permit.policy.get("manage") is not True
                        or not (permit.chatgpt_digest or "").startswith("scope:")):
                    raise ValueError("Web sync requires a verified account and workspace")
                if destination(permit.verified_url(event["url"], digest)) != "chatgpt":
                    raise ValueError("Unsupported sync site")
                stats = ingest_chatgpt_snapshot(permit, event["chat"])
                result = {"status": "synced", **stats}
            elif (writer is None and continuous and isinstance(event, dict)
                  and set(event) == {"url", "warm"} and event["warm"] is True):
                result = Permit(path, origin).warm(event["url"], digest)
            elif writer is None and isinstance(event, dict) and set(event) in (
                    {"url", "draft"}, {"url", "auto"}, {"url", "auto", "draft"}):
                if ("auto" in event and event["auto"] is not True) or (
                        "draft" in event and not isinstance(event["draft"], str)):
                    raise ValueError("Invalid recall request")
                result = Permit(path, origin).recall(event["url"], event.get("draft"),
                                                     automatic="auto" in event, continuous=continuous,
                                                     gemini_digest=digest)
            elif writer is None:
                if not isinstance(event, dict) or set(event) != {"url"} or not isinstance(event["url"], str):
                    raise ValueError("Wrong page")
                writer = Writer(path, origin, event["url"], continuous=continuous, gemini_digest=digest)
                result = {"status": "ready", "expires": writer.expires}
            else:
                stats = writer.capture(event)
                result = {"status": "saved", "revoked": stats["revoked"]}
        except SnapshotRejected as err:
            result = {"status": "stopped", "reason": str(err)}
        except Exception:
            result = {"status": "stopped"}
        data = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
        outgoing.write(struct.pack("=I", len(data)) + data)
        outgoing.flush()
        # A continuous recall port may carry subsequent drafts. Each passes
        # through a fresh Permit above, including origin and account checks.
        if result["status"] in ("draft", "empty", "warm") and continuous:
            continue
        if result["status"] in ("stopped", "draft", "empty", "armed", "binding", "managed", "sync-state", "synced"):
            return


def audit_unbound(path, origin):
    """Read-only preflight listing pre-binding ChatGPT records kept local-only."""
    from memory.mcp import ExistingArchive
    permit = Permit(Path(path).resolve(strict=True), origin)
    legacy = "web:chatgpt:" + permit.account
    active = permit.web_source("chatgpt")
    entries = []
    if permit.chatgpt_digest and legacy != active:
        with closing(ExistingArchive(permit.database)._connect()) as db:
            rows = db.execute("""SELECT c.cid,c.external_id,c.title,count(m.id) AS messages
                FROM conversations c JOIN messages m ON m.cid=c.cid
                WHERE c.project=? AND c.source=? AND m.active=1 AND m.injected=0
                GROUP BY c.cid ORDER BY max(m.rowid) DESC LIMIT 50""",
                (permit.project, legacy)).fetchall()
            entries = [dict(r) for r in rows]
    return dict(project=permit.project, chatgpt_bound=bool(permit.chatgpt_digest),
                chatgpt_scoped=bool(permit.chatgpt_digest and permit.chatgpt_digest.startswith("scope:")),
                unbound_conversations=len(entries), entries=entries)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--audit":
        print(json.dumps(audit_unbound(Path(sys.argv[2]), sys.argv[3]), ensure_ascii=False, indent=2))
    else:
        serve(Path(sys.argv[1]), sys.argv[2], sys.stdin.buffer, sys.stdout.buffer)
