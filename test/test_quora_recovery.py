"""暂停中的 Quora 核心诊断与精确辅助隔离；不访问平台。"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from pydantic import ValidationError
from tornado.testing import AsyncHTTPTestCase
from browser_worker.__main__ import application
from browser_worker.models import QuoraDiagnoseRequest, SearchRequest, WorkerError
from browser_worker.quora_runtime import QuoraSession

URL = 'https://www.quora.com/Question/answer/Author'

def refusal(session, name='AskQuestionStepQuery', status=403, challenge=True, path='/graphql/gql_para_POST'):
    request = SimpleNamespace(url='https://www.quora.com'+path, resource_type='xhr',
                              post_data=json.dumps({'queryName': name, 'variables': {'private': 'never-log'}}))
    session.response_seen(SimpleNamespace(url=request.url, request=request, status=status,
                                        headers={'cf-mitigated': 'challenge'} if challenge else {}))


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.s = QuoraSession(Path(self.temp.name), nas_proxy='http://localhost:7899')
        self.s.browser_alive = lambda: True
        self.s.action_gap = 0
        self.s.activate_page = AsyncMock()
        self.s.login_state = AsyncMock(return_value={'logged_in': True})
        self.s.perform_search = AsyncMock(return_value={'data': [{'id': 'answer-1', 'url': URL}]})
        self.s.perform_read = AsyncMock(return_value={'content': {'id': 'answer-1', 'body': 'Full answer', 'body_complete': True}})
        self.sleep = patch('browser_worker.quora_recovery.OBSERVE_SECONDS', 0)
        self.sleep.start()
        refusal(self.s)
        self.req = QuoraDiagnoseRequest(request_id='recovery-test', query='Tesla FSD', confirmed=True)

    async def asyncTearDown(self):
        self.sleep.stop()
        await self.s.close()
        self.temp.cleanup()

    async def test_auxiliary_challenge_requires_review_before_any_policy(self):
        self.assertTrue(self.s.state['paused'])
        self.assertEqual(self.s.status()['operations']['search']['fault_source'], 'auxiliary')
        self.assertIn('页面可能没有验证入口', self.s.state['reason'])
        self.assertNotIn('never-log', json.dumps(self.s.state))
        with self.assertRaises(WorkerError): await self.s.resume()

    async def test_diagnosis_keeps_pause_and_budget_then_explicit_resume_is_allowed(self):
        self.s.state['hits'] = [time.time()]
        original_hits = list(self.s.state['hits'])
        async def search(_):
            self.assertTrue(self.s.state['paused'])
            self.assertTrue(self.s.busy)
            with self.assertRaises(WorkerError):
                await self.s.search(SearchRequest(platform='quora', request_id='automatic-task', query='driver'))
            refusal(self.s)
            return {'data': [{'id': 'answer-1', 'url': URL}]}
        self.s.perform_search.side_effect = search
        report = await self.s.diagnose(self.req)
        self.assertEqual(report['status'], 'passed')
        self.assertTrue(self.s.state['paused'])
        self.assertEqual(self.s.state['hits'], original_hits)
        self.assertEqual(report['refusals'][0]['enforcement'], 'diagnostic')
        self.s.perform_read.assert_awaited_once()
        await self.s.resume()
        self.assertFalse(self.s.state['paused'])
        refusal(self.s)
        self.assertFalse(self.s.state['paused'])
        self.assertEqual(self.s.state['quora_auxiliary_warning']['enforcement'], 'observe_only')

    async def test_unknown_or_login_or_rate_never_uses_auxiliary_exception(self):
        cases = [('UnknownQuery',403,True), ('facebookAutoLogin_Query',403,True), ('SiteSearchBarQuery',403,True),
                 ('AskQuestionStepQuery',429,False), ('AskQuestionStepQuery',401,False), ('AskQuestionStepQuery',403,False)]
        for name,status,challenge in cases:
            self.s.state.update(paused=False, quora_auxiliary_policy={'version':1,'query_names':['AskQuestionStepQuery']})
            refusal(self.s,name,status,challenge)
            self.assertTrue(self.s.state['paused'], name)
            self.assertNotIn('quora_auxiliary_policy',self.s.state)

    async def test_core_refusal_during_search_prevents_read_and_resume(self):
        async def search(_):
            refusal(self.s, 'SearchResultsQuery')
            return {'data': [{'id': 'answer-1', 'url': URL}]}
        self.s.perform_search.side_effect = search
        with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.s.perform_read.assert_not_awaited()
        self.assertEqual(self.s.state['quora_diagnosis']['status'],'failed')
        with self.assertRaises(WorkerError): await self.s.resume()

    async def test_late_core_refusal_invalidates_passed_proof(self):
        await self.s.diagnose(self.req)
        refusal(self.s, 'AnswerPageQuery')
        with self.assertRaises(WorkerError): await self.s.resume()
        self.assertTrue(self.s.state['paused'])

    async def test_operator_can_confirm_within_the_same_diagnosis(self):
        result = await self.s.diagnose(self.req.model_copy(update={'restore_on_success': True}))
        self.assertTrue(result['restored'])
        self.assertFalse(self.s.state['paused'])
        self.assertFalse(self.s.busy)
        self.assertEqual(self.s.state['quora_auxiliary_policy']['diagnosis_id'], self.req.request_id)
        self.s.perform_search.assert_awaited_once()
        self.s.perform_read.assert_awaited_once()

    async def test_one_step_stops_on_any_new_auxiliary_refusal_including_during_confirmation(self):
        for when in ('search', 'confirm'):
            with self.subTest(when=when):
                async def login():
                    if when == 'confirm' and self.s.recovery_proof:
                        refusal(self.s)

                async def search(_):
                    if when == 'search':
                        refusal(self.s)
                    return {'data': [{'id':'answer-1','url':URL}]}

                self.s.login_state.side_effect = login
                self.s.perform_search.side_effect = search
                self.s.perform_read.reset_mock()
                req = self.req.model_copy(update={'restore_on_success':True, 'request_id':'recover-' + when})
                with self.assertRaisesRegex(WorkerError, '403'):
                    await self.s.diagnose(req)
                self.assertTrue(self.s.state['paused'])
                self.assertIsNone(self.s.recovery_proof)
                self.assertEqual(self.s.state['quora_diagnosis']['status'], 'failed')
                if when == 'search':
                    self.s.perform_read.assert_not_awaited()

    async def test_one_step_does_not_confirm_rate_limited_document(self):
        async def read(_):
            self.s.state['diagnostic']['documents'] = [{'host':'www.quora.com', 'status':429}]
            return {'content':{'id':'answer-1','body':'完整正文','body_complete':True}}
        self.s.perform_read.side_effect = read
        with self.assertRaisesRegex(WorkerError, '429'):
            await self.s.diagnose(self.req.model_copy(update={'restore_on_success':True}))
        self.assertTrue(self.s.state['paused'])
        self.assertIsNone(self.s.recovery_proof)

    async def test_pending_confirmation_tolerates_same_auxiliary_only(self):
        await self.s.diagnose(self.req)
        refusal(self.s)
        self.assertTrue(self.s.state['paused'])
        await self.s.resume()
        self.assertFalse(self.s.state['paused'])

    async def test_login_is_not_a_substitute_for_expired_or_missing_proof(self):
        with self.assertRaises(WorkerError): await self.s.resume()
        await self.s.diagnose(self.req)
        self.s.recovery_proof['finished_at'] = time.time()-301
        with self.assertRaises(WorkerError): await self.s.resume()

    async def test_restart_does_not_reuse_persisted_diagnosis_as_recovery_proof(self):
        await self.s.diagnose(self.req)
        await self.s.close()
        self.s = QuoraSession(Path(self.temp.name), nas_proxy='http://localhost:7899')
        self.s.browser_alive = lambda: True
        self.s.login_state = AsyncMock(return_value={'logged_in': True})
        with self.assertRaises(WorkerError): await self.s.resume()
        self.assertTrue(self.s.state['paused'])

    async def test_operation_resume_cannot_clear_session_pause(self):
        await self.s.diagnose(self.req)
        with self.assertRaises(WorkerError): await self.s.resume(operation='search')
        self.assertTrue(self.s.state['paused'])

    async def test_empty_search_never_reads_or_restores(self):
        self.s.perform_search.return_value = {'data': []}
        with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.s.perform_read.assert_not_awaited()
        self.assertTrue(self.s.state['paused'])

    async def test_preview_or_wrong_id_never_validates_read(self):
        for i,changes in enumerate([{'body_complete':False},{'id':'answer-2'},{'body':''}]):
            self.s.perform_read.return_value={'content':{'id':'answer-1','body':'Full answer','body_complete':True,**changes}}
            req=self.req.model_copy(update={'request_id':f'recovery-content-{i}'})
            with self.assertRaises(WorkerError): await self.s.diagnose(req)
            self.assertIsNone(self.s.recovery_proof)

    async def test_budget_rejection_and_busy_never_touch_browser(self):
        self.s.state['hits']=[time.time()]*90
        with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.s.perform_search.assert_not_awaited()
        self.s.state['hits']=[]
        self.s.busy=True
        with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.s.perform_search.assert_not_awaited()
        self.s.busy=False

    async def test_cancel_preserves_pause_and_releases_busy(self):
        self.s.perform_search.side_effect=asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError): await self.s.diagnose(self.req)
        self.assertTrue(self.s.state['paused'])
        self.assertFalse(self.s.busy)
        self.assertEqual(self.s.state['quora_diagnosis']['status'],'cancelled')

    async def test_request_id_is_not_replayed_and_max_length_is_supported(self):
        self.req=self.req.model_copy(update={'request_id':'x'*80})
        await self.s.diagnose(self.req)
        with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.s.perform_search.assert_awaited_once()

    async def test_cold_start_keeps_pause_and_stops_at_visible_challenge(self):
        self.s.browser_alive=lambda:False
        self.s.start_browser=AsyncMock(side_effect=WorkerError('risk','可见验证'))
        with self.assertRaises(WorkerError): await self.s.diagnose(self.req)
        self.s.start_browser.assert_awaited_once_with(automatic=False)
        self.s.perform_search.assert_not_awaited()
        self.assertTrue(self.s.state['paused'])


    def daytime(self):
        clock = patch('browser_worker.quora_watch.datetime')
        local = clock.start().fromtimestamp.return_value
        local.hour = 12
        self.addCleanup(clock.stop)
        return local

    async def test_watch_gates_real_demand_daylight_and_protected_session(self):
        clock = self.daytime()
        async def state():
            return (await self.s.check_recovery())['state']
        self.assertEqual(await state(), 'outside_window_or_no_demand')
        self.s.note_business_request()
        self.assertEqual(await state(), 'await_new_page')
        clock.hour = 23
        self.s.quora_page_ok_at = time.time()
        self.assertEqual(await state(), 'outside_window_or_no_demand')
        clock.hour = 12
        self.s.state['remote_wait_until'] = time.time() + 600
        self.assertEqual(await state(), 'platform_wait')
        self.s.perform_search.assert_not_awaited()
        self.s.state.pop('remote_wait_until')
        self.s.pause('已出现新的拒绝', 'denied')
        self.assertEqual(await state(), 'await_new_page')
        self.s.page = SimpleNamespace(main_frame=object())
        request = SimpleNamespace(url=URL, resource_type='document', frame=object())
        response = SimpleNamespace(url=URL, request=request, status=200, headers={})
        self.s.response_seen(response)
        self.assertEqual(await state(), 'await_new_page')
        request.frame = self.s.page.main_frame
        self.s.response_seen(response)
        self.assertEqual(await state(), 'restored')
        self.assertNotIn('quora_auxiliary_policy', self.s.state)
        status = await self.s.check_recovery()
        self.assertEqual(status['verified_id'], self.s.state['quora_diagnosis']['request_id'])
        self.s.perform_search.assert_awaited_once()
        self.s.perform_read.assert_awaited_once()

    async def test_watch_network_operation_waits_and_clears_only_proven_fault(self):
        self.daytime()
        self.s.state.update(paused=False, reason_kind='')
        self.s.state.pop('quora_protection_at')
        self.s.pause('network timeout', 'network', operation='read')
        self.s.note_business_request()
        self.assertEqual((await self.s.check_recovery())['state'], 'backoff')
        self.s.state['operations']['read']['at'] -= 1801
        self.s.busy = True
        self.assertEqual((await self.s.check_recovery())['state'], 'busy')
        self.s.busy = False
        self.assertEqual((await self.s.check_recovery())['state'], 'restored')
        self.assertTrue(self.s.operation_status('read')['ok'])

    def parse_fault(self, op="read", *, session=False):
        self.daytime()
        self.s.note_business_request()
        if not session:
            self.s.state.update(paused=False, reason_kind="")
            self.s.state.pop("quora_protection_at", None)
        self.s.pause("目标查询不唯一", "parse", operation=op)
        self.s.state["operations"][op]["at"] -= 3600

    async def test_old_read_parse_does_not_mask_session_protection(self):
        self.parse_fault(session=True)
        status = self.s.status()["recheck"]
        self.assertEqual(status["state"], "await_new_page")
        self.assertEqual(status["pending"]["read"]["kind"], "parse")
        self.assertEqual((await self.s.check_recovery())["state"], "await_new_page")
        self.s.perform_search.assert_not_awaited()
        self.s.quora_page_ok_at = time.time()
        self.assertEqual((await self.s.check_recovery())["state"], "restored")
        self.assertEqual(self.s.status()["recheck"]["last_check"]["state"], "restored")
        self.assertEqual(self.s.state["operations"], {})
        self.assertFalse(self.s.state["paused"])
        self.assertEqual(self.s.state["quora_diagnosis"]["released"], ["read"])

    async def test_parse_waits_then_diagnoses_without_session_failure(self):
        self.parse_fault()
        self.s.state["operations"]["read"]["at"] = time.time()
        self.assertEqual((await self.s.check_recovery())["state"], "backoff")
        self.s.state["operations"]["read"]["at"] -= 1801
        self.assertEqual((await self.s.check_recovery())["state"], "restored")
        self.assertTrue(self.s.operation_status("read")["ok"])

    async def test_passive_check_never_navigates_or_clears_protection(self):
        self.parse_fault(session=True)
        for kind, page in (("login", "login"), ("risk", "verification"), ("parse", "unknown"), (None, "logged_in")):
            self.s.login_state.side_effect = WorkerError(kind, "提示") if kind else None
            self.assertEqual((await self.s.check_recovery())["page"], page)
            self.assertEqual(self.s.status()["recheck"]["last_check"]["page"], page)
            self.assertTrue(self.s.state["paused"])
        self.s.perform_search.assert_not_awaited()
        self.s.perform_read.assert_not_awaited()

    async def test_open_only_fresh_homepage_can_start_a_new_check(self):
        self.parse_fault(session=True)
        await self.s.open()
        self.assertEqual(self.s.recovery_plan(time.time())["state"], "await_new_page")
        self.s.browser_alive = lambda: False
        async def start(**kwargs):
            self.s.browser_alive = lambda: True
        self.s.start_browser = start
        await self.s.open()
        self.assertEqual(self.s.recovery_plan(time.time())["state"], "ready")
        self.assertTrue(self.s.state["paused"])
        self.s.perform_search.assert_not_awaited()

    async def test_open_honors_platform_wait_before_loading_homepage(self):
        self.s.browser_alive = lambda: False
        self.s.start_browser = AsyncMock()
        self.s.state["remote_wait_until"] = time.time() + 300
        with self.assertRaises(WorkerError) as err:
            await self.s.open()
        self.assertEqual(err.exception.kind, "remote_rate")
        self.s.start_browser.assert_not_awaited()

    async def test_explicit_recovery_also_verifies_old_operation(self):
        self.parse_fault(session=True)
        report = await self.s.diagnose(self.req.model_copy(update={"restore_on_success": True}))
        self.assertTrue(report["restored"])
        self.assertEqual(self.s.state["operations"], {})
        self.assertEqual(report["read_id"], report["search_id"])

    async def test_wrong_detail_never_clears_session_or_read(self):
        self.parse_fault(session=True)
        self.s.quora_page_ok_at = time.time()
        self.s.perform_read.return_value["content"]["id"] = "wrong"
        with self.assertRaises(WorkerError):
            await self.s.check_recovery()
        self.assertIn("read", self.s.paused_operations())
        self.assertTrue(self.s.state["paused"])
        self.assertEqual(self.s.operation_status("search")["scope"], "session")
        self.assertEqual(self.s.status()["recheck"]["last_check"]["state"], "failed")

    async def test_operation_recheck_keeps_healthy_search_and_read_first_time(self):
        self.parse_fault()
        self.s.pause("搜索结构变化", "parse", operation="search")
        self.s.state["operations"]["search"]["at"] -= 3600
        before = self.s.paused_operations()["read"]
        self.s.perform_read.side_effect = WorkerError("parse", "缺少完整正文")
        with self.assertRaises(WorkerError):
            await self.s.check_recovery()
        self.assertFalse(self.s.state["paused"])
        self.assertTrue(self.s.operation_status("search")["ok"])
        self.assertEqual(self.s.paused_operations(), {"read": before})
        self.assertEqual(self.s.state["quora_diagnosis"]["released"], ["search"])
        self.assertEqual((await self.s.check_recovery())["state"], "backoff")

    async def test_new_site_search_refusal_wins_over_read_parse(self):
        self.parse_fault()
        async def denied(_):
            refusal(self.s, "SiteSearchBarQuery")
            raise WorkerError("parse", "missing")
        self.s.perform_read.side_effect = denied
        with self.assertRaises(WorkerError):
            await self.s.check_recovery()
        self.assertEqual(self.s.state["reason_kind"], "risk")
        self.assertIn("SiteSearchBarQuery", self.s.state["quora_diagnosis"]["error"])
        self.assertIn("read", self.s.paused_operations())
        self.assertNotIn("restored", self.s.state["quora_diagnosis"])

    async def test_new_operation_not_cleared_by_earlier_proof(self):
        self.parse_fault()
        await self.s.diagnose(self.req)
        self.s.state["operations"]["read"]["at"] = time.time()
        with self.assertRaises(WorkerError):
            await self.s.resume()
        self.assertIn("read", self.s.paused_operations())

    async def test_other_pause_stays_manual(self):
        self.parse_fault()
        self.s.pause("UI", "ui", operation="search")
        self.assertEqual((await self.s.check_recovery())["state"], "inspect_operation")
        self.s.perform_search.assert_not_awaited()

    async def test_watch_does_not_forget_new_challenge_or_retry_after_restart(self):
        self.daytime()
        self.s.note_business_request()
        self.s.quora_page_ok_at = time.time()
        async def failed(_):
            refusal(self.s, 'AnswerPageQuery')
            return {'data': [{'id': 'answer-1', 'url': URL}]}
        self.s.perform_search.side_effect = failed
        with self.assertRaises(WorkerError):
            await self.s.check_recovery()
        self.s.perform_read.assert_not_awaited()
        self.assertEqual((await self.s.check_recovery())['state'], 'backoff')
        await self.s.close()
        self.s = QuoraSession(Path(self.temp.name), nas_proxy='http://localhost:7899')
        self.assertEqual((await self.s.check_recovery())['state'], 'backoff')
        self.s.state['quora_auto_attempt_at'] -= 21601
        self.assertEqual((await self.s.check_recovery())['state'], 'await_new_page')

    async def test_watch_accepts_only_a_clean_fresh_existing_proof(self):
        self.daytime()
        self.s.note_business_request()
        await self.s.diagnose(self.req)
        self.assertEqual((await self.s.check_recovery())['state'], 'restored')
        self.s.perform_search.assert_awaited_once()
        refusal(self.s)
        async def search(_):
            refusal(self.s)
            return {'data': [{'id': 'answer-1', 'url': URL}]}
        self.s.perform_search.side_effect = search
        await self.s.diagnose(self.req.model_copy(update={'request_id': 'second-diagnosis'}))
        self.assertEqual((await self.s.check_recovery())['state'], 'proof_invalid')
        self.assertTrue(self.s.state['paused'])

    async def test_watch_honors_quora_rate_header_even_with_challenge(self):
        self.daytime()
        self.s.note_business_request()
        request = SimpleNamespace(url='https://www.quora.com/graphql/gql_para_POST', resource_type='xhr', post_data='{}')
        self.s.response_seen(SimpleNamespace(url=request.url, request=request, status=429,
                            headers={'retry-after':'7200', 'cf-mitigated':'challenge'}))
        self.s.quora_page_ok_at = time.time()
        self.assertEqual((await self.s.check_recovery())['state'], 'platform_wait')
        self.assertGreater(self.s.state['remote_wait_until'], time.time() + 7100)
        self.s.perform_search.assert_not_awaited()


class ApiTests(AsyncHTTPTestCase):
    def get_app(self):
        self.session=SimpleNamespace(platform='quora',diagnose=AsyncMock(return_value={'status':'passed'}))
        return application(self.session,'test-token')

    def test_diagnosis_is_authenticated_confirmed_and_quora_only(self):
        body={'platform':'quora','request_id':'api-diagnose','query':'driver','confirmed':True}
        def call(payload,token='test-token'):
            return self.fetch('/browser/v1/session/diagnose',method='POST',body=json.dumps(payload),headers={'Authorization':'Bearer '+token})
        self.assertEqual(call(body,'wrong').code,401)
        for change in [{'confirmed':False},{'platform':'dy'},{'url':URL},{'publish_days':0}]:
            self.assertEqual(call({**body,**change}).code,400)
        self.assertEqual(call(body).code,200)
        self.session.diagnose.assert_awaited_once()
