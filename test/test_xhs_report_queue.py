"""报告读取等待本地间隔；问答、风控和取消语义保持独立，无平台请求。"""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from browser_worker.models import ReadRequest, WorkerError
from browser_worker.xhs_runtime import XhsSession


class ReportQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = XhsSession(Path(self.tmp.name), nas_proxy="http://localhost:7899")
        self.s.state['paused'] = False
        self.s.browser_alive = lambda: True
        self.s.activate_page = AsyncMock()
        self.s.action_gap = 0.04
        self.s.perform_read = AsyncMock(return_value={'note': {}, 'comments': []})

    async def asyncTearDown(self):
        await self.s.close()
        self.tmp.cleanup()

    def req(self, n=1, wait=True):
        return ReadRequest(platform='xhs', note_id='0123456789abcdef01234567', request_id=f'offline-read-{n}', wait=wait)

    async def test_reports_wait_fifo_and_execute_once_each(self):
        starts = []
        async def read(req):
            starts.append((req.request_id, time.monotonic()))
            await asyncio.sleep(0.005)
            return {}
        self.s.perform_read = AsyncMock(side_effect=read)
        await asyncio.gather(self.s.read(self.req(1)), self.s.read(self.req(2)))
        self.assertEqual([r[0] for r in starts], ['offline-read-1', 'offline-read-2'])
        self.assertGreaterEqual(starts[1][1] - starts[0][1], 0.035)
        self.assertEqual(self.s.status()['queued_reads'], 0)
        self.assertEqual(len(self.s.state['requests']), 2)

    async def test_qa_does_not_queue(self):
        self.s.state['last_started'] = time.time()
        with self.assertRaises(WorkerError) as e:
            await self.s.read(self.req(wait=False))
        self.assertEqual(e.exception.kind, 'gap')
        self.s.perform_read.assert_not_awaited()

    async def test_wait_does_not_resume_risk_or_ignore_budget(self):
        self.s.pause('需要人工验证', 'risk')
        with self.assertRaises(WorkerError) as e:
            await self.s.read(self.req())
        self.assertEqual(e.exception.kind, 'risk')
        self.s.state['paused'] = False
        self.s.daily_limit = 3
        with self.assertRaises(WorkerError) as e:
            await self.s.read(self.req())
        self.assertEqual(e.exception.kind, 'quota')
        self.s.perform_read.assert_not_awaited()

    async def test_cancel_while_waiting_keeps_browser_and_releases_slot(self):
        self.s.busy = True
        self.s.close_browser = AsyncMock()
        task = asyncio.create_task(self.s.read(self.req()))
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.s.close_browser.assert_not_awaited()
        self.assertFalse(self.s.read_lock.locked())
        self.assertEqual(self.s.read_queued, 0)
        self.s.perform_read.assert_not_awaited()

    async def test_wait_timeout_does_not_send_or_pause(self):
        self.s.busy = True
        with patch('browser_worker.xhs_runtime.READ_QUEUE_TIMEOUT', 0.01):
            with self.assertRaises(WorkerError) as e:
                await self.s.read(self.req())
        self.assertEqual(e.exception.kind, 'gap')
        self.assertFalse(self.s.state['paused'])
        self.s.perform_read.assert_not_awaited()

    async def test_new_risk_during_wait_stops_without_read(self):
        self.s.busy = True
        task = asyncio.create_task(self.s.read(self.req()))
        await asyncio.sleep(0.01)
        self.s.pause('网页要求验证', 'risk')
        with self.assertRaises(WorkerError) as e:
            await task
        self.assertEqual(e.exception.kind, 'risk')
        self.s.perform_read.assert_not_awaited()
