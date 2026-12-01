"""用本次一周筛选的真实响应确认对应搜索故障，详情由业务读取独立验证。"""
import asyncio
import logging
import time
import uuid
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlsplit

from .douyin import matches, parse_response, search_params
from .models import DyDiagnoseRequest, WorkerError

HINT_TTL = 300


# 记录原工作页上「一周内」筛选的最近一次真实点击。仅存时间，页面跳转会清除。
MANUAL_FILTER_LISTENER = """(() => {
  let lastClick = 0;
  document.addEventListener('click', event => {
    if (event.isTrusted && event.composedPath().slice(0, 5).some(el =>
        el instanceof Element && el.textContent.trim() === '一周内')) {
      lastClick = performance.timeOrigin + event.timeStamp;
    }
  }, true);
  Object.defineProperty(window, '__dyReportFilterClick', {get: () => lastClick});
})()"""


class DouyinRecovery:
    def _dy_search_fault(self):
        first = self.state.get("first_fault") or {}
        return (self.platform == "dy" and self.state.get("paused") and not self.state.get("dy_manual_hold") and first.get("at")
                and first.get("source") == "browser" and first.get("operation") == "search"
                and first.get("kind") == self.state.get("reason_kind") == "risk"
                and first.get("error") == self.state.get("reason") == "抖音搜索要求人工验证")

    @staticmethod
    async def _fresh_response(response, since):
        try:
            server_time = parsedate_to_datetime(response.headers["date"]).timestamp()
            started = response.request.timing["startTime"]
            if (response.from_service_worker or response.headers.get("age", "0") != "0"
                    or started < since * 1000 or not int(started / 1000) <= server_time <= time.time() + 5):
                return False
            if "no-store" in {v.strip() for v in response.headers.get("cache-control", "").lower().split(",")}:
                return True
            # 可缓存响应还要看到这次完整的网络传输。只读 Chrome 已有资源计时，不刷新页面。
            async with asyncio.timeout(8):
                await response.finished()
                return await response.request.frame.evaluate("""([url, start]) =>
                    performance.getEntriesByName(url).some(e =>
                      Math.abs(performance.timeOrigin + e.startTime - start) < 5 &&
                      !e.deliveryType && e.responseStatus === 200 && e.encodedBodySize > 0 &&
                      e.transferSize >= e.encodedBodySize)""", [response.url, started])
        except Exception:
            return False

    def _confirm_dy_search(self, proof, generation):
        if not self._dy_search_fault() or generation != self.state["fault_generation"]:
            raise WorkerError("session", "当前暂停与本次搜索证明不匹配", blocked=True)
        previous = self.state
        first = previous["first_fault"]
        if not max(first["at"], previous.get("fault_changed_at", 0)) <= proof["started_at"] <= proof["finished_at"]:
            raise WorkerError("gap", "搜索响应早于最近一次故障", blocked=True)
        search_fault = previous["operations"].get("search", {})
        if search_fault.get("paused") and (search_fault.get("kind") not in ("network", "ui", "parse")
                or not 0 < search_fault.get("at", 0) < proof["started_at"]):
            raise WorkerError("session", "另有搜索暂停尚待确认", blocked=True)
        confirmed = {**proof, "restored": True, "operation": "search", "channel": "browser",
                     "fault_at": first["at"], "generation": generation}
        self.state = {**previous, "last_fault": first, "paused": False, "reason_kind": "",
                      "operations": {op: state for op, state in previous["operations"].items() if op != "search"},
                      "reason": "抖音一周筛选已验证，详情等待实际读取", "dy_diagnosis": confirmed}
        del self.state["first_fault"]
        try:
            self.save()
        except OSError:
            self.state = previous
            raise
        return confirmed

    async def observe_manual_result(self, response, generation, fault_at):
        # 被动观察原页。普通搜索仅作为下次业务可复核的信号，本身不能解除一周筛选的暂停。
        def current():
            return not self.busy and self._dy_search_fault() and self.state["fault_generation"] == generation

        try:
            if not current() or response.status != 200 or response.from_service_worker:
                return
            request = response.request
            params = search_params(request.url) or {}
            query = (params.get("keyword") or [""])[0]
            started = request.timing["startTime"]
            week = matches(request.url, query, 7)
            if (not query or not (week or matches(request.url, query, 0)) or request.frame != self.page.main_frame
                    or not -1 <= time.time() - started / 1000 <= HINT_TTL):
                return
            last = self.state.get("dy_diagnosis") or {}
            if last.get("started_at", 0) <= started / 1000 <= last.get("finished_at", 0):
                return
            # 缓存命中不能证明服务端已恢复。请求与响应日期都必须属于本次故障之后。
            if not await self._fresh_response(response, max(fault_at, self.state.get("fault_changed_at", 0))):
                return
            async with asyncio.timeout(12):
                if week:
                    clicked = await self.page.evaluate("() => window.__dyReportFilterClick || 0")
                    if last.get("started_at", 0) <= clicked / 1000 <= last.get("finished_at", 0):
                        return
                    if not fault_at * 1000 < clicked <= started + 1 or started - clicked > 15000:
                        return
                result = parse_response(await response.body(), 20)
                await self.login_state()
            page_url = urlsplit(self.page.url)
            if (not current() or not result["data"] or page_url.hostname != "www.douyin.com"
                    or unquote(page_url.path).rstrip("/") != "/search/" + query
                    or response.request.frame != self.page.main_frame):
                return
            self.check_remote_wait()
            self.check_budget(0)
        except WorkerError as error:
            if current() and error.kind in ("login", "risk", "denied", "remote_rate"):
                self.dy_search_hint = None
                self.pause(error.message, error.kind, operation="search")
            return
        except Exception:
            # 页面关闭、验证、空数据及协议异常都不能形成成功证明。
            return

        if not week:
            self.dy_search_hint = (generation, started / 1000, self.page, self.page.url)
            return
        proof = {"request_id": uuid.uuid4().hex, "source": "manual_search", "status": "passed",
                 "started_at": started / 1000, "finished_at": time.time(), "search_count": len(result["data"]), "publish_days": 7}
        try:
            self._confirm_dy_search(proof, generation)
        except WorkerError:
            return
        except OSError:
            logging.getLogger(__name__).error("人工搜索恢复证明未能保存，抖音仍暂停")

    def can_verify_dy_business_search(self, req):
        hint = self.dy_search_hint
        return (req.publish_days == 7 and hint and not self.busy and self._dy_search_fault()
                and self.browser_alive() and hint[2:] == (self.page, self.page.url) and hint[0] == self.state["fault_generation"]
                and 0 <= time.time() - hint[1] <= HINT_TTL)

    async def verify_dy_business_search(self, req):
        diagnosis = DyDiagnoseRequest(confirmed=True, **req.model_dump())
        _, result = await self._diagnose_dy(diagnosis, business=True)
        return result

    async def diagnose(self, req):
        report, _ = await self._diagnose_dy(req)
        return report

    async def _diagnose_dy(self, req, *, business=False):
        self.check_remote_wait()
        if self.platform != "dy":
            raise WorkerError("unsupported", "此诊断只用于抖音")
        if self.busy:
            raise WorkerError("gap", "浏览器有在途任务，不能启动诊断")
        if not self.state.get("paused"):
            raise WorkerError("session", "诊断仅用于暂停中的抖音会话")
        if req.restore_on_success and not self._dy_search_fault():
            raise WorkerError("session", "此暂停需由对应通道确认，或先解除人工暂停", blocked=True)
        self.check_start_backoff()
        self.check_budget(6)
        now = time.time()
        requests = [r for r in self.state.get("requests", []) if r[1] > now - 86400]
        if any(r[0] == req.request_id for r in requests):
            raise WorkerError("gap", "这次诊断已执行或中断，不重复请求")
        if now - self.state.get("last_started", 0) < self.action_gap:
            raise WorkerError("gap", "浏览器动作间隔未到")
        self.state["requests"] = requests + [[req.request_id, now]]
        self.state["last_started"] = now
        self.state["diagnostic"] = {"phase": "recovery_start", "search_requests": 0}
        self.dy_search_hint = None
        report = {"request_id": req.request_id, "started_at": now, "status": "running", "source": "business_search" if business else "diagnosis",
                  "restored": False, "restore_on_success": req.restore_on_success}
        self.state["dy_diagnosis"] = report
        self.busy = self.active = True
        self.active_operation = "search"
        self.budget_error = None
        generation = self.state.get("fault_generation", 0)
        try:
            self.save()
            async with asyncio.timeout(75):
                if not self.browser_alive():
                    await self.start_browser(automatic=False)
                else:
                    await self.activate_page()
                await self.login_state()
                self.check_budget(6)
                async with asyncio.timeout(38):
                    result = await self.perform_search(req)
                    # 给已发后台响应短暂收尾时间；不额外发搜索或详情请求。
                    await asyncio.sleep(2)
                    await self.login_state()
                if self.budget_error:
                    raise self.budget_error
                self.check_budget(0)
                self.check_remote_wait()
                if generation != self.state.get("fault_generation", 0):
                    raise WorkerError("risk", "诊断期间出现新的会话故障，保持暂停")
                rows = result.get("data", [])
                if result.get("status_code") != 0 or not rows:
                    raise WorkerError("parse", "诊断未获得有效搜索结果，保持暂停")
                report.update(status="passed", search_count=len(rows), publish_days=req.publish_days,
                              visible_verification=False, finished_at=time.time())
                if req.restore_on_success:
                    return self._confirm_dy_search(report, generation), result
                return report, result
        except asyncio.CancelledError:
            report.update(status="cancelled", error="诊断取消或断开，保持暂停")
            await self.close_browser()
            raise
        except WorkerError as error:
            report.update(status="failed", kind=error.kind, error=error.message)
            if not error.blocked:
                self.pause(error.message, error.kind, operation="search")
                if error.kind == "remote_rate":
                    self.record_remote_wait(error.fault)
            raise
        except Exception as error:
            # 不保存 Playwright 异常原文（可能包含签名 URL）。
            report.update(status="failed", kind="network", error=f"抖音诊断失败（{type(error).__name__}），保持暂停")
            self.pause(report["error"], "network", operation="search")
            raise WorkerError("network", report["error"]) from error
        finally:
            report.setdefault("finished_at", time.time())
            self.active = self.busy = False
            self.active_operation = None
            if self.state.get("dy_diagnosis") is report:
                self.save()
