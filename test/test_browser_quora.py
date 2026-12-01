"""Quora 离线回归：fixture 按真实 SSR 结构脱敏，作者、正文、标识和配图为合成数据。"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
from browser_worker import quora
from browser_worker.models import QuoraReadRequest, SearchRequest, WorkerError
from browser_worker.quora_runtime import QuoraSession

FIX = Path(__file__).parent / "fixtures" / "quora"
ANSWER = "https://www.quora.com/What-is-driver-assistance/answer/Test-Author"
POST = "https://www.quora.com/profile/Test-Writer/A-road-test"
SPACE = "https://roadtest.quora.com/A-road-test"


def embedded_query(data, **fields):
    value = json.dumps(json.dumps({"data": data, **fields}))
    return f"<script>window.ansFrontendGlobals.data.inlineQueryResults.results.fixture.push({value});</script>"


class ParserTests(unittest.TestCase):
    def test_long_search_preview_remains_preview_and_keeps_english_context(self):
        data = quora.page_data((FIX / "search.html").read_text(), "searchConnection")
        entity = data['edges'][0]['node']['previewAnswer']
        entity['content'] = json.dumps({'sections': [{'spans': [{'text': 'English driving experience. ' * 40}]}]})
        with patch.object(quora, 'page_data', return_value=data):
            r = quora.parse_search('fixture', 20)['data'][0]
        self.assertEqual(len(r['excerpt']), 600)
        self.assertFalse(r['body_complete'])
        self.assertNotIn('body', r)

    def test_search_returns_answers_and_posts_not_questions_or_full_body(self):
        r = quora.parse_search((FIX / "search.html").read_text(), 20)
        self.assertEqual([x["id"] for x in r["data"]], ["answer-10001", "article-20001"])
        self.assertTrue(r["has_more"])
        self.assertNotIn("body", r["data"][0])
        self.assertFalse(r["data"][0]["body_complete"])

    def test_detail_keeps_own_date_and_author(self):
        d = quora.parse_detail((FIX / "answer.html").read_text(), ANSWER)["content"]
        self.assertEqual(d["id"], "answer-10001")
        self.assertEqual(d["question_id"], "101")
        self.assertEqual(d["created_at"][:10], "2018-08-20")
        self.assertEqual(d["author"], "Test Author")
        self.assertTrue(d["body_complete"])

    def test_post_extracts_body_and_original_image(self):
        d = quora.parse_detail((FIX / "post.html").read_text(), POST)["content"]
        self.assertIn("synthetic illustration", d["body"])
        self.assertEqual(d["images"], ["https://qph.cf2.quoracdn.net/main-qimg-test-original.webp"])

    def test_space_article_keeps_full_body_images_and_identity(self):
        post = quora.page_data((FIX / "post.html").read_text(), "post")
        post["url"] = SPACE
        stub = {"__typename": "Post"}
        for root in [{"tribeItem": {"post": post, "contentObject": stub}}, {"post": post}]:
            with self.subTest(root=next(iter(root))):
                row = quora.parse_detail(embedded_query(root), SPACE + "?share=1")["content"]
                self.assertEqual(row["id"], "article-20001")
                self.assertEqual(row["url"], SPACE)
                self.assertTrue(row["body_complete"])
                self.assertIn("synthetic illustration", row["body"])
                self.assertEqual(len(row["images"]), 1)

    def test_space_requires_one_matching_readable_article(self):
        post = {**quora.page_data((FIX / "post.html").read_text(), "post"), "url": SPACE}
        nested = {"tribeItem": {"post": post}}
        cases = [
            ("wrong article", embedded_query(nested), SPACE + "-other", "parse"),
            ("profile page", embedded_query(nested), POST, "parse"),
            ("recommendation", embedded_query({"recommendations": [nested]}), SPACE, "parse"),
            ("stub", embedded_query({"tribeItem": {"contentObject": post}}), SPACE, "parse"),
            ("ambiguous", embedded_query({**nested, "post": post}), SPACE, "parse"),
            ("partial query", embedded_query(nested, errors=[{"message": "partial"}]), SPACE, "parse"),
        ]
        for name, change, kind in [
            ("restricted", {"viewerHasAccess": False}, "restricted"),
            ("invisible", {"isVisibleToViewer": False}, "unavailable"),
            ("wrong type", {"__typename": "Answer", "aid": 5}, "parse"),
        ]:
            cases.append((name, embedded_query({"tribeItem": {"post": {**post, **change}}}), SPACE, kind))
        for name, html, url, kind in cases:
            with self.subTest(case=name), self.assertRaises(WorkerError) as error:
                quora.parse_detail(html, url)
            self.assertEqual(error.exception.kind, kind)

    def test_missing_date_not_today(self):
        for value in (None, 0, True, "2026-11-17", -10):
            self.assertEqual(quora.iso_time(value), "")

    def test_deleted_spans_are_not_report_text_or_images(self):
        body, images = quora.qtext({"sections": [{"spans": [
            {"text": "Current text"},
            {"text": "Deleted claim", "modifiers": {"is_deleted": True,
                "image": "https://qph.cf2.quoracdn.net/deleted.webp"}},
        ]}]})
        self.assertEqual(body, "Current text")
        self.assertEqual(images, [])

    def test_wrong_answer_search_snippet_and_missing_json_fail(self):
        for html, url in [((FIX / "answer.html").read_text(), ANSWER + "-2"),
                          ((FIX / "search.html").read_text(), ANSWER), ("<html>preview only</html>", ANSWER)]:
            with self.assertRaises(WorkerError) as error:
                quora.parse_detail(html, url)
            self.assertEqual(error.exception.kind, "parse")

    def test_restricted_deleted_and_empty_content_fail_distinctly(self):
        row = quora.page_data((FIX / "answer.html").read_text(), "answer")
        for changes, kind in [({"viewerHasAccess":False}, "restricted"), ({"isDeleted":True}, "unavailable"),
                              ({"content":"{}"}, "parse")]:
            with self.assertRaises(WorkerError) as error:
                quora.clean_entity({**row, **changes}, detail=True)
            self.assertEqual(error.exception.kind, kind)

    def test_url_canonicalization_and_boundary(self):
        self.assertEqual(quora.canonical_url(ANSWER + '?share=1#ref'), ANSWER)
        self.assertEqual(quora.canonical_url(ANSWER.replace('www.', '')), ANSWER)
        a = 'https://www.quora.com/Driver’s-car/answer/Test'
        self.assertEqual(quora.canonical_url(a), quora.canonical_url(a.replace('’','%E2%80%99')))
        for url in ['https://evilquora.com/Q/answer/A', 'https://www.quora.com:22/Q/answer/A',
                    'https://u:p@www.quora.com/Q/answer/A', 'https://www.quora.com/Q',
                    'https://www.quora.com/Q%2fadmin/answer/A', 'https://help.quora.com/article',
                    'https://www.quora.com/../answer/A', 'http://www.quora.com/Q/answer/A']:
            with self.assertRaises(ValidationError):
                QuoraReadRequest(request_id='boundary-test', url=url)


class QuoraSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.s = QuoraSession(Path(self.temp.name), nas_proxy='http://localhost:7899')
        self.s.state['paused'] = False
        self.s.browser_alive = lambda: True
        self.s.activate_page = AsyncMock()
        self.s.action_gap = 0

    async def asyncTearDown(self):
        await self.s.close()
        self.temp.cleanup()

    async def test_search_failure_only_pauses_search(self):
        self.s.perform_search = AsyncMock(side_effect=WorkerError('parse','结构变化'))
        with self.assertRaises(WorkerError):
            await self.s.search(SearchRequest(platform='quora',request_id='search-failure',query='driver'))
        self.assertFalse(self.s.state['paused'])
        self.assertTrue(self.s.state['operations']['search']['paused'])
        self.s.perform_read = AsyncMock(return_value={'content':{}})
        await self.s.read(QuoraReadRequest(request_id='detail-allowed',url=ANSWER))

    async def test_restricted_content_does_not_pause_session_or_read(self):
        self.s.perform_read = AsyncMock(side_effect=WorkerError('restricted','订阅内容'))
        with self.assertRaises(WorkerError):
            await self.s.read(QuoraReadRequest(request_id='restricted-one',url=ANSWER))
        self.assertFalse(self.s.state['paused'])
        self.assertEqual(self.s.state['operations'], {})

    async def test_risk_stops_both_without_another_request(self):
        self.s.perform_search = AsyncMock(side_effect=WorkerError('risk','平台验证'))
        with self.assertRaises(WorkerError):
            await self.s.search(SearchRequest(platform='quora',request_id='risk-search',query='driver'))
        self.s.perform_read = AsyncMock()
        with self.assertRaises(WorkerError):
            await self.s.read(QuoraReadRequest(request_id='read-after-risk',url=ANSWER))
        self.s.perform_read.assert_not_awaited()

    async def test_request_accounting_does_not_charge_assets_or_suggestions(self):
        def request(url,kind='document',body=None):
            return SimpleNamespace(url=url,resource_type=kind,post_data=body)
        self.s.request_seen(request('https://www.quora.com/search?q=driver'))
        self.s.request_seen(request(ANSWER))
        self.s.request_seen(request('https://www.quora.com/graphql/gql_para_POST','xhr',json.dumps({'queryName':'SiteSearchBarQuery'})))
        self.s.request_seen(request('https://qph.cf2.quoracdn.net/image.jpg','image'))
        self.assertEqual(self.s.today_count(),2)
        self.assertEqual(len(self.s.state['aux_hits']),1)
        self.assertEqual(self.s.costs()['channels']['browser']['operations']['read'],1)

    async def test_login_wall_403_is_login_not_risk(self):
        self.s.page = SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(status=403)),
                                      evaluate=AsyncMock(return_value={'login_wall':True}))
        with self.assertRaises(WorkerError) as error:
            await self.s.navigate(ANSWER)
        self.assertEqual(error.exception.kind,'login')
        self.s.page = None

    async def test_unexplained_403_is_denied_and_records_safe_query_metadata(self):
        request=SimpleNamespace(url='https://www.quora.com/graphql/gql_para_POST',resource_type='xhr',
                                post_data=json.dumps({'queryName':'AnswerPageFooterLoaderQuery','variables':{'private':'never-log'}}))
        self.s.response_seen(SimpleNamespace(url=request.url,request=request,status=403,headers={}))
        self.assertEqual(self.s.state['reason_kind'],'denied')
        self.assertTrue(self.s.state['paused'])
        records=self.s.status()['recent_refusals']
        self.assertEqual(records[-1]['query_name'],'AnswerPageFooterLoaderQuery')
        self.assertNotIn('never-log',json.dumps(records))
        self.s.pause('滚动预算不足','rate')
        self.assertEqual(self.s.state['reason_kind'],'denied')
        with self.assertRaises(WorkerError) as error: self.s.check_paused()
        self.assertEqual(error.exception.kind,'denied')

    async def test_challenge_and_remote_rate_keep_both_operations_paused(self):
        request=SimpleNamespace(url='https://www.quora.com/graphql/gql_para_POST',resource_type='xhr',post_data='{}')
        for status,headers in [(429,{'retry-after':'120'}),(403,{'cf-mitigated':'challenge'})]:
            self.s.response_seen(SimpleNamespace(url=request.url,request=request,status=status,headers=headers))
            self.assertEqual(self.s.state['reason_kind'], 'remote_rate' if status == 429 else 'risk')
            for op in ('search', 'read'):
                self.assertFalse(self.s.operation_status(op)['ok'])
            if status == 429:
                self.assertIn('retry_at', self.s.state['first_fault'])

    async def test_action_denial_stops_both_operations(self):
        self.s.perform_search=AsyncMock(side_effect=WorkerError('denied','HTTP 403'))
        with self.assertRaises(WorkerError):
            await self.s.search(SearchRequest(platform='quora',request_id='denied-search',query='driver'))
        self.assertTrue(self.s.state['paused'])
        self.assertEqual(self.s.state['operations'],{})
        self.s.perform_read=AsyncMock()
        with self.assertRaises(WorkerError):
            await self.s.read(QuoraReadRequest(request_id='denied-read',url=ANSWER))
        self.s.perform_read.assert_not_awaited()
