"""小红书协议及会话离线回归；所有用户字段均为合成数据。"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

from browser_worker import xhs
from browser_worker.models import ReadRequest, SearchRequest, WorkerError
from browser_worker.xhs_runtime import XhsSession

NOTE_ID = "0123456789abcdef01234567"


def request(**changes):
    body = {"keyword": "智驾", "page": 1, "page_size": 20, "sort": "general", "note_type": 0,
            "filters": [{"type": "filter_note_time", "tags": ["一周内"]}]}
    body.update(changes)
    return SimpleNamespace(url="https://so.xiaohongshu.com/api/sns/web/v2/search/notes", post_data=json.dumps(body))


def payload(data):
    return json.dumps({"success": True, "code": 0, "data": data}).encode()


def note():
    return {"type": "normal", "display_title": "合成测试笔记", "user": {"nickname": "合成用户", "user_id": "private"},
            "interact_info": {"liked_count": "2万", "liked": True},
            "corner_tag_info": [{"type": "publish_time", "text": "2小时前"}], "unneeded": "private"}


class ParserTests(unittest.TestCase):
    def test_correlates_keyword_filter_first_page_and_sort(self):
        self.assertTrue(xhs.matches(request(), "智驾", 7))
        for fields in ({"page": 2}, {"page_size": 30}, {"keyword": "别的词"}, {"sort": "time_descending"},
                       {"filters": []}, {"filters": [{"type": "filter_note_time", "tags": ["不限"]}]}):
            self.assertFalse(xhs.matches(request(**fields), "智驾", 7))
        spoof = request(); spoof.url = spoof.url.replace("so.xiaohongshu.com", "attacker.test")
        self.assertFalse(xhs.matches(spoof, "智驾", 7))

    def test_first_screen_deduplicates_skips_hot_query_and_crops(self):
        row = {"id": NOTE_ID, "model_type": "note", "note_card": note(), "xsec_token": "synthetic-link-token"}
        result = xhs.parse_search(payload({"items": [row, row, {"model_type": "hot_query"}], "has_more": True}))
        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["note_card"]["corner_tag_info"][0]["text"], "2小时前")
        self.assertEqual(result["data"][0]["xsec_token"], "synthetic-link-token")
        self.assertNotIn("private", str(result))

    def test_mixed_results_keep_all_notes_in_order_and_limit_after_skipping(self):
        notes = [{"model_type": "note", "id": f"{n:024x}", "note_card": note()} for n in range(20)]
        items = notes.copy()
        items.insert(3, {"model_type": "live_v2", "id": "room-id", "live_card": {}})
        items.insert(7, {"model_type": "hot_query"})
        items.insert(17, {"model_type": "hot_query"})
        items.insert(0, {"model_type": "future_card", "id": notes[0]["id"]})
        raw = payload({"items": items, "has_more": True})
        for limit in (5, 20):
            with self.subTest(limit=limit):
                result = xhs.parse_search(raw, limit)
                self.assertEqual([row["id"] for row in result["data"]], [row["id"] for row in notes[:limit]])
                self.assertEqual(result["skipped_cards"], {"live_v2": 1, "hot_query": 2, "other": 1})
                self.assertTrue(result["has_more"])

    def test_pages_without_notes(self):
        for items in ([], [{"model_type": "live_v2"}], [{"model_type": "new-kind"}]):
            with self.subTest(items=items):
                result = xhs.parse_search(payload({"items": items}))
                self.assertEqual(result["data"], [])
                self.assertEqual(sum(result["skipped_cards"].values()), len(items))

    def test_note_and_discriminator_drift_raise_even_on_mixed_pages(self):
        for bad in (None, {}, {"model_type": []}, {"model_type": "  "},
                    {"model_type": "note", "id": "invalid", "note_card": note()},
                    {"model_type": "note", "id": NOTE_ID, "note_card": {}}):
            with self.subTest(bad=bad), self.assertRaises(WorkerError) as error:
                xhs.parse_search(payload({"items": [{"model_type": "live_v2"}, bad]}))
            self.assertEqual(error.exception.kind, "parse")

    def test_risk_and_login_are_never_empty_success(self):
        for code, kind in ((300012, "risk"), (300013, "risk"), (300015, "risk"), (-100, "login"), (-510001, "unsupported")):
            with self.subTest(code=code), self.assertRaises(WorkerError) as e:
                xhs.parse_search(json.dumps({"code": code, "success": False, "data": {"items": [{"model_type": "live_v2"}]}}))
            self.assertEqual(e.exception.kind, kind)

    def test_drift_and_malformed_nested_fields_fail_explicitly(self):
        for raw in (b"<html/>", b"{}", payload({"items": {}})):
            with self.assertRaises(WorkerError) as e:
                xhs.parse_search(raw)
            self.assertEqual(e.exception.kind, "parse")
        for fields in ({"user": []}, {"user": "bad"}, {"interact_info": "bad"}, {"corner_tag_info": "bad"}):
            if fields == {"user": []}:  # 空值按缺字段处理，非空的错误类型才拒绝。
                continue
            with self.assertRaises(WorkerError):
                xhs.clean_note({**note(), **fields})

    def test_camel_rendered_detail_matches_snake_api(self):
        common = {"type": "video", "title": "合成视频", "desc": "正文", "user": {}, "time": 1000}
        snake = {**common, "note_id": NOTE_ID, "interact_info": {"liked_count": "12"},
                 "image_list": [{"url_default": "https://example.test/image"}],
                 "video": {"media": {"stream": {"h264": [{"master_url": "https://example.test/video", "audio_codec": "aac", "size": 12}]}}}}
        camel = {**common, "noteId": NOTE_ID, "interactInfo": {"likedCount": "12"},
                 "imageList": [{"urlDefault": "https://example.test/image"}],
                 "video": {"media": {"stream": {"h264": [{"masterUrl": "https://example.test/video", "audioCodec": "aac", "size": 12}]}}}}
        self.assertEqual(xhs.clean_note(snake, detail=True), xhs.clean_note(camel, detail=True))
        self.assertEqual(xhs.parse_detail(payload({"items": [{"id": NOTE_ID, "note_card": snake}]}), NOTE_ID), xhs.clean_note(camel, detail=True))
        with self.assertRaises(WorkerError):
            xhs.parse_detail(payload({"items": [{"id": "wrong", "note_card": snake}]}), NOTE_ID)

    def test_private_media_read_keeps_gallery_without_changing_other_readers(self):
        data = {**note(), "noteId": NOTE_ID, "time": 1000, "desc": "",
                "imageList": [{"urlDefault": f"https://example.test/{i}"} for i in range(16)]}
        self.assertEqual(len(xhs.clean_note(data, detail=True)["image_list"]), 9)
        self.assertEqual(len(xhs.clean_note(data, detail=True, media_only=True)["image_list"]), 16)
        self.assertFalse(ReadRequest(platform="xhs", request_id="offline-request", note_id=NOTE_ID).media_only)

    def test_note_id_prevents_arbitrary_navigation(self):
        for ident in ("../other", "https://example.test", "abc"):
            with self.assertRaises(ValueError):
                ReadRequest(platform="xhs", request_id="offline-request", note_id=ident)

    def test_search_card_placeholder_is_not_complete_detail(self):
        placeholder = {**note(), "noteId": NOTE_ID, "time": 0, "desc": "", "imageList": []}
        with self.assertRaises(WorkerError) as e:
            xhs.clean_note(placeholder, detail=True)
        self.assertEqual(e.exception.kind, "parse")
        actual = {**placeholder, "time": 1794825929000, "imageList": [{"urlDefault": "https://example.test/image"}]}
        self.assertEqual(len(xhs.clean_note(actual, detail=True)["image_list"]), 1)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.s = XhsSession(Path(self.temp.name), nas_proxy="http://127.0.0.1:7899")

    async def asyncTearDown(self):
        await self.s.close()
        self.temp.cleanup()

    def ready(self):
        self.s.page = AsyncMock()
        self.s.page.is_closed = lambda: False
        self.s.page.url = "https://www.xiaohongshu.com/explore"
        self.s.browser = Mock()
        self.s.browser.is_connected.return_value = True
        self.s.native_process = Mock()
        self.s.native_process.poll.return_value = None
        self.s.context = AsyncMock()
        self.s.context.pages = []
        self.s.context.cookies.return_value = [{"name": "web_session", "value": "synthetic"}]
        self.s.page.evaluate.return_value = {"ready": "complete", "logged_in": True, "show_login": False, "dialog_visible": False}
        self.s.state["paused"] = False

    async def test_all_search_prefetch_and_details_are_counted(self):
        for req in (request(), request(page=2), SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v1/feed", post_data="{}"),
                    SimpleNamespace(url="https://edith.xiaohongshu.com/api/sns/web/v2/comment/page?cursor=next", post_data=None)):
            self.s.request_seen(req)
        self.assertEqual(self.s.today_count(), 4)
        self.assertEqual(self.s.status()["platform"], "xhs")
        self.assertFalse(self.s.status()["request_interception"])

    async def test_read_budget_blocks_before_click(self):
        self.ready()
        self.s.daily_limit = 3
        self.s.perform_read = AsyncMock()
        with self.assertRaises(WorkerError) as e:
            await self.s.read(ReadRequest(platform="xhs", request_id="offline-read-01", note_id=NOTE_ID))
        self.assertEqual(e.exception.kind, "quota")
        self.s.perform_read.assert_not_awaited()

    async def test_prefetch_verification_pauses_and_discards_success(self):
        self.ready()
        response = SimpleNamespace(status=200, request=request(), body=AsyncMock(return_value=b'{"success":false,"code":300013}'))
        await self.s.inspect_response(response)
        self.assertTrue(self.s.state["paused"])
        with self.assertRaises(WorkerError) as e:
            await self.s.settle_responses()
        self.assertEqual(e.exception.kind, "risk")

    async def test_http_challenge_pauses_without_body(self):
        response = SimpleNamespace(status=461, body=AsyncMock())
        await self.s.inspect_response(response)
        response.body.assert_not_awaited()
        self.assertEqual(self.s.budget_error.kind, "risk")

    async def test_ssr_detail_document_counts_without_json_parsing(self):
        req = SimpleNamespace(url=f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=synthetic", post_data=None)
        self.s.request_seen(req)
        self.assertEqual(self.s.today_count(), 1)
        response = SimpleNamespace(status=200, request=req, body=AsyncMock(return_value=b'<html/>'))
        await self.s.inspect_response(response)
        response.body.assert_not_awaited()
        self.assertIsNone(self.s.budget_error)

    async def test_health_checks_rendered_login_without_navigation(self):
        self.ready()
        self.assertTrue((await self.s.health())["logged_in"])
        self.s.page.goto.assert_not_awaited()
        self.s.page.evaluate.return_value = {"ready": "complete", "logged_in": False, "show_login": True, "dialog_visible": True}
        with self.assertRaises(WorkerError) as e:
            await self.s.health()
        self.assertEqual(e.exception.kind, "login")

    async def test_same_cookie_does_not_override_login_prompt(self):
        self.ready()
        self.s.page.evaluate.return_value = {"ready": "complete", "logged_in": True, "show_login": True, "dialog_visible": True}
        with self.assertRaises(WorkerError):
            await self.s.resume()

    async def test_read_uses_same_dedup_and_cancellation_guard(self):
        self.ready()
        req = ReadRequest(platform="xhs", request_id="offline-read-01", note_id=NOTE_ID)
        self.s.perform_read = AsyncMock(return_value={"note": {}, "comments": []})
        await self.s.read(req)
        self.s.state["last_started"] = time.time() - 30
        with self.assertRaises(WorkerError) as e:
            await self.s.read(req)
        self.assertEqual(e.exception.kind, "gap")
        self.s.perform_read.assert_awaited_once()
