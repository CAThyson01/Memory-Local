"""User-visible connection controls must match native storage and recall permissions."""
from io import BytesIO
import json
import os
from unittest import TestCase
from unittest.mock import patch

from memory import exchange
from tests import test_history
from tests.test_web_archive import GEMINI, GPT, ORIGIN, frame, host
from tools.web_archive.manager import manage


class Connections(TestCase):
    def setUp(self):
        test_history.History.setUp(self)
        self.path = self.web / "permit.json"

    def native(self, op, **fields):
        out = BytesIO()
        host.serve(self.path, ORIGIN, BytesIO(frame(dict(op=op, **fields))), out)
        return json.loads(out.getvalue()[4:])

    def test_new_manual_managed_permit_blocks_capture_until_bound(self):
        from tools.web_archive.prepare import prepare
        data = self.base / "new"
        prepare(data, "a"*32, "home", "demo", continuous=True, manage=True)
        self.path = data / "permit.json"
        self.assertCountEqual(self.native("binding")["require_binding"], ["chatgpt", "gemini"])
        for url in (GPT, GEMINI):
            with self.subTest(site=url), self.assertRaisesRegex(ValueError, "Account mismatch"):
                host.Writer(self.path, ORIGIN, url, continuous=True)

    def test_disconnect_cannot_resume_unbound_capture_or_recall(self):
        self.assertEqual(self.native("unbind-chatgpt")["status"], "binding")
        self.assertEqual(self.native("unbind-gemini")["status"], "binding")
        permit = host.Permit(self.path, ORIGIN)
        for url in (GPT, GEMINI):
            with self.assertRaises(ValueError):
                host.Writer(self.path, ORIGIN, url, continuous=True)
            with self.assertRaises(ValueError):
                permit.recall(url, "release_123", continuous=True, automatic=True)
        self.assertCountEqual(self.native("binding")["require_binding"], ["chatgpt", "gemini"])
        self.assertEqual(self.native("scope-chatgpt", profile="b"*64, digest="scope:"+"f"*64)["status"], "binding")
        self.assertEqual(self.native("bind-gemini", digest="a"*64)["status"], "binding")
        permit = host.Permit(self.path, ORIGIN)
        self.assertFalse(permit.policy.get("auto_profile"))
        self.assertEqual(permit.profile_to, [])
        self.assertEqual(permit.verified_url(GPT, permit.chatgpt_digest), GPT)
        self.assertEqual(permit.verified_url(GEMINI, permit.gemini_digest), GEMINI)

    def test_only_first_binding_applies_selected_install_preferences(self):
        self.native("unbind-gemini")
        policy = json.loads(self.path.read_bytes())
        policy.update(pending_gemini=dict(auto_profile=True, share=True), profile_to=[])
        self.path.write_text(json.dumps(policy))
        self.native("bind-gemini", digest="a"*64)
        permit = host.Permit(self.path, ORIGIN)
        self.assertEqual(permit.profile_to, ["gemini"])
        self.assertTrue(permit.policy["auto_profile"])
        self.assertNotIn("pending_gemini", permit.policy)
        self.native("unbind-gemini")
        self.native("bind-gemini", digest="b"*64)
        permit = host.Permit(self.path, ORIGIN)
        self.assertFalse(permit.policy.get("auto_profile"))
        self.assertEqual(permit.profile_to, [])

    def test_profile_only_lock_cannot_sync_history(self):
        pin = "c"*64
        self.permit.pin.write_text(pin)
        for op, fields in [("web-sync-state", {}), ("web-sync-chat", {"chat": {}})]:
            reply = self.native(op, url="https://chatgpt.com/", continuous=True, chatgpt_digest=pin, **fields)
            self.assertEqual(reply["status"], "stopped")

    def test_bind_cannot_silently_replace_an_existing_account(self):
        original = self.path.read_bytes()
        self.assertEqual(self.native("bind-gemini", digest="f"*64)["status"], "stopped")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.native("bind-gemini", digest=self.permit.gemini_digest)["status"], "binding")

    def test_client_configuration_error_never_enables_capture_or_leaks_path(self):
        home = exchange.home()
        grant = home / "coding/grant-codex.json"
        # Activate only the OS integration branch. Stub all real home access.
        self.enterContext(patch.object(exchange, "home", return_value=home))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("MEMORY_HOME", None)
        self.enterContext(patch("memory.web_sync.scan_downloads_exports", return_value=[]))
        self.enterContext(patch("memory.client_config.configure_clients", return_value={"codex": "error:private-path"}))
        sync = self.enterContext(patch("memory.discovery.sync_authorized_history", return_value={}))
        for existing in (True, False):
            if not existing:
                grant.unlink()
            for enabled in (False, True):
                result = manage(self.permit, dict(action="toggleCoding", client="codex", enabled=enabled, sync=True))
                self.assertFalse(result["clients"]["codex"]["enabled"])
                if existing:
                    self.assertTrue(json.loads(grant.read_bytes())["disabled"])
                else:
                    self.assertFalse(grant.exists())
                self.assertNotIn("private-path", str(result))
                self.assertEqual(result["configured"]["codex"], "error")
        sync.assert_not_called()
