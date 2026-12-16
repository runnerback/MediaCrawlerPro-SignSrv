"""小红书登录证据及报告原位复核。只读取原窗口，业务试读沿用原请求与预算。"""
import asyncio
import time
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError

from .models import WorkerError


LOGIN_STATE = """() => {
    const s=window.__INITIAL_STATE__, unref=v=>v?.__v_isRef?v.value:v;
    const visible=e=>{
        const box=e.getBoundingClientRect();
        return !e.closest('[aria-hidden="true"]') && box.width>0 && box.height>0
            && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
    };
    const dialogs=document.querySelectorAll('.login-container,.login-modal,.login-dialog,[role="dialog"],[aria-modal="true"]');
    const loginDialog=[...dialogs].some(e=>{
        if (!visible(e)) return false;
        if (e.matches('.login-modal,.login-dialog')) return true;
        if (!/扫码登录|手机号登录|验证码登录|登录小红书|手机登录/.test(e.innerText)) return false;
        if (e.closest('[role="dialog"],[aria-modal="true"]')) return true;
        for (let p=e;p;p=p.parentElement) if (getComputedStyle(p).position==='fixed') return true;
        return false;
    });
    const flag=unref(s?.user?.loggedIn);
    const showLogin=unref(s?.login?.showLogin);
    return {ready:document.readyState, logged_in:typeof flag==='boolean'?flag:null,
            show_login:typeof showLogin==='boolean'?showLogin:null, dialog_visible:loginDialog,
            verification:!!unref(s?.login?.inAntiSpamChecking)||!!unref(s?.login?.inAntiSpamCheckLogin)};
}"""

PAGE_LOGIN = "小红书网页尚未登录"
PAGE_UNCERTAIN = "小红书页面登录信号尚不一致，等待报告在原窗口复核"
COOKIE_MISSING = "小红书专用浏览器没有登录会话"
REPORT_REDIRECT_TTL = 150  # 原报告解析短链及排队读详情的总预算；只有新报告才会重新检查。


def page_auth_fault(kind, reason, evidence):
    """只接纳能在原页重新核对的登录或可见验证。平台拒绝、限流及来源不明的暂停须另行确认。"""
    if kind == "login":
        return reason in (PAGE_LOGIN, PAGE_UNCERTAIN, COOKIE_MISSING) or bool(evidence.get("platform_refusal"))
    return kind == "risk" and evidence.get("verdict") == "verification" and not evidence.get("platform_refusal")


def login_verdict(sample):
    if sample["verification_visible"]:
        return "verification"
    if sample["verification"] or sample["ready"] != "complete" or sample["logged_in"] is None:
        return "uncertain"
    if sample["logged_in"] is False and (sample["dialog_visible"] or sample["session_present"] is False):
        return "login"
    if sample["logged_in"] and not sample["show_login"] and not sample["dialog_visible"]:
        return "ready" if sample["session_present"] else "uncertain"
    return "uncertain"


