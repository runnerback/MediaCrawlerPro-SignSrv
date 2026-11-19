"""小红书详情瞬态故障的有限退避；有新任务才探测，平台验证绝不自动解锁。"""
import copy
import math
import time

from .models import WorkerError

READ_BACKOFF = (60, 180, 600)


class XhsReadRecovery:
    def migrate_read_timeout(self):
        fault = self.state["operations"].get("read", {})
        # 只迁移已知的旧打开详情超时；未知故障、解析漂移及会话暂停不放行。
        if (fault.get("paused") and fault.get("kind") == "network"
                and "open_note，TimeoutError" in fault.get("error", "")
                and "retry_at" not in fault):
            fault.update(recovery="next_task", failures=1, retry_at=fault["at"] + READ_BACKOFF[0],
                         first_fault=copy.deepcopy(fault), phase="open_note")
            self.save()

    def pause(self, reason, kind="session", operation=None, *, source="browser"):
        previous = copy.deepcopy(self.state["operations"].get("read", {}))
        super().pause(reason, kind, operation, source=source)
        if operation == "read" and kind in ("network", "ui"):
            fault = self.state["operations"]["read"]
            failures = previous.get("failures", 0) + 1
            fault.update(recovery="next_task", failures=failures,
                         retry_at=time.time() + READ_BACKOFF[min(failures - 1, len(READ_BACKOFF) - 1)],
                         first_fault=previous.get("first_fault") or previous or copy.deepcopy(fault),
                         diagnostic=copy.deepcopy(self.state.get("diagnostic", {})),
                         phase=self.state.get("diagnostic", {}).get("phase", "unknown"))
            self.save()

    def check_paused(self, required=0, operation=None):
        if operation == "read":
            # 即使详情退避结束，也必须先过会话级风险、登录及预算保护。
            super().check_paused(required)
            fault = self.state["operations"].get("read", {})
            if (fault.get("paused") and fault.get("kind") in ("network", "ui")
                    and fault.get("recovery") == "next_task" and time.time() >= fault["retry_at"]):
                return  # 仍保留故障；只有真正完成读取才标记正常。
        return super().check_paused(required, operation)

    def operation_status(self, operation):
        status = super().operation_status(operation)
        if self.state.get("paused"):
            return {**status, "scope": "session"}
        fault = self.state["operations"].get(operation, {})
        if operation == "read" and fault.get("recovery") == "next_task" and status.get("scope") != "session":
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
            if operation == "read" and error.kind in ("network", "ui") and not error.fault:
                error.fault = copy.deepcopy(self.state["operations"].get("read"))
            raise
        if operation == "read":
            self.check_paused()  # 后台拒绝不能被正文成功覆盖。
            fault = self.state["operations"].get("read", {})
            if fault and fault != previous:
                raise WorkerError(fault["kind"], fault["error"], fault=fault)
            if fault.get("recovery") == "next_task":
                history = self.state.setdefault("read_recovery_history", [])
                history.append({"fault": copy.deepcopy(fault), "recovered_at": time.time(),
                                "request_id": req.request_id})
                self.state["read_recovery_history"] = history[-10:]
                self.state["operations"].pop("read", None)
                self.save()
        return result
