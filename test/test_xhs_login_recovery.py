"""小红书失效证据、原报告复核及独立搜索恢复。全部使用本地页面或模拟响应。"""
import asyncio
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from playwright.async_api import async_playwright

from browser_worker.models import CostRequest, ReadRequest, SearchRequest, WorkerError
from browser_worker.xhs_login import LOGIN_STATE, PAGE_LOGIN, PAGE_UNCERTAIN
from browser_worker.xhs_runtime import XhsSession


NOTE = "0123456789abcdef01234567"
READY = dict(ready="complete", logged_in=True, show_login=False, dialog_visible=False, verification=False)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.s = XhsSession(self.root, nas_proxy="http://localhost:7899")
        self.addAsyncCleanup(self.s.close)
        self.s.action_gap = 0
        self.page = self.s.page = AsyncMock()
        self.page.is_closed = Mock(return_value=False)
        self.page.url = "https://www.xiaohongshu.com/explore"
        self.page.evaluate.return_value = READY
        self.s.context = AsyncMock()
        self.s.context.pages = []
        self.s.context.cookies.return_value = [{"name": "web_session", "value": "private-cookie-value"}]
        self.s.browser_alive = Mock(return_value=True)
        self.s.ensure_browser = AsyncMock()
        self.s.perform_read = AsyncMock(return_value={"note": {"note_id": NOTE, "desc": "笔记正文"}, "comments": []})

    def req(self, n=1, **fields):
        return ReadRequest(**{"platform": "xhs", "note_id": NOTE, "wait": True, "for_report": True,
                              "request_id": f"original-report-{n}", **fields})

    def assert_passive(self):
        self.page.reload.assert_not_called()
        self.page.goto.assert_not_called()
        self.s.ensure_browser.assert_not_called()
        self.assertEqual(self.s.today_count(), 0)

    async def test_incomplete_page_recovers_after_one_observation(self):
        self.page.evaluate.side_effect = [{**READY, "ready": "interactive", "logged_in": None}, READY]
        entered, release = asyncio.Event(), asyncio.Event()
        async def wait_load(*args, **kwargs):
            entered.set()
            await release.wait()
        self.page.wait_for_load_state.side_effect = wait_load
        health = asyncio.create_task(self.s.health())
        await entered.wait()
        with self.assertRaises(WorkerError) as blocked:
            await self.s.read(self.req(wait=False, for_report=False))
        self.assertEqual(blocked.exception.kind, "gap")
        self.assertIsNone(self.s.operation_status("read")["ok"])
        release.set()
        self.assertTrue((await health)["logged_in"])
        self.assertFalse(self.s.state["paused"])
        observed = json.loads(self.s.file.read_text())["last_login_recheck"]
        self.assertEqual(observed["initial"]["ready"], "interactive")
        self.assertIsNone(observed["initial"]["logged_in"])
        self.assertEqual(observed["verdict"], "ready")
        self.assertTrue(observed["recheck"]["logged_in"])
        self.assertEqual(self.page.evaluate.await_count, 2)
        self.assert_passive()

    async def test_search_control_timeout_records_the_visible_login_instead_of_ui_fault(self):
        self.page.evaluate.return_value = {**READY, "logged_in": False, "dialog_visible": True, "show_login": True}
        self.s.perform_search = AsyncMock(side_effect=TimeoutError("fixture"))
        req = SearchRequest(platform="xhs", query="原关键词", request_id="original-search-timeout")
        with self.assertRaises(WorkerError) as result:
            await self.s.search(req)
        self.assertEqual(result.exception.kind, "login")
        first = self.s.state["first_fault"]
        self.assertEqual(first["operation"], "search")
        self.assertTrue(first["login_evidence"]["initial"]["dialog_visible"])

    async def test_conflicting_flags_record_first_and_later_visible_login(self):
        self.page.evaluate.return_value = {**READY, "logged_in": False}
        with self.assertRaisesRegex(WorkerError, PAGE_UNCERTAIN):
            await self.s.health("search")
        first = self.s.state["first_fault"]
        initial = copy.deepcopy(first["login_evidence"])
        self.assertEqual(first["at"], initial["initial"]["at"])
        self.assertIsNone(initial["platform_refusal"])
        self.assertTrue(initial["initial"]["session_present"])
        self.assertFalse(initial["initial"]["dialog_visible"])
        self.assertEqual(initial["verdict"], "uncertain")
        self.assertEqual(self.s.operation_status("search")["state"], "awaiting_login_check")
        self.page.evaluate.return_value = {**READY, "logged_in": False, "show_login": True, "dialog_visible": True}
        with self.assertRaisesRegex(WorkerError, PAGE_LOGIN):
            await self.s.read(self.req())
        stored = json.loads(self.s.file.read_text())["first_fault"]
        self.assertEqual(stored["login_evidence"], initial)
        self.assertEqual(stored["latest_login_evidence"]["verdict"], "login")
        self.assertFalse(self.s.operation_status("read")["ok"])
        self.assertNotIn("private-cookie-value", self.s.file.read_text())
        self.s.perform_read.assert_not_awaited()
        self.assert_passive()

    async def test_health_and_ordinary_queries_cannot_probe_a_paused_session(self):
        self.s.pause(PAGE_LOGIN, "login", "search")
        for call in (self.s.health(), self.s.read(self.req(for_report=False)),
                     self.s.read(self.req(wait=False)), self.s.read(self.req(for_report=False, wait=False))):
            with self.assertRaises(WorkerError):
                await call
        self.page.evaluate.assert_not_awaited()
        self.s.perform_read.assert_not_awaited()
        self.assert_passive()

    async def test_verified_read_and_later_search_are_independent(self):
        self.s.pause(PAGE_LOGIN, "login", "search")  # 模拟升级前持久化的故障。
        await self.s.read(self.req())
        self.assert_passive()
        self.s.perform_read.assert_awaited_once_with(self.req(), login_checked=True)
        self.assertEqual(self.s.state["last_fault"]["verified_read"]["note_id"], NOTE)
        self.assertTrue(self.s.operation_status("read")["ok"])
        self.assertEqual(self.s.operation_status("search")["state"], "awaiting_business_search")
        self.assertTrue((await self.s.health())["logged_in"])
        self.assertIsNone(self.s.operation_status("search")["ok"])
        req = dict(platform="xhs", query="原关键词", publish_days=7)
        self.s.perform_search = AsyncMock(side_effect=[
            {"data": [], "filter_applied": True}, {"data": [1], "coverage": "first_page_only"},
            {"data": [1], "filter_applied": False}, {"data": [1], "filter_applied": True}])
        for i in range(4):
            await self.s.search(SearchRequest(request_id=f"original-search-{i}", **req))
            self.assertIs(self.s.operation_status("search")["ok"], True if i == 3 else None)

    async def test_wrong_target_or_empty_placeholder_never_restores_or_replays(self):
        for note in ({"note_id": "f"*24, "desc": "其他笔记"}, {"note_id": NOTE, "desc": " ", "video": {"media": {"stream": {"h264": [{}]}}}}):
            with self.subTest(note=note):
                self.s.state.update(paused=False)
                self.s.state["requests"] = []
                self.s.pause(PAGE_LOGIN, "login", "read")
                self.s.perform_read.reset_mock()
                self.s.perform_read.return_value = {"note": note}
                with self.assertRaisesRegex(WorkerError, "目标笔记"):
                    await self.s.read(self.req())
                self.assertTrue(self.s.state["paused"])
                self.assertIn("report_trial_at", json.loads(self.s.file.read_text())["first_fault"])
                self.assertEqual(self.s.operation_status("read")["state"], "awaiting_read_confirmation")
                with self.assertRaises(WorkerError):
                    await self.s.read(self.req(2))
                self.s.perform_read.assert_awaited_once()

    async def test_two_reports_share_one_recovery_and_each_reads_its_own_note(self):
        self.s.pause(PAGE_LOGIN, "login", "search")
        entered, release = asyncio.Event(), asyncio.Event()
        paused = []
        async def read(req, *, login_checked=False):
            paused.append(self.s.state["paused"])
            entered.set()
            await release.wait()
            return {"note": {"note_id": req.note_id, "image_list": [{"url": "fixture-image"}]}}
        self.s.perform_read.side_effect = read
        first = asyncio.create_task(self.s.read(self.req()))
        await entered.wait()
        second = asyncio.create_task(self.s.read(self.req(2, note_id="f"*24)))
        await asyncio.sleep(0)
        self.assertFalse(self.s.operation_status("read")["ok"])
        self.assertEqual(self.s.perform_read.await_count, 1)
        release.set()
        results = await asyncio.gather(first, second)
        self.assertEqual([entry["note"]["note_id"] for entry in results], [NOTE, "f"*24])
        self.assertEqual(paused, [True, False])
        self.assertEqual(self.page.evaluate.await_count, 1)

    async def test_existing_budget_cooldown_and_window_gates_block_before_trial(self):
        self.s.pause(PAGE_LOGIN, "login", "read")
        self.s.daily_limit = 3
        with self.assertRaises(WorkerError) as error:
            await self.s.read(self.req())
        self.assertEqual(error.exception.kind, "quota")
        self.s.daily_limit = 160
        self.s.state["remote_wait_until"] = time.time() + 60
        with self.assertRaises(WorkerError) as error:
            await self.s.read(self.req())
        self.assertEqual(error.exception.kind, "remote_rate")
        self.s.state.pop("remote_wait_until")
        self.s.browser_alive.return_value = False
        with self.assertRaises(WorkerError):
            await self.s.read(self.req())
        self.page.evaluate.assert_not_awaited()
        self.s.perform_read.assert_not_awaited()
        self.assert_passive()

    async def test_challenge_in_original_window_stops_before_read(self):
        self.s.pause(PAGE_LOGIN, "login", "read")
        self.page.evaluate.return_value = {**READY, "verification": True}
        self.s.visible_verification = AsyncMock(return_value=True)
        with self.assertRaises(WorkerError) as err:
            await self.s.read(self.req())
        self.assertEqual(err.exception.kind, "risk")
        self.assertTrue(self.s.state["first_fault"]["latest_login_evidence"]["initial"]["verification_visible"])
        self.s.perform_read.assert_not_awaited()
        self.assert_passive()
        self.s.visible_verification.return_value = False
        self.page.evaluate.return_value = READY
        await self.s.read(self.req(2))
        self.s.perform_read.assert_awaited_once()

    async def test_platform_refusal_in_flight_is_not_cleared_by_returned_note(self):
        self.s.pause(PAGE_LOGIN, "login", "search")
        async def refused(req, *, login_checked=False):
            response = SimpleNamespace(status=403, headers={}, request=SimpleNamespace(url=self.page.url))
            await self.s.inspect_response(response)
            return {"note": {"note_id": NOTE, "desc": "正文"}}
        self.s.perform_read.side_effect = refused
        with self.assertRaises(WorkerError) as err:
            await self.s.read(self.req())
        self.assertEqual(err.exception.kind, "denied")
        latest = self.s.state["first_fault"]["latest_login_evidence"]
        self.assertEqual(latest["platform_refusal"], {"http_status": 403})
        self.assertTrue(latest["at_refusal"]["logged_in"])
        with self.assertRaises(WorkerError):
            await self.s.read(self.req(2))
        self.s.perform_read.assert_awaited_once()

    async def test_new_refusal_has_both_platform_and_page_evidence(self):
        req = SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v1/feed", post_data="{}")
        resp = SimpleNamespace(status=200, headers={}, request=req, body=AsyncMock(return_value=b'{"success":false,"code":-100}'))
        await self.s.inspect_response(resp)
        first = self.s.state["first_fault"]["login_evidence"]
        self.assertEqual(first["platform_refusal"], {"http_status": 200, "api_code": -100})
        self.assertEqual(first["at_refusal"]["ready"], "complete")
        with self.assertRaises(WorkerError):
            await self.s.read(self.req())
        self.s.perform_read.assert_not_awaited()

    async def test_previous_401_requires_a_visible_login_transition_before_trial(self):
        response = SimpleNamespace(status=401, headers={}, request=SimpleNamespace(url=self.page.url))
        self.page.evaluate.return_value = {**READY, "logged_in": False, "dialog_visible": True}
        await self.s.inspect_response(response)
        self.page.evaluate.return_value = READY
        await self.s.read(self.req())
        self.s.perform_read.assert_awaited_once()
        self.assertFalse(self.s.state["paused"])

    async def test_logout_observed_after_refusal_can_confirm_a_later_login(self):
        response = SimpleNamespace(status=401, headers={}, request=SimpleNamespace(url=self.page.url))
        await self.s.inspect_response(response)
        initial = copy.deepcopy(self.s.state["first_fault"]["login_evidence"])
        self.page.evaluate.return_value = {**READY, "logged_in": False, "dialog_visible": True}
        with self.assertRaisesRegex(WorkerError, PAGE_LOGIN):
            await self.s.read(self.req(1))
        self.page.evaluate.return_value = READY
        await self.s.read(self.req(2))
        self.s.perform_read.assert_awaited_once()
        self.assertEqual(self.s.state["last_fault"]["login_evidence"], initial)

    async def test_trial_that_gets_a_new_login_prompt_waits_for_relogin(self):
        self.s.pause(PAGE_LOGIN, "login", "read")
        async def prompt(req, *, login_checked=False):
            self.page.evaluate.return_value = {**READY, "logged_in": False, "dialog_visible": True}
            await self.s.login_state()
        self.s.perform_read.side_effect = prompt
        with self.assertRaisesRegex(WorkerError, PAGE_LOGIN):
            await self.s.read(self.req(1))
        first = self.s.state["first_fault"]
        self.assertEqual(first["auth_blocked_trial"]["kind"], "login")
        with self.assertRaisesRegex(WorkerError, PAGE_LOGIN):
            await self.s.read(self.req(2))
        self.s.perform_read.assert_awaited_once()
        self.page.evaluate.return_value = READY
        self.s.perform_read.side_effect = None
        await self.s.read(self.req(3))
        self.assertFalse(self.s.state["paused"])
        self.assertEqual(self.s.perform_read.await_count, 2)

    async def test_hidden_verification_flag_remains_unknown_after_one_recheck(self):
        self.page.evaluate.return_value = {**READY, "verification": True}
        with self.assertRaisesRegex(WorkerError, PAGE_UNCERTAIN):
            await self.s.health()
        first = self.s.state["first_fault"]["login_evidence"]
        self.assertTrue(first["recheck"]["verification"])
        self.assertFalse(first["recheck"]["verification_visible"])
        self.assertIsNone(self.s.operation_status("read")["ok"])
        self.assert_passive()

    async def test_persisted_trial_is_not_replayed_after_restart(self):
        self.s.pause(PAGE_LOGIN, "login", "read")
        self.s.perform_read.return_value = {"note": {"note_id": NOTE}}
        with self.assertRaises(WorkerError):
            await self.s.read(self.req())
        # 模拟进程已派发、只将暂停与试读回执保存在磁盘的现场。
        await self.s.close()
        reopened = XhsSession(self.root, nas_proxy="http://localhost:7899")
        self.addAsyncCleanup(reopened.close)
        reopened.browser_alive = Mock(return_value=True)
        reopened.login_state, reopened.perform_read = AsyncMock(), AsyncMock()
        with self.assertRaises(WorkerError):
            await reopened.read(self.req(2))
        reopened.perform_read.assert_not_awaited()
        reopened.login_state.assert_not_awaited()

    async def test_manual_hold_and_replaced_window_never_unlock(self):
        self.s.pause(PAGE_LOGIN, "login", "read", source="manual")
        with self.assertRaises(WorkerError):
            await self.s.read(self.req())
        self.page.evaluate.assert_not_called()
        self.s.state["paused"] = False
        self.s.pause(PAGE_LOGIN, "login", "read")
        async def replace_window(script):
            self.s.page = AsyncMock()
            return READY
        self.page.evaluate.side_effect = replace_window
        with self.assertRaises(WorkerError):
            await self.s.read(self.req())
        self.s.perform_read.assert_not_awaited()
        self.assert_passive()

    async def test_short_url_only_authorizes_original_redirect_after_observing_page(self):
        self.s.pause(PAGE_LOGIN, "login", "read")
        req = CostRequest(platform="xhs", category="redirect", operation="read", request_id="short-report-1")
        with self.assertRaises(WorkerError):
            await self.s.consume_http(req)
        report = req.model_copy(update={"for_report": True})
        self.assertTrue((await self.s.consume_http(report))["accepted"])
        self.assertTrue(self.s.state["paused"])
        with self.assertRaises(WorkerError):
            await self.s.consume_http(report.model_copy(update={"request_id": "short-report-2"}))
        self.s.perform_read.assert_not_awaited()
        await self.s.read(self.req())
        self.s.perform_read.assert_awaited_once()

    async def test_original_report_reads_rendered_note_with_one_real_browser_navigation(self):
        expected = "https://www.xiaohongshu.com/explore/" + NOTE
        urls = []
        async def local_page(route):
            url = route.request.url
            state = {"user": {"loggedIn": True}, "login": {"showLogin": False}}
            if url == expected:
                state["note"] = {"noteDetailMap": {NOTE: {"note": {
                    "noteId": NOTE, "time": 1790000000000, "type": "normal", "desc": "离线笔记"},
                    "comments": {"firstRequestFinish": True, "list": []}}}}
            elif url != self.page.url:
                await route.abort()
                return
            urls.append(url)
            await route.fulfill(content_type="text/html", body="<script>window.__INITIAL_STATE__=" + json.dumps(state) + "</script>")
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                ctx = await browser.new_context(service_workers="block")
                await ctx.route("**/*", local_page)
                await ctx.add_cookies([{"name": "web_session", "value": "offline", "url": self.s.cookie_origin}])
                self.s.context, self.s.page = ctx, await ctx.new_page()
                await self.s.page.goto(self.page.url)
                urls.clear()
                ctx.on("request", self.s.request_seen)
                ctx.on("response", self.s.response_seen)
                del self.s.perform_read  # 使用完整的网页导航、笔记解析和响应检查。
                self.s.pause(PAGE_LOGIN, "login", "search")
                result = await self.s.read(self.req())
                self.assertEqual(result["note"]["desc"], "离线笔记")
                self.assertEqual(urls, [expected])
                self.assertEqual(self.s.today_count(), 1)
                self.assertIsNone(self.s.operation_status("search")["ok"])
                self.s.ensure_browser.assert_not_awaited()
            finally:
                await browser.close()


class LoginDOMTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_rendered_flags_visible_modal_and_missing_state(self):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.set_content('<main>扫码登录帮助</main><div hidden class="login-modal">登录</div>'
                                       '<div role="dialog" style="opacity:0">手机号登录</div>')
                first = await page.evaluate(LOGIN_STATE)
                self.assertEqual(first["ready"], "complete")
                self.assertIsNone(first["logged_in"])
                self.assertFalse(first["dialog_visible"])
                await page.evaluate("window.__INITIAL_STATE__={user:{loggedIn:{__v_isRef:true,value:false}},login:{showLogin:true}}")
                await page.locator('[role=dialog]').evaluate("el=>el.style.opacity='1'")
                visible = await page.evaluate(LOGIN_STATE)
                self.assertTrue(visible["show_login"])
                self.assertTrue(visible["dialog_visible"])
                self.assertFalse(visible["logged_in"])
            finally:
                await browser.close()
