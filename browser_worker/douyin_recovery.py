"""人工授权的一次性抖音搜索诊断；执行期间保持自动队列暂停。"""
import asyncio
import time

from .models import WorkerError


class DouyinRecovery:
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
