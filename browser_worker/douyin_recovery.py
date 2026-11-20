"""核对抖音人工筛选结果，并提供一次性人工诊断。"""
import asyncio
import logging
import time
import uuid
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urlsplit

from .douyin import matches, parse_response, search_params
from .models import WorkerError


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
    def _manual_search_fault(self):
        first = self.state.get("first_fault") or {}
        return (self.platform == "dy" and not self.busy and self.state.get("paused")
                and first.get("source") == "browser" and first.get("operation") == "search"
                and first.get("kind") == self.state.get("reason_kind") == "risk"
                and first.get("error") == self.state.get("reason") == "抖音搜索要求人工验证")

    async def observe_manual_result(self, response, generation, fault_at):
        # 只看暂停后在原工作页发起的一周筛选，不发请求。旧响应、预取及普通主页均不足以恢复。
        def current():
            return self._manual_search_fault() and self.state["fault_generation"] == generation

        try:
            if not current() or response.status != 200 or response.from_service_worker:
                return
            request = response.request
            params = search_params(request.url) or {}
            query = (params.get("keyword") or [""])[0]
            started = request.timing["startTime"]
            if (not query or not matches(request.url, query, 7) or request.frame != self.page.main_frame
                    or started / 1000 < fault_at):
                return
            # 缓存命中不能证明服务端已恢复。请求与响应日期都必须属于本次故障之后。
            date = response.headers.get("date")
            if not date or parsedate_to_datetime(date).timestamp() < int(fault_at) or response.headers.get("age", "0") != "0":
                return
            async with asyncio.timeout(12):
                clicked = await self.page.evaluate("() => window.__dyReportFilterClick || 0")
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
        except Exception:
            # 页面关闭、验证、空数据及协议异常都不能形成成功证明。
            return

        previous = self.state
        proof = {"request_id": uuid.uuid4().hex, "source": "manual_search", "status": "passed",
                 "restored": True, "finished_at": time.time(), "search_count": len(result["data"]), "publish_days": 7}
        self.state = {**previous, "last_fault": previous["first_fault"], "paused": False, "reason_kind": "",
                      "reason": "人工一周筛选已返回有效结果", "dy_diagnosis": proof}
        del self.state["first_fault"]
        try:
            self.save()
        except OSError:
            self.state = previous
            logging.getLogger(__name__).error("人工搜索恢复证明未能保存，抖音仍暂停")

    async def diagnose(self, req):
        self.check_remote_wait()
        if self.platform != "dy":
            raise WorkerError("unsupported", "此诊断只用于抖音")
        if self.busy:
            raise WorkerError("gap", "浏览器有在途任务，不能启动诊断")
        if not self.state.get("paused"):
            raise WorkerError("session", "诊断仅用于暂停中的抖音会话")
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
        report = {"request_id": req.request_id, "started_at": now, "status": "running", "restored": False}
        self.state["dy_diagnosis"] = report
        self.busy = self.active = True
        self.active_operation = "search"
        self.budget_error = None
        generation = self.state.get("fault_generation", 0)
        self.save()
        try:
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
                if generation != self.state.get("fault_generation", 0):
                    raise WorkerError("risk", "诊断期间出现新的会话故障，保持暂停")
                rows = result.get("data", [])
                if result.get("status_code") != 0 or not rows:
                    raise WorkerError("parse", "诊断未获得有效搜索结果，保持暂停")
                report.update(status="passed", search_count=len(rows), publish_days=req.publish_days,
                              visible_verification=False, finished_at=time.time())
                if req.restore_on_success:
                    self.state["last_fault"] = self.state.pop("first_fault", None)
                    self.state.update(paused=False, reason_kind="", reason="抖音首屏及一周筛选诊断通过，已恢复")
                    self.state["operations"].pop("search", None)
                    report["restored"] = True
                return report
        except asyncio.CancelledError:
            report.update(status="cancelled", error="诊断取消或断开，保持暂停")
            await self.close_browser()
            raise
        except WorkerError as error:
            report.update(status="failed", kind=error.kind, error=error.message)
            self.pause(error.message, error.kind, operation="search")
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
            self.save()
