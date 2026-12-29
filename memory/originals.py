"""Bounded local originals shared by live capture and historical imports."""
import base64
import hashlib
import re

ORIGINAL_QUOTA = 100 * 1024 * 1024
ORIGINAL_LIMIT = 1024 * 1024
ORIGINAL_TYPES = {
    "image/png": {"png"}, "image/jpeg": {"jpg", "jpeg"}, "image/gif": {"gif"},
    "image/webp": {"webp"}, "application/pdf": {"pdf"}, "text/plain": {"txt"}, "text/csv": {"csv"},
}


def decode(name, data):
    if (not isinstance(data, str) or len(data) > 4 * ((ORIGINAL_LIMIT + 2) // 3) + 64
            or not isinstance(name, str) or not 1 <= len(name) <= 150 or not name.isprintable()
            or re.search(r'[<>:"/\\|?*]', name) or name != name.strip()):
        raise ValueError("Invalid original metadata")
    prefix, _, encoded = data.partition(",")
    mime = prefix.removeprefix("data:").removesuffix(";base64")
    if (prefix != f"data:{mime};base64" or "." not in name
            or name.rsplit(".", 1)[1].lower() not in ORIGINAL_TYPES.get(mime, ())):
        raise ValueError("Invalid original type")
    raw = base64.b64decode(encoded, validate=True)
    if not 0 < len(raw) <= ORIGINAL_LIMIT:
        raise ValueError("Invalid original size")
    return mime, raw


class ImportOriginals:
    """Track the same per-message limits and deduplication in preview and apply."""
    def __init__(self, db, apply):
        self.db = db
        self.apply = apply
        self.names = {}
        self.digests = set()
        self.used = db.execute("SELECT coalesce(sum(length(content)),0) FROM web_blobs").fetchone()[0] if db else 0

    def add(self, mid, file):
        db = self.db
        if callable(file):
            file = file()
        if not isinstance(file, dict):
            return "omitted"
        name = file.get("name")
        try:
            mime, raw = decode(name, file.get("data"))
        except ValueError:
            return "omitted"
        if mid not in self.names:
            self.names[mid] = dict(db.execute("""SELECT name,length(content)
                FROM web_originals JOIN web_blobs USING(digest) WHERE mid=?""", (mid,))) if db else {}
        names = self.names[mid]
        if name in names:
            return None
        if len(names) >= 8 or sum(names.values()) + len(raw) > ORIGINAL_LIMIT:
            return "omitted"
        digest = hashlib.sha256(raw).hexdigest()
        if digest not in self.digests and not (db and db.execute(
                "SELECT 1 FROM web_blobs WHERE digest=?", (digest,)).fetchone()):
            if self.used + len(raw) > ORIGINAL_QUOTA:
                return "omitted"
            if self.apply:
                db.execute("INSERT INTO web_blobs VALUES(?,?)", (digest, raw))
            self.digests.add(digest)
            self.used += len(raw)
        names[name] = len(raw)
        if self.apply:
            db.execute("INSERT INTO web_originals VALUES(?,?,?,?)", (mid, name, mime, digest))
        return "originals"
