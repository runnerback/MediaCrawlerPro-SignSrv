"""详情故障退避、一次恢复、历史保留及平台风险保护；不访问平台。"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from browser_worker.models import ReadRequest, SearchRequest, WorkerError
from browser_worker.xhs_runtime import XhsSession

NOTE = "0123456789abcdef01234567"


class XhsReadRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = XhsSession(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.s.state["paused"] = False
        self.s.ensure_browser = AsyncMock()
        self.s.browser_alive = lambda: True
        self.s.action_gap = 0
        self.s.login_state = AsyncMock(return_value={"logged_in": True})
        self.s.visible_verification = AsyncMock(return_value=False)
        self.s.page_diagnostic = AsyncMock()

    async def asyncTearDown(self):
        await self.s.close()
        self.tmp.cleanup()

    def req(self, suffix="01"):
        return ReadRequest(platform="xhs", request_id="offline-read-" + suffix, note_id=NOTE)

    async def fail_read(self):
        self.s.phase("navigate_note")
        self.s.state["diagnostic"]["documents"] = [{"host": "www.xiaohongshu.com", "status": 200}]
        raise WorkerError("network", "详情加载超时")

    async def test_timeout_blocks_then_one_new_task_restores_with_history(self):
        with self.assertRaises(WorkerError) as error:
            await self.s.run_action(self.req(), self.fail_read, reserve=4, operation="read")
        fault = self.s.state["operations"]["read"]
        self.assertEqual(error.exception.fault["recovery"], "next_task")
        self.assertAlmostEqual(fault["retry_at"] - time.time(), 60, delta=2)
        success = AsyncMock(return_value={"note": {"note_id": NOTE}})
        with self.assertRaises(WorkerError) as blocked:
            await self.s.run_action(self.req("02"), success, reserve=4, operation="read")
        self.assertTrue(blocked.exception.blocked)
        success.assert_not_awaited()
        self.s.state["diagnostic"] = {"phase": "another_search"}
        self.assertEqual(fault["diagnostic"]["phase"], "navigate_note")
        fault["retry_at"] = time.time() - 1
        self.assertEqual(self.s.operation_status("read")["state"], "probe_pending")
        self.assertFalse(self.s.operation_status("read")["ok"])
        await self.s.run_action(self.req("02"), success, reserve=4, operation="read")
        success.assert_awaited_once()
        self.assertTrue(self.s.operation_status("read")["ok"])
        self.assertEqual(len(self.s.state["read_recovery_history"]), 1)
        with self.assertRaises(WorkerError):
            await self.s.run_action(self.req("02"), success, reserve=4, operation="read")
        success.assert_awaited_once()

    async def test_third_failure_stops_probes_across_restart_preserves_first(self):
        for i, delay in enumerate([60, 180, None]):
            if i:
                self.s.state["operations"]["read"]["retry_at"] = time.time() - 1
            with self.assertRaises(WorkerError):
                await self.s.run_action(self.req(str(i)), self.fail_read, reserve=4, operation="read")
            fault = self.s.state["operations"]["read"]
            if delay is not None:
                self.assertAlmostEqual(fault["retry_at"] - time.time(), delay, delta=2)
            else:
                self.assertEqual(fault["recovery"], "operator_review")
                self.assertNotIn("retry_at", fault)
            self.assertEqual(fault["failures"], i + 1)
            self.assertEqual(fault["first_fault"]["error"], "详情加载超时")

        await self.s.close()
        self.s = XhsSession(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        with self.assertRaises(WorkerError) as error:
            self.s.check_paused(operation="read")
        self.assertTrue(error.exception.blocked)
        self.s.check_paused(operation="search")

    async def test_login_risk_parse_and_budget_never_bypassed(self):
        self.s.pause("临时超时", "network", operation="read")
        self.s.state["operations"]["read"]["retry_at"] = time.time() - 1
        for kind in ["login", "risk", "denied", "session"]:
            self.s.pause("需要确认", kind)
            with self.assertRaises(WorkerError) as e:
                self.s.check_paused(operation="read")
            self.assertEqual(e.exception.kind, kind)
            self.assertEqual(self.s.operation_status("read")["scope"], "session")
        self.s.state["paused"] = False
        self.s.daily_limit = 0
        action = AsyncMock()
        with self.assertRaises(WorkerError) as e:
            await self.s.run_action(self.req(), action, reserve=4, operation="read")
        self.assertEqual(e.exception.kind, "quota")
        action.assert_not_awaited()
        self.s.pause("结构改变", "parse", operation="read")
        with self.assertRaises(WorkerError) as e:
            self.s.check_paused(operation="read")
        self.assertEqual(e.exception.kind, "parse")

    async def test_new_background_risk_after_content_never_marks_recovered(self):
        self.s.pause("临时超时", "network", operation="read")
        self.s.state["operations"]["read"]["retry_at"] = 0
        async def action():
            self.s.pause("平台验证", "risk", operation="read")
            return {"note": {"note_id": NOTE}}
        with self.assertRaises(WorkerError):
            await self.s.run_action(self.req(), action, reserve=4, operation="read")
        self.assertTrue(self.s.state["paused"])
        self.assertNotIn("read_recovery_history", self.s.state)

    async def test_concurrent_probe_is_rejected_and_no_periodic_requests(self):
        self.s.pause("临时超时", "network", operation="read")
        self.s.state["operations"]["read"]["retry_at"] = 0
        started, finish = asyncio.Event(), asyncio.Event()
        async def action():
            started.set()
            await finish.wait()
            return {"note": {"note_id": NOTE}}
        task = asyncio.create_task(self.s.run_action(self.req(), action, reserve=4, operation="read"))
        await started.wait()
        other = AsyncMock()
        with self.assertRaises(WorkerError) as e:
            await self.s.run_action(self.req("02"), other, reserve=4, operation="read")
        self.assertEqual(e.exception.kind, "gap")
        other.assert_not_awaited()
        finish.set()
        await task

    async def test_direct_navigation_never_clicks_search_card_and_keeps_token(self):
        self.s.page = AsyncMock()
        self.s.page.is_closed = Mock(return_value=False)
        self.s.page.goto.return_value = SimpleNamespace(status=200)
        self.s.page.evaluate.return_value = {"note": {"noteId": NOTE, "type": "normal", "title": "合成",
            "desc": "正文", "time": 1795050000000, "user": {}, "imageList": []}, "comments": []}
        self.s.settle_responses = AsyncMock()
        req = self.req()
        req.xsec_token = "synthetic+/="
        result = await self.s.perform_read(req)
        self.assertEqual(result["note"]["note_id"], NOTE)
        self.s.page.locator.assert_not_called()
        self.s.page.goto.assert_awaited_once()
        self.assertIn("xsec_token=synthetic%2B%2F%3D", self.s.page.goto.call_args.args[0])

    async def test_known_legacy_timeout_migrates_without_losing_usage(self):
        await self.s.close()
        path = Path(self.tmp.name) / "state.json"
        state = json.loads(path.read_text())
        state["hits"] = [time.time()]
        state["operations"] = {"read": {"paused": True, "kind": "network", "at": time.time() - 900,
            "error": "专用浏览器操作失败（open_note，TimeoutError），请检查页面控件或遮挡"}}
        path.write_text(json.dumps(state))
        self.s = XhsSession(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.s.check_paused(operation="read")
        self.assertEqual(len(self.s.state["hits"]), 1)
        self.assertEqual(self.s.operation_status("read")["state"], "probe_pending")
        original = self.s.state["operations"]["read"]
        await self.s.close()
        self.s = XhsSession(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.assertEqual(original, self.s.state["operations"]["read"])

    async def test_navigation_timeout_never_hides_visible_or_background_verification(self):
        self.s.page = AsyncMock()
        self.s.page.is_closed = Mock(return_value=False)
        self.s.page.goto.side_effect = PlaywrightTimeoutError("secret-url")
        self.s.login_state = AsyncMock(side_effect=[{"logged_in": True}, WorkerError("risk", "可见验证")])
        with self.assertRaises(WorkerError) as e:
            await self.s.perform_read(self.req())
        self.assertEqual(e.exception.kind, "risk")
        self.s.login_state = AsyncMock(return_value={"logged_in": True})
        self.s.budget_error = WorkerError("risk", "后台验证")
        with self.assertRaises(WorkerError) as e:
            await self.s.perform_read(self.req())
        self.assertEqual(e.exception.message, "后台验证")

    async def test_filter_outage_survives_plain_search_until_filtered_business_result(self):
        self.s.phase("open_filter")
        self.s.pause("筛选超时（open_filter）", "ui", operation="search")
        fault = self.s.state["operations"]["search"]
        fault["retry_at"] = time.time() - 1
        def request(suffix, days):
            return SearchRequest(platform="xhs", request_id="offline-filter-" + suffix, query="offline", publish_days=days)
        page = {"status_code": 0, "data": [{"id": NOTE}]}
        for suffix, days, result in (("plain", 0, page), ("partial", 7, {**page, "coverage": "first_page_only"})):
            await self.s.run_action(request(suffix, days), AsyncMock(return_value=result), reserve=0)
            self.assertEqual(self.s.operation_status("search")["required_evidence"], "filtered_search")
            self.assertEqual(fault["failures"], 1)
        await self.s.run_action(request("full", 7), AsyncMock(return_value={**page, "filter_applied": True}), reserve=0)
        self.assertTrue(self.s.operation_status("search")["ok"])
        self.assertEqual(len(self.s.state["search_recovery_history"]), 1)

    async def test_partial_search_reuses_single_first_page_and_checks_session(self):
        self.s.page = AsyncMock()
        self.s.page.url = "https://www.xiaohongshu.com/explore"
        field = AsyncMock()
        self.s.page.locator = Mock(return_value=field)
        self.s.settle_responses = AsyncMock()
        self.s.filter_trigger = Mock(return_value=SimpleNamespace(hover=AsyncMock(side_effect=PlaywrightTimeoutError("filter"))))
        self.s.capture = AsyncMock(return_value={"status_code": 0, "data": [{"id": "fixture"}]})
        req = SearchRequest(platform="xhs", request_id="offline-search", query="offline", publish_days=7, allow_partial=True)
        out = await self.s.perform_search(req)
        self.assertEqual(out["coverage"], "first_page_only")
        self.assertFalse(out["filter_applied"])
        self.s.capture.assert_awaited_once()
        self.assertEqual(self.s.state["operations"]["search"]["recovery"], "next_task")
        self.s.check_paused(operation="read")
        self.s.settle_responses = AsyncMock(side_effect=lambda: self.s.pause("平台要求验证", "risk"))
        with self.assertRaises(WorkerError) as e:
            await self.s.perform_search(req)
        self.assertEqual(e.exception.kind, "risk")

    async def test_budget_evidence_has_window_and_daily_deadlines(self):
        self.s.window_limit = 3
        now = time.time()
        self.s.state["hits"] = [now-400, now-100, now-50]
        with self.assertRaises(WorkerError) as blocked:
            self.s.check_budget(2)
        self.assertAlmostEqual(blocked.exception.fault["retry_at"], now + 500, delta=1)
        self.s.daily_limit = 1
        with self.assertRaises(WorkerError) as daily:
            self.s.check_budget(2)
        self.assertEqual(daily.exception.kind, "quota")
        self.assertTrue(now <= daily.exception.fault["retry_at"] <= now + 86400)

    async def test_local_memory_pressure_never_dispatches_or_consumes_budget(self):
        from unittest.mock import patch
        action = AsyncMock()
        with patch("browser_worker.runtime.check_memory", side_effect=WorkerError("local_resource", "内存不足")):
            with self.assertRaises(WorkerError) as e:
                await self.s.run_action(self.req(), action, reserve=4, operation="read")
        self.assertEqual(e.exception.kind, "local_resource")
        action.assert_not_awaited()
        self.assertEqual(self.s.state["requests"], [])
