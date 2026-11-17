"""离线测试：无真实 cookie、无平台请求、状态只写 TemporaryDirectory。"""
import asyncio
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

from tornado.testing import AsyncHTTPTestCase, gen_test

from browser_worker.__main__ import application
from browser_worker.douyin import any_search_params, decode_frames, matches, parse_response
from browser_worker.models import SearchRequest, WorkerError, validate_nas_proxy
from browser_worker.runtime import Session


def framed(*frames):
    parts = []
    for f in frames:
        data = json.dumps(f, ensure_ascii=False).encode()
        parts.append(f"{len(data):x}\n".encode() + data + b"\n")
    return b"".join(parts) + b"0\n\n"


def row(ident="1"):
    return {"aweme_info": {"aweme_id": ident, "desc": "中文标题", "create_time": 123,
                           "author": {"nickname": "测试", "secret": "not-returned"}}}


class ParserTests(unittest.TestCase):
    def test_crlf_chunked_verify_check_is_risk_not_parse(self):
        data = json.dumps({"status_code": 0, "data": [], "result_status": 5,
            "search_nil_info": {"search_nil_type": "verify_check"}}, ensure_ascii=False).encode()
        raw = f"{len(data):x}\r\n".encode() + data + b"\r\n0\r\n\r\n"
        with self.assertRaises(WorkerError) as e:
            parse_response(raw, 20)
        self.assertEqual(e.exception.kind, "risk")

    def test_browser_decoded_concatenated_json(self):
        frames = [{"status_code": 0, "data": [row()], "result_status": 2}, {"ack": -1},
                  {"status_code": 0, "data": [row("2")], "result_status": 4}]
        raw = "".join(json.dumps(f, ensure_ascii=False) for f in frames).encode()
        self.assertEqual(len(parse_response(raw, 20)["data"]), 2)
        with self.assertRaises(WorkerError):
            parse_response(raw[:-2], 20)

    def test_stream_merge_and_redact(self):
        raw = framed({"status_code": 0, "data": [row()], "result_status": 2}, {"ack": -1},
                     {"status_code": 0, "data": [row(), row("2")], "result_status": 4, "has_more": 1})
        out = parse_response(raw, 20)
        self.assertEqual(len(out["data"]), 2)
        self.assertTrue(out["has_more"])
        self.assertNotIn("secret", str(out))

    def test_plain_json_and_limit(self):
        out = parse_response(json.dumps({"status_code": 0, "data": [row(), row("2")]}).encode(), 1)
        self.assertEqual(len(out["data"]), 1)

    def test_late_risk_discards_partial_success(self):
        with self.assertRaises(WorkerError) as e:
            parse_response(framed({"status_code": 0, "data": [row()]},
                           {"status_code": 0, "search_nil_info": {"search_nil_type": "verify_check"}}), 20)
        self.assertEqual(e.exception.kind, "risk")

    def test_login(self):
        with self.assertRaises(WorkerError) as e:
            parse_response(b'{"status_code":8}', 20)
        self.assertEqual(e.exception.kind, "login")

    def test_reject_truncated_and_incomplete(self):
        for raw in [b'10\n{}\n0\n', framed({"data": [], "result_status": 2}), b'<html>login</html>',
                    framed({"ack": 0}), b'{"data":[],"ops":["delete"]}']:
            with self.subTest(raw=raw), self.assertRaises(WorkerError):
                parse_response(raw, 20)

    def test_empty_is_valid(self):
        self.assertEqual(parse_response(b'{"status_code":0,"data":[]}', 20)["data"], [])

    def test_other_web_search_also_counted(self):
        self.assertIsNotNone(any_search_params("https://www.douyin.com/aweme/v1/web/search/item/?offset=0"))

    def test_correlate_keyword_filter_and_offset(self):
        p = {"keyword": "智驾", "offset": "0", "filter_selected": '{"publish_time":"7","sort_type":"0"}'}
        url = "https://www.douyin.com/aweme/v1/web/general/search/stream/?" + urlencode(p)
        self.assertTrue(matches(url, "智驾", 7))
        self.assertFalse(matches(url, "智驾", 0))
        self.assertFalse(matches(url, "别的词", 7))
        self.assertFalse(matches(url.replace("offset=0", "offset=10"), "智驾", 7))
        self.assertFalse(matches(url.replace("www.douyin.com", "attacker.test"), "智驾", 7))


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.s = Session(Path(self.temp.name), nas_proxy="http://127.0.0.1:7899")

    async def asyncTearDown(self):
        await self.s.close()
        self.temp.cleanup()

    def request(self, **extra):
        return SearchRequest(query="智驾", request_id="test-request-01", **extra)

    def ready(self):
        self.s.context = AsyncMock()
        self.s.browser = AsyncMock()
        self.s.browser.is_connected = lambda: True
        self.s.native_process = Mock()
        self.s.native_process.poll.return_value = None
        self.s.page = AsyncMock()
        self.s.page.is_closed = lambda: False
        self.s.page.url = "https://www.douyin.com/jingxuan"
        self.s.page.locator = lambda selector: AsyncMock()
        self.s.state["paused"] = False
        self.s.activate_page = AsyncMock()

    def record(self, offset=0):
        self.s.request_seen(SimpleNamespace(url=f"https://www.douyin.com/aweme/v1/web/general/search/single/?offset={offset}"))

    async def test_restart_keeps_budget_and_waits_for_task(self):
        self.record()
        self.s.state["paused"] = False
        self.s.save()
        await self.s.close()
        self.s = Session(Path(self.temp.name), nas_proxy="http://127.0.0.1:7899")
        self.assertFalse(self.s.status()["paused"])
        self.assertEqual(self.s.status()["lifecycle"]["state"], "idle")
        self.assertEqual(self.s.today_count(), 1)

    async def test_duplicate_profile_lock(self):
        with self.assertRaises(BlockingIOError):
            Session(Path(self.temp.name), nas_proxy="http://127.0.0.1:7899")

    async def test_no_login_no_search(self):
        self.s.connect_browser = AsyncMock()
        self.s.activate_page = AsyncMock()
        self.s.wait_login_ready = AsyncMock(side_effect=WorkerError("login", "login required"))
        with self.assertRaises(WorkerError) as e:
            await self.s.search(self.request())
        self.assertEqual(e.exception.kind, "login")

    async def test_nas_config_required(self):
        for value in ["", "direct://", "http://user:password@localhost:1234"]:
            with self.assertRaises(ValueError):
                validate_nas_proxy(value)
        self.assertEqual(self.s.status()["network"]["mode"], "nas")

    async def test_budget_limit(self):
        self.s.window_limit = 2
        self.record(); self.record()
        with self.assertRaises(WorkerError) as e:
            self.s.check_budget()
        self.assertEqual(e.exception.kind, "rate")

    async def test_manual_over_budget_is_counted_and_only_pauses_automation(self):
        self.s.window_limit = 1
        self.record(); self.record()
        self.assertEqual(self.s.today_count(), 2)
        self.assertTrue(self.s.state["paused"])
        self.assertFalse(self.s.status()["manual_search_blocked"])
        self.assertEqual(self.s.budget_error.kind, "rate")

    async def test_workflow_budget_checked_before_navigation(self):
        self.ready()
        self.s.daily_limit = 1
        self.s.capture = AsyncMock()
        with self.assertRaises(WorkerError) as e:
            await self.s.search(self.request(publish_days=7))
        self.assertEqual(e.exception.kind, "quota")
        self.s.page.goto.assert_not_awaited()
        self.s.capture.assert_not_called()

    async def test_prefetch_uses_budget_before_filter(self):
        self.ready()
        self.s.window_limit = 6
        async def first_screen(*args):
            self.record(); self.record(offset=10); self.record(offset=20); self.record(offset=30); self.record(offset=40)
            return {"data": [row()]}
        self.s.capture = AsyncMock(side_effect=first_screen)
        with self.assertRaises(WorkerError) as e:
            await self.s.search(self.request(publish_days=7))
        self.assertEqual(e.exception.kind, "rate")
        self.s.capture.assert_awaited_once()
        self.s.page.get_by_text.assert_not_called()

    async def test_success_and_replay_rejected(self):
        self.ready()
        self.s.capture = AsyncMock(return_value={"data": [row()]})
        out = await self.s.search(self.request())
        self.assertEqual(len(out["data"]), 1)
        with self.assertRaises(WorkerError) as e:
            await self.s.search(self.request())
        self.assertEqual(e.exception.kind, "gap")

    async def test_risk_persists_pause(self):
        self.ready()
        self.s.capture = AsyncMock(side_effect=WorkerError("risk", "人工验证"))
        with self.assertRaises(WorkerError):
            await self.s.search(self.request())
        self.assertTrue(json.loads(self.s.file.read_text())["paused"])
        self.assertFalse(self.s.active)

    async def test_visible_verification_keeps_window_for_human(self):
        self.ready()
        self.s.capture = AsyncMock(side_effect=TimeoutError())
        self.s.visible_verification = AsyncMock(return_value=True)
        context = self.s.context
        browser = self.s.browser
        with self.assertRaises(WorkerError) as e:
            await self.s.search(self.request())
        self.assertEqual(e.exception.kind, "risk")
        self.assertTrue(self.s.state["paused"])
        context.close.assert_not_awaited()
        browser.new_browser_cdp_session.assert_not_awaited()

    async def test_cancellation_closes_browser(self):
        self.ready()
        browser = self.s.browser
        started = asyncio.Event()
        async def block(*args):
            started.set()
            await asyncio.Event().wait()
        self.s.capture = block
        task = asyncio.create_task(self.s.search(self.request()))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        browser.new_browser_cdp_session.return_value.send.assert_awaited_once_with("Browser.close")
        self.assertTrue(self.s.state["paused"])
        self.assertFalse(self.s.busy)

    async def test_client_cannot_supply_rotating_proxy(self):
        with self.assertRaises(ValueError):
            SearchRequest(query="test", request_id="test-proxy-01", proxy={"url": "http://localhost:1234", "expires_at": 9999999999})

    async def test_idle_manual_search_and_prefetch_are_observed_not_blocked(self):
        self.record(offset=10)
        self.assertEqual(self.s.today_count(), 1)
        self.assertFalse(self.s.status()["request_interception"])
        self.assertFalse(self.s.status()["manual_search_blocked"])

    async def test_paused_session_allows_page_search_dependencies(self):
        for path in ("hot/search/list/", "search/sug/"):
            self.s.request_seen(SimpleNamespace(url="https://www.douyin.com/aweme/v1/web/" + path))
        self.assertEqual(self.s.today_count(), 0)
        self.assertEqual(len(self.s.state["aux_hits"]), 2)

    async def test_observe_does_not_type_or_navigate(self):
        self.ready()
        self.s.state["paused"] = True
        self.s.capture = AsyncMock(return_value={"data": []})
        await self.s.observe(self.request())
        self.s.page.goto.assert_not_awaited()
        self.s.page.evaluate.assert_not_awaited()
        self.assertTrue(self.s.state["paused"])
        self.assertFalse(self.s.active)

    async def test_observe_cancel_does_not_close_manual_browser(self):
        self.ready()
        browser = self.s.browser
        self.s.capture = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await self.s.observe(self.request())
        browser.new_browser_cdp_session.assert_not_awaited()
        self.assertIsNotNone(self.s.page)
        self.assertTrue(self.s.state["paused"])

    async def test_startup_process_terminated_if_cdp_not_ready(self):
        process = Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired("chrome", 3), 0]
        self.s.native_process = process
        await self.s.close_browser()
        process.terminate.assert_called_once()
        process.kill.assert_not_called()


