"""首次故障、暂停传播及单次恢复验收；不访问平台。"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from email.utils import formatdate
from types import SimpleNamespace
from urllib.parse import urlencode
from unittest.mock import AsyncMock, patch
from tornado.testing import AsyncHTTPTestCase

from browser_worker.__main__ import application
from browser_worker.models import CostRequest, DyDiagnoseRequest, FaultRequest, SearchRequest, WorkerError
from browser_worker.runtime import Session


class DyRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Session(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.s.pause("抖音搜索要求人工验证", "risk", operation="search")
        self.s.state["first_fault"]["at"] -= 2
        self.s.state["fault_changed_at"] = self.s.state["first_fault"]["at"]
        self.s.save()
        self.s.browser_alive = lambda: True
        self.s.activate_page = AsyncMock()
        self.s.login_state = AsyncMock(return_value={"logged_in": True})
        self.s.action_gap = 0
        self.req = DyDiagnoseRequest(confirmed=True, query="测试", request_id="single-dy-diagnostic", restore_on_success=True)

    async def asyncTearDown(self):
        await self.s.close()
        self.tmp.cleanup()

    def manual_response(self, days=7):
        fault_at = self.s.state["first_fault"]["at"]
        clicked = fault_at * 1000 + 5
        self.s.page = SimpleNamespace(url="https://www.douyin.com/search/test", main_frame=object(),
                                      evaluate=AsyncMock(return_value=clicked))
        url = "https://www.douyin.com/aweme/v1/web/general/search/stream/?" + urlencode(
            {"keyword": "test", "filter_selected": json.dumps({"publish_time": days})})
        return SimpleNamespace(url=url, status=200, from_service_worker=False, headers={"date": formatdate(fault_at + 1, usegmt=True), "cache-control": "no-store"},
            request=SimpleNamespace(frame=self.s.page.main_frame, url=url, timing={"startTime": clicked + 2}),
            body=AsyncMock(return_value=b'{"status_code":0,"data":[{"aweme_info":{"aweme_id":"1"}}]}'))

    async def test_manual_result_needs_fresh_server_response_and_filter_click(self):
        response = self.manual_response()
        fault = self.s.state["first_fault"]
        generation = self.s.state["fault_generation"]
        for value in [0, fault["at"] * 1000 - 1]:
            self.s.page.evaluate.return_value = value
            await self.s.observe_manual_result(response, generation, fault["at"])
            self.assertTrue(self.s.state["paused"])
        response = self.manual_response()
        response.headers["age"] = "100"
        await self.s.observe_manual_result(response, generation, fault["at"])
        self.assertTrue(self.s.state["paused"])
        response.headers.pop("age")
        await self.s.observe_manual_result(response, generation, fault["at"])
        self.assertFalse(self.s.state["paused"])
        self.assertEqual(self.s.state["dy_diagnosis"]["source"], "manual_search")
        self.assertEqual(self.s.state["last_fault"], fault)

    async def test_manual_proof_write_failure_preserves_original_guard(self):
        response = self.manual_response()
        fault = self.s.state["first_fault"]
        with patch.object(self.s, "save", side_effect=OSError("offline")), self.assertLogs(level="ERROR"):
            await self.s.observe_manual_result(response, self.s.state["fault_generation"], fault["at"])
        self.assertTrue(self.s.state["paused"])
        self.assertEqual(self.s.state["first_fault"], fault)

    async def test_manual_empty_challenge_stale_or_other_channel_cannot_restore(self):
        response = self.manual_response()
        fault = self.s.state["first_fault"]
        generation = self.s.state["fault_generation"]
        for payload in [b'{"status_code":0,"data":[]}', b'{"search_nil_info":{"search_nil_type":"verify_check"}}']:
            response.body.return_value = payload
            await self.s.observe_manual_result(response, generation, fault["at"])
            self.assertTrue(self.s.state["paused"])
        response = self.manual_response()
        for source, gen in [("http", generation), ("browser", generation - 1)]:
            fault["source"] = source
            await self.s.observe_manual_result(response, gen, fault["at"])
            self.assertTrue(self.s.state["paused"])
        self.s.login_state.side_effect = WorkerError("risk", "有可见验证")
        await self.s.observe_manual_result(response, generation, fault["at"])
        self.assertTrue(self.s.state["paused"])

    async def test_old_pause_cannot_be_relabelled_as_http_fault(self):
        original = dict(self.s.state['first_fault'])
        with self.assertRaises(WorkerError) as e:
            await self.s.consume_http(CostRequest(request_id="blocked-http-req", operation="read"))
        self.assertTrue(e.exception.blocked)
        self.assertEqual(e.exception.fault, original)
        await self.s.external_fault(FaultRequest(operation="read", kind="risk"))
        self.assertEqual(self.s.state['first_fault'], original)
        self.assertEqual(self.s.state['reason'], original['error'])
        self.assertEqual(original['source'], 'browser')
        self.assertEqual(original['operation'], 'search')
        self.assertEqual(self.s.today_count(), 0)
        await self.s.close()
        self.s = Session(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.assertEqual(self.s.state['first_fault'], original)

    async def test_actual_http_fault_records_http_source(self):
        self.s.state['paused'] = False
        await self.s.external_fault(FaultRequest(operation="read", kind="risk"))
        self.assertEqual(self.s.state['first_fault']['source'], 'http')
        self.assertEqual(self.s.state['first_fault']['operation'], 'read')

    async def test_success_restores_only_after_response_and_login_checks(self):
        async def search(req):
            self.assertTrue(self.s.state['paused'])
            self.assertTrue(self.s.busy)
            with self.assertRaises(WorkerError): self.s.check_paused()
            return {'status_code': 0, 'data': [{'id': '1'}]}
        self.s.perform_search = AsyncMock(side_effect=search)
        with patch('browser_worker.douyin_recovery.asyncio.sleep', AsyncMock()):
            result = await self.s.diagnose(self.req)
        self.assertTrue(result['restored'])
        self.assertFalse(self.s.state['paused'])
        self.assertEqual(self.s.state['last_fault']['source'], 'browser')
        self.assertEqual(self.s.login_state.await_count, 2)
        self.s.perform_search.assert_awaited_once()

    async def test_verify_empty_and_disconnect_never_restore_or_repeat(self):
        for effect in [WorkerError('risk', '仍需验证'), {'status_code': 0, 'data': []}, ConnectionError('secret url')]:
            self.s.pause("抖音搜索要求人工验证", "risk", operation="search")
            self.s.state['requests'] = []
            self.s.perform_search = AsyncMock(**({'return_value': effect} if isinstance(effect, dict) else {'side_effect': effect}))
            with patch('browser_worker.douyin_recovery.asyncio.sleep', AsyncMock()):
                with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
            self.assertTrue(self.s.state['paused'])
            self.assertFalse(self.s.busy)
            self.assertFalse(self.s.state['dy_diagnosis']['restored'])
            self.assertNotIn('secret', str(self.s.state['dy_diagnosis']))
            with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
            self.s.perform_search.assert_awaited_once()

    async def test_default_diagnosis_restores_but_explicit_probe_only_cannot_be_replayed(self):
        self.s.perform_search = AsyncMock(return_value={"status_code": 0, "data": [{"id": "1"}]})
        self.s.state["operations"]["read"] = {"paused": True, "kind": "ui", "at": time.time()}
        probe = self.req.model_copy(update={"restore_on_success": False})
        with patch("browser_worker.douyin_recovery.asyncio.sleep", AsyncMock()):
            check = await self.s.diagnose(probe)
            self.assertFalse(check["restored"])
            self.assertTrue(self.s.state["paused"])
            with self.assertRaises(WorkerError):
                await self.s.diagnose(self.req)
            default = DyDiagnoseRequest(confirmed=True, query="测试", request_id="new-diagnosis")
            proof = await self.s.diagnose(default)
        self.assertTrue(proof["restored"])
        self.assertEqual((proof["operation"], proof["channel"], proof["fault_at"]),
                         ("search", "browser", self.s.state["last_fault"]["at"]))
        self.assertTrue(self.s.state["operations"]["read"]["paused"])
        self.assertEqual(self.s.perform_search.await_count, 2)

    async def test_cached_response_and_request_before_this_diagnosis_are_not_evidence(self):
        response = self.manual_response()
        start = response.request.timing["startTime"] / 1000
        self.assertFalse(await self.s._fresh_response(response, start+1))
        response.from_service_worker = True
        self.assertFalse(await self.s._fresh_response(response, start-1))
        response.from_service_worker = False
        response.headers["date"] = formatdate(start-30, usegmt=True)
        self.assertFalse(await self.s._fresh_response(response, start-1))
        response.headers.update(date=formatdate(start, usegmt=True), **{"cache-control": "max-age=30"})
        response.finished = AsyncMock()
        response.request.frame = SimpleNamespace(evaluate=AsyncMock(return_value=False))
        self.assertFalse(await self.s._fresh_response(response, start-1))
        response.request.frame.evaluate.return_value = True
        self.assertTrue(await self.s._fresh_response(response, start-1))

    async def test_business_search_reuses_current_result_only_after_fresh_original_page_signal(self):
        req = SearchRequest(query="业务词", publish_days=7, request_id="business-query", limit=1)
        self.s.perform_search = AsyncMock(return_value={"status_code": 0, "data": [{"id": "a"}, {"id": "b"}]})
        with self.assertRaises(WorkerError):
            await self.s.search(req)
        self.s.perform_search.assert_not_awaited()
        response = self.manual_response(days=0)
        fault = self.s.state["first_fault"]
        with patch("time.time", return_value=fault["at"]+1):
            await self.s.observe_manual_result(response, self.s.state["fault_generation"], fault["at"])
            self.assertTrue(self.s.state["paused"])
            with patch("browser_worker.douyin_recovery.asyncio.sleep", AsyncMock()):
                result = await self.s.search(req)
        self.assertEqual(result["data"], [{"id": "a"}])
        self.s.perform_search.assert_awaited_once()
        proof = self.s.state["dy_diagnosis"]
        self.assertEqual((proof["source"], proof["request_id"]), ("business_search", req.request_id))
        self.assertFalse(self.s.state["paused"])
        self.assertIsNone(self.s.dy_search_hint)

    async def test_other_fault_manual_hold_and_new_refusal_keep_pause(self):
        self.s.perform_search = AsyncMock()
        self.s.state["first_fault"]["source"] = "http"
        with self.assertRaises(WorkerError):
            await self.s.diagnose(self.req)
        self.s.state["first_fault"]["source"] = "browser"
        self.s.pause("人工对照结束，保持暂停", "session")
        with self.assertRaises(WorkerError):
            await self.s.diagnose(self.req)
        self.s.perform_search.assert_not_awaited()
        self.s.pause("抖音搜索要求人工验证", "risk", operation="search")
        response = self.manual_response(days=0)
        response.status = 429
        response.headers["retry-after"] = "120"
        self.s.dy_search_hint = (self.s.state["fault_generation"], time.time(), self.s.page)
        self.s.response_seen(response)
        self.assertIsNone(self.s.dy_search_hint)
        self.assertGreater(self.s.state["remote_wait_until"], time.time())
        self.assertTrue(self.s.state["paused"])

    async def test_manual_hold_survives_a_new_verification_and_restart(self):
        self.s.pause("人工对照结束，保持暂停，等待确认下一步", source="manual")
        self.s.pause("抖音搜索要求人工验证", "risk", operation="search")
        await self.s.close()
        self.s = Session(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.s.perform_search = AsyncMock()
        with self.assertRaises(WorkerError):
            await self.s.diagnose(self.req)
        self.s.perform_search.assert_not_awaited()

    async def test_budget_busy_and_unconfirmed_do_not_send_search(self):
        self.s.perform_search = AsyncMock()
        self.s.busy = True
        with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.s.busy = False
        self.s.daily_limit = 0
        with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.s.perform_search.assert_not_awaited()
        with self.assertRaises(ValueError): DyDiagnoseRequest(confirmed=False, query='测试', request_id='unconfirmed')

    async def test_new_fault_after_valid_response_keeps_pause(self):
        async def search(req):
            self.s.pause('新的验证响应', 'risk', operation='search')
            return {'status_code': 0, 'data': [{'id': '1'}]}
        self.s.perform_search = AsyncMock(side_effect=search)
        with patch('browser_worker.douyin_recovery.asyncio.sleep', AsyncMock()):
            with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.assertTrue(self.s.state['paused'])
        self.assertEqual(self.s.state['first_fault']['error'], '抖音搜索要求人工验证')

    async def test_cancel_keeps_pause_and_consumes_request_id(self):
        self.s.perform_search = AsyncMock(side_effect=asyncio.CancelledError())
        self.s.close_browser = AsyncMock()
        with self.assertRaises(asyncio.CancelledError): await self.s.diagnose(self.req)
        self.assertTrue(self.s.state['paused'])
        self.assertFalse(self.s.busy)
        self.assertEqual(self.s.state['dy_diagnosis']['status'], 'cancelled')
        self.s.close_browser.assert_awaited_once()


class DyRecoveryApiTests(AsyncHTTPTestCase):
    def get_app(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session = Session(Path(self.tmp.name), nas_proxy='http://localhost:7899')
        self.session.pause('首次浏览器验证', 'risk', operation='search')
        return application(self.session, 't'*32)

    def tearDown(self):
        self.session.lockfile.close()
        self.tmp.cleanup()
        super().tearDown()

    def test_http_block_payload_retains_origin(self):
        response = self.fetch('/browser/v1/cost/consume', method='POST',
            headers={'Authorization': 'Bearer '+'t'*32},
            body=json.dumps({'platform': 'dy', 'request_id': 'blocked-through-api', 'operation': 'read'}))
        data = json.loads(response.body)
        self.assertTrue(data['blocked'])
        self.assertEqual(data['fault']['source'], 'browser')
        self.assertEqual(data['fault']['operation'], 'search')

    def test_diagnosis_requires_auth_and_confirmation(self):
        self.session.diagnose = AsyncMock()
        body = json.dumps({'platform': 'dy', 'request_id': 'diagnostic-route', 'query': '测试'})
        self.assertEqual(self.fetch('/browser/v1/session/diagnose', method='POST', body=body).code, 401)
        self.assertEqual(self.fetch('/browser/v1/session/diagnose', method='POST', body=body,
            headers={'Authorization': 'Bearer '+'t'*32}).code, 400)
        self.session.diagnose.assert_not_awaited()
