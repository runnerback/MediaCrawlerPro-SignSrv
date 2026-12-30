"""Bridge 定时调用本机入口。只用已有会话和预算，按真实业务需求复核。"""
import asyncio
import time
import uuid
from datetime import datetime

from .accounting import TZ
from .capacity import check_memory
from .models import QuoraDiagnoseRequest, WorkerError

DEMAND_TTL = 12 * 3600
TRANSIENT_WAIT = 1800
ATTEMPT_GAP = 6 * 3600
PROTECTED = {"risk", "denied", "login"}
RECHECKABLE = {"network", "parse"}


class QuoraWatch:
    def note_business_request(self):
        self.state["quora_business_at"] = time.time()
        self.save()

    def observe_page_response(self, response):
        # 只监听已有工作标签自己的正常顶层导航，不主动加载页面，也不采信子框架或旧页面。
        if (not self.state.get("paused") or response.request.resource_type != "document"
                or self.any_params(response.request) is None or not self.page
                or response.request.frame != self.page.main_frame):
            return
        if response.status == 200 and response.headers.get("cf-mitigated") != "challenge":
            if not self.busy:
                self.quora_page_ok_at = time.time()
        elif response.status in (401, 403, 429) or response.headers.get("cf-mitigated") == "challenge":
            self.quora_page_ok_at = 0
            kinds = {401: "login", 403: "denied", 429: "remote_rate"}
            kind = "risk" if response.headers.get("cf-mitigated") == "challenge" else kinds[response.status]
            self.pause(f"Quora 专用窗口页面返回 HTTP {response.status}，保持暂停", kind)

    def paused_operations(self):
        return {op: fault.copy() for op, fault in self.state["operations"].items() if fault.get("paused")}

    def recovery_plan(self, now):
        """定时器与只读状态共用判断。查询状态不会打开窗口或发起请求。"""
        diagnosis = self.state.get("quora_diagnosis") or {}
        ops = self.paused_operations()
        if not self.state.get("paused") and not ops:
            verified = diagnosis.get("request_id") if diagnosis.get("automatic") and diagnosis.get("restored") else None
            return {"state": "healthy", "verified_id": verified}
        if not 8 <= datetime.fromtimestamp(now, TZ).hour < 22 or not 0 <= now - self.state.get("quora_business_at", 0) <= DEMAND_TTL:
            return {"state": "outside_window_or_no_demand"}
        if self.busy or self.read_queued:
            return {"state": "busy"}
        if self.state.get("remote_wait_until", 0) > now:
            return {"state": "platform_wait", "retry_at": self.state["remote_wait_until"]}
        if any(op not in ("search", "read") or f.get("kind") not in RECHECKABLE for op, f in ops.items()):
            return {"state": "inspect_operation"}
        kind = self.state.get("reason_kind") if self.state.get("paused") else "network"
        first = (self.state.get("first_fault") or {}) if self.state.get("paused") else {}
        guarded_at = self.state.get("quora_protection_at", 0)
        protected = kind in PROTECTED or first.get("kind") in PROTECTED or bool(guarded_at)
        if self.recovery_proof_valid():
            return {"state": "confirm"}
        last = self.state.get("quora_auto_attempt_at", 0)
        if last and now - last < ATTEMPT_GAP:
            return {"state": "backoff", "retry_at": last + ATTEMPT_GAP}
        if protected or kind == "session":
            boundary = max(guarded_at, first.get("at") or 0, last)
            if not self.browser_alive() or not boundary < self.quora_page_ok_at <= now:
                return {"state": "await_new_page"}
        elif kind in RECHECKABLE or kind == "remote_rate":
            since = max([first.get("at") or 0, self.state.get("quora_rate_at", 0)] + [f.get("at", 0) for f in ops.values()])
            no_retry_after = self.state.get("remote_wait_until", 0) <= since
            wait = ATTEMPT_GAP if kind == "remote_rate" and no_retry_after else TRANSIENT_WAIT
            if not since:
                return {"state": "inspect_session"}
            if now - since < wait:
                return {"state": "backoff", "retry_at": since + wait}
        else:
            return {"state": "inspect_session"}
        return {"state": "ready"}

    def recheck_status(self):
        plan = self.recovery_plan(time.time())
        pending = {op: {"kind": f.get("kind"), "at": f.get("at")} for op, f in self.paused_operations().items()}
        last = getattr(self, "_last_check", None)
        return {"state": plan["state"], "retry_at": plan.get("retry_at"), "pending": pending,
                "browser_open": self.browser_alive(), "last_check": last}

    async def _inspect_current_page(self):
        # 只读原标签上的登录标记和可见验证。登录正常本身不能解除拒绝访问的保护。
        try:
            async with asyncio.timeout(5):
                await self.login_state()
            return "logged_in"
        except WorkerError as error:
            return {"risk": "verification", "login": "login"}.get(error.kind, "unknown")
        except Exception:
            return "unknown"

    async def check_recovery(self):
        try:
            result = await self._check_recovery()
        except WorkerError as exc:
            self._last_check = {"at": time.time(), "state": "failed", "kind": exc.kind}
            raise
        self._last_check = {"at": time.time(), "state": result["state"]}
        if "page" in result:
            self._last_check["page"] = result["page"]
        return result

    async def _check_recovery(self):
        plan = self.recovery_plan(time.time())
        if plan["state"] == "await_new_page" and self.browser_alive():
            return {**plan, "page": await self._inspect_current_page()}
        if plan["state"] == "confirm":
            diagnosis = self.state["quora_diagnosis"]
            try:
                self.busy = True
                await self._confirm_recovery(automatic=True)
            except WorkerError as error:
                self.recovery_proof = None
                self.pause(error.message, error.kind)
                return {"state": "proof_invalid", "reason": error.message}
            else:
                diagnosis.update(automatic=True, restored=True)
                self.save()
                return {"state": "restored", "verified_id": diagnosis["request_id"]}
            finally:
                self.busy = False
        if plan["state"] != "ready":
            return plan
        try:
            check_memory()
            report = await self.diagnose(QuoraDiagnoseRequest(request_id="auto-" + uuid.uuid4().hex,
                                confirmed=True, query="Tesla FSD", restore_on_success=True), automatic=True)
        except WorkerError as error:
            if error.kind in ("gap", "quota", "rate", "local_resource"):
                return {"state": "capacity_wait", "reason": error.message}
            raise
        return {"state": "restored", "verified_id": report["request_id"]}
