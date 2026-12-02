"""小红书详情瞬态故障的有限退避；有新任务才探测，平台验证绝不自动解锁。"""
import copy
import math
import time

from .models import WorkerError

READ_BACKOFF = (60, 180)
FAILURE_LIMIT = 3


def filter_fault(fault):
    phases = ("open_filter", "select_filter")
    return fault.get("required_evidence") == "filtered_search" or any(
        row.get("phase") in phases or any(phase in row.get("error", "") for phase in phases)
        for row in (fault, fault.get("first_fault") or {}))


class XhsReadRecovery:
    def migrate_read_timeout(self):
        fault = self.state["operations"].get("read", {})
        if fault.get("recovery") == "next_task" and fault.get("failures", 0) >= FAILURE_LIMIT:
            fault.update(recovery="operator_review")
            fault.pop("retry_at", None)
            self.save()
        search = self.state["operations"].get("search", {})
        if (search.get("paused") and search.get("kind") == "ui" and not search.get("recovery")
                and any(p in search.get("error", "") for p in ("open_filter", "select_filter"))):
            search.update(recovery="next_task", failures=1, retry_at=search["at"] + READ_BACKOFF[0])
            self.save()
        # 只迁移已知的旧打开详情超时；未知故障、解析漂移及会话暂停不放行。
        if (fault.get("paused") and fault.get("kind") == "network"
                and "open_note，TimeoutError" in fault.get("error", "")
                and not fault.get("recovery") and "retry_at" not in fault):
            fault.update(recovery="next_task", failures=1, retry_at=fault["at"] + READ_BACKOFF[0],
                         first_fault=copy.deepcopy(fault), phase="open_note")
            self.save()

    def pause(self, reason, kind="session", operation=None, *, source="browser"):
        previous = copy.deepcopy(self.state["operations"].get(operation, {}))
        super().pause(reason, kind, operation, source=source)
        if operation not in ("read", "search") or kind not in ("network", "ui"):
            return
        fault = self.state["operations"][operation]
        failures = previous.get("failures", 0) + 1
        fault.update(diagnostic=copy.deepcopy(self.state.get("diagnostic", {})), failures=failures, first_fault=previous.get("first_fault") or previous or copy.deepcopy(fault),
                     phase=self.state.get("diagnostic", {}).get("phase", "unknown"))
        if operation == "search" and (filter_fault(previous) or filter_fault(fault)):
            fault["required_evidence"] = "filtered_search"
        if failures >= FAILURE_LIMIT:
            fault.update(recovery="operator_review")
        else:
            fault.update(recovery="next_task", retry_at=time.time() + READ_BACKOFF[failures-1])
        self.save()

    def check_paused(self, required=0, operation=None):
        if operation in ("read", "search"):
            super().check_paused(required)
            fault = self.state["operations"].get(operation, {})
            if (fault.get("paused") and fault.get("kind") in ("network", "ui")
                    and fault.get("recovery") == "next_task" and fault.get("failures", 0) < FAILURE_LIMIT
                    and time.time() >= fault["retry_at"]):
                return
        return super().check_paused(required, operation)

    def operation_status(self, operation):
        status = super().operation_status(operation)
        if self.state.get("paused"):
            return {**status, "scope": "session"}
        fault = self.state["operations"].get(operation, {})
        if operation == "search" and filter_fault(fault):
            status["required_evidence"] = "filtered_search"
        if fault.get("recovery") == "next_task" and status.get("scope") != "session":
            left = max(0, math.ceil(fault["retry_at"] - time.time()))
            status.update(ok=False, kind=fault["kind"], error=fault["error"], fault=fault,
                          state="cooling_down" if left else "probe_pending", retry_after_sec=left,
                          recovery="next_task", blocked=bool(left))
        return status

    async def run_action(self, req, action, *, reserve, operation="search"):
        previous = copy.deepcopy(self.state["operations"].get(operation, {}))
        try:
            result = await super().run_action(req, action, reserve=reserve, operation=operation)
        except WorkerError as error:
            if error.kind in ("network", "ui") and not error.fault:
                error.fault = copy.deepcopy(self.state["operations"].get(operation))
            raise
        self.check_paused()
        fault = self.state["operations"].get(operation, {})
        if operation == "search" and result.get("coverage") == "first_page_only":
            return result
        if fault and fault != previous:
            raise WorkerError(fault["kind"], fault["error"], fault=fault)
        if fault.get("recovery") == "next_task":
            if operation == "search" and filter_fault(fault) and result.get("filter_applied") is not True:
                return result  # 普通搜索可以交付，原筛选故障等真正的筛选业务确认。
            if operation == "read" and (result.get("note") or {}).get("note_id") != req.note_id:
                raise WorkerError("parse", "小红书返回的笔记 ID 与请求不符", fault=fault)
            key = operation + "_recovery_history"
            history = self.state.setdefault(key, [])
            history.append({"fault": copy.deepcopy(fault), "recovered_at": time.time(), "request_id": req.request_id})
            self.state[key] = history[-10:]
            self.state["operations"].pop(operation, None)
            self.save()
        return result
