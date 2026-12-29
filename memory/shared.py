"""Adapter-facing, project-scoped conversation memory. No network or model dependency."""
from contextlib import closing
import json
import re
import sqlite3
import time

from .archive import (
    _SELECT,
    _SELECT_META,
    _VISIBLE,
    _has_meta_schema,
    _key,
    _normalize,
    _original_position,
    _public,
    _supports_notes,
)
from .hot import _line

_CONVERSATION_PREFIX = r"https://(?:chatgpt\.com/(?:g/[\w-]+/)?c|gemini\.google\.com/(?:u/[0-9]+/)?(?:app|gem/[\w-]+))/"
_CONVERSATION_LINK = _CONVERSATION_PREFIX + r"[\w-]+/?"
_OPT_OUT_ZH = re.compile(
    r"(?:不要|别|不用|无需|不必|禁止|跳过|忽略|关闭|停止|取消|勿|不)\s*(?:再)?"
    r"(?:使用|用|引用|附带|带入|带|加载|查阅|查看|查询|查|看|检索|参考|读取|调用|搜索|访问|调取|依赖)?\s*"
    r"(?:任何|我的|本机|本地|已保存的?|历史|旧|之前的?|以前的?|过去的?|过往的?|以往的?|上次的?){0,3}"
    r"(?:记忆|历史|回忆|上下文|记录|聊天|对话|之前(?:的|聊|说)|以前(?:的|聊|说))"
    r"|独立思考"
)
_OPT_OUT_EN = re.compile(
    r"\b(?:(?:do not|don['’]?t|never|no|without|skip|ignore|disable|omit)\b"
    r"(?:\s+\w+){0,4}\s+"
    r"\b(?:memory|memories|recall|history|prior context|previous context|"
    r"past conversation|previous conversation|past conversations|previous conversations|"
    r"past chat|previous chat|past chats|previous chats|prior chats?|saved context)"
    r"|think independently)\b",
    re.I,
)
_GENERIC_ZH = re.compile(
    r"^(?:请|麻烦|帮忙|帮我|先|再|然后|现在|可以|能不能)?\s*"
    r"(?:继续|接着(?:做|来|干|写|看|改)?|下一步|开始(?:吧)?|"
    r"好的?|行|可以|明白|收到|了解|谢谢|感谢|你好|嗨|在吗|先这样|就这样|没事了?|不用了?|再见|拜拜|"
    r"再试一次|重试|重新运行|现在怎么样了?|进展如何|看看结果|"
    r"(?:继续|接着)?(?:修复|解决|排查|处理|看看|检查|改一下|修改|调试|优化|重构|运行|跑一下|执行|提交|推送|清理|总结|解释)"
    r"(?:一下)?(?:这[个些]|那[个些]|当前|上面的?|刚才的?|所有|全部)?"
    r"(?:问题|错误|报错|故障|bug|代码|测试|单元测试|改动|构建|编译|一下)?)"
    r"(?:[，,、\s]*(?:然后|再|并|并且)?\s*"
    r"(?:继续(?:做|来)?|修复(?:这个)?(?:问题|bug)?|运行测试|跑一下测试|检查一下|提交|推送|先这样|就这样|谢谢|感谢|不用了?))*"
    r"[吧呢吗呀哦啊。，,！!？?.\s]*$",
    re.I,
)
_GENERIC_EN = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)?(?:"
    r"continue|go on|proceed|next|ok|okay|yes|no|thanks|thank you|hello|hi|hey|sure|got it|sounds good|try again|retry|status|"
    r"that'?s all(?: for now)?|all good|never\s*mind|"
    r"(?:fix|solve|debug|check|review|refactor|clean up|run|execute|re-run|rerun|build|compile|commit|push|retry|explain|summarize)"
    r"(?:\s+(?:the|this|that|these|my|our|all|failing|broken|current|above|previous|unit|integration))*"
    r"(?:\s+(?:bug|issue|error|problem|failure|test|tests|suite|build|code|changes|it|them|this|that))?"
    r")(?:\s*(?:,|and|then)\s*(?:"
    r"continue|proceed|retry|commit|push|thanks|thank you|that'?s all(?: for now)?|"
    r"(?:fix|solve|debug|check|run)(?:\s+(?:the|this|that|it|them|bug|issue|error|test|tests))*"
    r"))*[.!?,\s]*$",
    re.I,
)
_CORRECTION_PREFIX = re.compile(
    r"^(?:更正|纠正|修正|勘误|更新|不对|算了|刚才说错了?|刚才那个不行|最终决定|最后决定)(?:一下)?[：:，,\s]+|"
    r"^(?:改为|改成|改到|换成|改用|应为|应是|还是用|还是选|不用.+?[了，,]\s*(?:改[成为到]|换成|用))[：:，,\s]*|"
    r"^(?:correction|update|actually|never\s*mind|scratch\s+that|final\s+decision|on\s+second\s+thought)\s*[:,-]?\s+",
    re.I,
)
_MID_CORRECTION = re.compile(
    r"(?:改为|改成|改到|换成|换成了|改用|不再用|取消.{0,12}改[成为到]|"
    r"\b(?:changed\s+to|updated\s+to|switched\s+to|switch\s+to|replaced\s+\S+\s+with|use\s+\S+\s+instead)\b)",
    re.I,
)
_UNCERTAIN_MOD = re.compile(
    r"[?？]|如果|假[如设]|也许|可能|暂定|可以吗|行吗|好吗|怎么样|"
    r"(?:^|\s)(?:if|might|perhaps|suppose|maybe|could we|should we|what if)\b",
    re.I,
)
_CORRECTION_SPLIT = re.compile(
    r"改为|改成|改到|换成|换成了|改用|应为|应是|现在是|不是|[:：]|"
    r"\b(?:changed(?:\s+to)?|updated(?:\s+to)?|switched(?:\s+to)?|switch\s+to|replaced\s+\S+\s+with|is\s+now|is|was|should\s+be)\b",
    re.I,
)
_ID_TOKEN = re.compile(r"(?<![a-z0-9_-])[a-z][a-z0-9]*(?:[_-][a-z0-9]+)+(?![a-z0-9_-])", re.I)


