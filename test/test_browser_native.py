"""专用 profile 防护离线测试；不启动浏览器、不访问平台。"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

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
            self.assertIs(result["translate"]["enabled"], False)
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


class DesktopEnvironmentTests(unittest.TestCase):
    def test_refreshes_reboot_desktop_path_without_changing_cookie_keyring_mode(self):
        for bus in (None, "unix:path=/run/user/1000/bus"):
            old = {"DISPLAY": ":9", "XAUTHORITY": "/stale/auth", "PATH": "/usr/bin", "SECRET": "private"}
            if bus: old["DBUS_SESSION_BUS_ADDRESS"] = bus
            result = Mock(stdout="DISPLAY=:0\nXAUTHORITY=/new/auth\nWAYLAND_DISPLAY=wayland-0\nSECRET=no\n")
            with patch.dict(os.environ, old, clear=True), patch.object(native.sys, "platform", "linux"), patch.object(native.os, "getuid", return_value=1000), \
                 patch.object(Path, "exists", return_value=True), patch.object(Path, "is_file", return_value=True), patch.object(native.subprocess, "run", return_value=result):
                env = native.desktop_environment()
            self.assertEqual(env["XAUTHORITY"], "/new/auth")
            self.assertEqual(env["DISPLAY"], ":0")
            self.assertEqual(env.get("DBUS_SESSION_BUS_ADDRESS"), bus)
            self.assertNotIn("WAYLAND_DISPLAY", env)
            self.assertNotIn("SECRET", env)

    def test_no_desktop_fails_before_browser_launch(self):
        with patch.object(native.sys, "platform", "linux"), patch.object(Path, "exists", return_value=False):
            with self.assertRaises(WorkerError) as e:
                native.desktop_environment()
        self.assertEqual(e.exception.kind, "session")
