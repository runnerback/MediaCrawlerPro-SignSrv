"""专用 profile 防护离线测试；不启动浏览器、不访问平台。"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from browser_worker import native
from browser_worker.models import WorkerError


class ProfileGuardTests(unittest.TestCase):
    def test_preserve_profile_and_backup_only_changed_preferences(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profile = root / "profile" / "Default"
            profile.mkdir(parents=True)
            path = profile / "Preferences"
            original = {"profile": {"name": "keep"}, "policy": {"other": True, "url_allowlist": ["old:* "]}}
            path.write_text(json.dumps(original))
            native.prepare_profile(root)
            result = json.loads(path.read_text())
            self.assertEqual(result["profile"], original["profile"])
            self.assertTrue(result["policy"]["other"])
            self.assertEqual(result["policy"]["url_blocklist"], ["*"])
            self.assertIn("https:*", result["policy"]["url_allowlist"])
            backup = root / "protocol-guard-backup.json"
            saved = backup.read_bytes()
            self.assertEqual(json.loads(saved)["url_allowlist"]["value"], ["old:* "])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            native.prepare_profile(root)
            self.assertEqual(backup.read_bytes(), saved)

    def test_live_profile_is_not_modified(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "profile").mkdir()
            (root / "profile" / "SingletonLock").symlink_to(f"host-{os.getpid()}")
            with self.assertRaises(WorkerError) as error:
                native.prepare_profile(root)
            self.assertEqual(error.exception.kind, "gap")
            self.assertFalse((root / "profile" / "Default").exists())

    def test_invalid_preferences_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / "profile" / "Default"
            directory.mkdir(parents=True)
            path = directory / "Preferences"
            path.write_text('{"policy":null}')
            with self.assertRaises(WorkerError):
                native.prepare_profile(root)
            self.assertEqual(path.read_text(), '{"policy":null}')


class RuntimeGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_requires_browser_confirmed_block(self):
        for code, succeeds in [("net::ERR_BLOCKED_BY_ADMINISTRATOR", True),
                               ("net::ERR_ABORTED", False), (None, False)]:
            page, cdp = AsyncMock(), AsyncMock()
            page.context.new_cdp_session.return_value = cdp
            cdp.send.return_value = {"errorText": code}
            if succeeds:
                await native.verify_protocol_guard(page)
            else:
                with self.assertRaises(WorkerError):
                    await native.verify_protocol_guard(page)
            cdp.detach.assert_awaited_once()