def is_memory_opt_out(prompt):
    if not isinstance(prompt, str):
        return False
    text = prompt.strip()
    return bool(_OPT_OUT_ZH.search(text) or _OPT_OUT_EN.search(text))


def is_generic_prompt(prompt):
    if not isinstance(prompt, str):
        return True
    text = prompt.strip()
    if not text:
        return True
    if text.startswith("@[") or re.search(_CONVERSATION_PREFIX, text):
        return False
    return bool(_GENERIC_ZH.fullmatch(text) or _GENERIC_EN.fullmatch(text))


def skip_automatic_recall(prompt):
    return is_memory_opt_out(prompt) or is_generic_prompt(prompt)


def correction_parts(text):
    """Return (subject, value) when text states a confirmed correction, else None."""
    if not isinstance(text, str):
        return None
    clean = text.strip()
    if not clean or _UNCERTAIN_MOD.search(clean):
        return None
    marker = _CORRECTION_PREFIX.match(clean)
    if marker:
        rest = clean[marker.end():].strip()
        if not rest.strip(" ，,。.!！"):
            return None
        if re.match(r"^(?:改为|改成|改到|换成|改用|应为|应是|还是用|还是选)", clean):
            return "", rest
        parts = _CORRECTION_SPLIT.split(rest, maxsplit=1)
        if len(parts) == 2 and parts[1].strip(" ，,。.!！"):
            return parts[0].strip(), parts[1].strip()
        return "", rest
    if _MID_CORRECTION.search(clean):
        parts = _CORRECTION_SPLIT.split(clean, maxsplit=1)
        if len(parts) == 2 and parts[1].strip(" ，,。.!！"):
            return parts[0].strip(), parts[1].strip()
        return "", clean
    return None


def follow_up_allowed(text, prompt_ids, anchor_ids, *, require_correction=False):
    """Allow confirmed corrections (even with replacement IDs) while blocking foreign tasks."""
    if not isinstance(text, str) or not text.strip():
        return False
    clean = text.strip()
    parts = correction_parts(clean)
    if parts is not None:
        subject, _ = parts
        subj_ids = {w.lower() for w in _ID_TOKEN.findall(subject) if any(c.isdigit() for c in w)}
        if subj_ids and not subj_ids.issubset(prompt_ids | anchor_ids):
            return False
        return True
    if require_correction or (_CORRECTION_PREFIX.match(clean) and _UNCERTAIN_MOD.search(clean)):
        return False
    msg_ids = {w.lower() for w in _ID_TOKEN.findall(clean) if any(c.isdigit() for c in w)}
    return not (msg_ids - prompt_ids)


