"""独立临时 profile + 本机静态页，验证实际 Chrome 启停；不连接平台或生产 CDP。"""
import asyncio
import functools
import http.server
import os
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from browser_worker import native
from browser_worker.models import SearchRequest
from browser_worker.runtime import Session


class OfflineSession(Session):
    action_gap = 0

    async def login_state(self):
        await self.page.locator('#query').wait_for(timeout=3000)
        return {'logged_in': True, 'source': 'offline_fixture'}

    async def perform_search(self, req):
        await self.page.locator('#query').fill(req.query)
        await self.page.locator('#query').press('Enter')
        return {'data': [await self.page.locator('#result').inner_text()]}


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args): pass


class NativeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_chrome_cold_reuse_closed_tab_close_restart_and_profile_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'index.html').write_text('<input id="query"><div id="result"></div><script>query.onkeydown=e=>{if(e.key==="Enter")result.textContent=query.value}</script>')
            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(QuietHandler, directory=d))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
            # 仅离线测试加 headless，生产 native.launch 的参数不变；所有外网经不可用测试代理。
            popen = subprocess.Popen
            def offline_chrome(command, **kwargs):
                if 'chrome' in Path(command[0]).name:
                    command = command + ([] if os.getenv('BROWSER_LIFECYCLE_HEADFUL_TEST') == '1' else ['--headless=new']) + ['--no-first-run', '--no-default-browser-check']
                return popen(command, **kwargs)
            s = OfflineSession(root / 'session', nas_proxy='http://127.0.0.1:9')
            def req(n): return SearchRequest(query=f'offline-{n}', request_id=f'offline-chrome-{n}')
            try:
                with patch.dict(native.PLATFORMS, {'dy': (port, f'http://127.0.0.1:{server.server_port}/index.html')}), patch.object(native.subprocess, 'Popen', side_effect=offline_chrome):
                    self.assertEqual((await s.health())['lifecycle']['state'], 'idle')
                    self.assertIsNone(s.native_process)
                    self.assertEqual((await s.search(req(1)))['data'], ['offline-1'])
                    pid = s.native_process.pid
                    await s.page.evaluate("localStorage.setItem('persisted', 'kept')")
                    if os.getenv('BROWSER_LIFECYCLE_HEADFUL_TEST') == '1':
                        cdp = await s.context.new_cdp_session(s.page)
                        window = await cdp.send('Browser.getWindowForTarget')
                        await cdp.send('Browser.setWindowBounds', {'windowId': window['windowId'], 'bounds': {'windowState': 'minimized'}})
                        await cdp.detach()
                    self.assertEqual((await s.search(req(2)))['data'], ['offline-2'])
                    self.assertEqual(s.native_process.pid, pid)
                    spare = await s.context.new_page()
                    await s.page.close()
                    self.assertEqual((await s.search(req(3)))['data'], ['offline-3'])
                    self.assertEqual(s.native_process.pid, pid)
                    self.assertTrue(spare.is_closed())
                    await s.close_browser()
                    self.assertEqual((await s.health())['lifecycle']['state'], 'idle')
                    self.assertEqual((await s.search(req(4)))['data'], ['offline-4'])
                    self.assertNotEqual(s.native_process.pid, pid)
                    self.assertEqual(await s.page.evaluate("localStorage.getItem('persisted')"), 'kept')
                    self.assertEqual(s.today_count(), 0)
            finally:
                await s.close()
                await asyncio.to_thread(server.shutdown)
                server.server_close()
