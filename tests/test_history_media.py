import base64
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from memory.archive import Archive
from memory.history import run

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/aZkAAAAASUVORK5CYII="


class HistoryMedia(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "personal.db"
        self.enterContext(patch("memory.history.destination", return_value=(self.db, "demo", "test")))

    def test_chatgpt_zip_backfills_text_and_respects_revocation(self):
        msg = dict(author=dict(role="user"), content=dict(parts=[
            "upload sample", dict(asset_pointer="file-service://file-abc")]),
            metadata=dict(attachments=[dict(id="file-abc", name="photo.png"), dict(id="file-xyz", name="a.csv")]))
        chat = dict(id="c", mapping=dict(q=dict(message=msg)))
        path = self.root / "conversations.json"
        path.write_text(json.dumps([chat]))
        self.assertEqual(run("chatgpt", [path], apply=True)["imported"], 1)
        z = path.with_suffix(".zip")
        with zipfile.ZipFile(z, "w") as out:
            out.write(path, path.name)
            out.writestr("file-abc-large.png", base64.b64decode(PNG))
            out.writestr("file-xyz-a.csv", b"one,two")
        plan = run("chatgpt", [z])
        self.assertEqual((plan["imported"], plan["originals"]), (0, 2))
        self.assertEqual(plan, run("chatgpt", [z], apply=True))
        self.assertEqual(run("chatgpt", [z], apply=True)["originals"], 0)
        archive = Archive(self.db)
        with closing(archive._connect()) as db:
            mid = db.execute("SELECT id FROM messages").fetchone()[0]
            self.assertEqual(dict(db.execute("SELECT name,content FROM web_originals JOIN web_blobs USING(digest)")),
                             {"photo.png": base64.b64decode(PNG), "a.csv": b"one,two"})
        archive.revoke(mid)
        self.assertEqual(run("chatgpt", [z], apply=True)["originals"], 0)
        with closing(archive._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM web_blobs").fetchone()[0], 0)

    def test_takeout_relative_image_dedup_and_isolation(self):
        row = dict(header="Gemini", title="Prompted test", time="2026-01-01T00:00:00Z",
                   attachments=["img.png", "../outside.txt", "large.pdf", "private.exe"],
                   safeHtmlItem=[dict(html='<img src="img.png">')])
        z = self.root / "test.zip"
        with zipfile.ZipFile(z, "w") as out:
            out.writestr("Gemini/MyActivity.json", json.dumps([row]))
            out.writestr("Gemini/img.png", base64.b64decode(PNG))
            out.writestr("Gemini/../outside.txt", b"private")
            out.writestr("Gemini/large.pdf", bytes(1024 * 1024 + 1))
            out.writestr("Gemini/private.exe", b"exe")
        plan = run("gemini", [z])
        self.assertFalse(self.db.exists())
        self.assertEqual((plan["originals"], plan["omitted"]), (2, 3))
        self.assertEqual(plan, run("gemini", [z], apply=True))
        with closing(Archive(self.db)._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM web_blobs").fetchone()[0], 1)

    def test_inline_media_and_quota(self):
        path = self.root / "sample.json"
        path.write_text(json.dumps(dict(id="a", messages=[dict(role="model", parts=[
            dict(inlineData=dict(mimeType="image/png", data=PNG))])])))
        with patch("memory.originals.ORIGINAL_QUOTA", 1):
            self.assertEqual(run("gemini", [path])["omitted"], 1)
        self.assertEqual(run("gemini", [path], apply=True)["originals"], 1)