def local_correction(db, reader, anchor, pair, later_id=None):
    """Only attach annotations linked to this visible pair or its exact subject."""
    if not _supports_notes(anchor["source"]) or anchor.get("local_note"):
        return
    nodes = {r["node"] for r in pair}
    topic = _normalize("\n".join(r["text"][:400] for r in pair))
    rows = db.execute("""SELECT n.id,n.role,n.revision,n.body AS text,n.ts,n.parent,1 AS local_note
        FROM messages a JOIN conversations c ON c.cid=a.cid JOIN messages n ON a.cid=n.cid
        WHERE a.id=? AND a.active=1 AND a.injected=0 AND c.source=? AND c.project=?
        AND n.pos<0 AND n.role='user' AND n.active=1 AND n.injected=0
        AND (? IS NULL OR n.rowid>(SELECT rowid FROM messages WHERE id=?))
        ORDER BY n.ts DESC,n.rowid DESC""",
        (anchor["id"], anchor["source"], reader.project, later_id, later_id))
    for row in rows:
        if row["parent"]:
            if row["parent"] in nodes:
                return _public(row)
            continue
        parts = correction_parts(row["text"])
        if parts and parts[0]:
            subject = re.sub(r"^(?:the |之前的|原来的)", "", _normalize(parts[0]))
            if (re.search(r"[一-鿿]{4}", subject) or len(_tokens(subject)) >= 2
                    or _ID_TOKEN.fullmatch(subject)) and _term_pattern(subject).search(topic):
                return _public(row)


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.-]{1,160}", value):
        raise ValueError("Expected a stable local identifier")
    return value


def _tokens(prompt):
    # Keep identifiers intact. Han bigrams allow overlap without knowing word boundaries.
    terms = {}
    for word in re.findall(r"[一-鿿]+|[a-z0-9_][a-z0-9_+./-]*", _normalize(prompt)):
        if "一" <= word[0] <= "鿿":
            terms.update(dict.fromkeys(word[i:i+2] for i in range(len(word)-1)))
        else:
            word = word.rstrip("./-")
            if len(word) >= 3 and word not in {"and", "the", "this", "that", "for", "with", "how"}:
                terms[word] = None
    return list(terms)[:48]


_ZH_LEXICAL_STRIP = re.compile(
    r"上次|之前|以前|先前|此前|当时|我们|咱们|请问|帮我|一下|来着|"
    r"是怎么|定的是|选的是|设的是|用的是|定在|选在|设为|定为|怎么定|如何定|"
    r"什么|多少|怎么|如何|怎样|哪个|哪些|哪里|在哪|方案|定了|选了|设了|定的|选的|设的|用的"
)


def _lexical_terms(prompt):
    cleaned = _ZH_LEXICAL_STRIP.sub(" ", prompt)
    terms = _tokens(cleaned)
    return terms or _tokens(prompt)


def _term_pattern(term):
    # Keep normalized identifiers whole, including terms with internal punctuation.
    left = r"(?<![a-z0-9_])" if re.match("[a-z0-9_]", term) else ""
    right = r"(?![a-z0-9_])" if re.search("[a-z0-9_]$", term) else ""
    return re.compile(left + re.escape(term) + right)


