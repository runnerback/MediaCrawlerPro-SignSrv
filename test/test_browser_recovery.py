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

    async def test_nine_keywords_six_requests_each_fit_dy_budget(self):
        self.assertEqual((self.s.window_limit, self.s.daily_limit), (24, 80))
        clock = datetime.now(timezone(timedelta(hours=8))).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        for word in range(9):
            with patch('browser_worker.runtime.time.time', return_value=clock + word * 240):
                self.s.check_budget(required=6)
                for i in range(6):
                    self.s.request_seen(SimpleNamespace(url='https://www.douyin.com/aweme/v1/web/general/search/single/?offset=0'))
        self.assertEqual(self.s.today_count(), 54)
        self.assertIsNone(self.s.budget_error)

    async def test_xhs_budget_remains_separate(self):
        with tempfile.TemporaryDirectory() as d:
            x = XhsSession(Path(d), nas_proxy="http://localhost:7899")
            self.assertEqual((x.window_limit, x.daily_limit), (12, 40))
            await x.close()

    async def test_expired_local_budget_recovers_without_erasing_hits(self):
        with patch('browser_worker.runtime.time.time', return_value=1800000000):
            self.s.state['hits'] = [1799999399] * 25
            self.s.pause('预算不足', 'rate')
            self.s.check_paused(required=6)
        self.assertFalse(self.s.state['paused'])
        self.assertEqual(len(self.s.state['hits']), 25)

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
        with self.assertRaises(WorkerError) as e:
            await self.s.health()
        self.assertEqual(e.exception.kind, 'session')
        self.s.browser = None

    async def test_filter_timeout_is_ui_and_preserves_phase(self):
        self.s.state['paused'] = False
        self.s.browser_alive = lambda: True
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
            await self.s.health()
        self.assertEqual(paused.exception.message, e.exception.message)

    async def test_input_hydration_timeout_is_ui_before_search(self):
        self.s.state['paused'] = False
        self.s.browser_alive = lambda: True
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
