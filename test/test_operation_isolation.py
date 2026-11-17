"""操作隔离、跨通道预算、旧状态迁移；不启动 Chrome 或访问真实平台。"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from browser_worker.models import CostRequest, DyReadRequest, ReadRequest, SearchRequest, WorkerError
from browser_worker.xhs_runtime import XhsSession
from browser_worker.runtime import Session
from browser_worker.douyin_detail import parse_detail


class IsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = XhsSession(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.s.state['paused'] = False
        self.s.browser_alive = lambda: True
        self.s.activate_page = AsyncMock()
        self.s.login_state = AsyncMock(return_value={'logged_in': True})
        self.s.action_gap = 0

    async def asyncTearDown(self):
        await self.s.close()
        self.tmp.cleanup()

    async def test_search_ui_does_not_block_report_read(self):
        self.s.pause('select_filter timeout', 'ui', operation='search')
        self.s.perform_read = AsyncMock(return_value={'note': {}, 'comments': []})
        req = ReadRequest(platform='xhs', request_id='read-after-ui', note_id='0' * 24, wait=True)
        await self.s.read(req)
        self.s.perform_read.assert_awaited_once()
        self.assertTrue((await self.s.health())['logged_in'])
        with self.assertRaises(WorkerError) as e:
            self.s.check_paused(operation='search')
        self.assertEqual(e.exception.kind, 'ui')

    async def test_session_fault_overrides_both_operations(self):
        self.s.pause('控件坏', 'ui', operation='search')
        for kind in ('risk', 'login', 'session'):
            self.s.pause('整个会话暂停', kind, operation='read')
            for op in ('read', 'search'):
                self.assertEqual(self.s.operation_status(op)['kind'], kind)

    async def test_resume_one_operation_preserves_other_fault_and_usage(self):
        self.s.pause('search', 'ui', operation='search')
        self.s.pause('read', 'parse', operation='read')
        self.s.charge('browser', 'read')
        await self.s.resume(operation='search')
        self.assertTrue(self.s.operation_status('search')['ok'])
        self.assertEqual(self.s.operation_status('read')['kind'], 'parse')
        self.assertEqual(self.s.today_count(), 1)
        self.s.pause('验证码', 'risk')
        with self.assertRaises(WorkerError):
            await self.s.resume(operation='read')
        await self.s.resume()
        self.assertEqual(self.s.operation_status('read')['kind'], 'parse')

    async def test_old_search_ui_migrates_without_losing_budget_or_risk(self):
        self.s.state.update(paused=True, reason_kind='ui', reason='筛选失败', diagnostic={'phase': 'select_filter'}, hits=[time.time()])
        self.s.save()
        await self.s.close()
        self.s = XhsSession(Path(self.tmp.name), nas_proxy='http://localhost:7899')
        self.assertFalse(self.s.state['paused'])  # 浏览器待命，搜索故障独立保留
        self.assertEqual(self.s.state['operations']['search']['kind'], 'ui')
        self.assertEqual(self.s.today_count(), 1)
        self.assertEqual(self.s.costs()['legacy_unattributed'], 1)

    async def test_shared_costs_stop_http_and_browser_at_same_limit(self):
        self.s.daily_limit = 2
        self.s.request_seen(SimpleNamespace(url='https://www.xiaohongshu.com/explore/' + '0' * 24, post_data=None))
        req = CostRequest(platform='xhs', operation='read', request_id='http-attempt-1')
        await self.s.consume_http(req)
        self.assertEqual(self.s.costs()['used'], 2)
        self.assertEqual(self.s.costs()['channels']['browser']['operations']['read'], 1)
        self.assertEqual(self.s.costs()['channels']['http']['operations']['read'], 1)
        with self.assertRaises(WorkerError) as e:
            await self.s.consume_http(CostRequest(platform='xhs', operation='read', request_id='http-attempt-2'))
        self.assertEqual(e.exception.kind, 'quota')
        with self.assertRaises(WorkerError):
            self.s.check_budget(1)

    async def test_http_ticket_is_single_use_and_auxiliary_is_separate(self):
        req = CostRequest(platform='xhs', operation='read', request_id='http-bootstrap', category='bootstrap')
        await self.s.consume_http(req)
        with self.assertRaises(WorkerError):
            await self.s.consume_http(req)
        self.assertEqual(self.s.costs()['used'], 0)
        self.assertEqual(self.s.costs()['channels']['http']['total'], 1)

    async def test_risk_never_allows_http_dispatch(self):
        self.s.pause('验证', 'risk')
        with self.assertRaises(WorkerError):
            await self.s.consume_http(CostRequest(platform='xhs', operation='read', request_id='blocked-http'))
        self.assertEqual(self.s.today_count(), 0)

    async def test_browser_detail_candidate_is_closed_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            s = Session(Path(d), nas_proxy='http://localhost:7899')
            s.run_action = AsyncMock()
            try:
                with patch.dict('os.environ', {'BROWSER_DY_DETAIL_CANDIDATE': ''}):
                    with self.assertRaises(WorkerError) as e:
                        await s.read(DyReadRequest(aweme_id='1234567890123456789', request_id='candidate-off'))
                self.assertEqual(e.exception.kind, 'unsupported')
                s.run_action.assert_not_awaited()
            finally:
                await s.close()


class CandidateParserTests(unittest.TestCase):
    def test_comparison_does_not_call_missing_measurements_zero_or_approve(self):
        from test.compare_dy_detail import compare
        report = compare([{'backend': 'browser', 'content_id': '1', 'ok': False, 'kind': 'risk', 'elapsed_ms': 1000}])
        self.assertTrue(report['risk_seen'])
        self.assertEqual(report['decision'], 'manual_review_required')
        self.assertIsNone(report['backends']['legacy']['success_rate'])
        self.assertIsNone(report['backends']['browser']['median_rss_delta_kib'])

    def payload(self):
        return {'status_code': 0, 'aweme_detail': {'aweme_id': '1234567890123456789', 'desc': '正文', 'create_time': 1800000000,
            'video': {'play_addr': {'url_list': ['https://media.example/video.mp4']}, 'duration': 1000}}}

    def test_complete_detail(self):
        d = parse_detail(json.dumps(self.payload()), '1234567890123456789')
        self.assertEqual(d['desc'], '正文')
        self.assertEqual(d['duration_ms'], 1000)

    def test_mismatch_missing_video_and_truncated_fail(self):
        for payload in ({}, {'status_code': 0, 'aweme_detail': {'aweme_id': 'wrong'}}, {**self.payload(), 'aweme_detail': {**self.payload()['aweme_detail'], 'video': {}}}):
            with self.assertRaises(WorkerError) as e:
                parse_detail(json.dumps(payload), '1234567890123456789')
            self.assertEqual(e.exception.kind, 'parse')

    def test_refusal_is_not_parse_or_success(self):
        for code, kind in ((8, 'login'), (100, 'risk')):
            with self.assertRaises(WorkerError) as e:
                parse_detail(json.dumps({'status_code': code}), '1234567890123456789')
            self.assertEqual(e.exception.kind, kind)
