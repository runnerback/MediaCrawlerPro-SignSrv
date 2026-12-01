"""Bridge 定时调用本机入口。只用已有会话和预算，按真实业务需求复核。"""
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

    async def check_recovery(self):
        now = time.time()
        diagnosis = self.state.get("quora_diagnosis") or {}
        ops = {op: fault for op, fault in self.state["operations"].items() if fault.get("paused")}
        if not self.state.get("paused") and not ops:
            verified = diagnosis.get("request_id") if diagnosis.get("automatic") and diagnosis.get("restored") else None
            return {"state": "healthy", "verified_id": verified}
        if not 8 <= datetime.fromtimestamp(now, TZ).hour < 22 or not 0 <= now - self.state.get("quora_business_at", 0) <= DEMAND_TTL:
            return {"state": "outside_window_or_no_demand"}
        if self.busy or self.read_queued:
            return {"state": "busy"}
        if self.state.get("remote_wait_until", 0) > now:
            return {"state": "platform_wait"}
        if any(f.get("kind") != "network" for f in ops.values()):
            return {"state": "inspect_operation"}
        kind = self.state.get("reason_kind") if self.state.get("paused") else "network"
        first = (self.state.get("first_fault") or {}) if self.state.get("paused") else {}
        guarded_at = self.state.get("quora_protection_at", 0)
        protected = kind in PROTECTED or first.get("kind") in PROTECTED or bool(guarded_at)
        if self.recovery_proof_valid() and self.state.get("paused") and not ops:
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
        last = self.state.get("quora_auto_attempt_at", 0)
        if last and now - last < ATTEMPT_GAP:
            return {"state": "backoff"}
        if protected or kind == "session":
            boundary = max(guarded_at, first.get("at") or 0, last)
            if not self.browser_alive() or not boundary < self.quora_page_ok_at <= now:
                return {"state": "await_new_page"}
        elif kind in ("network", "remote_rate"):
            since = max([first.get("at") or 0, self.state.get("quora_rate_at", 0)] + [f.get("at", 0) for f in ops.values()])
            no_retry_after = self.state.get("remote_wait_until", 0) <= since
            wait = ATTEMPT_GAP if kind == "remote_rate" and no_retry_after else TRANSIENT_WAIT
            if not since or now - since < wait:
                return {"state": "backoff"}
        else:
            return {"state": "inspect_session"}
        try:
            check_memory()
            report = await self.diagnose(QuoraDiagnoseRequest(request_id="auto-" + uuid.uuid4().hex,
                                confirmed=True, query="Tesla FSD", restore_on_success=True), automatic=True)
        except WorkerError as error:
            if error.kind in ("gap", "quota", "rate", "local_resource"):
                return {"state": "capacity_wait", "reason": error.message}
            raise
        return {"state": "restored", "verified_id": report["request_id"]}