def _best_excerpt(body, terms, latin, minimum, classifiers):
    """Score only text that can actually be shown together in one excerpt."""
    max_possible = sum(weight for _, weight in terms)
    if max_possible < minimum:
        return 0, 0
    if len(body) > 800:
        norm_all = _normalize(body)
        if sum(weight for term, weight in terms if term in norm_all) < minimum:
            return 0, 0
    best = (0, 0)
    for start in range(0, len(body), 200):
        piece = body[start:start+400]
        text = _normalize(piece)
        if latin:
            # A window must not manufacture a word boundary inside an identifier.
            left = _normalize(body[start-1:start]) if start else ""
            padded = left + text + _normalize(body[start+400:start+401])
        score = 0
        first = len(text)
        for term, weight in terms:
            if term in latin:
                match = latin[term].search(padded, len(left))
                if not match or match.end() > len(left) + len(text):
                    continue
                pos = match.start() - len(left)
            else:
                pos = text.find(term)
                if pos < 0:
                    continue
                if term in classifiers and not any(phrase in text for phrase in classifiers[term]):
                    continue
            first = min(first, pos)
            score += weight
        if score >= minimum and score > best[0]:
            offset = _original_position(piece, text, first)
            # Shifting right preserves every term already counted.
            best = score, start + max(0, offset - 100)
            if best[0] >= max_possible:
                break
        if start + 400 >= len(body):
            break
    return best


def _attach_follow_ups(db, hits):
    """Return the next linked user turn as evidence, without inferring a correction."""
    for hit in hits:
        roles = ("assistant", "user") if hit["role"] == "user" else ("user",)
        parent = hit["node"]
        # Use the authorized anchor's conversation in the same read snapshot.
        rows = db.execute(_SELECT + " JOIN messages a ON a.cid=m.cid WHERE a.id=? "
                          "AND m.pos>a.pos AND " + _VISIBLE + " ORDER BY m.pos LIMIT 24",
                          (hit["id"],))
        step = 0
        for row in rows:
            if not parent or row["parent"] != parent:
                break
            parent = row["node"]
            if row["role"] == "tool":
                continue
            if row["role"] != roles[step]:
                break
            if roles[step] == "user":
                item = _public(row)
                item.update(text=row["text"][:400], offset=0, length=len(row["text"]))
                hit["follow_up"] = item
                break
            step += 1
            if step >= len(roles):
                break
        rows.close()