class HTTPTests(AsyncHTTPTestCase):
    def get_app(self):
        self.session = AsyncMock()
        self.session.platform = "dy"
        self.session.status = lambda: {"paused": True}
        return application(self.session, "x" * 32)

    def test_auth_required(self):
        self.assertEqual(self.fetch("/browser/v1/status").code, 401)

    def test_status_has_no_browser_side_effect(self):
        r = self.fetch("/browser/v1/status", headers={"Authorization": "Bearer " + "x" * 32})
        self.assertEqual(r.code, 200)
        self.session.open.assert_not_called()

    def test_worker_rejects_another_platform_before_browser_actions(self):
        r = self.fetch("/browser/v1/session/open", method="POST",
                       headers={"Authorization": "Bearer " + "x" * 32}, body='{"platform":"xhs"}')
        self.assertEqual(r.code, 400)
        self.session.open.assert_not_called()

    def test_arbitrary_action_and_fields_rejected(self):
        headers = {"Authorization": "Bearer " + "x" * 32}
        r = self.fetch("/browser/v1/search", method="POST", headers=headers,
                       body=json.dumps({"query": "test", "url": "http://attacker.test"}))
        self.assertEqual(r.code, 400)
        self.assertNotIn(b"attacker", r.body)

    @gen_test
    async def test_disconnect_cancels_running_job(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def search(req):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.session.search = search
        _, writer = await asyncio.open_connection("127.0.0.1", self.get_http_port())
        body = json.dumps({"platform": "dy", "query": "test", "request_id": "disconnect-test"}).encode()
        headers = ("POST /browser/v1/search HTTP/1.1\r\nHost: localhost\r\n"
                   + "Authorization: Bearer " + "x" * 32 + "\r\n"
                   + f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n")
        writer.write(headers.encode() + body)
        await writer.drain()
        await asyncio.wait_for(started.wait(), 2)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(cancelled.wait(), 2)


if __name__ == "__main__":
    unittest.main()
