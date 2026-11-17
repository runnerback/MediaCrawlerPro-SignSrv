"""首轮定时故障回归：预算、暂停原因、浏览器存活；不访问平台。"""
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock, AsyncMock

from browser_worker.runtime import Session
from browser_worker.xhs_runtime import XhsSession
from browser_worker.models import WorkerError, SearchRequest


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Session(Path(self.tmp.name), nas_proxy="http://localhost:7899")

    async def asyncTearDown(self):
        await self.s.close()
        self.tmp.cleanup()

    async def test_two_dy_rounds_leave_report_and_qa_capacity(self):
        self.assertEqual((self.s.window_limit, self.s.daily_limit), (32, 160))
        clock = datetime.now(timezone(timedelta(hours=8))).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        for word in range(18):
            with patch('browser_worker.runtime.time.time', return_value=clock + word * 240):
                self.s.check_budget(required=6)
                for i in range(6):
                    self.s.request_seen(SimpleNamespace(url='https://www.douyin.com/aweme/v1/web/general/search/single/?offset=0'))
        self.assertEqual(self.s.today_count(), 108)
        self.assertIsNone(self.s.budget_error)

    async def test_xhs_three_rounds_of_eleven_keywords_fit_separate_budget(self):
        with tempfile.TemporaryDirectory() as d:
            x = XhsSession(Path(d), nas_proxy="http://localhost:7899")
            self.assertEqual((x.window_limit, x.daily_limit), (24, 160))
            clock = datetime.now(timezone(timedelta(hours=8))).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
            for word in range(33):
                with patch('browser_worker.runtime.time.time', return_value=clock + word * 240):
                    x.check_budget(required=4)
                    x.state['hits'].extend([clock + word * 240] * 4)
            self.assertEqual(x.today_count(), 132)
            self.assertEqual(self.s.today_count(), 0)
            await x.close()

    async def test_new_budget_keeps_old_usage_and_still_stops_at_limit(self):
        with tempfile.TemporaryDirectory() as d:
            x = XhsSession(Path(d), nas_proxy="http://localhost:7899", daily_limit=40)
            clock = datetime.now(timezone(timedelta(hours=8))).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
            with patch('browser_worker.runtime.time.time', return_value=clock):
                x.state['paused'] = False  # 已确认会话后才可能进入纯预算等待。
                x.state['hits'] = [clock - 1800] * 38
                x.pause('旧日预算不足', 'quota')
                await x.close()
                x = XhsSession(Path(d), nas_proxy="http://localhost:7899")
                x.check_paused(required=4)
                self.assertFalse(x.state['paused'])
                self.assertEqual(x.today_count(), 38)
                x.state['hits'] = [clock - 1800] * 157
                with self.assertRaises(WorkerError) as e:
                    x.check_budget(required=4)
                self.assertEqual(e.exception.kind, 'quota')
                x.state['hits'] = [clock] * 21
                with self.assertRaises(WorkerError) as e:
                    x.check_budget(required=4)
                self.assertEqual(e.exception.kind, 'rate')
            await x.close()

    async def test_expired_local_budget_recovers_without_erasing_hits(self):
        self.s.state['paused'] = False
        with patch('browser_worker.runtime.time.time', return_value=1800000000):
            self.s.state['hits'] = [1799999399] * 25
            self.s.pause('预算不足', 'rate')
            self.s.check_paused(required=6)
        self.assertFalse(self.s.state['paused'])
        self.assertEqual(len(self.s.state['hits']), 25)

    async def test_budget_cannot_replace_session_fault_or_enable_automatic_recovery(self):
        for kind in ('session', 'login', 'risk', 'denied'):
            self.s.pause('需确认的会话故障', kind)
            self.s.pause('后台请求超预算', 'rate')
            with self.assertRaises(WorkerError) as error:
                self.s.check_paused()
            self.assertEqual(error.exception.kind, kind)
            self.assertEqual(error.exception.message, '需确认的会话故障')

    async def test_risk_and_ui_pause_keep_exact_cause_across_restart(self):
        for kind in ('risk', 'ui'):
            self.s.pause('open_filter: 原始故障', kind)
            await self.s.close()
            self.s = Session(Path(self.tmp.name), nas_proxy="http://localhost:7899")
            with self.assertRaises(WorkerError) as e:
                await self.s.health()
            self.assertEqual((e.exception.kind, e.exception.message), (kind, 'open_filter: 原始故障'))

    async def test_closed_browser_is_not_logged_out_or_healthy(self):
        self.s.state['paused'] = False
        self.s.context = Mock()
        self.s.page = Mock(); self.s.page.is_closed.return_value = False
        self.s.browser = Mock(); self.s.browser.is_connected.return_value = False
        self.assertFalse(self.s.status()['browser_open'])
        h = await self.s.health()
        self.assertIsNone(h['logged_in'])
        self.assertEqual(h['lifecycle']['state'], 'idle')
        self.s.browser = None

    async def test_filter_timeout_is_ui_and_preserves_phase(self):
        self.s.state['paused'] = False
        self.s.browser_alive = lambda: True
        self.s.activate_page = AsyncMock()
        self.s.visible_verification = AsyncMock(return_value=False)
        self.s.page_diagnostic = AsyncMock()
        async def fail():
            self.s.phase('open_filter')
            raise TimeoutError()
        with self.assertRaises(WorkerError) as e:
            await self.s.run_action(SearchRequest(query='测试', request_id='offline-ui-test'), fail, reserve=4)
        self.assertEqual(e.exception.kind, 'ui')
        self.assertIn('open_filter', e.exception.message)
        with self.assertRaises(WorkerError) as paused:
            await self.s.health(operation="search")
        self.assertEqual(paused.exception.message, e.exception.message)
        self.assertFalse(self.s.state['paused'])
        self.assertTrue(self.s.operation_status('read')['ok'])

    async def test_input_hydration_timeout_is_ui_before_search(self):
        self.s.state['paused'] = False
        self.s.browser_alive = lambda: True
        self.s.activate_page = AsyncMock()
        self.s.visible_verification = AsyncMock(return_value=False)
        self.s.page_diagnostic = AsyncMock()
        async def fail():
            self.s.phase('wait_search_input')
            raise TimeoutError()
        with self.assertRaises(WorkerError) as e:
            await self.s.run_action(SearchRequest(query='测试', request_id='offline-input-test'), fail, reserve=6)
        self.assertEqual(e.exception.kind, 'ui')
        self.assertEqual(self.s.state['diagnostic']['search_requests'], 0)
        self.assertIn('wait_search_input', self.s.state['diagnostic']['phase_times'])