class SharedMemory:
    """One trusted host binding per instance. No request chooses its own access scope."""

    def __init__(self, archive, project, binding, *, read_sources=None, blind=False, semantic=None):
        self.semantic = semantic
        self.archive = archive
        self.project = _identifier(project)
        self.source = "adapter:" + _identifier(binding)
        self.blind = blind
        self.sources = None if read_sources is None else tuple(dict.fromkeys(read_sources))
        if self.sources is not None and not all(isinstance(s, str) and s for s in self.sources):
            raise ValueError("Invalid source list")

    def _scope(self, source=None):
        if self.blind or self.sources == () or (
                self.sources is not None and source is not None and source not in self.sources):
            raise ValueError("Source unavailable")
        if self.sources is None:
            return "1", []
        return "c.source IN (" + ",".join("?" for _ in self.sources) + ")", list(self.sources)

    def _recall_scope(self, db, guard, allowed):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                          "AND name='verified_web_pairs'").fetchone():
            return guard, allowed
        # Keep the longer web branch only when it is independently in scope.
        # The inner alias applies the same source filter to the web copy.
        return (guard + " AND c.cid NOT IN (SELECT p.exported FROM verified_web_pairs p "
                "JOIN conversations c ON c.cid=p.web WHERE c.project=? AND " + guard + ")",
                [*allowed, self.project, *allowed])

    def dialogue_window(self, anchor, radius):
        """Project a verified reply path onto dialogue turns for automatic use.

        MCP expand still exposes tool steps on request. Walk their links here
        without reading tool bodies or bridging a missing or withdrawn node.
        """
        self._scope(anchor["source"])
        if not anchor["source"].startswith("adapter:coding-chat"):
            return self.archive.expand(anchor["id"], radius=radius, project=self.project,
                                       allowed_sources=self.sources)["messages"]
        with closing(self.archive._connect()) as db:
            db.execute("BEGIN")
            first = db.execute("SELECT m.cid,m.pos,m.node,m.parent FROM messages m "
                               "JOIN conversations c ON c.cid=m.cid WHERE m.id=? AND m.revision=? "
                               "AND c.source=? AND c.project=? AND " + _VISIBLE,
                               (anchor["id"], anchor["revision"], anchor["source"], self.project)).fetchone()
            if not first or anchor["role"] not in ("user", "assistant"):
                raise ValueError("Dialogue unavailable")
            ids = [anchor["id"]]
            for sign, order in (("<", "DESC"), (">", "ASC")):
                edge = first
                left = radius
                path = db.execute("SELECT m.id,m.node,m.parent,m.role FROM messages m WHERE m.cid=? AND "
                                  + _VISIBLE + f" AND m.pos{sign}? ORDER BY m.pos {order}",
                                  (first["cid"], first["pos"]))
                for row in path:
                    parent, child = (row, edge) if sign == "<" else (edge, row)
                    if child["parent"] != parent["node"] or not child["parent"]:
                        break
                    edge = row
                    if row["role"] == "tool":
                        continue
                    if row["role"] not in ("user", "assistant"):
                        break
                    ids.append(row["id"])
                    left -= 1
                    if not left:
                        break
                path.close()
            slots = ",".join("?" for _ in ids)
            select = _SELECT_META if _has_meta_schema(db) else _SELECT
            turns = [_public(row) for row in db.execute(
                select + f" WHERE m.id IN ({slots}) ORDER BY m.pos", ids)]
            for previous, current in zip(turns, turns[1:]):
                current["parent"] = previous["node"]
            return turns

    def capture(self, conversation_id, title, messages):
        """Replace this adapter's active path with a complete ordered text snapshot."""
        cid = _identifier(conversation_id)
        _line(title)
        if not isinstance(messages, list) or not messages:
            raise ValueError("Expected a nonempty snapshot")
        entries, seen, previous = [], set(), None
        for pos, item in enumerate(messages):
            if not isinstance(item, dict) or set(item) - {"id", "role", "text", "timestamp"}:
                raise ValueError("Unexpected message fields")
            key = _identifier(item.get("id"))
            role, body = item.get("role"), item.get("text")
            if key in seen or role not in ("user", "assistant"):
                raise ValueError("Duplicate message or invalid role")
            if not isinstance(body, str) or not body.strip():
                raise ValueError("Empty message")
            entries.append((key, previous, role, body, item.get("timestamp"), pos, False))
            seen.add(key)
            previous = key
        registry = self.archive.path.parent / "outgoing.jsonl"
        if registry.exists():
            with registry.open(encoding="utf-8") as file:
                self.archive.copy_hashes.update(json.loads(line)["digest"] for line in file)
        return self.archive._ingest(self.project, self.source,
                                    lambda _: [(self.source, (cid, title, entries))])

    def read(self, reference, *, source=None, cursor=None, budget=6000):
        """Read in branch order. A cursor must refer to the same still-visible text."""
        if type(budget) is not int or not 1 <= budget <= 32000:
            raise ValueError("Invalid text budget")
        ref = _line(reference).removeprefix("@")
        link = re.fullmatch(_CONVERSATION_LINK, ref)
        guard, allowed = self._scope(source)
        with closing(self.archive._connect()) as db:
            db.execute("BEGIN")
            if link:
                ref = ref.rstrip("/").rsplit("/", 1)[1]
                if link[0].startswith("https://chatgpt.com/"):
                    if source is None:
                        guard, allowed = self._recall_scope(db, guard, allowed)
                    guard += (" AND (c.source='chatgpt' OR c.source GLOB 'chatgpt:*'"
                              " OR c.source GLOB 'web:chatgpt:*')")
                else:
                    guard += " AND c.source GLOB 'web:gemini:*'"
            options = db.execute("""
                SELECT c.* FROM conversations c WHERE c.project=?
                AND (? IS NULL OR c.source=?) AND (c.external_id=? OR (c.title=? AND ?))
                AND EXISTS(SELECT 1 FROM messages m WHERE m.cid=c.cid AND """ + _VISIBLE + ") AND " + guard,
                (self.project, source, source, ref, ref, not link, *allowed)).fetchall()
            if not options:
                raise ValueError("No accessible conversation matches this reference")
            if len(options) != 1:
                return dict(status="ambiguous", choices=[
                    dict(source=o["source"], conversation_id=o["external_id"]) for o in options])
            conv = options[0]
            select = _SELECT_META if _has_meta_schema(db) else _SELECT
            order = ("m.pos<0,abs(m.pos)" if _supports_notes(conv["source"]) else "m.pos")
            rows = db.execute(select + " WHERE m.cid=? AND " + _VISIBLE + " ORDER BY " + order,
                              (conv["cid"],)).fetchall()
            hidden = db.execute("SELECT count(*) FROM messages WHERE cid=? AND active=1 AND injected=1",
                                (conv["cid"],)).fetchone()[0]
        version = _key(conv["cid"], conv["title"], [(r["id"], r["revision"]) for r in rows])
        start = 0
        if cursor is not None:
            if not isinstance(cursor, str) or not re.fullmatch(version + r":[0-9]{1,16}", cursor):
                raise ValueError("Conversation changed or cursor invalid. Restart reading.")
            start = int(cursor.split(":")[1])
        total = sum(len(r["text"]) for r in rows)
        if start >= total:
            raise ValueError("Cursor out of range")
        offset, end, page = 0, min(start + budget, total), []
        for index, row in enumerate(rows):
            size = len(row["text"])
            if offset >= end:
                break
            if offset + size > start:
                lo, hi = max(0, start-offset), min(size, end-offset)
                item = _public(row)
                item.update(index=index, text=item["text"][lo:hi], start=lo, end=hi, length=size)
                page.append(item)
            offset += size
        return dict(status="ok", coverage="visible_local_branch_only", remote_complete=None,
                    excluded_copies=hidden, branch_exhausted=end == total,
                    message_count=len(rows), total_chars=total, messages=page,
                    next_cursor=f"{version}:{end}" if end < total else None)

    def _add_profile(self, db, key, result):
        # Even an unrestricted conversation reader needs an explicit profile grant.
        if not key or not self.sources or "profile:" + self.project not in self.sources:
            return
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                          "AND name='profile_entries'").fetchone():
            return  # Older read-only archive
        rows = db.execute("""SELECT name,value,triggers,updated_at FROM profile_entries
                             WHERE project=? AND (expires_at IS NULL OR expires_at>?)
                             ORDER BY (triggers='[]'), updated_at DESC, rowid DESC""",
                          (self.project, int(time.time())))
        entries = []
        for row in rows:
            triggers = json.loads(row["triggers"])
            if triggers and not any(_term_pattern(_normalize(term)).search(key) for term in triggers):
                continue
            entries.append({k: row[k] for k in ("name", "value", "updated_at")})
            if len(entries) == 3:
                break
        if entries:
            result["profile"] = entries

    def warm(self, seconds=1.0):
        """Fill the authorized in-memory index between queries. Call serially."""
        if self.semantic is None or not self.semantic.scan_seconds or not 0 < seconds <= 8:
            raise ValueError("Expected a web index and a bounded warm budget")
        guard, allowed = self._scope()
        with closing(self.archive._connect()) as db:
            db.execute("BEGIN")
            version = db.execute("PRAGMA data_version").fetchone()[0]
            guard, allowed = self._recall_scope(db, guard, allowed)
            scope = (" FROM messages m JOIN conversations c ON c.cid=m.cid WHERE c.project=? AND "
                     "m.role IN ('user','assistant') AND " + _VISIBLE + " AND " + guard + " ORDER BY m.rowid")
            args = (self.project, *allowed)
            signature = tuple(map(tuple, db.execute("SELECT m.id,m.revision" + scope + " LIMIT ?",
                                                     (*args, self.semantic.capacity + 1))))
            if signature == getattr(self.semantic, "_warm_signature", None) and self.semantic.cache:
                return "ok"
            rows = db.execute("SELECT m.id,m.revision,m.body AS text" + scope, args)
            status, _ = self.semantic.rank(None, rows, warm_seconds=seconds)
            rows.close()
            db.commit()
            if version != db.execute("PRAGMA data_version").fetchone()[0]:
                self.semantic.cache.clear()
                return "archive_changed"
            if status == "ok" and len(signature) <= self.semantic.capacity:
                self.semantic._warm_signature = signature
            return status

    def recall(self, prompt, *, current_id=None, include_follow_up=False, user_only=False):
        """Conservative lexical candidates for a normal prompt, with source references."""
        if not isinstance(prompt, str) or len(prompt) > 16000:
            raise ValueError("Invalid prompt")
        if type(include_follow_up) is not bool:
            raise ValueError("Expected a boolean include_follow_up")
        guard, allowed = self._scope()
        with closing(self.archive._connect()) as db:
            db.execute("BEGIN")
            key = _normalize(prompt.strip())
            if self.sources == ("profile:" + self.project,):
                result = dict(method="profile", hits=[])
                self._add_profile(db, key, result)
                return result
            guard, allowed = self._recall_scope(db, guard, allowed)
            if user_only:
                # Filter before choosing the best message in each chat. An answer
                # repeating the topic would otherwise displace its own question.
                guard += " AND m.role='user'"
            lexical = self._lexical(db, prompt, current_id, guard, allowed)
            # An explicit, unambiguous path or identifier lookup needs no model.
            exact_lookup = (len(lexical["hits"]) == 1 and re.fullmatch(
                r"[a-z0-9]+(?:[._/+-][a-z0-9]+)+", key) and re.search(
                r"(?<![a-z0-9_./+-])" + re.escape(key) + r"(?![a-z0-9_./+-])",
                _normalize(lexical["hits"][0]["text"])))
            if self.semantic is None or not key or exact_lookup:
                if include_follow_up:
                    _attach_follow_ups(db, lexical["hits"])
                if self.semantic is not None and exact_lookup:
                    lexical["semantic_status"] = "exact_lookup"
                self._add_profile(db, key, lexical)
                return lexical
            from .semantic import fuse
            version = db.execute("PRAGMA data_version").fetchone()[0]
            select = _SELECT_META if _has_meta_schema(db) else _SELECT
            rows = db.execute(select + " WHERE c.project=? AND m.role IN ('user','assistant') AND " + _VISIBLE +
                              " AND m.cid<>? AND " + guard + " ORDER BY m.rowid",
                              (self.project, _key(self.source, current_id), *allowed))
            parents = {} if self.semantic.reranker is not None else None
            status, hits = self.semantic.rank(prompt, rows, parent_hits=parents)
            rows.close()
            result = dict(lexical, semantic_status=status)
            if status in ("ok", "partial"):
                result.update(method="hybrid", hits=fuse(lexical["hits"], hits))
            if self.semantic.reranker is not None:
                try:
                    candidates = result["hits"]
                    result["hits"] = self.semantic.refine(prompt, candidates)
                    if not result["hits"] and parents:
                        retry = [dict(parents[h["id"]], fusion_score=h["fusion_score"])
                                 for h in candidates if h["id"] in parents]
                        result["hits"] = self.semantic.refine(prompt, retry)
                except Exception:
                    # Never release unchecked evidence or model exceptions to the host.
                    result.update(method="none", semantic_status="reranker_error", hits=[])
            if include_follow_up:
                _attach_follow_ups(db, result["hits"])
            self._add_profile(db, key, result)
            db.commit()
            if version != db.execute("PRAGMA data_version").fetchone()[0]:
                self.semantic.cache.clear()
                return dict(method="none", semantic_status="archive_changed", hits=[])
            return result

    def _lexical(self, db, prompt, current_id, guard, allowed):
        terms = _lexical_terms(prompt)
        if not terms:
            return dict(method="lexical", hits=[])
        terms_sql = " OR ".join(f'grams:"{t}"' for t in terms if re.fullmatch("[一-鿿]{2}", t))
        latin = [t for t in terms if re.fullmatch("[a-z0-9]+", t)]
        match = " OR ".join(filter(None, [terms_sql] + ['body:"' + t + '"' for t in latin]))
        symbols = [t for t in terms if re.search(r"[_+./-]", t)]
        where = ["c.project=?", "m.role IN ('user','assistant')", _VISIBLE, "m.cid<>?", guard]
        args = [self.project, _key(self.source, current_id), *allowed]
        find = []
        if match:
            find.append("m.rowid IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)")
            args.append(match)
        for term in symbols:
            find.append("instr(m.normalized,?)>0")
            args.append(term)
        where.append("(" + " OR ".join(find) + ")")
        words = {t: _term_pattern(t) for t in latin + symbols}
        # A complete numbered ID is equally specific in a longer Chinese
        # question and in a short lookup. Keep ordinary word thresholds intact.
        numbered = {t for t in symbols if _ID_TOKEN.fullmatch(t) and any(c.isdigit() for c in t)}
        weighted = [(t, 3 if t in numbered else 2 if t in words else 1) for t in terms]
        # Two overlapping bigrams can describe just one three-character noun.
        # A longer question needs more support. Keep explicit short lookups.
        minimum = 3 if len(terms) > 4 else 2
        if len(terms) == 1 and _normalize(prompt.strip()) == terms[0]:
            minimum = 1
        # Sharing a topic and a bare classifier (e.g. 每周一次 vs 一次能装多少)
        # is weak evidence. Preserve longer shared phrases such as 一次性.
        classifiers = {}
        if minimum == 3 and "一" in prompt:
            for term in terms:
                if re.fullmatch("一[个次台支件张条只份套本位枚]", term):
                    classifiers[term] = set(re.findall(
                        f"(?=([一-鿿]{term}|{term}[一-鿿]))", prompt))
        hits = {}
        max_score = sum(w for _, w in weighted)
        select = _SELECT_META if _has_meta_schema(db) else _SELECT
        for row in db.execute(select + " WHERE " + " AND ".join(where) + " ORDER BY m.ts DESC,m.rowid DESC", args):
            key = (row["source"], row["conversation_id"])
            existing = hits.get(key, {}).get("score", 0)
            if existing >= max_score:
                continue
            score, start = _best_excerpt(row["text"], weighted, words, max(minimum, existing + 1), classifiers)
            if score <= existing:
                continue
            snippet = _public(row)
            snippet.update(text=row["text"][start:start+400], score=score,
                           offset=start, length=len(row["text"]))
            hits[key] = snippet
        ranked = sorted(hits.values(), key=lambda h: -h["score"])
        return dict(method="lexical", hits=ranked[:3])

    def before_prompt(self, prompt, *, current_id=None, reference=None, mode="normal",
                      include_follow_up=False):
        if self.blind or mode == "strict_blind":
            return {"status": "disabled", "hits": []}
        if mode != "normal":
            raise ValueError("Unknown mode")
        if reference is None and isinstance(prompt, str):
            # Brackets support spaces. Do not match the middle of an e-mail address.
            mentions = list(re.finditer(
                r"(?:^|[\s，。：“‘（]|接着|继续|查阅|阅读|参考)@(?:\[([^\]\n]+)\]|"
                r"([^\s，。！？、；：”’）]+))", prompt))
            links = re.findall(_CONVERSATION_LINK, prompt)
            refs = list(dict.fromkeys([m[1] or m[2] for m in mentions] + links))
            if len(refs) > 1:
                return dict(status="multiple_references", references=refs)
            if refs:
                reference = refs[0]
        if reference is not None:
            return self.read(reference)
        return self.recall(prompt, current_id=current_id, include_follow_up=include_follow_up)

    def request(self, event):
        if not isinstance(event, dict) or event.get("schema") != "memory.client/1":
            raise ValueError("Expected memory.client/1")
        op = event.get("op")
        fields = {k: v for k, v in event.items() if k not in ("schema", "op")}
        if op == "search":
            if fields.keys() - {"query", "after", "before", "role", "source", "cursor", "limit",
                                "container", "workspace", "feature", "branch", "model"}:
                raise ValueError("Invalid search filters")
            self._scope(fields.get("source"))
            return self.archive.search(project=self.project, allowed_sources=self.sources, **fields)
        if op == "expand":
            self._scope()
            if fields.keys() - {"id", "radius"} or "id" not in fields:
                raise ValueError("Expected a message id and optional radius")
            return self.archive.expand(fields["id"], fields.get("radius", 3),
                                       project=self.project, allowed_sources=self.sources)
        if op == "capture":
            return self.capture(**fields)
        if op == "before_prompt":
            return self.before_prompt(**fields)
        if op == "read":
            return self.read(**fields)
        raise ValueError("Unknown operation")


def serve(client, incoming, outgoing):
    """One JSON object per line for a local, trusted adapter. Never execute returned text."""
    for line in incoming:
        try:
            result = client.request(json.loads(line))
            reply = {"ok": True, "data": result}
        except (TypeError, ValueError, OverflowError, RecursionError, AttributeError, KeyError,
                OSError, sqlite3.Error) as error:
            reply = {"ok": False, "error": str(error) if type(error) is ValueError else "Invalid input"}
        print(json.dumps(reply, ensure_ascii=True), file=outgoing, flush=True)
