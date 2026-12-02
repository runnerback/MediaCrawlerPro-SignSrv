"""Quora 专用浏览器恢复诊断；保持自动队列暂停，证明核心能力后才能恢复。"""
import asyncio
import time

from .models import QuoraReadRequest, WorkerError

POLICY_VERSION = 1
PROOF_TTL = 300  # 运维确认有效期，不是平台安全频率。
OBSERVE_SECONDS = 3


class QuoraRecovery:
    def recovery_status(self):
        diagnosis = self.state.get("quora_diagnosis")
        if diagnosis:
            first = self.state.get("first_fault") or {}
            superseded = bool(self.state.get("paused") and first.get("at") and first["at"] > diagnosis.get("finished_at", 0))
            diagnosis = {**diagnosis, "superseded": superseded, "valid_for_recovery": self.recovery_proof_valid() and not superseded}
        return {"diagnosis": diagnosis,
                "auxiliary_warning": self.state.get("quora_auxiliary_warning"),
                "auxiliary_policy": self.state.get("quora_auxiliary_policy")}

    def recovery_proof_valid(self):
        proof = self.recovery_proof
        return bool(proof and proof["status"] == "passed" and time.time() - proof["finished_at"] <= PROOF_TTL
                    and proof["fatal_generation"] == self.fatal_generation and self.browser_alive())

    def diagnostic_checkpoint(self):
        if self.budget_error:
            raise self.budget_error
        attempt = self.state.get("quora_diagnosis") or {}
        if self.diagnostic_active and attempt.get("restore_on_success"):
            self.check_new_refusals(attempt["started_at"])
        self.check_budget(0)

    def check_new_refusals(self, started_at):
        for refusal in reversed(self.state.get("quora_refusals", [])):
            if refusal["at"] >= started_at:
                raise WorkerError(refusal["kind"], self.refusal_message(refusal))
        for doc in self.state.get("diagnostic", {}).get("documents", []):
            host = doc.get("host") or ""
            if (host == "quora.com" or host.endswith(".quora.com")) and doc.get("status") in (401, 403, 429):
                kind = {401: "login", 403: "denied", 429: "remote_rate"}[doc["status"]]
                raise WorkerError(kind, f"Quora 页面返回 HTTP {doc['status']}，保持暂停")

    async def diagnostic_step(self, operation, action):
        # 全程占用同一个 busy；间隔等待期间也不允许自动任务抢入。
        self.active_operation = operation
        delay = self.action_gap - (time.time() - self.state.get("last_started", 0))
        if delay > 0:
            await asyncio.sleep(delay)
        self.diagnostic_checkpoint()
        self.check_budget(8)
        self.state["last_started"] = time.time()
        self.save()
        async with asyncio.timeout(38):
            result = await action()
            await asyncio.sleep(OBSERVE_SECONDS)
            await self.login_state()
            self.diagnostic_checkpoint()
        return result

    async def diagnose(self, req, *, automatic=False):
        self.check_remote_wait()
        if self.busy or self.read_queued:
            raise WorkerError("gap", "Quora 有在途任务，不能启动诊断")
        operations = {op: fault.copy() for op, fault in self.state["operations"].items() if fault.get("paused")}
        if not self.state.get("paused") and not (automatic and operations):
            raise WorkerError("session", "一次性诊断仅用于暂停中的 Quora 会话")
        self.check_budget(16 if self.browser_alive() else 24)
        now = time.time()
        requests = [r for r in self.state.get("requests", []) if r[1] > now - 86400]
        if any(r[0] == req.request_id for r in requests):
            raise WorkerError("gap", "这次诊断已执行或中断，不重复请求")
        if now - self.state.get("last_started", 0) < self.action_gap:
            raise WorkerError("gap", "浏览器动作间隔未到，请等待后再诊断")
        if automatic:
            self.state["quora_auto_attempt_at"] = now
        self.state["requests"] = requests + [[req.request_id, now]]
        self.state.pop("quora_auxiliary_policy", None)
        self.recovery_proof = None
        self.busy = self.active = self.diagnostic_active = True
        self.budget_error = None
        self.state["diagnostic"] = {"phase": "recovery_start", "search_requests": 0}
        report = {"request_id": req.request_id, "started_at": now, "status": "running",
                  "restore_on_success": req.restore_on_success, "automatic": automatic}
        self.state["quora_diagnosis"] = report
        self.save()
        try:
            async with asyncio.timeout(150):
                # 人工诊断可开窗，但保留原暂停；平台登录／挑战检查仍正常执行。
                if not self.browser_alive():
                    self.state["last_started"] = time.time()
                    await self.start_browser(automatic=False)
                else:
                    await self.activate_page()
                await self.login_state()
                self.diagnostic_checkpoint()
                result = await self.diagnostic_step("search", lambda: self.perform_search(req))
                rows = result.get("data", [])
                report["search_count"] = len(rows)
                if not rows:
                    raise WorkerError("parse", "诊断搜索没有可读结果，不能据此恢复详情能力")
                target = rows[0]
                read_req = QuoraReadRequest(request_id=req.request_id[:70] + "_read", url=target["url"])
                result = await self.diagnostic_step("read", lambda: self.perform_read(read_req))
                content = result["content"]
                if content.get("id") != target["id"] or content.get("body_complete") is not True or not content.get("body", "").strip():
                    raise WorkerError("parse", "诊断正文不完整或内容身份不一致，保持暂停")
                report.update(status="passed", search_id=target["id"], read_id=content["id"], body_chars=len(content["body"]),
                              images=len(content.get("images", [])), body_complete=True, visible_verification=False,
                              finished_at=time.time(), fatal_generation=self.fatal_generation)
                self.recovery_proof = dict(report)
                if req.restore_on_success:
                    await self._confirm_recovery(automatic=automatic)
                    if automatic:
                        for op, fault in operations.items():
                            if fault.get("kind") == "network" and self.state["operations"].get(op) == fault:
                                del self.state["operations"][op]
                    report["restored"] = True
                return report
        except asyncio.CancelledError:
            report.update(status="cancelled", error="诊断调用取消或断开，保持暂停")
            self.recovery_proof = None
            await self.close_browser()
            raise
        except WorkerError as error:
            report.update(status="failed", kind=error.kind, error=error.message)
            self.recovery_proof = None
            self.pause(error.message, error.kind)
            if error.kind == "remote_rate":
                self.record_remote_wait(error.fault)
            raise
        except Exception as error:
            self.recovery_proof = None
            report.update(status="failed", kind="network", error=f"Quora 诊断失败（{type(error).__name__}），保持暂停")
            self.pause(report["error"], "network")
            raise WorkerError("network", report["error"]) from error
        finally:
            report["finished_at"] = time.time()
            report["refusals"] = [r for r in self.state.get("quora_refusals", []) if r["at"] >= now]
            report["documents"] = self.state.get("diagnostic", {}).get("documents", [])
            self.state["quora_diagnosis"] = report
            self.active = self.busy = self.diagnostic_active = False
            self.active_operation = None
            self.save()

    async def resume(self, operation=None):
        self.check_remote_wait()
        if operation:
            self.check_paused()
            return await super().resume(operation)
        if self.busy:
            raise WorkerError("gap", "Quora 诊断或任务仍在执行")
        await self._confirm_recovery()
        return self.status()

    async def _confirm_recovery(self, *, automatic=False):
        if not self.recovery_proof_valid():
            raise WorkerError("session", "Quora 需先完成一次性搜索与完整正文诊断；仅登录成功不能解除暂停")
        started_at = self.recovery_proof["started_at"]
        await self.login_state()
        self.diagnostic_checkpoint()
        if automatic:
            self.check_new_refusals(started_at)
        if not self.recovery_proof_valid():
            raise WorkerError("risk", "诊断后发生新故障或确认已过期，保持暂停")
        if not automatic:
            self.state["quora_auxiliary_policy"] = {"version": POLICY_VERSION, "query_names": ["AskQuestionStepQuery"],
                "validated_at": time.time(), "diagnosis_id": self.recovery_proof["request_id"]}
        else:
            self.state.pop("quora_auxiliary_policy", None)
            self.recovery_proof = None
        self.state.pop("quora_protection_at", None)
        self.state.pop("quora_rate_at", None)
        self.quora_page_ok_at = 0
        self.state.update(paused=False, reason_kind="", reason="搜索及完整正文诊断通过，已确认恢复")
        self.state.pop("quora_fault", None)
        if not automatic:
            self.save()
