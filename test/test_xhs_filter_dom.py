"""用本机 Chrome 验证两种已观察到的筛选 DOM；仅 set_content，不访问网站。"""
import tempfile
import unittest
from pathlib import Path
from playwright.async_api import async_playwright
from browser_worker.xhs_runtime import XhsSession


class FilterDOMTests(unittest.IsolatedAsyncioTestCase):
    async def test_visible_unique_filter_variants(self):
        with tempfile.TemporaryDirectory() as d:
            s = XhsSession(Path(d), nas_proxy="http://localhost:7899")
            try:
                async with async_playwright() as pw:
                    b = await pw.chromium.launch(channel='chrome', headless=True)
                    try:
                        s.page = await b.new_page()
                        for cls in ('filter', 'filter ai-chat-filter'):
                            await s.page.set_content(f'<div class="filter" style="display:none">筛选</div><div class="{cls}"><span>筛选</span></div>')
                            self.assertEqual(await s.filter_trigger().count(), 1)
                            await s.filter_trigger().hover(timeout=1000)
                        await s.page.set_content('<div class="filter">筛选</div><div class="filter">筛选</div>')
                        with self.assertRaises(Exception):
                            await s.filter_trigger().hover(timeout=1000)
                    finally:
                        await b.close()
            finally:
                s.page = None
                await s.close()
