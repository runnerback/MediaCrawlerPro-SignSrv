"""只用合成首屏与本机 DOM 检查 Crawler 入口，不登录平台。"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from playwright.async_api import async_playwright
from pydantic import ValidationError
from browser_worker import douyin, quora, xhs
from browser_worker.models import DyDiagnoseRequest, SearchRequest
from browser_worker.runtime import Session
from browser_worker.xhs_runtime import XhsSession


class LatestTests(unittest.IsolatedAsyncioTestCase):
    def test_dy_matches_only_first_page_with_requested_order(self):
        def url(order, offset=0):
            fields = {"keyword": "test", "offset": offset, "filter_selected": json.dumps({"sort_type": str(order), "publish_time": "0"})}
            return "https://www.douyin.com/aweme/v1/web/general/search/stream/?" + urlencode(fields)
        self.assertTrue(douyin.matches(url(2), "test", 0, latest=True))
        self.assertFalse(douyin.matches(url(0), "test", 0, latest=True))
        self.assertFalse(douyin.matches(url(2, 10), "test", 0, latest=True))
        self.assertFalse(douyin.matches(url(2), "test", 0))
        with self.assertRaises(ValidationError):
            DyDiagnoseRequest(confirmed=True, latest=True, request_id="test-latest", query="test")

    def test_xhs_rejects_relevance_wrong_search_and_prefetch(self):
        def request(**changes):
            fields = {"keyword": "test", "page": 1, "page_size": 20, "sort": "general", **changes}
            return SimpleNamespace(url="https://so.xiaohongshu.com/api/sns/web/v2/search/notes", post_data=json.dumps(fields))
        tags = [{"type": "sort_type", "tags": ["time_descending"]}]
        self.assertTrue(xhs.matches(request(filters=tags), "test", 0, latest=True))
        self.assertTrue(xhs.matches(request(sort="time_descending"), "test", 0, latest=True))
        for fields in ({}, {"page": 2, "filters": tags}, {"keyword": "other", "filters": tags},
                       {"filters": tags, "sort": "popularity_descending"}):
            self.assertFalse(xhs.matches(request(**fields), "test", 0, latest=True))
        self.assertFalse(xhs.matches(request(filters=tags), "test", 0))

    def test_quora_sorts_initial_response_before_limit_by_creation_not_update(self):
        fixture = Path(__file__).parent / "fixtures/quora/search.html"
        data = quora.page_data(fixture.read_text(), "searchConnection")
        for edge in data["edges"]:
            node = edge["node"]
            entity = node.get("previewAnswer") or node.get("answer") or node.get("post")
            if entity:
                entity["creationTime"] = 1700000000000000 if "aid" in entity else 1800000000000000
                entity["updatedTime"] = 1900000000000000 if "aid" in entity else 1800000000000000
        with patch.object(quora, "page_data", return_value=data):
            self.assertEqual(quora.parse_search("", 1, latest=True)["data"][0]["id"], "article-20001")
            self.assertEqual(quora.parse_search("", 1)["data"][0]["id"], "answer-10001")

    async def test_dy_xhs_click_latest_once_and_keep_regular_date_filter(self):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                for platform, session, label in (("dy", Session, "最新发布"), ("xhs", XhsSession, "最新")):
                    with tempfile.TemporaryDirectory() as temp:
                        s = session(Path(temp), nas_proxy="http://localhost:7899")
                        page = s.page = await browser.new_page()
                        await page.route("**/*", lambda route: route.fulfill(body=f"""
                          <meta charset="utf-8"><input id="search-input"><button>搜索</button><div class="filter">筛选</div>
                          <button class="tags">{label}</button><button class="tags">一周内</button>
                          <script>window.__INITIAL_STATE__={{user:{{loggedIn:true}}}};
                          window.picked=[]; document.onclick=e=>picked.push(e.target.textContent)</script>""", content_type="text/html"))
                        await page.goto("http://localhost/explore")
                        s.login_state = s.settle_responses = AsyncMock()
                        s.search_input = AsyncMock(return_value=page.locator("input"))
                        s.state["diagnostic"] = {}
                        calls = []
                        async def capture(action, query, days, *, latest=False):
                            await action()
                            calls.append((query, days, latest))
                            return {"data": []}
                        s.capture = capture
                        try:
                            for latest in [True, False]:
                                calls.clear()
                                req = SearchRequest(platform=platform, query="test", publish_days=7, latest=latest, request_id="latest-offline")
                                await s.perform_search(req)
                                self.assertEqual(calls, [("test", 0, False), ("test", 0 if latest else 7, latest)])
                                self.assertEqual(await page.evaluate("picked.at(-1)"), label if latest else "一周内")
                        finally:
                            await page.close()
                            s.page = None
                            await s.close()
            finally:
                await browser.close()
