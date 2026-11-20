"""真实 Chromium + 拦截所有网络的本地测试页，验证点击与响应时钟和帧标识能对应。"""
import asyncio
import json
import shutil
import tempfile
import unittest
from email.utils import formatdate
from pathlib import Path

from playwright.async_api import async_playwright

from browser_worker.douyin_recovery import MANUAL_FILTER_LISTENER
from browser_worker.runtime import Session


@unittest.skipUnless(shutil.which("google-chrome"), "需要本机 Chrome")
class ManualFilterTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_user_filter_click_can_restore(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome"),
                                                      args=["--disable-background-networking"])
            try:
                with tempfile.TemporaryDirectory() as folder:
                    session = Session(Path(folder), nas_proxy="http://localhost:7899")
                    try:
                        session.context = await browser.new_context(service_workers="block")
                        session.page = await session.context.new_page()
                        session.browser_alive = lambda: True
                        await session.context.add_cookies([{"name": "sessionid", "value": "offline",
                                                            "url": "https://www.douyin.com"}])
                        await session.page.add_init_script(MANUAL_FILTER_LISTENER)
                        session.context.on("response", session.response_seen)

                        async def fixture(route):
                            if route.request.resource_type == "document":
                                await route.fulfill(content_type="text/html; charset=utf-8", body="""
                                  <button>一周内</button><script>
                                  function search() {return fetch('/aweme/v1/web/general/search/stream/?' +
                                    new URLSearchParams({keyword:'test',filter_selected:'{"publish_time":7}'}));}
                                  document.querySelector('button').onclick=()=>search().then(r=>r.json());
                                  </script>""")
                            else:
                                await route.fulfill(headers={"Date": formatdate(usegmt=True),
                                                            "Content-Type": "application/json", "Cache-Control": "no-store"},
                                    body=json.dumps({"status_code": 0, "data": [{"aweme_info": {"aweme_id": "1"}}]}))

                        await session.context.route("**/*", fixture)
                        await session.page.goto("https://www.douyin.com/search/test")
                        session.pause("抖音搜索要求人工验证", "risk", operation="search")
                        await session.page.evaluate("search().then(r=>r.text())")
                        await asyncio.sleep(0.1)
                        self.assertTrue(session.state["paused"])
                        await session.page.get_by_text("一周内", exact=True).click()
                        async with asyncio.timeout(3):
                            while session.state["paused"]:
                                await asyncio.sleep(0.02)
                        self.assertEqual(session.state["dy_diagnosis"]["source"], "manual_search")
                    finally:
                        await session.close()
            finally:
                await browser.close()