class XhsLoginRecovery:
    async def action_auth_error(self):
        if self.budget_error and self.budget_error.kind in ("login", "risk", "denied", "remote_rate"):
            return self.budget_error
        try:
            await asyncio.wait_for(self.login_state(), 2.5)
        except WorkerError as error:
            if error.kind in ("login", "risk"):
                return error
        except (TimeoutError, PlaywrightError):
            pass
        return None

    async def page_login_sample(self, page):
        if page is None or not self.browser_alive() or self.page is not page:
            raise WorkerError("session", "小红书原工作页已关闭或更换")
        if urlsplit(page.url).hostname != "www.xiaohongshu.com":
            raise WorkerError("parse", "小红书专用页面已离开支持的站点")
        sampled_at = time.time()
        raw, visible, session_present = {}, None, None
        try:
            raw = await page.evaluate(LOGIN_STATE)
            visible = await self.visible_verification()
            cookies = await self.context.cookies(self.cookie_origin)
            session_present = any(c["name"] == "web_session" and c["value"] for c in cookies)
        except PlaywrightError:
            if not self.browser_alive() or self.page is not page:
                raise WorkerError("session", "小红书原工作页已关闭或更换")
            # 页面导航过程中执行上下文可能刚被替换，未读到的信号保留为空。
        sample = {"at": sampled_at, "ready": raw.get("ready"), "logged_in": raw.get("logged_in"),
                  "show_login": raw.get("show_login"), "dialog_visible": raw.get("dialog_visible"),
                  "verification": raw.get("verification"), "verification_visible": visible, "session_present": session_present}
        self.last_login_page, self.last_login_sample = page, sample
        return sample

    async def login_state(self):
        async with self.login_lock:
            page = self.page
            generation = self.state.get("fault_generation", 0)
            first = await self.page_login_sample(page)
            sample = first
            verdict = login_verdict(first)
            evidence = {"initial": first, "platform_refusal": None}
            if verdict == "uncertain":
                # 拦住同时到达的业务；等原页完成加载和状态更新，只重新读取一次。
                self.login_rechecking = True
                try:
                    try:
                        await page.wait_for_load_state("load", timeout=1000)
                    except PlaywrightError:
                        pass  # 复核时重新确认同一个窗口是否仍可读取。
                    await asyncio.sleep(0.35)
                    sample = await self.page_login_sample(page)
                    evidence["recheck"] = sample
                    verdict = login_verdict(sample)
                    if (verdict == "uncertain" and not sample["verification"] and sample["ready"] == "complete"
                            and first["dialog_visible"] and sample["dialog_visible"]):
                        verdict = "login"
                    evidence["verdict"] = verdict
                    self.state["last_login_recheck"] = evidence
                    self.save()
                finally:
                    self.login_rechecking = False
            if self.state.get("fault_generation", 0) != generation:
                self.check_paused()
                raise WorkerError("gap", "复核期间会话已变化，请稍后再试", blocked=True)
            evidence["verdict"] = verdict
            if verdict == "ready":
                return {"logged_in": True, "source": "rendered_page"}
            if verdict == "verification":
                raise WorkerError("risk", "小红书出现验证界面，请人工处理", fault={"login_evidence": evidence})
            reason = PAGE_LOGIN if verdict == "login" else PAGE_UNCERTAIN
            raise WorkerError("login", reason, fault={"login_evidence": evidence})

    def pause_error(self, error, operation=None):
        if error.blocked:
            return
        details = error.fault or {}
        evidence = details.get("login_evidence")
        refusal = details.get("platform_refusal")
        first = self.state.get("first_fault")
        if first and evidence is not None and (first.get("login_evidence") is evidence or first.get("latest_login_evidence") is evidence):
            return  # 收到该响应时已经记过；动作结束时可再次抛出同一异常。
        if refusal:
            page_sample = self.last_login_sample if self.last_login_page is self.page else None
            evidence = {"initial": page_sample, "platform_refusal": refusal, "verdict": error.kind}
        if first and self.state["paused"]:
            # 后到的页面标记不能覆盖已经生效的拒绝、验证或人工暂停。
            current_evidence = first.get("latest_login_evidence") or first.get("login_evidence") or {}
            if evidence and page_auth_fault(error.kind, error.message, evidence) and (first.get("requires_confirmation") or first.get("source") == "manual"
                    or not page_auth_fault(self.state.get("reason_kind"), self.state["reason"], current_evidence)):
                error.kind, error.message = self.state["reason_kind"], self.state["reason"]
                error.blocked, error.fault = True, first
                return
            if evidence:
                first["latest_login_evidence"] = evidence
                first.pop("report_trial_result", None)
                # 试读途中出现新的登录判定。保留本次派发时间，后续报告须从原页重新确认。
                login_changed = error.kind == "login" and (refusal is not None or evidence["verdict"] in ("login", "uncertain"))
                if (self.active_operation == "read" and first.get("report_trial_at") and
                        (login_changed or evidence["verdict"] == "verification")):
                    first["auth_blocked_trial"] = {"at": first.pop("report_trial_at"), "kind": error.kind}
            if error.kind in ("risk", "denied", "remote_rate", "session") and not page_auth_fault(error.kind, error.message, evidence or {}):
                first["requires_confirmation"] = True
            previous_refusal = first.get("login_refusal") or first.get("login_evidence") or {}
            if previous_refusal.get("platform_refusal") and not refusal and evidence and evidence["verdict"] == "login":
                first["observed_logout_after_refusal"] = True
            if refusal and error.kind == "login":
                first["login_refusal"] = evidence
                first.pop("observed_logout_after_refusal", None)
        self.pause(error.message, error.kind, operation=operation, evidence=evidence)
        if evidence:
            error.fault = {**details, "login_evidence": evidence}

    def check_paused(self, required=0, operation=None):
        if self.login_rechecking and not self.state["paused"]:
            raise WorkerError("gap", "原工作页正在复核登录状态", blocked=True)
        return super().check_paused(required, operation)

    def has_page_login_pause(self):
        fault = self.state.get("first_fault") or {}
        first = fault.get("login_evidence") or {}
        latest = fault.get("latest_login_evidence") or first
        return (self.state["paused"] and fault.get("source") == "browser" and not fault.get("requires_confirmation")
                and page_auth_fault(fault.get("kind"), fault.get("error"), first)
                and page_auth_fault(self.state.get("reason_kind"), self.state["reason"], latest)
                and not fault.get("report_trial_at"))

    def report_may_recheck(self, req):
        return req.for_report and req.wait and self.has_page_login_pause()

    async def check_report_page(self):
        page, generation = self.page, self.state.get("fault_generation", 0)

        def check(required=0, operation=None):
            if self.page is not page or not self.browser_alive() or self.state.get("start_failure"):
                raise WorkerError("session", "小红书原工作页不可用，无法在原窗口复核", blocked=True)
            if not self.state["paused"] or self.state.get("fault_generation", 0) != generation:
                self.check_paused()
                raise WorkerError("gap", "复核期间会话故障已变化", blocked=True)
            self.check_remote_wait()
            if operation:
                self.check_operation_paused(operation)

        check(operation="read")
        try:
            await self.login_state()
        except WorkerError as error:
            if not error.blocked and self.state.get("fault_generation", 0) == generation:
                self.pause_error(error, "read")
            raise
        check(operation="read")
        # 接口已明确拒绝登录时，页面一直显示已登录不足以推翻 401/-100。
        # 只接受原窗口从确实退出／显示登录弹窗到已登录的变化。
        fault = self.state["first_fault"]
        refusal = fault.get("login_refusal") or fault.get("login_evidence") or {}
        if refusal.get("platform_refusal") and refusal.get("verdict") == "login":
            at_refusal = refusal.get("at_refusal") or {}
            logged_out = at_refusal.get("logged_in") is False and at_refusal.get("session_present") is False
            prompt_at_refusal = at_refusal.get("ready") == "complete" and (at_refusal.get("dialog_visible") or logged_out)
            if not (fault.get("observed_logout_after_refusal") or prompt_at_refusal):
                raise WorkerError("login", "小红书接口要求重新登录，原窗口尚未确认登录状态发生变化", blocked=True, fault=fault)
        return check

    async def consume_http(self, req):
        if not (req.for_report and req.operation == "read" and req.category == "redirect" and self.has_page_login_pause()):
            return await super().consume_http(req)
        # 短链接先从同一原窗口被动核验，才允许原报告的一次跳转解析。最终仍由目标笔记确认。
        if self.read_lock.locked():
            raise WorkerError("gap", "等待正在处理的报告读取", blocked=True)
        async with self.read_lock:
            if not self.has_page_login_pause():
                return await super().consume_http(req)
            fault = self.state["first_fault"]
            if self.busy or time.time() - fault.get("report_redirect_at", 0) < REPORT_REDIRECT_TTL:
                raise WorkerError("gap", "等待原报告的短链接解析或详情结果", blocked=True)
            self.check_budget(4)
            await self.check_report_page()
            result = self.charge_http_request(req)
            fault["report_redirect_at"] = time.time()
            self.save()
            return result

    async def verify_report_read(self, req):
        check = await self.check_report_page()
        fault = self.state["first_fault"]

        async def read_once():
            # 在真正派发时占用这次机会。进程重启或回执丢失也不会再次放行。
            fault["report_trial_at"] = time.time()
            self.save()
            return await self.perform_read(req, login_checked=True)

        result = await self.run_action(req, read_once, reserve=4, operation="read", check_access=check)
        check(operation="read")
        note = result.get("note") or {}
        media = note.get("type") != "video" and any(i.get("url_default") or i.get("url") for i in note.get("image_list", []))
        streams = (note.get("video") or {}).get("media", {}).get("stream", {})
        media = media or any(row.get("master_url") for rows in streams.values() for row in rows)
        if note.get("note_id") != req.note_id or not ((note.get("desc") or "").strip() or media):
            fault["report_trial_result"] = "target_unverified"
            self.save()
            raise WorkerError("parse", "报告试读未取得目标笔记正文或媒体，仍保留暂停",
                              fault={"scope": "content", "report_trial_result": "target_unverified"})
        fault["verified_read"] = {"at": time.time(), "note_id": req.note_id}
        self.state["last_fault"] = self.state.pop("first_fault")
        self.state.update(paused=False, reason_kind="", reason="原报告已读到目标笔记，搜索待业务确认",
                          xhs_search_pending=True)
        self.save()
        return result

    def operation_status(self, operation):
        status = super().operation_status(operation)
        fault = self.state.get("first_fault") or {}
        if self.state.get("paused") and fault.get("report_trial_result") == "target_unverified":
            status.update(ok=None, kind="unknown", scope="session", state="awaiting_read_confirmation",
                          error="原窗口已确认登录，试读尚未取得目标笔记正文或媒体")
        elif self.state.get("reason") == PAGE_UNCERTAIN or (self.login_rechecking and not self.state.get("paused")):
            status.update(ok=None, kind="unknown", scope="session", state="awaiting_login_check")
        elif operation == "search" and self.state.get("xhs_search_pending") and status.get("ok"):
            status.update(ok=None, state="awaiting_business_search")
        return status

    async def search(self, req):
        result = await super().search(req)
        if (self.state.get("xhs_search_pending") and result.get("data") and not result.get("coverage")
                and (not req.publish_days or result.get("filter_applied") is True)):
            self.state.pop("xhs_search_pending")
            self.save()
        return result
