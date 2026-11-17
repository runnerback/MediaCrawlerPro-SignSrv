"""按需启动、关窗、并发与保护边界；不访问平台或生产 profile。"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from browser_worker.models import CostRequest, SearchRequest, ReadRequest, WorkerError
from browser_worker.runtime import Session
from browser_worker.xhs_runtime import XhsSession
from browser_worker.quora_runtime import QuoraSession


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = XhsSession(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.alive = False
        self.s.browser_alive = lambda: self.alive
        self.s.action_gap = 0
        async def connect():
            self.alive = True
        self.s.connect_browser = AsyncMock(side_effect=connect)
        self.s.activate_page = AsyncMock()
        self.s.wait_login_ready = AsyncMock(return_value={"logged_in": True})
        self.s.login_state = AsyncMock(return_value={"logged_in": True})

    async def asyncTearDown(self):
        await self.s.close()
        self.tmp.cleanup()

    def req(self, n=1):
        return SearchRequest(platform="xhs", query="offline", request_id=f"demand-test-{n}")

    async def test_startup_and_health_leave_browser_idle_and_login_unchecked(self):
        h = await self.s.health()
        self.assertFalse(h["paused"])
        self.assertEqual(h["lifecycle"]["state"], "idle")
        self.assertIsNone(h["logged_in"])
        self.assertEqual(h["operations"]["search"]["state"], "idle")
        self.s.connect_browser.assert_not_awaited()
        self.s.login_state.assert_not_awaited()

    async def test_cold_task_starts_once_and_warm_task_reuses(self):
        action = AsyncMock(return_value={"data": []})
        await self.s.run_action(self.req(), action, reserve=4)
        await self.s.run_action(self.req(2), action, reserve=4)
        self.s.connect_browser.assert_awaited_once()
        self.assertEqual(self.s.activate_page.await_count, 2)
        self.assertEqual(action.await_count, 2)

    async def test_closed_idle_window_reopens_with_original_budget(self):
        action = AsyncMock(return_value={})
        await self.s.run_action(self.req(), action, reserve=4)
        self.s.charge("browser", "search")
        self.alive = False
        self.assertEqual((await self.s.health())["lifecycle"]["state"], "idle")
        await self.s.run_action(self.req(2), action, reserve=4)
        self.assertEqual(self.s.connect_browser.await_count, 2)
        self.assertEqual(self.s.today_count(), 1)

    async def test_pauses_and_budget_are_checked_before_any_launch(self):
        for kind in ("login", "risk", "denied", "session"):
            self.s.pause("original", kind)
            with self.assertRaises(WorkerError) as e:
                await self.s.run_action(self.req(), AsyncMock(), reserve=4)
            self.assertEqual(e.exception.kind, kind)
        self.s.state["paused"] = False
        self.s.pause("filter", "ui", operation="search")
        with self.assertRaises(WorkerError):
            await self.s.run_action(self.req(), AsyncMock(), reserve=4)
        self.s.state["operations"].clear()
        self.s.daily_limit = 3
        with self.assertRaises(WorkerError) as e:
            await self.s.run_action(self.req(), AsyncMock(), reserve=4)
        self.assertEqual(e.exception.kind, "quota")
        self.s.connect_browser.assert_not_awaited()

    async def test_cold_login_failure_keeps_window_for_manual_login(self):
        self.s.wait_login_ready.side_effect = WorkerError("login", "login required")
        action = AsyncMock()
        with self.assertRaises(WorkerError):
            await self.s.run_action(self.req(), action, reserve=4)
        self.assertTrue(self.alive)
        self.assertEqual(self.s.state["reason_kind"], "login")
        with self.assertRaises(WorkerError):
            await self.s.run_action(self.req(2), action, reserve=4)
        self.s.connect_browser.assert_awaited_once()
        action.assert_not_awaited()

    async def test_async_refusal_during_boot_is_never_cleared(self):
        async def rejected():
            self.alive = True
            self.s.pause("HTTP 403", "denied")
        self.s.connect_browser.side_effect = rejected
        with self.assertRaises(WorkerError) as e:
            await self.s.run_action(self.req(), AsyncMock(), reserve=4)
        self.assertEqual(e.exception.kind, "denied")
        self.assertTrue(self.s.state["paused"])

    async def test_desktop_failure_has_backoff_without_latching_manual_pause(self):
        self.s.connect_browser.side_effect = WorkerError("session", "desktop not ready")
        for n in (1, 2):
            with self.assertRaises(WorkerError):
                await self.s.run_action(self.req(n), AsyncMock(), reserve=4)
        self.s.connect_browser.assert_awaited_once()
        self.assertFalse(self.s.state["paused"])
        self.assertEqual(self.s.status()["lifecycle"]["state"], "unavailable")
        self.s.state["start_failure"]["retry_at"] = time.time() - 1
        async def connected(): self.alive = True
        self.s.connect_browser.side_effect = connected
        await self.s.run_action(self.req(3), AsyncMock(return_value={}), reserve=4)
        self.assertNotIn("start_failure", self.s.state)

    async def test_concurrent_cold_tasks_do_not_launch_twice(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def connect():
            started.set()
            await release.wait()
            self.alive = True
        self.s.connect_browser.side_effect = connect
        task = asyncio.create_task(self.s.run_action(self.req(), AsyncMock(return_value={}), reserve=4))
        await started.wait()
        try:
            with self.assertRaises(WorkerError) as e:
                await self.s.run_action(self.req(2), AsyncMock(), reserve=4)
            self.assertEqual(e.exception.kind, "gap")
        finally:
            release.set()
            await task
        self.s.connect_browser.assert_awaited_once()

    async def test_mid_request_close_fails_once_next_new_request_reopens(self):
        async def close_midway():
            self.alive = False
            raise RuntimeError("target closed")
        self.s.visible_verification = AsyncMock(return_value=False)
        self.s.page_diagnostic = AsyncMock()
        action = AsyncMock(side_effect=close_midway)
        with self.assertRaises(WorkerError) as e:
            await self.s.run_action(self.req(), action, reserve=4)
        self.assertEqual(e.exception.kind, "session")
        self.assertFalse(self.s.state["paused"])
        action.assert_awaited_once()
        with self.assertRaises(WorkerError):
            await self.s.run_action(self.req(), AsyncMock(), reserve=4)
        await self.s.run_action(self.req(2), AsyncMock(return_value={}), reserve=4)
        self.assertEqual(self.s.connect_browser.await_count, 2)

    async def test_search_fault_does_not_block_cold_report_read(self):
        self.s.pause("filter", "ui", operation="search")
        self.s.perform_read = AsyncMock(return_value={})
        await self.s.read(ReadRequest(platform="xhs", request_id="cold-report-1", note_id="0" * 24, wait=True))
        self.s.connect_browser.assert_awaited_once()
        self.assertEqual(self.s.operation_status("search")["kind"], "ui")

    async def test_http_cost_does_not_wake_idle_browser(self):
        await self.s.consume_http(CostRequest(platform="xhs", request_id="http-idle-cost", operation="read"))
        self.assertEqual(self.s.today_count(), 1)
        self.s.connect_browser.assert_not_awaited()

    async def test_only_known_old_idle_reasons_are_migrated(self):
        for reason, paused in [("进程启动，等待专用浏览器会话确认", False), ("调用方取消或断开，任务已停止", True), ("未知会话问题", True)]:
            with tempfile.TemporaryDirectory() as d:
                Path(d, "state.json").write_text(json.dumps({"paused": True, "reason_kind": "session", "reason": reason, "hits": [time.time()], "requests": []}))
                for cls in (Session, XhsSession, QuoraSession):
                    s = cls(Path(d), nas_proxy="http://localhost:7899")
                    try:
                        self.assertEqual(s.state["paused"], paused)
                        self.assertEqual(s.today_count(), 1)
                        self.assertFalse(s.browser_alive())
                    finally: await s.close()

    async def test_minimized_window_is_restored_before_fronting_page(self):
        page, cdp, context = AsyncMock(), AsyncMock(), Mock()
        cdp.send.return_value = {"windowId": 123, "bounds": {"windowState": "minimized"}}
        context.new_cdp_session = AsyncMock(return_value=cdp)
        self.s.context, self.s.page = context, page
        try:
            from browser_worker.lifecycle import BrowserLifecycle
            await BrowserLifecycle.activate_page(self.s)
            cdp.send.assert_any_await("Browser.setWindowBounds", {"windowId": 123, "bounds": {"windowState": "normal"}})
            page.bring_to_front.assert_awaited_once()
        finally: self.s.context = self.s.page = None
